"""The routine card on the panel: ONE current step, big Done / Not now, "All done" at the end (design: slice B of
``docs/architecture/routines-usable-design.md``; drawn by ``zoe-ui/dist/js/touch-routine-card.js`` inside the card
``touch-voice-session.js`` owns).

WHEN. Only because Zoe is speaking about the routine (owner decision 2026-11-30): a voice turn at a panel whose reply NAMED a step
(``routines_tier`` after the walk rule) pushes the card to THAT panel's own channel (``voice_cards.push``, never 'all'); a turn that
finished the routine pushes "All done". No timer, no schedule, nothing unprompted. Off unless ``ZOE_ROUTINES`` and the panel card
channel (``ZOE_VOICE_SESSION``) are both on; with either off nothing is pushed and nothing is read.

A TAP IS A SPOKEN "DONE" / "LATER". The card token holds (panel, member, voice session, the named day line, whether the voice was
verified), lives ``rs.WALK_S``. A card is pushed ONLY after a turn whose speaker was RECOGNISED (owner 2026-11-30: acting on
a routine is for anyone recognised); an unverified voice gets the spoken answer and no card, and a tap on a card that was not
minted for a recognised voice is refused. It and is void once that line is no longer the one Zoe named. The tap runs the tier's own walk
answer (``routines_tier._bare`` -> ``routines_store.act_said``), so it acts ONLY on the step Zoe just named, for the same member and
session, and every store rule and the kernel door apply. Its answer names the
next step exactly as the spoken reply would, and that is what the card shows next. The token goes in the ``X-Panel-Card`` header
only; the request must also be the panel itself or that member's own session.

No scores, no streaks, no counts of missed lines: the card shows the step, the two buttons, or "All done" / "Paused today".
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Optional

import routines_store as rs

logger = logging.getLogger(__name__)

ENDPOINT = "/api/routines/card"
#: the heads of ``routines_tier._bare``'s replies when it CHANGED the line (ticked, skipped, kept on the list, or done with no day)
_DONE_HEADS = ("Ticked.", "Skipped.", "OK, I'll keep it on the list.", "Done.")
DONE_LABEL, LATER_LABEL = "Done", "Not now"
ALL_DONE = "All done"


def enabled() -> bool:
    if not rs.enabled():
        return False
    try:
        import voice_session

        return bool(voice_session.enabled())
    except Exception:  # noqa: BLE001
        return False


@dataclass
class Card:
    token: str
    panel_id: str
    member: str
    session_id: str
    day_step_id: str
    verified: bool
    expires: float
    voice_sid: Optional[int] = None              # the EXACT voice session it was minted in (``voice_session.session_id``)


_CARDS: "dict[str, Card]" = {}


def _mono() -> float:
    return time.monotonic()


def mint(panel_id: str, member: str, session_id: str, day_step_id: str, *, verified: bool) -> str:
    """One live routine card per panel: every older one of that panel (and every expired one) is void."""
    now = _mono()
    for t in [t for t, c in _CARDS.items() if c.panel_id == panel_id or c.expires < now]:
        _CARDS.pop(t, None)
    tok = secrets.token_urlsafe(24)
    try:
        import voice_session

        vsid = voice_session.session_id(panel_id)
    except Exception:  # noqa: BLE001 - no session id: the card is honoured only for the member's own session
        vsid = None
    _CARDS[tok] = Card(tok, panel_id, member, session_id, day_step_id, verified, now + rs.WALK_S, vsid)
    return tok


def forget_member(member: str) -> None:
    for t in [t for t, c in _CARDS.items() if c.member == member]:
        _CARDS.pop(t, None)


def reset() -> None:
    _CARDS.clear()


def _frame(panel_id: str, member: str, *, text: str = "", token: str = "", end: str = "") -> dict:
    return {"panel_id": panel_id, "member_id": member, "kind": "routine", "private": True, "title": "Your routine",
            "endpoint": ENDPOINT, "card_token": token, "step": {"text": text} if text else None, "end": end,
            "done_label": DONE_LABEL, "later_label": LATER_LABEL}


async def _named_frame(panel_id: str, session_id: str, member: str, verified: bool) -> Optional[dict]:
    ds_id = rs.named_step(session_id, member)
    if ds_id is None:
        return None
    lines = await rs.live_lines(member, [ds_id])                   # re-read NOW, under the gate, shielded
    if not lines or await rs.names_forgotten({member}, lines[0]["text"]):
        return None
    return _frame(panel_id, member, text=lines[0]["text"], token=mint(panel_id, member, session_id, ds_id, verified=verified))


@rs.entry   # the erase-gate snapshot is taken first (it joins the turn's when called from one)
async def after_turn(panel_id: str, session_id: str, member: str, *, verified: bool, named: bool, finished: bool) -> int:
    """Called by the tier after a claimed voice turn at ``panel_id``. ``named``: the reply named ONE step (the walk is open on it);
    ``finished``: the reply said the routine is done. Never raises; 0 = nothing pushed."""
    try:
        if not panel_id or not enabled():
            return 0
        if not verified:
            # Owner decision 2026-11-30: acting on a routine is for anyone RECOGNISED. A turn whose speaker was not verified
            # gets the spoken answer only: no card, so nothing on the panel can act as that member (review of 6fad7bea).
            return 0
        frame = await _named_frame(panel_id, session_id, member, verified) if named else (
            _frame(panel_id, member, end=ALL_DONE) if finished else None)
        if frame is None:
            return 0
        import voice_cards

        return int(await voice_cards.push(frame) or 0)
    except Exception as exc:  # noqa: BLE001 - a card is an addition to the spoken answer, never a condition of it
        logger.debug("ROUTINE_CARD push failed: %s", type(exc).__name__)
        return 0


class CardError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


def authorize(token: str, caller: Optional[dict] = None, *, panel: str = "") -> Card:
    """The card a tap may act on. It exists and has not expired; Zoe has not moved on from its step; and EITHER the request is
    that member's own signed-in session, OR it comes from the EXACT panel the card was made for (resolved to a concrete panel id;
    unresolved or another panel is refused) within the EXACT voice session it was minted in, still open for that member. So a token kept after the session closed,
    or carried to another panel, acts as nobody: a closed session voids every card of that member at once, server-side, by this
    check (landing review of 4ece11ef; the same rule as ``panel_review_cards.authorize``, plus the same-panel check)."""
    card = _CARDS.get(str(token or ""))
    if card is None or card.expires < _mono():
        _CARDS.pop(str(token or ""), None)
        raise CardError(404, "card_gone")
    u = caller or {}
    own = (str(u.get("user_id") or "") == card.member and "device_token_role" not in u and not u.get("panel_id")
           and not u.get("auth_degraded"))
    if not own:
        # ``panel`` = WHICH panel this request is (``panel_principal.panel_of``: a device token's panel, the kiosk credential's,
        # or the one panel registered at its address); "" = not resolvable. Only the exact panel the card was made for taps it:
        # "some panel" is never "this panel" (landing review of e426f675).
        if not panel or panel != card.panel_id:
            raise CardError(403, "other_panel")
        try:
            import voice_session

            # ... and only within the EXACT voice session it was minted in: closing and reopening voids every older card.
            live = (card.voice_sid is not None and voice_session.session_id(card.panel_id) == card.voice_sid
                    and voice_session.active_member(card.panel_id) == card.member)
        except Exception:  # noqa: BLE001 - fail closed
            live = False
        if not live:
            _CARDS.pop(card.token, None)
            raise CardError(403, "session_closed")
    if rs.named_step(card.session_id, card.member) != card.day_step_id:
        _CARDS.pop(card.token, None)
        raise CardError(409, "moved_on")                           # Zoe has named another step (or the walk ended)
    return card


@rs.entry   # the erase-gate snapshot is taken first: no lookup in this turn can be outrun by a forget
async def tap(token: str, action: str, *, caller: Optional[dict] = None, panel: str = "") -> dict:
    """``action`` = done | later. The tier's own walk answer, then the next card (or the end). Raises ``CardError``."""
    if action not in ("done", "later"):
        raise CardError(400, "bad_action")
    card = authorize(token, caller, panel=panel)
    if not card.verified:
        _CARDS.pop(card.token, None)
        raise CardError(403, "not_recognised")                     # never minted for one (``after_turn``); refused if it were
    _CARDS.pop(card.token, None)                                   # single use: the answer carries the next card's token
    import routines_tier as rt

    said = await rt._bare("done" if action == "done" else "snooze", card.session_id, card.member, card.verified)
    nxt = await _named_frame(card.panel_id, card.session_id, card.member, card.verified)
    # Success is what the walk answer says it DID (its fixed heads), never "any reply": a refusal ("That one's already sorted."
    # when another session ticked it first, "I can only tick ...") is not a tick, and never reads as the end of the routine.
    ok = bool(said) and said.startswith(_DONE_HEADS)
    end = ALL_DONE if (nxt is None and ok and action == "done") else ""
    return {"ok": ok, "said": said or "", "step": nxt["step"] if nxt else None, "card_token": nxt["card_token"] if nxt else "",
            "end": end}
