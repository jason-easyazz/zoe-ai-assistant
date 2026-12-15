"""
Proactive Engine — coordinates all trigger tiers.

Tier 1: APScheduler fires _fire_reminder() directly (via scheduler.py).
Tier 2: Slow async loop polls the registered triggers every interval.

Public API:
    start_proactive_engine()   — call from main.py lifespan
    stop_proactive_engine()    — call on shutdown
    fire_notification()        — called by Tier 1 jobs AND REST endpoint
"""
from __future__ import annotations

import asyncio
import logging
import os
import zoneinfo

import kernel_door
from datetime import datetime, timedelta, timezone
from typing import Any


from db_compat import get_compat_db as _get_compat_db
from proactive.composer import compose_message
from proactive.session_utils import create_pending
from proactive.scheduler import start_scheduler, stop_scheduler
from proactive.triggers.base import ProactiveTrigger

log = logging.getLogger(__name__)

# Slow-loop poll interval in seconds.  Override with env var.
SLOW_LOOP_INTERVAL = int(os.environ.get("ZOE_PROACTIVE_SLOW_LOOP_S", "300"))

# Quiet hours: no pushes between 22:00 and 07:00 local time (ZOE_TIMEZONE).
_QUIET_START = int(os.environ.get("ZOE_QUIET_START_HOUR", "22"))
_QUIET_END = int(os.environ.get("ZOE_QUIET_END_HOUR", "7"))
_ZOE_TZ = zoneinfo.ZoneInfo(os.environ.get("ZOE_TIMEZONE", "Australia/Perth"))

# Registered Tier 2 trigger instances.
_slow_triggers: list[ProactiveTrigger] = []
_slow_loop_task: asyncio.Task | None = None
_cleanup_loop_task: asyncio.Task | None = None

# Set once the missed/error job listeners are attached to the live scheduler.
_listeners_installed: bool = False
# Event loop the engine started on — used to marshal scheduler-thread job
# events back onto the loop safely.
_engine_loop: asyncio.AbstractEventLoop | None = None

# APScheduler job-id prefix for one-shot reminders (see schedule_reminder).
_REMINDER_JOB_PREFIX = "reminder-"
# Give up re-firing a reminder after this many failed attempts so a poison
# reminder can't re-fire on every restart forever.
_MAX_FIRE_ATTEMPTS = int(os.environ.get("ZOE_REMINDER_MAX_ATTEMPTS", "5"))

# Catch-up pacing. After a restart every reminder missed while zoe-data was down is recovered at once (the missed-job
# listener and start-up reconcile each re-register theirs to fire NOW), so twenty missed reminders used to land in the same
# second. At most _CATCH_UP_IMMEDIATE fire at once; each later one is _CATCH_UP_SPACING after the one before, in the order
# they are recovered (due-time order: APScheduler hands over its due jobs sorted by run time, reconcile sorts by send_at).
# A burst ends once its last slot is more than one spacing in the past. Numbers from OpenClaw's boundedCatchup (5 at once,
# 5 s apart). A reminder still inside APScheduler's own misfire grace (scheduler.py, 300 s) is run by APScheduler directly
# and is not paced: only what came due in that 5-minute window can be in that set.
_CATCH_UP_IMMEDIATE = 5
_CATCH_UP_SPACING = timedelta(seconds=5)
_catch_up_burst: dict[str, Any] = {"count": 0, "last": None}


def _catch_up_slot(now: datetime) -> datetime:
    """The run time for the next catch-up fire: ``now`` for the first five of a burst, then one spacing after the last."""
    last = _catch_up_burst["last"]
    if last is None or now - last > _CATCH_UP_SPACING:
        _catch_up_burst["count"], last = 0, None          # idle long enough: a fresh burst
    n = _catch_up_burst["count"]
    _catch_up_burst["count"] = n + 1
    # spaced from the previous slot (never more than one spacing in the past here, so the slot is never before now)
    slot = now if n < _CATCH_UP_IMMEDIATE else (last or now) + _CATCH_UP_SPACING
    _catch_up_burst["last"] = max(slot, last or slot)
    return slot


def register_trigger(trigger: ProactiveTrigger) -> None:
    """Register a Tier 2 slow-loop trigger.

    Idempotent by trigger_type: a lifespan restart / test reload re-runs the
    registration block, and without this guard each trigger would be appended
    again and fire duplicate notifications every slow-loop cycle.
    """
    if any(t.trigger_type == trigger.trigger_type for t in _slow_triggers):
        log.debug("Trigger %s already registered; skipping duplicate", trigger.trigger_type)
        return
    _slow_triggers.append(trigger)
    log.info("Registered trigger: %s", trigger.trigger_type)


def _is_in_quiet_hours(now: datetime | None = None) -> bool:
    """True inside the household quiet window. ``now`` (tz-aware) lets a caller
    that already holds a clock reading (brief-on-arrival) judge the same instant."""
    hour = (now.astimezone(_ZOE_TZ) if now is not None else datetime.now(_ZOE_TZ)).hour
    if _QUIET_START > _QUIET_END:
        # Spans midnight, e.g. 22–7.
        return hour >= _QUIET_START or hour < _QUIET_END
    return _QUIET_START <= hour < _QUIET_END


async def fire_notification(
    user_id: str,
    message: str,
    trigger_type: str = "scheduled",
    pending_id: str | None = None,
    context: dict[str, Any] | None = None,
    item_id: str = "",
) -> None:
    """
    Core notification dispatch:
      1. Check quiet hours (skip if quiet, unless force_send in context).
      2. Optionally compose a richer message via the LLM.
      3. Create a proactive_pending row (lazy session, claimed on tap).
      4. Send a push notification with the deep-link URL.
      5. Mark proactive_scheduled as fired (if pending_id given).
    """
    ctx = context or {}
    force = ctx.get("force_send", False)

    if not force and _is_in_quiet_hours():
        log.info("Quiet hours active — deferring notification for user %s", user_id)
        # Reschedule for the start of the next quiet-end window.
        now_local = datetime.now(_ZOE_TZ)
        next_ok = now_local.replace(hour=_QUIET_END, minute=0, second=0, microsecond=0)
        if next_ok <= now_local:
            next_ok += timedelta(days=1)
        try:
            from proactive.triggers.reminders import schedule_reminder
            if trigger_type == "reminder" and item_id:
                # ONLY the reminder job (``_fire_reminder`` passes ``trigger_type="reminder"`` and the claimed row's ``item_id``, a
                # row of ``reminders``) takes the locked path: the follow-up is scheduled under the reminder's lock from the row as
                # it is NOW, so a forgotten or deleted reminder writes nothing and its text does not come back from the claimed
                # row's copy. ``None`` = not scheduled = the reminder is gone or no longer this member's / live: dropping the
                # follow-up is right, and the old row is then marked fired below (nothing is left to deliver). No caller of a
                # reminder notification holds a pooled connection here (the job's claim and supersede checks release theirs), so the
                # ``db=None`` locked section borrows exactly ONE connection and everything in it runs on that one.
                from proactive.triggers.reminder_scan import schedule_reminder_at
                await schedule_reminder_at(None, item_id, user_id, next_ok.astimezone(timezone.utc),
                                           unlocked_row={"user_id": user_id, "title": message}, message=message)
            else:
                # Every other notification (morning / evening / weekly, ``flag_needs_human_review``'s issue id or "board", ...):
                # exactly main's deferral. Their ``item_id`` is not a reminders row, so no locked path and no reminder lookup.
                await schedule_reminder(
                    user_id=user_id,
                    message=message,
                    send_at=next_ok.astimezone(timezone.utc),
                    item_id=item_id,
                )
            # Only mark the OLD scheduled row fired once the follow-up job is
            # actually registered. If schedule_reminder fails, leave this row
            # unfired (and still claimed) rather than losing the notification:
            # reconcile_scheduled_jobs() only re-registers unfired rows, and this
            # keeps the row visible to it once the claim goes stale, instead of
            # being permanently invisible to every recovery path (this is the
            # same stuck-claim residual documented in _fire_reminder's docstring,
            # not a new failure mode). This matters most for item_id='' one-shot
            # nudges (POST /api/proactive/schedule): reminder_scan's recovery only
            # covers item_id != '' rows sourced from the `reminders` table, so a
            # lost item_id='' row had no recovery path at all.
            if pending_id:
                async with _get_compat_db() as db:
                    await db.execute(
                        "UPDATE proactive_scheduled SET fired = 1 WHERE id = ?", (pending_id,)
                    )
                    await db.commit()
        except Exception as _qe:
            log.error(
                "quiet-hours reschedule failed for pending %s (user %s): row left unfired "
                "for stuck-claim recovery: %s",
                pending_id, user_id, _qe,
            )
        return

    # LLM-compose only for non-reminder types (reminders already have a good message).
    if trigger_type not in ("reminder", "scheduled") and ctx:
        message = await compose_message(trigger_type, ctx, fallback=message)

    # Always create a proactive_pending row — this is the id used by claim_pending()
    # for tap-to-session.  The pending_id parameter is the proactive_scheduled.id and
    # is only used below to mark that row as fired; it must NOT be used as the URL id.
    pid = await create_pending(
        user_id=user_id,
        message=message,
        trigger_type=trigger_type,
        item_id=item_id,
        context=ctx,
    )

    # P-W2.2 spoken delivery — ADDITIVE, never a replacement: the push below is
    # always sent regardless of what happens in here, and the adapter never
    # raises (any spoken-path failure must not block the push).
    await _maybe_speak_notification(
        user_id=user_id, message=message, trigger_type=trigger_type,
        guest_safe_message=ctx.get("spoken_guest_safe"), pending_id=pid,
    )

    deep_link = f"/chat.html?p={pid}"
    # Phone delivery (reminder_delivery.py, ZOE_REMINDER_PHONE_DELIVERY, default off = this branch never runs the seam):
    # "on" moves reminder web push into the seam (owner-only, opt-in, adults, quiet hours, neutral text) and adds Telegram.
    phone = _reminder_phone_mode() if trigger_type == "reminder" else "off"
    if phone == "on":
        subscribers_reached = await _deliver_to_phone(user_id, message, item_id, pending_id or pid, deep_link, dry=False)
    else:
        subscribers_reached = await _send_push(user_id=user_id, message=message, extra={"url": deep_link})
        if phone == "shadow":
            await _deliver_to_phone(user_id, message, item_id, pending_id or pid, deep_link, dry=True)
    in_app_fallback_ok = False

    # If no WebSocket subscribers received the push, fall back to an in-app
    # notification so the reminder appears in the notification centre when the
    # user next opens the app.
    if subscribers_reached == 0 and trigger_type == "reminder":
        in_app_fallback_ok = await insert_in_app_notification(user_id, "Reminder", message)
        if in_app_fallback_ok:
            log.info("reminder fallback: in-app notification created for user %s (no WS subscribers)", user_id)

    delivered = subscribers_reached > 0 or in_app_fallback_ok
    if pending_id:
        async with _get_compat_db() as db:
            await db.execute(
                "UPDATE proactive_scheduled SET fired = 1 WHERE id = ?", (pending_id,)
            )
            await db.commit()
        if trigger_type == "reminder" and not delivered:
            log.warning(
                "reminder scheduled %s marked fired without push/in-app delivery for user %s",
                pending_id,
                user_id,
            )


async def insert_in_app_notification(user_id: str, title: str, message: str) -> bool:
    """One row in the notification centre (``notifications``) plus the live ``notification_created`` nudge that makes an open
    panel reload it. Shown, never spoken and never pushed to a phone. Used by the no-subscriber reminder fallback above and by a
    stale missed reminder (``triggers/reminders._show_missed``). Returns False (logged) when the insert failed; never raises."""
    try:
        import uuid as _uuid
        from push import broadcaster as _broadcaster  # deferred to avoid circular imports
        _new_id = str(_uuid.uuid4())
        async with _get_compat_db() as db:
            await db.execute(
                """INSERT INTO notifications
                   (id, user_id, type, title, message, delivered, created_at)
                   VALUES (?, ?, 'reminder', ?, ?, 0, ?)""",
                (_new_id, user_id, title, message, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            )
            await db.commit()
        await _broadcaster.broadcast("all", "notification_created", {"id": _new_id, "type": "reminder", "title": title, "message": message, "delivered": False}, user_id=user_id)
        return True
    except Exception as _fe:
        log.warning("reminder fallback: in-app insert failed: %s", _fe)
        return False


def _spoken_enabled() -> bool:
    """P-W2.2 flag: ZOE_PROACTIVE_SPOKEN, default OFF. Read at call time so an
    .env flip + restart (or a test) needs no module reload."""
    return os.environ.get("ZOE_PROACTIVE_SPOKEN", "").strip().lower() in ("1", "true", "yes", "on")


def _spoken_triggers() -> set[str]:
    """Comma-separated trigger allowlist (ZOE_PROACTIVE_SPOKEN_TRIGGERS),
    default morning_checkin only."""
    raw = os.environ.get("ZOE_PROACTIVE_SPOKEN_TRIGGERS", "morning_checkin")
    return {t.strip() for t in raw.split(",") if t.strip()}


async def _speak_on_panel(
    *, user_id: str, panel_id: str, message: str, trigger_type: str,
    claim_id: str | None = None,
) -> tuple[str, str, str | None]:
    """Deliver ``message`` to BOTH spoken lanes for ``panel_id``; never raises.

    Returns ``(panel_outcome, daemon_outcome, announcement_id)``. The lanes are
    independent: a failure in one is reported in its outcome and never blocks
    the other. Shared by the P-W2.2 adapter below and the B2.1
    brief-on-arrival path (``proactive/arrival.py``), so both speak through
    the same mechanics and log the same per-lane outcomes.

    ``claim_id`` (a ``proactive_responses`` row, brief-on-arrival only): the
    announcement insert and the claim's ``announcement_id`` link commit in ONE
    transaction, so a queued brief is never left unlinked from its claim.
    """
    ann_id: str | None = None
    # Lane 1: kiosk toast (panel_announce). Guarded separately so a
    # failure here never blocks the daemon queue below (or vice versa).
    panel_outcome = "enqueued"
    try:
        import ui_orchestrator as _ui_orchestrator
        async with _get_compat_db() as db:
            await _ui_orchestrator.enqueue_ui_action(
                db,
                user_id=user_id,
                action_type="panel_announce",
                payload={"message": message},
                requested_by="proactive",
                panel_id=panel_id,
            )
    except Exception as exc:
        panel_outcome = f"error:{exc}"
    # Lane 2: the daemon speaker queue (P-W2.3) — on its own pooled
    # connection so a failed lane-1 transaction can't poison this insert.
    daemon_outcome = "queued"
    try:
        import voice_announce as _voice_announce
        async with _get_compat_db() as db:
            if claim_id is None:
                ann_id = await _voice_announce.enqueue_announcement(
                    db,
                    user_id=user_id,
                    panel_id=panel_id,
                    message=message,
                    trigger_type=trigger_type,
                )
            else:
                async with db.transaction():
                    queued = await _voice_announce.enqueue_announcement(
                        db,
                        user_id=user_id,
                        panel_id=panel_id,
                        message=message,
                        trigger_type=trigger_type,
                        commit=False,
                    )
                    await db.execute(
                        "UPDATE proactive_responses SET announcement_id = ?, spoken_at = ? "
                        "WHERE id = ?",
                        (queued, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         claim_id),
                    )
                ann_id = queued
    except Exception as exc:
        daemon_outcome = f"error:{exc}"
    return panel_outcome, daemon_outcome, ann_id


async def _maybe_speak_notification(
    user_id: str, message: str, trigger_type: str, guest_safe_message: str | None = None,
    pending_id: str | None = None,
) -> None:
    """P-W2.2/P-W2.3 spoken-delivery adapter: if the flag is ON, the trigger is
    allowlisted, and the user has a fresh foreground panel session
    (proactive.presence.panel_presence), deliver the composed message to BOTH
    spoken lanes:

      1. a ``panel_announce`` UI action — the kiosk toast (+ best-effort
         browser TTS, honestly reported in its ack since P-W2.3);
      2. a row in the daemon announcement queue (``voice_announce``) — the
         lane that actually reaches the SPEAKER: the Pi voice daemon polls
         ``GET /api/voice/announcements`` with its device token and plays the
         text through its proven TTS/playback path (P-W2.3; the browser lane
         alone 401'd silently — kiosk guests can't call /api/voice/speak).

    Contract (binding, see services/zoe-data/AGENTS.md):
      * ADDITIVE — the push in fire_notification is always still sent; this
        never replaces it.
      * NEVER raises — any failure in EITHER lane is logged (the
        PROACTIVE_SPOKEN line, with per-lane outcome) and swallowed so the
        mandatory push path — and the other lane — is untouched.
      * Flag OFF is byte-identical behaviour: immediate return, no DB access,
        no imports.
      * Presence TIER picks the payload: ``owner`` speaks ``message``;
        ``bound_guest`` (the member's panel is on but held by the kiosk guest,
        so the member is not confirmed there) speaks ONLY the trigger's
        non-sensitive ``guest_safe_message`` — or nothing if it has none; the
        full brief stays in the push + proactive_pending for the member's chat.
    """
    try:
        if not _spoken_enabled():
            return
        if trigger_type not in _spoken_triggers():
            return
        # Deferred imports: keep flag-OFF free of them and avoid import cycles
        # (ui_orchestrator pulls in push.broadcaster, same reason _send_push
        # defers routers.push).
        import proactive.presence as _presence
        tier, panel_id = await _presence.panel_presence_tier(user_id)
        if tier == _presence.TIER_BOUND_GUEST:
            message = _presence.message_for_tier(tier, message, guest_safe_message)
            if not message:
                log.info("PROACTIVE_SPOKEN trigger=%s user=%s panel=%s tier=%s "
                         "outcome=no_guest_safe_text", trigger_type, user_id, panel_id, tier)
                return
        elif tier != _presence.TIER_OWNER or not panel_id:
            log.info("PROACTIVE_SPOKEN trigger=%s user=%s panel=none outcome=absent",
                     trigger_type, user_id)
            return
        claim_id = None
        if tier == _presence.TIER_OWNER and trigger_type == "morning_checkin":
            # B2.1: with brief-on-arrival on, the full brief is spoken at most
            # once per member per day by EITHER path — the same UNIQUE claim
            # row (a no-op, no DB, with that flag off).
            from proactive import arrival as _arrival
            # A claim error fails CLOSED (outcome=claim_error): the push below
            # in fire_notification is still sent, only the spoken lanes skip.
            verdict, claim_id = await _arrival.claim_scheduled_brief(
                user_id=user_id, panel_id=panel_id, pending_id=pending_id,
            )
            if verdict != "speak":
                log.info("PROACTIVE_SPOKEN trigger=%s user=%s panel=%s outcome=%s tier=%s",
                         trigger_type, user_id, panel_id, verdict, tier)
                return
        panel_outcome, daemon_outcome, _ann_id = await _speak_on_panel(
            user_id=user_id, panel_id=panel_id, message=message, trigger_type=trigger_type,
            claim_id=claim_id,
        )
        log.info("PROACTIVE_SPOKEN trigger=%s user=%s panel=%s outcome=%s daemon_queue=%s tier=%s",
                 trigger_type, user_id, panel_id, panel_outcome, daemon_outcome, tier)
    except Exception as exc:
        log.warning("PROACTIVE_SPOKEN trigger=%s user=%s outcome=error err=%s",
                    trigger_type, user_id, exc)


def _reminder_phone_mode() -> str:
    try:
        import reminder_delivery
        return reminder_delivery.mode()
    except Exception:  # noqa: BLE001 - cannot read the flag = off
        return "off"


async def _deliver_to_phone(user_id: str, message: str, item_id: str, dedupe_id: str, url: str, *, dry: bool) -> int:
    """The reminder's phone fan-out; returns the web-push count (the in-app fallback below reads it). Never raises."""
    try:
        import reminder_delivery
        sensitive = await reminder_delivery.reminder_sensitive(item_id)
        res = await reminder_delivery.deliver(user_id, "reminder", message, "", dedupe_id=dedupe_id, sensitive=sensitive,
                                              url=url, dry_run=dry)
        return res.web_push_sent
    except Exception as exc:  # noqa: BLE001
        log.error("reminder phone delivery failed (%s)", type(exc).__name__)
        return 0


async def _send_push(user_id: str, message: str, extra: dict | None = None) -> int:
    """Internal: import push router and call send_push_to_user. Returns subscriber count reached."""
    try:
        from routers.push import send_push_to_user  # deferred to avoid circular imports
        return await send_push_to_user(user_id=user_id, message=message, extra=extra or {}) or 0
    except Exception as exc:
        log.error("_send_push failed for user %s: %s", user_id, exc)
        return 0


@kernel_door.detached       # a loop for the life of the process: each step that can reach a door opens its own scope
async def _slow_loop() -> None:
    """Tier 2 loop: poll registered triggers every SLOW_LOOP_INTERVAL seconds.

    POOL DISCIPLINE: a pooled connection is held ONLY for the discrete
    trigger.check() DB reads, never across fire_notification() — which can run
    an LLM compose_message call plus push delivery, each potentially tens of
    seconds. Firing multiple Tier-2 results in one cycle while pinning a pool
    slot for the whole cycle risks pool exhaustion (same class of bug fixed in
    450f45c3 for idle-consolidation).

    The whole iteration body is wrapped in try/except so a transient failure
    (including the connection acquisition itself) is logged and the loop keeps
    running, rather than the acquisition exception escaping the while-True and
    silently killing this background task for the rest of the process
    lifetime.
    """
    log.info("Proactive slow loop started (interval=%ss)", SLOW_LOOP_INTERVAL)
    while True:
        await asyncio.sleep(SLOW_LOOP_INTERVAL)
        try:
            if _is_in_quiet_hours():
                # Silent bookkeeping still runs: a promise due at 23:00 is checked at 23:00, not apologised for at 07:00. Nothing here
                # speaks - the sweep writes rows and queues pull candidates; a late reminder it makes is fired through
                # fire_notification, which defers inside the quiet window.
                await _commitments_step()
                continue

            # Step 1: short-lived conn — run every trigger.check(), then release
            # before any fire_notification() (LLM + push) work happens.
            pending: list[Any] = []
            async with _get_compat_db() as db:
                for trigger in _slow_triggers:
                    try:
                        results = await trigger.check(db)
                        pending.extend(results)
                    except Exception as exc:
                        log.error("Trigger %s raised: %s", trigger.trigger_type, exc)

            # Step 2: NO pooled connection held across compose_message/push.
            for r in pending:
                try:
                    await fire_notification(
                        user_id=r.user_id,
                        message=r.message,
                        trigger_type=r.trigger_type,
                        item_id=r.item_id,
                        context=r.context,
                    )
                except Exception as exc:
                    log.error("fire_notification failed for trigger result (user=%s, type=%s): %s",
                              getattr(r, "user_id", "?"), getattr(r, "trigger_type", "?"), exc)

            # Step 3: B2.1 brief-on-arrival response signal. Flag-dark: an
            # immediate no-op (no DB) unless ZOE_PROACTIVE_BRIEF_ON_ARRIVAL is on.
            try:
                from proactive.arrival import evaluate_pending_responses
                await evaluate_pending_responses()
            except Exception as exc:
                log.warning("brief-on-arrival response sweep failed: %s", exc)

            # Step 4: pull-not-push inbox PR 1 — close delivery-ledger rows whose
            # evidence is in. Flag-dark: an immediate no-op (no DB) unless
            # ZOE_PROACTIVE_LEDGER is on. Writes a table only; never speaks.
            try:
                from proactive.ledger import sweep as ledger_sweep
                await ledger_sweep()
            except Exception as exc:
                log.warning("delivery-ledger sweep failed: %s", exc)

            # Step 4b: outcome edges (ZOE_OUTCOME_EDGES, default OFF = immediate no-op): a raised loop the member
            # resolved is `acted`; an edge nothing decided in 24 h is `unknown`. Writes a table only.
            try:
                from proactive.outcome_edges import sweep as outcome_edges_sweep
                await outcome_edges_sweep()
            except Exception as exc:
                log.warning("outcome-edges sweep failed: %s", exc)

            # Step 5: Zoe's own promises (commitments.py, ZOE_COMMITMENTS = off | shadow | enforce, default shadow). Checks the
            # timed promises that are now due: kept, fulfilled through the reminder path, or queued to be owned up to in the pull.
            # Shadow logs and acts on nothing. Never speaks; never raises.
            await _commitments_step()
        except Exception as exc:
            # Covers connection-acquisition failures (e.g. transient pool
            # exhaustion / DB restart) that would otherwise escape this loop
            # and permanently kill the Tier-2 background task.
            log.error("_slow_loop iteration failed: %s", exc)
            await asyncio.sleep(min(SLOW_LOOP_INTERVAL, 30))


@kernel_door.fresh          # one sweep = one unit of work, with its own request scope
async def _commitments_step() -> None:
    """The commitment tracker's due-check (commitments.py). Runs every slow tick, quiet hours included. Never raises."""
    try:
        from commitments import sweep as commitments_sweep
        await commitments_sweep()
    except Exception as exc:
        log.warning("commitments sweep failed: %s", exc)


async def _cleanup_expired_pending() -> None:
    """Periodically prune expired, unclaimed proactive_pending rows."""
    while True:
        await asyncio.sleep(3600)
        try:
            async with _get_compat_db() as db:
                async with db.execute(
                    "DELETE FROM proactive_pending WHERE claimed = 0 AND expires_at < ?",
                    (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),),
                ) as cur:
                    deleted = cur.rowcount
                await db.commit()
            if deleted:
                log.info("Pruned %d expired proactive_pending rows", deleted)
        except Exception as exc:
            log.warning("cleanup_expired_pending: %s", exc)


def _suppress_scheduler_not_running(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """Swallow APScheduler's double-shutdown error that occurs on rapid restarts."""
    exc = context.get("exception")
    if exc is not None and exc.__class__.__name__ == "SchedulerNotRunningError":
        return
    loop.default_exception_handler(context)


# Columns migration 0012 must have added before the claim/generation logic works.
_REQUIRED_PROACTIVE_COLUMNS = {
    "proactive_scheduled": ["attempts", "last_error", "claimed_at", "schedule_generation"],
    "reminders": ["schedule_generation"],
}


async def verify_proactive_schema() -> list[str]:
    """Return the list of required columns that are MISSING (empty list = OK).

    The claim/reconcile/generation logic reads attempts/last_error/claimed_at/
    schedule_generation; if migration 0012 hasn't run those queries error and
    reminders would silently fail to deliver. Startup uses this to make the
    dependency explicit and non-silent (see main.py) rather than failing quietly.
    """
    missing: list[str] = []
    async with _get_compat_db() as db:
        for table, cols in _REQUIRED_PROACTIVE_COLUMNS.items():
            async with db.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
                (table,),
            ) as cur:
                have = {r["column_name"] for r in await cur.fetchall()}
            missing.extend(f"{table}.{c}" for c in cols if c not in have)
    return missing


def start_proactive_engine() -> None:
    """Start APScheduler (Tier 1) and the slow loop (Tier 2).

    Idempotent: a second call (lifespan restart / test reload) reuses the
    existing scheduler, listeners, and background loops instead of spawning
    duplicates that would each fire notifications.
    """
    global _slow_loop_task, _cleanup_loop_task, _engine_loop
    try:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(_suppress_scheduler_not_running)
        _engine_loop = loop
    except RuntimeError:
        _engine_loop = None
    start_scheduler()
    _install_job_listeners()
    # Only (re)create a background task if one isn't already alive — a leaked
    # second loop would double-fire every Tier-2 trigger.
    if _slow_loop_task is None or _slow_loop_task.done():
        _slow_loop_task = asyncio.ensure_future(_slow_loop())
    if _cleanup_loop_task is None or _cleanup_loop_task.done():
        _cleanup_loop_task = asyncio.ensure_future(_cleanup_expired_pending())
    log.info("Proactive engine started")


def stop_proactive_engine() -> None:
    """Shut down APScheduler and the slow loop."""
    global _slow_loop_task, _cleanup_loop_task, _listeners_installed
    stop_scheduler()
    # Listeners live on the scheduler instance, which stop_scheduler() discards;
    # clear the flag so a later start re-attaches them to the fresh scheduler.
    _listeners_installed = False
    if _slow_loop_task is not None:
        _slow_loop_task.cancel()
        _slow_loop_task = None
    if _cleanup_loop_task is not None:
        _cleanup_loop_task.cancel()
        _cleanup_loop_task = None
    log.info("Proactive engine stopped")


# --------------------------------------------------------------------------- #
# Missed/error job recovery (Tier 1 reliability)
# --------------------------------------------------------------------------- #
def _install_job_listeners() -> None:
    """Attach missed/error listeners to the live scheduler (once per scheduler).

    A one-shot reminder job that misfires (service down longer than
    misfire_grace_time) is otherwise dropped permanently; the missed listener
    re-fires it. The error listener surfaces a reminder that raised so it isn't
    silently lost (the DB row stays unfired and reconciliation retries it).
    """
    global _listeners_installed
    if _listeners_installed:
        return
    try:
        from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_MISSED
        from proactive.scheduler import get_scheduler
        scheduler = get_scheduler()
        scheduler.add_listener(_on_job_missed, EVENT_JOB_MISSED)
        scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)
        _listeners_installed = True
        log.info("Proactive job listeners installed (missed/error)")
    except Exception as exc:
        log.warning("Failed to install proactive job listeners: %s", exc)


def _run_on_engine_loop(coro) -> None:
    """Schedule a coroutine on the engine loop from a scheduler-event callback.

    APScheduler dispatches events from the loop thread for AsyncIOScheduler, but
    run_coroutine_threadsafe is correct either way and keeps the task referenced
    until completion (no GC-cancellation).
    """
    loop = _engine_loop
    if loop is None or loop.is_closed():
        log.warning("proactive job event dropped: no live engine loop")
        coro.close()
        return
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
    except Exception as exc:
        log.warning("failed to schedule proactive job-event handler: %s", exc)
        coro.close()


def _on_job_missed(event) -> None:
    job_id = getattr(event, "job_id", "") or ""
    if not job_id.startswith(_REMINDER_JOB_PREFIX):
        return
    # The pacing slot is taken HERE, synchronously and in the order APScheduler reports its missed jobs (run-time order),
    # so the row read the recovery awaits first cannot reorder the burst.
    run_at = _catch_up_slot(datetime.now(timezone.utc))
    log.warning("reminder job %s MISSED — scheduling catch-up fire at %s", job_id, run_at.isoformat())
    _run_on_engine_loop(_recover_missed_reminder(job_id, run_at=run_at))


def _on_job_error(event) -> None:
    job_id = getattr(event, "job_id", "") or ""
    if not job_id.startswith(_REMINDER_JOB_PREFIX):
        return
    # _fire_reminder already recorded attempts/last_error and RELEASED the claim.
    # Re-register a bounded, backed-off retry now so a transient failure doesn't
    # leave the reminder stuck until the next restart.
    log.error("reminder job %s raised: %s — scheduling bounded retry",
              job_id, getattr(event, "exception", None))
    _run_on_engine_loop(_retry_errored_reminder(job_id))


async def _retry_errored_reminder(job_id: str) -> None:
    scheduled_id = job_id[len(_REMINDER_JOB_PREFIX):]
    try:
        row = await _load_scheduled_row(scheduled_id)
        if row is None or row["fired"]:
            return
        attempts = row["attempts"] or 0
        if attempts >= _MAX_FIRE_ATTEMPTS:
            log.error("reminder %s exhausted %d attempts; not retrying", scheduled_id, _MAX_FIRE_ATTEMPTS)
            return
        # Linear backoff capped at 5 min; attempts was already bumped by the
        # failed fire, so the first retry waits ~attempts*60s.
        backoff = timedelta(seconds=min(attempts, 5) * 60)
        await _ensure_reminder_job(row, catch_up=True, delay=backoff)
    except Exception as exc:
        log.warning("failed to schedule retry for reminder %s: %s", scheduled_id, exc)


async def _load_scheduled_row(scheduled_id: str):
    async with _get_compat_db() as db:
        async with db.execute(
            "SELECT id, user_id, message, item_id, send_at, apscheduler_job_id, "
            "fired, attempts FROM proactive_scheduled WHERE id = ?",
            (scheduled_id,),
        ) as cur:
            return await cur.fetchone()


async def _ensure_reminder_job(row, *, catch_up: bool, delay: timedelta | None = None,
                               run_at: datetime | None = None) -> bool:
    """(Re)register the APScheduler job for an unfired reminder row.

    Idempotent: the job id is deterministic and register_job uses
    replace_existing, so concurrent listener + reconciliation calls converge to
    exactly ONE live job; the in-job atomic claim guarantees exactly-once even if
    more than one job runs. Returns True if a job was (re)registered.

    catch_up fires immediately (missed/error recovery); otherwise the row's
    send_at is honoured. delay adds a backoff (used for error retries). Any
    fire that would be "now" (a catch-up, or a send_at already past) takes a
    pacing slot (``_catch_up_slot``) unless the caller already holds one
    (``run_at``); a future send_at and an error backoff are never paced.
    """
    if row is None or row["fired"]:
        return False
    attempts = row["attempts"] or 0
    if attempts >= _MAX_FIRE_ATTEMPTS:
        log.error("reminder %s exceeded %d attempts; giving up", row["id"], _MAX_FIRE_ATTEMPTS)
        return False

    from proactive.scheduler import register_job, run_blocking
    from proactive.triggers.reminders import _fire_reminder

    now = datetime.now(timezone.utc)
    future_send_at = None
    if not catch_up:
        try:
            send_at = datetime.fromisoformat(str(row["send_at"]).replace("Z", "+00:00"))
            if send_at.tzinfo is None:
                send_at = send_at.replace(tzinfo=timezone.utc)
            future_send_at = send_at if send_at > now else None
        except Exception:
            future_send_at = None
    if delay:
        run_at = now + delay
    elif future_send_at is not None:
        run_at = future_send_at
    elif run_at is None:
        run_at = _catch_up_slot(now)

    job_id = row["apscheduler_job_id"] or f"{_REMINDER_JOB_PREFIX}{row['id']}"
    await run_blocking(
        register_job,
        func=_fire_reminder,
        run_at=run_at,
        job_id=job_id,
        kwargs={"pending_id": row["id"]},   # ids only: no reminder text in the job store
    )
    log.info("reminder job %s (re)registered for %s (catch_up=%s)", job_id, run_at.isoformat(), catch_up)
    return True


async def _recover_missed_reminder(job_id: str, *, run_at: datetime | None = None) -> None:
    scheduled_id = job_id[len(_REMINDER_JOB_PREFIX):]
    try:
        row = await _load_scheduled_row(scheduled_id)
        await _ensure_reminder_job(row, catch_up=True, run_at=run_at)
    except Exception as exc:
        log.warning("failed to recover missed reminder %s: %s", scheduled_id, exc)


async def reconcile_scheduled_jobs() -> int:
    """Startup reconciliation: re-register a live APScheduler job for every
    unfired proactive_scheduled row whose job is missing.

    Covers the gap where a reminder's one-shot job was dropped while the service
    was down (misfire) or never persisted: reminder_scan won't reschedule it
    (an unfired row already exists), so it would be lost forever. Rows that still
    have a live job are left untouched, so a correctly-scheduled reminder is
    never double-fired. Returns the number of jobs recovered.

    Only acts on rows that are UNCLAIMED or whose claim is stuck (older than the
    stuck timeout): a row claimed recently is either being delivered right now or
    was just delivered but not yet marked fired (crash window) — re-registering
    it would risk a double delivery. The in-job atomic claim is the final
    backstop even if a job is registered here.
    """
    from proactive.scheduler import job_exists, run_blocking
    from proactive.triggers.reminders import _STUCK_CLAIM_SECONDS

    stuck_cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=_STUCK_CLAIM_SECONDS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        async with _get_compat_db() as db:
            async with db.execute(
                "SELECT id, user_id, message, item_id, send_at, apscheduler_job_id, "
                "fired, attempts FROM proactive_scheduled "
                "WHERE fired = 0 AND (claimed_at IS NULL OR claimed_at < ?)",
                (stuck_cutoff,),
            ) as cur:
                rows = await cur.fetchall()
    except Exception as exc:
        log.warning("reconcile_scheduled_jobs: query failed: %s", exc)
        return 0

    # Oldest due first, so the paced catch-up (``_catch_up_slot``) fires them in due-time order. send_at is stored as
    # "%Y-%m-%dT%H:%M:%SZ" by every writer, which sorts as text.
    rows = sorted(rows, key=lambda r: str(r["send_at"] or ""))
    recovered = 0
    for row in rows:
        job_id = row["apscheduler_job_id"] or f"{_REMINDER_JOB_PREFIX}{row['id']}"
        try:
            if await run_blocking(job_exists, job_id):
                continue
            if await _ensure_reminder_job(row, catch_up=False):
                recovered += 1
        except Exception as exc:
            log.warning("reconcile: failed to recover %s: %s", row["id"], exc)

    # The other half of the obligation: a reminder that was SAVED but never got a scheduled row (the process died between the two).
    # The scan finds it (upcoming: scheduled; just past due: fired once, late; long past: marked missed).
    try:
        from proactive.triggers.reminder_scan import ReminderScanTrigger
        async with _get_compat_db() as db:
            await ReminderScanTrigger().check(db)
    except Exception as exc:
        log.warning("reconcile_scheduled_jobs: unscheduled-reminder pass failed: %s", exc)

    if recovered:
        log.info("reconcile_scheduled_jobs: recovered %d missed reminder job(s)", recovered)
    return recovered
