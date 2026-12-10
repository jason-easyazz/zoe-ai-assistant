"""
Shared in-memory state for active action-form panels.

Tracks which panels currently have a full-screen action form overlay open
so that incoming voice utterances can be routed to field-filling instead
of the main chat pipeline.

Both voice_tts.py and routers/ui_actions.py import from this module.
State is per-process (fine for single-process uvicorn deployments).
"""
from __future__ import annotations

import time
from typing import Optional

# panel_id → {panel_type, slots, opened_at, expire_at, owner_user_id}
_ACTIVE_FORMS: dict[str, dict] = {}

# Forms auto-expire after 10 minutes of inactivity to prevent ghost state.
_FORM_TTL_S: float = 600.0

# panel_id -> generation: bumped by every change of WHICH form is open (a new form, a clear: cancel, close, save, drop). An async
# step that acts on a form takes it before its first await and acts after an await only if it is unchanged (``generation``).
# Re-registering the SAME live new-event card (its id in the new slots) is not a change and does not bump it.
_GEN: dict[str, int] = {}


def generation(panel_id: Optional[str]) -> int:
    return _GEN.get(panel_id or "", 0)


def _card_flag() -> bool:
    try:
        from typed_env import env_bool

        return env_bool("ZOE_PANEL_EVENT_CARD", False)
    except Exception:  # noqa: BLE001
        return False


def _bump(panel_id: Optional[str], *, card: bool = True) -> None:
    """Move the panel's generation - only with ZOE_PANEL_EVENT_CARD on (off: main, no state kept), and only for a panel that
    has shown a new-event card (``card``: the change involves one, or the panel already has an entry). ``_GEN`` is therefore
    bounded by the panels that ever showed a card; an entry is never dropped, so a captured generation can never be reused."""
    pid = panel_id or ""
    if not _card_flag() or not (card or pid in _GEN):
        return
    _GEN[pid] = _GEN.get(pid, 0) + 1


def _is_card(entry: Optional[dict]) -> bool:
    return bool(entry) and entry.get("panel_type") == "calendar_event_card"


def set_active_form(
    panel_id: str,
    panel_type: str,
    slots: Optional[dict] = None,
    owner_user_id: Optional[str] = None,
) -> None:
    """Register an open action form for a panel.

    ``owner_user_id`` is the member the form was presented FOR (set server-side by the voice
    path). It is the authority ``confirm_action_form`` checks, because the push socket that
    delivers the form is unauthenticated: whoever is standing at a guest-recovered panel
    sees the form, and their Done must not write the owner's data under ``guest``. The panel's
    own ``/panel/form/open`` call re-registers the form without an owner; that must not erase
    one already bound for the same live form, so it is carried over.
    """
    now = time.monotonic()
    prev = _ACTIVE_FORMS.get(panel_id)
    if (
        owner_user_id is None
        and prev is not None
        and prev.get("panel_type") == panel_type
        and now <= prev["expire_at"]
    ):
        owner_user_id = prev.get("owner_user_id")
    entry = {
        "panel_type": panel_type,
        "slots": slots or {},
        "opened_at": now,
        "expire_at": now + _FORM_TTL_S,
        "owner_user_id": owner_user_id,
    }
    # The new-event card (panel_event_card, flag-dark) binds its id to the live form; a re-registration of the SAME live card
    # (its id in the new slots: the panel's own /panel/form/open) keeps it and does not move the generation. A NEW card starts
    # clean. Only card entries carry ``form_id``.
    new_card = (slots or {}).get("card") if isinstance(slots, dict) else None
    new_id = new_card.get("form_id") if isinstance(new_card, dict) else None
    if (prev is not None and prev.get("panel_type") == panel_type and now <= prev["expire_at"] and prev.get("form_id")
            and new_id == prev.get("form_id")):
        entry["form_id"] = prev.get("form_id")
    else:
        _bump(panel_id, card=_is_card(prev) or panel_type == "calendar_event_card")
    _ACTIVE_FORMS[panel_id] = entry


def get_active_form(panel_id: str) -> Optional[dict]:
    """Return the active form data for a panel, or None if expired/absent."""
    entry = _ACTIVE_FORMS.get(panel_id)
    if entry is None:
        return None
    if time.monotonic() > entry["expire_at"]:
        del _ACTIVE_FORMS[panel_id]
        _bump(panel_id, card=_is_card(entry))
        return None
    return entry


def adopt_owner(panel_id: Optional[str], user_id: Optional[str]) -> bool:
    """Bind ``user_id`` as the owner of a live form that has none yet (never overwrites one).

    Forms the panel opens itself (chat-driven ``panel_show_action_form``) reach
    ``/panel/form/open`` with no voice-bound owner; the authenticated caller there IS who the
    panel is acting as, so a guest-opened form becomes the guest's to save and a member-opened
    one stays the member's after a guest downgrade. Returns True when it bound an owner.
    """
    entry = get_active_form(panel_id) if panel_id else None
    uid = str(user_id or "").strip()
    if entry is None or entry.get("owner_user_id") or not uid:
        return False
    entry["owner_user_id"] = uid
    return True


def confirm_is_misattributed(panel_id: Optional[str], confirmer_user_id: Optional[str]) -> bool:
    """Must a Done from ``confirmer_user_id`` be REFUSED rather than saved as ``guest``?

    Fails CLOSED for a guest: a guest may save only a form whose bound owner is ``guest``. A
    member's form (the panel fell back to guest after the PIN session expired), a form with no
    bound owner, and no form at all (past ``_FORM_TTL_S``, a zoe-data restart, another panel, no
    panel id; the browser overlay has no matching expiry) are all refused, since the write would
    otherwise land under ``guest`` while the panel says it saved. A signed-in member is
    authenticated and is never refused here, even for a form this process no longer knows.
    """
    if _card_flag():      # ZOE_PANEL_EVENT_CARD: every guest-shaped id is a guest (``is_guest_caller``), as on every card route
        if not is_guest_caller(confirmer_user_id):
            return False
        entry = get_active_form(panel_id) if panel_id else None
        return not _guest_owned((entry or {}).get("owner_user_id"))
    if str(confirmer_user_id or "").strip().lower() not in {"", "guest"}:
        return False      # main's early return: a signed-in member, no form lookup at all
    entry = get_active_form(panel_id) if panel_id else None
    owner = str((entry or {}).get("owner_user_id") or "").strip().lower()
    return owner != "guest"


def caller_may_act(owner_user_id: Optional[str], caller_user_id: Optional[str]) -> bool:
    """THE owner rule for a panel form (and what was saved from it): a signed-in member may act; a guest (or no identity) may act
    only on something whose bound owner is ``guest``. ``confirm_is_misattributed`` is this rule for a Confirm; the new-event
    card's touch edits and Undo use the same one (``panel_event_card``)."""
    if not is_guest_caller(caller_user_id):
        return True
    return _guest_owned(owner_user_id)


#: the shared guest / sentinel identities: ``panel_principal.is_guest_id`` (``guest``, ``voice-guest``, ``guest-...``, none) plus the
#: voice lane's sentinels (``voice_tts._GUEST_SENTINEL_USERS``: ``voice-daemon``, ``anonymous``). Never a member.
_GUEST_SENTINELS = frozenset({"", "guest", "voice-guest", "voice-daemon", "anonymous"})


def is_guest_caller(user_id: Optional[str]) -> bool:
    """THE one answer to "is this caller a guest?" for the panel form owner rule and every new-event card route (confirm, close,
    undo, touch, read, open, and the spoken path): no identity, or any guest-shaped / sentinel id, case-insensitive. Never
    compare a caller id to a literal anywhere else."""
    u = str(user_id or "").strip().lower()
    return u in _GUEST_SENTINELS or u.startswith("guest-")


def _guest_owned(owner_user_id: Optional[str]) -> bool:
    """A form bound to a guest (any guest-shaped id). A form with NO bound owner is not guest-owned: a guest is refused it."""
    return bool(str(owner_user_id or "").strip()) and is_guest_caller(owner_user_id)


def clear_active_form(panel_id: str) -> None:
    """Remove the active form state for a panel (on confirm or cancel)."""
    _bump(panel_id, card=_is_card(_ACTIVE_FORMS.pop(panel_id, None)))


def is_form_active(panel_id: str) -> bool:
    return get_active_form(panel_id) is not None
