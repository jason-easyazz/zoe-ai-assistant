"""Implicit supersession: a stated change of state retires the fact it replaces.

Context-manager gap #4 (docs/research/samantha-context-engineering-2026-09-29.md §2
pattern 3, §4 item 4; STALE, arXiv 2605.06527). "Change of plan: I've dropped the
half-marathon. I'm doing a 10k in May instead." used to store two NEW rows and leave
"training for their first half-marathon in March" approved: the shared reconciler
(``memory_quality.classify_against_existing``) only supersedes a same-ATTRIBUTE
"my X is Y" correction or a >=0.92 near-duplicate, and neither describes this turn.

Flag-dark ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` (default OFF, read per call). Off, no caller
reaches this module's write paths. Deterministic: a cue table, a content-token topic
match, a subject guard and one exclusive slot (home). No model call.

* Write time (``memory_digest.run_turn_digest``): a fact that carries a cue, from an
  utterance that carries one, retires the user's older approved facts on the same topic.
  A fact that says something ENDED ("User dropped the half-marathon") is a tombstone:
  it is stored as ``memory_type="state_change"`` so the card never lists it as current.
* Nightly (``memory_digest._implicit_conflict_pass`` in the dreaming cycle): the same
  rule over stored pairs, plus a differing home-slot value, capped per user per run.

* The owner's own retraction / correction is paired by KEY, not by words (``owner_key_match``): the
  same subject (``same_subject``) and the same attribute (``attributes_of`` slot, or the object the
  retraction names plus its predicate) retire the older row BY ID whatever else the older sentence
  says. "User no longer gets migraines" retires "User has been getting migraines most afternoons
  lately" although the older row is mostly other words (the overlap rule needs half of THEM).

The old row is never deleted: ``status=superseded``, ``superseded_by_id``, ``invalid_at``
(epoch seconds: where the successor's ``valid_from`` begins) and ``expired_at``; the successor
gets ``supersedes_id`` and ``valid_from`` (``memory_temporal``: the stated event time, else
its ``added_ts``) via ``MemoryService.supersede_by``. Ordinary reads hide ``superseded``
(``memory_service._BLOCKED_READ_STATUSES``); a history question ("where did I live before?")
and ``search(as_of=...)`` read them.
"""
from __future__ import annotations

import memory_actor
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

import memory_temporal
from typed_env import env_bool

logger = logging.getLogger(__name__)

from user_model_card import ALLOWED_TYPES, STATE_CHANGE

ENV = "ZOE_MEMORY_IMPLICIT_SUPERSEDE"
ACTOR = "implicit_supersede"
MAX_PER_FACT = 3          # write time: older rows one new fact may retire
NIGHTLY_CAP = 10          # nightly: rows retired per user per run
SCAN_LIMIT = 2000         # approved rows read per user (list_by_status slices after reading)
# Topic match (see same_topic): the change must share at least half of the SMALLER topic
# (the containment rule memory_digest._loop_is_dup applies at 0.6 to paraphrases; lower
# here because a change usually names only the object: "dropped the half-marathon") AND
# name at least half of the OLD fact's topic, so one shared word cannot retire a longer
# fact that is mostly about something else.
MIN_CONTAINMENT = 0.5
MIN_OLD_COVERAGE = 0.5
# Rows a change may retire: the person-fact types the card lists. Emotional moments,
# notes, open loops, insights and earlier tombstones (STATE_CHANGE) are left alone.
TARGET_TYPES = ALLOWED_TYPES


def enabled() -> bool:
    """Per-call env read through the canonical bool parse (default OFF)."""
    from typed_env import env_bool

    return env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False)


@dataclass(frozen=True)
class Cue:
    name: str
    kind: str                 # "end" = something stopped; "swap" = something replaced it
    pattern: re.Pattern[str]
    fact_level: bool = True   # False = utterance-only ("change of plan" never reaches a fact)


def _c(name: str, kind: str, rx: str, fact_level: bool = True) -> Cue:
    return Cue(name, kind, re.compile(rx, re.I), fact_level)


# The cue table. Negative lookarounds carry the everyday non-change senses, each pinned
# by a test: "dropped my keys / the kids off", "stopped at the shops", "got used to it".
CUES: tuple[Cue, ...] = (
    _c("change of plan", "swap", r"\bchange of plans?\b", fact_level=False),
    _c("dropped", "end", r"\bdropped\b(?!\s+(?:(?:my|the|his|her|their|a|an)\s+)?"
       r"(?:keys?|phone|wallet|glass|cup|plate|bag|ball|kids?|children|son|daughter|"
       r"off|by|in|round|over)\b)"),
    _c("no longer", "end", r"\bno longer\b"),
    _c("not anymore", "end", r"\b(?:not|n't|never)\b[^.!?]{0,40}?\bany ?more\b"),
    _c("stopped", "end", r"\bstopped\b(?!\s+(?:at|by|in|for|off|over|to)\b)"),
    _c("quit", "end", r"\bquit\b"),
    _c("gave up", "end", r"\bg(?:ave|iven) up\b"),
    _c("cancelled", "end", r"\bcancel(?:l)?ed\b"),
    _c("used to", "end", r"(?<!\bget )(?<!\bgot )(?<!\bam )(?<!\bis )(?<!\bare )(?<!\bbe )"
       r"(?<!'m )(?<!\bwas )(?<!\bbeen )\bused to\b"),
    _c("moved from", "swap", r"\bmoved (?:away )?from\b"),
    _c("moved to", "swap", r"\bmoved (?:\w+ )?to\b"),
    _c("instead", "swap", r"\binstead\b"),
    _c("switched to", "swap", r"\bswitched (?:over )?to\b"),
    _c("changed to", "swap", r"\bchanged (?:it |that |this )?to\b"),
    _c("rather than", "swap", r"\bnow\b[^.!?]{0,60}?\brather than\b"),
    # A CORRECTION is a change of state with no change verb: "Actually, I got that
    # wrong — my mum lives in Bendigo, not Ballarat." Utterance-only: the new fact
    # ("User's mum lives in Bendigo") carries no cue word, so it acts through the
    # same-topic / exclusive-slot match in memory_digest + supersede_for_turn
    # instead (measured 2026-10-04: the word-overlap dedup dropped the corrected
    # fact as a duplicate of the one it replaces, in every day-sim run).
    _c("correction", "swap",
       r"^\s*(?:actually|wait|sorry|no)\b[^.!?]{0,80}?\b(?:wrong|meant|mistake|"
       r"not(?!\s+(?:sure|really|yet|bad|much|quite|too|that|so|very|just|only|even)\b))\b"
       r"|\bi (?:got|had) (?:that|it) wrong\b|\bi was wrong\b|\bmy (?:mistake|bad)\b"
       r"|\bthat'?s (?:wrong|not right|incorrect)\b|\bi meant\b|\bcorrection\b",
       fact_level=False),
)
# "Tea instead of coffee this morning" is a one-off substitution, not a change of state.
_ONE_OFF = re.compile(r"\b(?:today|tonight|this (?:morning|afternoon|evening)|yesterday|"
                      r"just now|for (?:breakfast|lunch|dinner))\b", re.I)
_ONE_OFF_CUES = frozenset({"instead", "rather than"})


def utterance_cue(text: str) -> Optional[str]:
    """The first cue in the user's own words, or None."""
    for cue in CUES:
        if cue.pattern.search(text or ""):
            return cue.name
    return None


def fact_cue(text: str) -> Optional[Cue]:
    """The cue a stored fact itself carries (an 'end' cue wins over a 'swap'), or None."""
    hits = [c for c in CUES if c.fact_level and c.pattern.search(text or "")]
    hits = [c for c in hits if not (c.name in _ONE_OFF_CUES and _ONE_OFF.search(text or ""))]
    return next((c for c in hits if c.kind == "end"), hits[0] if hits else None)


def _utterance_swap(cue: Optional[str]) -> Optional[Cue]:
    """The acting cue for a change row whose text carries none: the utterance's own
    cue as a swap (the row replaces what it matched), or None when there was no cue."""
    if not cue:
        return None
    for c in CUES:
        if c.name == cue:
            return Cue(c.name, "swap", c.pattern, c.fact_level)
    return Cue(cue, "swap", re.compile(r"(?!x)x"), False)


# "used to <verb>" is a change of STATE only for the row that verb is about: "used to live in Perth" ends "lives in
# Perth"; "used to love Perth" is a reminiscence and ends nothing about where the person lives (the 2026-10-05
# fidelity audit's S4: a newer "used to love <city>" retired the current "lives in <city>"). The verb after the
# cue must be the old row's own (irregular verbs by their forms).
_USED_TO_VERB = re.compile(r"\bused to\s+(?:not\s+)?([a-z]+)", re.I)
_IRREGULAR_FORMS = dict(be=("is", "am", "are", "was", "were", "been"), have=("has", "have", "had"),
                        do=("does", "did"), go=("goes", "went"))


def cue_applies(cue_name: str, new: str, old: str) -> bool:
    """May the cue ``cue_name`` in ``new`` retire ``old``? Only "used to" is conditional (see above); a fact whose
    "used to" verb cannot be read keeps the cue's old behaviour."""
    if cue_name != "used to":
        return True
    m = _USED_TO_VERB.search(new or "")
    if not m:
        return True
    verb = m.group(1).lower()
    words = re.findall(r"[a-z']+", (old or "").lower())
    if verb in _IRREGULAR_FORMS:
        return any(w in _IRREGULAR_FORMS[verb] for w in words)
    stem = verb[:-1] if verb.endswith("e") else verb
    return any(w.startswith(stem) for w in words)


def changes_existing(fact: str, rows: Iterable[Any], cue: Optional[str] = None) -> bool:
    """Does this cue-less fact replace an approved row (same topic, the exclusive home slot,
    or - given the turn's ``cue`` - the same one-valued attribute slot)? Used by the turn digest
    so the word-overlap dedup cannot drop a corrected fact as a duplicate of the row it retires.
    Only a flag: the retirement itself is decided (and authority-gated) by ``supersede_for_turn``."""
    swap = _utterance_swap(cue)
    for old in rows:
        if not _is_target(getattr(old, "metadata", None) or {}):
            continue
        text = getattr(old, "text", "") or ""
        if exclusive_conflict(fact, text) or same_topic(fact, text):
            return True
        if swap is not None and owner_key_match(fact, text, swap):
            return True
    return False


def is_tombstone(text: str) -> bool:
    """True for a fact that says something ENDED ("User dropped the half-marathon")."""
    cue = fact_cue(text)
    return cue is not None and cue.kind == "end"


# ── Same-topic matcher ───────────────────────────────────────────────────────────
# Words that name the change or the verb frame, never the thing: a shared "doing" or
# "training" says nothing about whether two facts are about the same race.
_FRAME_WORDS = frozenset({
    "dropped", "longer", "anymore", "stopped", "quit", "gave", "given", "cancelled",
    "canceled", "used", "moved", "away", "instead", "switched", "changed", "rather",
    "change", "plan", "plans", "doing", "going", "training", "planning", "started",
    "starting", "first", "currently", "still", "every", "really", "does", "done",
    "want", "wants", "wanted", "some", "them", "then", "than", "also", "again",
    # frequency, not topic ("eats meat most days")
    "most", "days", "usually", "often", "always", "sometimes", "never", "much", "many",
    "more", "less", "lots",
})


def _fold_token(t: str) -> str:
    """One topic token's canonical form: no possessive 's, plural 's' folded ("lives" = "live")."""
    t = t.removesuffix("'s")
    if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
        t = t[:-1]
    return t


def topic_tokens(text: str) -> set[str]:
    """Content tokens minus memory_digest's stopwords (which include time words) and the
    change/verb frame, plural 's' folded ("lives" = "live"). A token with a digit counts
    at any length ("10k", "5k")."""
    from memory_digest import _AFFECT_STOPWORDS

    out = set()
    for t in re.findall(r"[a-z0-9']+", (text or "").lower()):
        t = t.removesuffix("'s")
        if not (len(t) > 3 or (len(t) >= 2 and any(ch.isdigit() for ch in t))):
            continue
        if t in _AFFECT_STOPWORDS or t in _FRAME_WORDS:
            continue
        out.add(_fold_token(t))
    return out


def _relations(text: str) -> frozenset[str]:
    from memory_gate import _EVT_REL

    return frozenset(m.lower().rstrip("s")
                     for m in re.findall(rf"\b{_EVT_REL}\b", text or "", re.I))


# ── Whose fact is it? (the named person) ─────────────────────────────────────────
# The subject of a fact is the user, a relation of the user ("User's friend Dana"), or a
# named person. "User's friend Dana lives in Hobart" and "User's friend Leo lives in Perth"
# share the owner ("user") and the relation ("friend"): until 2026-10-06 that was the whole
# key, so the nightly pass read them as ONE subject with two homes and retired the older
# (bake-off verification X1: 5 of 20 friend facts retired on a real run). A name is read
# WHOLE, never as a substring, with the token reader named_relations uses (the same
# whole-name discipline as memory_gate.person_names_in_question, the recall floor's matcher).
_NOT_A_PERSON = frozenset({"he", "her", "his", "him", "user", "users", "i", "my", "our"})


# A group noun lists the subject's dependents ("Dana has two kids, Mika and Biscuit"): those names extend a fact,
# they do not change whose fact it is.
_GROUP_RELATIONS = frozenset({"kid", "kids", "child", "children", "sons", "daughters", "parent", "parents",
                              "sibling", "siblings", "grandparents", "in-laws", "family"})


def _name_pattern() -> str:
    from named_relations import _TOKEN

    return rf"{_TOKEN}(?: {_TOKEN})?"


def _is_person_token(tok: str) -> bool:
    from memory_gate import _EVT_REL, _NOT_A_NAME as function_words
    from named_relations import _NOT_A_NAME as nationalities

    low = tok.lower()
    return not (low in _NOT_A_PERSON or low in function_words or low in nationalities
                or re.fullmatch(_EVT_REL, low, re.I))


def _clean_name(raw: str) -> str:
    """A matched name as casefolded whole tokens, or "" when its first token is not a person's."""
    toks = raw.split()
    if not toks or not _is_person_token(toks[0]):
        return ""
    if len(toks) == 2 and not _is_person_token(toks[1]):
        toks = toks[:1]
    return " ".join(toks).casefold()


def subject_names(text: str) -> frozenset[str]:
    """The named people a fact is about, as casefolded WHOLE names: a leading name
    ("Dana lives in Hobart", "Dana Whitfield's mum ..."), a possessive ("Dana's job"),
    and the names that follow a relation noun ("User's friend Dana", "my sisters Ana and
    Bea"). The user, pronouns, relation nouns and function words are never names."""
    from memory_gate import _EVT_REL

    t = (text or "").strip()
    if not t:
        return frozenset()
    name = _name_pattern()
    found: list[str] = []
    m = re.match(rf"(?:the\s+)?(?P<n>{name})(?!\w)", t)
    if m:
        found.append(m.group("n"))
    found += [m.group("n") for m in re.finditer(rf"(?P<n>{name})['’]s(?!\w)", t)]
    for m in re.finditer(
            rf"\b(?i:(?P<rel>{_EVT_REL})(?:\s+(?:named|called))?)\s+(?P<n>{name}"
            rf"(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*&\s*){name})*)", t):
        if m.group("rel").lower() in _GROUP_RELATIONS:
            continue                      # "Dana has two kids Mika": the kids are Dana's, not who the fact is about
        found += re.findall(name, m.group("n"))
    return frozenset(n for n in (_clean_name(x) for x in found) if n)


def names_compatible(a: Iterable[str], b: Iterable[str]) -> bool:
    """May two fact subjects be the SAME people? Both name nobody, or every name on each
    side has a partner on the other that is the same name or extends it by whole tokens
    ("Dana" ~ "Dana Whitfield"; "Dana" is not "Leo", "Whitfield" is not "Dana Whitfield").
    One side naming someone the other does not is NOT the same subject: a retirement is
    never a guess about who a fact is about."""
    left, right = [tuple(x.split()) for x in a], [tuple(x.split()) for x in b]

    def pair(x: tuple, y: tuple) -> bool:
        n = min(len(x), len(y))
        return x[:n] == y[:n]

    return (all(any(pair(x, y) for y in right) for x in left)
            and all(any(pair(x, y) for x in left) for y in right))


def subject_key(text: str) -> tuple[str, frozenset[str], frozenset[str]]:
    """(owner, relation words, named people). Two facts must share it (``same_subject``):
    the user's home is not their sister's, "Tom quit" says nothing about the user, and
    "User's friend Dana" is not "User's friend Leo"."""
    t = (text or "").strip()
    first = re.match(r"(?:the\s+)?([A-Za-z]+)", t, re.I)
    owner = first.group(1).lower() if first else ""
    owner = "user" if owner in {"user", "i", "my"} else owner
    return owner, _relations(t), subject_names(t)


# Relations a person has ONE of: "User's mum lives in Bendigo" corrects "User's mum Ingrid
# lives in Ballarat" whether or not the correction repeats her name. For every other relation
# ("friend", "sister", "kids"...) the name is what tells the people apart.
_ONE_PER_PERSON = frozenset({
    "mum", "mom", "mother", "dad", "father", "wife", "husband", "partner", "boyfriend",
    "girlfriend", "fiancé", "fiancée", "fiance", "fiancee", "boss", "nan", "nana", "gran",
    "grandma", "grandmother", "grandpa", "grandfather"})


def facts_compatible(a: str, b: str) -> bool:
    """Do two fact texts name compatible people (``names_compatible``)? A side that names
    nobody still matches when every relation both facts carry is a one-per-person one."""
    na, nb = subject_names(a), subject_names(b)
    if names_compatible(na, nb):
        return True
    if bool(na) != bool(nb):          # one side names nobody
        rels = _relations(a) | _relations(b)
        return bool(rels) and rels <= _ONE_PER_PERSON
    return False


def same_subject(a: str, b: str) -> bool:
    """Are two fact texts about the same subject? Owner and relations equal, the named
    people compatible (``facts_compatible``)."""
    ka, kb = subject_key(a), subject_key(b)
    return ka[0] == kb[0] and ka[1] == kb[1] and facts_compatible(a, b)


# ── What is it about? (the attribute) ────────────────────────────────────────────
# A person has one home and one job; a move says nothing about the job. The closed
# vocabulary below is the attributes the card and the authority wall already tell apart
# (``memory_authority.kind_of``); a fact may carry several ("works at the dog groomer").
_ATTRIBUTES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(rx, re.I)) for name, rx in (
        ("home", r"\b(?:lives?|living|based|settled|resides?)\s+(?:in|at|near|on)\b"
                 r"|\bmoved\s+(?:away\s+)?from\b|\bhome\s*(?:town|address)?\b|\baddress\b"),
        ("job", r"\bworks?\b|\bworked\b|\bworking\b|\bjob\b|\bemploy|\bcareer\b|\boccupation\b|"
                r"\bprofession\b|\bretired\b|\bresigned\b|\bhired\b|\bpromoted\b"),
        ("birthday", r"\bbirthday\b|\bborn\b|\bdob\b"),
        ("age", r"\byears? old\b|\baged?\s+\d"),
        ("pet", r"\b(?:dog|cat|puppy|kitten|pet|rabbit|bird|horse|fish)s?\b"),
        ("school", r"\b(?:studies|studying|studied|attends?|attended|school|universit|college|degree)"),
        ("health", r"\ballerg|\bintoleran|\bdiagnos|\bmedicat"),
        ("status", r"\b(?:single|married|engaged|divorced|widowed|dating)\b"),
    ))


def attributes_of(text: str) -> frozenset[str]:
    """The attributes a fact states, from the closed vocabulary above (empty = unclassified)."""
    t = text or ""
    out = {name for name, rx in _ATTRIBUTES if rx.search(t)}
    if _HOME.search(t):
        out.add("home")
    return frozenset(out)


def same_attribute(new: str, old: str) -> bool:
    """False only when BOTH facts state a classified attribute and the two sets are
    disjoint ("moved to Perth" [home] against "works at a bakery" [job])."""
    a, b = attributes_of(new), attributes_of(old)
    return not (a and b) or bool(a & b)


def _subject_tokens(text: str) -> set[str]:
    """The folded tokens of a fact's subject (relation words, names): the subject is
    compared by ``same_subject``, so it must not also count as shared TOPIC."""
    out: set[str] = set()
    for rel in _relations(text):
        out |= {_fold_token(rel), rel}
    for name in subject_names(text):
        for tok in name.split():
            out |= {_fold_token(tok), tok}
    return out


def same_topic(new: str, old: str) -> bool:
    """Deterministic same-topic test (thresholds above; no model). The subject must match
    (``same_subject``), the attribute must not differ (``same_attribute``), and the
    SUBJECT's own words never count as shared topic: "User's friend Ines moved to Perth"
    and "User's friend Ines works at a bookbinder" share a friend and a name, not a topic
    (bake-off verification X2: a friend's move retired the friend's job on 2 of 3 seeds)."""
    if not same_subject(new, old) or not same_attribute(new, old):
        return False
    a = topic_tokens(new) - _subject_tokens(new)
    b = topic_tokens(old) - _subject_tokens(old)
    shared = a & b
    if not shared:
        return False
    return (len(shared) / min(len(a), len(b)) >= MIN_CONTAINMENT
            and len(shared) / len(b) >= MIN_OLD_COVERAGE)


# The one mutually exclusive slot: where the user lives. A person has one home, so a
# newer different value retires the older one ("moved to Perth" vs "lives in Geraldton").
_PLACE = r"[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)*"
_HOME = re.compile(rf"\b(?:lives?|living|based|settled)\s+in\s+(?P<a>{_PLACE})"
                   rf"|\bmoved\s+(?:\w+\s+)?to\s+(?P<b>{_PLACE})")


def home_value(text: str) -> Optional[str]:
    """The current home a fact asserts, or None (a past or negated home is not one)."""
    if is_tombstone(text):
        return None
    m = _HOME.search(text or "")
    if not m:
        return None
    return (m.group("a") or m.group("b") or "").strip().lower() or None


def exclusive_conflict(new: str, old: str) -> bool:
    nv, ov = home_value(new), home_value(old)
    return bool(nv and ov and nv != ov and same_subject(new, old))


def _is_target(meta: dict[str, Any]) -> bool:
    tags = str(meta.get("tags") or "").split(",")
    return (str(meta.get("status") or "") == "approved"
            and str(meta.get("memory_type") or "fact") in TARGET_TYPES
            and STATE_CHANGE not in tags)


# ── The owner's retraction / correction: paired by KEY, not by words ─────────────
# The overlap rule (``same_topic``) asks that the change name half of the OLD fact's words, so a
# retraction that names only the thing ("User no longer gets migraines") never reached an older
# sentence with three other content words ("...has been getting migraines most afternoons
# lately"): the owner's word was stored approved beside the row it ended, and the older row kept
# being served (found by the day-sim 6n agent, #1916). When the new row is the OWNER'S word, the
# pair is decided by the key instead: (subject, attribute) - who the fact is about and what
# about them it states - never by how much of the sentence is shared.
#
#   slot       a correction / change on a classified one-valued attribute (home, birthday, age,
#              job): the same set of attributes on the same subject
#   retraction an "ended" fact ("User no longer gets migraines"): the older row states the same
#              predicate (the verb after the cue, by stem) and everything the retraction names
SLOT_ATTRIBUTES = frozenset({"home", "birthday", "age", "job"})
# Words after an end cue that do not name a predicate ("is no longer DOING the ...", "quit THE ...").
_NOT_A_PREDICATE = frozenset({
    "the", "a", "an", "my", "his", "her", "their", "our", "to", "any", "this", "that", "these",
    "those", "doing", "being", "having", "going", "been", "be", "do", "does", "did", "have",
    "has", "had", "is", "are", "was", "were", "am", "it", "them", "so", "at", "in", "on", "for"})
_LIGHT_VERBS = frozenset({"get", "take", "make", "need", "keep", "feel", "see", "use", "want", "like", "go"})
_PREDICATE_AFTER_END = re.compile(
    r"\b(?:no longer|(?:not|n't|never)\b[^.!?]{0,40}?\bany ?more|stopped|quit|gave up|given up|"
    r"cancel(?:l)?ed|dropped)\s+(?P<v>[a-z]+)", re.I)


def is_owner_word(meta: Optional[dict[str, Any]], text: str = "") -> bool:
    """Is this row the OWNER'S word (``memory_authority``: a stated or derived user class, so a
    model's guess and an unconfirmed panel voice never qualify)? Legacy rows derive their class."""
    try:
        import memory_authority as ma

        return ma.RANK[ma.row_class(meta or {}, text)] >= ma.DERIVED_RANK
    except Exception:  # noqa: BLE001 - a matcher outage never retires anything
        return False


def _predicate_stem(text: str) -> str:
    """The stem of the verb an 'ended' fact ends ("no longer GETS migraines", "stopped GETTING
    migraines" -> "get"); "" when the cue is followed by an object or an auxiliary."""
    m = _PREDICATE_AFTER_END.search(text or "")
    if not m or m.group("v").lower() in _NOT_A_PREDICATE:
        return ""
    from memory_authority import _stem

    return _stem(m.group("v"))


# The REASON an ended thing ended ("... since switching to new glasses") is not the thing that ended.
_REASON_CLAUSE = re.compile(
    r"\b(?:since|because|after|once|as a result|thanks to|due to|owing to|following|when|now that|"
    r"ever since|by)\b.*$", re.I)


def _retraction_object(text: str, predicate: str) -> set[str]:
    """What an 'ended' fact names: its topic tokens minus the subject's own words, the predicate and
    the reason clause."""
    from memory_authority import _stem

    out = topic_tokens(_REASON_CLAUSE.sub("", text or "")) - _subject_tokens(text)
    return {t for t in out if not (predicate and _stem(t) == predicate)}


def owner_key_match(new: str, old: str, cue: Optional[Cue]) -> str:
    """The reason ("slot:home", "retraction") the OWNER'S fact ``new`` retires ``old`` by the
    (subject, attribute) key, or "". The caller checks ``is_owner_word`` and the old row's
    ``_is_target``; the word overlap between the two sentences is never consulted."""
    if cue is None or not same_subject(new, old):
        return ""
    if cue.kind == "swap":
        attrs = attributes_of(new)
        if attrs and attrs == attributes_of(old) and attrs <= SLOT_ATTRIBUTES:
            # a second job is not a replaced one: "job" needs the change in the fact's own words
            # or the owner's explicit correction, not just a cue elsewhere in the turn
            if attrs == {"job"} and not (cue.fact_level or cue.name == "correction"):
                return ""
            return "slot:" + "+".join(sorted(attrs))
        return ""
    if not same_attribute(new, old):
        return ""
    predicate = _predicate_stem(new)
    if not predicate:
        return ""        # no predicate named: only the overlap rule may pair it
    from memory_authority import _stem

    old_stems = {_stem(w) for w in re.findall(r"[a-z']+", (old or "").lower())}
    if predicate not in old_stems:
        return ""
    obj = _retraction_object(new, predicate)
    # a light verb ("gets", "has") is not the thing that ended: it needs an object ("quit smoking" does not)
    if not obj and predicate in _LIGHT_VERBS:
        return ""
    if obj <= topic_tokens(old):
        return "retraction"
    return ""


# ── Write time ──────────────────────────────────────────────────────────────────

async def supersede_for_turn(svc, user_id: str, cue: str, written: Iterable[Any]) -> dict:
    """Retire older same-topic facts for the rows ONE turn just wrote.

    ``written`` are the MemoryRefs the turn stored; only rows whose own text carries a
    cue act. A tombstone's older row is linked to the turn's replacement when the turn
    wrote exactly one swap-cue fact ("…a 10k in May instead"), else to the tombstone.
    Never raises; returns ``{"superseded": n, "new": id8 or ""}``."""
    out: dict[str, Any] = {"superseded": 0, "new": ""}
    try:
        refs = [r for r in written if r is not None and getattr(r, "id", None)]
        # A written row acts through its OWN cue word, or — when the turn's utterance
        # carried a cue — through the topic / exclusive-slot match that admitted it
        # (``changes_existing`` in memory_digest): a corrected fact has no cue word.
        by_utterance = _utterance_swap(cue)
        acting = [(r, fact_cue(r.text or "") or by_utterance) for r in refs]
        acting = [(r, c) for r, c in acting if c is not None]
        if not acting:
            return out
        swaps = [r for r, c in acting if c.kind == "swap"]
        replacement = swaps[0] if len(swaps) == 1 else None
        own = {r.id for r in refs}
        rows = await svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT)
        taken: set[str] = set()
        retired: list[tuple[str, str]] = []  # (old, successor) texts, for the open loops
        for ref, c in sorted(acting, key=lambda rc: rc[1].kind != "end"):
            by = replacement if (c.kind == "end" and replacement is not None) else ref
            hits = 0
            for old in rows:
                if hits >= MAX_PER_FACT:
                    break
                if old.id in own or old.id in taken or not _is_target(old.metadata or {}):
                    continue
                why = ""
                if not (same_topic(ref.text, old.text) or exclusive_conflict(ref.text, old.text)):
                    # not the same words: is it the owner's word about the same (subject, attribute)?
                    if not is_owner_word(ref.metadata, ref.text):
                        continue
                    why = owner_key_match(ref.text, old.text, c)
                    if not why:
                        continue
                if not cue_applies(c.name, ref.text, old.text):
                    continue
                if await svc.supersede_by(user_id, old.id, by.id, actor=ACTOR,
                                          note=f"implicit change ({c.name}{'; key ' + why if why else ''})", acting=memory_actor.AUTOMATIC):
                    taken.add(old.id)
                    retired.append((old.text, by.text))
                    hits += 1
                    out["new"] = out["new"] or str(by.id)[:8]
        out["superseded"] = len(taken)
        if taken:
            logger.info("MEMORY_SUPERSEDE user=%s cue=%s superseded=%d new=%s",
                        user_id, cue, len(taken), out["new"])
            from open_loop_lifecycle import resolve_for_supersede

            await resolve_for_supersede(user_id, retired, ended=True, source="turn")
    except Exception as exc:  # the write path must never fail on this
        logger.warning("implicit supersede failed user=%s: %s", user_id, type(exc).__name__)
    return out


# ── Nightly ─────────────────────────────────────────────────────────────────────

def survivor_key(row: Any, turn_said: Optional[dict] = None) -> tuple:
    """Sort key for "which of two conflicting rows survives" with ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on: AUTHORITY first
    (``memory_authority.row_rank``, the ranking ``review(edit)`` and ``supersede_by`` apply: user-stated > confirmed >
    inferred), then when it was said (``memory_temporal.said_order_key``: said time, then arrival, then id). A
    higher-authority row is never the "older" of a pair because of time alone; time decides only between equals."""
    import memory_authority as ma

    meta = getattr(row, "metadata", None) or {}
    return (ma.row_rank(meta, getattr(row, "text", "") or ""),) + memory_temporal.said_order_key(meta, row.id, turn_said)


def conflict_pairs(rows: list[Any], said_order: Optional[bool] = None) -> list[tuple[Any, Any, str]]:
    """Pure: ``(newer, older, reason)`` for every approved pair where the newer row
    carries a change cue on the older row's topic, or asserts a different home.
    Survivor first (``survivor_key``): the higher-authority row leads whatever its time, so a late-approved confirmed
    statement still retires a later inference and an inference never retires the owner's words; between rows of equal
    authority, by when each was SAID (a row's ``said_at``, else its arrival), so a statement that arrived late (a pendant
    recording approved days later) is never the "newer" of a pair with one the person made after it; equal said times
    fall back to arrival, then the id. An older row appears once (paired with its newest retirer).
    The said-time order is ``ZOE_MEMORY_IMPLICIT_SUPERSEDE``'s (``said_order``: the caller's answer, ``None`` = read it here,
    once): off is main's order exactly (``added_at`` text, then the id)."""
    approved = [r for r in rows if str((r.metadata or {}).get("status")) == "approved"]
    if not (env_bool("ZOE_MEMORY_IMPLICIT_SUPERSEDE", False) if said_order is None else said_order):
        live = sorted(approved, key=lambda r: (str((r.metadata or {}).get("added_at") or ""), r.id), reverse=True)
    else:
        turn_said = memory_temporal.turn_said_times(r.metadata or {} for r in approved)   # same-turn rows tie: arrival decides
        live = sorted(approved, key=lambda r: survivor_key(r, turn_said), reverse=True)
    pairs: list[tuple[Any, Any, str]] = []
    retired: set[str] = set()
    for i, newer in enumerate(live):
        if newer.id in retired:
            continue
        cue = fact_cue(newer.text or "")
        if cue is None and home_value(newer.text or "") is None:
            continue
        for older in live[i + 1:]:
            if older.id in retired or not _is_target(older.metadata or {}):
                continue
            if cue is not None and same_topic(newer.text, older.text) and cue_applies(cue.name, newer.text, older.text):
                reason = cue.name
            elif exclusive_conflict(newer.text, older.text):
                reason = "home"
            elif (cue is not None and is_owner_word(newer.metadata, newer.text)
                  and cue_applies(cue.name, newer.text, older.text)
                  and owner_key_match(newer.text, older.text, cue)):
                reason = f"{cue.name}; key"
            else:
                continue
            pairs.append((newer, older, reason))
            retired.add(older.id)
    return pairs


async def nightly_conflict_pass(svc, user_id: str, *, cap: int = NIGHTLY_CAP,
                                dry_run: bool = False) -> dict:
    """Supersede implicit conflicts in one user's approved facts, at most ``cap``.
    Idempotent: a retired row is no longer approved, so a second run finds nothing.
    ``dry_run`` counts pairs and writes nothing (the operator's first run)."""
    rows = await svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT)
    pairs = conflict_pairs(rows)
    done = 0
    retired: list[tuple[str, str]] = []
    for newer, older, reason in pairs:
        if done >= cap or dry_run:
            break
        if await svc.supersede_by(user_id, older.id, newer.id, actor=ACTOR,
                                  note=f"nightly implicit conflict ({reason})", acting=memory_actor.AUTOMATIC):
            done += 1
            retired.append((older.text, newer.text))
    if retired:
        from open_loop_lifecycle import resolve_for_supersede

        await resolve_for_supersede(user_id, retired, ended=True, source="nightly")
    logger.info("MEMORY_CONFLICT_PASS user=%s pairs=%d superseded=%d%s", user_id,
                len(pairs), done, " dry_run=1" if dry_run else "")
    return {"pairs": len(pairs), "superseded": done}


# ── Retirement BY CLAIM KEY (ZOE_STRUCTURAL_CLAIMS) ─────────────────────────────────────────────────────────
# The owner's retraction / correction pairs an older row by the (subject, predicate, value) KEY of the extractor's claim
# rows (``structural_claims.retires``) - decided from stored fields, in any language, never from the words of the two
# sentences. An older row with no claim row of its own (every row written before this) falls back to the text key
# (``owner_key_match``), so enforcing it never costs a pairing the lexical path would have made. The older row is retired
# by id with ``supersede_by`` (invalidate, never delete; both timelines: ``invalid_at`` = the new row's ``valid_from``,
# ``expired_at`` = now). ``shadow`` logs what WOULD be retired and changes nothing; ``off`` does nothing.

async def retire_by_claims(svc, user_id: str, entries: Iterable[tuple[Any, Any]]) -> dict:
    """``entries``: ``[(ref or None, Claim)]`` - the rows this turn wrote (with their claim rows) plus the turn's consumed
    denials (``None``: "not Ballarat" has no row of its own). Returns ``{"retired": n, "would": n}``. Never raises."""
    out = {"retired": 0, "would": 0}
    try:
        import structural_claims as sc

        mode = sc.mode()
        if mode == sc.OFF:
            return out
        rows_in = [(r, c) for r, c in entries if c is not None]
        acts = [(r, c) for r, c in rows_in
                if c.mod == "asserted" and c.tense != "future"
                and (c.pol in ("negate", "ended") or c.pred in sc.SLOT_PREDICATES)]
        if not acts:
            return out
        writers = [r for r, _ in rows_in if r is not None]

        def owners_word(r: Any) -> bool:
            # the row's class says so; in shadow the lexical class may not (it cannot read this language), so the structural
            # label stands in - to LOG what enforce would retire, never to retire
            return is_owner_word(r.metadata, r.text) or (
                mode == sc.SHADOW and str((r.metadata or {}).get("claim_structural") or "") in ("promote", "anchor"))

        if not writers or not any(owners_word(r) for r in writers):
            return out        # only the OWNER'S word retires a row (a model's guess never does)
        own = {r.id for r in writers}
        rows = await svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT)
        taken: set[str] = set()
        retired: list[tuple[str, str]] = []
        reasons: list[str] = []
        for ref, c in acts:
            by = ref or next((w for w, wc in rows_in if w is not None and wc.pred == c.pred), writers[0])
            hits = 0
            for old in rows:
                if hits >= MAX_PER_FACT:
                    break
                if old.id in own or old.id in taken or not _is_target(old.metadata or {}):
                    continue
                old_claim = sc.claim_from_metadata(old.metadata)
                why = sc.retires(c, old_claim) if old_claim is not None else ""
                if not why and old_claim is None and ref is not None:
                    cue = Cue("claim", "end" if c.pol in ("negate", "ended") else "swap", re.compile(r"(?!x)x"), False)
                    why = owner_key_match(ref.text, old.text, cue)
                if not why:
                    continue
                hits += 1
                taken.add(old.id)
                reasons.append(why.split(":")[0])
                if mode == sc.ENFORCE:
                    if await svc.supersede_by(user_id, old.id, by.id, actor=ACTOR, note=f"claim key ({why})", acting=memory_actor.AUTOMATIC):
                        out["retired"] += 1
                        retired.append((old.text, by.text))
                    else:
                        taken.discard(old.id)
                else:
                    out["would"] += 1
        if taken:
            logger.info("STRUCTURAL_RETIRE mode=%s user=%s %s=%d keys=%s", mode, user_id,
                        "retired" if mode == sc.ENFORCE else "would_retire", len(taken), ",".join(sorted(set(reasons))))
        if retired:
            from open_loop_lifecycle import resolve_for_supersede

            await resolve_for_supersede(user_id, retired, ended=True, source="claim")
    except Exception as exc:  # noqa: BLE001 - the write path must never fail on this
        logger.warning("claim-key retirement failed user=%s: %s", user_id, type(exc).__name__)
    return out

