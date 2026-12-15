"""A reminder fired late says so, a stale one-shot is shown as missed, and start-up catch-up is paced.

Rules pinned here (`proactive/triggers/reminders._fire_reminder`, `proactive/engine._catch_up_slot`):
  * on time (within `_LATE_AFTER_S` of send_at): the message and the row are exactly as before;
  * late (> 120 s): the reminder says when it was due, and the gap is written to the row's `last_error`;
  * a ONE-SHOT later than `_STALE_ONE_SHOT_S` (3 h) goes to the notification centre as missed instead of being pushed or spoken, and the row
    is consumed with the gap recorded; a RECURRING one is never stale (one late catch-up);
  * catch-up after a restart: at most 5 fire at once, the rest 5 s apart, oldest due first.

Every invented id and word below is a fixture, never household data.

Negative controls run for real (code broken by hand, suite run, restored):
  * `late_s > _LATE_AFTER_S` changed to `late_s >= 0`: the on-time test failed (message got the late wording).
  * the stale branch's `return` removed: the stale one-shot test failed (the reminder was also pushed).
  * `not await _is_recurring_reminder(item_id)` replaced by `True`: both recurring tests failed (shown as missed).
  * `n < _CATCH_UP_IMMEDIATE` changed to `True`: the pacing tests failed (all eight fired at once).
  * the `sorted(...)` in `reconcile_scheduled_jobs` removed: the due-order test failed.
  * the attempts check before `reminder_late` replaced by `True`: the failed-attempts wording test failed.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone

import pytest

import proactive.engine as engine
import proactive.scheduler as scheduler
import proactive.triggers.reminder_scan as scan
import proactive.triggers.reminders as reminders
import notifications_store
import user_erase_gate
import voice_phrases

pytestmark = pytest.mark.ci_safe

_REAL_CREATE = notifications_store.create_with_reason

UTC = timezone.utc


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _Exec:
    def __init__(self, coro_factory):
        self._f = coro_factory

    def __await__(self):
        return self._f().__await__()

    async def __aenter__(self):
        return await self._f()

    async def __aexit__(self, *_):
        return False


class Store:
    """proactive_scheduled + reminders, with the claim, gap, consume and reconcile statements these paths run."""

    def __init__(self, scheduled=None, reminders_=None):
        self.scheduled = scheduled or {}
        self.reminders = reminders_ or {}

    def execute(self, sql, params=()):
        u = " ".join(sql.split()).upper()
        p = list(params)
        return _Exec(lambda: self._do(u, p))

    async def _do(self, u, p):
        if u.startswith("UPDATE PROACTIVE_SCHEDULED SET CLAIMED_AT = ?"):
            row = self.scheduled.get(p[1])
            if row and not row.get("fired") and row.get("claimed_at") is None:
                row["claimed_at"] = p[0]
                return _Cursor([{"id": p[1], "item_id": row.get("item_id", ""), "schedule_generation": 0,
                                 "send_at": row["send_at"], "attempts": row.get("attempts", 0)}])
            return _Cursor([])
        if u.startswith("UPDATE PROACTIVE_SCHEDULED SET LAST_ERROR = ?, FIRED = 1"):
            self.scheduled[p[1]].update(last_error=p[0], fired=1)
            return _Cursor([])
        if u.startswith("UPDATE PROACTIVE_SCHEDULED SET LAST_ERROR = ?"):
            self.scheduled[p[1]]["last_error"] = p[0]
            return _Cursor([])
        if u.startswith("UPDATE PROACTIVE_SCHEDULED SET ATTEMPTS"):
            row = self.scheduled[p[-1]]
            row.update(attempts=row.get("attempts", 0) + 1, last_error=p[0], claimed_at=None)
            return _Cursor([])
        if "FROM REMINDERS" in u and "IS_ACTIVE" in u:
            r = dict(self.reminders[p[0]])
            r.setdefault("schedule_generation", 0)
            return _Cursor([r])
        if u.startswith("SELECT DUE_DATE, DUE_TIME, RECURRING_PATTERN FROM REMINDERS"):
            r = self.reminders.get(p[0])
            return _Cursor([r] if r else [])
        if "FROM PROACTIVE_SCHEDULED" in u and "WHERE FIRED = 0" in u:
            return _Cursor([{"id": sid, "user_id": r.get("user_id", "u-test"), "message": r.get("message", "m"),
                             "item_id": r.get("item_id", ""), "send_at": r["send_at"],
                             "apscheduler_job_id": f"reminder-{sid}", "fired": 0, "attempts": 0}
                            for sid, r in self.scheduled.items() if not r.get("fired")])
        return _Cursor([])

    async def commit(self):
        pass


@pytest.fixture
def store(monkeypatch):
    s = Store()

    @contextlib.asynccontextmanager
    async def fake_db():
        yield s

    monkeypatch.setattr(reminders, "_get_compat_db", fake_db)
    monkeypatch.setattr(engine, "_get_compat_db", fake_db)
    monkeypatch.setattr(scan, "_ZOE_TZ", UTC)          # the household clock, pinned for the "due at" words
    return s


@pytest.fixture
def delivered(monkeypatch, store):
    """fire_notification and the notification centre, captured (both marked as the real ones would)."""
    out = {"pushed": [], "shown": []}

    async def fire(**kw):
        out["pushed"].append(kw)
        store.scheduled[kw["pending_id"]]["fired"] = 1

    out["reason"] = "created"
    out["kw"] = []
    out["seen"] = {}

    async def create(user_id, type_, title, message, data=None, *, dedupe_id=None, sensitive=False, scheduled_at=None, conn=None):
        out["kw"].append({"dedupe_id": dedupe_id, "scheduled_at": scheduled_at})
        if out["reason"] == "created" and dedupe_id in out["seen"]:
            return None, "duplicate"
        if out["reason"] == "created":
            out["seen"][dedupe_id] = 1
            out["shown"].append((user_id, title, message))
            return f"{type_}:{dedupe_id}", "created"
        return None, out["reason"]

    monkeypatch.setattr(engine, "fire_notification", fire)
    monkeypatch.setattr(notifications_store, "create_with_reason", create)
    return out


def _row(store, sid, late, *, item_id="", attempts=0, message="water the ferns"):
    store.scheduled[sid] = {"send_at": _iso(datetime.now(UTC) - late), "item_id": item_id, "attempts": attempts,
                            "message": message, "user_id": "u-test"}


# ── on time: unchanged ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_on_time_reminder_is_unchanged(store, delivered):
    _row(store, "s1", timedelta(seconds=5))
    await reminders._fire_reminder("s1", "u-test", "water the ferns")
    assert [d["message"] for d in delivered["pushed"]] == ["water the ferns"]
    assert "last_error" not in store.scheduled["s1"] and delivered["shown"] == []


# ── late: worded, recorded ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_late_reminder_says_when_it_was_due_and_records_the_gap(store, delivered):
    _row(store, "s2", timedelta(minutes=40))
    await reminders._fire_reminder("s2", "u-test", "water the ferns")
    due = datetime.fromisoformat(store.scheduled["s2"]["send_at"].replace("Z", "+00:00"))
    want = voice_phrases.say("reminder_late", "s2", due=reminders._due_words(due, datetime.now(UTC)),
                             reminder="water the ferns")
    assert [d["message"] for d in delivered["pushed"]] == [want]
    assert "wasn't running" not in want and "down" not in want and want.endswith(": water the ferns")
    assert store.scheduled["s2"]["last_error"].startswith("late: due ")


@pytest.mark.asyncio
async def test_late_after_failed_attempts_does_not_claim_zoe_was_down(store, delivered):
    _row(store, "s3", timedelta(minutes=10), attempts=2)
    await reminders._fire_reminder("s3", "u-test", "water the ferns")
    (msg,) = [d["message"] for d in delivered["pushed"]]
    assert "wasn't running" not in msg and "didn't reach you" in msg


@pytest.mark.asyncio
async def test_late_first_attempt_never_claims_an_outage_even_when_paced_behind_a_backlog(store, delivered):
    """Zero failed attempts is not evidence of downtime: a paced catch-up backlog delays a first attempt with Zoe running."""
    _row(store, "s2b", timedelta(minutes=3), attempts=0)
    await reminders._fire_reminder("s2b", "u-test", "water the ferns")
    (msg,) = [d["message"] for d in delivered["pushed"]]
    assert "running" not in msg and "down" not in msg and "water the ferns" in msg and "due at" in msg


# ── stale one-shot: shown as missed instead of pushed ─────────────────────────────

@pytest.mark.asyncio
async def test_stale_one_shot_is_shown_as_missed_not_pushed(store, delivered):
    _row(store, "s4", timedelta(hours=5))
    await reminders._fire_reminder("s4", "u-test", "water the ferns")
    assert delivered["pushed"] == []
    ((user, title, text),) = delivered["shown"]
    assert (user, title) == ("u-test", "Missed reminder") and text.endswith(": water the ferns")
    assert store.scheduled["s4"]["fired"] == 1
    assert store.scheduled["s4"]["last_error"].startswith("missed: due ")


@pytest.mark.asyncio
async def test_stale_one_shot_that_cannot_be_shown_is_kept_for_retry(store, delivered, monkeypatch):
    delivered["reason"] = "failed"
    _row(store, "s5", timedelta(hours=5))
    with pytest.raises(RuntimeError):
        await reminders._fire_reminder("s5", "u-test", "water the ferns")
    row = store.scheduled["s5"]
    assert not row.get("fired") and row["attempts"] == 1 and row["claimed_at"] is None


@pytest.mark.parametrize("reminder_row", [
    {"due_date": "2026-01-05", "due_time": "08:00", "recurring_pattern": "FREQ=DAILY"},   # an RRULE
    {"due_date": None, "due_time": "08:00", "recurring_pattern": None},                   # a time with no date: daily
])
@pytest.mark.asyncio
async def test_stale_recurring_reminder_gets_one_late_catch_up(store, delivered, reminder_row):
    store.reminders["rem-a"] = {"is_active": 1, "acknowledged": 0, "deleted": 0, **reminder_row}
    _row(store, "s6", timedelta(hours=20), item_id="rem-a")
    await reminders._fire_reminder("s6", "u-test", "water the ferns")
    assert delivered["shown"] == []
    (msg,) = [d["message"] for d in delivered["pushed"]]
    assert msg.startswith("This was due at ")


def test_due_words_name_the_day_when_it_was_not_today(monkeypatch):
    monkeypatch.setattr(scan, "_ZOE_TZ", UTC)
    now = datetime(2026, 3, 11, 10, 0, tzinfo=UTC)       # a Wednesday
    assert reminders._due_words(datetime(2026, 3, 11, 9, 30, tzinfo=UTC), now_utc=now) == "9:30 AM"
    assert reminders._due_words(datetime(2026, 3, 10, 21, 0, tzinfo=UTC), now_utc=now) == "9 PM yesterday"
    assert reminders._due_words(datetime(2026, 3, 9, 12, 0, tzinfo=UTC), now_utc=now) == "12 PM on Monday"


# ── paced catch-up ────────────────────────────────────────────────────────────

@pytest.fixture
def fresh_burst(monkeypatch):
    monkeypatch.setattr(engine, "_catch_up_burst", {"count": 0, "last": None})


def test_catch_up_fires_five_at_once_then_five_seconds_apart(fresh_burst):
    now = datetime(2026, 3, 11, 10, 0, tzinfo=UTC)
    slots = [engine._catch_up_slot(now) for _ in range(8)]
    assert slots[:5] == [now] * 5
    assert slots[5:] == [now + timedelta(seconds=5 * k) for k in (1, 2, 3)]
    # once the burst's last slot is well past, the next recovery is a fresh burst again
    later = now + timedelta(minutes=2)
    assert engine._catch_up_slot(later) == later


@pytest.mark.asyncio
async def test_missed_listener_takes_its_slot_in_event_order(fresh_burst, monkeypatch):
    got = []

    async def recover(job_id, *, run_at=None):
        got.append((job_id, run_at))

    monkeypatch.setattr(engine, "_recover_missed_reminder", recover)
    monkeypatch.setattr(engine, "_run_on_engine_loop", _drive)

    class _Evt:
        def __init__(self, i):
            self.job_id = f"reminder-s{i}"

    for i in range(7):
        engine._on_job_missed(_Evt(i))
    assert [j for j, _ in got] == [f"reminder-s{i}" for i in range(7)]
    times = [t for _, t in got]
    assert max(times[:5]) - min(times[:5]) < timedelta(seconds=2)                       # five at once
    assert [times[6] - times[5], times[5] - times[4]] == [timedelta(seconds=5)] * 2


def _drive(coro):
    try:
        coro.send(None)
    except StopIteration:
        pass


@pytest.mark.asyncio
async def test_startup_reconcile_paces_in_due_order(store, fresh_burst, monkeypatch):
    base = datetime.now(UTC)
    ages = [3, 9, 1, 7, 5, 8, 2, 6]                      # hours overdue, deliberately out of order
    for n, h in enumerate(ages):
        store.scheduled[f"s{n}"] = {"send_at": _iso(base - timedelta(hours=h)), "message": "m", "user_id": "u-test"}
    registered = []
    monkeypatch.setattr(scheduler, "job_exists", lambda jid: False)
    monkeypatch.setattr(scheduler, "register_job", lambda **kw: registered.append(kw))

    assert await engine.reconcile_scheduled_jobs() == len(ages)

    order = [kw["kwargs"]["pending_id"] for kw in registered]
    assert order == [f"s{n}" for n, _ in sorted(enumerate(ages), key=lambda x: -x[1])]   # oldest due first
    runs = [kw["run_at"] for kw in registered]
    assert max(runs[:5]) - min(runs[:5]) < timedelta(seconds=2)                          # five at once
    assert [runs[i + 1] - runs[i] for i in range(4, 7)] == [timedelta(seconds=5)] * 3


@pytest.mark.asyncio
async def test_future_reminder_is_never_paced(store, fresh_burst, monkeypatch):
    send_at = datetime.now(UTC) + timedelta(hours=2)
    store.scheduled["s9"] = {"send_at": _iso(send_at), "message": "m", "user_id": "u-test"}
    registered = []
    monkeypatch.setattr(scheduler, "job_exists", lambda jid: False)
    monkeypatch.setattr(scheduler, "register_job", lambda **kw: registered.append(kw))
    await engine.reconcile_scheduled_jobs()
    assert registered[0]["run_at"] == datetime.fromisoformat(_iso(send_at).replace("Z", "+00:00"))
    assert engine._catch_up_burst["count"] == 0


# ── the missed notice races a forget / is retried ─────────────────────────────

@pytest.mark.asyncio
async def test_missed_notice_is_written_under_the_erase_generation_taken_before_the_claim(store, delivered, monkeypatch):
    """The erase generation is snapshotted BEFORE the claim reads the text and handed to the store, which refuses the write when an erase
    happened since: a forget landing between the read and the write leaves nothing stored."""
    _row(store, "s5", timedelta(hours=5))
    before = user_erase_gate.generation("u-test")
    real_claim = reminders._claim_scheduled_for_fire

    async def claim_then_erase(sid):
        row = await real_claim(sid)
        user_erase_gate._generation["u-test"] = before + 1       # a forget completes right after the text was read
        return row

    monkeypatch.setattr(reminders, "_claim_scheduled_for_fire", claim_then_erase)
    try:
        await reminders._fire_reminder("s5", "u-test", "water the ferns")
    finally:
        user_erase_gate._generation.pop("u-test", None) if before == 0 else user_erase_gate._generation.__setitem__("u-test", before)
    assert delivered["kw"][0]["scheduled_at"] == before     # the pre-claim generation, so the store sees the erase as "since"


@pytest.mark.asyncio
async def test_missed_notice_declined_by_the_store_stores_nothing_and_consumes_the_row(store, delivered):
    delivered["reason"] = "forgotten"
    _row(store, "s6", timedelta(hours=5))
    await reminders._fire_reminder("s6", "u-test", "water the ferns")
    assert delivered["shown"] == [] and delivered["pushed"] == []
    assert store.scheduled["s6"]["fired"] == 1 and "not shown (forgotten)" in store.scheduled["s6"]["last_error"]


@pytest.mark.asyncio
async def test_missed_notice_retry_after_a_failed_consume_adds_no_second_notice(store, delivered, monkeypatch):
    _row(store, "s7", timedelta(hours=5))
    real_note, calls = reminders._note_gap, []

    async def flaky_note(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db blip")
        return await real_note(*a, **kw)

    monkeypatch.setattr(reminders, "_note_gap", flaky_note)
    with pytest.raises(RuntimeError):
        await reminders._fire_reminder("s7", "u-test", "water the ferns")
    await reminders._fire_reminder("s7", "u-test", "water the ferns")        # the retry (claim released by the failure path)
    assert len(delivered["shown"]) == 1
    assert {k["dedupe_id"] for k in delivered["kw"]} == {"s7"}
    assert store.scheduled["s7"]["fired"] == 1


# ── notifications switched off: no centre, so delivered exactly as on main (said late) ───────

@pytest.mark.asyncio
async def test_stale_one_shot_is_delivered_as_on_main_when_notifications_are_off_there_being_no_centre(store, delivered, monkeypatch):
    """A stale one-shot goes to the notification centre instead of being pushed or spoken. With ZOE_NOTIFICATIONS off there is no
    centre, so it is delivered exactly as on main (with the late "This was due at ..." wording), never consumed silently."""
    monkeypatch.setattr(notifications_store, "create_with_reason", _REAL_CREATE)      # the REAL store: it answers "off"
    monkeypatch.setenv("ZOE_NOTIFICATIONS", "off")
    _row(store, "s8", timedelta(hours=5))
    await reminders._fire_reminder("s8", "u-test", "water the ferns")
    assert [d["message"].endswith(": water the ferns") for d in delivered["pushed"]] == [True]   # pushed, not consumed silently
    assert delivered["shown"] == [] and store.scheduled["s8"]["fired"] == 1                      # fire_notification consumed it by delivering


# ── the live nudge carries no words ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_live_nudge_for_a_missed_notice_carries_no_reminder_words(store, delivered, monkeypatch):
    sent = []

    async def broadcast(*args, **kw):
        sent.append((args, kw))

    import sys
    import types
    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=types.SimpleNamespace(broadcast=broadcast)))
    _row(store, "s9", timedelta(hours=5))
    await reminders._fire_reminder("s9", "u-test", "water the ferns")
    assert len(sent) == 1 and sent[0][0][:2] == ("all", "notification_created")
    assert "ferns" not in repr(sent) and "message" not in sent[0][0][2] and "title" not in sent[0][0][2]


# ── thresholds compare exact seconds ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_reminder_120_9_seconds_late_is_late_not_on_time(store, delivered, monkeypatch):
    fixed = datetime(2026, 12, 7, 9, 0, 0, tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(reminders, "datetime", _Clock)
    store.scheduled["s10"] = {"send_at": (fixed - timedelta(seconds=120.9)).isoformat(), "item_id": "", "attempts": 0,
                              "message": "water the ferns", "user_id": "u-test"}
    await reminders._fire_reminder("s10", "u-test", "water the ferns")
    (msg,) = [d["message"] for d in delivered["pushed"]]
    assert msg.startswith("This was due at ") and msg.endswith(": water the ferns")


# ── a reminder is never lost because the store declined or a check errored ─────

@pytest.mark.parametrize("reason", ["not_member", "no_member"])
@pytest.mark.asyncio
async def test_stale_one_shot_for_a_non_account_identity_is_delivered_as_on_main(store, delivered, reason):
    delivered["reason"] = reason                 # a panel, a guest, a user without a household account: the centre cannot hold it
    _row(store, "s11", timedelta(hours=5))
    await reminders._fire_reminder("s11", "u-test", "water the ferns")
    assert [d["message"].endswith(": water the ferns") for d in delivered["pushed"]] == [True] and delivered["shown"] == []


@pytest.mark.parametrize("reason", ["failed", "lookup_failed"])
@pytest.mark.asyncio
async def test_stale_one_shot_is_kept_for_retry_when_the_store_or_its_forgotten_lookup_failed(store, delivered, reason):
    delivered["reason"] = reason
    _row(store, "s12", timedelta(hours=5))
    with pytest.raises(RuntimeError):
        await reminders._fire_reminder("s12", "u-test", "water the ferns")
    row = store.scheduled["s12"]
    assert not row.get("fired") and row["attempts"] == 1 and delivered["pushed"] == [] and delivered["shown"] == []


@pytest.mark.parametrize("reason", ["erased", "forgotten"])
@pytest.mark.asyncio
async def test_a_definite_erase_or_forget_consumes_the_stale_one_shot_silently(store, delivered, reason):
    delivered["reason"] = reason
    _row(store, "s13", timedelta(hours=5))
    await reminders._fire_reminder("s13", "u-test", "water the ferns")
    assert delivered["pushed"] == [] and delivered["shown"] == [] and store.scheduled["s13"]["fired"] == 1


@pytest.mark.asyncio
async def test_the_real_store_tells_a_failed_forgotten_lookup_from_a_forgotten_name(monkeypatch):
    import memory_forgotten
    import memory_tombstones
    from forgotten_support import USER

    monkeypatch.setattr(memory_tombstones, "matching_tombstone", lambda *a, **k: False)

    async def boom(*a, **k):
        raise RuntimeError("ledger down")

    async def yes(*a, **k):
        return True

    monkeypatch.setattr(memory_forgotten, "matches", boom)
    assert await _REAL_CREATE(USER, "reminder_missed", "Missed reminder", "x") == (None, "lookup_failed")
    monkeypatch.setattr(memory_forgotten, "matches", yes)
    assert await _REAL_CREATE(USER, "reminder_missed", "Missed reminder", "x") == (None, "forgotten")
