"""
Proactive Engine REST router.

Endpoints:
  POST   /api/proactive/schedule        — schedule a one-shot nudge
  GET    /api/proactive/schedule        — list scheduled (admin/self)
  DELETE /api/proactive/schedule/{id}   — cancel a scheduled nudge
  POST   /api/proactive/pending/{id}    — claim a pending notification → session
  POST   /api/proactive/trigger-morning — manually trigger morning brief (admin/self)
  POST   /api/proactive/selector/run-synthetic/{id} — Samantha-bar S5 hook (internal token)
  GET    /api/proactive/inbox           — pull-not-push: {enabled, count, top, quiet[, review]} for the orb
  POST   /api/proactive/welcome         — pull-not-push: one-tap welcome / neutral / not_now
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from auth import admin_role_or, get_current_user, resolve_acting_user
from database import get_db
from guest_policy import is_guest_user, require_feature_access
from panel_principal import require_member
from proactive.session_utils import claim_pending
from proactive.triggers.reminders import schedule_reminder, cancel_reminder

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/proactive", tags=["proactive"])


class ScheduleRequest(BaseModel):
    message: str
    send_at: str                # ISO-8601 UTC, e.g. "2026-05-04T12:00:00Z"
    user_id: str | None = None  # admin only; defaults to calling user


@router.post("/schedule")
async def create_schedule(
    body: ScheduleRequest,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Schedule a one-shot proactive nudge."""
    await require_feature_access(db, user, feature="proactive", action="create")
    caller_id = user["user_id"]
    target_id = body.user_id if body.user_id and admin_role_or(user.get("role"), ("admin",)) else caller_id

    try:
        send_at = datetime.fromisoformat(body.send_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="send_at must be ISO-8601 UTC")

    if send_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="send_at must be in the future")

    scheduled_id = await schedule_reminder(
        user_id=target_id,
        message=body.message,
        send_at=send_at,
    )
    return {"id": scheduled_id, "user_id": target_id, "send_at": body.send_at}


@router.get("/schedule")
async def list_schedules(user: dict = Depends(get_current_user), db=Depends(get_db)):
    """List pending scheduled nudges for the calling user."""
    await require_feature_access(db, user, feature="proactive", action="read")
    user_id = user["user_id"]
    async with db.execute(
        """SELECT id, user_id, message, send_at, fired, created_at
           FROM proactive_scheduled
           WHERE user_id = ? AND fired = 0
           ORDER BY send_at""",
        (user_id,),
    ) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


@router.delete("/schedule/{scheduled_id}")
async def delete_schedule(
    scheduled_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Cancel a scheduled nudge."""
    await require_feature_access(db, user, feature="proactive", action="delete")
    async with db.execute(
        "SELECT user_id FROM proactive_scheduled WHERE id = ?", (scheduled_id,)
    ) as cur:
        row = await cur.fetchone()

    if row is None:
        raise HTTPException(status_code=404, detail="Scheduled nudge not found")
    if row[0] != user["user_id"] and not admin_role_or(user.get("role"), ("admin",)):
        raise HTTPException(status_code=403, detail="Not your nudge")

    cancelled = await cancel_reminder(scheduled_id)
    return {"cancelled": cancelled}


@router.post("/pending/{pending_id}")
async def claim_pending_endpoint(pending_id: str):
    """
    Claim a pending proactive notification (called when user taps push).
    Creates a chat session seeded with the notification message and returns
    {session_id, message}.  No auth required (the pending_id IS the token).
    """
    result = await claim_pending(pending_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Pending notification not found or expired")
    return result


@router.post("/trigger-morning")
async def trigger_morning_brief(user: dict = Depends(get_current_user), db=Depends(get_db)):
    """
    Manually trigger the morning brief for the calling user.
    Useful for testing Phase 3.4 without waiting for the 7:30am schedule.
    """
    await require_feature_access(db, user, feature="proactive", action="trigger")
    from proactive.triggers.morning_checkin import (
        _build_morning_context, _compose_morning_message, guest_safe_morning_line,
    )
    from proactive.engine import fire_notification

    user_id = user["user_id"]
    username = user.get("username", "")

    # Use the same local-timezone resolution as the scheduled path
    # (time_utils.zoe_timezone, as proactive/triggers/morning_checkin.py) so `today` matches the
    # user's actual local date, not UTC. During the Perth morning (00:00-08:00
    # local == still "yesterday" in UTC) the UTC-based date previously queried
    # yesterday's calendar/context while the displayed day string (already
    # tz-correct below) showed today — a self-contradictory brief.
    from time_utils import zoe_timezone
    now_local = datetime.now(zoe_timezone())
    today = now_local.date().isoformat()
    day_str = now_local.strftime("%A, %B %d")

    try:
        ctx = await _build_morning_context(db, user_id, today)
    except Exception as exc:
        log.error("trigger-morning: context build failed: %s", exc)
        ctx = {}

    ctx["day"] = day_str

    message = _compose_morning_message(ctx, username, day_str)
    ctx["spoken_guest_safe"] = guest_safe_morning_line(username)

    await fire_notification(
        user_id=user_id,
        message=message,
        trigger_type="morning_checkin",
        context={**ctx, "force_send": True},
        item_id="morning_checkin_manual",
    )

    return {
        "ok": True,
        "message": message,
        "context": {k: v for k, v in ctx.items() if k not in ("portrait_snippet",)},
    }


@router.get("/suggestions")
async def list_pending_suggestions(
    session_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """List unresolved save offers for the current chat session."""
    await require_feature_access(db, user, feature="proactive", action="read")
    from pending_suggestions import list_active

    items = await list_active(user["user_id"], session_id)
    return {"suggestions": items, "count": len(items)}


@router.post("/suggestions/{suggestion_id}/accept")
async def accept_pending_suggestion(
    suggestion_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Execute a pending save offer (direct API — no intent re-parse)."""
    await require_feature_access(db, user, feature="proactive", action="accept")
    import panel_principal as _pp
    from pending_suggestions import execute_suggestion

    _pp._note_actor(user)      # the action doors (music, home): who acts: the member accepting the offer

    result = await execute_suggestion(suggestion_id, user["user_id"])
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed"))
    return result


@router.post("/suggestions/{suggestion_id}/dismiss")
async def dismiss_pending_suggestion(
    suggestion_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="proactive", action="dismiss")
    from pending_suggestions import mark_resolved

    ok = await mark_resolved(suggestion_id, user["user_id"])
    return {"ok": ok}


async def _anticipation_dark() -> None:
    """Flag-dark (same shape as ``memories_curation._dark_gate``): ``ZOE_ANTICIPATION`` off = the plain 404 an unknown path gets, for
    EVERY caller. Declared in the route's ``dependencies`` so it runs before auth, the body and ``require_feature_access``."""
    import anticipation

    if anticipation.mode() == "off":
        raise HTTPException(status_code=404, detail="Not Found")


class AnticipationRuleBody(BaseModel):
    enabled: bool


@router.get("/anticipation/rules", dependencies=[Depends(_anticipation_dark)])
async def anticipation_rules_why(user: dict = Depends(get_current_user), db=Depends(get_db)):
    """"Why did you offer this?" / "why did you stop offering that?": the caller's own state for every anticipation rule, from
    the stored counts (``anticipation.explain``). 404 while ``ZOE_ANTICIPATION`` is off."""
    await require_feature_access(db, user, feature="proactive", action="read")
    import anticipation

    rules = await anticipation.explain(user["user_id"], db=db)
    if rules is None:
        raise HTTPException(status_code=404, detail="anticipation is off")
    return {"rules": rules}


@router.post("/anticipation/rules/{rule_id}", dependencies=[Depends(_anticipation_dark)])
async def anticipation_rule_switch(rule_id: str, request: Request, user: dict = Depends(require_member), db=Depends(get_db)):
    """Switch one kind of anticipation offer off (or back on) for the caller only. The body is read HERE, not declared as a
    parameter: FastAPI parses a declared body before it runs dependencies, which would read it (and 422 on it) while the flag is off."""
    from pydantic import ValidationError

    try:
        body = AnticipationRuleBody.model_validate(await request.json())
    except (ValueError, ValidationError) as exc:           # malformed JSON, empty body, wrong shape: the 422 a declared model gave
        raise HTTPException(status_code=422, detail="body must be JSON like {\"enabled\": true}") from exc
    await require_feature_access(db, user, feature="proactive", action="dismiss")
    import anticipation

    state = await anticipation.set_rule(user["user_id"], rule_id, body.enabled, db=db)
    if state is None:
        raise HTTPException(status_code=404, detail="no such rule, or anticipation is off")
    return state


@router.post("/selector/run-synthetic/{target_user}")
async def run_selector_synthetic(target_user: str, request: Request, night_mind: int = 0):
    """Run the nightly selector steps (open-loop extraction, then ranking) NOW for
    ONE harness-minted id — the hook Samantha bar S5 waits on. The nightly pass
    never sees such ids (dreaming drops synthetic users). Guards are the
    ``forget-synthetic`` ones, fail closed: internal token only; the id must pass
    ``synthetic_forget_refusal``; a registered account (or a failed lookup) is
    refused. Flag off: ``{"enabled": false}``, no work."""
    from auth import _has_valid_internal_token
    from memory_digest import _extract_open_loops
    from proactive.selector import select_for_user, selector_enabled
    from routers.memories import _registered_account
    from user_filters import synthetic_forget_refusal

    if not _has_valid_internal_token(request):
        raise HTTPException(status_code=403, detail="internal token required")
    refusal = synthetic_forget_refusal(target_user)
    if refusal:
        raise HTTPException(status_code=403, detail=f"refused: {refusal}")
    try:
        registered = await _registered_account(target_user)
    except Exception:  # noqa: BLE001 — unverifiable id: refuse
        raise HTTPException(status_code=409, detail="refused: registration unverifiable")
    if registered:
        raise HTTPException(status_code=403, detail="refused: registered account")
    if not selector_enabled():
        return {"enabled": False}
    loops = await _extract_open_loops(target_user)
    selected = await select_for_user(target_user) or {}
    out = {"enabled": True, "open_loops": loops.get("status"), **selected}
    if night_mind:
        out["night_mind"] = await _run_night_mind_synthetic(target_user)
    return out


async def _run_night_mind_synthetic(user_id: str) -> dict:
    """The day-sim's ``night_mind`` intent (``?night_mind=1``): the REAL night pass over this harness id's own-words turns (the digest's loader, so the same
    own-words / forgotten-turn filters), standing in for the 03:00 digest the day-sim does not run. Counts only; ``{"enabled": false}`` with ``ZOE_NIGHT_MIND`` off
    (no work); never raises (a failure is its own status). Reached only through the guards above: a harness-minted, unregistered id. Under ``serve`` (zoe-data
    while the 12B night window is the writer) it still runs, in ``enforce``, for this harness id alone: the night window drops synthetic ids, so the two never meet."""
    try:
        import night_mind
        if night_mind.mode() == "off":
            return {"enabled": False}
        force = "enforce" if night_mind.mode() == "serve" else None
        from memory_digest import _load_todays_messages
        from memory_service import get_memory_service

        from memory_digest import TranscriptLoadError
        try:
            transcript = await _load_todays_messages(user_id)
        except TranscriptLoadError as exc:      # a failed read is its own status, never a quiet day
            return {"enabled": True, **night_mind.load_failed(user_id, exc, force_mode=force)}
        res = await night_mind.run_for_user(user_id, transcript, get_memory_service(), force_mode=force)
        keep = ("status", "mode", "turns_in", "turns_dropped_routine", "chunks", "calls", "moments_verified", "moments_held", "observations_written",
                "observations_pending", "threads_created", "threads_updated", "calls_invalid", "skipped_reason", "error")
        return {"enabled": True, **{k: res[k] for k in keep if k in res}}
    except Exception as exc:  # noqa: BLE001
        return {"enabled": True, "status": "error", "error": type(exc).__name__}


# ── Pull, not push (register BH1 / BH2) ──────────────────────────────────────
@router.get("/inbox")
async def pending_inbox(user: dict = Depends(resolve_acting_user)):
    """What the panel's orb may show about the caller's pending queue: a COUNT and the coarse class
    of the top item (``question`` | ``notify``), never an item's words. A guest (the kiosk before a
    member signs in) and a member with nothing pending both read ``count: 0``; the flag off
    reads ``enabled: false``. Read-only: nothing is delivered or marked."""
    from proactive.pull import pending_state

    uid = str(user.get("user_id") or "")
    state = await pending_state(uid)
    # The pendant day review is waiting (day_review_raise, ZOE_DAY_REVIEW_RAISE): a bare true/false for the orb's quiet ring,
    # never a count or a kind. Feature off = the key is absent and the response is what it always was.
    import day_review_raise

    review = await day_review_raise.orb_review(uid)
    if review is not None:
        state = {**state, "review": bool(review)}
    # Household notifications (ZOE_NOTIFICATIONS): the caller's OWN unread count for the same dot. Off = the key is absent.
    import notifications_store

    # ZOE_NOTIFICATIONS_PANEL_TOUCH, read ONCE for this poll and passed down (the count, the kiosk boolean, ``notify_touch``).
    touch_on = notifications_store.touch_enabled()
    notify = await notifications_store.orb_count(user, touch_on=touch_on)
    if notify is not None:
        state = {**state, "notify": int(notify)}
    # ... and for the kiosk (guest) poll, one content-free boolean: someone in the household has something waiting. Never a count or whose.
    anyone = await notifications_store.orb_any(user, touch_on=touch_on)
    if anyone is not None:
        state = {**state, "notify_any": bool(anyone)}
    # The press with no voice (ZOE_NOTIFICATIONS_PANEL_TOUCH): the page learns it here, in the poll it already makes. Off = absent.
    if notifications_store.orb_touch(touch_on):
        state = {**state, "notify_touch": True}
    return state


class WelcomeBody(BaseModel):
    signal: str                   # welcome | neutral | not_now
    line_id: str | None = None    # a specific delivery; default = the member's most recent


@router.post("/welcome")
async def welcome_tap(body: WelcomeBody, user: dict = Depends(resolve_acting_user)):
    """The one-tap "was that welcome?" about the member's latest raise or pull. Tunes RAISING for
    that item class only (``ZOE_DELIVERY_LEDGER=on``), never tone; logged either way."""
    from proactive import lines
    from proactive.pull import pull_enabled

    if body.signal not in lines.SIGNALS:
        raise HTTPException(status_code=422, detail="signal must be welcome, neutral or not_now")
    uid = str(user.get("user_id") or "")
    if is_guest_user(user) or not uid or not pull_enabled():
        return {"ok": False, "covered": 0}
    covered = await lines.record_tap(uid, body.signal, target_id=body.line_id or "", channel="tap")
    return {"ok": covered > 0, "covered": covered, "mode": lines.delivery_ledger_mode()}
