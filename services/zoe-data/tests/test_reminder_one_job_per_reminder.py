"""One reminder is one scheduled job: create + slow-loop scan + edit + snooze + delete.

Create schedules at once (``create_reminder_record`` -> ``schedule_due_reminder``) and the slow-loop
``ReminderScanTrigger`` runs ``schedule_due_reminder`` too. Two log lines in one second ("Scheduled
reminder <row id>" and "reminder_scan: scheduled reminder <reminder id>") looked like two jobs; they
are the inner and outer line of ONE call. This pins the real behaviour end to end on a real (sqlite)
table pair and a fake scheduler: every path leaves at most one live job per reminder, and a due time
fires exactly one delivery.
"""
from __future__ import annotations

import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import proactive.triggers.reminder_scan as scan
import proactive.triggers.reminders as rem
import reminder_service as svc
from models import ReminderCreate

pytestmark = pytest.mark.ci_safe

_ACTOR = {"user_id": "user-a", "role": "admin"}

_SCHEMA = """
CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT, title TEXT, description TEXT, reminder_type TEXT,
  category TEXT, priority TEXT, due_date TEXT, due_time TEXT, recurring_pattern TEXT, is_active INT, acknowledged INT,
  snoozed_until TEXT, visibility TEXT, deleted INT, schedule_generation INT DEFAULT 0, updated_at TEXT);
CREATE TABLE proactive_scheduled (id TEXT PRIMARY KEY, user_id TEXT, message TEXT, trigger_type TEXT, send_at TEXT,
  apscheduler_job_id TEXT, fired INT DEFAULT 0, item_id TEXT DEFAULT '', schedule_generation INT DEFAULT 0,
  claimed_at TEXT, attempts INT DEFAULT 0, last_error TEXT);
"""


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)

    def __await__(self):
        async def _me():
            return self
        return _me().__await__()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _Db:
    """db_compat's shape over sqlite: awaitable AND async-context cursors, ``NOW()`` understood."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)

    def execute(self, sql, params=()):
        cur = self.conn.execute(sql.replace("NOW()", "CURRENT_TIMESTAMP"), list(params))
        return _Cur(cur.fetchall() if cur.description else [])

    async def commit(self):
        self.conn.commit()

    def unfired(self, reminder_id):
        return self.conn.execute("SELECT id FROM proactive_scheduled WHERE item_id = ? AND fired = 0", [reminder_id]).fetchall()


class _World:
    def __init__(self, db):
        self.db = db
        self.jobs: dict[str, dict] = {}     # the scheduler: job id -> {run_at, kwargs}
        self.deliveries: list[str] = []     # fire_notification calls = what a panel would speak

    def register(self, func, run_at, job_id=None, kwargs=None):
        self.jobs[job_id] = {"run_at": run_at, "kwargs": dict(kwargs or {})}   # replace_existing semantics

    def cancel(self, job_id):
        from proactive.scheduler import CancelResult
        return CancelResult.REMOVED if self.jobs.pop(job_id, None) else CancelResult.ABSENT

    async def due(self):
        """Advance to the due time: every live job runs once, then leaves the scheduler (a date trigger)."""
        pending, self.jobs = self.jobs, {}
        for job in pending.values():
            await rem._fire_reminder(**job["kwargs"])


@pytest.fixture
def world(monkeypatch):
    db = _Db()
    w = _World(db)

    async def _noop(*_a, **_k):
        return None

    async def _run(fn, *a, **k):
        return fn(*a, **k)

    @contextlib.asynccontextmanager
    async def _compat():
        yield db

    async def _fire(**kw):
        w.deliveries.append(kw["pending_id"])
        db.conn.execute("UPDATE proactive_scheduled SET fired = 1 WHERE id = ?", [kw["pending_id"]])
        db.conn.commit()

    monkeypatch.setattr(svc, "require_feature_access", _noop)
    monkeypatch.setattr(svc.broadcaster, "broadcast", _noop)
    monkeypatch.setattr(svc, "_create_notification", _noop)
    monkeypatch.setattr(rem, "run_blocking", _run)
    monkeypatch.setattr(rem, "register_job", w.register)
    monkeypatch.setattr(rem, "cancel_job", w.cancel)
    monkeypatch.setattr(rem, "_get_compat_db", _compat)
    monkeypatch.setattr("proactive.engine.fire_notification", _fire)
    monkeypatch.setattr(svc, "stamps_now", lambda: None)            # kernel door off: the gate is a no-op
    return w


def _at(hours: float):
    when = scan.zoe_now() + timedelta(hours=hours)
    return when.date().isoformat(), when.strftime("%H:%M")


async def _create(w, hours=1.0):
    d, t = _at(hours)
    r = await svc.create_reminder_record(ReminderCreate(title="check the oven", due_date=d, due_time=t), user=_ACTOR, db=w.db)
    return r["id"]


async def _scan(w):
    await scan.ReminderScanTrigger().check(w.db)


@pytest.mark.asyncio
async def test_create_then_scan_is_one_job_and_one_delivery(world):
    rid = await _create(world)
    assert len(world.jobs) == 1                      # the create-time schedule
    await _scan(world)
    await _scan(world)                               # the slow loop, twice
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_edit_moves_the_one_job_and_the_old_time_never_fires(world):
    rid = await _create(world, 1.0)
    old_job = next(iter(world.jobs))
    d, t = _at(2.0)
    await svc.update_reminder_record(world.db, _ACTOR, rid, {"due_date": d, "due_time": t})
    await _scan(world)
    assert old_job not in world.jobs and len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_snooze_moves_the_one_job(world):
    rid = await _create(world)
    old_job = next(iter(world.jobs))
    await svc.snooze_reminder_record(world.db, _ACTOR, rid, 10)
    await _scan(world)                               # the scan skips a snoozed row
    assert old_job not in world.jobs and len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_delete_cancels_everything_and_nothing_fires(world):
    rid = await _create(world)
    await _scan(world)
    await svc.delete_reminder_record(world.db, _ACTOR, rid)
    await _scan(world)
    assert world.jobs == {} and world.db.unfired(rid) == []
    await world.due()
    assert world.deliveries == []


@pytest.mark.asyncio
async def test_the_two_log_lines_name_one_job_and_one_reminder(world, caplog):
    caplog.set_level("INFO")
    rid = await _create(world)
    text = "\n".join(r.getMessage() for r in caplog.records)
    job_row = next(iter(world.jobs)).removeprefix("reminder-")
    assert f"reminder {rid}" in text and job_row in text
    # the inner line carries BOTH ids, so it can be matched to the outer one
    inner = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Scheduled reminder"))
    assert job_row in inner and rid in inner


@pytest.mark.asyncio
async def test_negative_control_two_unguarded_schedules_do_double_fire(world):
    """The harness CAN see a double fire: bypass the idempotent entry and book twice."""
    rid = await _create(world)
    run_at = datetime.now(timezone.utc) + timedelta(hours=1)
    await rem.schedule_reminder(user_id="user-a", message="check the oven", send_at=run_at, item_id=rid)
    assert len(world.jobs) == 2
    await world.due()
    assert len(world.deliveries) == 2
