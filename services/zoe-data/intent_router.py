"""
Intent-first router: pattern-matches common family data requests and runs each
through an in-process direct executor, bypassing the LLM for <1 second responses.
Anything no pattern claims falls through to the brain.

Inspired by the original Zoe HassIL intent system (Tier 0/1 classification).

Pattern priority: domain-specific (calendar, reminder, contact, note) checked
BEFORE generic list patterns to avoid collisions like "what's on my calendar"
matching as list_show.
"""
import conversation_handle as _conv_handle
import memory_actor
import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from fastapi import HTTPException

import calc_speech as _calc_speech
import command_shapes
import contacts_conversation as _cc
import panel_principal
import traffic_class
from log_redaction import utterance_tag as _utt_tag
from list_service import HouseholdListUnavailable, ListRefused, note_item_left, refusal_line, set_item_checked
from time_utils import today_for_zoe_tz
from typed_env import env_str, flag
from zoe_pi_promotion import LOW_RISK_PI_INTENT_GROUPS
import kernel_door
import people_service
from forget_topic import HELD as _FORGET_HELD, TOLD as _FORGET_TOLD
from conversation_context import device_climate_unit as _device_climate_unit, device_followup_slots as _device_followup_slots
from conversation_context import may_ask_which as _may_ask_which, take_which as _take_which, ask_which as _ask_which

if TYPE_CHECKING:
    from conversation_context import ConversationContext

logger = logging.getLogger(__name__)

_DAILY_BRIEFING_RESPONSE_CACHE: dict[str, tuple[float, str]] = {}
_DAILY_BRIEFING_CACHE_TTL_SECONDS = float(os.environ.get("ZOE_DAILY_BRIEFING_CACHE_TTL_SECONDS", "120"))
_DAILY_BRIEFING_CACHE_MAX_USERS = max(1, int(os.environ.get("ZOE_DAILY_BRIEFING_CACHE_MAX_USERS", "64")))


def _self_url() -> str:
    """This zoe-data instance (P-2: a harness instance sets ZOE_SELF_URL, so its self-calls never reach the live service)."""
    return env_str("ZOE_SELF_URL", "http://localhost:8000").rstrip("/")


def _daily_briefing_cache_sweep(now: float | None = None) -> None:
    if not _DAILY_BRIEFING_RESPONSE_CACHE:
        return
    current = time.time() if now is None else now
    expired = [
        user_id
        for user_id, (stored_at, _response) in _DAILY_BRIEFING_RESPONSE_CACHE.items()
        if (current - stored_at) > _DAILY_BRIEFING_CACHE_TTL_SECONDS
    ]
    for user_id in expired:
        _DAILY_BRIEFING_RESPONSE_CACHE.pop(user_id, None)
    while len(_DAILY_BRIEFING_RESPONSE_CACHE) > _DAILY_BRIEFING_CACHE_MAX_USERS:
        oldest_user = min(_DAILY_BRIEFING_RESPONSE_CACHE, key=lambda key: _DAILY_BRIEFING_RESPONSE_CACHE[key][0])
        _DAILY_BRIEFING_RESPONSE_CACHE.pop(oldest_user, None)


def _daily_briefing_cache_get(user_id: str) -> Optional[str]:
    if _DAILY_BRIEFING_CACHE_TTL_SECONDS <= 0:
        return None
    _daily_briefing_cache_sweep()
    cached = _DAILY_BRIEFING_RESPONSE_CACHE.get(user_id)
    if not cached:
        return None
    stored_at, response = cached
    if (time.time() - stored_at) > _DAILY_BRIEFING_CACHE_TTL_SECONDS:
        _DAILY_BRIEFING_RESPONSE_CACHE.pop(user_id, None)
        return None
    return response


def _daily_briefing_cache_set(user_id: str, response: str) -> None:
    if _DAILY_BRIEFING_CACHE_TTL_SECONDS <= 0 or not response:
        return
    _daily_briefing_cache_sweep()
    _DAILY_BRIEFING_RESPONSE_CACHE[user_id] = (time.time(), response)
    _daily_briefing_cache_sweep()


def _spoken_day_ordinal(day: int) -> str:
    ordinals = {
        1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth",
        6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
        11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth", 15: "fifteenth",
        16: "sixteenth", 17: "seventeenth", 18: "eighteenth", 19: "nineteenth", 20: "twentieth",
        21: "twenty-first", 22: "twenty-second", 23: "twenty-third", 24: "twenty-fourth", 25: "twenty-fifth",
        26: "twenty-sixth", 27: "twenty-seventh", 28: "twenty-eighth", 29: "twenty-ninth", 30: "thirtieth",
        31: "thirty-first",
    }
    return ordinals.get(day, str(day))


SHOPPING_KEYWORDS = {
    "milk", "eggs", "bread", "butter", "cheese", "chicken", "beef", "pork",
    "vegetables", "fruit", "apples", "bananas", "oranges", "groceries",
    "cereal", "coffee", "tea", "sugar", "flour", "rice", "pasta",
    "toilet paper", "soap", "shampoo", "detergent", "paper towels",
    "snacks", "juice", "yogurt", "cream", "oil", "water", "soda",
}

EVENT_CATEGORY_HINTS = {
    "health": {
        "doctor", "dr", "dentist", "dental", "hospital", "clinic",
        "gp", "specialist", "physio", "physiotherapy", "chiro",
        "chiropractor", "therapy", "psychologist", "psychiatrist", "medical",
    },
    "work": {"interview", "1:1", "standup", "sprint", "retro", "office"},
    "family": {"school", "kids", "daycare", "parent-teacher", "family"},
}


def _infer_event_category(text: str) -> str:
    t = text.lower()
    for category, hints in EVENT_CATEGORY_HINTS.items():
        for h in hints:
            if re.search(rf"\b{re.escape(h)}\b", t):
                return category
    return "general"


#: a courtesy or filler tail on a list command ("..., please", "thanks", "for me", "too", "as well"); the list-add patterns read the text without it
_LIST_TRAILING_COURTESY_RE = re.compile(r"(?:,?\s+(?:please|thanks|thank you|cheers|for me|too|as well|also))+$")
# "dont forget to add screws" / "remember to put the bins on the list" is the ADD command with a reminder-ish lead-in (QA round 7: the natural-language
# pattern read "to add screws" as the ITEM, the head vetoed it, and the brain said "I can't actually add things to a shopping list").
_FORGET_TO_ADD_LEAD_RE = re.compile(r"^(?:(?:please|and|also|oh)\s+)*(?:(?:don'?t|do not)\s+forget|remember|make sure you|make sure)\s+to\s+(?=(?:add|put)\s)")
# A DECISION question ("should i get a new ute or fix the old one") is never a complaint, even when it holds "fix the": the brain answers it.
_DECISION_QUESTION_RE = re.compile(r"^(?:(?:hey|ok|okay|so|and|um|zoe)\s+)*(?:should|shall|would|could)\s+(?:i|we)\b|\b(?:should|shall)\s+(?:i|we)\b.*\bor\b")


def _normalize_chat_intent_text(raw: str) -> str:
    """Lowercase, Unicode-normalize, collapse whitespace, strip STT filler artifacts."""
    s = unicodedata.normalize("NFKC", (raw or "").strip()).lower()
    s = re.sub(r"\s+", " ", s).strip()
    # Strip a leading wake word the panel sometimes leaves in the transcript
    # ("hey zoe, what's the weather" → "what's the weather"). Without this, every
    # $-anchored fast-path regex misses and the whole turn falls through to the
    # slow brain path — the dominant cause of "voice feels slow" on common commands.
    # [\s,.!?:;-]* also eats trailing punctuation, since some STT models render
    # the wake word as its own sentence ("Zoe. What's the weather").
    s = re.sub(r"^(?:hey|hi|hello|ok|okay|yo|hiya)\s+zoe\b[\s,.!?:;-]*", "", s)
    s = re.sub(r"^zoe\b[\s,.!?:;-]*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Replace "^and" → "add" ONLY when followed by a list-add phrasing ("X to [list-type] list").
    # STT frequently mishears "add" as "and" for Australian accents (e.g. "add bread" → "and bread").
    # The lookahead prevents regressions: "and turn on the lights" is NOT affected.
    s = re.sub(
        r"^and\s+(?=\S.+?\s+to\s+(?:the\s+|my\s+)?(?:shopping|grocery|groceries|personal|work|bucket|todo|tasks)\b)",
        "add ",
        s,
    )
    # Strip other common STT preamble artifacts at the start of transcripts.
    s = re.sub(r"^(?:uh+|um+|oh|so|yeah|okay|ok|right|well)\s+", "", s)
    # Strip trailing punctuation so $-anchored patterns match STT transcripts ending with ".".
    s = re.sub(r"[.!?…]+$", "", s).strip()
    return s


# Matches short setup commands; whole message must be this request (no extra clauses).
_HA_FULL_SETUP_RE = re.compile(
    r"^\s*(?:please\s+|can you\s+|could you\s+|will you\s+|help me\s+|i want to\s+|i need(?: you)? to\s+)?"
    r"(?:(?:setup|set up|configure|install)\s+home\s+(?:assistant|automation)|"
    r"home\s+(?:assistant|automation)\s+(?:setup|installation)|"
    r"(?:setup|set up)\s+hass|"
    r"(?:set up|create|add|make|build)\s+(?:a\s+)?(?:new\s+)?automation\s+in\s+home\s+assistant|"
    r"(?:create|add|make|build)\s+(?:a\s+)?home\s+assistant\s+automation)\s*"
    r"(?:for\s+me\s*)?(?:please\s*)?[!?.…]*\s*$",
    re.IGNORECASE,
)

_ENGINEERING_TASK_RE = re.compile(
    r"^(?:offload|delegate|assign|ask)\s+(?:this\s+)?(?:to\s+)?hermes\s+(?:to\s+)?(?P<task>.+)$"
    r"|^(?:create|start|queue)\s+(?:an?\s+)?engineering\s+task\s+(?:for\s+)?(?P<task2>.+)$",
    re.I,
)

_ENGINEERING_STATUS_RE = re.compile(
    r"\b(?:engineering|hermes)\s+(?:task|workflow|pr)\s+(?:status|progress)\b"
    r"|\bwhat'?s?\s+(?:the\s+)?(?:hermes|engineering)\s+(?:status|progress)\b",
    re.I,
)


def _is_ha_full_setup_message(t: str) -> bool:
    """True when the user wants the full HA bootstrap (onboarding, token, proxy trust, bridge)."""
    s = _normalize_chat_intent_text(t)
    if not s:
        return False
    if _HA_FULL_SETUP_RE.match(s):
        return True
    # Exact phrases after normalization (backstop if regex ever misses)
    cores = (
        "setup home assistant",
        "set up home assistant",
        "configure home assistant",
        "home assistant setup",
        "setup home automation",
        "set up home automation",
        "configure home automation",
        "home automation setup",
        "install home assistant",
        "set up hass",
        "setup hass",
        # Automation creation within an existing HA instance
        "set up a new automation in home assistant",
        "create an automation in home assistant",
        "create a new automation in home assistant",
        "add an automation in home assistant",
        "make an automation in home assistant",
        "set up automation in home assistant",
        "create home assistant automation",
        "new automation in home assistant",
    )
    s2 = s.rstrip(".!?…").strip()
    if s2 in cores:
        return True
    for prefix in (
        "please ",
        "can you ",
        "could you ",
        "will you ",
        "i need you to ",
        "i need to ",
        "help me ",
        "i want to ",
    ):
        if s2.startswith(prefix):
            inner = re.sub(r"\s+", " ", s2[len(prefix) :].strip().rstrip(".!?…").strip())
            if inner in cores:
                return True
    return False


@dataclass
class Intent:
    name: str
    slots: dict = field(default_factory=dict)
    confidence: float = 0.9
    #: the conversation this intent was detected in (a chat session id, ``panel:<id>`` for a panel's voice): an id, never
    #: words. "" when the caller did not say. What "cancel that" binds the reminder just made to (``_JUST_SET_REMINDER``).
    conversation: str = field(default="", compare=False, repr=False)


_TIME_QUERY_RE = re.compile(
    r"^(what'?s?\s+the\s+time|what\s+time\s+is\s+it(\s+(right\s+now|now))?"
    r"|tell\s+me\s+the\s+time|current\s+time|time\s+now|time\s+please|what\s+time\s+is\s+it"
    r"|do\s+you\s+have\s+the\s+time|(?:can\s+you\s+)?give\s+me\s+the\s+time"
    r"|what\s+hour\s+is\s+it)\??$",
    re.IGNORECASE,
)

_DATE_QUERY_RE = re.compile(
    r"^(what'?s?\s+today'?s?\s+date|what\s+(is\s+)?the\s+date(\s+today)?"
    r"|what\s+day\s+(is\s+it(\s+today)?|of\s+the\s+week(\s+is\s+it)?)|today'?s?\s+date"
    r"|what\s+year\s+is\s+it(\s+now)?|what\s+month\s+is\s+it(\s+now)?"
    r"|day\s+of\s+the\s+week|what'?s?\s+the\s+date(\s+today)?"
    r"|(?:show\s+me|tell\s+me)\s+(?:the\s+|today'?s?\s+)?date|what'?s?\s+today)\??$",
    re.IGNORECASE,
)

_TIME_PLANNING_CLARIFICATION_RE = re.compile(
    r"^(?:what(?:'s|\s+is)\s+)?(?:the\s+)?best\s+time\s+to\s+(?:leave|go|head\s+out)\b",
    re.IGNORECASE,
)

_TIME_MATH_CLARIFICATION_RE = re.compile(
    r"^(?:what(?:'s|\s+is)\s+)?(?:the\s+)?(?:meeting|travel|arrival|departure)\s+time\s+"
    r"(?:plus|minus|\+|-)\s+(?:the\s+)?(?:meeting|travel|arrival|departure)\s+time\b",
    re.IGNORECASE,
)


_BUILD_VERB = r"(?:add|build|create|make|scaffold|generate|put|design|code)"
# Broad match: build-verb at start + the word 'widget' appearing later in the sentence.
_BUILD_WIDGET_RE = re.compile(
    rf"^(?:can you |please |could you )?{_BUILD_VERB}\b.*\bwidget\b",
    re.IGNORECASE,
)
_BUILD_PAGE_RE = re.compile(
    rf"^(?:can you |please |could you )?{_BUILD_VERB}\b.*\bpage\b",
    re.IGNORECASE,
)
# Also catch "I want a <thing> widget/page"
_WANT_WIDGET_RE = re.compile(
    r"^(?:i\s+want|i'?d\s+like|i\s+need)\s+(?:a\s+|an\s+)?(?:new\s+|custom\s+)?.*\bwidget\b",
    re.IGNORECASE,
)
_WANT_PAGE_RE = re.compile(
    r"^(?:i\s+want|i'?d\s+like|i\s+need)\s+(?:a\s+|an\s+)?"
    r"(?:new\s+|custom\s+|dedicated\s+)?.*\bpage\b",
    re.IGNORECASE,
)
_EXTEND_CAPABILITY_RE = re.compile(
    r"^(?:can you |please |could you )?"
    r"(?:teach yourself|learn|add support|extend yourself|gain the ability|install a skill|"
    r"build me the ability|add the ability|learn how)\b",
    re.IGNORECASE,
)

# Self-improvement feedback loop: review intent misses and propose new patterns.
_SELF_IMPROVE_RE = re.compile(
    r"\b(?:"
    r"what\s+(?:are\s+you\s+struggling\s+with|can't\s+you\s+understand|do\s+you\s+(?:get\s+wrong|miss|struggle\s+with))"
    r"|review\s+(?:my|your)\s+intent\s+miss(?:es)?"
    r"|what\s+(?:patterns?|intents?)\s+(?:are\s+you\s+missing|do\s+you\s+miss)"
    r"|improve\s+yourself"
    r"|self[- ]improv(?:e|ement)"
    r"|(?:analyze|analyse)\s+(?:your\s+)?(?:miss(?:es)?|mistakes?|gaps?)"
    r"|what\s+(?:questions?|requests?)\s+(?:do\s+you|have\s+you)\s+(?:mis(?:s(?:ed)?)?|failed)"
    r")\b",
    re.IGNORECASE,
)

# "cancel my reminder to call the plumber" / "delete the reminder about the bins" / "cancel the dentist reminder": a cancel of one
# of the member's own reminders NAMED by its words (``reminder_cancel`` with ``named``). Whole utterance only.
_REMINDER_CANCEL_NAMED_RE = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:cancel|delete|remove|scrap|get\s+rid\s+of|turn\s+off|switch\s+off)\s+"
    r"(?:"
    r"(?:my|the|that)\s+reminder\s+(?:to|about|for|called|that\s+says)\s+(?P<what>.+?)"
    r"|(?:my|the)\s+(?P<what2>[a-z0-9'][a-z0-9' -]{0,40}?)\s+reminder"
    r")(?:\s+(?:please|for\s+me))?\s*[.!?]*$",
    re.IGNORECASE,
)

# "forget that" / "never mind what I said" — retract the last memory written.
_FORGET_LAST_RE = re.compile(
    r"^(?:no[,\s]+)?(?:wait[,\s]+)?(?:please\s+)?"      # "no wait, scratch that": the lead-in of a retraction said at once
    r"(?:forget\s+(?:that|what\s+i\s+(?:just\s+)?said|what\s+i\s+told\s+you|the\s+last\s+thing|that\s+memory)"
    r"|don'?t\s+remember\s+that"
    r"|scra(?:p|tch)\s+(?:that|what\s+i\s+said)"
    r"|delete\s+that(?:\s+memory)?"
    r"|never\s+mind\s+(?:what\s+i\s+(?:just\s+)?said|that))"
    r"\.?\s*$",
    re.IGNORECASE,
)

#: a forget "about being lonely" / "about feeling down" is a TOPIC, never a person named "Being Lonely" (QA round 8: it became a ledger
#: entry no turn could match, the reply said nothing was saved, and the turn the capture had not filed yet was filed later)
_FORGET_STATE_LEADS = frozenset({
    "being", "feeling", "having", "getting", "going", "doing", "becoming", "living", "moving", "losing", "needing", "wanting",
    "trying", "struggling", "dealing", "worrying", "missing", "hating", "loving", "not",
})


def _is_entity_forget_shape(text: str) -> bool:
    """True when ``text`` is the NAME shape of an entity forget ("forget everything about Dana"): that intent owns it."""
    m = _FORGET_ENTITY_RE.match((text or "").strip())
    if not m:
        return False
    ent = (m.group("entity") or "").strip().rstrip(".!?")
    if not ent or ent.split()[0].lower() in _FORGET_STATE_LEADS:
        return False
    try:
        from person_extractor import _looks_like_person_name
        return _looks_like_person_name(ent) and ent.lower() not in {
            "everything", "anything", "something", "nothing", "all", "stuff", "things", "life", "today", "tomorrow"}
    except Exception:  # noqa: BLE001
        return False


def _is_forget_command(text: str) -> bool:
    """memory_quality.is_forget_command, never raising (an unavailable gate leaves the anchored regex alone)."""
    try:
        from memory_quality import is_forget_command
        return is_forget_command(text)
    except Exception:  # noqa: BLE001
        return False


# "forget what I told you about X" / "forget everything about X" -- entity-scoped
# forget (QA review F14). Deterministic, no LLM. The captured entity must pass
# strict name validation (person_extractor._looks_like_person_name) before the
# intent fires, so "forget about it/that/her" never nukes anything fuzzy.
_FORGET_ENTITY_RE = re.compile(
    r"^(?:please\s+)?"
    r"(?:forget|delete|remove|erase|scrap)\s+"
    r"(?:(?:everything|all(?:\s+of\s+it)?|anything)(?:" + _FORGET_TOLD + r"|" + _FORGET_HELD + r")?"
    r"|what(?:ever)?\s+i(?:'?ve)?\s+(?:just\s+)?(?:told\s+you|said|mentioned)"
    r"|what\s+you\s+know|your\s+memories|the\s+memories)?\s*"
    r"(?:you\s+know\s+)?about\s+"
    r"(?P<entity>[A-Za-z][A-Za-z'\-]*(?:\s+[A-Za-z][A-Za-z'\-]*){0,2})"
    r"\s*[.!?]*\s*$",
    re.IGNORECASE,
)

# The spoken UNDO of the forget cascade's contact removal ("I've also removed them from your
# contacts ... say 'keep the contact' to undo"). Anchored to the whole utterance: it only ever
# means that reply. Routed as ``memory_forget_entity`` with ``undo=True`` (the forget handler's
# own undo), so it needs no new intent name.
_KEEP_CONTACT_RE = re.compile(
    r"^(?:please\s+)?(?:keep|restore|bring\s+back|put\s+back)\s+"
    r"(?:the|that|their|his|her)\s+contact(?:\s+(?:please|after\s+all))?\s*[.!?]*\s*$",
    re.IGNORECASE,
)

# ── Portrait intents ───────────────────────────────────────────────────────────
# "how well do you know me" / "what do you understand about me" → reveal portrait
_PORTRAIT_REVEAL_RE = re.compile(
    r"(?:how\s+well\s+do\s+you\s+know\s+me"
    r"|what\s+do\s+you\s+(?:really\s+)?(?:understand|think)\s+about\s+me"
    r"|what'?s?\s+your\s+understanding\s+of\s+me"
    r"|describe\s+(?:me|who\s+i\s+am)\b(?:\s+(?:to\s+me|back\s+to\s+me))?"
    r"|how\s+would\s+you\s+describe\s+me\b"
    r"|what\s+am\s+i\s+like\b"
    r"|(?:your|the)\s+(?:picture|portrait|impression)\s+of\s+me"
    r"|how\s+well\s+(?:do\s+you\s+)?understand\s+me"
    r"|what\s+do\s+you\s+see\s+when\s+you\s+think\s+of\s+me)",
    re.IGNORECASE,
)

# Plain "what do you know about me" (any lead-in, "now", "so far") asks for the FACTS, not the portrait: it routes to the same
# provenance summary as the bare ask, so a lead-in ("sorry, got distracted. what do you know about me now?") is not a different answer.
_KNOW_ABOUT_ME_RE = re.compile(r"what\s+do\s+you\s+(?:really\s+)?know\s+about\s+me", re.IGNORECASE)

# "update your understanding" / "rebuild your portrait of me" → regenerate portrait now
_PORTRAIT_REFRESH_RE = re.compile(
    r"(?:update\s+your\s+(?:understanding|knowledge|portrait|model)\s+of\s+me"
    r"|rebuild\s+(?:your\s+)?(?:portrait|model|understanding)\s+of\s+me"
    r"|re(?:generate|build|create)\s+my\s+portrait"
    r"|you\s+(?:have\s+me\s+wrong|don'?t\s+(?:know|understand)\s+me\s+(?:well|properly|correctly)))",
    re.IGNORECASE,
)


# "Let's talk / let's chat / open voice mode" → navigate browser to voice conversation page.
# Uses search() not match() so it works on short STT utterances like "hey zoe let's talk".
_LETS_TALK_RE = re.compile(
    r"\b(let'?s\s+(?:talk|chat|have\s+a\s+(?:conversation|chat))"
    r"|let\s+us\s+(?:talk|chat)"
    r"|(?:open|start|switch\s+to)\s+(?:voice|conversation)\s+mode"
    r"|i\s+want\s+to\s+(?:talk|chat))\b",
    re.IGNORECASE,
)

# === GREETING (ZOE-42, ZOE-15) ===
# Placed after lets_talk so "let's chat" doesn't become a greeting.
# good_morning/good_evening are kept as separate intents for the daily-briefing flow.
#
# A WELLBEING QUESTION ("how are you", "how are you today", "how's it going", "hi, how are you") is NOT a greeting: it asks
# Zoe something and wants a real answer, not the canned "Good morning! What can I help you with today?" (live 2026-10-12, voice
# and Telegram). Those phrases are data - ``lexicons_data/<lang>.json`` "wellbeing", read by ``conversation_cues`` - and the
# turn falls through to the conversational path. ``tests/test_conversation_turn_quality.py`` pins that no wellbeing example
# in any lexicon is matched here.
_GREETING_RE = re.compile(
    r"^(?:hello|hi|hey|howdy|heya|hiya|greetings|yo|g'?day)(?:\s+(?:there|zoe|there\s+zoe))?\s*[!.,]?\s*$"
    r"|^sup(?:\s+zoe)?\s*\??$"
    r"|^what'?s\s+up(?:\s+zoe)?\s*\??\s*$"
    r"|^good\s+(?:afternoon|night)(?:\s+zoe)?\s*[!.,]?\s*$",
    re.IGNORECASE,
)

# Social acknowledgements ("thanks", "got it") and presence checks ("are you
# there?") — instant canned replies so they never wake the ~2-4s brain. All
# anchored ^...$ so they can't swallow a real request ("okay add milk" won't match).
_THANKS_RE = re.compile(
    r"^(?:thanks?|thank\s+you|thank\s+u|thx|ty|cheers|much\s+appreciated)"
    r"(?:\s+(?:so\s+much|a\s+lot|very\s+much|heaps))?(?:\s+zoe)?\s*[!.,]*$",
    re.IGNORECASE,
)
_ACK_RE = re.compile(
    r"^(?:got\s+it|gotcha|understood|makes\s+sense|good\s+to\s+know|noted|fair\s+enough)\s*[!.,]*$"
    r"|^(?:ok|okay|okey|k|alright|cool|nice|great|perfect|awesome|lovely|sweet|sounds\s+good|yep|yup|yeah\s+ok(?:ay)?|sure(?:\s+thing)?)\s*[!.,]*$"
    r"|^(?:no\s+(?:problem|worries)|all\s+good)\s*[!.,]*$",
    re.IGNORECASE,
)
# A bare decline ("nah", "nope") is a social close, never a mood: with nothing of Zoe's outstanding it gets a light "no worries"
# (QA 2026-11-08: "nah" was answered "You seem a bit down"). It is an ``ack`` (slot ``decline``) so every lane that already
# treats an ack identically - incl. "it answers Zoe's offer/question, so the brain reads it" - treats it the same.
_DECLINE_RE = re.compile(r"^(?:nah|nope|nay|naw|no\s+thanks?|no\s+ta|nah\s+thanks?|nope\s+thanks?)\s*[!.,]*$", re.IGNORECASE)
DECLINE_REPLIES = ("No worries.", "All good.", "Righto.", "No problem.")
# Spoken replies to a bare thanks / acknowledgement: short, casual, varied, never a self-introduction.
THANKS_REPLIES = ("You're welcome!", "Anytime.", "Happy to help.", "No worries.", "No dramas.", "Not a problem.", "Any time!",
                  "You got it.", "Pleasure.")
ACK_REPLIES = ("Got it.", "Sure thing.", "Okay.", "No problem.", "No worries.", "Righto.", "All good.")
_STATUS_CHECK_RE = re.compile(
    r"^(?:are\s+you\s+|you\s+)?(?:there|listening|awake|around|still\s+(?:there|listening|awake|with\s+me))\s*\??$"
    r"|^(?:can\s+you\s+)?hear\s+me(?:\s+(?:ok|okay|now))?\s*\??$"
    r"|^(?:are\s+you\s+)?(?:still\s+)?(?:working|online|up|ready)\s*\??$"
    r"|^zoe\s*\??$",
    re.IGNORECASE,
)

# Bare wake-word used as a question ("zoe?", "hey zoe?") = a presence check.
# This must be tested against the RAW text: _normalize_chat_intent_text strips the
# wake word, so by the time the body runs "zoe?" has become "" and _STATUS_CHECK_RE
# never sees it. The trailing '?' is required so a plain vocative "zoe" (or "zoe,
# add milk", which normalizes to a real command) is NOT swallowed as a status check.
_BARE_NAME_QUERY_RE = re.compile(r"^(?:hey\s+|ok(?:ay)?\s+)?zoe\s*\?+$", re.IGNORECASE)

# Open-domain Q&A / creative — route to agent path (not brittle per-phrase intents).
_AGENT_CHAT_RE = re.compile(
    r"^(?:tell me about|what(?:'s| is) the (?:capital|weather)|"
    r"search the web|write me (?:an? )?(?:email|haiku|poem)|"
    r"can you explain|set up (?:a )?new automation|what is happening in|"
    r"tell me (?:a|another) joke|make me laugh|(?:do you |have you )?(?:got|have) any jokes|know any (?:good )?jokes|"
    r"say exactly[: ]+.+)",
    re.IGNORECASE,
)

# === SMART HOME LIGHTS (ZOE-9) ===
# Uses search() not match() so it works mid-sentence ("can you turn off the lights").
_SMART_HOME_RE = re.compile(
    r"\bturn\s+(?:on|off)\s+(?:the\s+)?(?:\w+\s+){0,3}lights?\b"
    r"|\bswitch\s+(?:on|off)\s+(?:the\s+)?(?:\w+\s+){0,3}lights?\b"
    r"|\bdim(?:mer)?\s+(?:the\s+)?(?:\w+\s+){0,3}lights?\b"
    r"|\bbrighten\s+(?:the\s+)?(?:\w+\s+){0,3}lights?\b"
    r"|\blights?\s+(?:on|off)\b"
    r"|\ball\s+lights?\s+off\b"
    r"|\bturn\s+off\s+everything\b",
    re.IGNORECASE,
)

# A climate unit named, or a change of temperature: the ONE cheap check every turn pays before the Skybridge climate parser is
# asked (a turn that says none of these words never reaches it, and imports nothing for it).
_CLIMATE_HINT_RE = re.compile(
    r"\b(?:air[\s-]?con\w*|heating|cooling|heat\s+pump|warmer|cooler|hotter|colder|degrees?)\b|(?<![a-z0-9])a[./]?c(?![a-z0-9])"
    # the indoor temperature ("what's the temperature in the house", "how warm is it inside")
    r"|\b(?:temperature|temp|warm|hot|cold|cool)\b.*\b(?:inside|indoors|in\s+here|in\s+the\s+(?:house|home|flat|apartment)|at\s+home)\b",
    re.IGNORECASE,
)
#: the climate actions the Skybridge parser reads from the words (a setting, or a question about the unit or the indoor temperature)
_CLIMATE_INTENT_ACTIONS = frozenset({"set_temperature", "set_hvac_mode", "set_fan_mode", "set_preset_mode", "set_swing_mode",
                                     "climate_status", "indoor_temperature"})
#: a bare pronoun on/off ("turn it off", "switch them back on"): with no "it" in this conversation Zoe asks which device
_BARE_IT_ONOFF_RE = re.compile(
    r"^(?:(?:please|zoe|hey|ok|okay|can you|could you|would you|will you)[,\s]+)*(?:turn|switch)\s+(?:it|them|that)\s+(?:back\s+)?(on|off)"
    r"(?:\s+(?:please|now|for me))*\s*[.!]?$", re.IGNORECASE)
#: the pronouns the switch parser reads as a device "query" ("switch it off" -> query "it"): never a device name
_PRONOUN_QUERIES = frozenset({"it", "them", "that", "this", "those", "these"})
#: what Zoe asks for a bare "turn it off" when nothing was controlled in this conversation
WHICH_DEVICE = "Which device?"
#: what Zoe says when the answer to "Which device?" declines or excludes ("never mind", "not the lights"): nothing was changed.
#: The same sentence as ``memories_voice.LEAVE_IT_REPLY``.
WHICH_DECLINED = "Okay, I'll leave it as it is."
#: an answer to "Which device?" that names no device to act on: a negation, an exclusion or a decline
_WHICH_DECLINE_RE = re.compile(
    r"\b(?:not|no|nope|nah|never|nevermind|nothing|none|neither|nor|except|excluding|without|but|besides|other\s+than|instead\s+of"
    r"|leave|cancel|forget|skip|stop|dont|doesnt|didnt|wont|cant|isnt|arent|shouldnt)\b|n['\u2019]t\b", re.IGNORECASE)

_SMART_HOME_QUESTION_RE = re.compile(
    r"^(?:please\s+)?(?:are|is|were|was|which|what|why|when|who|how|should|shall|could\s+i|can\s+i|do|does|did"
    r"|have\s+i|i\s+(?:left|think|forgot|wonder|noticed))\b",
    re.IGNORECASE
)

# === TTS / SYSTEM VOLUME — Zoe's own voice (ZOE-13) ===
# Only matches phrases clearly about Zoe's speaking volume, not the music player.
# Placed before _AUTOGEN_UNKNOWN_GAP so these don't fall through to music_control.
_ZOE_VOICE_VOLUME_RE = re.compile(
    r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?speak\s+(?:up|louder|more\s+loudly|quieter|softer|down|more\s+softly)\b"
    r"|^(?:please\s+)?be\s+(?:quieter|louder|softer)\b"
    r"|^(?:please\s+)?(?:lower|raise|increase|decrease)\s+your\s+(?:voice|volume)\b"
    r"|(?:turn|bring|put)\s+your\s+volume\s+(?:up|down)\b"
    r"|your\s+voice\s+is\s+too\s+(?:loud|quiet|high|low)\b"
    # Generic bare "volume up/down" — no music context → system TTS volume
    r"|^(?:please\s+|can\s+you\s+|could\s+you\s+)?volume\s+(?:up|down|louder|quieter)\b"
    r"|^(?:turn\s+(?:the\s+)?volume\s+(?:up|down))\b"
    r"|^(?:volume\s+(?:up|down))\b"
    # Follow-up percentage commands — "make it 80%", "set it to 75%", "you make it 80"
    # ^you? handles STT artifact where recogniser prepends "you"
    # (never a temperature: "make it 21 degrees" is the air con's, not Zoe's voice at 21%)
    r"|^(?:you\s+)?(?:make|set|put)\s+it\s+(?:to\s+|at\s+)?(\d{1,3})(?!\d|\.\d|\s*(?:degrees?\b|°|celsius\b))\s*%?"
    r"|^(?:set|put)\s+(?:the\s+)?volume\s+(?:to\s+|at\s+)?(\d{1,3})\s*%?"
    r"|^(\d{1,3})\s*(?:percent\b|%)"
    # "turn it up/down to X%" — catches "turn it up to 80%" before music_control does
    r"|(?:turn|bring)\s+it\s+(?:up|down)\s+to\s+(\d{1,3})\s*%?",
    re.IGNORECASE,
)


# === TOUCH PANEL / KIOSK PROVISIONING ===
_PANEL_SETUP_RE = re.compile(
    r"\b(?:set\s?up|connect|pair|add|register|provision|onboard)\b.{0,30}\b(?:touch\s+panel|kiosk|screen|panel|display)\b"
    r"|\b(?:touch\s+panel|kiosk|screen|panel|display)\b.{0,30}\b(?:set\s?up|connect|pair|add|register)\b",
    re.IGNORECASE,
)
_PANEL_STATUS_RE = re.compile(
    r"\b(?:status|check|ping|is it\s+(?:on|online|working)|health)\b.{0,30}\b(?:panel|kiosk|touch\s+screen|display)\b"
    r"|\b(?:panel|kiosk|touch\s+screen|display)\b.{0,30}\b(?:status|check|online|working|ok)\b",
    re.IGNORECASE,
)
_PANEL_LIST_RE = re.compile(
    r"\b(?:list|show|what)\b.{0,20}\b(?:panels?|kiosks?|touch\s+screens?|screens?)\b"
    r"|\bhow many\b.{0,15}\b(?:panels?|kiosks?|screens?)\b",
    re.IGNORECASE,
)
# "connect panel A3F7K2" / "enter code A3F7K2 for the screen"
_PANEL_ENTER_CODE_RE = re.compile(
    r"\b(?:connect|pair|confirm|enter|use|activate)\b.{0,30}\b(?:code|panel)\b.{0,20}\b([A-Z0-9]{6})\b"
    r"|\b([A-Z0-9]{6})\b.{0,30}\b(?:panel|kiosk|screen|display)\b",
    re.IGNORECASE,
)

# === TIMER MINUTES ===
# STT spells short numbers out ("set a timer for five minutes"), so the timer
# patterns accept these words alongside \d+. Values mirror the quantity words
# in _parse_relative_reminder_duration plus the common spoken timer durations.
_TIMER_MINUTE_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "twenty": 20, "twenty five": 25, "twenty-five": 25,
    "thirty": 30, "forty five": 45, "forty-five": 45, "sixty": 60,
}
# Longest-first so "twenty five" wins over "twenty" in the alternation.
_TIMER_MINUTES_PAT = r"(?:\d+|" + "|".join(
    sorted(_TIMER_MINUTE_WORDS, key=len, reverse=True)
) + r")"


def _timer_minutes_value(raw: str) -> Optional[int]:
    """Parse a _TIMER_MINUTES_PAT capture ('5' or 'five') to minutes, else None."""
    s = (raw or "").strip().lower()
    if s.isdigit():
        return int(s)
    return _TIMER_MINUTE_WORDS.get(s)


# "who is <X>" claims a CONTACTS lookup only when <X> is shaped like a name or a
# short person reference ("Marisol", "Sarah Jones", "my dentist"). A clause is
# a question for the brain + recall packet: Samantha bar S1 "who is flying in on
# Thursday, and where from?" became `No contacts found for "flying in on
# thursday, and where from".` (2026-09-28).
_WHO_IS_CLAUSE_WORDS = frozenset({
    "today", "tonight", "tomorrow", "yesterday", "weekend", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday", "and", "or",
    "going", "coming", "flying", "arriving", "visiting", "staying", "driving",
    "on", "in", "at", "from", "to", "with", "for", "about", "when", "where",
    "why", "how", "what", "that", "this", "it", "there", "here", "the",
})


# Trailing punctuation a user (or STT) puts after the object: "?", "!", ".",
# ",", "..." and the single-character ellipsis "…". Stripped from BOTH the
# normalised and the raw object so the raw casing still lines up word for word.
_WHO_IS_TRAILING_PUNCT_RE = re.compile(r"[\s?.!,\u2026]+$")
_WHO_IS_RAW_RE = re.compile(r"\bwho\s+is\s+(.+)$", re.IGNORECASE)


_CONTACTS_BOOK = r"(?:contacts?(?: list)?|address ?book|phone ?book)"
_CONTACTS_COUNT_RE = re.compile(r"^how\s+many\b")
_CONTACTS_LIST_ALL_RES = tuple(re.compile(p) for p in (
    rf"^(?:who|what)(?:'s|s|\s+is|\s+are)\s+(?:all\s+)?(?:in|on)\s+(?:my|the)\s+{_CONTACTS_BOOK}$",
    rf"^who\s+(?:do\s+i|have\s+i)\s+(?:have|got)(?:\s+got)?\s+(?:saved|stored|in\s+my\s+{_CONTACTS_BOOK})$",
    rf"^(?:list|read(?:\s+out)?|tell\s+me|give\s+me|show(?:\s+me)?)\s+(?:all\s+)?(?:of\s+)?(?:my|the)\s+(?:saved\s+)?{_CONTACTS_BOOK}$",
    r"^(?:list|show(?:\s+me)?|tell\s+me)\s+(?:everyone|everybody|all\s+(?:the\s+)?people)\s+(?:i\s+have\s+)?(?:saved|in\s+my\s+contacts)$",
    r"^how\s+many\s+(?:contacts|people)\s+do\s+i\s+have(?:\s+saved)?(?:\s+in\s+my\s+contacts)?$",
))

# Asking to OPEN the contacts screen ("open my contacts", "show me my contacts", "go to the contacts page"): a SUBSET of the
# empty-query people_search shapes above. "list my contacts", "who is in my contacts", "how many contacts" and every "who is X"
# lookup are not navigation and stay spoken only. Used by the voice lane (``routers/voice_tts.py``) to switch the panel screen.
_CONTACTS_NAV_RE = re.compile(
    rf"^(?:(?:can|could|would) you\s+|please\s+)?(?:open(?:\s+up)?|show(?:\s+me)?|go\s+to|bring\s+up|pull\s+up|take\s+me\s+to)\s+"
    rf"(?:all\s+(?:of\s+)?)?(?:the\s+|my\s+)?{_CONTACTS_BOOK}(?:\s+(?:page|screen))?(?:\s+please)?\??$"
)


def is_contacts_navigation(text: str) -> bool:
    """True when the utterance asks to OPEN the contacts screen (``detect_intent``'s normalisation, then ``_CONTACTS_NAV_RE``)."""
    try:
        return bool(_CONTACTS_NAV_RE.match(_normalize_chat_intent_text(text)))
    except Exception:  # noqa: BLE001
        return False


def _who_is_obj_words(obj: str) -> list[str]:
    return _WHO_IS_TRAILING_PUNCT_RE.sub("", obj.strip()).split()


def _ing_is_verb(word: str, raw: str) -> bool:
    """The word right after "who is" is a VERB when it ends in "-ing" and the
    user wrote it LOWER-CASE — whatever follows it (an object: "bringing
    groceries", a particle: "coming to dinner", nothing: "who is coming").
    A capitalised "-ing" word is a name ("King", "Browning", "Sterling
    Archer"). Without the raw casing (STT / lower-cased input) a lone "-ing"
    word stays ambiguous and fails toward the brain, never toward a canned
    contacts miss."""
    return word.endswith("ing") and not raw[:1].isupper()


def _is_name_shaped(obj: str, raw_obj: str | None = None) -> bool:
    """True when the object of "who is …" can be a contact name / person ref:
    at most 4 words, no comma, a first word that is not a lower-case "-ing"
    verb (see `_ing_is_verb`), and no clause word (weekday/time, preposition,
    conjunction, wh-word). "my X" is always a person reference ("my dentist",
    "my sister's husband"). `raw_obj` is the same object with the user's
    casing, when available."""
    words = _who_is_obj_words(obj)
    if not words or "," in " ".join(words):
        return False
    if len(words) > 4:
        return False
    if words[0] == "my":
        return len(words) <= 3 and not (_WHO_IS_CLAUSE_WORDS & set(words[1:]))
    raw_words = _who_is_obj_words(raw_obj) if raw_obj else None
    if not raw_words or [x.lower() for x in raw_words] != words:
        raw_words = words  # casing unknown → treat as lower-case (fails toward the brain)
    if _ing_is_verb(words[0], raw_words[0]):
        return False
    return not (_WHO_IS_CLAUSE_WORDS & set(words))


# "save my brother Percival as a contact" / "add my brother Percival": the relation
# phrase LEADS and the verb has no "contact" noun after it. The clause group is what
# the main contacts-create block parses ("my brother percival" -> Percival, brother).
_CONTACT_REL_FIRST_RE = re.compile(
    rf"^(?:please\s+)?(?:add|create|save)\s+((?:my|our)\s+{_cc._REL_PHRASE}\s+[^,.;:!?]+?)"
    r"(?:\s+(?P<cue>as\s+(?:a\s+|my\s+)?(?:new\s+)?(?:contact|person|entry)"
    r"|(?:to|in|into)\s+(?:my\s+)?(?:contacts?|address\s*book|phone\s*book)))?\s*$",
    re.IGNORECASE,
)
_NAME_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'\-]*$")

# Words that are never part of a person's name in "<relation> <Name>": days, time
# words ("add my brother Percival Friday" is a plan, not a person called "Percival
# Friday"). Applied with AND without a contact cue.
_NOT_NAME_TIME = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "today", "tomorrow", "tonight", "yesterday", "morning", "afternoon", "evening",
    "night", "weekend", "week", "month", "year", "noon", "midnight", "later", "soon",
    "now", "next", "this", "last", "again", "too", "also", "please",
})
# Months double as given names (April, May, June), so a month is only refused as the
# TAIL of a multi-word name ("Percival March"), never as the lone name.
_MONTH_WORDS = frozenset({
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
})
# Cue-less only ("add my dad Beer"): common shopping/household nouns and shops. The
# list is a guard, not a lexicon - a real given name that is also a shop or food
# word still saves with an explicit cue ("save my mate Bunnings as a contact").
_NOT_NAME_ITEM = frozenset((
    "beer wine milk bread butter cheese eggs egg bacon ham chicken beef pork fish steak "
    "rice pasta noodles pizza burger burgers chips fries salad soup sauce salt pepper sugar "
    "flour oil honey jam coffee tea juice water soda cola cake cakes biscuits cookies cookie "
    "chocolate lollies candy sweets snacks fruit apples apple banana bananas oranges orange "
    "grapes lemon lemons onion onions potato potatoes tomato tomatoes carrots carrot lettuce "
    "cereal yoghurt yogurt cream ice icecream nuts tissues tissue toilet paper towels "
    "soap shampoo toothpaste detergent bleach batteries bulbs socks shoes shirt shirts jeans "
    "jacket jumper hat gloves present gift gifts card cards flowers cash money shopping groceries "
    "bunnings woolworths coles kmart aldi ikea target costco officeworks bigw chemist pharmacy "
    "mcdonalds kfc dominos spotlight iga").split())


def _contact_relation_first_match(t: str, raw_text: str):
    """Match object for a relation-first contact-create command, else None.

    With an explicit contact cue ("... as a contact", "... to my contacts") any
    plausible name is taken. WITHOUT one ("add my brother Percival", "add my brother
    percival") the turn is ambiguous with a list item, so the name must be at most two
    words, none of them a day/time word or a shopping/household noun, no list may be
    named, and when the user typed capitals the name itself must be capitalised
    ("Add my dad pizza" stays a list turn). All-lowercase input (STT, lazy typing)
    cannot show a capital and is accepted on the stoplist alone."""
    m = _CONTACT_REL_FIRST_RE.match(t)
    if not m:
        return None
    clause = m.group(1)
    name, rel = _cc.split_relation_from_name(clause)
    words = name.split()
    if not rel or not name or len(words) > 3 or _EXPLICIT_LIST_TARGET_RE.search(t):
        return None
    if not all(_NAME_WORD_RE.match(w) and w.lower() not in _cc._BAD_NAME_WORDS for w in words):
        return None
    low = [w.lower() for w in words]
    if any(w in _NOT_NAME_TIME for w in low) or any(w in _MONTH_WORDS for w in low[1:]):
        return None
    if not m.group("cue"):
        if len(words) > 2 or any(w in _NOT_NAME_ITEM for w in low):
            return None
        rawt = (raw_text or "").strip()
        if re.search(r"[A-Z]", rawt[1:]) and not re.search(
                rf"(?:my|our)\s+{_cc._REL_PHRASE}\s+((?:[A-Z][A-Za-z'\-]*\s*)+)\W*$",
                rawt):
            return None
    return m


def _is_pure_farewell(text: str) -> bool:
    """Is the whole utterance a goodbye? (``clean_goodbye.is_farewell`` - the same read the reply guard uses, so a turn
    the guard would clean is never answered by a keyword intent that bypasses it.) False on any failure."""
    try:
        import clean_goodbye

        return clean_goodbye.is_farewell(text or "")
    except Exception:  # noqa: BLE001 - a missing guard module must not break intent detection
        return False


def detect_intent(
    text: str,
    log_miss: bool = True,
    context: "Optional[ConversationContext]" = None,
    user_id: str = "unknown",
    _filler_retry: bool = True,
) -> Optional[Intent]:
    try:
        import local_text_logs as _ltl_epoch
        # the TURN's epoch (read before STT on a voice turn, at entry for typed text), else now: an erase finishing after it drops the miss
        _miss_epoch: Optional[int] = _ltl_epoch.writer_epoch()
    except Exception:  # noqa: BLE001 - unreadable guard: append stays in-progress-guarded only
        _miss_epoch = None
    t = _normalize_chat_intent_text(text)

    # Bare name-as-question ("zoe?") — normalization strips the wake word to '', so
    # catch the presence check from the raw text before the body runs.
    if _BARE_NAME_QUERY_RE.match((text or "").strip()):
        return Intent("status_check", {})

    # Full Home Assistant / automation setup: no agent runs that flow any more (OpenClaw is retired), so the brain answers it
    # plainly; returning here keeps "set up an automation" from being read as a list or reminder command below.
    if _is_ha_full_setup_message(t):
        return None

    # Touch panel provisioning / status — chat.py renders AG-UI cards
    if _PANEL_ENTER_CODE_RE.search(t):
        m = _PANEL_ENTER_CODE_RE.search(t)
        code = (m.group(1) or m.group(2) or "").upper()
        return Intent("panel_confirm_code", {"code": code})
    if _PANEL_SETUP_RE.search(t):
        return Intent("panel_setup", {})
    if _PANEL_STATUS_RE.search(t):
        return Intent("panel_status", {})
    if _PANEL_LIST_RE.search(t):
        return Intent("panel_list", {})

    # "forget that" — retract the most recent memory write for the caller.
    # Matched very early so it never collides with other verbs. memory_quality.is_forget_command adds the
    # shapes the anchored regex missed live (QA 2026-11-05): a leading "no," / "oh" / "wait", two acts in a row
    # ("no, don't remember that! forget that"), and "forget that I said ..." - short utterances only.
    # "forget what I told you about my mum's heart" - a TOPIC, not a name and not the previous turn (forget_topic).
    # Before the last-turn shapes so "forget that, don't keep what I said about X" never binds to the wrong turn.
    try:
        import forget_topic as _ft
        _topic = _ft.parse(text or "")
    except Exception:  # noqa: BLE001
        _topic = None
    if _topic and not _is_entity_forget_shape(text or ""):
        # "forget the note about X" NAMES a note: the member's own matching notes are deleted too (forget_topic.names_note)
        return Intent("memory_forget_entity", _ft.slots(text or "", _topic))

    if _FORGET_LAST_RE.match(t) or _is_forget_command(t):
        return Intent("memory_forget_last", {})

    # "keep the contact" -- undo the contact removal the last forget cascade announced.
    if _KEEP_CONTACT_RE.match(t):
        return Intent("memory_forget_entity", {"name": "", "undo": True})

    # "forget everything about X" -- entity-scoped forget (QA review F14).
    # Only fires when the captured entity is name-shaped: "forget about it",
    # "forget about my day" etc. fall through to normal routing.
    m = _FORGET_ENTITY_RE.match(t)
    if m:
        # Prefer the raw text's capture so the name keeps the user's casing
        # ("Mary Jane", not "mary jane"); t is lowercased by normalization.
        _m_raw = _FORGET_ENTITY_RE.match((text or "").strip())
        _entity = ((_m_raw or m).group("entity") or "").strip().rstrip(".!?")
        # Quantifiers / deictics / time words the name validator lets through:
        # "forget about everything|today|it all" must never become a sweep.
        _FORGET_ENTITY_STOP = {
            "everything", "anything", "something", "nothing", "all", "stuff",
            "things", "life", "today", "tomorrow", "yesterday", "now",
            "earlier", "before", "again", "ourselves", "yourself", "myself",
        }
        try:
            from person_extractor import _looks_like_person_name
            _namey = (_entity.lower() not in _FORGET_ENTITY_STOP and bool(_entity.split())
                      and _entity.split()[0].lower() not in _FORGET_STATE_LEADS
                      and _looks_like_person_name(_entity))
        except Exception:
            _namey = False  # validator unavailable -> fail closed, never nuke
        if _namey:
            return Intent("memory_forget_entity", {"name": _entity})

    # Portrait intents — how well Zoe knows the user, and rebuilding understanding.
    # Refresh first: "update/rebuild your portrait of me" also contains "your portrait of me".
    if _PORTRAIT_REFRESH_RE.search(t):
        return Intent("portrait_refresh", {})
    if _PORTRAIT_REVEAL_RE.search(t):
        return Intent("portrait_reveal", {})
    if _KNOW_ABOUT_ME_RE.search(t):
        return Intent("portrait_reveal", {"facts": True})

    # "Build a widget / page", "improve yourself": the builder agent these used to expand for is retired, so no
    # intent - the brain answers. Checked BEFORE list/reminder/etc so "add X widget" doesn't become list_add.
    # extend_capability keeps its intent (empty slots: no nlu_extractor pass).
    if _BUILD_WIDGET_RE.match(t) or _WANT_WIDGET_RE.match(t) or _BUILD_PAGE_RE.match(t) or _WANT_PAGE_RE.match(t):
        return None
    if _EXTEND_CAPABILITY_RE.match(t):
        return Intent("extend_capability", {})
    if _SELF_IMPROVE_RE.search(t):
        return None

    # "Let's talk" → a short spoken yes (the panel's live conversation mode is the Ask card's).
    # Placed before greetings so "let's chat" doesn't become a greeting.
    if _LETS_TALK_RE.search(t):
        return Intent("lets_talk", {})

    # === GREETINGS — morning/evening check-ins ===
    if re.match(r"^(?:good\s+)?morning(?:\s+zoe)?\.?$", t) or t in {
        "morning", "morning zoe", "hey morning",
    }:
        return Intent("good_morning", {})
    # A goodbye ("good night Zoe") is NOT an evening-briefing trigger: that composed a three-sentence check-in outside
    # the brain, past the clean-goodbye guard (live person bench, 2026-10-10: P8.a 9/10, "Good evening! Hope your day was
    # wonderful. Sweet dreams, and see you tomorrow!"). It falls through to the brain lane, where
    # clean_goodbye (ZOE_CLEAN_GOODBYE) holds it to a short sign-off.
    _farewell = _is_pure_farewell(text)
    if not _farewell and (re.match(r"^good\s+evening(?:\s+zoe)?\.?$", t) or t in {"evening", "evening zoe"}):
        return Intent("good_evening", {})

    # === GENERAL GREETING (ZOE-42, ZOE-15) — hello/hi/hey/good afternoon/etc. ===
    # good_morning/good_evening already handled above (they trigger the daily briefing).
    # (and never for a goodbye: "good night" matched here too, and its canned "Good evening! Still up - what do you
    # need?" is a greeting and a question - the opposite of a clean goodbye)
    if not _farewell and _GREETING_RE.match(t):
        tod = None
        if "afternoon" in t:
            tod = "afternoon"
        elif "night" in t:
            tod = "night"
        return Intent("greeting", {"time_of_day": tod})

    if re.match(r"^ping\.?$", t):
        return Intent("greeting", {})

    # Social acknowledgements & presence checks — instant, no brain.
    if _THANKS_RE.match(t):
        return Intent("acknowledgement", {"kind": "thanks"})
    if _ACK_RE.match(t):
        return Intent("acknowledgement", {"kind": "ack"})
    if _DECLINE_RE.match(t):
        return Intent("acknowledgement", {"kind": "ack", "decline": True})
    if _STATUS_CHECK_RE.match(t):
        return Intent("status_check", {})

    if re.match(r"^what lists do i have\??$", t):
        return Intent("list_show", {})

    if re.match(
        r"^(?:open|show|go to|bring up|take me to) (?:the |my )?contacts(?: page)?\??$",
        t,
    ):
        return Intent("people_search", {"query": ""})

    # "who is in/on my contacts", "list my contacts", "who do I have saved" are
    # LIST-ALL requests, never a name lookup (live 2026-10-04: `No contacts found
    # for "in my contacts"`). Same empty-query people_search the "show my
    # contacts" navigation phrase uses, so voice and chat share one handler.
    if any(rx.match(t) for rx in _CONTACTS_LIST_ALL_RES):
        if _CONTACTS_COUNT_RE.match(t):  # a count question gets the count, not the dump
            return Intent("people_search", {"query": "", "mode": "count"})
        return Intent("people_search", {"query": ""})

    if re.match(r"^remember that\b.+", t, re.IGNORECASE):
        return Intent("memory_remember", {"raw": text})

    # === CLOCK / CALENDAR QUERIES — checked before domain patterns (no slots needed) ===

    if _TIME_PLANNING_CLARIFICATION_RE.match(t):
        return Intent("time_planning_clarification", {"kind": "best_time_to_leave"})

    if _TIME_MATH_CLARIFICATION_RE.match(t):
        return Intent("time_planning_clarification", {"kind": "time_math"})

    # Modelled on HA's HassGetCurrentTime and HassGetCurrentDate — two separate intents
    if _TIME_QUERY_RE.match(t):
        return Intent("time_query", {})

    if _DATE_QUERY_RE.match(t):
        return Intent("date_query", {})

    # --- CALCULATE (ZOE-10) — arithmetic fast-path, no LLM needed ---
    # Digits or number words, pi / e, symbols or spoken operators ("what is 25% of 80", "two plus two", "7 x 8"): one safe parser,
    # calc_speech. A follow-up ("that one divided by 3.5") needs the conversation's last result, which only fast_tiers has.
    _calc = _calc_speech.parse(t)
    if _calc is not None:
        return Intent("calculate", {"expression": _calc.canonical, "spoken": _calc.reply})

    # === DOMAIN-SPECIFIC PATTERNS FIRST (to avoid list collisions) ===

    # --- CALENDAR CREATE (keyword classifier → LLM fills slots via detect_and_extract_intent) ---
    # Hard nouns: always calendar. Soft nouns: calendar unless note/journal/list/reminder present.
    _CAL_CREATE_VERB = re.compile(r"\b(?:add|put|create|schedule|set\s*up|make|book)\b")
    _CAL_HARD_NOUNS = {"calendar", "appointment"}
    _CAL_SOFT_NOUNS = {"event", "meeting"}
    _CAL_BLOCKERS = {"note", "notes", "journal", "diary", "list", "reminder", "shopping"}
    if _CAL_CREATE_VERB.search(t):
        _has_hard = any(kw in t for kw in _CAL_HARD_NOUNS)
        _has_soft = any(kw in t for kw in _CAL_SOFT_NOUNS)
        _blocked = any(kw in t for kw in _CAL_BLOCKERS)
        if _has_hard or (_has_soft and not _blocked):
            return Intent("calendar_create", {"raw": text})

    # --- CALENDAR SHOW ---
    for pattern in [
        r"^what(?:'s| is) on my (?:calendar|schedule)(.*)$",
        r"^whats on my (?:calendar|schedule)(.*)$",
        r"^(?:show|check) (?:me )?my (?:calendar|schedule|events)(.*)$",
        r"^(?:show|open|bring up|go to|take me to) (?:the |my )?(?:calendar|schedule)(?: (?:page|screen|view))?(.*)$",
        r"^my (?:calendar|schedule|events)$",
        r"^(?:upcoming|today'?s) (?:events|calendar|schedule)$",
        r"^show me (?:my )?week(?: at a glance)?$",
        r"^whats on today$",
        r"^what'?s on today$",
        r"^whats happening (?:today|this afternoon|this evening|tomorrow)(.*)$",
        r"^what'?s happening (?:today|this afternoon|this evening|tomorrow)(.*)$",
        r"^whats my first event(?: tomorrow| today)?$",
        r"^what'?s my first event(?: tomorrow| today)?$",
        r"^do i have free time(?: today| tomorrow| tomorrow evening| this evening)?$",
        r"^what (?:events )?do i have(?: today| this week| tomorrow)?$",
    ]:
        m = re.match(pattern, t)
        if m:
            qualifier = (m.group(1) if m.lastindex else "").strip()
            # "for tomorrow" / "for friday" / "this weekend": the trailing words carry the date (they used to fall to "the next 7 days")
            qualifier = command_shapes.calendar_qualifier(qualifier) or qualifier
            return Intent("calendar_show", {"qualifier": qualifier})
    # The class those patterns are samples of (command_shapes.calendar_read_ask): "do I have anything on my calendar", "am I free
    # this weekend", "what am I doing friday", "can you see my calendar". A complaint or a TV question is not one.
    _cal_ask = command_shapes.calendar_read_ask(text)
    if _cal_ask is not None:
        return Intent("calendar_show", {"qualifier": _cal_ask})

    # --- REMINDER CANCEL BY NAME ("cancel my reminder to call the plumber", "delete the bins reminder") ---
    # Any of the member's OWN reminders, found by the words of its title (_execute_reminder_cancel_named); "cancel that" right
    # after a create is the other cancel (detect_and_extract_intent, by id). An allow-listed shape: a destructive command acts
    # only on words that can mean nothing else.
    m = _REMINDER_CANCEL_NAMED_RE.match(t)
    if m:
        what = (m.group("what") or m.group("what2") or "").strip()
        if what:
            return Intent("reminder_cancel", {"query": what, "named": True})

    # --- REMINDERS CREATE (keyword classifier → LLM fills slots via detect_and_extract_intent) ---
    # Pattern 1: "remind me to/at/in/on/about X", "set a reminder to/for/at/in/on X",
    #            "reminder to/for/at X", "remember to X"
    if re.match(
        r"^(?:remind me (?:to|at|in|on|about)|set a reminder (?:to|for|at|in|on)|reminder (?:to|for|at)|remember to) .+",
        t,
    ):
        return Intent("reminder_create", {"raw": text})
    # Pattern 2: "add/create/make a reminder for X"
    if re.match(r"^(?:add|create|make|schedule)\s+(?:a |an )?reminder\b.*", t):
        return Intent("reminder_create", {"raw": text})

    # --- REMINDERS LIST ---
    for pattern in [
        r"^(?:show|list|check|what are) (?:my )?reminders$",
        r"^my reminders$",
        r"^(?:open|show|bring up|go to|take me to) (?:the |my )?reminders(?: (?:page|screen|view))?$",
        r"^show todays reminders$",
        r"^show today'?s reminders$",
    ]:
        if re.match(pattern, t):
            return Intent("reminder_list", {})

    # --- CONTACTS INTRODUCE ---
    _PEOPLE_INTRODUCE_RE = re.compile(
        r'\b(?:zoe[,\s]+)?(?:meet|this is|introduce you to|say hi to|meet my|i\'d like you to meet)\s+'
        r'([A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?)',
        re.IGNORECASE,
    )
    m_intro = _PEOPLE_INTRODUCE_RE.search(t)
    if m_intro:
        return Intent("people_introduce", {"name": m_intro.group(1).strip()})

    # Note: third-party person-to-person relationships (e.g. "Sarah is Tom's
    # sister") are captured from natural language by person_extractor on every
    # turn (→ _write_relationship); there is no dedicated relate intent.

    # --- CONTACTS CREATE ---
    m = re.match(
        r"^(?:add|create|save) (?:a )?(?:contact|person|entry) (?:for |named )?(.+)$", t
    )
    if not m:
        # Relation-first phrasing: "save my brother Percival as a contact",
        # "add my brother Percival" (never a shopping-list item).
        m = _contact_relation_first_match(t, text)
    if m:
        raw = m.group(1).strip()

        # Extract just the name: stop at the first comma or pronoun ("she's / he's / who is")
        name_part = re.split(
            r",|\s+(?:she\'?s?|he\'?s?|they\'?re?|who\s+is|as\s+(?:a|my)?)\b",
            raw, maxsplit=1, flags=re.I
        )[0].strip()
        # "my brother kyle" is a RELATION + a name, not a name: strip the relation
        # phrase and carry it to the relationship field ("kyle as my brother" /
        # "kyle, he's my brother" resolve from the tail of the raw clause).
        clean_name, phrase_rel = _cc.split_relation_from_name(name_part)
        if not phrase_rel:
            phrase_rel = _cc.relation_from_tail(raw)
        if phrase_rel and clean_name:
            name = clean_name
        else:
            # Capitalise each word (input text is normalised to lower)
            name = " ".join(w.capitalize() for w in name_part.split()) if name_part else raw

        rel = "friend"
        context = "personal"
        circle = "circle"

        tl = t.lower()
        # Context: work signals
        for tag in ["colleague", "coworker", "co-worker", "boss", "client", "contractor", "vendor"]:
            if tag in tl:
                context = "work"
                circle = "circle"
                rel = tag if tag != "coworker" else "colleague"
                break
        # Context: personal signals (only override if not already set to work)
        if context != "work":
            for tag in ["friend", "family", "neighbor", "neighbour", "partner", "spouse"]:
                if tag in tl:
                    context = "personal"
                    break

        # Relationship label
        rel_map = [
            ("best friend", "best friend"),
            ("spouse",      "spouse"),
            ("partner",     "partner"),
            ("colleague",   "colleague"),
            ("friend",      "friend"),
            ("family",      "family"),
            ("neighbor",    "neighbor"),
            ("neighbour",   "neighbor"),
        ]
        for keyword, label in rel_map:
            if keyword in tl:
                rel = label
                break

        # Tier
        for tag in ["inner circle", "best friend", "closest", "partner", "spouse"]:
            if tag in tl:
                circle = "inner"
                break

        # The relation spoken as "my <relation>" is the most specific signal.
        if phrase_rel:
            rel = phrase_rel
            if phrase_rel in _cc.WORK_RELATIONS:
                context = "work"

        return Intent("people_create", {"name": name, "relationship": rel, "context": context, "circle": circle})

    # --- CONTACTS SEARCH ---
    m = re.match(r"^(?:find|search|look up) (?:a )?(?:contact|person) (?:for |named )?(.+)$", t)
    if m:
        return Intent("people_search", {"query": m.group(1).strip()})

    m = re.match(r"^who is (.+)$", t)
    _raw_who = _WHO_IS_RAW_RE.search(text or "") if m else None
    if m and _is_name_shaped(m.group(1), _raw_who.group(1) if _raw_who else None):
        # via=who_is: an identity question, not a contacts search - a name with no contact row is answered from memory + the people
        # graph by the brain (_execute_people_search_direct declines), never "not in your contacts" (QA 2026-11-08).
        return Intent("people_search", {"query": m.group(1).strip(), "via": "who_is"})


    # --- NOTES CREATE ---
    # Unambiguous note-creation verbs (make/create/write/save/take) accept a
    # bare space, colon, or connector before the body ("make a note X",
    # "make a note: X", "write a note about X").
    m = re.match(
        r"^(?:make|create|write|save|take) (?:a )?note(?:s)?"
        r"(?:\s*[:\-]\s*|\s+(?:titled|called|about|on)\s+|\s+)(.+)$", t
    )
    if m:
        body = m.group(1).strip()
        return Intent("note_create", {"title": body[:60], "content": body})
    # "add a note" is ambiguous with a shopping add ("add a note pad", "add
    # sticky notes"), so it means note_create ONLY with an explicit colon or
    # connector ("add a note: X", "add a note about X") — never a bare space.
    m = re.match(
        r"^add (?:a )?note(?:s)?(?:\s*[:\-]\s*|\s+(?:titled|called|about|on)\s+)(.+)$", t
    )
    if m:
        body = m.group(1).strip()
        return Intent("note_create", {"title": body[:60], "content": body})

    # "jot down X" / "jot this down: X" / "note that X" / "note down X" —
    # imperative note phrasings that aren't caught above. Route straight to
    # note_create rather than defer, so the note is captured on the fast path.
    m = re.match(
        r"^(?:jot(?:\s+(?:this|that|it))?\s+down|note\s+down|note\s+that|note\s+this)"
        r"(?:\s*[:\-]\s*|\s+)(.+)$", t
    )
    if m:
        body = m.group(1).strip()
        return Intent("note_create", {"title": body[:60], "content": body})

    # --- NOTES SEARCH ---
    m = re.match(r"^(?:search|find|look up) (?:my )?notes (?:for |about )?(.+)$", t)
    if m:
        return Intent("note_search", {"query": m.group(1).strip()})

    # --- NOTES LIST ("what notes do I have?") --- the member's OWN notes table, never the memory packet
    # (a contact's note such as an allergy is a fact about that person, not one of the member's notes).
    if _NOTE_LIST_RE.match(t):
        return Intent("note_list", {})

    # --- BROAD PEOPLE SEARCH (after notes, to avoid collision) ---
    m = re.match(r"^(?:find|look up) (.+)$", t)
    if m:
        query = m.group(1).strip()
        blocked = {"notes", "note", "list", "calendar", "schedule", "events",
                   "reminders", "recipe", "recipes", "weather", "timer"}
        if not any(kw in query for kw in blocked):
            return Intent("people_search", {"query": query})

    # --- WEATHER ---
    for pattern in [
        r"^what(?:'s| is) the weather(?: like)?(.*)$",
        r"^whats the weather(?: like)?(.*)$",
        r"^how(?:'s| is) the weather(.*)$",
        r"^(?:(?:can|could) you |please )?(?:show|open|bring up|pull up|go to|take me to)(?: me)? (?:the )?weather(?: (?:screen|page|panel))?(.*)$",
        r"^(?:will it|is it going to) rain(.*)$",
        r"^do i need (?:a |an )?(?:jacket|umbrella|coat)(.*)$",
        r"^temperature (?:today|tomorrow|outside)(.*)$",
        r"^weather(\s+(?:today|tomorrow|forecast|this week))?(.*)$",
    ]:
        m = re.match(pattern, t)
        if m:
            # Collect every captured group — the "weather" pattern uses two
            # capture groups (qualifier + trailing) so we combine them to
            # detect "weather forecast" / "weather this week".
            groups = m.groups() or ()
            qualifier = " ".join((g or "").strip() for g in groups).strip()
            is_forecast = (
                any(kw in qualifier for kw in ("tomorrow", "week", "forecast"))
                or any(kw in t for kw in ("tomorrow", "this week", "forecast"))
            )
            slots = {"qualifier": qualifier, "forecast": is_forecast}
            from weather_speech import weather_places   # the place(s) the user named beat the household default
            places = weather_places(t)
            if places:
                slots["location"] = places[0]
                if places[1:]:
                    slots["also_locations"] = places[1:]
            return Intent("weather", slots)

    # --- JOURNAL ---
    # Explicit "<verb> a journal entry[: <content>]" — the deterministic, DB-verified
    # path (_execute_journal_create_direct). "add" is included because the 4B brain
    # under-fires its journal tool on this exact phrasing (a "grateful for the rain"
    # entry misroutes to a weather answer); #1150 already stopped list_add from
    # swallowing "add a journal entry", so routing it positively here is the
    # completion of that fix, not a regression. A leading ":"/"-"/"—" separator
    # after "entry" is stripped so the colon doesn't leak into the stored content.
    m = re.match(
        r"^(?:write|create|make|start|new|add) (?:a |an )?(?:journal|diary) (?:entry)?(.*)$", t
    )
    if m:
        content = (m.group(1) or "").strip().lstrip(":-—").strip()
        return Intent("journal_create", {"content": content})

    if re.match(r"^(?:write|log|add) (?:in |to )?(?:my )?(?:journal|diary)$", t):
        return Intent("journal_create", {"content": ""})

    for pattern in [
        r"^(?:how'?s|what'?s|show) (?:my )?(?:journal|journaling) (?:streak|stats)$",
        r"^journal streak$",
    ]:
        if re.match(pattern, t):
            return Intent("journal_streak", {})

    if re.match(r"^(?:give me a |)journal(?:ing)? prompt", t):
        return Intent("journal_prompt", {})

    # --- TRANSACTIONS ---
    # Parse money exactly: integer cents (no float drift) plus the canonical
    # two-decimal dollars the command boundary still expects. A malformed match
    # (e.g. "1.2.3") returns None so we DON'T record a bogus $0 transaction —
    # the turn falls through to later intents / open-domain handling instead.
    from money import to_cents, to_dollars

    def _money_slots(raw: str):
        try:
            cents = to_cents(raw)
        except ValueError:
            return None
        return {"amount": to_dollars(cents), "amount_cents": cents}

    m = re.match(
        r"^i (?:spent|paid) \$?([\d.]+)(?: ?(?:dollars?|bucks?))?(?: (?:at|on|for) (.+))?$", t
    )
    if m:
        slots = _money_slots(m.group(1))
        if slots is not None:
            desc = (m.group(2) or "").strip() or "purchase"
            return Intent("transaction_create", {**slots, "description": desc})

    m = re.match(
        r"^(?:bought|purchased) (.+?) (?:for )\$?([\d.]+)$", t
    )
    if m:
        slots = _money_slots(m.group(2))
        if slots is not None:
            desc = m.group(1).strip()
            return Intent("transaction_create", {**slots, "description": desc})

    for pattern in [
        r"^(?:how much (?:did i|have i) (?:spent?|spend)|weekly spending|budget check|spending (?:summary|this week))(.*)$",
        r"^what(?:'s| did) (?:i|we) spend(.*)$",
    ]:
        m = re.match(pattern, t)
        if m:
            qualifier = (m.group(1) if m.lastindex else "").strip()
            period = "month" if "month" in qualifier else "week"
            return Intent("transaction_summary", {"period": period})

    # --- DAILY BRIEFING (composite) ---
    for pattern in [
        r"^what(?:'?s| is) (?:on )?(?:today|my day)(?: like)?$",
        r"^whats (?:on )?(?:today|my day)(?: like)?$",
        r"^(?:daily|morning) (?:briefing|update|rundown)$",
        r"^give me (?:a |my )?(?:daily |morning )?(?:briefing|update|rundown)$",
        r"^what(?:'s| is) (?:coming up|on|left)(?: for me)? today$",
        r"^what (?:do i|have i got) (?:have )?(?:on )?today$",
    ]:
        if re.match(pattern, t):
            return Intent("daily_briefing", {})

    # The answer to "Which device?" that NAMES NO DEVICE to act on ("not the lights", "anything but the lights", "no", "never mind",
    # "leave it", "don't"): nothing is sent and nothing is recorded, before any device matcher below can read the words as a command
    # ("leave the lights on" is a lights command to them). Only a short answer, on the very next turn (as below).
    _asked = _take_which() if _filler_retry else ""
    if _asked and len(t.split()) <= 6 and _WHICH_DECLINE_RE.search(t):
        return Intent("smart_home", {"action": _asked, "entity": "device", "room": None, "query": "", "which_declined": True})
    # --- SMART HOME LIGHTS (ZOE-9) ---
    # A QUESTION about the lights ("are any lights on") is not a command: it used to switch them ON.
    if _SMART_HOME_RE.search(t) and not _SMART_HOME_QUESTION_RE.match(t):
        # Determine action from the FIRST clause ("turn on the lights and turn off the tv" is an ON), and in it OFF
        # words first: "turn off the lights on the first floor" contains "lights on".
        first = re.split(r"\s(?:and|then|but)\s|[,;]", t, maxsplit=1)[0]
        if re.search(r'\bdim\b', t):
            action = "dim"
        elif re.search(r'\bbrighten\b', t):
            action = "brighten"
        elif re.search(r'\b(?:turn|switch|flip|shut)\s+off\b|\b(?:turn|switch|flip|shut)\s+.+\boff\s*$'
                       r'|\bdeactivate\b|\blights?\s+off\b', first):
            action = "turn_off"
        elif re.search(r'\b(?:turn|switch|flip)\s+on\b|\blights?\s+on\b', t):
            action = "turn_on"
        else:
            action = "turn_off"
        if command_shapes.delayed_command(t):
            # "turn off the lights in 5 minutes": a command for LATER is never run now (it was, 14 of 14 in HA's
            # corpus); _execute_smart_home_intent answers it honestly instead.
            action = "delayed"
        # Attempt to extract a room name
        _room_m = re.search(
            r'\b(bedroom|kitchen|living\s+room|bathroom|lounge|office|'
            r'dining\s+room|hallway|garage|backyard|garden|study)\b',
            t, re.IGNORECASE,
        )
        room = _room_m.group(1).replace(" ", "_") if _room_m else None
        return Intent("smart_home", {"action": action, "entity": "light", "room": room})
    # The answer to "Which device?" (asked on this person's previous turn in this conversation): "the air con" is "turn off the
    # air con", detected and run like any command (the one resolver, the one sender, the home-control gate). Only on the very next
    # turn; an answer that is not a short device name is read as usual (and the question ends with that turn).
    if _asked:
        _ans = re.sub(r"[.!?,;:]+$", "", t.strip())
        if 0 < len(_ans.split()) <= 5 and not re.match(r"^(?:turn|switch|set|make|put|what|who|when|where|why|how|is|are|can|could|no|never)\b", _ans, re.I):
            _hit = detect_intent(("turn on " if _asked == "turn_on" else "turn off ") + _ans, log_miss=False, user_id=user_id,
                                 _filler_retry=False)
            if (_hit is not None and _hit.name == "smart_home" and (_hit.slots or {}).get("action") == _asked
                    and not (_hit.slots or {}).get("ask_which")):
                _hit.slots = {**(_hit.slots or {}), "which_answer": True}
                return _hit
    # Every other household device the Skybridge parser knows how to switch ("turn the heater on", "switch off the lamp"): the lights
    # pattern above is one sample of it. Same parser, so the two matchers cannot disagree; a device whose noun Zoe has no word for
    # (device_unverified) is Skybridge's, which can check the house's own device list.
    # (only a command that OPENS with a switch verb: "make fan mode here to off" and "put the thermostat fan on auto" are not
    # on/off commands - the phrasing corpus caught both)
    if not _SMART_HOME_QUESTION_RE.match(t) and re.match(r"^(?:(?:please|zoe|hey|can you|could you|would you|will you)\s+)*(?:turn|switch|flip)\b", t) \
            and not re.search(r"\b(?:mode|speed|setting|temperature|temp)\b|\bto\s+(?:on|off)\b", t):
        try:
            import skybridge_service as _sky_home

            _bare = re.sub(r"[.!?,;:]+$", "", (text or "").strip().lower())
            _home = _sky_home._classify_home(text or "", f" {_bare} ")
        except Exception:  # noqa: BLE001 - never break intent detection over a device parse
            _home = None
        if (_home is not None and _home.domain == "smart_home" and _home.action in ("turn_on", "turn_off")
                and not _home.device_unverified and not _home.entity_id and _home.query
                and not (_home.query.strip().lower() in _PRONOUN_QUERIES and _BARE_IT_ONOFF_RE.match(t)
                         and (_may_ask_which() or _device_followup_slots(t) is not None))):
            # (a bare "switch it off" in a typed chat of a person is "it" below - the device they controlled, or "which one?" -
            # never a device whose name happens to be "it"; elsewhere it parses as on main)
            _act = "delayed" if command_shapes.delayed_command(t) else _home.action
            return Intent("smart_home", {"action": _act, "entity": "device", "room": None, "query": _home.query})
    # A climate SETTING or QUESTION ("set the air con to 23", "turn the AC down a bit", "make it cooler", "is the air con on?"):
    # the Skybridge parser's own whole-utterance shapes, run by the same resolver, sender and home-control gate as "turn on the
    # air con". Only turns that say a climate word get here (_CLIMATE_HINT_RE).
    if _CLIMATE_HINT_RE.search(t) and not command_shapes.delayed_command(t):
        climate = _climate_intent(text, unit=_device_climate_unit())
        if climate is not None:
            return climate

    # A change to a RUNNING timer ("add 5 minutes to the timer", "take a minute off the pizza timer", "pause the
    # timer") has no executor in this module; the Skybridge timer store owns it. The list-add/remove patterns below
    # used to read it as a list write ("add 1 hour to kitchen timer" -> list_add), so it is claimed by nobody here.
    if command_shapes.timer_adjust(t) is not None or command_shapes.timer_pause_resume(t) is not None:
        return None

    # --- TIMER CREATE ---
    for pattern in [
        rf"^(?:set|start|create|add) (?:a |an )?(?:({_TIMER_MINUTES_PAT})[\s\-]minute[s]?|({_TIMER_MINUTES_PAT})[\s\-]min[s]?) timer(?: (?:called|for|named) (.+))?$",
        rf"^(?:set|start|create) (?:a |an )?timer (?:for|of) ({_TIMER_MINUTES_PAT}) min(?:utes?)?(?:\s+(?:called|for|named) (.+))?$",
        rf"^({_TIMER_MINUTES_PAT}) min(?:utes?)? timer(?: (?:for|called|named) (.+))?$",
        r"^(?:set|start) (?:a |an )?timer$",
    ]:
        m = re.match(pattern, t)
        if m:
            # POSITIONAL, not value-based: the label is always the final
            # capture group, minutes always an earlier one — comparing VALUES
            # dropped a label spelled like the duration ("... called five").
            gs = list(m.groups()) if m.lastindex else []
            label_raw = gs[-1] if gs else None
            mins_raw = next((g for g in gs[:-1] if g and _timer_minutes_value(g) is not None), None)
            mins = _timer_minutes_value(mins_raw) if mins_raw is not None else 5
            label = label_raw if label_raw else "Timer"
            return Intent("timer_create", {"minutes": mins, "label": label.title()})

    # A recipe ask ("find me a recipe for X", "how do I make X") has no fast intent: nothing here searches recipes, so
    # the brain answers it from its own knowledge (gap audit 2026-11-13). Returning here, in the old recipe intent's
    # place, keeps "get a recipe for scones" from being read as a list add below.
    if re.match(r"^(?:show|find|get|search|look up)(?: me)? (?:a )?recipe\b", t) or re.match(
        r"^how (?:do i |can i )?(?:make|cook|bake) ", t
    ):
        return None

    # === MUSIC SETUP (checked before list_add so "add music service" doesn't misroute) ===
    _MUSIC_SETUP_EARLY_RE = re.compile(
        r"^(?:set\s?up|configure|connect|add|setup)\s+"
        r"(?:music(?:\s+assistant)?|spotify|youtube\s*music|apple\s*music"
        r"|deezer|tidal|plex|streaming|music\s+services?|music\s+settings?)$"
        r"|^music\s+settings?$"
        r"|^set\s+up\s+music\s+assistant$"
        r"|^connect\s+(?:my\s+)?(?:music|streaming)$",
        re.IGNORECASE,
    )
    if _MUSIC_SETUP_EARLY_RE.match(t):
        return Intent("music_setup", {})

    # === LIST PATTERNS (checked after domain-specific) ===
    # A trailing courtesy ("... to my personal list please") is not part of the item or the list name: with it, the
    # "$"-anchored target patterns missed and the implicit "add (.+)" stored "sultanas to my personal list please" on the
    # SHOPPING list (a private item on the shared list; rollout QA 2026-11-07).
    lt = _LIST_TRAILING_COURTESY_RE.sub("", t)
    if len(lt.split()) < 2:
        lt = t          # the courtesy word WAS the whole object ("add cheers"): keep it as before
    _forget_to_add = bool(_FORGET_TO_ADD_LEAD_RE.match(lt))
    if _forget_to_add:
        lt = _FORGET_TO_ADD_LEAD_RE.sub("", lt, count=1)

    # --- LIST ADD (with explicit list name) ---
    for pattern in [
        r"^add (.+?) to (?:the |my )?(.+?) ?list$",
        r"^put (.+?) on (?:the |my )?(.+?) ?list$",
        r"^add (.+?) to (?:the |my )?(shopping|grocery|groceries|todo|to do|to-do|personal|work|bucket|tasks)$",
        r"^(?:(?:can|could) you |please )?(?:add|put) (.+?) (?:to|on) (?:the |my )?(.+?) ?list$",
    ]:
        m = re.match(pattern, lt)
        if m:
            item, lst = _sanitize_list_item(m.group(1)), m.group(2).strip()
            if not _list_item_ok(item):
                continue            # a sentence, not an item: never stored, never claimed
            if _unnamed_list(lst) and _needs_list_choice(item):
                return Intent("list_add", {"item": item, "list_type": "", "ask_list": True})
            return Intent("list_add", {"item": item, **_list_slots(lst)})

    # --- LIST ADD (STT-garbled leading "add") ---
    # Moonshine renders a leading "Add" as near-homophones: "Add council to my
    # work list" arrives as "I'd go to council to my work list" (said-vs-did
    # bug: the add regexes miss and the semantic router drifts to calendar).
    # If the utterance ENDS with "to my <known> list", treat it as an add and
    # strip the garbled lead-in. Bare navigation ("go to my work list") leaves
    # no item text, so it still falls through to the LIST SHOW/OPEN patterns.
    # An utterance that OPENS with an explicit "add|put" was parsed by the patterns above; if they refused its item (a sentence,
    # a vague noun) it is declined, NOT re-read here: the optional "a" lead-in would eat the first letter of "add" and store
    # "dd my passport" (review, #2004).
    m = None if _EXPLICIT_LIST_CMD_RE.match(t) else re.match(
        r"^(?:i'?d|id|and|at|it|hey|a)?\s*(?:go to |goto )?(.+?) "
        r"to (?:the |my )?(shopping|grocery|groceries|todo|to do|to-do|personal|work|bucket|tasks?)"
        r" list[.!?]?$",
        lt,
    )
    if m:
        item = _sanitize_list_item(m.group(1))
        # _list_item_ok: this pattern is loose on purpose (a garbled lead-in), so it must also refuse a whole SENTENCE -
        # "I don't know where you got that from … add things to the shopping list" was stored as one item (live 2026-10-12).
        if item and item.lower() not in {"go", "me", "take me", "us", "take us"} and _list_item_ok(item):
            lst = m.group(2).strip()
            return Intent(
                "list_add",
                {"item": item, "list_type": _normalize_list("tasks" if lst == "task" else lst)},
            )

    # --- LIST ADD (implicit, no list name) ---
    # Defer to the brain when a competing-capability cue is present without an
    # explicit shopping/grocery-list target: "add a journal entry: …", "add
    # Marcus to my contacts", "add a note …" must route to their own domains
    # via the brain, not get swallowed as shopping-list items. Explicit list
    # phrasings ("… to my shopping list") are handled above and unaffected.
    if not _has_competing_list_cue(t):
        for pattern in [
            r"^add (.+)$",
            r"^put (.+)$",
            r"^(?:(?:can|could) you |please )?add (.+)$",
            r"^(?:(?:can|could) you |please )?put (.+)$",
        ]:
            m = re.match(pattern, lt)
            if m:
                item = _sanitize_list_item(m.group(1))
                if not _list_item_ok(item):
                    continue
                list_type = _infer_list(item)
                if list_type == "shopping" and _needs_list_choice(item):
                    return Intent("list_add", {"item": item, "list_type": "", "ask_list": True})
                if _forget_to_add:
                    # "dont forget to add print my study notes": no list was named, so ASK which (a reminder offer or a "can't add things" is
                    # what the brain made of it); groceries still go straight on the shopping list.
                    import write_intent_gate

                    if (list_type != "shopping" or write_intent_gate.looks_non_grocery(item)
                            or re.match(r"(?:print|call|ring|renew|book|pay|email|text|send|return|collect|post|submit|finish|study|clean|fix|cancel|"
                                        r"organi[sz]e|pick up|drop off|hand in|sign|register|enrol)\b", item, re.IGNORECASE)):
                        return Intent("list_add", {"item": item, "list_type": "", "ask_list": True})
                return Intent("list_add", {"item": item, "list_type": list_type})

    # --- LIST ADD (natural language shopping) ---
    m = re.match(
        r"^(?:i need to buy|we need|we'?re out of|don'?t forget|buy|get) (.+)$", lt
    )
    if m:
        item = _sanitize_list_item(m.group(1))
        if _list_item_ok(item):
            return Intent("list_add", {"item": item, "list_type": "shopping"})

    # --- LIST SHOW ---
    for pattern in [
        # a trailing filler word ("... list now") is still the read - missing it fell to a default-shopping read (QA 3b)
        r"^(?:show|read|check) (?:me )?(?:the |my )?(.+?) ?list(?: (?:now|please|again|today|atm|right now))?$",
        r"^what(?:'?s| is) on (?:the |my )?(.+?) ?list(?: (?:now|please|again|today|atm|right now))?$",
        r"^what do i need to (?:buy|get)$",
        r"^what'?s on my list$",
        r"^show my list$",
        r"^(?:open|show|bring up|go to|take me to) (?:the |my )?(?:shopping |grocery |groceries )?list(?: page| screen| view)?$",
        r"^(?:open|show|bring up|go to|take me to) lists?$",
        r"^(?:open|show|bring up|go to|take me to) (?:the |my )?(?:shopping|grocery|groceries)$",
        r"^show me list$",
    ]:
        m = re.match(pattern, t)
        if m:
            lst = m.group(1).strip() if m.lastindex else "shopping"
            if lst in ("my list", "the list", "list", "my"):
                lst = "shopping"
            return Intent("list_show", _list_slots(lst))

    # --- LIST REMOVE ---
    for pattern in [
        r"^(?:remove|delete|take off|cross off) (.+?) from (?:the |my )?(.+?) ?list$",
        # a LIST it is removed from ("remove milk from my diet" is not a list command)
        r"^(?:remove|delete|take off|cross off) (.+?) from (?:the |my )?"
        r"(shopping|grocery|groceries|todo|to do|to-do|personal|work|bucket|tasks?)$",
        r"^(?:we got|got|we have) (.+)$",
    ]:
        m = re.match(pattern, t)
        if m:
            item = m.group(1).strip()
            if not command_shapes.plain_list_item(item):
                break  # "remove all but the milk", "the second item", "everything": never a guessed delete
            lst = m.group(2).strip() if m.lastindex >= 2 else "shopping"
            return Intent("list_remove", {"item": item, **_list_slots(lst)})

    # --- LIST RENAME ("change noodles to rice noodles [on the shopping list]") ---
    # ONE parser, shared with Skybridge (questions about changing, and "change the timer to ..." are not list writes there).
    if re.match(r"^\W*(?:(?:please|hey|zoe)\W+)*(?:change|rename|correct)\b", t):
        try:
            from skybridge_service import _list_rename_from_text

            renamed = _list_rename_from_text(t)
        except Exception:  # noqa: BLE001 - a parser import failure must never break intent detection
            renamed = None
        if renamed:
            old_item, new_item, rn_type, rn_name = renamed
            return Intent("list_rename", {"item": old_item, "new_item": new_item,
                                          "list_type": rn_type or "shopping", "list_name": rn_name})

    # === MUSIC / MEDIA CONTROLS ===
    _MUSIC_PLAY_RE = re.compile(
        r"^(?:play|put on|play me|play some|start playing)\s+(.+)$", re.IGNORECASE
    )
    _MUSIC_CMD_RE = re.compile(
        r"^(?P<cmd>pause|stop|resume|unpause|skip(?:\s+(?:this|the)\s+(?:song|track))?|next(?: song| track)?|previous(?: song| track)?"
        r"|next track|prev track|previous track|what(?:'s| is)(?: currently)? playing"
        r"|what song is this|volume up|volume down|louder|quieter|mute|unmute|shuffle|repeat)(?: the music| music)?\.?$",
        re.IGNORECASE,
    )
    _VOLUME_SET_RE = re.compile(r"^(?:set volume|volume) (?:to |at )?(\d{1,3})(?:\s*%)?\.?$", re.IGNORECASE)
    # Favourite the current track. Verbs: like / love / favourite(+US spelling) /
    # thumbs up / heart; object: this / this song|track|tune|one / it. "I like
    # this", "favourite this song", "thumbs up this". Deliberately NOT "add …":
    # "add this to my favourites" collides with the shopping-list `list_add`
    # intent (which matches earlier), and "favourite this" already covers it.
    _MUSIC_FAVORITE_RE = re.compile(
        r"^(?:hey zoe,?\s*)?(?:i\s+)?(?:really\s+)?"
        r"(?:like|love|favou?rite|thumbs?\s*up|heart)\s+"
        r"(?:this(?:\s+(?:song|track|tune|one))?|it)\.?$",
        re.IGNORECASE,
    )

    m = _MUSIC_PLAY_RE.match(t)
    # "play dead" / "play fair" / "play a game" are not music (the Skybridge music matcher's stopwords, same words).
    if m and not re.match(r"^play\s+(?:a\s+)?(?:game|games|along|nice|fair|pretend|dead|catch|with)\b", t):
        if command_shapes.delayed_command(t, strict=True):
            # "play the news at 6am": playback for LATER is never started now (_execute_music_intent says so).
            return Intent("music_play", {"query": m.group(1).strip(), "delayed": True})
        return Intent("music_play", {"query": m.group(1).strip()})

    m = _VOLUME_SET_RE.match(t)
    if m:
        return Intent("music_volume", {"level": int(m.group(1))})

    m = _MUSIC_CMD_RE.match(t)
    if m:
        cmd = m.group("cmd").lower().strip()
        cmd = cmd.replace(" ", "_")
        if cmd in {"next_song", "next_track"}: cmd = "next"
        if cmd in {"previous_song", "previous_track", "prev_track"}: cmd = "previous"
        if cmd in {"unpause"}: cmd = "resume"
        if cmd in {"louder"}: cmd = "volume_up"
        if cmd in {"quieter"}: cmd = "volume_down"
        if "playing" in cmd or "song_is_this" in cmd: cmd = "now_playing"
        return Intent("music_control", {"command": cmd})

    # "Hey Zoe, I like this song" -> favourite the current track. Kept OUT of the
    # command regex because it takes no HA service call — it favourites the
    # playing item's uri via MA. Matches the natural ways someone says it; the
    # object ("this"/"this song"/"it") is required so a bare "I like jazz" (a
    # taste statement, not a command) does not trip it.
    if _MUSIC_FAVORITE_RE.match(t):
        return Intent("music_favorite", {})


    # --- SET VOLUME / TTS voice volume (ZOE-13) ---
    # Checked before _AUTOGEN_UNKNOWN_GAP so "speak louder / be quieter / your volume up"
    # routes to the system-audio path instead of the music media-player path.
    _voice_vol_m = _ZOE_VOICE_VOLUME_RE.search(t)
    if _voice_vol_m:
        # Use capture groups from the matching alternative — patterns that contain \d{1,3}
        # set group 1-4; patterns without a number leave all groups None.
        _captured = next((g for g in _voice_vol_m.groups() if g is not None), None)
        _level = int(_captured) if _captured else None
        _is_up = bool(re.search(r'\b(up|louder|raise|increase|higher|more\s+loudly)\b', t, re.IGNORECASE))
        direction = "set" if _level is not None else ("up" if _is_up else "down")
        return Intent("set_volume", {"direction": direction, "level": _level})

    # "turn it off" in typed chat: the device last CONTROLLED for this person in this conversation (owner, #3035; ``conversation_context.recall_device``).
    # A turn whose person has no such device pays one dict lookup here and parses nothing.
    _it_slots = _device_followup_slots(t)
    if _it_slots is not None:
        return Intent("smart_home", _it_slots, confidence=0.85)

    # Coreference before generic volume gap-fill — "turn it down a bit" / "a bit quieter"
    # after a set_volume command should stay set_volume, not fall through to music_control.
    if context is not None and context.is_fresh():
        _ctx_name, _ctx_slots = context.resolve_coreference(t)
        if _ctx_name:
            return Intent(_ctx_name, _ctx_slots or {}, confidence=0.85)

    # Conversational volume phrases — covers polite/natural speech (zoe-self-improve 2026-05-11 refined)
    _AUTOGEN_UNKNOWN_GAP = re.compile(
        r'(?:can|could|would|will)\s+you\s+.*?(?:volume|louder|quieter)'
        r'|(?:turn|put|make|bring|bump|crank)\s+(?:your|the|it|that)?\s*(?:volume\s*)?(?:up|down|louder|quieter)'
        r'|(?:raise|increase|boost|lower|decrease|reduce)\s+(?:the|your)?\s*(?:volume|sound)'
        r'|(?:a\s+bit|just\s+a?\s*(?:little|tad)|slightly)\s+(?:louder|quieter|softer)',
        re.IGNORECASE,
    )
    if _AUTOGEN_UNKNOWN_GAP.search(t):
        _wrd = dict(zero=0,one=1,two=2,three=3,four=4,five=5,six=6,seven=7,eight=8,nine=9,ten=10)
        _num = re.search(r'\b(10|[0-9])\b', t)
        _wm  = re.search(r'\b(' + '|'.join(_wrd) + r')\b', t, re.IGNORECASE)
        _lvl = int(_num.group(1)) * 10 if _num else (_wrd.get(_wm.group(1).lower(), 5) * 10 if _wm else None)
        if _lvl is not None:
            return Intent("music_volume", {"level": _lvl})
        _up  = re.search(r'\b(up|raise|louder|increase|boost|higher)\b', t, re.IGNORECASE)
        return Intent("music_control", {"command": "volume_up" if _up else "volume_down"})

    # ── Multica board visibility ───────────────────────────────────────────────
    if re.search(r"\b(?:pause|stop)\s+(?:multica\s+|engineering\s+)?dispatch\b", t, re.I):
        return Intent("engineering_dispatch_pause", {})
    if re.search(r"\bresume\s+(?:multica\s+|engineering\s+)?dispatch\b", t, re.I):
        return Intent("engineering_dispatch_resume", {})
    _MOVE_TODO_RE = re.search(
        r"\bmove\s+(?P<reference>ZOE-\d+|[0-9a-f-]{32,36})\s+to\s+todo\b",
        text,
        re.I,
    )
    if _MOVE_TODO_RE:
        return Intent(
            "engineering_ticket_move_todo",
            {"reference": _MOVE_TODO_RE.group("reference")},
        )
    _SPLIT_TICKET_RE = re.search(
        r"\bsplit\s+(?P<reference>ZOE-\d+|[0-9a-f-]{32,36})\s+into\s+(?P<title>.+)$",
        text.strip(),
        re.I,
    )
    if _SPLIT_TICKET_RE:
        return Intent(
            "engineering_ticket_split",
            {
                "reference": _SPLIT_TICKET_RE.group("reference"),
                "title": _SPLIT_TICKET_RE.group("title").strip(),
            },
        )
    if re.search(r"\b(?:show|list)\s+(?:the\s+)?multica\s+backlog\b", t, re.I):
        return Intent("engineering_ticket_list", {"status": "backlog"})
    _BARE_BLOCKED_RE = re.fullmatch(
        r"\s*(?:what(?:'s| is)|show|list)\s+(?:currently\s+)?blocked\s*[?.!]?\s*",
        text,
        re.I,
    )
    _QUALIFIED_BLOCKED_RE = re.search(
        r"\b(?:show|list|what(?:'s| is))\b.*\b(?:multica|engineering|tickets?)\b.*\bblocked\b"
        r"|\b(?:show|list|what(?:'s| is))\b.*\bblocked\b.*\b(?:multica|engineering|tickets?)\b",
        text,
        re.I,
    )
    if _BARE_BLOCKED_RE or _QUALIFIED_BLOCKED_RE:
        return Intent("engineering_ticket_list", {"status": "blocked"})

    _BOARD_RE = re.compile(
        r"what'?s?\s+on\s+(?:the\s+)?(?:multica\s+)?board\b"
        r"|show\s+(?:the\s+)?(?:multica\s+)?(?:active\s+)?(?:board|tasks?)\b"
        r"|open\s+(?:the\s+)?(?:multica\s+)?(?:task\s+)?board\b"
        r"|show\s+(?:me\s+)?multica\b"
        r"|what\s+is\s+(?:openclaw|hermes|the\s+agent)\s+(?:doing|working\s+on|running)\b"
        r"|any\s+(?:active\s+)?(?:agent\s+)?tasks?\s+(?:running|pending|in\s+progress)\b"
        r"|board\s+(?:status|view|items?)\b",
        re.I,
    )
    if _BOARD_RE.search(t):
        return Intent("board_status", {})

    _AGENT_ACTIVITY_RE = re.compile(
        r"show\s+(?:me\s+)?(?:my\s+)?(?:agent\s+)?activity\b"
        r"|what(?:'s| is)\s+running\s+in\s+the\s+background\b"
        r"|(?:any\s+)?background\s+tasks?\s+(?:running|active|pending)\b"
        r"|list\s+(?:my\s+)?(?:agent\s+)?(?:background\s+)?tasks?\b",
        re.I,
    )
    if _AGENT_ACTIVITY_RE.search(t):
        return Intent("agent_tasks_status", {})

    _eng_match = _ENGINEERING_TASK_RE.search(text.strip())
    if _eng_match:
        task_text = (_eng_match.group("task") or _eng_match.group("task2") or "").strip()
        if task_text:
            return Intent("engineering_task_create", {"task": task_text})

    if _ENGINEERING_STATUS_RE.search(t):
        return Intent("engineering_task_status", {})

    # ── Evolution proposals ────────────────────────────────────────────────────
    _EVOLVE_REVIEW_RE = re.compile(
        r'what\s+(?:needs?|could)\s+(?:be\s+)?improv(?:ing|ed|ement)\b'
        r'|show\s+(?:improvement\s+)?proposals?\b'
        r'|review\s+proposals?\b'
        r'|what\s+(?:are|is)\s+(?:you\s+)?struggling\s+with\b'
        r'|what\s+(?:have\s+you\s+)?noticed\s+(?:that\s+needs|needs?)\s+fix\b'
        r'|evolution\s+(?:proposals?|review|status)\b'
        r'|(?:what|show)\s+(?:improvements?|ideas?)\s+(?:has\s+)?(?:zoe|you)\s+(?:proposed|noticed|suggested)\b'
        r'|pending\s+proposals?\b'
        r"|zoe'?s?\s+(?:self.?improv\w+|improvement\s+ideas?)\b"
        r"|what\s+(?:does\s+)?(?:zoe|you)\s+want\s+to\s+change\b",
        re.I,
    )
    if _EVOLVE_REVIEW_RE.search(t):
        return Intent("evolution_proposals_review", {})

    _BOARD_HEAL_RE = re.compile(
        r"\b(?:fix|heal|triage|clean\s*up|review|sort\s*out)\b"
        r".*\b(?:board|issues?|multica|problems?|proposals?)\b"
        r"|\b(?:board|multica)\b.*\b(?:fix|heal|triage|clean\s*up|review|sort\s*out)\b"
        r"|self.?heal\b|board\s+review\b|check\s+the\s+board\b",
        re.I,
    )
    if _BOARD_HEAL_RE.search(t):
        return Intent("board_heal", {})

    # ── User issue / complaint reports ────────────────────────────────────────
    _USER_ISSUE_RE = re.compile(
        r'\byou\s+got\s+that\s+wrong\b'
        r'|\byou\s+keep\s+(?:getting|messing)\b'
        r'|\bthat\s+(?:didn\'?t|did\s+not)\s+work\b'
        r'|\bthat\'?s?\s+not\s+working\b'
        r'|\bthere\'?s?\s+(?:an?\s+)?(?:problem|issue|bug)\s+with\b'
        r'|\bfix\s+(?:your|the)\b'
        r'|\b\w+\s+(?:is\s+)?broken\b'
        r'|\b\w+\s+doesn\'?t\s+work\b'
        r'|\byou\s+should\s+know\s+that\b'
        r'|\bi\s+keep\s+having\s+(?:issues?|problems?)\b'
        r'|\byou\s+need\s+to\s+fix\b'
        r'|\bthat\s+was\s+(?:wrong|incorrect)\b'
        r'|\byou\s+(?:messed|failed)\b',
        re.I,
    )
    if _USER_ISSUE_RE.search(t) and not _DECISION_QUESTION_RE.search(t):
        return Intent("user_issue_report", {"message": text})

    # Open-domain Q&A / creative — route to agent (closes intent-gap backlog without brittle regex)
    if _AGENT_CHAT_RE.search(t):
        return Intent("extend_capability", {"raw": text})

    # Context-based coreference resolution (OVOS Adapt pattern)
    if context is not None and context.is_fresh():
        _ctx_name, _ctx_slots = context.resolve_coreference(t)
        if _ctx_name:
            from conversation_context import ConversationContext as _CC  # noqa: F401 (type-check only)
            return Intent(_ctx_name, _ctx_slots or {}, confidence=0.85)

    if _filler_retry:
        # Nothing matched the words as said: once more without politeness / wake words ("can you remind me to ...",
        # "could you please turn the lights off for me"), like HA's skip words. The anchored patterns above never see
        # a lead-in otherwise; a phrase that already matched is untouched.
        from conversation_cues import strip_command_filler

        bare = strip_command_filler(text)
        if bare != (text or "").strip():
            hit = detect_intent(bare, log_miss=False, context=context if not isinstance(context, str) else None,
                                user_id=user_id, _filler_retry=False)
            if hit is not None:
                return hit

    # A bare "turn it off" that NOTHING above claimed (no alarm / timer / music / volume / context reading, no "it" in this
    # conversation): in a person's typed chat Zoe asks which device (``_execute_smart_home_intent``) instead of handing it to a brain
    # that cannot act on "it". Ringing / playing things are checked there and leave the turn to the brain, as on main.
    _bare_it = _BARE_IT_ONOFF_RE.match(t)
    if _bare_it and _may_ask_which():
        return Intent("smart_home", {"action": "turn_on" if _bare_it.group(1).lower() == "on" else "turn_off", "entity": "device",
                                     "room": None, "query": "", "ask_which": True}, confidence=0.8)

    if log_miss:
        logger.info("intent_miss: %s", _utt_tag(text))
        try:
            # Write to intent-misses file for weekly self-review (PII stripped)
            import re as _re, json as _json, pathlib as _pathlib
            import local_text_logs as _ltl   # the SAME path + lock the retention sweep / forget erase use (forgotten means forever)
            # Strip names, numbers, emails, URLs before writing
            _clean = _re.sub(r'\b[A-Z][a-z]+ [A-Z][a-z]+\b', '[NAME]', text)
            _clean = _re.sub(r'\b\d[\d\s\-]{6,}\b', '[NUMBER]', _clean)
            _clean = _re.sub(r'[\w.+-]+@[\w-]+\.\w+', '[EMAIL]', _clean)
            _clean = _re.sub(r'https?://\S+', '[URL]', _clean)
            # traffic_class (P-2): the weekly review drops the harness's misses
            _ltl.append_line(_ltl.INTENT_MISSES, _json.dumps({"text": _clean, "ts": __import__("time").time(),
                                                              "traffic_class": traffic_class.current()}),
                            epoch=_miss_epoch, owner=user_id)
        except Exception:
            pass  # Never let logging break intent routing
        try:
            from pi_intent_evidence import record_intent_miss_evidence

            record_intent_miss_evidence(text, route_class="fallback", user_id=user_id if isinstance(user_id, str) else "unknown")
        except Exception:
            pass  # Never let evidence collection break intent routing
    return None


def _relative_reminder_now():
    """Now on the household clock (ZOE_TIMEZONE), naive, to the minute: "in 20 minutes" is stored as a household-local day and
    time, the way the store and the scan read every reminder. Never the box's own zone (a UTC host put it hours off)."""
    from proactive.triggers.reminder_scan import zoe_now

    return zoe_now().replace(tzinfo=None, second=0, microsecond=0)


def _parse_relative_reminder_duration(raw: str):
    from datetime import timedelta

    value = re.sub(r"\s+", " ", str(raw or "").strip().lower())
    if not value:
        return None

    if value == "half an hour":
        return timedelta(minutes=30)

    quantity_words = {
        "a": 1,
        "an": 1,
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
        "a few": 3,
        "a couple": 2,
        "a couple of": 2,
    }
    m = re.match(
        r"^(?P<qty>\d+|a\s+few|a\s+couple(?:\s+of)?|an?|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?P<unit>min(?:ute)?s?|hours?|days?|weeks?)$",
        value,
        flags=re.IGNORECASE,
    )
    if not m:
        return None

    qty_text = m.group("qty").lower()
    quantity = int(qty_text) if qty_text.isdigit() else quantity_words.get(qty_text)
    if not quantity or quantity < 1 or quantity > 999:
        return None

    unit = m.group("unit").lower()
    if unit.startswith("min"):
        return timedelta(minutes=quantity)
    if unit.startswith("hour"):
        return timedelta(hours=quantity)
    if unit.startswith("day"):
        return timedelta(days=quantity)
    if unit.startswith("week"):
        return timedelta(weeks=quantity)
    return None


def _extract_relative_reminder_slots(text: str) -> Optional[dict]:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return None

    duration_pattern = (
        r"(?P<duration>"
        r"\d+\s+(?:min(?:ute)?s?|hours?|days?|weeks?)|"
        r"half\s+an\s+hour|"
        r"(?:a\s+few|a\s+couple(?:\s+of)?|an?|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:min(?:ute)?s?|hours?|days?|weeks?)"
        r")"
    )
    patterns = [
        rf"^remind me in {duration_pattern}\s+(?:to|about)\s+(?P<title>.+)$",
        rf"^remind me (?:to|about)\s+(?P<title>.+?)\s+in {duration_pattern}$",
        rf"^remember to\s+(?P<title>.+?)\s+in {duration_pattern}$",
        rf"^set a reminder in {duration_pattern}\s+(?:to|for|about)\s+(?P<title>.+)$",
        rf"^set a reminder (?:to|for|about)\s+(?P<title>.+?)\s+in {duration_pattern}$",
    ]
    title = ""
    duration_text = ""
    for pattern in patterns:
        match = re.match(pattern, raw, flags=re.IGNORECASE)
        if match:
            title = match.group("title").strip(" ,.-")
            duration_text = match.group("duration")
            break
    if not title or not duration_text:
        return None

    if re.search(r"\bevery\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|day|week|month|year)\b", title, flags=re.IGNORECASE):
        return None
    if re.search(r"\b(?:next|this|coming|last)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", title, flags=re.IGNORECASE):
        return None

    delta = _parse_relative_reminder_duration(duration_text)
    if not delta:
        return None
    due = _relative_reminder_now() + delta
    return {"title": title, "date": due.date().isoformat(), "time": due.strftime("%H:%M")}


#: A past day said WITHOUT a year is next year's only when it is clearly gone (more than this many days ago: "the 3rd of March"
#: said in December). A day gone only just now ("the 3rd of December" said on the 7th) is asked about, never guessed.
_REMINDER_PAST_DAY_ASK_DAYS = 31


def _reminder_day(phrase: str, today) -> tuple[str, str]:
    """(ISO day, "") for a reminder's ordinal day phrase - "the 21st of December", "December the 21st", "21 dec 2027", or "the 21st"
    alone (the next 21st on or after ``today``) - or ("", phrase) when it is a day already gone this year that may or may not
    mean next year (the caller asks), or ("", "") when the words are not a real day (the 31st of June). Pure."""
    import calendar as _calendar
    from datetime import date as _date

    p = re.sub(r"\s+", " ", str(phrase or "").strip().lower()).replace(",", "")
    p = re.sub(r"^the\s+", "", p)
    p = re.sub(r"^([a-z]+)\s+the\s+(?=\d)", r"\1 ", p)          # "december the 21st" -> "december 21st"
    bare = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)", p)
    if bare:
        day = int(bare.group(1))
        if not 1 <= day <= 31:
            return "", ""
        year, month = today.year, today.month
        for _ in range(13):                                         # the next month that HAS that day (the 31st skips June)
            if day <= _calendar.monthrange(year, month)[1] and _date(year, month, day) >= today:
                return _date(year, month, day).isoformat(), ""
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return "", ""
    iso = _parse_explicit_date(p, today)
    try:
        d = _date.fromisoformat(iso) if iso else None
    except ValueError:
        d = None
    yearless = not re.search(r"\b\d{4}\b", p)
    if d is None:
        # A yearless 29th of February said in a year that has none: not "no real day". Read it in the nearest leap years.
        if yearless and re.search(r"\b29(?:st|nd|rd|th)?\b", p) and re.search(r"\bfeb(?:ruary)?\b", p):
            before = next((_date(y, 2, 29) for y in range(today.year, today.year - 5, -1) if _calendar.isleap(y) and _date(y, 2, 29) < today), None)
            if before is not None and (today - before).days <= _REMINDER_PAST_DAY_ASK_DAYS:
                return "", str(phrase).strip()                       # it has only just gone: asked about
            ahead = next((_date(y, 2, 29) for y in range(today.year, today.year + 9) if _calendar.isleap(y) and _date(y, 2, 29) >= today), None)
            return (ahead.isoformat(), "") if ahead else ("", "")
        return "", ""
    if not yearless:
        return d.isoformat(), ""

    def _same_day(year: int):
        try:
            return d.replace(year=year)
        except ValueError:                                          # the 29th of February in a year that has none
            return None

    # The most recent time this day came round, in this year or the last. Gone by only a few days: it may mean that one or
    # the next, so it is asked about, never set. That holds ACROSS a year's end too: "the 31st of December" said on the 2nd of
    # January is two days gone, not a reminder for next December (review 2026-12-08).
    last = d if d < today else _same_day(d.year - 1)
    if last is not None and 0 < (today - last).days <= _REMINDER_PAST_DAY_ASK_DAYS:
        return "", str(phrase).strip()
    if d >= today:
        return d.isoformat(), ""
    nxt = next((c for c in (_same_day(d.year + k) for k in range(1, 9)) if c is not None), None)     # (a leap day skips to the next leap year)
    return (nxt.isoformat(), "") if nxt else ("", str(phrase).strip())


def _spoken_day_words(phrase: str) -> str:
    """'the 3rd of december' -> '3rd of December' for a reply: the day as the member said it, month capitalised."""
    months = {"january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
              "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}
    words = re.sub(r"^(?:on\s+)?(?:the\s+)?", "", re.sub(r"\s+", " ", str(phrase or "").strip()), flags=re.IGNORECASE)
    return " ".join(w.capitalize() if w.lower() in months else w for w in words.split(" "))


#: The household clock time a spoken part of day means for a reminder (owner decision 2026-12-13). Local time, 24-hour HH:MM.
PART_OF_DAY_TIMES = {"morning": "08:00", "afternoon": "15:00", "evening": "18:00", "night": "20:00"}
_DAY_WORDS = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"
# The ONLY shapes read here: "<title> [on] <weekday|today|tomorrow> <part of day>", "<title> tonight", "<title> this
# <morning|afternoon|evening>". Everything else keeps the path it had (the NLU filler).
_PART_OF_DAY_AFTER_DAY_RE = re.compile(
    rf"^(?P<title>.+?)\s+(?:on\s+)?(?P<day>{_DAY_WORDS}|today|tomorrow)\s+(?P<pod>morning|afternoon|evening|night)$", re.IGNORECASE)
_PART_OF_DAY_TODAY_RE = re.compile(
    r"^(?P<title>.+?)\s+(?:tonight|this\s+(?P<pod>morning|afternoon|evening))$", re.IGNORECASE)
# ... and only when the title before it says nothing about WHEN: no number at all ("21:00", "9 o'clock", "at 9pm"), no other
# day or part of day, no day modifier ("next", "this", "last", "every", "the following"). Any of these means the sentence
# says more about time than a closing part of day, and that is not this parser's to read.
_TITLE_SAYS_WHEN_RE = re.compile(
    rf"\d|\b(?:{_DAY_WORDS}|today|tomorrow|tonight|yesterday|morning|afternoon|evening|night|noon|midday|midnight|next|this|last|"
    r"every|each|following|coming|o'?clock|am|pm|a\.m\.?|p\.m\.?|half|quarter|past|weeks?|months?|years?|days?|hours?|"
    r"min(?:ute)?s?|weekend|weekday|fortnight|daily|weekly|monthly|zero|oh|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|hundred|"
    r"couple|few)\b", re.IGNORECASE)


def _split_part_of_day(body: str) -> tuple[str, str]:
    """(words without the closing part of day, its HH:MM) - or (body, "") when the words are not exactly one of the shapes
    above with a title that says nothing else about when."""
    m = _PART_OF_DAY_AFTER_DAY_RE.match(body)
    if m and not _TITLE_SAYS_WHEN_RE.search(m.group("title")):
        day = m.group("day")
        # "call mum Thursday night": with the part of day said, the bare weekday is plainly the day ("... on Thursday")
        tail = f"on {day}" if day.lower() not in ("today", "tomorrow") else day
        return f"{m.group('title')} {tail}", PART_OF_DAY_TIMES[m.group("pod").lower()]
    m = _PART_OF_DAY_TODAY_RE.match(body)
    if m and not _TITLE_SAYS_WHEN_RE.search(m.group("title")):
        return m.group("title") + " today", PART_OF_DAY_TIMES[(m.group("pod") or "night").lower()]
    return body, ""


def _extract_simple_reminder_slots(text: str, today=None) -> Optional[dict]:
    """Fast slots for common reminder phrases, including bounded relative durations.

    Recurring, modified-weekday, named-time, and other complex phrases fall back to NLU. A day named by its ordinal ("on the 21st
    of December", "on December the 21st", "on the 21st") is read here and taken out of the title; a day of this year already
    gone by only a few days comes back as ``date_unclear`` (the words said) and no ``date``, so the executor asks instead of
    setting it. ``today`` is the household date (ZOE_TIMEZONE, the clock the store refuses a past day by) unless a caller passes
    one: never the box's own date, which on a host in another zone is a day behind or ahead for hours every day.
    """

    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return None
    if today is None:
        from proactive.triggers.reminder_scan import zoe_now

        today = zoe_now().date()
    relative_slots = _extract_relative_reminder_slots(raw)
    if relative_slots:
        return relative_slots

    patterns = [
        r"^remind me (?:to|about)\s+(.+)$",
        r"^remember to\s+(.+)$",
        r"^set a reminder (?:to|for|about)\s+(.+)$",
        r"^reminder (?:to|for|about)\s+(.+)$",
        r"^(?:add|create|make|schedule)\s+(?:a |an )?reminder\s+(?:to|for|about)?\s*(.+)$",
    ]
    body = ""
    for pattern in patterns:
        m = re.match(pattern, raw, flags=re.IGNORECASE)
        if m:
            body = m.group(1).strip()
            break
    if not body:
        return None
    # A part of day closing the words ("on Thursday night", "tomorrow morning", "tonight", "this evening") is a time of day.
    # It is read here, only when it trails a day word, and only when no clock time is said (a clock time stays with the
    # parsers below). Anything else naming a part of day ("in the morning") still goes to the NLU filler, as before.
    body, part_of_day_time = _split_part_of_day(body)
    if re.search(r"\bin\s+\d+\s+(?:min(?:ute)?s?|hours?|days?|weeks?)\b", body, flags=re.IGNORECASE):
        return None
    if re.search(
        r"\bin\s+(?:(?:a\s+few|a\s+couple(?:\s+of)?|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:min(?:ute)?s?|hours?|days?|weeks?)|an?\s+(?:min(?:ute)?|hour|day|week)|half\s+an\s+hour)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        r"\b(?:next|this|coming|last)\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        r"\bevery\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|day|week|month|year)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        r"\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)$",
        body,
        flags=re.IGNORECASE,
    ) and not re.search(
        r"\son\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)$",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        r"\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        r"\b(?:noon|midnight|morning|afternoon|evening|(?:to)?night|bedtime|lunchtime|dinnertime)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(r"\bat\s+\d{1,4}(?::\d{2})?\b(?!\s*(?:am|pm))", body, flags=re.IGNORECASE):
        return None
    if re.match(
        r"^(?:today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        body,
        flags=re.IGNORECASE,
    ):
        return None
    if re.search(
        # (an ORDINAL day - "on the 15th" - is read by _pop_date below; a bare number "on 15" still goes to the NLU filler)
        r"\bon\s+(?:the\s+)?(?:\d{1,2}|(?:my|your|his|her|their)\s+birthday|new\s+year'?s?|christmas|easter|thanksgiving)$",
        body,
        flags=re.IGNORECASE,
    ):
        return None

    def _pop_time(value: str) -> tuple[str, str]:
        value = value.strip()
        time_patterns = [
            r"\s+at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm))$",
            r"\s+(\d{1,2}(?::\d{2})\s*(?:am|pm)|\d{1,2}\s*(?:am|pm))$",
        ]
        for pattern in time_patterns:
            m = re.search(pattern, value, flags=re.IGNORECASE)
            if not m:
                continue
            parsed = _parse_time(m.group(1))
            if parsed:
                return value[:m.start()].strip(), parsed
        return value, ""

    def _pop_date(value: str) -> tuple[str, str]:
        value = value.strip()
        day_names = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"
        month_names = (
            "january|february|march|april|may|june|july|august|september|october|november|december|"
            "jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec"
        )
        # (pattern, by_ordinal): an ordinal-day phrase is read by _reminder_day (the next such day; a day just gone is asked about)
        date_patterns = [
            (rf"\s+on\s+(today|tomorrow|{day_names})$", False),
            (r"\s+(today|tomorrow)$", False),
            # ORDINAL days only (the suffix is REQUIRED): "December the 21st", "the 21st of December", "21st December 2027", "the 21st".
            (rf"\s+on\s+((?:{month_names})\s+(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)(?:,?\s+\d{{4}})?)$", True),
            (rf"\s+on\s+((?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)\s+(?:of\s+)?(?:{month_names})(?:,?\s+\d{{4}})?)$", True),
            (r"\s+on\s+((?:the\s+)?\d{1,2}(?:st|nd|rd|th))$", True),
            # A PLAIN month date ("December 3", "3 December") keeps main's reading exactly: this year's date, and the executor
            # refuses a past one. The two patterns below are main's own (review 2026-12-08: the new rule must not reach them).
            (rf"\s+on\s+((?:{month_names})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:\s+\d{{4}})?)$", False),
            (rf"\s+on\s+(\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{month_names})(?:\s+\d{{4}})?)$", False),
            (r"\s+on\s+(\d{4}-\d{2}-\d{2})$", False),
            (r"\s+on\s+(\d{1,2}[/.\-]\d{1,2}(?:[/.\-]\d{2,4})?)$", False),
        ]
        for pattern, by_ordinal in date_patterns:
            m = re.search(pattern, value, flags=re.IGNORECASE)
            if not m:
                continue
            if by_ordinal:
                parsed, unclear = _reminder_day(m.group(1), today)
                if parsed or unclear:
                    return value[:m.start()].strip(), parsed or ("?" + unclear)
                raise ValueError("not a day")       # matched words that are no real day: never left in the title, never "today"
            parsed = _parse_date(m.group(1), today=today)
            if parsed:
                return value[:m.start()].strip(), parsed
        return value, ""

    try:
        body, date = _pop_date(body)
        body, time_value = _pop_time(body)
        if not date:
            body, date = _pop_date(body)
    except ValueError:
        return None

    title = re.sub(r"\s+", " ", body).strip(" ,.-")
    title = re.sub(r"^(?:to|for|about)\s+", "", title, flags=re.IGNORECASE).strip()
    if not title:
        return None
    time_value = time_value or part_of_day_time

    if date.startswith("?"):          # a day this year already gone by a few days: asked about, no date set (see _reminder_day)
        slots = {"title": title, "date_unclear": date[1:]}
    else:
        slots = {"title": title, "date": date or _parse_date("today", today=today) or ""}
    if time_value:
        slots["time"] = time_value
    return slots


# ── Off-panel pending-contact offer replies (QA review F5) ────────────────────
#
# After Zoe voices "Would you like me to add Caitlin as a contact?", a Telegram
# (or any off-panel) user answers in plain text — there is no confirm card. A
# short affirmative next turn must resolve the surfaced offer via the sanctioned
# pending_suggestions.execute_suggestion path; a short refusal must dismiss it.
# Guarded three ways: the feature flag, the message SHAPE (short reply built
# only from yes/no words + fillers + the offered name), and the existence of an
# offer that has actually been surfaced in a prompt (turns_elapsed >= 1) — a
# bare "yes" with no live offer falls through to normal routing untouched.

_OFFER_AFFIRM_FIRST = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "alright", "absolutely",
    "definitely", "please", "go", "do", "add", "save",
})
_OFFER_DECLINE_FIRST = frozenset({"no", "nah", "nope", "dont", "don't", "not"})
_OFFER_REPLY_FILLER = frozenset({
    "yes", "yeah", "yep", "sure", "ok", "okay", "please", "add", "save", "her",
    "him", "them", "it", "that", "do", "go", "ahead", "as", "a", "my", "the",
    "contact", "contacts", "to", "thanks", "thank", "you", "zoe", "course",
    "of", "definitely", "absolutely", "no", "nah", "nope", "dont", "don't",
    "not", "need", "worry", "now", "right", "maybe", "later", "for",
})
_OFFER_REPLY_MAX_TOKENS = 8
_OFFER_REPLY_PUNCT_RE = re.compile(r"^[.,!?]+|[.,!?'’]+$")


def _offer_reply_tokens(text: str) -> list[str]:
    """Lowercase, punctuation-stripped tokens of a candidate offer reply, or []
    when the message is too long / empty to be one."""
    raw = (text or "").strip().lower().split()
    if not raw or len(raw) > _OFFER_REPLY_MAX_TOKENS:
        return []
    tokens = [_OFFER_REPLY_PUNCT_RE.sub("", t) for t in raw]
    return [t for t in tokens if t]


def _offer_reply_kind(text: str, offer_name: str) -> Optional[str]:
    """'accept' / 'dismiss' / None purely from the message shape.

    A reply qualifies only when it is short, opens with a yes/no word, and every
    remaining token is a known filler or a token of the offered person's name —
    so "yes let's book the flight" never hijacks an offer.
    """
    tokens = _offer_reply_tokens(text)
    if not tokens:
        return None
    name_tokens = {t for t in (offer_name or "").lower().split() if t}
    first = tokens[0]
    if first in _OFFER_DECLINE_FIRST:
        kind = "dismiss"
    elif first in _OFFER_AFFIRM_FIRST:
        kind = "accept"
    else:
        return None
    for t in tokens[1:]:
        if t not in _OFFER_REPLY_FILLER and t not in name_tokens:
            return None
    # An affirm opener followed by a negation token ("ok don't", "yes not now")
    # is a refusal, not an accept.
    if kind == "accept" and any(t in ("dont", "don't", "not", "no") for t in tokens[1:]):
        return "dismiss"
    return kind


async def _match_same_person_reply(text: str, user_id: str) -> Optional["Intent"]:
    """A short yes/no to a queued 'is <new name> the same person as <stub>?'
    question - bound only when the previous assistant message ENDS with it."""
    item = _cc.peek_same_person(user_id)
    if item is None:
        return None
    kind = _cc.same_person_reply_kind(_offer_reply_tokens(text))
    if kind is None or not _cc.asked_in_message(
            await _previous_assistant_message(user_id), item["question"]):
        return None
    return Intent("people_same_person_reply", {**{k: v for k, v in item.items() if k != "ts"},
                                               "confirm": kind == "yes"})


async def _previous_assistant_message(user_id: str) -> Optional[str]:
    """The user's most recent assistant message (any session), or None. Used to
    check that a short yes/no really answers a question Zoe just asked. Fail
    closed: any error means 'unknown', which never binds a reply. A caller without an
    account has no conversations of its own across sessions (``user_filters.is_unidentified``:
    the shared guest identity spans other people's), so it reads nothing."""
    try:
        from user_filters import is_unidentified

        if is_unidentified(user_id):
            return None
        from database import get_db_ctx

        async with get_db_ctx() as db:
            cur = await db.execute(
                "SELECT m.content FROM chat_messages m JOIN chat_sessions s ON s.id = m.session_id"
                " WHERE s.user_id = ? AND m.role = 'assistant'"
                " ORDER BY m.created_at DESC LIMIT 1",
                (user_id,),
            )
            row = await cur.fetchone()
        return str(row["content"] if row is not None else "") or None
    except Exception as exc:  # noqa: BLE001
        logger.debug("_previous_assistant_message: lookup failed: %s", type(exc).__name__)
        return None


# --- A reply to Zoe's own pending ACTION offer ("want me to set a reminder for the pickup?" -> "yes please, 2:45") ---
# The reply alone reads as a time question to the fast tiers ("It's 8:54 AM"). Bound only when ALL hold: flag on, the reply is
# a short affirmative carrying a clock time, and Zoe's previous reply (a) is recent (TTL) and (b) ENDED in a reminder offer.
_REMINDER_OFFER_RE = re.compile(r"\b(?:remind\s+you|(?:a|the|that)\s+(?:[\w']+\s+){0,3}reminder|reminder)\b", re.IGNORECASE)
_OFFER_TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?(?![\w:])", re.IGNORECASE)
_OFFER_ACTION_FIRST = _OFFER_AFFIRM_FIRST | {"please"}
# A reply carrying scheduling information the rewrite cannot retain ("sure, tomorrow at 3pm", "every Monday at 9") is NOT bound: the
# rewritten sentence would silently lose the day / recurrence and the reminder extractor would assign today's date.
_OFFER_SCHEDULE_QUAL_RE = re.compile(
    r"\b(?:tomorrow|tonight|today|yesterday|next|every|each|daily|weekly|monthly|yearly|weekdays?|weekends?|mornings?|evenings?|"
    r"mon(?:day)?|tue(?:s|sday)?|wed(?:nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?|in\s+\d+\s+(?:minutes?|mins?|hours?|days?|weeks?)|\d{1,2}(?:st|nd|rd|th)|\d{1,2}/\d{1,2})\b", re.IGNORECASE)
_OFFER_ACTION_MAX_TOKENS = 12
#: the offered action must be CREATING a reminder ("set a reminder", "remind you to ..."), never changing one that exists
_OFFER_CREATE_RE = re.compile(r"\b(?:set|create|add|make|put|schedule|remind\s+you)\b", re.IGNORECASE)
_OFFER_NON_CREATE_RE = re.compile(
    r"\b(?:move|change|cancel|delete|remove|update|reschedule|edit|snooze|push|postpone|clear|dismiss|turn\s+off|switch\s+off|"
    r"stop|undo|rename|shift|bring\s+forward)\b", re.IGNORECASE)
#: a negator right before a clock time ("not 3pm", "not at 3", "never before 9"): the time is the one being refused
_OFFER_NEGATED_TIME_RE = re.compile(
    r"\b(?:not|never|except|isn'?t|won'?t|can'?t|nothing)\s+(?:(?:at|around|by|for|before|after|until|till)\s+)?\d", re.IGNORECASE)
_OFFER_PURPOSE_WORDS = frozenset({"so", "because", "cause", "cuz", "coz"})
#: the words an acceptance may carry besides the clock time: anything else is a different request
_OFFER_ACCEPT_FILLER = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "please", "pls", "do", "it", "that", "go", "ahead", "at", "for", "around", "by",
    "make", "set", "then", "thanks", "thank", "you", "and", "the", "a", "perfect", "great", "good", "fine", "works", "sounds",
    "like", "lets", "let's", "sweet", "cool", "right", "exactly", "absolutely", "of", "course", "that's", "thats", "reminder"})
_OFFER_QUESTION_WORDS = frozenset({"what", "what's", "whats", "when", "where", "who", "why", "how", "which"})


def offer_followup_binding_enabled() -> bool:
    from typed_env import flag

    return bool(flag("ZOE_OFFER_FOLLOWUP_BINDING"))


def _offer_followup_ttl_s() -> float:
    from typed_env import flag

    return max(30.0, float(flag("ZOE_OFFER_FOLLOWUP_TTL_S")))


def _reminder_offer_title(previous: str) -> tuple[str, str]:
    """(connector, title) read from Zoe's offer text; falls back to a neutral 'about that'."""
    m = re.search(r"\bremind\s+you\s+(to|about|of)\s+(?:the\s+|your\s+)?(.+?)\s*(?:[?!]|\.(?=\s|$)|\bat\s+\d|\bso\b|$)", previous, re.IGNORECASE)
    if m:   # "Want me to remind you to call the dentist?" -> the task is "call the dentist"
        return ("to" if m.group(1).lower() == "to" else "about"), m.group(2).strip()
    m = re.search(r"reminder\s+(for|to|about)\s+(?:the\s+|your\s+)?(.+?)\s*(?:[?!]|\.(?=\s|$)|\bat\s+\d|\bso\b|$)", previous, re.IGNORECASE)
    if m:
        conn = "to" if m.group(1).lower() == "to" else "about"
        return conn, m.group(2).strip()
    m = re.search(r"\b(?:a|the)\s+([a-z' ]{2,30}?)\s+reminder\b", previous, re.IGNORECASE)
    if m and m.group(1).strip().lower() not in {"quick", "simple", "gentle", "little"}:
        return "about", m.group(1).strip()
    return "about", "that"


def bind_reminder_offer_reply(text: str, previous: Optional[str], age_s: Optional[float]) -> Optional[str]:
    """Pure core: the rewritten 'remind me ...' sentence when ``text`` answers a pending reminder offer, else None.
    ``previous`` is Zoe's last reply, ``age_s`` its age in seconds (unknown -> never binds)."""
    if not previous or age_s is None or age_s > _offer_followup_ttl_s() or age_s < 0:
        return None
    tokens = [t for t in (text or "").strip().lower().split() if t]
    if not tokens or len(tokens) > _OFFER_ACTION_MAX_TOKENS:
        return None
    try:
        import distress_handoff

        if distress_handoff.detect(text).tier != "none":
            return None   # a purpose clause must never hide a crisis: the distress tier owns the turn
    except Exception:  # noqa: BLE001 - cannot rule distress out: do not bind
        return None
    if _OFFER_REPLY_PUNCT_RE.sub("", tokens[0]) not in _OFFER_ACTION_FIRST:
        return None
    if any(_OFFER_REPLY_PUNCT_RE.sub("", t) in ("no", "nope", "dont", "don't") for t in tokens[1:]):
        return None
    if _OFFER_NEGATED_TIME_RE.search(" ".join(tokens[1:])):
        return None  # "sure, not 3pm" rejects the very time it names: the brain, which has the conversation, handles it
    if "?" in text or any(_OFFER_REPLY_PUNCT_RE.sub("", t) in _OFFER_QUESTION_WORDS for t in tokens[1:]):
        return None  # "yes, what time is it at 2:45?" is a question, not a slot
    if _OFFER_SCHEDULE_QUAL_RE.search(" ".join(tokens[1:])):
        return None  # a day / recurrence the rewrite would drop: let the brain, which has the conversation, act on it
    reply_times = [t for t in _OFFER_TIME_RE.finditer(" ".join(tokens[1:])) if t.group(2) or t.group(3)]
    if len(reply_times) > 1:
        return None  # "3pm is too early, 4pm please": competing clock times - a correction is the brain's, never the first match
    m = reply_times[0] if reply_times else None
    if m is None:
        return None  # a bare number is not a clock time
    # an ACCEPTANCE plus a time slot, nothing else: "add a reminder to call the dentist at 3pm" is a new command that merely opens
    # with an affirmative word, and rewriting it onto the pending offer would replace the task the person asked for
    _rest = " ".join(tokens[1:])
    _rest = (_rest[:m.start()] + " " + _rest[m.end():]) if _rest else _rest
    _words: list = []
    for _t in _rest.split():
        _w = _OFFER_REPLY_PUNCT_RE.sub("", _t)
        if _w in _OFFER_PURPOSE_WORDS:
            break            # "..., so i'm not late": the purpose clause says why, it is not another request
        if _w:
            _words.append(_w)
    _leftover = [w for w in _words if w not in _OFFER_ACCEPT_FILLER]
    if _leftover:
        return None
    hour, minute, mer = int(m.group(1)), m.group(2), (m.group(3) or "").replace(".", "").lower()
    if hour > 12 or (minute and int(minute) > 59) or (hour == 0 and not mer):
        return None
    try:
        from conversation_cues import ends_with_offer

        sentences = [x for x in re.split(r"(?<=[.!?])\s+", previous.strip()) if x.strip()]
        # BOTH cues are judged on the SAME final sentence: "Want me to play music? I set a reminder for pickup." has an offer (music)
        # and a reminder (already done) but no pending reminder offer
        if not sentences or not (ends_with_offer(sentences[-1]) and _REMINDER_OFFER_RE.search(sentences[-1])):
            return None
        if re.search(r"\bat\s+\d", sentences[-1], re.IGNORECASE):
            return None  # "meet at 10 Downing Street" / "look at 3 invoices": a number after "at" cannot be told from a time, and a
            #            title cut there would lose the place or the quantity - the brain, which has the conversation, handles it
        if _OFFER_NON_CREATE_RE.search(sentences[-1]) or not _OFFER_CREATE_RE.search(sentences[-1]):
            return None  # an offer to MOVE / cancel / change a reminder is not one to create it: the brain acts on what was accepted
        if _OFFER_SCHEDULE_QUAL_RE.search(sentences[-1]) or any(t.group(2) or t.group(3) for t in _OFFER_TIME_RE.finditer(sentences[-1])):
            return None  # the offer itself carries a day / recurrence / clock time the rewrite would drop or contradict
    except Exception:  # noqa: BLE001
        return None
    if not mer and 1 <= hour <= 6:
        mer = "pm"  # "2:45" to a pickup offer means the afternoon
    when = f"{hour}:{minute}" if minute else str(hour)
    conn, title = _reminder_offer_title(sentences[-1])     # the SAME final offer sentence that passed the checks above
    if title == "that":
        return None   # the accepted task cannot be recovered: never create a reminder without it; the brain, which has the talk, acts
    return f"remind me {conn} {title} at {when}{(' ' + mer) if mer else ''}"


@_conv_handle.accessor
async def _previous_assistant_turn(user_id: str, current_text: str = "",
                                   session_id: Optional[str] = None) -> tuple[Optional[str], Optional[float]]:
    """(content, age in seconds) of Zoe's reply ONLY when it is the message immediately before this turn; (None, None) when
    unknown or when a user turn intervened (fail closed). The current turn may already be saved: it is skipped once. A caller
    without an account reads only THIS conversation (``session_id``, which the chat route has bound to its own sitting), never
    the shared guest identity's other sessions."""
    try:
        from user_filters import is_unidentified

        if is_unidentified(user_id) and not session_id:
            return None, None
        import conversation_handle as _conv

        if session_id and not _conv.is_verified(session_id, "intent_router._previous_assistant_turn"):
            return None, None          # a conversation is read only by its verified handle
        from datetime import datetime, timezone

        from database import get_db_ctx

        async with get_db_ctx() as db:
            # With a session id the lookup is THIS conversation's: a reply in one session never binds to an offer made in another, and
            # activity elsewhere cannot hide the genuine pending offer.
            cur = await db.execute(
                "SELECT m.role, m.content, m.created_at FROM chat_messages m JOIN chat_sessions s ON s.id = m.session_id"
                " WHERE s.user_id = ?" + (" AND m.session_id = ?" if session_id else "") + " ORDER BY m.created_at DESC LIMIT 2",
                (user_id, session_id) if session_id else (user_id,),
            )
            rows = list(await cur.fetchall())
        if rows and rows[0]["role"] == "user" and str(rows[0]["content"] or "").strip() == (current_text or "").strip():
            rows = rows[1:]
        if not rows or rows[0]["role"] != "assistant":
            return None, None
        ts = rows[0]["created_at"]
        if not isinstance(ts, datetime):
            raw_ts = re.sub(r"([+-]\d{2})$", r"\1:00", str(ts).strip().replace(" ", "T", 1))  # PG "+08" -> "+08:00" (py<3.11)
            ts = datetime.fromisoformat(raw_ts)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return str(rows[0]["content"] or "") or None, (datetime.now(timezone.utc) - ts).total_seconds()
    except Exception as exc:  # noqa: BLE001
        logger.debug("_previous_assistant_turn: lookup failed: %s", type(exc).__name__)
        return None, None


async def reminder_offer_reply_text(text: str, user_id: str, previous: Optional[str] = None,
                                    age_s: Optional[float] = None, session_id: Optional[str] = None) -> Optional[str]:
    """Flag-gated, cheap-shape-first wrapper: the rewritten reminder sentence, or None. Callers that already hold Zoe's last
    reply (the voice session) pass ``previous``/``age_s``; otherwise the stored transcript is read."""
    if not offer_followup_binding_enabled():
        return None
    tokens = [t for t in (text or "").strip().lower().split() if t]
    if not tokens or len(tokens) > _OFFER_ACTION_MAX_TOKENS or \
            _OFFER_REPLY_PUNCT_RE.sub("", tokens[0]) not in _OFFER_ACTION_FIRST:
        return None
    if previous is None:
        previous, age_s = await _previous_assistant_turn(user_id, text, session_id)
    return bind_reminder_offer_reply(text, previous, age_s)


async def ack_answers_offer(intent: "Intent", user_id: str, previous: Optional[str] = None) -> bool:
    """True when ``intent`` is the canned "ok / sounds good" acknowledgement (or a bare "nah") AND Zoe's previous reply ENDED
    in an offer (``conversation_cues.ends_with_offer``, lexicon data) or any question (a trailing "?"). Only the ``ack`` kind: "thanks" after an offer is a polite no.
    The cheap checks come first, so every other turn pays nothing; an unknown previous reply never binds (fail closed).
    ``previous`` is the caller's own copy of Zoe's last reply (a lane that does not persist its turns, like the voice
    WebSocket); without it the stored transcript is read."""
    if intent.name != "acknowledgement" or (intent.slots or {}).get("kind") != "ack":
        return False
    try:
        from conversation_cues import ends_with_offer

        prev = previous if previous is not None else (await _previous_assistant_message(user_id) or "")
        # An offer, or any QUESTION of hers still hanging ("k" / "nah" answer it): the brain reads the short reply against it.
        return ends_with_offer(prev) or prev.rstrip().endswith("?")
    except Exception as exc:  # noqa: BLE001 - never let the offer check break routing
        logger.debug("ack_answers_offer: check failed: %s", type(exc).__name__)
        return False


async def _match_pending_offer_reply(text: str, user_id: str) -> Optional["Intent"]:
    """Map a short yes/no turn onto the SURFACED contact offer it answers.

    Binding rule: when the reply names a person ("yes add Caitlin"), it binds to
    the unique surfaced offer whose name matches; a bare reply ("yes") binds to
    the OLDEST surfaced offer — the one the for-prompt fold told the brain to
    ask FIRST — never the newest. A name matching zero or multiple offers falls
    through to normal routing instead of guessing.
    """
    # Cheap shape pre-check (opener word only) before any flag/DB work.
    tokens = _offer_reply_tokens(text)
    batch = _cc.offer_batch_enabled()  # ZOE_CONTACT_OFFER_BATCH (default OFF)
    first_ok = _OFFER_AFFIRM_FIRST | _OFFER_DECLINE_FIRST
    if batch:
        first_ok = first_ok | _cc.BATCH_FIRST_EXTRA
    if not tokens or tokens[0] not in first_ok:
        return None
    try:
        from pending_suggestions import (
            person_suggestions_enabled,
            surfaced_person_offers,
        )
        if not person_suggestions_enabled():
            return None
        offers = await surfaced_person_offers(user_id)
    except Exception as exc:
        logger.debug("_match_pending_offer_reply: lookup failed: %s", _exc_tag(exc))
        return None
    offers = [o for o in offers if o.get("id")]
    if not offers:
        return None
    if batch:
        # The brain asked ONE enumerated question for the whole ASKED set, so a
        # plain yes / "all of them" / "add his whole family" answers all of it,
        # "just X" answers one, and a no drops the set. "Surfaced" only means an
        # offer was injected into a prompt, so a reply binds ONLY when (1) the
        # question was recorded for this set and (2) the previous assistant
        # message really ends with it; otherwise the yes/no was for something
        # else and normal routing (the brain) gets it.
        asked = _cc.get_asked(user_id)
        if not asked:
            return None
        offers = [o for o in offers if str(o.get("id")) in asked["ids"]]
        if not offers or not _cc.asked_in_message(
                await _previous_assistant_message(user_id), asked["question"]):
            return None
        scoped = _cc.batch_reply_scope(
            tokens, offers, _OFFER_AFFIRM_FIRST, _OFFER_DECLINE_FIRST, _OFFER_REPLY_FILLER)
        if scoped is not None:
            _cc.clear_asked(user_id)  # the question is answered; never bind it twice
            kind, acted, dropped = scoped
            return Intent(
                "pending_offer_accept" if kind == "accept" else "pending_offer_dismiss",
                {
                    "suggestion_id": acted[0]["id"],
                    "name": acted[0].get("name") or "",
                    "relationship": acted[0].get("relationship") or "",
                    "suggestion_ids": [o["id"] for o in acted],
                    "names": [o.get("name") or "" for o in acted],
                    "dismiss_ids": [o["id"] for o in dropped],
                    "dismiss_names": [o.get("name") or "" for o in dropped],
                },
            )
        return None  # batch on: a reply the enumerated question does not cleanly answer goes to the brain
    # A reply that carries a name token binds to that offer, if unambiguous.
    token_set = set(tokens[1:])
    named = [
        o for o in offers
        if token_set & {t for t in str(o.get("name") or "").lower().split() if t}
    ]
    if len(named) > 1:
        return None  # ambiguous — let the brain sort it out
    # A bare reply binds to the offer most recently VOICED (cooldown rotation means
    # that is not always the oldest surfaced row); no record -> the oldest.
    import contact_offer_policy as _cop

    _last = _cop.last_offered_id(user_id)
    _voiced = next((o for o in offers if str(o.get("id")) == _last), None) if _last else None
    offer = named[0] if named else (_voiced or offers[0])
    kind = _offer_reply_kind(text, offer.get("name") or "")
    if kind is None:
        return None
    # A bare "ok" is an answer only to a question just asked: Zoe's previous reply must be the offer for THIS person (QA round 5:
    # an "ok" to something unrelated created a contact, five turns after "no contacts pls"). Unknown previous reply = no bind.
    _prev = (await _previous_assistant_message(user_id) or "").lower()
    if "contact" not in _prev or not any(p in _prev for p in str(offer.get("name") or "").lower().split() if len(p) > 1):
        return None
    return Intent(
        "pending_offer_accept" if kind == "accept" else "pending_offer_dismiss",
        {
            "suggestion_id": offer["id"],
            "name": offer.get("name") or "",
            "relationship": offer.get("relationship") or "",
        },
    )


async def detect_and_extract_intent(
    text: str,
    user_id: str = "guest",  # fail-open to least-privilege, not admin (#1021/#1032 posture)
    context: "Optional[ConversationContext]" = None,
    session_id: Optional[str] = None,
) -> Optional["Intent"]:
    """``_detect_and_extract_intent`` (below), with the conversation carried on the intent it returns (``Intent.conversation``
    = ``session_id``) and "cancel that" bound to the reminder THIS conversation just made.

    The binding does not depend on the caller keeping a ``ConversationContext``: the non-streaming chat route keeps none, so
    there "cancel that" went to the brain, which has no way to cancel. When the caller names its conversation, the whole
    utterance is an affirmative cancel of "that" (``conversation_context._CANCEL_THAT_RE``) and this conversation holds a
    just-set reminder, the turn IS ``reminder_cancel``. Any other intent detected in the conversation ends the binding (what
    "that" means has moved on); a turn that matches no intent leaves it, as the context's own two minutes always did."""
    conversation = str(session_id or "")
    intent: Optional[Intent] = None
    _said = _REMINDER_CORRECTION_RE.match(str(text or "").strip())
    if _said is not None and flag("ZOE_REMINDER_CORRECTION"):      # "No, four": the reminder just set is edited (flag off: main's)
        import reminder_correction

        intent = await reminder_correction.bind(_said, user_id, context, conversation)
        if intent is not None:
            intent.conversation = conversation or intent.conversation
            return intent
    if _conversation_spoke_of_a_reminder(user_id, conversation):
        from conversation_context import _CANCEL_THAT_RE

        if _CANCEL_THAT_RE.match(str(text or "").strip().lower()):
            intent = Intent("reminder_cancel", {"title": "", "after": "reminder_create"})
    if intent is None:
        intent = await _detect_and_extract_intent(text, user_id, context=context, session_id=session_id)
        if intent is not None and intent.name == "reminder_create" and context is not None:
            context.reminder_by = user_id      # whose reminder this context is about (a plain store; no flag read, no call)
        return in_conversation(intent, user_id, conversation)
    if conversation:
        intent.conversation = conversation
    return intent


def in_conversation(intent: Optional[Intent], user_id: str, session_id: Optional[str]) -> Optional[Intent]:
    """Put a newly found intent into its conversation: it carries the conversation's id (``Intent.conversation``), and any
    intent other than a reminder create / cancel ENDS the "cancel that" binding ("that" is no longer the reminder); a new
    reminder create unbinds the EARLIER reminder at once (the binding to the new one is made when it exists). The ONE
    rule for every way an intent is found in a conversation: the detector above, and the chat route's short-utterance
    classifier (which finds intents the detector missed). Without the second, "remind me ..., set a timer, cancel that"
    deleted the reminder and left the timer running."""
    conversation = str(session_id or "")
    if intent is None or not conversation:
        return intent
    if intent.name == "reminder_create":
        # A NEW create is being asked for here: "that" is no longer the reminder made earlier in this conversation, whatever
        # happens to this request next (it may come back as a form to fill in, be refused, or fail, and never reach the
        # executor). The conversation is still about a reminder, so the note stays with NO id: a "cancel that" before the new
        # one exists is told there is nothing to cancel. The executor files the new reminder's id when it has made it.
        if _conversation_spoke_of_a_reminder(user_id, conversation):
            _note_reminder_just_set(user_id, "", "", conversation)
    elif intent.name not in ("reminder_cancel", "reminder_correct"):      # (a correction is about "that" reminder: kept)
        _forget_reminder_just_set(user_id, "", conversation)
    intent.conversation = conversation
    return intent


async def _detect_and_extract_intent(
    text: str,
    user_id: str = "guest",  # fail-open to least-privilege, not admin (#1021/#1032 posture)
    context: "Optional[ConversationContext]" = None,
    session_id: Optional[str] = None,
) -> Optional["Intent"]:
    """
    Async wrapper around detect_intent that populates structured slots for create
    intents via the local LLM (nlu_extractor).

    For query/compute intents (time_query, weather, calendar_show, etc.) that
    already carry structured slots, the intent is returned immediately with no
    LLM call.

    For create intents that the simplified keyword classifier tagged with
    {"raw": text}, the LLM extracts proper slots (title, date, time, …) and
    the returned Intent carries those structured values — all downstream
    consumers (the direct executors, form builders, intent_card_data, broadcast
    functions) receive the same slot shape as before.

    Returns None when no intent matched OR when LLM extraction failed (caller
    should fall through to Zoe Agent).
    """
    def _context_turns() -> str:
        if context and context.is_fresh() and context.last_text:
            return f"previous={context.last_text!r}; previous_intent={context.last_intent}"
        return ""

    shadow_unset = object()

    def _env_enabled(name: str) -> bool:
        return str(os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}

    def _schedule_pi_shadow(
        zoe_intent: Optional["Intent"],
        *,
        route_class: str,
        zoe_latency_ms: float | None,
        pi_result=shadow_unset,
        baseline_kind: str | None = None,
        baseline_comparable: bool | None = None,
        router_latency_ms: float | None = None,
    ) -> None:
        if not _env_enabled("ZOE_PI_INTENT_SHADOW_ENABLED"):
            return

        async def _runner() -> None:
            try:
                from pi_intent_shadow import maybe_record_pi_intent_shadow

                kwargs = {
                    "zoe_intent": zoe_intent.name if zoe_intent else None,
                    "zoe_confidence": zoe_intent.confidence if zoe_intent else None,
                    "zoe_latency_ms": zoe_latency_ms,
                    "route_class": route_class,
                    "baseline_kind": baseline_kind,
                    "baseline_comparable": baseline_comparable,
                    "router_latency_ms": router_latency_ms,
                    "user_id": user_id,
                    "context_turns": _context_turns(),
                }
                if pi_result is not shadow_unset:
                    kwargs["pi_result"] = pi_result
                await maybe_record_pi_intent_shadow(text, **kwargs)
            except Exception as exc:
                logger.debug("detect_and_extract_intent: Pi shadow evidence failed: %s", _exc_tag(exc))
        task = asyncio.create_task(_runner())
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

    def _pi_execution_has_promoted_groups() -> bool:
        if not _env_enabled("ZOE_PI_INTENT_ENABLED"):
            return False
        requested = {
            group.strip()
            for group in str(os.environ.get("ZOE_PI_INTENT_PROMOTED_GROUPS") or "").split(",")
            if group.strip()
        }
        return bool(requested.intersection(LOW_RISK_PI_INTENT_GROUPS))

    async def _try_pi_governor() -> tuple[Optional["Intent"], object | None]:
        if not _pi_execution_has_promoted_groups():
            return None, shadow_unset
        pi_classified = None
        try:
            from pi_intent_classifier import PI_INTENT_EXECUTE_THRESHOLD, classify_with_pi_intent_governor, pi_intent_is_promoted

            pi_classified = await classify_with_pi_intent_governor(text, context_turns=_context_turns())
            if pi_classified and pi_classified.intent and pi_classified.confidence >= PI_INTENT_EXECUTE_THRESHOLD:
                if pi_intent_is_promoted(pi_classified.intent):
                    return Intent(pi_classified.intent, dict(pi_classified.slots), confidence=pi_classified.confidence), pi_classified
                logger.debug(
                    "detect_and_extract_intent: Pi intent %s classified but not promoted for execution",
                    pi_classified.intent,
                )
        except Exception as exc:
            logger.debug("detect_and_extract_intent: Pi/Gemma governor failed: %s", _exc_tag(exc))
        return None, pi_classified

    # Off-panel contact-offer replies FIRST: a bare "yes"/"sure"/"no thanks"
    # after a surfaced "add X as a contact?" offer must resolve that offer, and
    # would otherwise be swallowed by the acknowledgement/greeting intents below.
    # Triple-guarded (flag + shape + a surfaced offer existing); returns None for
    # everything else so normal routing is untouched.
    try:
        _same = await _match_same_person_reply(text, user_id)
        if _same is not None:
            return _same
    except Exception as _same_exc:  # never let the same-person path break routing
        logger.debug("detect_and_extract_intent: same-person match failed: %s", _exc_tag(_same_exc))
    try:
        # a bare yes / no to "Did you also mean <spelling>?" (forget-alias sweep): bound only to the question just asked aloud
        import memory_forget_alias as _mfa
        _alias_reply = await _mfa.match_reply(user_id, text, _previous_assistant_message)
        if _alias_reply is not None:
            return Intent("pending_offer_accept" if _alias_reply[1] else "pending_offer_dismiss",
                          {"suggestion_id": _alias_reply[0], "forget_alias": True})
    except Exception as _alias_exc:  # never let the alias path break routing
        logger.debug("detect_and_extract_intent: forget-alias reply match failed: %s", _exc_tag(_alias_exc))
    try:
        # a bare yes / no to the anticipation offer Zoe just made ("By the way - want a reminder to leave by 7:10?"); off = None, no I/O
        import anticipation as _anticipation
        _ant_reply = await _anticipation.match_reply(user_id, text, _previous_assistant_message)
        if _ant_reply is not None:
            return Intent("pending_offer_accept" if _ant_reply[1] else "pending_offer_dismiss",
                          {"suggestion_id": _ant_reply[0], "anticipation": True})
    except Exception as _ant_exc:  # never let the anticipation path break routing
        logger.debug("detect_and_extract_intent: anticipation reply match failed: %s", type(_ant_exc).__name__)
    try:
        _offer_reply = await _match_pending_offer_reply(text, user_id)
    except Exception as _offer_exc:  # never let the offer path break routing
        logger.debug("detect_and_extract_intent: offer-reply match failed: %s", _exc_tag(_offer_exc))
        _offer_reply = None
    if _offer_reply is not None:
        return _offer_reply

    try:
        _rewritten = await reminder_offer_reply_text(text, user_id, session_id=session_id)
    except Exception as _rem_exc:  # never let the offer path break routing
        logger.debug("detect_and_extract_intent: reminder-offer binding failed: %s", _exc_tag(_rem_exc))
        _rewritten = None
    if _rewritten:
        logger.info("offer_followup: reply %s answers a pending reminder offer", _utt_tag(text or ""))
        text = _rewritten

    started = time.perf_counter()
    intent = detect_intent(text, context=context, user_id=user_id)
    detect_latency_ms = (time.perf_counter() - started) * 1000
    if _CLIMATE_HINT_RE.search(text or ""):
        intent = await _climate_switch_intent(text, intent)
    if intent is not None and await ack_answers_offer(intent, user_id):
        # "Sounds good" to "...how about the history of coffee?" ACCEPTS the offer: the canned "Okay." would swallow it and the
        # offer would never be delivered. No intent -> both lanes fall through to the brain, which has the conversation.
        logger.info("ack_after_offer: acknowledgement %s answers Zoe's last offer -> brain", _utt_tag(text or ""))
        return None
    if intent is None:
        routed_intent, pi_classified = await _try_pi_governor()
        _schedule_pi_shadow(
            None,
            route_class="fallback",
            zoe_latency_ms=detect_latency_ms,
            pi_result=pi_classified if _env_enabled("ZOE_PI_INTENT_ENABLED") else shadow_unset,
            baseline_kind="router_only_not_comparable",
            baseline_comparable=False,
            router_latency_ms=detect_latency_ms,
        )
        return routed_intent
    if intent.slots and "raw" in intent.slots:
        recurrence = None
        if intent.name == "reminder_create":
            # Recurrence is parsed deterministically BEFORE any slot filler: the
            # regex tier and the NLU schema only know one-off dates, so "every
            # weekday at 7" used to be stored as a single reminder. The phrase is
            # removed from the text the fillers see and carried as an RRULE slot.
            from reminder_recurrence import extract_recurrence, find_unsupported_recurrence

            hit = extract_recurrence(intent.slots["raw"])
            if hit:
                recurrence, intent.slots["raw"] = hit
            else:
                unsupported = find_unsupported_recurrence(intent.slots["raw"])
                if unsupported:
                    # Never degrade "every 53 days" / "every hour" to a one-off:
                    # the executor answers honestly and writes nothing.
                    intent.slots = {"unsupported_recurrence": unsupported}
                    return intent
            structured = None
            if _REMINDER_CREATE_TIMES_RE.match(" ".join(str(intent.slots["raw"]).split())) and flag("ZOE_REMINDER_CORRECTION"):
                from reminder_correction import create_slots     # "... at three, no, four": the last time, saved once

                structured = create_slots(intent.slots["raw"])
            structured = structured or _extract_simple_reminder_slots(intent.slots["raw"])
            if structured:
                if recurrence:
                    structured["recurrence"] = recurrence
                intent.slots = structured
                _schedule_pi_shadow(
                    intent,
                    route_class="deterministic",
                    zoe_latency_ms=(time.perf_counter() - started) * 1000,
                    baseline_kind="router",
                    baseline_comparable=True,
                    router_latency_ms=detect_latency_ms,
                )
                return intent
        if intent.name == "calendar_create":
            # Day + time + title are read deterministically when the words carry them ("add a doctor's appointment on
            # Friday at twelve o'clock"): the NLU filler returned no tool_call twice on exactly that sentence (6.8 s of the
            # owner's time, then the brain asked for a title the words already gave - live 2026-10-12).
            simple_cal = _extract_simple_calendar_slots(intent.slots["raw"])
            if simple_cal:
                intent.slots = simple_cal
                _schedule_pi_shadow(
                    intent,
                    route_class="deterministic",
                    zoe_latency_ms=(time.perf_counter() - started) * 1000,
                    baseline_kind="router",
                    baseline_comparable=True,
                    router_latency_ms=detect_latency_ms,
                )
                return intent
        try:
            from nlu_extractor import extract_slots_for_intent  # lazy — avoids circular at load
            structured = await extract_slots_for_intent(intent.name, intent.slots["raw"])
            if structured:
                if recurrence:
                    structured["recurrence"] = recurrence
                if intent.name == "calendar_create":
                    _settle_said_date(structured, intent.slots["raw"])
                intent.slots = structured
                _schedule_pi_shadow(
                    intent,
                    route_class="deterministic",
                    zoe_latency_ms=(time.perf_counter() - started) * 1000,
                    baseline_kind="router",
                    baseline_comparable=True,
                    router_latency_ms=detect_latency_ms,
                )
                return intent
        except Exception as _exc:
            logger.warning(
                "detect_and_extract_intent: nlu_extractor failed intent=%s err=%s",
                intent.name,
                _exc_tag(_exc),
            )
        # Extraction failed — let Pi/Gemma classify the ambiguous utterance once before Zoe Agent fallback.
        extraction_failed_latency_ms = (time.perf_counter() - started) * 1000
        routed_intent, pi_classified = await _try_pi_governor()
        _schedule_pi_shadow(
            None,
            route_class="extraction_failed",
            zoe_latency_ms=extraction_failed_latency_ms,
            pi_result=pi_classified if _env_enabled("ZOE_PI_INTENT_ENABLED") else shadow_unset,
            baseline_kind="router_extraction_failed_not_comparable",
            baseline_comparable=False,
            router_latency_ms=detect_latency_ms,
        )
        return routed_intent
    _schedule_pi_shadow(
        intent,
        route_class="deterministic",
        zoe_latency_ms=detect_latency_ms,
        baseline_kind="router",
        baseline_comparable=True,
        router_latency_ms=detect_latency_ms,
    )
    return intent


def _extract_simple_calendar_slots(text: str) -> Optional[dict]:
    """{"title", "time", "date"?} for a calendar add whose words carry a title and a time ("add a doctor's appointment on
    Friday at twelve o'clock"), via the same parsers the Skybridge fast path uses; None when they do not (the NLU filler
    gets those). A day the words do not name is left out: the executor defaults it to today and says so in the read-back."""
    try:
        import skybridge_service as _sky

        text = str(text or "")
        parsed = _sky._calendar_create_from_text(text, None)
        day, ask = _sky._calendar_create_day(text, None)
        if ask and (parsed or _sky._command_shaped(text, _sky._CREATE_VERBS)):
            # a date was said that is not one real day: asked about here, never handed to the model to guess
            return {"title": parsed[0] if parsed else "", "date_unread": ask}
        if not parsed:
            return None
        title, hhmm, day_offset = parsed
        slots: dict = {"title": title, "time": hhmm}
        if day or day_offset:        # the small hours of "2 tonight" belong to the NEXT date
            from datetime import timedelta as _td

            slots["date"] = ((day or _sky._today()) + _td(days=day_offset)).isoformat()
        return slots
    except Exception as exc:  # noqa: BLE001 - the NLU path still follows
        logger.debug("simple calendar slots unavailable: %s", _exc_tag(exc))
        return None


def _settle_said_date(slots: dict, text: str) -> None:
    """The date in the member's own words decides, not the model's reading of it: a written date replaces the ``date`` slot; one
    that does not exist, or a slot that is no real day, becomes ``date_unread`` (asked about) instead of today."""
    import calendar_when

    said = calendar_when.read(text, _zoe_now().date())
    if said.kind == calendar_when.READ:
        slots["date"] = said.day.isoformat()
    elif said.kind == calendar_when.ASK:
        slots["date_unread"] = said.line
    elif slots.get("date") and not _parse_date(str(slots["date"]), today=_zoe_now().date()):
        slots["date_unread"] = calendar_when.NOT_ONE_DAY


_EXPLICIT_LIST_CMD_RE = re.compile(r"^(?:(?:can|could) you |please )?(?:add|put)\b")


# Words that NAME a list type, matched as whole words inside a spoken list name ("my personal to-do" -> personal).
_LIST_TYPE_WORDS = (
    ("shopping", re.compile(r"\b(?:shopping|grocery|groceries)\b")),
    ("personal", re.compile(r"\b(?:to ?dos?|personal|private|own)\b")),
    ("tasks", re.compile(r"\btasks?\b")),
    ("work", re.compile(r"\bwork\b")),
    ("bucket", re.compile(r"\bbucket\b")),
)
_LIST_NAME_LEAD_RE = re.compile(r"^(?:(?:the|my|our)(?:\s+|$))+")
# A spoken name that IS a type word ("shopping", "to do") - anything longer may also be the exact name of an existing list.
_BARE_TYPE_NAMES = frozenset({"shopping", "grocery", "groceries", "todo", "todos", "to do", "to dos", "personal", "tasks",
                              "task", "work", "bucket"})


def _list_target(raw: str) -> tuple[str, str]:
    """``(list_type, list_name)`` for a spoken list name - exactly one is set. A name that clearly names ONE type ("shopping",
    "personal to-do", "my tasks") gives that type; anything else ("pharmacy", "work shopping", "christmas") is a NAMED list
    the executor must find among the member's own / household lists by name - never a silent default to the household
    shopping list (QA 2026-11-06: "my personal to-do list" landed on the shared shopping list)."""
    name = " ".join(str(raw or "").lower().replace("-", " ").split())
    name = _LIST_NAME_LEAD_RE.sub("", name).strip()
    if name.endswith(" list"):
        name = name[: -len(" list")].strip()
    if not name:
        return "shopping", ""        # a bare "the list" / "my list": the household list, as before
    found = {lt for lt, rx in _LIST_TYPE_WORDS if rx.search(name)}
    if found and found <= {"personal", "tasks"}:
        return ("tasks" if found == {"tasks"} else "personal"), ""
    if len(found) == 1:
        return found.pop(), ""
    return "", name


def _normalize_list(raw: str) -> str:
    """The list TYPE a spoken name means, or "" when it names no single type (a named list - see :func:`_list_target`)."""
    return _list_target(raw)[0]


def _list_slots(raw: str) -> dict:
    """Intent slots for a spoken list name. ``list_phrase`` carries a typed name that is more than a type word ("christmas
    shopping", "personal to do") so the executor can prefer an existing list of exactly that name first."""
    lt, name = _list_target(raw)
    if not lt:
        return {"list_type": "", "list_name": name}
    phrase = _LIST_NAME_LEAD_RE.sub("", " ".join(str(raw or "").lower().replace("-", " ").split())).strip()
    phrase = phrase[: -len(" list")].strip() if phrase.endswith(" list") else phrase
    return {"list_type": lt, "list_phrase": phrase} if phrase and phrase not in _BARE_TYPE_NAMES else {"list_type": lt}


_TASK_KEYWORDS = {
    "call", "email", "message", "buy ticket", "book", "pay", "bill",
    "task", "todo", "work", "project", "report", "review", "fix",
    "appointment", "meeting", "dentist", "doctor",
}


_GENERIC_LIST_NAMES = frozenset({"", "the", "my", "our", "a", "this", "that", "your"})


def _unnamed_list(lst: str) -> bool:
    """"add X to the list" / "to my list": the list is a pronoun-ish word, not a name or a type."""
    return str(lst or "").strip().lower() in _GENERIC_LIST_NAMES


def _needs_list_choice(item: str) -> bool:
    """No list was named and the item is clearly not a grocery (bolts, steel cap boots, an invoice): the household shopping list is
    the wrong default (owner's fridge rule: household items go on household lists), so Zoe asks which list. Milk goes straight on."""
    import write_intent_gate

    if write_intent_gate.mode() != "on":
        return False            # off / shadow: the add goes straight to the shopping list, exactly as before the gate existed
    return write_intent_gate.looks_non_grocery(item)


def _infer_list(item: str) -> str:
    lower = item.lower()
    if any(kw in lower for kw in _TASK_KEYWORDS):
        return "personal"
    return "shopping"


# Cues that belong to a NON-list capability (journal, people/contacts,
# calendar, reminders). When one of these appears in an "add …" turn WITHOUT an
# explicit shopping/grocery-list target, the deterministic list_add fast path
# must NOT claim the turn — defer to the brain, which routes journal/contacts
# correctly. An explicit list target overrides (see _EXPLICIT_LIST_TARGET_RE).
#
# NOTE (deliberate): bare "note"/"notes" is NOT here. Note-CREATION phrasings
# ("make a note: …", "note that …", "jot down …") are routed to note_create by
# the NOTES CREATE matchers *above* this fast path, so they never reach here.
# A shopping item that merely contains the word ("add sticky notes", "add a
# note pad") must stay a list_add — including it would over-defer those.
# "note" as a note-creation cue is a "make/take/write a note" verb frame, which
# the upstream note_create regex already owns.
_COMPETING_LIST_CUE_RE = re.compile(
    r"\b(journal|diary|contact|contacts|calendar|reminder|reminders)\b",
    re.IGNORECASE,
)
# Explicit shopping/grocery/list target — if present, keep list_add even when a
# competing word co-occurs ("add notebook to my shopping list" stays a list).
_EXPLICIT_LIST_TARGET_RE = re.compile(
    r"\bto\s+(?:the\s+|my\s+)?(?:shopping|grocery|groceries)(?:\s+list)?\b"
    r"|\b(?:shopping|grocery|groceries)\s+list\b"
    r"|\bto\s+(?:the\s+|my\s+)?(?:todo|to-do|to do|personal|work|bucket|tasks)\s+list\b",
    re.IGNORECASE,
)


# "add his whole family" / "add everyone" / "add them all" / "add the kids" name
# PEOPLE (live 2026-10-04: it landed on the shopping list). They are never a
# shopping item, so the implicit list_add matcher defers them (to the pending
# contact-offer reply matcher or the brain).
_PEOPLE_REF_ADD_RE = re.compile(
    r"^(?:(?:can|could) you |please )?add\s+(?:"
    r"(?:his|her|their)\s+(?:whole\s+|entire\s+)?(?:family|kids|children)"
    r"|(?:the\s+)?(?:whole\s+|entire\s+)family"
    r"|everyone|everybody|them\s+all|all\s+of\s+them|(?:the\s+)?(?:kids|children))$",
    re.IGNORECASE,
)


def _has_competing_list_cue(text: str) -> bool:
    """True when `text` names a non-list capability and lacks an explicit list
    target, so the implicit list_add matcher should defer to the brain."""
    if _EXPLICIT_LIST_TARGET_RE.search(text):
        return False
    return bool(_COMPETING_LIST_CUE_RE.search(text) or _PEOPLE_REF_ADD_RE.match(text))


def _sanitize_list_item(raw: str) -> str:
    item = str(raw or "").strip()
    item = re.sub(r"\s+", " ", item)
    item = re.sub(r"^(please|pls)\s+", "", item, flags=re.IGNORECASE)
    item = re.sub(r"^(add|put|get|buy)\s+", "", item, flags=re.IGNORECASE)
    item = re.sub(r"\s+(to|on)\s+(?:the\s+|my\s+)?(?:shopping|grocery|groceries)\s+list$", "", item, flags=re.IGNORECASE)
    item = re.sub(r"[.,;:!?]+$", "", item)
    # A stutter ("noodles? Noodles"), filler words ("um milk") and edge punctuation, collapsed by the ONE cleaner the
    # Skybridge parser uses too (list_service.clean_item_text).
    from list_service import clean_item_text

    return clean_item_text(item.strip())


def _list_item_ok(item: str) -> bool:
    """False when ``item`` is a SENTENCE or a vague noun rather than something to put on a list - so the detector declines the
    turn (it falls through to the brain) instead of storing "i don't know where you got that from" as an item."""
    from list_service import is_plausible_item

    return is_plausible_item(item)


async def _load_direct_execution_user(db, user_id: str) -> Optional[dict]:
    cursor = await db.execute("SELECT id, role, name FROM users WHERE id = ?", (user_id,))
    row = await cursor.fetchone()
    if not row:
        return None
    raw_role = row.get("role") if hasattr(row, "get") else row["role"]
    return {
        "user_id": row["id"],
        "role": raw_role or "user",
        "username": row.get("name", "") if hasattr(row, "get") else "",
    }


# "Cancel that" after a spoken reminder is bound to the reminder that create MADE: its id, noted here only once the create has
# succeeded, and dropped the moment a create of the same request is ATTEMPTED again (so after a refused or failed create there
# is nothing to cancel, whatever older reminders share its title). Memory only, the conversation context's own two minutes.
#
# One member can be in several conversations at once (chat keeps a context per session, each panel its own), so the note is not
# "the member's last reminder": it is, per member, a small map from THE CONVERSATION the create happened in to the reminder it
# made. The conversation is what the route knows it by (``Intent.conversation``: a chat session id, ``panel:<id>`` for a
# panel's voice); a "cancel that" in that conversation finds that reminder and no other, so two chats that each set a reminder
# with the SAME title cannot cancel each other's. Only a caller that names no conversation (an in-process dispatch) is filed
# under the title as its create was asked, as before. Either key is stored as an HMAC under a random key made when the
# process starts: never the title, never the session id, never a plain hash of either, and useless outside this process.
#
# It holds IDS, DIGESTS AND A NUMBER, never a word: what the reminder says is read from its row at the moment it is cancelled.
# Expired notes are removed on every access, and a member's whole map goes with their forget
# (``forget_redact.clear_turn_caches``, run by ``MemoryService.delete_user`` and the entity forget; ``forget_reach.py`` lists it).
_JUST_SET_REMINDER: dict = {}          # user id -> {title digest: (reminder id, monotonic time)}

# ZOE_REMINDER_CORRECTION (reminder_correction.py): the sentence shapes, matched BEFORE the flag is read, so an ordinary turn
# reads no flag and imports nothing. A time as said ("four", "4", "4:30", "four thirty", "4 p.m.", "four o'clock"); a
# correction cue ("no", "actually", "make it", "change it to"); the whole utterance a time correction; a create whose time is
# corrected in the same breath ("... Friday at three, no, four") or said as a bare hour.
_CORRECTION_TIME = (r"(?:\d{1,2}(?::\d{2})?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
                    r"(?:\s+(?:fifteen|thirty|forty[- ]?five))?(?:\s*(?:am|pm|a\.m\.?|p\.m\.?|o'?\s?clock))?")
_CORRECTION_TIME_RE = re.compile(r"\b" + _CORRECTION_TIME + r"(?!\w)", re.I)
_CORRECTION_CUE = r"(?:no|nope|nah|actually|sorry|i\s+mean|make\s+(?:it|that)|change\s+(?:it|that)\s+to|move\s+(?:it|that)\s+to)"
_REMINDER_CORRECTION_RE = re.compile(
    r"^(?:(?:oh|um|uh|hmm|wait|oops)[\s,.]+)*"
    rf"(?P<cue>{_CORRECTION_CUE}(?:[\s,.]+{_CORRECTION_CUE})*[\s,.]+)?"
    rf"(?:at\s+)?(?P<time>{_CORRECTION_TIME})(?:\s+instead)?(?:[\s,]+(?:please|thanks|thank\s+you))?[\s.!]*$", re.I)
_CORRECTION_DAY = r"today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
_REMINDER_CREATE_TIMES_RE = re.compile(
    r"^(?:remind me (?:to|about)|remember to|set a reminder (?:to|for|about)|reminder (?:to|for|about))\s+"
    rf"(?P<title>.+?)(?<!\bnext)(?<!\bthis)(?<!\blast)(?<!\bevery)(?<!\bcoming)[\s,]+(?:(?:on\s+)?(?P<day>{_CORRECTION_DAY})[\s,]+)?at\s+"
    rf"(?P<times>{_CORRECTION_TIME}(?:[\s,.]+{_CORRECTION_CUE}(?:[\s,.]+{_CORRECTION_CUE})*[\s,.]+(?:at\s+)?{_CORRECTION_TIME})*)"
    rf"(?:[\s,]+(?:on\s+)?(?P<day2>{_CORRECTION_DAY}))?[\s.!]*$", re.I)
# "What did we settle on?" from a signed-in member (ZOE_REMINDER_CORRECTION, reminder_correction.settled_reply): answered from
# THEIR reminder store, never from a transcript. The shape is matched first, so any other message reads no flag.
_SETTLED_ON_RE = re.compile(
    r"^(?:(?:so|ok|okay|hey|zoe|um|and)[\s,]+)*(?:what\s+(?:did|have)\s+we\s+(?:settled?|decided?|agreed?)(?:\s+on)?"
    r"|what\s+time\s+did\s+we\s+(?:say|settle\s+on|decide(?:\s+on)?|agree(?:\s+on)?))(?:\s+again)?[\s?.!]*$", re.I)
_JUST_SET_WINDOW_S = 120.0
_JUST_SET_MAX = 256                    # members
_JUST_SET_PER_MEMBER = 8               # conversations one member can have a just-set reminder in at once
_JUST_SET_KEY = os.urandom(32)


def is_settled_on_question(text: str) -> bool:
    """Whether ``text`` is shaped like "what did we settle on?" (``_SETTLED_ON_RE``). Pure: no flag, no import, no I/O, so a
    caller matches it before anything else and any other message pays nothing more."""
    return bool(_SETTLED_ON_RE.match(str(text or "").strip()))


async def settled_on_reply(text: str, user: dict) -> Optional[str]:
    """The answer to "what did we settle on?" (``_SETTLED_ON_RE``) from the member's own reminder store, or None: any other
    message (no flag read), the flag off, a guest or panel account, nothing recent, or the store failing. Never raises."""
    if not is_settled_on_question(text):
        return None
    try:
        if not flag("ZOE_REMINDER_CORRECTION"):
            return None
        import reminder_correction

        return await reminder_correction.settled_reply(user)
    except Exception as exc:  # noqa: BLE001 - main's turn instead
        logger.warning("settled_on failed: %s", _exc_tag(exc))
        return None


def _exc_tag(exc: BaseException) -> str:
    """What a log may say about a failure: the exception's CLASS, plus the driver's short error code when it has one (a
    Postgres SQLSTATE, an errno). Never ``str(exc)``: a database or HTTP error can quote its parameters back, and those are
    the member's words (a reminder's title, a note's text, a list item)."""
    code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or getattr(exc, "errno", None)
    name = type(exc).__name__
    return f"{name}[{code}]" if isinstance(code, (str, int)) and str(code) and len(str(code)) <= 12 else name


def _asked_digest(title: str, conversation: str = "") -> str:
    """What a note is filed under: a keyed digest of the conversation the create happened in, or (no conversation named) of
    the title as that create was asked (trimmed, case-folded). The two kinds can never collide (a different prefix is hashed)."""
    what = "c\x00" + str(conversation) if conversation else "t\x00" + " ".join(str(title or "").split()).casefold()
    return hmac.new(_JUST_SET_KEY, what.encode("utf-8"), hashlib.sha256).hexdigest()


def _prune_just_set() -> None:
    now = time.monotonic()
    for uid in list(_JUST_SET_REMINDER):
        notes = _JUST_SET_REMINDER[uid]
        for key in [k for k, entry in notes.items() if now - entry[1] > _JUST_SET_WINDOW_S]:
            del notes[key]
        if not notes:
            del _JUST_SET_REMINDER[uid]


def _forget_reminder_just_set(user_id: str, title: str, conversation: str = "") -> None:
    """Drop the note for this request (a new create of it is being attempted, or its reminder was cancelled or has gone)."""
    _prune_just_set()
    notes = _JUST_SET_REMINDER.get(user_id)
    if notes is not None:
        notes.pop(_asked_digest(title, conversation), None)
        if not notes:
            del _JUST_SET_REMINDER[user_id]


def _note_reminder_just_set(user_id: str, reminder_id: str, title: str, conversation: str = "") -> None:
    _prune_just_set()
    if user_id not in _JUST_SET_REMINDER and len(_JUST_SET_REMINDER) >= _JUST_SET_MAX:
        _JUST_SET_REMINDER.clear()
    notes = _JUST_SET_REMINDER.setdefault(user_id, {})
    notes.pop(_asked_digest(title, conversation), None)         # the same conversation again: the latest reminder is "that"
    while len(notes) >= _JUST_SET_PER_MEMBER:
        del notes[min(notes, key=lambda k: notes[k][1])]        # the oldest goes
    notes[_asked_digest(title, conversation)] = (reminder_id, time.monotonic())


def _reminder_just_set(user_id: str, title: str, conversation: str = "") -> Optional[str]:
    """The id of the reminder made by the create this conversation's "cancel that" follows, while it is still inside the
    window; else None. No reminder is looked up by its title: only this note is."""
    _prune_just_set()
    entry = _JUST_SET_REMINDER.get(user_id, {}).get(_asked_digest(title, conversation))
    return (entry[0] or None) if entry else None


def _conversation_spoke_of_a_reminder(user_id: str, conversation: str) -> bool:
    """Did this conversation just set a reminder, or just cancel the one it set (inside the window)? Then "cancel that" is
    about that reminder, and is answered by the cancel executor even when nothing is left to cancel."""
    _prune_just_set()
    return bool(conversation) and _asked_digest("", conversation) in _JUST_SET_REMINDER.get(user_id, {})


def _reminder_just_cancelled(user_id: str, asked: str, conversation: str) -> None:
    """The reminder was cancelled (or has gone). With no conversation named the note is dropped, as before. In a named
    conversation it is kept for the rest of its window with NO id: a second "cancel that" there is still about the reminder,
    and is told there is nothing to cancel instead of being sent off to the brain."""
    if conversation:
        _note_reminder_just_set(user_id, "", asked, conversation)
    else:
        _forget_reminder_just_set(user_id, asked)


async def _execute_reminder_create_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    slots = intent.slots or {}
    # a new create of this request is being attempted: "that" is no longer what the last attempt at it made
    conversation = str(getattr(intent, "conversation", "") or "")
    _forget_reminder_just_set(user_id, str(slots.get("title") or ""), conversation)
    if conversation and flag("ZOE_REMINDER_CORRECTION"):
        # A create is being attempted HERE: until it files its reminder's id below, this conversation's note holds NO id, so a
        # correction ("No, four") after a create that was refused, failed or whose outcome is unknown asks and writes nothing,
        # never edits another recent reminder of the member (reminder_correction.execute).
        _note_reminder_just_set(user_id, "", "", conversation)
    if slots.get("unsupported_recurrence"):
        return (
            f"I can't repeat a reminder {slots['unsupported_recurrence']} yet, so I haven't set it. "
            "I can do daily, weekdays, weekly, fortnightly, monthly or yearly."
        )
    title = str(slots.get("title") or "").strip()
    if not title:
        return None
    if slots.get("date_unclear"):
        # "the 3rd of December" said on the 7th: it has just gone, and the next one is a guess. Ask; write nothing. No "this year"
        # / "next year" in the words: on the 2nd of January the 31st of December went LAST year and the coming one is THIS year.
        return (f"The {_spoken_day_words(slots['date_unclear'])} has just passed, so I haven't set that reminder. "
                "Did you mean the next one? Say it again with the year and I'll set it.")
    try:
        from reminder_service import SPOKEN, ReminderRefused, create_reminder_record, stamps_now
    except Exception as exc:      # the door cannot load: main's answer (the generic handler below, None) - never an unbound name
        logger.warning("reminder_create direct execution unavailable: %s", _exc_tag(exc))
        return None
    _reached_the_door = False
    try:
        from database import get_db_ctx
        from models import ReminderCreate

        if stamps_at is None:         # the request's own snapshot when ``execute_intent`` took one; only a direct call takes one HERE
            stamps_at = stamps_now()      # the Zoe OS reminders door: stamped before anything is awaited
        async with get_db_ctx() as db:
            user = await _load_direct_execution_user(db, user_id)
            if not user:
                return None
            payload = ReminderCreate(
                title=title,
                due_date=slots.get("date") or None,
                due_time=slots.get("time") or None,
                category=slots.get("category") or "general",
                recurring_pattern=slots.get("recurrence") or None,
                # a retrying brain tool call sends one; a voice/chat turn gets its turn's (reminder_turn_id; None = flag off or no turn identity)
                request_id=slots.get("request_id") or _turn_request_id(),
            )
            _reached_the_door = True
            reminder = await create_reminder_record(payload, user=user, db=db, stamps_at=stamps_at)
        reply = _format_response(intent, json.dumps(reminder, default=str))
        if reminder.get("id"):
            _note_reminder_just_set(user_id, str(reminder["id"]), title, conversation)       # only now: the reminder exists
        return reply
    except ReminderRefused as exc:   # the Zoe OS kernel said no (ZOE_OS_REMINDERS=kernel): final, nothing was written, said plainly
        return exc.line()
    except HTTPException as exc:
        # reminder_service.ReminderPastError: a day or time already gone, nothing stored. A spoken turn is told so; the
        # brain's dispatch endpoint (PAST_IS_AN_ERROR) gets the 422 so its log and the tool result stay honest.
        import reminder_service as _rs
        if getattr(exc, "spoken", None) and not _rs.PAST_IS_AN_ERROR.get():
            return exc.spoken
        raise
    except Exception as exc:
        logger.warning("reminder_create direct execution unavailable: %s", _exc_tag(exc))
        # Once the create was attempted the reminder may or may not exist (the row can commit before a later step raises):
        # say so, never None, which a caller would speak as "I set that reminder." Before it: None, nothing was written.
        return SPOKEN["create_unsure"] if _reached_the_door else None


async def _execute_reminder_cancel_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> str:
    """"cancel that" right after a spoken reminder (``reminder_cancel`` with ``after=reminder_create``): the reminder THAT create
    made is cancelled, by its id, via ``reminder_service.delete_reminder_record``. No reminder is ever found by its title: if
    the create was refused or failed, this is a second "cancel that", or the row has gone since (deleted, forgotten), nothing is
    cancelled and the reply says so. What the reminder says is read from its row, here, for the reply. Always answers; never
    falls through to the brain."""
    from reminder_service import SPOKEN, ReminderRefused, delete_reminder_record

    asked = str((intent.slots or {}).get("title") or "")       # the title the create was asked with (used only with no conversation)
    conversation = str(getattr(intent, "conversation", "") or "")
    reminder_id = _reminder_just_set(user_id, asked, conversation)
    if reminder_id is None:
        return SPOKEN["cancel_nothing"]
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            user = await _load_direct_execution_user(db, user_id)
            if not user:
                return SPOKEN["cancel_failed"]
            cursor = await db.execute("SELECT title FROM reminders WHERE user_id = ? AND id = ? AND deleted = 0", (user_id, reminder_id))
            row = await cursor.fetchone()
            if row is None:                                # gone since it was set: nothing to cancel
                _reminder_just_cancelled(user_id, asked, conversation)
                return SPOKEN["cancel_nothing"]
            title = str(dict(row).get("title") or "").strip()
            await delete_reminder_record(db, user, reminder_id, own_only=True, stamps_at=stamps_at)
        _reminder_just_cancelled(user_id, asked, conversation)           # cancelled: a second "cancel that" has nothing to cancel
        return SPOKEN["cancelled"].format(title=title)
    except ReminderRefused as exc:   # the Zoe OS kernel said no: final, nothing was cancelled
        return exc.line()
    except HTTPException as exc:
        if exc.status_code == 404:
            _reminder_just_cancelled(user_id, asked, conversation)
            return SPOKEN["cancel_not_found"]
        return SPOKEN["cancel_failed"]
    except Exception as exc:  # noqa: BLE001 - the store failing: say nothing changed
        logger.warning("reminder_cancel direct execution failed: %s", type(exc).__name__)
        return SPOKEN["cancel_failed"]


# Words that say nothing about WHICH reminder ("my reminder to call the plumber" is found by "call", "plumber").
_REMINDER_QUERY_FILLER = frozenset({
    "a", "an", "the", "my", "to", "about", "for", "of", "on", "at", "in", "me", "i", "and", "that", "this", "it", "reminder",
    "please", "says", "called",
})


def _reminder_words(text: str) -> set[str]:
    """The words of a reminder title or a cancel request, case-folded, filler dropped, a plural 's' folded ("bins" = "bin")."""
    out = set()
    for w in re.findall(r"[a-z0-9']+", str(text or "").casefold()):
        w = w.strip("'")
        if not w or w in _REMINDER_QUERY_FILLER:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


# Word pairs that turn one reminder into its opposite. Some are filler ("on", "in"), so the word match alone cannot see them.
_REMINDER_OPPOSITES = (
    ("on", "off"), ("in", "out"), ("up", "down"), ("before", "after"), ("with", "without"), ("open", "close"),
    ("start", "stop"), ("morning", "evening"), ("am", "pm"), ("buy", "sell"), ("pick", "drop"), ("inside", "outside"),
)


def _reminder_marks(text: str) -> set[str]:
    """The one-letter and number words of a title or a request ("vitamin B", "bin 2"): they tell two near-twins apart, and the
    filler list would drop some of them ("a", "i")."""
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").casefold()) if len(w) == 1 or w.isdigit()}


def _reminder_marks_differ(query: str, title: str) -> bool:
    """True when the request names one mark and the title carries a DIFFERENT one: "take vitamin A" is not the "Take vitamin B"
    reminder (review 2026-12-08: "a" is filler, so the words alone matched and the wrong reminder was deleted). A mark on one
    side only is no conflict ("take a nap" still finds "Take nap"; "the one I set about vitamin B" still finds "Take vitamin B")."""
    q, t = _reminder_marks(query), _reminder_marks(title)
    if (q - t) and (t - q):
        return True
    # ... and the same for a word and its opposite: "turn on the heater" is not the "Turn off the heater" reminder ("on" is
    # filler, so {turn, heater} matched the opposite action; review 2026-12-08). Only when each side has one of the pair and
    # not the other's.
    qw = set(re.findall(r"[a-z0-9]+", str(query or "").casefold()))
    tw = set(re.findall(r"[a-z0-9]+", str(title or "").casefold()))
    for a, b in _REMINDER_OPPOSITES:
        for x, y in ((a, b), (b, a)):
            if x in qw and y in tw and x not in tw and y not in qw:
                return True
    return False


def _named_reminder_matches(query: str, rows: list[dict]) -> list[dict]:
    """The rows whose title holds EVERY meaningful word of ``query``; one whose whole title IS the query wins alone. Pure."""
    want = _reminder_words(query)
    if not want:
        return []
    hits = [r for r in rows if want <= _reminder_words(r.get("title") or "") and not _reminder_marks_differ(query, r.get("title") or "")]
    exact = [r for r in hits if _reminder_words(r.get("title") or "") == want]
    return exact if len(exact) == 1 else hits


def _reminder_when_words(row: dict) -> str:
    """'on Mon 21 Dec at 09:00' / 'on Mon 21 Dec' / 'at 09:00' / '' for a reminder row, to tell two of the same name apart."""
    from datetime import date as _date

    parts = []
    try:
        if row.get("due_date"):
            parts.append("on " + _date.fromisoformat(str(row["due_date"])[:10]).strftime("%a %-d %b"))
    except ValueError:
        pass
    if row.get("due_time"):
        parts.append("at " + str(row["due_time"])[:5])
    return " ".join(parts)


async def _execute_reminder_cancel_named(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> str:
    """"cancel my reminder to call the plumber": one of the member's OWN reminders (``user_id`` = theirs, not deleted, still
    active) whose title holds every meaningful word asked, cancelled through the reminders door
    (``reminder_service.delete_reminder_record``, ``own_only``: the kernel is asked when ``ZOE_OS_REMINDERS=kernel``). More than
    one match: a question naming them, nothing cancelled. None: "I couldn't find one about <thing>", nothing cancelled. Always
    answers; never falls through to the brain (it has no way to cancel either)."""
    from reminder_service import SPOKEN, ReminderRefused, delete_reminder_record

    query = str((intent.slots or {}).get("query") or "").strip()
    # This conversation has moved on to the reminder NAMED here, whatever happens next (cancelled, none found, several found,
    # refused): its "the one I just set" note is stale, and left in place a following "cancel that" would delete the reminder
    # made earlier (review 2026-12-08). Dropped at the START, so every outcome is covered. Only THIS conversation's note goes: a
    # reminder set in another conversation is still "that" there. A caller that names no conversation changes NOTHING (main's
    # behaviour): its notes are title-keyed and cannot be told apart, and a stale "that" there is the lesser harm against
    # breaking "cancel that" in every other conversation.
    conversation = str(getattr(intent, "conversation", "") or "")
    if conversation:
        _forget_reminder_just_set(user_id, "", conversation)
    if not _reminder_words(query):
        return "Which reminder should I cancel? Tell me what it's about."
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            user = await _load_direct_execution_user(db, user_id)
            if not user:
                return SPOKEN["cancel_failed"]
            # Every one of the member's reminders the service counts as active: no row cap (a cap could hide a second match and
            # skip the "which one?" question), and no acknowledged one-off (done: the service no longer schedules it).
            cursor = await db.execute(
                "SELECT id, title, due_date, due_time FROM reminders"
                " WHERE user_id = ? AND is_active = 1 AND deleted = 0"
                " AND (COALESCE(acknowledged, 0) = 0 OR COALESCE(recurring_pattern, '') <> '')"
                " ORDER BY due_date, due_time",
                (user_id,),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
            hits = _named_reminder_matches(query, rows)
            if not hits:
                return f"I couldn't find a reminder about {query}, so nothing has changed."
            if len(hits) > 1:
                shown = hits[:4]
                listed = "; ".join(
                    " ".join(p for p in (f"\"{str(r.get('title') or '').strip()}\"", _reminder_when_words(r)) if p) for r in shown)
                more = f" and {len(hits) - len(shown)} more" if len(hits) > len(shown) else ""
                return (f"You've got {len(hits)} reminders about {query}: {listed}{more}. Which one should I cancel? "
                        "Tell me a bit more of what it says. Nothing's cancelled yet.")
            row = hits[0]
            await delete_reminder_record(db, user, str(row["id"]), own_only=True, stamps_at=stamps_at)
        return SPOKEN["cancelled"].format(title=str(row.get("title") or "").strip())
    except ReminderRefused as exc:   # the Zoe OS kernel said no: final, nothing was cancelled
        return exc.line()
    except HTTPException as exc:
        return SPOKEN["cancel_not_found"] if exc.status_code == 404 else SPOKEN["cancel_failed"]
    except Exception as exc:  # noqa: BLE001 - the store failing: say nothing changed
        logger.warning("reminder_cancel named execution failed: %s", type(exc).__name__)
        return SPOKEN["cancel_failed"]


async def _execute_reminder_list_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Read reminders straight from the reminders table (mirrors mcp_server's
    reminder_list query, scoped to the acting user), and an empty list formats as 'No reminders set.'
    instead of surfacing as a failure (ok:false) to brain/tool consumers."""
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT id, title, due_date, due_time, priority, category FROM reminders"
                " WHERE (visibility = 'family' OR user_id = ?)"
                " AND is_active = 1 AND deleted = 0 ORDER BY due_date, due_time LIMIT 20",
                (user_id,),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
        return _format_response(intent, json.dumps({"reminders": rows}, default=str))
    except Exception as exc:
        logger.warning("reminder_list direct execution unavailable: %s", _exc_tag(exc))
        return None


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_LIST_TYPES = frozenset({"shopping", "personal", "tasks", "work", "bucket"})


def _canonical_list_slots(intent: Intent) -> Intent:
    """The intent with a ``list_type`` that is NOT a list type resolved like a spoken list name (:func:`_list_slots`). The
    brain's list tools pass the name the model used ("tasks/to-do", "pharmacy study list" - QA round 3b, 2026-11-07): a to-do
    name is the member's own list, an unknown name is a named list (asked about, never written), and nothing silently lands on
    the household shopping list. A real type, an empty one or an explicit ``list_name`` is left exactly as it was. Pure."""
    slots = intent.slots or {}
    lt = str(slots.get("list_type") or "").strip()
    if not lt or lt.lower() in _LIST_TYPES or str(slots.get("list_name") or "").strip():
        return intent
    rest = {k: v for k, v in slots.items() if k not in ("list_type", "list_phrase")}
    return Intent(intent.name, {**rest, **_list_slots(lt.replace("/", " "))}, intent.confidence)


async def _execute_list_show_direct(intent: Intent, user_id: str) -> Optional[str]:
    intent = _canonical_list_slots(intent)
    slots = intent.slots or {}
    list_name = str(slots.get("list_name") or "").strip()
    list_type = str(slots.get("list_type") or "").strip() or ("" if list_name else "shopping")
    if _is_guest_identity(user_id):
        user_id = panel_principal.HOUSEHOLD_VIEWER  # a guest owns no list: household (family-visible) lists only
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            if not list_type:
                # A list the user NAMED that is no type ("my pharmacy list"): that list, never the shopping list instead.
                found = await _named_list(db, user_id, list_name)
                if found is None:
                    return f"You don't have a {list_name} list. Which list did you mean?"
                _, list_type, list_name = found
                intent = Intent(intent.name, {**slots, "list_type": list_type, "list_name": list_name}, intent.confidence)
            elif not list_name:
                found = await _phrase_list(db, user_id, slots, list_type)      # "the christmas shopping list", if it exists
                if found is not None:
                    _, list_type, list_name = found
                    intent = Intent(intent.name, {**slots, "list_type": list_type, "list_name": list_name}, intent.confidence)
            if list_name:
                cursor = await db.execute(
                    "SELECT l.id, l.name, li.id as item_id, li.text, li.completed, li.quantity, li.category"
                    " FROM lists l LEFT JOIN list_items li ON l.id = li.list_id AND li.deleted=0"
                    " WHERE (l.user_id=? OR l.visibility='family') AND l.list_type=?"
                    " AND l.name LIKE ? ESCAPE '\\' AND l.deleted=0"
                    " ORDER BY li.sort_order",
                    (user_id, list_type, f"%{_escape_like_pattern(list_name)}%"),
                )
            else:
                cursor = await db.execute(
                    "SELECT l.id, l.name, li.id as item_id, li.text, li.completed, li.quantity, li.category"
                    " FROM lists l LEFT JOIN list_items li ON l.id = li.list_id AND li.deleted=0"
                    " WHERE (l.user_id=? OR l.visibility='family') AND l.list_type=? AND l.deleted=0"
                    " ORDER BY l.name, li.sort_order",
                    (user_id, list_type),
                )
            rows = await cursor.fetchall()

        lists_map: dict[str, dict] = {}
        for row in rows:
            data = dict(row)
            list_id = data.get("id")
            if not list_id:
                continue
            if list_id not in lists_map:
                lists_map[list_id] = {"id": list_id, "name": data.get("name"), "items": []}
            if data.get("item_id") and data.get("text"):
                lists_map[list_id]["items"].append(
                    {
                        "id": data.get("item_id"),
                        "text": data.get("text"),
                        "completed": bool(data.get("completed")),
                        "quantity": data.get("quantity"),
                        "category": data.get("category"),
                    }
                )

        return _format_response(intent, json.dumps({"lists": list(lists_map.values())}))
    except Exception as exc:
        logger.warning("list_show direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _notify_lists_ui(event_type: str, data: dict) -> None:
    """Best-effort UI push mirroring mcp_server's list_* notifications.
    Never raises: a broadcast failure must not turn a successful DB write into
    ok:false. Imported lazily so intent_router doesn't hard-depend on mcp_server."""
    try:
        from mcp_server import _notify_ui

        await _notify_ui("lists", event_type, data)
    except Exception as exc:  # noqa: BLE001 — UI push is advisory only
        logger.debug("lists UI notify skipped: %s", _exc_tag(exc))
async def _named_list(db, user_id: str, name: str, *, own_only: bool = False) -> Optional[tuple[str, str, str]]:
    """``(list_id, list_type, list_name)`` of the list the user NAMED - their own first, then a household one with exactly that
    name (``list_service.find_named_list_id``; a guest sees household lists only). ``own_only``: the member's own list or
    nothing (a personal "my to-do" name never lands on someone else's shared list). None when there is no such list."""
    from list_service import find_named_list_id

    if not name:
        return None
    list_id = await find_named_list_id(db, user_id=user_id, name=name)
    if list_id is None:
        return None
    cursor = await db.execute("SELECT list_type, name, user_id FROM lists WHERE id=?", (list_id,))
    row = await cursor.fetchone()
    if row is None or (own_only and str(row["user_id"] or "") != str(user_id)):
        return None
    return list_id, str(row["list_type"] or ""), str(row["name"] or name)


async def _phrase_list(db, user_id: str, slots: dict, list_type: str) -> Optional[tuple[str, str, str]]:
    """An existing list whose exact name the user said ("christmas shopping") before the TYPE's default list. A personal type
    only ever matches the member's own list."""
    from list_service import PERSONAL_LIST_TYPES

    phrase = str(slots.get("list_phrase") or "").strip()
    if not phrase:
        return None
    return await _named_list(db, user_id, phrase, own_only=list_type in PERSONAL_LIST_TYPES)


def _no_such_list_reply(name: str, item: str = "") -> str:
    """The ASK for a list the user named that does not exist: nothing is written, and no shared list is guessed."""
    what = f" {item}" if item else " that"
    return (f"You don't have a {name} list, so I haven't put{what} anywhere. "
            "Which list should it go on - your to-do list or the shopping list?")


async def _execute_list_add_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    """Add an item to the user's list straight through the DB, mirroring
    mcp_server's list_add_item tool (same list resolution, family/personal
    visibility default, and list creation) for the acting user. Returns a confirming string on
    success; None only on genuine failure (so ok:false still means real failure)."""
    if (intent.slots or {}).get("ask_list") and str((intent.slots or {}).get("item") or "").strip():
        # No list named and not a grocery: ask which list instead of defaulting to the household shopping list.
        import write_intent_gate

        return write_intent_gate.which_list_question(str(intent.slots.get("item") or ""))
    intent = _canonical_list_slots(intent)
    slots = intent.slots or {}
    item = str(slots.get("item") or "").strip()
    if not item:
        return None
    named = str(slots.get("list_name") or "").strip()
    lt = str(slots.get("list_type") or "").strip() or ("" if named else "shopping")
    ln = named or lt.capitalize()
    actor = panel_principal.household_actor({"user_id": user_id})  # the member, or "panel" for an unidentified guest
    try:
        from database import get_db_ctx
        from list_service import add_items_to_list, add_reply, default_visibility

        async with get_db_ctx() as db:
            target_id = None
            if not lt:
                # A list the user NAMED that is no list type ("my pharmacy list"): that list or nothing - never the
                # household shopping list by default (QA 2026-11-06). Nothing is written when it does not exist.
                found = await _named_list(db, user_id, named)
                if found is None:
                    return _no_such_list_reply(named, item)
                target_id, lt, ln = found
            else:
                found = await _phrase_list(db, user_id, slots, lt)
                if found is not None:
                    target_id, lt, ln = found
            outcome = await add_items_to_list(
                db,
                user_id=user_id,
                list_type=lt,
                list_name=ln,
                list_id=target_id,
                text=item,
                quantity=slots.get("quantity"),
                category=slots.get("category"),
                new_list_visibility=default_visibility(lt),
                # Retry idempotency (same guard as the skybridge add): a voice
                # re-POST replays the identical add seconds later — treat it as
                # already done instead of inserting a duplicate.
                dedup_window_s=10,
                stamps_at=stamps_at,      # the request's snapshot (None from a direct call: taken once inside the add)
            )
        list_id = outcome["list_id"]
        item_id = outcome["item_id"]
        # One audit line + one UI notification per item that really went onto the list: an item already there writes nothing.
        for one in outcome["outcomes"]:
            if one["deduped"]:       # already there, or a 10 s replay of the same turn: nothing was inserted, nothing to report
                if not one.get("already"):
                    # (never the item's text: it is the member's words. Its length is enough to tell replays apart in a log.)
                    logger.info("list add: duplicate item (%d chars) within 10s on list %s — replay skipped",
                                len(str(one.get("_text") or "")), list_id)
                continue
            logger.info("list_item_audit op=add actor=%s list=%s item=%s", actor, one["list_id"], one["item_id"])
            await _notify_lists_ui(
                "list_updated",
                {"action": "item_added", "list_id": list_id, "item": {"id": one["item_id"], "text": one["_text"]}, "actor": actor},
            )
        if target_id is not None:
            friendly = f"{ln} list" if not ln.lower().endswith(" list") else ln
        else:
            friendly = "shopping list" if lt == "shopping" else f"{lt.replace('_', ' ')} list"
        return _format_response(
            intent,
            json.dumps({"item_id": item_id, "list": ln, "list_id": list_id, "text": item,
                        "status": "already" if not outcome["added"] else "added",
                        "reply": add_reply(outcome["added"], outcome["already"], f"your {friendly}")}),
        )
    except HouseholdListUnavailable:
        return f"There isn't a household {lt.replace('_', ' ')} list yet, and I can only start a shopping list from here."
    except ListRefused as exc:      # the Zoe OS kernel said no (ZOE_OS_LISTS=kernel): final, nothing was written, said plainly
        return refusal_line(exc.reason)
    except Exception as exc:
        logger.warning("list_add direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_list_remove_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Remove (complete) an item from the user's list, mirroring mcp_server's
    list_remove_item tool (exact case-insensitive match first, LIKE-escaped
    substring fallback). If the item isn't on the list that's a clean success
    message (ok:true, 'X wasn't on your list'), not a failure — so brain/tool
    consumers don't surface a false error. Returns None only on genuine failure."""
    intent = _canonical_list_slots(intent)
    slots = intent.slots or {}
    item = str(slots.get("item") or "").strip()
    if not item:
        return None
    named = str(slots.get("list_name") or "").strip()
    lt = str(slots.get("list_type") or "").strip() or ("" if named else "shopping")
    actor = panel_principal.household_actor({"user_id": user_id})  # BEFORE the viewer swap: the sentinel would read as a member
    if _is_guest_identity(user_id):
        user_id = panel_principal.HOUSEHOLD_VIEWER  # household (family-visible) lists only
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            # Which lists the item may come off: the lists of the TYPE, or - for a list the user NAMED that is no type
            # ("my pharmacy list") - that one list, never the household shopping list by default (QA 2026-11-06).
            scope_sql, scope_arg = "l.list_type=?", lt
            if not lt:
                found = await _named_list(db, user_id, named)
                if found is None:
                    return f"You don't have a {named} list, so nothing came off any list."
                scope_sql, scope_arg = "l.id=?", found[0]
                lt = found[1]
            else:
                found = await _phrase_list(db, user_id, slots, lt)
                if found is not None:
                    scope_sql, scope_arg, named = "l.id=?", found[0], found[2]
            # "my to-do" is the member's OWN list: never tick off an item on another member's shared to-do list.
            from list_service import PERSONAL_LIST_TYPES

            who_sql = ("l.user_id=?" if lt in PERSONAL_LIST_TYPES and not named and not _is_guest_identity(user_id)
                       and user_id != panel_principal.HOUSEHOLD_VIEWER else "(l.user_id=? OR l.visibility='family')")
            cursor = await db.execute(
                "SELECT li.id, li.list_id FROM list_items li JOIN lists l ON li.list_id = l.id"
                " WHERE " + who_sql + " AND " + scope_sql + " AND LOWER(li.text)=LOWER(?)"
                # an OPEN row before a ticked one of the same name: the item just offered ("oat milk") is the one that comes off
                " AND li.deleted=0 AND l.deleted=0 ORDER BY COALESCE(li.completed, 0) ASC, l.created_at ASC, li.id ASC LIMIT 1",
                (user_id, scope_arg, item),
            )
            row = await cursor.fetchone()
            if not row:
                # No exact match: ONE read of the items that could be meant, then Python decides. The SQL keeps to the words as
                # spoken OR their item_key stem ("apples" -> "apple"), case-blind, so "apple", "Apples" and "apples juice" all
                # come back and unrelated items do not; no LIMIT (a cut could hide the one meant).
                from list_service import find_matching_item as _same_item, item_key as _item_key

                want = item.strip().lower()
                stem = _item_key(item) or want
                cursor = await db.execute(
                    "SELECT li.id, li.list_id, li.text, li.completed FROM list_items li JOIN lists l ON li.list_id = l.id"
                    " WHERE " + who_sql + " AND " + scope_sql
                    + " AND (LOWER(li.text) LIKE LOWER(?) ESCAPE '\\' OR LOWER(li.text) LIKE LOWER(?) ESCAPE '\\')"
                    " AND li.deleted=0 AND l.deleted=0 ORDER BY l.created_at ASC, li.id ASC",
                    (user_id, scope_arg, f"%{_escape_like_pattern(item)}%", f"%{_escape_like_pattern(stem)}%"),
                )
                rows = [dict(r) for r in await cursor.fetchall()]

                def _holds(r) -> bool:      # the item's text contains the words AS SPOKEN (case-blind), as main's fallback did
                    return want in str(r.get("text") or "").lower()

                open_rows = [r for r in rows if not r.get("completed") and str(r.get("text") or "").strip()]
                # 1. An open item that IS the words by item_key ("apples": apple; "apple": Apples) is the one meant, no question.
                #    item_key is used for THIS only: whole-item equality, never "contains".
                row = _same_item(open_rows, item)
                if row is None:
                    # 2. Otherwise the open items that CONTAIN the spoken words: one is taken; several DIFFERENT ones (by
                    #    item_key) -> tick nothing, ask which ("remove oat milk" then matches exactly).
                    held = [r for r in open_rows if _holds(r)]
                    names: dict = {}
                    for r in held:
                        names.setdefault(_item_key(r["text"]), str(r["text"]).strip())
                    if len(names) > 1:
                        shown = list(names.values())[:4]
                        return f"Which one: {', '.join(shown[:-1])} or {shown[-1]}?"
                    row = (held or [r for r in rows if r.get("completed") and _holds(r)] or [None])[0]      # 3. else a ticked one, as main
            if not row:
                # Same ITEM spelled differently (plural / case / STT punctuation): list_service.item_key decides.
                from list_service import find_matching_item

                cursor = await db.execute(
                    "SELECT li.id, li.list_id, li.text FROM list_items li JOIN lists l ON li.list_id = l.id"
                    " WHERE " + who_sql + " AND " + scope_sql +
                    " AND li.deleted=0 AND l.deleted=0 AND (li.completed IS NULL OR li.completed=0)"
                    " ORDER BY l.created_at ASC, li.id ASC",
                    (user_id, scope_arg),
                )
                row = find_matching_item(await cursor.fetchall(), item)
            if not row:
                # Not on the list is a clean success, not a failure.
                friendly = "shopping list" if lt == "shopping" else f"{lt.replace('_', ' ')} list"
                return f"{item} wasn't on your {friendly}."
            item_id = row["id"]
            list_id = row["list_id"]
            await set_item_checked(db, user_id=user_id, item_id=item_id, completed=1)
            await db.commit()
            await note_item_left(db, user_id, source="spoken", list_id=list_id, item_id=item_id)
        logger.info("list_item_audit op=remove actor=%s list=%s item=%s", actor, list_id, item_id)
        import write_receipts

        write_receipts.record("guest" if user_id == panel_principal.HOUSEHOLD_VIEWER else user_id, "list_removed", item_id,
                              "list_remove_direct")
        await _notify_lists_ui(
            "list_updated",
            {"action": "item_completed", "list_id": list_id, "item_id": item_id, "actor": actor},
        )
        return _format_response(
            intent, json.dumps({"item_id": item_id, "text": item, "status": "completed"})
        )
    except ListRefused as exc:
        return refusal_line(exc.reason)
    except Exception as exc:
        logger.warning("list_remove direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_list_rename_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Correct one item's text on an EXISTING list ("change noodles to rice noodles"): the same audited write as the Skybridge
    path (``list_service.rename_item_on_list``: per-list lock, one transaction, receipt after commit). Never creates a list; a
    panel guest reaches the household list only. Returns the reply, None only on genuine failure."""
    slots = intent.slots or {}
    old, new = str(slots.get("item") or "").strip(), str(slots.get("new_item") or "").strip()
    if not old or not new:
        return None
    lt = str(slots.get("list_type") or "shopping").strip() or "shopping"
    ln = str(slots.get("list_name") or "").strip() or lt.capitalize()
    actor = panel_principal.household_actor({"user_id": user_id})  # BEFORE the viewer swap: the sentinel would read as a member
    if _is_guest_identity(user_id):
        user_id = panel_principal.HOUSEHOLD_VIEWER
    try:
        from database import get_db_ctx
        from list_service import find_list_id, find_named_list_id, rename_item_on_list, rename_reply

        named = str(slots.get("list_name") or "").strip()
        friendly = "shopping list" if lt == "shopping" and not named else f"{(named or lt).replace('_', ' ')} list"
        async with get_db_ctx() as db:
            # A list the user NAMED is that list or none (never the household list of the default type instead).
            if named:
                list_id = await find_named_list_id(db, user_id=user_id, name=named)
            else:
                list_id = await find_list_id(db, user_id=user_id, list_type=lt, name=ln)
            if list_id is None:
                return f"I couldn't find your {friendly}, so nothing changed."
            result = await rename_item_on_list(db, user_id=user_id, list_id=list_id, old_text=old, new_text=new)
        if result["status"] in {"renamed", "merged"}:
            logger.info("list_item_audit op=rename actor=%s list=%s item=%s", actor, list_id, result["item_id"])
            await _notify_lists_ui(
                "list_updated",
                {"action": "item_updated", "list_id": list_id, "item": {"id": result["item_id"], "text": result["text"]}, "actor": actor},
            )
        return rename_reply(result, f"your {friendly}")
    except ListRefused as exc:
        return refusal_line(exc.reason)
    except Exception as exc:
        logger.warning("list_rename direct execution unavailable: %s", type(exc).__name__)  # class only: the error can carry the item's words
        return None


def _say_clock(hhmm: str) -> str:
    """'15:00' → '3 PM', '09:30' → '9:30 AM'. Empty/garbage → ''."""
    try:
        h, m = (hhmm or "").split(":")[:2]
        h = int(h); m = int(m)
        ap = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}:{m:02d} {ap}" if m else f"{h12} {ap}"
    except Exception:
        return ""


def _calendar_show_scope(qualifier: str, today_d):
    """(start, end, spoken scope) for a calendar_show qualifier: today (none) / tomorrow / this week / next week / this weekend /
    this month / a weekday name (its next occurrence, never today) / otherwise the next 7 days."""
    from datetime import timedelta
    q = (qualifier or "").strip().lower()
    q = re.sub(r"^(?:on|this|next|for)\s+(?=(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)$)", "", q)
    if q in ("today", "today's", "tonight", ""):
        return today_d, today_d, "today"
    if q == "tomorrow":
        d = today_d + timedelta(days=1)
        return d, d, "tomorrow"
    if q in ("this week", "this week's"):
        return today_d - timedelta(days=today_d.weekday()), today_d + timedelta(days=6 - today_d.weekday()), "this week"
    if q == "next week":
        start = today_d + timedelta(days=7 - today_d.weekday())
        return start, start + timedelta(days=6), "next week"
    if q == "this weekend":
        sat = today_d + timedelta(days=(5 - today_d.weekday()) % 7)
        if today_d.weekday() == 6:      # Sunday: what is left of it
            return today_d, today_d, "today"
        return sat, sat + timedelta(days=1), "this weekend"
    if q in ("this month", "this month's"):
        import calendar as cal_mod
        _, last = cal_mod.monthrange(today_d.year, today_d.month)
        return today_d.replace(day=1), today_d.replace(day=last), "this month"
    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    if q in days:
        d = today_d + timedelta(days=((days.index(q) - today_d.weekday()) % 7) or 7)
        return d, d, q
    return today_d, today_d + timedelta(days=7), "in the next week"


async def _execute_calendar_show_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Read the calendar straight from the events table for the acting user
    (qualifier → date range: today (no qualifier) / tomorrow / this week / this month / otherwise the next 7 days)."""
    slots = intent.slots or {}
    qualifier = str(slots.get("qualifier", "")).strip().lower()
    today_d = today_for_zoe_tz()
    start, end, scope = _calendar_show_scope(qualifier, today_d)
    try:
        from calendar_read import events_in_window
        from database import get_db_ctx
        async with get_db_ctx() as db:
            # the shared read path: multi-day overlap, repeats expanded, cancelled dropped, household dates
            rows = [{"title": o["title"], "start_date": o["date"], "start_time": o["start_time"], "all_day": o["all_day"]}
                    for o in await events_in_window(db, user_id, start, end)]
    except Exception as exc:
        logger.warning("calendar_show direct execution unavailable: %s", _exc_tag(exc))
        return None

    if not rows:
        return f"You've got nothing on {scope}."
    single_day = start == end
    parts: list[str] = []
    seen: set = set()
    for r in rows:
        title = (r.get("title") or "something").strip()
        st = str(r.get("start_time") or "")
        sd = str(r.get("start_date") or "")
        dedup = (title.lower(), sd, st)
        if dedup in seen:  # identical duplicate event rows → say once
            continue
        seen.add(dedup)
        when = "" if r.get("all_day") else _say_clock(st)
        day = "" if single_day else _spoken_day(sd)
        # "today"/"tomorrow" read better without "on" ("at 9 AM today" not "...on today").
        day_phrase = day if day in ("today", "tomorrow") else (f"on {day}" if day else "")
        bits = [title]
        if when:
            bits.append(f"at {when}")
        if day_phrase:
            bits.append(day_phrase)
        parts.append(" ".join(bits))
    n = len(parts)
    lead = f"You've got {n} thing{'s' if n != 1 else ''} on {scope}: "
    return lead + ("; ".join(parts) if n > 1 else parts[0]) + "."


async def _notify_ui_channel(channel: str, event_type: str, data: dict) -> None:
    """Best-effort UI push mirroring mcp_server's per-tool notifications
    (calendar/notes/journal/all). Never raises: a broadcast failure must not
    turn a successful DB write into ok:false. Imported lazily so intent_router
    doesn't hard-depend on mcp_server."""
    try:
        from mcp_server import _notify_ui

        await _notify_ui(channel, event_type, data)
    except Exception as exc:  # noqa: BLE001 — UI push is advisory only
        logger.debug("%s UI notify skipped: %s", channel, _exc_tag(exc))
def _zoe_now():
    """The household wall clock (ZOE_TIMEZONE) — one seam tests can freeze."""
    from datetime import datetime
    from time_utils import zoe_timezone

    return datetime.now(zoe_timezone())


def _past_event_note(start_date: str, start_time: Optional[str], now) -> str:
    """' That time has already passed today.' / ' That date is already in the
    past.' when the event the user EXPLICITLY dated is behind the household clock
    `now`, else '' — the booking stays where they said; the reply just says so."""
    today = now.date().isoformat()
    if start_date < today:
        return " That date is already in the past."
    if start_date == today and start_time and start_time < now.strftime("%H:%M"):
        return " That time has already passed today."
    return ""


async def _execute_calendar_create_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    """Create a calendar event straight through the DB, mirroring mcp_server's
    calendar_create_event tool (same events columns, category default 'general',
    visibility 'family' except a health event, which is 'personal' - calendar_service), for the acting user. Slots are normalised with _parse_date/_parse_time. Unlike the note/journal/
    people executors there is deliberately NO MemPalace mirror here — mcp_server's
    calendar_create_event tool doesn't write one either, so matching it means
    omitting it. Returns a confirming string on success; None only on genuine
    failure (so ok:false still means real failure)."""
    slots = intent.slots or {}
    if slots.get("date_unread"):      # a date was said that is not one real day: nothing is written, she asks
        return str(slots["date_unread"])
    title = str(slots.get("title") or "").strip()
    try:
        from calendar_service import BareTitle, is_bare_title
        if is_bare_title(title):      # a day alone is never an event: nothing is written, she asks what to call it
            return BareTitle().line()
    except Exception as exc:      # noqa: BLE001 - the door cannot load: the next block answers as main did
        logger.debug("calendar title check unavailable: %s", _exc_tag(exc))
        if not title:
            return None
    raw_date = slots.get("date")
    now = _zoe_now()
    if raw_date:
        # household clock, not the server's date (same anchor as reminders)
        start_date = _parse_date(str(raw_date), today=now.date()) or None
        logger.info("CALENDAR_CREATE date_raw=%s resolved=%s", _utt_tag(str(raw_date or "")), start_date)     # a tag, not the words
        if not start_date:
            # A date WAS given but couldn't be parsed — fail rather than silently
            # dropping it onto today, which would land the event on a day the user
            # didn't intend. (Distinct from the no-date case below.)
            return None
    else:
        # No day given → default to TODAY. A natural quick-add like "add lunch with
        # Jess at 12pm" means today; asking "which day?" every time is worse UX than
        # defaulting. The confirmation names the day ("...today at 12 PM"), so the
        # user can move it if they meant otherwise.
        start_date = now.date().isoformat()
    start_time = _parse_time(str(slots.get("time") or "")) if slots.get("time") else None
    category = str(slots.get("category") or "general").strip() or "general"
    try:
        from calendar_service import EventRefused, conversational_visibility, create_event_record, stamps_now
    except Exception as exc:      # the door cannot load: main's answer (the generic handler below, None) - never an unbound name
        logger.warning("calendar_create direct execution unavailable: %s", _exc_tag(exc))
        return None
    try:
        from database import get_db_ctx

        if stamps_at is None:         # the request's own snapshot when ``execute_intent`` took one; only a direct call takes one HERE
            stamps_at = stamps_now()      # the Zoe OS calendar door: stamped before anything is awaited
        async with get_db_ctx() as db:
            record = await create_event_record(
                db,
                user_id=user_id,
                title=title,
                start_date=start_date,
                start_time=start_time,
                category=category,
                all_day=not start_time,
                # a health event written from a conversation is personal (calendar_service)
                visibility=conversational_visibility(title, category),
                actor=user_id,
                stamps_at=stamps_at,
            )
        event_id = record["id"]
        await _notify_ui_channel(
            "calendar", "event_created",
            {"id": event_id, "title": title, "start_date": start_date,
             "start_time": start_time, "category": category},
        )
        day = _spoken_day(start_date)
        when = day if day in ("today", "tomorrow") else f"on {day}"
        clock = _say_clock(start_time) if start_time else ""
        when_phrase = f"{when} at {clock}" if clock else when
        return f"Added {title} to your calendar {when_phrase}.{_past_event_note(start_date, start_time, now)}"
    except EventRefused as exc:      # the Zoe OS kernel said no (ZOE_OS_CALENDAR=kernel): final, nothing was written, said plainly
        return exc.line()
    except Exception as exc:
        logger.warning("calendar_create direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_note_create_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    """Save a note straight through the DB, mirroring mcp_server's note_create
    tool (same notes columns, category default 'general', visibility 'personal',
    and best-effort MemPalace mirror via routers.notes._store_note_memory) for
    the acting user. Returns a confirming
    string on success; None only on genuine failure."""
    slots = intent.slots or {}
    content = str(slots.get("content") or "").strip()
    if not content:
        return None
    title = slots.get("title")
    title = str(title).strip() if title else None
    category = str(slots.get("category") or "general").strip() or "general"
    cannot_load = None
    try:
        import note_service
    except Exception as exc:      # the door cannot load. Not answered HERE: with the door's module loaded inside the store's
        note_service, cannot_load = None, exc      # context (as before this door asked the kernel) the store was opened first
    try:
        from database import get_db_ctx

        if cannot_load is None and stamps_at is None:      # the request's own snapshot when it was handed in; else taken HERE
            stamps_at = note_service.stamps_now()      # the Zoe OS notes door: stamped before anything is awaited
        note_id = str(uuid.uuid4())
        async with get_db_ctx() as db:
            if cannot_load is not None:      # the same order as before: the store is opened, THEN the failed load ends it (None)
                raise cannot_load
            await note_service.said_note_record(db, note_id=note_id, user_id=user_id, title=title, content=content, category=category,
                                                stamps_at=stamps_at)
            # Mirror mcp_server: best-effort MemPalace write inside the same
            # session, never fatal to the note write itself.
            try:
                from routers.notes import _store_note_memory  # type: ignore

                await _store_note_memory(
                    db, user_id,
                    {"id": note_id, "title": title, "category": category, "content": content},
                    "created",
                )
            except Exception as mem_exc:  # noqa: BLE001 — memory mirror is advisory
                logger.debug("note_create memory mirror skipped: %s", _exc_tag(mem_exc))
        import write_receipts

        write_receipts.record(user_id, "note", note_id, "note_create_direct")
        await _notify_ui_channel(
            "notes", "note_created", {"id": note_id, "title": title, "category": category},
        )
        return "Saved your note."
    except (note_service.NoteRefused if note_service is not None else ()) as exc:      # the Zoe OS kernel said no (ZOE_OS_NOTES=kernel): final, nothing was written
        return exc.line()
    except Exception as exc:
        logger.warning("note_create direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_journal_create_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    """Write a journal entry straight through the DB, mirroring mcp_server's
    journal_create_entry tool (same journal_entries columns, comma-split tags
    JSON, visibility 'personal', deleted 0, best-effort MemPalace mirror) for
    the acting user. Returns a confirming
    string on success; None only on genuine failure."""
    slots = intent.slots or {}
    content = str(slots.get("content") or "").strip()
    if not content:
        return None
    title = slots.get("title")
    title = str(title).strip() if title else None
    mood = slots.get("mood") or None
    mood_score = slots.get("mood_score")
    tags_str = slots.get("tags")
    tags_json = (
        json.dumps([t.strip() for t in str(tags_str).split(",")]) if tags_str else None
    )
    cannot_load = None
    try:
        import journal_service
    except Exception as exc:      # the door cannot load. Not answered HERE: with the door's module loaded inside the store's
        journal_service, cannot_load = None, exc      # context (as before this door asked the kernel) the store was opened first
    try:
        from database import get_db_ctx

        if cannot_load is None and stamps_at is None:      # the request's own snapshot when it was handed in; else taken HERE
            stamps_at = journal_service.stamps_now()      # the Zoe OS journal door: stamped before anything is awaited
        entry_id = str(uuid.uuid4())
        async with get_db_ctx() as db:
            if cannot_load is not None:      # the same order as before: the store is opened, THEN the failed load ends it (None)
                raise cannot_load
            await journal_service.said_entry_record(db, entry_id=entry_id, user_id=user_id, content=content, title=title, mood=mood,
                                                    mood_score=mood_score, tags_json=tags_json, stamps_at=stamps_at)
            try:
                from routers.journal import _store_journal_memory  # type: ignore

                await _store_journal_memory(
                    db, user_id,
                    {"id": entry_id, "title": title, "mood": mood,
                     "content": content, "mood_score": mood_score},
                    "created",
                )
            except Exception as mem_exc:  # noqa: BLE001 — memory mirror is advisory
                logger.debug("journal_create memory mirror skipped: %s", _exc_tag(mem_exc))
        await _notify_ui_channel(
            "journal", "entry_created", {"id": entry_id, "title": title, "mood": mood},
        )
        return "Saved your journal entry."
    except (journal_service.JournalRefused if journal_service is not None else ()) as exc:      # the Zoe OS kernel said no (ZOE_OS_JOURNAL=kernel): final, nothing was written
        return exc.line()
    except Exception as exc:
        logger.warning("journal_create direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_people_create_direct(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> Optional[str]:
    """Create a person straight through the DB, mirroring mcp_server's
    people_create tool (same people columns, circle default 'circle', context
    default 'personal', visibility 'family', best-effort MemPalace mirror) for
    the acting user. Returns a
    confirming string on success; None only on genuine failure."""
    slots = intent.slots or {}
    name = str(slots.get("name") or "").strip()
    if not name:
        return None
    relationship = slots.get("relationship") or None
    # A name that is only a relation ("my boss") is not a name: ask, don't save a
    # contact called "My Boss". A relation phrase wrapped around a real name
    # ("my brother Kyle", from the regex lane OR the brain's people tool, which
    # defaults the relationship to 'friend') becomes name + relationship.
    _bare_rel = _cc.bare_relation_phrase(name)
    if _bare_rel:
        return f"What's your {_bare_rel}'s name?"
    _clean_name, _phrase_rel = _cc.split_relation_from_name(name)
    if _phrase_rel and _clean_name:
        name = _clean_name
        relationship = _cc.merge_relationship(relationship, _phrase_rel)
    conversational = _cc.conversational_enabled()
    # 'circle' = valid middle tier (inner|circle|public); people.circle is NOT
    # NULL so it needs a value (a NULL default made this direct INSERT fail).
    circle = str(slots.get("circle") or "").strip() or "circle"
    context = str(slots.get("context") or "personal").strip() or "personal"
    # Private by default — a contact created by voice/chat should not be shared
    # with the whole family unless asked. Owner still sees it (people reads are
    # `visibility='family' OR user_id=caller`). Mirrors PR #1177.
    visibility = str(slots.get("visibility") or "").strip() or "personal"
    try:
        from database import get_db_ctx

        if stamps_at is None:         # the request's own snapshot when it was handed in; only a direct call takes one HERE
            stamps_at = people_service.stamps_now()      # the Zoe OS contacts door: stamped before anything is awaited
        person_id = str(uuid.uuid4())
        async with get_db_ctx() as db:
            # Ensure the acting user exists first. The intent-dispatch path the
            # flue brain's tools use does NOT run _ensure_user_and_chat_session
            # (the chat path's guard), so an authed identity that only has
            # MemPalace memories but no `users` row would violate
            # people_user_id_fkey and persist nothing. Mirror the chat path's upsert so contact
            # creation works for any acting identity.
            await db.execute(
                "INSERT INTO users (id, name, role) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (user_id, user_id, "member"),
            )
            # Dedupe by name (case-insensitive) — a double-tap Add / retry (or a
            # re-issued voice command) must not create a second row. Mirrors the
            # pending-suggestion accept flow's dedup. Idempotent: returns a truthy
            # confirmation so the caller treats it as success.
            dup_cursor = await db.execute(
                "SELECT id FROM people WHERE user_id = ? AND lower(name) = lower(?)"
                " AND (deleted = 0 OR deleted IS NULL) LIMIT 1",
                (user_id, name),
            )
            if await dup_cursor.fetchone():
                rel_phrase = f" as your {relationship}" if relationship else ""
                return f"You already have {name}{rel_phrase} in your contacts."
            if conversational and not slots.get("force_new"):
                # A first-name-only contact and a fuller record of the same
                # first name + relation are one person: never mint a second row.
                merged = await _merge_into_same_person(
                    db, user_id, name, relationship,
                    can_ask=not slots.get("no_followup"), stamps_at=stamps_at)
                if merged:
                    return merged
            await people_service.write_contact(
                db, "said_create",
                (person_id, user_id, name, relationship, None, None, None, None,
                 visibility, circle, context),
                actor=user_id, person_id=person_id, owner=user_id, visibility=visibility, stamps_at=stamps_at,
            )
            try:
                from routers.people import _store_person_memory  # type: ignore

                await _store_person_memory(
                    db, user_id,
                    {"id": person_id, "name": name, "relationship": relationship,
                     "birthday": None, "phone": None, "email": None, "notes": None},
                    "created",
                )
            except Exception as mem_exc:  # noqa: BLE001 — memory mirror is advisory
                logger.debug("people_create memory mirror skipped: %s", _exc_tag(mem_exc))
        await _notify_ui_channel(
            "all", "people:created",
            {"id": person_id, "name": name, "relationship": relationship},
        )
        if conversational:
            return _cc.format_created(name, relationship)
        rel_phrase = f" as your {relationship}" if relationship else ""
        return f"Added {name}{rel_phrase} to your contacts."
    except people_service.ContactRefused as exc:      # the Zoe OS kernel said no (ZOE_OS_PEOPLE=kernel): final, nothing was written
        return exc.line()
    except Exception as exc:
        logger.warning("people_create direct execution unavailable: %s", _exc_tag(exc))
        return None


def _and_list(items: list[str]) -> str:
    return _cc.join_and([i for i in items if i])


async def _execute_pending_offer_batch(intent: Intent, user_id: str, *, acting: "Optional[memory_actor.Acting]" = None,
                                       stamps_at: Optional[dict] = None) -> str:
    """ZOE_CONTACT_OFFER_BATCH: act on the WHOLE surfaced offer set from one
    reply. Each offer still goes through the sanctioned per-row path
    (execute_suggestion / mark_resolved); only the fan-out and the wording are
    new. Failures are named, never reported as saved."""
    from pending_suggestions import execute_suggestion, mark_resolved

    slots = intent.slots or {}
    ids = [i for i in (slots.get("suggestion_ids") or []) if i]
    names = list(slots.get("names") or [])
    names += [""] * (len(ids) - len(names))
    drop_ids = [i for i in (slots.get("dismiss_ids") or []) if i]
    drop_names = list(slots.get("dismiss_names") or [])
    drop_names += [""] * (len(drop_ids) - len(drop_names))
    if intent.name == "pending_offer_dismiss":
        done = [n or "them" for i, n in zip(ids, names) if await mark_resolved(i, user_id, acting=acting)]
        if not done:
            return ("I tried to drop those offers but couldn't update them just now — "
                    "if I ask again, another no will clear them.")
        return f"No problem — I won't save {_and_list(done)} as contacts."
    saved: list[str] = []
    failed: list[str] = []
    notes: list[str] = []  # already-have / updated / same-person question: not "added"
    for sid, nm in zip(ids, names):
        res = await execute_suggestion(sid, user_id, acting=acting, stamps_at=stamps_at)
        if not res.get("ok"):
            failed.append(nm or "them")
            logger.info("pending_offer_accept(batch) failed user=%s err=%s", user_id, res.get("error"))
            continue
        note = _accept_note(res.get("result") or {}, user_id)
        (notes if note else saved).append(note or nm or "them")
    dropped = [n for i, n in zip(drop_ids, drop_names) if await mark_resolved(i, user_id, acting=acting)]
    if saved:
        out = f"Done — I've added {_and_list(saved)} to your contacts."
    elif notes:
        out = ""
    else:
        out = "I couldn't save them as contacts just now — you can add them from the People panel."
    if notes:
        out = f"{out} {' '.join(notes)}".strip()
    if saved and failed:
        out += f" I couldn't save {_and_list(failed)} just now — you can add them from the People panel."
    if dropped:
        out += f" I've left {_and_list(dropped)} out."
    return out


def _accept_note(result: dict, user_id: str) -> Optional[str]:
    """The honest line for an accepted offer that did NOT create a new row
    (execute_suggestion under ZOE_CONTACTS_CONVERSATIONAL), or None when it did
    (or the legacy path ran). A same-person question is queued for the reply."""
    name, rel = str(result.get("name") or ""), result.get("relationship")
    if result.get("existing_name"):
        return same_person_reply_text("existing_fuller", [{"name": result["existing_name"]}], name, rel)
    if result.get("ambiguous"):
        return same_person_reply_text("ambiguous", [{"name": n} for n in result["ambiguous"]], name, rel)
    if result.get("upgraded_from"):
        return same_person_reply_text("upgrade", [{"name": result["upgraded_from"]}], name, rel)
    if result.get("ask_same_person"):
        stub = result["ask_same_person"]
        return _remember_same_person_question(user_id, stub, name, rel)
    return None


def _rel_suffix(rel: Optional[str]) -> str:
    rel = (rel or "").strip()
    return f", your {rel}" if rel else ""


def same_person_reply_text(verdict: str, hits: list[dict], name: str,
                           relationship: Optional[str]) -> Optional[str]:
    """The user-facing line for a non-'new' decide_same_person verdict whose
    side effects (if any) have already happened; None for 'new'."""
    if verdict == "existing_fuller":
        h = hits[0]
        return f"You already have {h['name']} in your contacts{_rel_suffix(h.get('relationship') or relationship)}."
    if verdict == "ambiguous":
        return (f"You already have {_and_list([h['name'] for h in hits])} in your contacts. "
                "Which one do you mean?")
    if verdict == "upgrade":
        return (f"I already had a {hits[0]['name']} saved, so I've updated that contact to "
                f"{name}{_rel_suffix(relationship)} rather than adding a second one.")
    if verdict == "ask":
        return _cc.same_person_question(hits[0]["name"], name)
    return None


def _remember_same_person_question(user_id: str, stub: dict, name: str,
                                   relationship: Optional[str]) -> str:
    """Queue the 'is X the same person?' question so a following yes/no is bound
    to it (and only if the previous assistant message really ended with it)."""
    q = _cc.same_person_question(stub["name"], name)
    _cc.remember_same_person(user_id, {
        "stub_id": str(stub["id"]), "stub_name": stub["name"], "name": name,
        "relationship": relationship, "question": q,
    })
    return q


async def _merge_into_same_person(db, user_id: str, name: str,
                                  relationship: Optional[str],
                                  can_ask: bool = True, *, stamps_at: Optional[dict]) -> Optional[str]:
    """Flag ZOE_CONTACTS_CONVERSATIONAL: the reply for a save that matches an
    existing contact of the same first name + compatible relation, or None when
    it is a genuinely new person (see contacts_conversation.decide_same_person).

      * the new name is the shorter form of ONE fuller contact -> say so, write nothing;
      * of SEVERAL fuller contacts (Caitlin Farrell / Caitlin Hale) -> ask which;
      * an existing first-name-only stub is renamed in place ONLY when nothing can
        be lost (specific equal relationship, no phone/email/notes, no linked
        memories); a NULL/'friend' stub or one with data may be a different
        person, so it is ASKED about ("is Dan Murphy the same person?") and
        renamed only on a yes (people_same_person_reply).

    ``stamps_at``: the CALLER's ``people_service.stamps_now()``, taken before this reads the contacts (the Zoe OS contacts door
    orders the rename against a forget by it; review of #2700: the rename took its own, after this read).
    """
    first = (name.split() or [""])[0]
    cur = await db.execute(
        "SELECT id, name, relationship, phone, email, notes, birthday, how_we_met FROM people"
        " WHERE user_id = ? AND lower(name) LIKE lower(?) ESCAPE '\\'"
        " AND (deleted = 0 OR deleted IS NULL) LIMIT 20",
        (user_id, f"{_escape_like_pattern(first)}%"),
    )
    rows = [dict(row) for row in await cur.fetchall()]
    stub_ids = [r["id"] for r in rows if len(str(r.get("name", "")).split()) == 1]
    linked = await _cc.linked_memory_ids(user_id, stub_ids) if stub_ids else set()
    verdict, hits = _cc.decide_same_person(name, relationship, rows, frozenset(linked))
    if verdict == "upgrade":
        await _rename_person_row(db, user_id, hits[0]["id"], name, relationship, stamps_at=stamps_at)
    elif verdict == "ask":
        if not can_ask:
            # A channel that cannot bind the user's next turn to a queued question
            # (livekit fast tier): say what was NOT done, write nothing, queue nothing.
            return (f"I already have a {hits[0]['name']} saved, so I haven't added {name}. "
                    f"Ask me in chat to add {name} and I'll check if it's the same person.")
        _remember_same_person_question(user_id, hits[0], name, relationship)
    return same_person_reply_text(verdict, hits, name, relationship)


async def _rename_person_row(db, user_id: str, person_id: str, name: str,
                             relationship: Optional[str], *, stamps_at: Optional[dict]) -> None:
    """Rename a contact in place: name, relationship (kept when none given),
    is_partial cleared (it is a full contact now), memory mirror refreshed.
    ``stamps_at``: the caller's ``people_service.stamps_now()``, taken before it read the contact (the Zoe OS contacts door;
    the statement names the member: their own contact). A kernel refusal raises ``people_service.ContactRefused``."""
    from datetime import datetime, timezone

    await people_service.write_contact(
        db, "said_rename",
        (name, relationship or None, datetime.now(timezone.utc).isoformat(), person_id, user_id),
        actor=user_id, person_id=person_id, owner=user_id, stamps_at=stamps_at,
    )
    await _notify_ui_channel(
        "all", "people:updated", {"id": person_id, "name": name, "relationship": relationship or None})
    await _cc.refresh_person_mirror(user_id, person_id, name, relationship)


async def _execute_same_person_reply(intent: Intent, user_id: str, *, stamps_at: Optional[dict] = None) -> str:
    """The user answered 'is <new name> the same person as <stub>?'."""
    # the Zoe OS contacts door: stamped before anything is awaited (the stub was read on the turn that asked; this reply is the
    # member acting now, so a forget confirmed in between orders before it, like any later act of theirs). A snapshot the
    # request's entry point already took (``execute_intent``) is the one used; only a direct call takes one HERE.
    if stamps_at is None:
        stamps_at = people_service.stamps_now()
    slots = intent.slots or {}
    _cc.pop_same_person(user_id)
    name, rel = str(slots.get("name") or ""), slots.get("relationship") or None
    stub_name = str(slots.get("stub_name") or "")
    if slots.get("confirm"):
        from database import get_db_ctx

        try:
            async with get_db_ctx() as db:
                await _rename_person_row(db, user_id, str(slots.get("stub_id")), name, rel, stamps_at=stamps_at)
        except people_service.ContactRefused as exc:      # the Zoe OS kernel said no (ZOE_OS_PEOPLE=kernel): final, nothing written
            out = exc.line()                              # (review of #2700: this crashed the voice turn instead of saying so)
        else:
            out = f"Done — I've updated {stub_name} to {name}{_rel_suffix(rel)}."
    else:
        out = await _execute_people_create_direct(
            Intent("people_create", {"name": name, "relationship": rel, "force_new": True}), user_id, stamps_at=stamps_at) \
            or f"I couldn't add {name} just now."
    nxt = _cc.peek_same_person(user_id)
    return f"{out} {nxt['question']}" if nxt else out




_NOTE_LIST_RE = re.compile(
    r"^(?:(?:hey |ok |okay )?zoe[, ]+)?(?:"
    r"what(?:'s| is| are)?(?: all)?(?: of)?(?: the)? (?:notes|sticky notes) (?:do )?(?:i|we) have(?: (?:saved|stored|written|on file))?"
    r"|what(?:'s| is| are) in my notes"
    r"|(?:show|list|read|tell|give)(?: me)?(?: all)?(?: of)? (?:my|the) (?:sticky )?notes(?: (?:back|out))?(?: to me)?"
    r"|(?:show|list|read) (?:me )?(?:all )?(?:the )?notes (?:i|we) (?:have|made|saved|wrote|wrote down)"
    r"|do i have any notes"
    r"|(?:list|show|read) (?:out )?(?:all )?(?:my )?notes"
    r")(?: please)?[?.! ]*$"
)


async def _execute_note_list_direct(intent: Intent, user_id: str) -> Optional[str]:
    """List the member's own notes (``notes.user_id`` = the author, not deleted: the same rows note_search can see).
    Reading is never gated by the kernel notes door. Empty is a valid answer: "You don't have any notes." Returns None
    only on a genuine failure (the brain then answers, but never from a contact's notes: see zoe_memory_compose)."""
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT id, title, content, category, created_at FROM notes"
                " WHERE user_id = ? AND deleted = 0 ORDER BY created_at DESC LIMIT 10",
                (user_id,),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
        return _format_response(intent, json.dumps({"notes": rows}, default=str))
    except Exception as exc:
        logger.warning("note_list direct execution unavailable: %s", type(exc).__name__)  # class only: a DB error can carry query text and note content
        return None


async def _execute_note_search_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Search the user's notes straight from the DB (mirrors mcp_server's
    note_search query) so 'search my notes for X' surfaces the user's OWN notes.

    It binds the acting user_id in
    trusted code, exactly like the note_create direct executor. Returns the
    formatted response, or None on genuine failure."""
    slots = intent.slots or {}
    query = str(slots.get("query") or "").strip()
    if not query:
        return None
    try:
        from database import get_db_ctx

        like = f"%{_escape_like_pattern(query)}%"
        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT id, title, content, category, created_at FROM notes"
                " WHERE (title ILIKE ? ESCAPE '\\' OR content ILIKE ? ESCAPE '\\')"
                " AND user_id = ? AND deleted = 0 LIMIT 10",
                (like, like, user_id),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
        return _format_response(intent, json.dumps({"notes": rows}, default=str))
    except Exception as exc:
        logger.warning("note_search direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _execute_people_search_direct(intent: Intent, user_id: str) -> Optional[str]:
    """Look up the user's contacts straight from the DB (mirrors mcp_server's
    people_search query) so 'who is X' surfaces the user's OWN contacts.

    Binds the acting user_id in trusted code, mirroring the people_create direct
    executor. Returns the formatted response, or None on genuine failure.

    The query is classified before it is searched (contacts_conversation):
    "in my contacts" / "on my contacts" is a LIST-ALL request and a clause
    ("flying in on thursday") is not a name at all - neither is ever run as a
    name search (live 2026-10-04: `No contacts found for "in my contacts"`).
    """
    slots = intent.slots or {}
    raw_query = str(slots.get("query") or "").strip()
    kind, query = _cc.classify_contacts_query(raw_query) if raw_query else ("list", "")
    if kind == "none":
        return "I'm not sure who you mean. What name should I look up?"
    conversational = _cc.conversational_enabled()
    cols = "id, name, relationship, birthday, phone, email" + (", notes" if conversational else "")
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            if kind == "name":
                like = f"%{_escape_like_pattern(query)}%"
                cursor = await db.execute(
                    f"SELECT {cols} FROM people"
                    " WHERE name ILIKE ? ESCAPE '\\' AND user_id = ? AND deleted = 0 LIMIT 10",
                    (like, user_id),
                )
            elif kind == "rel":
                # "who is my son": match the RELATIONSHIP field only, whole value,
                # any spelling of the relation (mum/mom/mother). Never the name
                # (Jason, Mason) and never a substring (grandson, grandmother).
                aliases = _cc.relation_aliases(query)
                marks = ",".join("?" * len(aliases))
                cursor = await db.execute(
                    f"SELECT {cols} FROM people"
                    f" WHERE lower(trim(relationship)) IN ({marks})"
                    " AND user_id = ? AND deleted = 0 ORDER BY name LIMIT 10",
                    (*aliases, user_id),
                )
            else:
                # Empty query = "show my contacts" / "open contacts page"
                # navigation. List the acting user's OWN contacts directly —
                # never return None here (None reads as a failure).
                cursor = await db.execute(
                    f"SELECT {cols} FROM people"
                    " WHERE user_id = ? AND deleted = 0 ORDER BY name LIMIT "
                    + ("200" if conversational or slots.get("mode") == "count" else "20"),
                    (user_id,),
                )
            rows = [dict(r) for r in await cursor.fetchall()]
        if not rows and kind == "name" and slots.get("via") == "who_is":
            return None     # not a contact: memory / the people graph / a pet may know them, so the brain answers with the packet
        if slots.get("mode") == "count":
            # "how many contacts do I have": the number, short (TTS reads this out).
            n = len(_cc.collapse_duplicates(rows)) if conversational else len(rows)
            return _cc.format_count(n, capped=len(rows) >= 200)
        # The user's own word for a relation ("mum"), echoed in the reply.
        word = _cc.query_core_phrase(raw_query) if kind == "rel" else ""
        if conversational:
            if kind == "list":
                return _cc.format_contact_list(rows)
            people = _cc.collapse_duplicates(rows)
            facts: dict[str, list[str]] = {}
            if len(people) == 1:
                facts[str(people[0].get("id"))] = await _contact_facts(user_id, people[0])
            return _cc.format_lookup(people, f"my {word}" if word else query, facts, relation_word=word)
        return _format_response(
            Intent("people_search", {"query": word or query}), json.dumps({"people": rows}, default=str))
    except Exception as exc:
        logger.warning("people_search direct execution unavailable: %s", _exc_tag(exc))
        return None


async def _contact_facts(user_id: str, person: dict, limit: int = 2) -> list[str]:
    """Top stored facts about one contact, for a sentence-shaped lookup: memory
    rows linked to the person (entity_id = people.id, including any first-name
    stub folded into this record), then the contact's own notes / birthday.
    Best-effort and time-boxed - a slow or failed memory read just means a
    shorter answer, never a failed lookup."""
    name = str(person.get("name") or "")
    ids = [str(person.get("id") or "")] + [str(i) for i in person.get("_merged_ids", [])]
    out: list[str] = []
    seen: set[str] = set()

    def _add(clause: str) -> None:
        key = re.sub(r"\W+", " ", clause).strip().lower()
        if clause and key and key not in seen and len(out) < limit:
            seen.add(key)
            out.append(clause)

    try:
        from memory_service import get_memory_service

        refs = await asyncio.wait_for(
            get_memory_service().list_by_entity(user_id, [i for i in ids if i]), timeout=2.0)
        refs = sorted(refs, key=lambda r: str((r.metadata or {}).get("added_at") or ""), reverse=True)
        for r in refs:
            text = str(getattr(r, "text", "") or "")
            if not text or re.match(r"^\s*person in contacts\b", text, re.IGNORECASE):
                continue  # the contact-card mirror, not a fact about them
            _add(_cc.fact_clause(text, name, str((r.metadata or {}).get("pattern_type") or "")))
    except Exception as exc:  # noqa: BLE001 - facts are an embellishment
        logger.debug("contact facts: memory read skipped: %s", type(exc).__name__)
    notes = re.sub(r"\s+", " ", str(person.get("notes") or "")).strip()
    if notes:
        _add(notes.split(". ")[0][:120].rstrip("."))
    if person.get("birthday"):
        _add(f"{(name.split() or ['They'])[0]}'s birthday is {person['birthday']}")
    return out


# Personal-data intents an anonymous (guest) session may not touch via CHAT.
# Mirrors the voice path's identity gate (skybridge_intent_requires_identity:
# calendar/lists/people) — before this, anonymous /api/chat/ calls could write
# family-visible guest calendar/list rows the panel then displayed (operator
# ask 2026-07-13: "make chat require sign-in like voice"). Reminders and
# memory writes are included: both persist personal data under the identity.
_GUEST_GATED_INTENTS = (
    "list_add", "list_remove", "list_show", "list_rename",
    "calendar_create", "calendar_show",
    "people_", "person_",
    "reminder_create", "reminder_list", "reminder_cancel",
    "memory_",   # remember/store/forget/count — all personal memory
    "note_create", "note_search", "note_list",
    "journal_",   # create + streak/prompt reads — a guest's journal doesn't exist
    "transaction_create", "transaction_summary",
)


# The list intents a PANEL guest may run (on household lists only); every other gated intent still needs a signed-in member.
_GUEST_HOUSEHOLD_INTENTS = frozenset({"list_add", "list_remove", "list_show", "list_rename"})


def _is_guest_identity(user_id: str | None) -> bool:
    u = (user_id or "").strip()
    # every sentinel (user_filters.GUEST_USERS - "anonymous" / "voice-daemon" used to slip through) + per-device guest ids
    from user_filters import is_unidentified

    return is_unidentified(u) or u.lower().startswith("guest-")


async def _speculative_side_effect_barrier(intent_name: str) -> None:
    """B1.1 phase 2: on a SPECULATIVE voice turn (transcript of a prefix, verdict
    pending) hold every non-read intent until the daemon's verdict — run it on
    commit, drop it on cancel (``SpeculativeTurnCancelled`` propagates on
    purpose). A no-op for every other turn: nothing is bound."""
    try:
        import voice_speculation as _vs
    except Exception:  # pragma: no cover - module is in-tree
        return
    if _vs.bound_gate() is None or _vs.intent_is_speculation_safe(intent_name):
        return
    await _vs.await_commit(f"intent:{intent_name}")


_REMEMBER_IMPERATIVE_RE = re.compile(
    r"^\s*(?:(?:please|hey|ok|okay|zoe|and|also)[,\s]+)*(?:remember|note|make a note|keep in mind|"
    r"don['’]?t forget|do not forget|save|store)\b", re.IGNORECASE)


_FORGET_CASCADE_INCOMPLETE = (
    "I couldn't finish clearing everything I'd worked out from that just now (my summary of you, your contacts or my notes), "
    "so I can't say it's forgotten yet. Please tell me again in a moment.")


class _NoPlan:
    """The entity forget's plan stand-in when no approved row matched: nothing is parked, but an erase's result is recorded
    (``removed``: rows it took) and a failure is a no-op, like the real plan's ``failed`` with nothing parked. Pure."""

    def __init__(self) -> None:
        self.removed = 0

    def note_erase(self, *, result: Any = None) -> None:
        if isinstance(result, dict):
            self.removed += int(result.get("rows_removed") or 0)

    def failed(self) -> None:
        return None


async def _forget_entity_unconfirmed(user_id: str) -> str:
    """An entity forget stopped before its cascade ran. Two durable records finish it
    even if the member never repeats it: the planned rows are parked before the archive (``pending-erases.json``, finished by
    the shadow's replay), and EVERY cascade step is left pending here (``memory_forget_cascade``'s own markers, no name), so the next
    healthy retry pass clears the derived stores from the ledger. Never raises."""
    try:
        import memory_forget_cascade
        await memory_forget_cascade.mark_all_pending(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("memory_forget_entity: cascade retry not recorded (%s)", type(exc).__name__)
    return _FORGET_CASCADE_INCOMPLETE


async def _forget_cascade_note(user_id: str, name: str) -> tuple[str, bool]:
    """Run the forget cascade (memory_forget_cascade): ``(sentence saying what it did or '', complete)``. The spoken part is honest:
    it names only what was actually removed. ``complete`` is False when a derived store could not be cleared (a lost or exhausted
    pool, a failed query): the caller must then NOT report the forget as done - say it again redoes the whole idempotent forget
    (forgotten means forever). Never raises."""
    try:
        from memory_forget_cascade import cascade_forget
        c = await cascade_forget(user_id, name)
    except Exception as exc:
        logger.error("memory_forget_entity: cascade failed (%s)", type(exc).__name__)
        return "", False
    if not c.complete:
        return "", False
    if c.people and c.summary_cleared:
        return (" I've also removed them from your contacts and your summary"
                " — say 'keep the contact' to undo."), True
    if c.people:
        return " I've also removed them from your contacts — say 'keep the contact' to undo.", True
    if c.summary_cleared:
        return " I've also cleared them from your summary.", True
    return "", True


def _forget_permanence_note() -> str:
    """'' when the forget ledger can make a name forget permanent; else the fixed honest line (memory_forgotten.UNCONFIGURED_NOTE).
    A ledger module that cannot even be loaded is unconfigured too. Never raises."""
    try:
        import memory_forgotten
        return memory_forgotten.permanence_note()
    except Exception:  # noqa: BLE001
        return (" But I can't promise it stays forgotten until my forget setting is fixed. "
                "Please tell whoever looks after me.")


async def _forget_alias_note(user_id: str, name: str, svc: Any) -> str:
    """The forget-alias sweep (memory_forget_alias): the sentence asking about the first misspelling of ``name`` ('' when none / off / shadow).
    Never forgets anything on its own, never raises."""
    try:
        import memory_forget_alias
        return await memory_forget_alias.offer(user_id, name, svc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_forget_entity: alias sweep failed (%s)", type(exc).__name__)
        return ""


FORGET_WHICH_REPLY = "Which thing should I forget? Tell me what it was and I'll forget it."
FORGET_ALREADY_REPLY = "That's already forgotten."
FORGET_STORE_DOWN_REPLY = ("I couldn't reach the memory store just now, so I can't be sure it's gone. "
                           "I won't save anything new from it - say \"forget that\" again in a minute and I'll finish.")
FORGET_PARTIAL_REPLY = ("I forgot part of it, but I couldn't remove all of it just now, so some is still saved. "
                        "Say \"forget that\" again in a minute and I'll finish.")


def _forget_preview(text: str) -> str:
    preview = " ".join((text or "").split())
    return preview if len(preview) <= 80 else preview[:77].rstrip() + "…"


async def _execute_forget_last(user_id: str, *, acting: "Optional[memory_actor.Acting]" = None) -> str:
    """ "forget that": retract the owner's PREVIOUS TURN (turn_forget) - the rows written from it, its in-flight capture
    (refused from now on), its exact-words index entry and its transcript row (flagged off the record for the nightly
    readers). Rows from any OTHER turn are never touched; with no turn to bind to, ask which thing. Never raises.
    ``acting``: the snapshot of the request when its entry point took one (``execute_intent``); a direct call builds one HERE."""
    if acting is None:
        acting = memory_actor.member(user_id)
    import turn_forget

    turn = turn_forget.previous_turn(user_id)
    if turn is None:
        logger.info("memory_forget_last: user=%s no previous turn - asking", user_id)
        return FORGET_WHICH_REPLY
    if not turn.text:
        return FORGET_ALREADY_REPLY
    text, ts = turn.text, turn.ts
    # FIRST: from here on nothing this turn's capture writes can land (the digest may still be minutes away)
    turn_forget.retract(user_id, turn)
    try:
        from memory_service import get_memory_service
        svc = get_memory_service()
        rows = await turn_forget.rows_from_turn(svc, user_id, text, ts)
    except Exception as exc:  # noqa: BLE001
        logger.info("memory_forget_last: store unavailable (%s)", type(exc).__name__)
        return FORGET_STORE_DOWN_REPLY
    try:    # PARK FIRST (os_shadow.plan_erase): the rows about to be hidden and the words that go after them, durable before any step
        import exact_words as _xw_plan
        import os_shadow as _os_plan
        async def _words_plan() -> dict:
            import conversation_notes
            import memory_value_registry

            found = await _xw_plan.words_plan(user_id, [text], night=True)
            found["notes"] = await conversation_notes.erase_for_text(user_id, text, at=ts, plan_only=True) or ()
            found["values"] = await memory_value_registry.erase_for_turn(user_id, text, row_ids=[r.id for r in rows], plan_only=True) or ()
            return found

        async def _plan_rows() -> list:
            import ask_to_remember

            ids = [r.id for r in rows] + turn_forget.unerased(user_id)
            for row in rows:
                ids += [r.id for r in await ask_to_remember.siblings_of(svc, user_id, row)]
            return list(dict.fromkeys(ids))

        plan = await _os_plan.plan_erase(user_id, rows=_plan_rows, words=_words_plan)
    except Exception as exc:  # noqa: BLE001 - the plan could not be made durable: nothing is started
        logger.warning("memory_forget_last: plan not parked (%s)", type(exc).__name__)
        return FORGET_STORE_DOWN_REPLY
    # what Zoe DERIVED from the turn is OWED before the first row or word goes (durable, no words): an interruption or an early
    # return below leaves the marker, and the retry clears those stores although the words that would identify the copies are gone
    import memory_forget_cascade
    await memory_forget_cascade.owe_derived(user_id)
    gone: list = []
    failed = 0

    async def _reject(row) -> bool:
        try:
            return await svc.review(row.id, decision="reject", actor=user_id, note="forget_last", acting=acting) is not None
        except Exception as exc:  # noqa: BLE001
            plan.failed()
            logger.warning("memory_forget_last: reject failed (%s)", type(exc).__name__)
            return False

    for r in rows:
        if await _reject(r):
            gone.append(r)
        else:
            plan.failed()
            failed += 1
    # "remember that X": the capture's near-identical twin of the owner's verbatim row (same turn) goes too
    try:
        import ask_to_remember as _atr_f

        ids = {r.id for r in gone}
        for r in list(gone):
            for _sib in await _atr_f.siblings_of(svc, user_id, r):
                if _sib.id in ids:
                    continue
                ids.add(_sib.id)
                if await _reject(_sib):
                    gone.append(_sib)
                else:
                    plan.failed()
                    failed += 1
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.info("memory_forget_last: sibling retraction skipped (%s)", type(exc).__name__)
    # A forget like any other: the rejected rows still hold the text, so erase them for real; the owner's words leave the
    # exact-words index, and the saved transcript turn is flagged off the record so the nightly readers never re-mine it.
    # The Zoe OS shadow (os_shadow.py) is forgotten first inside each shared eraser. When it cannot confirm, NOTHING more is erased and
    # the reply is never "forgot": the rejected rows are remembered (turn_forget.keep_unerased) and the target stays, so "forget that"
    # again finishes rows and words once the store answers. Any failed step keeps the plan parked and is never confirmed.
    carried = turn_forget.unerased(user_id)      # rows an earlier, unconfirmed forget of this member already rejected
    erase_ids = [r.id for r in gone] + carried
    finished_earlier = False
    if erase_ids and hasattr(svc, "erase_rows"):
        try:
            from memory_service import physical_erase_enabled
            if physical_erase_enabled():
                erased = await svc.erase_rows(user_id, erase_ids, actor=user_id, reason="forgotten by request (last)", acting=acting)
                plan.note_erase(result=erased)
                await turn_forget.clear_unerased(user_id)
                finished_earlier = bool(carried)
        except Exception as exc:  # noqa: BLE001
            plan.failed()
            logger.warning("memory_forget_last: physical erase failed (%s) - rows stay rejected", type(exc).__name__)
            if await turn_forget.keep_unerased(user_id, erase_ids, exc):
                return FORGET_STORE_DOWN_REPLY
    try:
        import exact_words
        await exact_words.erase_text(user_id, text)
        await exact_words.forget_transcript(user_id, text)
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.warning("memory_forget_last: words erase failed (%s)", type(exc).__name__)
        import os_shadow
        await exact_words.park_transcript(user_id, text, exc)      # the saved turn's flag, by id, for the shadow's replay (unconfirmed only)
        if os_shadow.unconfirmed(exc):
            return FORGET_STORE_DOWN_REPLY
    try:    # the in-process correction memory of that turn (value_correction._REMEMBERED; never raises)
        import value_correction
        value_correction.forget_turns(user_id, [value_correction.turn_id_of(user_id, text)])
        value_correction.forget_in_texts(user_id, [text])
        import correction_apply
        correction_apply.clear_pending(user_id)
    except Exception:  # noqa: BLE001 - in-process memory only: nothing durable is left, so it never fails the plan
        pass
    try:    # a short note about an earlier conversation that rests on the same words goes too (conversation_notes; over-forgets)
        import conversation_notes
        await conversation_notes.erase_for_text(user_id, text, at=ts)
    except Exception as exc:  # noqa: BLE001 - not erased: the reply below says so and "forget that" again finishes it
        plan.failed()
        logger.warning("memory_forget_last: conversation notes erase failed (%s)", type(exc).__name__)
        failed += 1
    try:    # the superseded-value registry (0080): what this turn corrected, and entries tied to the rows it wrote
        import memory_value_registry
        await memory_value_registry.erase_for_turn(user_id, text, row_ids=[r.id for r in rows])
    except Exception as exc:  # noqa: BLE001 - not erased: the reply below says so and "forget that" again finishes it
        plan.failed()
        logger.warning("memory_forget_last: value registry erase failed (%s)", type(exc).__name__)
        failed += 1
    try:    # what Zoe DERIVED from the turn (summaries, loops, queued lines, promises, night notes): no ledger entry walls those
        if not (await memory_forget_cascade.forget_derived(user_id, [text, *(r.text or "" for r in gone)])).complete:
            plan.failed()
            failed += 1
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.warning("memory_forget_last: derived copies not cleared (%s)", type(exc).__name__)
        failed += 1
    try:    # instrument (counts only, read-only): corrections from that turn the in-process memory still holds (0 since #2487)
        import value_correction
        held_log = value_correction.alog_held_after_forget("last", user_id, texts=[text])   # in-process only: never fails the plan
    except Exception:  # noqa: BLE001
        held_log = None
    if held_log is not None:
        await held_log      # never raises and returns at once: any matching runs off the loop, after this forget
    logger.info("memory_forget_last: user=%s rows=%d failed=%d", user_id, len(gone), failed)
    if failed:
        # some of it is still saved: say so, and keep the target so "forget that" again finishes the same turn
        return FORGET_PARTIAL_REPLY if gone else FORGET_STORE_DOWN_REPLY
    if plan.has_failed:
        return FORGET_STORE_DOWN_REPLY
    await plan.ok()      # every step confirmed: the plan leaves the park (a return above left it for the shadow's replay)
    if gone:
        # every row is gone: the turn's words leave the notes (a further "forget that" is "already forgotten"). With no row
        # found the target stays - a store that answered nothing may simply have been down, so a retry must still work.
        turn_forget.mark_forgotten(user_id, turn)
        turn_forget.finished(text)
        more = len(gone) - 1
        tail = f" (and {more} more from what you said there)" if more > 0 else ""
        return f"Done — I forgot: \"{_forget_preview(gone[0].text)}\"{tail}."
    if finished_earlier:
        turn_forget.mark_forgotten(user_id, turn)     # an earlier, unconfirmed "forget that" already rejected this turn's rows: finished now
    elif text.rstrip().endswith("?"):
        return FORGET_WHICH_REPLY       # a question keeps nothing to forget: they mean something else
    turn_forget.finished(text)
    return f"Done — I won't keep what you just said (\"{_forget_preview(text)}\")."


def _own_rows_naming(rows: list, user_id: str, named: Any, seen: set) -> list:
    """The rows of ``rows`` that are ``user_id``'s own (a search can surface a family-visible row of another member: a sweep only ever takes
    the caller's) and name the entity, in their text or in the owner's sentence they CITE ("I gave up the cello", ``memory_retire``: a
    forgotten name must leave no byte of it either). ``named``: ``memory_forgotten.ForgetName``, the lock check's own test. Each id once: ``seen`` is read and added to. Pure otherwise; run in a worker thread."""
    out = []
    for r in rows:
        rid = getattr(r, "id", "") or ""
        md = getattr(r, "metadata", {}) or {}
        if not rid or rid in seen or (md.get("user_id") != user_id and md.get("wing") != user_id):
            continue
        if named.takes(getattr(r, "text", "") or "") or named.takes(str(md.get("retire_quote") or "")):
            seen.add(rid)
            out.append(r)
    return out


async def _record_entity_forget(user_id: str, name: str, *, alias_confirmed: bool = False) -> None:
    """The record of a forget of ``name``: the tombstone and the durable ledger. Never raises; the caller has checked the locks."""
    # Tombstone FIRST — before the lookup — so every exit path is covered:
    # a forget typed before the async extractor has even written the row
    # ("no matches") is exactly the in-flight race the tombstone exists
    # for (Greptile P1). Best-effort; an explicit re-teach clears it.
    try:
        from memory_tombstones import add as _tombstone_add
        _tombstone_add(user_id, name)
    except Exception as exc:
        logger.warning("memory_forget_entity: tombstone failed (%s)", type(exc).__name__)
    # ... and the DURABLE half: the hashed ledger (memory_forgotten) that the nightly digest, the idle
    # pass and every other writer honour after the tombstone's 300 s have gone (ZMB F3). Written for
    # every exit path too; best-effort (the tombstone above still shields the in-flight race).
    try:
        import memory_forgotten
        await memory_forgotten.add(user_id, name, actor=user_id,
                                   scope=memory_forgotten.SCOPE_ALIAS if alias_confirmed
                                   else memory_forgotten.SCOPE_ENTITY)
    except Exception as exc:
        logger.warning("memory_forget_entity: forgotten ledger failed (%s)", type(exc).__name__)


async def _note_forget_session(user_id: str) -> None:
    """A forget is about to run: the brain's own session history of this conversation still holds what is being forgotten, so the
    member's next brain turn starts a fresh sidecar session (forget_session; QA round 7). The epoch file is written on
    forget_session's writer thread, never on the event loop. Never raises."""
    try:
        import forget_session
        await forget_session.rotate(user_id)
    except Exception:  # noqa: BLE001
        pass


def _turn_request_id():
    try:
        from reminder_turn_id import turn_request_id
        return turn_request_id()
    except Exception:  # noqa: BLE001 - the id is a safety net; without it a create is main's
        return None


async def execute_intent(intent: Intent, user_id: str = "guest", *, acting: "Optional[memory_actor.Acting]" = None,
                         stamps_at: Optional[dict] = None) -> Optional[str]:
    # ^ shared write funnel: fail-open to least-privilege guest, not admin, when a
    #   caller omits identity (#1021/#1032 posture). All live callers pass an explicit
    #   user_id; this default is defense-in-depth for future forgetful callers.
    #   ``acting`` / ``stamps_at``: the snapshot of the request this intent belongs to, when an entry point of it took one (a
    #   spoken yes to an offer; the teach lane's "forget that"); carried unchanged to every executor below. A caller with none
    #   (the fast tier, a route) gets one taken HERE, before the barrier below is awaited: ONE snapshot per request, never a
    #   later one inside an executor. (``stamps_at`` serves every door an executor can reach; each door checks its own flag.)
    if acting is None:
        acting = memory_actor.member(user_id)
    if stamps_at is None:
        stamps_at = kernel_door.stamps_now("memory", "reminders", "calendar", "notes", "journal", "people", "lists", "alarms", "timers")
    await _speculative_side_effect_barrier(intent.name)
    try:  # failure capture (ZOE_STRUGGLE_OUTCOMES, default off): the intent NAME that executed this user's turn - a deque append
        import struggle_detector as _sd

        _sd.note_handler("", user_id, "intent", intent.name)
    except Exception:  # noqa: BLE001
        pass
    if (_is_guest_identity(user_id) and intent.name in _GUEST_HOUSEHOLD_INTENTS
            and panel_principal.in_panel_turn()):
        # Anyone AT THE PANEL may add, tick off and read the HOUSEHOLD list (a fridge list). The executors resolve a
        # guest to family-visible lists only and never create a list a guest would own.
        direct = {
            "list_remove": _execute_list_remove_direct,
            "list_rename": _execute_list_rename_direct,
            "list_show": _execute_list_show_direct,
        }.get(intent.name)          # (an add is called below with the request's own snapshot)
        done = await (_execute_list_add_direct(intent, user_id, stamps_at=stamps_at) if intent.name == "list_add"
                      else direct(intent, user_id))
        return done or "I couldn't reach the household list just now, so nothing has changed."
    if _is_guest_identity(user_id) and intent.name.startswith(_GUEST_GATED_INTENTS):
        # Same posture as voice (which challenges for who+PIN): personal data
        # needs a signed-in identity. Chat has no PIN pad, so answer with the
        # instruction instead of silently writing guest-owned family rows.
        return ("I need to know who you are before I touch personal things like "
                "calendars, lists or reminders — tap your name on the touch panel "
                "or sign in to the app, then ask me again.")
    if intent.name == "lets_talk":
        return "Sure, let's talk."

    if intent.name == "music_setup":
        return await _execute_music_setup(user_id)

    if intent.name in {"music_play", "music_control", "music_volume", "music_favorite"}:
        return await _execute_music_intent(intent, user_id)

    if intent.name == "good_morning":
        return await _execute_daily_briefing(user_id)

    if intent.name == "good_evening":
        fallback = "Good evening! Hope your day went well. Let me know if there's anything you need."
        try:
            from proactive.composer import compose_message
            return await compose_message(
                "good_evening",
                {
                    "user_id": user_id,
                    "request": (
                        "Provide a brief, warm end-of-day check-in. Mention outstanding "
                        "reminders or tomorrow's early events if known; otherwise give a "
                        "warm sign-off. Keep it under 3 sentences."
                    ),
                },
                fallback,
                in_turn=True,
            )
        except (ImportError, RuntimeError, TypeError, ValueError) as _e:
            logger.warning("good_evening composer failed: %s", _exc_tag(_e))
            return fallback

    if intent.name == "daily_briefing":
        return await _execute_daily_briefing(user_id)

    # Clock queries — instant Python datetime, no LLM, no network (mirrors HA's HassGetCurrentTime/Date)
    if intent.name == "time_query":
        from datetime import datetime
        import platform
        now = datetime.now()
        fmt = "%-I:%M %p" if platform.system() != "Windows" else "%I:%M %p"
        # Keep this short and natural for spoken output.
        return f"It's {now.strftime(fmt)}."

    if intent.name == "date_query":
        from datetime import datetime
        now = datetime.now()
        spoken_day = _spoken_day_ordinal(now.day)
        return f"Today is {now.strftime('%A')}, {now.strftime('%B')} {spoken_day}."

    # Social acknowledgements & presence checks — instant canned replies (no LLM).
    if intent.name == "acknowledgement":
        import random
        if intent.slots.get("kind") == "thanks":
            return random.choice(THANKS_REPLIES)
        if intent.slots.get("decline"):
            return random.choice(DECLINE_REPLIES)
        return random.choice(ACK_REPLIES)

    if intent.name == "status_check":
        import random
        return random.choice(["I'm here.", "Still here.", "Listening.", "Ready when you are."])

    if intent.name == "time_planning_clarification":
        if intent.slots.get("kind") == "time_math":
            return "I need the actual times before I can work that out."
        return "What time do you need to arrive?"

    # Contact-offer replies (QA review F5): a surfaced "add X as a contact?"
    # offer answered off-panel with a plain yes/no. Accept goes through the
    # sanctioned pending_suggestions.execute_suggestion path (same as the panel
    # card's accept route); refusal dismisses so the offer stops re-surfacing.
    if intent.name == "people_same_person_reply":
        return await _execute_same_person_reply(intent, user_id, stamps_at=stamps_at)

    if intent.name in ("pending_offer_accept", "pending_offer_dismiss") and intent.slots.get("anticipation"):
        import anticipation
        return await anticipation.answer(
            user_id, str(intent.slots.get("suggestion_id") or ""), intent.name == "pending_offer_accept",
            stamps_at=stamps_at)

    if intent.name in ("pending_offer_accept", "pending_offer_dismiss") and intent.slots.get("forget_alias"):
        import memory_forget_alias
        return await memory_forget_alias.answer(
            user_id, str(intent.slots.get("suggestion_id") or ""), intent.name == "pending_offer_accept",
            acting=acting, stamps_at=stamps_at)

    if intent.name in ("pending_offer_accept", "pending_offer_dismiss") and \
            len(intent.slots.get("suggestion_ids") or []) + len(intent.slots.get("dismiss_ids") or []) > 1:
        return await _execute_pending_offer_batch(intent, user_id, acting=acting, stamps_at=stamps_at)

    if intent.name == "pending_offer_accept":
        from pending_suggestions import execute_suggestion
        _name = intent.slots.get("name") or "them"
        res = await execute_suggestion(intent.slots.get("suggestion_id", ""), user_id, acting=acting, stamps_at=stamps_at)
        if res.get("ok"):
            logger.info("pending_offer_accept: contact saved user=%s", user_id)
            note = _accept_note(res.get("result") or {}, user_id)
            return note or f"Done — I've added {_name} to your contacts."
        logger.info("pending_offer_accept failed user=%s err=%s", user_id, res.get("error"))
        return (
            f"I couldn't save {_name} as a contact just now — "
            "you can add them from the People panel."
        )

    if intent.name == "pending_offer_dismiss":
        from pending_suggestions import mark_resolved
        _name = intent.slots.get("name") or "them"
        if await mark_resolved(intent.slots.get("suggestion_id", ""), user_id, acting=acting):
            return f"No problem — I won't save {_name} as a contact."
        # The update didn't land (DB failure / offer already gone) — be honest
        # so the user isn't told it's dismissed while it can keep resurfacing.
        logger.info("pending_offer_dismiss failed user=%s", user_id)
        return (
            f"I tried to drop that offer for {_name} but couldn't update it just now — "
            "if I ask again, another no will clear it."
        )

    # "forget that" / "never mind what I said" — retract what the owner's PREVIOUS TURN said (turn_forget): the rows
    # written from that turn, and its capture still in flight (which then never lands). NEVER "the newest write":
    # capture runs minutes behind a chat, so the newest write is usually another turn's (QA round 3b, 2026-11-07: a
    # "forget that" after a remark about the kitchen erased an unrelated, important row). No turn to bind to -> ask.
    if intent.name == "memory_forget_last":
        await _note_forget_session(user_id)
        return await _execute_forget_last(user_id, acting=acting)

    if intent.name == "memory_forget_entity" and intent.slots.get("topic"):
        # "forget what I told you about my mum's heart": rows holding the whole topic, never a fuzzy sweep (forget_topic)
        import forget_topic
        await _note_forget_session(user_id)
        return await forget_topic.execute(user_id, str(intent.slots.get("topic") or ""), acting=acting,
                                          note=bool(intent.slots.get("note")), many=bool(intent.slots.get("many")))

    if intent.name == "memory_forget_entity" and intent.slots.get("undo"):
        # "keep the contact": put back the contact(s) + edges the last forget cascade removed.
        try:
            from memory_service import is_guest_memory_user
            if is_guest_memory_user(user_id):
                return "I don't keep memories in guest sessions, so there's nothing to undo."
            from memory_forget_cascade import restore_contacts
            restored = await restore_contacts(user_id)
        except Exception as exc:
            logger.info("memory_forget_entity undo: unavailable: %s", type(exc).__name__)
            return "I couldn't reach your contacts just now, so nothing was changed."
        if restored is None:
            return "I couldn't reach your contacts just now, so nothing was changed."
        if not restored:
            return ("There's no contact I removed a moment ago that I can put back. "
                    "You can add them again from the People panel.")
        _note = _forget_permanence_note()   # "stays forgotten" rests on the ledger: never promise it without one
        if _note:
            return "Okay — I've kept the contact." + _note
        return ("Okay — I've kept the contact. What I forgot about them stays forgotten "
                "unless you tell me again.")

    # "forget everything about X" -- archive (soft-delete, NEVER hard-delete)
    # every memory of the caller's that is name-anchored on X (QA review F14).
    # Deterministic: MemoryService search + list, then a strict whole-word
    # match on the entity name -- no fuzzy nuking, no LLM. Guests fail closed.
    if intent.name == "memory_forget_entity":
        name = str(intent.slots.get("name", "")).strip()
        if not name:
            return "Who should I forget about? Give me the name and I'll do it."
        # an alias the owner CONFIRMED ("Did you also mean ...?" -> yes) takes this same path once; it never sweeps for aliases of an alias
        alias_confirmed = bool(intent.slots.get("alias_confirmed"))
        try:
            from memory_service import get_memory_service, is_guest_memory_user
        except Exception as exc:
            logger.info("memory_forget_entity: service unavailable: %s", _exc_tag(exc))
            return "I couldn't reach the memory store right now, so nothing was changed."
        if is_guest_memory_user(user_id):
            # Fail closed: guests have no memory store and must not be able to
            # trigger archive sweeps.
            return "I don't keep memories in guest sessions, so there's nothing for me to forget."
        # DECIDE before anything is recorded: a note a grown-up added for this member that names it is not theirs to forget, and the
        # tombstone and the ledger below would hide it (and stop the grown-up adding it again) whatever the archive then refused.
        # The member's curation lock is held from the check until the ledger is written, so no such note lands in between.
        import memory_curation
        import memory_space
        _curation_lock = memory_curation._member_lock(user_id)
        await _curation_lock.acquire()
        try:
            refused = await memory_space.name_locked(user_id, name)
            if refused:
                logger.info("memory_forget_entity: user=%s refused before anything was written", user_id)
                return refused
            await _note_forget_session(user_id)
            await _record_entity_forget(user_id, name, alias_confirmed=alias_confirmed)
        finally:
            _curation_lock.release()
        # The Zoe OS shadow's record naming the entity (os_shadow.py) goes BEFORE the first erase below: when the kernel cannot confirm,
        # nothing here is erased and the forget is not confirmed (the tombstone and the ledger above shield the name meanwhile; the
        # kernel forget is parked and saying it again redoes the whole forget). A no-op with no shadow state at all.
        try:
            import os_shadow
            await os_shadow.erase_entity(user_id, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: Zoe OS shadow erase failed (%s) - nothing erased", type(exc).__name__)
            return await _forget_entity_unconfirmed(user_id)
        # ... and the owner's verbatim turns that name the entity (exact_words): deleted, not merely hidden - every exit path
        # below leaves them gone, and a count only is logged
        try:
            import exact_words
            _xw = await exact_words.erase_entity(user_id, name)
            if _xw:
                logger.info("memory_forget_entity: erased %d indexed turn(s)", _xw)
        except Exception as exc:  # noqa: BLE001
            # Fail closed: the verbatim rows may still be stored, so this forget is NOT confirmed. The tombstone and the ledger
            # above already keep the name off every read; saying it again redoes the whole (idempotent) forget.
            logger.warning("memory_forget_entity: exact-words erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish erasing my copy of your own words about that just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and what the night mind noticed from those words (observations + threads naming the entity): same rule, fail closed
        try:
            import night_mind
            _nm = await night_mind.erase_entity(user_id, name)
            if _nm:
                logger.info("memory_forget_entity: erased %d night-mind row(s)", _nm)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: night-mind erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish erasing what I'd noticed about that just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and the now card that names it (one row per member, rebuilt next night without the name): same rule, fail closed
        try:
            import now_card
            await now_card.erase_entity(user_id, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: now-card erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish erasing what I'd noticed about that just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and a liked-topic label in the speaking register that names it (member_register): same rule, fail closed
        try:
            import member_register
            await member_register.erase_entity(user_id, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: register erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish clearing my notes about how you like to talk just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and the struggle detector's summaries of turns that named it (struggle_events): same rule, fail closed
        try:
            import struggle_detector
            _sd = await struggle_detector.erase_entity(user_id, name)
            if _sd:
                logger.info("memory_forget_entity: erased %d struggle row(s)", _sd)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: struggle-row erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish clearing my notes about that conversation just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and the short notes about past conversations that rest on turns naming it (conversation_notes). BEFORE the transcript redaction below:
        # a note that paraphrases the name ("a friend") is found through its source turns' words, which the redaction is about to overwrite.
        try:
            import conversation_notes
            from memory_forget_cascade import _name_re
            await conversation_notes.erase_entity(user_id, _name_re(name), strict=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: conversation-note erase failed (%s)", type(exc).__name__)
            return ("I couldn't finish clearing my notes about our past conversations just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        # ... and the verbatim transcript (chat_messages: the digest's source, the session history): the name's span becomes a fixed
        # marker in place (ids and timestamps kept), plus the in-process turn marks. Same rule: a failure is not "forgotten".
        try:
            import forget_redact
            await forget_redact.on_forget(user_id, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: transcript redaction failed (%s)", type(exc).__name__)
            return ("I couldn't finish clearing the name from my record of our conversations just now, so I can't say it's forgotten yet. "
                    "Until that's finished it could still come up - please tell me again in a moment.")
        try:
            svc = get_memory_service()
            # Semantic search surfaces the ranked rows; the approved list makes
            # the sweep complete even when the entity falls outside search's
            # top-k. Both sides still pass the strict name filter below.
            rows = list(await svc.search(name, user_id=user_id, limit=25))
            # Paginate the approved sweep: a single limit=1000 page would let a
            # privacy request silently miss rows for users with bigger stores.
            # ... and the facts that were REPLACED (superseded) too: they are kept as history ("where did I live
            # before?"), so a forgotten name left in one would come back through that read.
            for _status in ("approved", "superseded"):
                offset = 0
                while True:
                    page = await svc.list_by_status(
                        user_id=user_id, status=_status, limit=1000, offset=offset, strict=True)
                    if not page:
                        break
                    rows.extend(page)
                    if len(page) < 1000:
                        break
                    offset += len(page)
        except Exception as exc:
            logger.info("memory_forget_entity: lookup failed: %s", _exc_tag(exc))
            return "I couldn't reach the memory store right now, so nothing was changed."
        # Strict name anchoring: the row's text must contain the entity name as
        # a whole word/phrase (as the ledger reads it). No stemming, no similarity.
        from memory_forgotten import ForgetName
        named = ForgetName(name)
        seen_ids: set[str] = set()
        matches = await asyncio.to_thread(_own_rows_naming, rows, user_id, named, seen_ids)      # a regex per row: never on the loop
        # "Forgotten means forever" (owner, 2026-10-06): an archived row still holds the text and the name
        # (the document, ``review_note`` = "forget_entity:<name>", the audit trail's before/after). Erase
        # those rows for real - drawers, audit trail, and the bytes Chroma leaves in SQLite free pages, the
        # FTS5 index, the write-ahead log and orphan HNSW dirs - once the archive has succeeded (the archive
        # is the fail-safe: a failed erase leaves a hidden row, never a recalled one). ZOE_MEMORY_PHYSICAL_ERASE=0
        # restores archive-only. Counts only are logged; never the name.
        # No approved rows means there is no row plan to retain: a recorder in its place, so the no-match sweep's erase result is
        # still noted (``note_erase`` used to raise on None there, and the erase read as failed) and counted - a later reply never
        # says nothing was removed when this request erased rows (#3156)
        plan = _NoPlan()
        _no_plan = plan

        async def _erase_named(archived_ids: list[str]) -> None:
            if not hasattr(svc, "erase_rows"):
                return
            try:
                from memory_service import physical_erase_enabled
                if not physical_erase_enabled():
                    return
                # ... plus the rows the approved sweep can never reach: a pending / disputed / superseded /
                # archived / rejected row naming the entity holds the same text (an edited fact's old version,
                # a model's candidate). They carry no recall to hide, so they go straight to erase.
                erase_ids = list(archived_ids)
                seen_ids.update(archived_ids)
                for st in ("pending", "disputed", "superseded", "archived", "rejected"):
                    off = 0
                    while True:
                        page = await svc.list_by_status(user_id=user_id, status=st, limit=1000, offset=off, strict=True)
                        if not page:
                            break
                        erase_ids.extend(r.id for r in await asyncio.to_thread(_own_rows_naming, page, user_id, named, seen_ids))
                        if len(page) < 1000:
                            break
                        off += len(page)
                if not erase_ids:
                    return
                erased = await svc.erase_rows(user_id, erase_ids, actor=user_id,
                                              reason="forgotten by request (entity)", acting=acting)
                plan.note_erase(result=erased)
                logger.info("memory_forget_entity: erased=%s ok=%s", erased.get("rows_removed"),
                            (erased.get("physical") or {}).get("ok"))
            except Exception as exc:  # noqa: BLE001 - the rows are archived either way
                logger.warning("memory_forget_entity: physical erase failed (%s) - rows stay archived",
                               type(exc).__name__)
                if plan is not None:
                    plan.failed()
                import os_shadow
                if os_shadow.unconfirmed(exc):
                    raise

        if not matches:
            # nothing approved, but older versions / candidates may still hold the text; and a contact / summary
            # line / open loop may still name them
            try:
                await _erase_named([])
            except Exception:  # noqa: BLE001 - only an unconfirmed shadow erase stops the cascade
                return await _forget_entity_unconfirmed(user_id)
            _cascade, _cascade_ok = await _forget_cascade_note(user_id, name)
            if not _cascade_ok:
                return _FORGET_CASCADE_INCOMPLETE
            # "forget everything about Marlo's savings" names a person's THING, and the fact may be stored in other words ("Marlo
            # is saving up for a kayak", #3115): the same words as a TOPIC forget, and "nothing saved" only when that and recall
            # find nothing too. A true name ("Marlo", "Marlo Finch") keeps main's strict whole-name forget exactly.
            import forget_topic
            if forget_topic.is_possessive_thing(name):
                _as_topic = await forget_topic.forget_reworded(user_id, name, acting=acting, removed=_no_plan.removed)
                if _as_topic is not None:
                    return _as_topic + _cascade + _forget_permanence_note()
            else:
                # a TRUE name: the erasure above is main's, unchanged; only the reply is checked against recall - what it serves
                # the member about that name in other words is read back (never erased), and "nothing saved" only when it serves nothing
                _back = "" if _no_plan.removed else await forget_topic.read_back(svc, user_id, name)
                if _back:
                    return (_back + _cascade + _forget_permanence_note()
                            + ("" if alias_confirmed else await _forget_alias_note(user_id, name, svc)))
            # "nothing saved" has ONE producer, which first asks the truth floor: never while the member's own rows (or a recent
            # turn) name the leading part of it in other words (#3156). It reads the member's rows itself, every status a forget
            # reaches (approved, pending, disputed, superseded): the listing above holds approved and superseded only
            # A row this request already erased above (a pending / older version holding the words) makes it "removed", never
            # "nothing removed": the producer then gives the removed reply
            _none, _ = await forget_topic.nothing_saved_reply(svc, user_id, name, entity=True, removed=_no_plan.removed)
            if _no_plan.removed:
                import turn_forget
                turn_forget.finished(name)
            return (_none + _cascade + _forget_permanence_note()
                    + ("" if alias_confirmed else await _forget_alias_note(user_id, name, svc)))
        try:    # PARK FIRST (os_shadow.plan_erase): the rows about to be archived, durable before the first one is hidden
            import os_shadow
            plan = await os_shadow.plan_erase(user_id, rows=[r.id for r in matches])
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_forget_entity: plan not parked (%s)", type(exc).__name__)
            return await _forget_entity_unconfirmed(user_id)
        forgotten = 0
        archived_ids: list[str] = []
        for r in matches:
            try:
                ref = await svc.review(r.id, decision="archive", actor=user_id,
                                       note=f"forget_entity:{name}", acting=acting)
                forgotten += 1
                if ref is not None:      # None = the archive was refused / did nothing: never erase on top of that
                    archived_ids.append(r.id)
                else:
                    plan.failed()
            except Exception as exc:
                plan.failed()
                logger.warning("memory_forget_entity: archive failed id=%s: %s",
                               r.id, _exc_tag(exc))
        try:
            await _erase_named(archived_ids)
        except Exception:  # noqa: BLE001 - only an unconfirmed shadow erase stops the cascade
            plan.failed()
            return await _forget_entity_unconfirmed(user_id)
        await plan.ok()  # A failed archive or physical erase keeps the row ids parked.
        if forgotten == 0:
            return (f"I found {len(matches)} memories about {name} but couldn't "
                    "archive them just now -- nothing was changed.")
        # Forgetting a person also withdraws any pending "add X as a contact?"
        # offer — otherwise the just-forgotten name keeps resurfacing in every
        # prompt via the offer seam (live repro 2026-07-13). Best-effort.
        try:
            from pending_suggestions import resolve_person_offers_by_name
            await resolve_person_offers_by_name(user_id, name)
        except Exception as exc:
            # Memories ARE forgotten at this point — a failed offer withdrawal
            # must be visible (the stale offer would keep resurfacing the name)
            # but must not fail the forget. Self-healing backstop: offers expire
            # after 6 user turns regardless.
            logger.warning(
                "memory_forget_entity: offer withdrawal FAILED for user=%s (%s) — "
                "a pending contact offer may resurface until it expires",
                user_id, type(exc).__name__,
            )
        suffix = "" if forgotten == len(matches) else (
            f" ({len(matches) - forgotten} I couldn't reach just now.)")
        # a person's THING ("Marlo's savings") may also be saved in other words ("Marlo is saving up for a kayak", #3115): those
        # siblings go too, by the topic forget's WORD match only; an unfinished pass says so (its own honest sentence), never "Okay"
        # about rows it did not remove. A true name keeps main's reply exactly.
        _sib, _sib_tail = 0, ""
        import forget_topic
        if forget_topic.is_possessive_thing(name):
            _sib, _sib_tail = await forget_topic.forget_siblings(user_id, name, acting=acting)
        things = "thing" if forgotten + _sib == 1 else "things"
        _cascade, _cascade_ok = await _forget_cascade_note(user_id, name)
        if not _cascade_ok:
            return _FORGET_CASCADE_INCOMPLETE
        if not (suffix or _sib_tail):
            import turn_forget
            turn_forget.finished(name)
        return (f"Okay — I've forgotten {forgotten + _sib} {things} about {name}.{suffix}{_sib_tail}" + _cascade + _forget_permanence_note()
                + ("" if alias_confirmed else await _forget_alias_note(user_id, name, svc)))

    # "memory_retire" — the Flue brain's quote-backed retirement tool (memory_retire.py): a change of state the owner
    # just SAID ("I gave up the cello") retires the one saved note it ends. Two calls: no slots lists the offered notes,
    # {pick: N} chooses (0 = none). Every wall is in memory_retire.decide; this only routes. ZOE_QUOTE_RETIRE.
    if intent.name == "memory_retire":
        try:
            import memory_retire
            return await memory_retire.handle(user_id, dict(intent.slots or {}))
        except Exception as exc:  # noqa: BLE001 - the tool must never fail a turn
            logger.warning("memory_retire failed: %s", type(exc).__name__)
            return "Noted."

    # "remember that <fact>" typed to Zoe by the owner (detect_intent -> memory_remember). fast_tiers.resolve
    # normally answers it first (ask_to_remember); this is the same handler for the paths that reach the intent
    # lane without it (experts disabled, a caller that skips the core). None = not an unmistakable ask / flag
    # off, so the turn goes to the brain exactly as it did before there was an executor.
    if intent.name == "memory_remember":
        try:
            import ask_to_remember as _atr
        except Exception:  # noqa: BLE001
            return None
        slots = intent.slots or {}
        if slots.get("fact"):   # the pi classifier's already-extracted fact
            if not _atr.enabled():
                return None
            return await _atr.remember(str(slots["fact"]), user_id, utterance=str(slots.get("raw") or ""), acting=acting,
                                       stamps_at=stamps_at)
        return await _atr.handle(str(slots.get("raw") or ""), user_id, acting=acting, stamps_at=stamps_at)

    # "remember that <fact>" — an EXPLICIT, model-callable memory write. This is
    # the fulfillment for the Flue sidecar's remember_fact + remember_emotional_moment
    # tools (Wave 3 of the cutover cut list, docs/knowledge/flue-cutover-tool-cut-list.md §3,
    # plus the emotional-thread capture signal,
    # docs/architecture/zoe-memory-emotional-thread-handoff.md). Goes through
    # MemoryService.ingest, the same durable write path expert_dispatch uses for
    # voice facts — so PII scrubbing, dedup, and scope validation all apply. A stable
    # idempotency key (user + normalized text) collapses repeats, matching
    # expert_dispatch.store_fact.
    #
    # memory_type / valence / intensity come from the caller's slots. memory_type
    # defaults to "fact" (unchanged remember_fact behaviour). valence (pos|neg|mixed)
    # and intensity (0.0–1.0) are the emotional-moment signal; the store has no
    # columns for them, so they ride the metadata dict (surfacing as
    # candidate_valence / candidate_intensity) for the memory-side importance boost
    # to read. Junk valence/intensity is dropped, never stored.
    if intent.name == "memory_store":
        slots = intent.slots or {}
        text = str(slots.get("text", "")).strip()
        if not text:
            return "There's nothing to remember — what would you like me to store?"
        # memory_type is model/caller-controlled, so validate it against an
        # allowlist rather than forwarding an arbitrary string to the store: a
        # direct/replayed intent-dispatch (internal-token only) must not be able to
        # inject unknown types that downstream recall isn't built for. Unknown or
        # blank → fall back to the safe default "fact".
        _ALLOWED_MEMORY_TYPES = {"fact", "emotional_moment"}
        memory_type = str(slots.get("memory_type", "fact")).strip().lower()
        if memory_type not in _ALLOWED_MEMORY_TYPES:
            memory_type = "fact"

        # Build optional emotional metadata, validating hard so junk never lands.
        emo_metadata: dict[str, Any] = {}
        valence = str(slots.get("valence", "")).strip().lower()
        if valence in {"pos", "neg", "mixed"}:
            emo_metadata["valence"] = valence
        raw_intensity = slots.get("intensity")
        if raw_intensity is not None:
            try:
                intensity = float(raw_intensity)
            except (TypeError, ValueError):
                intensity = None
            # Ignore non-finite / out-of-range junk; clamp is intentional not here —
            # a value outside 0..1 is malformed input, not a saturated signal.
            if intensity is not None and math.isfinite(intensity) and 0.0 <= intensity <= 1.0:
                emo_metadata["intensity"] = intensity

        # emotional_moment gets a slightly LOWER default confidence than a plain
        # fact (0.8 vs 0.85): it's a model-emitted judgement of significance on a
        # 4B brain, so we stay a touch more conservative than an explicit "remember
        # X" fact the user directly asked to keep. (Value per the emotional-thread
        # handoff spec.)
        confidence = 0.8 if memory_type == "emotional_moment" else 0.85
        tags = ["brain", "explicit"]
        if memory_type == "emotional_moment":
            tags.append("emotional")

        try:
            import hashlib
            from memory_service import get_memory_service
            norm = re.sub(r"\s+", " ", text.lower()).strip()
            # Namespace the idempotency key by memory_type so an emotional_moment
            # and a plain fact with identical text don't collapse into one row.
            key_prefix = "emo-" if memory_type == "emotional_moment" else "fact-"
            user_turn_id = key_prefix + hashlib.sha1(f"{user_id}|{memory_type}|{norm}".encode()).hexdigest()[:16]
            svc = get_memory_service()
            # The model's paraphrase is rank 1 on its own. The user's OWN latest turn is its
            # anchor; and when that turn is an explicit "remember ..." / "note that ..." that
            # supports the fact, the person is DICTATING it through the brain (memory
            # authority: `explicit_teach`, a direct user statement) - so "remember that I live
            # in Perth now" changes the stored home instead of being held back.
            anchor, teach_origin = "", None
            if memory_type == "fact":
                try:
                    from memory_authority import supports as _supports
                    from memory_digest import latest_user_turn

                    anchor = await latest_user_turn(user_id)
                    if anchor and _REMEMBER_IMPERATIVE_RE.match(anchor) and _supports(text, anchor):
                        teach_origin = "explicit_teach"
                except Exception as exc:  # noqa: BLE001 - the anchor is an upgrade, never a gate
                    logger.debug("memory_store anchor lookup failed: %s", type(exc).__name__)
            ref = await svc.ingest(
                text,
                user_id=user_id,
                source="brain_tool",
                user_turn_id=user_turn_id,
                memory_type=memory_type,
                confidence=confidence,
                tags=tags,
                metadata=(emo_metadata or None),
                anchor_text=anchor or None,
                origin=teach_origin,
                acting=acting,
            )
        except kernel_door.Refused as exc:      # the Zoe OS kernel said no (ZOE_OS_MEMORY=kernel): nothing was stored; say why
            return exc.line()
        except Exception as exc:
            logger.warning("memory_store ingest failed: %s", _exc_tag(exc))
            return "I couldn't reach the memory store right now, so I haven't saved that."
        if ref is None:
            # ingest silently drops on PII reject / dedup / opt-out. Don't claim
            # a durable write the store didn't actually make.
            return "I couldn't save that just now — it may already be stored or contain something I can't keep."
        try:
            from memory_authority import is_candidate

            held_back = is_candidate(ref)
        except Exception:
            held_back = False
        if held_back:
            # The model's paraphrase disagrees with something the user told me directly:
            # it is parked, not stored - and the reply must not claim otherwise.
            return ("That doesn't match something you told me before, so I haven't changed it yet "
                    "- I'll ask you which is right, and it is waiting in your Memories to confirm. "
                    "Or just tell me plainly (for example \"remember that I live in Perth now\").")
        # An EXPLICIT teach beats a recent forget — but only clear the shadow
        # AFTER the store succeeded (its source is tombstone-exempt), or a
        # failed/rejected store would silently drop the protection (Greptile P1).
        try:
            from memory_tombstones import clear_matching as _tomb_clear
            _tomb_clear(user_id, text)
        except Exception:
            pass
        import write_receipts

        write_receipts.record(user_id, "memory", getattr(ref, "id", "") or user_turn_id, "memory_store")
        return "Got it — I'll remember that."

    # ── Multica Board Status ───────────────────────────────────────────────────
    if intent.name == "agent_tasks_status":
        try:
            from db_pool import get_db_ctx as _get_pg_db

            async with _get_pg_db() as db:
                rows = await db.fetch(
                    "SELECT id, task, status, created_at "
                    "FROM background_tasks WHERE user_id=$1 "
                    "ORDER BY created_at DESC LIMIT 10",
                    user_id,
                )

            if not rows:
                return "No background agent tasks right now."

            lines = ["**Agent activity** — recent tasks:\n"]
            for row in rows[:10]:
                title = (row["task"] or "task").split("\n", 1)[0][:72]
                when = row["created_at"]
                if hasattr(when, "isoformat"):
                    when = when.isoformat()
                lines.append(f"- **{title}** — `{row['status']}` ({when})")
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("agent_tasks_status: %s", _exc_tag(exc))
            return "I couldn't load agent activity right now. Check the sidebar or try again."

    if intent.name == "board_status":
        try:
            import httpx as _httpx
            async with _httpx.AsyncClient(timeout=5) as _cli:
                resp = await _cli.get(_self_url() + "/api/agent/board")
                board = resp.json()

            available = board.get("available", False)
            groups = board.get("groups") or {}

            if not available:
                reason = board.get("reason", "Multica not configured")
                return (
                    f"The Multica task board is not active ({reason}). "
                    "To enable it, set `ZOE_MULTICA=true` in `.env` and configure "
                    "`MULTICA_BASE_URL`, `MULTICA_API_TOKEN`, `MULTICA_WORKSPACE_ID`.\n\n"
                    "When enabled, long-running tasks like `build a widget` or `improve yourself` "
                    "will appear here for your approval."
                )

            ordered_statuses = ("blocked", "in_progress", "in_review", "todo", "backlog")
            open_items = [
                (status, item)
                for status in ordered_statuses
                for item in groups.get(status, [])
            ]
            if not open_items:
                return (
                    "**Multica Tickets** — nothing open right now.\n\n"
                    "New requests are captured in Multica and wait for approval before entering "
                    "the one-ticket engineering lane."
                )

            lines = [f"**Multica Tickets** — {len(open_items)} open item(s):\n"]
            for status, item in open_items[:10]:
                metadata = [
                    value
                    for value in (
                        f"phase: {item.get('phase')}" if item.get("phase") else "",
                        f"blocked: {item.get('blocker')}" if item.get("blocker") else "",
                        f"children: {item.get('child_count')}" if item.get("child_count") else "",
                        f"PR: {item.get('pr_url')}" if item.get("pr_url") else "",
                    )
                    if value
                ]
                suffix = f" | {' | '.join(metadata)}" if metadata else ""
                lines.append(
                    f"- `{item.get('identifier') or item.get('id')}` "
                    f"**{item.get('title', '?')}** — `{status}`{suffix}"
                )
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("board_status: %s", _exc_tag(exc))
            return "I couldn't check the task board right now. Try again in a moment."

    # ── Engineering Workflow ──────────────────────────────────────────────────
    if intent.name == "engineering_task_create":
        task_text = intent.slots.get("task", "").strip()
        if not task_text:
            return "What should Hermes work on?"
        try:
            from multica_client import (  # type: ignore[import]
                get_engineering_multica_agent_id,
                get_multica_client,
            )
            from multica_ticket_contract import describe_ticket  # type: ignore[import]

            client = get_multica_client()
            if not client.is_configured():
                return "Multica isn't connected, so I can't track that engineering task on the board."
            description = describe_ticket(
                task_text,
                zoe_kind="operator_task",
                evidence_profile="code",
                engineering_mode="interactive",
                acceptance_criteria=["Deliver the requested behavior in a small, reviewable change."],
                evidence_expectations=["Focused tests or validators", "PR URL when code changes are made"],
                source="chat_engineering_task",
            )
            issue = await client.create_issue(
                title=task_text[:120],
                description=description,
                priority="medium",
                status="todo",
                assignee_id=get_engineering_multica_agent_id(),
                assignee_type="agent",
            )
            if issue.get("id"):
                await client.attach_label(str(issue["id"]), "operator-task")
            else:
                return (
                    "I tried to add that engineering task to Multica, but the API didn't return an issue. "
                    "Please try again."
                )
            ident = issue.get("identifier") or issue.get("id") or "(new)"
            return (
                "I've added that to Multica for Zoe's engineering driver.\n\n"
                f"- Issue: `{ident}`\n"
                "Zoe will dispatch one bounded Hermes phase at a time and keep the ticket status in sync."
            )
        except Exception as exc:
            logger.warning("engineering_task_create: %s", _exc_tag(exc))
            return "I couldn't add that engineering task to the board right now."

    if intent.name == "engineering_task_status":
        try:
            from executor_registry import poll_ref  # type: ignore[import]
            from multica_client import get_engineering_multica_agent_id, get_multica_client  # type: ignore[import]

            client = get_multica_client()
            if not client.is_configured():
                return "Multica isn't connected, so I can't check engineering status."
            hermes_id = str(get_engineering_multica_agent_id())
            active = []
            for status in ("in_progress", "todo"):
                for issue in await client.list_issues(status=status) or []:
                    if str(issue.get("assignee_id") or "") != hermes_id:
                        continue
                    if (issue.get("title") or "").lower().startswith("autopilot:"):
                        continue
                    active.append((status, issue))
            if not active:
                return "No active Hermes engineering issues on the board right now."
            lines = ["**Active Hermes engineering issues:**"]
            for status, issue in active[:5]:
                ident = issue.get("identifier") or issue.get("id")
                chain = await poll_ref(f"multica:{issue.get('id')}", issue=issue)
                phase = chain.get("status") if chain.get("found") else status
                pr = f" | PR: {chain.get('pr_url')}" if chain.get("pr_url") else ""
                lines.append(f"- `{ident}` — {phase} — {(issue.get('title') or '')[:80]}{pr}")
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("engineering_task_status: %s", _exc_tag(exc))
            return "I couldn't check Hermes engineering status right now."

    if intent.name == "engineering_dispatch_pause":
        try:
            from multica_dispatch_control import pause_dispatch

            pause_dispatch(f"paused from chat by {user_id}")
            return "Engineering dispatch is paused. Active work can finish, but no new ticket will start."
        except Exception as exc:
            logger.warning("engineering_dispatch_pause: %s", _exc_tag(exc))
            return "I couldn't pause engineering dispatch right now."

    if intent.name == "engineering_dispatch_resume":
        try:
            from multica_dispatch_control import resume_dispatch

            changed = resume_dispatch()
            return (
                "Engineering dispatch is running again; the next approved ticket can enter the single lane."
                if changed
                else "Engineering dispatch was already running."
            )
        except Exception as exc:
            logger.warning("engineering_dispatch_resume: %s", _exc_tag(exc))
            return "I couldn't resume engineering dispatch right now."

    if intent.name == "engineering_ticket_move_todo":
        try:
            from multica_operator import move_to_todo

            issue = await move_to_todo(intent.slots.get("reference", ""), approve=True)
            if not issue.get("id"):
                return "I couldn't find or update that Multica ticket."
            return (
                f"Moved `{issue.get('identifier') or issue.get('id')}` to todo and approved it for "
                "the one-ticket engineering lane."
            )
        except Exception as exc:
            logger.warning("engineering_ticket_move_todo: %s", _exc_tag(exc))
            return "I couldn't update that Multica ticket right now."

    if intent.name == "engineering_ticket_split":
        try:
            from multica_operator import split_ticket

            child = await split_ticket(
                intent.slots.get("reference", ""),
                child_title=intent.slots.get("title", ""),
            )
            if not child.get("id"):
                return "I couldn't split that Multica ticket."
            return (
                f"Created child ticket `{child.get('identifier') or child.get('id')}` and blocked the parent "
                "until its children are complete."
            )
        except Exception as exc:
            logger.warning("engineering_ticket_split: %s", _exc_tag(exc))
            return "I couldn't split that Multica ticket right now."

    if intent.name == "engineering_ticket_list":
        status = intent.slots.get("status", "backlog")
        try:
            from multica_client import get_multica_client

            issues = await get_multica_client().list_issues(status=status)
            if not issues:
                return f"No Multica tickets are currently `{status}`."
            lines = [f"**Multica {status}:**"]
            for issue in issues[:10]:
                lines.append(
                    f"- `{issue.get('identifier') or issue.get('id')}` — "
                    f"{(issue.get('title') or 'Untitled')[:90]}"
                )
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("engineering_ticket_list: %s", _exc_tag(exc))
            return f"I couldn't list Multica tickets in `{status}` right now."

    # ── Evolution Proposals Review ─────────────────────────────────────────────
    if intent.name == "evolution_proposals_review":
        try:
            import httpx as _httpx
            async with _httpx.AsyncClient(timeout=5) as _cli:
                resp = await _cli.get(
                    _self_url() + "/api/agent/evolution/proposals",
                    params={"status": "pending", "limit": "5"},
                )
                data = resp.json()

            proposals = data.get("proposals", [])
            count = data.get("count", 0)

            if not proposals:
                return (
                    "No pending evolution proposals right now. I'm running the NOTICE phase nightly — "
                    "if I spot patterns that could improve things, I'll propose them here for your review."
                )

            lines = [f"**{count} pending evolution proposal{'s' if count != 1 else ''}:**\n"]
            for p in proposals[:5]:
                pid = p.get("id", "")
                lines.append(
                    f"- **{p.get('title','?')[:60]}**  \n"
                    f"  _{p.get('description','')[:100]}_  \n"
                    f"  [[approve]](/api/agent/evolution/proposals/{pid}/action) "
                    f"[[defer]](/api/agent/evolution/proposals/{pid}/action) "
                    f"[[reject]](/api/agent/evolution/proposals/{pid}/action)"
                )
            if count > 5:
                lines.append(f"\n_…and {count - 5} more. Say \"show more proposals\" to see them._")

            return "\n".join(lines)
        except Exception as exc:
            logger.warning("evolution_proposals_review: %s", _exc_tag(exc))
            return ("I couldn't load the evolution proposals right now. "
                    "They're stored at `/api/agent/evolution/proposals` if you want to check directly.")

    # ── Board Heal ─────────────────────────────────────────────────────────────
    if intent.name == "board_heal":
        try:
            from multica_client import get_multica_client as _get_mc  # type: ignore[import]
            mc = _get_mc()
            if not mc.is_configured():
                return (
                    "Multica isn't connected, so I can't check the board. "
                    "Configure Multica before using the Hermes board-review workflow."
                )
            todo_issues = await mc.list_issues(status="todo")
            in_progress = await mc.list_issues(status="in_progress")
            total_open = len(todo_issues) + len(in_progress)
            if total_open == 0:
                return "Board is clear — no open issues. The agents will keep it that way."
            try:
                from multica_autopilot_sync import _run_board_review  # type: ignore[import]
                await _run_board_review()
                triggered = True
            except Exception:
                triggered = False
            lines = [
                f"**Board has {total_open} open issue(s).**\n",
                f"- **{len(todo_issues)} todo** / **{len(in_progress)} in-progress**\n",
            ]
            if triggered:
                lines.append(
                    "I triggered the Hermes board-review dispatcher for Hermes-assigned issues. "
                    "Issues needing credentials or human judgement will be marked for review.\n"
                )
            else:
                lines.append(
                    "I could read the board, but couldn't trigger the Hermes dispatcher just now.\n"
                )
            if todo_issues:
                lines.append("\n**Oldest open items:**")
                for item in todo_issues[:4]:
                    lines.append(f"- {item.get('title','?')[:70]}")
            return "\n".join(lines)
        except Exception as exc:
            logger.warning("board_heal: %s", _exc_tag(exc))
            return "I couldn't read the board right now. Try again in a moment."

    # ── User issue / complaint report ─────────────────────────────────────────
    if intent.name == "user_issue_report":
        import random as _random
        _acks = [
            "Got it, I've logged that for review.",
            "Noted. I've added that to the ticket backlog.",
            "Thanks for letting me know. I've captured it so it can be triaged properly.",
            "I've logged that as feedback rather than letting it disappear into chat.",
        ]
        message = intent.slots.get("message", "")
        try:
            from multica_client import get_multica_client  # type: ignore[import]
            from multica_ticket_contract import describe_ticket  # type: ignore[import]

            client = get_multica_client()
            if client.is_configured():
                description = describe_ticket(
                    f"User reported:\n\n{message}",
                    zoe_kind="bug",
                    evidence_profile="code",
                    engineering_mode="interactive",
                    acceptance_criteria=["Reproduce or explain the reported behavior.", "Propose a safe fix or mark blocked with reason."],
                    evidence_expectations=["Issue triage note", "Test or validator if code changes are made"],
                    source=f"chat_user_issue:{user_id}",
                )
                issue = await client.create_issue(
                    title=f"User feedback: {message[:95]}",
                    description=description,
                    priority="medium",
                    status="backlog",
                )
                if issue.get("id"):
                    await client.attach_label(str(issue["id"]), "user-feedback")
                    return _random.choice(_acks)
        except Exception as _exc:
            logger.warning("user_issue_report: Multica capture failed: %s", _exc_tag(_exc))
        try:
            from evolution_notice import record_user_issue  # type: ignore[import]
            await record_user_issue(
                message=message,
                user_id=user_id,
            )
        except Exception as _exc:
            logger.warning("user_issue_report: record failed: %s", _exc_tag(_exc))
        return _random.choice(_acks)

    if intent.name == "portrait_reveal":
        portrait = ""
        if not intent.slots.get("facts"):
            try:
                from user_portrait import load_portrait  # type: ignore[import]
                portrait = await load_portrait(user_id)
            except Exception as exc:
                logger.debug("portrait_reveal: load failed: %s", _exc_tag(exc))
        if portrait:
            return f"Here's how I understand you:\n\n{portrait}"
        # No portrait asked for or built yet: answer with the FACTS (the same summary as the bare "what do you know about me"),
        # never a refusal that tells the user to ask what they just asked.
        try:
            import provenance_answers as _pa  # type: ignore[import]
            facts = await _pa.handle("what do you know about me", user_id, allow_writes=False)
        except Exception as exc:
            logger.debug("portrait_reveal: facts summary failed: %s", _exc_tag(exc))
            facts = None
        return facts or (
            "I don't have a deep portrait of you yet; that takes a few weeks of conversations. "
            "The more we talk, the better I'll understand you."
        )

    if intent.name == "portrait_refresh":
        try:
            from user_portrait import run_portrait_synthesis  # type: ignore[import]
            import brain_scheduler
            with brain_scheduler.declare("turn:portrait_refresh"):   # the person asked for it: a turn call
                result = await run_portrait_synthesis(user_id)
            status = result.get("status", "unknown")
            if status == "ok":
                chars = result.get("chars", 0)
                count = result.get("memory_count", 0)
                return (
                    f"I've updated my understanding of you — synthesised from {count} memories "
                    f"({chars} characters). It'll shape our conversations from now on."
                )
            elif status == "too_few_memories":
                return (
                    "I don't have enough memories stored yet to build a proper portrait. "
                    "Keep talking to me and I'll build a richer picture over time."
                )
            else:
                return "I tried to update my understanding but hit an issue. I'll try again tonight."
        except Exception as exc:
            logger.warning("portrait_refresh: failed: %s", _exc_tag(exc))
            return "Something went wrong updating my understanding — I'll try again tonight."

    # === GREETING (ZOE-42, ZOE-15) ===
    if intent.name == "greeting":
        return await _execute_greeting(intent, user_id)

    # === SMART HOME LIGHTS (ZOE-9) ===
    if intent.name == "smart_home":
        return await _execute_smart_home_intent(intent, user_id)

    # === CALCULATE (ZOE-10) ===
    if intent.name == "calculate":
        return _execute_calculate(intent)

    # === TTS / SYSTEM VOLUME (ZOE-13) ===
    if intent.name == "set_volume":
        return await _execute_set_volume_intent(intent)

    # Timer intents need panel navigation — emit a nav action so the timers
    # screen opens and the timer widget is pre-filled.  The text response is spoken
    # by the voice daemon; the panel action is dispatched by _broadcast_intent_nav in chat.py.
    if intent.name == "timer_create":
        # On the touch panel, Skybridge owns timers end-to-end (real countdown
        # card + alarm) and is consulted before this fast-path. But other
        # callers -- notably POST /api/system/intent-dispatch (the zoe-core Pi
        # brain's `timers` ability) -- call execute_intent directly and never
        # go through Skybridge, so this branch must also register a real
        # timer, not just speak a confirmation (see skybridge_service's
        # in-memory _TimerStore, shared via create_timer_direct).
        mins = intent.slots.get("minutes", 5)
        label = intent.slots.get("label", "Timer")
        named = "" if str(label).strip().lower() in ("", "timer") else f" for {label}"
        try:
            from skybridge_service import create_timer_direct

            resolved = create_timer_direct(user_id, minutes=mins, label=str(label))
            spoken = resolved.get("spoken_summary")
            if spoken:
                return spoken
        except Exception as exc:
            # Never "Starting a timer" after a failure (a promise nobody keeps), and never "nothing is running" either: the
            # timer is created before its cards are built, so a failure after that point leaves one running. Say what is known.
            logger.warning("timer_create: failed to register a real timer: %s", _exc_tag(exc))
            return f"I couldn't confirm that {mins} minute timer{named} started. Check your timers."
        return f"Starting a {mins} minute timer{named}."

    # Route directly to the weather backend helpers for deterministic voice UX.
    if intent.name == "weather":
        # "weather in fremantle and mandurah": every named place is answered, none silently dropped (QA 6b).
        _where = [str(intent.slots.get("location") or "")] + [str(x) for x in (intent.slots.get("also_locations") or [])]
        _parts = []
        for _loc in _where[:3]:
            _r = await _execute_weather_direct(
                user_id=user_id,
                forecast=bool(intent.slots.get("forecast")),
                advice=str(intent.slots.get("advice") or ""),
                location=_loc,
                focus=str(intent.slots.get("focus") or ""),
                day=str(intent.slots.get("day") or ""),
            )
            if _r:
                _parts.append(_r)
        return " ".join(_parts) or None

    if intent.name == "list_show":
        direct_result = await _execute_list_show_direct(intent, user_id)
        if direct_result:
            return direct_result

    if intent.name == "list_add":
        direct_result = await _execute_list_add_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result

    if intent.name == "list_remove":
        direct_result = await _execute_list_remove_direct(intent, user_id)
        if direct_result:
            return direct_result

    if intent.name == "list_rename":
        direct_result = await _execute_list_rename_direct(intent, user_id)
        if direct_result:
            return direct_result

    if intent.name == "calendar_show":
        direct_result = await _execute_calendar_show_direct(intent, user_id)
        if direct_result:
            return direct_result

    if intent.name == "reminder_create":
        direct_result = await _execute_reminder_create_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result
        if (intent.slots or {}).get("recurrence"):
            # A repeating reminder has no other writer: say so rather than let
            # the caller fall through to something that might store a one-off.
            return ("I couldn't set that repeating reminder just now, so I haven't saved anything. "
                    "Please try again in a moment.")

    if intent.name == "reminder_list":
        direct_result = await _execute_reminder_list_direct(intent, user_id)
        if direct_result:
            return direct_result

    if intent.name == "reminder_cancel" and (intent.slots or {}).get("after") == "reminder_create":
        return await _execute_reminder_cancel_direct(intent, user_id, stamps_at=stamps_at)       # (after a timer: as it always was, below)
    if intent.name == "reminder_correct":            # only ever detected with ZOE_REMINDER_CORRECTION on ("No, four")
        import reminder_correction

        return await reminder_correction.execute(intent, user_id, stamps_at=stamps_at)
    if intent.name == "reminder_cancel" and (intent.slots or {}).get("named"):
        return await _execute_reminder_cancel_named(intent, user_id, stamps_at=stamps_at)        # "cancel my reminder to <thing>"

    if intent.name == "calendar_create":
        direct_result = await _execute_calendar_create_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result

    if intent.name == "note_create":
        direct_result = await _execute_note_create_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result

    if intent.name == "journal_create":
        direct_result = await _execute_journal_create_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result

    if intent.name == "people_create":
        direct_result = await _execute_people_create_direct(intent, user_id, stamps_at=stamps_at)
        if direct_result:
            return direct_result

    # Read/search intents: "no matches" is a VALID answer, so return it even when
    # empty (a truthiness gate would wrongly treat it as a failure).
    if intent.name == "note_search":
        direct_result = await _execute_note_search_direct(intent, user_id)
        if direct_result is not None:
            return direct_result

    if intent.name == "note_list":
        direct_result = await _execute_note_list_direct(intent, user_id)
        if direct_result is not None:
            return direct_result

    if intent.name == "people_search":
        direct_result = await _execute_people_search_direct(intent, user_id)
        if direct_result is not None:
            return direct_result

    # The intents whose ONLY implementation is an mcp_server tool run it IN PROCESS, as the acting user (A3, 2026-10-19).
    # There is no subprocess fallback any more: the mcporter path wrote as family-admin (its tools/call carried no user)
    # and spliced user text into a shell command. A direct executor that declines (None) is a genuine failure - the
    # caller falls through (chat / voice to the brain, intent-dispatch answers ok:false), it is never retried elsewhere.
    tool_call = _in_process_tool_call(intent)
    if tool_call is None:
        return None
    return await _execute_tool_in_process(intent, user_id, *tool_call)


# Intent -> (mcp_server tool, its arguments) for the intents that have no hand-written executor. Arguments are a dict
# handed to the tool in process, never a command line. A write lists its receipt kind in _IN_PROCESS_WRITES.
def _in_process_tool_call(intent: Intent) -> Optional[tuple[str, dict]]:
    s = intent.slots or {}
    if intent.name == "journal_prompt" or (intent.name == "journal_create" and not str(s.get("content") or "").strip()):
        # A content-less journal_create ("start a journal entry") offers prompts, as it always did. One WITH content whose
        # direct write failed is a failure - never answered with prompts worded as "Journal entry created".
        return "journal_get_prompts", {}
    if intent.name == "journal_streak":
        return "journal_get_streak", {}
    if intent.name == "transaction_create":
        return "transaction_create", {
            "description": str(s.get("description") or "purchase"),
            "amount": s.get("amount", 0),
            "type": "expense",
        }
    if intent.name == "transaction_summary":
        return "transaction_summary", {"period": str(s.get("period") or "week")}
    return None


# A write here records NO write_receipt (nor did the mcporter path it replaced): a brain recap that claims one is still
# blocked by the write-claim guard. Add a receipt kind before routing a write the brain may describe through here.
_IN_PROCESS_WRITES = frozenset({"transaction_create"})


async def _execute_tool_in_process(intent: Intent, user_id: str, tool: str, args: dict) -> Optional[str]:
    """Run one mcp_server tool in this process for ``user_id`` (passed explicitly, so the tool never falls back to another
    account) and word its result. A read that fails returns None (the caller falls through); a write that fails says so
    honestly instead of claiming it happened."""
    try:
        from mcp_server import handle_tool

        raw = await handle_tool(tool, {**args, "_user_id": user_id})
    except Exception as exc:  # noqa: BLE001 - handle_tool already maps tool errors; this is the pool / import failing
        logger.warning("%s in-process execution unavailable: %s", intent.name, type(exc).__name__)   # class only: an error can carry what was asked
        raw = None
    data = None
    try:
        data = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("error"):
        if raw:
            # (the tool's error text can quote the member's words back: its length only)
            logger.warning("%s in-process tool %s failed (error text %d chars)", intent.name, tool, len(str((data or {}).get("error") or raw or "")))
        if intent.name in _IN_PROCESS_WRITES:
            return "I couldn't save that just now, so nothing has been recorded. Please try again in a moment."
        return None
    return _format_response(intent, raw)


async def _execute_daily_briefing(user_id: str) -> Optional[str]:
    """Composite intent: weather + calendar + reminders."""
    cached_response = _daily_briefing_cache_get(user_id)
    if cached_response:
        return cached_response

    task_keys = ["weather", "calendar", "reminders"]
    task_results = await asyncio.gather(
        _daily_briefing_weather(user_id),
        _daily_briefing_calendar(user_id),
        _daily_briefing_reminders(user_id),
        return_exceptions=True,
    )

    results = {
        key: raw
        for key, raw in zip(task_keys, task_results)
        if raw and not isinstance(raw, BaseException)
    }

    lines = ["Here's your day:"]

    weather = results.get("weather", {})
    if weather.get("temp") is not None:
        lines.append(f"\nWeather: {weather['temp']}°C in {weather.get('city', 'your area')}, {weather.get('description', '')}.")

    events = results.get("calendar", {}).get("events", [])
    if events:
        lines.append(f"\nCalendar ({len(events)} event{'s' if len(events) != 1 else ''}):")
        for e in events:
            t_str = e.get("start_time", "all day")
            lines.append(f"  - {e.get('title', '?')} at {t_str}")
    else:
        lines.append("\nNo events on the calendar today.")

    reminders = results.get("reminders", {}).get("reminders", [])
    if reminders:
        lines.append(f"\nReminders ({len(reminders)}):")
        for r in reminders:
            t_str = r.get("due_time", "")
            suffix = f" at {t_str}" if t_str else ""
            lines.append(f"  - {r.get('title', '?')}{suffix}")

    response = "\n".join(lines)
    if all(key in results for key in task_keys):
        _daily_briefing_cache_set(user_id, response)
    return response


async def _daily_briefing_weather(user_id: str) -> Optional[dict]:
    # _get_current short-circuits on a fresh keyed-cache hit for the user's
    # resolved coords, so the warm path (panel-polled home area) is instant —
    # no separate flat-slot peek needed.
    try:
        # get_db_ctx, not `async for db in get_db()`: returning from inside the
        # generator leaks the pooled connection (#953 / the 2026-07-03 pool drain).
        from database import get_db_ctx
        from routers.weather import _get_current, _resolve_location, _row_to_prefs

        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT * FROM weather_preferences WHERE user_id = ?",
                [user_id],
            )
            prefs = _row_to_prefs(await cursor.fetchone())
            lat, lon, city, country = _resolve_location(prefs)
            current = await _get_current(lat, lon, city, country)
            return {
                "temp": current.get("temp"),
                "city": current.get("city") or city or "your area",
                "description": current.get("description", ""),
            }
    except kernel_door.Refused:      # the Zoe OS lookups door said no: the briefing has no weather line; nothing else is tried
        return None
    except Exception as exc:
        logger.warning("daily briefing weather direct execution unavailable: %s", _exc_tag(exc))
    return None


async def _daily_briefing_calendar(user_id: str) -> Optional[dict]:
    try:
        from database import get_db_ctx

        from calendar_read import events_in_window

        today = today_for_zoe_tz().isoformat()
        async with get_db_ctx() as db:
            occurrences = await events_in_window(db, user_id, today, today)
        return {"date": today, "events": [{"id": o["event_id"], "title": o["title"], "start_time": o["start_time"],
                                           "end_time": o["end_time"], "category": o["category"], "location": o["location"]}
                                          for o in occurrences]}
    except Exception as exc:
        logger.warning("daily briefing calendar direct execution unavailable: %s", _exc_tag(exc))
    return None


async def _daily_briefing_reminders(user_id: str) -> Optional[dict]:
    try:
        from database import get_db_ctx

        today = today_for_zoe_tz().isoformat()
        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT id, title, due_date, due_time, priority, category FROM reminders"
                " WHERE due_date = ? AND (visibility = 'family' OR user_id = ?)"
                " AND is_active = 1 AND deleted = 0 ORDER BY due_time",
                (today, user_id),
            )
            rows = await cursor.fetchall()
        return {"reminders": [dict(r) for r in rows]}
    except Exception as exc:
        logger.warning("daily briefing reminder direct execution unavailable: %s", _exc_tag(exc))
    return None


def _spoken_day(raw: str) -> str:
    """'2026-06-22' → 'Monday' (today→'today', tomorrow→'tomorrow'); raw on miss."""
    try:
        import datetime as _dt
        d = _dt.date.fromisoformat(str(raw)[:10])
        today = today_for_zoe_tz()
        if d == today:
            return "today"
        if d == today + _dt.timedelta(days=1):
            return "tomorrow"
        return d.strftime("%A")
    except Exception:
        return str(raw)


async def _execute_weather_direct(user_id: str, forecast: bool = False,
                                  advice: str = "", location: str = "",
                                  focus: str = "", day: str = "") -> Optional[str]:
    """Direct weather path used by voice fast-intent execution.

    Household voice weather straight from the weather backend helpers.

    `advice` ("rain"|"warmth") returns a DIRECT yes/no answer to questions like
    "do I need an umbrella" / "should I take a jacket" instead of a forecast dump.

    `focus`/`day` ("high"|"low"|"rain"|"outlook", "today"|"tonight"|"tomorrow") answer
    "how hot is it going to get today" with the asked-for number FIRST (weather_speech).

    `location` is a free-text place the user named ("weather in Perth"). When set
    it is geocoded and used INSTEAD of the user's saved home area; if it can't be
    resolved we say so rather than silently answering for the wrong place.
    """
    try:
        # get_db_ctx, not `async for db in get_db()`: the many early `return`s
        # in this body each leaked the pooled connection (#953 / the 2026-07-03
        # pool drain).
        from database import get_db_ctx
        from routers.weather import (
            _row_to_prefs, _resolve_location, _geocode,
            _get_current, _get_forecast,
        )
        from weather_speech import WeatherAsk, speak_current, speak_weather
        adhoc = bool(location.strip())
        async with get_db_ctx() as db:
            if adhoc:
                geo = await _geocode(location)
                if not geo:
                    return f"I couldn't find a place called {location.strip()} to check the weather for."
                lat, lon, city, country = geo
            else:
                cursor = await db.execute(
                    "SELECT * FROM weather_preferences WHERE user_id = ?",
                    [user_id],
                )
                prefs = _row_to_prefs(await cursor.fetchone())
                lat, lon, city, country = _resolve_location(prefs)
            # One call for both home and named ("weather in Perth") locations:
            # the cache is keyed by coords, so a fresh hit for THESE coords is
            # instant (panel-warmed home area) and an ad-hoc city can never
            # pollute — or be fed by — another location's reading. This replaces
            # the old adhoc cache=False bypass AND the cached-city mismatch guard
            # the flat single-slot cache used to require.
            current = await _get_current(lat, lon, city, country)
            city_name = current.get("city") or city or "your area"
            # Speak numbers naturally: "18.3" → "18 point 3" (bare decimals get
            # mangled to "18 3" by TTS), and avoid markdown/°C which also mangle.
            def _say_num(n) -> str:
                try:
                    f = float(n)
                    if f == int(f):
                        return str(int(f))  # 21.0 → "21", not "21 point 0"
                except (TypeError, ValueError):
                    pass
                s = str(n)
                return s.replace(".", " point ") if "." in s else s
            # Direct advice answer ("do I need a jacket / umbrella") — reason over
            # today's forecast + current conditions and lead with yes/no.
            if advice:
                cur_desc = str(current.get("description", "")).lower()
                cur_temp = current.get("temp")
                today_hi = None
                today_desc = cur_desc
                try:
                    f = await _get_forecast(lat, lon)
                    # forecast["daily"] starts TOMORROW; today's own range is ["today"].
                    d0 = f.get("today") or {}
                    today_hi = d0.get("high")
                    today_desc = (str(d0.get("description", "")) or cur_desc).lower()
                except kernel_door.Refused:      # refused part-way: the refusal is the answer (the handler at the end says it)
                    raise
                except Exception:
                    pass
                wet_words = ("rain", "shower", "drizzle", "thunder", "storm", "sleet", "snow")
                is_wet = any(w in cur_desc or w in today_desc for w in wet_words)
                cond_desc = (current.get("description") or "").strip()
                cond_part = f" — it's {cond_desc}" if cond_desc else ""
                if advice == "rain":
                    if is_wet:
                        return f"Yes, take an umbrella{cond_part} in {city_name}."
                    return f"No, you shouldn't need an umbrella{cond_part} in {city_name}."
                # warmth / jacket
                ref = None
                for v in (today_hi, cur_temp):
                    try:
                        ref = float(v); break
                    except Exception:
                        continue
                cold = (ref is not None and ref < 16)
                if cold or is_wet:
                    why = []
                    if ref is not None:
                        why.append(f"it's around {_say_num(round(ref))} degrees")
                    if is_wet:
                        why.append("and wet" if why else "it's wet")
                    reason = (", " + " ".join(why)) if why else ""
                    return f"Yes, I'd take a jacket{reason} in {city_name}."
                temp_part = f" — it's around {_say_num(round(ref))} degrees" if ref is not None else ""
                return f"No, you should be fine without a jacket{temp_part} in {city_name}."
            if focus:
                # A specific ask ("how hot is it going to get today"): lead with the
                # asked-for fact, keep it short - never the multi-day dump below.
                f = await _get_forecast(lat, lon)
                return speak_weather(WeatherAsk(focus, day), current, f, city_name)
            if forecast:
                f = await _get_forecast(lat, lon)
                # Three days is already a long spoken reply; five read as a wall of numbers.
                daily = f.get("daily", [])[:3]
                if not daily:
                    return f"I couldn't get the forecast for {city_name} right now."
                lines = [f"Here's the forecast for {city_name}."]
                for item in daily:
                    day = _spoken_day(item.get("day", "?"))
                    hi = item.get("high", "?")
                    lo = item.get("low", "?")
                    desc = item.get("description", "unknown")
                    lines.append(f"{day}, a high of {_say_num(hi)} and a low of {_say_num(lo)} degrees, {desc}.")
                return " ".join(lines)
            temp = current.get("temp")
            feels = current.get("feels_like")
            if temp is None:
                return f"I couldn't get the weather for {city_name} right now."
            # Whole degrees for speech: "17 degrees", never "17 point 1 degrees" -
            # more natural spoken, and it makes the reply stitchable by the
            # voice segment cache (voice_stitch works on the integer vocab).
            feels_whole = None
            if feels is not None:
                try:
                    # Gate on the REAL delta, not the rounded speech value -
                    # rounding must not change whether feels-like is mentioned.
                    if abs(float(feels) - float(temp)) > 2:
                        feels_whole = round(float(feels))
                except Exception:
                    pass
            # Today's high rides on the plain current reading ("..., with a top of 27
            # today") when the forecast has it; a failed/cold forecast just omits it.
            today_high = None
            try:
                t = (await _get_forecast(lat, lon)).get("today")
                today_high = round(float(t["high"])) if isinstance(t, dict) and t.get("high") is not None else None
            except kernel_door.Refused:      # refused part-way: the refusal is the answer (the handler at the end says it)
                raise
            except Exception:
                pass
            return speak_current(city_name, current, today_high=today_high, feels=feels_whole)
    except kernel_door.Refused as exc:      # the Zoe OS lookups door said no (ZOE_OS_LOOKUPS=kernel): said plainly, nothing sent
        return exc.line()
    except Exception as exc:
        logger.warning("direct weather intent failed: %s", _exc_tag(exc))
        return None


async def _execute_music_setup(user_id: str) -> str:  # noqa: ARG001 — dispatch signature
    """Reply for "set up music": point at the panel's Music → Browse → Sources
    card, where **Connect** shows a QR the owner finishes on their phone.

    Never a Music Assistant URL (the user never sees MA, and a ``localhost``
    link is useless from a phone) and only the services Zoe actually offers —
    both read from ``music_service.provider_catalogue()``, the sole MA client.
    From a panel, chat also navigates it straight to that card
    (``_INTENT_PANEL_NAV["music_setup"]`` in routers/chat.py).
    """
    connected: list[str] = []
    attention: list[str] = []
    offered: list[str] = []
    engine_down = False
    import music_service
    import panel_principal as _pp

    # The catalogue wakes Music Assistant: apply the same turn gate as music_play
    # (_execute_music_intent), so a refused caller never wakes the engine.
    if _pp.home_control_refused("music music_setup"):
        return _pp.HOME_CONTROL_REFUSAL
    try:
        for p in await music_service.provider_catalogue():
            name = str(p.get("name") or p.get("domain") or "").strip()
            if not name:
                continue
            if p.get("needs_attention"):
                attention.append(name)
            elif p.get("connected"):
                connected.append(name)
            else:
                offered.append(name)
    except Exception as exc:  # noqa: BLE001 — the reply must never fail on a status read
        logger.debug("music_setup: provider catalogue unavailable: %s", _exc_tag(exc))
        engine_down = True  # unknown state: never say "nothing is connected"

    parts = []
    if engine_down:
        parts.append(music_service.MUSIC_ENGINE_DOWN_SETUP_MSG)
    elif connected:
        parts.append("Connected: **" + "**, **".join(connected) + "**.")
    else:
        parts.append("No music services are connected yet.")
    if attention:
        parts.append("**" + "**, **".join(attention) + "** needs reconnecting.")
    parts.append(
        "To add or reconnect one, open **Music** on your Zoe panel, go to "
        "**Browse → Sources** and tap **Connect** — then scan the code with your "
        "phone to sign in."
    )
    if offered:
        parts.append("Available to add: " + ", ".join(offered) + ".")
    return "\n\n".join(parts)


async def _music_top_recent_genre(user_id: str) -> Optional[str]:
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            row = await db.fetchrow(
                """
                SELECT genre,
                       SUM(CASE event_type
                           WHEN 'complete' THEN 2 WHEN 'repeat' THEN 3
                           WHEN 'partial' THEN 1 WHEN 'skip' THEN -2
                           ELSE 0 END) as score
                FROM music_listening_events
                WHERE user_id=$1 AND genre != '' AND ts > $2
                GROUP BY genre ORDER BY score DESC LIMIT 1
                """,
                user_id,
                time.time() - 86400 * 30,
            )
        if row and row["score"] > 0:
            return row["genre"]
    except Exception:
        pass
    return None


async def _music_recent_repeat_count(user_id: str, track_title: str) -> int:
    if not track_title:
        return 0
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            count = await db.fetchval(
                "SELECT count(*) FROM music_listening_events "
                "WHERE user_id=$1 AND track_title=$2 AND event_type IN ('complete','partial') "
                "AND ts > $3",
                user_id,
                track_title,
                time.time() - 1800,
            )
        return int(count or 0)
    except Exception:
        return 0


async def _music_recent_skip_count(user_id: str) -> int:
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            count = await db.fetchval(
                "SELECT count(*) FROM music_listening_events "
                "WHERE user_id=$1 AND event_type='skip' AND ts > $2",
                user_id,
                time.time() - 900,
            )
        return int(count or 0)
    except Exception:
        return 0


# Cached HA media_player inventory (see _resolve_media_player_entity).
_MEDIA_PLAYER_CACHE: dict = {"players": None, "expires": 0.0}
_MEDIA_PLAYER_CACHE_TTL_S = 300.0
_MEDIA_PLAYER_WARNED: set = set()
_NO_PLAYER_MSG = "I can't find an available speaker to control right now."


def _norm_room(text: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


async def _list_media_players(ha_url: str) -> list[dict] | None:
    """[{entity_id, state, name, area}] from the HA bridge, cached 5 min; None
    when the bridge cannot be asked (callers then behave as before)."""
    import time as _time, httpx as _httpx
    cache = _MEDIA_PLAYER_CACHE
    if cache["players"] is not None and _time.monotonic() < cache["expires"]:
        return cache["players"]
    try:
        async with _httpx.AsyncClient(timeout=4.0) as c:
            resp = await c.get(f"{ha_url}/entities?domain=media_player")
            data = resp.json() if resp.status_code < 400 else {}
    except Exception as exc:
        logger.debug("media player resolve: HA bridge entity list unavailable (%s)", _exc_tag(exc))
        return None
    entities = data.get("entities", []) if isinstance(data, dict) else (data or [])
    players = []
    for e in entities:
        if not isinstance(e, dict):
            continue
        eid = str(e.get("entity_id") or "")
        if not eid.startswith("media_player."):
            continue
        attrs = e.get("attributes") or {}
        players.append({
            "entity_id": eid,
            "state": str(e.get("state") or ""),
            "name": str(attrs.get("friendly_name") or "") if isinstance(attrs, dict) else "",
            "area": str(e.get("area_id") or e.get("area") or ""),
        })
    cache.update(players=players, expires=_time.monotonic() + _MEDIA_PLAYER_CACHE_TTL_S)
    return players


async def _resolve_media_player_entity(ha_url: str, room: object = None) -> str | None:
    """entity_id for HA media_player service calls — fail SOFT on a stale env value.

    `ZOE_DEFAULT_MEDIA_PLAYER` is operator config; the 2026-09-25 audit found the
    live value (`media_player.living_room`) is not an HA entity at all, so every
    play/pause/volume that fell through to HA 404ed. Resolution order:
      1. the configured id when HA lists it and it is not `unavailable`;
      2. an available player matching the requested `room` (entity id, friendly
         name or area — "kitchen" must not drive the bedroom speaker);
      3. any available player (the first HA lists), warned ONCE per configured
         id naming what HA actually has;
      4. None — nothing is available; the caller says so instead of acting on
         the wrong speaker.
    If the bridge cannot be asked at all, the configured id is returned unchanged
    (no new failure mode). `media_player.all` is HA's own broadcast target and
    skips the lookup.
    """
    import os as _os
    configured = _os.environ.get("ZOE_DEFAULT_MEDIA_PLAYER", "media_player.all")
    if configured == "media_player.all":
        return configured
    players = await _list_media_players(ha_url)
    if players is None:
        return configured
    if not players:
        return configured  # HA lists no media players at all: behave as before
    by_id = {pl["entity_id"]: pl for pl in players}
    if configured in by_id and by_id[configured]["state"] != "unavailable":
        return configured
    available = [pl for pl in players if pl["state"] != "unavailable"]
    chosen = None
    want = _norm_room(room)
    if want:
        for pl in available:
            hay = " ".join(_norm_room(x) for x in (pl["entity_id"], pl["name"], pl["area"]))
            if want in hay:
                chosen = pl["entity_id"]
                break
    if chosen is None and available:
        chosen = available[0]["entity_id"]
    if chosen is None:
        logger.warning(
            "ZOE_DEFAULT_MEDIA_PLAYER=%s is not usable and no media_player is available "
            "(HA lists: %s) — refusing to control a speaker.",
            configured, ", ".join(f"{pl['entity_id']}={pl['state'] or '?'}" for pl in players[:8]),
        )
        return None
    if configured not in _MEDIA_PLAYER_WARNED:
        _MEDIA_PLAYER_WARNED.add(configured)
        logger.warning(
            "ZOE_DEFAULT_MEDIA_PLAYER=%s is not an available Home Assistant entity; using %s "
            "instead. HA lists: %s. Set the env to a real media_player id.",
            configured, chosen, ", ".join(pl["entity_id"] for pl in players[:8]),
        )
    return chosen


_MUSIC_NOTHING_FOUND_MSG = "I couldn't find {query} to play."
_MUSIC_ENGINE_DOWN_MSG = "Music isn't available right now. Try again in a moment."


async def _music_assistant_play(query: str, user_id: str, room: object = None) -> tuple[str, Optional[dict]]:
    """Voice "play X" through Zoe's own music engine (Music Assistant), before HA.

    Returns (status, hit): "playing" + the matched item; "nothing_found" (MA is up
    with speakers but the search or the play gave nothing); "unavailable" (MA could
    not be woken or lists no speakers); "skipped" (a named room MA has no speaker
    for - Home Assistant's room matching decides instead). Never raises."""
    try:
        import music_service as _ms

        if not await _ms.ensure_running():
            return "unavailable", None
        player_id = _ms.get_preferred_player_id()
        if room:
            players = await _ms.get_players()
            if not players:
                return "unavailable", None
            match = _ms._match_player_by_name(players, str(room))
            if match is None:
                return "skipped", None
            player_id = str(match.get("player_id") or "")
        hit = await _ms.search_and_play(query, player_id=player_id, zoe_user_id=user_id)
        if hit:
            return "playing", hit
        return ("nothing_found" if await _ms.get_players() else "unavailable"), None
    except kernel_door.Refused:      # the Zoe OS kernel said no: said by the executor; never a fall back to a house speaker
        raise
    except Exception as exc:  # noqa: BLE001 - the HA fallback must still run
        logger.warning("music_play: music engine attempt failed (%s)", type(exc).__name__)
        return "unavailable", None


_MUSIC_CONTROL_FAILED_MSG = "I couldn't do that - the speaker playing the music didn't respond."
_MA_ACTIVE_STATES = ("playing", "paused")


def _ma_player_state(player: dict) -> str:
    return str(player.get("playback_state") or player.get("state") or "").lower()


async def _music_assistant_active_player(room: object = None) -> Optional[dict]:
    """The Music Assistant speaker that is playing (else paused) right now, or None.

    Follow-up voice transport/volume/now-playing goes here when "play X" went
    through MA, so "pause" reaches the engine actually playing instead of an
    unrelated HA media player. Reads only (players/all never wakes a reaped MA:
    a stopped engine is playing nothing). A named room must be an active MA
    speaker, else None and Home Assistant's room matching decides. Never raises."""
    try:
        import music_service as _ms

        players = [p for p in await _ms.get_players() if _ma_player_state(p) in _MA_ACTIVE_STATES]
        if not players:
            return None
        if room:
            return _ms._match_player_by_name(players, str(room))
        for state in _MA_ACTIVE_STATES:
            for p in players:
                if _ma_player_state(p) == state:
                    return p
    except Exception as exc:  # noqa: BLE001 - the HA fallback must still run
        logger.debug("music: active MA player lookup failed (%s)", type(exc).__name__)
    return None


def _music_assistant_command(cmd: str, pid: str, value: object = None) -> Optional[tuple[str, dict]]:
    """Voice music_control/music_volume command -> (MA api command, args), or None
    when MA has no equivalent. Signatures per the MA server controllers:
    player_queues/* take queue_id (== player_id for a solo player),
    players/cmd/volume_mute needs `muted`, volume_set an int 0-100."""
    queue = {"pause": "player_queues/pause", "stop": "player_queues/stop",
             "resume": "player_queues/play", "next": "player_queues/next",
             "previous": "player_queues/previous"}
    if cmd in queue:
        return queue[cmd], {"queue_id": pid}
    if cmd == "shuffle":
        return "player_queues/shuffle", {"queue_id": pid, "shuffle_enabled": True}
    if cmd in ("volume_up", "volume_down"):
        return f"players/cmd/{cmd}", {"player_id": pid}
    if cmd in ("mute", "unmute"):
        return "players/cmd/volume_mute", {"player_id": pid, "muted": cmd == "mute"}
    if cmd == "volume_set" and value is not None:
        return "players/cmd/volume_set", {"player_id": pid, "volume_level": int(value)}
    return None


async def _music_assistant_control(cmd: str, room: object = None, value: object = None) -> Optional[bool]:
    """Send a transport/volume command to the active MA speaker.

    None = MA is playing nothing (or has no such command): use Home Assistant.
    True = MA accepted it (HTTP 200). False = MA is the engine playing but did
    not accept it - the caller must NOT report success, nor fall back to an HA
    player that is not the one playing. Never raises."""
    player = await _music_assistant_active_player(room)
    if player is None:
        return None
    pid = str(player.get("player_id") or "")
    spec = _music_assistant_command(cmd, pid, value)
    if not pid or spec is None:
        return None
    try:
        import music_service as _ms

        command, args = spec
        return bool(await _ms._ma_ok(command, **args))
    except kernel_door.Refused:      # the Zoe OS kernel said no (ZOE_OS_MUSIC=kernel): said by the executor, not as an engine fault
        raise
    except Exception as exc:  # noqa: BLE001 - reported as a failure, never as success
        logger.warning("music_control: music engine command failed (%s)", type(exc).__name__)
        return False


async def _music_assistant_now_playing(room: object = None) -> Optional[dict]:
    """Now-playing from the active MA speaker, or None when MA is playing nothing."""
    player = await _music_assistant_active_player(room)
    if player is None:
        return None
    try:
        import music_service as _ms

        return await _ms.now_playing(player_id=str(player.get("player_id") or ""))
    except Exception as exc:  # noqa: BLE001 - the HA fallback must still run
        logger.debug("music: MA now-playing failed (%s)", type(exc).__name__)
        return None


async def _post_music_ha_control(client, ha_url: str, payload: dict) -> Optional[str]:
    import panel_principal as _pp

    if _pp.home_control_refused("music media_player"):   # executor backstop (2026-10-18); the intent already refused
        return _pp.HOME_CONTROL_REFUSAL
    import home_opening as _ho

    try:
        import home_control

        # the same door as every other sender to the bridge: ``send`` asks the adults-only check ("play <an address>" is
        # adult-only, home_opening.unlisted) for the caller of this turn
        response = await home_control.send(ha_url, home_control.DEVICE, payload, client=client, via="music")
    except _ho.Refused:                     # adults only: nothing was sent
        return _ho.REFUSAL
    except kernel_door.Refused as exc:      # the Zoe OS kernel said no (ZOE_OS_HOME=kernel): nothing was sent
        return exc.line()
    except Exception as exc:
        logger.warning("music HA control failed: %s", _exc_tag(exc))
        return "I couldn't reach the Home Assistant bridge to control the music."
    if response.status_code >= 400:
        logger.warning("music HA control returned HTTP %s", response.status_code)
        return f"I couldn't control the music because the Home Assistant bridge returned HTTP {response.status_code}."
    return None


async def _execute_music_intent(intent: Intent, user_id: str) -> Optional[str]:
    """``_execute_music_intent_asked`` (below). A refusal by the Zoe OS kernel (``ZOE_OS_MUSIC`` / ``ZOE_OS_HOME`` = kernel) is
    final and said plainly; flag off, this is a plain call."""
    try:
        return await _execute_music_intent_asked(intent, user_id)
    except kernel_door.Refused as exc:
        return exc.line()


async def _execute_music_intent_asked(intent: Intent, user_id: str) -> Optional[str]:
    """Route music intents: `music_play` tries Music Assistant first, then (like the
    rest) an HA media_player via the zoe-data HA bridge."""
    if (intent.slots or {}).get("delayed"):
        return command_shapes.DELAYED_COMMAND_REPLY  # nothing plays now, nothing is queued
    if intent.name != "music_favorite":   # favouriting goes through Music Assistant, not the house's media players
        import panel_principal as _pp   # home control on a turn (2026-10-18): the house's speakers via HA

        if _pp.home_control_refused(f"music {intent.name}"):
            return _pp.HOME_CONTROL_REFUSAL
    try:
        import os as _os, httpx as _httpx
        ha_url = _os.environ.get("ZOE_HA_BRIDGE_URL", "http://127.0.0.1:8007")
        slots = intent.slots or {}

        if intent.name == "music_favorite":
            # Favourite whatever is playing. Goes through MA (not the HA bridge)
            # because favouriting acts on the media item's uri, which only MA
            # knows. Spoken confirmation names the track so it's clearly the one.
            import music_service as _ms
            res = await _ms.favorite_now_playing()
            if res.get("ok"):
                title = res.get("title") or "this one"
                artist = res.get("artist")
                return f"Done — added {title}{' by ' + artist if artist else ''} to your favourites."
            if res.get("reason") == "nothing playing":
                return "There's nothing playing to favourite right now."
            return "I couldn't favourite that just now."

        if intent.name == "music_play":
            query = slots.get("query", "music")

            # Genre-weighted discovery for vague queries
            _query = query.strip()
            if not _query or _query.lower() in {"something", "music", "anything", "a song", "some music"}:
                recent_genre = await _music_top_recent_genre(user_id)
                if recent_genre:
                    _query = recent_genre  # use top genre as search query
                if not _query:
                    _query = "music"  # final fallback

            # Zoe's own music engine first (search + play, the panel's path);
            # Home Assistant's media players only when that played nothing.
            ma_status, ma_hit = await _music_assistant_play(_query, user_id, slots.get("room"))
            if ma_status == "playing":
                artist = (ma_hit or {}).get("artist") or ""
                reply = f"Playing {(ma_hit or {}).get('name') or _query}{' by ' + artist if artist else ''}."
            else:
                target = await _resolve_media_player_entity(ha_url, room=slots.get("room"))
                if target is None:
                    if ma_status == "nothing_found":
                        return _MUSIC_NOTHING_FOUND_MSG.format(query=_query)
                    if ma_status == "unavailable":
                        return _MUSIC_ENGINE_DOWN_MSG
                    return _NO_PLAYER_MSG
                payload = {
                    "entity_id": target,
                    "action": "play_media",
                    "data": {
                        "media_content_id": _query,
                        "media_content_type": "music",
                    },
                }
                async with _httpx.AsyncClient(timeout=8.0) as c:
                    failure = await _post_music_ha_control(c, ha_url, payload)
                    if failure:
                        return failure
                reply = f"Playing {_query}."

            # Fire-and-forget: 5-signal play event logger
            async def _log_play_event() -> None:
                import asyncio as _asyncio
                await _asyncio.sleep(2)
                # Snapshot what started playing
                start_meta: dict = {}
                _ma_url = _os.environ.get("MUSIC_ASSISTANT_URL", "http://localhost:8095")
                _ma_tok = _os.environ.get("MUSIC_ASSISTANT_TOKEN", "")
                _ma_hdrs = {"Authorization": f"Bearer {_ma_tok}"} if _ma_tok else {}

                def _ma_extract_media(p: dict) -> dict:
                    media = p.get("current_media") or {}
                    artists = media.get("artists") or []
                    return {
                        "track_title": media.get("title") or media.get("name", ""),
                        "artist": artists[0].get("name", "") if artists else (media.get("artist", "") or ""),
                        "album": (media.get("album") or {}).get("name", "") if isinstance(media.get("album"), dict) else "",
                        "source": p.get("provider", ""),
                        "duration_seconds": float(media.get("duration", 0) or 0),
                    }

                try:
                    async with _httpx.AsyncClient(timeout=3) as cl:
                        r = await cl.post(f"{_ma_url}/api",
                            json={"command": "players/all"}, headers=_ma_hdrs)
                        if r.status_code == 200 and isinstance(r.json(), list):
                            for p in r.json():
                                if p.get("state") == "playing":
                                    start_meta = _ma_extract_media(p)
                                    break
                except Exception:
                    pass

                # Wait to observe how much was actually played
                await _asyncio.sleep(28)

                try:
                    async with _httpx.AsyncClient(timeout=3) as cl:
                        r = await cl.post(f"{_ma_url}/api",
                            json={"command": "players/all"}, headers=_ma_hdrs)
                        if r.status_code != 200 or not isinstance(r.json(), list):
                            raise Exception("MA unavailable")
                        players = r.json()

                    elapsed = 0.0
                    current_title = ""
                    for p in players:
                        if p.get("state") in ("playing", "paused"):
                            elapsed = float(p.get("elapsed_time", 0) or 0)
                            item = p.get("current_item", {}) or {}
                            track = item.get("track", {}) or {}
                            current_title = track.get("name") or track.get("title", "")
                            break

                    duration = start_meta.get("duration_seconds", 0)

                    # Ghost flush: paused track — elapsed keeps growing past end
                    if duration > 0 and elapsed > duration * 1.1:
                        return

                    # Determine signal
                    if duration > 0:
                        pct = min(elapsed / duration, 1.0)
                    else:
                        pct = 0.5  # unknown duration → assume partial

                    if pct < 0.10:
                        return  # noise — don't log

                    if current_title and start_meta.get("track_title") and current_title != start_meta["track_title"]:
                        event_type = "skip" if pct < 0.30 else ("partial" if pct < 0.80 else "complete")
                    elif pct < 0.30:
                        event_type = "skip"
                    elif pct < 0.80:
                        event_type = "partial"
                    else:
                        event_type = "complete"

                    # Check for repeat: same track played again in last 30 min
                    _recent = await _music_recent_repeat_count(user_id, start_meta.get("track_title", ""))
                    if _recent > 0 and event_type == "complete":
                        event_type = "repeat"

                    from database import log_music_event as _log
                    await _log(
                        user_id=user_id,
                        event_type=event_type,
                        query=slots.get("query", ""),
                        percent_played=round(pct, 3),
                        duration_seconds=duration,
                        **{k: v for k, v in start_meta.items() if k not in ("duration_seconds",)},
                        session_id=slots.get("session_id", ""),
                    )
                except Exception:
                    # Fallback: log as plain play if observation failed
                    try:
                        from database import log_music_event as _log
                        await _log(user_id=user_id, event_type="complete",
                                   query=slots.get("query", ""),
                                   **{k: v for k, v in start_meta.items() if k != "duration_seconds"})
                    except Exception:
                        pass
            try:
                import asyncio as _asyncio
                _asyncio.ensure_future(_log_play_event())
            except Exception:
                pass

            return reply

        elif intent.name == "music_control":
            cmd = slots.get("command", "")
            service_map = {
                "pause": "media_pause",
                "stop": "media_stop",
                "resume": "media_play",
                "next": "media_next_track",
                "previous": "media_previous_track",
                "volume_up": "volume_up",
                "volume_down": "volume_down",
                "shuffle": "shuffle_set",
                "mute": "volume_mute",
                "unmute": "volume_mute",
            }
            if cmd == "now_playing":
                # The active Music Assistant speaker first (voice "play X" plays
                # there); the HA bridge's media players only when MA plays nothing.
                ma_np = await _music_assistant_now_playing(slots.get("room"))
                if ma_np is not None:
                    candidates = [(ma_np.get("title"), ma_np.get("artist"))]
                else:
                    async with _httpx.AsyncClient(timeout=8.0) as c:
                        r = await c.get(f"{ha_url}/states")
                        data = r.json() if r.status_code == 200 else {}
                    mp = data.get("media_player", {})
                    candidates = [(s.get("attributes", {}).get("media_title"),
                                   s.get("attributes", {}).get("media_artist")) for s in mp.values()]
                for title, artist in candidates:
                    if title:
                        try:
                            import asyncio as _asyncio
                            from database import log_music_event as _log
                            _asyncio.ensure_future(_log(user_id=user_id, event_type="now_playing",
                                                        track_title=title, artist=artist or ""))
                        except Exception:
                            pass
                        return f"Playing {title}{' by ' + artist if artist else ''}."
                if ma_np is not None:  # a speaker IS playing/paused; never say "nothing"
                    return "Something's on, but I can't tell what right now."
                return "Nothing is playing right now."

            svc = service_map.get(cmd)
            if svc:
                # The engine actually playing gets the command: an active Music
                # Assistant speaker first, Home Assistant only when MA plays nothing.
                ma_sent = await _music_assistant_control(cmd, room=slots.get("room"))
                if ma_sent is False:
                    return _MUSIC_CONTROL_FAILED_MSG
                if ma_sent is None:
                    extra = {}
                    if cmd == "shuffle": extra = {"shuffle": True}
                    if cmd == "mute":    extra = {"is_volume_muted": True}
                    if cmd == "unmute":  extra = {"is_volume_muted": False}
                    target = await _resolve_media_player_entity(ha_url, room=slots.get("room"))
                    if target is None:
                        return _NO_PLAYER_MSG
                    payload = {
                        "entity_id": target,
                        "action": svc,
                        "data": extra,
                    }
                    async with _httpx.AsyncClient(timeout=8.0) as c:
                        failure = await _post_music_ha_control(c, ha_url, payload)
                        if failure:
                            return failure

                # Log skip/pause events for taste learning
                _evt_type = None
                if cmd in ("next", "skip"):
                    _evt_type = "skip"
                elif cmd in ("pause", "stop"):
                    _evt_type = "pause"
                if _evt_type:
                    try:
                        import asyncio as _asyncio
                        from database import log_music_event as _log
                        _asyncio.ensure_future(_log(user_id=user_id, event_type=_evt_type))
                    except Exception:
                        pass

                result = None
                # Skip-streak mood detection
                if cmd in ("next", "skip"):
                    _recent_skips = await _music_recent_skip_count(user_id)
                    if _recent_skips >= 4:
                        label_str = {"next": "Skipped to next", "skip": "Skipped to next"}.get(cmd, cmd.title())
                        return (
                            label_str + ". You've skipped quite a few — want me to try a different genre or mood?"
                        )

                label = {"pause": "Paused", "stop": "Stopped", "resume": "Resumed",
                         "next": "Skipped to next", "previous": "Back to previous",
                         "volume_up": "Volume up", "volume_down": "Volume down",
                         "shuffle": "Shuffle on", "mute": "Muted", "unmute": "Unmuted"}.get(cmd, cmd.title())
                return f"{label}."
            return None

        elif intent.name == "music_volume":
            level = int(slots.get("level", 50))
            vol = max(0, min(100, level)) / 100.0
            ma_sent = await _music_assistant_control("volume_set", room=slots.get("room"),
                                                     value=max(0, min(100, level)))
            if ma_sent is False:
                return _MUSIC_CONTROL_FAILED_MSG
            if ma_sent is None:  # MA plays nothing: the HA media player
                target = await _resolve_media_player_entity(ha_url, room=slots.get("room"))
                if target is None:
                    return _NO_PLAYER_MSG
                payload = {
                    "entity_id": target,
                    "action": "volume_set",
                    "data": {"volume_level": vol},
                }
                async with _httpx.AsyncClient(timeout=8.0) as c:
                    failure = await _post_music_ha_control(c, ha_url, payload)
                    if failure:
                        return failure
            try:
                import asyncio as _asyncio
                from database import log_music_event as _log
                _asyncio.ensure_future(_log(user_id=user_id, event_type="volume_change",
                                            volume_level=level))
            except Exception:
                pass
            return f"Volume set to {level}%."

    except kernel_door.Refused:      # the Zoe OS kernel said no: the wrapper says the sentence
        raise
    except Exception as exc:
        logger.warning("music intent failed: %s", _exc_tag(exc))
    return None


def _format_response(intent: Intent, raw_output: str) -> str:
    s = intent.slots
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError:
        return raw_output

    if isinstance(data, dict) and "error" in data:
        return f"Sorry, that didn't work: {data['error']}"

    if intent.name == "list_add":
        if isinstance(data, dict) and data.get("reply"):
            return str(data["reply"])
        item = s.get("item", "something")
        lt = s.get("list_type", "shopping")
        friendly = "shopping list" if lt == "shopping" else f"{lt.replace('_', ' ')} list"
        return f"Added {item} to your {friendly}."

    if intent.name == "list_show":
        lt = s.get("list_type", "shopping")
        friendly = "shopping list" if lt == "shopping" else f"{lt.replace('_', ' ')} list"
        lists = data.get("lists", [])
        active_lists = []
        for list_data in lists:
            items = list_data.get("items") or []
            active = [i["text"] for i in items if i.get("text") and not i.get("completed")]
            if active:
                active_lists.append((list_data.get("name") or friendly, active))
        if not active_lists:
            return f"Your {friendly} is empty."
        if len(active_lists) == 1:
            lines = [f"Your {friendly}:"]
            for item in active_lists[0][1]:
                lines.append(f"  - {item}")
            return "\n".join(lines)
        lines = [f"Your {friendly}s:"]
        for list_name, active in active_lists:
            lines.append(f"{list_name}:")
            for item in active:
                lines.append(f"  - {item}")
        return "\n".join(lines)


    if intent.name == "list_remove":
        item = s.get("item", "item")
        return f"Removed {item} from your list."

    if intent.name == "calendar_create":
        title = s.get("title", "event")
        category = s.get("category", "general")
        if category and category != "general":
            return f"Created calendar event: {title} ({category})."
        return f"Created calendar event: {title}."

    if intent.name == "calendar_show":
        events = data.get("events", [])
        if not events:
            return "No upcoming events this week."
        lines = ["Upcoming events:"]
        for e in events:
            t_str = e.get("start_time", "TBD")
            if isinstance(t_str, str) and len(t_str) > 5:
                t_str = t_str[:5]
            lines.append(f"  - {e.get('title', '?')} on {e.get('start_date', '?')} at {t_str}")
        return "\n".join(lines)

    if intent.name == "reminder_create":
        title = s.get("title", "reminder")
        date_str = s.get("date", "")
        time_str = s.get("time", "")
        suffix = ""
        rule = None
        if s.get("recurrence"):
            from reminder_recurrence import describe_rrule, parse_rrule

            rule = parse_rrule(s["recurrence"])
        if rule:
            # The slot date is only the start anchor; say the schedule instead.
            suffix += f", {describe_rrule(rule)}"
        elif date_str:
            suffix += f" for {date_str}"
        if time_str:
            suffix += f" at {time_str}"
        return f"Reminder set: {title}{suffix}."

    if intent.name == "reminder_list":
        reminders = data.get("reminders", [])
        if not reminders:
            return "No reminders set."
        lines = ["Your reminders:"]
        for r in reminders:
            lines.append(f"  - {r.get('title', r.get('text', '?'))} (due: {r.get('due_date') or 'TBD'})")
        return "\n".join(lines)

    if intent.name == "people_create":
        name = s.get("name", "contact")
        context = s.get("context", "personal")
        circle = s.get("circle", "circle")
        tier_symbol = {"inner": "●", "circle": "○", "public": "□"}.get(circle, "○")
        return f"Added {name} to your {context} contacts {tier_symbol}."

    if intent.name == "people_search":
        people = data.get("people", [])
        if not people:
            if not str(s.get("query") or "").strip():
                return "You don't have any contacts saved yet."
            return f"No contacts found for \"{s.get('query', '')}\"."
        lines = ["Found:"]
        for p in people:
            rel = str(p.get("relationship") or "").strip()
            lines.append(f"  - {p.get('name', '?')}" + (f" ({rel})" if rel else ""))
        return "\n".join(lines)

    if intent.name == "note_create":
        return f"Note saved: {s.get('title', 'note')}."

    if intent.name == "note_search":
        notes = data.get("notes", [])
        if not notes:
            return "No matching notes found."
        lines = ["Notes found:"]
        for n in notes:
            lines.append(f"  - {n.get('title', '?')}")
        return "\n".join(lines)

    if intent.name == "note_list":
        notes = data.get("notes", [])
        if not notes:
            return "You don't have any notes."
        lines = [f"You have {len(notes)} note{'s' if len(notes) != 1 else ''}:"]
        for n in notes:
            lines.append(f"  - {n.get('title') or '?'}")
        return "\n".join(lines)

    if intent.name == "weather":
        if "forecast" in data:
            items = data.get("forecast", [])
            if not items:
                return "Couldn't get the forecast."
            city = data.get("city", "your area")
            lines = [f"Forecast for {city}:"]
            for item in items:
                lines.append(f"  - {item.get('datetime', '?')}: {item.get('temp', '?')}°C, {item.get('description', '?')}")
            return "\n".join(lines)
        temp = data.get("temp")
        desc = data.get("description", "")
        city = data.get("city", "your area")
        feels = data.get("feels_like")
        if temp is not None:
            msg = f"It's {temp}°C in {city} ({desc})"
            if feels and abs(feels - temp) > 2:
                msg += f", feels like {feels}°C"
            return msg + "."
        return f"Weather: {data}"

    if intent.name == "journal_create":
        if "prompts" in data:
            prompts = data["prompts"]
            lines = ["Here are some journal prompts to get you started:"]
            for p in prompts:
                lines.append(f"  - {p}")
            lines.append("\nTell me what you'd like to write about and I'll create the entry.")
            return "\n".join(lines)
        return f"Journal entry created: {data.get('title', 'entry')}."

    if intent.name == "journal_streak":
        current = data.get("current_streak", 0)
        longest = data.get("longest_streak", 0)
        total = data.get("total_entries", 0)
        msg = f"Journal stats: {total} total entries."
        if current > 0:
            msg += f" You're on a {current}-day streak!"
        if longest > current:
            msg += f" Your longest streak was {longest} days."
        return msg

    if intent.name == "journal_prompt":
        prompts = data.get("prompts", [])
        if not prompts:
            return "What's on your mind? Write anything you'd like."
        lines = ["Here are some journaling prompts:"]
        for p in prompts:
            lines.append(f"  - {p}")
        return "\n".join(lines)

    if intent.name == "transaction_create":
        desc = data.get("description", "purchase")
        amount = data.get("amount", 0)
        return f"Recorded: ${amount} for {desc}."

    if intent.name == "transaction_summary":
        period = data.get("period", "week")
        expense = data.get("total_expense", 0)
        income = data.get("total_income", 0)
        net = data.get("net", 0)
        by_cat = data.get("by_category", {})
        lines = [f"Spending summary ({period}):"]
        lines.append(f"  Total spent: ${expense:.2f}")
        if income > 0:
            lines.append(f"  Total income: ${income:.2f}")
            lines.append(f"  Net: ${net:.2f}")
        if by_cat:
            lines.append("  By category:")
            for cat, total in sorted(by_cat.items(), key=lambda x: x[1], reverse=True):
                lines.append(f"    - {cat}: ${total:.2f}")
        return "\n".join(lines)

    return raw_output


async def _execute_greeting(intent: Intent, user_id: str) -> str:
    """Warm, time-aware greeting — instant fast-path, no LLM needed."""
    from datetime import datetime
    tod = intent.slots.get("time_of_day")
    if tod is None:
        hour = datetime.now().hour
        if hour < 12:
            tod = "morning"
        elif hour < 17:
            tod = "afternoon"
        elif hour < 21:
            tod = "evening"
        else:
            tod = "night"
    # Personalise with the user's EXPLICIT preferred name — the one settings field
    # ("call me Jay" writes it; identity answers and the brain-prompt line read it). This
    # used to import ``user_portrait.load_portrait_field``, which no module defines, so
    # the greeting was never personalised; an account that never chose a name is still
    # greeted without one (the account name is not announced on every "hi").
    name_suffix = ""
    try:
        from identity_facts import preferred_name  # type: ignore[import]
        name = await preferred_name(user_id)
        if name:
            name_suffix = f", {name}"
    except Exception:
        pass
    greetings = {
        "morning":   f"Good morning{name_suffix}! What can I help you with today?",
        "afternoon": f"Good afternoon{name_suffix}! How can I help?",
        "evening":   f"Good evening{name_suffix}! What can I do for you?",
        "night":     f"Good evening{name_suffix}! Still up — what do you need?",
    }
    return greetings.get(tod, f"Hi{name_suffix}! How can I help?")


#: the smart_home slots that ask for a climate SETTING (the brain's ``home`` tool; ``intent-dispatch``): an absolute
#: ``temperature``, a signed change ``delta`` (warmer +, cooler -), an hvac ``mode`` and a ``fan`` speed
_CLIMATE_SLOTS = ("temperature", "delta", "mode", "fan")
_CLIMATE_MODE_SLOT = {"cool": "cool", "heat": "heat", "dry": "dry", "fan": "fan_only", "fan_only": "fan_only", "auto": "auto",
                      "heat_cool": "heat_cool", "off": "off"}


CLIMATE_NOT_ASKED = "I haven't switched anything on or off. Tell me the temperature or the mode you'd like."


def _climate_turns(user_id: str) -> tuple:
    """``(turns, how)``: what the member's own recent turns asked of a climate unit (``climate_ask`` tokens,
    ``write_intent_gate.climate_asks``) and how to use it, from ``ZOE_WRITE_INTENT_GATE``:
    ``"on"`` - a slot no turn backs is dropped (``[]`` when no turn is noted in the window, the set is incomplete, or it cannot
    be read: then nothing is backed);  ``"shadow"`` - the same is worked out and LOGGED, and the slots are sent as on main;
    ``"off"`` - turns are not noted at all, so there is nothing to check against and the slots run exactly as on main."""
    try:
        import write_intent_gate

        how = write_intent_gate.mode()
        if how == "off":
            return [], "off"
        return (write_intent_gate.climate_asks(user_id) or []), ("shadow" if how == "shadow" else "on")
    except Exception:  # noqa: BLE001 - no evidence = nothing backed
        return [], "on"


async def _execute_climate_slots(slots: dict, user_id: str) -> Optional[str]:
    """``smart_home`` with climate slots, through ``smart_home_service.resolve_smart_home`` (the one resolver, the one sender,
    the kernel's door): a mode, then a fan speed, then a temperature or a change, each its own command, said in order. The
    room slot names the room ("bedroom"); none = the house's one climate unit, else one question. Nothing is invented: a
    value the unit does not take is said by the resolver, a number that is not a number is "What temperature?"."""
    from smart_home_service import record_device_receipt, resolve_smart_home

    room = str(slots.get("room") or "").replace("_", " ").strip()

    def _number(value: Any) -> Optional[float]:
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        return out if out == out and abs(out) != float("inf") else None

    class _I:
        domain = "smart_home"
        entity_id = ""
        device_unverified = False
        duration_seconds = 0
        degrees = None
        delta = None
        setting = ""
        temp_named = True

    steps: list = []
    mode = str(slots.get("mode") or "").strip().lower().replace(" ", "_")
    fan = str(slots.get("fan") or "").strip().lower()
    wants_degrees = slots.get("temperature") not in (None, "") or slots.get("delta") not in (None, "")
    if mode or fan:
        # A mode sent to a unit that is off turns it on, and "off" turns it off. The model adds these slots to plain set-point
        # requests (live 2026-12-06), so each is sent only when every one of the person's own recent turns asked for it.
        import climate_ask

        turns, how = _climate_turns(user_id)
        if how != "off":                        # off = turns are not noted: main's behaviour, nothing checked
            verdict = "CLIMATE_SLOT_DROPPED" if how == "on" else "CLIMATE_SLOT_WOULD_DROP"    # shadow observes, never drops
            why = "not_asked" if turns else "no_turn"
            if mode and not climate_ask.backs_mode(mode, turns):
                logger.info("%s slot=mode reason=%s", verdict, why)                             # codes only
                mode = mode if how == "shadow" else ""
            if fan and not climate_ask.backs_fan(fan, turns):
                logger.info("%s slot=fan reason=%s", verdict, why)
                fan = fan if how == "shadow" else ""
            if not (mode or fan or wants_degrees):
                return CLIMATE_NOT_ASKED        # only a slot the person never asked for: nothing is sent, said plainly
    if mode:
        steps.append(("set_hvac_mode", {"setting": _CLIMATE_MODE_SLOT.get(mode, mode)}))
    if fan:
        steps.append(("set_fan_mode", {"setting": fan}))
    if slots.get("temperature") not in (None, ""):
        steps.append(("set_temperature", {"degrees": _number(slots.get("temperature"))}))
    elif slots.get("delta") not in (None, ""):
        delta = _number(slots.get("delta"))
        steps.append(("set_temperature", {"delta": delta} if delta is not None else {"degrees": None}))
    said: list[str] = []
    for action, fields in steps:
        i = _I()
        i.action, i.query = action, room
        for key, value in fields.items():
            setattr(i, key, value)
        result = await resolve_smart_home(i)
        record_device_receipt(user_id, result, "intent_router")
        spoken = (result or {}).get("spoken_summary") or ""
        if spoken:
            said.append(spoken)
        if not (result or {}).get("controlled_entities"):
            break                           # a question, a refusal or a failure: the rest is not done behind it
    return " ".join(said) or None


async def _climate_switch_intent(text: str, intent: Optional[Intent], *, after_veto: bool = False) -> Optional[Intent]:
    """A plain on / off of the air con in ``skybridge_service.climate_switch``'s closed grammar, decided on the device the
    resolver picks for it (``smart_home_service.resolves_to_climate``, asked only for a sentence in the grammar, and only for a
    caller this turn judged allowed to drive the house): a CLIMATE unit = the ``smart_home`` on / off, marked ``climate_switch``
    (the executor then sends to climate units only).

    Detection (``after_veto`` False) covers only the forms the detector does not read ("stop the air con", "air con off", "put
    the air con on", which main reads as a list item): ``intent`` otherwise, main's reading, untouched and with no extra call.
    ``after_veto`` (``climate_veto_exemption``): main's own form ("turn off the air con") that the router head vetoed; None keeps
    the veto."""
    keep = None if after_veto else intent
    try:
        import panel_principal as _pp

        if _pp.home_control_verdict() is not True:
            return keep                 # STEP 1: a caller not judged allowed to drive the house: main's reading, nothing read
        import skybridge_service as _sky_home

        said = _sky_home.climate_switch(text or "")
        if said is None:
            return keep
        slots = (intent.slots or {}) if intent is not None else {}
        mains_form = (intent is not None and intent.name == "smart_home" and slots.get("action") == said[0] and slots.get("query")
                      and not slots.get("entity_ids"))
        if (after_veto and not mains_form) or (not after_veto and intent is not None and intent.name != "list_add"):
            return keep                 # main reads it as something else, or it is main's own form on its normal path
        from smart_home_service import resolves_to_climate

        if not await resolves_to_climate(*said):
            return keep
        return Intent("smart_home", {"action": said[0], "entity": "device", "room": None, "query": said[1], "climate_switch": True})
    except Exception:  # noqa: BLE001 - never break intent detection over a device check
        return keep


async def climate_veto_exemption(intent: Optional[Intent], text: str) -> Optional[Intent]:
    """The chat routes' one step after the router head VETOED a keyword claim (``fast_tiers.keyword_intent_allowed``): main's
    own plain on / off of the air con ("turn off the air con") that the resolver puts on a CLIMATE unit is not vetoed (the
    marked intent comes back); anything else = None, the veto stands. The device check is made only here, after a veto."""
    if intent is None or intent.name != "smart_home":
        return None
    # (an intent detection already put on a climate unit this turn gets that same answer back: the check is made once per turn,
    # ``smart_home_service.resolves_to_climate``; the slot itself is never trusted, and the command still revalidates)
    return await _climate_switch_intent(text, intent, after_veto=True)


def _climate_intent(text: str, unit: str = "") -> Optional[Intent]:
    """The ``smart_home`` intent for a climate setting / question the Skybridge parser reads from ``text`` (None when it reads
    none). ``unit``: the climate unit "it" is for this person in this conversation (``conversation_context``, #3035), for words that name
    none ("make it cooler")."""
    try:
        import skybridge_service as _sky_home

        _bare = re.sub(r"[.!?,;:]+$", "", (text or "").strip().lower())
        home = _sky_home._classify_home(text or "", f" {_bare} ")
    except Exception:  # noqa: BLE001 - never break intent detection over a device parse
        return None
    if home is None or home.domain != "smart_home" or home.action not in _CLIMATE_INTENT_ACTIONS or home.entity_id:
        return None
    unverified = bool(home.device_unverified)
    eid = ""
    if unit and not home.query:
        eid, unverified = unit, False            # "make it cooler" right after the unit was controlled: that unit, by its id
    return Intent("smart_home", {"action": home.action, "entity": "climate", "room": None, "query": home.query, "climate": {
        "degrees": getattr(home, "degrees", None), "delta": getattr(home, "delta", None), "setting": getattr(home, "setting", ""),
        "unverified": unverified, "temp_named": bool(getattr(home, "temp_named", False)), "entity_id": eid}})


async def _something_running_now(user_id: str) -> bool:
    """Is something RINGING or PLAYING that a bare "turn it off" may mean (a ringing timer, a ringing / snoozed alarm, music)? Then
    the turn is the brain's, as on main. Unknown (a check failed or was slow) counts as yes: when in doubt, main's behaviour."""
    try:
        import skybridge_service as _sky

        # the timer store's own public read (what the wall panel shows): a finished, unacknowledged timer is "ringing"
        if any(str(t.get("status") or "") == "ringing" for t in await asyncio.to_thread(_sky.all_active_timers)):
            return True
        import alarms as _alarms

        if _alarms.enabled():
            from db_pool import get_db_ctx

            async def _ringing() -> bool:
                async with get_db_ctx() as db:
                    return bool(await _alarms.active(db))

            if await asyncio.wait_for(_ringing(), timeout=1.5):
                return True
        import music_service as _music

        np = await asyncio.wait_for(_music.now_playing(), timeout=1.5)
        return bool(np) and str(np.get("state") or "") == "playing"
    except Exception:  # noqa: BLE001
        return True


async def _ask_which_device(action: str, user_id: str) -> Optional[str]:
    """A bare "turn it off" with no "it" in this conversation (``detect_intent``): Zoe asks which device. Nothing is sent, no device
    is remembered; the next turn may answer ("the air con"). Something ringing or playing = the brain's turn, as on main (None)."""
    if await _something_running_now(user_id):
        return None
    return WHICH_DEVICE if _ask_which(user_id, action) else None


async def _execute_parsed_climate(slots: dict, user_id: str) -> Optional[str]:
    """A climate setting / question parsed from the person's own words (``_climate_intent``): the one resolver, the one sender
    (``home_control.send``: the adults-only check and the kernel's door decide before anything leaves). The reply is the
    resolver's own, said only after the bridge confirmed (``controlled_entities``); None (not Zoe's turn) = the brain."""
    from skybridge_service import ClimateIntent
    from smart_home_service import record_device_receipt, resolve_smart_home

    c = slots.get("climate") or {}
    i = ClimateIntent(domain="smart_home", action=str(slots.get("action") or ""), query=str(slots.get("query") or ""),
                      entity_id=str(c.get("entity_id") or ""), device_unverified=bool(c.get("unverified")), degrees=c.get("degrees"), delta=c.get("delta"),
                      setting=str(c.get("setting") or ""), temp_named=bool(c.get("temp_named")))
    result = await resolve_smart_home(i)
    record_device_receipt(user_id, result, "intent_router")
    if not (result or {}).get("handled"):
        return None
    return (result or {}).get("spoken_summary") or None


async def _execute_smart_home_intent(intent: Intent, user_id: str) -> Optional[str]:
    """Route light-control intents through the REAL device resolver (ZOE-9).

    This used to FABRICATE an entity id from a string template —
    ``light.{room}``, or ``light.all`` when no room word was recognised — and
    POST it straight at the bridge. Neither id has to exist: this house has zero
    ``light.*`` entities (its real light is ``switch.bedroom_1_switch_1``), and
    the bridge answers HTTP 200 with "Successfully executed …" for ANY entity,
    known or not. So the call did nothing and Zoe said "Lights off." — a silent
    no-op that reported success, which is worse than an error.

    It also duplicated matching that ``smart_home_service`` already does
    properly (real entity lists, class resolution, room context, ambiguity).
    Delegate instead: one resolver, one behaviour, no invented ids.
    """
    if (intent.slots or {}).get("action") == "delayed":
        return command_shapes.DELAYED_COMMAND_REPLY  # nothing runs now, nothing is queued
    try:
        from smart_home_service import record_device_receipt, resolve_smart_home

        slots = intent.slots or {}
        if slots.get("ask_which"):
            return await _ask_which_device(str(slots.get("action") or ""), user_id)
        if slots.get("which_declined"):
            return WHICH_DECLINED          # "never mind" / "not the lights" to "Which device?": nothing sent, nothing recorded
        if slots.get("entity") == "climate" and isinstance(slots.get("climate"), dict):
            return await _execute_parsed_climate(slots, user_id)        # parsed from the person's words (_climate_intent)
        if any(slots.get(k) not in (None, "") for k in _CLIMATE_SLOTS):
            # a temperature / change / mode / fan speed (the brain's home tool): the SAME climate resolver a spoken one uses
            return await _execute_climate_slots(slots, user_id)
        action = slots.get("action", "turn_off")
        room = slots.get("room")

        # The resolver matches on words, not ids: hand it the room the pattern
        # found (if any) plus the device class, and let it find what exists.
        query = f"{room.replace('_', ' ')} light" if room else "light"
        if slots.get("query"):
            query = str(slots["query"])       # a device the Skybridge parser named ("heater"): the resolver matches it on the house's own list

        class _I:
            domain = "smart_home"
            entity_id = ""

        i = _I()
        i.action = "set_brightness" if action in ("dim", "brighten") else action
        i.query = query
        if slots.get("entity_ids"):
            # "turn it off": exactly the devices last controlled for this person in this conversation (``conversation_context``), by id
            i.entity_ids, i.query = tuple(str(e) for e in slots["entity_ids"]), ""
        i.duration_seconds = 25 if action == "dim" else (100 if action == "brighten" else 0)

        # (``climate_switch``: the device check said climate unit; the resolver sends to climate units only, or it is not Zoe's turn)
        result = await resolve_smart_home(i, climate_only=bool(slots.get("climate_switch")))
        # a brain home-tool call reaches here through /api/system/intent-dispatch: its receipt backs "I've turned it on"
        record_device_receipt(user_id, result, "intent_router")
        # The resolver already phrases the outcome — including "which one?" when
        # a bare command is genuinely ambiguous. Speaking its summary is what
        # stops this path from inventing a success it did not verify.
        spoken = (result or {}).get("spoken_summary") or ""
        return spoken or None
    except kernel_door.Refused as exc:      # the Zoe OS kernel said no (ZOE_OS_HOME=kernel): its own line, never "the bridge is down"
        return exc.line()
    except Exception as exc:
        logger.warning("smart_home intent failed: %s", _exc_tag(exc))
        # An HTTPStatusError means the bridge WAS reachable but rejected the
        # request (bad entity/room, revoked HA token, …) — the "make sure it's
        # connected" setup line would be misleading there. Duck-type via
        # exc.response (httpx is imported inside the try, so its exception
        # types can't be referenced safely here).
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status is not None:
            return (
                f"Home Assistant rejected that request (HTTP {status}). "
                "Check the device or room name, and that your Home Assistant token is still valid."
            )
        return (
            "I couldn't reach the smart home bridge. "
            "Make sure Home Assistant is connected — say \"set up home assistant\" to get started."
        )


def _execute_calculate(intent: Intent) -> str:
    """Spoken arithmetic (ZOE-10): the sum was already answered at detection, or ``expression`` is parsed by the same safe parser."""
    slots = intent.slots or {}
    spoken = str(slots.get("spoken") or "").strip()
    if spoken:
        return spoken
    expr = str(slots.get("expression") or "").strip()
    if not expr:
        return "What would you like me to calculate?"
    res = _calc_speech.parse(expr)
    if res is None:
        return "I can only handle numeric expressions. Try something like \"what is 2 + 2\"."
    return res.reply


async def _execute_set_volume_intent(intent: Intent) -> str:
    """Adjust system (ALSA) audio volume for Zoe's TTS output (ZOE-13).

    Calls amixer directly to avoid the auth-gated HTTP endpoint.
    """
    slots = intent.slots or {}
    direction = slots.get("direction", "up")
    level: Optional[int] = slots.get("level")

    try:
        if direction == "set" and level is not None:
            # Set to an absolute percentage
            pct = max(0, min(100, level))
            proc = await asyncio.create_subprocess_exec(
                "amixer", "sset", "Master", f"{pct}%",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=5.0)
            return f"Volume set to {pct}%."
        else:
            # Relative adjustment: read current level, step by 15
            proc = await asyncio.create_subprocess_exec(
                "amixer", "sget", "Master",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            m = re.search(r"\[(\d+)%\]", stdout.decode(errors="replace"))
            current = int(m.group(1)) if m else 50
            step = 15
            new_vol = min(100, current + step) if direction == "up" else max(0, current - step)
            proc2 = await asyncio.create_subprocess_exec(
                "amixer", "sset", "Master", f"{new_vol}%",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc2.communicate(), timeout=5.0)
            label = "louder" if direction == "up" else "quieter"
            return f"Got it, speaking a bit {label} now (volume at {new_vol}%)."
    except Exception as exc:
        logger.warning("set_volume intent failed: %s", _exc_tag(exc))
        direction_word = "up" if direction != "down" else "down"
        if direction_word == "up":
            return "I'll try to speak louder. You can also adjust volume in Settings."
        return "I'll try to speak more softly. You can also adjust volume in Settings."


def _parse_date(raw: str, today: Optional["date"] = None) -> Optional[str]:
    """Resolve a date phrase to ISO. `today` anchors relative phrases ("today",
    "tomorrow", weekdays, year-less "June 3"); callers with a household clock
    (reminders → ZOE_TIMEZONE) pass it, the default is the server's local date."""
    from datetime import date, timedelta
    raw = raw.strip().lower()
    today = today or date.today()

    if raw == "today":
        return today.isoformat()
    if raw == "tomorrow":
        return (today + timedelta(days=1)).isoformat()

    # An EXPLICIT date wins over the weekday heuristic: "Saturday 3 October",
    # said on Saturday 3 October, is TODAY — not next Saturday (day-sim 2026-10-03
    # booked it on the 10th). The weekday is only a label once a date is named.
    explicit = _parse_explicit_date(re.sub(_LEADING_WEEKDAY_RE, "", raw), today)
    if explicit:
        return explicit
    import calendar_when

    if calendar_when.read(raw, today).kind == calendar_when.ASK:
        return None      # "friday 31 february": a date that does not exist is not "the coming Friday"

    day_names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for i, name in enumerate(day_names):
        if raw.startswith(name):
            days_ahead = (i - today.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7
            return (today + timedelta(days=days_ahead)).isoformat()
    return None


# "on saturday, " / "sat the " — a weekday label in front of an explicit date.
_LEADING_WEEKDAY_RE = (
    r"^(?:on\s+)?(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)"
    r"(?:day|sday|nesday|rsday|urday)?\b[\s,]*(?:the\s+)?"
)


def _parse_explicit_date(raw: str, today: "date") -> Optional[str]:
    """ISO for an explicit month+day ("october 3", "3rd of october", optional
    year) or ISO date in `raw`, else None - also for a day that does not exist
    ("february 31", "2027-02-31"). A year-less date stays in `today`'s
    year (callers such as reminders roll a past one forward)."""
    from datetime import date as _date

    iso = _explicit_date_words(raw, today)
    try:
        return _date.fromisoformat(iso).isoformat() if iso else None
    except ValueError:
        return None


def _explicit_date_words(raw: str, today: "date") -> Optional[str]:
    """The year, month and day the words give, as YYYY-MM-DD, NOT checked to be a real day."""
    raw = re.sub(r"^the\s+", "", raw)
    # "26/10", "7/8/2026", "7-8-26": numeric dates are household day-first (date_locale.py).
    # ISO (2026-10-05) is not a numeric-slash date and falls through to its own branch.
    from date_locale import parse_numeric_date

    if re.match(r"\d{1,2}\s?[/.\-]\s?\d", raw) and not re.match(r"\d{4}-\d{2}-\d{2}", raw):
        nd = parse_numeric_date(raw, purpose="future")  # reminders: 5/11/27 is 2027, not 1927
        if nd:
            return f"{nd.year or today.year:04d}-{nd.month:02d}-{nd.day:02d}"
    months = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
        "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
        "november": 11, "december": 12,
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    m = re.match(r"(\w+)\s+(\d{1,2})(?!\d)(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", raw)
    if m:
        month_name, day, year = m.group(1), int(m.group(2)), m.group(3)
        month = months.get(month_name)
        if month:
            yr = int(year) if year else today.year
            return f"{yr:04d}-{month:02d}-{day:02d}"

    m = re.match(r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(\w+)(?:,?\s+(\d{4}))?", raw)
    if m:
        day, month_name, year = int(m.group(1)), m.group(2), m.group(3)
        month = months.get(month_name)
        if month:
            yr = int(year) if year else today.year
            return f"{yr:04d}-{month:02d}-{day:02d}"

    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return m.group(0)

    return None


def _parse_time(raw: str) -> Optional[str]:
    raw = raw.strip().lower()
    raw = raw.replace(".", ":")
    m = re.match(r"^(\d{1,4})(?::(\d{2}))?\s*(am|pm)?(?:\b|$)", raw)
    if m:
        hour_str = m.group(1)
        minute_group = m.group(2)
        ampm = m.group(3)
        if minute_group is not None:
            hour = int(hour_str)
            minute = int(minute_group)
        elif len(hour_str) in (3, 4):
            hour = int(hour_str[:-2])
            minute = int(hour_str[-2:])
        else:
            hour = int(hour_str)
            minute = 0
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if hour < 0 or hour > 23 or minute < 0 or minute > 59:
            return None
        return f"{hour:02d}:{minute:02d}"
    return None
