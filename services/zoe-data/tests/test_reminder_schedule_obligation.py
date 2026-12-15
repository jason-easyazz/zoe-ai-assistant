"""A saved reminder is always scheduled, even after a restart between the save and the schedule (audit finding R1).

``create_reminder_record`` commits the row, THEN schedules best-effort. A process that died in between left a row with no
``proactive_scheduled`` row; the scan queued it while it was upcoming but skipped it once past due, so after a restart past the
due time it was saved and never fired. The fix: the scan (and the startup reconcile) treat scheduling as an obligation
(``reminder_scan._recover_past_due``): upcoming -> scheduled; past due inside ``CATCH_UP_WINDOW_MIN`` -> fired ONCE, late, through
the same claim path; older -> not fired, a visible ``reminder_missed`` notification. A replayed create (request id) ensures the
schedule too. Synthetic members only.

Only a reminder that carries the create-time ``schedule_pending`` marker (alembic 0087) is recovered; a pre-upgrade row (no marker) is
never woken (``test_only_the_marked_reminder_is_recovered``). The missed notice goes through ``notifications_store.create``.

Negative controls (run by hand when written; the code was restored by checksum):
  * ``_recover_past_due`` made to return None at once: the restart test shows ZERO deliveries and goes red.
  * the marker check removed (``_has_pending_marker`` always true): the mixed-fixture test goes red (old rows fire / get a notice).
  * the notice written by a direct INSERT again: the notifications-off test goes red.
  * the replay's ``_ensure_scheduled`` made a no-op: the replay test goes red.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import proactive.engine as _engine
import proactive.triggers.reminder_scan as scan
import reminder_service as svc
from models import ReminderCreate
from test_reminder_one_job_per_reminder import _ACTOR, world  # noqa: F401  (the real-table, fake-scheduler world)

pytestmark = pytest.mark.ci_safe
_REAL_FIRE = _engine.fire_notification      # the world fixture replaces the engine's sender; the quiet-hours test needs the real one


def _seed(w, title="take the bread out", minutes_ago=30.0, pattern=None, rid="r1", pending=1, **cols):
    """A reminder COMMITTED but never scheduled (the process died after the commit): the row, and no proactive_scheduled row.
    ``pending=1`` is the create-time marker (new code); ``pending=0`` is a pre-upgrade row."""
    when = scan.zoe_now() - timedelta(minutes=minutes_ago)
    w.db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES ('user-a', 'A', 'admin')")
    w.db.conn.execute(
        "INSERT INTO reminders (id, user_id, title, due_date, due_time, recurring_pattern, is_active, acknowledged, deleted, "
        "schedule_pending) VALUES (?, 'user-a', ?, ?, ?, ?, ?, ?, ?, ?)",
        [rid, title, when.date().isoformat(), when.strftime("%H:%M"), pattern,
         cols.get("is_active", 1), cols.get("acknowledged", 0), cols.get("deleted", 0), pending])
    w.db.conn.commit()
    return rid


@pytest.fixture(autouse=True)
def _notifications(world, monkeypatch):
    import db_compat
    monkeypatch.setattr("proactive.engine._get_compat_db", db_compat.get_compat_db)     # start-up reconcile reads through the world's pool
    monkeypatch.delenv("ZOE_NOTIFICATIONS", raising=False)             # default ON
    world.db.conn.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())
    world.db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES ('user-a', 'A', 'admin')")
    world.db.conn.executescript(
        "CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT, type TEXT, title TEXT, message TEXT, data TEXT,"
        " delivered INT, created_at TEXT);"
        "ALTER TABLE reminders ADD COLUMN request_id TEXT; ALTER TABLE reminders ADD COLUMN request_fp TEXT;"
        "CREATE UNIQUE INDEX rq ON reminders (user_id, request_id) WHERE request_id IS NOT NULL;")


async def _scan(w):
    await scan.ReminderScanTrigger().check(w.db)


async def _restart(w):
    """The start-up path itself (``main`` calls it once): the unscheduled-reminder pass is part of ``reconcile_scheduled_jobs``."""
    import proactive.engine as engine
    await engine.reconcile_scheduled_jobs()


def _missed(w):
    return w.db.conn.execute("SELECT * FROM notifications WHERE type = 'reminder_missed'").fetchall()


@pytest.mark.asyncio
async def test_restart_after_the_due_time_fires_once_late_and_never_again(world):
    rid = _seed(world, minutes_ago=30)
    await _restart(world)                                         # ONLY the start-up reconcile runs: it must schedule the row
    await world.due()
    assert len(world.deliveries) == 1
    msg = world.delivered[0][1]
    assert msg.startswith(scan.LATE_NOTE) and "take the bread out" in msg and "restart" not in msg.lower()
    await _scan(world)                                            # a second reconcile
    await world.due()
    assert len(world.deliveries) == 1
    await _scan(world)                                            # and a further restart
    await world.due()
    assert len(world.deliveries) == 1 and world.db.unfired(rid) == [] and _missed(world) == []


@pytest.mark.asyncio
async def test_beyond_the_window_nothing_is_delivered_and_a_missed_notice_is_left_once(world):
    # (the notice is created through notifications_store; its message is neutral: it does not claim to know why it was missed)
    _seed(world, minutes_ago=scan.CATCH_UP_WINDOW_MIN + 30)
    for _ in range(3):
        await _scan(world)
    await world.due()
    assert world.deliveries == [] and world.jobs == {}
    notes = _missed(world)
    assert len(notes) == 1 and "take the bread out" not in notes[0]["message"]
    assert json.loads(notes[0]["data"])["reminder_id"] == "r1"
    assert "restart" not in notes[0]["message"].lower() and notes[0]["message"].startswith("I missed a reminder at ")
    world.db.conn.execute("DELETE FROM notifications")                # the member deletes the notice: it is not made again
    world.db.conn.commit()
    await _scan(world)
    assert _missed(world) == []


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
    await _scan(world)
    assert len(world.jobs) == 1 and len(world.db.unfired("r1")) == 1     # exactly the NEXT occurrence, once
    await world.due(datetime.now(timezone.utc) + timedelta(days=2))
    assert len(world.deliveries) == 1 and not world.delivered[0][1].startswith(scan.LATE_NOTE)
    assert _missed(world) == []


@pytest.mark.asyncio
async def test_delivered_acknowledged_deleted_and_inactive_are_untouched(world):
    _seed(world, rid="fired", pending=0)                                   # scheduled once, delivered, still active
    world.db.conn.execute("INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, fired, item_id) "
                          "VALUES ('p1', 'user-a', 'x', 'reminder', '2020-01-01T00:00:00Z', 1, 'fired')")
    _seed(world, rid="acked", acknowledged=1)
    _seed(world, rid="gone", deleted=1)
    _seed(world, rid="off", is_active=0)
    world.db.conn.commit()
    await _scan(world)
    await world.due()
    assert world.deliveries == [] and world.jobs == {} and _missed(world) == []


@pytest.mark.asyncio
async def test_only_the_marked_reminder_is_recovered(world):
    """One newly interrupted create (marker, no schedule row) beside two PRE-UPGRADE reminders (no marker), one under two hours late
    and one 2h-7d late: the new one recovers exactly once; neither old one fires or gets a notice."""
    _seed(world, rid="new", title="new one", minutes_ago=30, pending=1)
    _seed(world, rid="old-recent", title="old recent", minutes_ago=45, pending=0)
    _seed(world, rid="old-late", title="old late", minutes_ago=60 * 24, pending=0)
    for _ in range(3):                                            # the scan re-run: still once
        await _scan(world)
        await world.due()
    assert [m for _u, m in world.delivered if "new one" in m] != [] and len(world.deliveries) == 1
    assert "old" not in world.delivered[0][1]
    assert _missed(world) == []
    assert world.db.conn.execute("SELECT COUNT(*) FROM proactive_scheduled WHERE item_id IN ('old-recent', 'old-late')").fetchone()[0] == 0
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'new'").fetchone()[0] == 0    # cleared with the row


@pytest.mark.asyncio
async def test_a_marked_reminder_two_hours_late_gets_one_notice_and_no_second(world):
    _seed(world, rid="new", minutes_ago=60 * 24, pending=1)
    _seed(world, rid="old", minutes_ago=60 * 24, pending=0)
    for _ in range(3):
        await _scan(world)
    notes = _missed(world)
    assert len(notes) == 1 and json.loads(notes[0]["data"])["reminder_id"] == "new" and world.deliveries == []


@pytest.mark.asyncio
async def test_with_notifications_off_no_notice_row_is_written(world, monkeypatch):
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    await _scan(world)
    assert world.db.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0 and world.deliveries == []


@pytest.mark.asyncio
async def test_a_create_carries_the_marker_and_the_schedule_clears_it(world):
    d, t = (scan.zoe_now() + timedelta(hours=1)).strftime("%Y-%m-%d"), (scan.zoe_now() + timedelta(hours=1)).strftime("%H:%M")
    r = await svc.create_reminder_record(ReminderCreate(title="check the oven", due_date=d, due_time=t), user=_ACTOR, db=world.db)
    assert "schedule_pending" not in r
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = ?", (r["id"],)).fetchone()[0] == 0   # scheduled -> cleared
    r2 = await svc.create_reminder_record(ReminderCreate(title="water plants", due_date=d, due_time=t), user=_ACTOR, db=world.db, schedule=False)
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = ?", (r2["id"],)).fetchone()[0] == 1   # owed until its own caller schedules it


@pytest.mark.asyncio
async def test_a_transient_store_failure_is_retried_on_the_next_scan(world, monkeypatch):
    _seed(world, minutes_ago=60 * 24, pending=1)
    real, calls = world.db.execute, {"n": 0}

    def flaky(sql, params=()):
        if "INSERT INTO notifications" in sql:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("db down")
        return real(sql, params)
    monkeypatch.setattr(world.db, "execute", flaky)
    await _scan(world)
    assert _missed(world) == []
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'r1'").fetchone()[0] == 1    # still owed
    await _scan(world)                                            # the retry
    assert len(_missed(world)) == 1
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'r1'").fetchone()[0] == 0
    await _scan(world)
    assert len(_missed(world)) == 1


@pytest.mark.asyncio
async def test_migration_marks_only_future_due_unscheduled_old_rows(world, monkeypatch):
    monkeypatch.setattr(scan, "_LOOKAHEAD_HOURS", 24 * 10)     # the scan sees days ahead here (production: 25 h)
    """After 0087 adds the column (existing rows 0), a live one-off with no schedule row and a due date in the future is marked and
    then scheduled once on time; a past-due old row stays silent."""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("m0087", Path(scan.__file__).resolve().parents[2] / "alembic" / "versions" / "0087_reminder_schedule_pending.py")
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    future = (scan.zoe_now() + timedelta(days=3))
    world.db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES ('user-a', 'A', 'admin')")
    for rid, when, extra in (("fut", future, ""), ("past", scan.zoe_now() - timedelta(minutes=45), ""),
                             ("fut-done", future, "acknowledged")):
        world.db.conn.execute("INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted, schedule_pending) "
                              "VALUES (?, 'user-a', ?, ?, ?, 1, ?, 0, 0)",
                              (rid, rid, when.date().isoformat(), when.strftime("%H:%M"), 1 if extra else 0))
    world.db.conn.commit()
    world.db.conn.execute(mig.MARK_FUTURE_SQLITE)
    world.db.conn.execute(mig.MARK_FUTURE_SQLITE)                 # a rerun changes nothing
    world.db.conn.commit()
    marks = dict(world.db.conn.execute("SELECT id, schedule_pending FROM reminders").fetchall())
    assert marks == {"fut": 1, "past": 0, "fut-done": 0}
    await _scan(world)
    assert len(world.db.unfired("fut")) == 1 and world.db.unfired("past") == []            # the future one is scheduled once
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'fut'").fetchone()[0] == 0
    await _scan(world)
    assert len(world.db.unfired("fut")) == 1
    await world.due()
    assert [m for _u, m in world.delivered] == ["fut"] and _missed(world) == []   # on time (no late note); the past-due old row stays silent



@pytest.mark.asyncio
async def test_quiet_hours_keep_the_late_wording_through_the_deferral(world, monkeypatch):
    _seed(world, minutes_ago=30)
    await _scan(world)
    monkeypatch.setattr(_engine, "fire_notification", _REAL_FIRE)        # the real sender, with quiet hours forced on
    monkeypatch.setattr(_engine, "_is_in_quiet_hours", lambda *a, **k: True)
    real_serialised = scan._serialised
    monkeypatch.setattr(scan, "_serialised", lambda db, rid: real_serialised(db or world.db, rid))    # the engine passes db=None (a pool connection)
    await world.due()
    assert world.deliveries == []                                        # deferred, not delivered
    rows = world.db.conn.execute("SELECT message, fired FROM proactive_scheduled WHERE item_id = 'r1' ORDER BY fired DESC").fetchall()
    assert [r[1] for r in rows] == [1, 0]                                # the old row is spent; ONE follow-up is waiting
    assert rows[1][0].startswith(scan.LATE_NOTE) and "take the bread out" in rows[1][0]


@pytest.mark.asyncio
async def test_a_late_fired_reminder_keeps_its_this_was_due_wording_through_quiet_hours(world, monkeypatch):
    """A recovered reminder fired late is worded "This was due at ...". Deferred by quiet hours, the follow-up row must keep that wording
    (``late_text_matches`` accepts the fired-late line, built from the phrase file) and deliver it when quiet hours end."""
    _seed(world, minutes_ago=30)
    await _scan(world)
    world.db.conn.execute("UPDATE proactive_scheduled SET send_at = ? WHERE item_id = 'r1'",
                          ((datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    world.db.conn.commit()
    world_sender = _engine.fire_notification
    monkeypatch.setattr(_engine, "fire_notification", _REAL_FIRE)
    monkeypatch.setattr(_engine, "_is_in_quiet_hours", lambda *a, **k: True)
    real_serialised = scan._serialised
    monkeypatch.setattr(scan, "_serialised", lambda db, rid: real_serialised(db or world.db, rid))
    await world.due()
    assert world.deliveries == []                                        # deferred by quiet hours
    (waiting,) = world.db.conn.execute("SELECT message FROM proactive_scheduled WHERE item_id = 'r1' AND fired = 0").fetchall()
    assert waiting[0].startswith("This was due at ") and "take the bread out" in waiting[0]
    monkeypatch.setattr(_engine, "fire_notification", world_sender)      # quiet hours end
    await world.due()
    assert len(world.deliveries) == 1 and world.delivered[0][1].startswith("This was due at ")


def test_the_late_matcher_accepts_the_fired_late_lines_and_the_old_format_and_nothing_else():
    import voice_phrases
    for pid in ("reminder_late", "reminder_late_retry"):
        for due in ("9 PM", "9:30 AM yesterday", "9 PM on Monday"):
            assert scan.late_text_matches(voice_phrases.say(pid, "k", due=due, reminder="Call Dana"), "09:00", "Call Dana")
            assert not scan.late_text_matches(voice_phrases.say(pid, "k", due=due, reminder="Call Dana"), "09:00", "Dana")
    assert scan.late_text_matches(f"{scan.LATE_NOTE}09:00: Call Dana", "09:00", "Call Dana")        # a row stored by an earlier build
    assert not scan.late_text_matches("This was due at 9 PM: something else", "09:00", "Call Dana")


def test_a_renamed_reminders_old_title_never_survives_in_the_due_words():
    import proactive.triggers.reminders as rem
    import voice_phrases
    old = voice_phrases.say("reminder_late", "k", due="9 PM", reminder="Call: Dana")     # stored when the title was "Call: Dana"
    assert not scan.late_text_matches(old, "09:00", "Dana")                              # now renamed "Dana": the old "Call:" must not survive
    assert scan.late_text_matches(old, "09:00", "Call: Dana")
    now = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
    for due in (now, now - timedelta(days=1), now - timedelta(days=3), now.replace(hour=21, minute=30)):
        words = rem._due_words(due - timedelta(hours=1), now)                            # what the fire path really says
        for pid in ("reminder_late", "reminder_late_retry"):
            assert scan.late_text_matches(voice_phrases.say(pid, "k", due=words, reminder="Dana"), "09:00", "Dana"), words


@pytest.mark.asyncio
async def test_a_renamed_reminder_keeps_none_of_the_old_late_text(world):
    """The late wording is rebuilt from the CURRENT title and must equal it exactly: 'Call Dana' renamed to 'Dana' does not bring back 'Call'."""
    _seed(world, rid="r1", title="Dana", minutes_ago=5)
    hm = world.db.conn.execute("SELECT due_time FROM reminders WHERE id = 'r1'").fetchone()[0]
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    await scan.schedule_reminder_at(world.db, "r1", "user-a", later, message=f"{scan.LATE_NOTE}{hm}: Call Dana")
    await scan.schedule_reminder_at(world.db, "r1", "user-a", later, message=f"{scan.LATE_NOTE}{hm}: Dana")
    msgs = [r[0] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled WHERE item_id = 'r1' ORDER BY rowid").fetchall()]
    assert msgs[0] == "Dana"                                      # old text refused, the current title used
    assert msgs[-1] == f"{scan.LATE_NOTE}{hm}: Dana"             # an exact match is kept


@pytest.mark.asyncio
async def test_the_missed_notice_is_made_on_the_connection_the_recovery_holds(world, monkeypatch):
    """A one-connection pool: borrowing a second connection while the recovery holds the first would deadlock. The notice runs on the held one."""
    import notifications_store as ns

    def no_second_borrow():
        raise AssertionError("the notice borrowed a second connection")
    monkeypatch.setattr(ns, "_db", no_second_borrow)
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    assert len(_missed(world)) == 1
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'r1'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_unmarked_rows_behave_exactly_as_main(world, monkeypatch):
    """No marker = main: a past-due unmarked row is never fired or noticed, and an unmarked date-only row due today keeps main's
    two-minute fallback with the plain title (no late note, no notice), however late the default time is."""
    monkeypatch.setattr(scan, "_default_due_hm", lambda: (0, 5))
    now = scan.zoe_now()
    if now.hour == 0 and now.minute < 10:
        pytest.skip("too close to local midnight")
    _seed(world, rid="timed", title="timed old", minutes_ago=45, pending=0)
    world.db.conn.execute("INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted, schedule_pending) "
                          "VALUES ('dateonly', 'user-a', 'date only old', ?, NULL, 1, 0, 0, 0)", (now.date().isoformat(),))
    world.db.conn.commit()
    await _scan(world)
    await world.due()
    msgs = [m for _u, m in world.delivered]
    assert msgs == ["date only old"] and _missed(world) == []



@pytest.mark.asyncio
async def test_a_name_forgotten_before_the_recovery_means_no_notice(world, monkeypatch):
    """Order B: forgotten before the recovery starts: the store declines, nothing is written, the marker is cleared (a deliberate decline)."""
    import notifications_store as ns

    async def always(uid, text, conn=None):
        return True
    monkeypatch.setattr(ns, "_names_forgotten", always)
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    assert _missed(world) == []
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'r1'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_a_failed_notice_insert_rolls_back_to_a_savepoint_and_keeps_the_marker(world, monkeypatch):
    seen = []
    real, calls = world.db.execute, {"n": 0}

    def flaky(sql, params=()):
        seen.append(sql)
        if "INSERT INTO notifications" in sql:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("db down")
        return real(sql, params)
    monkeypatch.setattr(world.db, "execute", flaky)
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    assert any(q.startswith("SAVEPOINT") for q in seen) and any(q.startswith("ROLLBACK TO SAVEPOINT") for q in seen)
    assert world.db.conn.execute("SELECT schedule_pending FROM reminders WHERE id = 'r1'").fetchone()[0] == 1
    await _scan(world)
    assert len(_missed(world)) == 1


@pytest.mark.asyncio
async def test_the_late_wording_uses_the_household_clock_not_utc(world, monkeypatch):
    import zoneinfo
    monkeypatch.setattr(scan, "_ZOE_TZ", zoneinfo.ZoneInfo("Australia/Perth"))        # UTC+8
    _seed(world, minutes_ago=600, pending=1)
    world.db.conn.execute("UPDATE reminders SET due_time = NULL WHERE id = 'r1'")      # a date-only row: the clock time is derived
    world.db.conn.commit()
    run_at = datetime(2026, 12, 6, 1, 5, tzinfo=timezone.utc)                         # 09:05 in Perth
    row = {"id": "r1", "user_id": "user-a", "title": "take the bread out", "due_date": "2026-12-06", "due_time": None}
    await scan._recover_past_due(world.db, row, run_at, run_at + timedelta(minutes=30))
    # the recovery stamps its row with the pinned (past) clock, so the real clock would find it hours late: this test is about the
    # wording of the recovered text, not about lateness (test_reminder_late_catchup.py), so lateness is switched out of the fire
    import proactive.triggers.reminders as _rem
    monkeypatch.setattr(_rem, "_LATE_AFTER_S", 10 ** 9)
    await world.due()
    assert [m for _u, m in world.delivered] == [f"{scan.LATE_NOTE}09:05: take the bread out"]



@pytest.mark.asyncio
async def test_the_forgotten_ledger_is_read_on_the_held_connection(world, monkeypatch):
    """The forgotten-name check on the held path reads the ledger on the recovery's own connection, never a second borrowed one."""
    import memory_forgotten as mf
    asked = []

    async def borrowed(*a, **k):
        raise AssertionError("the ledger was read on a second connection")

    async def on_held(db, user_id):
        asked.append(db)
        return frozenset()
    monkeypatch.setattr(mf, "configured", lambda: True)
    monkeypatch.setattr(mf, "active_hashes", borrowed)
    monkeypatch.setattr(mf, "active_hashes_on", on_held)
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    assert len(_missed(world)) == 1 and asked and all(d is world.db for d in asked[:1])



@pytest.mark.asyncio
async def test_a_non_reminder_deferral_leaves_the_reminders_table_alone(world):
    """schedule_reminder for an item that is not a reminder (an issue id, 'board') writes no ``reminders`` statement; a reminder item does."""
    from proactive.triggers.reminders import schedule_reminder
    seen = []
    real = world.db.execute

    def spy(sql, params=()):
        seen.append(sql)
        return real(sql, params)
    world.db.execute = spy
    try:
        await schedule_reminder(user_id="user-a", message="digest", send_at=datetime.now(timezone.utc) + timedelta(hours=1), item_id="board")
    finally:
        world.db.execute = real
    assert not [q for q in seen if q.lstrip().upper().startswith(("UPDATE REMINDERS", "INSERT INTO REMINDERS", "DELETE FROM REMINDERS"))]


@pytest.mark.asyncio
async def test_the_missed_notice_carries_none_of_the_reminders_words(world):
    """Nothing of the reminder's words is stored in the notice (a time and a pointer; only the id in data), so forgetting a name
    leaves nothing in it to find or erase."""
    _seed(world, rid="n1", title="ring Dana about the lift", minutes_ago=60 * 24, pending=1)
    await _scan(world)
    (note,) = _missed(world)
    blob = " ".join(str(note[k]) for k in note.keys()).lower()
    for word in ("dana", "lift", "ring"):
        assert word not in blob
    assert note["message"].startswith("I missed a reminder at ") and "Open reminders" in note["message"]
    assert json.loads(note["data"]) == {"reminder_id": "n1"}


def _set_time(world, rid, raw):
    world.db.conn.execute("UPDATE reminders SET due_time = ? WHERE id = ?", (raw, rid))
    world.db.conn.commit()


@pytest.mark.asyncio
async def test_only_the_parsed_clock_time_ever_reaches_a_notice(world):
    """A stored time the parser rejects (legacy free text) is never copied into the notice or the late text."""
    _seed(world, rid="bad", title="plain title", minutes_ago=60 * 24, pending=1)
    _set_time(world, "bad", "after Dana's lunch")
    await _scan(world)
    (note,) = _missed(world)
    assert note["message"] == "I missed a reminder. Open reminders to see it."
    assert "dana" not in " ".join(str(note[k]) for k in note.keys()).lower()
    assert scan.late_text("after Dana's lunch", "plain title") == "I missed this reminder: plain title"
    assert scan.late_text("8:42 AM", "t") == "I missed this reminder at 08:42: t"        # a parsed value is shown normalised
    assert scan.notice_text("9:05 pm") == "I missed a reminder at 21:05. Open reminders to see it."


@pytest.mark.asyncio
async def test_quiet_hours_keep_the_late_wording_for_a_stored_12_hour_time(world, monkeypatch):
    _seed(world, minutes_ago=30)
    row = world.db.conn.execute("SELECT due_time FROM reminders WHERE id = 'r1'").fetchone()
    hh, mm = (int(x) for x in row[0].split(":"))
    _set_time(world, "r1", f"{hh % 12 or 12}:{mm:02d} {'AM' if hh < 12 else 'PM'}")            # e.g. "8:42 AM"
    await _scan(world)
    monkeypatch.setattr(_engine, "fire_notification", _REAL_FIRE)
    monkeypatch.setattr(_engine, "_is_in_quiet_hours", lambda *a, **k: True)
    real_serialised = scan._serialised
    monkeypatch.setattr(scan, "_serialised", lambda db, rid: real_serialised(db or world.db, rid))
    await world.due()
    rows = world.db.conn.execute("SELECT message, fired FROM proactive_scheduled WHERE item_id = 'r1' ORDER BY fired DESC").fetchall()
    assert [r[1] for r in rows] == [1, 0] and rows[1][0].startswith(scan.LATE_NOTE) and "take the bread out" in rows[1][0]


@pytest.mark.asyncio
async def test_a_member_erase_in_progress_drops_the_notice_without_waiting_for_the_erase_lock(world):
    """The notice is made on the held connection WITHOUT the erase lock (waiting for it there could deadlock against an erase that holds
    it while it waits for a connection): an erase in progress makes the store decline, and the recovery returns at once."""
    import asyncio
    import user_erase_gate as gate
    _seed(world, minutes_ago=60 * 24, pending=1)
    with gate.erase_span("user-a"):
        async with gate.erasing("user-a", bump=False):               # the erase LOCK is held, as a real erase holds it
            await asyncio.wait_for(_scan(world), timeout=5)           # a lock wait here would hang
    assert _missed(world) == []


@pytest.mark.asyncio
async def test_an_erase_generation_change_before_the_insert_drops_the_notice(world, monkeypatch):
    import notifications_store as ns
    import user_erase_gate as gate
    real = ns.create_with_reason

    async def erased_first(*a, **k):
        gate._generation["user-a"] = gate.generation("user-a") + 1      # an erase finished after the recovery began
        return await real(*a, **k)
    monkeypatch.setattr(ns, "create_with_reason", erased_first)
    _seed(world, minutes_ago=60 * 24, pending=1)
    await _scan(world)
    assert _missed(world) == []


@pytest.mark.asyncio
async def test_a_new_date_only_reminder_for_today_keeps_the_two_minute_fallback(world, monkeypatch):
    """A brand-new date-only reminder for today (default time already gone) carries the marker (every new row does) and must be
    scheduled two minutes ahead exactly as on main: no missed notice, no late note, one delivery of its plain title."""
    monkeypatch.setattr(scan, "_default_due_hm", lambda: (0, 5))
    now = scan.zoe_now()
    if now.hour == 0 and now.minute < 10:
        pytest.skip("too close to local midnight")
    world.db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES ('user-a', 'A', 'admin')")
    world.db.conn.execute("INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted, schedule_pending) "
                          "VALUES ('new', 'user-a', 'call mum', ?, NULL, 1, 0, 0, 1)", (now.date().isoformat(),))
    world.db.conn.commit()
    await _scan(world)
    assert len(world.db.unfired("new")) == 1 and _missed(world) == []
    await world.due()
    assert [m for _u, m in world.delivered] == ["call mum"]
