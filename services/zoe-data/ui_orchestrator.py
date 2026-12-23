import json
import uuid
from typing import Any, Dict, Optional

from push import broadcaster

ACTION_STATES = {"queued", "running", "success", "failed", "blocked", "skipped"}
# A voice turn's delivery to a panel's screen carries this payload key (the panel id): that panel's poll serves it whoever it is
# filed under (routers/ui_actions.get_pending_ui_actions). Nothing else may set it.
VOICE_PANEL_KEY = "_voice_panel"

# SERVER-ONLY markers, in one place. No inbound payload may carry them: ``enqueue_ui_action`` - the ONE writer of ui_actions rows
# (tests/test_ui_action_writes_scan.py pins that no other INSERT exists) - strips every key that normalises to one of these, at
# any depth, from EVERY payload before storage, and only the voice path then sets the marker itself. ``requested_by="voice"`` is
# reserved the same way. The poll also honours the marker only on a row the voice path produced (``served_to_poll_sql``).
RESERVED_PAYLOAD_KEYS = frozenset({VOICE_PANEL_KEY})
RESERVED_REQUESTED_BY = frozenset({"voice"})
#: the action types a voice delivery produces (the only rows the panel mark is honoured on)
VOICE_PANEL_ACTION_TYPES = ("panel_navigate", "show_card", "panel_show_action_form", "panel_request_auth")


def _norm_key(key) -> str:
    return "".join(str(key).split()).lower()


def strip_reserved(value):
    """``value`` with every RESERVED_PAYLOAD_KEYS key removed, at any depth (dicts in lists too), spelling-insensitively."""
    reserved = {_norm_key(k) for k in RESERVED_PAYLOAD_KEYS}
    if isinstance(value, dict):
        return {k: strip_reserved(v) for k, v in value.items() if _norm_key(k) not in reserved}
    if isinstance(value, list):
        return [strip_reserved(v) for v in value]
    return value

# A voice delivery filed under SOMEONE ELSE is served to a panel's poll only for this long after it was made: the deferred copy of
# what was just pushed live to that same screen (the reloaded page's card). Past it, only its owner's own mailbox sees it.
VOICE_PANEL_SERVE_S = 120


GUEST_MAILBOX = "guest"


def served_to_poll_sql(proven: bool, credential: bool = False) -> str:
    """THE rule for which of one panel's ``ui_actions`` rows a poll may read - and so acknowledge as DELIVERED ("the screen
    showed it"). Decided once per request by ``routers/ui_actions._poll_scope``; ``owner`` below comes from it:
      * a caller that does NOT prove it is that panel: rows owned by the caller's OWN authenticated identity only (``owner`` =
        that identity, or "" for a caller with none - a bare guest - which matches nothing);
      * the panel proven by its ADDRESS (unique, recently seen with its token): rows addressed to it - ``owner``'s rows (the
        panel's mailbox, chosen by the existing panel-session rule) and guest rows for this panel;
      * the panel proven by a CREDENTIAL (its device token, or its kiosk credential): those, plus another owner's voice
        delivery marked for this panel within ``VOICE_PANEL_SERVE_S``. An address never reaches another person's row.
    Every row is addressed to the panel (``panel_id = ?``). Nothing about a card's CONTENT rides on this. Postgres."""
    if not proven:
        return "panel_id = ? AND user_id = ? AND user_id <> ''"
    if not credential:
        return "panel_id = ? AND (user_id = ? OR user_id = '" + GUEST_MAILBOX + "')"
    types = ", ".join("'" + t + "'" for t in VOICE_PANEL_ACTION_TYPES)
    return ("panel_id = ? AND (user_id = ? OR user_id = '" + GUEST_MAILBOX + "' OR (requested_by = 'voice' AND action_type IN ("
            + types + ") AND payload::jsonb->>'" + VOICE_PANEL_KEY
            + "' = ? AND created_at::timestamptz >= CURRENT_TIMESTAMP - (?::int * INTERVAL '1 second')))")


def served_to_poll_params(panel_id: str, owner: str, proven: bool, credential: bool = False) -> tuple:
    if not proven:
        return (panel_id, owner or "")
    if not credential:
        return (panel_id, owner)
    return (panel_id, owner, panel_id, VOICE_PANEL_SERVE_S)


async def update_ui_actions(db, set_sql: str, set_params: tuple = (), *, owner: str, row_id: Optional[str] = None,
                            where_sql: str = "", where_params: tuple = ()):
    """THE way a ``ui_actions`` row is changed. Every UPDATE is partitioned by OWNER (``user_id = owner`` is always part of it):
    no statement may change a row's status, error fields or timestamps because of a row owned by someone else - a "newest
    wins" cleanup compares only rows of the same owner. ``row_id``: one row, from a prior owner-checked read. ``where_sql``:
    further conditions (they must not reach across owners). Pinned by ``tests/test_ui_action_writes_scan.py``."""
    if not owner or not str(owner).strip():
        raise ValueError("a ui_actions update names the owner whose rows it changes")
    if any(w in set_sql.upper() for w in (" WHERE ", "UPDATE ")):
        raise ValueError("pass conditions as where_sql, not inside the SET clause")
    where = ["user_id = ?"]
    params: list = [*set_params, str(owner)]
    if row_id is not None:
        where.append("id = ?")
        params.append(row_id)
    if where_sql:
        where.append("(" + where_sql + ")")
        params.extend(where_params)
    return await db.execute("UPDATE ui_actions SET " + set_sql + " WHERE " + " AND ".join(where), tuple(params))

ALLOWED_ACTION_TYPES = {
    "navigate",
    "open_panel",
    "focus",
    "fill",
    "submit",
    "create_record",
    "update_record",
    "delete_record",
    "highlight",
    "notify",
    "refresh",
    "click",
    # Touch panel control actions (consumed by touch-ui-executor.js on the kiosk)
    "panel_navigate",
    "panel_navigate_fullscreen",
    "panel_clear",
    "panel_browser_frame",
    "panel_show_fullscreen",
    "panel_announce",
    "panel_request_auth",
    "panel_set_mode",
    "panel_show_smart_home",
    "panel_show_media",
    "panel_show_research_report",
    "panel_open_form",
    "panel_stream_text",
    "panel_dismiss_ambient",
    "panel_close_action_form",
    "panel_list_update",
    "panel_show_action_form",
    "panel_update_field",
    "show_card",
}
DANGEROUS_ACTION_TYPES = {"delete_record"}


def _requires_confirmation(action_type: str) -> bool:
    return action_type in DANGEROUS_ACTION_TYPES


async def append_ledger(
    db,
    action_id: str,
    user_id: str,
    event_type: str,
    event_data: Optional[Dict[str, Any]] = None,
    panel_id: Optional[str] = None,
) -> None:
    await db.execute(
        """INSERT INTO ui_action_ledger (id, action_id, user_id, panel_id, event_type, event_data)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            uuid.uuid4().hex[:16],
            action_id,
            user_id,
            panel_id,
            event_type,
            json.dumps(event_data or {}),
        ),
    )


async def enqueue_ui_action(
    db,
    *,
    user_id: str,
    action_type: str,
    payload: Dict[str, Any],
    requested_by: str = "system",
    panel_id: Optional[str] = None,
    chat_session_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    confirmation_token: Optional[str] = None,
    commit: bool = True,
    broadcast: bool = True,
    voice_panel_delivery: bool = False,
) -> Dict[str, Any]:
    """``voice_panel_delivery``: a voice turn's delivery to ``panel_id``'s SCREEN, filed under ``user_id`` exactly as given (the
    turn's own settled identity, ``routers.voice_tts._voice_mailbox``) - never rewritten to whoever is signed in at the panel.
    The row is marked (payload ``VOICE_PANEL_KEY``) so that panel's poll serves it whoever it is filed under."""
    if action_type not in ALLOWED_ACTION_TYPES:
        raise ValueError(f"Unsupported action type: {action_type}")

    # EVERY inbound payload loses the server-only markers before anything else sees it; only the voice path re-adds its own
    payload = strip_reserved(payload or {})
    if str(requested_by or "").strip().lower() in RESERVED_REQUESTED_BY and not voice_panel_delivery:
        requested_by = "api"              # only the voice path's own deliveries are "voice"
    if voice_panel_delivery:
        if not panel_id:
            raise ValueError("a voice panel delivery names its panel")
        payload = {**(payload or {}), VOICE_PANEL_KEY: str(panel_id)}
    elif not panel_id:
        # No panel specified — find the requester's foreground panel.
        cursor = await db.execute(
            """SELECT panel_id
               FROM ui_panel_sessions
               WHERE user_id = ? AND is_foreground = 1
               ORDER BY updated_at DESC
               LIMIT 1""",
            (user_id,),
        )
        row = await cursor.fetchone()
        panel_id = row["panel_id"] if row else None

    if panel_id and not voice_panel_delivery:
        # Resolve the user that owns this panel (who will poll for its actions).
        # This ensures actions are stored under the panel's user, not the requester's
        # user — so the kiosk can always find its own actions regardless of who queued them.
        cursor = await db.execute(
            """SELECT user_id FROM ui_panel_sessions WHERE panel_id = ?
               ORDER BY last_seen_at DESC LIMIT 1""",
            (panel_id,),
        )
        row = await cursor.fetchone()
        if row and row["user_id"]:
            user_id = row["user_id"]

    if idempotency_key:
        cursor = await db.execute(
            """SELECT id, status, action_type, payload, panel_id, chat_session_id,
                      requires_confirmation, confirmation_token
               FROM ui_actions
               WHERE user_id = ? AND idempotency_key = ?
               LIMIT 1""",
            (user_id, idempotency_key),
        )
        existing = await cursor.fetchone()
        if existing:
            existing_payload = existing["payload"]
            if isinstance(existing_payload, str):
                try:
                    existing_payload = json.loads(existing_payload)
                except json.JSONDecodeError:
                    existing_payload = {}
            return {
                "id": existing["id"],
                "action_id": existing["id"],
                "user_id": user_id,
                "panel_id": existing["panel_id"] or panel_id,
                "chat_session_id": existing["chat_session_id"],
                "action_type": existing["action_type"],
                "payload": existing_payload or {},
                "status": existing["status"],
                "requires_confirmation": bool(existing["requires_confirmation"]),
                "confirmation_token": existing["confirmation_token"]
                if existing["requires_confirmation"]
                else None,
                "deduped": True,
            }

    action_id = uuid.uuid4().hex[:16]
    requires_confirmation = 1 if _requires_confirmation(action_type) else 0
    if requires_confirmation and not confirmation_token:
        confirmation_token = uuid.uuid4().hex[:12]

    await db.execute(
        """INSERT INTO ui_actions (
               id, user_id, panel_id, chat_session_id, idempotency_key, action_type, payload,
               status, requires_confirmation, confirmation_token, requested_by
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
        (
            action_id,
            user_id,
            panel_id,
            chat_session_id,
            idempotency_key,
            action_type,
            json.dumps(payload or {}),
            requires_confirmation,
            confirmation_token,
            requested_by,
        ),
    )
    await append_ledger(
        db,
        action_id=action_id,
        user_id=user_id,
        panel_id=panel_id,
        event_type="queued",
        event_data={
            "action_type": action_type,
            "payload": payload,
            "requires_confirmation": bool(requires_confirmation),
        },
    )
    if commit:
        await db.commit()

    message = {
        "action_id": action_id,
        "user_id": user_id,
        "panel_id": panel_id,
        "chat_session_id": chat_session_id,
        "action_type": action_type,
        "payload": payload,
        "status": "queued",
        "requires_confirmation": bool(requires_confirmation),
        "confirmation_token": confirmation_token if requires_confirmation else None,
    }
    if broadcast:
        # the delivery re-check's keys (routers/ui_actions._scoped_announce_ok: a member id, the fallback line) stay in the
        # stored row: the frame a screen receives never carries them
        frame = message
        if isinstance(payload, dict) and any(k in payload for k in _ROW_ONLY_PAYLOAD_KEYS):
            frame = dict(message, payload={k: v for k, v in payload.items() if k not in _ROW_ONLY_PAYLOAD_KEYS})
        if panel_id:
            await broadcaster.broadcast_to_panel(panel_id, "ui_action", frame)
        else:
            await broadcaster.broadcast("all", "ui_action", frame)
    return message


#: payload keys kept in the queued row for the server's own delivery checks, never sent to a screen
_ROW_ONLY_PAYLOAD_KEYS = frozenset({"scope_member", "guest_safe_message", VOICE_PANEL_KEY})
