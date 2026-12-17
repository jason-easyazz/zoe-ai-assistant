"""A retried reminder create carries a request id and gets the FIRST reminder back, never a second (issue #2819; ``ZOE_REMINDER_REQUEST_ID``).

The commit landed but the reply was lost, the client asks again: with the flag on and the same ``request_id`` the second call returns
the first row (same id) and books no second job, writes no second receipt and asks the kernel nothing. The same id for a different
reminder is refused, nothing written. Two concurrent creates of one id make one row (the partial unique index decides, not a
check-then-insert). No request id, or the flag off, is exactly main. The schema here is the table of ``test_reminder_one_job_per_reminder``
plus the column and index of alembic 0086.
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest
from fastapi import HTTPException

import reminder_service as svc
import write_receipts
from models import ReminderCreate
from tests.test_reminder_one_job_per_reminder import _ACTOR, _at, world  # noqa: F401  (the fixture is the point)

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]


def _migration():
    spec = importlib.util.spec_from_file_location("m0086", SVC / "alembic" / "versions" / "0086_reminder_request_id.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def rid_world(world, monkeypatch):          # noqa: F811
    world.db.conn.execute("ALTER TABLE reminders ADD COLUMN request_id TEXT")
    world.db.conn.execute("ALTER TABLE reminders ADD COLUMN request_fp TEXT")
    world.db.conn.execute(_migration()._INDEX)
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")
    receipts = []
    monkeypatch.setattr(write_receipts, "record", lambda *a, **k: receipts.append(a))
    world.receipts = receipts
    asks = []

    async def _gate(*a, **k):
        asks.append(k.get("reminder_id"))
        return None
    monkeypatch.setattr(svc, "_gate", _gate)
    world.asks = asks
    return world


def _make(w, request_id=None, title="check the oven", hours=1.0):
    d, t = _at(hours)
    return svc.create_reminder_record(ReminderCreate(title=title, due_date=d, due_time=t, request_id=request_id), user=_ACTOR, db=w.db)


def _n(w, table="reminders"):
    return w.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.mark.asyncio
async def test_same_request_id_twice_is_one_row_one_job_one_receipt_one_ask(rid_world):
    w = rid_world
    first = await _make(w, "req-1")
    assert _n(w) == 1 and _n(w, "proactive_scheduled") == 1 and len(w.receipts) == 1 and len(w.asks) == 1   # setup: it committed
    again = await _make(w, "req-1")          # the reply was lost; the client retries
    assert again["id"] == first["id"]
    assert _n(w) == 1 and _n(w, "proactive_scheduled") == 1 and len(w.jobs) == 1
    assert len(w.receipts) == 1 and len(w.asks) == 1                           # no second receipt, no second kernel ask


@pytest.mark.asyncio
async def test_same_request_id_with_different_text_is_refused_and_writes_nothing(rid_world):
    w = rid_world
    first = await _make(w, "req-2")
    with pytest.raises(svc.ReminderRequestIdRefused) as exc:
        await _make(w, "req-2", title="water the plants")
    assert exc.value.status_code == 422 and exc.value.spoken
    assert _n(w) == 1 and _n(w, "proactive_scheduled") == 1 and len(w.receipts) == 1
    row = w.db.conn.execute("SELECT id, title FROM reminders").fetchone()
    assert (row["id"], row["title"]) == (first["id"], "check the oven")


@pytest.mark.asyncio
async def test_another_member_may_use_the_same_request_id(rid_world):
    w = rid_world
    a = await _make(w, "req-3")
    d, t = _at(1.0)
    b = await svc.create_reminder_record(ReminderCreate(title="check the oven", due_date=d, due_time=t, request_id="req-3"),
                                         user={"user_id": "user-b", "role": "admin"}, db=w.db)
    assert a["id"] != b["id"] and _n(w) == 2


@pytest.mark.asyncio
async def test_no_request_id_behaves_as_main(rid_world):
    w = rid_world
    a, b = await _make(w), await _make(w)
    assert a["id"] != b["id"] and _n(w) == 2 and len(w.asks) == 2
    assert w.db.conn.execute("SELECT COUNT(*) FROM reminders WHERE request_id IS NOT NULL").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_flag_off_ignores_the_request_id_exactly_as_main(rid_world, monkeypatch):
    w = rid_world
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    a, b = await _make(w, "req-4"), await _make(w, "req-4")
    assert a["id"] != b["id"] and _n(w) == 2
    assert w.db.conn.execute("SELECT COUNT(*) FROM reminders WHERE request_id IS NOT NULL").fetchone()[0] == 0


def _both_miss_the_early_lookup(monkeypatch):
    """Hold BOTH callers at the early lookup until each has arrived, and make both miss: the only way either gets a row now is the
    insert itself, so one of them must lose ON CONFLICT. Returns the list of lookups that were forced to miss."""
    real = svc._existing_for_request
    arrived, forced = [], []
    gate = asyncio.Event()

    async def lookup(db, user_id, request_id):
        if len(forced) < 2:
            forced.append(request_id)
            arrived.append(1)
            if len(arrived) == 2:
                gate.set()
            await gate.wait()
            return None                                   # both callers see "no such request yet"
        return await real(db, user_id, request_id)        # the loser's re-read after its insert conflicted
    monkeypatch.setattr(svc, "_existing_for_request", lookup)
    return forced


@pytest.mark.asyncio
async def test_two_concurrent_creates_with_the_same_id_make_one_row(rid_world, monkeypatch):
    w = rid_world
    forced = _both_miss_the_early_lookup(monkeypatch)
    a, b = await asyncio.gather(_make(w, "req-5"), _make(w, "req-5"))
    assert forced == ["req-5", "req-5"]                    # both really got past the early lookup before either inserted
    assert a["id"] == b["id"] and _n(w) == 1
    assert _n(w, "proactive_scheduled") == 1 and len(w.receipts) == 1 and len(w.asks) == 2   # only the winner scheduled and vouched


@pytest.mark.asyncio
async def test_control_without_the_unique_index_the_raced_insert_cannot_hold_one_row(rid_world, monkeypatch):
    """Control: the same race with the partial unique index dropped does not end in one row (sqlite refuses the conflict target), so
    the test above is resting on the index, not on the early lookup."""
    import sqlite3
    w = rid_world
    w.db.conn.execute("DROP INDEX uq_reminders_user_request")
    _both_miss_the_early_lookup(monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        await asyncio.gather(_make(w, "req-5"), _make(w, "req-5"))
    assert _n(w) == 0


@pytest.mark.asyncio
async def test_the_internal_column_never_reaches_a_payload(rid_world, monkeypatch):
    """Flag off or on, with or without an id: the dict a create, a replay and a list build has no ``request_id`` key (main's payload)."""
    w = rid_world
    plain = await _make(w)
    keyed = await _make(w, "req-7")
    replay = await _make(w, "req-7")
    for r in (plain, keyed, replay):
        assert "request_id" not in r
    row = w.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [keyed["id"]]).fetchone()
    assert "request_id" in row.keys() and "request_id" not in svc.row_to_dict(row)
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    assert "request_id" not in await _make(w, "req-8")


@pytest.mark.asyncio
async def test_an_over_long_request_id_is_refused_with_nothing_written(rid_world):
    w = rid_world
    with pytest.raises(svc.ReminderRequestIdRefused):
        await _make(w, "x" * (svc.REQUEST_ID_MAX + 1))
    assert _n(w) == 0


@pytest.mark.asyncio
async def test_a_retry_after_the_time_has_passed_still_returns_the_first(rid_world):
    w = rid_world
    from datetime import datetime, timedelta, timezone
    first = await _make(w, "req-6", hours=0.05)
    d, t = _at(0.05)                                                         # the SAME request, retried after its due time has gone by
    later = datetime.now(timezone.utc) + timedelta(hours=3)
    again = await svc.create_reminder_record(ReminderCreate(title="check the oven", due_date=d, due_time=t, request_id="req-6"),
                                             user=_ACTOR, db=w.db, now_utc=later)
    assert again["id"] == first["id"] and _n(w) == 1                         # not a "reminder in the past" error, not a second row


@pytest.mark.asyncio
async def test_a_relative_date_retried_on_a_later_day_is_the_same_request(rid_world):
    """"tomorrow" resolves to a different date a day later; the fingerprint is of what was SENT, so the retry is still the first."""
    from datetime import datetime, timedelta, timezone
    w = rid_world
    mk = lambda **k: ReminderCreate(title="bins out", due_date="tomorrow", due_time="08:00", request_id="req-rel", **k)  # noqa: E731
    first = await svc.create_reminder_record(mk(), user=_ACTOR, db=w.db)
    again = await svc.create_reminder_record(mk(), user=_ACTOR, db=w.db, now_utc=datetime.now(timezone.utc) + timedelta(days=1))
    assert again["id"] == first["id"] and _n(w) == 1


@pytest.mark.asyncio
async def test_a_different_time_under_the_same_id_is_refused_even_when_the_date_cannot_be_resolved(rid_world, monkeypatch):
    """A changed due time, or a date that no longer normalises, must refuse (fail closed), never replay.

    The household clock is pinned to 22:59, the minute at which "an hour from now" is 23:59: the "different" time is derived
    from the stored one, so it can never equal it (it was a fixed "23:59" and the test failed for that one minute of the day)."""
    import proactive.triggers.reminder_scan as scan_mod
    from datetime import datetime, timedelta

    day = (datetime.now(scan_mod._ZOE_TZ) + timedelta(days=2)).date()      # a future day: the past-time check reads the real clock
    pinned = datetime(day.year, day.month, day.day, 22, 59, tzinfo=scan_mod._ZOE_TZ)
    monkeypatch.setattr(scan_mod, "zoe_now", lambda now_utc=None: pinned)
    w = rid_world
    d, t = _at(1.0)
    assert t == "23:59"
    other_time = f"{(int(t[:2]) + 1) % 24:02d}:{t[3:]}"
    assert other_time != t
    await svc.create_reminder_record(ReminderCreate(title="x", due_date=d, due_time=t, request_id="req-9"), user=_ACTOR, db=w.db)
    for kw in ({"due_time": other_time}, {"due_date": "not a date"}, {"recurring_pattern": "daily"}, {"category": "work"}):
        args = {"title": "x", "due_date": d, "due_time": t, "request_id": "req-9", **kw}
        with pytest.raises(HTTPException) as exc:
            await svc.create_reminder_record(ReminderCreate(**args), user=_ACTOR, db=w.db)
        assert exc.value.status_code == 422, kw
    assert _n(w) == 1


@pytest.mark.asyncio
async def test_a_non_string_request_id_flag_off_is_ignored_as_main_and_flag_on_refused(rid_world, monkeypatch):
    w = rid_world
    d, t = _at(1.0)
    mk = lambda rid: ReminderCreate(title="x", due_date=d, due_time=t, request_id=rid)  # noqa: E731
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    for rid in (12345, {"a": 1}, [1]):
        r = await svc.create_reminder_record(mk(rid), user=_ACTOR, db=w.db)       # main: an unknown field, ignored
        assert r["id"]
    assert _n(w) == 3
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")
    with pytest.raises(svc.ReminderRequestIdRefused):
        await svc.create_reminder_record(mk(12345), user=_ACTOR, db=w.db)
    assert _n(w) == 3


@pytest.mark.asyncio
async def test_a_retry_after_the_reminder_was_deleted_is_refused_and_writes_nothing(rid_world):
    w = rid_world
    first = await _make(w, "req-del")
    await svc.delete_reminder_record(w.db, _ACTOR, first["id"])
    jobs, receipts, asks = len(w.jobs), len(w.receipts), len(w.asks)
    with pytest.raises(svc.ReminderRequestIdRefused) as exc:
        await _make(w, "req-del")
    assert "deleted" in exc.value.spoken and exc.value.status_code == 422
    assert _n(w) == 1 and w.db.conn.execute("SELECT deleted, request_id FROM reminders").fetchone()[:] == (1, "req-del")  # not freed
    assert (len(w.jobs), len(w.receipts), len(w.asks)) == (jobs, receipts, asks)       # nothing scheduled, vouched or asked
    fresh = await _make(w, "req-del-new")                                                # a different NEW id after the delete is normal
    assert fresh["id"] != first["id"] and _n(w) == 2


@pytest.mark.asyncio
async def test_control_a_deleted_row_is_seen_by_the_lookup(rid_world, monkeypatch):
    """Control: if the lookup skipped deleted rows the retry would conflict on the held id and could not be replayed or refused as
    'deleted' (it ends in the generic could-not-replay refusal)."""
    w = rid_world
    first = await _make(w, "req-del2")
    await svc.delete_reminder_record(w.db, _ACTOR, first["id"])
    real = svc._existing_for_request

    async def skip_deleted(db, user_id, request_id):
        row = await real(db, user_id, request_id)
        return None if row and row.get("deleted") else row
    monkeypatch.setattr(svc, "_existing_for_request", skip_deleted)
    with pytest.raises(svc.ReminderRequestIdRefused) as exc:
        await _make(w, "req-del2")
    assert "deleted" not in exc.value.spoken and _n(w) == 1


@pytest.mark.asyncio
async def test_the_loser_of_a_race_tells_the_kernel_it_wrote_nothing(rid_world, monkeypatch):
    """The winner's reminder is reported ``done``; the loser's ask is reported ``failed`` (it wrote nothing), then it returns the replay."""
    import kernel_door
    w = rid_world
    heard = []
    monkeypatch.setattr(kernel_door, "wrote", lambda decision, status="done": heard.append((decision, status)))
    n = iter(range(100))

    async def gate(*a, **k):
        return f"ask-{next(n)}"
    monkeypatch.setattr(svc, "_gate", gate)
    _both_miss_the_early_lookup(monkeypatch)
    a, b = await asyncio.gather(_make(w, "req-rep"), _make(w, "req-rep"))
    assert a["id"] == b["id"] and _n(w) == 1
    assert sorted(st for _d, st in heard) == ["done", "failed"], heard
    assert len({d for d, _s in heard}) == 2


def test_the_migration_upgrades_and_downgrades_a_real_sqlite_table(tmp_path):
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    m = _migration()
    eng = sa.create_engine(f"sqlite:///{tmp_path / 't.db'}")
    with eng.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT, title TEXT)")
        conn.exec_driver_sql("INSERT INTO reminders VALUES ('a', 'u', 't')")
        with Operations.context(MigrationContext.configure(conn)):
            m.upgrade()
            cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(reminders)")}
            assert {"request_id", "request_fp"} <= cols
            conn.exec_driver_sql("INSERT INTO reminders (id, user_id, title, request_id) VALUES ('b', 'u', 't', 'r')")
            with pytest.raises(sa.exc.IntegrityError):                                  # the partial unique index is live
                conn.exec_driver_sql("INSERT INTO reminders (id, user_id, title, request_id) VALUES ('c', 'u', 't', 'r')")
    with eng.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            m.downgrade()
        cols = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(reminders)")}
        assert "request_id" not in cols and "request_fp" not in cols and {"id", "user_id", "title"} <= cols
        assert not conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE name = 'uq_reminders_user_request'").fetchall()
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM reminders").scalar() == 2      # the rows survive
