"""One reminder is one scheduled job: create + slow-loop scan + edit + snooze + delete.

Create schedules at once (``create_reminder_record`` -> ``schedule_due_reminder``) and the slow-loop
``ReminderScanTrigger`` runs ``schedule_due_reminder`` too. Two log lines in one second ("Scheduled
reminder <row id>" and "reminder_scan: scheduled reminder <reminder id>") looked like two jobs; they
are the inner and outer line of ONE call. This pins the real behaviour end to end on a real (sqlite)
table pair and a fake scheduler: every path leaves at most one live job per reminder, and a due time
fires exactly one delivery.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sqlite3
from datetime import datetime, timedelta, timezone

import db_compat
import pytest

import proactive.triggers.reminder_scan as scan
from proactive.engine import fire_notification as _real_fire_notification   # the world fixture swaps the module's for a recorder
import proactive.triggers.reminders as rem
import reminder_service as svc
from models import ReminderCreate

pytestmark = pytest.mark.ci_safe

_ACTOR = {"user_id": "user-a", "role": "admin"}

_SCHEMA = """
CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT);
CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT, title TEXT, description TEXT, reminder_type TEXT,
  category TEXT, priority TEXT, due_date TEXT, due_time TEXT, recurring_pattern TEXT, is_active INT, acknowledged INT,
  snoozed_until TEXT, visibility TEXT, deleted INT, schedule_generation INT DEFAULT 0, updated_at TEXT, schedule_pending INT NOT NULL DEFAULT 1);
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
            await asyncio.sleep(0)       # a real db yields here: this is what lets two callers interleave
            return self
        return _me().__await__()

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *_a):
        return False


class _Db:
    """db_compat's shape over sqlite: awaitable AND async-context cursors, ``NOW()`` understood."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.locks: dict = {}
        self.borrowed_in_txn = 0      # pooled connections taken while the locked transaction was open
        self.borrowed = 0             # ALL pooled connections taken (the post-commit step included)
        self.after_commit = None      # awaited once, right after a transaction commits: the gap before the job registration
        self.before_insert = None     # called once, right before the proactive_scheduled insert: between the re-read and the write

    _txn = contextvars.ContextVar("txn_locks", default=None)


    @property
    def in_txn(self) -> bool:
        """The CALLING task is inside a transaction (the one sqlite handle stands for two pooled connections here)."""
        return self._txn.get() is not None

    @contextlib.asynccontextmanager
    async def transaction(self):
        """asyncpg's: ``commit()`` inside is a no-op, the work lands at exit (or is rolled back on an error)."""
        held: list = []
        token = self._txn.set(held)
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
        finally:
            for lk in held:
                lk.release()
            self._txn.reset(token)
        if self.after_commit is not None:       # committed, lock released, the caller's connection still held
            hook, self.after_commit = self.after_commit, None
            await hook()

    def execute(self, sql, params=()):
        if "pg_advisory_xact_lock" in sql:
            return _LockCur(self, params[0])
        if self.before_insert is not None and "INSERT INTO proactive_scheduled" in sql:
            hook, self.before_insert = self.before_insert, None
            hook()
        cur = self.conn.execute(sql.replace("NOW()", "CURRENT_TIMESTAMP"), list(params))
        return _Cur(cur.fetchall() if cur.description else [])

    async def commit(self):
        if not self.in_txn:
            self.conn.commit()

    def unfired(self, reminder_id):
        return self.conn.execute("SELECT id FROM proactive_scheduled WHERE item_id = ? AND fired = 0", [reminder_id]).fetchall()


class _LockCur:
    """``SELECT pg_advisory_xact_lock(key)``: waits for the key, holds it until the surrounding transaction ends."""

    def __init__(self, db, key):
        self.db, self.key = db, key

    def __await__(self):
        async def _go():
            lk = self.db.locks.setdefault(self.key, asyncio.Lock())
            await lk.acquire()
            self.db._txn.get().append(lk)
            return _Cur([])
        return _go().__await__()


class _World:
    def __init__(self, db):
        self.db = db
        self.jobs: dict[str, dict] = {}     # the scheduler: job id -> {run_at, kwargs}
        self.on_register = None             # called once, just before the next job is added: the gap after the registration's own checks
        self.registrations = 0              # register_job calls (a re-arm of a job that exists would raise this)
        self.deliveries: list[str] = []     # fire_notification calls = what a panel would speak
        self.delivered: list[tuple] = []    # ... and WHO it was for and WHAT it said (read from the claimed row at fire time)

    @property
    def gap_hook(self):                     # awaited once, between the commit and the job registration
        return self.db.after_commit

    @gap_hook.setter
    def gap_hook(self, hook):
        self.db.after_commit = hook

    def register(self, func, run_at, job_id=None, kwargs=None):
        assert not self.db.in_txn, "a job was registered before its row was committed"
        if self.on_register is not None:          # a delete landing while the registration is in flight (after the callback's own checks)
            hook, self.on_register = self.on_register, None
            hook()
        self.registrations += 1
        self.jobs[job_id] = {"run_at": run_at, "kwargs": dict(kwargs or {})}   # replace_existing semantics

    def cancel(self, job_id):
        from proactive.scheduler import CancelResult
        return CancelResult.REMOVED if self.jobs.pop(job_id, None) else CancelResult.ABSENT

    async def due(self, now: datetime | None = None):
        """Advance the clock to ``now`` (default: far future = everything): every live job whose run_at <= now runs once and leaves
        the scheduler (a date trigger); a job not yet due stays registered."""
        now = now or datetime.now(timezone.utc) + timedelta(days=30)
        ready = {j: job for j, job in self.jobs.items() if job["run_at"] <= now}
        for j in ready:
            del self.jobs[j]
        for job in ready.values():
            await rem._fire_reminder(**job["kwargs"])


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(scan, "UNLOCKED_SHIM_FOR_TESTS", False)     # this file proves the lock: no shim
    monkeypatch.setattr(scan, "_REARM_AFTER", "")                   # the recovery pass's cursor starts at the beginning in every test
    db = _Db()
    w = _World(db)

    async def _noop(*_a, **_k):
        return None

    async def _run(fn, *a, **k):
        return fn(*a, **k)

    @contextlib.asynccontextmanager
    async def _pool():                  # db_compat.get_compat_db: a BORROWED pooled connection (here: the same sqlite handle)
        db.borrowed += 1
        if db.in_txn:
            db.borrowed_in_txn += 1
        yield db

    async def _fire(**kw):
        w.deliveries.append(kw["pending_id"])
        w.delivered.append((kw["user_id"], kw["message"]))
        db.conn.execute("UPDATE proactive_scheduled SET fired = 1 WHERE id = ?", [kw["pending_id"]])
        db.conn.commit()

    monkeypatch.setattr(svc, "require_feature_access", _noop)
    monkeypatch.setattr(svc.broadcaster, "broadcast", _noop)
    monkeypatch.setattr(svc, "_create_notification", _noop)
    monkeypatch.setattr(rem, "run_blocking", _run)
    monkeypatch.setattr(rem, "register_job", w.register)
    monkeypatch.setattr(rem, "cancel_job", w.cancel)
    monkeypatch.setattr("db_compat.get_compat_db", _pool)
    monkeypatch.setattr("proactive.scheduler.register_job", w.register)
    monkeypatch.setattr("proactive.scheduler.run_blocking", _run)
    monkeypatch.setattr("proactive.scheduler.job_exists", lambda jid: jid in w.jobs)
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


def _only_job(w):
    assert len(w.jobs) == 1, f"expected one live job, found {len(w.jobs)}"
    return next(iter(w.jobs.values()))["run_at"]


def _moved_to(w, rid, new_at, old_at):
    """The replacement job is booked at the NEW time (to the minute), not the old one, and it is the only one."""
    run_at = _only_job(w)
    assert abs(run_at - new_at) < timedelta(minutes=1), "the replacement is not at the new time"
    assert abs(run_at - old_at) > timedelta(minutes=5), "the replacement is still at the old time"
    assert len(w.db.unfired(rid)) == 1


@pytest.mark.asyncio
async def test_edit_moves_the_one_job_and_the_old_time_never_fires(world):
    rid = await _create(world, 1.0)
    old_at = _only_job(world)
    d, t = _at(2.0)
    new_at = scan.build_run_at(d, *scan._parse_due_time(t), datetime.now(timezone.utc))
    await svc.update_reminder_record(world.db, _ACTOR, rid, {"due_date": d, "due_time": t})
    await _scan(world)
    _moved_to(world, rid, new_at, old_at)
    await world.due(old_at + timedelta(minutes=1))          # the clock reaches the OLD time
    assert world.deliveries == []
    await world.due(new_at + timedelta(minutes=1))          # then the new one
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_a_replacement_booked_at_the_old_time_is_caught(world):
    rid = await _create(world, 1.0)
    old_at = _only_job(world)
    d, t = _at(2.0)
    new_at = scan.build_run_at(d, *scan._parse_due_time(t), datetime.now(timezone.utc))
    await svc.update_reminder_record(world.db, _ACTOR, rid, {"due_date": d, "due_time": t})
    next(iter(world.jobs.values()))["run_at"] = old_at       # the bug: the replacement lands at the old time
    with pytest.raises(AssertionError):
        _moved_to(world, rid, new_at, old_at)
    await world.due(old_at + timedelta(minutes=1))
    assert len(world.deliveries) == 1                        # and it WOULD have fired at the old time


@pytest.mark.asyncio
async def test_snooze_moves_the_one_job(world):
    rid = await _create(world, 1.0)
    old_at = _only_job(world)
    snooze_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    await svc.snooze_reminder_record(world.db, _ACTOR, rid, 10)
    await _scan(world)                                       # the scan skips a snoozed row
    _moved_to(world, rid, snooze_at, old_at)
    await world.due(snooze_at - timedelta(minutes=5))        # before the snooze ends: nothing
    assert world.deliveries == []
    await world.due(snooze_at + timedelta(minutes=1))        # the snooze ends: one
    assert len(world.deliveries) == 1
    await world.due(old_at + timedelta(minutes=1))           # the OLD time passes: nothing more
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


def _forget_jobs(w):
    """The reminder is due to be scheduled: no job, no unfired row (committed, so a later rollback cannot bring them back)."""
    w.jobs.clear()
    w.db.conn.execute("DELETE FROM proactive_scheduled")
    w.db.conn.commit()


async def _two_at_once(w, rid):
    row = w.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [rid]).fetchone()
    return await asyncio.gather(scan.schedule_due_reminder(w.db, row), scan.schedule_due_reminder(w.db, row))


@pytest.mark.asyncio
async def test_two_concurrent_schedules_for_one_reminder_make_one_job_and_one_delivery(world):
    rid = await _create(world)
    # forget the create-time job: the reminder is due to be scheduled, and two callers race to do it
    _forget_jobs(world)
    results = await _two_at_once(world, rid)
    assert sorted(r is not None for r in results) == [False, True]
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_without_the_lock_two_concurrent_schedules_double_book(world, monkeypatch):
    @contextlib.asynccontextmanager
    async def _no_lock(db, rid):
        yield db

    rid = await _create(world)
    _forget_jobs(world)
    monkeypatch.setattr(scan, "_serialised", _no_lock)
    await _two_at_once(world, rid)
    assert len(world.jobs) == 2 and len(world.db.unfired(rid)) == 2     # the race the lock closes
    await world.due()
    assert len(world.deliveries) == 2


@pytest.mark.asyncio
async def test_a_recurring_reminder_schedules_its_next_occurrence_after_the_last_one_fired(world):
    d, t = _at(1.0)
    r = await svc.create_reminder_record(
        ReminderCreate(title="water the plants", due_date=d, due_time=t, recurring_pattern="FREQ=DAILY"), user=_ACTOR, db=world.db)
    rid = r["id"]
    assert len(world.jobs) == 1
    await world.due()
    assert len(world.deliveries) == 1 and world.db.unfired(rid) == []   # fired=1: nothing unfired
    await _scan(world)
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1     # the next occurrence is booked


@pytest.mark.asyncio
async def test_the_locked_schedule_uses_the_one_connection_it_holds(world):
    rid = await _create(world)
    _forget_jobs(world)
    world.db.borrowed = world.db.borrowed_in_txn = 0
    await _two_at_once(world, rid)
    assert world.db.borrowed_in_txn == 0, "the locked section borrowed a second pooled connection"
    assert world.db.borrowed == 0, "the post-commit registration step borrowed a pooled connection while one was held"
    assert len(world.jobs) == 1


@pytest.mark.asyncio
async def test_negative_control_borrowing_a_second_connection_is_seen(world, monkeypatch):
    @contextlib.contextmanager
    def _not_on_the_callers_connection(_db):
        yield                                   # the old shape: schedule_reminder borrows its own connection

    rid = await _create(world)
    _forget_jobs(world)
    monkeypatch.setattr(rem, "on_connection", _not_on_the_callers_connection)
    await _two_at_once(world, rid)
    assert world.db.borrowed_in_txn > 0


@pytest.mark.asyncio
async def test_negative_control_a_post_commit_recheck_that_borrows_is_seen(world, monkeypatch):
    async def _borrowing_recheck(row_id):       # the old shape: the re-check borrows a pooled connection of its own
        async with db_compat.get_compat_db() as db:
            async with db.execute("SELECT 1 FROM proactive_scheduled WHERE id = ? AND fired = 0", (row_id,)) as cur:
                return await cur.fetchone() is not None

    rid = await _create(world)
    _forget_jobs(world)
    monkeypatch.setattr(rem, "_row_still_scheduled", _borrowing_recheck)
    world.db.borrowed = world.db.borrowed_in_txn = 0
    await _two_at_once(world, rid)
    assert world.db.borrowed_in_txn == 0 and world.db.borrowed > 0


@pytest.mark.asyncio
async def test_a_rolled_back_schedule_leaves_no_row_and_no_job(world, monkeypatch):
    rid = await _create(world)
    _forget_jobs(world)

    class _Boom:                                # fails AFTER the insert, still inside the locked transaction
        def info(self, *a, **k):
            raise RuntimeError("induced failure after the insert")

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setattr(scan, "log", _Boom())
    row = world.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [rid]).fetchone()
    with pytest.raises(RuntimeError):
        await scan.schedule_due_reminder(world.db, row)
    assert world.jobs == {} and world.db.unfired(rid) == []
    monkeypatch.undo()


class _BriefHandle:
    """pending_suggestions._BriefDb's shape: NO ``transaction``, no connection held; every statement borrows its own."""

    def __init__(self, db):
        self._db = db

    def execute(self, sql, params=()):
        return self._db.execute(sql, params)

    async def commit(self):
        return None


@pytest.fixture
def pool(world, monkeypatch):
    """db_pool's pool + wrapper doubles: ``acquire()`` lends the (one) sqlite handle and counts the loans."""
    loans = {"n": 0}

    class _Pool:                                         # db_pool's bounded borrow awaits ``acquire()`` and calls ``release``
        async def acquire(self):
            loans["n"] += 1
            return "conn"

        async def release(self, _conn):
            return None

    monkeypatch.setattr("db_pool.get_pool", lambda: _Pool())
    monkeypatch.setattr("db_pool.AsyncpgCompat", lambda _conn: world.db)
    return loans


async def _accept_suggestion_racing_a_scan(world):
    """A member accepts a suggested reminder: the row is written, then the after-commit step schedules through the
    connection-less handle, while the slow-loop scan passes over the same reminder."""
    after: list = []
    d, t = _at(1.0)
    made = await svc.create_reminder_record(ReminderCreate(title="check the oven", due_date=d, due_time=t), user=_ACTOR,
                                            db=world.db, after_commit=after)
    assert world.jobs == {}                              # nothing is scheduled before the commit step
    await asyncio.gather(*(later(_BriefHandle(world.db)) for later in after), _scan(world))
    return made["id"]


@pytest.mark.asyncio
async def test_an_accepted_suggestion_racing_the_scan_makes_one_job_and_one_delivery(world, pool):
    rid = await _accept_suggestion_racing_a_scan(world)
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    assert pool["n"] >= 1                                # the handle holds no connection, so the locked section borrowed ONE
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_the_old_unlocked_fallback_double_books_that_race(world, pool, monkeypatch):
    @contextlib.asynccontextmanager
    async def _silent_no_lock(db, rid):                  # the removed fallback: a handle without ``transaction`` ran unlocked
        yield db

    monkeypatch.setattr(scan, "_serialised", _silent_no_lock)
    rid = await _accept_suggestion_racing_a_scan(world)
    assert len(world.jobs) == 2 and len(world.db.unfired(rid)) == 2


@pytest.mark.asyncio
async def test_a_full_pool_fails_the_locked_borrow_with_pool_exhausted_instead_of_waiting(world, monkeypatch):
    """The locked section's borrow is db_pool's bounded one: with every connection out it raises PoolExhaustedError within the
    acquire timeout. An unbounded ``pool.acquire()`` here would hang this test (the control: it then fails on the outer timeout)."""
    import db_pool

    class _FullPool:
        async def acquire(self):
            await asyncio.Event().wait()                 # never: every connection is out

        async def release(self, _conn):
            return None

        def get_size(self):
            return 1

        def get_idle_size(self):
            return 0

    monkeypatch.setattr("db_pool.get_pool", lambda: _FullPool())
    monkeypatch.setenv("ZOE_DB_ACQUIRE_TIMEOUT_S", "0.05")
    rid = await _create(world)
    _forget_jobs(world)
    row = world.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [rid]).fetchone()
    with pytest.raises(db_pool.PoolExhaustedError):
        await asyncio.wait_for(scan.schedule_due_reminder(_BriefHandle(world.db), row), timeout=3)
    assert world.jobs == {}


@pytest.mark.asyncio
async def test_a_handle_with_no_connection_and_no_pool_is_an_error_not_an_unlocked_schedule(world, monkeypatch):
    def _no_pool():
        raise RuntimeError("db_pool not initialised")

    monkeypatch.setattr("db_pool.get_pool", _no_pool)
    rid = await _create(world)
    _forget_jobs(world)
    row = world.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [rid]).fetchone()
    with pytest.raises(RuntimeError):
        await scan.schedule_due_reminder(_BriefHandle(world.db), row)
    assert world.jobs == {} and world.db.unfired(rid) == []


# ── the gap between the commit and the job registration ──────────────────────────────────────────────────────────────────
class _Crash(BaseException):
    """The process dying: nothing after it runs."""


async def _due_unscheduled(world):
    rid = await _create(world)
    _forget_jobs(world)
    row = world.db.conn.execute("SELECT * FROM reminders WHERE id = ?", [rid]).fetchone()
    return rid, row


def _no_text(world):
    return "check the oven" not in repr(world.jobs)


@pytest.mark.asyncio
async def test_a_job_holds_ids_only_never_the_reminder_text(world):
    await _create(world)
    assert len(world.jobs) == 1 and _no_text(world)
    assert list(next(iter(world.jobs.values()))["kwargs"]) == ["pending_id"]
    await world.due()
    assert len(world.deliveries) == 1
    assert world.delivered == [("user-a", "check the oven")]      # the member and the text come from the claimed ROW (the job held only its id)


@pytest.mark.asyncio
async def test_a_delete_in_the_gap_leaves_no_job_and_no_text(world):
    rid, row = await _due_unscheduled(world)
    world.gap_hook = lambda: svc.delete_reminder_record(world.db, _ACTOR, rid)
    await scan.schedule_due_reminder(world.db, row)
    assert world.jobs == {} and world.db.unfired(rid) == [] and _no_text(world)
    await world.due()
    assert world.deliveries == []


@pytest.mark.asyncio
async def test_negative_control_without_the_recheck_a_gap_delete_leaves_a_job(world, monkeypatch):
    async def _blind(_row_id):
        return True

    async def _unchecked(*_a):                          # (the check after the registration would also remove this job: it is off too)
        return None

    monkeypatch.setattr(rem, "_row_still_scheduled", _blind)
    monkeypatch.setattr(rem, "_drop_job_if_unwanted", _unchecked)
    rid, row = await _due_unscheduled(world)
    world.gap_hook = lambda: svc.delete_reminder_record(world.db, _ACTOR, rid)
    await scan.schedule_due_reminder(world.db, row)
    assert len(world.jobs) == 1                         # the orphan the re-check prevents (id-only, so harmless once it fires)
    await world.due()
    assert world.deliveries == []                       # ...and its claim finds no row


@pytest.mark.asyncio
async def test_a_forget_in_the_gap_leaves_no_job_and_no_text(world):
    rid, row = await _due_unscheduled(world)

    async def forget():                                 # the member's erase removes the rows; it knows nothing of the scheduler
        world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])
        world.db.conn.execute("DELETE FROM reminders WHERE id = ?", [rid])
        world.db.conn.commit()

    world.gap_hook = forget
    await scan.schedule_due_reminder(world.db, row)
    assert world.jobs == {} and _no_text(world)
    await world.due()
    assert world.deliveries == []


@pytest.mark.asyncio
async def test_a_crash_in_the_gap_is_healed_by_the_next_scan(world):
    rid, row = await _due_unscheduled(world)

    async def crash():
        raise _Crash()

    world.gap_hook = crash
    with pytest.raises(_Crash):
        await scan.schedule_due_reminder(world.db, row)
    assert world.jobs == {} and len(world.db.unfired(rid)) == 1       # committed, never registered
    await _scan(world)                                                 # the slow loop heals it
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await _scan(world)
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_without_the_rearm_a_crash_loses_the_reminder(world, monkeypatch):
    async def _skip(_db, _rid, _owner):
        return None

    monkeypatch.setattr(scan, "_rearm_missing_jobs", _skip)
    rid, row = await _due_unscheduled(world)

    async def crash():
        raise _Crash()

    world.gap_hook = crash
    with pytest.raises(_Crash):
        await scan.schedule_due_reminder(world.db, row)
    await _scan(world)
    assert world.jobs == {}                                            # skipped for existing, forever
    await world.due()
    assert world.deliveries == []


@pytest.mark.asyncio
async def test_a_rearm_does_not_touch_a_job_that_exists(world):
    await _create(world)
    before = world.registrations
    await _scan(world)
    await _scan(world)
    assert world.registrations == before and len(world.jobs) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_a_blind_rearm_registers_again(world, monkeypatch):
    monkeypatch.setattr("proactive.scheduler.job_exists", lambda _jid: False)
    await _create(world)
    before = world.registrations
    await _scan(world)
    assert world.registrations == before + 1            # harmless here (same id, replaced), but the existence check is what stops it
    assert len(world.jobs) == 1


# ── a caller that waited for the lock must write what is true NOW, not the copy it read before waiting ───────────────────
async def _waiter_behind_a_held_lock(world, rid, row, change):
    """Hold the reminder's lock (a stand-in for another writer), start a scheduler call that must wait for it, let ``change``
    land while it waits (a forget / an edit), then release. Returns once the waiting call has finished."""
    key = f"reminder_sched|{rid}"
    lk = world.db.locks.setdefault(key, asyncio.Lock())
    await lk.acquire()
    waiter = asyncio.ensure_future(scan.schedule_due_reminder(world.db, row))
    for _ in range(20):
        await asyncio.sleep(0)                          # the waiter is now parked on the lock
    assert not waiter.done()
    change()
    world.db.conn.commit()
    lk.release()
    return await asyncio.wait_for(waiter, 5)


@pytest.mark.asyncio
async def test_a_forget_while_waiting_for_the_lock_writes_nothing(world):
    rid, row = await _due_unscheduled(world)
    row = dict(row)                                     # the copy read BEFORE the lock
    _forget_jobs(world)
    world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])

    def forget():
        world.db.conn.execute("DELETE FROM reminders WHERE id = ?", [rid])

    assert await _waiter_behind_a_held_lock(world, rid, row, forget) is None
    assert world.jobs == {}
    rows = world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()
    assert not [r for r in rows if "check the oven" in (r["message"] or "")] and rows == []


@pytest.mark.asyncio
async def test_a_title_changed_while_waiting_for_the_lock_schedules_the_new_title(world):
    rid, row = await _due_unscheduled(world)
    row = dict(row)
    _forget_jobs(world)
    world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])

    def edit():
        world.db.conn.execute("UPDATE reminders SET title = 'water the plants' WHERE id = ?", [rid])

    assert await _waiter_behind_a_held_lock(world, rid, row, edit) == rid
    msgs = [r["message"] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()]
    assert msgs == ["water the plants"] and "check the oven" not in repr(msgs)
    assert len(world.jobs) == 1


@pytest.mark.asyncio
async def test_a_reminder_no_longer_the_callers_while_waiting_writes_nothing(world):
    rid, row = await _due_unscheduled(world)
    row = dict(row)
    _forget_jobs(world)
    world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])

    def reassign():
        world.db.conn.execute("UPDATE reminders SET user_id = 'user-b' WHERE id = ?", [rid])

    assert await _waiter_behind_a_held_lock(world, rid, row, reassign) is None
    assert world.jobs == {} and world.db.conn.execute("SELECT 1 FROM proactive_scheduled").fetchall() == []


# ── the snooze door: the same rule (re-read inside the lock) ──────────────────────────────────────────────────────────────
def _snoozed_reminder(world, hours=2):
    when = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)
    world.db.conn.execute(
        "INSERT INTO reminders (id, user_id, title, due_date, due_time, is_active, acknowledged, deleted, snoozed_until) "
        "VALUES ('rem-snz', 'user-a', 'check the oven', NULL, NULL, 1, 0, 0, ?)", [when.strftime("%Y-%m-%dT%H:%M:%SZ")])
    world.db.conn.commit()
    return when


async def _snooze_waiting(world, change):
    lk = world.db.locks.setdefault("reminder_sched|rem-snz", asyncio.Lock())
    await lk.acquire()
    waiter = asyncio.ensure_future(svc._reschedule_reminder_due_safe(world.db, "rem-snz"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not waiter.done()
    change()
    world.db.conn.commit()
    lk.release()
    await asyncio.wait_for(waiter, 5)


@pytest.mark.asyncio
async def test_a_snooze_of_a_live_reminder_schedules_one_job_at_the_snoozed_time_with_the_current_title(world):
    when = _snoozed_reminder(world)
    await svc._reschedule_reminder_due_safe(world.db, "rem-snz")
    assert _only_job(world) == when
    assert [r["message"] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()] == ["check the oven"]
    assert world.db.borrowed_in_txn == 0


@pytest.mark.asyncio
async def test_a_title_changed_while_the_snooze_waits_schedules_the_new_title(world):
    _snoozed_reminder(world)
    await _snooze_waiting(world, lambda: world.db.conn.execute("UPDATE reminders SET title = 'water the plants' WHERE id = 'rem-snz'"))
    assert [r["message"] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()] == ["water the plants"]
    assert len(world.jobs) == 1


@pytest.mark.asyncio
async def test_a_forget_while_the_snooze_waits_writes_nothing_and_registers_no_job(world):
    _snoozed_reminder(world)
    await _snooze_waiting(world, lambda: world.db.conn.execute("DELETE FROM reminders WHERE id = 'rem-snz'"))
    assert world.jobs == {} and world.db.conn.execute("SELECT 1 FROM proactive_scheduled").fetchall() == []


@pytest.mark.asyncio
async def test_negative_control_a_snooze_that_trusts_its_stale_read_brings_the_forgotten_text_back(world, monkeypatch):
    async def _stale(_db, stale, _now, *, snoozed=False):    # the old shape: believe the copy read before the lock
        return {"id": stale["id"], "user_id": stale["user_id"], "title": "check the oven",
                "snoozed_until": _snoozed_at.strftime("%Y-%m-%dT%H:%M:%SZ")}

    _snoozed_at = _snoozed_reminder(world)
    monkeypatch.setattr(rem, "_GUARD_REMINDER", _GuardOff())     # (the guarded insert would catch a stale read on its own)
    monkeypatch.setattr(scan, "_current_row", _stale)
    await _snooze_waiting(world, lambda: world.db.conn.execute("DELETE FROM reminders WHERE id = 'rem-snz'"))
    assert [r["message"] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()] == ["check the oven"]


# ── a forget that lands BETWEEN the in-lock re-read and the insert ────────────────────────────────────────────────────────
class _GuardOff:                       # the guarded insert switched off: the old, unconditional insert
    def get(self):
        return False

    def set(self, _v):
        return None

    def reset(self, _t):
        return None


def _forget_now(world, rid):
    def hook():
        world.db.conn.execute("DELETE FROM reminders WHERE id = ?", [rid])
    return hook


def _stored_text(world):
    return [r["message"] for r in world.db.conn.execute("SELECT message FROM proactive_scheduled").fetchall()]


@pytest.mark.asyncio
async def test_a_forget_between_the_reread_and_the_insert_leaves_no_row_and_no_job(world):
    rid, row = await _due_unscheduled(world)
    row = dict(row)
    _forget_jobs(world)
    world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])
    world.db.before_insert = _forget_now(world, rid)
    assert await scan.schedule_due_reminder(world.db, row) is None
    assert world.jobs == {} and _stored_text(world) == []


@pytest.mark.asyncio
async def test_negative_control_an_unguarded_insert_restores_the_forgotten_text(world, monkeypatch):
    monkeypatch.setattr(rem, "_GUARD_REMINDER", _GuardOff())
    rid, row = await _due_unscheduled(world)
    row = dict(row)
    _forget_jobs(world)
    world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])
    world.db.before_insert = _forget_now(world, rid)
    await scan.schedule_due_reminder(world.db, row)
    assert _stored_text(world) == ["check the oven"]             # the forgotten text, back in the table


@pytest.mark.asyncio
async def test_a_forget_between_the_reread_and_the_insert_of_a_snooze_leaves_no_row_and_no_job(world):
    _snoozed_reminder(world)
    world.db.before_insert = _forget_now(world, "rem-snz")
    assert await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a") is None
    assert world.jobs == {} and _stored_text(world) == []


# ── a snooze replaces what is scheduled: one row, one job ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_two_snoozes_at_once_make_one_row_and_one_job(world):
    _snoozed_reminder(world)
    await asyncio.gather(scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a"),
                         scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a"))
    assert len(world.db.unfired("rem-snz")) == 1 and len(world.jobs) == 1
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_a_second_snooze_to_a_new_time_replaces_the_first(world):
    first = _snoozed_reminder(world, hours=2)
    await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    later = first + timedelta(hours=3)
    world.db.conn.execute("UPDATE reminders SET snoozed_until = ? WHERE id = 'rem-snz'", [later.strftime("%Y-%m-%dT%H:%M:%SZ")])
    world.db.conn.commit()
    await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    assert len(world.db.unfired("rem-snz")) == 1 and _only_job(world) == later
    await world.due(first + timedelta(hours=1))
    assert world.deliveries == []                       # the old time never fires
    await world.due()
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_negative_control_without_the_replace_two_snoozes_book_two_jobs(world, monkeypatch):
    async def _keep(_rid, _owner):
        return None

    monkeypatch.setattr(rem, "replace_unfired_rows", _keep)
    _snoozed_reminder(world)
    await asyncio.gather(scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a"),
                         scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a"))
    assert len(world.db.unfired("rem-snz")) == 2 and len(world.jobs) == 2


# ── the REAL snooze action (reminder_service.snooze_reminder_record), not only the scan helpers ─────────────────────────────
async def _direct_snooze_schedule(_db, reminder_id, user_id, *, write=None, report=None, unlocked_row=None):
    """The old shape: the snooze's writes committed, then ``schedule_reminder`` called straight from the title read before any lock."""
    for step in write or ():
        await (step(_db) if callable(step) else _db.execute(*step))
    _db.conn.commit()
    at = datetime.fromisoformat(unlocked_row["snoozed_until"].replace("Z", "+00:00"))
    await rem.schedule_reminder(user_id=user_id, message=unlocked_row["title"], send_at=at, item_id=reminder_id)


def _live_reminder(world):
    world.db.conn.execute(
        "INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) "
        "VALUES ('rem-snz', 'user-a', 'check the oven', 1, 0, 0)")
    world.db.conn.commit()


@pytest.mark.asyncio
async def test_a_delete_after_the_snooze_commit_leaves_no_row_with_the_title_and_no_job(world):
    _live_reminder(world)
    world.db.before_insert = lambda: world.db.conn.execute("UPDATE reminders SET deleted = 1 WHERE id = 'rem-snz'")
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30)
    assert world.jobs == {} and _stored_text(world) == []


@pytest.mark.asyncio
async def test_negative_control_a_direct_schedule_after_the_snooze_commit_restores_the_text(world, monkeypatch):
    monkeypatch.setattr(scan, "schedule_snoozed_reminder", _direct_snooze_schedule)
    monkeypatch.setattr(rem, "_GUARD_REMINDER", _GuardOff())
    _live_reminder(world)
    world.db.before_insert = lambda: world.db.conn.execute("UPDATE reminders SET deleted = 1 WHERE id = 'rem-snz'")   # between the commit and the insert
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30)
    assert _stored_text(world) == ["check the oven"]                                         # ...and the unguarded insert wrote the text back


@pytest.mark.asyncio
async def test_two_concurrent_real_snoozes_leave_one_row_and_one_job(world):
    _live_reminder(world)
    await asyncio.gather(svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30),
                         svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 45))
    assert len(world.db.unfired("rem-snz")) == 1 and len(world.jobs) == 1


@pytest.mark.asyncio
async def test_negative_control_two_concurrent_direct_snoozes_double_book(world, monkeypatch):
    monkeypatch.setattr(scan, "schedule_snoozed_reminder", _direct_snooze_schedule)
    _live_reminder(world)
    await asyncio.gather(svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30),
                         svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 45))
    assert len(world.db.unfired("rem-snz")) == 2 and len(world.jobs) == 2


# ── a failed insert leaves the ORIGINAL job: jobs change only after the commit ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_a_failed_insert_leaves_the_original_row_and_job(world):
    first = _snoozed_reminder(world, hours=2)
    await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    (original,) = world.jobs
    world.db.conn.execute("UPDATE reminders SET snoozed_until = ? WHERE id = 'rem-snz'",
                          [(first + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")])
    world.db.conn.commit()

    def boom():
        raise RuntimeError("induced failure of the insert")

    world.db.before_insert = boom
    with pytest.raises(RuntimeError):
        await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    assert list(world.jobs) == [original] and len(world.db.unfired("rem-snz")) == 1 and _only_job(world) == first


@pytest.mark.asyncio
async def test_negative_control_cancelling_inside_the_transaction_loses_the_original_job(world, monkeypatch):
    async def _eager(item_id, owner):                      # the old shape: the job is cancelled while the transaction is still open
        async with rem._get_compat_db() as db:
            async with db.execute("SELECT id, apscheduler_job_id FROM proactive_scheduled WHERE item_id = ? AND fired = 0 AND user_id = ?",
                                  (item_id, owner)) as cur:
                old = await cur.fetchall()
            for r in old:
                await db.execute("DELETE FROM proactive_scheduled WHERE id = ?", (r["id"],))
                world.cancel(r["apscheduler_job_id"])

    monkeypatch.setattr(rem, "replace_unfired_rows", _eager)
    first = _snoozed_reminder(world, hours=2)
    await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    world.db.conn.execute("UPDATE reminders SET snoozed_until = ? WHERE id = 'rem-snz'",
                          [(first + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")])
    world.db.conn.commit()

    def boom():
        raise RuntimeError("induced failure of the insert")

    world.db.before_insert = boom
    with pytest.raises(RuntimeError):
        await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    assert world.jobs == {}                         # the row came back (rolled back), the job did not


# ── engine.fire_notification's quiet-hours deferral: ONLY a reminder notification takes the locked path ──────────────────────
@pytest.fixture
def quiet(world, monkeypatch):
    import proactive.engine as engine
    monkeypatch.setattr(engine, "_is_in_quiet_hours", lambda: True)
    monkeypatch.setattr(engine, "_get_compat_db", db_compat.get_compat_db)      # the engine bound the real one at import; the world's lends the double
    return type("Q", (), {"fire_notification": staticmethod(_real_fire_notification)})


def _deferred_rows(world, item_id):
    return world.db.conn.execute("SELECT message, item_id, apscheduler_job_id FROM proactive_scheduled WHERE item_id = ?",
                                 [item_id]).fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger,item", [("needs_human_review", "issue-42"), ("needs_human_review", "board"),
                                          ("morning_checkin", "morning_checkin_manual"), ("evening_windown", "evening-digest")])
async def test_a_non_reminder_notification_in_quiet_hours_is_deferred_exactly_as_on_main(world, quiet, trigger, item):
    await quiet.fire_notification(user_id="user-a", message="needs a look", trigger_type=trigger, item_id=item)
    (row,) = _deferred_rows(world, item)                         # a row, carrying the message, for the end of quiet hours...
    assert row["message"] == "needs a look" and len(world.jobs) == 1 and row["apscheduler_job_id"] in world.jobs   # ...and its job


def _quiet_reminder(world, title="check the oven"):
    world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) "
                          "VALUES ('rem-q', 'user-a', ?, 1, 0, 0)", [title])
    world.db.conn.execute("INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, apscheduler_job_id, fired, item_id) "
                          "VALUES ('old-1', 'user-a', 'stale words', 'reminder', '2026-01-01T00:00:00Z', 'reminder-old-1', 0, 'rem-q')")
    world.db.conn.commit()


@pytest.mark.asyncio
async def test_a_reminder_notification_in_quiet_hours_takes_the_locked_path_on_one_connection(world, quiet, pool):
    _quiet_reminder(world)
    await quiet.fire_notification(user_id="user-a", message="stale words", trigger_type="reminder", item_id="rem-q", pending_id="old-1")
    new = [r for r in _deferred_rows(world, "rem-q") if r["apscheduler_job_id"] != "reminder-old-1"]
    assert [r["message"] for r in new] == ["check the oven"]           # the row's title NOW (re-read inside the lock), not the claimed copy
    assert len(world.jobs) == 1
    assert pool["n"] == 1                                              # ONE pooled connection borrowed for the locked section (the caller held none)
    assert world.db.borrowed_in_txn == 0                               # and nothing else borrowed while it was held
    assert world.db.conn.execute("SELECT fired FROM proactive_scheduled WHERE id = 'old-1'").fetchone()["fired"] == 1


@pytest.mark.asyncio
async def test_a_reminder_deleted_meanwhile_schedules_nothing_in_quiet_hours(world, quiet, pool):
    _quiet_reminder(world)
    world.db.conn.execute("UPDATE reminders SET deleted = 1 WHERE id = 'rem-q'")
    world.db.conn.commit()
    await quiet.fire_notification(user_id="user-a", message="stale words", trigger_type="reminder", item_id="rem-q", pending_id="old-1")
    assert [r["apscheduler_job_id"] for r in _deferred_rows(world, "rem-q")] == ["reminder-old-1"] and world.jobs == {}
    assert world.db.conn.execute("SELECT fired FROM proactive_scheduled WHERE id = 'old-1'").fetchone()["fired"] == 1   # consumed, nothing left


@pytest.mark.asyncio
async def test_negative_control_a_reminder_followup_that_borrows_again_is_seen(world, quiet, pool, monkeypatch):
    @contextlib.contextmanager
    def _no_hold(_db):
        yield                                       # the old shape: the locked section's reads borrow a second pooled connection
    monkeypatch.setattr(rem, "on_connection", _no_hold)
    _quiet_reminder(world)
    await quiet.fire_notification(user_id="user-a", message="stale words", trigger_type="reminder", item_id="rem-q", pending_id="old-1")
    assert world.db.borrowed_in_txn > 0


# ── the snooze action does not cancel up front: a failed insert leaves the ORIGINAL row and job ────────────────────────────
async def _snoozed_once(world):
    _live_reminder(world)
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30)
    (original,) = world.jobs
    return original


def _fail_the_insert(world):
    def boom():
        raise RuntimeError("induced failure of the insert")

    world.db.before_insert = boom


def _state(world):
    r = world.db.conn.execute("SELECT snoozed_until, schedule_generation FROM reminders WHERE id = 'rem-snz'").fetchone()
    return r["snoozed_until"], r["schedule_generation"]


@pytest.mark.asyncio
async def test_a_failed_insert_in_the_real_snooze_fails_loudly_and_leaves_the_reminder_exactly_as_it_was(world):
    from fastapi import HTTPException

    original = await _snoozed_once(world)
    before = _state(world)
    _fail_the_insert(world)
    with pytest.raises(HTTPException) as err:                                       # the caller is told it FAILED, not given a snooze
        await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 45)
    assert err.value.status_code == 503 and "unchanged" in err.value.detail
    assert _state(world) == before                                                  # not re-snoozed, generation unchanged (rolled back)
    assert list(world.jobs) == [original]
    rows = world.db.conn.execute("SELECT apscheduler_job_id FROM proactive_scheduled WHERE item_id = 'rem-snz' AND fired = 0").fetchall()
    assert [r["apscheduler_job_id"] for r in rows] == [original]
    await world.due()                                                               # the KEPT job fires: it is still current
    assert len(world.deliveries) == 1


@pytest.mark.asyncio
async def test_a_successful_snooze_voids_an_old_job_that_was_already_claimed(world, monkeypatch):
    """The property an early generation bump protected: a job the scheduler has ALREADY claimed (so a cancel cannot stop it) still finds
    a newer generation and voids itself. The bump now commits WITH the replacement, so this holds from the moment the snooze is visible."""
    await _snoozed_once(world)
    real = rem._reminder_job_superseded

    async def _snooze_lands_after_the_claim(item_id, generation):
        monkeypatch.setattr(rem, "_reminder_job_superseded", real)
        await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 90)           # the member snoozes again while it is being fired
        return await real(item_id, generation)

    monkeypatch.setattr(rem, "_reminder_job_superseded", _snooze_lands_after_the_claim)
    await world.due(datetime.now(timezone.utc) + timedelta(days=30))                  # the old job runs: claimed, then checked
    assert world.deliveries == []                                                     # voided: nothing delivered at the old time


@pytest.mark.asyncio
async def test_a_snooze_of_a_done_reminder_removes_the_old_row_and_job(world):
    await _snoozed_once(world)
    world.db.conn.execute("UPDATE reminders SET acknowledged = 1 WHERE id = 'rem-snz'")
    world.db.conn.commit()
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30)
    assert world.jobs == {} and world.db.unfired("rem-snz") == []


@pytest.mark.asyncio
async def test_a_snooze_into_the_past_removes_the_old_row_and_job(world):
    await _snoozed_once(world)
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", -10)
    assert world.jobs == {} and world.db.unfired("rem-snz") == []


# ── the job-store registration fails AFTER the commit: the committed row stays and the scan re-arms it ───────────────────────
def _registration_fails(monkeypatch):
    def _down(**_k):
        raise RuntimeError("job store unavailable")

    monkeypatch.setattr(rem, "register_job", _down)


@pytest.mark.asyncio
async def test_a_failed_snooze_leaves_the_kept_job_delivering(world):
    from fastapi import HTTPException

    await _snoozed_once(world)
    _fail_the_insert(world)
    with pytest.raises(HTTPException):
        await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 45)
    await world.due()                                          # the job that was kept fires...
    assert world.delivered == [("user-a", "check the oven")]   # ...and DELIVERS (it is not superseded by a bump that was rolled back)


@pytest.mark.asyncio
async def test_a_registration_failure_after_the_snoozes_commit_is_a_success_and_the_scan_rearms_it(world, monkeypatch):
    await _snoozed_once(world)
    _registration_fails(monkeypatch)
    result = await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 45)           # the snooze HAPPENED: success, not "unchanged"
    assert result["id"] == "rem-snz" and result["scheduling_pending"] is True
    assert len(world.db.unfired("rem-snz")) == 1 and world.jobs == {}                    # the replacement row stays; no job yet
    assert _state(world)[0] == result["snoozed_until"]
    monkeypatch.setattr(rem, "register_job", world.register)
    await _scan(world)                                                                   # the real scan pass re-arms it
    assert len(world.jobs) == 1 and len(world.db.unfired("rem-snz")) == 1
    await world.due()
    assert world.delivered == [("user-a", "check the oven")]                             # once, with the current title


@pytest.mark.asyncio
async def test_a_registration_failure_after_the_due_schedules_commit_leaves_the_row_and_the_scan_rearms_it(world, monkeypatch):
    rid, row = await _due_unscheduled(world)
    _registration_fails(monkeypatch)
    assert await scan.schedule_due_reminder(world.db, row) == rid
    assert len(world.db.unfired(rid)) == 1 and world.jobs == {}
    monkeypatch.setattr(rem, "register_job", world.register)
    await _scan(world)
    assert len(world.jobs) == 1 and len(world.db.unfired(rid)) == 1
    await world.due()
    assert world.delivered == [("user-a", "check the oven")]


# ── the scan's recovery pass re-arms ONLY a live reminder's own committed row ───────────────────────────────────────────────
def _orphan_row(world, row_id, item_id, send_at, user="user-a"):
    world.db.conn.execute(
        "INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, apscheduler_job_id, fired, item_id) "
        "VALUES (?, ?, 'x', 'reminder', ?, ?, 0, ?)", [row_id, user, send_at, f"reminder-{row_id}", item_id])
    world.db.conn.commit()


def _live_bare_reminder(world, rid="rem-bare", owner="user-a"):
    world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) "
                          "VALUES (?, ?, 'check the oven', 1, 0, 0)", [rid, owner])
    world.db.conn.commit()


def _iso(hours):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.asyncio
async def test_the_recovery_pass_rearms_a_reminders_row_but_never_a_non_reminders_deferral(world):
    for n, item in enumerate(("issue-42", "board", "morning_checkin_manual")):          # quiet-hours deferrals of non-reminders
        _orphan_row(world, f"nr-{n}", item, _iso(5))
    _live_bare_reminder(world)
    _orphan_row(world, "rm-1", "rem-bare", _iso(5))
    _orphan_row(world, "col-1", "rem-bare", _iso(5), user="user-b")                       # an id that collides, under ANOTHER owner
    await _scan(world)
    assert set(world.jobs) == {"reminder-rm-1"}                                           # only the live reminder's own row


@pytest.mark.asyncio
async def test_a_reminders_row_whose_send_at_has_passed_is_armed_once_and_not_again(world):
    _live_bare_reminder(world)
    _orphan_row(world, "late-1", "rem-bare", _iso(-0.01))                                 # unfired, no job, send_at just passed (36 s: still "on time", so the message is unprefixed)
    await _scan(world)
    assert set(world.jobs) == {"reminder-late-1"}                                         # armed (it fires at once), not skipped
    await world.due()
    ((_u, said),) = world.delivered
    assert _u == "user-a" and said.startswith("This was due at ") and said.endswith(": x") and len(world.deliveries) == 1   # delivered once, said late
    before = world.registrations
    await _scan(world)                                                                    # the next pass: the row is fired
    assert world.registrations == before and world.jobs == {}


@pytest.mark.asyncio
async def test_a_reminders_row_mid_delivery_is_not_armed_a_second_time(world):
    _live_bare_reminder(world)
    _orphan_row(world, "busy-1", "rem-bare", _iso(-1))
    world.db.conn.execute("UPDATE proactive_scheduled SET claimed_at = ? WHERE id = 'busy-1'", [_iso(0)])    # claimed just now
    world.db.conn.commit()
    await _scan(world)
    assert world.jobs == {}


# ── EVERY waiting row is checked: no starvation behind a prefix of healthy ones ────────────────────────────────────────────
def _many_rows(world, count=61, healthy=60):
    """``count`` live reminders, each with one unfired row; the first ``healthy`` rows have a job, the rest (placed LAST in key order) not."""
    for n in range(count):
        rid, row = f"rem-{n:03d}", f"row-{n:03d}"
        world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) VALUES (?, 'user-a', 't', 1, 0, 0)", [rid])
        world.db.conn.execute(
            "INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, apscheduler_job_id, fired, item_id) "
            "VALUES (?, 'user-a', 'x', 'reminder', ?, ?, 0, ?)", [row, _iso(5), f"reminder-{row}", rid])
        if n < healthy:
            world.jobs[f"reminder-{row}"] = {"run_at": datetime.now(timezone.utc) + timedelta(hours=5), "kwargs": {"pending_id": row}}
    world.db.conn.commit()


@pytest.mark.asyncio
async def test_a_missing_job_after_sixty_healthy_rows_is_armed_within_two_passes_and_healthy_rows_are_left_alone(world):
    _many_rows(world)
    before = world.registrations
    passes = 0
    while "reminder-row-060" not in world.jobs and passes < 5:
        await _scan(world)
        passes += 1
    assert 1 <= passes <= 2 and "reminder-row-060" in world.jobs
    assert world.registrations == before + 1                                  # ONLY the missing one was registered


@pytest.mark.asyncio
async def test_the_cursor_carries_a_small_budget_across_passes_until_every_row_has_been_checked(world, monkeypatch):
    monkeypatch.setattr(scan, "_REARM_PAGE", 10)
    monkeypatch.setattr(scan, "_REARM_BUDGET", 20)
    _many_rows(world)
    passes = 0
    while "reminder-row-060" not in world.jobs and passes < 6:
        await _scan(world)
        passes += 1
    assert passes <= 4                                                        # ceil(61 / 20)


@pytest.mark.asyncio
async def test_negative_control_a_plain_limit_never_reaches_the_row_behind_the_prefix(world, monkeypatch):
    monkeypatch.setattr(scan, "_REARM_PAGE", 50)
    monkeypatch.setattr(scan, "_REARM_BUDGET", 50)
    _many_rows(world)
    for _ in range(4):
        scan._REARM_AFTER = ""                                                # no cursor carried: the old plain LIMIT
        await _scan(world)
    assert "reminder-row-060" not in world.jobs                               # starved, however many passes


# ── every re-arm and replace is scoped to ITS member ────────────────────────────────────────────────────────────────────────
def _two_members_one_item(world):
    _live_bare_reminder(world, "rem-x", "user-a")
    _orphan_row(world, "a-row", "rem-x", _iso(5), user="user-a")
    _orphan_row(world, "b-row", "rem-x", _iso(5), user="user-b")                # the same item id under ANOTHER member


@pytest.mark.asyncio
async def test_the_due_path_rearms_only_its_own_members_row(world):
    _two_members_one_item(world)
    row = world.db.conn.execute("SELECT * FROM reminders WHERE id = 'rem-x'").fetchone()
    assert await scan.schedule_due_reminder(world.db, row) is None            # A's row exists: idempotent, re-armed, not duplicated
    assert set(world.jobs) == {"reminder-a-row"}                              # B's row is not A's to arm


@pytest.mark.asyncio
async def test_a_snooze_replaces_only_its_own_members_rows(world):
    _snoozed_reminder(world)                                                  # rem-snz, owned by user-a
    _orphan_row(world, "a-old", "rem-snz", _iso(9), user="user-a")
    _orphan_row(world, "b-old", "rem-snz", _iso(9), user="user-b")            # another member's row under the same item id
    await scan.schedule_snoozed_reminder(world.db, "rem-snz", "user-a")
    left = {r["id"] for r in world.db.conn.execute("SELECT id FROM proactive_scheduled WHERE item_id = 'rem-snz'").fetchall()}
    assert "b-old" in left and "a-old" not in left


@pytest.mark.asyncio
async def test_the_recovery_pass_borrows_nothing_while_it_holds_the_scans_connection(world):
    _live_bare_reminder(world)
    _orphan_row(world, "rm-1", "rem-bare", _iso(5))                      # a committed row of a live reminder: no job, not listed by the scan
    await _scan(world)
    assert set(world.jobs) == {"reminder-rm-1"}                          # it was re-armed...
    assert world.db.borrowed == 0 and world.db.borrowed_in_txn == 0      # ...on the connection the scan already held


# ── the pass re-checks the reminder INSIDE the lock; a short final page wraps ─────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_a_reminder_deleted_between_the_page_query_and_the_lock_is_not_rearmed(world):
    _live_bare_reminder(world)
    _orphan_row(world, "rm-1", "rem-bare", _iso(5))                      # committed, no job, listed by the page query
    lk = world.db.locks.setdefault("reminder_sched|rem-bare", asyncio.Lock())
    await lk.acquire()                                                   # the pass will wait at the reminder's lock...
    scanning = asyncio.ensure_future(_scan(world))
    for _ in range(40):
        await asyncio.sleep(0)
    assert not scanning.done()
    world.db.conn.execute("UPDATE reminders SET deleted = 1 WHERE id = 'rem-bare'")        # ...and a delete lands in that gap
    world.db.conn.commit()
    lk.release()
    await asyncio.wait_for(scanning, 5)
    assert world.jobs == {}


def _rows_with_one_missing(world, count, missing):
    for n in range(count):
        rid, row = f"rem-{n:03d}", f"row-{n:03d}"
        world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) VALUES (?, 'user-a', 't', 1, 0, 0)", [rid])
        world.db.conn.execute(
            "INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, apscheduler_job_id, fired, item_id) "
            "VALUES (?, 'user-a', 'x', 'reminder', ?, ?, 0, ?)", [row, _iso(5), f"reminder-{row}", rid])
        if n != missing:
            world.jobs[f"reminder-{row}"] = {"run_at": datetime.now(timezone.utc) + timedelta(hours=5), "kwargs": {"pending_id": row}}
    world.db.conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [0, 99, 199, 200])
async def test_a_missing_job_among_201_rows_is_armed_within_two_passes(world, missing):
    _rows_with_one_missing(world, 201, missing)
    passes = 0
    while f"reminder-row-{missing:03d}" not in world.jobs and passes < 4:
        await _scan(world)
        passes += 1
    assert 1 <= passes <= 2


# ── a delete landing AFTER both locks are gone, while the job is being registered: the check after the registration removes it ─
def _delete_lands(world, rid):
    def hook():
        world.db.conn.execute("UPDATE reminders SET deleted = 1 WHERE id = ?", [rid])        # the soft delete...
        world.db.conn.execute("DELETE FROM proactive_scheduled WHERE item_id = ?", [rid])    # ...and its cancel's removal of the rows
        world.db.conn.commit()
    return hook


@pytest.mark.asyncio
async def test_a_delete_during_the_recovery_passs_registration_leaves_no_job(world):
    _live_bare_reminder(world)
    _orphan_row(world, "rm-1", "rem-bare", _iso(5))
    world.on_register = _delete_lands(world, "rem-bare")
    await _scan(world)
    assert world.jobs == {}


@pytest.mark.asyncio
async def test_a_delete_during_the_due_schedules_registration_leaves_no_job(world):
    rid, row = await _due_unscheduled(world)
    world.on_register = _delete_lands(world, rid)
    await scan.schedule_due_reminder(world.db, row)
    assert world.jobs == {}


@pytest.mark.asyncio
async def test_a_delete_during_the_snoozes_registration_leaves_no_job(world):
    _live_reminder(world)
    world.on_register = _delete_lands(world, "rem-snz")
    await svc.snooze_reminder_record(world.db, _ACTOR, "rem-snz", 30)
    assert world.jobs == {}


@pytest.mark.asyncio
async def test_a_delete_after_the_post_registration_check_is_removed_by_the_deletes_own_cancel(world):
    rid = await _create(world)
    assert len(world.jobs) == 1
    await svc.delete_reminder_record(world.db, _ACTOR, rid)
    assert world.jobs == {} and world.db.unfired(rid) == []


# ── one bad row does not stall the pass; the rows behind it are still armed ──────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_a_row_that_errors_is_skipped_and_the_next_missing_job_is_armed_in_the_same_pass(world, monkeypatch):
    _rows_with_one_missing(world, 3, missing=-1)                      # three rows, all healthy...
    world.jobs.clear()                                                # ...then none has a job
    real = scan._current_row

    async def _first_row_errors(conn, stale, *a, **k):
        if stale["id"] == "rem-000":
            raise RuntimeError("induced failure for one row")
        return await real(conn, stale, *a, **k)

    monkeypatch.setattr(scan, "_current_row", _first_row_errors)
    await _scan(world)
    assert set(world.jobs) == {"reminder-row-001", "reminder-row-002"}        # the erroring row is skipped, the rest are armed now


# ── the pass is per ROW: every row counted once, the work per pass bounded by the budget ────────────────────────────────────
@pytest.mark.asyncio
async def test_400_rows_with_one_reminder_holding_100_are_all_examined_within_two_passes_and_never_over_budget(world, monkeypatch):
    big = range(150, 250)                                                    # one reminder holds rows 150..249
    missing = {10, 240, 241, 300, 399}                                       # some in the big reminder, late in key order; some elsewhere
    for n in range(400):
        rid, row = ("rem-big" if n in big else f"rem-{n:03d}"), f"row-{n:03d}"
        if n in (150,):
            world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) VALUES ('rem-big', 'user-a', 't', 1, 0, 0)")
        elif n not in big:
            world.db.conn.execute("INSERT INTO reminders (id, user_id, title, is_active, acknowledged, deleted) VALUES (?, 'user-a', 't', 1, 0, 0)", [rid])
        world.db.conn.execute(
            "INSERT INTO proactive_scheduled (id, user_id, message, trigger_type, send_at, apscheduler_job_id, fired, item_id) "
            "VALUES (?, 'user-a', 'x', 'reminder', ?, ?, 0, ?)", [row, _iso(5), f"reminder-{row}", rid])
        if n not in missing:
            world.jobs[f"reminder-{row}"] = {"run_at": datetime.now(timezone.utc) + timedelta(hours=5), "kwargs": {"pending_id": row}}
    world.db.conn.commit()
    lookups = {"n": 0}
    real_exists = lambda jid: jid in world.jobs                             # noqa: E731
    def counting(jid):
        lookups["n"] += 1
        return real_exists(jid)
    monkeypatch.setattr("proactive.scheduler.job_exists", counting)
    wanted = {f"reminder-row-{n:03d}" for n in missing}
    for pass_no in (1, 2):
        before_regs, before_lookups = world.registrations, lookups["n"]
        await _scan(world)
        assert world.registrations - before_regs <= scan._REARM_BUDGET                      # registrations per pass
        assert lookups["n"] - before_lookups <= scan._REARM_BUDGET + (world.registrations - before_regs)   # the pass's lookups (+ one per re-arm)
    assert wanted <= set(world.jobs) and world.registrations == len(missing)               # every missing job armed within 2 passes, once each
