"""The device "it" means in typed chat (owner decision, issue #3035): the last device Zoe CONTROLLED for THAT PERSON, for as long as
the SAME conversation carries on. In a new conversation there is no "it" (she asks which one).

THE RULE
  * per person AND per conversation: one small record per person, carrying the conversation it belongs to. A turn of another
    person never sees it; a turn of the same person in another conversation drops it (that conversation has ended).
  * written ONLY when the bridge confirmed the device was controlled (``smart_home_service.record_device_receipt``: the ids
    ``set_device`` confirmed). A refusal, a failure, an unavailable device, a "which one?" question or a status read writes nothing.
  * a turn about something else (the time, the weather, a list) leaves it alone; only another controlled device replaces it.
  * no person (a guest sentinel, the shared panel viewer, an unknown voice) = no "it".
  * it holds entity ids and the last on/off only, never words; dropped on a forget / member delete (``forget_redact.clear_turn_caches``).

THE CONVERSATION is the path's own session id: typed chat's ``session_id`` from ``session_continuity.resolve_session_id``
(``routers/chat.py``), bound once per turn by ``bind``. A path that never binds (the voice lane, a brain tool's separate dispatch
request) neither writes nor reads here, and keeps its own rule.

Stdlib only; nothing here raises.
"""
from __future__ import annotations

import contextvars
from collections import OrderedDict
from typing import Optional

#: ids that name nobody (``user_filters.GUEST_USERS``, the panel's household viewer / actor, the household owner account)
_NOBODY = frozenset({"", "guest", "anonymous", "voice-guest", "voice-daemon", "family-admin", "__household__", "panel"})
_CAP = 512                       # people held at once (one record each); the least recently used goes first

#: person -> (conversation, entity ids controlled, the last on/off: "turn_on" | "turn_off" | "")
_BY_PERSON: "OrderedDict[str, tuple[str, tuple[str, ...], str]]" = OrderedDict()
#: this turn's (person, conversation); None = this path does not use the rule
_TURN: "contextvars.ContextVar[Optional[tuple[str, str]]]" = contextvars.ContextVar("zoe_last_device_turn", default=None)


def _person(user_id: object) -> str:
    uid = str(user_id or "").strip()
    return "" if uid.lower() in _NOBODY or uid.lower().startswith("guest-") else uid


def bind(user_id: object, conversation: object) -> None:
    """A typed-chat turn starts: it belongs to ``user_id`` in ``conversation``. The person's record from ANOTHER conversation is
    dropped here (a new conversation ends "it"). One dict lookup."""
    try:
        who, conv = _person(user_id), str(conversation or "")
        _TURN.set((who, conv) if who and conv else ("", ""))
        rec = _BY_PERSON.get(who) if who else None
        if rec is not None and rec[0] != conv:
            _BY_PERSON.pop(who, None)
    except Exception:  # noqa: BLE001
        return


def bound() -> bool:
    """Does this turn's path use the rule (typed chat)? Then the older time-window "it" notes must not answer for it."""
    return _TURN.get() is not None


def remember(user_id: object, entity_ids: object, action: object = "") -> None:
    """The bridge CONFIRMED these devices were controlled for ``user_id`` on this turn: they are "it" now."""
    try:
        turn = _TURN.get()
        who = _person(user_id)
        if not turn or not turn[0] or turn[0] != who:
            return
        ids = tuple(str(e) for e in (entity_ids or ()) if e)[:8]
        if not ids:
            return
        last = str(action or "")
        _BY_PERSON.pop(who, None)
        _BY_PERSON[who] = (turn[1], ids, last if last in ("turn_on", "turn_off") else "")
        while len(_BY_PERSON) > _CAP:
            _BY_PERSON.popitem(last=False)
    except Exception:  # noqa: BLE001
        return


def recall() -> tuple[tuple[str, ...], str]:
    """(entity ids, last on/off) of "it" for this turn's person in this conversation; ((), "") when there is none."""
    try:
        turn = _TURN.get()
        if not turn or not turn[0]:
            return (), ""
        rec = _BY_PERSON.get(turn[0])
        if rec is None or rec[0] != turn[1]:
            return (), ""
        return rec[1], rec[2]
    except Exception:  # noqa: BLE001
        return (), ""


def followup_slots(text: str) -> Optional[dict]:
    """The ``smart_home`` slots for a bare pronoun command ("turn it off", "switch it back on", "turn it back") about "it", or
    None. Only a turn whose person has an "it" in this conversation parses the words at all."""
    ids, last = recall()
    if not ids:
        return None
    try:
        from conversation_cues import smart_home_followup

        verdict = smart_home_followup(text)
    except Exception:  # noqa: BLE001
        return None
    if verdict == "on":
        action = "turn_on"
    elif verdict == "off":
        action = "turn_off"
    elif verdict == "reverse" and last:
        action = "turn_off" if last == "turn_on" else "turn_on"
    else:
        return None
    return {"action": action, "entity": "device", "room": None, "query": "", "entity_ids": list(ids)}


def climate_unit() -> str:
    """The climate unit "it" is in this conversation ("make it cooler" right after it was switched or set), or ""."""
    ids, _ = recall()
    return next((i for i in ids if i.startswith("climate.")), "")
