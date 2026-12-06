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


@pytest.mark.asyncio
async def test_two_concurrent_creates_with_the_same_id_make_one_row(rid_world):
    w = rid_world
    a, b = await asyncio.gather(_make(w, "req-5"), _make(w, "req-5"))
    assert a["id"] == b["id"] and _n(w) == 1
    assert _n(w, "proactive_scheduled") == 1 and len(w.receipts) == 1       # only the winner scheduled and vouched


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


def test_the_migration_adds_a_nullable_column_and_a_partial_unique_index():
    m = _migration()
    assert (m.revision, m.down_revision) == ("0086", "0085")
    assert "UNIQUE" in m._INDEX and "(user_id, request_id)" in m._INDEX and "WHERE request_id IS NOT NULL" in m._INDEX
