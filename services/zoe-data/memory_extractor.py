"""Unified conversational memory extraction for Zoe.

This module turns user utterances into structured memory candidates and can
persist them through MemoryService. It is intentionally lightweight:
- regex/template extraction (no model call)
- conservative skip rules to avoid noisy writes
- idempotent ingest via MemoryService
"""

from __future__ import annotations

import memory_actor
import asyncio
import hashlib
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

import own_words as _own_words

logger = logging.getLogger(__name__)


def _record_quality_reject(source: str, reason: str, text: str) -> None:
    """Log + count a write-quality reject so dropped candidates are auditable."""
    try:
        from memory_reject_ledger import record_reject
        record_reject(source, reason)   # the ONE place that counts it: durable hourly COUNT (no text)
        # + zoe_memory_quality_reject_count (do not .inc() it again here)
    except Exception:
        pass
    from log_redaction import utterance_tag  # the log is outside the forget cascade: tag, never the words
    logger.info("MEMORY_QUALITY_REJECT source=%s reason=%s %s", source, reason, utterance_tag(text or ""))


@dataclass(frozen=True)
class MemoryCandidate:
    text: str
    memory_type: str = "fact"
    title: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[str] = None
    confidence: float = 0.72
    source_excerpt: str = ""


_SKIP_PREFIXES = (
    "what is",
    "what are",
    "how do",
    "how does",
    "explain",
    "tell me about",
    "what time",
    "what day",
    "what date",
    "hello",
    "hi",
    "hey",
    "thanks",
    "thank you",
)


# Head nouns that are unambiguously an occupation. Deliberately NOT generic nouns
# (man, woman, person, fan, owl, believer, ...): "I am a man of faith" is not a job.
_OCCUPATIONS = (
    r"nurse|doctor|physician|surgeon|dentist|teacher|lecturer|professor|tutor|carpenter|plumber|electrician|"
    r"builder|mechanic|welder|painter|plasterer|bricklayer|engineer|developer|programmer|designer|architect|"
    r"accountant|bookkeeper|lawyer|solicitor|barrister|paralegal|chef|cook|baker|barista|bartender|waiter|waitress|"
    r"farmer|gardener|fisherman|driver|pilot|paramedic|firefighter|police\s+officer|soldier|pharmacist|"
    r"physiotherapist|psychologist|therapist|vet|veterinarian|scientist|researcher|journalist|writer|photographer|"
    r"musician|electrician|cleaner|cashier|receptionist|secretary|manager|consultant|analyst|sales\s*(?:man|woman|person)|"
    r"retail\s+worker|student|labourer|laborer|florist|hairdresser|barber|tailor|butcher|pastor|priest|minister"
)

# Gerunds that ARE an occupation activity ("my job is teaching"). Emotion / evaluation gerunds
# ("making me miserable", "killing me") are deliberately absent.
_WORK_GERUNDS = (
    r"teaching|nursing|driving|plumbing|carpentry|building|cooking|baking|farming|gardening|painting|welding|"
    r"cleaning|accounting|bookkeeping|programming|coding|designing|engineering|writing|photography|"
    r"selling|serving|tutoring|lecturing|banking|fishing|mechanics|electrical\s+work|"
    r"(?:software\s+)?development|looking\s+after\s+\w+|caring\s+for\s+\w+"
)
# Bounded contextual tail after a recognised occupation ("a nurse at the hospital"); never captured.
_JOB_SUFFIX = r"(?:\s+(?:at|in|for|with|working|based)\b(?:\s+[\w'-]+){0,6})?"
_JOB_END = r"(?:\s*[.,;!?]|$)"

_TEMPLATE_PATTERNS: list[tuple[str, str, float]] = [
    # Explicit memory commands
    (r"(?:please\s+)?remember\s+(?:that\s+|this\s+)?(.{5,280})", "User asked me to remember: {0}", 0.95),
    (r"don'?t\s+forget\s+(?:that\s+)?(.{5,220})", "Important note: {0}", 0.9),

    # Preferences
    (r"i\s+(?:prefer|like|love|enjoy)\s+(.{3,120})", "Preference: user likes {0}", 0.78),
    (r"i\s+(?:don'?t\s+like|dislike|hate)\s+(.{3,120})", "Preference: user dislikes {0}", 0.78),
    (r"my\s+favou?rite\s+(?:\w+\s+)?is\s+(.{2,90})", "Favourite: {0}", 0.8),

    # Location / employer / origin
    (r"i\s+live\s+in\s+(.{2,80})", "User lives in {0}", 0.8),
    (r"i\s+work\s+(?:at|for)\s+(.{2,80})", "User works at/for {0}", 0.8),
    (r"i(?:'m|\s+am)\s+from\s+(.{2,80})", "User is from {0}", 0.78),
    (r"my\s+(?:lucky\s+)?number\s+is\s+(\d+)", "User's lucky number is {0}", 0.85),

    # User's own name and age
    (r"my\s+full\s+name\s+is\s+([A-Za-z][A-Za-z' -]{1,80})", "User's full name is {0}", 0.93),
    (r"my\s+name\s+is\s+([A-Za-z][A-Za-z' -]{1,60})", "User's name is {0}", 0.92),
    (r"(?:people\s+)?call\s+me\s+([A-Za-z][A-Za-z' -]{1,40})", "User goes by {0}", 0.88),
    (r"i(?:'m|\s+am)\s+(\d{1,3})\s+years?\s+old", "User is {0} years old", 0.88),

    # Profession: an OCCUPATIONAL FRAME or a known occupation. A bare "I am a <noun phrase>"
    # is identity/belief/self-description ("a man of faith", "a night owl"), never a job.
    (r"i\s+work\s+as\s+(?:a(?:n)?\s+)?([\w][\w\s-]{2,60}?)(?:\s*[.,;!?]|$)", "User's job/role: {0}", 0.8),
    (r"i(?:'m|\s+am)\s+(?:a(?:n)?\s+)?([\w][\w\s-]{2,60}?)\s+by\s+(?:trade|profession|occupation)\b", "User's job/role: {0}", 0.8),
    (r"i(?:'m|\s+am)\s+employed\s+as\s+(?:a(?:n)?\s+)?([\w][\w\s-]{2,60}?)(?:\s*[.,;!?]|$)", "User's job/role: {0}", 0.8),
    (r"my\s+(?:job|occupation|profession|trade)\s+is\s+(?:a(?:n)?\s+)?((?:[a-z]+\s+){0,2}(?:" + _OCCUPATIONS + r")\b"
     r"|(?:" + _WORK_GERUNDS + r")\b(?!\s+(?:me|us|him|her|them)\b)(?:\s+(?!(?:at|in|for|with|working|based)\b)[\w'-]+){0,3})"
     + _JOB_SUFFIX + _JOB_END, "User's job/role: {0}", 0.8),
    (r"i(?:'m|\s+am)\s+a(?:n)?\s+((?:[a-z]+\s+){0,2}(?:" + _OCCUPATIONS + r")\b)" + _JOB_SUFFIX + _JOB_END, "User's job/role: {0}", 0.75),

    # Pets — "my dog's name is X" / "my dog is named X" / "my dog is called X"
    (
        r"my\s+(dog|cat|pet|bird|fish|rabbit|hamster|horse|pup(?:py)?|kitten|parrot|turtle|snake|lizard|ferret|guinea\s+pig)"
        r"(?:'s\s+name\s+is\s+|\s+is\s+named\s+|\s+is\s+called\s+|\s+is\s+)([A-Za-z][A-Za-z' -]{1,50})",
        "User's {0} is named {1}", 0.88,
    ),
    # "I have a dog named Teddy" / "I have a dog called Teddy"
    (
        r"i\s+have\s+a(?:n)?\s+(dog|cat|pet|bird|fish|rabbit|hamster|horse|pup(?:py)?|kitten|parrot|turtle|snake|lizard|ferret|guinea\s+pig)"
        r"\s+(?:named|called)\s+([A-Za-z][A-Za-z' -]{1,50})",
        "User has a {0} named {1}", 0.88,
    ),

    # Family relationships — "my wife is Sarah" / "my wife's name is Sarah"
    (
        r"my\s+(wife|husband|partner|girlfriend|boyfriend|son|daughter|kid|child|brother|sister"
        r"|mom|dad|father|mother|grandma|grandpa|grandfather|grandmother|aunt|uncle|niece|nephew|friend)"
        r"(?:'s\s+name\s+is\s+|\s+is\s+named\s+|\s+is\s+called\s+)\s*([A-Za-z][A-Za-z' -]{1,60})",
        "User's {0} is named {1}", 0.87,
    ),
    # "my wife is [name]" (without "named/called" — lower confidence, name heuristic)
    (
        r"my\s+(wife|husband|partner|girlfriend|boyfriend|son|daughter|brother|sister|dad|mom|father|mother)\s+is\s+"
        # "my wife is called Sarah" is the named/called template's: "called" / "named" is never the name (it stored a second,
        # value-less "User's wife is called" row that contradicted the real one)
        r"(?!(?:called|named)\b)([A-Z][A-Za-z]{1,40})\b(?!\s+(?:a|an|the|very|really|so|going|trying))",
        "User's {0} is {1}", 0.78,
    ),

    # General "my X is Y" for named things the user cares about
    (
        r"my\s+([\w]{3,30})\s+is\s+named\s+([A-Za-z][A-Za-z' -]{1,60})",
        "User's {0} is named {1}", 0.84,
    ),

    # Birthday / anniversary
    (r"my\s+birthday\s+is\s+(.{3,60})", "User's birthday is {0}", 0.85),
    (r"i\s+was\s+born\s+(?:on\s+)?(.{3,60})", "User was born on {0}", 0.82),
]


_PERSON_PATTERN = re.compile(
    r"\bi\s+met\s+([A-Za-z][A-Za-z' -]{1,48}?)(?=\s+(?:who|that|and|he|she|they|is|was)\b|[.,;!?]|$)"
    r"(?:[,\s]+(?:who|that|and)?\s*(?:is|was)\s+(?:an|a)?\s*([A-Za-z][A-Za-z' -]{1,64}))?",
    re.IGNORECASE,
)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip(" \t\n\r.,;:!?"))


def _person_name_from_fragment(fragment: str) -> str:
    stop = {"who", "that", "and", "is", "was", "she", "he", "they", "today", "tomorrow", "yesterday"}
    out: list[str] = []
    for raw in re.split(r"\s+", _clean(fragment)):
        tok = raw.strip(".,;:!?")
        if not tok:
            continue
        low = tok.lower()
        if low in stop:
            break
        if not re.fullmatch(r"[A-Za-z][A-Za-z'_-]*", tok):
            break
        # A possessive ends the name: "my friend Jessica's birthday is…" must
        # anchor "Jessica", never mint a person called "Jessica's birthday" (QA F2).
        if low.endswith("'s") or low.endswith("\u2019s"):
            out.append(tok[:-2])
            break
        out.append(tok)
        if len(out) >= 2:
            break
    return " ".join(out)


def _should_skip(user_message: str) -> bool:
    msg = _clean(user_message).lower()
    if not msg:
        return True
    from memory_quality import is_forget_command

    if is_forget_command(msg):
        # a retraction ("please forget that I said I live in <town>") is never mined: storing anything from it
        # keeps exactly what the owner asked Zoe to forget (QA 2026-11-05)
        return True
    if msg.startswith("remember "):
        return False
    return any(msg.startswith(prefix) for prefix in _SKIP_PREFIXES)


# ── Anaphora context: the PRIOR user turn ────────────────────────────────────
#
# Entity-less corrections ("wait no sorry I meant saturday not friday") and
# pronoun-subject facts ("she's a doctor" right after "my wife's name is Emma")
# are unanchorable from the current turn alone — live hard-gate 2026-07-07
# proved both classes stored NOTHING. The prior USER message provides the
# anchor.
#
# The cheapest prior-turn access is an in-process per-(user, session)
# last-user-message LRU maintained by ``extract_and_ingest`` itself: zero
# call-site plumbing, no DB read on the turn path. Trade-offs (accepted,
# documented in the PR): process-local (zoe-data is a single process), cleared
# on restart (corrections span adjacent turns seconds apart, so a lost anchor
# across a restart is acceptable — the fact is simply not stored, never
# mis-anchored), bounded at ``_PREV_TURN_MAX`` sessions.
#
# PURITY: only USER-authored text may enter this cache — never the assistant
# reply (poisoned-store bug 2026-07-07, tests/test_memory_extractor_purity.py).
_PREV_TURN_MAX = 512
_prev_user_turns: "OrderedDict[tuple[str, str], str]" = OrderedDict()


def _prev_turn_key(user_id: Optional[str], session_id: Optional[str]) -> tuple[str, str]:
    return ((user_id or "").strip(), (session_id or "").strip())


def note_user_turn(user_id: Optional[str], session_id: Optional[str], user_message: str) -> None:
    """Record the current USER message as the prior turn for the next capture."""
    msg = (user_message or "").strip()
    if not msg:
        return
    key = _prev_turn_key(user_id, session_id)
    _prev_user_turns[key] = msg
    _prev_user_turns.move_to_end(key)
    while len(_prev_user_turns) > _PREV_TURN_MAX:
        _prev_user_turns.popitem(last=False)


def recall_prev_user_turn(user_id: Optional[str], session_id: Optional[str]) -> str:
    """The prior USER message for this (user, session), or '' when unknown."""
    return _prev_user_turns.get(_prev_turn_key(user_id, session_id), "")


# Correction shapes with no entity of their own — the entity lives in the
# PRIOR user message ("my dentist appointment got moved to friday" →
# "wait no sorry I meant saturday not friday"). Conservative: both the new and
# the old value must be present, "not <old>" required, and <old> must actually
# occur in the prior message or nothing is stored (no hallucinated anchor).
_CORRECTION_RES = (
    re.compile(
        r"^(?:oh[,!\s]+)?(?:wait[,!\s]+)?(?:no[,!\s]+)?(?:sorry[,!\s]+)?"
        r"i\s+meant\s+(?:to\s+say\s+)?(?P<new>.{1,60}?)\s*,?\s+not\s+(?P<old>.{1,60}?)[.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:oh[,!\s]+)?(?:no[,!\s]+)?(?:wait[,!\s]+)?(?:sorry[,!\s]+)?"
        r"actually[,!\s]*(?:it'?s\s+|it\s+is\s+|i\s+meant\s+)?"
        r"(?P<new>.{1,60}?)\s*,?\s+not\s+(?P<old>.{1,60}?)[.!?]*$",
        re.IGNORECASE,
    ),
)

# Possessive-pronoun fact after a person introduction: "her birthday is
# actually March 25" / "her daughter is named Poppy" following "my friend
# Jessica…". The QA review (F2/F3) showed these were stored RAW (minting a
# person literally named "her") or dropped entirely while the reply claimed
# "I'm keeping track of that". Anchored the same way as _PRONOUN_FACT_RE.
_POSSESSIVE_FACT_RE = re.compile(
    r"^(?:and\s+|oh[,\s]+|btw[,\s]+|by\s+the\s+way[,\s]+)?(?P<pron>her|his)\s+"
    r"(?P<attr>[a-z][\w' -]{1,30}?)\s+is\s+"
    r"(?:actually\s+|named\s+|called\s+)?(?P<val>[\w' /:.-]{1,60}?)[.!?]*$",
    re.IGNORECASE,
)

# Pronoun-subject fact right after a person introduction: "she's a doctor"
# following "my wife's name is Emma". Anchored ONLY when the prior message
# introduced a person; gender-incompatible relations refuse the anchor.
_PRONOUN_FACT_RE = re.compile(
    r"^(?:and\s+|oh[,\s]+|btw[,\s]+|by\s+the\s+way[,\s]+)?(?P<pron>she|he)\s*(?:'s|\s+is)\s+"
    # Any predicate, not just "a/an <noun>": "allergic to nuts", "a doctor",
    # "from Boston", "tall". The `also` filler ("she's also allergic…") is stripped
    # in _pronoun_fact_candidates, and ephemeral "-ing" states are skipped there.
    r"(?P<pred>[A-Za-z][\w\s'-]{1,60}?)[.!?]*$",
    re.IGNORECASE,
)

_RELATION_WORDS = (
    "wife|husband|partner|girlfriend|boyfriend|son|daughter|kid|child|brother|sister"
    "|mom|dad|father|mother|grandma|grandpa|grandfather|grandmother|aunt|uncle|niece|nephew|friend"
)
_PERSON_INTRO_RES = (
    # "my wife's name is Emma" / "my wife is named Emma" / "my wife is called Emma"
    re.compile(
        rf"my\s+(?P<rel>{_RELATION_WORDS})"
        r"(?:'s\s+name\s+is\s+|\s+is\s+named\s+|\s+is\s+called\s+)\s*"
        r"(?P<name>[A-Za-z][A-Za-z' -]{1,60})",
        re.IGNORECASE,
    ),
    # "my wife is Emma" (bare form, name heuristic — mirrors _TEMPLATE_PATTERNS,
    # which is searched with re.IGNORECASE at call time, so this carries the
    # flag too: "My wife is Emma" must still anchor).
    re.compile(
        rf"my\s+(?P<rel>{_RELATION_WORDS})\s+is\s+"
        r"(?!(?:called|named)\b)(?P<name>[A-Z][A-Za-z]{1,40})\b(?!\s+(?:a|an|the|very|really|so|going|trying))",
        re.IGNORECASE,
    ),
    # "I have a friend Caitlin Farrell" / "my friend Caitlin" / "my coworker named
    # Sam" — the bare "my {rel} {Name}" / "I have a {rel} {Name}" introductions (no
    # copula) that the patterns above miss, so a follow-up "she is allergic to nuts"
    # can anchor to the friend. Only the PREFIX is case-insensitive; the NAME is
    # case-sensitive (must start uppercase) so "my son loves soccer" doesn't anchor
    # a person named "loves". _person_name_from_fragment trims trailing non-name
    # tokens ("my friend Caitlin is a teacher" → "Caitlin").
    re.compile(
        rf"(?i:(?:i\s+have\s+(?:a|an)\s+|my\s+)(?P<rel>{_RELATION_WORDS})\s+(?:named\s+|called\s+)?)"
        r"(?P<name>[A-Z][A-Za-z' -]{1,60})",
    ),
)

_FEMALE_RELATIONS = frozenset(
    {"wife", "girlfriend", "daughter", "sister", "mom", "mother", "grandma", "grandmother", "aunt", "niece"}
)
_MALE_RELATIONS = frozenset(
    {"husband", "boyfriend", "son", "brother", "dad", "father", "grandpa", "grandfather", "uncle", "nephew"}
)


def _person_intro_from(prev_user_message: str) -> tuple[str, Optional[str]]:
    """(name, relation) introduced in the prior USER message, or ('', None).

    Person introductions only — pet/thing patterns deliberately excluded so a
    pronoun fact is never anchored to a non-person.
    """
    for rx in _PERSON_INTRO_RES:
        m = rx.search(prev_user_message)
        if m:
            name = _person_name_from_fragment(m.group("name"))
            if name:
                return name, m.group("rel").lower()
    pm = _PERSON_PATTERN.search(prev_user_message)
    if pm:
        name = _person_name_from_fragment(pm.group(1))
        # Anchor only to the leading Capitalized tokens — "Steve at the market"
        # must anchor as "Steve", and an all-lowercase fragment is no anchor.
        cap_tokens: list[str] = []
        for tok in name.split():
            if not tok[:1].isupper():
                break
            cap_tokens.append(tok)
        if cap_tokens:
            return " ".join(cap_tokens), None
    return "", None


# Two copulas jammed into ONE comma-free clause is the signature of a garbled
# substitution ("Their kids are their daughter's name is Ruby-Rose and Max",
# QA review F6) — splicing a clausal correction into a compound prior sentence
# never reads as a sane fact. Conservative: a rejected sentence stores the
# anchored clean pair or NOTHING, never the garble.
_JAMMED_COPULA_RE = re.compile(
    r"\b(?:is|are|was|were)\b[^,.;!?]*\b(?:is|are|was|were)\b", re.IGNORECASE
)
# A CLAUSAL correction value — the "new" side is itself a full "X('s name) is Y"
# clause rather than a bare value ("their daughter's name is Ruby-Rose, not
# Ruby"). Substituting a clause for a word garbles; anchor the clause instead.
_CLAUSAL_NEW_RE = re.compile(
    r"^(?P<pron>their|her|his|its|the|my)\s+"
    r"(?P<attr>[a-z][\w' -]{1,30}?)"
    r"(?P<conn>'s\s+name\s+is|\s+is\s+named\s+|\s+is\s+called\s+|\s+is\s+)\s*"
    r"(?P<val>[\w' /:.-]{1,60})$",
    re.IGNORECASE,
)
_MAX_CORRECTED_LEN = 220


def _substitution_sane(corrected: str, new_val: str) -> bool:
    """False when the old→new splice produced structural garbage (QA F6)."""
    if len(corrected) > _MAX_CORRECTED_LEN:
        return False
    if _JAMMED_COPULA_RE.search(corrected):
        return False
    # The new value carrying its own copula means a clause was spliced in as if
    # it were a word — even a single-clause result is then a mis-statement.
    if re.search(r"\b(?:is|are|was|were)\b", new_val, re.IGNORECASE):
        return False
    return True


def _anchored_clause_candidates(
    new_val: str, prev: str, source_excerpt: str, seen: set[str]
) -> list[MemoryCandidate]:
    """Fallback when substitution would garble: store ONLY the clean correction
    pair, anchored to the person the prior message introduced — or nothing.

    "Actually their daughter's name is Ruby-Rose, not Ruby" after a Lindsay
    intro → "Lindsay's daughter's name is Ruby-Rose". No anchor → store nothing
    (never the garble, never a pronoun-subject orphan)."""
    m = _CLAUSAL_NEW_RE.match(new_val)
    if not m:
        return []
    attr = _clean(m.group("attr"))
    val = _clean(m.group("val"))
    if not attr or not val:
        return []
    pron = m.group("pron").lower()
    # Preserve the clause's own connector shape: "…'s name is X" stays a NAME
    # fact; a plain "… is X" attribute (birthday, job) must NOT be rendered
    # "is named" — "Emma's birthday is named March 25" is garble too.
    named = "name" in (m.group("conn") or "").lower()
    if pron == "my":
        # First-person clause is already self-contained — safe to store as-is.
        text = (f"Correction: my {attr}'s name is {val}" if named
                else f"Correction: my {attr} is {val}")
        name = None
    else:
        name, _rel = _person_intro_from(prev)
        if not name:
            return []
        text = (f"{name}'s {attr}'s name is {val}" if named
                else f"{name}'s {attr} is {val}")
    key = text.lower()
    if key in seen:
        return []
    seen.add(key)
    if name:
        return [
            MemoryCandidate(
                text=text,
                memory_type="person",
                title=name,
                entity_type="person",
                entity_id=_slug_body(name),
                confidence=0.75,
                source_excerpt=source_excerpt,
            )
        ]
    return [
        MemoryCandidate(
            text=text, memory_type="fact", confidence=0.75,
            source_excerpt=source_excerpt,
        )
    ]


def _correction_candidates(
    user_message: str, prev_user_message: str, seen: set[str]
) -> list[MemoryCandidate]:
    """Resolve an entity-less correction against the prior USER message.

    Returns [] unless a correction shape matches AND the corrected-away value
    actually occurs in the prior message — a correction with no anchor must
    store nothing rather than guess.
    """
    msg = _clean(user_message)
    match = None
    for rx in _CORRECTION_RES:
        match = rx.match(msg)
        if match:
            break
    if not match:
        return []
    new_val = _clean(match.group("new"))
    # A leading bare copula is regex spill, not part of the value ("actually is
    # peanuts not shellfish" → new must be "peanuts") — strip it so a plain
    # value correction isn't mistaken for a clausal one by the sanity gate.
    new_val = re.sub(r"^(?:is|are|was|were)\s+", "", new_val, flags=re.IGNORECASE)
    old_val = _clean(match.group("old"))
    if not new_val or not old_val or new_val.lower() == old_val.lower():
        return []
    prev = _clean(prev_user_message)
    if not prev:
        return []
    old_rx = re.compile(rf"\b{re.escape(old_val)}\b", re.IGNORECASE)
    if not old_rx.search(prev):
        return []
    # Lambda replacement: re.sub would otherwise interpret backslash escapes
    # (\1, \g<...>) inside user-supplied new_val as template references.
    corrected = _clean(old_rx.sub(lambda _m: new_val, prev, count=1))
    source_excerpt = _clean(user_message)[:220]
    # QA review F6: with a multi-clause prior sentence, word-for-clause
    # substitution produces garbage that then gets STORED ("Their kids are
    # their daughter's name is Ruby-Rose and Max"). Sanity-gate the splice;
    # on failure store only the anchored clean pair — or nothing.
    if not _substitution_sane(corrected, new_val):
        return _anchored_clause_candidates(new_val, prev, source_excerpt, seen)
    # Prefer re-mining the corrected sentence through the normal templates so a
    # correctable templated fact ("my wife's name is Emma" → "…Anna") lands in
    # its canonical shape; otherwise store the corrected sentence itself.
    mined = _mine_templates(corrected, source_excerpt, seen)
    if mined:
        return mined
    text = f"Correction: {corrected}"
    key = text.lower()
    if key in seen:
        return []
    seen.add(key)
    return [
        MemoryCandidate(
            text=text,
            memory_type="fact",
            confidence=0.8,
            source_excerpt=source_excerpt,
        )
    ]


def _pronoun_fact_candidates(
    user_message: str, prev_user_message: str, seen: set[str]
) -> list[MemoryCandidate]:
    """Anchor a pronoun-subject fact to the person the prior message introduced."""
    m = _PRONOUN_FACT_RE.match(_clean(user_message))
    if not m:
        return []
    name, relation = _person_intro_from(_clean(prev_user_message))
    if not name:
        return []
    pron = m.group("pron").lower()
    if relation in _FEMALE_RELATIONS and pron == "he":
        return []
    if relation in _MALE_RELATIONS and pron == "she":
        return []
    pred = _clean(m.group("pred"))
    # "she's ALSO allergic to shellfish" → drop the filler so the fact reads clean.
    pred = re.sub(r"^also\s+", "", pred, flags=re.IGNORECASE).strip()
    if not pred:
        return []
    # Skip ephemeral present-continuous states ("she is going to the store"): a
    # durable person-fact never leads with a gerund, but allergies / roles /
    # traits / origins ("allergic to nuts", "a doctor", "tall", "from Boston") don't.
    if pred.split(maxsplit=1)[0].lower().endswith("ing"):
        return []
    anchor = f"{name} (user's {relation})" if relation else name
    text = f"{anchor} is {pred}"
    key = text.lower()
    if key in seen:
        return []
    seen.add(key)
    return [
        MemoryCandidate(
            text=text,
            memory_type="person",
            title=name,
            entity_type="person",
            entity_id=name.lower().replace(" ", "_"),
            confidence=0.75,
            source_excerpt=_clean(user_message)[:220],
        )
    ]


def _possessive_fact_candidates(
    user_message: str, prev_user_message: str, seen: set[str]
) -> list[MemoryCandidate]:
    """Anchor a possessive-pronoun fact ("her birthday is actually March 25",
    "her daughter is named Poppy") to the person the prior message introduced.

    QA review F2/F3: these were previously stored raw (minting a person named
    "her") or silently dropped while the reply claimed the fact was kept.
    """
    m = _POSSESSIVE_FACT_RE.match(_clean(user_message))
    if not m:
        return []
    name, relation = _person_intro_from(_clean(prev_user_message))
    if not name:
        return []
    pron = m.group("pron").lower()
    if relation in _FEMALE_RELATIONS and pron == "his":
        return []
    if relation in _MALE_RELATIONS and pron == "her":
        return []
    attr = _clean(m.group("attr"))
    val = _clean(m.group("val"))
    if not attr or not val:
        return []
    # Ephemeral states ("her flight is boarding now") are not durable person-facts.
    if attr.split(maxsplit=1)[0].lower().endswith("ing"):
        return []
    if val.split(maxsplit=1)[0].lower().endswith("ing"):
        return []
    text = f"{name}'s {attr} is {val}"
    key = text.lower()
    if key in seen:
        return []
    seen.add(key)
    return [
        MemoryCandidate(
            text=text,
            memory_type="person",
            title=name,
            entity_type="person",
            entity_id=name.lower().replace(" ", "_"),
            confidence=0.75,
            source_excerpt=_clean(user_message)[:220],
        )
    ]


def _slug_body(name: str) -> str:
    """Name → the slug body person_extractor uses (``lower``, spaces → ``_``)."""
    return (name or "").strip().lower().replace(" ", "_")


async def _resolve_unique_person_uuid(name: str, user_id: str, db) -> Optional[str]:
    """``people.id`` for ``name`` ONLY when the match is unambiguous, else None.

    ``person_extractor._resolve_person_uuid`` does a substring ``LIKE`` and returns
    the FIRST row, so a short extracted name ("Sam") can silently hard-link to a
    longer contact ("Samantha"). For a HARD ``person`` link we require certainty:

    * a unique exact (case-insensitive) name match → link it;
    * a single non-exact substring hit → link ONLY when the extracted name is a
      whole NAME TOKEN of that contact (first-name "Katie" → "Katie Brown"),
      never a mere sub-token ("Al" ⊂ "Alice"), which would attach the fact to
      the wrong person;
    * anything else (zero matches, a genuinely ambiguous set, or a sub-token
      match) → None, so the caller keeps the fact ``person_pending`` rather than
      guess.

    Uses the same dual placeholder idiom as ``_resolve_person_uuid``.
    """
    name = (name or "").strip()
    if not name or not user_id or db is None:
        return None
    try:
        try:
            cur = await db.execute(
                "SELECT id, name FROM people WHERE user_id=$1 AND deleted=0 "
                "AND lower(name) LIKE lower($2)",
                user_id, f"%{name}%",
            )
        except Exception:
            cur = await db.execute(
                "SELECT id, name FROM people WHERE user_id=? AND deleted=0 "
                "AND lower(name) LIKE lower(?)",
                (user_id, f"%{name}%"),
            )
        rows = await cur.fetchall()
    except Exception as exc:
        logger.debug("memory_extractor: unique person resolve failed for %s: %s", _utag(name), type(exc).__name__)
        return None
    if not rows:
        return None
    target = name.lower()
    exact = [r for r in rows if str(r[1] or "").strip().lower() == target]
    if len(exact) == 1:
        return str(exact[0][0])
    if len(exact) > 1:
        return None  # multiple contacts with the same exact name — don't guess
    if len(rows) == 1:
        # Single substring hit, no exact match. Accept it ONLY when the extracted
        # name is a whole token of the contact's name ("Katie" → "Katie Brown"),
        # never a sub-token ("Al" ⊂ "Alice") — a sub-token would hard-link the
        # fact to the wrong person.
        if target in str(rows[0][1] or "").lower().split():
            return str(rows[0][0])
        return None
    return None  # ambiguous substring set (e.g. "Sam" ⊂ {"Sam","Samantha"})


async def _person_name_and_role(person_uuid: str, user_id: str, db) -> tuple[str, str]:
    """``(name, relationship)`` of one of this member's people; ``("", "")`` when unreadable."""
    for sql, args in (
        ("SELECT name, relationship FROM people WHERE id=$1 AND user_id=$2", (person_uuid, user_id)),
        ("SELECT name, relationship FROM people WHERE id=? AND user_id=?", (person_uuid, user_id)),
    ):
        try:
            cur = await db.execute(sql, *args) if "$1" in sql else await db.execute(sql, args)
            row = await cur.fetchone()
            return (str(row[0] or "").strip(), str(row[1] or "").strip()) if row else ("", "")
        except Exception:  # noqa: BLE001 - the other placeholder style
            continue
    return "", ""


async def _strict_link_refused(
    name: str, person_uuid: str, user_id: str, db, context_text: str, strict: Optional[bool] = None
) -> bool:
    """``ZOE_PEOPLE_STRICT_ATTACH``: must this unique match stay ``person_pending`` at ingest? False with the flag off.
    The exact name is that person; a whole word of a longer name ("Katie" -> "Katie Brown") links only with the context
    ``person_extractor.name_context_supports`` accepts. An unreadable row is not support.
    ``strict`` is the flag read ONCE per turn by the caller; ``None`` (another caller) reads it here."""
    if strict is False:
        return False
    import person_extractor as _pe

    if strict is None and not _pe.strict_attach_enabled():
        return False
    import people_graph as _pg

    stored, role = await _person_name_and_role(person_uuid, user_id, db)
    if stored and _pg.name_tokens(stored) == _pg.name_tokens(name):
        return False
    return not (stored and _pe.name_context_supports(name, stored, role, context_text))


async def _resolve_person_link(
    name: str, user_id: str, db, context_text: str = "", strict: Optional[bool] = None
) -> tuple[str, str]:
    """Map a person name to ``(entity_type, entity_id)`` — person_extractor's rule.

    Resolved to a real ``people`` row → ``("person", <people.id>)``; otherwise the
    honest pending marker ``("person_pending", "slug:<name>")``. This exists so a
    person-fact is NEVER stored as ``entity_type="person"`` with a bare name slug,
    which mislabels an unlinked fact as if it were keyed to the people table (the
    graph-linkage bug this producer had). Mirrors
    ``person_extractor._ingest_to_mempalace``'s convention exactly.
    """
    person_uuid = await _resolve_unique_person_uuid(name, user_id, db)
    if person_uuid and strict is not False and await _strict_link_refused(
        name, str(person_uuid), user_id, db, context_text, strict
    ):
        logger.info("PERSON_NOT_GUESSED user=%s basis=first_name_only - fact kept person_pending", user_id)
        person_uuid = None
    if person_uuid:
        return "person", str(person_uuid)
    return "person_pending", f"slug:{_slug_body(name)}"


_REMEMBER_THAT_RE = re.compile(r"remember\s+(?:that|this)\b", re.IGNORECASE)
_ADDRESSED_TO_YOU_RE = re.compile(r"\b(?:you|ya)\s*,?\s*$", re.IGNORECASE)


def _remember_is_a_question(text: str, m: "re.Match[str]") -> bool:
    """True when the "remember ..." the template matched is a RECALL question, not a teach.

    The template is an unanchored search, so "do you remember who my dentist is" matched at
    "remember" and was stored as "User asked me to remember: who my dentist is" (ZMB E1b; a
    speech-to-text transcript has no "?" for the write-quality gate to see). A teach is the
    user telling Zoe to keep something: it is not a teach when (a) what follows is itself a
    question (a wh-clause: "remember who ...", "remember what I said ..."), or (b) the
    "remember" is addressed to Zoe as a question ("do you remember ...", "can you remember
    ...", "you remember ..."). The explicit complementiser keeps the teach either way:
    "can you remember that my dentist is Dr Quill" is a request to store the fact."""
    from memory_quality import is_recall_question

    rpos = text.lower().find("remember", m.start())
    if rpos < 0 or _REMEMBER_THAT_RE.match(text, rpos):
        return False
    if is_recall_question(m.group(1)):
        return True
    return bool(_ADDRESSED_TO_YOU_RE.search(text[:rpos]))


_NEGATED_BEFORE_RE = re.compile(r"\b(?:don'?t|do\s+not|never|not)\s*$", re.IGNORECASE)


def _remember_is_negated(text: str, m: "re.Match[str]") -> bool:
    """True when the "remember" the template matched is NEGATED: "no, don't remember that! forget that" asks Zoe NOT
    to keep something, and was stored as "User asked me to remember: that! forget that" (QA 2026-11-05)."""
    rpos = text.lower().find("remember", m.start())
    return rpos >= 0 and bool(_NEGATED_BEFORE_RE.search(text[:rpos]))


#: the templates whose single capture is a PLACE (home, workplace, origin): ``memory_quality.clean_place_value`` decides what is left of it
_PLACE_TEMPLATES = frozenset({"User lives in {0}", "User works at/for {0}", "User is from {0}"})
_AUX_BEFORE_SUBJECT_RE = re.compile(
    r"\b(?:do|does|did|can|could|would|will|should|am|are|is|where|what|which|who|how)\s*$", re.IGNORECASE)


_QUESTION_WORD_BEFORE_RE = re.compile(
    r"\b(?:what|which|who|how|guess|know|tell|wonder|wondering|ask|asked|whether|if)\b", re.IGNORECASE)


def _possessive_job_asked(text: str, m: "re.Match[str]") -> bool:
    """True when "my job is ..." sits inside a QUESTION or an embedded one ("Can you guess what my job is based on my hobbies?",
    "Do you know what my occupation is these days?"): the sentence ends in "?", or a wh-word / guess / know / tell comes first."""
    start = 0
    for sm in re.finditer(r"[.!?\n]\s*", text[: m.start()]):
        start = sm.end()
    if _QUESTION_WORD_BEFORE_RE.search(text[start:m.start()]):
        return True
    return _sentence_ends_in_question(text, m)


def _sentence_ends_in_question(text: str, m: "re.Match[str]") -> bool:
    """True when the sentence holding the match ends in "?" (the match's own consumed terminator, or the sentence's real one)."""
    last = m.group(0)[-1:]
    if last in ".!?":
        # the match already consumed its own sentence terminator: that, not the NEXT sentence's, says statement vs question
        return last == "?"
    # a "," / ";" (or end of text) was consumed: the sentence runs on to its real terminator
    end = re.search(r"[.!?\n]", text[m.end():])
    sentence_end = m.end() + end.start() if end else len(text)
    return text[sentence_end:sentence_end + 1] == "?"


def _asked_not_said(text: str, m: "re.Match[str]", template: str) -> bool:
    """True when the "I <verb> ..." a template matched sits inside a QUESTION ("Which city do I live in these days?", "Do I like
    pizza?"): the auxiliary / wh-word comes straight before the "I", so the sentence asks and states nothing about the speaker.
    The explicit teach templates have their own guard (``_remember_is_a_question``)."""
    if template.startswith(("User asked me to remember", "Important note")):
        return False
    if template == "User's job/role: {0}":
        if re.match(r"my\s+(?:job|occupation|profession|trade)\b", m.group(0), re.IGNORECASE):
            # "my job is ..." also asks when an embedding word comes first ("Can you guess what my job is?")
            return _possessive_job_asked(text, m)
        # "I work as / I'm a <occupation> ...": only a sentence that ENDS in "?" asks ("Do you think I work as a nurse?");
        # a reporting lead-in ("As you know, I am a nurse.", "I wanted to tell you I'm a carpenter.") still states it
        if _sentence_ends_in_question(text, m):
            return True
    if not re.match(r"i(?:\s|'m\b)", m.group(0), re.IGNORECASE):
        return False          # "you can call me Mika": the auxiliary belongs to a different subject than the template's
    start = 0
    for sm in re.finditer(r"[.!?\n]\s*", text[: m.start()]):
        start = sm.end()
    return bool(_AUX_BEFORE_SUBJECT_RE.search(text[start:m.start()]))


# "don't forget to add X [to the list]" / "... to put X on the calendar" / "... to remind me": the words are an instruction for a list, the
# calendar or a reminder - the writer that owns those (or the question "which list?") answers it; no memory row is made of it
_TASK_DIRECTED_RE = re.compile(
    r"^(?:to\s+)?(?:add|put|pop|stick|write\s+down|jot\s+down|note\s+down|remind|set|schedule|book|create|make\s+(?:a|me\s+a)\s+(?:list|reminder|note))\b",
    re.IGNORECASE)


def _mine_templates(text: str, source_excerpt: str, seen: set[str]) -> list[MemoryCandidate]:
    """Run the template patterns over ``text`` (behavior-identical extraction loop)."""
    out: list[MemoryCandidate] = []
    for pattern, template, confidence in _TEMPLATE_PATTERNS:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if not m:
            continue
        if template.startswith("User asked me to remember") and (
                _remember_is_a_question(text, m) or _remember_is_negated(text, m)):
            continue
        if _asked_not_said(text, m, template):
            continue
        if template.startswith("Important note") and m.groups() and _TASK_DIRECTED_RE.match((m.group(1) or "").strip()):
            continue        # "dont forget to add renew my rego": a list / calendar / reminder ask, not a fact about the person (QA round 7)
        groups = tuple(_clean(g) for g in m.groups())
        if template in _PLACE_TEMPLATES and groups:
            # a place fact is a full clause: the discourse tail is dropped ("Hobart now" -> "Hobart"), a value that names no place
            # ("these days") is a fragment and stores nothing
            from memory_quality import clean_place_value

            groups = (clean_place_value(groups[0]),) + groups[1:]
        if text.startswith(_own_words.MASK, m.end()) and groups:
            # the capture ends at a region own_words removed (someone else's speech, a pasted block):
            # "I live in Hobart and <Dana's words>" keeps "Hobart"; "remember that my mum said <her words>" keeps nothing
            if _own_words.ends_with_speech_verb(groups[-1]):
                continue
            groups = groups[:-1] + (_clean(_own_words.trim_stub(groups[-1])),)
        if any(not g for g in groups):
            continue
        cand_text = _clean(template.format(*groups))
        key = cand_text.lower()
        if len(cand_text) < 8 or key in seen:
            continue
        seen.add(key)
        memory_type = "preference" if cand_text.startswith(("Preference:", "Favourite:")) else "fact"
        out.append(
            MemoryCandidate(
                text=cand_text,
                memory_type=memory_type,
                confidence=confidence,
                source_excerpt=source_excerpt,
            )
        )
    return out


def _speaker_list_candidates(text: str, source_excerpt: str, seen: set[str]) -> list[MemoryCandidate]:
    """The speaker's OWN named relations ("I have two kids, Mika and Sam", "my sisters are Ana and
    Bea", "we have two dogs, Rex and Fido") as one user-stated fact that keeps every name.

    Nothing deterministic read these: the templates above only know "my <role> is named <X>", so a
    LIST of new names left the regex stage with nothing (ZMB B9) and only person_extractor's pass
    (which needs the database) kept the fact. The sentence shapes live in named_relations (pure,
    no I/O); this is the same fact text person_extractor writes, so the two writers collapse to
    one row (idempotent ingest + reconcile). A named OWNER's list ("Dana has two kids, ...") is
    person_extractor's (graph rows linked to that owner) and is not read here."""
    try:
        from named_relations import extract_named_relations

        rels = extract_named_relations(text)
    except Exception as exc:  # noqa: BLE001 - extraction must never break the turn
        logger.debug("memory_extractor: named relations skipped (%s)", type(exc).__name__)
        return []
    out: list[MemoryCandidate] = []
    for rel in rels:
        if rel.owner is not None:
            continue
        fact = rel.fact()
        key = fact.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(MemoryCandidate(text=fact, memory_type="fact", confidence=0.9,
                                   source_excerpt=source_excerpt))
    return out


def _extract_with_drops(
    user_message: str,
    assistant_response: str = "",
    prev_user_message: Optional[str] = None,
) -> "tuple[list[MemoryCandidate], list[str]]":
    """``(candidates, drops)``: the candidates mined from the OWNER's own words of the turn, and the guard
    reason (``pasted_content`` / ``third_person_speech``) of every candidate the unguarded miner would have
    produced that own_words threw away (one entry per lost candidate; the caller records them in the reject
    ledger under its own writer label).

    A pasted email, a ``system:`` line or another person's quoted speech is not the owner talking
    (own_words); an ordinary turn takes the unchanged path, byte for byte."""
    own = _own_words.analyze(user_message)
    if not own.changed:
        return _extract_plain(user_message, assistant_response, prev_user_message), []
    kept = _extract_plain(own.masked, assistant_response, prev_user_message, excerpt_text=own.text)
    drops: list[str] = []
    try:
        # Which guard threw a fact away? The unguarded miner is run for the counter only (cheap: regexes).
        full = _extract_plain(user_message, assistant_response, prev_user_message)
        past_paste = _extract_plain(own.paste_only, assistant_response, prev_user_message,
                                    excerpt_text=own.text)
        kept_t = set(c.text for c in kept)
        paste_t = set(c.text for c in past_paste)
        for c in full:
            if c.text in kept_t:
                continue
            drops.append(_own_words.THIRD_PERSON_SPEECH if c.text in paste_t else _own_words.PASTED_CONTENT)
    except Exception as exc:  # noqa: BLE001 - bookkeeping must never cost a turn its facts
        logger.debug("memory_extractor: drop accounting skipped (%s)", type(exc).__name__)
    return kept, drops


def extract_candidates(
    user_message: str,
    assistant_response: str = "",
    prev_user_message: Optional[str] = None,
) -> list[MemoryCandidate]:
    """Extract memory candidates from the OWNER's own words of a user turn (see ``_extract_plain`` for the
    contract and ``own_words`` for what is not the owner's voice). A fact thrown away because it came from
    pasted content or another person's speech is counted in the reject ledger (``guard_pasted_content`` /
    ``guard_third_person_speech``, writer ``memory_extractor``)."""
    out, drops = _extract_with_drops(user_message, assistant_response, prev_user_message)
    for reason in drops:
        _count_guard_drop("memory_extractor", reason)
    return out


def _count_guard_drop(source: str, guard: str) -> None:
    try:
        from memory_reject_ledger import record_guard_drop
        record_guard_drop(source, guard)
    except Exception:  # noqa: BLE001 - bookkeeping must never block a write path
        pass


def _extract_plain(
    user_message: str,
    assistant_response: str = "",
    prev_user_message: Optional[str] = None,
    *,
    excerpt_text: Optional[str] = None,
) -> list[MemoryCandidate]:
    """Extract memory candidates from a user turn.

    CONTRACT: user-fact candidates come from ``user_message`` ONLY.
    ``assistant_response`` is deliberately never mined — Zoe's own sentences
    ("... but I don't have any notes about your coffee preferences.") must
    never become stored user facts, or the recall packet reinforces her past
    denials forever (poisoned-store bug, 2026-07-07). The parameter is kept
    for call-site compatibility. Pinned by tests/test_memory_extractor_purity.py.

    ``prev_user_message`` is the PRIOR user turn (user-authored text only, same
    purity contract). When present it anchors two otherwise-unstorable shapes:
    entity-less corrections ("wait no sorry I meant saturday not friday") and
    pronoun-subject facts ("she's a doctor" after a person introduction).
    Without it those shapes store nothing — never a guessed anchor.
    """
    if _should_skip(user_message):
        return []

    source_excerpt = _clean(excerpt_text if excerpt_text is not None else user_message)[:220]
    # "my birthday is 7/8/1991" is mined as "7 August 1991" (household day-first order,
    # date_locale.py) — the verbatim excerpt above keeps the user's own digits.
    from date_locale import normalize_numeric_dates
    user_message = normalize_numeric_dates(user_message)
    seen: set[str] = set()
    out: list[MemoryCandidate] = _mine_templates(user_message, source_excerpt, seen)
    out.extend(_speaker_list_candidates(user_message, source_excerpt, seen))

    pm = _PERSON_PATTERN.search(user_message)
    if pm:
        person = _person_name_from_fragment(pm.group(1))
        detail = _clean(pm.group(2) or "")
        if person:
            text = f"Person the user met: {person}"
            if detail:
                text += f" ({detail})"
            key = text.lower()
            if key not in seen:
                seen.add(key)
                out.append(
                    MemoryCandidate(
                        text=text,
                        memory_type="person",
                        title=person,
                        entity_type="person",
                        entity_id=person.lower().replace(" ", "_"),
                        confidence=0.86,
                        source_excerpt=source_excerpt,
                    )
                )

    prev = (prev_user_message or "").strip()
    if prev:
        out.extend(_correction_candidates(user_message, prev, seen))
        out.extend(_pronoun_fact_candidates(user_message, prev, seen))
        out.extend(_possessive_fact_candidates(user_message, prev, seen))

    return out


async def _load_recent_user_messages(
    user_id: str, session_id: str, current_message: str, limit: int = 6
) -> list[str]:
    """Recent USER messages in this session (newest first), excluding the current.

    Durable fallback for the in-process prev-turn LRU: prior turns handled by paths
    that never called ``note_user_turn`` would otherwise lose the pronoun anchor.
    Best-effort — returns [] on any error/miss.
    """
    from db_pool import get_db_ctx  # type: ignore[import]
    # Owner-scope the lookback: a shared panel session carries messages from
    # MULTIPLE users (per-message ownership in cm.metadata, else the session
    # owner). Without this, user B's pronoun could anchor to user A's intro and
    # the fact would be written in the wrong user's store. Reuses the digest's
    # canonical owner expression (no literal '?' — the compat layer counts them).
    from memory_digest import _message_owner_expr  # type: ignore[import]
    from memory_provenance import off_record_sql as _off_record_sql

    owner_expr = _message_owner_expr()
    cur = (current_message or "").strip()
    async with get_db_ctx() as db:
        rows = await (
            await db.execute(
                "SELECT cm.content, cm.created_at FROM chat_messages cm "
                "JOIN chat_sessions cs ON cm.session_id = cs.id "
                "WHERE cm.session_id = ? AND cm.role = 'user' "
                f"AND {owner_expr} = ? AND {_off_record_sql('cm')} "
                "ORDER BY cm.created_at::timestamptz DESC LIMIT ?",
                (session_id, user_id, limit),
            )
        ).fetchall()
    # the pronoun anchor never comes from a turn at or before the member's erase watermark (erase_watermark; unreadable = no anchor)
    import erase_watermark
    rows = await erase_watermark.keep_after(rows, owner=user_id, at=lambda r: r.get("created_at") if isinstance(r, dict) else r[1],
                                            reader="prev_user_turn", strict=False)
    out: list[str] = []
    for r in rows:
        content = ((r[0] if not isinstance(r, dict) else r.get("content")) or "").strip()
        if content and content != cur:
            out.append(content)
    return out


async def _memory_opted_out(user_id: str) -> bool:
    """Per-user ``memory_opt_out`` (``user_prefs``, cached). The chokepoint in
    ``MemoryService.ingest`` enforces it for every writer; this early exit just
    skips the reconcile/supersede work for a user who opted out. Fail-open."""
    try:
        import user_prefs
        return await user_prefs.is_memory_opted_out(user_id)
    except Exception as exc:
        logger.debug("memory opt-out lookup failed (%s) — treating as opted in", exc)
        return False


async def _load_prev_user_message(user_id: str, session_id: str, current_message: str) -> str:
    """Most recent USER message in this session other than the current one."""
    recent = await _load_recent_user_messages(user_id, session_id, current_message, limit=5)
    return recent[0] if recent else ""


async def extract_and_ingest(
    user_message: str,
    assistant_response: str = "",
    *,
    user_id: str,
    session_id: Optional[str] = None,
    source: str = "chat_regex",
    auto_approve: bool = True,
    prev_user_message: Optional[str] = None,
    speaker_verified: Optional[bool] = None,
    acting: "Optional[memory_actor.Acting]" = None,
) -> int:
    """Extract candidates and ingest them via MemoryService.

    Returns the number of successfully written/accepted candidates.

    ``acting``: the member's snapshot when an entry point of the SAME request took one (the teach lane awaits this inline);
    carried to the spoken-correction rewrite. The post-turn background tasks pass none: a new request with its own lifetime.

    ``speaker_verified`` is the voice lane's speaker-gate verdict for the turn, passed to
    every write it causes (``MemoryService.ingest`` / ``review``): ``False`` = the gate did
    not confirm the speaker, so a self-fact becomes ``user_unverified``; ``None`` = the
    lane reports no verdict (chat, or a panel with the gate off) = unchanged.

    ``prev_user_message`` overrides the anaphora anchor; when ``None`` (the
    per-turn call sites) the prior USER message is resolved from the in-process
    per-(user, session) LRU, and the current message is recorded for the next
    turn. Pass ``""`` to disable anchoring explicitly.
    """
    from memory_service import get_memory_service
    from user_filters import is_unidentified

    # Nobody identified: nothing is extracted for anyone (MemoryService.ingest refuses too; this also skips the exact-turn
    # index and the anchoring LRU, which are keyed on the same non-identity).
    if is_unidentified(user_id):
        return 0

    # BM5: an off-the-record turn is never extracted, whichever lane calls this (chat, voice, the legacy agent, the teach lane).
    try:
        import memory_provenance as _mp

        if _mp.is_off_record(user_id, user_message):
            return 0
    except Exception:  # noqa: BLE001
        pass
    if prev_user_message is None:
        cur = (user_message or "").strip()
        prev_user_message = recall_prev_user_turn(user_id, session_id)
        # Fall back to the durable session history (chat_messages) when the
        # in-process LRU is EITHER empty (the prior turn was handled by a
        # contact/notes/expert path that never called note_user_turn) OR poisoned
        # with the CURRENT message (a second extract_and_ingest for this same turn
        # noted it first, so recall_prev returns the current text). Both cases lost
        # the pronoun anchor — the reason "she is allergic to nuts" didn't link.
        if (not prev_user_message.strip() or prev_user_message.strip() == cur) and session_id:
            try:
                prev_user_message = await _load_prev_user_message(
                    user_id, session_id, user_message
                )
            except Exception as exc:  # never let history lookup break extraction
                logger.debug("prev-user-message DB fallback failed: %s", exc)
                prev_user_message = ""
        # A retried/duplicated turn must not anchor to itself.
        if prev_user_message.strip() == cur:
            prev_user_message = ""
        # Pronoun CHAIN anchoring: "I have a friend Caitlin" / "she is allergic to
        # nuts" / "she's ALSO allergic to shellfish" — the third turn's literal
        # prev is the second (no person intro), so the anchor would break after one
        # hop. When the message is pronoun-shaped and the literal prev introduces
        # no person, walk recent session history (newest first, bounded) for the
        # most recent turn that DOES introduce one, and anchor there. Corrections
        # are untouched — they only fire on their own "no/actually" shapes and this
        # swap happens only for a pronoun-fact-shaped message with an intro-less prev.
        if (
            session_id
            and (
                _PRONOUN_FACT_RE.match(_clean(user_message))
                or _POSSESSIVE_FACT_RE.match(_clean(user_message))
            )
            and not _person_intro_from(_clean(prev_user_message))[0]
        ):
            try:
                for older in await _load_recent_user_messages(
                    user_id, session_id, user_message
                ):
                    if _person_intro_from(_clean(older))[0]:
                        prev_user_message = older
                        break
            except Exception as exc:
                logger.debug("pronoun chain-anchor lookback failed: %s", exc)
    own = _own_words.analyze(user_message)
    # The owner's own verbatim words, indexed beside the facts (exact_words: "what exactly did I say about X", "when did I
    # say it" - ZMB J1 / J2). Post-turn (this runs in a background task on both lanes), bounded, never raises; a turn the
    # speaker gate did not confirm, a pasted block and a question are not indexed (exact_words.index_turn decides).
    try:
        if speaker_verified is not False and not await _memory_opted_out(user_id):
            import exact_words
            await asyncio.wait_for(
                exact_words.index_turn(user_id, user_message, source=source, speaker_verified=speaker_verified), 3.0)
    except Exception as exc:  # noqa: BLE001 - the index is an extra: a turn's facts never wait on it
        logger.debug("memory_extractor: exact-words index skipped (%s)", type(exc).__name__)
    # A spoken correction of a stored value ("Oliver is twenty-five, not twenty-four") supersedes the stored rows in ANY later
    # session, not just this one (value_correction; QA round 5). Evidence only, user-stated, bounded, never raises.
    rewrote = 0
    try:
        import correction_open_relation      # value_correction.apply, then the rows that open on a relation no list holds (#3166)

        rewrote = await correction_open_relation.apply(user_message, user_id, session_id, speaker_verified=speaker_verified, acting=acting,
                                                       own=own.masked)
    except Exception as exc:  # noqa: BLE001 - a correction never costs the turn its other facts
        logger.debug("memory_extractor: value correction skipped (%s)", type(exc).__name__)
    # The pending-correction marker (ZOE_CORRECTION_PENDING_MARKER, default OFF): a correction-shaped turn the rewrite above did not
    # close is served, by turn id, in the member's next packets until a rewrite or a forget. Behind the same gates (identified,
    # on the record, speaker not rejected); no words held; never raises.
    import correction_marker

    await correction_marker.note_turn(user_message, user_id, session_id, speaker_verified=speaker_verified,
                                      rewrote=rewrote if isinstance(rewrote, int) else 0)
    try:
        candidates, guard_drops = _extract_with_drops(
            user_message, assistant_response, prev_user_message=prev_user_message
        )
    finally:
        # Record the current USER turn even when nothing extracts — the next
        # turn's correction/pronoun may anchor to it.
        note_user_turn(user_id, session_id, user_message)
    # Pasted content / another person's speech never reached a template (own_words); the facts it WOULD have
    # produced are counted here under this lane's writer label (reject ledger, ``guard_<reason>``).
    for reason in guard_drops:
        _count_guard_drop(source, reason)
    paste_note = _own_words.pasted_note(own)
    if not candidates and not paste_note:
        return 0
    if await _memory_opted_out(user_id):
        logger.info("memory_extractor: user=%s opted out — dropping %d candidate(s)", user_id, len(candidates))
        return 0

    svc = get_memory_service()
    saved = 0
    base_turn_id = hashlib.sha1(user_message.encode("utf-8", "ignore")).hexdigest()[:16]
    status = "approved" if auto_approve else "pending"

    # ── fact→person linkage hygiene ─────────────────────────────────────────
    # The person-fact candidates carry a bare name slug as ``entity_id`` with
    # ``entity_type="person"`` — which mislabels an unresolved fact as if it were
    # keyed to the people table. Resolve the name to a real ``people.id`` first
    # (person_extractor's convention): resolved → ``person`` + UUID; unresolved →
    # ``person_pending`` + ``slug:``. Only opens a DB when a person-fact is
    # present, so ordinary turns keep their existing (no-DB) fast path.
    person_idx = [i for i, c in enumerate(candidates) if (c.entity_type or "") == "person"]
    resolved_links: dict[int, tuple[str, str]] = {}
    if person_idx:
        from person_extractor import _ensure_db, strict_attach_enabled

        _strict = strict_attach_enabled()  # the ONE flag read for this turn, passed down to every candidate
        _db, _opened = await _ensure_db(None)
        try:
            for i in person_idx:
                c = candidates[i]
                name = (c.title or "").strip() or (c.entity_id or "").replace("_", " ")
                resolved_links[i] = await _resolve_person_link(
                    name, user_id, _db, (own.text if own.changed else user_message) or "", _strict
                )
        finally:
            if _opened and _db is not None:
                try:
                    await _db.close()
                except Exception:
                    pass

    try:
        from memory_quality import is_storable_fact
    except Exception:
        is_storable_fact = lambda _t: (True, "")  # gate unavailable → degrade to plain store

    # Verbatim evidence for every fact mined from this turn. The WHOLE message
    # goes to the store, which scrubs before it cuts; the candidates' own
    # ``source_excerpt`` is pre-cut, which could slice a card number below the
    # scrubber's Luhn check.
    turn_excerpt = " ".join((own.text if own.changed else (user_message or "")).split())
    # Only a verdict is passed on: no verdict = the exact write the lane always made.
    _verdict_kw = {} if speaker_verified is None else {"speaker_verified": speaker_verified}

    for idx, c in enumerate(candidates):
        # Write-quality gate (mem0-style): drop candidates that aren't shaped
        # like a storable personal fact before they reach the store. Conservative
        # — the regex templates already produce structured text, so this only
        # catches genuine non-facts (interrogatives / meta) that slip through.
        storable, reason = is_storable_fact(c.text)
        if not storable:
            _record_quality_reject(source, reason, c.text)
            continue
        user_turn_id = f"{base_turn_id}-{idx}"
        entity_type, entity_id = resolved_links.get(idx, (c.entity_type, c.entity_id))
        # Reconciliation (mem0 ADD/UPDATE/SKIP) — QA review F2: value corrections
        # ("her birthday is actually March 25") were stored as NEW rows and the
        # stale value kept outranking the fix. The search + entity guards
        # (namesake / third-person-name protection) + classify decision now
        # live in memory_quality.reconcile_for_ingest, shared by ALL writers
        # (QA F9). UPDATE → supersede the stale row via review(edit) (links
        # old→new); SKIP → drop the sparser echo; ADD → plain ingest below.
        # reconcile_for_ingest never raises — errors degrade to ADD.
        try:
            from memory_quality import reconcile_for_ingest
            op, target_id = await reconcile_for_ingest(
                svc, c.text, user_id, title=getattr(c, "title", None))
        except Exception as exc:
            logger.debug("reconciliation unavailable (%s) — plain ingest", exc)
            op, target_id = "add", None
        if op in ("skip", "refuse"):          # refuse: the fact re-types a stored subject (memory_quality.kind_conflict)
            continue
        if op == "update" and target_id:
            try:
                new_ref = await svc.review(
                    target_id,
                    decision="edit",
                    edits=c.text,
                    actor=source,
                    note="conversational correction supersede (QA F2)",
                    source_excerpt=turn_excerpt,
                    session_id=session_id,
                    **_verdict_kw,
                    acting=memory_actor.AUTOMATIC,
                )
                if new_ref is not None:
                    saved += 1
                    logger.info(
                        "memory_extractor: superseded %s with correction %s",
                        target_id, _utag(c.text or ""),
                    )
                    continue
            except Exception as exc:
                logger.warning("correction supersede failed (%s) — plain ingest", exc)
        ref = await svc.ingest(
            c.text,
            user_id=user_id,
            source=source,
            session_id=session_id,
            user_turn_id=user_turn_id,
            memory_type=c.memory_type,
            confidence=c.confidence,
            status=status,
            tags=["conversation", "auto_extract"],
            entity_type=entity_type,
            entity_id=entity_id,
            source_excerpt=turn_excerpt,
            **_verdict_kw,
            acting=memory_actor.AUTOMATIC,
        )
        if ref is not None:
            saved += 1
    note_saved = False
    if paste_note:
        # The ONE row a pasted turn may leave behind: "User pasted an email [about <clean subject>]". Writer
        # ``pasted_content`` is a model_from_turn writer and is given NO anchor, so it can never be user_stated;
        # nothing of the pasted body is copied (no excerpt - chat_messages already holds the raw turn). The
        # recall packet labels it "something you pasted".
        try:
            note_ref = await svc.ingest(
                paste_note,
                user_id=user_id,
                source=_own_words.PASTE_NOTE_SOURCE,
                session_id=session_id,
                user_turn_id=f"{base_turn_id}-pasted",
                memory_type="fact",
                confidence=0.5,
                status=status,
                tags=["conversation", "pasted"],
                metadata=dict(provenance="pasted", pasted_kind=own.kind),
                acting=memory_actor.AUTOMATIC,
            )
            note_saved = note_ref is not None
        except Exception as exc:  # noqa: BLE001 - the note is a courtesy; it must never cost the turn
            logger.debug("memory_extractor: paste note skipped (%s)", type(exc).__name__)
    if saved > 0 or note_saved:
        try:
            from zoe_agent import _invalidate_user_facts_cache
            _invalidate_user_facts_cache(user_id)
        except Exception:
            pass
    return saved


__all__ = [
    "MemoryCandidate",
    "extract_candidates",
    "extract_and_ingest",
    "note_user_turn",
    "recall_prev_user_turn",
]

