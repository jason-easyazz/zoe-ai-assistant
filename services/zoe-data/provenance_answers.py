"""provenance_answers - "why did you say that?", "what do you know about me?", the one-sentence fix and "off the record" (BM5).

Why. Zoe answered from a recall packet and could not say where an answer came from; "what do you know about me" went to the
brain, which summarised whatever it had in context; a correction was an apology; and nothing let the owner say "this is not
for your memory". The best products converge on the same four verbs (ChatGPT's per-reply sources, Claude's view / edit /
pause, Gemini's "explain the information it used"); a household assistant that listens all day needs them more.

What. ONE deterministic tier (``fast_tiers.resolve``, before the router and the brain, on every channel that uses the core:
chat, voice, LiveKit, Telegram). Every answer is built from stored rows - never on the brain's say-so - and every one is
bounded and spoken-length:

1. **"why did you say that?" / "where did you get that?" / "how do you know that?"** - right after a reply. The ledger
   (``memory_provenance``) holds the ids of the rows that reply restated; the answer re-reads each row and names the best one's
   DAY and the OWNER'S OWN WORDS, verbatim (the row's ``source_excerpt`` for a writer whose excerpt is by contract the owner's
   turn; else the owner's own verbatim turn from the ``exact_words`` index; never a model's paraphrase, never another member's
   words, never a guest's, never an unverified voice's). A reply that used no memory says so plainly. No record of the previous
   reply (a lane that records nothing, a stale turn, another conversation's reply) says it cannot tell - it is never "no memory
   used". A RESTART no longer empties the ledger: ``reply_ledger`` (migration 0044) persists one id-only row per reply, per
   conversation, and answers the conversation's first turn after the process starts.
2. **"what do you know about me?" / "what have you got on me?"** - a bounded, grouped summary of the owner's own rows: people,
   places, routines, preferences, recent threads; counts and the newest items. Voice: counts + one newest item per group and a
   hand-off to chat for the full list. Chat / Telegram: the longer list with dates. **Private classes (health, feelings, money,
   relationships in trouble, secrets) are counted, never read, unless pulled by name** ("what do you know about my health").
3. **The one-sentence fix** - "that's wrong, it's X" / "actually X" on the turn right after (1) edits the named row through the
   existing correction path (``correction_apply``, ``ZOE_CORRECTION_APPLY``) and says what it now holds. "forget it" on that
   same turn forgets THAT row (and the twin rows the same utterance left, and the owner's quoted turn in the exact-words index).
4. **Off the record** - "off the record: ...", "don't remember this", "this stays between us". The cue plus a payload marks THAT
   turn; a bare cue arms the NEXT turn (``memory_provenance``). A marked turn reaches no extractor, no digest, no person
   extractor, no exact-words index, no nightly catch-up (its transcript row carries ``off_record``) and no write of the
   ``MemoryService.ingest`` choke point; the only trace is one audit log line without the words.

Walls (each pinned by ``tests/test_provenance_answers.py``): a guest and an unregistered id are told so and nothing is read; a
speaker the voice gate rejected is told so and nothing is read; every read is scoped to the asking user; "what do you know about
<another household member>" is refused; a forgotten row is not quoted; a sensitive row's words are never spoken on the voice
channel.

Flag ``ZOE_MEMORY_PROVENANCE_ANSWERS`` (default ON; ``0|false|no|off`` = the tier does nothing). The fix verb additionally needs
``ZOE_CORRECTION_APPLY`` (the existing correction path's own flag, default OFF): without it the answer says plainly that it cannot
change a note by voice yet - it never claims a fix it did not make.

VOICE-PATH: runs inside ``fast_tiers.resolve`` (the voice channel calls it); a turn that is none of these shapes costs one
anchored regex; an answer is one bounded read of the owner's rows (<= ``SCAN_LIMIT``) plus up to 3 row gets.
"""
from __future__ import annotations

import memory_actor
import asyncio
import datetime
from functools import lru_cache
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import memory_provenance as mp

logger = logging.getLogger(__name__)

ENV = mp.ENV
SCAN_LIMIT = 1000
QUOTE_MAX_CHARS = 120
ITEM_MAX_CHARS = 70
VOICE_CHANNELS = frozenset({"voice", "livekit"})
_GUEST_IDS = frozenset({"", "guest", "anonymous", "voice-guest", "voice-daemon"})
RECENT_WINDOW_S = 7 * 86400
#: rows read per get / lookups bound a turn: the whole answer must stay inside a voice turn
READ_BUDGET_S = 4.0


def enabled() -> bool:
    return mp.enabled()


def _is_guest(user_id: Optional[str]) -> bool:
    u = (user_id or "").strip().lower()
    return u in _GUEST_IDS or u.startswith("guest-")


# ── replies (fixed strings; the tests pin their promises) ─────────────────────

UNKNOWN_REPLY = ("I don't have a record of what that answer came from. Ask me right after one of my answers "
                 "and I'll tell you where it came from.")
NO_MEMORY_REPLY = ("I didn't use anything I'd remembered about you for that - it was just my answer to what you said.")
EXTRA_SENTENCES = {
    "offer": " The offer to add a contact was me following up on someone you'd mentioned.",
    "raise": " I also brought up something you'd told me earlier, on my own.",
    "brief": " I also mentioned something from your day that I'd noted.",
}
UNMATCHED_REPLY = ("I had some notes about you in front of me, but nothing in that answer came from them.")
FORGOTTEN_REPLY = "That came from a note I've since removed, so I can't show you where it came from."
NOT_YOURS_REPLY = ("That came from a note someone else in the house shared with me, so I won't repeat it.")
#: the source id is not one of the asker's own rows: someone else's, or a row of theirs that has since been erased. Which one is not
#: checked - telling them apart would mean reading a row that may not be theirs (:func:`_own_row`).
NOT_FOUND_REPLY = ("That came from a note I can't show you - it isn't one of yours, or it's since been removed.")
UNVERIFIED_ROW_REPLY = ("That came from something said at the panel that I couldn't tie to you, so I won't quote it.")
GUEST_REPLY = ("I don't keep anything about guests, so there's nothing for me to show. "
               "Sign in and I can tell you what I know about you.")
GUEST_ABOUT_OTHER_REPLY = "I don't share what I know about the people here with guests."
OTHER_MEMBER_REPLY = "I keep what I know about each person to that person, so I can't share that."
UNVERIFIED_SPEAKER_REPLY = ("I couldn't tell who was speaking, so I haven't shared anything - say it again once I know it's you.")
UNCONFIRMED_ONLY_REPLY = ("I have a few notes about you, but I couldn't tie any of them to something you actually said, so I haven't "
                          "listed them. Want to go through them? Tell me what's right and I'll keep it.")
NOTHING_KNOWN_REPLY = ("I don't know much about you yet. Tell me something and say \"remember that\" and I'll keep it.")
STORE_DOWN_REPLY = "I couldn't reach my memory just now, so I can't say - try again in a moment."
FIX_TAIL = "If that's wrong, tell me the right answer, or say forget it."
ASK_FIX_REPLY = "Okay - what's the right answer?"
FIX_NEEDS_SENTENCE = ("I can't tell which part to change. Tell me the whole thing, for example "
                      "\"my sister is called Marisa\", and I'll fix it.")
FIX_OFF_REPLY = ("I can't change a note by voice yet. Say forget it to drop it, then tell me the right answer.")
FIX_GONE_REPLY = "That note's already gone, so there's nothing to fix."
FIX_TURN_REPLY = ("That was your own words from what you said, so there's no note of mine to correct. "
                  "Say forget it to drop it, or tell me the right thing and I'll keep that.")
FORGET_GONE_REPLY = "There's nothing there to forget - it's already gone."
#: "forget it" on a row id not found among the asker's own rows: nothing was erased, so it is never spoken as "gone"
FORGET_NOT_FOUND_REPLY = "I couldn't find that note among yours, so I haven't forgotten anything."
OFF_RECORD_ACKS = {
    "off_the_record": "Okay, off the record - I won't keep your next message.",
    "between_us": "Understood, this stays between us - I won't keep your next message.",
    "dont_remember": "Okay, I won't remember your next message.",
}
PRIVATE_NOTE_VOICE = "Some things are private, so I only share those if you ask."
HANDOFF_VOICE = "Want me to go on?"

_DIRECT_TEXT = {
    "identity": "That came from your account details, not from something you told me.",
    "provenance": "That was me showing where my last answer came from.",
    "correction": "That was me acting on what you'd just told me.",
    "ask_to_remember": "That was me acting on what you'd just asked me to keep.",
    "roster": "That was me checking the list you gave me, not something I'd remembered.",
    "self_model": "That was me describing myself from my own settings, not something you told me.",
}
_DIRECT_LOOKUP_DOMAINS = frozenset({"time", "weather", "lists", "calendar", "reminders", "timers", "music", "smart_home"})
_DIRECT_STORED_DOMAINS = frozenset({"memory", "people"})


# ── shapes (pure) ─────────────────────────────────────────────────────────────

_LEAD = r"(?:(?:ok(?:ay)?|hey|hi|so|but|wait|hang\s+on|hold\s+on|um+|uh+|zoe|and|well|right|sorry|oh|please)[,.\s]+)*"
_TAIL = r"(?:\s+(?:just\s+now|exactly|again|please|zoe|then|though))*\s*[?.!]*\s*$"
_THAT = r"(?:that|this|it|so)"
_EXPLAIN_BODIES = (
    rf"why\s+(?:did|do|would)\s+you\s+(?:just\s+)?(?:say|tell\s+me|mention|think)\s+{_THAT}",
    r"why\s+did\s+you\s+bring\s+(?:that|it|this)\s+up",
    rf"why(?:'d|\s+would)\s+you\s+say\s+{_THAT}",
    rf"why\s+(?:are\s+you\s+)?saying\s+{_THAT}",
    r"where\s+(?:did|do|would)\s+you\s+(?:just\s+)?(?:get|got|find|hear|pull|learn)\s+(?:that|this|it)(?:\s+(?:from|info|information))?",
    r"where(?:'d|\s+did)\s+you\s+(?:get|find|hear)\s+(?:that|this|it)(?:\s+from)?",
    r"where\s+(?:is|was)\s+(?:that|this)\s+from",
    rf"how\s+(?:did|do|would|could)\s+you\s+(?:just\s+)?know\s+{_THAT}",
    rf"how\s+come\s+you\s+(?:said|know|knew)\s+{_THAT}",
    rf"what\s+(?:made|makes)\s+you\s+(?:say|think)\s+{_THAT}",
    r"what\s+(?:are\s+you|is\s+that)\s+based\s+on",
    r"what(?:'s|\s+is)\s+(?:that|your\s+answer)\s+based\s+on",
    r"what\s+are\s+you\s+basing\s+(?:that|this|it)\s+on",
    r"what(?:'s|\s+is)\s+your\s+source(?:\s+for\s+that)?",
    r"who\s+told\s+you\s+(?:that|this)",
    r"show\s+me\s+where\s+(?:you\s+got|that\s+came\s+from|you\s+heard)\s*(?:that|it)?",
)
_EXPLAIN_RE = re.compile(rf"^\s*{_LEAD}(?:{'|'.join(_EXPLAIN_BODIES)}){_TAIL}", re.IGNORECASE)

_KNOW_VERB = r"(?:know|got|have|remember|recall|stored?|kept?|keep(?:ing)?|learn(?:ed|t)?|hold(?:ing)?)"
_KNOW_ME_BODIES = (
    rf"what\s+(?:do|have|did|would|are)\s+you\s+(?:really\s+)?(?:got|have|{_KNOW_VERB})\s+(?:on|about)\s+me(?:\s+so\s+far|\s+now|\s+until\s+now)?",
    rf"what\s+(?:do|have|did)\s+you\s+(?:really\s+)?(?:got|have|{_KNOW_VERB})\s+(?:on|about)\s+me\s+(?:in\s+detail|in\s+full|altogether)",
    r"what\s+(?:have|did)\s+i\s+(?:told|tell)\s+you(?:\s+(?:so\s+far|about\s+(?:me|myself)|until\s+now))?",
    r"what(?:'s|\s+is)\s+in\s+(?:your|the)\s+memory\s+(?:of|about|for|on)\s+me",
    r"what(?:'s|\s+is)\s+in\s+my\s+memory",
    rf"(?:tell|show|give)\s+me\s+(?:everything|all|what)\s+(?:that\s+)?you\s+(?:{_KNOW_VERB})\s*(?:about|on)?\s*(?:me)?(?:\s+so\s+far)?",
    rf"show\s+me\s+what\s+you\s+(?:{_KNOW_VERB})\s+(?:about|on)\s+me",
    r"what\s+(?:information|info|data|details)\s+(?:do|have)\s+you\s+(?:have|got|kept?|stored?)\s+(?:on|about)\s+me",
)
_KNOW_ME_RE = re.compile(rf"^\s*{_LEAD}(?:{'|'.join(_KNOW_ME_BODIES)}){_TAIL}", re.IGNORECASE)
_MORE_RE = re.compile(r"\b(?:everything|all|in\s+detail|in\s+full|altogether)\b", re.IGNORECASE)
#: "what do you know about my health" - the private classes are pulled by name
_KNOW_TOPIC_RE = re.compile(
    rf"^\s*{_LEAD}what\s+(?:do|have|did)\s+you\s+(?:really\s+)?(?:got|have|{_KNOW_VERB})\s+(?:on|about)\s+my\s+"
    rf"(?P<topic>health|medical(?:\s+(?:stuff|history|conditions?))?|medications?|medicines?|mood|moods|feelings|emotions?|"
    rf"mental\s+health|finances|money|debts?)(?:\s+so\s+far)?{_TAIL}", re.IGNORECASE)
#: "what do you know about Jason" - a third person
_KNOW_OTHER_RE = re.compile(
    rf"^\s*{_LEAD}what\s+(?:do|have|did)\s+you\s+(?:really\s+)?(?:got|have|{_KNOW_VERB})\s+(?:on|about)\s+"
    rf"(?P<name>(?!me\b|myself\b|my\b|the\b|a\b|an\b|it\b|that\b|this\b|you\b|us\b|our\b|everything\b|anything\b)[A-Za-z][A-Za-z'’\-]{{1,30}}"
    rf"(?:\s+[A-Za-z][A-Za-z'’\-]{{1,30}})?)(?:\s+so\s+far)?{_TAIL}", re.IGNORECASE)

_FORGET_IT_RE = re.compile(
    rf"^\s*{_LEAD}(?:yes[,.\s]+|yeah[,.\s]+|yep[,.\s]+)?(?:please\s+)?(?:forget|delete|remove|erase|drop|scrap|ditch)\s+"
    rf"(?:that|it|this)(?:\s+(?:one|note|fact|memory))?\s*(?:please)?\s*[.!]*\s*$", re.IGNORECASE)

_WRONG = (r"(?:(?:that(?:'s|\s+is|\s+was)|it(?:'s|\s+is|\s+was)|this\s+is)\s+(?:just\s+)?(?:wrong|not\s+right|incorrect|not\s+correct|"
          r"not\s+true|false|out\s+of\s+date|not\s+quite\s+right)"
          r"|(?:that|it)\s+(?:isn['’]?t|is\s+not|wasn['’]?t)\s+(?:right|true|correct)"
          r"|you(?:'ve|\s+have|\s+got|\s+are)\s+(?:got\s+)?(?:that|it)?\s*wrong"
          r"|you(?:'re|\s+are)\s+wrong)")
_IT_IS = r"(?:it(?:'s|\s+is|\s+was)|its|that(?:'s|\s+is)|they(?:'re|\s+are))"
_FIX_WRONG_RE = re.compile(
    rf"^\s*{_LEAD}(?:no[,.\s]+|nope[,.\s]+)?{_WRONG}(?:\s*[,;.\-–—:]+\s*(?:actually\s+|really\s+)?(?:{_IT_IS}\s+)?(?P<x>.+?))?\s*[.!]*\s*$",
    re.IGNORECASE | re.DOTALL)
_FIX_ACTUALLY_RE = re.compile(
    rf"^\s*{_LEAD}(?:no[,.\s]+|nope[,.\s]+)?(?:actually|in\s+fact|really)[,\s]+(?:{_IT_IS}\s+)?(?P<x>.+?)\s*[.!]*\s*$",
    re.IGNORECASE | re.DOTALL)
_FIX_NO_ITS_RE = re.compile(rf"^\s*{_LEAD}(?:no|nope)[,.\s]+{_IT_IS}\s+(?P<x>.+?)\s*[.!]*\s*$", re.IGNORECASE | re.DOTALL)
_NOT_Y_RE = re.compile(r"[,;]?\s*\bnot\s+.+$", re.IGNORECASE)
_NOT_A_FIX_RE = re.compile(
    r"^(?:can|could|would|will|please|set|add|remind|play|turn|what|when|where|who|why|how|is|are|do|does|did|tell|show|call|text|open)\b",
    re.IGNORECASE)


@dataclass(frozen=True)
class Ask:
    kind: str                # explain | know_me | know_topic | know_other | forget_it | fix
    topic: str = ""          # know_topic: health | mood | money
    name: str = ""           # know_other
    more: bool = False       # know_me: asked for everything
    value: str = ""          # fix: the corrected value / sentence ("" = "that's wrong" alone)


def _topic_class(raw: str) -> str:
    r = raw.lower()
    if r.startswith(("health", "medic", "mental")) or "condition" in r:
        return "health"
    if r.startswith(("mood", "feel", "emotion")):
        return "mood"
    return "money"


def parse_stateless(text: str) -> Optional[Ask]:
    """The shapes that need no conversation state: explain / know-me / know-topic / know-other. Pure."""
    t = (text or "").strip()
    if not t or len(t) > 200 or t.count("\n") > 1:
        return None
    if _EXPLAIN_RE.match(t):
        return Ask("explain")
    m = _KNOW_TOPIC_RE.match(t)
    if m:
        return Ask("know_topic", topic=_topic_class(m.group("topic")))
    if _KNOW_ME_RE.match(t):
        return Ask("know_me", more=bool(_MORE_RE.search(t)))
    m = _KNOW_OTHER_RE.match(t)
    if m:
        return Ask("know_other", name=m.group("name").strip())
    return None


def is_forget_it(text: str) -> bool:
    """"forget it" / "forget that" / "delete this note": words that mean the row the previous answer named, when it named one. Pure."""
    return bool(_FORGET_IT_RE.match((text or "").strip()))


def parse_stateful(text: str) -> Optional[Ask]:
    """The shapes that mean the row the previous answer named: "forget it", "that's wrong, it's X", "actually X". Only ever
    consulted on the turn right after an answer named a row. Pure."""
    t = (text or "").strip()
    if not t or len(t) > 240 or t.count("\n") > 1:
        return None
    if _FORGET_IT_RE.match(t):
        return Ask("forget_it")
    m = _FIX_WRONG_RE.match(t)
    if m:
        return Ask("fix", value=_clean_value(m.group("x") or ""))
    for rx in (_FIX_NO_ITS_RE, _FIX_ACTUALLY_RE):
        m = rx.match(t)
        if m:
            v = _clean_value(m.group("x") or "")
            if v and not _NOT_A_FIX_RE.match(v) and "?" not in v:
                return Ask("fix", value=v)
    return None


def _clean_value(x: str) -> str:
    x = re.sub(r"\s+", " ", x or "").strip(" \t,;.!-–—")
    x = _NOT_Y_RE.sub("", x).strip(" \t,;.!-–—")
    return x[:200]


# ── dates ─────────────────────────────────────────────────────────────────────

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
           "December")


def spoken_day(epoch: float, now: Optional[float] = None) -> str:
    """"earlier today" | "yesterday" | "on Tuesday" (within a week) | "on 3 October" (+ year when it is not this one), in the
    household timezone. Pure (``now`` injectable)."""
    from time_utils import zoe_timezone

    tz = zoe_timezone()
    when = datetime.datetime.fromtimestamp(epoch, tz)
    today = datetime.datetime.fromtimestamp(time.time() if now is None else now, tz)
    days = (today.date() - when.date()).days
    if days <= 0:
        return "earlier today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"on {_WEEKDAYS[when.weekday()]}"
    out = f"on {when.day} {_MONTHS[when.month - 1]}"
    return out + (f" {when.year}" if when.year != today.year else "")


def short_day(epoch: float, now: Optional[float] = None) -> str:
    """"3 Oct" / "3 Oct 2025" for the chat list."""
    from time_utils import zoe_timezone

    tz = zoe_timezone()
    when = datetime.datetime.fromtimestamp(epoch, tz)
    today = datetime.datetime.fromtimestamp(time.time() if now is None else now, tz)
    s = f"{when.day} {_MONTHS[when.month - 1][:3]}"
    return s + (f" {when.year}" if when.year != today.year else "")


# ── sensitivity (pure) ────────────────────────────────────────────────────────

_HEALTH_RE = re.compile(
    r"\b(?:health|medical|medications?|medicines?|prescri\w+|diagnos\w+|doctor|surgery|hospital|therap\w+|psychiatr\w+|"
    r"psycholog\w+|counsell?\w+|depress\w+|anxi\w+|panic|migraines?|cancer|chemo\w*|diabet\w+|insulin|asthma|epilep\w+|allerg\w+|"
    r"pregnan\w+|miscarr\w+|fertility|ivf|menopaus\w+|blood\s+pressure|cholesterol|disorder|addict\w+|rehab|alcoholi\w+|"
    r"self[- ]harm|suicid\w+|grief|bereave\w+|funeral|passed\s+away|sick|illness|disease|condition|symptoms?|injur\w+)\b", re.IGNORECASE)
_MONEY_RE = re.compile(
    r"\b(?:salary|wages?|income|debts?|loans?|mortgage|bankrupt\w*|credit\s+score|tax\s+return|savings|owes?|owing|pay\s*cut|"
    r"redundan\w+|fired|laid\s+off|overdrawn|broke)\b", re.IGNORECASE)
_PRIVATE_RE = re.compile(
    r"\b(?:sexual\w*|gay|lesbian|bisexual|transgender|religio\w+|christian|muslim|jewish|hindu|atheist|affair|cheat\w+|divorc\w+|"
    r"separated|separation|abus\w+|assault\w*|arrest\w*|convict\w*|prison|immigration|visa|password|passcode|pin\s+number|"
    r"secret|private|confidential)\b", re.IGNORECASE)


def sensitive_classes(text: str, meta: Optional[dict] = None) -> frozenset:
    """Every private class a row falls in (``health`` | ``mood`` | ``money`` | ``private``); empty for an ordinary fact. A worry about
    a diagnosis is health AND mood - a pull by either name finds it. Conservative on purpose: a row that MIGHT be private is
    counted, not read. Pure."""
    meta = meta or {}
    out = set()
    mtype = str(meta.get("memory_type") or "").lower()
    if mtype == "health":
        out.add("health")
    if mtype == "emotional_moment":
        out.add("mood")
    try:
        from memory_service import MemoryRef, is_emotional_memory

        if is_emotional_memory(MemoryRef(id="", text=text or "", metadata=meta)):
            out.add("mood")
    except Exception:  # noqa: BLE001
        pass
    # a curated row filed under a sensitive category (memories-space P7, owner D10 / D11) is private whatever its words say
    cat = str(meta.get("curated_category") or "").lower()
    if cat in ("health", "medication"):
        out.add("health")
    elif cat == "money":
        out.add("money")
    t = text or ""
    if _HEALTH_RE.search(t):
        out.add("health")
    if _MONEY_RE.search(t):
        out.add("money")
    if _PRIVATE_RE.search(t):
        out.add("private")
    return frozenset(out)


_CLASS_ORDER = ("health", "money", "private", "mood")


def sensitive_class(text: str, meta: Optional[dict] = None) -> str:
    """The primary private class of a row ("" for an ordinary fact): health, then money, private, mood. Pure."""
    got = sensitive_classes(text, meta)
    return next((c for c in _CLASS_ORDER if c in got), "")


# ── grouping (pure) ───────────────────────────────────────────────────────────

_RELATION_RE = re.compile(
    r"\b(?:sister|brother|mother|father|mum|mom|dad|wife|husband|partner|girlfriend|boyfriend|son|daughter|grand\w+|aunt|uncle|"
    r"cousin|niece|nephew|friend|colleague|boss|neighbou?r|flatmate|roommate|fianc\w+|in-law|kids?|children|baby)\b",
    re.IGNORECASE)
_PLACE_RE = re.compile(
    r"\b(?:lives?\s+in|living\s+in|moved\s+(?:to|from)|(?:is|am|are|comes?|came)\s+from|originally\s+from|born\s+in|grew\s+up\s+in|works?\s+(?:at|in|for)|home\s+is|"
    r"(?:owns?|has|have|had)\s+(?:a|an|the)\s+(?:\w+\s+){0,2}(?:house|apartment|flat|unit|cottage|farm|office|business)|"
    r"hometown|address|based\s+in|flying\s+(?:in\s+)?from)\b", re.IGNORECASE)
_ROUTINE_RE = re.compile(
    r"\b(?:every\s+(?:day|morning|evening|night|week|weekend|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|each\s+"
    r"(?:morning|evening|day|week)|daily|weekly|usually|always|routine|on\s+(?:mondays|tuesdays|wednesdays|thursdays|fridays|"
    r"saturdays|sundays|weekdays|weekends)|walks?\s+the\s+dog|night\s+shifts?|shifts?|gym|runs?\s+(?:every|at)|wakes?\s+up|"
    r"gets?\s+up|bedtime|commut\w+)\b", re.IGNORECASE)
_PREF_RE = re.compile(
    r"\b(?:likes?|loves?|prefers?|favou?rite|hates?|dislikes?|can't\s+stand|enjoys?|fan\s+of|vegetarian|vegan|pescatarian|"
    r"doesn't\s+(?:like|eat|drink))\b", re.IGNORECASE)
# One happening, plan or passing state - NOT a standing place / routine / preference. "User enjoys being back in their office" is
# today, not a place; "User plans to eat food and relax" is a plan, not a liking (found in a live review, 2026-10-12: both were filed under a standing
# group because a bare noun ("office") or verb ("eat", "enjoys") matched). They stay "other" (listed with a date in chat, never
# spoken as an example of where the owner lives or what they like).
_EPISODE_RE = re.compile(
    r"\b(?:plans?\s+to|planning\s+to|is\s+going\s+to|going\s+to|wants?\s+to|would\s+like\s+to|hopes?\s+to|intends?\s+to|"
    r"about\s+to|is\s+(?:back|home|away|currently|now|feeling|being|having|seeing|visiting|heading|driving|resting|tired)|"
    r"(?:just|recently)\s+\w+|today|tonight|tomorrow|yesterday|this\s+(?:morning|afternoon|evening|week|weekend)|later|soon|"
    r"enjoys?\s+being|feels?|feeling|drove|visited|saw|went|came|returned|got\s+back)\b", re.IGNORECASE)
GROUPS = ("people", "places", "routines", "preferences", "other")


def group_of(text: str, meta: Optional[dict] = None) -> str:
    """people | places | routines | preferences | other. First match wins in that order. Pure."""
    meta = meta or {}
    mtype = str(meta.get("memory_type") or "").lower()
    etype = str(meta.get("entity_type") or "").lower()
    if etype in ("person", "person_pending") or mtype in ("person", "relationship") or _RELATION_RE.search(text or ""):
        return "people"
    if mtype not in ("habit", "preference") and _EPISODE_RE.search(text or ""):
        return "other"
    if _PLACE_RE.search(text or ""):
        return "places"
    if mtype == "habit" or _ROUTINE_RE.search(text or ""):
        return "routines"
    if mtype == "preference" or _PREF_RE.search(text or ""):
        return "preferences"
    return "other"


_USER_POSS_RE = re.compile(r"\b(?:the\s+)?user['’]s\b", re.IGNORECASE)
def _subject_adverbs() -> list:
    """The adverbs that may sit between "User" and its verb ("User always walks"), per-language lexicon data (``subject_adverbs``)."""
    try:
        import lexicons

        return list(lexicons.words("en", "subject_adverbs"))
    except Exception:  # noqa: BLE001 - the rewrite degrades to "no adverbs", never to an error
        return []


@lru_cache(maxsize=1)
def _third_subject_re() -> "re.Pattern":
    advs = "|".join(sorted(map(re.escape, _subject_adverbs()), key=len, reverse=True))
    adv = rf"(?P<adv>(?:(?:{advs})\s+)*)" if advs else r"(?P<adv>)"
    return re.compile(rf"^(?:the\s+)?(?:user|speaker)\s+{adv}(?P<verb>[A-Za-z']+)\b(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)


#: another person already named earlier in the clause: a capitalised word, a relation word, or a possessive ("Quillan", "his sister", "Pell's")
_OTHER_PERSON_RE = re.compile(r"(?:\b[A-Z][a-z]+|\b(?:sister|brother|mother|father|mum|mom|dad|wife|husband|partner|son|daughter|friend|"
                              r"boss|neighbou?r|colleague|cousin|aunt|uncle|kids?|children)\b|['’]s\b)")
_IRREGULAR_VERB = {"is": "are", "has": "have", "was": "were", "does": "do", "doesn't": "don't", "isn't": "aren't", "hasn't": "haven't",
                   "goes": "go", "wasn't": "weren't"}
#: the third-person "-s" of a present-tense verb, taken off ("enjoys" -> "enjoy", "tries" -> "try", "watches" -> "watch"); a past
#: tense ("drove"), a modal ("will", "can") and a bare verb pass unchanged
_NOT_THIRD_S = frozenset({"was", "has", "is", "does", "goes", "this", "always", "perhaps", "sometimes", "less", "unless", "plus"})


def _second_person_verb(verb: str) -> str:
    low = verb.lower()
    if low in _IRREGULAR_VERB:
        return _IRREGULAR_VERB[low]
    if low in _NOT_THIRD_S or len(low) < 3 or not low.endswith("s") or low.endswith(("ss", "us")):
        return verb
    if low.endswith("ies"):
        return verb[:-3] + "y"
    if low.endswith(("ches", "shes", "sses", "xes", "zes")):
        return verb[:-2]
    return verb[:-1]


#: a verb that takes a clause of its OWN ("User says Quillan likes tea and hates coffee"): whatever follows has another subject
_CLAUSE_VERBS = frozenset({"say", "think", "know", "believe", "hope", "feel", "mention", "tell", "worry", "wish", "mean", "see", "hear",
                           "notice", "remember", "forget", "find", "learn", "realise", "realize", "understand", "guess", "suppose",
                           "assume", "claim", "explain", "report", "add", "note", "decide", "said", "thought", "knew", "told", "felt"})
#: words that open another clause (and so another subject) before a coordinated verb
_CLAUSE_OPENER_RE = re.compile(r"\b(?:he|she|they|it|we|i|you|that|who|whom|which|whose|because|since|while|when|where|if|as|after|before|"
                               r"so|than|until|unless|although|though)\b", re.IGNORECASE)
_MODAL_INFINITIVE_RE = re.compile(r"\b(?:to|can|could|will|would|should|might|must|may)\s+[a-z]+", re.IGNORECASE)
_COORD_RE = re.compile(r"(?P<sep>,\s*(?:(?:and|but|or)\s+)?|\s+(?:and|but|or)\s+)(?P<adv>(?:(?:then|[a-z]+ly)\s+)*)(?P<verb>[A-Za-z']+)"
                       r"(?=(?P<after>\s+[A-Za-z0-9'][\w'-]*)?)")
#: another SUBJECT of its own earlier in the predicate: a name or a relation word (with an optional possessive) then a verb
#: ("Quillan likes", "his sister works", "Pell's dog barks")
_OTHER_PERSON_SUBJECT_RE = re.compile(
    r"(?:\b[A-Z][a-z]+|\b(?:sister|brother|mother|father|mum|mom|dad|wife|husband|partner|son|daughter|friend|boss|neighbou?r|"
    r"colleague|cousin|aunt|uncle|kids?|children)s?)(?:['’]s)?\s+(?:[a-z]+s|is|has|was|does|goes|isn't|hasn't)\b")


@lru_cache(maxsize=1)
def _present_verbs() -> frozenset:
    try:
        import lexicons

        return frozenset(w.lower() for w in lexicons.words("en", "present_verbs"))
    except Exception:  # noqa: BLE001 - no lexicon: a coordinated verb is left as it was, never guessed
        return frozenset()


def _coordinated_verb(low: str, after: str) -> Optional[str]:
    """The second-person form of a third-person verb that follows "and" / "but" / "or" / a comma - or None when it is not clearly one.
    An irregular verb ("is", "has") is clear; a regular "-s" word is a verb only when its stem is a known verb AND a word follows it
    that is not "and" / "of" ("likes tea and cats", "likes walks and runs" are noun lists, left as they were). Pure."""
    if low in _IRREGULAR_VERB:
        return _IRREGULAR_VERB[low]
    stem = _second_person_verb(low)
    if stem == low or stem.lower() not in _present_verbs():
        return None
    nxt = after.strip().lower()
    if not nxt or nxt in ("and", "or", "but", "of"):
        return None
    return stem


def _conjugate_coordinated(first_verb: str, rest: str) -> str:
    """"User walks the dog and feeds the cat" / "likes tea but hates coffee": the verbs the "User" subject coordinates after the first
    one take the second person too ("you walk the dog and feed the cat"), or the spoken list is ungrammatical halfway through.
    Conservative on purpose - another subject in between (a name, a relation, a pronoun, a "that" clause), an infinitive or a modal,
    or a first verb that takes a clause of its own, leaves the rest exactly as it was. Pure."""
    if first_verb.lower() in _CLAUSE_VERBS or _second_person_verb(first_verb).lower() in _CLAUSE_VERBS:
        return rest
    out, last = [], 0
    for m in _COORD_RE.finditer(rest):
        if m.start() < last:
            continue
        lead = rest[:m.start()]
        if _CLAUSE_OPENER_RE.search(lead) or _MODAL_INFINITIVE_RE.search(lead) or _OTHER_PERSON_SUBJECT_RE.search(lead):
            break
        fixed = _coordinated_verb(m.group("verb").lower(), m.group("after") or "")
        if fixed is None:
            continue
        out.append(rest[last:m.start("verb")] + fixed)
        last = m.end("verb")
    return "".join(out) + rest[last:] if out else rest


def second_person(text: str) -> str:
    """"User's sister is named Zephyra" -> "your sister is named Zephyra"; "User lives in Northcliff" -> "you live in Northcliff"; "The user
    enjoys being back in their office" -> "you enjoy being back in your office". A light rewrite for the spoken list - EVERY "the
    user" / "user" subject, whatever the verb, and the pronouns that follow ("their" -> "your"), never the third person on the
    owner's own answer. Text that does not start like a third-person note is returned as it is. Pure."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    rewritten = bool(_USER_POSS_RE.search(t))
    t = _USER_POSS_RE.sub("your", t)
    m = _third_subject_re().match(t)
    rewritten = rewritten or bool(m)
    if m:
        t = f"you {m.group('adv')}{_second_person_verb(m.group('verb'))}{_conjugate_coordinated(m.group('verb'), m.group('rest'))}"

        def _own(mm: "re.Match") -> str:
            # "their" is the user's only when NO other person is named before it ("enjoys being back in their office"): in
            # "met Quillan and their friends" or "visited his sister and their dog" it is somebody else's, and memory never changes
            # whose thing it is - when unsure, the word is left as it was
            if _OTHER_PERSON_RE.search(t[len("you "):mm.start()]):
                return mm.group(0)
            return "yourself" if mm.group(0).lower() == "themselves" else "your"

        t = re.sub(r"\b(?:their|themselves)\b", _own, t, flags=re.IGNORECASE)
    t = t.rstrip(" .")
    # a sentence the rewrite did not touch may open on a NAME ("Zephyra is flying in"): its capital is kept
    if not rewritten:
        return t
    return t[:1].lower() + t[1:] if t[:1].isupper() and not re.match(r"^[A-Z]{2}", t) and not t.startswith("I ") else t


def trim(text: str, limit: int = ITEM_MAX_CHARS) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    if len(t) <= limit:
        return t
    cut = t[: limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" ,;:.-") + "..."


def _plural(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


# ── reading rows ──────────────────────────────────────────────────────────────

def _svc_default():
    from memory_service import get_memory_service

    return get_memory_service()


def _owns(meta: dict, user_id: str) -> bool:
    return str((meta or {}).get("user_id") or (meta or {}).get("wing") or "").strip().lower() == (user_id or "").strip().lower()


async def _own_row(user_id: str, row_id: str, svc: Any) -> Optional[Any]:
    """The member's OWN row ``row_id`` (any status, expired included), or None when it is not one of theirs or no longer exists.

    OWNERSHIP BEFORE ANY READ (as ``memory_space._walk``): the id comes from a reply record, and a reply can stand on a note another
    member shared, so it is read ONLY through the owner-scoped single-row read ``get_own_row_strict(row_id, user_id=...)``: ONE
    store call with the id AND the owner filter ``memory_service.own_row_where`` (exact ``user_id``, or exactly blank ``user_id`` on
    the asker's exact ``wing``; never ``wing`` alone), so another member's row with that id - its words and
    its metadata - is never loaded, and no other row of the member's is read either. The row is then confirmed by :func:`_owns`,
    the rule every other ownership check here uses. RAISES on a store failure or a store without that read (callers answer
    "couldn't reach my memory", never "it's gone"). The wait below and the read share ONE read budget. Until the one-time owner
    backfill has finished (``memory_service.owner_backfill_done()``) the strict read is STILL tried first: it can only return the
    asker's own exactly-owned row, so a hit is answered (and forgotten) whatever the backfill's state - a forget is never held up
    by it. Only a MISS before the backfill is done waits on it within the same budget, then reads once more; a backfill that
    failed, is backing off or did not finish in time raises (store-down reply), never "not found"."""
    if not row_id or not user_id:
        return None
    import memory_service as _ms

    getter = getattr(svc, "get_own_row_strict", None)
    if getter is None:
        raise RuntimeError("this memory store cannot read a member's own row, so the row could not be checked")

    async def strict() -> Optional[Any]:
        row = await getter(row_id, user_id=user_id)
        if row is None or getattr(row, "id", None) != row_id or not _owns(row.metadata or {}, user_id):
            return None
        return row

    async def read() -> Optional[Any]:
        # The owner-scoped read FIRST, in every backfill state: a hit is the asker's own exactly-owned row. A MISS is final only
        # once the one-time owner backfill is done (ONE in-process bool read); before that a legacy row may not yet be under its
        # owner's exact user_id, so the lookup WAITS on the shared single-flight chain inside this read budget and reads again.
        # Not done (failed, backing off, or the budget ran out) RAISES: the caller answers store-down, never "not found".
        row = await strict()
        if row is not None or _ms.owner_backfill_done():
            return row
        if not await _ms.await_owner_backfill():
            raise RuntimeError("the one-time owner backfill has not finished, so the row could not be checked")
        return await strict()

    return await asyncio.wait_for(read(), READ_BUDGET_S)


def _row_epoch(meta: dict) -> Optional[float]:
    import recall_evidence

    return recall_evidence.row_epoch(meta)


@dataclass
class Item:
    id: str
    text: str
    epoch: Optional[float]
    group: str
    sensitive: str = ""
    inferred: bool = False
    classes: frozenset = frozenset()
    mtype: str = ""             # the row's memory_type (a derived person-projection row is "person")
    origin: str = ""            # the writer that stored it (``origin``, else ``source``): "omi_review" = approved from the day review
    cls: str = ""               # the authority class (``memory_authority.row_class``): user_stated / user_confirmed / ...
    curated_by: str = ""        # a curated row (origin "curator", memories-space P7): the name of who added it
    #: the row's stored metadata, for the owner's own Memories page (``memory_space``: stage + where it came from). Never said back.
    meta: Optional[dict] = field(default=None, repr=False, compare=False)


@dataclass
class Known:
    items: list = field(default_factory=list)       # public items, newest first
    private: dict = field(default_factory=dict)     # class -> [Item]
    people: list = field(default_factory=list)      # [(name, relationship, epoch)] newest first (the people table)
    total: int = 0
    unconfirmed: int = 0    # inferred rows no word of the owner's supports (authority_basis unanchored): counted, never said back


async def load_people(user_id: str) -> list:
    """The owner's people-table rows, newest first: ``[(name, relationship, epoch)]``. Own rows only, never a deleted one.
    Never raises ([] on any failure)."""
    try:
        from db_pool import get_db_ctx  # type: ignore[import]

        async with get_db_ctx() as db:
            cur = await db.execute(
                "SELECT name, relationship, updated_at FROM people WHERE user_id = ? AND COALESCE(deleted, 0) = 0 "
                "ORDER BY updated_at DESC LIMIT 200", (user_id,))
            rows = await cur.fetchall()
        out = []
        for r in rows:
            ep = None
            try:
                ep = datetime.datetime.fromisoformat(str(r[2]).replace("Z", "+00:00")).timestamp()
            except Exception:  # noqa: BLE001
                pass
            out.append((str(r[0] or "").strip(), str(r[1] or "").strip(), ep))
        return [p for p in out if p[0]]
    except Exception as exc:  # noqa: BLE001
        logger.debug("provenance_answers: people read skipped (%s)", type(exc).__name__)
        return []


def _row_words(ref: Any) -> str:
    """Every text a row can be said back through: the row, the owner's excerpt (``owner_quote``) and a retire quote."""
    meta = getattr(ref, "metadata", None) or {}
    return "\n".join(str(t) for t in (getattr(ref, "text", "") or "", meta.get("source_excerpt") or "", meta.get("retire_quote") or "") if t)


async def _drop_forgotten(user_id: str, items: list, text_of: Any) -> list:
    """``items`` without the ones naming an entity the owner forgot (the durable ledger, then the 300 s tombstone). A READ path:
    the cascade erases the rows at forget time, this is the second wall for a row it missed (forgotten means forever). A ledger
    outage RAISES (``memory_forgotten.LedgerUnavailable``) - the caller answers "can't reach my memory", never the rows."""
    import memory_forgotten
    from memory_tombstones import matching_tombstone

    kept, _dropped = await memory_forgotten.keep_unforgotten(user_id, list(items), text_of=text_of, near=False, strict=True)
    return [i for i in kept if not matching_tombstone(user_id, text_of(i) or "")]


#: rows one worker-thread hop of ``any_unforgotten`` checks
_ANY_CHUNK = 20


async def any_unforgotten(user_id: str, items: list, text_of: Any, *, only: Any = None) -> bool:
    """``bool(await _drop_forgotten(user_id, items, text_of))`` for a caller that needs only the yes / no: the matching (hashing every
    word run of every row) runs OFF the event loop, a chunk at a time, and stops at the first survivor. What lives on the loop is read
    there first - the ledger's hashes (an outage RAISES, as there) and the tombstoned names, both immutable snapshots - so a thread sees
    plain data only; ``text_of`` runs in the thread and must be pure. An error in the thread raises here. ``only``: a pure test
    of an item, run in the thread before the matching: an item it refuses never counts."""
    import memory_forgotten
    from memory_tombstones import live_names, name_in

    items = list(items)
    if not items:
        return False
    ledger = bool(user_id) and memory_forgotten.configured()
    wanted = await memory_forgotten.active_hashes(user_id, strict=True) if ledger else frozenset()
    names = live_names(user_id)

    def survives(item: Any) -> bool:
        if only is not None and not only(item):
            return False
        text = text_of(item) or ""
        if wanted and memory_forgotten.spans_in(user_id, text, wanted, near=False)[0]:
            return False
        return not name_in(names, text)

    def any_in(chunk: list) -> bool:
        return any(survives(i) for i in chunk)

    for at in range(0, len(items), _ANY_CHUNK):
        if await asyncio.to_thread(any_in, items[at:at + _ANY_CHUNK]):
            return True
    return False


async def gather(user_id: str, *, svc: Any = None) -> Known:
    """The owner's approved rows, sorted into public items (grouped) and private ones (counted by class), plus the people table.
    Own rows only; pasted, instruction-shaped, unverified, recorded-change and forgotten rows are left out. Raises on a store failure
    (the caller says so)."""
    import memory_authority as auth
    import own_words

    svc = svc or _svc_default()
    rows = await asyncio.wait_for(svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT), READ_BUDGET_S)
    rows = await _drop_forgotten(user_id, rows, _row_words)
    known = Known()
    for ref in rows:
        meta = ref.metadata or {}
        text = (ref.text or "").strip()
        if not text or not _owns(meta, user_id):
            continue
        if str(meta.get("memory_type") or "") == "state_change":
            continue
        if own_words.is_pasted_row(meta) or own_words.instruction_shaped(text) or auth.is_unverified(meta):
            continue
        cls = ""
        try:
            cls = auth.row_class(meta, text)
            inferred = auth.row_rank(meta, text) < auth.USER_RANK
            # A row the writer could not tie to anything the owner said ("unanchored", class below the
            # derived-from-the-owner's-words rank) is a guess about them: it is not said back as something they told Zoe
            # (found in a live review, 2026-10-12: a happening row surfaced in the summary with basis=unanchored).
            unconfirmed = (str(meta.get("authority_basis") or "") in auth.NO_STANDING_BASES
                           and auth.row_rank(meta, text) < auth.DERIVED_RANK)
        except Exception:  # noqa: BLE001
            inferred, unconfirmed = True, False
        if unconfirmed:
            known.unconfirmed += 1
            continue
        classes = sensitive_classes(text, meta)
        primary = next((c for c in _CLASS_ORDER if c in classes), "")
        origin = str(meta.get("origin") or meta.get("source") or "")
        it = Item(ref.id, text, _row_epoch(meta), group_of(text, meta), primary, inferred, classes,
                  str(meta.get("memory_type") or "").lower(), origin, cls,
                  str(meta.get("curated_by_name") or "")[:40] if origin == "curator" else "", meta=meta)
        known.total += 1
        if it.sensitive:
            known.private.setdefault(it.sensitive, []).append(it)
        else:
            known.items.append(it)
    known.items.sort(key=lambda i: i.epoch or 0.0, reverse=True)
    for lst in known.private.values():
        lst.sort(key=lambda i: i.epoch or 0.0, reverse=True)
    known.people = await _drop_forgotten(user_id, await load_people(user_id), lambda p: p[0])
    return known


# ── people: one entry per person (pure) ──────────────────────────────────────

SUMMARY_MAX_CHARS = 2600   # the bar's bound on the chat list (scripts/perf/samantha_bar.py score_s24)
SUMMARY_MAX_LINES = 32
PEOPLE_MAX = 12            # persons named in the chat list (the rest are counted)
PERSON_FACTS_MAX = 3       # facts kept per person
_REL_WORDS = (r"sister|brother|mother|father|mum|mom|dad|wife|husband|partner|girlfriend|boyfriend|son|daughter|grand\w+|aunt|"
              r"uncle|cousin|niece|nephew|friend|colleague|boss|neighbou?r|flatmate|roommate|fianc\w+|\w+-in-law")
# "User's dad is named Teodor" / "User's dad Teodor builds ..." / "User's sister is flying in ..." (no name)
_NL_PERSON_RE = re.compile(
    r"^(?i:user['’]s)\s+(?P<rel>(?i:" + _REL_WORDS + r"))\b(?:\s+(?i:is|was)\s+(?i:named|called))?\s*"
    r"(?P<name>[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?)?\s*(?P<rest>.*)$", re.DOTALL)
_NL_IS_NAME_RE = re.compile(r"^(?i:is|was)\s+(?P<name>[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?)\s*$")
# the people-table / role-triple projection of the same facts: "teodor: dad of user", "teodor: build[s] model ships ..."
_DERIVED_RE = re.compile(r"^(?P<name>[^:\s][^:]{0,40}?):\s+(?P<rest>\S.*)$", re.DOTALL)
_ROLE_OF_USER_RE = re.compile(r"^(?P<rel>[\w -]{2,30}?)\s+of\s+(?:the\s+)?user\.?$", re.IGNORECASE)
_STEM_RE = re.compile(r"(?:ing|es|s)$")


def _norm_fact(text: str) -> frozenset:
    """Content tokens of a person fact, stemmed crudely, so "builds model ships in his shed" == "build[s] model ships in his
    shed". Pure."""
    t = re.sub(r"\[(\w*)\]", r"\1", (text or "").lower())
    toks = [_STEM_RE.sub("", w) for w in re.findall(r"[a-z0-9']+", t)]
    return frozenset(w for w in toks if len(w) > 2 and w not in {"his", "her", "the", "and", "who", "has", "have", "that", "user"})


def _same_fact(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return a == b
    return len(a & b) / min(len(a), len(b)) >= 0.75


@dataclass
class PersonEntry:
    key: str
    name: str = ""
    rel: str = ""
    epoch: Optional[float] = None
    facts: list = field(default_factory=list)       # [(text, tokens)], natural-language first, newest first
    derived: list = field(default_factory=list)     # the same facts as the projection rows wrote them
    inferred: set = field(default_factory=set)      # fact keys (the tokens in ``facts``) only an inferred row supports

    def label(self) -> str:
        return _person_label(self.name, self.rel) if self.name else (self.rel or "someone")


def _bump(e: PersonEntry, epoch: Optional[float]) -> None:
    if epoch and (e.epoch is None or epoch > e.epoch):
        e.epoch = epoch


def _fact_clause(rest: str) -> str:
    """The claim after "User's dad Teodor" as a clause that reads after the name ("is a retired lighthouse keeper")."""
    r = re.sub(r"\s+", " ", (rest or "").strip()).rstrip(" .")
    r = re.sub(r"\[(\w*)\]", r"\1", r)
    return r


def people_entries(items: list, table: Optional[list] = None) -> list:
    """The people group as ONE entry per person: every row about them merged (the owner's natural-language rows first, then the
    derived ``name: ...`` projection rows, which are the same facts and never an item of their own), near-duplicates dropped,
    newest person first. ``items`` are public people-group Items (newest first); ``table`` is the people table. Pure."""
    entries: dict = {}
    order: list = []

    def entry(key: str) -> PersonEntry:
        if key not in entries:
            entries[key] = PersonEntry(key)
            order.append(key)
        return entries[key]

    pending = []
    for it in items:
        txt = re.sub(r"\s+", " ", (it.text or "").strip())
        m = _NL_PERSON_RE.match(txt)
        if not m:
            pending.append((it, txt))
            continue
        name, rel, rest = (m.group("name") or "").strip(), m.group("rel").lower(), m.group("rest").strip()
        if not name:
            nm = _NL_IS_NAME_RE.match(rest)               # "User's dad is Teodor"
            if nm:
                name, rest = nm.group("name"), ""
        e = entry(name.lower() if name else "rel:" + rel)
        e.name, e.rel = e.name or name, e.rel or rel
        _bump(e, it.epoch)
        clause = _fact_clause(rest)
        if clause:
            e.facts.append((clause, _norm_fact(clause)))
    derived_rows = []
    for it, txt in pending:
        d = _DERIVED_RE.match(txt)
        if d and (it.mtype in ("person", "relationship") or d.group("name").strip().lower() in entries):
            derived_rows.append((d.group("name").strip(), d.group("rest").strip(), it.epoch))
        else:                                              # an unrecognised shape: its own entry, never merged away
            e = entry("text:" + txt.lower())
            e.facts.append((trim(second_person(txt), 140), _norm_fact(txt)))
            _bump(e, it.epoch)
    for name, rest, epoch in derived_rows:
        e = entries.get(name.lower())
        if e is None:                                     # "friend: ..." style heads and names with no natural-language row
            e = entry(name.lower())
            e.name = " ".join(w[:1].upper() + w[1:] for w in name.split())
        _bump(e, epoch)
        role = _ROLE_OF_USER_RE.match(rest)
        if role:
            e.rel = e.rel or role.group("rel").strip().lower()
            continue
        e.derived.append((_fact_clause(rest), _norm_fact(rest)))
    for name, rel, epoch in (table or []):                # the people table: a person with no row of their own still counts
        e = entries.get(name.lower()) or entry(name.lower())
        e.name = e.name or name
        if rel and rel.lower() not in ("contact", "other", "unknown"):
            e.rel = e.rel or rel.lower()
        _bump(e, epoch)
    # "User's sister is flying in" (no name) belongs to the one named sister, if there is exactly one
    for key in [k for k in order if k.startswith("rel:")]:
        named = [e for e in entries.values() if e.name and e.rel == entries[key].rel]
        if len(named) == 1:
            tgt, src = named[0], entries.pop(key)
            order.remove(key)
            tgt.facts.extend(src.facts)
            _bump(tgt, src.epoch)
    out = []
    for key in order:
        e = entries[key]
        kept: list = []
        for text, toks in e.facts + e.derived:           # natural-language first: the projection only fills gaps
            if not any(_same_fact(toks, k[1]) for k in kept):
                kept.append((text, toks))
        e.facts = kept
        out.append(e)
    out.sort(key=lambda e: e.epoch or 0.0, reverse=True)
    return out


def _by_group(known: Known) -> dict:
    out: dict = {g: [] for g in GROUPS}
    for it in known.items:
        out[it.group].append(it)
    return out


def _person_label(name: str, rel: str) -> str:
    return f"{name} ({rel.lower()})" if rel and rel.lower() not in ("contact", "other", "unknown") else name


def _spoken_person(p: "PersonEntry") -> str:
    """"Quillan, your sister" / "Quillan" / "your sister" - how a person is said aloud. Never empty for an entry with a name or relation."""
    if p.name and p.rel and p.rel.lower() not in ("contact", "other", "unknown"):
        return f"{p.name}, your {p.rel.lower()}"
    return p.name or (f"your {p.rel.lower()}" if p.rel else "")


SPOKEN_EXAMPLE_CHARS = 46


def _spoken_example(items: list, n: int = 1) -> list:
    """Up to ``n`` stored facts of one group as clauses that read after "like": "you live in Eastvale". Second person throughout. The
    newest facts that are short enough to say come first (a long one is cut at a word, never with a spoken "dot dot dot")."""
    said = [second_person(i.text) for i in items]
    short = [s for s in said if len(s) <= SPOKEN_EXAMPLE_CHARS]
    picks = (short + [s for s in said if s not in short])[:n]
    return [p if len(p) <= SPOKEN_EXAMPLE_CHARS else trim(p, SPOKEN_EXAMPLE_CHARS).removesuffix("...") for p in picks]


def _join_spoken(parts: list) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _capture_lag_line(user_id: Optional[str]) -> str:
    """One short honest line when a capture for ``user_id`` is still in flight (the list may be a moment behind), else "". Never raises."""
    if not user_id:
        return ""
    try:
        import memory_capture_stats as mcs
        import voice_phrases

        if int(mcs.snapshot(user_id).get("in_flight") or 0) > 0:
            return voice_phrases.say("capture_lag", key=user_id)
    except Exception:  # noqa: BLE001 - an honesty garnish never breaks the answer
        pass
    return ""


def render_summary(known: Known, *, voice: bool, more: bool = False, now: Optional[float] = None,
                   user_id: Optional[str] = None) -> str:
    """``_render_summary_core`` plus, when ``user_id`` has a capture still in flight, one line saying so."""
    out = _render_summary_core(known, voice=voice, more=more, now=now)
    lag = _capture_lag_line(user_id)
    if not lag:
        return out
    return f"{out} {lag}" if voice else f"{out}\n{lag}"


def _render_summary_core(known: Known, *, voice: bool, more: bool = False, now: Optional[float] = None) -> str:
    """The grouped summary. Voice: about three sentences - how many people and the newest NAMED one, one recent example per standing
    group (a place, a routine, a preference), second person throughout, and a way to go on. Chat / Telegram: the longer list with
    dates. Private classes are counted, never read. A row nothing the owner said supports (``Known.unconfirmed``) is not listed.
    Pure (``now`` injectable)."""
    groups = _by_group(known)
    persons = people_entries(groups["people"], known.people)
    # A person is an entry with a name or a relation. A people-group row of a shape the parser does not recognise is a FACT (it has
    # neither): it is not counted as a person and never named as "the newest" ("12 people, newest someone", found in a live review, 2026-10-12).
    people_known = [e for e in persons if e.name or e.rel]
    loose = [e for e in persons if not (e.name or e.rel)]
    n_people = len(people_known)
    private_n = sum(len(v) for v in known.private.values())
    if not known.items and not known.people and not private_n:
        # notes withheld as unconfirmed are not "nothing": say what is true (review round 2026-10-12, Codex on #2005)
        return UNCONFIRMED_ONLY_REPLY if known.unconfirmed else NOTHING_KNOWN_REPLY
    cutoff = (time.time() if now is None else now) - RECENT_WINDOW_S
    # People are already one entry each above: a recent row about a person is not listed a second time under "Recently".
    recent = [i for i in known.items if i.epoch and i.epoch >= cutoff and (voice or i.group != "people")]
    if voice:
        sentences = ["Here's the short version."]
        if n_people:
            named = next((p for p in people_known if p.name), None)
            newest = f", most recently {_spoken_person(named)}" if named else ""
            sentences.append(f"I know {_plural(n_people, 'person', 'people')} in your life{newest}.")
        per = 2 if more else 1
        kinds: list = []
        examples: list = []
        for key in ("places", "routines", "preferences"):
            if groups[key]:
                kinds.append(key)
                examples.extend(_spoken_example(groups[key], per))
        # two examples are enough to hear; "everything" gets one per group (the long list is in chat either way)
        examples = examples[: 6 if more else 2]
        if kinds:
            sentences.append(f"I also know about your {_join_spoken(kinds)}, like {_join_spoken(examples)}.")
        if private_n:
            sentences.append(PRIVATE_NOTE_VOICE)
        sentences.append(HANDOFF_VOICE)
        return " ".join(sentences)

    def build(cap: int, pmax: int, fmax: int) -> str:
        lines = ["Here's what I've got on you, newest first."]
        if n_people:
            lines.append(f"**People** ({n_people}):")
            for pe in people_known[:pmax]:
                facts = "; ".join(trim(t, 90) for t, _k in pe.facts[:fmax])
                more_facts = f" (+{len(pe.facts) - fmax} more)" if len(pe.facts) > fmax else ""
                head = pe.label() if (pe.name or pe.rel) else ""
                lines.append("- " + (f"{head}: {facts}" if head and facts else head or facts) + more_facts)
            if n_people > pmax:
                lines.append(f"- ... and {n_people - pmax} more people")
        for key, title in (("places", "Places"), ("routines", "Routines"), ("preferences", "Preferences"), ("other", "Other")):
            items = groups[key]
            # a people-group row of an unrecognised shape is a fact about someone, not a person: it is listed here, with the others
            extra = [(trim(second_person(t), 140), None) for e in loose for t, _k in e.facts] if key == "other" else []
            if not items and not extra:
                continue
            lines.append(f"**{title}** ({len(items) + len(extra)}):")
            shown = [(trim(second_person(it.text), 140), it.epoch) for it in items] + extra
            for text, epoch in shown[:cap]:
                when = f" ({short_day(epoch, now)})" if epoch else ""
                lines.append(f"- {text}{when}")
            if len(shown) > cap:
                lines.append(f"- ... and {len(shown) - cap} more")
        if recent:
            lines.append("**Recently** (last week):")
            for it in recent[:3]:
                lines.append(f"- {trim(second_person(it.text), 140)} ({short_day(it.epoch, now)})")
        inferred = sum(1 for i in known.items if i.inferred)
        if inferred:
            lines.append(f"{inferred} of these I worked out from our chats rather than hearing you say it.")
        if known.unconfirmed:
            lines.append(f"I'm also holding {_plural(known.unconfirmed, 'note')} I picked up but couldn't tie to anything you said, "
                         "so I haven't listed them.")
        if private_n:
            kinds = ", ".join(sorted(known.private))
            lines.append(f"I've also kept {_plural(private_n, 'private thing')} ({kinds}). I only share those if you ask directly, "
                         "for example \"what do you know about my health\".")
        lines.append("Ask \"why did you say that?\" right after any answer to see where it came from, say \"forget\" and what to drop, "
                     "or say \"off the record\" before something you don't want kept.")
        return "\n".join(lines)

    # Bounded however much is stored: shrink the other lists first, never the people named, until it fits (chars and lines).
    out = ""
    for cap, pmax, fmax in ((8 if more else 5, PEOPLE_MAX, PERSON_FACTS_MAX), (4, PEOPLE_MAX, 2), (2, PEOPLE_MAX, 2), (1, PEOPLE_MAX, 1)):
        out = build(cap, pmax, fmax)
        if len(out) <= SUMMARY_MAX_CHARS and out.count("\n") <= SUMMARY_MAX_LINES:
            break
    return out


def render_topic(known: Known, topic: str, *, voice: bool, now: Optional[float] = None) -> str:
    """The private rows of ONE class, pulled by name (owner's rows only). Voice: at most two, short; chat: up to eight."""
    items = [i for lst in known.private.values() for i in lst if topic in (i.classes or {i.sensitive})]
    items.sort(key=lambda i: i.epoch or 0.0, reverse=True)
    label = {"health": "your health", "mood": "how you've been feeling", "money": "your money"}.get(topic, topic)
    if not items:
        return f"I haven't kept anything about {label}."
    cap = 2 if voice else 8
    if voice:
        out = f"About {label}: " + "; ".join(trim(second_person(i.text), 100) for i in items[:cap]) + "."
        return out + (f" That's {len(items)} things; ask me in chat for the rest." if len(items) > cap else "")
    lines = [f"Here's what I've kept about {label}:"]
    for it in items[:cap]:
        when = f" ({short_day(it.epoch, now)})" if it.epoch else ""
        lines.append(f"- {trim(second_person(it.text), 160)}{when}")
    if len(items) > cap:
        lines.append(f"- ... and {len(items) - cap} more")
    return "\n".join(lines)


# ── the owner's own words behind a row ────────────────────────────────────────

def _excerpt_writers() -> frozenset:
    import memory_authority as auth
    import recall_evidence

    return frozenset(recall_evidence.QUOTABLE_WRITERS | auth.USER_TURN_WRITERS | {"conversation_correction"})


def _pick_sentence(excerpt: str, fact: str) -> str:
    import recall_evidence

    excerpt = recall_evidence._one_line(excerpt)
    if len(excerpt) <= QUOTE_MAX_CHARS:
        return excerpt
    facts = recall_evidence._content_words(fact)
    best, best_score = excerpt, -1
    for sentence in recall_evidence._SENTENCE_RE.split(excerpt):
        score = len(recall_evidence._content_words(sentence) & facts)
        if score > best_score:
            best, best_score = sentence, score
    return trim(best, QUOTE_MAX_CHARS)


def owner_quote(meta: dict, fact: str) -> str:
    """The owner's OWN words behind a row, or "". Only when the row's excerpt is by contract the owner's turn (a per-turn writer),
    after the own-words wall (the owner's portion only; never pasted, never instruction-shaped, never an unverified voice). A
    teach row (the row text IS the owner's clause) falls back to its text. Never a model's paraphrase. Pure."""
    import memory_authority as auth
    import own_words
    import recall_evidence

    meta = meta or {}
    if auth.is_unverified(meta) or own_words.is_pasted_row(meta):
        return ""
    writer = recall_evidence.effective_writer(meta)
    excerpt = str(meta.get("source_excerpt") or "").strip()
    if excerpt and writer in _excerpt_writers():
        own = own_words.analyze(excerpt)
        words = (own.text or "").strip() if own.has_own else ""
        if words and not own_words.instruction_shaped(words):
            return _pick_sentence(words, fact)
    if writer in auth.TEACH_WRITERS and fact and not own_words.instruction_shaped(fact):
        return trim(re.sub(r"\s+", " ", fact), QUOTE_MAX_CHARS)
    return ""


async def _verbatim_turn(user_id: str, fact: str, meta: dict) -> tuple:
    """(words, said_at) from the owner's own verbatim turns (``exact_words``) for a row with no usable excerpt, or ("", 0). A hit
    must have been said no later than the row was captured and not more than ~40 h before it (a nightly row covers a day)."""
    try:
        import exact_words

        hits = await exact_words.lookup(user_id, fact, k=1)
        if not hits:
            return "", 0.0
        h = hits[0]
        ep = _row_epoch(meta)
        if ep is not None and not (ep - 40 * 3600 <= h.said_at <= ep + 300):
            return "", 0.0
        return trim(h.text, QUOTE_MAX_CHARS), float(h.said_at)
    except Exception as exc:  # noqa: BLE001
        logger.debug("provenance_answers: verbatim lookup skipped (%s)", type(exc).__name__)
        return "", 0.0


@dataclass
class Evidence:
    row_id: str = ""
    turn_id: str = ""            # set when the words are one of the owner's verbatim turns (no row)
    quote: str = ""
    said_at: Optional[float] = None
    wording: str = ""            # row text, kept in memory one turn for a fragment fix
    refusal: str = ""            # a fixed reply when the row cannot be named (not yours, forgotten, unverified)
    sensitive: str = ""
    pasted: bool = False
    batch: bool = False
    #: the asker's own row this evidence was read from (``fix`` reuses it rather than listing the member's rows again). Never said.
    row: Any = field(default=None, repr=False, compare=False)


async def evidence_for_row(user_id: str, row_id: str, *, svc: Any = None) -> Evidence:
    """Re-read one row and decide what may be said about it. A row that is gone, not approved, not the asker's or unverified
    comes back with ``refusal`` set and no words. Only the asker's own rows are read (:func:`_own_row`)."""
    import memory_authority as auth
    import own_words
    import recall_evidence

    svc = svc or _svc_default()
    ref = await _own_row(user_id, row_id, svc)
    ev = Evidence(row_id=row_id, row=ref)
    if ref is None:
        ev.refusal = NOT_FOUND_REPLY
        return ev
    meta = ref.metadata or {}
    if str(meta.get("status") or "approved").lower() != "approved":
        ev.refusal = FORGOTTEN_REPLY
        return ev
    try:
        import memory_forgotten

        if await memory_forgotten.matches(user_id, _row_words(ref), strict=True):     # the quoted excerpt too, not just the row
            ev.refusal = FORGOTTEN_REPLY
            return ev
    except Exception:  # noqa: BLE001 - fail CLOSED (incl. LedgerUnavailable): a source we cannot vet is not quoted
        ev.refusal = FORGOTTEN_REPLY
        return ev
    if not _owns(meta, user_id):
        ev.refusal = NOT_YOURS_REPLY
        return ev
    if auth.is_unverified(meta):
        ev.refusal = UNVERIFIED_ROW_REPLY
        return ev
    ev.wording = (ref.text or "").strip()
    ev.sensitive = sensitive_class(ev.wording, meta)
    ev.pasted = own_words.is_pasted_row(meta)
    ev.batch = recall_evidence.effective_writer(meta) in recall_evidence.BATCH_WRITERS
    if not ev.pasted:
        ev.quote = owner_quote(meta, ev.wording)
        if not ev.quote:
            ev.quote, said = await _verbatim_turn(user_id, ev.wording, meta)
            if ev.quote and said:
                ev.said_at = said
    if ev.quote and not ev.sensitive:
        # what would be SPOKEN is the quote, not the stored fact: a private clause beside a public fact must still be held back
        ev.sensitive = sensitive_class(ev.quote, meta)
    if ev.said_at is None:
        ep = _row_epoch(meta)
        ev.said_at = None if (ep is None or ev.batch) else ep
    return ev


async def evidence_for_turn(user_id: str, turn_id: str) -> Evidence:
    """One of the owner's own verbatim turns (an ``exact_words`` source): its words and the day it was said. A turn that names an
    entity the owner has since asked Zoe to forget is not quoted (the ledger is consulted on every read)."""
    import exact_words

    got = await asyncio.wait_for(exact_words.get_backend().get(user_id, [turn_id]), READ_BUDGET_S)
    if not got:
        return Evidence(refusal=FORGOTTEN_REPLY)
    _tid, text, said_at = got[0]
    try:
        import memory_forgotten

        if await memory_forgotten.matches(user_id, text, strict=True):
            return Evidence(refusal=FORGOTTEN_REPLY)
    except Exception:  # noqa: BLE001 - fail CLOSED (incl. LedgerUnavailable): a quote we cannot vet is not served
        return Evidence(refusal=FORGOTTEN_REPLY)
    return Evidence(turn_id=turn_id, quote=trim(text, QUOTE_MAX_CHARS), said_at=float(said_at), wording=text,
                    sensitive=sensitive_class(text))


def render_explanation(ev: Evidence, *, more: int, voice: bool, now: Optional[float] = None) -> str:
    """The spoken answer for one named source. Pure."""
    if ev.refusal:
        return ev.refusal
    day = spoken_day(ev.said_at, now) if ev.said_at else ""
    quote = (ev.quote or "").rstrip(" .!?,;")
    if ev.sensitive and voice and quote:
        return (f"That came from something private you told me{(' ' + day) if day else ''}. I won't read it out loud - "
                "ask me in chat and I'll show you. " + FIX_TAIL)
    if ev.pasted:
        return (f"That came from something you pasted in{(' ' + day) if day else ''}, so I won't read it back. " + FIX_TAIL)
    extra = f" I also used {_plural(more, 'other thing')} I'd noted." if more > 0 else ""
    if quote and day:
        return f"I said that because {day} you told me, \"{quote}\".{extra} {FIX_TAIL}"
    if quote:
        return f"I said that because you told me, \"{quote}\".{extra} {FIX_TAIL}"
    if ev.batch:
        return ("I said that from a note I put together from our chats, so I don't have your exact words or the day."
                f"{extra} {FIX_TAIL}")
    if day:
        return (f"I said that from a note I made {day}, but I don't have your exact words for it.{extra} {FIX_TAIL}")
    return f"I said that from something I'd noted about you, but I can't tell you when or in what words.{extra} {FIX_TAIL}"


def direct_explanation(tier: str, domain: str = "") -> str:
    t = (tier or "").lower()
    if t in _DIRECT_TEXT:
        return _DIRECT_TEXT[t]
    d = (domain or "").lower()
    if d in _DIRECT_STORED_DOMAINS:
        return ("That answer came from my stored notes about you and your people, but I didn't keep track of which note. "
                "Ask me what I know about you and I'll show you.")
    if t in ("tier0",) or d in _DIRECT_LOOKUP_DOMAINS:
        label = {"time": "the clock", "weather": "the weather", "lists": "your lists", "calendar": "your calendar",
                 "reminders": "your reminders", "timers": "your timers", "music": "the music player",
                 "smart_home": "the house"}.get(d, "a direct lookup")
        return f"That came straight from {label}, not from anything I'd remembered about you."
    return UNKNOWN_REPLY


async def _persisted_reply(user_id: str, session_id: str, now: Optional[float]):
    """The previous reply of THIS conversation from the persisted ledger (``reply_ledger``), only in the restart case: the in-process
    ledger has nothing for it AND this is the conversation's first turn since the process started. None otherwise. Never raises."""
    try:
        if not (session_id or "").strip() or not mp.first_turn_in_session(user_id, session_id):
            return None
        import reply_ledger

        return await reply_ledger.read_latest(user_id, session_id, now=now)
    except Exception as exc:  # noqa: BLE001
        logger.debug("provenance_answers: persisted ledger unreadable (%s)", type(exc).__name__)
        return None


async def explain(user_id: str, *, channel: Optional[str] = None, svc: Any = None, now: Optional[float] = None,
                  session_id: str = "") -> str:
    """"why did you say that?": the previous reply's source, in the owner's words. NEVER raises.

    ``session_id`` is the conversation being asked in: the in-process record must be of that conversation, and after a restart the
    persisted ledger answers - for that conversation only."""
    voice = (channel or "") in VOICE_CHANNELS
    rec = mp.previous_reply(user_id, now=now, session_id=session_id)
    if rec is None:
        rec = await _persisted_reply(user_id, session_id, now)
    if rec is None:
        return UNKNOWN_REPLY
    if rec.kind == "direct":
        return direct_explanation(rec.tier, rec.domain)
    extra = "".join(EXTRA_SENTENCES[k] for k in rec.extra if k in EXTRA_SENTENCES)
    if rec.served == 0:
        return NO_MEMORY_REPLY + extra
    if not rec.sources:
        return UNMATCHED_REPLY + extra
    try:
        first: Optional[Evidence] = None
        named = 0
        for src in rec.sources[:3]:
            ev = (await evidence_for_turn(user_id, src.id)) if src.kind == "xw" else await evidence_for_row(user_id, src.id, svc=svc)
            if ev.refusal and first is None:
                first = ev            # keep the first refusal; try the next source for something nameable
                continue
            if ev.refusal:
                continue
            named = len(rec.sources) - 1
            if ev.row_id or ev.turn_id:
                mp.mark_explained(user_id, ev.row_id, text=ev.wording, quote=ev.quote, turn_id=ev.turn_id, now=now)
            return render_explanation(ev, more=named, voice=voice, now=now)
        return first.refusal if first is not None else UNKNOWN_REPLY
    except Exception as exc:  # noqa: BLE001
        logger.warning("provenance_answers: explain failed (%s)", type(exc).__name__)
        return STORE_DOWN_REPLY


# ── the fix and the forget ────────────────────────────────────────────────────

async def _speculation_barrier() -> None:
    """A write on a SPECULATIVE voice turn waits for the daemon's verdict (and is dropped on cancel) - the rule every other write on
    the voice path follows (``expert_dispatch.dispatch``, ``ask_to_remember``). A no-op when nothing is bound."""
    try:
        import voice_speculation as _vs
    except Exception:  # noqa: BLE001 - in-tree; a missing module means no speculation exists
        return
    if _vs.bound_gate() is not None:
        await _vs.await_commit("provenance_answers")


_WEEKDAY_RE = re.compile(r"\b(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?s?\b", re.IGNORECASE)
_TIME_RE = re.compile(r"\b\d{1,2}(?::\d{2})?\s?(?:am|pm)\b|\b\d{1,2}:\d{2}\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")
_CAPS_SPAN_RE = re.compile(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-zA-Z'’\-]+(?:\s+[A-Z][a-zA-Z'’\-]+){0,2}")
_SENTENCE_FIX_RE = re.compile(r"^(?:my|our|i|i['’]m|i['’]ve|we|we['’]re|the|his|her|their|your)\b", re.IGNORECASE)


def fix_text(old: str, value: str) -> str:
    """The row text after the correction, or "" when it cannot be decided safely.

    * the value is a whole statement ("my sister is called Marisa") -> that statement, as the owner said it;
    * the value is one weekday / time / number / name and the old text holds EXACTLY one of that kind -> swapped in place.
    Anything else is not guessed. Pure."""
    v = re.sub(r"\s+", " ", value or "").strip(" .!")
    o = (old or "").strip()
    if not v or not o:
        return ""
    if len(v.split()) >= 4 and _SENTENCE_FIX_RE.match(v):
        return v[:1].upper() + v[1:] if v[:1].islower() and not v.startswith("i ") else v
    for rx, needs in ((_TIME_RE, _TIME_RE), (_WEEKDAY_RE, _WEEKDAY_RE)):
        if needs.fullmatch(v):
            found = rx.findall(o)
            if len(found) == 1:
                return rx.sub(v, o, count=1)
            return ""
    if _NUMBER_RE.fullmatch(v):
        found = _NUMBER_RE.findall(o)
        return _NUMBER_RE.sub(v, o, count=1) if len(found) == 1 else ""
    if len(v.split()) <= 3 and re.fullmatch(r"[A-Za-z][A-Za-z'’\- ]*", v):
        spans = [m.group(0) for m in _CAPS_SPAN_RE.finditer(o)]
        spans = [s for s in spans if s.lower() not in ("user", "users")]
        if len(spans) == 1:
            new = " ".join(w[:1].upper() + w[1:] for w in v.split()) if v.islower() else v
            return o.replace(spans[0], new, 1)
    return ""


async def fix(user_id: str, session_id: str, utterance: str, value: str, exp: "mp.Explained", *, svc: Any = None,
              speaker_verified: Optional[bool] = None, now: Optional[float] = None, strict_twins: bool = False) -> str:
    """"that's wrong, it's X": correct the row the previous answer named, through the correction path. NEVER raises.

    ``strict_twins`` (the panel's tapped correction): a twin that cannot be retired is NOT acknowledged - the reply is
    ``STORE_DOWN_REPLY`` (the caller keeps the tap armed) and the same correction said again finishes the remaining twins
    (``memory_space.correct_row``'s superseded-retry rule), so a stale approved twin cannot silently keep the old value."""
    acting = memory_actor.member(user_id)
    import correction_apply

    if speaker_verified is False:
        return UNVERIFIED_SPEAKER_REPLY
    if not exp.row_id:      # the answer quoted a turn of the owner's own: words they said are not a note Zoe made
        return FIX_TURN_REPLY
    if not value:
        mp.mark_explained(user_id, exp.row_id, text=exp.text, quote=exp.quote, awaiting_fix=True, now=now)
        # the answer to "what's the right answer?" is the next turn
        return ASK_FIX_REPLY
    if not correction_apply.enabled():
        return FIX_OFF_REPLY
    try:
        svc = svc or _svc_default()
        if strict_twins:
            await _speculation_barrier()          # the retry mutates too: nothing is written before the turn commits
            done = await _finish_superseded(user_id, session_id, utterance, value, exp.row_id, svc=svc, acting=acting)
            if done:
                mp.clear_explained(user_id)
                return done
        ev = await evidence_for_row(user_id, exp.row_id, svc=svc)
        if ev.refusal:
            return FIX_GONE_REPLY if ev.refusal == FORGOTTEN_REPLY else ev.refusal
        new = fix_text(ev.wording, value)
        if not new:
            mp.mark_explained(user_id, exp.row_id, text=exp.text, quote=exp.quote, awaiting_fix=True, now=now)
            return FIX_NEEDS_SENTENCE
        old_ref = ev.row if ev.row is not None else await _own_row(user_id, exp.row_id, svc)   # one listing per fix turn
        twins = await twins_of(user_id, old_ref, svc=svc, strict=strict_twins) if old_ref is not None else []
        await _speculation_barrier()
        res = await correction_apply.apply_row_correction(user_id, exp.row_id, new, utterance=utterance, session_id=session_id,
                                                          svc=svc, acting=acting)
        if res is None:
            return FIX_GONE_REPLY
        if strict_twins:
            import memory_space

            await memory_space.retire_twins(user_id, twins, svc, acting=acting)    # raises when one stays: caught below -> STORE_DOWN_REPLY
        else:
            for tw in twins:   # the twin rows one utterance left behind still hold the old value
                try:
                    await svc.review(tw.id, decision="reject", actor=user_id, note="superseded by a correction", acting=acting)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("provenance_answers: twin retire skipped (%s)", type(exc).__name__)
        mp.clear_explained(user_id)
        return res.reply
    except Exception as exc:  # noqa: BLE001
        logger.warning("provenance_answers: fix failed (%s)", type(exc).__name__)
        return STORE_DOWN_REPLY


async def _finish_superseded(user_id: str, session_id: str, utterance: str, value: str, row_id: str, *, svc: Any,
                             acting: "memory_actor.Acting") -> str:
    """The same tapped correction said AGAIN after its twin retire failed: the row is already superseded and its successor holds
    the new words - ``memory_space.correct_row`` retires the twins that remain. "" when the row is not in that state."""
    import memory_space

    ref = await _own_row(user_id, row_id, svc)        # the asker's own row only: another member's id is never read
    if ref is None or str((ref.metadata or {}).get("status") or "").lower() != "superseded":
        return ""
    new = fix_text(ref.text or "", value)
    if not new:
        return ""
    if await memory_space.correct_row(user_id, row_id, new, utterance=utterance, session_id=session_id, svc=svc,
                                      acting=acting) != "corrected":
        return ""
    return f"Fixed: {new}."


_TWIN_WINDOW_S = 300.0
_TWIN_OVERLAP = 0.5
#: The twin WORK (candidate rows compared with a ref) allowed ON the event loop: per :func:`twins_of` call, or - with an
#: ``inline_budget`` (:func:`new_inline_budget`; a forget's whole history, ``memory_space.history_of``) - in TOTAL across every
#: call that shares it. Anything past it runs in a worker thread. The bound is on comparisons, not listing length: the worst row
#: (same saved turn, so it reaches the content-word comparison) costs tens of microseconds, so 64 is low milliseconds at most -
#: measured in test_memory_space_sources (the inline-budget timing test).
TWIN_INLINE_WORK = 64


def new_inline_budget() -> list:
    """A shared, mutable on-loop allowance (``[comparisons left]``) for several :func:`twins_of` calls of one operation."""
    return [TWIN_INLINE_WORK]


async def twins_of(user_id: str, ref: Any, *, svc: Any = None, strict: bool = False, candidates: Optional[list] = None,
                   inline_budget: Optional[list] = None) -> list:
    """The other approved rows ONE utterance left behind (the extractor's twin and the digest's): same owner, same evidence
    excerpt or turn id, or captured within five minutes of it with most of the same content words - so "forget it" does not leave
    the fact standing in a sibling. Never raises - unless ``strict`` (a write that must not go ahead blind: forget / correct), which
    lets a failed lookup propagate so the caller can stop BEFORE the write instead of leaving a twin behind an empty list.

    ``candidates`` (a forget of a whole history, ``memory_space.history_of``): the rows to test, given by the caller - there, EVERY
    approved row of the owner, expired ones included, from the store's complete strict listing - instead of the newest
    :data:`SCAN_LIMIT` approved rows: an old or expired twin is still the member's words. The twin rule matches a turn id, an
    excerpt CONTAINED in another and a five-minute clock window, none of which a metadata ``where`` can express, so a complete
    listing is the lookup; past the inline budget (below) that scan runs in a worker thread. Default None: every other caller is
    unchanged.

    ``inline_budget`` (:func:`new_inline_budget`): the scan runs on the loop only while the rows it compares fit what is left of
    it, and spends it; otherwise it runs in a worker thread. Default: with ``candidates``, a fresh :data:`TWIN_INLINE_WORK` for
    this one call; with NEITHER (every caller main had - the spoken "forget it", a correction, the screen's fix, the voice card)
    the scan runs on the loop over the bounded :data:`SCAN_LIMIT` listing exactly as on main (no worker hop)."""
    try:
        svc = svc or _svc_default()
        meta = ref.metadata or {}
        ep = _row_epoch(meta)
        words = mp.content_words(ref.text or "")
        excerpt = str(meta.get("source_excerpt") or "").strip().lower()
        turn = str(meta.get("user_turn_id") or "")
        # ``strict`` (a forget deciding what else to erase): a store failure RAISES instead of reading as "no twins"
        if candidates is None:
            listing = svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT, **({"strict": True} if strict else {}))
            rows = await asyncio.wait_for(listing, READ_BUDGET_S)

        def scan(rows: list, said_ref: Optional[frozenset] = None) -> list:
            # ``said_ref``: the reference excerpt's words, tokenised ONCE by a caller scanning a whole listing; None (every
            # caller main had) tokenises it per matching row, exactly as main does
            out = []
            for r in rows:
                if r.id == ref.id or not _owns(r.metadata or {}, user_id):
                    continue
                m = r.metadata or {}
                r_turn = str(m.get("user_turn_id") or "")
                r_ex = str(m.get("source_excerpt") or "").strip().lower()
                if turn and r_turn and r_turn != turn:
                    continue                                     # two different saved turns: a different fact, however alike the words
                if excerpt and r_ex and excerpt not in r_ex and r_ex not in excerpt:
                    continue
                same_turn = bool(turn and r_turn == turn) or bool(excerpt and r_ex and (excerpt in r_ex or r_ex in excerpt))
                r_ep = _row_epoch(m)
                near = ep is not None and r_ep is not None and abs(r_ep - ep) <= _TWIN_WINDOW_S
                if not (same_turn or near):
                    continue
                rw = mp.content_words(r.text or "")
                # the same turn: most of the content words agree. Only the clock in common (no turn evidence): one row's words must lie
                # WHOLLY inside the other's - "my son Rowan is allergic to peanuts" and "my daughter Wren is allergic to peanuts" share
                # the predicate, not the fact (ask_to_remember.siblings_of's rule)
                need = _TWIN_OVERLAP if same_turn else 1.0
                if not (words and rw and len(words & rw) / min(len(words), len(rw)) >= need):
                    continue
                # a twin restates the SAME fact. Each side's words the other lacks: when both hold a word the speaker actually SAID
                # (it is in the utterance), they name two different things from one breath ("my bike ... my tools in the shed"), not
                # two wordings of one claim; a word only the extractor chose ("arrives" for "flying in") is wording and stays a twin
                said = (mp.content_words(excerpt) if said_ref is None else said_ref) | mp.content_words(r_ex)
                if said and (words - rw) & said and (rw - words) & said:
                    continue
                out.append(r)
            return out

        if candidates is None and inline_budget is None:
            # every caller that main had (the spoken "forget it", a correction, the screen's fix, the voice card): main's scan, ON
            # the loop, exactly as main ran it - over at most the SCAN_LIMIT rows the bounded listing above returned
            return scan(rows)
        # a caller-given listing (a forget's whole history: the owner's COMPLETE approved listing, not bounded by SCAN_LIMIT) or a
        # shared allowance: the scan is pure CPU, on the loop only within the inline budget (a worker hop for a handful of rows
        # costs more than the scan, and a forget of a small store with no shadow state makes NO executor hop -
        # test_os_shadow_forget's spy on the loop); everything else OFF the loop, so no listing or history length holds the loop
        todo = candidates if candidates is not None else rows
        said_ref = frozenset(mp.content_words(excerpt))
        budget = inline_budget if inline_budget is not None else new_inline_budget()
        if len(todo) <= budget[0]:                               # decided from the length alone: nothing is copied on the loop
            budget[0] -= len(todo)
            return scan(todo, said_ref)
        return await asyncio.to_thread(scan, todo, said_ref)       # the listing is the caller's, awaited: read in place
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise
        logger.debug("provenance_answers: twin lookup skipped (%s)", type(exc).__name__)
        return []


async def _rotate_session(user_id: str) -> None:
    """A row forget is running: the brain's own session history still holds the words, so the member's next brain turn starts a
    fresh sidecar session (``forget_session``). In the two shared steps every row forget goes through (``_plan_forget`` before the
    first reject, ``_erase_words``), so "forget it", the Memories page, a guardian's forget and the parked replay all rotate it -
    not only the intents that remembered to. The epoch file is written on forget_session's writer thread, never on the event loop.
    Never raises."""
    try:
        import forget_session

        await forget_session.rotate(user_id)
    except Exception:  # noqa: BLE001
        pass


#: how far back a forget follows a row's earlier versions (``supersedes_id`` links); a chain is a few corrections long
EARLIER_VERSIONS_MAX = 20


async def earlier_versions(user_id: str, ref: Any, *, svc: Any = None) -> list:
    """The row's EARLIER versions: the ``superseded`` rows it replaced, following ``supersedes_id`` back (owned rows only). A forget
    takes them too - they are served as "Before that ..." history, so forgetting only the newest version left the older value
    answerable (the reference memory writer: forget removes the note and its whole superseded chain). RAISES on a store failure:
    a forget must not report done with an older version still readable.

    OWNERSHIP BEFORE ANY READ (as ``memory_space._walk``): a ``supersedes_id`` link is stored data and may name another member's
    row, so the chain is followed ONLY through the owner's own scoped listing (``list_all_rows_strict(user_id=...)``) - no row is
    ever fetched by a bare id here, and a link to an id that is not the owner's ends the walk without loading anything. No link =
    no listing (most forgets pay nothing).

    OFF THE LOOP, INSIDE THE BUDGET: the listing is the member's WHOLE store, so the per-row index and the walk over it run in ONE
    worker thread (:func:`_earlier_chain`, pure CPU over rows already read - like ``memory_space._index_rows`` and the twin scan),
    and the listing plus that thread share ONE :data:`READ_BUDGET_S` deadline (a timeout RAISES: the forget does not start)."""
    svc = svc or _svc_default()
    prev = str((getattr(ref, "metadata", None) or {}).get("supersedes_id") or "")
    if not prev:
        return []
    lister = getattr(svc, "list_all_rows_strict", None)
    if lister is None:
        raise RuntimeError("this memory store cannot list a member's rows, so the earlier versions could not be checked")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + READ_BUDGET_S
    rows = await asyncio.wait_for(lister(user_id=user_id, include_expired=True), READ_BUDGET_S)
    walk = asyncio.to_thread(_earlier_chain, user_id, rows, str(getattr(ref, "id", "") or ""), prev)
    return await asyncio.wait_for(walk, max(0.0, deadline - loop.time()))


def _earlier_chain(user_id: str, rows: list, ref_id: str, prev: str) -> list:
    """:func:`earlier_versions`' CPU half over the rows already read: index the owner's rows by id, then follow ``supersedes_id``
    back through that index only. Pure (row metadata only), so it runs in a worker thread."""
    own = {r.id: r for r in rows if _owns(r.metadata or {}, user_id)}
    out, seen = [], {ref_id}
    while prev and prev not in seen and len(out) < EARLIER_VERSIONS_MAX:
        seen.add(prev)
        old = own.get(prev)
        if old is None:                     # not the owner's id (or no such row): never read, never followed
            break
        if str((old.metadata or {}).get("status") or "").lower() == "superseded":
            out.append(old)
        prev = str((old.metadata or {}).get("supersedes_id") or "")
    return out


async def _erase_words(user_id: str, exp: "mp.Explained", *extra: str) -> int:
    """Erase the owner's words behind an explained answer: the quoted ``exact_words`` turn (by id when known - a displayed quote can
    be shortened), every indexed turn holding those words, and flag the saved transcript turn ``off_record`` so the nightly catch-up
    cannot index it again. RAISES on a store failure (the caller must not confirm a forget that did not hold). Returns what it removed
    or flagged."""
    import exact_words
    import os_shadow

    await _rotate_session(user_id)
    texts = [w for w in dict.fromkeys((exp.quote, exp.text, *extra)) if w]
    # PARK FIRST (os_shadow.plan_erase): the index turn goes by id below, and with it the only lead to the saved transcript turn - so
    # every id this erase will touch is durable before its first step; cleared when all have confirmed, else finished by the replay
    plan = await os_shadow.plan_erase(user_id, words=lambda: exact_words.words_plan(user_id, texts, [exp.turn_id] if exp.turn_id else (), night=True))
    # what Zoe DERIVED from the words is OWED before the first of them goes (``memory_forget_cascade.owe_derived``; a row forget
    # that owed before its reject keeps that hold): an interruption below leaves the marker, and the retry finishes it
    import memory_forget_cascade

    await memory_forget_cascade.owe_derived(user_id, join=True)
    n = 0
    if exp.turn_id:
        n += await exact_words.erase_turn(user_id, exp.turn_id)
    for words in {w for w in (exp.quote, exp.text, *extra) if w}:
        n += await exact_words.erase_text(user_id, words)
        try:
            n += await exact_words.forget_transcript(user_id, words)
        except Exception as exc:  # noqa: BLE001 - raised on; the saved turn's flag is parked by id when the shadow did not confirm
            await exact_words.park_transcript(user_id, words, exc)
            raise
    # what the night mind kept of those words (its observations live in their own tables): same rule - raise, never confirm a forget that held
    import night_mind

    n += await night_mind.erase_words(user_id, exp.turn_id, exp.quote, exp.text, *extra)
    # ... and what Zoe DERIVED from them (summaries, loops, queued lines, promises): a row forget writes no ledger entry to wall those
    if not (await memory_forget_cascade.forget_derived(user_id, texts, night=False)).complete:
        raise RuntimeError("derived copies not cleared")      # its durable marker is left inside; never confirmed here
    await plan.ok()
    return n


async def _erase_history_words(user_id: str, exp: "mp.Explained", *extra: str) -> int:
    """The words step of the Memories-screen forget and the guardian's forget (``memory_space.forget_row`` / ``guardian_forget``),
    for EACH row of the history they take. :func:`_erase_words` (shared, unchanged, with the spoken "forget it") preceded by the
    index turn BY ID through ``exact_words.finish_parked``: the saved transcript turn is found from the index entry's OWN words
    (they can differ from the row's text and quote) and flagged ``off_record`` (taken off the record - the same flag the spoken forget
    sets; the saved history itself stays), THEN the entry goes - so its only lead is never erased first.
    Called only INSIDE a forget that already parked every id it will touch (``_plan_forget`` with every row's words and turn id)
    and that applies the whole parked plan (:func:`_apply_parked_words`) before ``plan.ok()``. RAISES on a store failure."""
    import exact_words

    n = 0
    if exp.turn_id:
        n += await exact_words.finish_parked(user_id, [exp.turn_id], ())
    return n + await _erase_words(user_id, exp, *extra)


async def _apply_parked_words(user_id: str, plan: Any) -> int:
    """Apply EVERY words id a parked plan holds (index turns, saved transcript rows, night observations / threads) by id, so
    ``plan.ok()`` never drops an id that the text search did not reach. No plan (no shadow state) = nothing parked = 0. RAISES on a
    store failure (the plan stays parked)."""
    entry = getattr(plan, "entry", None) or {}
    if not any(entry.get(k) for k in ("turns", "messages", "observations", "threads")):
        return 0
    import exact_words
    import night_mind

    n = await exact_words.finish_parked(user_id, entry.get("turns") or (), entry.get("messages") or ())
    if entry.get("observations") or entry.get("threads"):
        n += int(await night_mind.erase_ids(user_id, entry.get("observations") or (), entry.get("threads") or ()) or 0)
    return n


async def _plan_forget(user_id: str, row_ids: list, exp: "mp.Explained", *extra: str, turn_ids=()):
    """PARK FIRST for a row forget (``forget_it``, the memories-screen forget, a guardian's): the rows about to be hidden AND the
    words that go after them, durable before the first reject (``os_shadow.plan_erase``). The caller calls ``.ok()`` when every
    step has confirmed; anything else leaves the plan for the shadow's replay. ``turn_ids``: the saved turns of the OTHER rows
    taken (a forget of a whole history parks every version's turn, so the replay finds a turn whose row is already erased)."""
    import exact_words
    import os_shadow

    await _rotate_session(user_id)
    texts = [w for w in dict.fromkeys((exp.quote, exp.text, *extra)) if w]
    # no ``turn_ids`` (the spoken "forget it"): main's turn list, exactly
    turns = [t for t in dict.fromkeys((exp.turn_id, *turn_ids)) if t] if turn_ids else ([exp.turn_id] if exp.turn_id else ())
    plan = await os_shadow.plan_erase(user_id, rows=row_ids, words=lambda: exact_words.words_plan(
        user_id, texts, turns, night=True))
    # what Zoe DERIVED from these rows is OWED before the first reject (durable, no words; ``memory_forget_cascade.owe_derived``):
    # once the rows are erased nothing else identifies the copies, so a crash before ``_erase_words`` cleared them leaves the marker
    import memory_forget_cascade

    await memory_forget_cascade.owe_derived(user_id)
    return plan


def _rearm(user_id: str, exp: "mp.Explained") -> None:
    """A forget that could not finish keeps its target for the very next turn ("forget it" again retries)."""
    mp.mark_explained(user_id, exp.row_id, text=exp.text, quote=exp.quote, turn_id=exp.turn_id)


def _finished(words: Optional[str]) -> None:
    """Tell the forget route's exit what is forgotten (``turn_forget.finished``)."""
    import turn_forget

    turn_forget.finished(words or "")


async def forget_it(user_id: str, exp: "mp.Explained", *, svc: Any = None, speaker_verified: Optional[bool] = None) -> str:
    """"forget it" right after an answer named a row: reject THAT row and its twins, erase the text for real (when physical erase is
    on), and delete the owner's quoted turn from the exact-words index. NEVER raises."""
    acting = memory_actor.member(user_id)
    if speaker_verified is False:
        return UNVERIFIED_SPEAKER_REPLY
    if not exp.row_id:
        return await _forget_turn(user_id, exp, svc=svc, acting=acting)
    try:
        svc = svc or _svc_default()
        ref = await _own_row(user_id, exp.row_id, svc)
        if ref is None:              # not found among the asker's rows: nothing was erased, so never "it's gone"
            mp.clear_explained(user_id)
            return FORGET_NOT_FOUND_REPLY
        import memory_space

        if await memory_space.curated_locked(user_id, ref.metadata):
            return memory_space.LOCKED_REPLY
        if str((ref.metadata or {}).get("status") or "approved").lower() != "approved":
            # the row was rejected already - possibly by an earlier "forget it" whose word erase failed: finish that job (idempotent)
            try:
                # ... or one whose row erase the Zoe OS shadow did not confirm (turn_forget.keep_unerased): those rows (this one and
                # its twins) are erased first; a failure of either step keeps the target
                import memory_forget_cascade
                import turn_forget

                await memory_forget_cascade.owe_derived(user_id)       # before the carried rows go (see ``_plan_forget``)
                left = 0
                carried = turn_forget.unerased(user_id)
                if carried and hasattr(svc, "erase_rows"):
                    from memory_service import physical_erase_enabled

                    if physical_erase_enabled():
                        import os_shadow

                        erased = await svc.erase_rows(user_id, carried, actor=user_id, reason="forgotten by request (explained)", acting=acting)
                        # no plan yet on this repeat path: with the shadow in play a physical erase that did not confirm keeps the
                        # carried rows; with it off this is main's path exactly (cleared, and the forget goes on)
                        if ((erased or {}).get("physical") or {}).get("ok") is False and os_shadow.in_play():
                            raise RuntimeError("physical erase did not confirm")
                        await turn_forget.clear_unerased(user_id)
                        left = len(carried)
                left += await _erase_words(user_id, exp, ref.text or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning("provenance_answers: word erase retry failed (%s)", type(exc).__name__)
                _rearm(user_id, exp)
                return STORE_DOWN_REPLY
            mp.clear_explained(user_id)
            if left:
                _finished(ref.text)
            return f"Done - I forgot: \"{trim((ref.text or '').strip(), 80)}\"." if left else FORGET_GONE_REPLY
        twins = await twins_of(user_id, ref, svc=svc, strict=True)     # a failed lookup stops the forget BEFORE it starts
        twins += await earlier_versions(user_id, ref, svc=svc)          # ... and the versions it replaced go with it
        if await memory_space.any_locked(user_id, twins):          # before anything is written
            return memory_space.LOCKED_REPLY
        await _speculation_barrier()
        plan = await _plan_forget(user_id, [ref.id, *(tw.id for tw in twins)], exp, ref.text or "")   # PARK FIRST, before the reject
        done = await svc.review(ref.id, decision="reject", actor=user_id, note="forget_explained", acting=acting)
        if done is None:
            await plan.drop()
            import memory_forget_cascade

            await memory_forget_cascade.drop_owed(user_id)      # nothing was removed: nothing derived is owed
            return STORE_DOWN_REPLY
        gone = [ref.id]
        for tw in twins:
            if await svc.review(tw.id, decision="reject", actor=user_id, note="forget_explained", acting=acting) is not None:
                gone.append(tw.id)
            else:
                plan.failed()
        if hasattr(svc, "erase_rows"):
            try:
                from memory_service import physical_erase_enabled

                if physical_erase_enabled():
                    erased = await svc.erase_rows(user_id, gone, actor=user_id, reason="forgotten by request (explained)", acting=acting)
                    plan.note_erase(result=erased)
            except Exception as exc:  # noqa: BLE001 - the reject already hid the rows
                plan.failed()
                logger.warning("provenance_answers: physical erase failed (%s) - rows stay rejected", type(exc).__name__)
                import turn_forget

                if await turn_forget.keep_unerased(user_id, gone, exc):
                    # ... but NOT when the Zoe OS shadow could not confirm (os_shadow.py): nothing more is erased, the reply is not
                    # "forgot", and "forget it" again (the row is rejected by then) erases these rows and the words
                    _rearm(user_id, exp)
                    return STORE_DOWN_REPLY
        try:
            await _erase_words(user_id, exp, ref.text or "")
        except Exception as exc:  # noqa: BLE001 - the words stay recallable: do NOT say "forgot"; the state is kept for a retry
            plan.failed()
            logger.warning("provenance_answers: exact-words erase failed (%s)", type(exc).__name__)
            _rearm(user_id, exp)
            return STORE_DOWN_REPLY
        if plan.has_failed:
            _rearm(user_id, exp)
            return STORE_DOWN_REPLY
        await plan.ok()
        mp.clear_explained(user_id)
        logger.info("PROVENANCE_FORGET user=%s rows=%d", user_id, len(gone))
        _finished(ref.text)
        return f"Done - I forgot: \"{trim((ref.text or '').strip(), 80)}\"."
    except Exception as exc:  # noqa: BLE001
        logger.warning("provenance_answers: forget failed (%s)", type(exc).__name__)
        return STORE_DOWN_REPLY


async def _forget_turn(user_id: str, exp: "mp.Explained", *, svc: Any = None, acting: "memory_actor.Acting") -> str:
    """"forget it" after an answer that quoted one of the owner's verbatim turns: delete that turn from the exact-words index and
    retract the rows the same utterance produced (their evidence is that turn). NEVER raises. ``acting``: ``forget_it``'s own,
    built before it awaited (this helper never builds one)."""
    try:
        svc = svc or _svc_default()
        await _speculation_barrier()
        try:
            erased = await _erase_words(user_id, exp)
        except Exception as exc:  # noqa: BLE001 - the words stay recallable: say so, and keep the target for a retry
            logger.warning("provenance_answers: exact-words erase failed (%s)", type(exc).__name__)
            _rearm(user_id, exp)
            return STORE_DOWN_REPLY
        gone = 0
        key = re.sub(r"\s+", " ", exp.text or exp.quote).strip().lower()
        if key:
            for r in await asyncio.wait_for(svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT, strict=True),
                                            READ_BUDGET_S):
                ex = re.sub(r"\s+", " ", str((r.metadata or {}).get("source_excerpt") or "")).strip().lower()
                if _owns(r.metadata or {}, user_id) and ex and (ex == key or key in ex):
                    if await svc.review(r.id, decision="reject", actor=user_id, note="forget_explained", acting=acting) is not None:
                        gone += 1
        mp.clear_explained(user_id)
        logger.info("PROVENANCE_FORGET user=%s turn=1 rows=%d erased=%d", user_id, gone, erased)
        if not erased and not gone:
            return FORGET_GONE_REPLY
        _finished(exp.text or exp.quote)
        return "Done - I forgot what you said there."
    except Exception as exc:  # noqa: BLE001
        logger.warning("provenance_answers: forget turn failed (%s)", type(exc).__name__)
        return STORE_DOWN_REPLY


# ── who is another member ─────────────────────────────────────────────────────

_account_cache: dict = {"ts": 0.0, "names": frozenset()}
_ACCOUNT_TTL_S = 120.0


async def account_names() -> frozenset:
    """Lower-case first names / usernames / display names of the registered accounts (any member). Cached; [] on failure."""
    now = time.monotonic()
    if now - _account_cache["ts"] < _ACCOUNT_TTL_S:
        return _account_cache["names"]
    names: set = set()
    try:
        from db_pool import get_db_ctx  # type: ignore[import]

        async with get_db_ctx() as db:
            cur = await db.execute("SELECT a.username, u.name FROM auth_users a LEFT JOIN users u ON u.id = a.user_id")
            for r in await cur.fetchall():
                for raw in (r[0], r[1]):
                    s = str(raw or "").strip().lower()
                    if s:
                        names.add(s)
                        names.add(s.split()[0])
    except Exception as exc:  # noqa: BLE001
        logger.debug("provenance_answers: account names skipped (%s)", type(exc).__name__)
    _account_cache["ts"], _account_cache["names"] = now, frozenset(names)
    return _account_cache["names"]


async def _own_names(user_id: str) -> frozenset:
    """The asker's own first names (account name, preferred name), lower-case. Never raises."""
    try:
        import identity_facts

        ident = await identity_facts.resolve_identity(user_id, budget_s=1.0)
        if ident is None:
            return frozenset()
        out = set()
        for raw in (getattr(ident, "name", ""), getattr(ident, "account_name", "")):
            if str(raw or "").strip():
                out.add(str(raw).strip().lower().split()[0])
        return frozenset(out)
    except Exception:  # noqa: BLE001
        return frozenset()


# ── "what do you know about <contact>" (person_profile, ZOE_PERSON_PROFILE_ANSWERS, default OFF) ──────────────────────────

_TELL_ABOUT_RE = re.compile(
    rf"^\s*{_LEAD}(?:(?:can|could|will|would)\s+you\s+)?tell\s+me\s+(?:a\s+(?:bit|little)\s+|more\s+)?about\s+"
    rf"(?P<name>[A-Za-z][A-Za-z'’\-]{{1,30}}(?:\s+[A-Za-z][A-Za-z'’\-]{{1,30}})?){_TAIL}", re.IGNORECASE)


async def person_answer(name: str, user_id: str, *, channel: Optional[str] = None, speaker_verified: Optional[bool] = None,
                        svc: Any = None, refuse_unverified: bool = True) -> Optional[str]:
    """The profile answer for one of the asker's OWN contacts, or None (flag off, nobody by that name: the brain answers as
    before). Exact / whole-token names only, never a prefix guess; two people by that name -> one question. A speaker the voice
    gate rejected is answered BEFORE the roster is read (refused for the explicit "what do you know about X", left to the brain
    for "tell me about X"), so the reply never says whether a name is a contact. NEVER raises."""
    try:
        import person_profile as pp

        if not pp.enabled():
            return None
        if speaker_verified is False:
            return UNVERIFIED_SPEAKER_REPLY if refuse_unverified else None
        from db_pool import get_db_ctx  # type: ignore[import]
        import people_graph as pg

        async with get_db_ctx() as db:
            res = await pg.resolve_person(db, user_id, name, allow_prefix=False)
            if res.status == "none":
                return None
            if res.ambiguous:
                return pp.ambiguous_reply([m.name for m in res.matches])
            try:
                prof = await pp.compose(db, user_id, res.person_id, svc=svc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("provenance_answers: profile read failed (%s)", type(exc).__name__)
                return STORE_DOWN_REPLY
        return None if prof is None else pp.render(prof, voice=(channel or "") in VOICE_CHANNELS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("provenance_answers: person answer failed (non-fatal): %s", type(exc).__name__)
        return None


# ── the entry point ───────────────────────────────────────────────────────────

async def handle(text: str, user_id: str, session_id: str = "", *, channel: Optional[str] = None,
                 speaker_verified: Optional[bool] = None, svc: Any = None, now: Optional[float] = None,
                 allow_writes: bool = True) -> Optional[str]:
    """The reply for a provenance / memory-control shape in ``text``, or None (flag off, not one of these shapes, or a turn that
    belongs to the brain - including an off-the-record turn WITH a payload, which is marked here and answered by the brain). NEVER
    raises (``CancelledError`` still propagates, so a cancelled speculative turn writes nothing)."""
    try:
        if not enabled():
            return None
        t = (text or "").strip()
        if not t:
            return None
        uid = (user_id or "").strip()
        guest = _is_guest(uid)
        voice = (channel or "") in VOICE_CHANNELS

        # (4) off the record: any registered member. A bare cue is answered here; a cue with a payload marks the turn and goes on to
        # the brain, which answers the content.
        if not guest:
            cue = mp.parse_off_record(t)
            if cue is not None:
                mp.claim_turn(uid, t, now=now)
                if not cue.payload:
                    return OFF_RECORD_ACKS.get(cue.cue, OFF_RECORD_ACKS["off_the_record"])
                return None

        # (3) / forget-it: only on the turn right after an answer named a row
        if not guest:
            exp = mp.explained(uid, now=now, session_id=session_id) if allow_writes else None   # forget it / fix it write: a dry replay never reaches them
            if exp is not None:
                if exp.awaiting_fix:
                    # "what's the right answer?" - this whole turn is the answer
                    if (len(t.split()) <= 14 and "?" not in t and not mp.parse_off_record(t)
                            and not _FORGET_IT_RE.match(t)):
                        v = _clean_value(re.sub(rf"^(?:{_IT_IS}\s+)", "", t, flags=re.IGNORECASE))
                        if v:
                            return await fix(uid, session_id, t, v, exp, svc=svc, speaker_verified=speaker_verified, now=now)
                st = parse_stateful(t)
                if st is not None:
                    import correction_apply

                    if st.kind == "forget_it":
                        return await forget_it(uid, exp, svc=svc, speaker_verified=speaker_verified)
                    if st.kind == "fix" and not correction_apply.is_correction_turn(t):
                        return await fix(uid, session_id, t, st.value, exp, svc=svc, speaker_verified=speaker_verified, now=now)

        ask = parse_stateless(t)
        if ask is None:
            m = _TELL_ABOUT_RE.match(t)
            # "tell me about <name>": answered only for one of the asker's own contacts (else the brain, as before)
            if m and not guest:
                return await person_answer(m.group("name").strip(), uid, channel=channel, speaker_verified=speaker_verified,
                                           svc=svc, refuse_unverified=False)
            return None
        if guest:
            return GUEST_ABOUT_OTHER_REPLY if ask.kind == "know_other" else GUEST_REPLY
        if ask.kind == "know_other":
            first = ask.name.split()[0].lower()
            # the asker's own first name is "me"; another household member's file is theirs; a friend in the owner's own people
            # list is the brain's (the named-person floor)
            own = await _own_names(uid)
            if first in own:
                ask = Ask("know_me")
            elif first in await account_names() and first != "zoe":
                return OTHER_MEMBER_REPLY
            else:
                return await person_answer(ask.name, uid, channel=channel, speaker_verified=speaker_verified, svc=svc)
        if speaker_verified is False:
            return UNVERIFIED_SPEAKER_REPLY
        if ask.kind == "explain":
            return await explain(uid, channel=channel, svc=svc, now=now, session_id=session_id)
        try:
            known = await gather(uid, svc=svc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("provenance_answers: gather failed (%s)", type(exc).__name__)
            return STORE_DOWN_REPLY
        if ask.kind == "know_topic":
            return render_topic(known, ask.topic, voice=voice, now=now)
        return render_summary(known, voice=voice, more=ask.more, now=now, user_id=uid)
    except Exception as exc:  # noqa: BLE001 - a turn is never broken by this tier
        logger.warning("provenance_answers failed (non-fatal): %s", type(exc).__name__)
        return None
