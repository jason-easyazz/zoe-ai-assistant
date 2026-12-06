"""A saved reminder is always scheduled, even after a restart between the save and the schedule (audit finding R1).

``create_reminder_record`` commits the row, THEN schedules best-effort. A process that died in between left a row with no
``proactive_scheduled`` row; the scan queued it while it was upcoming but skipped it once past due, so after a restart past the
due time it was saved and never fired. The fix: the scan (and the startup reconcile) treat scheduling as an obligation
(``reminder_scan._recover_past_due``): upcoming -> scheduled; past due inside ``CATCH_UP_WINDOW_MIN`` -> fired ONCE, late, through
the same claim path; older -> not fired, a visible ``reminder_missed`` notification. A replayed create (request id) ensures the
schedule too. Synthetic members only.

Negative controls (run by hand when written; the code was restored by checksum):
  * ``_recover_past_due`` made to return None at once: the restart test shows ZERO deliveries and goes red.
  * the replay's ``_ensure_scheduled`` made a no-op: the replay test goes red.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import proactive.triggers.reminder_scan as scan
import reminder_service as svc
from models import ReminderCreate
from test_reminder_one_job_per_reminder import _ACTOR, world  # noqa: F401  (the real-table, fake-scheduler world)

pytestmark = pytest.mark.ci_safe


def _seed(w, title="take the bread out", minutes_ago=30.0, pattern=None, rid="r1", **cols):
    """A reminder COMMITTED but never scheduled (the process died after the commit): the row, and no proactive_scheduled row."""
    when = scan.zoe_now() - timedelta(minutes=minutes_ago)
    w.db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES ('user-a', 'A', 'admin')")
    w.db.conn.execute(
        "INSERT INTO reminders (id, user_id, title, due_date, due_time, recurring_pattern, is_active, acknowledged, deleted) "
        "VALUES (?, 'user-a', ?, ?, ?, ?, ?, ?, ?)",
        [rid, title, when.date().isoformat(), when.strftime("%H:%M"), pattern,
         cols.get("is_active", 1), cols.get("acknowledged", 0), cols.get("deleted", 0)])
    w.db.conn.commit()
    return rid


@pytest.fixture(autouse=True)
def _notifications(world):
    world.db.conn.executescript(
        "CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT, type TEXT, title TEXT, message TEXT, data TEXT,"
        " delivered INT, created_at TEXT);"
        "ALTER TABLE reminders ADD COLUMN request_id TEXT; ALTER TABLE reminders ADD COLUMN request_fp TEXT;"
        "CREATE UNIQUE INDEX rq ON reminders (user_id, request_id) WHERE request_id IS NOT NULL;")


async def _scan(w):
    await scan.ReminderScanTrigger().check(w.db)


def _missed(w):
    return w.db.conn.execute("SELECT * FROM notifications WHERE type = 'reminder_missed'").fetchall()


@pytest.mark.asyncio
async def test_restart_after_the_due_time_fires_once_late_and_never_again(world):
    rid = _seed(world, minutes_ago=30)
    await _scan(world)                                            # the restart's reconcile / first scan
    await world.due()
    assert len(world.deliveries) == 1
    assert world.delivered[0][1].startswith(scan.LATE_NOTE) and "take the bread out" in world.delivered[0][1]
    await _scan(world)                                            # a second reconcile
    await world.due()
    assert len(world.deliveries) == 1
    await _scan(world)                                            # and a further restart
    await world.due()
    assert len(world.deliveries) == 1 and world.db.unfired(rid) == [] and _missed(world) == []


@pytest.mark.asyncio
async def test_beyond_the_window_nothing_is_delivered_and_a_missed_notice_is_left_once(world):
    _seed(world, minutes_ago=scan.CATCH_UP_WINDOW_MIN + 30)
    for _ in range(3):
        await _scan(world)
    await world.due()
    assert world.deliveries == [] and world.jobs == {}
    notes = _missed(world)
    assert len(notes) == 1 and "take the bread out" in notes[0]["message"]
    assert json.loads(notes[0]["data"])["reminder_id"] == "r1"


@pytest.mark.asyncio
async def test_long_past_legacy_rows_stay_silent(world):
    _seed(world, minutes_ago=60 * 24 * 30)
    await _scan(world)
    assert world.deliveries == [] and _missed(world) == [] and world.jobs == {}


@pytest.mark.asyncio
async def test_upcoming_is_scheduled_normally_and_delivered_once(world):
    _seed(world, minutes_ago=-45)
    await _scan(world)
    await _scan(world)
    assert len(world.jobs) == 1
    await world.due()
    assert len(world.deliveries) == 1 and not world.delivered[0][1].startswith(scan.LATE_NOTE)


@pytest.mark.asyncio
async def test_replay_with_a_request_id_ensures_the_schedule_and_delivers_once(world, monkeypatch):
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")
    d, t = (scan.zoe_now() + timedelta(hours=1)).strftime("%Y-%m-%d"), (scan.zoe_now() + timedelta(hours=1)).strftime("%H:%M")
    payload = dict(title="check the oven", due_date=d, due_time=t, request_id="req-1")
    first = await svc.create_reminder_record(ReminderCreate(**payload), user=_ACTOR, db=world.db)
    assert len(world.jobs) == 1
    world.jobs.clear()                                            # the crash: committed, the job never existed
    world.db.conn.execute("DELETE FROM proactive_scheduled")
    world.db.conn.commit()
    again = await svc.create_reminder_record(ReminderCreate(**payload), user=_ACTOR, db=world.db)
    assert again["id"] == first["id"] and len(world.jobs) == 1    # the replay ensured the schedule
    await svc.create_reminder_record(ReminderCreate(**payload), user=_ACTOR, db=world.db)
    assert len(world.jobs) == 1 and len(world.db.unfired(first["id"])) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_recurring_reconciles_only_the_next_occurrence(world):
    _seed(world, minutes_ago=60 * 24 * 3, pattern="FREQ=DAILY")   # anchored three days ago: three occurrences missed
    await _scan(world)
    assert len(world.jobs) <= 1 and len(world.db.unfired("r1")) <= 1
    await world.due(datetime.now(timezone.utc) + timedelta(minutes=1))
    assert world.deliveries == [] or all(not m.startswith(scan.LATE_NOTE) for _u, m in world.delivered)
    assert _missed(world) == []


@pytest.mark.asyncio
async def test_delivered_acknowledged_deleted_and_inactive_are_untouched(world):
    _seed(world, rid="fired")                                     # scheduled once, delivered, still active
    world.db.conn.execute("INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, fired, item_id) "
                          "VALUES ('p1', 'user-a', 'x', 'reminder', '2020-01-01T00:00:00Z', 1, 'fired')")
    _seed(world, rid="acked", acknowledged=1)
    _seed(world, rid="gone", deleted=1)
    _seed(world, rid="off", is_active=0)
    world.db.conn.commit()
    await _scan(world)
    await world.due()
    assert world.deliveries == [] and world.jobs == {} and _missed(world) == []
