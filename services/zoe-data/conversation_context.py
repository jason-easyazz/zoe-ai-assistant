from __future__ import annotations
import re, time
from dataclasses import dataclass, field
import contextvars
from collections import OrderedDict
from typing import ClassVar, Optional

# Note: no trailing \b after % — "%" is non-word so \b never matches after it at end-of-string.
_PERCENTAGE_RE   = re.compile(r'\b(\d{1,3})\s*(?:percent\b|%)|(?:^|\s)(\d{1,3})(?:\s|$)', re.I)
_DIRECTION_RE    = re.compile(r'\b(up|louder|higher|down|quieter|lower|softer)\b', re.I)
_CANCEL_RE       = re.compile(r'\b(cancel|delete|remove|dismiss|clear)\b', re.I)
_DONE_RE         = re.compile(r'\b(done|completed?|finished?|mark.*done|tick)\b', re.I)
_SHOW_RE         = re.compile(r'\b(show|list|open|display|see|view|what)\b', re.I)
# Date/time extractor for follow-up calendar/reminder edits
_DATE_RE         = re.compile(
    r'\b(?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday'
    r'|\d{1,2}(?:st|nd|rd|th)?(?:\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*)?'
    r'|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)\b',
    re.I,
)
_TIME_RE         = re.compile(r'\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|noon|midnight)\b', re.I)
# "cancel that" as a COMMAND about the thing just made: the WHOLE utterance is an affirmative cancel of "that / it / the reminder"
# (a little politeness around it allowed). A cancel word anywhere is not that: "don't cancel that", "how do I delete an old
# reminder?" and "remind me to cancel the gym" all contain one. Only this shape may be bound to the reminder just made.
_CANCEL_THAT_RE  = re.compile(
    r"^(?:(?:oh|ok|okay|actually|please|sorry|wait|hey|zoe|um|uh)[\s,]+)*"
    r"(?:cancel|delete|remove|dismiss|clear|scrap|never\s*mind)\s+"
    r"(?:that|it|this|that\s+one|this\s+one|(?:the|that|this)\s+(?:last\s+)?reminder|the\s+last\s+one)"
    r"(?:[\s,]+(?:please|thanks|thank\s+you|actually))*[\s.!]*$",
    re.I,
)


@dataclass
class ConversationContext:
    last_intent: str | None = None
    last_slots:  dict       = field(default_factory=dict)
    last_text:   str | None = None
    updated_at:  float      = field(default_factory=time.time)
    #: the member whose reminder create this context last saw (``intent_router.detect_and_extract_intent``): a panel's context
    #: is shared by everyone at it, so a bare "four" is a correction only from the member who set the reminder
    #: (``reminder_correction.bind``). Read only with ZOE_REMINDER_CORRECTION on.
    reminder_by: str | None = field(default=None, compare=False, repr=False)
    TTL: ClassVar[float]    = 120.0  # 2-minute window

    def is_fresh(self) -> bool:
        return (time.time() - self.updated_at) < self.TTL

    def activate(self, intent_name: str, slots: dict, text: str) -> None:
        self.last_intent = intent_name
        self.last_slots  = dict(slots)
        self.last_text   = text
        self.updated_at  = time.time()

    def invalidate(self) -> None:
        self.last_intent = None

    def resolve_coreference(self, text: str) -> tuple[str | None, dict | None]:
        """
        Try to resolve an ambiguous utterance relative to the last intent.
        Returns (intent_name, slots) or (None, None).

        Covers: volume, music, calendar events, reminders, and list items.
        """
        if not self.is_fresh() or not self.last_intent:
            return None, None

        t = text.strip().lower()

        # ── Smart home ("turn it back on again" after "turn the light off") ───────────────────────────────────────────────
        # The words are the lexicon's (conversation_cues); the window is tighter than the context's own (a light someone
        # just switched is "it" for about a minute, not two).
        # Typed chat follows the owner's rule instead (#3035, ``recall_device`` below: the device REALLY controlled for this person, this
        # conversation), so this time-window note never answers there.
        if (self.last_intent == "smart_home" and self.last_slots.get("action") in ("turn_on", "turn_off")
                and not turn_bound()):
            from conversation_cues import smart_home_followup, smart_home_followup_ttl_s
            if time.time() - self.updated_at <= smart_home_followup_ttl_s():
                verdict = smart_home_followup(text)
                if verdict:
                    last = self.last_slots["action"]
                    action = ("turn_on" if verdict == "on" else "turn_off" if verdict == "off"
                              else "turn_off" if last == "turn_on" else "turn_on")
                    return "smart_home", {**self.last_slots, "action": action}

        # ── Volume ────────────────────────────────────────────────────────────
        if self.last_intent == "set_volume":
            m = _PERCENTAGE_RE.search(text)
            if m:
                return "set_volume", {"level": int(m.group(1) or m.group(2))}
            d = _DIRECTION_RE.search(text)
            if d:
                raw = d.group(1).lower()
                normalized = "up" if raw in ("up", "louder", "higher") else "down"
                return "set_volume", {"direction": normalized}

        # ── Music ─────────────────────────────────────────────────────────────
        if self.last_intent in ("music_play", "music_control", "music_volume"):
            m = _PERCENTAGE_RE.search(text)
            if m:
                return "music_volume", {"level": int(m.group(1) or m.group(2))}
            if _CANCEL_RE.search(t):
                return "music_stop", {}

        # ── Calendar follow-ups ────────────────────────────────────────────────
        # "actually make it 3pm" / "change that to Friday" after a calendar_add
        if self.last_intent in ("calendar_add", "calendar_create_event"):
            date_m = _DATE_RE.search(text)
            time_m = _TIME_RE.search(text)
            if date_m or time_m:
                new_slots = dict(self.last_slots)
                if date_m:
                    new_slots["date"] = date_m.group(0)
                if time_m:
                    new_slots["time"] = time_m.group(0)
                return "calendar_add", new_slots
            if _CANCEL_RE.search(t):
                event_id = self.last_slots.get("event_id") or self.last_slots.get("title", "")
                return "calendar_delete_event", {"title": event_id}
            if _SHOW_RE.search(t):
                return "calendar_list_events", {}

        # "cancel that" after a spoken correction ("No, four"; only ever with ZOE_REMINDER_CORRECTION on): the same reminder
        if self.last_intent == "reminder_correct" and _CANCEL_THAT_RE.match(t):
            return "reminder_cancel", {"title": "", "after": "reminder_create"}

        # ── Reminder follow-ups ────────────────────────────────────────────────
        # "actually remind me at 9am" / "cancel that reminder" after reminder_create
        if self.last_intent in ("reminder_create", "timer_set"):
            time_m = _TIME_RE.search(text)
            if time_m:
                new_slots = dict(self.last_slots)
                new_slots["time"] = time_m.group(0)
                return self.last_intent, new_slots
            if self.last_intent == "reminder_create" and _CANCEL_THAT_RE.match(t):
                # "cancel that" right after a reminder was asked for: the executor cancels the reminder THAT create made, by
                # its id (``intent_router._execute_reminder_cancel_direct``), never one found by its title. ONLY when the whole
                # utterance is that command: a negation ("don't cancel that"), a question, or a sentence that merely contains
                # a cancel word is NOT bound; it takes the branch below and goes where it always went.
                return "reminder_cancel", {"title": self.last_slots.get("title", ""), "after": "reminder_create"}
            if _CANCEL_RE.search(t):          # as it always was (after a reminder or a timer): nothing here cancels anything
                return "reminder_cancel", {"title": self.last_slots.get("title", "")}
            if _SHOW_RE.search(t):
                return "reminder_list", {}

        # ── List follow-ups ────────────────────────────────────────────────────
        # "remove that" / "mark it done" / "show the list" after list_add
        if self.last_intent in ("list_add", "list_add_item"):
            if _CANCEL_RE.search(t) or _DONE_RE.search(t):
                return "list_remove_item", {"item": self.last_slots.get("item", "last item")}
            if _SHOW_RE.search(t):
                return "list_get_items", {"list_name": self.last_slots.get("list_name", "shopping")}

        return None, None


# ── "it" in typed chat (owner decision, issue #3035) ──────────────────────────────────────────────────────────────────────────────
# "It" is the last device Zoe CONTROLLED for THAT PERSON, for as long as the SAME conversation carries on; in a new conversation
# there is no "it" (she asks which one).
#   * per person AND per conversation: one small record per person, carrying the conversation it belongs to. Another person's turn
#     never sees it; the same person's turn in another conversation drops it (that conversation has ended).
#   * written ONLY when the bridge confirmed the device was controlled (``smart_home_service.record_device_receipt``: the ids
#     ``set_device`` confirmed). A refusal, a failure, an unavailable device, a "which one?" question or a status read writes nothing.
#   * a turn about something else (the time, the weather, a list) leaves it alone; only another controlled device replaces it.
#   * no person (a guest sentinel, the shared panel viewer, an unknown voice) = no "it".
#   * entity ids and the last on/off only, never words; a forget / member delete drops it (``forget_redact.clear_turn_caches``).
# THE CONVERSATION is typed chat's ``session_id`` (``session_continuity.resolve_session_id``), bound once per turn by ``bind_turn``
# in both chat routes. A path that never binds (the voice lane, a brain tool's separate dispatch request) neither writes nor reads
# it and keeps its own rule. Nothing here raises.
#: ids that name nobody (``user_filters.GUEST_USERS``, the panel's household viewer / actor, the household owner account)
_DEVICE_NOBODY = frozenset({"", "guest", "anonymous", "voice-guest", "voice-daemon", "family-admin", "__household__", "panel"})
_DEVICE_CAP = 512                       # people held at once (one record each); the least recently used goes first
_DEVICE_IDS_CAP = 512                   # ids in one record: a memory guard only, far above any house's switch-everything turn

#: person -> (conversation, entity ids controlled, the last on/off: "turn_on" | "turn_off" | "")
_DEVICE_BY_PERSON: "OrderedDict[str, tuple[str, tuple[str, ...], str]]" = OrderedDict()
#: person -> (conversation, the on/off asked about, turns left): Zoe asked "Which device?" for a bare "turn it off" (no words kept)
_WHICH_BY_PERSON: "OrderedDict[str, tuple[str, str, int]]" = OrderedDict()
#: this turn's (person, conversation); None = this path does not use the rule
_DEVICE_TURN: "contextvars.ContextVar[Optional[tuple[str, str]]]" = contextvars.ContextVar("zoe_conversation_device_turn", default=None)


def _device_person(user_id: object) -> str:
    uid = str(user_id or "").strip()
    return "" if uid.lower() in _DEVICE_NOBODY or uid.lower().startswith("guest-") else uid


def bind_turn(user_id: object, conversation: object) -> None:
    """A typed-chat turn starts: it belongs to ``user_id`` in ``conversation``. The person's record from ANOTHER conversation is
    dropped here (a new conversation ends "it"). One dict lookup."""
    try:
        who, conv = _device_person(user_id), str(conversation or "")
        _DEVICE_TURN.set((who, conv) if who and conv else ("", ""))
        rec = _DEVICE_BY_PERSON.get(who) if who else None
        if rec is not None and rec[0] != conv:
            _DEVICE_BY_PERSON.pop(who, None)
        ask = _WHICH_BY_PERSON.get(who) if (who and _WHICH_BY_PERSON) else None
        if ask is not None:      # "Which device?" is answered on the VERY NEXT turn of the same conversation, or never
            if ask[0] != conv or ask[2] <= 0:
                _WHICH_BY_PERSON.pop(who, None)
            else:
                _WHICH_BY_PERSON[who] = (ask[0], ask[1], ask[2] - 1)
    except Exception:  # noqa: BLE001
        return


def turn_bound() -> bool:
    """Does this turn's path use the rule (typed chat)? Then the older time-window "it" notes must not answer for it."""
    return _DEVICE_TURN.get() is not None


def remember_device(user_id: object, entity_ids: object, action: object = "") -> None:
    """The bridge CONFIRMED these devices were controlled for ``user_id`` on this turn: they are "it" now - ALL of them ("turn all the
    heaters on" then "turn them off" reaches every heater). Never a partial set: past ``_DEVICE_IDS_CAP`` ids (a memory guard no real
    turn reaches) the person has no "it" at all, so "turn them off" asks which device instead of switching only some of them."""
    try:
        turn = _DEVICE_TURN.get()
        who = _device_person(user_id)
        if not turn or not turn[0] or turn[0] != who:
            return
        ids = tuple(dict.fromkeys(str(e) for e in (entity_ids or ()) if e))
        if not ids:
            return
        if len(ids) > _DEVICE_IDS_CAP:
            _DEVICE_BY_PERSON.pop(who, None)     # the full set or none: the previous "it" is not "it" any more either
            return
        last = str(action or "")
        _DEVICE_BY_PERSON.pop(who, None)
        _DEVICE_BY_PERSON[who] = (turn[1], ids, last if last in ("turn_on", "turn_off") else "")
        while len(_DEVICE_BY_PERSON) > _DEVICE_CAP:
            _DEVICE_BY_PERSON.popitem(last=False)
    except Exception:  # noqa: BLE001
        return


def recall_device() -> tuple[tuple[str, ...], str]:
    """(entity ids, last on/off) of "it" for this turn's person in this conversation; ((), "") when there is none."""
    try:
        turn = _DEVICE_TURN.get()
        if not turn or not turn[0]:
            return (), ""
        rec = _DEVICE_BY_PERSON.get(turn[0])
        if rec is None or rec[0] != turn[1]:
            return (), ""
        return rec[1], rec[2]
    except Exception:  # noqa: BLE001
        return (), ""


def device_followup_slots(text: str) -> Optional[dict]:
    """The ``smart_home`` slots for a bare pronoun command ("turn it off", "switch it back on", "turn it back") about "it", or
    None. Only a turn whose person has an "it" in this conversation parses the words at all."""
    ids, last = recall_device()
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


def device_climate_unit() -> str:
    """The climate unit "it" is in this conversation ("make it cooler" right after it was switched or set), or ""."""
    ids, _ = recall_device()
    return next((i for i in ids if i.startswith("climate.")), "")


def may_ask_which() -> bool:
    """A bare "turn it off" with no "it": may Zoe ask which device? Only on a typed-chat turn of a PERSON (a guest / the shared panel
    has no conversation to carry the answer) who has no device controlled in this conversation."""
    try:
        turn = _DEVICE_TURN.get()
        return bool(turn and turn[0]) and not recall_device()[0]
    except Exception:  # noqa: BLE001
        return False


def ask_which(user_id: object, action: object) -> bool:
    """Zoe is asking "Which device?" for this turn's person: their next turn in this conversation may answer it. Nothing is sent
    and no device is remembered; only the on/off asked about is kept, for one turn."""
    try:
        turn = _DEVICE_TURN.get()
        who = _device_person(user_id)
        act = str(action or "")
        if not turn or not turn[0] or turn[0] != who or act not in ("turn_on", "turn_off"):
            return False
        _WHICH_BY_PERSON.pop(who, None)
        _WHICH_BY_PERSON[who] = (turn[1], act, 1)
        while len(_WHICH_BY_PERSON) > _DEVICE_CAP:
            _WHICH_BY_PERSON.popitem(last=False)
        return True
    except Exception:  # noqa: BLE001
        return False


def take_which() -> str:
    """The on/off Zoe asked "Which device?" about on this person's previous turn in this conversation ("" = none). Read, not
    removed (one turn reads the words several times: the fast tiers, the detector, the gate); the next turn's ``bind_turn`` ends it."""
    try:
        if not _WHICH_BY_PERSON:
            return ""
        turn = _DEVICE_TURN.get()
        if not turn or not turn[0]:
            return ""
        ask = _WHICH_BY_PERSON.get(turn[0])
        return ask[1] if ask is not None and ask[0] == turn[1] and ask[2] == 0 else ""
    except Exception:  # noqa: BLE001
        return ""
