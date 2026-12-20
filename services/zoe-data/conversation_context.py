from __future__ import annotations
import re, time
from dataclasses import dataclass, field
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
        if self.last_intent == "smart_home" and self.last_slots.get("entity") == "climate" and self.last_slots.get("query"):
            # "turn it off" right after "set the air con to 23": that unit, switched as "turn off the air con" is
            from conversation_cues import smart_home_followup, smart_home_followup_ttl_s
            if time.time() - self.updated_at <= smart_home_followup_ttl_s():
                verdict = smart_home_followup(text)
                if verdict in ("on", "off"):
                    return "smart_home", {"action": f"turn_{verdict}", "entity": "device", "room": None,
                                          "query": self.last_slots["query"]}
        if self.last_intent == "smart_home" and self.last_slots.get("action") in ("turn_on", "turn_off"):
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
