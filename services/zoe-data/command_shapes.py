"""Command SHAPES shared by the two deterministic matchers (``skybridge_service`` and ``intent_router``).

Pure and stdlib-only (importable from the hot voice path, no I/O, no clock). Each helper answers ONE question about
the words of a command, so both matchers read a command the same way:

* ``parse_duration_seconds`` - "5 minutes", "twenty-five minutes", "half an hour" (1800 s), "1 and a half hours",
  "an hour and a half", "a quarter of an hour", "1.5 hours".
* ``timer_adjust`` - "add 5 minutes to the timer", "take 1 minute off the pizza timer", "increase the 1 hour timer by
  30 seconds": a change to a RUNNING timer, never a new one.
* ``timer_pause_resume`` - "pause the 5 minute timer" / "resume the timer".
* ``delayed_command`` - "turn off the lights in 5 minutes", "at 10pm", "when I get home": a command for LATER, which a
  fast path must not run now.
* ``switch_refused`` - "don't turn the air con off", "I already had the lights on", "did you turn off the fan": the words
  of a device switch that ask for no switch.

Measured by the HA/OVOS phrasing corpus (``tests/test_ha_phrasing_corpus.py``); the research behind them is
``docs/research/common-questions-ha-intents-2026-10.md`` section 5.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

WORD_NUMBERS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "ninety": 90,
}
# COMPOUND spoken numbers ("twenty five", "forty-five"), tried LONGEST-FIRST so "twenty" never matches first and
# leaves " five minutes" to be re-read as 5.
COMPOUND_WORD_NUMBERS = {
    f"{tens_w}{sep}{ones_w}": tens_v + ones_v
    for tens_w, tens_v in (("twenty", 20), ("thirty", 30), ("forty", 40), ("fifty", 50))
    for ones_w, ones_v in (("one", 1), ("two", 2), ("three", 3), ("four", 4),
                           ("five", 5), ("six", 6), ("seven", 7), ("eight", 8), ("nine", 9))
    for sep in (" ", "-")
}
_ALL_WORDS = {**COMPOUND_WORD_NUMBERS, **WORD_NUMBERS}
#: a number: digits (with an optional decimal part, so "1.5 hours" is never read as "5 hours") or a number word
NUM = r"\d+(?:\.\d+)?|" + "|".join(re.escape(w) for w in sorted(_ALL_WORDS, key=len, reverse=True))
UNIT = r"hours?|hrs?|minutes?|mins?|seconds?|secs?"

_DURATION_RE = re.compile(rf"\b({NUM})[\s-]*({UNIT})\b")
_SHORT_RE = re.compile(r"\b(\d+)\s*([hms])\b")
# Fractions, read (and removed) BEFORE the plain "<n> <unit>" pass so "an hour" inside "half an hour" or "an hour and
# a half" is not counted again. Order matters: "5 and a half minutes" must not be read as "half minutes".
_FRACTIONS: tuple[tuple["re.Pattern[str]", str], ...] = (
    (re.compile(rf"\b(?P<n>{NUM})\s+and\s+a\s+half[\s-]+(?P<u>{UNIT})\b"), "n+half"),
    (re.compile(rf"\b(?P<n>{NUM})[\s-]+(?P<u>{UNIT})\s+and\s+a\s+half\b"), "n+half"),
    (re.compile(r"\bthree\s+quarters?\s+of\s+an?\s+hour\b"), "2700"),
    (re.compile(r"\b(?:a\s+)?quarter\s+(?:of\s+)?(?:an?\s+)?hour\b"), "900"),
    (re.compile(rf"\b(?:a\s+)?half\s+(?:(?:an?|of\s+an?)\s+)?(?P<u>{UNIT})\b"), "half"),
)


def _unit_seconds(unit: str) -> int:
    u = unit.lower()
    if u.startswith("h"):
        return 3600
    if u.startswith("m"):
        return 60
    return 1


def _num(token: str) -> float:
    token = token.lower()
    try:
        return float(token)
    except ValueError:
        return float(_ALL_WORDS.get(token, 0))


def parse_duration_seconds(text: str) -> int:
    """Total seconds of every duration phrase in ``text`` (lower-cased or not), else 0."""
    rest = (text or "").lower()
    total = 0.0
    found = False
    for pattern, kind in _FRACTIONS:
        for m in pattern.finditer(rest):
            found = True
            if kind == "n+half":
                total += (_num(m.group("n")) + 0.5) * _unit_seconds(m.group("u"))
            elif kind == "half":
                total += 0.5 * _unit_seconds(m.group("u"))
            else:
                total += float(kind)
        rest = pattern.sub(" ", rest)
    for value, unit in _DURATION_RE.findall(rest):
        total += _num(value) * _unit_seconds(unit)
        found = True
    if found:
        return int(round(total))
    short = _SHORT_RE.search(rest)
    if short:
        return int(short.group(1)) * _unit_seconds(short.group(2))
    return 0



# ── Timers ───────────────────────────────────────────────────────────────────

_TIMER = r"\b(?:timers?|countdowns?)\b"
_INCREASE_VERBS = r"add|put|give|stick"
_DECREASE_VERBS = r"remove|take|subtract|knock|cut|shave"
# What may stand between "to/from" and the timer word: a determiner, a name, a length - never another clause
# ("put the pizza on and set a timer" is a new timer, not a change to one).
_TARGET = rf"(?P<tgt>(?:(?!\b(?:and|then|set|start|make|create)\b)[^,;])*?{_TIMER}.*)$"
# "add 5 minutes to the timer" - the amount comes first, the timer is the object of to/on/off/from.
_AMOUNT_FIRST = (
    (re.compile(rf"\b(?:{_INCREASE_VERBS})\b(?P<amt>.+?)\b(?:to|on|onto)\b{_TARGET}"), "increase"),
    (re.compile(rf"\b(?:{_DECREASE_VERBS})\b(?:\s+off\b)?(?P<amt>.+?)\b(?:off(?:\s+of)?|from)\b{_TARGET}"), "decrease"),
)
# "increase the timer by 5 minutes" - the timer first, the amount after "by".
_TIMER_FIRST = (
    (re.compile(rf"\b(?:increase|extend|lengthen|raise)\b(?P<tgt>.*?{_TIMER}.*?)\bby\b(?P<amt>.+)$"), "increase"),
    (re.compile(rf"\b(?:decrease|reduce|shorten|lower|cut)\b(?P<tgt>.*?{_TIMER}.*?)\bby\b(?P<amt>.+)$"), "decrease"),
)
# "make the timer 5 minutes longer", "another 5 minutes on the timer", "5 more minutes on the timer".
_LONGER_SHORTER = re.compile(rf"\bmake\b(?P<tgt>.*?{_TIMER})(?P<amt>.*?)\b(?P<dir>longer|shorter)\b")
_MORE_ON = re.compile(rf"^(?!\s*(?:is|are|how|what|does|do|can|will)\b)(?P<amt>(?:.*?\b)?(?:another|an?\s+extra|more)\b.*?)\b(?:on|to)\b(?P<tgt>.*{_TIMER}.*)$")
# An amount-ish phrase: a number, a unit, or a word that only ever means "some time".
_AMOUNTISH_RE = re.compile(rf"\b(?:\d+|{NUM}|{UNIT}|time|another|more|extra|few|couple|bit|little|half|quarter)\b")
_DETERMINERS = r"(?:the|my|our|your|a|an|that|this)"
_NOT_A_NAME = frozenset({"current", "running", "other", "first", "last", "only", "existing", "active", "same",
                         "second", "third", "fourth", "newest", "oldest", "latest", "earlier", "later", "new", "old",
                         "longer", "shorter", "one", "ones",
                         "all", "every", "both", "these", "those", "of"})
# "10 MORE minutes", "an EXTRA minute", "ANOTHER 5 minutes": amount words that are not part of the number.
_AMOUNT_NOISE_RE = re.compile(r"\b(?:more|extra|another|additional)\b")


def _amount_seconds(amt: str) -> int:
    """Seconds in an amount phrase: "another minute" is a minute, "5 more minutes" is 5 minutes."""
    words = re.sub(r"\banother\b", "a", amt)
    return parse_duration_seconds(" ".join(_AMOUNT_NOISE_RE.sub(" ", words).split()))


@dataclass(frozen=True)
class TimerTarget:
    """Which running timer a command means: by name and/or by the length it was set for; both empty = the only one."""

    label: str = ""
    start_seconds: int = 0


@dataclass(frozen=True)
class TimerAdjust:
    direction: str  # "increase" | "decrease" | "set" (seconds = the new time LEFT)
    seconds: int  # 0 = a change with no amount the words give ("add some time to the timer"): ask, never guess
    target: TimerTarget


def _strip_durations(words: str) -> str:
    rest = words
    for pattern, _kind in _FRACTIONS:
        rest = pattern.sub(" ", rest)
    rest = _DURATION_RE.sub(" ", rest)
    return " ".join(rest.split())


def timer_target(phrase: str) -> TimerTarget:
    """Read "the pizza timer" / "timer named pizza" / "the 5 minute timer" / "my 10 minute pasta timer" / "timer for
    1 hour" / "the timer for the pasta" / "timer in the kitchen" into a :class:`TimerTarget`. A name AND a length are
    both kept (both must match). A room ("in the kitchen") names no timer: Zoe's timers have no room."""
    p = " ".join((phrase or "").lower().split())
    m = re.search(r"\b(?:named|called)\s+(?:the\s+)?(?P<l>.+?)\s*$", p)
    if m:
        return TimerTarget(label=m.group("l").strip(" .!?"))
    m = re.search(rf"{_TIMER}\s+for\s+(?:the\s+|my\s+)?(?P<d>.+?)\s*$", p)
    if m:
        secs = parse_duration_seconds(m.group("d"))
        if secs:
            return TimerTarget(start_seconds=secs)
        return TimerTarget(label=m.group("d").strip(" .!?"))
    m = re.search(rf"(?P<pre>[a-z0-9' .-]*?)\s*{_TIMER}", p)
    words = (m.group("pre") if m else "").split()
    # The timer's own words follow the LAST determiner ("put the pizza timer" -> "pizza"); with no determiner the
    # whole run is the name ("pizza timer"). Ordinal / state adjectives name no timer.
    dets = [i for i, w in enumerate(words) if re.fullmatch(_DETERMINERS, w)]
    if dets:
        words = words[dets[-1] + 1:]
    pre = " ".join(w for w in words if w not in _NOT_A_NAME)
    if not pre:
        return TimerTarget()
    secs = parse_duration_seconds(pre)
    label = _strip_durations(pre) if secs else pre
    label = " ".join(w for w in label.split() if w not in ("minute", "minutes", "hour", "hours", "second", "seconds"))
    return TimerTarget(label=label, start_seconds=secs)


def timer_adjust(text: str) -> Optional[TimerAdjust]:
    """A change of length to a running timer, or None. ``seconds`` is 0 when the words say "change it" but give no
    amount the parser can read ("add a few minutes to the timer"): the caller asks, and never starts a new timer."""
    t = " ".join((text or "").lower().split())
    if not re.search(_TIMER, t):
        return None
    for patterns in (_AMOUNT_FIRST, _TIMER_FIRST):
        for pattern, direction in patterns:
            m = pattern.search(t)
            if not m:
                continue
            amt = m.group("amt")
            secs = _amount_seconds(amt)
            if secs <= 0 and not _AMOUNTISH_RE.search(amt):
                continue  # "put the kettle on ... timer": not an amount at all
            return TimerAdjust(direction, max(0, secs), timer_target(m.group("tgt")))
    m = _LONGER_SHORTER.search(t)
    if m:
        secs = parse_duration_seconds(m.group("amt"))
        return TimerAdjust("increase" if m.group("dir") == "longer" else "decrease", secs, timer_target(m.group("tgt")))
    m = _MORE_ON.search(t)
    if m and not re.search(r"\b(?:set|start|create|new)\b", t):
        secs = _amount_seconds(m.group("amt"))
        return TimerAdjust("increase", secs, timer_target(m.group("tgt")))
    # "increase the timer to 10 minutes" / "reduce the pasta timer to 5 minutes": a NEW remaining time for a running
    # timer (direction "set"), never a second timer.
    m = re.search(rf"\b(?:increase|extend|lengthen|raise|decrease|reduce|shorten|lower|cut|change|adjust|reset)\b"
                  rf"(?P<tgt>.*?{_TIMER}.*?)\b(?:to|so\s+it\s+has)\b(?P<amt>.+)$", t)
    if m and _amount_seconds(m.group("amt")) > 0:
        return TimerAdjust("set", _amount_seconds(m.group("amt")), timer_target(m.group("tgt")))
    m = re.search(rf"\b(?P<dir>extend|lengthen|shorten)\b(?P<tgt>.*{_TIMER}.*)$", t)
    if m:
        return TimerAdjust("decrease" if m.group("dir") == "shorten" else "increase", 0, timer_target(m.group("tgt")))
    return None


_PAUSE_RE = re.compile(rf"\b(?:pause|freeze)\b.*{_TIMER}|{_TIMER}.*\b(?:pause|freeze|on\s+hold)\b")
_RESUME_RE = re.compile(rf"\b(?:resume|unpause|un-pause|continue|unfreeze)\b.*{_TIMER}|{_TIMER}.*\b(?:resume|unpause|continue)\b")


def timer_pause_resume(text: str) -> Optional[tuple[str, TimerTarget]]:
    """("pause"|"resume", target) for a pause/resume of a timer, else None."""
    t = " ".join((text or "").lower().split())
    for action, pattern in (("resume", _RESUME_RE), ("pause", _PAUSE_RE)):
        m = pattern.search(t)
        if m:
            tail = re.sub(r"^.*?\b(?:pause|freeze|resume|unpause|un-pause|continue|unfreeze)\b", "", t)
            return action, timer_target(tail or t)
    return None


# ── ALLOW-LISTED destructive shapes ─────────────────────────────────────────
# The default is inverted: a timer cancel / change or a list remove / tick-off ACTS only on one of the exact shapes
# below; any other wording around the verb or the object (an ordinal, "other", a subset, a quantifier with a
# qualifier, a negation, "except", a conjunction, an unknown word) gets a status read or a question, never a write.
# Every finding of the 2026-10-14 reviews was a phrasing nobody listed falling through to act.

_POLITE_LEAD_RE = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|so|um|uh|oh|well|zoe|zoey|please)\b[\s,.!?]*)*"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+|go\s+ahead\s+and\s+)?"
)
_POLITE_TAIL_RE = re.compile(r"(?:[\s,]+(?:please|for\s+me|thanks|thank\s+you|now|right\s+now|zoe))+\s*$")
#: words that change WHICH thing is meant - never part of a name in an allow-listed shape
MODIFIER_WORDS = frozenset({
    "other", "another", "first", "second", "third", "fourth", "fifth", "last", "next", "previous", "older", "newer",
    "oldest", "newest", "latest", "earlier", "later", "all", "every", "each", "both", "any", "some", "none", "no",
    "not", "never", "don't", "dont", "except", "but", "besides", "apart", "and", "or", "nor", "either", "neither",
    "also", "too", "rest", "remaining", "half", "few", "couple", "several", "many", "more", "less", "than", "longer",
    "shorter", "which", "that's", "whose", "if", "unless", "when", "until", "one", "ones", "same", "only", "just",
    "everything", "anything", "nothing", "whole", "entire", "these", "those", "them", "it", "they", "without", "with",
})
_ROOM = (
    r"(?:kitchen|bedroom|master\s+bedroom|guest\s+room|living\s+room|lounge|family\s+room|dining\s+room|office|study"
    r"|bathroom|laundry|garage|hallway|hall|entrance|entry|nursery|playroom|basement|attic|outside|garden|patio"
    r"|upstairs|downstairs|first\s+floor|second\s+floor|ground\s+floor|space|area|room|house|home|here)"
)
_TIMER_NAME = r"[a-z0-9'.-]+(?:\s+[a-z0-9'.-]+){0,2}"
_TIMER_DET = r"(?:the|my|our|that|this|your)"
_TIMER_OBJ = (
    rf"(?:{_TIMER_DET}\s+)?(?:(?P<pre>{_TIMER_NAME})\s+)?(?:timers?|countdowns?)"
    rf"(?:\s+(?:called|named|for)\s+(?:the\s+)?(?P<post>{_TIMER_NAME}))?"
    rf"(?:\s+(?:in|on)\s+(?:the\s+|my\s+|our\s+)?{_ROOM})?"
)
_CANCEL_VERB = r"(?:cancel|stop|clear|delete|dismiss|reset|turn\s+off|remove|kill|scrap|get\s+rid\s+of|end|switch\s+off)"
#: a cancel word anywhere in a timer utterance: the turn is destructive, so it acts only on an allow-listed shape
CANCEL_CUE = (
    r"(?:cancel|stop|clear|delete|dismiss|reset|turn\s+off|switch\s+off|remove|kill|scrap|get\s+rid\s+of"
    r"|end(?=\s+(?:the|my|that|this|all|every|both)\b)|(?:turn|switch)\s+(?:\S+\s+){0,4}?(?:timers?|countdowns?)\s+off)"
)
#: a change word anywhere in a timer utterance (not "another timer" / "a new timer": those are new timers), or an
#: add / take verb whose object comes BEFORE "to|on|off|from ... timer" ("add 5 minutes to both timers")
CHANGE_CUE = (
    r"(?:more(?!\s+timers?\b)|extra|another(?!\s+(?:timer|countdown|one)\b)|longer|shorter|bump|increase|extend"
    r"|lengthen|decrease|reduce|shorten|less|knock|subtract|shave"
    r"|(?:add|put|give|stick|take|remove|cut)\b(?:(?!\b(?:set|start|create|make|begin|run|new)\b|\ban?\s+timer\b).)*"
    r"\b(?:to|on|onto|off|from)\b(?:(?!\b(?:set|start|create|make|begin|run|new)\b|\ban?\s+timer\b).)*"
    r"\b(?:timers?|countdowns?))"
)
_AMOUNT_WORDS = frozenset(set(_ALL_WORDS) | {
    "and", "half", "quarter", "quarters", "of", "another", "extra", "more", "hour", "hours", "hr", "hrs", "minute",
    "minutes", "min", "mins", "second", "seconds", "sec", "secs",
})


def command_core(text: str) -> str:
    """The command without wake / politeness words and trailing punctuation, lower-cased ("Could you please cancel
    the timer for me?" -> "cancel the timer")."""
    t = " ".join((text or "").lower().replace("’", "'").split())
    t = re.sub(r"[.!?,;:]+$", "", t).strip()
    t = _POLITE_LEAD_RE.sub("", t, count=1)
    return _POLITE_TAIL_RE.sub("", t).strip()


def _plain_name(words: Optional[str]) -> bool:
    return not words or not any(w in MODIFIER_WORDS for w in words.split())


def _plain_amount(words: str) -> bool:
    toks = re.findall(r"[a-z]+|\d+(?:\.\d+)?", words)
    return bool(toks) and all(t in _AMOUNT_WORDS or re.fullmatch(r"\d+(?:\.\d+)?", t) for t in toks)


def _target_from(m: "re.Match[str]") -> Optional[TimerTarget]:
    if not (_plain_name(m.group("pre")) and _plain_name(m.group("post"))):
        return None
    phrase = " ".join(p for p in (m.group("pre"), "timer") if p)
    if m.group("post"):
        phrase += f" for {m.group('post')}"
    return timer_target(phrase)


_ALL_TIMERS_RE = re.compile(
    rf"^{_CANCEL_VERB}\s+(?P<q>all|every|both)(?:\s+of)?(?:\s+(?:the|my|our))?(?:\s+{_ROOM})?\s+(?:timers?|countdowns?)"
    rf"(?:\s+(?:in|on)\s+(?:the\s+|my\s+|our\s+)?{_ROOM})?$"
)
_ONE_TIMER_RES = (
    re.compile(rf"^{_CANCEL_VERB}\s+{_TIMER_OBJ}$"),
    re.compile(rf"^(?:turn|switch)\s+{_TIMER_OBJ}\s+off$"),
)


def allowed_timer_cancel(text: str) -> Optional[tuple[str, TimerTarget]]:
    """("all"|"both"|"one", target) when the cancel is one of the allow-listed shapes, else None."""
    t = command_core(text)
    m = _ALL_TIMERS_RE.match(t)
    if m:
        return ("both" if m.group("q") == "both" else "all"), TimerTarget()
    for pattern in _ONE_TIMER_RES:
        m = pattern.match(t)
        if m:
            target = _target_from(m)
            return ("one", target) if target is not None else None
    return None


_AMT = r"(?P<amt>[a-z0-9.\s-]+?)"
_ADJUST_RES: tuple[tuple["re.Pattern[str]", str], ...] = (
    (re.compile(rf"^(?:add|put|give|stick)\s+{_AMT}(?:\s+more)?\s+(?:to|on|onto)\s+{_TIMER_OBJ}$"), "increase"),
    (re.compile(rf"^(?:another\s+)?{_AMT}(?:\s+more)?\s+on\s+{_TIMER_OBJ}$"), "increase"),
    (re.compile(rf"^(?:take|remove|knock|cut|shave|subtract)\s+(?:off\s+)?{_AMT}\s+(?:off(?:\s+of)?|from)\s+{_TIMER_OBJ}$"),
     "decrease"),
    (re.compile(rf"^(?:increase|extend|lengthen|raise)\s+{_TIMER_OBJ}\s+by\s+{_AMT}$"), "increase"),
    (re.compile(rf"^(?:decrease|reduce|shorten|lower|cut)\s+{_TIMER_OBJ}\s+by\s+{_AMT}$"), "decrease"),
    (re.compile(rf"^(?:increase|extend|lengthen|raise|decrease|reduce|shorten|lower|cut|change|adjust|reset)\s+"
                rf"{_TIMER_OBJ}\s+to\s+{_AMT}$"), "set"),
    (re.compile(rf"^make\s+{_TIMER_OBJ}\s+{_AMT}\s+longer$"), "increase"),
    (re.compile(rf"^make\s+{_TIMER_OBJ}\s+{_AMT}\s+shorter$"), "decrease"),
)


def allowed_timer_adjust(text: str) -> Optional[TimerAdjust]:
    """A change to ONE timer in an allow-listed shape with a plain, parsable amount, else None."""
    t = command_core(text)
    for pattern, direction in _ADJUST_RES:
        m = pattern.match(t)
        if not m or not _plain_amount(m.group("amt")):
            continue
        secs = _amount_seconds(m.group("amt"))
        target = _target_from(m)
        if secs > 0 and target is not None:
            return TimerAdjust(direction, secs, target)
    return None


#: words that make a list ITEM mean something other than one item ("all but milk", "the second item", "everything")
_LIST_ITEM_MODIFIERS = frozenset({
    "other", "another", "second", "third", "fourth", "fifth", "all", "every", "each", "both", "any", "some", "none",
    "not", "never", "don't", "dont", "except", "but", "besides", "apart", "either", "neither", "rest", "remaining",
    "everything", "anything", "nothing", "whole", "entire", "these", "those", "them", "it", "they", "that", "this",
    "one", "ones",
})


def plain_list_item(item: str) -> bool:
    """True when ``item`` names ONE thing (a conjunction is allowed: "salt and pepper" may be one item - the remove
    resolver then needs an EXACT match), never a subset, an ordinal or a pointer."""
    words = re.findall(r"[a-z0-9'-]+", (item or "").lower())
    return bool(words) and len(words) <= 6 and not any(w in _LIST_ITEM_MODIFIERS for w in words)


# ── Questions and statements that only MENTION a write ──────────────────────

_LEAD_IN = r"^\s*(?:(?:hey|hi|ok|okay|so|um|uh|oh|well|zoe|zoey)\b[\s,.!?]*)*"
# "should I add 5 minutes to the timer?", "why did you cancel the timer?", "I was going to remove milk from my list",
# "would you like to complete milk on my list": the words of a write, but no request to do it.
_ASKING_RE = re.compile(
    _LEAD_IN + r"(?:should|shall|why|did|does|was|were|has|had|what\s+if|how\s+(?:do|did|does|would|can)"
    r"|do\s+(?:i|we|you|they)|have\s+(?:i|we|you|they)|would\s+you\s+(?:like|want|mind)|do\s+you\s+(?:want|think)"
    r"|i\s+(?:was|were|wonder|think|thought|already|just|have|had|did|might|may)|we\s+(?:were|already|just|have|had))\b",
    re.IGNORECASE,
)
# A permission question about a DESTRUCTIVE change ("can I remove milk from my list?") is not a request to delete.
_ASKING_PERMISSION_RE = re.compile(_LEAD_IN + r"(?:can|could|may)\s+(?:i|we)\b", re.IGNORECASE)


def asks_or_mentions(text: str, *, destructive: bool = False) -> bool:
    """True when ``text`` is a question or a statement ABOUT a write rather than a request for one. ``destructive``
    (a delete / tick-off / timer change) also counts "can I ..." as a question."""
    t = (text or "").strip()
    if _ASKING_RE.match(t):
        return True
    return destructive and (_ASKING_PERMISSION_RE.match(t) is not None or _NEGATED_RE.search(t) is not None)


# "don't cancel the timer", "do not remove milk from the list": a delete that is explicitly NOT wanted.
_NEGATED_RE = re.compile(r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|not\s+to)\b", re.IGNORECASE)


# ── Not a device command ─────────────────────────────────────────────────────
# A switch verb anywhere after a negation, or a report of a switch ("don't turn the heater on", "I turned the heater off").
# The first three alternatives are main's ``skybridge_service._NEGATED_OR_REPORTED_SWITCH_RE`` EXACTLY; the rest extend it, in
# the same anywhere-in-the-sentence style, with what it missed (2026-12-21):
#  * "shut" and the "-ing" form after a negation ("don't shut the air con off", "stop turning the lights off");
#  * an utterance that OPENS with a negation and then a device and its on / off, no verb ("don't air con off"; not "never
#    mind", not "do not": at the opening only, so "turn the do not disturb light on" and "do not disturb light on" stay
#    commands, as on main);
#  * a report with no "turned": "I already shut / put ...", "I had the lights on", "he used to turn ...";
#  * a question about what was done: "did you turn off ...", "why did you ...", "did you leave the lights on".
# Limitation kept from main: a device whose NAME holds such words ("turn on the do not turn light") is refused too.
_SWITCH_NEGATED_OR_REPORTED_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|didn'?t|won'?t|no\s+need\s+to|stop)\s+(?:\w+\s+){0,2}?(?:turn|switch|flip|put|dim|brighten)\b"
    r"|\b(?:i|we|you|he|she|they|someone|somebody|who|nobody)\s+(?:(?:just|already|have|had|'ve)\s+)*(?:turned|switched|flipped)\b"
    r"|\b(?:i|we)'ve\s+(?:(?:just|already)\s+)*(?:turned|switched|flipped)\b"
    r"|\b(?:don'?t|dont|do\s+not|never|didn'?t|won'?t|no\s+need\s+to|stop)\s+(?:\w+\s+){0,2}?(?:shut|turning|switching|flipping|putting|shutting)\b"
    r"|^\s*(?:(?:please|no|oh|ok|okay|zoe)[,\s]+)*(?:don'?t|dont|never(?!\s+mind))\s+(?:(?:the|my|our)\s+)?(?:[a-z'-]+\s+){1,3}?(?:on|off)\b"
    r"|\b(?:i|we|you|he|she|they|someone|somebody)\s+(?:just|already)\s+(?:(?:just|already)\s+)*(?:shut|put|had|left|turned|switched)\b"
    r"|\b(?:i|we|he|she|they|someone|somebody)\s+had\s+(?:the|my|our)\b"
    r"|\b(?:i|we|you|he|she|they|someone|somebody)\s+used\s+to\s+(?:turn|switch|flip|put|shut)\b"
    r"|\b(?:did|didn'?t)\s+(?:you|i|we|he|she|they|someone|anyone)\s+(?:\w+\s+){0,1}?(?:turn|switch|flip|put|shut|leave)\b")


def switch_refused(text: str) -> bool:
    """Is ``text`` NOT a device switch command, whatever on / off words it holds? The ONE check every switch / toggle pattern
    of both matchers asks (``skybridge_service._classify_smart_home``, ``intent_router.detect_intent``): a negated or reported
    switch, or a question about one, anywhere in the sentence (main's rule, extended above). Pure."""
    t = (text or "").lower().replace("\u2019", "'")
    return _SWITCH_NEGATED_OR_REPORTED_RE.search(t) is not None


# ── Delayed commands ─────────────────────────────────────────────────────────

_AMOUNT_WORD = (
    r"(?:three\s+quarters\s+of\s+an?|(?:a\s+)?quarter\s+of\s+an?|a\s+quarter|"
    rf"{NUM}|half\s+an?|a\s+half|a\s+few|few|a\s+couple(?:\s+of)?|couple(?:\s+of)?)"
)
# BOUNDED repetition: an unbounded "(word[\s-]+)+" over overlapping alternatives ("twenty five" / "twenty") is
# exponential on a looping transcript.
_AMOUNT = rf"(?:another\s+|an?\s+extra\s+)?{_AMOUNT_WORD}(?:[\s-]+{_AMOUNT_WORD}){{0,3}}[\s-]+(?:and\s+a\s+half\s+)?(?:{UNIT})"
_HOUR_WORD = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|noon|midnight)"
_CLOCK = r"\d{1,2}(?::\d{2})?\s*(?:a\.?\s?m\.?|p\.?\s?m\.?|o'?\s?clock)|\d{1,2}:\d{2}|noon|midnight"
# Strict: an explicit wait or clock time ("in 5 minutes", "after an hour", "at 10pm"). NOT "for 20 minutes": that is
# a command for NOW (play white noise for 8 hours), it just lasts.
_DELAY_STRICT_RE = re.compile(
    rf"\bin\s+(?:{_AMOUNT}|half\s+an?\s+hour)\b"
    rf"|\bafter\s+(?:{_AMOUNT})\b"
    rf"|\b(?:at|by|until|till)\s+(?:{_CLOCK})(?!\s*(?:%|percent|per\s*cent))\b"
    rf"|\bat\s+\d{{1,2}}\s*$"
    # spoken clock times ("at seven", "at seven thirty", "at half past six", "at quarter to nine", "at ten pm")
    rf"|\bat\s+(?:half\s+past|(?:a\s+)?quarter\s+(?:past|to)|\w+\s+(?:past|to))\s+{_HOUR_WORD}\b"
    rf"|\bat\s+{_HOUR_WORD}(?:\s+(?:o'?\s?clock|thirty|fifteen|forty[\s-]five|oh\s+\w+|twenty(?:[\s-]\w+)?|ten|five))?"
    r"(?:\s*(?:a\.?\s?m\.?|p\.?\s?m\.?|in\s+the\s+(?:morning|evening|afternoon)|tonight))?\s*$"
    rf"|\bat\s+{_HOUR_WORD}(?:\s+\w+)?\s*(?:a\.?\s?m\.?|p\.?\s?m\.?|o'?\s?clock)\b"
)
# ANY time cue anywhere in a device command means "not now" (the default is inverted: an unrecognised time phrase must
# never run the command). Only a word that LOOKS like a time but plainly is not one is let through: "at one end of the
# room", "the morning room", "if you can".
_TIME_CUE_RE = re.compile(
    rf"\b(?:at|by|before|until|till|after|from)\s+(?:\d(?!\d*\s*(?:%|percent|per\s*cent))|half\s+past|(?:a\s+)?quarter\s+(?:past|to)"
    rf"|{_HOUR_WORD}\b(?!\s+(?:end|side|of|point|corner|another|more|time|light|lamp|room|door|window))"
    r"|dawn|dusk|sunset|sunrise|sundown|bedtime|night|dinner|lunch|breakfast|the\s+(?:end|top)\s+of)"
    rf"|\b(?:in|after|within)\s+(?:{_AMOUNT}|half\s+an?\s+hour|a\s+(?:bit|while|minute|moment|sec(?:ond)?)|an?\s+(?:hour|minute))\b"
    r"|\b(?:tonight|tomorrow|later|overnight|o'?\s?clock|noon|midnight)\b"
    r"|\bthis\s+(?:evening|afternoon|morning|weekend)\b|\bin\s+the\s+(?:morning|evening|afternoon|night)\b(?!\s+room)"
    r"|\d\s*(?:a\.?\s?m\b\.?|p\.?\s?m\b\.?)|\b\d{1,2}:\d{2}\b|\b(?:half\s+past|quarter\s+(?:to|past))\b"
    r"|\b(?:when|once|whenever|as\s+soon\s+as)\b(?!\s+(?:you\s+(?:can|could|get|like|want)|possible)\b)"
    r"|\b(?:every|each)\s+(?:day|night|morning|evening|hour|minute|weekday|week|\w+day)\b"
    r"|\bif\s+(?!you\s+(?:can|could|would|please|want|like|don'?t|do|are|have)\b)(?:i|we|it|the|someone|everyone|they|he|she)\b"
    r"|\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b"
)


#: What both fast paths say to a command for later: there is no scheduler for device commands yet, so nothing runs now
#: and nothing is queued. Honest, and never "Done" (running it now was the bug).
DELAYED_COMMAND_REPLY = "I can't schedule that for later yet, so I haven't changed anything. Ask me again when you want it done."


# A sign-off / pleasantry clause AFTER the command ("…, see you tomorrow", "… and good night", "…, catch you later")
# carries a time word that does not modify the command. It is a separate clause (after a comma / full stop / "and" /
# "then") and opens with a fixed pleasantry; one that points back at the command ("…, do it tomorrow") is not one.
_PLEASANTRY = (
    r"(?:see\s+(?:you|ya)|talk\s+(?:to\s+(?:you|ya)\s+)?|speak\s+(?:to\s+you\s+)?|catch\s+(?:you|ya)|chat\s+"
    r"|good\s*night|good\s+morning|good\s+evening|night\s+night|nighty\s+night|nite|sleep\s+(?:well|tight)"
    r"|sweet\s+dreams|have\s+a\s+(?:good|great|nice|lovely|wonderful)\s+\w+|enjoy\s+your\s+\w+|bye(?:\s+bye)?"
    r"|goodbye|cheers|thanks|thank\s+you|ta|love\s+you)"
)
_TRAILING_PLEASANTRY_RE = re.compile(
    rf"(?:\s*[,;.!?]+\s*|\s+(?:and|then)\s+)(?:zoe[\s,]+)?{_PLEASANTRY}\b(?![^,;.!?]*\b(?:it|that|them|do)\b)[^,;.!?]*$"
)


def _without_trailing_pleasantries(t: str) -> str:
    """``t`` minus every pleasantry clause at its END ("turn off the lights, see you tomorrow" -> "turn off the
    lights"); the command itself is never cut."""
    while True:
        m = _TRAILING_PLEASANTRY_RE.search(t)
        if not m or m.start() == 0:
            return t
        t = t[:m.start()].rstrip(" ,;.!?")


def delayed_command(text: str, *, strict: bool = False) -> bool:
    """True when a device / playback command carries a time cue that MODIFIES it (it is for later, or on a
    condition), so it must not run now. A trailing sign-off ("…, see you tomorrow", "… good night") is not one.
    ``strict`` (music PLAY: a title may say "tonight") counts only an explicit wait or clock time."""
    t = " ".join((text or "").lower().replace("’", "'").split())
    t = _without_trailing_pleasantries(t)
    if _DELAY_STRICT_RE.search(t):
        return True
    return not strict and _TIME_CUE_RE.search(t) is not None


# ── Named domains ─────────────────────────────────────────────────────────────────────────────────────────────────────
# The NOUN a request names is the strongest evidence of its domain. Live 2026-11-03: "Do I have anything on my calendar
# today?" (heard as "... calendar to say?") - the router chose lists, vetoed the calendar read, and the lists expert read the
# shopping list aloud. Keys are the router's class names. Nouns only: "list my reminders" uses "list" as a verb and "remind
# me" names no reminder, so a bare verb never names a domain.
_NAMED_DOMAIN_RES = {
    "calendar": re.compile(r"\b(?:calendars?|diary|diaries|agenda)\b|\b(?:my|the|our)\s+schedule\b", re.IGNORECASE),
    "lists": re.compile(
        r"\b(?:shopping|grocery|to[- ]?do|todo|packing|task|bucket|work|personal|my|the|our|your|a|that|this)\s+lists?\b"
        r"|\blists\b", re.IGNORECASE),
    "reminders": re.compile(r"\breminders?\b", re.IGNORECASE),
    "timers": re.compile(r"\btimers?\b", re.IGNORECASE),
    "alarms": re.compile(r"\balarms?\b", re.IGNORECASE),
}


def named_domains(text: str) -> frozenset:
    """The router domains whose NOUN the words name ("calendar", "shopping list", "reminders", "timer", "alarm"). Pure."""
    return frozenset(d for d, rx in _NAMED_DOMAIN_RES.items() if rx.search(text or ""))


def named_domain_overrides(text: str, own: frozenset, router_domain: str) -> bool:
    """True when the words NAME a domain of ``own`` (an intent's compatible router classes) and nothing else, while the router
    chose a DIFFERENT record domain (one with a noun of its own, none of which was said): the named noun outranks the router's
    guess. Kept with the router: a chat verdict; memory / people (a statement ABOUT the calendar - "remember that my calendar is
    busy on Fridays" - is a memory, whatever noun it mentions); words naming the router's domain or a third one too."""
    named = named_domains(text)
    return bool(named) and named <= own and router_domain not in own and router_domain in _NAMED_DOMAIN_RES


# ── Calendar READ asks ────────────────────────────────────────────────────────────────────────────────────────────────
# "what's on my calendar", "do I have anything on tomorrow", "what am I doing friday", "can you see my calendar": a request to
# HEAR the calendar. One reader for the three places that need it (intent_router's calendar_show, expert_dispatch's calendar
# plan, skybridge's loose calendar keyword), so they cannot disagree about which words are a calendar question. A COMPLAINT
# or statement about the calendar ("that's not my calendar", "why couldn't you see my calendar") and a question about TV
# ("what's on tv") are not reads. Pure.
_WEEKDAYS_RE = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_CAL_PERIOD = (
    rf"(?:today|tonight|tomorrow|this\s+(?:morning|afternoon|evening|week|weekend|month)|next\s+week|the\s+(?:week|weekend)"
    rf"|the\s+next\s+few\s+days|(?:on\s+|next\s+|this\s+)?{_WEEKDAYS_RE})"
)
_CAL_NOUN = r"(?:calendar|schedule|diary|agenda)"
_CAL_FILLER_LEAD = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay|so|um|uh|oh|well|zoe|zoey|please)\b[\s,.!?]*)*"
    r"(?:(?:could|would|will)\s+you\s+(?:please\s+)?|can\s+you\s+(?:please\s+)?|i\s+(?:want|need)\s+(?:you\s+)?to\s+|i'?d\s+like\s+to\s+)?",
    re.IGNORECASE,
)
# Not a request: a complaint / past-tense remark / a statement by the speaker.
_CAL_NOT_A_READ = re.compile(
    r"^(?:that|this|it)(?:'s|\s+is|\s+was)?\s+(?:not|isn'?t|wasn'?t)\b"
    r"|^(?:how\s+come|why)\b"
    r"|\b(?:couldn'?t|didn'?t|wouldn'?t|wasn'?t|weren'?t|hasn'?t|haven'?t|can'?t|won'?t)\b"
    r"|\b(?:wrong|broken|mess|messy|outdated|out\s+of\s+date)\b|\bwhat\s+happened\b"
    r"|^(?:my|the|our)\s+(?:calendar|schedule|diary|agenda)\s+(?:is|looks|seems|has|was|keeps)\b",
    re.IGNORECASE,
)
# A statement by the speaker ("I have a meeting tomorrow"): reported, not asked.
_CAL_STATEMENT = re.compile(r"^(?:i|i'?m|i'?ve|i'?ll|we|we'?re|we'?ve|you|you'?re|you'?ve|they|he|she)\b", re.IGNORECASE)
_CAL_DEFINITION = re.compile(r"^(?:what|whats)(?:'s|\s+is|\s+are)?\s+(?:a|an|the\s+(?:meaning|definition|point))\b", re.IGNORECASE)
_CAL_READ_FRAME = re.compile(
    r"^(?:what(?:'s|s|\s+is|\s+are|\s+was)?|whats|which|do\s+(?:i|we)|have\s+(?:i|we)|am\s+i|are\s+we|is\s+there|are\s+there|"
    r"is\s+my|are\s+my|how(?:'s|\s+is)\s+my|anything|any|show|check|see|read|tell|pull|open|look|let\s+me\s+see|give\s+me|"
    r"is\s+(?:the|our)|are\s+(?:the|our))\b",
    re.IGNORECASE,
)
# Plans frames that need a PERIOD ("what's on" alone could be the TV).
_CAL_DAY_FRAME = re.compile(
    r"^(?:what(?:'s|s|\s+is)\s+(?:on|happening|going\s+on|coming\s+up|planned|scheduled|the\s+plan)"
    r"|what\s+(?:do|have)\s+(?:i|we)\s+(?:got|have)(?:\s+(?:on|planned|scheduled|coming\s+up))?"
    r"|(?:do|have)\s+(?:i|we)\s+(?:got\s+|have\s+)?(?:anything|something|much|any\s+plans?|plans?)(?:\s+(?:on|planned|scheduled|for))?"
    r"|(?:is\s+there|are\s+there)\s+(?:anything|something)(?:\s+(?:on|planned|scheduled|for))?"
    r"|anything(?:\s+(?:on|planned|scheduled|for))?"
    r"|what\s+(?:am|are)\s+(?:i|we)\s+doing|(?:am|are)\s+(?:i|we)\s+(?:free|busy|doing\s+anything|booked)"
    r"|how(?:'s|\s+is)\s+(?:my|our)\s+(?:day|week|weekend)|what(?:'s|s|\s+is)\s+(?:my|our)\s+(?:day|week|weekend)"
    r"|how\s+busy\s+(?:am|are)\s+(?:i|we))\b",
    re.IGNORECASE,
)
# Frames that name appointments / events / meetings outright: no date needed.
_CAL_PLAN_NOUN_FRAME = re.compile(
    r"^(?:what\s+(?:appointments?|events?|meetings?|plans?)\s+(?:do|have)\s+(?:i|we)\b"
    r"|(?:do|have)\s+(?:i|we)\s+(?:got\s+|have\s+)?(?:any\s+)?(?:appointments?|meetings?|events?)\b"
    r"|(?:any|are\s+there\s+any|is\s+there\s+an?)\s+(?:appointments?|meetings?|events?)\b)",
    re.IGNORECASE,
)
_CAL_REST_WORDS = frozenset({
    "on", "for", "in", "at", "my", "our", "the", "this", "next", "like", "look", "looks", "planned", "scheduled", "coming", "up",
    "evening", "morning", "afternoon", "night", "a", "free", "busy", "booked", "anything", "to", "do", "and", "week", "weekend",
    "day", "got", "have", "plans", "today", "tomorrow", "tonight", "o", "clock", "all", "then", "happening",
})
_CAL_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
# "12 november", "november 12th", "the 13th", "13/11", "2026-11-13": a date the qualifier words cannot represent.
_CAL_EXPLICIT_DATE = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_CAL_MONTHS}\b|\b{_CAL_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    r"|\bthe\s+\d{1,2}(?:st|nd|rd|th)\b|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b",
    re.IGNORECASE,
)
# "next month", "last week", "this year", "in 2 weeks": relative periods calendar_qualifier has no word for - declined, not read as today.
_CAL_UNSUPPORTED_PERIOD = re.compile(
    r"\b(?:(?:next|last|previous|following)\s+(?:month|year|weekend)|this\s+year|(?:the\s+)?(?:week|month)\s+after\s+next"
    r"|in\s+(?:a|an|\d+|one|two|three|four|five|six)\s+(?:days?|weeks?|months?|years?)|(?:in\s+)?the\s+(?:next|coming)\s+month)\b",
    re.IGNORECASE,
)
_CAL_WEEK_LIKE = re.compile(r"\b(?:my|our)\s+(?:day|week|weekend)\b", re.IGNORECASE)
_CAL_NOT_TV = re.compile(
    r"\bon\s+(?:the\s+)?(?:tv|telly|television|netflix|youtube|stan|disney|prime|foxtel|radio|channel\s*\d*|screen|speaker|stereo"
    r"|music|spotify|news|sky|abc)\b",
    re.IGNORECASE,
)


def calendar_not_a_read(text: str) -> bool:
    """True when words that mention the calendar are a complaint ("that's not my calendar", "why couldn't you see my calendar"),
    a definition ("what is a schedule") or a media question ("what's on tv") - never a request to read it out. The loose
    keyword readers use this alone, since they accept a statement-shaped read when STT drops the wh-word. Pure."""
    raw = re.sub(r"[.!?,;:]+$", "", (text or "").strip().lower())
    t = _CAL_FILLER_LEAD.sub("", re.sub(r"\s+", " ", raw), count=1).strip()
    return bool(_CAL_NOT_A_READ.search(t) or _CAL_DEFINITION.match(t) or _CAL_NOT_TV.search(t))


def calendar_qualifier(text: str) -> str:
    """The date scope a calendar question names, in the words ``intent_router._execute_calendar_show_direct`` reads: "today",
    "tomorrow", "this week", "next week", "this weekend", "this month", a weekday name, or "" (none named). Pure."""
    low = (text or "").lower()
    if "tomorrow" in low:
        return "tomorrow"
    if re.search(r"\bnext\s+week\b", low):
        return "next week"
    if re.search(r"\bweekend\b", low):
        return "this weekend"
    if re.search(r"\bthis\s+month\b", low):
        return "this month"
    if re.search(r"\b(?:this|the)\s+week\b|\bnext\s+few\s+days\b|\bmy\s+week\b|\bour\s+week\b", low):
        return "this week"
    day = re.search(rf"\b{_WEEKDAYS_RE}\b", low)
    if day:
        return day.group(0)
    if re.search(r"\b(?:today|tonight|this\s+(?:morning|afternoon|evening))\b", low):
        return "today"
    return ""


def calendar_read_ask(text: str) -> Optional[str]:
    """The qualifier ("" = none named) when ``text`` asks to HEAR the calendar, else None.

    Two shapes: a read frame naming the calendar noun ("what's on my calendar", "is there anything on the schedule", "can you
    see my calendar"), or a plans frame with a date ("do I have anything on tomorrow", "what am I doing friday", "am I free
    this weekend", "what's my week like"). Never: a complaint or statement ("that's not my calendar", "why couldn't you see my
    calendar"), a definition ("what is a schedule"), a media question ("what's on tv"), or a bare "what's on" with no date."""
    raw = re.sub(r"[.!?,;:]+$", "", (text or "").strip().lower())
    raw = re.sub(r"\s+", " ", raw)
    if not raw:
        return None
    t = _CAL_FILLER_LEAD.sub("", raw, count=1).strip()
    if not t or _CAL_STATEMENT.match(t) or calendar_not_a_read(raw) or _CAL_EXPLICIT_DATE.search(t) or _CAL_UNSUPPORTED_PERIOD.search(t):
        return None  # an explicit calendar date cannot ride a qualifier word: decline rather than read the wrong day
    if re.match(r"^what(?:'s|s|\s+is)\s+(?:coming\s+up|on|left)(?:\s+for\s+me)?\s+today$", t):
        return None  # the daily briefing owns this exact phrase (intent_router), not a calendar read
    has_noun = re.search(rf"\b{_CAL_NOUN}\b", t) is not None
    if has_noun and _CAL_READ_FRAME.match(t):
        return calendar_qualifier(t)
    if _CAL_PLAN_NOUN_FRAME.match(t):
        return calendar_qualifier(t)
    frame = _CAL_DAY_FRAME.match(t)
    if frame:
        has_period = re.search(rf"\b{_CAL_PERIOD}\b", t) is not None
        # What follows the frame must be only date / filler words: "anything I should know about the weather today" is a
        # weather question that happens to carry a date, not a calendar read.
        rest = re.sub(rf"\b{_CAL_PERIOD}\b", " ", t[frame.end():])
        if any(w not in _CAL_REST_WORDS for w in re.findall(r"[a-z']+", rest)):
            return None
        if has_period or _CAL_WEEK_LIKE.search(t):
            # "what's on tonight" with no possessive / noun is as likely the TV as the calendar: left to the brain.
            if re.match(r"^what(?:'s|s|\s+is)\s+on\s+(?:tonight|this\s+(?:evening|afternoon))$", t):
                return None
            return calendar_qualifier(t)
    return None
