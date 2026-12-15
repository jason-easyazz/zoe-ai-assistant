"""
Tier 2 trigger: reminder table scanner.

Reads the `reminders` table every slow-loop cycle and auto-schedules any
upcoming reminders that haven't been scheduled yet.  This bridges conversational
reminders (created via chat/tool) into APScheduler (Tier 1) so they fire on time.

Rules:
- Reminder has a due_time → schedule it.
  - If due_date is set → use that date.
  - If no due_date → treat as daily: schedule for today if the time hasn't
    passed yet, otherwise schedule for tomorrow.
- Reminder has a due_date but no due_time → schedule it at the household
  default time (`ZOE_REMINDER_DEFAULT_TIME`, default 09:00 local). Date-only
  reminders are how they are actually created from voice/chat ("remind me
  tomorrow to …"); skipping them meant none of them ever fired (2026-09-25
  audit §2.2).
- Reminder has neither → skip (nothing to anchor a fire time to).
- STORED due_time the strict parser rejects ("25:00", "09:99" — legacy rows the
  old `% 24` parser scheduled at the wrong hour) → WARN once per id and fire at
  the household default time; never skip a row that used to fire. Strictness
  lives on the WRITE paths (`reminder_service.normalize_due_time` → 422).
- Same-day fallback: a date-only reminder for TODAY whose default fire time has
  already passed ("remind me today to call mum", said at 15:00) fires
  `_SAME_DAY_GRACE_MIN` minutes from now, once — guarded by the fired-today
  check so it never re-fires each scan. An EXPLICIT past due_time is still
  skipped (the user named a time; inventing another is worse than silence).
- due_date that is not an ISO date (a stored literal like "tomorrow") → skip,
  and WARN once per reminder id so it is visible instead of silently dead.
  `reminder_service.normalize_due_date` now resolves those at write time.
- recurring_pattern that is a supported RRULE (`reminder_recurrence`) → the
  due_date is the rule's ANCHOR, not a one-shot date: schedule the next
  occurrence at due_time (or the household default time), every cycle, forever.
- Date-only rows whose recurring_pattern is NOT an RRULE (legacy free text such
  as "weekly") are excluded with a WARN once per id: nothing can advance a fixed
  due_date per free text, so scheduling such a row from its fixed date would
  fire it exactly once and then skip it as past-due forever. Fix the row: store
  an RRULE, drop the date to make it daily, or drop the pattern (one-shot).
- Log hygiene: every line on this path names the reminder ID (and counts) only —
  never the title, the user id or the raw stored text (private content must not
  enter the persisted app log).
- Reminders that are deleted, acknowledged, or inactive → skip.
- Only schedules reminders up to 25 hours in advance to avoid duplicate
  APScheduler jobs across restarts (APScheduler persists jobs in SQLite).
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import zoneinfo
from datetime import datetime, timedelta, timezone, date

from proactive.triggers.base import ProactiveTrigger, TriggerResult
from reminder_recurrence import next_occurrence, parse_rrule

log = logging.getLogger(__name__)

# How far ahead to look when scheduling reminders (hours).
_LOOKAHEAD_HOURS = 25

_ZOE_TZ = zoneinfo.ZoneInfo(os.environ.get("ZOE_TIMEZONE", "Australia/Perth"))

# Local wall-clock time a date-only reminder fires at. Read per call so an env
# change is honoured without a restart of the scan loop's module state.
_DEFAULT_DUE_TIME_FALLBACK = (9, 0)

# Reminder ids already warned about — warn ONCE per id, not every 5-minute cycle.
_WARNED_BAD_DUE_DATE: set[str] = set()
_WARNED_BAD_DUE_TIME: set[str] = set()
_WARNED_RECURRING_DATE_ONLY: set[str] = set()
_SAME_DAY_FALLBACK_LOGGED: set[str] = set()

# Same-day fallback: minutes from now a date-only reminder for today fires when
# its default time has already passed.
_SAME_DAY_GRACE_MIN = 2

# CATCH-UP WINDOW. A reminder carries a durable ``schedule_pending`` marker (alembic 0087), set in the SAME transaction as its create
# and cleared in the same transaction as its first ``proactive_scheduled`` row. A live one-off that is past due and STILL carries
# the marker is one the process died on between the commit and the schedule. Only such a row is recovered; a row without the marker
# (created before 0087, or deliberately unscheduled) is never woken. Within this many minutes of its due time it is fired ONCE, late,
# with a plain "I missed this reminder at HH:MM" note; older than that it is NOT fired (a three-hour-old "take the bread out" is
# noise, not help) and a "missed reminder" notification is left through ``notifications_store`` (so its off switch, erase gate and
# forget checks apply), once: the marker is cleared afterwards, so a deleted notice is never recreated. Past
# ``_MISSED_NOTICE_HORIZON_DAYS`` the row is left alone and silent. The code does not know WHY it was missed, so it never says so.
CATCH_UP_WINDOW_MIN = 120
_MISSED_NOTICE_HORIZON_DAYS = 7
LATE_NOTE = "I missed this reminder at "
_LATE_NOTE_NO_TIME = "I missed this reminder: "


def zoe_now(now_utc: datetime | None = None) -> datetime:
    """Current wall-clock time in ZOE_TIMEZONE — THE household clock. The write
    path resolves "today"/"tomorrow" against this, the scan fires against this;
    a server whose own local date differs near midnight must not leak in."""
    return (now_utc or datetime.now(timezone.utc)).astimezone(_ZOE_TZ)


# Bad ZOE_REMINDER_DEFAULT_TIME values already warned about (warn once per value).
_WARNED_BAD_DEFAULT_TIME: set[str] = set()


def _default_due_hm() -> tuple[int, int]:
    """(hour, minute) for date-only reminders: `ZOE_REMINDER_DEFAULT_TIME` (e.g.
    '09:00', '7:30 AM'), falling back to 09:00 — with ONE warning per bad value —
    when unset, unparseable, or out of range ('25:00', '09:99')."""
    raw = os.environ.get("ZOE_REMINDER_DEFAULT_TIME", "")
    if not raw.strip():
        return _DEFAULT_DUE_TIME_FALLBACK
    hm = _parse_due_time(raw)
    if hm is not None:
        return hm
    if raw not in _WARNED_BAD_DEFAULT_TIME:
        _WARNED_BAD_DEFAULT_TIME.add(raw)
        log.warning(
            "reminder_scan: ZOE_REMINDER_DEFAULT_TIME=%r is not a valid clock time "
            "(HH:MM, 00-23:00-59, optional AM/PM); date-only reminders fire at 09:00 local.",
            raw,
        )
    return _DEFAULT_DUE_TIME_FALLBACK


def _is_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return True


def _parse_due_time(due_time_raw: str) -> tuple[int, int] | None:
    """
    Parse a due_time string into (hour, minute) in 24-hour format.

    Handles formats: '08:42', '10:25PM', '10:25 PM', '8:42 AM', '22:00'
    Returns None if unparseable OR out of range (hour 0-23, minute 0-59 — no
    silent `% 24` wrap: '25:00' is a config error, not 01:00, and '09:99' used
    to reach `datetime()` and raise on every scan cycle).
    """
    if not due_time_raw:
        return None
    s = due_time_raw.strip()

    # Try 12-hour with AM/PM: "10:25PM", "10:25 PM", "8:42am"
    m = re.match(r'^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$', s)
    if m:
        h, mi, ampm = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if h < 1 or h > 12:
            return None
        if ampm == 'PM' and h != 12:
            h += 12
        elif ampm == 'AM' and h == 12:
            h = 0
        return _in_range(h, mi)

    # Try 24-hour: "08:42", "22:00"
    m = re.match(r'^(\d{1,2}):(\d{2})$', s)
    if m:
        return _in_range(int(m.group(1)), int(m.group(2)))

    return None


def _in_range(hour: int, minute: int) -> tuple[int, int] | None:
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def build_run_at(
    due_date_str: str | None,
    hour: int,
    minute: int,
    now_utc: datetime,
    user_tz_offset_hours: int = 8,  # kept for API compat; _ZOE_TZ is used instead
) -> datetime | None:
    """
    Build a UTC datetime for when the reminder should fire.

    The reminder times stored by Zoe are in the user's local time (ZOE_TIMEZONE).
    We convert to UTC for APScheduler using zoneinfo (handles DST correctly).
    """
    if due_date_str:
        try:
            d = date.fromisoformat(due_date_str)
        except ValueError:
            return None
        # Construct local datetime and convert to UTC
        local_dt = datetime(d.year, d.month, d.day, hour, minute, tzinfo=_ZOE_TZ)
        return local_dt.astimezone(timezone.utc)

    # No date → daily: use today if the time hasn't passed, else tomorrow
    now_local = now_utc.astimezone(_ZOE_TZ)
    candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_local:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _row_get(row, key: str):
    """Tolerate both mapping rows and the minimal dicts tests/callers pass."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


async def _fired_today(db, rid: str, now_utc: datetime) -> bool:
    """True when a job for this reminder already fired since local midnight —
    the guard that keeps the same-day fallback from re-firing every scan."""
    start_local = zoe_now(now_utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start_str = start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with db.execute(
        "SELECT 1 FROM proactive_scheduled WHERE item_id = ? AND fired = 1 AND send_at >= ?",
        (rid, start_str),
    ) as cur:
        return await cur.fetchone() is not None


async def _schedule_recurring(row, rule: dict, now_utc: datetime) -> str | None:
    """Schedule the NEXT occurrence of an RRULE reminder. The stored due_date is
    the rule's anchor (the write path sets it to the first occurrence), not a
    one-shot date, so it never goes "past-due". After an occurrence fires the
    next scan finds no unfired job and schedules the following one."""
    from proactive.triggers.reminders import NOT_SCHEDULED, schedule_reminder  # deferred

    rid = row["id"]
    due_date = row["due_date"]
    hm = _parse_due_time(row["due_time"]) or _default_due_hm()
    anchor = date.fromisoformat(due_date) if due_date and _is_iso_date(due_date) else zoe_now(now_utc).date()
    run_local = next_occurrence(rule, anchor, hm[0], hm[1], now_utc, _ZOE_TZ)
    if run_local is None:
        return None
    run_at = run_local.astimezone(timezone.utc)
    if run_at > now_utc + timedelta(hours=_LOOKAHEAD_HOURS):
        return None
    if await schedule_reminder(user_id=row["user_id"], message=row["title"], send_at=run_at, item_id=rid) == NOT_SCHEDULED:
        return None                              # the reminder went while we were scheduling: nothing was written
    log.info("reminder_scan: scheduled recurring reminder %s at %s", rid, run_at.isoformat())
    return rid


# TEST-ONLY. Off in the service, always. ``tests/conftest.py`` turns it on for the suites whose fake db handles have no
# ``transaction`` and no pool to borrow; the tests that PROVE the lock (and the Postgres ones) turn it off again.
UNLOCKED_SHIM_FOR_TESTS = False


@contextlib.asynccontextmanager
async def _serialised(db, rid: str):
    """Yield the ONE connection to schedule on: a transaction on it, from lock to commit, holds a per-reminder advisory lock
    around "is there an unfired job? then schedule one".

    The check and the insert are separate statements, so two callers for one reminder (the create-time schedule and the slow-loop
    scan, or two scans in two processes) could both see "none" and both insert. The lock makes the second wait; when it gets in,
    its re-check (a new statement, READ COMMITTED) sees the first one's committed row and skips. A unique index on ``item_id`` is
    NOT used: the quiet-hours reschedule (``engine.fire_notification``) legitimately holds two unfired rows for one item.

    EVERY caller is locked. ``db`` is a real connection handle (it has ``transaction``): the lock and the work run on it. ``db`` is
    a handle that holds NO connection (``pending_suggestions._BriefDb``, which borrows one per statement and is what a
    member's accepted reminder suggestion schedules through after its transaction has committed): ONE connection is borrowed here
    for the whole locked section, and the work runs on it. There is no unlocked path in the service: a handle that is neither, with
    no pool to borrow from, is an error, not a silent skip of the lock (``UNLOCKED_SHIM_FOR_TESTS`` is the one explicit, loud,
    test-only exception).

    ONE CONNECTION. Everything the block does runs on the yielded handle: ``on_connection`` makes ``schedule_reminder``'s reads and
    its insert use it instead of borrowing a second pooled connection (callers each holding one and waiting for another would starve
    the pool). The scheduler job's store is a different resource (APScheduler's own engine, not the pool). The job is registered
    only AFTER the transaction has committed, and not at all if it rolled back."""
    from proactive.triggers import reminders as rem  # deferred (as schedule_due_reminder's own import)

    async with contextlib.AsyncExitStack() as stack:
        locked = True
        if not callable(getattr(db, "transaction", None)):
            from db_pool import PoolExhaustedError, get_db_ctx

            try:
                # the shared BOUNDED borrow (ZOE_DB_ACQUIRE_TIMEOUT_S): a full pool raises PoolExhaustedError, it never waits forever
                db = await stack.enter_async_context(get_db_ctx())
            except PoolExhaustedError:                 # a RuntimeError too, but never "no pool": the schedule fails loudly
                raise
            except RuntimeError:                       # no pool: never in the service; only a unit test's fake handle
                if not UNLOCKED_SHIM_FOR_TESTS:
                    raise
                locked = False
                log.critical("reminder_scan: scheduling reminder %s WITHOUT the advisory lock (UNLOCKED_SHIM_FOR_TESTS is on); "
                             "this must never happen in the running service", rid)
        pending = stack.enter_context(rem.defer_registration(guard_reminder=locked))
        stack.enter_context(rem.on_connection(db))
        if locked:
            async with db.transaction():
                await db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"reminder_sched|{rid}",))
                yield db
        else:
            yield db
        # COMMITTED (a raise above skips this, and the rolled-back row gets no job). The connection is still held and now idle:
        # the deferred registrations (their "row still there?" re-check, an orphan-row cleanup) run on IT through ``on_connection``,
        # never on a second pooled one.
        for register in pending:
            if await register() is False:            # a committed row whose job did not register: it stays for the re-arm
                pending.failed = True


async def _rearm_missing_jobs(db, rid: str, owner: str, row_id: str | None = None) -> int:
    """Best-effort heal: every UNFIRED, unclaimed (or stuck-claimed) scheduled row of this reminder whose scheduler job is missing
    gets its job back (``engine._ensure_reminder_job``, the startup reconcile's own step). Without this a crash between the commit
    and the job registration left a row that every later scan skipped for existing: the reminder was lost. A row whose job exists is
    left alone (no double fire), and the in-job claim is the final backstop. ``row_id``: look at that ONE row (the recovery pass, which
    counts exactly one row per step); without it, every unfired row of the reminder (the locked due path: a reminder normally has ONE
    unfired row, a recurring one a few, so the work is bounded by that reminder's rows). Never raises: scheduling must not depend on it."""
    try:
        from proactive import engine as _engine
        from proactive.triggers import reminders as rem
        _ensure_reminder_job = _engine._ensure_reminder_job
        from proactive.scheduler import job_exists, run_blocking
        from proactive.triggers.reminders import _STUCK_CLAIM_SECONDS

        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=_STUCK_CLAIM_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        async with db.execute(
            "SELECT id, user_id, message, item_id, send_at, apscheduler_job_id, fired, attempts FROM proactive_scheduled "
            "WHERE item_id = ? AND fired = 0 AND (claimed_at IS NULL OR claimed_at < ?)"
            " AND user_id = ?" + (" AND id = ?" if row_id else ""),    # only ``owner``'s rows (an id that collides under another member is not theirs)
            (rid, cutoff, owner) + ((row_id,) if row_id else ()),
        ) as cur:
            rows = await cur.fetchall()
        for r in rows:
            job_id = r["apscheduler_job_id"] or f"reminder-{r['id']}"

            async def _rearm(r=r, job_id=job_id) -> None:
                # The decision is made HERE, after the locked section's commit and right before our own registration, not before
                # it: a concurrent caller's deferred registration may have landed across the commit, and a missing-job check made
                # earlier would register the same job a second time. Then only if the row is still there and unfired.
                if await run_blocking(job_exists, job_id):
                    return
                if await rem._row_still_scheduled(r["id"]) and await _ensure_reminder_job(r, catch_up=False):
                    log.info("reminder_scan: re-armed the missing job of reminder %s (row %s)", rid, r["id"])
                    await rem._drop_job_if_unwanted(r["id"], job_id, rid, owner)      # a delete may have landed after the checks above

            pending = rem._DEFERRED.get()
            if pending is not None:
                pending.append(_rearm)
            else:
                await _rearm()
        return len(rows)
    except Exception as exc:  # noqa: BLE001
        log.debug("reminder_scan: re-arm check skipped for %s (%s)", rid, type(exc).__name__)
        return 0


async def schedule_due_reminder(db, row, *, now_utc: datetime | None = None) -> str | None:
    """Serialised per reminder on ONE connection (``_serialised``): never two unfired jobs from two concurrent callers,
    whichever handle the caller holds. See ``_schedule_due_reminder_locked`` for the rules."""
    async with _serialised(db, row["id"]) as conn:
        now_utc = now_utc or datetime.now(timezone.utc)
        if callable(getattr(conn, "transaction", None)):        # the real, locked path (a test-only unlocked shim has no table to read)
            row = await _current_row(conn, row, now_utc)
            if row is None:
                return None
        return await _schedule_due_reminder_locked(conn, row, now_utc=now_utc)


def _for_update(db) -> str:
    """`` FOR UPDATE`` on PostgreSQL (the asyncpg compat connection), nothing on the sqlite test double: the reminder row stays
    locked to the end of the locked transaction, so a concurrent forget / delete / edit WAITS for our commit instead of landing
    between our read and our insert (the same seam ``connected_accounts`` uses)."""
    return " FOR UPDATE" if type(db).__name__ == "AsyncpgCompat" else ""


async def _current_row(db, stale, now_utc: datetime, *, snoozed: bool = False) -> dict | None:
    """Re-read the reminder INSIDE the lock, on the held connection, and return it as the ONLY source of what is written next.

    The row the caller passed was read before the lock was taken; a caller that waited for the lock can hold a copy that a
    forget, a delete or an edit has since made stale. Writing from it would bring forgotten text back into ``proactive_scheduled``
    (or schedule an old title/time). ``None`` when the reminder is gone, is no longer this owner's, or no longer qualifies (inactive,
    acknowledged, deleted, snoozed past now: the scan's own conditions): nothing is written and no job is registered.
    ``snoozed=True`` (the snooze door, which schedules a FUTURE time) drops only the snooze condition; the existence, owner and
    active checks stay."""
    async with db.execute(
        "SELECT id, user_id, title, due_date, due_time, snoozed_until, recurring_pattern FROM reminders "
        "WHERE id = ? AND user_id = ? AND is_active = 1 AND acknowledged = 0 AND deleted = 0 "
        + ("" if snoozed else "AND (snoozed_until IS NULL OR snoozed_until <= ?)") + _for_update(db),
        (stale["id"], stale["user_id"]) + (() if snoozed else (now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),)),
    ) as cur:
        fresh = await cur.fetchone()
    if fresh is None:
        return None
    return {k: _row_get(fresh, k) for k in ("id", "user_id", "title", "due_date", "due_time", "snoozed_until", "recurring_pattern")}


def _clock(due_time_raw) -> str | None:
    """The reminder's own clock time as ``HH:MM``, ONLY if the strict parser accepts it. Stored text is never copied into a notice."""
    hm = _parse_due_time(due_time_raw) if due_time_raw else None
    return f"{hm[0]:02d}:{hm[1]:02d}" if hm else None


def late_text(due_time_raw, title: str, run_at: datetime | None = None) -> str:
    """THE late wording, the one formatter. A parsed ``due_time`` is shown as HH:MM; a date-only row (no stored time) shows the household
    default time it is run at (``run_at``); a stored time the parser rejects shows NO time (it may be free text)."""
    clock = _clock(due_time_raw)
    if clock is None and not due_time_raw and run_at is not None:
        clock = zoe_now(run_at).strftime("%H:%M")
    return f"{LATE_NOTE}{clock}: {title}" if clock else f"{_LATE_NOTE_NO_TIME}{title}"


#: What ``reminders._due_words`` can say: a clock ("9 PM", "9:30 AM") and, for another day, " yesterday" or " on Monday". No ": " (the
#: separator before the reminder's own words), so an older, longer title ("Call: Dana") can never be read as part of the due words.
_DUE_WORDS_RX = r"\d{1,2}(?::\d{2})? [AP]M(?: yesterday| on [A-Z][a-z]+)?"


def _said_late_matches(message: str, title: str) -> bool:
    """Is ``message`` a reminder fired late, as ``reminders._fire_reminder`` words it (a ``voice_phrases`` ``reminder_late`` /
    ``reminder_late_retry`` line around this reminder's own words)? Built from the phrase file's templates, so a reworded template
    still matches. The reminder's own words are the current title, with or without the recovered-reminder note in front of it."""
    import voice_phrases

    own = r"(?:" + re.escape(LATE_NOTE) + r"(?:[01]\d|2[0-3]):[0-5]\d: |" + re.escape(_LATE_NOTE_NO_TIME) + r")?" + re.escape(title)
    for phrase_id in ("reminder_late", "reminder_late_retry"):
        try:
            templates = voice_phrases.variants(phrase_id)
        except Exception:  # noqa: BLE001 - an unreadable phrase file matches nothing (the title is stored instead)
            continue
        for template in templates:
            rx = re.escape(template).replace(re.escape("{due}"), _DUE_WORDS_RX).replace(re.escape("{reminder}"), own)
            if re.fullmatch(rx, message, flags=re.S):
                return True
    return False


def late_text_matches(message: str, due_time_raw, title: str) -> bool:
    """Is ``message`` the late wording of THIS reminder as it is now (same formatter, current title and time)? Either the recovered
    reminder's own note (``late_text``; rows stored by an earlier build carry only this) or a fired-late line wrapped around it
    (``_said_late_matches``). A date-only row has no stored time to rebuild from, so its HH:MM is read back from the message and must be
    a plain clock time."""
    if not message:
        return False
    if _said_late_matches(message, title):
        return True
    if due_time_raw:
        return message == late_text(due_time_raw, title)
    m = re.fullmatch(re.escape(LATE_NOTE) + r"([01]\d|2[0-3]):([0-5]\d): " + re.escape(title), message, flags=re.S)
    return m is not None


def notice_text(due_time_raw, run_at: datetime | None = None) -> str:
    clock = _clock(due_time_raw)
    if clock is None and not due_time_raw and run_at is not None:
        clock = zoe_now(run_at).strftime("%H:%M")
    return f"I missed a reminder at {clock}. Open reminders to see it." if clock else "I missed a reminder. Open reminders to see it."


async def _has_pending_marker(db, rid: str, owner: str) -> bool:
    async with db.execute("SELECT schedule_pending FROM reminders WHERE id = ? AND user_id = ?", (rid, owner)) as cur:
        r = await cur.fetchone()
    if r is None:
        return False
    v = _row_get(r, "schedule_pending")
    return bool(r[0] if v is None and isinstance(r, (tuple, list)) else v)


async def _recover_past_due(db, row, run_at: datetime, now_utc: datetime) -> str | None:
    """The scheduling OBLIGATION: a live one-off whose due time has passed and which still carries the create-time
    ``schedule_pending`` marker (the process died after the create committed, before its job existed). Runs inside the per-reminder
    lock, through ``schedule_reminder`` and so the same claim path as every delivery. No marker = nothing here is owed. See
    ``CATCH_UP_WINDOW_MIN``."""
    from proactive.triggers.reminders import NOT_SCHEDULED, schedule_reminder  # deferred

    import user_erase_gate as _gate

    gen = _gate.generation(owner := row["user_id"])             # the member's erase generation when this recovery began
    rid = row["id"]
    if not await _has_pending_marker(db, rid, owner):
        log.debug("reminder_scan: reminder %s is past-due with no schedule obligation; leaving it", rid)
        return None
    late = now_utc - run_at
    if late <= timedelta(minutes=CATCH_UP_WINDOW_MIN):
        if await schedule_reminder(user_id=owner, message=late_text(row["due_time"], row["title"], run_at), send_at=now_utc, item_id=rid) == NOT_SCHEDULED:
            return None
        log.info("reminder_scan: reminder %s was never scheduled and is %d min late; firing once now", rid, int(late.total_seconds() // 60))
        return rid
    if late <= timedelta(days=_MISSED_NOTICE_HORIZON_DAYS):
        import notifications_store  # deferred

        # ONE notice per reminder: a deterministic dedupe id, and the marker is cleared once the store has ANSWERED (made it, already
        # has it, or declined on purpose: off, erase gate, forgotten name) so a deleted notice is not made again. A transient failure
        # ("failed") leaves the marker, and the next scan tries again.
        # The notice carries NO words of the reminder (a time and a pointer only; the id is in ``data``), so no forgotten name can be in it.
        _nid, why = await notifications_store.create_with_reason(
            owner, "reminder_missed", "Missed reminder", notice_text(row["due_time"], run_at),
            {"reminder_id": rid}, dedupe_id=rid, scheduled_at=gen,
            conn=db)               # on the connection this recovery already holds, in its transaction: no second borrow
        if why == "failed":
            log.warning("reminder_scan: reminder %s: the missed notice could not be stored; will retry on the next scan", rid)
            return None
        import reminder_service  # deferred

        await reminder_service.clear_schedule_pending(db, rid, owner)
        log.info("reminder_scan: reminder %s was never scheduled and is past the catch-up window; marked missed, not fired", rid)
    return None


async def _schedule_due_reminder_locked(db, row, *, now_utc: datetime | None = None) -> str | None:
    """Schedule ONE reminder row into APScheduler (Tier 1) if it has a parseable,
    in-window, future due time and isn't already scheduled.

    Single source of truth shared by the slow-loop scan and the reminders
    router's reschedule path. Idempotent: it skips when an unfired
    proactive_scheduled row already exists for this reminder, so it never
    double-schedules. Returns the reminder id if scheduled, else None.
    """
    from proactive.triggers.reminders import NOT_SCHEDULED, schedule_reminder  # deferred

    now_utc = now_utc or datetime.now(timezone.utc)
    rid = row["id"]

    # Skip if an unfired job already exists for this reminder.
    owner = row["user_id"]                           # the re-read row's owner (the caller's row in the unlocked test shim)
    async with db.execute(
        "SELECT 1 FROM proactive_scheduled WHERE item_id = ? AND fired = 0 AND user_id = ?",
        (rid, owner),
    ) as cur:
        if await cur.fetchone() is not None:
            await _rearm_missing_jobs(db, rid, owner)    # an unfired row whose job is gone (a crash after commit) is re-armed
            return None

    due_time = row["due_time"]
    due_date = row["due_date"]

    rule = parse_rrule(_row_get(row, "recurring_pattern") or "")
    if rule is not None:
        return await _schedule_recurring(row, rule, now_utc)

    hm = _parse_due_time(due_time)
    used_default_time = False
    if hm is None:
        if due_time:
            # Legacy stored value the strict parser rejects ("25:00"): the old
            # `% 24` parser still fired it. Keep it firing — at the default time —
            # and say so once. Write paths reject such values now.
            if rid not in _WARNED_BAD_DUE_TIME:
                _WARNED_BAD_DUE_TIME.add(rid)
                log.warning(
                    "reminder_scan: reminder %s has an invalid stored due_time "
                    "(problem: unparseable-or-out-of-range clock time); firing at the "
                    "household default time until the row is fixed (HH:MM).",
                    rid,
                )
        elif not due_date:
            return None  # neither a time nor a date: nothing to anchor to
        elif _row_get(row, "recurring_pattern"):
            # A fixed date + a recurrence: no code advances the date, so this
            # would fire once and then be past-due forever. Say so, don't pretend.
            if rid not in _WARNED_RECURRING_DATE_ONLY:
                _WARNED_RECURRING_DATE_ONLY.add(rid)
                log.warning(
                    "reminder_scan: reminder %s is date-only with a recurring_pattern "
                    "(problem: recurrence cannot advance a fixed due_date) — not scheduled; "
                    "drop the date (daily at its time) or the pattern (one-shot).",
                    rid,
                )
            return None
        hm = _default_due_hm()
        used_default_time = True

    if due_date and not _is_iso_date(due_date):
        if rid not in _WARNED_BAD_DUE_DATE:
            _WARNED_BAD_DUE_DATE.add(rid)
            log.warning(
                "reminder_scan: reminder %s has a non-ISO due_date (problem: not YYYY-MM-DD) "
                "— it can never fire; fix the row. New writes resolve relative dates at create time.",
                rid,
            )
        return None

    run_at = build_run_at(due_date, hm[0], hm[1], now_utc)
    if run_at is None:
        return None

    # Only schedule reminders within the lookahead window.
    if run_at > now_utc + timedelta(hours=_LOOKAHEAD_HOURS):
        return None

    # Don't (re)schedule reminders whose time has already passed — EXCEPT the
    # same-day case: a date-only reminder for today whose default time is gone
    # fires shortly from now (once), instead of being accepted and never firing.
    if run_at <= now_utc:
        if used_default_time and due_date == zoe_now(now_utc).date().isoformat():
            if await _fired_today(db, rid, now_utc):
                return None
            run_at = now_utc + timedelta(minutes=_SAME_DAY_GRACE_MIN)
            if rid not in _SAME_DAY_FALLBACK_LOGGED:
                _SAME_DAY_FALLBACK_LOGGED.add(rid)
                log.info(
                    "reminder_scan: reminder %s is date-only for today and the default time "
                    "has passed — firing in %d min (same-day fallback)",
                    rid, _SAME_DAY_GRACE_MIN,
                )
        elif due_date:                    # a recurring row returned above; a dateless one rolls to tomorrow, never past
            return await _recover_past_due(db, row, run_at, now_utc)
        else:
            log.debug("reminder_scan: reminder %s is past-due (%s), skipping", rid, run_at)
            return None

    if await schedule_reminder(
        user_id=row["user_id"],
        message=row["title"],
        send_at=run_at,
        item_id=rid,
    ) == NOT_SCHEDULED:
        return None                              # the reminder went while we were scheduling: nothing was written
    # ids only — the title is private content and must not enter the app log.
    log.info("reminder_scan: scheduled reminder %s at %s", rid, run_at.isoformat())
    return rid


def _snooze_time(row, send_at, from_snooze: bool, now_utc: datetime):
    """(send_at, row) to schedule; ``row`` None when there is nothing to schedule. Not ``from_snooze``: the caller's ``send_at``."""
    if row is None:
        return send_at, None
    if not from_snooze:
        return send_at, row
    if not row["snoozed_until"]:
        return send_at, None
    try:
        send_at = datetime.fromisoformat(str(row["snoozed_until"]).replace("Z", "+00:00"))
        if send_at.tzinfo is None:
            send_at = send_at.replace(tzinfo=timezone.utc)
    except Exception:
        return send_at, None
    return (send_at, row) if send_at > now_utc else (send_at, None)      # a past snooze: reminder_scan re-picks it up


async def schedule_reminder_at(db, reminder_id: str, user_id: str, send_at: datetime | None = None, *, from_snooze: bool = False,
                               replace: bool = False, write=None, report: dict | None = None,
                               unlocked_row: dict | None = None, message: str | None = None) -> str | None:
    """THE locked way to schedule a job for a row of ``reminders`` at an explicit time: serialised per reminder on ONE connection
    (``_serialised``), the reminder re-read INSIDE the lock, so the title, owner and (``from_snooze``) snooze time written are the
    ones in the row NOW. A reminder that is gone, re-owned or no longer live writes nothing and registers no job; the insert itself is
    conditional on the same (``schedule_reminder``'s guard). ``from_snooze``: the time is the row's own ``snoozed_until`` (must be in
    the future). ``replace``: the reminder's earlier unfired rows go in the same transaction and their jobs are cancelled after the
    commit (``replace_unfired_rows``), leaving ONE row and ONE job. ``db`` may be None (a pool connection is borrowed for the locked
    section). ``write``: a list of steps (``(sql, params)``, or an async callable taking the connection) run FIRST inside the lock and the SAME transaction, on the held connection
    (the snooze's own UPDATE, its schedule-generation bump and its notification), so the re-read sees it and a failed schedule rolls
    it ALL back: the reminder is left exactly as it was and a job that was kept is still current. ``unlocked_row`` serves ONLY the
    test-only unlocked shim (a handle with no ``transaction``: nothing to re-read; its ``write`` is committed at once).
    ``report``: a dict that gets ``scheduling_pending = True`` when the schedule COMMITTED but its job did not register (the row stays
    unfired and the scan re-arms it): the caller's change happened, only the job is late.
    ``message``: a late reminder's own words (``LATE_NOTE`` + time + the title) kept through a deferral; used only when it EQUALS the late note rebuilt from the reminder's CURRENT title
    (an edited, renamed or redacted title is never resurrected from the old copy), else the row's title is used.
    Returns the reminder id when scheduled, else None."""
    from proactive.triggers import reminders as _rem
    from proactive.triggers.reminders import NOT_SCHEDULED, replace_unfired_rows, schedule_reminder  # deferred

    async with _serialised(db, reminder_id) as conn:
        pending_registrations = _rem._DEFERRED.get()
        now_utc = datetime.now(timezone.utc)
        locked = callable(getattr(conn, "transaction", None))
        if write:
            for step in write:
                if callable(step):
                    await step(conn)
                else:
                    await conn.execute(*step)
            if not locked:
                await conn.commit()             # (the unlocked shim has no transaction to carry it)
        if locked:                                              # the real path
            row = await _current_row(conn, {"id": reminder_id, "user_id": user_id}, now_utc, snoozed=True)
        else:
            row = unlocked_row
        send_at, row = _snooze_time(row, send_at, from_snooze, now_utc)
        if row is None:
            # Nothing to schedule (the reminder is gone / re-owned / done, or the snooze is not in the future): a replacing caller
            # still removes the old row and job (inside this transaction; the job after it commits), or they would linger.
            if replace and locked:
                await replace_unfired_rows(reminder_id, user_id)       # only THIS member's rows (the reminder may have been re-owned)
            return None
        if replace and locked:                  # (the unlocked shim has no table to replace in)
            await replace_unfired_rows(reminder_id, row["user_id"])
        title = row["title"] or "Reminder"
        text = message if late_text_matches(message, _row_get(row, "due_time"), title) else title
        if await schedule_reminder(user_id=row["user_id"], message=text, send_at=send_at,
                                   item_id=reminder_id) == NOT_SCHEDULED:
            return None
    if report is not None and pending_registrations is not None and pending_registrations.failed:
        report["scheduling_pending"] = True
    return reminder_id


async def schedule_snoozed_reminder(db, reminder_id: str, user_id: str, *, write=None, report: dict | None = None,
                                    unlocked_row: dict | None = None) -> str | None:
    """The reminder's CURRENT snooze time, replacing whatever was scheduled (see ``schedule_reminder_at``). ``write``: the snooze's own
    writes, made in the same locked transaction (see there)."""
    return await schedule_reminder_at(db, reminder_id, user_id, from_snooze=True, replace=True, write=write, report=report,
                                 unlocked_row=unlocked_row)


# The recovery pass pages through the unfired reminder-backed rows by KEY (``ps.id``), a page at a time, and carries its place across
# passes in memory (wrapping to the start once the table is exhausted), so no row can starve behind a prefix of healthy ones.
_REARM_PAGE = 50          # rows per query
_REARM_BUDGET = 200       # rows examined per pass: at most 4 page queries + 200 ``job_exists`` lookups, however large the table
_REARM_AFTER = ""         # the last key examined; "" = start from the beginning


async def _rearm_waiting_rows(db, now_utc: datetime, seen: set) -> None:
    """A committed row whose job never registered (the registration failed after the commit) is re-armed for a reminder that the main
    scan query does not list: a future SNOOZE is skipped by it until it ends, and a snoozed reminder with no due date or time is skipped
    for good, so its row would otherwise wait for the next restart's reconcile. ONLY rows of a live reminder of the SAME owner: the
    table also holds the quiet-hours deferrals of non-reminders (issue ids, "board", digest ids), which are not this pass's to re-arm.
    Same claim condition as the startup reconcile (unclaimed, or the claim is stuck), so a row mid-delivery or fired is never armed a
    second time. A row whose send_at has PASSED is armed too (``_ensure_reminder_job`` with ``catch_up=False`` runs a past ``send_at``
    at once): it fires late, once, instead of never.

    GUARANTEE: the pass is per ROW. Each step looks at exactly one scheduled row (its own job lookup, its own lock, in-lock re-read and
    re-arm of THAT row), counts one against the budget and moves the cursor past it, and the page loop stops the moment the budget is
    spent, mid-page. So every unfired reminder-backed row is examined within ``ceil(N / _REARM_BUDGET)`` passes (N = such rows; one
    pass when N <= 200), each row exactly once per cycle, and one pass costs at most ``_REARM_BUDGET`` job lookups, ``_REARM_BUDGET``
    lock-and-re-arm steps (so at most that many registrations) and ``ceil(_REARM_BUDGET / _REARM_PAGE) + 1`` page queries.

    EVERY such row is checked, never just a prefix: keyset pages (``ps.id > last ORDER BY ps.id``), a per-pass budget of
    ``_REARM_BUDGET`` rows, and a cursor kept across passes that wraps to the start when the table's end is reached (a short final page
    wraps and carries on with the rest of the budget, stopping after one full cycle). A table at or under the
    budget (any real household: a few dozen unfired reminders) is covered whole in ONE pass; a bigger one in ``ceil(rows / budget)``
    passes. Worst case per pass: ``_REARM_BUDGET / _REARM_PAGE`` indexed queries (the join is the reminders primary key, the filter
    rides ``idx_proactive_scheduled_user``) and ``_REARM_BUDGET`` ``job_exists`` lookups, each off the event loop (``run_blocking``).
    HONEST COST: ``LIMIT`` caps the rows RETURNED, not the rows SCANNED. The ``(user_id, fired)`` index does not lead with the keyset
    column, so Postgres walks ``proactive_scheduled`` in ``id`` order from the cursor, discarding fired rows (the table keeps them) until
    it has a page: per query that is O(rows after the cursor) in the worst case, i.e. O(N) over N rows of the whole table, and up to
    ``_REARM_BUDGET / _REARM_PAGE`` queries a pass. Fine while the table is small; a partial index ``ON proactive_scheduled (id) WHERE
    fired = 0`` (or ``(fired, id)``) would make it proportional to the UNFIRED rows: the right follow-up, deliberately NOT added here.
    Never raises."""
    global _REARM_AFTER
    try:
        from proactive.scheduler import job_exists, run_blocking
        from proactive.triggers.reminders import _STUCK_CLAIM_SECONDS

        stuck = (now_utc - timedelta(seconds=_STUCK_CLAIM_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        start = _REARM_AFTER
        after, examined, wrapped, cycle_done = start, 0, False, False
        while examined < _REARM_BUDGET and not cycle_done:
            async with db.execute(
                "SELECT ps.id AS id, ps.item_id AS item_id, ps.user_id AS user_id, ps.apscheduler_job_id AS job_id "
                "FROM proactive_scheduled ps JOIN reminders r ON r.id = ps.item_id AND r.user_id = ps.user_id "
                "WHERE ps.fired = 0 AND ps.item_id != '' AND (ps.claimed_at IS NULL OR ps.claimed_at < ?) "
                "AND r.is_active = 1 AND r.acknowledged = 0 AND r.deleted = 0 AND ps.id > ? ORDER BY ps.id LIMIT ?",
                (stuck, after, _REARM_PAGE),
            ) as cur:
                page = await cur.fetchall()
            for r in page:
                if examined >= _REARM_BUDGET:           # the budget is spent MID-PAGE: the cursor stays on the last row handled
                    break
                if wrapped and r["id"] > start:         # back at where this pass began: every row has been looked at once
                    cycle_done = True
                    break
                examined += 1
                after = r["id"]                         # advance FIRST: a row that errors is skipped now and retried next cycle
                if r["item_id"] in seen:
                    continue
                try:
                    if not await run_blocking(job_exists, r["job_id"] or f"reminder-{r['id']}"):
                        # Scheduler state for a reminder changes under ITS lock, on the scan's HELD connection (``_serialised`` runs the
                        # lock, the re-arm and its post-commit "row still there?" check on ``db`` itself): nothing borrows a second pooled
                        # connection while the first is held, and two callers re-arming one reminder take turns.
                        async with _serialised(db, r["item_id"]) as conn:
                            # The page query's "live reminder of the same owner" join ran BEFORE this lock: a delete can land in between.
                            # Re-read on the held connection (``snoozed=True``: this pass covers snoozed reminders) and re-arm nothing for
                            # a reminder that is gone or no longer live. (A job armed anyway would fire nothing: ``_fire_reminder`` voids
                            # a deleted reminder's job in ``_reminder_job_superseded``, reminders.py.) A delete landing AFTER the locks
                            # are dropped is caught by the check after the registration (``_drop_job_if_unwanted``).
                            if callable(getattr(conn, "transaction", None)) and await _current_row(
                                    conn, {"id": r["item_id"], "user_id": r["user_id"]}, now_utc, snoozed=True) is None:
                                continue
                            await _rearm_missing_jobs(conn, r["item_id"], r["user_id"], row_id=r["id"])     # THIS row only
                except Exception as exc:  # noqa: BLE001 - one bad row must not stall the rows behind it
                    log.warning("reminder_scan: re-arm of scheduled row %s failed (%s); skipped until the next cycle", r["id"], type(exc).__name__)
            if cycle_done or examined >= _REARM_BUDGET:
                break
            if len(page) < _REARM_PAGE:                 # the end of the table
                if wrapped or not start:                # from the beginning (or already wrapped): the whole table has been covered
                    cycle_done = True
                    break
                wrapped, after = True, ""               # budget remains: wrap to the start and carry on up to where this pass began
        _REARM_AFTER = "" if cycle_done else after
    except Exception as exc:  # noqa: BLE001
        log.debug("reminder_scan: waiting-row re-arm skipped (%s)", type(exc).__name__)


class ReminderScanTrigger(ProactiveTrigger):
    """
    Tier 2 trigger that scans the reminders table and auto-schedules
    upcoming reminders into APScheduler (Tier 1).

    Because it schedules via APScheduler, it returns no TriggerResults itself
    (fire_notification will be called by APScheduler when the job runs).
    """

    trigger_type = "reminder_scan"

    async def check(self, db) -> list[TriggerResult]:
        now_utc = datetime.now(timezone.utc)

        # Fetch active, unacknowledged, non-deleted reminders that have a due_time
        # OR a due_date (date-only rows fire at the household default time) and
        # are not currently snoozed.
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        async with db.execute(
            """SELECT id, user_id, title, due_date, due_time, snoozed_until, recurring_pattern
               FROM reminders
               WHERE is_active = 1
                 AND acknowledged = 0
                 AND deleted = 0
                 AND ((due_time IS NOT NULL AND due_time != '')
                      OR (due_date IS NOT NULL AND due_date != ''))
                 AND (snoozed_until IS NULL OR snoozed_until <= ?)""",
            (now_iso,),
        ) as cur:
            reminders = await cur.fetchall()

        scheduled_count = 0
        for row in reminders:
            # NO skip on "an unfired row exists": schedule_due_reminder re-arms a row whose job is missing (crash heal).
            try:
                if await schedule_due_reminder(db, row, now_utc=now_utc):
                    scheduled_count += 1
            except Exception as exc:
                log.warning("reminder_scan: failed to schedule %s: %s", row["id"], exc)

        await _rearm_waiting_rows(db, now_utc, {row["id"] for row in reminders})

        if scheduled_count:
            log.info("reminder_scan: scheduled %d reminder(s) this cycle", scheduled_count)

        # This trigger drives APScheduler — no direct TriggerResults to return.
        return []
