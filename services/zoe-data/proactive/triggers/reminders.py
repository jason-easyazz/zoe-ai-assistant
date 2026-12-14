"""
Tier 1 trigger: calendar/reminder-based — fires via APScheduler.

Integrates with the existing `events` table (category='reminder') and the
new `proactive_scheduled` table for agent-created one-shot nudges.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone


import contextlib
import contextvars

import db_compat
from proactive.scheduler import register_job, cancel_job, CancelResult, run_blocking

log = logging.getLogger(__name__)

# ── One connection per caller ────────────────────────────────────────────────────────────────────────────────────────────
# Scheduling and cancelling a reminder's job read and write ``proactive_scheduled``. A caller that already HOLDS a pool
# connection (every reminder door: the REST route's, a tool's, the spoken path's, a background maker's) used to wait here for a
# SECOND one, several times per job: with as many such callers at once as the pool has connections, each holds one and waits
# for another, and nobody finishes. ``on_connection(db)`` (the door wraps its job calls in it) makes every statement below run
# on the caller's own handle instead. Outside it (the scheduler firing a job, the scan, start-up reconcile) nothing changes:
# a connection is borrowed per block, as before.
_CALLERS_DB: contextvars.ContextVar = contextvars.ContextVar("reminder_jobs_callers_db", default=None)


@contextlib.contextmanager
def on_connection(db):
    """Run the reminder-job calls inside this block on ``db`` (the caller's own handle) instead of borrowing connections."""
    token = _CALLERS_DB.set(db)
    try:
        yield
    finally:
        _CALLERS_DB.reset(token)


# Registrations a locked, transactional caller defers until its transaction has committed (``defer_registration``).
_DEFERRED: contextvars.ContextVar = contextvars.ContextVar("reminder_jobs_deferred", default=None)
# Set by a locked reminder schedule (``defer_registration(guard_reminder=True)``): the row insert is then CONDITIONAL on the
# reminder still existing, owned by the caller and live, in the same statement (see ``schedule_reminder``).
_GUARD_REMINDER: contextvars.ContextVar = contextvars.ContextVar("reminder_insert_guarded", default=False)

# ``schedule_reminder`` returns this when a guarded insert found the reminder gone / re-owned / no longer live: nothing was
# written and no job will be registered.
NOT_SCHEDULED = ""


class _Pending(list):
    """The deferred registrations of one locked schedule; ``failed`` is set when a post-commit registration did not take."""
    failed = False


@contextlib.contextmanager
def defer_registration(guard_reminder: bool = False):
    """Inside this block ``schedule_reminder`` inserts its row but does NOT register the scheduler job; it yields the list of
    pending registrations (zero-argument coroutine functions). The caller awaits them AFTER its transaction commits, and drops
    them if it rolls back: a job never runs ahead of its row, and a rolled-back row leaves no job."""
    pending = _Pending()
    token = _DEFERRED.set(pending)
    guard_token = _GUARD_REMINDER.set(guard_reminder)
    try:
        yield pending
    finally:
        _GUARD_REMINDER.reset(guard_token)
        _DEFERRED.reset(token)


@contextlib.asynccontextmanager
async def _get_compat_db():
    held = _CALLERS_DB.get()
    if held is not None:
        yield held                       # the caller's: never closed or released here
        return
    async with db_compat.get_compat_db() as db:
        yield db

# A reminder claim held longer than this (because the claiming process crashed
# mid-delivery) becomes reclaimable so the reminder isn't lost. Shared by the
# in-job claim and engine.reconcile_scheduled_jobs.
#
# Delivery semantics / residual (NOT exactly-once in all crash cases):
#   Actual delivery work (create_pending + send_push) is bounded to a few seconds
#   by the push send timeout — far below this 600s window — and fired=1 is written
#   immediately after delivery. So the normal case is exactly-once at the correct
#   (current) time. The ONLY residual is at-least-once: a process crash AFTER the
#   external push succeeds but BEFORE fired=1 is persisted, where recovery happens
#   only after the stuck window elapses → the reminder may be delivered twice.
#   A reminder is NEVER lost. We deliver-then-mark (never mark-then-deliver) on
#   purpose so a delivery failure can't drop a reminder. True dedupe would require
#   an idempotency key in the push/notification layer (out of scope for this PR).
_STUCK_CLAIM_SECONDS = int(os.environ.get("ZOE_REMINDER_STUCK_CLAIM_S", "600"))


# ── A reminder fired late ────────────────────────────────────────────────────────────────────────────────────────────────
# Lateness is measured from the row's own send_at (every writer refuses a past send_at, and a quiet-hours deferral writes a
# NEW row due at quiet end, so a row is only late when zoe-data was down, stalled, or delivery kept failing).
#
# _LATE_AFTER_S (120 s): past this the reminder says when it was due. An on-time fire is a few seconds late at most (the
# scheduler wakes on the due second; the claim and the obligation read are two small queries), and every in-house
# deferral resets send_at (quiet hours, snooze, the same-day 2-minute fallback), so anything past 2 minutes is a real gap.
# It is the stale-one-shot grace Hermes uses (cron/missed_runs.py), and it sits below APScheduler's own 300 s misfire grace,
# so a short restart that APScheduler fires through itself is still worded as late.
#
# _STALE_ONE_SHOT_S (3 h): past this a ONE-SHOT goes to the notification centre as missed instead of being pushed or spoken, and the
# row is consumed. A deploy restart is minutes; hours means zoe-data was down (overnight, a crash loop), and a one-shot about
# a time of day ("at 3 call the school") pushed 3+ hours later arrives out of the blue after its moment has passed. Alarms
# drop a missed ring after 600 s (alarms.MISSED_GRACE_S); a reminder is kept far longer because it can still be acted on,
# and even past the cut-off it is shown, never dropped. A RECURRING reminder (an RRULE, or a time with no date = daily) is
# never stale: it gets ONE late catch-up, worded as late. There is only ever one unfired row per reminder (the scan's
# idempotency read), so a long outage cannot queue one fire per missed occurrence; after it fires the scan schedules the
# next occurrence from NOW. APScheduler's coalesce only matters for interval/cron triggers; a date job has one run time.
_LATE_AFTER_S = 120
_STALE_ONE_SHOT_S = 3 * 60 * 60


def _parse_utc(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _due_words(due_utc: datetime, now_utc: datetime) -> str:
    """When it was due, as said: "9 PM", "9 PM yesterday", "9 PM on Monday" (household clock)."""
    from proactive.triggers.reminder_scan import zoe_now
    due_local, today = zoe_now(due_utc), zoe_now(now_utc).date()
    # Said the way skybridge_service._spoken_clock says a time ("9 PM", "9:30 AM"); not imported from there, because that
    # module drags the whole Skybridge stack into the reminder fire path.
    hour12 = due_local.hour % 12 or 12
    clock = f"{hour12}{f':{due_local.minute:02d}' if due_local.minute else ''} {'PM' if due_local.hour >= 12 else 'AM'}"
    if due_local.date() == today:
        return clock
    if due_local.date() == today - timedelta(days=1):
        return f"{clock} yesterday"
    return f"{clock} on {due_local.strftime('%A')}"


async def _is_recurring_reminder(item_id: str) -> bool:
    """True when the reminder repeats (a supported RRULE, or a time with no date: daily). An unreadable row counts as
    recurring, so a read error delivers the reminder late instead of withholding it."""
    if not item_id:
        return False                    # a bare one-shot nudge (POST /api/proactive/schedule, a tool)
    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT due_date, due_time, recurring_pattern FROM reminders WHERE id = ?", (item_id,)
            ) as cur:
                r = await cur.fetchone()
    except Exception:
        return True
    if r is None:
        return False
    from reminder_recurrence import parse_rrule
    return parse_rrule(r["recurring_pattern"] or "") is not None or bool(r["due_time"] and not r["due_date"])


async def _note_gap(scheduled_id: str, note: str, *, consume: bool = False) -> None:
    """Record a delivery gap on the row's existing ``last_error`` field (``consume`` also marks it fired)."""
    sql = ("UPDATE proactive_scheduled SET last_error = ?, fired = 1 WHERE id = ?" if consume
           else "UPDATE proactive_scheduled SET last_error = ? WHERE id = ?")
    async with _get_compat_db() as db:
        await db.execute(sql, (note[:500], scheduled_id))
        await db.commit()


# What the notification store answers when it did NOT keep the missed notice, and what a reminder is owed then (never lost):
#   _DELIVER_INSTEAD: the store has no centre to put it in (off) or no member to put it for (a panel, a guest, a non-account identity):
#       the reminder is delivered the normal way, as on main;
#   _RETRY: the store failed, or its forgotten-name lookup failed: nothing is known, so the row is kept for a bounded retry;
#   anything else (created, duplicate, and the definite erased / forgotten): the row is consumed, the gap recorded.
_DELIVER_INSTEAD = frozenset({"off", "not_member", "no_member"})
_RETRY = frozenset({"failed", "lookup_failed"})


async def _show_missed(scheduled_id: str, user_id: str, message: str, item_id: str, due_utc: datetime,
                       late_s: int, now_utc: datetime, erase_gen: int | None = None) -> bool:
    """A stale one-shot: into the notification centre as missed (instead of being pushed or spoken), row consumed with the gap recorded.
    When ``ZOE_NOTIFICATIONS`` is off there is no centre: this returns False and the reminder is delivered as on main (said late).

    The write goes through ``notifications_store.create_with_reason`` (the one door): it takes the member's erase gate and drops the
    notice when an erase started or finished since ``erase_gen`` (the generation snapshotted when this fire was claimed, BEFORE the
    reminder's words were read), and it refuses words naming a forgotten entity, both checked at the write itself, so a forget that
    lands between the read and the write leaves nothing stored. The notice id is derived from the scheduled row (``dedupe_id``), so a
    retry after a failed consume finds it already there instead of adding a second one. Only a definite erased / forgotten consumes the row without
    showing it (nothing is owed); off, or no member to show it to (a panel, a guest), returns False so it is delivered as on main; a store or
    lookup failure raises, so the caller keeps the row for a bounded retry. A reminder is never lost because a check errored."""
    import notifications_store  # deferred
    import voice_phrases
    text = voice_phrases.say("reminder_missed", scheduled_id, due=_due_words(due_utc, now_utc), reminder=message)
    nid, why = await notifications_store.create_with_reason(
        user_id, "reminder_missed", "Missed reminder", text, {"reminder_id": item_id} if item_id else None,
        dedupe_id=scheduled_id, scheduled_at=erase_gen)
    if why in _DELIVER_INSTEAD:
        return False
    if why in _RETRY:
        raise RuntimeError("missed reminder could not be shown")
    if nid:
        try:   # the live nudge that makes an open panel reload (content-free, see above); best-effort, the notice is already stored
            from push import broadcaster as _broadcaster
            await _broadcaster.broadcast("all", "notification_created", {"type": "reminder_missed", "delivered": False}, user_id=user_id)
        except Exception:  # noqa: BLE001
            log.debug("reminder_gap: no live nudge for %s", scheduled_id)
    outcome = "shown_missed" if nid or why == "duplicate" else f"dropped_{why}"
    await _note_gap(scheduled_id, f"missed: due {_utc_iso(due_utc)}, found {late_s}s late; "
                    + ("shown as missed, not pushed" if outcome == "shown_missed" else f"not shown ({why})"), consume=True)
    log.warning("reminder_gap scheduled=%s item=%s due=%s late_s=%d outcome=%s",
                scheduled_id, item_id or "-", _utc_iso(due_utc), late_s, outcome)
    return True


def _utc_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_get(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


async def _claim_scheduled_for_fire(scheduled_id: str):
    """Atomically claim an unfired reminder for delivery.

    This is the single gate that makes a reminder fire EXACTLY once across the
    normal scheduled job, the missed-job listener catch-up, and startup
    reconcile: every path runs _fire_reminder, and only the caller whose
    conditional UPDATE matches one row (rowcount==1) delivers. A claim older than
    the stuck timeout is reclaimable so a crash mid-delivery eventually recovers.

    Returns the claimed row (with item_id) if THIS caller won, else None.
    """
    now = datetime.now(timezone.utc)
    stuck_cutoff = _utc_iso(now - timedelta(seconds=_STUCK_CLAIM_SECONDS))
    async with _get_compat_db() as db:
        async with db.execute(
            "UPDATE proactive_scheduled SET claimed_at = ? "
            "WHERE id = ? AND fired = 0 AND (claimed_at IS NULL OR claimed_at < ?) "
            "RETURNING id, user_id, message, item_id, schedule_generation, send_at, attempts",
            (_utc_iso(now), scheduled_id, stuck_cutoff),
        ) as cur:
            row = await cur.fetchone()
        await db.commit()
    return row


async def _reminder_job_superseded(item_id: str, job_generation: int) -> bool:
    """True if a claimed job must NOT deliver because the reminder changed.

    Catches two cases the APScheduler cancel can't (it can't stop an already-
    running coroutine):
      - obligation void: the reminder was deleted / acknowledged / deactivated.
      - schedule superseded: the reminder's due-time/snooze GENERATION advanced
        since this job was scheduled (update/snooze bump it), so this job is for
        a stale time and must self-void rather than fire at the old time.
    On a transient read error we do NOT drop the reminder (return False → deliver).
    """
    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT is_active, acknowledged, deleted, schedule_generation "
                "FROM reminders WHERE id = ?",
                (item_id,),
            ) as cur:
                r = await cur.fetchone()
    except Exception:
        return False
    if r is None:
        return True  # reminder was deleted/purged
    if (not r["is_active"]) or bool(r["acknowledged"]) or bool(r["deleted"]):
        return True
    return (r["schedule_generation"] or 0) != (job_generation or 0)


async def _reminder_generation(item_id: str) -> int:
    """Current schedule_generation of a reminder (0 if none / unknown)."""
    if not item_id:
        return 0
    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT schedule_generation FROM reminders WHERE id = ?", (item_id,)
            ) as cur:
                r = await cur.fetchone()
        return (r["schedule_generation"] or 0) if r else 0
    except Exception:
        return 0


async def _consume_scheduled(scheduled_id: str) -> None:
    """Mark a scheduled row fired WITHOUT delivering (its obligation is void)."""
    try:
        async with _get_compat_db() as db:
            await db.execute(
                "UPDATE proactive_scheduled SET fired = 1 WHERE id = ?", (scheduled_id,)
            )
            await db.commit()
    except Exception:
        log.error("could not consume scheduled %s", scheduled_id)


async def _record_fire_failure_and_release(scheduled_id: str, exc: Exception) -> None:
    """On delivery failure: bump attempts, store last_error, and RELEASE the
    claim (claimed_at=NULL) so reconcile/listener can re-claim immediately. The
    attempts cap (engine._MAX_FIRE_ATTEMPTS) still bounds the retries."""
    try:
        async with _get_compat_db() as db:
            await db.execute(
                "UPDATE proactive_scheduled "
                "SET attempts = COALESCE(attempts, 0) + 1, last_error = ?, claimed_at = NULL "
                "WHERE id = ?",
                (str(exc)[:500], scheduled_id),
            )
            await db.commit()
    except Exception:
        log.error("could not record fire failure for %s", scheduled_id)


def _col(row, key: str) -> str:
    try:
        return row[key] or ""
    except (KeyError, IndexError, TypeError):
        return ""


async def _fire_reminder(pending_id: str, user_id: str = "", message: str = "") -> None:
    """
    Called by APScheduler at the scheduled time (and by listener/reconcile-
    registered catch-up jobs). Imports engine here to avoid circular imports.

    Exactly-once delivery (in the normal case) is enforced by an atomic claim
    BEFORE any side effect:
      1. Claim the row (fired=0 → claimed_at). Lose the claim → another path is
         already delivering this reminder; return without firing.
      2. Re-check the reminder; if it was deleted/acknowledged/deactivated OR its
         schedule generation advanced (rescheduled/snoozed since this job was
         created), consume the row and don't deliver — this voids an in-flight
         old-time job that the APScheduler cancel couldn't stop.
      3. Deliver; fire_notification marks fired=1.
      4. On failure: record attempts/last_error, release the claim, and RE-RAISE
         so APScheduler emits EVENT_JOB_ERROR and reconcile can retry.

    Delivery is at-least-once only in one residual: a crash AFTER external
    delivery but BEFORE fired=1 is written, followed by a stuck-claim recovery
    (>_STUCK_CLAIM_SECONDS later). It is never lost. See module/PR notes.
    """
    from proactive.engine import fire_notification  # deferred import

    import user_erase_gate as _erase_gate
    erase_gens = _erase_gate.snapshot()             # every member's erase generation, BEFORE the claim reads the reminder's text
    claim = await _claim_scheduled_for_fire(pending_id)
    if claim is None:
        log.info("reminder %s already claimed/fired elsewhere — skipping duplicate", pending_id)
        return

    # The job store holds only the row id (a forgotten reminder's text must never sit in APScheduler's persistent store): who it is
    # for and what it says are read from the claimed row. A job registered by an older build still carries both as arguments.
    user_id = user_id or _col(claim, "user_id")
    message = message or _col(claim, "message")
    item_id = claim["item_id"] or ""
    erase_gen = erase_gens.get(user_id, 0)          # the generation as of BEFORE the claim read the reminder's words (see _show_missed)
    job_generation = claim["schedule_generation"] or 0
    if item_id and await _reminder_job_superseded(item_id, job_generation):
        log.info("reminder %s superseded (deleted/ack/inactive/rescheduled) — not delivering", pending_id)
        await _consume_scheduled(pending_id)
        return

    try:
        # Late or stale (see _LATE_AFTER_S / _STALE_ONE_SHOT_S). A claim without send_at (an older row shape) is on time.
        now = datetime.now(timezone.utc)
        due = _parse_utc(_row_get(claim, "send_at"))
        late_exact = (now - due).total_seconds() if due else 0.0     # thresholds compare the exact seconds: 120.9 s is late
        late_s = int(late_exact)                                      # whole seconds, for the records and the log only
        if late_exact > _LATE_AFTER_S:
            if late_exact > _STALE_ONE_SHOT_S and not await _is_recurring_reminder(item_id):
                if await _show_missed(pending_id, user_id, message, item_id, due, late_s, now, erase_gen):
                    return
                # the notification centre is off: no missed notice can be kept, so the reminder is delivered (said late) below
            import voice_phrases
            words = _due_words(due, now)
            if (_row_get(claim, "attempts") or 0) == 0:
                message = voice_phrases.say("reminder_late", pending_id, due=words, reminder=message)
            else:
                message = voice_phrases.say("reminder_late_retry", pending_id, due=words, reminder=message)
            try:   # the record is best-effort here: a failed note must never hold back the reminder itself
                await _note_gap(pending_id, f"late: due {_utc_iso(due)}, fired {late_s}s late")
            except Exception:
                log.warning("reminder_gap: could not record the late fire on %s", pending_id)
            log.warning("reminder_gap scheduled=%s item=%s due=%s late_s=%d outcome=fired_late",
                        pending_id, item_id or "-", _utc_iso(due), late_s)
        await fire_notification(
            user_id=user_id,
            message=message,
            trigger_type="reminder",
            pending_id=pending_id,
            # Pass the claimed item_id through so a quiet-hours reschedule inside
            # fire_notification keeps the reminder link — otherwise the follow-up
            # job has item_id="" and loses the generation/supersede backstop,
            # letting it deliver after the reminder was snoozed/acked/deleted.
            item_id=item_id,
        )
    except Exception as exc:
        log.error("_fire_reminder failed for pending %s: %s", pending_id, exc)
        await _record_fire_failure_and_release(pending_id, exc)
        raise


async def schedule_reminder(
    user_id: str,
    message: str,
    send_at: datetime,
    item_id: str = "",
) -> str:
    """
    Insert a proactive_scheduled row and register an APScheduler job.
    Returns the proactive_scheduled.id.

    The row is stamped with the reminder's CURRENT schedule_generation so a later
    update/snooze (which bumps that generation) makes this job self-void at fire
    time instead of delivering at the now-stale time.
    """
    row_id = str(uuid.uuid4())
    job_id = f"reminder-{row_id}"

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    send_str = send_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    generation = await _reminder_generation(item_id)

    async with _get_compat_db() as db:
        if _GUARD_REMINDER.get() and item_id:
            # The write is conditional on the reminder STILL being there, owned by this caller and live, decided in the SAME
            # statement as the insert: a forget / delete that landed after the caller's re-read cannot be followed by this row
            # (its text would come back). Zero rows inserted -> nothing written, no job. (On PostgreSQL the caller also holds
            # the reminder row ``FOR UPDATE``, so a concurrent delete waits for this commit instead of racing the statement.)
            async with db.execute(
                """INSERT INTO proactive_scheduled
                   (id, user_id, message, trigger_type, send_at, apscheduler_job_id,
                    fired, item_id, schedule_generation)
                   SELECT CAST(? AS TEXT), CAST(? AS TEXT), CAST(? AS TEXT), 'reminder', CAST(? AS TEXT), CAST(? AS TEXT),
                          0, CAST(? AS TEXT), CAST(? AS INTEGER)
                   WHERE EXISTS (SELECT 1 FROM reminders WHERE id = ? AND user_id = ? AND is_active = 1
                                 AND acknowledged = 0 AND deleted = 0)
                   RETURNING id""",
                (row_id, user_id, message, send_str, job_id, item_id, generation, item_id, user_id),
            ) as cur:
                inserted = await cur.fetchone()
            if inserted is None:
                log.info("schedule_reminder: reminder %s is gone or no longer live; nothing scheduled", item_id)
                return NOT_SCHEDULED
            # The create-time schedule obligation is met in the SAME transaction as the row (alembic 0087). Only on this GUARDED path,
            # which is exactly the reminder-backed one: a non-reminder item id (an issue, "board", a digest) never touches ``reminders``.
            import reminder_service  # deferred: the reminders one door owns every write of that table
            await reminder_service.clear_schedule_pending(db, item_id, user_id)
        else:
            await db.execute(
                """INSERT INTO proactive_scheduled
                   (id, user_id, message, trigger_type, send_at, apscheduler_job_id,
                    fired, item_id, schedule_generation)
                   VALUES (?, ?, ?, 'reminder', ?, ?, 0, ?, ?)""",
                (row_id, user_id, message, send_str, job_id, item_id, generation),
            )
        await db.commit()

    # Register the scheduler job AFTER the row exists. Inside ``defer_registration`` (the locked, transactional schedule of
    # ``reminder_scan.schedule_due_reminder``) the registration waits until the transaction has COMMITTED: a job must never
    # run ahead of its row (the claim would find nothing and the reminder would be lost), and a rolled-back row must leave no job.
    pending = _DEFERRED.get()
    if pending is not None:
        async def _after_commit() -> None:
            # The row is committed, but a delete / forget / edit may have landed in the gap and cancelled it (finding no job to
            # remove): register only if the row is still there and unfired. A cancel that lands after THIS check leaves an
            # id-only job whose claim finds no row, so it fires nothing and holds no text.
            if not await _row_still_scheduled(row_id):
                log.info("schedule_reminder: row %s was cancelled before its job was registered; no job", row_id)
                return
            # The row is COMMITTED (it may be all that is left of the reminder: an earlier row and job were replaced in that same
            # transaction): a registration failure here never deletes it. It stays unfired, and the scan / startup reconcile re-arm it.
            return await _register_job_for(row_id, job_id, send_at, user_id, message, send_str, item_id, post_commit=True)

        pending.append(_after_commit)
        return row_id
    await _register_job_for(row_id, job_id, send_at, user_id, message, send_str, item_id)
    return row_id


async def replace_unfired_rows(item_id: str, owner: str) -> None:
    """Inside a locked schedule: delete this member's unfired rows of the reminder IN THE TRANSACTION and cancel their scheduler jobs only AFTER
    it has committed (the deferred list). A failed insert then rolls the deletes back and the ORIGINAL job is still there; a job is
    never removed ahead of the row that replaces it. A job left behind by a failed cancel is id-only and its claim finds no row."""
    async with _get_compat_db() as db:
        async with db.execute("SELECT id, apscheduler_job_id FROM proactive_scheduled WHERE item_id = ? AND fired = 0 AND user_id = ?",
                              (item_id, owner)) as cur:
            old = await cur.fetchall()
        for r in old:
            await db.execute("DELETE FROM proactive_scheduled WHERE id = ?", (r["id"],))
    job_ids = [r["apscheduler_job_id"] or f"reminder-{r['id']}" for r in old]

    async def _drop_old_jobs() -> None:
        for job_id in job_ids:
            try:
                await run_blocking(cancel_job, job_id)
            except Exception:  # noqa: BLE001 - the row is gone: a surviving job fires nothing
                log.exception("replace_unfired_rows: cancelling job %s failed", job_id)

    pending = _DEFERRED.get()
    if pending is not None:
        pending.append(_drop_old_jobs)
    else:
        await _drop_old_jobs()


async def _row_still_scheduled(row_id: str) -> bool:
    """The row exists and is unfired (read on a fresh connection, after the commit)."""
    async with _get_compat_db() as db:
        async with db.execute("SELECT 1 FROM proactive_scheduled WHERE id = ? AND fired = 0", (row_id,)) as cur:
            return await cur.fetchone() is not None


async def _drop_job_if_unwanted(row_id: str, job_id: str, item_id: str, user_id: str) -> None:
    """AFTER a job has been registered (the locked paths' deferred registration runs once their transaction has committed and BOTH locks
    are gone): is it still wanted? Re-read, on the held connection and as a plain read, the scheduled row (still there, unfired) and
    the reminder it is for (exists, same owner, live). If either is gone or not live, REMOVE THE JOB JUST ADDED (that job id only).

    This closes the gap no lock covers: a delete landing between the registration's own checks and the registration itself. The
    ordering argument needs no lock: a delete committed BEFORE this re-read is seen here (we remove our job); one that commits AFTER it
    runs its own cancel next, which finds our job. When the reminder is gone its delete already removed the scheduled row; when it is
    merely not live (e.g. acknowledged) the row is left to the path that owns it (only the job is removed). Never raises."""
    try:
        async with _get_compat_db() as db:
            async with db.execute("SELECT 1 FROM proactive_scheduled WHERE id = ? AND fired = 0", (row_id,)) as cur:
                wanted = await cur.fetchone() is not None
            if wanted and item_id:
                async with db.execute(
                    "SELECT 1 FROM reminders WHERE id = ? AND user_id = ? AND is_active = 1 AND acknowledged = 0 AND deleted = 0",
                    (item_id, user_id),
                ) as cur:
                    wanted = await cur.fetchone() is not None
        if not wanted:
            await run_blocking(cancel_job, job_id)
            log.info("schedule_reminder: row %s is gone or its reminder is no longer live; removed the job just registered", row_id)
    except Exception as exc:  # noqa: BLE001
        log.debug("schedule_reminder: post-registration check skipped for %s (%s)", row_id, type(exc).__name__)


async def _register_job_for(row_id: str, job_id: str, send_at: datetime, user_id: str, message: str, send_str: str,
                            item_id: str = "", *, post_commit: bool = False) -> bool:
    """Register the scheduler job of a row that exists. True when it took.

    ``post_commit`` (the deferred registration of a locked reminder schedule): the row is committed and is the reminder's only
    scheduled row, so a failure must NEVER delete it (that would lose the reminder, the earlier row and job having been replaced in
    the same transaction): it stays unfired, the failure is logged (ids only), and the scan re-arms it (``_rearm_missing_jobs``;
    startup reconcile as well). Returns False then; does not raise.

    Every other caller (an insert then a register outside any lock: the brain's and the proactive route's one-shots, the quiet-hours
    deferral of a non-reminder) is TOLD of the failure by the raise, so it deletes the orphan row it just made: nothing would ever
    re-arm it before a restart, and a send its caller was told failed must not fire later."""
    try:
        await run_blocking(
            register_job,
            func=_fire_reminder,
            run_at=send_at,
            job_id=job_id,
            kwargs={"pending_id": row_id},      # ids only: no reminder text in the job store
        )
    except Exception:
        if post_commit:
            log.exception("schedule_reminder: job registration failed for committed row %s; it stays unfired for the re-arm", row_id)
            return False
        log.exception(
            "schedule_reminder: job registration failed for %s; removing orphan row", row_id
        )
        try:
            async with _get_compat_db() as db:
                await db.execute(
                    "DELETE FROM proactive_scheduled WHERE id = ?", (row_id,)
                )
                await db.commit()
        except Exception:
            log.error("schedule_reminder: failed to remove orphan row %s", row_id)
        raise
    # The job row id AND the reminder id it is for: the scan/create caller logs the reminder id on its own line, so the two
    # lines of one scheduling can be matched (two ids in one second once read as a double schedule).
    log.info("Scheduled reminder %s for user %s at %s (reminder %s)", row_id, user_id, send_str, item_id or "-")
    if post_commit:
        await _drop_job_if_unwanted(row_id, job_id, item_id, user_id)
    return True


async def cancel_reminder(scheduled_id: str) -> bool:
    """Cancel a scheduled reminder by its proactive_scheduled.id.

    Cancels the APScheduler job FIRST, then deletes the DB row only once the job
    is CONFIRMED gone — either removed now (REMOVED) or already absent (ABSENT).
    Deleting the row before cancelling (the old order) could leave an orphan job
    that still fires against a row that no longer exists.

    A real cancel failure (transient jobstore error) propagates out of
    cancel_job: we do NOT delete the row, so the reminder is not silently
    orphaned and the error surfaces to the caller. Returns True only when a live
    job was actually removed; False when the job was already absent.
    """
    async with _get_compat_db() as db:
        async with db.execute(
            "SELECT apscheduler_job_id FROM proactive_scheduled WHERE id = ?",
            (scheduled_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return False
    job_id = row["apscheduler_job_id"]

    # May raise on a real scheduler failure — intentionally NOT caught, so the
    # DB row below is reached only after a confirmed REMOVED/ABSENT outcome.
    result = await run_blocking(cancel_job, job_id)

    async with _get_compat_db() as db:
        await db.execute(
            "DELETE FROM proactive_scheduled WHERE id = ?", (scheduled_id,)
        )
        await db.commit()

    if result is CancelResult.ABSENT:
        log.warning(
            "cancel_reminder: scheduler job %s was already absent; removed stale row %s",
            job_id, scheduled_id,
        )
    return result is CancelResult.REMOVED


async def cancel_reminder_jobs(reminder_id: str) -> int:
    """Cancel EVERY unfired scheduled reminder + APScheduler job for a reminder.

    Keyed on proactive_scheduled.item_id == reminder_id. Call this whenever a
    reminder's due-time or state changes (update / snooze / acknowledge / delete)
    so a job scheduled for the OLD due-time can never fire against the mutated
    row. Returns the number of scheduled rows acted on.

    Airtight on partial failure: if APScheduler removal raises for a row, we
    still CONSUME the row (mark fired=1) so any surviving orphan job's atomic
    claim finds nothing to deliver — the stale old-time fire can't slip through.
    """
    async with _get_compat_db() as db:
        async with db.execute(
            "SELECT id FROM proactive_scheduled WHERE item_id = ? AND fired = 0",
            (reminder_id,),
        ) as cur:
            rows = await cur.fetchall()

    count = 0
    for r in rows:
        try:
            await cancel_reminder(r["id"])
            count += 1
        except Exception:
            log.exception("cancel_reminder_jobs: failed to cancel scheduled %s; "
                          "neutralizing row so the orphan job can't fire", r["id"])
            await _consume_scheduled(r["id"])
            count += 1
    return count
