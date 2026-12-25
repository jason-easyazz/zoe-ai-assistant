"""A verified voice unlocks the screens you tap (flag-dark, ``ZOE_VOICE_SESSION_SCREENS``).

Owner decision 2026-11-29: while an ADULT member's verified voice session is open on a panel, the screens tapped on THAT
panel show that member's own things, read-only. Record, acceptance list and security model:
``docs/knowledge/voice-unlocks-screens.md``.

How. ``voice_session`` mints an opaque grant per session (adults only, flag on) and sends it in the ``voice_session`` frame on
the panel's own push channel. The page sends it back as ``X-Voice-Grant``; ``auth.get_current_user`` calls ``upgrade`` with the
principal the request already resolved to. ``upgrade`` returns the MEMBER principal only when every condition below holds at
request time, and the unchanged principal otherwise (fail closed: a refused grant is a guest, exactly as without the header):

* the flag is on and the request is not relayed (the relay has its own identity rules and never reaches here);
* the request's own principal is a plain guest (a member's session is never replaced; a degraded or override principal is no one);
* the method is ``GET`` and the matched route template is on ``ALLOWED_READS`` (the member's own read routes the panel screens use);
* the grant matches the OPEN, unexpired voice session of some panel (``voice_session.member_for_grant``; reading never renews it);
* the request proves it IS that panel (``panel_principal.request_is_this_panel_strict``: kiosk credential or registered address, never the tunnel);
* the member is still positively an adult (``manner_block.is_adult``, the test home control's two levels use).

The member id comes from the session record, never from the request. The principal has the member scope (``role: user``), never admin.
Flag OFF: ``upgrade`` returns the principal untouched before reading anything, and no grant is minted or sent.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

HEADER = "X-Voice-Grant"
FLAG = "ZOE_VOICE_SESSION_SCREENS"
_MAX_LEN = 128

# GET only, exact FastAPI route templates (``request.scope["route"].path``). Each filters to the caller's own rows plus
# family-visible ones (routers/people.py ``_visibility_filter_sql``, calendar_read ``_visibility_sql``, routers/reminders.py,
# routers/lists.py). Anything else - every write, settings, admin, the work board, payments, security, biometrics, forget,
# memories, notifications, home control, music - is not here and never will be by accident: a new entry is a reviewed change.
ALLOWED_READS = frozenset({
    "/api/people/",
    "/api/people/{person_id}",
    "/api/people/{person_id}/relationships",
    "/api/calendar/events",
    "/api/reminders/",
    "/api/lists/{list_type}",
    "/api/lists/{list_type}/{list_id}/items",
})


def enabled() -> bool:
    """``ZOE_VOICE_SESSION_SCREENS`` (default OFF), read per call. Also needs ``ZOE_VOICE_SESSION`` (no session, no grant)."""
    try:
        import typed_env

        return bool(typed_env.flag("ZOE_VOICE_SESSION_SCREENS"))
    except Exception:  # noqa: BLE001 - an unreadable flag is off
        return False


async def adult(member_id: Optional[str]) -> bool:
    """Positively an adult member (``manner_block.is_adult``): a child, a guest, a named guest without an adult account, a
    sentinel, an unknown account and a failed lookup are all False."""
    try:
        import voice_session

        m = str(member_id or "").strip()
        if not m or m in voice_session._SENTINELS:
            return False
        import manner_block

        return bool(await manner_block.is_adult(m, quiet=True))
    except Exception:  # noqa: BLE001 - not knowing is not an adult
        return False


def _plain_guest(user: Optional[Mapping[str, Any]]) -> bool:
    u = user or {}
    if u.get("auth_degraded") or u.get("unauthenticated_override") or u.get("voice_grant"):
        return False
    uid = str(u.get("user_id") or "").strip()
    return str(u.get("role") or "").strip().lower() == "guest" and bool(uid) and (
        uid in ("guest", "voice-guest") or uid.startswith("guest-"))


def _route_template(request: Any) -> str:
    try:
        route = (getattr(request, "scope", None) or {}).get("route")
        return str(getattr(route, "path", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _refused(reason: str, panel: str = "", member: str = "") -> None:
    """One throttled audit line with a CLOSED reason code only: never the member id, the panel id, the grant or a score.
    (``panel`` / ``member`` are accepted so call sites read plainly, and deliberately not logged.)"""
    try:
        from log_throttle import log_throttled

        log_throttled(logging.getLogger("zoe.voice_session"), logging.INFO, f"voice-grant:{reason}",
                      "VOICE_SESSION event=grant_refused reason=%s", reason)
    except Exception:  # noqa: BLE001
        pass


async def upgrade(request: Any, user: dict) -> dict:
    """The member principal for a valid voice grant on an allowlisted read, else ``user`` unchanged. Never raises."""
    try:
        if not enabled():
            return user
        raw = str(request.headers.get(HEADER, "") or "").strip()
        if not raw:
            return user
        if len(raw) > _MAX_LEN:
            _refused("malformed")
            return user
        import relay_ingress

        if relay_ingress.is_relay(request):
            _refused("relayed")
            return user
        if not _plain_guest(user):
            return user        # a member's own session (or anyone who is not the kiosk's guest) keeps what it resolved to
        if str(getattr(request, "method", "") or "").upper() != "GET":
            _refused("not_a_read")
            return user
        if _route_template(request) not in ALLOWED_READS:
            _refused("route_not_allowed")
            return user
        import voice_session

        hit = voice_session.member_for_grant(raw)
        if hit is None:
            _refused("no_open_session")
            return user
        panel_id, member = hit
        import panel_principal

        token_panel = str((user or {}).get("panel_id") or "").strip()
        if token_panel and token_panel != panel_id:
            _refused("other_panel_token", panel_id, member)      # a device token names ANOTHER panel
            return user
        if not await panel_principal.request_is_this_panel_strict(request, panel_id):
            _refused("not_this_panel", panel_id, member)
            return user
        if not await adult(member):
            _refused("not_adult", panel_id, member)
            return user
        # Re-read after the awaits: the session may have closed (lock, another voice) while we checked.
        if voice_session.member_for_grant(raw) != (panel_id, member):
            _refused("closed_during_check", panel_id, member)
            return user
        return {"user_id": member, "role": "user", "username": member, "permissions": [], "voice_grant": True}
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("voice grant check failed (%s) - ignored", type(exc).__name__)
        return user
