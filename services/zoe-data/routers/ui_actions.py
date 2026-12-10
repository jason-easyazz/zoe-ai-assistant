import json
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from auth import get_current_user
from database import get_db
from guest_policy import can_use_ui_action, is_guest_user, require_feature_access
from push import broadcaster
from ui_orchestrator import (
    ACTION_STATES,
    ALLOWED_ACTION_TYPES,
    enqueue_ui_action,
    append_ledger,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ui", tags=["ui"])

# A guest kiosk may RECLAIM a panel whose registered non-guest owner has gone
# silent. If that owner's ``ui_panel_sessions.last_seen_at`` is older than this
# many seconds, the session is treated as abandoned (e.g. the user signed out /
# their session dropped, so their executor stopped refreshing the row). A live
# panel binds/syncs every ~5s while a real owner is present, so this 300s window
# is ~60× that cadence — an actively-present owner is never falsely reclaimed,
# and a brief network blip cannot hand a live owner's panel to a guest. Used by
# BOTH the read-side gate (``_authorize_panel``) and the atomic upsert guard
# (``_guest_conflict_guard``) so the check and the write agree on "stale".
_PANEL_RECLAIM_STALE_AFTER_S = 300

# SQL predicate (Postgres): the panel's registered owner has gone stale.
# ``last_seen_at`` is stored as TEXT (``NOW()::TEXT`` ISO string, see the
# 0001 schema), so it MUST be cast to timestamptz before arithmetic — a bare
# ``NOW() - last_seen_at`` raises "timestamp - text". Mirrors the existing
# ``created_at::timestamptz < CURRENT_TIMESTAMP - INTERVAL '1 hour'`` idiom in
# this module. The interpolated value is an int constant, never user input.
_OWNER_STALE_SQL = (
    "ui_panel_sessions.last_seen_at::timestamptz"
    f" < CURRENT_TIMESTAMP - INTERVAL '{int(_PANEL_RECLAIM_STALE_AFTER_S)} seconds'"
)


def _guest_conflict_guard(user: dict) -> str:
    """SQL fragment appended to the ``ui_panel_sessions`` upsert for guests.

    ``_authorize_panel`` verifies (via a SELECT) that a guest is acting on an
    unclaimed or already guest-owned panel, but that check and the ON CONFLICT
    upsert are separate statements — a real user could bind the same panel_id in
    between, and the guest's upsert would then overwrite that real user's
    ``user_id`` (the panel-hijack class this gate guards against). Guarding the
    ON CONFLICT DO UPDATE with ``WHERE ui_panel_sessions.user_id = 'guest'``
    closes the race structurally: in Postgres a conflicting real-user row simply
    fails the WHERE and is left untouched (no error, no overwrite). Empty for
    non-guest callers (device-token / bound-user), whose upserts are unrestricted.

    A guest may ALSO reclaim a panel whose non-guest owner has gone stale
    (``_OWNER_STALE_SQL``) — the same condition ``_authorize_panel`` allows on the
    read side. This stays TOCTOU-safe: the WHERE is evaluated against the row's
    CURRENT state at upsert time, so if a fresh non-guest owner races in between
    the authorize check and the upsert, its just-written ``last_seen_at`` is not
    stale and ``user_id != 'guest'``, the WHERE is false, and the live owner's
    row is left untouched.
    """
    if not is_guest_user(user):
        return ""
    return f" WHERE ui_panel_sessions.user_id = 'guest' OR {_OWNER_STALE_SQL}"


def _note_owner_presence(user: dict, panel_id: str, is_foreground: int) -> None:
    """B2.1 brief-on-arrival hook (``ZOE_PROACTIVE_BRIEF_ON_ARRIVAL``, default OFF).

    A foreground bind/sync by a member's OWN session is the moment the panel's
    ``ui_panel_sessions`` row becomes member-owned — ``panel_presence_tier`` ==
    ``owner``. Guests (the idle kiosk) and device tokens (a shared panel
    credential, not a person) never count. The proactive module decides
    everything else and returns at once when the flag is off; this never raises
    and never delays the response (the check runs as a background task).
    """
    if not is_foreground or is_guest_user(user) or user.get("panel_id"):
        return
    try:
        from proactive.arrival import schedule_on_owner_presence

        schedule_on_owner_presence(str(user.get("user_id") or ""), str(panel_id))
    except Exception as exc:
        logger.warning("brief-on-arrival hook failed for panel=%s: %s", panel_id, exc)


async def _authorize_panel(db, user: dict, panel_id: str) -> None:
    """Ensure the caller is allowed to act on ``panel_id``.

    Only two callers are legitimate for panel-scoped writes/polls:

      * A panel daemon authenticated with that panel's **device token** — its
        resolved user dict carries ``panel_id`` (set in ``auth.get_current_user``
        / ``_resolve_device_token_user``). It may act ONLY on its own panel.
      * A **human session user explicitly bound to the panel** via
        ``panel_user_bindings`` (``binding_type`` 'default' or 'allowed').
      * The **kiosk auto-guest** — but ONLY for a panel that is unclaimed,
        already guest-owned, or owned by a non-guest whose session has gone
        stale (see the guest branch below).

    Any other authenticated user is rejected with 403. Without this gate a
    normal session could bind/sync an arbitrary ``panel_id`` (the
    ``ON CONFLICT(panel_id)`` upsert rewrites ``ui_panel_sessions.user_id``) and
    then poll ``/actions/pending`` to drain another panel/user's queued actions
    — the panel-hijack vulnerability (P1).
    """
    token_panel = user.get("panel_id")
    if token_panel:
        # Device-token caller: scoped to exactly one panel.
        if str(token_panel) == str(panel_id):
            return
        raise HTTPException(status_code=403, detail="Device token is not valid for this panel")

    user_id = user.get("user_id")
    if user_id and user_id != "guest":
        row = await (
            await db.execute(
                "SELECT 1 FROM panel_user_bindings WHERE panel_id = ? AND user_id = ? LIMIT 1",
                (panel_id, user_id),
            )
        ).fetchone()
        if row:
            return
        # A non-guest user without a binding is never allowed to act on this
        # panel — fall through to 403 (do NOT reach the guest branch below).
        raise HTTPException(status_code=403, detail="Not authorized for this panel")

    # Kiosk auto-guest. The touch panel deliberately runs UI-action bind/sync/poll
    # as a bare guest (no device token / session) — see touch-ui-executor's
    # getDataApiSession(), which sends no X-Session-ID for guest so Data treats it
    # as guest. A guest may act on a panel when that panel is unclaimed (no session
    # row yet), already guest-owned, OR owned by a non-guest whose session has gone
    # stale (last_seen_at older than _PANEL_RECLAIM_STALE_AFTER_S — the owner
    # signed out / dropped and stopped refreshing the row, so the kiosk reclaims
    # it). This lets the kiosk RECEIVE actions pushed to its OWN panel_id while
    # still blocking the panel-hijack class this gate guards against: a guest
    # cannot bind/sync/drain a panel a real (non-guest) user is ACTIVELY on (fresh
    # last_seen_at), because the upsert would rewrite that panel's user_id and the
    # poll would return the real user's queued actions.
    # Action-TYPE limits are enforced separately by can_use_ui_action, so a guest
    # still cannot ENQUEUE sensitive_ui actions via POST /actions.
    if is_guest_user(user):
        session_row = await (
            await db.execute(
                f"""SELECT user_id, ({_OWNER_STALE_SQL}) AS owner_stale
                    FROM ui_panel_sessions WHERE panel_id = ? LIMIT 1""",
                (panel_id,),
            )
        ).fetchone()
        if session_row is None or str(session_row["user_id"]) == "guest":
            return
        # Non-guest owner: allow reclaim only if their session has gone stale.
        if session_row["owner_stale"]:
            return
        raise HTTPException(status_code=403, detail="Panel is owned by another user")

    raise HTTPException(status_code=403, detail="Not authorized for this panel")


@router.post("/panel/bind")
async def bind_panel(
    payload: dict,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="bind")
    user_id = user["user_id"]
    panel_id = payload.get("panel_id")
    if not panel_id:
        raise HTTPException(status_code=400, detail="panel_id is required")
    await _authorize_panel(db, user, panel_id)

    chat_session_id = payload.get("session_id")
    page = payload.get("page")
    is_foreground = 1 if payload.get("is_foreground", True) else 0
    ui_context = json.dumps(payload.get("ui_context", {}))

    if is_foreground:
        await db.execute(
            "UPDATE ui_panel_sessions SET is_foreground = 0, updated_at = NOW() WHERE user_id = ?",
            (user_id,),
        )

    await db.execute(
        f"""INSERT INTO ui_panel_sessions (panel_id, user_id, chat_session_id, page, ui_context, is_foreground)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(panel_id) DO UPDATE SET
             user_id=excluded.user_id,
             chat_session_id=excluded.chat_session_id,
             page=excluded.page,
             ui_context=excluded.ui_context,
             is_foreground=excluded.is_foreground,
             last_seen_at=NOW(),
             updated_at=NOW(){_guest_conflict_guard(user)}""",
        (panel_id, user_id, chat_session_id, page, ui_context, is_foreground),
    )
    await db.commit()
    _note_owner_presence(user, panel_id, is_foreground)
    return {"status": "ok", "panel_id": panel_id, "is_foreground": bool(is_foreground)}


@router.post("/actions")
async def create_ui_action(
    payload: dict,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="create")
    user_id = user["user_id"]
    action_type = payload.get("action_type")
    if action_type not in ALLOWED_ACTION_TYPES:
        raise HTTPException(status_code=400, detail="Unsupported action_type")
    if not await can_use_ui_action(db, user, action_type):
        raise HTTPException(status_code=403, detail="Role cannot enqueue this action type")
    # A caller-supplied panel_id targets another surface's queue: enqueue_ui_action
    # rewrites the stored user_id to that panel's owner, so the action is delivered
    # when the panel polls /actions/pending. Without this gate a guest or unbound
    # session could inject actions into an arbitrary active panel (same panel-hijack
    # class as bind/poll/sync). Authorize panel ownership/device-token, matching the
    # other panel-scoped routes. No panel_id → enqueue_ui_action resolves the
    # caller's OWN foreground panel, which needs no cross-panel check.
    target_panel_id = payload.get("panel_id")
    if target_panel_id:
        await _authorize_panel(db, user, target_panel_id)
    data = payload.get("payload", {})
    result = await enqueue_ui_action(
        db,
        user_id=user_id,
        action_type=action_type,
        payload=data,
        requested_by=payload.get("requested_by", "api"),
        panel_id=payload.get("panel_id"),
        chat_session_id=payload.get("session_id"),
        idempotency_key=payload.get("idempotency_key"),
        confirmation_token=payload.get("confirmation_token"),
    )
    return {"status": "ok", "action": result}


@router.get("/actions/pending")
async def get_pending_ui_actions(
    panel_id: str = Query(...),
    limit: int = Query(20, ge=1, le=100),
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="read")
    await _authorize_panel(db, user, panel_id)
    # Resolve the panel's registered user_id from ui_panel_sessions.
    # Actions are stored under the panel's user (who polls for them), which may differ
    # from the caller's user_id when actions are queued by OpenClaw/API on behalf of the panel.
    panel_cursor = await db.execute(
        "SELECT user_id FROM ui_panel_sessions WHERE panel_id = ? ORDER BY last_seen_at DESC LIMIT 1",
        (panel_id,),
    )
    panel_row = await panel_cursor.fetchone()
    # Fall back to the caller's user_id if the panel has no registered session yet.
    panel_user_id = panel_row["user_id"] if panel_row else user["user_id"]

    # A guest may reach here for a panel whose non-guest owner is stale but not yet
    # reclaimed (bind normally reclaims first, but a direct poll can precede it). A
    # guest must never READ a real user's queued actions, so serve only the guest
    # queue for that panel — the owner's queue is off-limits until a bind reclaim
    # rewrites the row to guest-owned. Post-reclaim this is a no-op (owner=guest).
    if is_guest_user(user) and panel_user_id != "guest":
        panel_user_id = "guest"

    # Auto-expire queued actions older than 1 hour — these are stale (e.g. ack
    # was lost during page navigation) and should not be re-delivered on boot.
    # Use CURRENT_TIMESTAMP (not NOW()) because _adapt_params rewrites NOW() →
    # NOW()::text, which makes "NOW()::text - INTERVAL '1 hour'" invalid SQL.
    # Cast created_at to timestamptz for comparison (column may be TEXT).
    await db.execute(
        """UPDATE ui_actions
           SET status = 'failed', error_code = 'stale',
               error_message = 'Auto-expired: queued >1 hour without ack',
               updated_at = NOW()
           WHERE user_id = ? AND panel_id = ? AND status = 'queued'
             AND created_at::timestamptz < CURRENT_TIMESTAMP - INTERVAL '1 hour'""",
        (panel_user_id, panel_id),
    )
    await db.commit()

    # Skybridge voice cards are state replacement, not a backlog. If a page
    # reload or lost ack leaves older cards queued, skip everything except the
    # newest card for this panel so the surface cannot visually rewind.
    await db.execute(
        """UPDATE ui_actions
           SET status = 'skipped', error_code = 'superseded',
               error_message = 'Superseded by newer Skybridge voice card',
               updated_at = NOW()
           WHERE user_id = ? AND panel_id = ?
             AND requested_by = 'voice'
             AND action_type = 'show_card'
             AND status IN ('queued', 'running')
             AND payload::jsonb->>'source' = 'voice:skybridge'
             AND created_at::timestamptz < (
                 SELECT MAX(created_at::timestamptz)
                 FROM ui_actions
                 WHERE user_id = ? AND panel_id = ?
                   AND requested_by = 'voice'
                   AND action_type = 'show_card'
                   AND status IN ('queued', 'running')
                   AND payload::jsonb->>'source' = 'voice:skybridge'
             )""",
        (panel_user_id, panel_id, panel_user_id, panel_id),
    )
    await db.commit()

    cursor = await db.execute(
        """SELECT id, panel_id, chat_session_id, action_type, payload, status, requires_confirmation,
                  confirmation_token, retry_count, max_retries, created_at, updated_at
           FROM ui_actions
           WHERE user_id = ? AND panel_id = ? AND status IN ('queued', 'running')
           ORDER BY created_at ASC
           LIMIT ?""",
        (panel_user_id, panel_id, limit),
    )
    rows = await cursor.fetchall()
    actions = []
    for r in rows:
        item = dict(r)
        item["payload"] = json.loads(item["payload"] or "{}")
        item["requires_confirmation"] = bool(item.get("requires_confirmation", 0))
        actions.append(item)
    return {"actions": actions, "count": len(actions)}


@router.post("/actions/{action_id}/ack")
async def ack_ui_action(
    action_id: str,
    payload: dict,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="ack")
    user_id = user["user_id"]
    status = payload.get("status")
    if not status or status not in ACTION_STATES:
        # Unknown or missing status — treat as a no-op ack to be idempotent.
        return {"status": "already_acked", "action_id": action_id}

    panel_id = str((payload or {}).get("panel_id") or "").strip()

    # Accept ack by DB uuid (id) OR by idempotency_key. Kiosk pages can reload
    # between polling and acking, but panel-targeted cross-user acks are only
    # accepted from a user currently registered on that panel.
    cursor = await db.execute(
        """SELECT id, user_id, panel_id, status FROM ui_actions
           WHERE (id = ? OR idempotency_key = ?)
             AND (
               user_id = ?
               OR (
                 ? != '' AND panel_id = ?
                 AND EXISTS (
                   SELECT 1 FROM ui_panel_sessions
                   WHERE panel_id = ? AND user_id = ?
                 )
               )
             )""",
        (action_id, action_id, user_id, panel_id, panel_id, panel_id, user_id),
    )
    existing = await cursor.fetchone()
    if not existing:
        # Action doesn't exist (stale/already-processed) — return 200 to be idempotent.
        # The SSE client may retry acks for actions that were already cleaned up.
        return {"status": "already_acked", "action_id": action_id}

    # A success ack proves the panel's page is alive and executing (push.panel_live).
    if status == "success":
        try:
            broadcaster.note_panel_ack(existing["panel_id"] or panel_id)
        except Exception:
            pass

    # Use the real DB id for the update (in case we matched on idempotency_key)
    real_id = existing["id"]
    action_user_id = existing["user_id"]
    error_code = payload.get("error_code")
    error_message = payload.get("error_message")
    retries = payload.get("retry_count")
    should_set_acked_at = status in {"success", "failed", "blocked"}

    await db.execute(
        """UPDATE ui_actions
           SET status = ?, error_code = ?, error_message = ?, retry_count = COALESCE(?, retry_count),
               updated_at = NOW(),
               acked_at = CASE WHEN CAST(? AS boolean) THEN NOW() ELSE acked_at END
           WHERE id = ? AND user_id = ?""",
        (status, error_code, error_message, retries, should_set_acked_at, real_id, action_user_id),
    )
    # Handler-reported real outcome (additive, P-W2.3): e.g. panel_announce's
    # honest TTS result ({"tts": "played"|"http_401"|...}). Bounded so a rogue
    # panel can't bloat the ledger; non-dict / oversized payloads are dropped.
    handler_event = payload.get("event_data")
    if not isinstance(handler_event, dict) or len(json.dumps(handler_event, default=str)) > 2000:
        handler_event = None
    await append_ledger(
        db,
        action_id=real_id,
        user_id=action_user_id,
        panel_id=existing["panel_id"],
        event_type=f"ack:{status}",
        event_data={
            "ui_context": payload.get("ui_context", {}),
            "error_code": error_code,
            "error_message": error_message,
            **({"result": handler_event} if handler_event else {}),
        },
    )
    await db.commit()
    await broadcaster.broadcast(
        "all",
        "ui_action_status",
        {
            "action_id": real_id,
            "panel_id": existing["panel_id"],
            "status": status,
            "error_code": error_code,
            "error_message": error_message,
        },
    )
    return {"status": "ok", "action_id": real_id, "state": status}


@router.post("/state/sync")
async def sync_ui_state(
    payload: dict,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="sync")
    user_id = user["user_id"]
    panel_id = payload.get("panel_id")
    if not panel_id:
        raise HTTPException(status_code=400, detail="panel_id is required")
    await _authorize_panel(db, user, panel_id)

    page = payload.get("page")
    chat_session_id = payload.get("session_id")
    ui_context = json.dumps(payload.get("ui_context", {}))
    is_foreground = 1 if payload.get("is_foreground", True) else 0
    await db.execute(
        f"""INSERT INTO ui_panel_sessions (panel_id, user_id, chat_session_id, page, ui_context, is_foreground)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(panel_id) DO UPDATE SET
             user_id=excluded.user_id,
             chat_session_id=excluded.chat_session_id,
             page=excluded.page,
             ui_context=excluded.ui_context,
             is_foreground=excluded.is_foreground,
             last_seen_at=NOW(),
             updated_at=NOW(){_guest_conflict_guard(user)}""",
        (panel_id, user_id, chat_session_id, page, ui_context, is_foreground),
    )
    await db.commit()
    _note_owner_presence(user, panel_id, is_foreground)
    return {"status": "ok", "panel_id": panel_id}


@router.get("/session/{session_id}/context")
async def get_session_context(
    session_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="read")
    user_id = user["user_id"]
    cursor = await db.execute(
        """SELECT panel_id, page, ui_context, is_foreground, last_seen_at
           FROM ui_panel_sessions
           WHERE user_id = ? AND chat_session_id = ?
           ORDER BY updated_at DESC
           LIMIT 1""",
        (user_id, session_id),
    )
    row = await cursor.fetchone()
    if not row:
        return {"session_id": session_id, "context": None}
    data = dict(row)
    data["is_foreground"] = bool(data.get("is_foreground", 0))
    data["ui_context"] = json.loads(data.get("ui_context") or "{}")
    return {"session_id": session_id, "context": data}


@router.get("/actions/{action_id}/ledger")
async def get_action_ledger(
    action_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="read")
    user_id = user["user_id"]
    cursor = await db.execute(
        "SELECT id FROM ui_actions WHERE id = ? AND user_id = ?",
        (action_id, user_id),
    )
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Action not found")
    cursor = await db.execute(
        """SELECT event_type, event_data, created_at
           FROM ui_action_ledger
           WHERE action_id = ?
           ORDER BY created_at ASC""",
        (action_id,),
    )
    rows = await cursor.fetchall()
    items = []
    for row in rows:
        r = dict(row)
        r["event_data"] = json.loads(r.get("event_data") or "{}")
        items.append(r)
    return {"action_id": action_id, "events": items}


@router.post("/actions/{action_id}/retry")
async def retry_ui_action(
    action_id: str,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="retry")
    user_id = user["user_id"]
    cursor = await db.execute(
        """SELECT id, panel_id, status, retry_count, max_retries
           FROM ui_actions
           WHERE id = ? AND user_id = ?""",
        (action_id, user_id),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Action not found")
    item = dict(row)
    if item["retry_count"] >= item["max_retries"]:
        raise HTTPException(status_code=409, detail="Retry limit reached")

    await db.execute(
        """UPDATE ui_actions
           SET status='queued',
               retry_count = retry_count + 1,
               error_code = NULL,
               error_message = NULL,
               updated_at = NOW()
           WHERE id = ?""",
        (action_id,),
    )
    await append_ledger(
        db,
        action_id=action_id,
        user_id=user_id,
        panel_id=item["panel_id"],
        event_type="retry_queued",
        event_data={"retry_count_next": item["retry_count"] + 1},
    )
    await db.commit()
    await broadcaster.broadcast(
        "all",
        "ui_action",
        {
            "action_id": action_id,
            "panel_id": item["panel_id"],
            "status": "queued",
            "retry_count": item["retry_count"] + 1,
        },
    )
    return {"status": "ok", "action_id": action_id, "retry_count": item["retry_count"] + 1}


@router.post("/actions/requeue-stale")
async def requeue_stale_actions(
    timeout_seconds: int = Query(30, ge=5, le=600),
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    await require_feature_access(db, user, feature="ui_actions", action="requeue")
    user_id = user["user_id"]
    cursor = await db.execute(
        """SELECT id, panel_id, retry_count, max_retries
           FROM ui_actions
           WHERE user_id = ?
             AND status = 'running'
             AND updated_at::timestamptz < CURRENT_TIMESTAMP - (? * INTERVAL '1 second')
             AND retry_count < max_retries""",
        (user_id, timeout_seconds),
    )
    rows = await cursor.fetchall()
    action_ids = [r["id"] for r in rows]
    for r in rows:
        await db.execute(
            """UPDATE ui_actions
               SET status='queued', retry_count=retry_count+1, updated_at=NOW()
               WHERE id=?""",
            (r["id"],),
        )
        await append_ledger(
            db,
            action_id=r["id"],
            user_id=user_id,
            panel_id=r["panel_id"],
            event_type="requeue_stale",
            event_data={"timeout_seconds": timeout_seconds},
        )
        await broadcaster.broadcast(
            "all",
            "ui_action",
            {
                "action_id": r["id"],
                "panel_id": r["panel_id"],
                "status": "queued",
                "reason": "stale_timeout",
            },
        )
    await db.commit()
    return {"status": "ok", "requeued": len(action_ids), "action_ids": action_ids}


# ── Action Form Lifecycle ─────────────────────────────────────────────────────

@router.post("/panel/form/open")
async def open_action_form(
    request: Request,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Called by the touch panel when a full-screen action-form overlay opens.

    Registers the panel as having an active form so that subsequent voice
    commands are routed to field-filling rather than the main chat pipeline.

    Body: {"panel_id": "...", "panel_type": "calendar_event"|"shopping_list", "data": {...}}
    """
    body = await request.json()
    panel_id = str(body.get("panel_id") or "").strip() or None
    panel_type = str(body.get("panel_type") or "").strip()
    data = body.get("data") or {}

    if panel_id and panel_type:
        import panel_event_card as _pec

        if _pec.enabled():
            # The new-event card is the SERVER's (opened by a voice turn): this route never swaps its content, never keeps
            # its id or owner for new content, and never replaces anything while a card on this panel is being saved.
            from panel_form_state import clear_active_form, get_active_form

            if _pec.inflight_on(panel_id):
                raise HTTPException(status_code=409, detail="A card on this panel is being saved")
            if (panel_type == _pec.PANEL_TYPE or (get_active_form(panel_id) or {}).get("panel_type") == _pec.PANEL_TYPE) \
                    and not await _card_caller_on(request, user, panel_id):
                raise HTTPException(status_code=403, detail="Sign in on the panel to change this")
            _cur = get_active_form(panel_id)
            _cur_card = _cur is not None and _cur.get("panel_type") == _pec.PANEL_TYPE
            _claimed = str(((data or {}).get("card") or {}).get("form_id") or "") if isinstance(data, dict) else ""
            if panel_type == _pec.PANEL_TYPE:
                # Only the panel's own re-registration of the card that is open (same id) is accepted, as a no-op.
                if not _cur_card or _claimed != _cur.get("form_id"):
                    raise HTTPException(status_code=409, detail="That is not the open card")
                if not _pec.speaker_may_act(_cur, user.get("user_id")):
                    raise HTTPException(status_code=403, detail="Sign in on the panel to change this")
                logger.info("panel/form/open panel=%s type=%s (the open card, unchanged)", panel_id, panel_type)
                return {"status": "ok", "panel_id": panel_id, "panel_type": panel_type}
            if _cur_card:
                if not _pec.speaker_may_act(_cur, user.get("user_id")):
                    raise HTTPException(status_code=403, detail="Sign in on the panel to change this")
                clear_active_form(panel_id)      # a NEW form: nothing of the card (id, owner) carries over; the generation moves

        try:
            from panel_form_state import set_active_form
            from panel_form_state import adopt_owner
            set_active_form(panel_id, panel_type, data)   # keeps a voice-bound owner for the same live form
            adopt_owner(panel_id, user.get("user_id"))    # else the caller the panel is acting as
        except Exception as exc:
            logger.debug("panel/form/open state update failed (non-fatal): %s", exc)

    logger.info("panel/form/open panel=%s type=%s", panel_id, panel_type)
    return {"status": "ok", "panel_id": panel_id, "panel_type": panel_type}


@router.post("/panel/form/close")
async def close_action_form(
    request: Request,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Called by the touch panel when the action-form overlay is dismissed (cancel/close).

    Clears the active form state so voice commands return to the main pipeline.

    Body: {"panel_id": "..."}
    """
    body = await request.json()
    panel_id = str(body.get("panel_id") or "").strip() or None
    form_id = str(body.get("form_id") or "").strip()

    if panel_id and not form_id:
        # With the new-event card open (or being saved, or just saved) a close must NAME the card: an id-less close never
        # clears a card nor answers for one (a guest could otherwise discard a member's card). Flag off / other forms: main's.
        import panel_event_card as _pec

        if _pec.enabled():
            from panel_form_state import get_active_form

            _af = get_active_form(panel_id)
            if ((_af is not None and _af.get("panel_type") == _pec.PANEL_TYPE)
                    or (_af is None and (_pec.inflight_on(panel_id) or _pec.recent(panel_id)))):
                raise HTTPException(status_code=409, detail="Name the card to close")

    if panel_id and form_id:
        # The new-event card names itself: a close (a Cancel, possibly a late retry) for a card that is no longer the active
        # one must not clear a NEWER card. Only with ZOE_PANEL_EVENT_CARD on; a close with no id is main's, unchanged.
        import panel_event_card as _pec

        if _pec.enabled():
            from panel_form_state import get_active_form

            if not await _card_caller_on(request, user, panel_id):
                raise HTTPException(status_code=403, detail="Sign in on the panel to cancel this")
            active = get_active_form(panel_id)
            state = _pec.card_state(panel_id, form_id)
            caller = user.get("user_id")
            if state == "open":
                if not _pec.speaker_may_act(active, caller):
                    # the rule Confirm uses: a guest holding the card's id may not discard a member's card. A refused close
                    # changes NOTHING.
                    raise HTTPException(status_code=403, detail="Sign in on the panel to cancel this")
            elif state == "saving":
                # Once Confirm has STARTED a save, the card can no longer be cancelled: refused truthfully, nothing marked,
                # nothing cleared; Undo (owner-only) is the way back.
                if not _pec.speaker_may_act(_pec.inflight(panel_id, form_id), caller):
                    raise HTTPException(status_code=403, detail="Sign in on the panel to cancel this")
                return {"status": "not_cancelled", "card": "saving", "line": _pec.ALREADY_ADDING_LINE}
            elif state == "saved":
                if not _pec.undo_owner_ok((_pec.recent(panel_id) or {}).get("user_id"), caller):
                    raise HTTPException(status_code=403, detail="Sign in on the panel to cancel this")
                return {"status": "not_cancelled", "card": "saved", "line": _pec.ALREADY_ADDED_LINE}
            else:
                if active is not None:      # a NEWER card is open: a late close for an older one never clears it
                    raise HTTPException(status_code=409, detail="That card is not the open one")
                return {"status": "not_cancelled", "card": "gone", "line": _pec.NOTHING_TO_CANCEL_LINE}

    if panel_id:
        try:
            from panel_form_state import clear_active_form
            clear_active_form(panel_id)
        except Exception as exc:
            logger.debug("panel/form/close state clear failed (non-fatal): %s", exc)

    logger.info("panel/form/close panel=%s", panel_id)
    return {"status": "ok", "panel_id": panel_id}


# ── Action Form Confirm ───────────────────────────────────────────────────────

@router.post("/panel/form/confirm")
async def confirm_action_form(
    request: Request,
    user: dict = Depends(get_current_user),
    db=Depends(get_db),
):
    """Handle a Confirm submission from a full-screen action-form overlay.

    The touch panel posts the filled-in form data here. This endpoint routes
    the submission to the appropriate domain handler (calendar, list, etc.) and
    broadcasts a panel_close_action_form event so the overlay dismisses.

    Body:
        panel_type  – "calendar_event" | "shopping_list" | ...
        action_id   – optional, correlates back to the originating intent run
        session_id  – chat session that triggered the intent
        panel_id    – touch panel identifier
        data        – dict with filled-in field values
    """
    body = await request.json()
    panel_type = str(body.get("panel_type") or "").strip()
    panel_id = str(body.get("panel_id") or "").strip() or None
    session_id = str(body.get("session_id") or "").strip() or None
    data = body.get("data") or {}
    user_id = user["user_id"]
    import panel_principal as _pp

    _pp._note_actor(user)      # the action doors (music, home): who acts

    if not panel_type:
        raise HTTPException(status_code=400, detail="panel_type is required")

    # The form was presented over an unauthenticated push socket; if the panel has since fallen
    # back to a guest session (PIN session expired), the Done arrives as guest. A guest may save
    # only a guest-owned form: a member's form, or one whose owner state is gone (TTL / restart),
    # would otherwise be written under "guest" while the panel toasts "saved" — refuse, keep the
    # form open, and let the member sign in (PR #1999 review).
    from panel_form_state import confirm_is_misattributed
    if confirm_is_misattributed(panel_id, user_id):
        logger.warning("form/confirm refused: panel=%s type=%s guest session for a member's form", panel_id, panel_type)
        raise HTTPException(status_code=403, detail="Sign in on the panel to save this")

    import panel_event_card as _pec

    if _pec.enabled():
        # Decided by the SERVER's active form, never by what the client claims: with a card open, a Confirm that names another
        # type or another card id changes nothing (409); a card Confirm with no card open is a no-op below.
        from panel_form_state import get_active_form as _get_af

        _af = _get_af(panel_id) if panel_id else None
        _claim = str(body.get("form_id") or "").strip()
        _card_here = ((_af is not None and _af.get("panel_type") == _pec.PANEL_TYPE)
                      or panel_type == _pec.PANEL_TYPE or bool(_pec.inflight_on(panel_id)) or bool(_pec.recent(panel_id)))
        if _card_here and not await _card_caller_on(request, user, panel_id):
            raise HTTPException(status_code=403, detail="Sign in on the panel to save this")
        if panel_type != _pec.PANEL_TYPE and (
                (_claim and (_af is None or _claim != _af.get("form_id")))       # a card id that is not the open form's
                or (panel_type == "calendar_event" and (_pec.inflight_on(panel_id) or _pec.recent(panel_id)))):
            raise HTTPException(status_code=409, detail="That is not the open card")
        import panel_form_state as _pfs

        if (panel_type == "calendar_event" and panel_id in _pfs._GEN
                and not (_af is not None and _af.get("panel_type") == "calendar_event")):
            # A panel that has shown a card: an old-type calendar Confirm is only for an OPEN old-type calendar form (those carry no
            # id). With none open (a card cancelled, closed or saved), a delayed Confirm never reaches the old handler.
            raise HTTPException(status_code=409, detail="That is not the open card")
        if _af is not None and _af.get("panel_type") == _pec.PANEL_TYPE:
            _claimed_id = str(body.get("form_id") or "").strip()
            if panel_type != _pec.PANEL_TYPE or _claimed_id != _af.get("form_id"):      # the card's id is REQUIRED
                raise HTTPException(status_code=409, detail="That is not the open card")

    if panel_type == _pec.PANEL_TYPE and _pec.enabled():
        # The new-event card: saved ONCE (a tap and a spoken yes share one save; the second is a no-op),
        # through the same calendar_create executor; what is on the card wins over what the server last heard. The owner rule is
        # the one every card route applies (``owner_allows``: any guest-shaped caller is a guest).
        if _pec.owner_allows(panel_id, str(body.get("form_id") or ""), user_id) is False:
            raise HTTPException(status_code=403, detail="Sign in on the panel to save this")
        saved = await _pec.save_card(panel_id, form_id=str(body.get("form_id") or "") or None, user_id=user_id,
                                     overrides={k: data.get(k) for k in _pec.EVENT_FIELDS if k in data}, via="tap")
        if saved.erase_failed:   # forgotten during its save, and its row could NOT be erased (left to the forget retry): a failure
            raise HTTPException(status_code=502, detail="Could not finish that")
        if saved.forgotten:      # forgotten during its save: nothing kept and nothing said about it
            return {"status": "ok", "panel_type": panel_type, "saved": False, "gone": True, "result": "", "undo_ms": 0}
        if not saved.saved and not saved.already and not saved.line:
            raise HTTPException(status_code=502, detail="Could not save the event")
        if saved.already:
            # Its save is running (``adding``: the saved push follows), it is already saved (the panel's most recent save), or it
            # is gone unsaved (cancelled, closed, no card id): never "Saved" for anything but a save that happened.
            _state = _pec.card_state(panel_id, str(body.get("form_id") or ""))
            return {"status": "ok", "panel_type": panel_type, "saved": False, "adding": _state == "saving",
                    "already": _state == "saved", "gone": _state == "gone", "result": "", "undo_ms": 0}
        logger.info("form/confirm event card saved=%s already=%s", saved.saved, saved.already)
        return {"status": "ok", "panel_type": panel_type, "saved": saved.saved, "already": saved.already,
                "result": saved.line, "undo_ms": int(_pec.UNDO_WINDOW_S * 1000) if saved.event_id else 0}

    result_text = ""
    try:
        if panel_type == "calendar_event":
            try:
                from intent_router import execute_intent, detect_and_extract_intent
                from dataclasses import dataclass

                @dataclass
                class _SynthIntent:
                    name: str
                    slots: dict

                synth = _SynthIntent(
                    name="calendar_create",
                    slots={
                        "title": data.get("title", ""),
                        "date": data.get("date", ""),
                        "time": data.get("time", ""),
                        "duration": data.get("duration", ""),
                        "category": data.get("category", "general"),
                        "location": data.get("location", ""),
                        "notes": data.get("notes", ""),
                    },
                )
                result_text = await execute_intent(synth, user_id) or "Calendar event created."
            except Exception as exc:
                logger.warning("form/confirm calendar_create failed: %s", exc)
                result_text = f"Could not save event: {exc}"

        elif panel_type == "shopping_list":
            try:
                from intent_router import execute_intent
                from dataclasses import dataclass

                # If a specific new_item is flagged (panel pre-filled with existing items),
                # only submit that item to avoid duplicating items already in the list.
                new_item = data.get("new_item") or ""
                if new_item:
                    items_to_add = [new_item]
                else:
                    items_to_add = data.get("items") or []

                @dataclass
                class _SynthIntent:
                    name: str
                    slots: dict

                results = []
                list_name = data.get("list_name", "shopping")
                for item in items_to_add:
                    item_str = str(item).strip()
                    if not item_str:
                        continue
                    synth = _SynthIntent(
                        name="list_add",
                        slots={"item": item_str, "list_name": list_name, "list_type": list_name},
                    )
                    r = await execute_intent(synth, user_id)
                    if r:
                        results.append(r)
                result_text = "; ".join(results) if results else "Shopping list saved."
            except Exception as exc:
                logger.warning("form/confirm shopping_list failed: %s", exc)
                result_text = f"Could not save list: {exc}"

        else:
            result_text = f"Form confirmed (panel_type={panel_type!r}). No specific handler registered."

    except Exception as exc:
        logger.exception("form/confirm unhandled error: %s", exc)
        raise HTTPException(status_code=500, detail="Form submission failed")

    # Broadcast panel_close_action_form so the overlay dismisses on the panel.
    try:
        close_payload: dict = {}
        if panel_id:
            close_payload["panel_id"] = panel_id
        await broadcaster.broadcast("all", "ui_action", {
            "action": {
                "id": f"form_close_{uuid.uuid4().hex[:8]}",
                "action_type": "panel_close_action_form",
                "payload": close_payload,
            }
        })
    except Exception as exc:
        logger.debug("form/confirm close broadcast failed (non-fatal): %s", exc)

    # Clear the active form state so voice returns to the main pipeline.
    if panel_id:
        try:
            from panel_form_state import clear_active_form
            clear_active_form(panel_id)
        except Exception as exc:
            logger.debug("form/confirm state clear failed (non-fatal): %s", exc)

    logger.info("form/confirm panel_type=%s user=%s result=%s", panel_type, user_id, _utag(result_text))
    return {"status": "ok", "panel_type": panel_type, "result": result_text}


async def _card_caller_on(request: Request, user: dict, panel_id) -> bool:
    """Is this caller allowed to name ``panel_id`` for a new-event card? A signed-in member: yes (the owner rules decide the
    rest). A guest or a panel: ONLY its own panel, from its authenticated identity (``panel_principal.panel_of``), never the
    panel id the request carries."""
    import panel_event_card as _pec
    import panel_principal

    u = user or {}
    if not _pec._is_guest(u.get("user_id")) and not u.get("panel_id") and "device_token_role" not in u:
        return True
    return bool(panel_id) and await panel_principal.panel_of(request, u) == panel_id


from panel_principal import require_member_or_panel  # noqa: E402 - the card's routes: a member or the panel, then the owner rule


# ── The new-event card (ZOE_PANEL_EVENT_CARD; off = 404) ─────────────────────────────────────────────────────────────────────

@router.post("/panel/form/card")
async def event_card_touch(
    request: Request,
    user: dict = Depends(require_member_or_panel),
):
    """A touch edit on the open new-event card: ONE changed field (day, time, length, category - title, place and notes are said
    or done on the phone), written to the server's active form at once, so a spoken yes saves what is on screen.
    Body: {panel_id, form_id, field, value}."""
    import panel_event_card as _pec

    if not _pec.enabled():
        raise HTTPException(status_code=404, detail="Not found")
    body = await request.json()
    panel_id = str(body.get("panel_id") or "").strip() or None
    form_id = str(body.get("form_id") or "").strip() or None
    field = str(body.get("field") or "").strip()
    if not form_id:
        raise HTTPException(status_code=400, detail="form_id is required")
    if not await _card_caller_on(request, user, panel_id):
        raise HTTPException(status_code=403, detail="Sign in on the panel to change this")
    allowed = _pec.owner_allows(panel_id, form_id, user.get("user_id"))
    if allowed is None:
        raise HTTPException(status_code=409, detail="The card is no longer open")
    if not allowed:      # the rule Confirm uses (panel_form_state.caller_may_act): a guest may not change a member's card
        raise HTTPException(status_code=403, detail="Sign in on the panel to change this")
    if field not in _pec.TOUCH_FIELDS:
        raise HTTPException(status_code=400, detail="That field is not changed by touch")
    if not _pec.set_field(panel_id, field, str(body.get("value") if body.get("value") is not None else ""), form_id):
        raise HTTPException(status_code=409, detail="The card is no longer open")
    logger.info("panel/form/card field=%s", field)
    return {"status": "ok"}


@router.get("/panel/form/card")
async def event_card_read(
    request: Request,
    panel_id: str = Query(...),
    form_id: str = Query(...),
    user: dict = Depends(require_member_or_panel),
):
    """THIS card, by id: its state (``open | saving | saved | gone``) and, while it is open, its fields. Used by the page when
    a card reached it by id only (the persisted fallback carries no content) and to learn what became of a Confirm that got no
    answer. The panel showing it, or a member the owner rule allows; nothing after a forget (the card is gone)."""
    import panel_event_card as _pec

    if not _pec.enabled():
        raise HTTPException(status_code=404, detail="Not found")
    panel_id, form_id = str(panel_id or "").strip(), str(form_id or "").strip()
    if not await _card_caller_on(request, user, panel_id):
        raise HTTPException(status_code=403, detail="Sign in on the panel to see this")
    state = _pec.card_state(panel_id, form_id)
    if state == "gone":
        return {"status": "ok", "state": "gone"}
    from panel_form_state import caller_may_act

    is_panel = bool(user.get("panel_id")) and str(user.get("panel_id")) == panel_id      # bound above to its own panel
    owner = _pec.card_owner(panel_id, form_id)
    if not is_panel and not caller_may_act(owner, user.get("user_id")):
        raise HTTPException(status_code=403, detail="Sign in on the panel to see this")
    out = {"status": "ok", "state": state}
    if state == "open":
        out["data"] = _pec.card_content(panel_id, form_id)
    return out


@router.post("/panel/form/undo")
async def event_card_undo(
    request: Request,
    user: dict = Depends(require_member_or_panel),
):
    """The "Undo" on the "Added to your calendar" strip: deletes the event the card just added on this panel, that row only,
    inside the undo window. Body: {panel_id}."""
    import panel_event_card as _pec

    if not _pec.enabled():
        raise HTTPException(status_code=404, detail="Not found")
    body = await request.json()
    panel_id = str(body.get("panel_id") or "").strip() or None
    form_id = str(body.get("form_id") or "").strip() or None
    if not await _card_caller_on(request, user, panel_id):      # a guest undoes only on ITS OWN panel
        raise HTTPException(status_code=403, detail="Only the person who added it can undo it")
    if not _pec.undo_target_ok(panel_id, form_id):
        # the strip names the card it was shown for: only the panel's most recent save, inside its window, is undone
        raise HTTPException(status_code=409, detail="Too late to undo")
    allowed = _pec.undo_allowed(panel_id, user.get("user_id"))
    if allowed is False:      # owner-only (owner decision 2026-12-08): only the person it was saved for may take it back
        raise HTTPException(status_code=403, detail="Only the person who added it can undo it")
    ok = await _pec.undo_recent(panel_id, user.get("user_id"), form_id=form_id)
    logger.info("panel/form/undo undone=%s", ok)
    if not ok:
        raise HTTPException(status_code=409, detail="Too late to undo")
    return {"status": "ok", "undone": True}
