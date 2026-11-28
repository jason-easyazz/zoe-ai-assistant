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
# _STALE_ONE_SHOT_S (3 h): past this a ONE-SHOT is not pushed at all. It goes to the notification centre as missed and the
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


async def _show_missed(scheduled_id: str, user_id: str, message: str, item_id: str, due_utc: datetime,
                       late_s: int, now_utc: datetime) -> None:
    """A stale one-shot: into the notification centre as missed, row consumed with the gap recorded. Not pushed, not spoken.
    Raises when the notification cannot be written, so the caller's failure path keeps the row for a bounded retry."""
    import voice_phrases
    from proactive.engine import insert_in_app_notification  # deferred import
    text = voice_phrases.say("reminder_missed", scheduled_id, due=_due_words(due_utc, now_utc), reminder=message)
    if not await insert_in_app_notification(user_id, "Missed reminder", text):
        raise RuntimeError("missed reminder could not be shown")
    await _note_gap(scheduled_id, f"missed: due {_utc_iso(due_utc)}, found {late_s}s late; shown as missed, not pushed",
                    consume=True)
    log.warning("reminder_gap scheduled=%s item=%s due=%s late_s=%d outcome=shown_missed",
                scheduled_id, item_id or "-", _utc_iso(due_utc), late_s)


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
            "RETURNING id, item_id, schedule_generation, send_at, attempts",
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


async def _fire_reminder(pending_id: str, user_id: str, message: str) -> None:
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

    claim = await _claim_scheduled_for_fire(pending_id)
    if claim is None:
        log.info("reminder %s already claimed/fired elsewhere — skipping duplicate", pending_id)
        return

    item_id = claim["item_id"] or ""
    job_generation = claim["schedule_generation"] or 0
    if item_id and await _reminder_job_superseded(item_id, job_generation):
        log.info("reminder %s superseded (deleted/ack/inactive/rescheduled) — not delivering", pending_id)
        await _consume_scheduled(pending_id)
        return

    try:
        # Late or stale (see _LATE_AFTER_S / _STALE_ONE_SHOT_S). A claim without send_at (an older row shape) is on time.
        now = datetime.now(timezone.utc)
        due = _parse_utc(_row_get(claim, "send_at"))
        late_s = int((now - due).total_seconds()) if due else 0
        if late_s > _LATE_AFTER_S:
            if late_s > _STALE_ONE_SHOT_S and not await _is_recurring_reminder(item_id):
                await _show_missed(pending_id, user_id, message, item_id, due, late_s, now)
                return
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
        await db.execute(
            """INSERT INTO proactive_scheduled
               (id, user_id, message, trigger_type, send_at, apscheduler_job_id,
                fired, item_id, schedule_generation)
               VALUES (?, ?, ?, 'reminder', ?, ?, 0, ?, ?)""",
            (row_id, user_id, message, send_str, job_id, item_id, generation),
        )
        await db.commit()

    # Register the scheduler job AFTER the row exists. If registration fails the
    # row would otherwise linger as a "scheduled" reminder that can never fire,
    # so compensate by deleting the orphan row before re-raising.
    try:
        await run_blocking(
            register_job,
            func=_fire_reminder,
            run_at=send_at,
            job_id=job_id,
            kwargs={"pending_id": row_id, "user_id": user_id, "message": message},
        )
    except Exception:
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
    log.info("Scheduled reminder %s for user %s at %s", row_id, user_id, send_str)
    return row_id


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


async def reschedule_reminder(scheduled_id: str, new_send_at: datetime) -> bool:
    """Snooze / reschedule a reminder. Returns True on success."""
    # Read BEFORE cancelling (cancel deletes the DB row).
    async with _get_compat_db() as db:
        async with db.execute(
            "SELECT user_id, message, item_id FROM proactive_scheduled WHERE id = ?",
            (scheduled_id,),
        ) as cur:
            row = await cur.fetchone()

    if row is None:
        log.warning("reschedule_reminder: %s not found", scheduled_id)
        return False

    await cancel_reminder(scheduled_id)
    await schedule_reminder(
        user_id=row["user_id"],
        message=row["message"],
        send_at=new_send_at,
        item_id=row["item_id"] or "",
    )
    return True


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
