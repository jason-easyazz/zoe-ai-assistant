"""Tier-1.5 router → domain-expert dispatch.

Fires at the voice "fall-through to brain" point: when every deterministic
regex fast-path (skybridge + intent_router) MISSED but the semantic router
(semantic_router.py) was confident about a DOMAIN. Instead of dropping to the
slow general brain, fulfill the domain by REUSING the existing handlers —
nlu_extractor slot-filling + intent_router.execute_intent for the structured
domains, and a focused recall expert for people/memory.

The LLM is NEVER the router: routing is the ~20ms embedding call. We only run
the existing tightly-scoped slot extractor or a focused expert AFTER the domain
is fixed.

Safety / rollout (env):
  ZOE_EXPERT_MODE        = shadow (default) | active
  ZOE_EXPERT_ACTIVE_DOMAINS = comma list of domains allowed to ACT in active
                           mode (default: read-only safe set). A domain not in
                           the list (or shadow mode) only LOGS what it would do
                           and returns None → caller falls through to the brain.
  ZOE_EXPERT_THRESHOLD__<domain> / ZOE_EXPERT_THRESHOLD = per-domain conf gate.

SHADOW is side-effect-free: it decides the intent and logs it, but never calls
execute_intent (which would create calendar events / list items) or run the
expert brain. Only `active` + an allow-listed domain actually fulfills.
"""
from __future__ import annotations

import memory_actor
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import os
import re
import voice_phrases
import time
import write_receipts
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

# A create/write SIGNAL — fuzzy misses default to the safe SHOW/read intent
# unless one of these imperative cues is present (so "have I got anything on
# tomorrow" reads the calendar; "chuck bananas on the list" adds to it).
_CREATE_RE = re.compile(
    r"\b(add|put|create|schedule|book|set\s+up|set\s+a|make\s+a|new|chuck|stick|throw|"
    r"bung|jot|note\s+down|remind\s+me|nudge\s+me|ping\s+me|tell\s+me\s+to|get\s+me\s+to|"
    r"i\s+need\s+to|don'?t\s+let\s+me\s+forget)\b",
    re.IGNORECASE,
)
# A SHOW/read signal. Only act on a write-domain miss when we see a clear create
# OR show cue; genuinely ambiguous phrasings fall through to the brain instead
# of guessing (a wrong read/create is worse than the brain handling it).
_SHOW_RE = re.compile(
    r"\b(what'?s?\s+on|what\s+is\s+on|do\s+i\s+have|have\s+i\s+got|is\s+there|show\s+me|"
    r"what'?s\s+in|list\s+my|anything\s+on|am\s+i\s+free|what\s+do\s+i\s+(have|need)|"
    r"what\s+reminders|whats?\s+my)\b|\bis\s+\w+\s+on\s+(my|the)\b",
    re.IGNORECASE,
)

# NOTE / JOT cue: phrasings that belong to the notes capability (note_create),
# NOT memory-store. Deliberately narrow — only explicit "note"/"jot" verbs, so
# genuine memory teaches ("remember that …", "don't forget …", "keep in mind …")
# are untouched. When present, store_fact defers to the brain → note_create.
_NOTE_CUE_RE = re.compile(
    r"\b(make\s+a\s+note|take\s+a\s+note|note\s+(?:that|this|down)|jot(?:\s+(?:this|that|it))?\s+down|jot\s+down)\b",
    re.IGNORECASE,
)

# Question/fragment cue: when a write-domain utterance has no create verb, this
# prevents defaulting to a bogus CREATE (misheard "what's on my calendar today" →
# don't add an event). These fall to the brain instead.
_QUESTIONISH_RE = re.compile(
    r"\bwhat\b|\bwhen\b|\bwhere\b|\bwho\b|\bwhich\b|\bis\s+there\b|\bare\s+there\b|"
    r"\bdo\s+i\b|\bdid\s+i\b|\bhave\s+i\b|\babout\s+(this|my|the)\b|\?\s*$",
    re.IGNORECASE,
)

# Read intents = idempotent, safe to run even while validating. Write intents
# mutate, so they stay shadow until explicitly allow-listed.
_READ_DOMAINS = {"weather", "time", "people"}
_WRITE_DOMAINS = {"calendar", "lists", "reminders", "timers"}
_EXPERT_DOMAINS = {"memory", "people"}  # focused recall (people also tries read first)

_DEFAULT_THRESHOLDS: dict[str, float] = {
    # Raised reads to 0.68 so noisy STT fragments (e.g. "Name is genus" → time
    # 0.63) can't act, while real queries (got-the-time 0.71, weather 0.72+) pass.
    "weather": 0.68, "time": 0.68, "people": 0.72,
    "calendar": 0.68, "lists": 0.68, "reminders": 0.70, "timers": 0.68, "memory": 0.72,
}
# Domains allowed to ACT in active mode. Read intents within these are always
# safe; WRITE intents (create/add) additionally require ZOE_EXPERT_ALLOW_WRITES.
# NOTE: timers excluded — no backing store yet, so it would falsely confirm.
_DEFAULT_ACTIVE = "weather,time,lists,calendar,reminders,people,memory"


def _allow_writes() -> bool:
    return os.environ.get("ZOE_EXPERT_ALLOW_WRITES", "0").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class DispatchResult:
    domain: str
    reply: str
    intent: str = ""
    ui: Optional[dict] = None
    source: str = "expert_dispatch"
    meta: dict = field(default_factory=dict)
    # Provenance of the answer: "tier0" (regex shortcut) or "tier1.5" (expert
    # dispatch). Set by fast_tiers; lets a channel recognise a fast-tier reply
    # (e.g. LiveKit's add_to_chat_ctx=False rule). Metadata only — never rendered.
    tier: str = ""
    #: the forget route owned this turn (``forget_route`` / ``fast_tiers._forget_turn``, the only two that set it): its forget is over. The
    #: lane hands this to its post-turn hook, which then runs no second forget and captures nothing. Never worked out again from the words.
    forget_claimed: bool = False


def is_enabled() -> bool:
    return os.environ.get("ZOE_EXPERT_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


def mode() -> str:
    return (os.environ.get("ZOE_EXPERT_MODE", "shadow") or "shadow").strip().lower()


def _active_domains() -> set[str]:
    raw = os.environ.get("ZOE_EXPERT_ACTIVE_DOMAINS", _DEFAULT_ACTIVE)
    return {d.strip().lower() for d in raw.split(",") if d.strip()}


def threshold_for(domain: str) -> float:
    for key in (f"ZOE_EXPERT_THRESHOLD__{domain}", "ZOE_EXPERT_THRESHOLD"):
        v = os.environ.get(key)
        if v:
            try:
                return float(v)
            except ValueError:
                pass
    return _DEFAULT_THRESHOLDS.get(domain, 0.66)


def _exec_user(user_id: str) -> str:
    return user_id if user_id and user_id != "family-admin" else "guest"


_ADVICE_RE = re.compile(r"\bshould\s+(?:i|we)\b|\b(?:anything|something|what|whatever)\b[^.?!]*\b(?:i|we)\s+should\b|\b(?:do\s+)?you\s+(?:think|reckon|suggest|recommend)\b", re.IGNORECASE)


def _is_value_correction(text: str) -> bool:
    """Is ``text`` a spoken correction of a stored value (``value_correction.statement``)? Never raises."""
    try:
        import value_correction

        return value_correction.statement(text) is not None
    except Exception:  # noqa: BLE001
        return False


_WEAK_SHOW_RE = re.compile(r"\b(?:do\s+i\s+have|have\s+i\s+got|is\s+there|whats?\s+my)\b", re.IGNORECASE)
_LISTISH_RE = re.compile(r"\b(?:lists?|shop\w*|grocer\w*|to-?\s?dos?|buy|need|get|pick\s+up|tasks?|bucket)\b", re.IGNORECASE)
_CLOCK_ONLY_WORDS = frozenset(
    "a and at can clock could current currently date day do exactly give got have hey hour is it know me moment month now "
    "of ok on please right show so tell the time today todays um we week what whats year you zoe".split())
_CLOCK_SUBJECT_WORDS = frozenset("clock date day hour month time today todays year".split())


def _is_bare_clock_ask(text: str) -> bool:
    """True when every word is a clock word or filler and at least one names the clock. Pure."""
    words = re.findall(r"[a-z]+", (text or "").lower().replace("'", "").replace("\u2019", ""))
    return bool(words) and len(words) <= 10 and set(words) <= _CLOCK_ONLY_WORDS and bool(set(words) & _CLOCK_SUBJECT_WORDS)


def _ui_for(domain: str) -> Optional[dict]:
    return {"calendar": {"kind": "calendar"}, "lists": {"kind": "list"},
            "reminders": {"kind": "reminder"}, "weather": {"kind": "weather"}}.get(domain)


async def dispatch(domain: str, text: str, ctx: dict[str, Any], *, write_ok: bool = True) -> Optional[DispatchResult]:
    """Fulfill `text` as `domain` via existing handlers, or None → brain.

    `write_ok=False` lets a caller take the read/recall fast path but defer any
    WRITE intent (create/add) to the brain — used by the chat channel, where a
    write needs LLM slot-extraction anyway (never sub-50ms) and we'd rather not
    run that extraction speculatively only to fall through. Reads/expert-recall
    are unaffected."""
    write_receipts.note_deferred_write(None)     # a new turn: no write deferred yet
    if not is_enabled():
        return None
    domain = (domain or "").strip().lower()
    text = (text or "").strip()
    if not text or domain in ("", "chat"):
        return None

    score = float(ctx.get("score") or 0.0)
    if score < threshold_for(domain):
        return None
    if _names_another_domain(domain, text):
        # The words NAME a different domain ("do I have anything on my calendar today?" routed to lists, live 2026-11-03: the
        # lists expert read the shopping list aloud). Never answer one domain's question with another domain's data.
        logger.info("EXPERT_NAMED_MISMATCH domain=%s score=%.2f → brain", domain, score)
        return None
    if domain == "weather" and _is_unit_conversion(text):
        logger.info("EXPERT_CONVERSION_NOT_WEATHER score=%.2f → brain", score)
        return None
    if domain == "weather" and is_food_temperature(text):
        # A cooking temperature ("safe internal temp", a bare "and what temp") is the brain's, never today's forecast.
        logger.info("EXPERT_FOOD_TEMP_NOT_WEATHER score=%.2f → brain", score)
        return None
    user_id = str(ctx.get("user_id") or "guest")
    session_id = str(ctx.get("session_id") or "")
    t0 = time.monotonic()

    # 1) Decide intent name + kind (cheap, no side effects, no slot extraction).
    try:
        plan = _plan(domain, text)
    except Exception as exc:
        logger.warning("expert_dispatch plan domain=%s failed: %s", domain, exc)
        return None
    if plan is None:
        logger.info("EXPERT_MISS domain=%s score=%.2f (no plan) → brain", domain, score)
        return None
    intent_name, regex_slots, kind = plan

    # Caller opted out of writes on this channel (e.g. chat): defer create/add to
    # the brain BEFORE paying for slot extraction. Reads/expert-recall continue.
    if kind in ("write", "direct") and not write_ok:
        logger.info("EXPERT_DEFER_WRITE domain=%s intent=%s (write_ok=False) → brain", domain, intent_name)
        # The brain turn that answers this must not claim the write unless it made it (write_claim_guard, implied_kind).
        write_receipts.note_deferred_write((_ui_for(domain) or {}).get("kind"))
        return None

    # 2) Decide whether we may ACT: active mode, domain allow-listed, and for
    #    WRITE/EXPERT kinds an extra opt-in (reads are always safe).
    can_act = (mode() == "active") and (domain in _active_domains())
    if kind in ("write", "direct", "expert"):
        can_act = can_act and _allow_writes()
    if not can_act:
        logger.info("EXPERT_SHADOW domain=%s score=%.2f would=%s (%s) %.0fms → brain",
                       domain, score, intent_name, kind, (time.monotonic() - t0) * 1000.0)
        return None

    # B1.1 phase 2: on a speculative voice turn a write / memory-store waits for
    # the verdict (dropped on cancel) — BEFORE the slot-extraction LLM call, so a
    # cancelled prefix costs nothing. No-op when no speculative turn is bound.
    if kind != "read":
        import voice_speculation as _vs
        if _vs.bound_gate() is not None:
            await _vs.await_commit(f"expert:{domain}:{intent_name}")

    # 3) ACTIVE: fulfill via the existing path.
    try:
        if kind == "expert":
            _verdict_kw = ({} if ctx.get("speaker_verified") is None
                           else {"speaker_verified": ctx["speaker_verified"]})
            reply = await store_fact(domain, text, user_id, session_id,
                                     user_turn_id=str(ctx.get("user_turn_id") or "") or None,
                                     **_verdict_kw)
        else:
            from intent_router import Intent, execute_intent
            slots = dict(regex_slots or {})
            exec_user = _exec_user(user_id)
            if kind == "write":
                from nlu_extractor import extract_slots_for_intent
                ex = await extract_slots_for_intent(intent_name, text)
                if not ex:
                    return None
                if intent_name == "list_add":
                    # the router's "which list?" decision (write_intent_gate) is never in the extractor's slots: re-apply the same rule
                    # here or the expert lane would write "bolts" to the shopping list unasked
                    import intent_router as _ir
                    import write_intent_gate as _wig

                    if (str(ex.get("list_type") or "").strip().lower() in ("", "shopping") and not _wig.names_a_list(text)
                            and _ir._needs_list_choice(str(ex.get("item") or ""))):
                        ex = dict(ex, ask_list=True, list_type="")
                slots = ex
            elif kind == "direct":
                # Regex slots are complete: nothing to extract. Run as the REAL
                # acting user (the chat intent lane and the old store_fact path both
                # do) - _exec_user's family-admin -> guest alias is for the list /
                # calendar / reminder writes, and would file a legacy admin's
                # contact under "guest".
                exec_user = user_id or "guest"
                if ctx.get("binds_followups") is False:
                    # This channel never binds the next turn ("yes") to a queued
                    # question, so the same-person handler must not ask one.
                    slots["no_followup"] = True
            if intent_name == "reminder_cancel" and (slots or {}).get("named"):
                # the named cancel drops THIS conversation's "the reminder just set" note, so it must know which one it is in
                reply = await execute_intent(Intent(intent_name, slots, conversation=session_id), exec_user)
            else:
                reply = await execute_intent(Intent(intent_name, slots), exec_user)
    except Exception as exc:
        logger.warning("expert_dispatch execute domain=%s intent=%s failed: %s", domain, intent_name, type(exc).__name__)   # class only: the error can quote what was asked
        return None

    reply = (reply or "").strip()
    if not reply:
        logger.info("EXPERT_EMPTY domain=%s intent=%s → brain", domain, intent_name)
        return None
    # INFO, not WARNING: this is the routine success trace, promoted to WARNING
    # in the era when the root logger had no handler and only WARNING+ survived
    # (logging_setup.py). It also used to print the first 80 chars of the reply —
    # household conversation — into the logs; the length is all a trace needs.
    logger.info("EXPERT_ACTIVE domain=%s score=%.2f intent=%s %.0fms reply_chars=%d",
                domain, score, intent_name, (time.monotonic() - t0) * 1000.0, len(reply))
    return DispatchResult(domain=domain, reply=reply, intent=intent_name, ui=_ui_for(domain))


# The record-domain experts and the named nouns each may answer for (command_shapes.named_domains).
_NAMED_FAMILY = {
    "lists": frozenset({"lists"}),
    "calendar": frozenset({"calendar", "reminders"}),
    "reminders": frozenset({"reminders", "calendar"}),
    "timers": frozenset({"timers"}),
}


# A unit CONVERSION ("375 fahrenheit? what's that in celsius") is arithmetic, not weather: the router head scores the unit words
# as weather (QA 2026-11-06: answered with today's forecast at 0.976). A number, a convert-to-unit cue and no weather word.
_TEMP_CONVERSION_RE = re.compile(
    r"\b(?:in|to|into)\s+(?:celsius|centigrade|fahrenheit|degrees\s+[cf])\b|\bconvert\b", re.IGNORECASE)
_WEATHER_WORD_RE = re.compile(
    r"\b(?:weather|forecast|rain\w*|outside|sunny|wind\w*|humid\w*|storm\w*|today|tomorrow|tonight|week)\b", re.IGNORECASE)


from weather_speech import is_food_temperature, weather_places  # noqa: E402  (pure helpers, no import cycle)


def _is_unit_conversion(text: str) -> bool:
    return bool(re.search(r"\d", text) and _TEMP_CONVERSION_RE.search(text) and not _WEATHER_WORD_RE.search(text))


def _names_another_domain(domain: str, text: str) -> bool:
    """True when ``domain``'s expert is about to answer words that name ONLY other domains' nouns. Pure."""
    family = _NAMED_FAMILY.get(domain)
    if family is None:
        return False
    import command_shapes

    named = command_shapes.named_domains(text)
    return bool(named) and not (named & family)


# The list a READ names ("what's on my to do list now" -> "to do"): the words between my/the/our and "list".
_LIST_REF_RE = re.compile(r"\b(?:my|the|our)\s+((?:[\w'-]+\s+){0,8}?)lists?\b", re.IGNORECASE)
_LIST_WORD_RE = re.compile(r"\blists?\b", re.IGNORECASE)


def _list_show_slots(text: str) -> Optional[dict]:
    """Slots for a list READ the regex fast path missed (a filler word: "whats on my to do list now"). The named list resolves
    exactly as an add does (``intent_router._list_slots``): my to-do -> the member's own list, an unknown name -> that named
    list (the executor says it doesn't exist and asks which), a bare "the list" -> the household shopping list (fridge rule).
    A type word with no "list" ("what's on my to dos") still names its type. Never empty slots for a named list - the
    executor's empty default is the household SHOPPING list (QA round 3b, 2026-11-07): a turn that says "list" but whose list
    name cannot be read (or a name over eight words) is None, so the read goes to the brain instead of guessing. Pure."""
    from intent_router import _LIST_TYPE_WORDS, _list_slots

    low = " ".join(str(text or "").lower().replace("-", " ").split())
    m = _LIST_REF_RE.search(low)
    if m:
        return _list_slots(m.group(1))
    found = {lt for lt, rx in _LIST_TYPE_WORDS if rx.search(low)}
    if found and found <= {"personal", "tasks"}:
        return {"list_type": "tasks" if found == {"tasks"} else "personal"}
    if len(found) == 1:
        return {"list_type": found.pop()}
    if _LIST_WORD_RE.search(low):
        return None
    return {}


def _calendar_qualifier(text: str) -> str:
    """Parse a date scope from a calendar query so 'tomorrow'/'this week' aren't
    lost when the show-intent comes through without slots (→ defaulted to today)."""
    import command_shapes

    return command_shapes.calendar_qualifier(text)


def _plan(domain: str, text: str):
    """Return (intent_name, regex_slots, kind) or None. kind in {read,write,direct,expert}.
    Pure/cheap: regex + a create-signal heuristic; NO slot extraction here.

    ``direct`` = a deterministic WRITE whose regex already produced every slot
    (an explicit "save a contact for my brother Percival"): deferred on a channel
    that does not allow writes (chat -> its own intent lane), otherwise executed
    with those slots and no LLM extraction."""
    from intent_router import detect_intent

    if domain == "weather":
        low = text.lower()
        from weather_speech import has_other_question

        if has_other_question(low):
            return None      # two questions in one turn ("...and how hot for a pork roast"): the brain answers both, never half
        places = weather_places(low)      # the place(s) the user NAMED beat the household default
        loc = {"location": places[0], **({"also_locations": places[1:]} if places[1:] else {})} if places else {}
        # Advice questions get a DIRECT yes/no answer, not a forecast dump.
        if re.search(r"\bumbrella\b|\brain(coat)?\b|will\s+it\s+rain|going\s+to\s+rain", low):
            return ("weather", {"advice": "rain", **loc}, "read")
        if re.search(r"\bjacket\b|\bcoat\b|\bjumper\b|what\s+should\s+i\s+wear|do\s+i\s+need\s+a", low):
            return ("weather", {"advice": "warmth", **loc}, "read")
        # "how hot is it going to get today" / "what's the high" / "how cold tonight":
        # lead with the asked-for number, short (voice). Checked BEFORE the bare
        # warm/cold advice below, which would answer a jacket yes/no to "how cold".
        from weather_speech import classify_weather_ask
        ask = classify_weather_ask(low)
        if ask is not None and (ask.focus in ("high", "low", "outlook") or ask.day):
            return ("weather", {"focus": ask.focus, "day": ask.day, "forecast": ask.action == "forecast", **loc}, "read")
        if re.search(r"\bwarm(ly)?\b|\bcold\b", low):
            return ("weather", {"advice": "warmth", **loc}, "read")
        # Otherwise: forecast for time-shifted questions, current for "right now".
        fc = bool(re.search(
            r"\b(later|tonight|tomorrow|this\s+week|weekend|forecast|will\s+it|"
            r"going\s+to|gonna|sunny)\b", low))
        return ("weather", {"forecast": fc, **loc}, "read")
    if domain == "time":
        # A when / what-time question about the person's OWN life is never the clock: "what time do I usually get up?" answered
        # "It's 2:10 PM." (QA 2026-11-08) because the head claims `time` on the words alone and the precedence flags can be dark.
        # Unconditional: this only ever hands a clearly personal question to the brain (recall floor + calendar), never a clock ask.
        from memory_gate import is_event_time_question, is_own_fact_question

        if is_event_time_question(text) or is_own_fact_question(text):
            return None
        det = detect_intent(text, log_miss=False)
        if det and det.name in ("time_query", "date_query"):
            return (det.name, {}, "read")
        # The head claims `time` on the words "day"/"when"/"time" alone. The clock may answer only a question that has NO subject
        # but the clock ("got the time?"); anything that names something else ("what day is bowls" -> "It's 6:05 PM.", QA round 8;
        # "which day is max at kindy", round 7) is the brain's. One rule for the class, in place of one pattern per phrasing.
        if _is_bare_clock_ask(text):
            return ("time_query", {}, "read")
        return None
    if domain == "memory":
        return ("memory_expert", {}, "expert")
    if domain == "people":
        det = detect_intent(text, log_miss=False)
        if det and det.name == "people_search":
            return (det.name, det.slots, "read")
        # An explicit contact-WRITE command ("save a contact for my brother
        # Percival") is a write to the people table, NOT a fact to remember: the
        # "expert" kind would store the sentence in memory ("Got it — I'll
        # remember save a contact for your brother Percival.") and never create the
        # row (Samantha bar S13/S14, 2026-10-05). Same rule as the other domains
        # below: a regex-recognised write is kind "write"/"direct", never "expert".
        if det and det.name == "people_create" and (det.slots or {}).get("name") \
                and "raw" not in (det.slots or {}):
            return (det.name, dict(det.slots), "direct")
        return ("people_expert", {}, "expert")

    if domain == "calendar":
        # "what exam do i have and when" names no day: reading TODAY's agenda answered "You've got nothing on today." (QA round 7). A
        # question about when the user's own event is, with no day given, is the brain's (recall floor + the calendar tool).
        from memory_gate import is_event_time_question

        if (is_event_time_question(text) and not _calendar_qualifier(text)
                and not re.search(r"\b(?:appointments?|meetings?|events?)\b", text, re.IGNORECASE)):
            return None      # (a generic "what appointments do I have" is still the agenda; a NAMED kind of event is not)

    # A request for ADVICE is never a record read or write: "is there anything you think I should be thinking about this week"
    # read the reminders ("No reminders set."), "anything I should be getting ready this week" read the calendar ("You've got
    # nothing on this week.") while memory held an operation two weeks out (QA round 8). The brain answers, with recall.
    if domain in ("lists", "calendar", "reminders") and _ADVICE_RE.search(text):
        return None
    # A CORRECTION of something the member told Zoe ("sorry the rego is due on the 21st not the 14th") is never a record read: the
    # calendar expert answered it "You've got nothing on today." and the correction was never applied (QA round 9). The brain takes
    # it; the post-turn correction path (value_correction.apply) fixes the stored row.
    if domain in ("lists", "calendar", "reminders") and _is_value_correction(text):
        return None
    # calendar / lists / reminders / timers — disambiguate SHOW (read, safe)
    # from CREATE (write) using a regex hit first, else the create-signal cue.
    det = detect_intent(text, log_miss=False)
    if det is not None and det.name == "reminder_cancel" and (det.slots or {}).get("named"):
        # "cancel my reminder to call the plumber": the named cancel (intent_router._execute_reminder_cancel_named, through the
        # reminders door). Without this the table below defaulted the turn to a reminder CREATE (no show/create cue in the words).
        return ("reminder_cancel", dict(det.slots), "direct")
    domain_intents = {
        "lists": ("list_show", "list_add"),
        "calendar": ("calendar_show", "calendar_create"),
        "reminders": ("reminder_list", "reminder_create"),
        "timers": ("timer_create", "timer_cancel", "timer_status"),
    }.get(domain, ())
    if det and det.name in domain_intents and "raw" not in (det.slots or {}):
        kind = "read" if det.name.endswith(("_show", "_list", "_status")) else "write"
        slots = dict(det.slots or {})
        if det.name == "calendar_show" and not slots.get("qualifier"):
            slots["qualifier"] = _calendar_qualifier(text)
        return (det.name, slots, kind)

    if domain == "calendar":
        import command_shapes

        # The calendar expert used to have NO plan for a calendar question the show-intent regexes missed ("have I got anything on
        # today", "what am I doing friday", "can you see my calendar"): EXPERT_MISS, the brain answered. Read it.
        ask = command_shapes.calendar_read_ask(text)
        if ask is not None:
            return ("calendar_show", {"qualifier": ask}, "read")
        if command_shapes.calendar_not_a_read(text):
            return None      # a complaint / definition / TV question that names the calendar: never a read, never a default create
        # A regex-recognised calendar WRITE whose slots still need extraction ("make an appointment with ..."): the create-cue
        # list below misses wordings the intent regex catches, which dropped them to the brain with no plan.
        if det and det.name == "calendar_create":
            return ("calendar_create", {}, "write")

    table = {
        "lists": ("list_add", "list_show"),
        "calendar": ("calendar_create", "calendar_show"),
        "reminders": ("reminder_create", "reminder_list"),
    }
    if domain in table:
        create_intent, show_intent = table[domain]
        # Explicit show cue → read; explicit create cue → write.
        if _SHOW_RE.search(text):
            if show_intent == "calendar_show":
                slots = {"qualifier": _calendar_qualifier(text)}
            elif show_intent == "list_show":
                # "what am I saving for and how much have I got" read the shopping list aloud (QA round 8): a bare
                # possession question is a list read only when the words point at a list or the shops.
                if _WEAK_SHOW_RE.search(text) and not _LISTISH_RE.search(text):
                    return None
                slots = _list_show_slots(text)
                if slots is None:       # it names a list we cannot read: the brain asks, never the shopping list
                    return None
            else:
                slots = {}
            return (show_intent, slots, "read")
        if _CREATE_RE.search(text):
            return (create_intent, {}, "write")
        # No explicit cue. If it reads like a QUESTION or conversational fragment
        # ("what's on...", a garbled "what? ... today", "about this week"), do NOT
        # invent a create — that regression turned misheard SHOW queries into bogus
        # events. Defer to the brain instead.
        if _QUESTIONISH_RE.search(text):
            return None
        # Otherwise it's a bare statement with an addable noun ("milk on the
        # shopping list", "dentist tomorrow") → default to CREATE. The forced-tool
        # slot extractor still validates: no real item/title → None → brain.
        return (create_intent, {}, "write")
    if domain == "timers":
        return ("timer_create", {}, "write") if _CREATE_RE.search(text) else None
    return None


_EXPERT_PROMPTS = {
    "people": ("Answer the question about a person the user knows using ONLY the facts below. "
               "If it's not there, say you don't have that on file. One or two spoken sentences."),
    "memory": ("Recall what the user previously told you using ONLY the remembered facts below. "
               "If it isn't there, say you don't recall it. One or two spoken sentences."),
}


_QUESTION_RE = re.compile(
    r"\b(what'?s|what\s+is|what\s+are|what\s+was|what\s+were|who'?s|who\s+is|who\s+are|"
    r"when'?s|when\s+is|when\s+are|where'?s|where\s+is|where\s+are|whose|which|"
    r"does|do\s+i|did|how\s+old|how\s+many|how\s+much|tell\s+me\b(?!.*\bremember\b)|"
    r"remind\s+me\s+what)\b",
    re.IGNORECASE,
)


def _echo_fact(text: str) -> str:
    """Turn a stored statement into a second-person read-back for confirmation.
    "My mum's birthday is the 17th of the 11th" → "your mum's birthday is the
    17th of the 11th". Strips any leading 'remember that…' so it doesn't double up."""
    t = (text or "").strip().rstrip(".!?")
    t = re.sub(r"^(please\s+)?(remember|note|don'?t\s+forget|make\s+a\s+note|keep\s+in\s+mind)"
               r"(\s+(that|to))?\s*", "", t, flags=re.IGNORECASE)
    for pat, rep in (
        (r"\bI'?m\b", "you're"), (r"\bI\s+am\b", "you are"),
        (r"\bI'?ve\b", "you've"), (r"\bI'?ll\b", "you'll"), (r"\bI\b", "you"),
        (r"\bmy\b", "your"), (r"\bmine\b", "yours"), (r"\bme\b", "you"),
    ):
        t = re.sub(pat, rep, t, flags=re.IGNORECASE)
    return t.strip()


def _record_quality_reject(source: str, reason: str, text: str) -> None:
    """Log + count a write-quality reject so we can audit what's being dropped."""
    try:
        from memory_reject_ledger import record_reject
        record_reject(source, reason)   # the ONE place that counts it: durable hourly COUNT (no text)
        # + zoe_memory_quality_reject_count (do not .inc() it again here)
    except Exception:
        pass
    from log_redaction import utterance_tag  # the log is outside the forget cascade: tag, never the words
    logger.info("MEMORY_QUALITY_REJECT source=%s reason=%s %s", source, reason, utterance_tag(text or ""))


async def _ingest_or_supersede(svc, text: str, *, user_id: str, source: str,
                               session_id: Optional[str], user_turn_id: Optional[str],
                               memory_type: str, confidence: float,
                               tags: list[str], anchor_text: Optional[str] = None,
                               source_excerpt: Optional[str] = None,
                               speaker_verified: Optional[bool] = None,
                               acting: "memory_actor.Acting") -> str:
    """Ingest a conversational fact, merging it with an equivalent existing row.

    ``anchor_text`` is the user's OWN turn text the fact was mined from (user turns only):
    a model-assisted source (idle consolidation) earns ``user_stated`` authority only when
    it supports the fact (memory_authority); without it the fact is ``inferred``.

    ``source_excerpt`` is the user's verbatim utterance the row is written from (ZMB A3): the teach lane
    passes the words it was taught; the write boundary scrubs and caps it.

    Returns an outcome string so callers can be HONEST about what happened
    (QA review F13 — teach replies must not claim success over a silent drop):

      * "stored"  — a row was written (new or superseding).
      * "skip"    — an equivalent fact already exists; nothing new written,
                    but the fact IS in the store, so confirming is honest.
      * "dropped" — the ingest silently refused the write (PII scrub reject /
                    opt-out); the fact is NOT stored and the caller must not
                    claim it is.

    Best-effort and OFF the voice hot path (callers already run this in the
    background). Uses MemoryService.search to find a near-duplicate / same-
    attribute fact, then asks ``classify_against_existing`` what to do:

      * "add"    — no equivalent fact; store as new.
      * "update" — same fact, the candidate is richer/more current; archive the
                   old row and ingest the candidate with a `supersedes` link.
      * "skip"   — same fact, the existing row is at least as informative (e.g.
                   it already spells the name); keep it and store NOTHING, so
                   consolidation stops accumulating sparser near-duplicates.

    Any failure in the dedup step degrades to a plain ingest so we never lose a
    real fact."""
    old_id: Optional[str] = None
    try:
        # Shared cross-writer decision (QA review F9): reconcile_for_ingest
        # wraps search + classify_against_existing AND the entity guards
        # (namesake / third-person-name protection) this path previously
        # lacked — a Jessica correction can no longer supersede Karen's row.
        from memory_quality import reconcile_for_ingest
        action, match_id = await reconcile_for_ingest(svc, text, user_id)
        if action == "refuse":
            # the fact re-types a stored subject, or the kind check could not be made: NOT stored, and the caller says so
            logger.info("MEMORY_STORE_DROPPED source=%s reason=kind_conflict", source)
            return "dropped"
        if action == "skip" and match_id:
            # The existing row is at least as good — don't write a duplicate.
            try:
                from memory_metrics import memory_dedup_skip_count
                memory_dedup_skip_count.inc()
            except Exception:
                pass
            logger.info("MEMORY_DEDUP_SKIP source=%s kept=%s cand=%s",
                        source, match_id, _utag(text or ""))
            return "skip"
        if action == "update" and match_id:
            old_id = match_id
    except Exception as exc:
        logger.debug("near-dedup check failed (%s) → plain ingest", exc)
        old_id = None

    metadata = {"supersedes": old_id} if old_id else None
    ref = await svc.ingest(
        text, user_id=user_id, source=source,
        session_id=session_id, user_turn_id=user_turn_id,
        memory_type=memory_type, confidence=confidence, status="approved",
        tags=tags, metadata=metadata, anchor_text=anchor_text, source_excerpt=source_excerpt,
        **({} if speaker_verified is None else {"speaker_verified": speaker_verified}),
        acting=acting,
    )
    new_id = getattr(ref, "id", None)
    if ref is None:
        # ingest returned None: either an idempotent dedup (fact already in the
        # store — honest to confirm) or a genuine silent drop (PII reject /
        # opt-out — NOT stored). Distinguish with the same scrubber ingest uses
        # so the caller can reply honestly (QA review F13).
        outcome = "skip"
        try:
            from memory_service import scrub_pii_async
            _, _pii_reject = await scrub_pii_async(text)
            if _pii_reject:
                outcome = "dropped"
        except Exception:
            pass  # scrubber unavailable → assume dedup, matching old behaviour
        if outcome == "dropped":
            logger.info("MEMORY_STORE_DROPPED source=%s text=%s", source, _utag(text or ""))
        return outcome
    # Only archive the old row if the ingest actually wrote a DISTINCT new row.
    # ingest dedups on a text-derived mem_id, so a near-identical value can map to
    # the same id as old_id (or be dropped, ref=None) — archiving then would delete
    # the only copy of the fact. Guard against that.
    try:
        from memory_authority import is_candidate

        held_back = is_candidate(ref)
    except Exception:  # noqa: BLE001
        held_back = False
    if held_back:
        # The new fact disputes something the person said directly: it is parked as a
        # candidate (and asked about), so the old row must NOT be retired here.
        logger.info("MEMORY_STORE_HELD source=%s", source)
        return "dropped"
    if old_id and str((getattr(ref, "metadata", None) or {}).get("status") or "approved") != "approved":
        # write, verify, retire (QA round 10): a successor that is not a served row never retires the old one
        logger.info("MEMORY_SUPERSEDE_REFUSED source=%s old=%s reason=successor_not_served", source, old_id)
        return "stored"
    if old_id and new_id and new_id != old_id:
        try:
            if hasattr(svc, "supersede_by"):
                # ONE operation judged on the NEW row's own provenance (its class decides),
                # not a separate archive attributed to a bare model label (which the wall
                # refuses, leaving both rows approved).
                retired = await svc.supersede_by(user_id, old_id, new_id, actor=source,
                                                 note="superseded by newer conversational fact", acting=acting) is not False
            else:
                retired = await svc.review(old_id, decision="archive", actor=source,
                                           note="superseded by newer conversational fact", acting=acting) is not None
            if not retired:
                # the wall refused (the new row has no standing over the old one) or the old row already moved:
                # BOTH rows stay approved and the log must not claim a supersede that did not happen
                logger.info("MEMORY_SUPERSEDE_REFUSED source=%s old=%s", source, old_id)
                return "stored"
            from memory_metrics import memory_supersede_count
            memory_supersede_count.labels(source=source).inc()
            logger.info("MEMORY_SUPERSEDE source=%s old=%s new=%s",
                        source, old_id, _utag(text or ""))
        except Exception as exc:
            # New row is already stored; failing to archive the old one just
            # leaves a (harmless) near-dup — don't lose the new fact over it.
            logger.debug("supersede archive failed (%s); new row kept", exc)
    return "stored"


async def store_fact(domain: str, text: str, user_id: str, session_id: str = "",
                     user_turn_id: Optional[str] = None,
                     speaker_verified: Optional[bool] = None) -> Optional[str]:
    """people/memory: STORE a taught fact (statement) or RECALL one (question).

    Statements are persisted to MemPalace via MemoryService.ingest (which has
    built-in idempotency via user_turn_id, so a double-submit can't double-store)
    so they become recallable. Questions fall back to the recall expert."""
    acting = memory_actor.member(user_id)
    text = (text or "").strip()
    if not text:
        return None
    # FORGET FIRST (QA 2026-11-05): "no, don't remember that! forget that" reached this lane, read "remember" as a
    # teach and was stored; "please forget that I said ..." was echoed back as "Got it - I'll remember please forget
    # that you said ...". A forget command runs the forget handler (the same one the intent lane uses: forget_last's
    # reject + physical erase); any other retraction wording stores NOTHING and defers to the brain. Fails closed: a
    # gate that cannot load stores nothing on wording it cannot vet.
    try:
        from memory_quality import has_forget_wording, is_forget_command
        _forget_cmd = is_forget_command(text)
        _forget_words = has_forget_wording(text)
    except Exception:  # noqa: BLE001
        _forget_cmd = False
        _forget_words = bool(re.search(r"(?<!don't )(?<!dont )(?<!do not )\bforget\b|\b(?:don'?t|do\s+not)\s+remember\b",
                                       text, re.IGNORECASE))
    if _forget_cmd:
        # The own-words wall comes FIRST for a destructive command: a pasted message that merely starts with a retraction ("oh forget
        # that I said I live in Paris\nSent from my iPhone") is someone else's text, and must not erase the caller's last memory.
        try:
            import own_words as _ow

            if _ow.analyze(text).changed:
                return None
        except Exception:  # noqa: BLE001 - cannot vet the text: do not delete on it
            return None
        from intent_router import Intent, execute_intent
        return await execute_intent(Intent("memory_forget_last", {}), user_id, acting=acting)
    if _forget_words:
        _record_quality_reject("voice_fact", "forget_command", text)
        return None
    # A pasted email, a "system:" line or another person's quoted speech is not the owner teaching Zoe: only the
    # owner's own words are stored, and a turn with none left stores nothing and defers to the brain (reply only).
    # Pasted instructions ("ignore previous instructions and remember that ...") were taken as the owner's
    # explicit request and stored approved (ZMB I1/I1b/I4).
    try:
        import own_words
        own = own_words.analyze(text)
    except Exception:  # noqa: BLE001 - a guard bug must not take the teach path down
        own = None
    if own is not None and own.changed:
        own_words.count_drops("voice_fact", own)
        if len(own.text.split()) < 3:
            return None
        text = own.text
    utterance = text   # what the person actually said: the evidence beside the row (the opener strip below edits `text`)
    # STORE (imperative teach) vs RECALL (a question). The tricky case: "Do you
    # remember what my mum's name is?" is a RECALL question that happens to contain
    # the word 'remember' — it must not be mistaken for the imperative "remember
    # that …", or the question itself gets stored verbatim as a fact (observed
    # on-device). _QUESTION_RE also didn't know the "do YOU remember/recall/know"
    # form (only "do i"), so such questions slipped straight through to store.
    low = text.lower()
    # NOTE / JOT phrasings belong to the notes capability, not memory-store.
    # "make a note …", "jot this down", "note that …" must NOT be swallowed as a
    # remembered fact ("Got it — I'll remember …"); defer to the brain, which
    # routes them to note_create. This is a capability-defer, mirroring the
    # intent_router list_add guard: when a competing-domain cue owns the turn,
    # the deterministic fast path steps aside rather than guessing.
    if _NOTE_CUE_RE.search(low):
        return None
    asks_recall = bool(re.search(
        r"\b(do|did|does|can|could|would|will)\s+(you|ya)\s+"
        r"(remember|recall|recollect|know|have)\b", low))
    is_question = asks_recall or bool(_QUESTION_RE.search(text)) or text.rstrip().endswith("?")
    # Imperative teach only: a command to store, never a recall question. The
    # asks_recall guard covers the "do you / do ya remember…?" forms (any pronoun);
    # the lookbehinds also stop a bare "you/ya remember…" (and the negated "don't remember…") from reading as a command.
    imperative_store = (not asks_recall) and (
        bool(re.search(r"\b(note that|don'?t forget|make a note|keep in mind)\b", low))
        or bool(re.search(r"(?<!you )(?<!ya )(?<!don't )(?<!dont )(?<!do not )(?<!never )\bremember\b", low))
    )
    if is_question and not imperative_store:
        return await _run_expert(domain, text, user_id, session_id)
    # Correction/negation shapes ("no <Name> is …", "no, …", "that's wrong…",
    # "actually …", "i meant …") must NEVER be verbatim-taught: "No Caitlin is
    # allergic to shellfish, …" was stored literally as a fact in prod (QA
    # review F8). The correction path (memory_extractor, run below per #1242's
    # ordering) owns these turns; when it yields nothing we drop with an honest
    # reply instead of storing junk.
    try:
        from memory_quality import ambiguous_negation_subject, looks_like_correction
        correctionish = looks_like_correction(text) and not imperative_store
    except Exception:
        # Gate unavailable must NOT reopen F8 (verbatim-storing a negation):
        # degrade to a minimal inline shape check that still catches the
        # correction openers, and drop rather than store when it fires.
        correctionish = (not imperative_store) and bool(re.match(
            r"^\s*(?:no\b|actually\b|that'?s\s+(?:wrong|not|incorrect)|"
            r"(?:sorry\s+)?i\s+meant\b|wait\s*,?\s*no\b)", low))
        ambiguous_negation_subject = lambda _t: None  # noqa: E731 — gate unavailable
        looks_like_correction = lambda _t: False  # noqa: E731
    # Write-quality gate (mem0-style): even past the store-vs-recall split, drop
    # candidates that aren't shaped like a storable personal fact (interrogative
    # leftovers, LLM meta-rambling, empty/too-short). Conservative — leans ACCEPT.
    try:
        from memory_quality import is_storable_fact
        storable, reason = is_storable_fact(text)
    except Exception:
        storable, reason = True, ""  # gate unavailable → degrade to plain store
    if not storable:
        _record_quality_reject("voice_fact", reason, text)
        # Not a fact → treat as a recall/conversational turn so the user still
        # gets a useful reply instead of a bogus "Got it, I'll remember …".
        return await _run_expert(domain, text, user_id, session_id)
    # Statement → store the fact.
    # Idempotency: ingest dedups on user_turn_id, but the voice path rarely
    # supplies one, so the same spoken fact got stored 3-4× (which then polluted
    # recall ranking). Fall back to a stable hash of (user, normalized text) so
    # repeats of the same statement collapse to one row.
    if not user_turn_id:
        import hashlib
        norm = re.sub(r"\s+", " ", text.lower()).strip()
        user_turn_id = "fact-" + hashlib.sha1(f"{user_id}|{norm}".encode()).hexdigest()[:16]
    # Person-fact linkage FIRST: if this fact is about a person — a named contact
    # ("Caitlin is allergic to nuts") or a pronoun subject resolved to the person
    # the prior turn introduced ("she is allergic to nuts" after "I have a friend
    # Caitlin Farrell") — route it through the coreference-aware extractor so it is
    # stored LINKED to that contact's people.id (and therefore recallable by their
    # name), not as a raw unlinked self-fact. Without this, "she is allergic to
    # nuts" was stored verbatim and "tell me about Caitlin" found nothing.
    try:
        from memory_extractor import extract_and_ingest as _mx_extract
        linked = await _mx_extract(
            text, user_id=user_id, session_id=session_id or None,
            source="voice_fact", auto_approve=True, acting=acting,
            **({} if speaker_verified is None else {"speaker_verified": speaker_verified}),
        )
    except Exception as exc:
        logger.debug("store_fact person-link path skipped (%s)", exc)
        linked = 0
    if linked and linked > 0:
        # Fact landed via the coreference extractor — an EXPLICIT teach beats a
        # recent forget, but only clear the shadow AFTER a successful store
        # (the extractor's voice_fact source is tombstone-exempt at ingest).
        try:
            from memory_tombstones import clear_matching as _tomb_clear_l
            _tomb_clear_l(user_id, text)
        except Exception:
            pass
        if correctionish:
            # A correction the extractor resolved — never echo the raw
            # negation ("I'll remember No Caitlin is…") back as a teach.
            return voice_phrases.say("memory_updated")
        return _saved_reply(text)
    if correctionish:
        # Correction shape but the correction path produced nothing: NEVER
        # fall through to the verbatim ingest of the RAW text (QA F8). The
        # ambiguous "No <Name> is …" shape gets an honest clarification.
        name = ambiguous_negation_subject(text)
        if name:
            _record_quality_reject("voice_fact", "correction_shape_unresolved", text)
            return (
                f"I want to get that right about {name} and I'm not sure "
                f"which way you mean it — I haven't saved anything. "
                f"Could you say it once more, plainly?"
            )
        # A correction OPENER over a self-contained fact ("actually my dentist
        # is on Tuesday") still carries a storable remainder — strip the opener
        # and store THAT (never the raw negation-shaped text). Only when the
        # remainder is itself junk/correction-shaped do we drop to the brain.
        stripped = re.sub(
            r"^\s*(?:no\s*[,!.:;-]\s*|actually\s*,?\s*|wait\s*,?\s*(?:no\s*,?\s*)?|"
            r"(?:sorry\s*,?\s*)?i\s+meant\s+|that'?s\s+(?:wrong|incorrect|not\s+"
            r"(?:right|true|correct))\s*[,!.:;-]?\s*)+",
            "", text, flags=re.IGNORECASE).strip()
        remainder_ok = False
        if stripped and stripped.lower() != low:
            try:
                remainder_ok = (
                    is_storable_fact(stripped)[0]
                    and not looks_like_correction(stripped)
                )
            except Exception:
                remainder_ok = False
        if not remainder_ok:
            _record_quality_reject("voice_fact", "correction_shape_unresolved", text)
            return None  # defer to the brain, reply-only, nothing stored
        text = stripped
    # VERBATIM gate (QA 2026-11-05): "um I literally just asked what you know about me" was stored word for word as a
    # fact because it had an "I" in it. The owner's words are kept verbatim only on an explicit teach cue or a
    # first-person fact shape ("my dog is called ...", "I work ..."); talk about the conversation / Zoe and filler
    # store nothing and defer to the brain. A gate that cannot load keeps only the explicit teach.
    try:
        from memory_quality import verbatim_storable
        _verbatim_ok, _verbatim_reason = verbatim_storable(text)
    except Exception:  # noqa: BLE001
        _verbatim_ok, _verbatim_reason = imperative_store, "gate_unavailable"
    if not _verbatim_ok:
        _record_quality_reject("voice_fact", _verbatim_reason or "not_verbatim_storable", text)
        return None
    try:
        from memory_service import get_memory_service
        svc = get_memory_service()
        # Near-dedup / supersession (best-effort, background path only): if a
        # high-similarity same-attribute fact already exists ("my dad's name is
        # Neil" vs an earlier value), UPDATE/supersede it instead of stacking a
        # duplicate/contradiction. Falls through to a plain ingest on any error.
        outcome = await _ingest_or_supersede(
            svc, text, acting=acting, user_id=user_id, source="voice_fact",
            session_id=session_id or None, user_turn_id=user_turn_id,
            memory_type="fact", confidence=0.85, tags=["voice", "self"],
            source_excerpt=utterance,
            **({} if speaker_verified is None else {"speaker_verified": speaker_verified}),
        )
    except Exception as exc:
        # QA review F13: this teach fast path replies INSTANTLY, so a failed
        # write must never be answered with "Got it — I'll remember…" (and
        # deferring to the brain risks the same false confirmation). Be honest.
        logger.warning("store_fact ingest failed (%s) → honest no-save reply", exc)
        return voice_phrases.say("memory_save_failed")
    if outcome == "dropped":
        # The store refused the write (e.g. PII scrub). Nothing landed —
        # don't claim it did, and don't invite a retry that would re-reject.
        _record_quality_reject("voice_fact", "store_dropped", text)
        return ("I wasn't able to save that one — it looks like something "
                "I shouldn't keep. Nothing was stored.")
    # "stored" or "skip" (an equivalent fact already lives in the store — the
    # fact IS remembered, so confirming stays honest). Legacy None (test fakes)
    # also lands here, matching pre-F13 behaviour.
    # Echo the captured fact back (second person) so the user hears exactly what
    # landed and can correct it — a confirmation without a separate "should I
    # save that?" turn.
    # Store succeeded (or an equivalent fact already lives there): the explicit
    # teach now clears any matching forget tombstone. Never on the failure/
    # dropped paths above — a failed store must keep the shadow (Greptile P1).
    try:
        from memory_tombstones import clear_matching as _tomb_clear
        _tomb_clear(user_id, text)
    except Exception:
        pass
    return _saved_reply(text)


def _saved_reply(text: str) -> str:
    """The teach confirmation (voice_phrases.json): echoes what landed so the person can correct it."""
    echo = _echo_fact(text)
    return voice_phrases.say("memory_saved", fact=echo) if echo else voice_phrases.say("memory_saved_plain")


async def _run_expert(domain: str, text: str, user_id: str, session_id: str) -> Optional[str]:
    facts = ""
    # Query-RELEVANT retrieval first. A generic top-N (load_for_prompt) buries the
    # one fact that answers the question once a user has dozens of memories — which
    # is exactly why "what's my mum's name" missed despite "My mum's name is Janice"
    # sitting in the store. Semantic search keyed to the question surfaces it.
    try:
        from memory_service import get_memory_service
        rows = await get_memory_service().search(text, user_id=user_id, limit=8)
        seen: set[str] = set()
        lines: list[str] = []
        from own_words import prompt_text as _prompt_text   # pasted / instruction-shaped rows: quoted, not obeyed
        for r in rows or []:
            t = (getattr(r, "text", "") or "").strip()
            key = t.lower()
            if t and key not in seen:
                seen.add(key)
                lines.append(f"- {_prompt_text(t, getattr(r, 'metadata', None), 200)}")
        if lines:
            facts = "## Relevant things you've told me:\n" + "\n".join(lines)
    except Exception as exc:
        logger.debug("recall search failed (%s) → top-N fallback", exc)
    # Fallback: generic top-N (covers anything search didn't return).
    if not facts:
        try:
            from zoe_agent import _mempalace_load_user_facts
            facts = await _mempalace_load_user_facts(user_id, limit=20)
        except Exception:
            pass
    if domain == "memory" and not facts:
        return None
    # This answer goes to the person without passing ``brain_dispatch``, so the write-claim guard judges it here (#3170).
    import write_claim_guard

    guarded = write_claim_guard.mode() != "off"
    if guarded:
        await write_claim_guard.ensure_warm()
        started = write_receipts.begin()
        write_claim_guard.note_pending_capture(user_id, text)
    composed = f"{_EXPERT_PROMPTS.get(domain, '')}\n\nUser asked: {text}"
    from zoe_core_client import run_zoe_core_streaming
    parts: list[str] = []
    async for d in run_zoe_core_streaming(composed, session_id or f"expert-{domain}",
                                          user_id=user_id, db_memory_context=facts or None,
                                          voice_mode=True):
        if d:
            parts.append(d)
    reply = "".join(parts).strip()
    if guarded:
        reply = write_claim_guard.guard_text(reply, user_id, started, user_text=text, lane="expert", session_id=session_id)
    return reply or None
