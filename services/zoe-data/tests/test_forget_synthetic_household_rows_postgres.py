"""``synthetic_household.purge`` on REAL PostgreSQL, against the migrated schema: the same checks as the SQLite file
(``test_forget_synthetic_household_rows.py``), plus a share committed while the purge waits.

Opt-in: ``ZOE_TEST_PG_URL`` = a SCRATCH database migrated to head, never the live one. CI runs it by path in validate.yml ("People graph
invariants on CI PostgreSQL"), where ``ZOE_REQUIRE_PG_TESTS`` makes a missing URL a failure. Made-up ids, removed at teardown."""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

URL = os.environ.get("ZOE_TEST_PG_URL")
if os.environ.get("ZOE_REQUIRE_PG_TESTS"):
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
    import asyncpg
else:
    asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")

import db_pool  # noqa: E402
import proactive.triggers.reminders as rem  # noqa: E402
import synthetic_household  # noqa: E402
import test_forget_synthetic_household_rows as same  # noqa: E402
from proactive.scheduler import CancelResult  # noqa: E402


@pytest.fixture
async def world(monkeypatch):
    nonce = uuid.uuid4().hex[:8]
    synth, member, tag = f"demo_ztest_{nonce}", f"pgtest-{nonce}", f"{nonce}-"
    conns = [await asyncpg.connect(URL) for _ in range(2)]
    dbs = [db_pool.AsyncpgCompat(c) for c in conns]
    monkeypatch.setattr(rem, "cancel_job", lambda _job: CancelResult.REMOVED)
    for uid in (synth, member):
        await same.add_user(dbs[0], uid)
    yield type("W", (), {"synth": synth, "member": member, "tag": tag, "dbs": dbs, "conns": conns})
    for table in reversed(same.TABLES):
        await conns[0].execute(f"DELETE FROM {table} WHERE id LIKE $1", tag + "%")
    await conns[0].execute("DELETE FROM users WHERE id = ANY($1::text[])", [synth, member])
    for c in conns:
        await c.close()


def _purge(w):
    return lambda: synthetic_household.purge(w.dbs[0], w.synth)


async def test_only_its_own_private_rows_go(world):
    await same.check_only_its_own_private_rows_go(world.dbs[0], _purge(world), world.synth, world.member, world.tag)


async def test_shared_rows_stay_and_are_reported(world):
    await same.check_shared_rows_stay_and_are_reported(world.dbs[0], _purge(world), world.synth, world.member, world.tag)


async def test_a_failure_removes_nothing(world, monkeypatch):
    await same.check_a_failure_removes_nothing(world.dbs[0], world.synth, monkeypatch, world.tag)


async def test_a_list_shared_while_the_purge_waits_is_kept_with_its_items(world):
    await same.seed(world.dbs[0], world.synth, f"{world.tag}s")
    tx = world.conns[1].transaction()
    await tx.start()
    await world.conns[1].execute("UPDATE lists SET visibility = 'family' WHERE id = $1", f"{world.tag}s-list")
    running = asyncio.ensure_future(_purge(world)())
    await asyncio.sleep(0.5)
    assert not running.done()                                                 # it waits on the list's row, and has deleted nothing
    await tx.commit()
    assert await asyncio.wait_for(running, 10) == {"removed": 3, "left": 3}     # notes and reminder gone; the list and its items kept
    kept = same.ids(await same.rows(world.dbs[0], f"{world.tag}s"))
    assert kept == [f"{world.tag}s-item1", f"{world.tag}s-item2", f"{world.tag}s-list"]
