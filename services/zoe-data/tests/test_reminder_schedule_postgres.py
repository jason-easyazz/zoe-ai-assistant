"""Reminder scheduling on REAL PostgreSQL: the per-reminder advisory lock + transaction in
``reminder_scan._serialised`` (which the ci_safe sqlite fakes can only imitate). Two callers for one reminder, each on its OWN
connection (as two pooled connections / two processes are), must leave exactly ONE unfired ``proactive_scheduled`` row and ONE
registered job, and the whole locked section must run on the one connection it holds.

Opt-in: set ``ZOE_TEST_PG_URL`` to a SCRATCH database migrated to head (never the live one; CI's service container is picked up
via ``POSTGRES_URL`` when ``CI`` is set). Not ``ci_safe`` (the slim lane has no database); skips cleanly without one;
``ZOE_REQUIRE_PG_TESTS`` makes a missing URL a failure. Synthetic user and reminders, removed in teardown."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest

import db_pool
import proactive.triggers.reminder_scan as scan
import proactive.triggers.reminders as rem

URL = os.environ.get("ZOE_TEST_PG_URL") or (os.environ.get("POSTGRES_URL") if os.environ.get("CI") else None)
REQUIRED = bool(os.environ.get("ZOE_REQUIRE_PG_TESTS"))
if REQUIRED:
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
    import asyncpg
else:
    asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")


@pytest.fixture
async def world(monkeypatch):
    monkeypatch.setattr(scan, "UNLOCKED_SHIM_FOR_TESTS", False)
    uid = "pgtest-" + uuid.uuid4().hex[:10]
    conns = [await asyncpg.connect(URL) for _ in range(3)]
    await conns[0].execute("INSERT INTO users (id, name) VALUES ($1, 'pg test')", uid)
    from proactive.scheduler import CancelResult

    jobs: set[str] = set()                  # the scheduler, stubbed: the job ids registered (the real one is not started in CI)

    def register(func=None, run_at=None, job_id=None, kwargs=None, **_k):
        jobs.add(job_id)                    # ``replace_existing`` semantics: a second registration of one id is still ONE job

    def cancel(job_id):
        return CancelResult.REMOVED if job_id in jobs and not jobs.discard(job_id) else CancelResult.ABSENT

    async def _no_pool():                   # the locked section must never borrow from the pool: any attempt fails loudly
        raise AssertionError("borrowed a second pooled connection inside the locked section")

    class _Boom:
        def __aenter__(self):
            return _no_pool()

        async def __aexit__(self, *a):
            return False

    # EVERY scheduler touch the locked path can reach (the post-commit registration, the "is its job there?" re-arm check, the engine's
    # re-arm, the cancel of a replaced job) goes to the stub: ``Proactive scheduler not started`` is what the real ones raise in CI.
    monkeypatch.setattr(rem, "register_job", register)
    monkeypatch.setattr(rem, "cancel_job", cancel)
    monkeypatch.setattr("proactive.scheduler.register_job", register)
    monkeypatch.setattr("proactive.scheduler.cancel_job", cancel)
    monkeypatch.setattr("proactive.scheduler.job_exists", lambda job_id: job_id in jobs)
    monkeypatch.setattr("db_compat.get_compat_db", lambda: _Boom())
    dbs = [db_pool.AsyncpgCompat(c) for c in conns]
    yield type("W", (), {"uid": uid, "conns": conns, "dbs": dbs, "jobs": jobs})
    await conns[0].execute("DELETE FROM proactive_scheduled WHERE user_id=$1", uid)
    await conns[0].execute("DELETE FROM reminders WHERE user_id=$1", uid)
    await conns[0].execute("DELETE FROM users WHERE id=$1", uid)
    for c in conns:
        await c.close()


async def _new_reminder(w) -> dict:
    when = scan.zoe_now() + timedelta(hours=1)
    rid = str(uuid.uuid4())
    await w.conns[0].execute(
        "INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted) "
        "VALUES ($1, $2, 'pg test reminder', $3, $4, 1, 0, 0)",
        rid, w.uid, when.date().isoformat(), when.strftime("%H:%M"))
    return {"id": rid, "user_id": w.uid, "title": "pg test reminder", "due_date": when.date().isoformat(),
            "due_time": when.strftime("%H:%M"), "recurring_pattern": None}


async def _unfired(w, rid) -> int:
    return len(await w.conns[0].fetch("SELECT id FROM proactive_scheduled WHERE item_id=$1 AND fired=0", rid))


async def test_concurrent_schedules_for_one_reminder_make_one_row_and_one_job(world):
    for _ in range(12):      # many rounds: a single race can be won by luck, twelve cannot
        row = await _new_reminder(world)
        before = len(world.jobs)          # distinct job ids: one reminder is one job, however often a re-arm re-registers its id
        a, b = await asyncio.wait_for(
            asyncio.gather(scan.schedule_due_reminder(world.dbs[0], row), scan.schedule_due_reminder(world.dbs[1], row)), 20)
        assert sorted(x is not None for x in (a, b)) == [False, True]
        assert await _unfired(world, row["id"]) == 1
        assert len(world.jobs) - before == 1


async def test_a_rolled_back_schedule_leaves_no_row_and_no_job(world, monkeypatch):
    row = await _new_reminder(world)

    class _Boom:
        def info(self, *a, **k):
            raise RuntimeError("induced failure after the insert")

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setattr(scan, "log", _Boom())
    with pytest.raises(RuntimeError):
        await scan.schedule_due_reminder(world.dbs[0], row)
    assert await _unfired(world, row["id"]) == 0 and world.jobs == set()


async def test_a_delete_between_the_reread_and_the_insert_waits_for_the_schedule(world, monkeypatch):
    """The in-lock re-read holds the reminder row ``FOR UPDATE``: a delete (``UPDATE reminders SET deleted = 1``) that arrives
    between the re-read and the insert BLOCKS until the schedule commits, so it cannot slip between them (and, ordered after the
    schedule, its own cancel then removes the row the schedule wrote)."""
    row = await _new_reminder(world)
    seen: dict = {}
    real_generation = rem._reminder_generation

    async def _delete_arrives_now(item_id):
        deleter = asyncio.ensure_future(
            world.conns[2].execute("UPDATE reminders SET deleted = 1 WHERE id = $1", row["id"]))
        await asyncio.sleep(0.5)
        seen["blocked"] = not deleter.done()           # still waiting on our row lock
        seen["deleter"] = deleter
        return await real_generation(item_id)

    monkeypatch.setattr(rem, "_reminder_generation", _delete_arrives_now)
    assert await asyncio.wait_for(scan.schedule_due_reminder(world.dbs[0], row), 20) == row["id"]
    await asyncio.wait_for(seen["deleter"], 20)
    assert seen["blocked"] is True
    assert await _unfired(world, row["id"]) == 1       # scheduled first; the delete's own cancel (not run here) removes it
