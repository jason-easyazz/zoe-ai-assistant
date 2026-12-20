"""person_extractor.py — Extract person facts from conversation text.

Dual fan-out: PostgreSQL (structured tables) + MemPalace (semantic recall).
Called from chat, voice, journal, notes, and the introduction flow.

Entity ID strategy:
- If person exists in people table → entity_id = DB UUID
- If person unknown → entity_id = name slug, entity_type = 'person_pending'

Every write also recalculates health_score and increments notification_count.
"""

import memory_actor
import logging
from log_redaction import utterance_tag as _utag  # logs carry a tag, never fact/turn text
import os
import re
import unicodedata
import uuid
from datetime import datetime
from typing import Optional

from user_filters import is_unidentified

logger = logging.getLogger(__name__)

# ── Temporal-relationships flag (default OFF) ─────────────────────────────────
#
# When OFF (default), ``_write_relationship`` behaves byte-for-byte as before:
# an insert-or-ignore against the (now partial) current-edge index — an existing
# current edge for the pair is left untouched, NO supersession. When ON, a write
# with a *different* rel_type for an existing current edge closes the old edge
# (valid_to + superseded_by) and inserts the new current edge, preserving
# history. Read lazily (per-call, no import-time side effect) — same idiom as
# ``zoe_memory_compose.compose_enabled``.

_TEMPORAL_TRUTHY = frozenset({"1", "true", "yes", "on"})


#: ``_ingest_to_mempalace`` result: the fact contradicted something the user said and was
#: stored as a pending CANDIDATE (memory_authority) - the structured people-graph rows
#: (dates, activities, gifts...) must not be written from it either.
AUTHORITY_BLOCKED = "authority_blocked"


def _count_guard_drop(guard: str) -> None:
    """One extractor guard drop (or authority hold-back) -> the durable reject ledger, reason
    ``guard_<guard>``; these were INFO / DEBUG log lines only. Never raises."""
    try:
        from memory_reject_ledger import record_guard_drop
        record_guard_drop("person_extractor", guard)
    except Exception:  # noqa: BLE001 - bookkeeping must never block extraction
        pass


def temporal_relationships_enabled() -> bool:
    """Cheap per-call read of the temporal-relationships flag (default OFF)."""
    return (
        os.environ.get("ZOE_TEMPORAL_RELATIONSHIPS_ENABLED", "").strip().lower()
        in _TEMPORAL_TRUTHY
    )


def birthday_capture_enabled() -> bool:
    """Cheap per-call read of the birthday-capture flag (default OFF).

    When ON, a birthday mentioned for a person who is not yet a contact creates a
    bare is_partial=1 stub so the date can land on a real row, instead of being
    dropped. Byte-for-byte no-op while OFF. Phase 3 of
    docs/adr/ADR-contacts-from-known-people.md; replay-gated at enable time.
    """
    return (
        os.environ.get("ZOE_PERSON_BIRTHDAY_CAPTURE_ENABLED", "").strip().lower()
        in _TEMPORAL_TRUTHY
    )


def strict_attach_enabled() -> bool:
    """``ZOE_PEOPLE_STRICT_ATTACH`` (default OFF, read per call): a person fact or edge is attached to an existing person
    only when the name is that person's and nobody else's - never to a guess. OFF is byte-identical to before: every
    strict rule below returns before it reads anything. An unreadable flag is OFF."""
    try:
        from typed_env import flag

        return bool(flag("ZOE_PEOPLE_STRICT_ATTACH"))
    except Exception:  # noqa: BLE001 - a flag read never stops a write
        return False

class StrictOnce:
    """``strict_attach_enabled()`` read at most once for one write pass, on first use, then the same answer for the rest of
    the pass (an edge, a named list and a fact in one turn share it)."""

    __slots__ = ("_v",)

    def __init__(self):
        self._v: Optional[bool] = None

    def __call__(self) -> bool:
        if self._v is None:
            self._v = strict_attach_enabled()
        return self._v


# ── Regex patterns ────────────────────────────────────────────────────────────

# Case-SENSITIVE by construction: every pattern below compiles with re.IGNORECASE,
# which silently turned "[A-Z][a-z]" into "any word" — "getting migraines most
# afternoons" minted a person "migraines most" and a gift idea "fternoons lately…"
# (day-sim packet, 2026-10-04). The scoped (?-i:…) keeps the capital letter a
# requirement whatever flags the enclosing pattern uses.
_NAME = r"((?-i:[A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?))"

# Likes/loves/hates
_PREF_RE = re.compile(
    rf"{_NAME}\s+(?:loves?|likes?|hates?|prefers?|enjoys?|dislikes?)\s+(.+?)(?:[.!?]|$)",
    re.IGNORECASE,
)

# Birthday
_BDAY_RE = re.compile(
    rf"{_NAME}(?:'s)?\s+birthday\s+is\s+(?:on\s+)?([A-Za-z0-9 ]+?)(?:[.!?]|$)",
    re.IGNORECASE,
)

# Works at/for
_WORK_RE = re.compile(
    rf"{_NAME}\s+(?:works?\s+(?:at|for)|is\s+(?:a|an)\s+\w+\s+at)\s+(.+?)(?:[.!?]|$)",
    re.IGNORECASE,
)

# Met for coffee/lunch/dinner/drinks/a walk
_MEETING_RE = re.compile(
    rf"(?:met|seen?|caught\s+up\s+with|had\s+\w+\s+with)\s+{_NAME}\s+"
    rf"(?:for\s+)?(?:coffee|lunch|dinner|drinks?|a\s+walk|breakfast|brunch)(?:\s+at\s+(.+?))?(?:[.!?]|$)",
    re.IGNORECASE,
)

# Gift bought/giving
_GIFT_IDEA_RE = re.compile(
    rf"(?:buying?|getting?|get|thinking\s+about\s+getting?)\s+{_NAME}\s+(?:an?\s+)?(.+?)(?:[.!?]|$)",
    re.IGNORECASE,
)
_GIFT_GIVEN_RE = re.compile(
    rf"(?:gave?|bought?|got)\s+{_NAME}\s+(?:a\s+)?(.+?)\s+for\s+(?:(?:her|his|their)\s+)?(?:birthday|xmas|christmas|anniversary)(?:[.!?]|$)",
    re.IGNORECASE,
)

# Bucket list
_BUCKET_RE = re.compile(
    rf"(?:want\s+to|would\s+love\s+to|hope\s+to|should)\s+(.+?)\s+with\s+{_NAME}(?:\s+[a-z][^.!?]*)?(?:[.!?]|$)",
    re.IGNORECASE,
)


# Relationship detection  e.g. "Sarah is Mike's wife" / "Mike and Sarah are siblings"
_REL_RE = re.compile(
    r"(?:"
    r"(?P<a>[A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?)\s+is\s+(?P<b>[A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?)'s\s+(?P<role1>wife|husband|partner|mother|father|sister|brother|daughter|son|aunt|uncle|cousin|niece|nephew|grandparent|grandchild|boss|mentor|colleague|friend)"
    r"|(?P<c>[A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?)\s+and\s+(?P<d>[A-Z][a-z]{1,30}(?:\s[A-Z][a-z]{1,20})?)\s+are\s+(?P<role2>siblings?|partners?|friends?|colleagues?|spouses?|twins?|cousins?)"
    r")",
    re.IGNORECASE,
)

# Map detected role strings → RELATIONSHIP_TYPES keys + group
_ROLE_TO_TYPE: dict[str, tuple[str, str]] = {
    "wife":        ("spouse",     "love"),
    "husband":     ("spouse",     "love"),
    "partner":     ("partner",    "love"),
    "spouse":      ("spouse",     "love"),
    "spouses":     ("spouse",     "love"),
    "mother":      ("parent",     "family"),
    "father":      ("parent",     "family"),
    "sister":      ("sibling",    "family"),
    "brother":     ("sibling",    "family"),
    "siblings":    ("sibling",    "family"),
    "sibling":     ("sibling",    "family"),
    "twins":       ("sibling",    "family"),
    # The are-branch call site does ``role.rstrip("s")``, so "twins" -> "twin";
    # keep this singular alias or "X and Y are twins" silently drops the relation.
    "twin":        ("sibling",    "family"),
    "daughter":    ("parent",     "family"),
    "son":         ("parent",     "family"),
    "aunt":        ("aunt_uncle", "family"),
    "uncle":       ("aunt_uncle", "family"),
    "cousin":      ("cousin",     "family"),
    "cousins":     ("cousin",     "family"),
    "niece":       ("aunt_uncle", "family"),
    "nephew":      ("aunt_uncle", "family"),
    "grandparent": ("grandparent","family"),
    "grandchild":  ("grandparent","family"),
    "friend":      ("friend",     "friend"),
    "friends":     ("friend",     "friend"),
    # Pets are deliberately NOT here: "Biscuit is Jordan's dog" must not mint a person row or
    # an edge (a pet is typed by correction_apply, never created as a person).
    "boss":        ("boss",       "work"),
    "mentor":      ("mentor",     "work"),
    "colleague":   ("colleague",  "work"),
    "colleagues":  ("colleague",  "work"),
}

# Capitalized tokens the name regex over-captures but which are never a person's
# name — subject pronouns and sentence-openers. "She is Tom's sister" / "He is
# Jason's brother" must NOT mint a "She"/"He" person node + relationship edge.
# Deliberately conservative: real given names that collide with calendar words
# (April, May, June, Grace, Will) are intentionally NOT listed, so recall is kept.
_NON_NAME_TOKENS = frozenset({
    "he", "she", "they", "we", "it", "you", "i", "him", "her", "them", "us", "me",
    "his", "hers", "its", "their", "theirs", "my", "mine", "your", "yours", "our", "ours",
    "there", "here", "this", "that", "these", "those", "then", "now", "who", "what",
    "the", "a", "an", "yes", "no", "well", "so", "but", "and", "or",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    # Discourse/correction openers: "actually Delia's birthday…" must not mint
    # a person called "Actually Delia" (live repro 2026-07-13, slug:actually_delia).
    "actually", "wait", "sorry", "oh", "okay", "ok", "hey", "um", "uh",
    "also", "anyway", "remember", "note", "please", "maybe", "hmm",
    # Quantifiers/deictics: "forget everything about Delia" must never mint a
    # person "everything about" (live repro 2026-07-13, junk gift-idea row).
    "everything", "anything", "nothing", "something", "about", "forget",
    "delete", "remove", "erase",
})


_NAME_LEADIN_ROLES = frozenset({
    "friend", "mate", "buddy", "bestie", "wife", "husband", "partner", "girlfriend",
    "boyfriend", "son", "daughter", "kid", "kids", "child", "children", "girl", "boy",
    "brother", "sister", "mum", "mom", "mother", "dad", "father", "grandma", "grandpa",
    "grandmother", "grandfather", "aunt", "uncle", "niece", "nephew", "cousin",
    "colleague", "coworker", "boss", "neighbour", "neighbor", "parent", "sibling",
    "birthday", "name",
})


def _looks_like_person_name(name: str) -> bool:
    """False for the pronouns / sentence-openers the name regex over-captures.

    Multi-word captures ("Mary Jane") pass. The IGNORECASE pattern branches
    captured lead-ins like "friend Jessica" and minted them as persons (QA
    review F4) — but users also legitimately type lowercase names ("my friend
    jessica"), so rejection is by a KNOWN lead-in vocabulary (roles, pronouns,
    stop tokens) on the first token, not by capitalization.
    """
    name = (name or "").strip()
    if not name or name.lower() in _NON_NAME_TOKENS:
        return False
    first = name.split()[0].lower().rstrip("'s") if name.split()[0].lower().endswith("'s") else name.split()[0].lower()
    if first in _NON_NAME_TOKENS or first in _NAME_LEADIN_ROLES:
        return False  # "friend Jessica", "her birthday" — lead-in, not a name
    return True


#: words that are never part of a person's name: a "name" holding one is a noun phrase the model lifted from the sentence
_NOT_IN_A_NAME = frozenset({
    "meaning", "life", "thing", "things", "stuff", "idea", "way", "weather", "news", "question", "answer", "problem",
    "reason", "sort", "one", "ones", "someone", "somebody", "anyone", "everyone", "nobody", "people", "person", "family",
    "friends", "kids", "children", "parents", "list",
})


def _plausible_name_shape(name: str) -> bool:
    """A name is short, starts with a letter, and holds no common-noun word ("the meaning", "that thing", "my life"). Function
    words inside real names ("Joan of Arc", "Ludwig van Beethoven") are fine: only the noun list is refused, as whole words."""
    words = re.findall(r"[^\W\d_][\w'’-]*", name or "", re.UNICODE)
    if not words or len(words) > 5 or len(name) > 60:
        return False
    return not any(w.lower() in _NOT_IN_A_NAME for w in words)


#: Fact and relationship kinds the code itself defines; anything else a model supplies is logged as "other" (a model-supplied
#: kind can carry a household member's words, so the raw string never reaches a log line). A static set: ``log_kind`` imports
#: nothing and builds nothing. The relationship keys of ``routers.people.RELATIONSHIP_TYPES`` are listed here by hand (that
#: module is a router: never imported from a log call); ``tests/test_person_extractor_log_kinds.py`` pins the two together.
_LOGGABLE_KINDS = frozenset({
    "preference", "meeting", "gift_idea", "gift_given", "bucket", "bucket_list", "birthday", "work", "age", "name",
    "partner", "spouse", "ex", "parent", "sibling", "grandparent", "aunt_uncle", "cousin", "in_law", "friend", "best_friend",
    "met_through", "colleague", "boss", "mentor", "client", "pet",
})


class _LogKind:
    """What ``log_kind`` returns: the label is worked out only when a log line is actually FORMATTED (``str()``), so a line
    below the logger's level (every ``debug`` in production) costs nothing beyond this object."""

    __slots__ = ("_raw",)

    def __init__(self, raw):
        self._raw = raw

    def __str__(self) -> str:
        v = str(self._raw or "").strip().lower()
        return v if v in _LOGGABLE_KINDS else "other"

    __repr__ = __str__

    def __eq__(self, other) -> bool:
        return str(self) == str(other)

    def __hash__(self) -> int:
        return hash(str(self))


def log_kind(value) -> "_LogKind":
    """The bounded, allowlisted label a log line may carry for a model-supplied fact or relationship kind: the value when the
    code defines it, else the fixed token ``other``. Never the raw string. Pure; lazy (see ``_LogKind``)."""
    return _LogKind(value)


# ── Month name → int ──────────────────────────────────────────────────────────
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4,
    "june": 6, "july": 7, "august": 8, "september": 9,
    "october": 10, "november": 11, "december": 12,
}


def _parse_birthday(raw: str) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Return (month, day, year) from a birthday string, any values may be None."""
    raw = raw.strip()
    month = day = year = None

    # YYYY-MM-DD is ISO and wins outright.
    m3 = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m3:
        year, month, day = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
        if not (1 <= day <= 31):
            day = None
        if not (1 <= month <= 12):
            month = None
        return month, day, year

    # "7/8/1991", "26/10", "13/January/2022": numeric dates go through the ONE
    # household-order helper (day first in Australia) — see date_locale.py. Before it a
    # numeric birthday parsed to (None, None, None) and was stored raw.
    from date_locale import parse_numeric_date

    nd = parse_numeric_date(raw)
    if nd:
        return nd.month, nd.day, nd.year

    # "15 March" or "March 15"
    m = re.search(r"(\d{1,2})\s+([A-Za-z]+)", raw)
    if m:
        day = int(m.group(1))
        month = _MONTHS.get(m.group(2).lower()[:3])

    m2 = re.search(r"([A-Za-z]+)\s+(\d{1,2})", raw)
    if not month and m2:
        month = _MONTHS.get(m2.group(1).lower()[:3])
        day = int(m2.group(2))

    # Validate
    if day and (day < 1 or day > 31):
        day = None
    if month and (month < 1 or month > 12):
        month = None
    return month, day, year


# ── DB UUID resolution ────────────────────────────────────────────────────────

async def _resolve_person(name: str, user_id: str, db):
    """The full ``people_graph.Resolution`` of ``name`` for this user: ``unique`` | ``ambiguous`` (with the candidates, in
    the shape the ask-when-ambiguous tier reads) | ``none``. Exact name first (case / accents folded), then a whole token,
    then a prefix; ``%`` and ``_`` are ordinary characters (``people_graph``)."""
    import people_graph as _pg

    return await _pg.resolve_person(db, user_id, name)


async def _resolve_person_uuid(name: str, user_id: str, db) -> Optional[str]:
    """Return the DB UUID of the ONE person this name resolves to for user_id, else None.

    None means "nobody" AND "more than one": a name two people answer to (two Toms; "Ann" -> Ann Reyes and Ann Park) is
    never resolved to whichever row came first, so a write is never attached to a guess. A caller that must tell the two
    apart (it would otherwise mint a third person, or wants to ask) uses ``_resolve_person``."""
    try:
        res = await _resolve_person(name, user_id, db)
    except Exception as exc:
        logger.debug("_resolve_person_uuid failed for %s: %s", _utag(name), type(exc).__name__)
        return None
    if res.ambiguous:
        logger.info("PERSON_AMBIGUOUS user=%s tier=%s candidates=%d - not guessed", user_id, res.tier, len(res.matches))
    return res.person_id


#: why a UNIQUE name match was still not attached to (``_attach_hold_basis``); stored as the held candidate's ``basis``
HOLD_PREFIX = "prefix_match"
HOLD_FIRST_NAME = "first_name_only"


async def _attach_hold_basis(res, user_id: str, db, context_text: str = "", *, strict: Optional[bool] = None) -> str:
    """Why this UNIQUE resolution must be HELD instead of attached to, or ``""`` (attach). ``ZOE_PEOPLE_STRICT_ATTACH``
    only: with the flag off this is ``""`` before anything is read.

    A PREFIX hit is never an attachment: "Ann" is not "Annabel" because Annabel happens to be the only contact that
    starts that way (the same-kind reconcile would then replace Annabel's birthday with Ann's). The writer keeps the
    belief as a pending candidate that names the person it MIGHT be (``_held_extra``), the way a name two people answer
    to is held.

    A whole-word hit that is not the whole name ("Sam" -> the only Sam on file, "Sam Jones") is attached only with
    supporting context (``name_context_supports``); otherwise it is held too: the only Sam on file is not every Sam.
    An EXACT name is that person and attaches at once.

    ``context_text`` is the member's own words the fact was read from - never a model's paraphrase. ``strict``: the flag as
    the caller already read it (``None`` = read it here)."""
    if not (strict_attach_enabled() if strict is None else strict):
        return ""
    if res is None or not getattr(res, "person_id", None):
        return ""
    if res.tier == "prefix":
        return HOLD_PREFIX
    if res.tier == "token":
        # a first name (or any part of a longer stored name): attached only with context the words themselves give
        try:
            match = res.matches[0]
            role = await _role_on_file(db, user_id, match.person_id)
            if name_context_supports(res.handle, match.name, role, context_text):
                return ""
        except Exception as exc:  # noqa: BLE001 - an unreadable context is not support: held, never guessed
            logger.debug("person_extractor: name context unreadable (%s)", type(exc).__name__)
        return HOLD_FIRST_NAME
    return ""


async def _role_on_file(db, user_id: str, person_id: str) -> str:
    """The role this person has to the member (``people.relationship``), "" when blank or unreadable. Read-only."""
    for sql, args in (
        ("SELECT relationship FROM people WHERE id=$1 AND user_id=$2", (person_id, user_id)),
        ("SELECT relationship FROM people WHERE id=? AND user_id=?", (person_id, user_id)),
    ):
        try:
            cur = await db.execute(sql, *args) if "$1" in sql else await db.execute(sql, args)
            row = await cur.fetchone()
            return str(row[0] or "").strip() if row else ""
        except Exception:  # noqa: BLE001 - the other placeholder style
            continue
    return ""


#: words that turn "Sam ... my nephew" into a denial or a past one ("Sam is not my nephew", "isn't", "is no longer", "never
#: was", "used to be my", "not really my", "my ex", "my former"): with one of them between or just before the pair, the text
#: does NOT say the role is Sam's. Any n't contraction counts too.
_ROLE_NEGATORS = frozenset({"not", "never", "no", "longer", "used", "ex", "former", "formerly", "neither", "nor", "none",
                            "nobody", "anymore", "hardly", "nothing"})
_ROLE_NEG_LEAD = 3      # tokens before the earlier of the pair that can still negate it ("not my nephew Sam")
_ROLE_NEAR = 12         # tokens apart at most for a pair to be one statement


def _is_negator(token: str) -> bool:
    t = token.lower().replace("\u2019", "'")
    return t in _ROLE_NEGATORS or t.endswith("n't") or t.endswith("nt") and t[:-2] in ("isn", "wasn", "aren", "weren", "don",
                                                                                        "doesn", "didn")


def _role_affirmed(name: str, role: str, text: str) -> bool:
    """Strict attach: does ``text`` AFFIRM ``role`` for ``name``? At least one sentence must hold the name and the role word
    near each other with no negation or past-tense disclaimer between them or just before them (``_ROLE_NEGATORS``). Fails
    closed: a denial anywhere in that span means not affirmed, so the fact is held rather than attached. Pure; no model."""
    import people_roles as _pr

    variants = {v.lower() for v in _pr._variants(role.lower())}
    first = (name.split() or [""])[0].lower()
    for sent in _pr._sentences(text):
        toks = re.findall(r"[A-Za-z'\u2019]+", sent)
        low = [t.lower() for t in toks]
        hits = [i for i, t in enumerate(low) if t == first]
        roles = [i for i, t in enumerate(low) if t in variants or (t.endswith("s") and t[:-1] in variants)]
        for h in hits:
            for r in roles:
                lo, hi = min(h, r), max(h, r)
                if hi - lo > _ROLE_NEAR:
                    continue
                if not any(_is_negator(t) for t in low[max(0, lo - _ROLE_NEG_LEAD):hi]):
                    return True
    return False


def _role_binds(name: str, role: str, text: str) -> bool:
    """Strict attach: does one sentence of ``text`` say ``name`` IS ``role`` - by apposition ("my nephew Sam", "Sam, my
    nephew") or a copula ("Sam is my nephew", "Sam's my nephew", "my nephew is Sam", "my nephew, called Sam")? Never through
    another verb between the two ("Sam met my nephew", "Sam likes my nephew"): the role there is somebody else's. A naming
    verb binds only in a form that cannot be an action ("my nephew is called Sam", ", called Sam", "named Sam", "'s name is
    Sam"); a bare "my nephew called Sam" is also "my nephew phoned Sam". Unsure is no. Pure."""
    import people_roles as _pr

    alt = "|".join(sorted((re.escape(v.lower()) for v in _pr._variants(role.lower())), key=len, reverse=True))
    n = re.escape((name.split() or [""])[0])
    # MEMBER-relative only: his / her / their / your / "Dana's" name somebody else's relative, not the member's ("our" is the
    # member's own, as memory_quality's first-person subject reads it). The role noun must be owned: "Sam is the nephew" binds nothing.
    poss = r"(?:my|our)"
    cop = r"(?:is|was|are|were|['\u2019]s)"
    role_np = rf"{poss}\s+(?:[\w'\u2019-]+\s+)?(?:{alt})s?"
    pats = (
        rf"\b{poss}\s+(?:{alt})s?\s*,?\s*{n}\b",                                  # my nephew Sam
        rf"\b{n}\b\s*,?\s*(?:who\s+(?:is|was)\s+)?{poss}\s+(?:[\w'\u2019-]+\s+)?(?:{alt})s?\b",   # Sam, my nephew
        rf"\b{n}\s*{cop}\s+(?:(?:also|now|actually)\s+)?{role_np}\b",              # Sam is my nephew
        rf"\b{poss}\s+(?:{alt})s?\s+{cop}\s+{n}\b",                                # my nephew is Sam
        rf"\b{poss}\s+(?:{alt})s?\s*(?:,\s*(?:called|named)|\bis\s+(?:called|named)|\bnamed)\s+{n}\b",   # my nephew is called Sam
        rf"\b{poss}\s+(?:{alt})s?(?:['\u2019]s)?\s+name\s+(?:is|was)\s+{n}\b",        # my nephew's name is Sam
    )
    for sent in _pr._sentences(text):
        matches = [m for pat in pats for m in re.finditer(pat, sent, re.IGNORECASE)]
        if not matches:
            continue
        # the AFFIRMATION is read off the very words that bind ("Sam is my former boss" binds and denies at once), plus the
        # three words before them ("not my nephew Sam"); a denied binding anywhere in the sentence fails the sentence
        def affirmed(m) -> bool:
            before = re.findall(r"[A-Za-z'\u2019]+", sent[:m.start()])[-_ROLE_NEG_LEAD:]
            return not any(_is_negator(t) for t in before + re.findall(r"[A-Za-z'\u2019]+", m.group(0)))

        if all(affirmed(m) for m in matches):
            return True
    return False


def _stated_roles(name: str, text: str) -> set:
    """The role words ``text`` itself puts on ``name`` ("my nephew Sam", "Sam is my nephew", "Sam, my nephew"): the role
    lexicon plus ``people_roles.role_assignment_supported`` (same sentence, side by side). Pure; no model."""
    if not (name and text):
        return set()
    import people_roles as _pr

    # a role somebody ELSE holds ("Alex's nephew Sam") is not the role Sam has to the member: blank the role word
    text = re.sub(rf"\b\w+['’]s\s+({_pr._ROLE_ALT})s?\b", "someone", text, flags=re.IGNORECASE)
    text = re.sub(r"['’]s\b", "", text)     # "my nephew Sam's birthday": the possessive is not part of the name
    found = {m.group(1).lower() for m in _pr._ROLE_RE.finditer(text)}
    first = re.escape(name.split()[0])
    out = set()
    for r in found:
        # ONE sentence must hold the binding, the support and the affirmation: two sentences that each fall short ("Sam is my
        # former boss. Sam met my boss.") never add up to a role
        if not any(_pr.role_assignment_supported(name, r, sent) and _role_binds(name, r, sent) and _role_affirmed(name, r, sent)
                   for sent in _pr._sentences(text)):
            continue
        role_alt = "|".join(sorted((re.escape(v.lower()) for v in _pr._variants(r)), key=len, reverse=True))
        # "Sam has a daughter called Mika": the name OWNS the role, somebody else holds it - not the name's role
        if re.search(rf"\b{first}\b\s+(?:has|have|had|got|lost|with)\b[^.!?;,]{{0,25}}?\b(?:{role_alt})s?\b", text, re.IGNORECASE):
            continue
        out.add(r)
    return out


def _roles_agree(stated, on_file: str, every: bool = False) -> bool:
    """Is one of the ``stated`` role words the role ``on_file`` (everyday synonyms and kinds count: mum / mother,
    son / child)? A blank role on file agrees with nothing. ``every``: ALL the stated roles must agree, so one matching
    role never outweighs a conflicting one in the same words (another Sam)."""
    import people_roles as _pr

    words = set(re.findall(r"[^\W\d_]+", (on_file or "").lower()))

    def one(said) -> bool:
        return bool({v.lower() for v in _pr._variants(said)} & words) or \
            any(said in {v.lower() for v in _pr._variants(w)} for w in words)

    if not stated:
        return False
    return all(one(r) for r in stated) if every else any(one(r) for r in stated)


def name_context_supports(handle: str, person_name: str, role_on_file: str, text: str) -> bool:
    """The supporting-context rule of strict attach: may ``handle`` (a name as said, matched to ONE stored person by a
    whole word of their name) be taken as that person, from ``text`` (the member's own words) alone? Pure; no model.

    Yes only when the words show it:
      1. ROLE: the text gives ``handle`` the role the person has on file for this member ("my nephew Sam" and Sam Jones
         is on file as the member's nephew); or
      2. FULL NAME: the person's whole stored name (two words or more) stands in the text ("Sam Jones is coming. Sam's
         birthday is 3 June").
    And never when the text gives ``handle`` a role DIFFERENT from a role on file ("my nephew Sam" and Sam Jones is on file
    as a coworker): that is a statement that this is somebody else, whatever else the text holds. A bare first name with
    no role said and no full name near it is not support: the caller holds the belief."""
    import people_graph as _pg

    stated = _stated_roles(handle, text)
    if stated and (role_on_file or "").strip():
        return _roles_agree(stated, role_on_file, every=True)
    full = _pg.fold_name(person_name)
    if len(full.split()) < 2:
        return False
    # the member's own words ONLY (never the extracted handle glued on), one sentence/clause at a time so a name cannot
    # be assembled across punctuation ("Jones is visiting. Sam's birthday ...")
    clauses = re.split(r"[.!?;,\n]+", re.sub(r"['’]s\b", "", text or ""))
    return any(f" {full} " in f" {_pg.fold_name(c)} " for c in clauses)


def _held_extra(res, name: str, **extra) -> dict:
    """The scalar payload of a held belief: the name as said, and (an id, never a name) the one person it might be."""
    out = {"ambiguous_name": name, **extra}
    pid = getattr(res, "person_id", None)
    if pid:
        out.update(proposed_person_id=str(pid), match_tier=str(getattr(res, "tier", "") or ""))
    return out


async def _create_partial_person(name: str, user_id: str, db) -> Optional[str]:
    """Insert a bare is_partial=1 person stub; return its UUID (None on error).

    Used only by the flag-gated birthday-capture path so a mentioned birthday for
    a not-yet-contact has a row to land on. Private by default (visibility
    'personal'); is_partial=1 keeps it out of the recall dossier until promoted.
    """
    pid = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO people (id, user_id, name, context, visibility, is_partial) "
                "VALUES ($1,$2,$3,'birthday_mention','personal',1)",
                pid, user_id, name,
            )
        except Exception:
            await db.execute(
                "INSERT INTO people (id, user_id, name, context, visibility, is_partial) "
                "VALUES (?,?,?,'birthday_mention','personal',1)",
                (pid, user_id, name),
            )
        await db.commit()
        return pid
    except Exception as exc:
        logger.warning(
            "person_extractor: _create_partial_person failed for name=%s user=%s "
            "— birthday has no person row to land on: %s", _utag(name), user_id, type(exc).__name__)
        return None


_OWNED_DB_CLS = None


def _owned_db(db_pool, pool, conn):
    """Wrap a pooled connection so it is OWNED until ``.close()`` releases it.

    ``AsyncpgCompat.close()`` is a pool-managed no-op, and ``db_pool.get_db()``
    only releases from the generator's ``finally``. The old ``_ensure_db``
    (``async for _db in get_db(): return _db``) abandoned that generator — the
    ``finally`` then released the connection back to the pool (on GC), handing
    callers a DEAD connection ("connection has been released back to the pool"),
    which silently broke the idle re-linker and the write-path person
    resolution. This returns an ``AsyncpgCompat`` subclass that holds the
    connection and gives ``close()`` a REAL release, preserving the
    ``(db, opened)`` + ``await _db.close()`` contract with zero caller changes.

    The subclass is defined lazily (cached) so ``db_pool`` is imported only when
    a connection is actually opened — never at module load, which the CI unit
    env (a ``db_pool`` stub) cannot satisfy.
    """
    global _OWNED_DB_CLS
    if _OWNED_DB_CLS is None:
        class _OwnedDb(db_pool.AsyncpgCompat):
            __slots__ = ("_pool", "_owned_conn")

            def __init__(self, pool, conn):
                super().__init__(conn)
                self._pool = pool
                self._owned_conn = conn

            async def close(self):
                await db_pool._release_safely(self._pool, self._owned_conn)

        _OWNED_DB_CLS = _OwnedDb
    return _OWNED_DB_CLS(pool, conn)


async def _ensure_db(db_arg):
    """Return ``(db, opened)``: use ``db_arg`` if given, else open a pooled one.

    When opening our own, HOLD the pooled connection (via ``_owned_db``) until
    the caller's ``await _db.close()`` releases it — never hand back a released
    connection. ``db_pool`` is imported lazily (matching the module's other
    lazy DB imports) so importing ``person_extractor`` never needs it.
    """
    if db_arg is not None:
        return db_arg, False
    try:
        import db_pool
        pool = db_pool.get_pool()
        conn = await db_pool._acquire(pool)   # bounded: PoolExhaustedError is caught below
        return _owned_db(db_pool, pool, conn), True
    except Exception as exc:
        logger.warning("person_extractor: could not open DB: %s", exc)
        return None, False


def _normalized_fact_value(text: str, person_name: str) -> str:
    """The value part of a compact person fact, normalized for comparison.
    "Delia: March 15" → "march 15"; a non-compact text normalizes whole."""
    t = (text or "").strip()
    prefix = f"{person_name}:"
    if t.lower().startswith(prefix.lower()):
        t = t[len(prefix):]
    return re.sub(r"\s+", " ", t).strip().lower().rstrip(".")


#: Fact kinds a person has MANY values of: "Ana loves chess" is a second preference, never a
#: correction of "Ana hates mushrooms", so a different value of one of these is a new row, never an
#: entity-keyed supersede (QA round 2, 2026-11-05: an age fact the model filed as "preference" would
#: otherwise have retired an unrelated preference row of the same person and archived the rest as
#: "stale duplicates"). Every other kind (birthday, work, age, and any kind the model invents) keeps
#: one current value per person: a new value supersedes the old one.
MULTI_VALUED_KINDS = frozenset({"preference", "meeting", "gift_idea", "gift_given", "bucket", "bucket_list"})

#: An AGE claim inside a person fact ("10 years old", "a 10-year-old", "aged 10", "turned 10").
#: The person extractor's model has no "age" fact type, so it files an age under whatever type it
#: picks; ``age_of`` lets the extractor key it as ``age`` (single-valued) whatever the model said.
_AGE_RE = re.compile(
    r"\b(?:(?P<a>\d{1,3})\s*-?\s*(?:years?|yrs?)\s*-?\s*old\b"
    r"|aged?\s*:?\s*(?P<b>\d{1,3})\b"
    r"|turn(?:ed|s)\s+(?P<c>\d{1,3})\b)",
    re.IGNORECASE)


def age_of(text: str) -> Optional[int]:
    """The age a person fact states, or None ("Ana: 10 years old" -> 10). Only an explicit
    age shape counts - a bare number ("Ana: 10") says nothing about what it counts."""
    m = _AGE_RE.search(text or "")
    if not m:
        return None
    n = int(next(g for g in m.group("a", "b", "c") if g))
    return n if 0 < n <= 120 else None


#: The person an age claim is about: the capitalised name right before the age ("Ana: 10 years old", "Ana is 10
#: years old", "a daughter named Ana who is 9 years old", "Ana turned 10"). Possessive kin in between ("Ana's mum
#: is 40 years old") is not Ana's age, so nothing but a copula / "who" may stand between the name and the age.
_AGE_SUBJECT_RE = re.compile(
    r"\b(?P<name>[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\s*(?::|,)?\s*(?:(?:who|which)\s+)?(?:(?:is|was|has|just|now|already)\s+)*(?:aged?\s*:?\s*)?$")
_NOT_A_NAME = frozenset({"user", "the", "i", "my", "our", "a", "an", "he", "she", "they", "it"})


_HISTORICAL_BEFORE_RE = re.compile(r"\b(?:was|were|used\s+to\s+be|back\s+then)\b", re.IGNORECASE)
_HISTORICAL_AFTER_RE = re.compile(r"^\W*(?:when|back|then|at\s+the\s+time|before|until|in\s+(?:19|20)\d\d)\b", re.IGNORECASE)


_FUTURE_BEFORE_RE = re.compile(r"\b(?:will|going\s+to|about\s+to|turning)\b|['’]ll\b", re.IGNORECASE)
_FUTURE_AFTER_RE = re.compile(r"^\W*(?:tomorrow|tonight|soon|next\s+(?:week|month|year|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
                              r"|on\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|in\s+(?:a|an|\d+)\s+\w+)\b",
                              re.IGNORECASE)


def person_age_claim(text: str) -> Optional[tuple[str, int]]:
    """``(name lower-cased, age)`` when the row states ONE named person's age, else None. Read-only helper for the
    memory packet (``routers.memories``): two rows giving the same person different ages are one fact, changed."""
    m = _AGE_RE.search(text or "")
    if not m:
        return None
    n = age_of(m.group(0))
    if n is None:
        return None
    subj = _AGE_SUBJECT_RE.search((text or "")[:m.start()])
    if not subj or subj.group("name").lower() in _NOT_A_NAME:
        return None
    # A HISTORICAL age is not the current one: "Alice was 9 years old when she moved to Perth", "he used to be 9", "at 9 back then".
    between = (text or "")[subj.start():m.start()]
    if _HISTORICAL_BEFORE_RE.search(between) or _HISTORICAL_AFTER_RE.match((text or "")[m.end():m.end() + 40]):
        return None
    # A FUTURE age is not the current one either: "Alice turns 10 tomorrow", "will be 10", "is turning 10", "10 next week".
    if (m.group(0).lower().startswith("turns") or _FUTURE_BEFORE_RE.search(between)
            or _FUTURE_AFTER_RE.match((text or "")[m.end():m.end() + 40])):
        return None
    return subj.group("name").lower(), n


def _is_age_of(text: str, person_name: str) -> bool:
    """Does ``text`` state THIS person's age ("Ana Lee: 10 years old" for "Ana Lee")?"""
    claim = person_age_claim(text)
    return claim is not None and set(claim[0].split()) <= {t.lower() for t in (person_name or "").split()}


_NOT_CURRENT = frozenset({"superseded", "archived", "rejected", "pending"})


def stale_age_ids(candidates) -> set[str]:
    """Ids of memory rows that give a named person an age OTHER than that person's current one.

    QA round 2 (2026-11-05): a member corrected a family member's age three times; the packet still held
    "<name> is 9 years old" beside "<name>: 10 years old" (different writers, so no supersede chain links them) and
    the 4B brain answered 9. An age is ONE value per person and the row text says whose and what, so of the rows
    giving one person different ages only the CURRENT one is served: the newest row in the speaker's own voice
    (authority rank >= ``user_stated_derived``: their words, or a model paraphrase their turn supports). A model
    inference never hides what the speaker said (owner rule: inference never supersedes) - the newest inferred row
    wins only when no row in the speaker's voice gives an age. Pure; never raises. ``ZOE_EXPLICIT_CORRECTION=0``
    returns nothing (every row served, as before)."""
    try:
        import memory_authority as _ma

        if not _ma.correction_enabled():
            return set()
        by_person: dict[str, list] = {}
        claims: list = []
        for ref in candidates or ():
            meta = getattr(ref, "metadata", None) or {}
            if str(meta.get("status") or "active").lower() in _NOT_CURRENT:
                continue
            claim = person_age_claim(getattr(ref, "text", "") or "")
            if claim:
                claims.append((ref, claim, str(meta.get("entity_id") or "").strip()))
        # one PERSON: the resolved entity when the row carries one; an UNLINKED row (the turn digest writes none) joins the one linked
        # person whose name it carries, when that is unambiguous; otherwise its full name (two people sharing a surname - or two
        # linked entities of one name - stay two people).
        names_of: dict[str, set] = {}
        for _ref, (name, _age), eid in claims:
            if eid:
                names_of.setdefault(eid, set()).add(name)
        for ref, (name, age), eid in claims:
            if not eid:
                same = [e for e, ns in names_of.items() if name in ns]
                if len(same) == 1:
                    eid = same[0]
            by_person.setdefault(f"entity:{eid}" if eid else name, []).append((ref, age))
        stale: set[str] = set()
        for rows in by_person.values():
            if len({age for _, age in rows}) < 2:
                continue

            def _key(item):
                # Authority order first: a row above the user classes (an operator's cleanup, a curated note) is
                # never hidden by a newer member statement - the write wall would not let that statement replace
                # it either. Then the speaker's voice over inference, then the newest.
                meta = getattr(item[0], "metadata", None) or {}
                rank = _ma.row_rank(meta, getattr(item[0], "text", "") or "")
                tier = 2 if rank > _ma.RANK[_ma.USER_CONFIRMED] else 1 if rank >= _ma.DERIVED_RANK else 0
                return tier, _added_ts(meta)

            current = max(rows, key=_key)[1]
            stale |= {str(ref.id) for ref, age in rows if age != current}
        return stale
    except Exception as exc:  # noqa: BLE001 - a packet must never fail on this filter
        logger.debug("stale_age_ids skipped (%s)", type(exc).__name__)
        return set()


def _added_ts(meta: dict) -> float:
    raw = (meta or {}).get("added_at")
    if not raw:
        return float("-inf")
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if dt.tzinfo is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _correction_on() -> bool:
    try:
        import memory_authority as _ma

        return _ma.correction_enabled()
    except Exception:  # noqa: BLE001
        return False


def _same_kind_row(meta: dict, row_text: str, person_name: str, pattern_type: str) -> bool:
    """Does this same-person row hold the SAME fact kind as the candidate?

    Primary key: the stored ``pattern_type`` (rows written after 2026-07-13).
    Legacy fallback (rows without pattern_type): only for ``birthday``, and only
    when the row is the compact "Name: <value>" shape whose value parses as a
    date — anything looser risks merging distinct fact kinds (meeting vs
    birthday)."""
    # MemoryService.ingest namespaces extra metadata as candidate_<key>, so
    # rows written through the real service carry candidate_pattern_type.
    stored = str(
        meta.get("pattern_type") or meta.get("candidate_pattern_type") or ""
    ).strip().lower()
    if pattern_type == "age" and _correction_on():
        # Age rows written before the extractor keyed them as "age" carry whatever type the model
        # chose ("preference"): the row TEXT decides - any non-birthday row that states an age.
        return stored == "age" or (stored != "birthday" and _is_age_of(row_text, person_name))
    if stored:
        return stored == pattern_type
    if pattern_type != "birthday":
        return False
    t = (row_text or "").strip()
    if not t.lower().startswith(f"{person_name.lower()}:"):
        return False
    value = t.split(":", 1)[1].strip()
    try:
        month, day, _year = _parse_birthday(value)
    except Exception:
        return False
    return month is not None or day is not None


async def _authority_refused_edit(
    svc, mem_id: str, text: str, source: str,
    source_excerpt: Optional[str], origin: Optional[str],
) -> bool:
    """Did ``svc.review(mem_id, decision="edit")`` return None because the memory-authority
    wall refused it? (Best-effort: a service without the predicate, or an error, is "no".)"""
    ask = getattr(svc, "edit_outranked", None)
    if ask is None:
        return False
    try:
        return bool(await ask(mem_id, actor=source, edits=text, origin=origin,
                              anchor_text=source_excerpt))
    except Exception:  # noqa: BLE001
        return False


def _is_person_id(entity_id: Optional[str]) -> bool:
    """A resolved ``people.id`` (not None, not a pending ``slug:<name>``)."""
    return bool(entity_id) and not str(entity_id).startswith("slug:")


def _has_words(text: str, words: str) -> bool:
    """``words`` stand in ``text`` as whole words (case and spacing folded): "3 March" is not in "13 March", "age" is not in
    "marriage". Pure."""
    w = " ".join(str(words or "").lower().split())
    return bool(w) and re.search(rf"(?<!\w){re.escape(w)}(?!\w)", " ".join(str(text or "").lower().split())) is not None


_MONTH_WORDS = "|".join(sorted(set(_MONTHS) | {"sept"}, key=len, reverse=True))
_DAY_MONTH_RE = re.compile(rf"(?<![\w])(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH_WORDS})\.?(?![\w])", re.I)
_MONTH_DAY_RE = re.compile(rf"(?<![\w])({_MONTH_WORDS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\w])", re.I)


def _dates_in(text: str) -> set:
    """Every (month, day) ``text`` names with a WHOLE month word ("3 March", "March 3rd", "3rd of Mar"); a number glued to
    more digits or a word that only starts like a month ("13 March" is not 3 March, "Marchmont" is no month). Pure."""
    out = set()
    for m in _DAY_MONTH_RE.finditer(str(text or "")):
        out.add((_MONTHS[m.group(2).lower()[:3]], int(m.group(1))))
    for m in _MONTH_DAY_RE.finditer(str(text or "")):
        out.add((_MONTHS[m.group(1).lower()[:3]], int(m.group(2))))
    return out


def _holds_value(row_text: str, old: str) -> bool:
    """Does the stored row hold the OLD value a correction names? A date is compared as the date it names (``_dates_in``:
    "3 March" = "March 3", never "13 March"); anything else must stand in the row as whole words (``_has_words``). Pure."""
    old_dates = _dates_in(old)
    if old_dates:
        return bool(old_dates & _dates_in(row_text))
    return _has_words(row_text, old)


def _same_unknown_person(row, person_name: str, source_excerpt: Optional[str], new_text: Optional[str] = None) -> bool:
    """Strict attach: is the stored ``slug:<name>`` row about the SAME not-yet-known person as the fact being written?
    The name alone never says so (two unknown people called Sam share one slug). The words must: the new turn is an
    explicit correction of this name's value ("actually Sam's birthday is the 4th, not the 3rd", and the row holds the
    old value when one is given, and the fact being written carries the correction's NEW value: a correction said about one
    value never replaces a row with another value from the same turn), or both turns give the name the same role
    ("my nephew Sam ..."). Pure; never raises."""
    try:
        excerpt = source_excerpt or ""
        meta = getattr(row, "metadata", None) or {}
        row_text = str(getattr(row, "text", "") or "")
        import value_correction

        corr = value_correction.statement(excerpt)
        if corr is not None and (not corr.old or _holds_value(row_text, corr.old)) \
                and (new_text is None or not corr.new or _holds_value(new_text, corr.new)):
            on = value_correction.owner_noun(corr.subject)      # "Sam's birthday" -> ("Sam", "birthday")
            # the correction must name the attribute this row holds ("Sam is 9 now" says nothing about a birthday row)
            if on and _has_words(row_text, str(on[1] or "")) and re.sub(r"['’]s$", "", str(on[0] or "")).strip().lower() == person_name.lower():
                return True
        new = _stated_roles(person_name, excerpt)
        old = _stated_roles(person_name, f"{meta.get('source_excerpt') or ''}\n{row_text}")
        # unambiguous agreement, both ways: one matching role never outweighs a conflicting one in the same words ("my nephew
        # Sam likes trains. my boss Sam's birthday is ..." names two Sams), as on the known-person and split-slug paths
        return bool(new and old) and _roles_agree(new, " ".join(sorted(old)), every=True) \
            and _roles_agree(old, " ".join(sorted(new)), every=True)
    except Exception:  # noqa: BLE001 - unreadable is not "the same person"
        return False


async def _reconcile_same_kind_entity_row(
    svc,
    text: str,
    user_id: str,
    person_name: str,
    entity_id: Optional[str],
    pattern_type: str,
    source: str,
    source_excerpt: Optional[str] = None,
    session_id: Optional[str] = None,
    origin: Optional[str] = None,
    *,
    strict: bool,
) -> Optional[str]:
    """Supersede/skip against an existing row of the SAME person + SAME kind.

    Returns the surviving mem_id when the candidate was handled here (skip or
    supersede), or None to fall through to the text reconcile + plain ingest.
    ``strict`` is ``ZOE_PEOPLE_STRICT_ATTACH`` as read ONCE by the write's entry point (never re-read here);
    off = main's behaviour with no new lookup or computation.
    """
    slug = f"slug:{person_name.lower().replace(' ', '_')}"
    entity_ids = [e for e in (entity_id, slug) if e]
    known = _is_person_id(entity_id) if strict else False
    if strict and known:
        # a KNOWN person's own rows only: the slug holds whoever was ever called that name before they were a contact
        entity_ids = [entity_id]
    rows = await svc.list_by_entity(user_id, entity_ids)
    matches = [
        r for r in rows
        if _same_kind_row(r.metadata or {}, r.text, person_name, pattern_type)
    ]
    if not matches:
        return None
    cand_value = _normalized_fact_value(text, person_name)
    # Same value already stored → keep the existing row, write nothing.
    for r in matches:
        if _normalized_fact_value(r.text, person_name) == cand_value:
            logger.info(
                "person_extractor: entity dedup-skip kept=%s kind=%s", r.id, log_kind(pattern_type)
            )
            return r.id
    # A row whose value the candidate does not carry is never replaced (QA round 10: "Tobin: next month", filed as a birthday,
    # replaced the birthday-typed row that held his age): it is left as it was, and the candidate is stored beside it.
    from value_correction import drops_value

    kept = [r for r in matches if not drops_value(r.text, text)]
    if len(kept) != len(matches):
        logger.info("PERSON_SUPERSEDE_REFUSED reason=drops_value kind=%s rows=%d", log_kind(pattern_type), len(matches) - len(kept))
    if not kept:
        return None
    matches = kept
    if strict and not known:
        # nobody by this name is on file: every unknown "Sam" shares this slug, so a different value is another Sam's
        # unless the words show it is the same one - only those rows may be replaced
        same = [r for r in matches if _same_unknown_person(r, person_name, source_excerpt, text)]
        if len(same) != len(matches):
            logger.info("PERSON_SUPERSEDE_REFUSED reason=unknown_same_name kind=%s rows=%d", log_kind(pattern_type), len(matches) - len(same))
        if not same:
            return None
        matches = same
    if pattern_type in MULTI_VALUED_KINDS and _correction_on():
        # A multi-valued kind: a different value is ANOTHER fact, never a replacement. Fall
        # through to the text reconcile + plain ingest (which keeps both).
        return None
    # Different value for the same person+kind → supersede in place. One row
    # per kind is the invariant; extra stale duplicates are archived.
    target, *extras = matches
    new_ref = await svc.review(
        target.id,
        decision="edit",
        edits=text,
        actor=source,
        note=f"person {pattern_type} supersede (entity-keyed, QA 2026-07-13)",
        source_excerpt=source_excerpt,
        session_id=session_id,
        origin=origin,
        acting=memory_actor.AUTOMATIC,
    )
    if new_ref is None:
        # A REFUSAL by the authority wall (the row is the user's own words and this writer is
        # inferred) is final: falling through to the text reconcile + plain ingest would retry
        # it through a less specific matcher and then write the structured people tables
        # anyway (Codex P1 on #1868). A plain failure still falls through.
        if await _authority_refused_edit(svc, target.id, text, source, source_excerpt, origin):
            logger.info("person_extractor: entity supersede of %s refused by authority", target.id)
            _count_guard_drop("authority_held")
            return AUTHORITY_BLOCKED
        return None  # supersede failed — fall through to the normal path
    logger.info(
        "person_extractor: entity-superseded %s (kind=%s) with %s",
        target.id, log_kind(pattern_type), new_ref.id,
    )
    try:
        if entity_id and not entity_id.startswith("slug:"):
            await svc.relink_entity(user_id, new_ref.id, "person", entity_id, acting=memory_actor.AUTOMATIC)
    except Exception as exc:
        logger.debug("person_extractor: relink after entity supersede failed: %s", exc)
    for stale in extras:
        try:
            await svc.review(
                stale.id, decision="archive", actor=source,
                note=f"stale duplicate {pattern_type} (entity-keyed supersede)",
                acting=memory_actor.AUTOMATIC,
            )
        except Exception:
            pass
    return new_ref.id


async def _ingest_own_fact(text: str, user_id: str, *, source: str, session_id: Optional[str] = None,
                           source_excerpt: Optional[str] = None, origin: Optional[str] = None) -> Optional[str]:
    """One fact about the SPEAKER themself, as a plain user fact: no entity, no person tag, no pending-person slug (so the people
    layer never sees a "person" called by the speaker's own name). The same storable-fact gate as every person write."""
    try:
        from memory_quality import is_storable_fact

        storable, reason = is_storable_fact(text)
        if not storable:
            from memory_reject_ledger import record_reject

            record_reject("person_extractor", reason)
            return None
        from memory_service import get_memory_service

        ref = await get_memory_service().ingest(
            text, user_id=user_id, source=source, session_id=session_id, memory_type="fact", status="approved",
            tags=["auto_extract", "own_fact"], source_excerpt=source_excerpt, origin=origin, acting=memory_actor.AUTOMATIC)
        if ref is not None and (getattr(ref, "metadata", None) or {}).get("authority_blocked"):
            return AUTHORITY_BLOCKED
        return ref.id if ref else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("person_extractor: own-fact ingest failed: %s", exc)
        return None


async def _ingest_to_mempalace(
    text: str,
    user_id: str,
    person_name: str,
    entity_id: Optional[str],
    memory_type: str = "person",
    source: str = "conversation",
    session_id: Optional[str] = None,
    pattern_type: Optional[str] = None,
    source_excerpt: Optional[str] = None,
    origin: Optional[str] = None,
    strict: Optional[bool] = None,
) -> Optional[str]:
    """Write one fact to MemPalace and return the mem_id.

    ``strict``: ``ZOE_PEOPLE_STRICT_ATTACH`` as the entry point already read it (one read per fact write, passed down to
    every strict check below); ``None`` = this call reads it once itself.

    ``origin`` names the real writer when it is finer than the lane ``source`` (the LLM half
    of the person extractor shares ``source="conversation"`` with the regex half).

    ``source_excerpt`` is the text the fact was mined from (the user's utterance on
    the chat/voice lanes) — the evidence ``recall_evidence`` quotes. MemoryService
    scrubs and caps it at its write boundary; an edit carries the NEW evidence.

    ``pattern_type`` (birthday/preference/work/…) is stored on the row and
    drives the entity-keyed reconciliation: compact "Name: value" rows have no
    parseable attribute for text reconciliation, so same-person + same-kind
    supersession is decided by linkage instead (QA follow-up 2026-07-13).
    """
    if strict is None:
        strict = strict_attach_enabled()
    try:
        # Quality gate: this LLM person-extraction path was writing transcript
        # echoes as facts ("Zoe: is being addressed in a conversation"). Drop
        # anything that isn't shaped like a storable fact before it pollutes recall.
        from memory_quality import is_storable_fact
        storable, reason = is_storable_fact(text)
        if not storable:
            logger.debug("person_extractor: dropped non-fact (%s): %s", reason, _utag(text))
            from memory_reject_ledger import record_reject
            record_reject("person_extractor", reason)
            return None
        from memory_service import get_memory_service
        svc = get_memory_service()
        # The KIND guard before ANY reconcile or supersede (QA round 9 review: the entity-keyed supersede below returned before the
        # kind refusal, so a stored son could still be edited into a cat). memory_quality.kind_guard is the one guard every writer
        # path calls first; MemoryService.review(edit) / supersede_by re-check it at the write.
        from memory_quality import kind_guard, kind_refusal_tag
        refused, _kept = await kind_guard(svc, text, user_id)
        if refused:
            logger.info("person_extractor: %s", kind_refusal_tag(text))     # a code, the kinds and a hash: never the fact
            return None
        # Entity-keyed reconciliation (QA follow-up 2026-07-13): compact
        # "Name: value" rows ("Delia: March 15") have no parseable attribute, so
        # the text reconcile below can never supersede them. When this fact is
        # linked to a person and has a known kind, look for an existing row of
        # the SAME person + SAME kind: same value → keep the existing row;
        # different value → supersede it in place. Best-effort — any failure
        # falls through to the text reconcile + plain ingest.
        if pattern_type:
            try:
                handled = await _reconcile_same_kind_entity_row(
                    svc, text, user_id, person_name, entity_id, pattern_type, source,
                    source_excerpt, session_id, origin, strict=strict,
                )
            except Exception as exc:
                logger.debug(
                    "person_extractor: entity reconcile skipped (%s)", type(exc).__name__
                )
                handled = None
            if handled is not None:
                return handled
        # Cross-writer reconciliation (QA review F9): this path used to blind-ADD,
        # so a re-stated or corrected person fact accumulated near-duplicate /
        # contradicting rows next to the memory-expert and digest copies. Route
        # through the shared ADD/UPDATE/SKIP decision (entity-guarded on the
        # person's name). reconcile_for_ingest never raises — errors → ADD.
        try:
            from memory_quality import reconcile_for_ingest
            op, target_id = await reconcile_for_ingest(
                svc, text, user_id, title=person_name)
        except Exception as exc:
            logger.debug("person_extractor: reconciliation unavailable (%s) — plain ingest", exc)
            op, target_id = "add", None
        if op == "refuse":
            # the fact re-types a stored subject (memory_quality.kind_conflict): never written, whatever row it names
            from memory_quality import kind_refusal_tag

            logger.info("person_extractor: %s", kind_refusal_tag(text))
            return None
        if op in ("skip", "update") and target_id:
            # Linkage guard (Greptile P1): the matched row may have come from
            # another writer (raw voice_fact / digest) and NOT be keyed to this
            # person — returning/editing it would hand the activity/date/gift
            # callers a mem_id that person-scoped recall can't see, and edit
            # preserves the row's old entity link. Only reconcile onto rows
            # already keyed to THIS person (resolved uuid or same-name pending
            # slug); anything else falls back to a plain, correctly-linked ADD.
            try:
                target = await svc.get(target_id)
                meta = getattr(target, "metadata", None) or {}
                slug = f"slug:{person_name.lower().replace(' ', '_')}"
                acceptable = (
                    str(meta.get("entity_type") or "") in ("person", "person_pending")
                    and str(meta.get("entity_id") or "") in {e for e in (entity_id, slug) if e}
                )
                if acceptable and strict and str(meta.get("entity_id") or "") == slug:
                    # strict attach: a slug row belongs to whoever was called that name - never folded into a known
                    # person, and replaced for an unknown one only when the words show it is the same person
                    acceptable = (not _is_person_id(entity_id)) and (
                        op == "skip" or _same_unknown_person(target, person_name, source_excerpt, text))
            except Exception:
                acceptable = False
            if not acceptable:
                op, target_id = "add", None
        if op == "skip" and target_id:
            # Existing row is at least as informative — keep it, write nothing.
            logger.info("person_extractor: dedup-skip kept=%s cand=%s", target_id, _utag(text))
            return target_id
        if op == "update" and target_id:
            try:
                new_ref = await svc.review(
                    target_id,
                    decision="edit",
                    edits=text,
                    actor=source,
                    note="person fact supersede (QA F9)",
                    source_excerpt=source_excerpt,
                    session_id=session_id,
                    origin=origin,
                    acting=memory_actor.AUTOMATIC,
                )
                if new_ref is not None:
                    logger.info("person_extractor: superseded %s with %s", target_id, _utag(text))
                    # review(edit) keeps the row's old entity link. If this call
                    # holds a RESOLVED people.id but the matched row is still a
                    # same-name pending slug, promote it (Greptile P1) —
                    # relink_entity is metadata-only, per-user-locked, and a
                    # no-op unless the row is still person_pending. Best-effort:
                    # a failed relink leaves the pre-existing pending linkage,
                    # which the idle link-resolver also repairs.
                    try:
                        if entity_id and not entity_id.startswith("slug:"):
                            await svc.relink_entity(
                                user_id, new_ref.id, "person", entity_id, acting=memory_actor.AUTOMATIC)
                    except Exception as exc:
                        logger.debug("person_extractor: relink after supersede failed: %s", exc)
                    return new_ref.id
                if await _authority_refused_edit(svc, target_id, text, source, source_excerpt, origin):
                    logger.info("person_extractor: supersede of %s refused by authority", target_id)
                    _count_guard_drop("authority_held")
                    return AUTHORITY_BLOCKED
            except Exception as exc:
                logger.warning("person_extractor: supersede failed (%s) — plain ingest", exc)
        ref = await svc.ingest(
            text,
            user_id=user_id,
            source=source,
            session_id=session_id,
            memory_type=memory_type,
            status="approved",
            metadata={"pattern_type": pattern_type} if pattern_type else None,
            tags=["person", "auto_extract", person_name.lower()],
            entity_type="person" if entity_id and not entity_id.startswith("slug:") else "person_pending",
            entity_id=entity_id or f"slug:{person_name.lower().replace(' ', '_')}",
            source_excerpt=source_excerpt,
            origin=origin,
            acting=memory_actor.AUTOMATIC,
        )
        if ref is not None and (getattr(ref, "metadata", None) or {}).get("authority_blocked"):
            return AUTHORITY_BLOCKED
        return ref.id if ref else None
    except Exception as exc:
        logger.debug("person_extractor: mempalace ingest failed: %s", exc)
        return None


async def _write_activity(
    person_id: str,
    user_id: str,
    activity_type: str,
    description: str,
    source: str,
    db,
    mem_id: Optional[str] = None,
    venue: Optional[str] = None,
    session_id: Optional[str] = None,
) -> None:
    row_id = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO person_activities (id, person_id, user_id, activity_type, description, source, venue, session_id, mem_id) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                row_id, person_id, user_id, activity_type, description, source, venue, session_id, mem_id,
            )
        except Exception:
            await db.execute(
                "INSERT INTO person_activities (id, person_id, user_id, activity_type, description, source, venue, session_id, mem_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (row_id, person_id, user_id, activity_type, description, source, venue, session_id, mem_id),
            )
    except Exception as exc:
        logger.warning(
            "person_extractor: _write_activity failed for person=%s user=%s "
            "type=%s — activity NOT stored: %s",
            person_id, user_id, log_kind(activity_type), type(exc).__name__)


async def _write_date(
    person_id: str, user_id: str, label: str,
    month: Optional[int], day: Optional[int], year: Optional[int],
    db, mem_id: Optional[str] = None,
) -> None:
    row_id = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO person_important_dates (id, person_id, user_id, label, date_type, month, day, year, mem_id) "
                "VALUES ($1,$2,$3,$4,'birthday',$5,$6,$7,$8)",
                row_id, person_id, user_id, label, month, day, year, mem_id,
            )
        except Exception:
            await db.execute(
                "INSERT INTO person_important_dates (id, person_id, user_id, label, date_type, month, day, year, mem_id) "
                "VALUES (?,?,?,?,'birthday',?,?,?,?)",
                (row_id, person_id, user_id, label, month, day, year, mem_id),
            )
    except Exception as exc:
        logger.warning(
            "person_extractor: _write_date failed for person=%s user=%s "
            "— date NOT stored: %s", person_id, user_id, type(exc).__name__)


async def _write_gift(
    person_id: str, user_id: str, description: str, status: str, source: str,
    db, mem_id: Optional[str] = None,
) -> None:
    row_id = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO person_gift_ideas (id, person_id, user_id, description, status, source, mem_id) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7)",
                row_id, person_id, user_id, description, status, source, mem_id,
            )
        except Exception:
            await db.execute(
                "INSERT INTO person_gift_ideas (id, person_id, user_id, description, status, source, mem_id) "
                "VALUES (?,?,?,?,?,?,?)",
                (row_id, person_id, user_id, description, status, source, mem_id),
            )
    except Exception as exc:
        logger.warning(
            "person_extractor: _write_gift failed for person=%s user=%s "
            "— gift idea NOT stored: %s", person_id, user_id, type(exc).__name__)


async def _write_bucket(
    person_id: str, user_id: str, description: str,
    db, mem_id: Optional[str] = None,
) -> None:
    row_id = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO person_bucket_list (id, person_id, user_id, description, mem_id) "
                "VALUES ($1,$2,$3,$4,$5)",
                row_id, person_id, user_id, description, mem_id,
            )
        except Exception:
            await db.execute(
                "INSERT INTO person_bucket_list (id, person_id, user_id, description, mem_id) "
                "VALUES (?,?,?,?,?)",
                (row_id, person_id, user_id, description, mem_id),
            )
    except Exception as exc:
        logger.warning(
            "person_extractor: _write_bucket failed for person=%s user=%s "
            "— bucket-list item NOT stored: %s", person_id, user_id, type(exc).__name__)


async def _current_edge_for_pair(db, user_id: str, pid_a: str, pid_b: str):
    """Return (id, rel_type) of the CURRENT edge for the pair (``valid_to IS NULL``), or None. Read-only."""
    import people_graph as _pg

    return await _pg.current_edge(db, user_id, pid_a, pid_b)


def _edge_authority_and_rank(source: str, text: str) -> tuple:
    """``(authority, rank)`` an edge written from ``text`` by ``source`` deserves. ``authority``: the person's own words
    by a user-class lane (``conversation`` / ``voice`` regex over the user turn) are ``user_stated``; any other source (a
    digest, a batch pass, an unknown lane) is ``inferred`` and cannot close an edge the user stated. ``rank``: the
    ``memory_authority.RANK`` of the writer, stored on the edge as ``speaker_rank``."""
    import memory_authority as _auth

    res = _auth.resolve_write(source, text, anchor_text=text)
    return (_auth.authority_of(res.cls) if res.rank >= _auth.USER_RANK else _auth.INFERRED), int(res.rank)


def _edge_authority_for(source: str, text: str) -> str:
    """The authority label an edge written from ``text`` by ``source`` deserves (see ``_edge_authority_and_rank``)."""
    return _edge_authority_and_rank(source, text)[0]


async def _edge_authority(db, user_id: str, edge_id: str) -> str:
    """The stamped ``authority`` of a person_relationships edge ("" = unstamped legacy row,
    or a database without the column - migration 0037). Read-only; never raises."""
    for sql, args in (
        ("SELECT authority FROM person_relationships WHERE id=$1 AND user_id=$2", (edge_id, user_id)),
        ("SELECT authority FROM person_relationships WHERE id=? AND user_id=?", (edge_id, user_id)),
    ):
        try:
            cur = await db.execute(sql, *args) if "$1" in sql else await db.execute(sql, args)
            row = await cur.fetchone()
            return str(row[0] or "") if row else ""
        except Exception:  # noqa: BLE001 - wrong param style / no such column
            continue
    return ""


async def _edge_may_change(db, user_id: str, edge_id: str, authority: str, origin: str,
                           name_a: str, name_b: str, rel_type: str, *,
                           pid_a: str = "", pid_b: str = "", rel_group: str = "",
                           old_rel_type: str = "") -> bool:
    """The people-graph half of the authority wall: may ``origin`` (writing with
    ``authority``) close the current edge ``edge_id`` for a different relationship?

    A refusal leaves a disputed candidate (contradicts_id = "edge:<id>") that carries the
    whole edge change (edge id, the two person ids, the old / new relationship and group):
    approving it through ``MemoryService.review`` applies it to the graph
    (``apply_edge_dispute``) - the candidate alone never changes the structured relationship."""
    import memory_authority as _auth

    if not _auth.active():
        return True
    by_label = {_auth.USER_STATED: _auth.USER_STATED, _auth.USER_CONFIRMED: _auth.USER_CONFIRMED,
                _auth.INFERRED: _auth.MODEL_FROM_TRANSCRIPT}
    power = _auth.RANK[by_label.get(authority, _auth.MODEL_FROM_TRANSCRIPT)]
    # An UNSTAMPED edge (written before migration 0037, or on a database that has not run it)
    # is the user's until shown otherwise - the same rule memory rows follow.
    edge_cls = by_label.get(await _edge_authority(db, user_id, edge_id), _auth.USER_STATED)
    if _auth.may_override(power, edge_cls):
        return True
    _auth.log_blocked(origin, "relationship", user_id=user_id, action="edge")
    if not _auth.enabled():
        return True  # shadow: said what it WOULD have refused
    try:
        from memory_service import get_memory_service

        await get_memory_service().record_candidate(
            f"{name_a} is {name_b}'s {rel_type.replace('_', ' ')}.", user_id=user_id,
            writer=origin, contradicts=f"edge:{edge_id}", kind="relationship",
            memory_type="person",
            extra={
                "edge_id": edge_id, "edge_person_a_id": pid_a, "edge_person_b_id": pid_b,
                "edge_old_rel": old_rel_type, "edge_new_rel": rel_type,
                "edge_rel_group": rel_group,
                "edge_old_text": (name_a + " is " + name_b + "'s " + old_rel_type.replace("_", " ") + "."
                                  if old_rel_type else ""),
            },
            acting=memory_actor.AUTOMATIC,
        )
    except Exception as exc:  # noqa: BLE001 - the candidate is a courtesy, the wall is the rule
        logger.debug("person_extractor: edge candidate not stored (%s)", type(exc).__name__)
    return False


def _relationship_labels(rel_type: str) -> tuple[str, str]:
    from routers.people import RELATIONSHIP_TYPES

    for entries in RELATIONSHIP_TYPES.values():
        for key, la, lb in entries:
            if key == rel_type:
                return la, lb
    label = rel_type.replace("_", " ").title()
    return label, label


async def apply_edge_dispute(
    db,
    user_id: str,
    edge_id: str,
    *,
    new_rel_type: str,
    rel_group: str = "personal",
    person_a_id: str = "",
    person_b_id: str = "",
    authority: str = "user_confirmed",
    origin: str = "review_ui",
) -> Optional[str]:
    """Apply an APPROVED relationship dispute to the graph: close the pair's current edge and
    open ``new_rel_type`` (history kept: ``valid_to`` / ``superseded_by``), stamped with the
    approver's authority. The person has decided, so ``_edge_may_change`` is not consulted.

    The pair comes from the stored ``edge_id`` (falling back to the candidate's person ids when
    that edge is gone). Idempotent: when the pair's current edge already IS ``new_rel_type`` the
    call is a no-op that returns it. Returns the new current edge's id, or ``None`` when the
    change could not be applied (no such pair, or the insert failed - the old edge is re-opened
    so the pair never loses its current edge)."""
    from person_merge import _fetchone  # the people-graph writer's dual-driver SELECT

    if not (user_id and new_rel_type):
        return None
    row = await _fetchone(
        db,
        "SELECT person_a_id, person_b_id FROM person_relationships WHERE id=$1 AND user_id=$2",
        "SELECT person_a_id, person_b_id FROM person_relationships WHERE id=? AND user_id=?",
        (edge_id, user_id),
    ) if edge_id else None
    pid_a, pid_b = (str(row[0]), str(row[1])) if row else (person_a_id, person_b_id)
    if not (pid_a and pid_b) or pid_a == pid_b:
        return None

    import people_graph as _pg

    current = await _current_edge_for_pair(db, user_id, pid_a, pid_b)
    if current is not None and current[1] == new_rel_type:
        return str(current[0])  # already applied
    lbl_a, lbl_b = _relationship_labels(new_rel_type)
    spec = _pg.EdgeSpec(new_rel_type, lbl_a, lbl_b, rel_group, authority=authority, origin=origin,
                        evidence=_pg.Evidence(speaker_rank=_pg.rank_for_authority(authority)))
    try:
        change = await _pg.replace_current_edge(
            db, user_id, pid_a, pid_b, spec, expect_old_id=str(current[0]) if current is not None else None)
    except Exception as exc:  # noqa: BLE001 - the transaction rolled back: the pair keeps its current edge
        logger.warning("person_extractor: apply_edge_dispute failed for user=%s: %s", user_id, exc)
        return None
    if change.status in ("inserted", "superseded", "unchanged"):
        return change.edge_id
    return None


async def _mint_stub(db, user_id: str, name: str, ctx: str) -> Optional[str]:
    """A bare ``is_partial`` people row for a name nobody has; its id, or None when the insert failed."""
    pid = str(uuid.uuid4())
    try:
        try:
            await db.execute(
                "INSERT INTO people (id, user_id, name, circle, context, visibility, is_partial) "
                "VALUES ($1,$2,$3,'circle',$4,'family',1)",
                pid, user_id, name, ctx,
            )
        except Exception:
            await db.execute(
                "INSERT INTO people (id, user_id, name, circle, context, visibility, is_partial) "
                "VALUES (?,?,?,'circle',?,'family',1)",
                (pid, user_id, name, ctx),
            )
        await db.commit()
        return pid
    except Exception as exc:
        logger.warning("person_extractor: stub insert for %s user=%s failed: %s", _utag(name), user_id, type(exc).__name__)
        return None


def _name_key(name: str) -> tuple:
    return tuple(re.findall(r"\w+", unicodedata.normalize("NFKD", str(name or "")).casefold()))


def _names_overlap(a: str, b: str) -> bool:
    """One name's words all sit inside the other's ("Sarah" / "Sarah Smith"): the same person is a live possibility."""
    ka, kb = _name_key(a), _name_key(b)
    if not ka or not kb:
        return False
    short, long_ = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    return set(short) <= set(long_)


async def _hold_edge_belief(user_id: str, name_a: str, name_b: str, rel_type: str, *, origin: str, authority: str,
                            basis: str, contradicts: str = "", extra: Optional[dict] = None) -> None:
    """Keep a relationship the person stated that the graph did not apply, as a PENDING candidate (never recalled,
    never dropped): the new belief is recorded for the person to confirm, and approving it applies the edge change
    (``MemoryService.review`` -> ``apply_edge_dispute``) when it disputes an edge. ``basis``: why it was held
    (``temporal_flag_off`` | ``ambiguous_name``). Best effort and silent on failure - the candidate is the record, the
    graph's rules are the wall."""
    try:
        import memory_authority as _auth
        from memory_service import get_memory_service

        await get_memory_service().record_candidate(
            f"{name_a} is {name_b}'s {rel_type.replace('_', ' ')}.", user_id=user_id, writer=origin,
            contradicts=contradicts, kind="relationship", memory_type="person", status="pending", basis=basis,
            cls=_auth.USER_STATED if authority == _auth.USER_STATED else None, extra=extra or {},
            acting=memory_actor.AUTOMATIC,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("person_extractor: held relationship not recorded (%s)", type(exc).__name__)


async def _hold_fact_belief(user_id: str, name: str, fact_text: str, *, origin: str, basis: str,
                            extra: Optional[dict] = None) -> None:
    """A person fact that could not be attached to ONE person (the name is ambiguous), kept as a PENDING candidate:
    never recalled, never dropped. Best effort, silent on failure."""
    try:
        import memory_authority as _auth
        from memory_service import get_memory_service

        await get_memory_service().record_candidate(
            fact_text[:300], user_id=user_id, writer=origin, kind="fact", memory_type="person", status="pending",
            basis=basis, cls=_auth.USER_STATED, extra=extra or {},
            acting=memory_actor.AUTOMATIC,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("person_extractor: held fact not recorded (%s)", type(exc).__name__)


async def _held_edge(res, name: str, user_id: str, name_a: str, name_b: str, rel_type: str, rel_group: str, db,
                     origin: str, authority: str, context_text: str) -> bool:
    """Strict attach (``_attach_hold_basis``): True when ``name`` matched ONE person but not surely THAT person - the edge
    is kept as a pending candidate and nothing is written or minted. Always False with the flag off."""
    basis = await _attach_hold_basis(res, user_id, db, context_text, strict=True)    # callers call this only under strict
    if not basis:
        return False
    logger.info("PERSON_NOT_GUESSED user=%s tier=%s basis=%s - edge %s held", user_id, res.tier, basis, log_kind(rel_type))
    await _hold_edge_belief(user_id, name_a, name_b, rel_type, origin=origin, authority=authority, basis=basis,
                            extra=_held_extra(res, name, edge_rel_group=rel_group))
    return True


async def _write_relationship(
    user_id: str,
    name_a: str,
    name_b: str,
    rel_type: str,
    rel_group: str,
    db,
    *,
    authority: str = "user_stated",
    origin: str = "person_extractor",
    evidence=None,
    context_text: str = "",
    strict: Optional[bool] = None,
) -> None:
    """Upsert a relationship edge, creating partial stubs for unknown people.

    ``authority`` / ``origin`` (memory_authority): ``process_text`` reads the user's own
    turn, so its edges are ``user_stated`` (the default). The edge is stamped with its
    writer, and an ``inferred`` writer can never CLOSE an edge the user stated (or one
    that is unstamped - a legacy edge is the user's until shown otherwise): it leaves a
    pending candidate instead and logs ``AUTHORITY_BLOCKED``.

    The people graph's invariants (``people_graph``, ADR-relationship-memory): a name two people answer to is never
    guessed - the belief is held as a pending candidate; closing the old edge and opening the new one is one
    transaction under the pair's advisory lock; with the temporal flag OFF a changed relationship is no longer dropped
    silently - it is kept as a pending candidate; ``evidence`` (``people_graph.Evidence``: turn id, quote span, speaker
    rank) is stored on the edge. ``context_text``: the words the edge was read from, for the strict-attach rule
    (``_attach_hold_basis``, ``ZOE_PEOPLE_STRICT_ATTACH``); unread with the flag off. ``strict``: the flag as the caller
    already read it (``None`` = this edge reads it once here)."""
    if strict is None:
        strict = strict_attach_enabled()  # the ONE flag read; off = main's behaviour before any attachment check
    import people_graph as _pg
    from routers.people import _WORK_GROUPS

    lbl_a, lbl_b = _relationship_labels(rel_type)
    inferred_ctx = "work" if rel_group in _WORK_GROUPS else "personal"
    ev = evidence if evidence is not None else _pg.Evidence()
    if ev.speaker_rank is None:
        ev = _pg.Evidence(ev.turn_id, ev.quote_span, _pg.rank_for_authority(authority))

    resolved = [await _resolve_person(n, user_id, db) for n in (name_a, name_b)]
    for res, name in zip(resolved, (name_a, name_b)):
        if res.ambiguous:        # before any stub is minted: a held belief must not leave a half-made person behind
            logger.info("PERSON_AMBIGUOUS user=%s tier=%s candidates=%d - edge %s held, not guessed",
                        user_id, res.tier, len(res.matches), log_kind(rel_type))
            await _hold_edge_belief(user_id, name_a, name_b, rel_type, origin=origin, authority=authority,
                                    basis="ambiguous_name", extra={"edge_rel_group": rel_group, "ambiguous_name": name})
            return
    for res, name in zip(resolved, (name_a, name_b)) if strict else ():
        if await _held_edge(res, name, user_id, name_a, name_b, rel_type, rel_group, db, origin, authority, context_text):
            return
    # Neither name is a person yet and one name stands inside the other ("Sarah Smith is Sarah's sister"): they may be ONE
    # person or two, and minting both would make "Sarah" a second contact for the same Sarah (or link the wrong pair).
    # Ask, don't guess: nothing is minted, the belief is held as a pending candidate.
    if any(r.status == "none" for r in resolved) and _names_overlap(name_a, name_b):
        if _name_key(name_a) != _name_key(name_b):          # "Sam is Sam's ..." is just a self-edge: dropped below
            logger.info("PERSON_SAME_NAME_PAIR user=%s - edge %s held, one person or two is not guessed", user_id, log_kind(rel_type))
            await _hold_edge_belief(user_id, name_a, name_b, rel_type, origin=origin, authority=authority,
                                    basis="same_name_pair", extra={"edge_rel_group": rel_group})
        return
    # Create in order and RE-RESOLVE the second name after the first create: a contact minted for the first name is
    # visible to the second lookup, so two lookups made before any write can never mint two rows for one person.
    pid_a = resolved[0].person_id or await _mint_stub(db, user_id, name_a, inferred_ctx)
    res_b = resolved[1] if resolved[0].person_id else await _resolve_person(name_b, user_id, db)
    if res_b.ambiguous:
        logger.info("PERSON_AMBIGUOUS user=%s tier=%s candidates=%d - edge %s held, not guessed",
                    user_id, res_b.tier, len(res_b.matches), log_kind(rel_type))
        await _hold_edge_belief(user_id, name_a, name_b, rel_type, origin=origin, authority=authority,
                                basis="ambiguous_name", extra={"edge_rel_group": rel_group, "ambiguous_name": name_b})
        return
    if strict and res_b is not resolved[1] and await _held_edge(res_b, name_b, user_id, name_a, name_b, rel_type, rel_group, db, origin,
                                                     authority, context_text):
        return
    pid_b = res_b.person_id or (await _mint_stub(db, user_id, name_b, inferred_ctx) if pid_a else None)
    pids = []
    for pid, name in ((pid_a, name_a), (pid_b, name_b)):
        if not pid:
            logger.warning("person_extractor: _write_relationship could not resolve %s for user=%s - edge %s NOT stored",
                           _utag(name), user_id, log_kind(rel_type))
            return
        pids.append(pid)
    pid_a, pid_b = pids
    if pid_a == pid_b:
        return

    spec = _pg.EdgeSpec(rel_type, lbl_a, lbl_b, rel_group, authority=authority, origin=origin, evidence=ev)
    try:
        existing = await _current_edge_for_pair(db, user_id, pid_a, pid_b)
        expect: object = None
        if existing is not None:
            existing_id, existing_type = existing
            if existing_type == rel_type:
                return  # unchanged relationship - nothing to supersede or insert
            if not temporal_relationships_enabled():
                # The person said the relationship CHANGED and supersession is off: the current edge stays, and the
                # new belief is kept for them to confirm instead of vanishing.
                await _hold_edge_belief(
                    user_id, name_a, name_b, rel_type, origin=origin, authority=authority, basis="temporal_flag_off",
                    contradicts="edge:" + str(existing_id),
                    extra={"edge_id": str(existing_id), "edge_person_a_id": pid_a, "edge_person_b_id": pid_b,
                           "edge_old_rel": existing_type, "edge_new_rel": rel_type, "edge_rel_group": rel_group})
                return
            if not await _edge_may_change(db, user_id, existing_id, authority, origin, name_a, name_b, rel_type,
                                          pid_a=pid_a, pid_b=pid_b, rel_group=rel_group, old_rel_type=existing_type):
                return
            expect = str(existing_id)
        change = await _pg.replace_current_edge(db, user_id, pid_a, pid_b, spec, expect_old_id=expect)
        if change.status == "stale":
            logger.info("person_extractor: edge %s for user=%s changed under the writer - not applied", log_kind(rel_type), user_id)
            return
        if change.status not in ("inserted", "superseded"):
            return
        # Update context for both people
        for pid in (pid_a, pid_b):
            try:
                await db.execute(
                    "UPDATE people SET context=$1 WHERE id=$2 AND user_id=$3",
                    inferred_ctx, pid, user_id,
                )
            except Exception:
                await db.execute(
                    "UPDATE people SET context=? WHERE id=? AND user_id=?",
                    (inferred_ctx, pid, user_id),
                )
        await db.commit()
        logger.debug("_write_relationship: %s -[%s]- %s", _utag(name_a), log_kind(rel_type), _utag(name_b))
    except Exception as exc:
        logger.warning(
            "person_extractor: _write_relationship failed for user=%s "
            "%s -[%s]- %s — edge NOT stored: %s",
            user_id, _utag(name_a), log_kind(rel_type), _utag(name_b), type(exc).__name__)


async def _post_write_hooks(
    person_id: str, user_id: str, db,
) -> None:
    """Increment notification_count, update last_contacted_at, recalc health_score, push WS event."""
    try:
        try:
            await db.execute(
                "UPDATE people SET notification_count = notification_count + 1, "
                "last_contacted_at = $1 WHERE id = $2 AND user_id = $3",
                datetime.utcnow().isoformat() + "Z", person_id, user_id,
            )
        except Exception:
            await db.execute(
                "UPDATE people SET notification_count = notification_count + 1, "
                "last_contacted_at = ? WHERE id = ? AND user_id = ?",
                (datetime.utcnow().isoformat() + "Z", person_id, user_id),
            )
    except Exception as exc:
        logger.warning(
            "person_extractor: _post_write_hooks contact update failed for "
            "person=%s user=%s — last_contacted_at/notification_count stale: %s",
            person_id, user_id, type(exc).__name__)

    try:
        from person_health import recalc_and_save
        await recalc_and_save(person_id, user_id, db)
    except Exception as exc:
        logger.debug("_post_write_hooks: health recalc failed: %s", exc)

    try:
        from push import broadcaster
        await broadcaster.broadcast(
            "people", "people:updated", {"person_id": person_id}, user_id=user_id
        )
    except Exception:
        pass


# ── Main entry point ──────────────────────────────────────────────────────────

async def _names_forgotten(user_id: str, text: str, source: str) -> bool:
    """Does ``text`` name an entity this user forgot (the durable ledger, near spellings too)? A person row, an edge or a fact must
    not be re-created from an inferred mention of a forgotten name - the 300 s tombstone is long gone by the nightly pass. The
    person's own explicit teach is never routed here (``contacts_conversation`` / the review UI). Fail-open: a ledger blip loses nothing."""
    try:
        import memory_forgotten

        if await memory_forgotten.matches(user_id, text, near=True):
            logger.info("person_extractor: skipped - names a forgotten entity (ledger) (user=%s source=%s)", user_id, source)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


#: the per-person tables whose rows carry the ``mem_id`` of the memory row they were written beside
SATELLITES = ("person_activities", "person_important_dates", "person_gift_ideas", "person_bucket_list")


async def erase_for_rows(user_id: str, row_ids, *, db=None) -> int:
    """The row erase (``MemoryService.erase_rows``) follows each memory id into ``SATELLITES``: the activity, date, gift idea or
    bucket-list line written beside a forgotten row goes with it. RAISES on a store failure (the erase is then not done and is
    retried); a table that is not migrated, or a process that never had a database, holds nothing to clear. Returns rows removed."""
    ids = [str(i) for i in dict.fromkeys(row_ids or ()) if i]
    if not ids or not (user_id or "").strip():
        return 0
    from memory_forget_cascade import _store_missing, _with_db

    async def go(conn) -> int:
        n = 0
        for table in SATELLITES:
            try:
                cur = await conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND mem_id IN ({', '.join('?' for _ in ids)})",
                                         (user_id, *ids))
            except Exception as exc:  # noqa: BLE001
                if _store_missing(exc):
                    continue
                raise
            n += max(0, int(getattr(cur, "rowcount", 0) or 0))
        await conn.commit()
        return n

    try:
        return await _with_db(db, go)
    except Exception as exc:  # noqa: BLE001
        if _store_missing(exc):
            return 0
        raise


async def _opted_out(user_id: str, source: str, origin: str | None = None) -> bool:
    """True when ``user_id`` opted out of automatic memory capture AND this writer is automatic (``user_prefs.MEMORY_OPT_OUT_SOURCES``).
    The people / relationship / birthday / activity / gift rows are written here BEFORE any MemoryService ingest (whose chokepoint
    honours the opt-out), so the entry points check it themselves. ``journal`` / ``notes`` are not automatic sources (a recorded
    exemption, open-problems.md). Fail-open on a lookup failure, like the chokepoint: a preference read must never lose a fact."""
    try:
        import user_prefs

        if source not in user_prefs.MEMORY_OPT_OUT_SOURCES and (origin or "") not in user_prefs.MEMORY_OPT_OUT_SOURCES:
            return False
        return bool(await user_prefs.is_memory_opted_out(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.debug("person_extractor: opt-out lookup failed (%s) - treating as opted in", exc)
        return False


async def apply_person_fact(
    name: str,
    fact_type: str,
    value: str,
    *,
    user_id: str,
    source: str,
    session_id: str | None = None,
    db=None,
    source_excerpt: str | None = None,
    origin: str | None = None,
) -> bool:
    """Apply one structured person fact (regex or LLM). Returns True if written.
    ``origin``: the real writer when finer than ``source`` (``person_extractor_llm``).
    ``source_excerpt``: the text it was mined from (see ``_ingest_to_mempalace``)."""
    name = (name or "").strip()
    value = (value or "").strip()
    if not name or not value:
        return False
    # The LLM pass hands over whatever the 4B called a "name": "the meaning" (from a question about the meaning of life) became a
    # household contact that stayed in every recall packet. The regex path has always been gated by ``_looks_like_person_name``;
    # this is the same gate at the one entry the model reaches (QA round 4, open since round 1).
    if not _looks_like_person_name(name) or not _plausible_name_shape(name):
        logger.info("person_extractor: skipped non-name from the model (%s)", log_kind(fact_type))
        _count_guard_drop("non_name")
        return False
    if await _opted_out(user_id, source, origin):
        return False
    # the value too: "Tove visits Dana every week" must not land as Tove's activity once Dana is forgotten (the excerpt it was mined
    # from is the third place the name can ride in)
    if await _names_forgotten(user_id, "\n".join(t for t in (name, value, source_excerpt or "") if t), origin or source):
        return False

    # The speaker's OWN facts ("its priya ... night shift nurse", "im 36") are the USER's, not a contact called Priya: stored as
    # "Priya: 36" beside "Asha: 5" the packet could not tell the speaker from the people they talk about, and the daughter's age came
    # back as the mother's (QA round 7). Filed as a user fact that names the speaker, with no person node.
    try:
        import own_name
        from people_utils import _fold_name

        # the name the speaker gave for THEMSELF in the very text this fact was mined from ("its priya, night shift nurse"): the
        # account-name list alone is a suppression list, never identity - "my colleague Priya is a teacher" is a different Priya
        _intro = own_name.introduced_name(source_excerpt or "")
        if _intro and own_name.is_own(name, frozenset({_fold_name(_intro), _fold_name(_intro).split()[0]})):
            own_text = re.sub(rf"(?i)\b{re.escape(name)}\b", "User", value, count=1) if re.search(
                rf"(?i)\b{re.escape(name)}\b", value) else f"User ({name}): {value}"
            mem_id = await _ingest_own_fact(own_text[:300], user_id, source=source, session_id=session_id,
                                            source_excerpt=source_excerpt, origin=origin)
            return bool(mem_id) and mem_id != AUTHORITY_BLOCKED
    except Exception as exc:  # noqa: BLE001 - never stop a write over this
        logger.debug("apply_person_fact: own-name filing failed (%s)", type(exc).__name__)

    _db, should_close = await _ensure_db(db)
    if _db is None:
        return False

    # POOL-LEAK guard: when _ensure_db OPENED this connection (db was None), it
    # is an owned pooled connection that MUST be released. This function runs
    # per extracted fact on every chat turn; leaking one connection per call
    # drained the 10-slot pool in ~8 memory-bearing turns and wedged ALL of
    # /api/chat while /health stayed green (live outage, 2026-07-12).
    try:
        pattern_type = fact_type.strip().lower()
        if pattern_type == "bucket_list":
            pattern_type = "bucket"

        fact_text = value if name.lower() in value.lower() else f"{name}: {value}"
        if pattern_type != "birthday" and _correction_on() and _is_age_of(fact_text, name):
            # The model has no "age" type and files an age as whatever it picks: an age is ONE
            # current value per person, so it is keyed "age" and a new age supersedes the old one.
            pattern_type = "age"
        _resolve_failed = False
        try:
            res = await _resolve_person(name, user_id, _db)
        except Exception as exc:  # noqa: BLE001
            logger.debug("apply_person_fact: resolve failed for %s: %s", _utag(name), type(exc).__name__)
            res = None
            _resolve_failed = True      # a failed lookup is NOT "no such person": the name is never repaired on the strength of it
        # "also kais 21 not 22": a correction turn names its subject and the lazily typed possessive was read as a person called
        # "Kais" (QA round 7: the row "Kais: 21", and Kai's age then unanswerable). When nobody is called Kais but the member's Kai
        # exists, the fact is Kai's; with nobody known either way the name stands as typed (a real "Chris" is never shortened).
        try:
            # only a POSITIVE "no such person" is an absence: an ambiguous resolution (two Carloses) has no person_id either, but it is a match
            # that the ambiguity guard below must see - shortening it would file the fact on a different person
            _ambiguous = bool(getattr(res, "ambiguous", False))
            if not _resolve_failed and (res is None or (not getattr(res, "person_id", None) and not _ambiguous)) and source_excerpt and len(name) > 3 \
                    and name.lower().endswith("s") and not name.lower().endswith("ss"):
                import value_correction

                corr = value_correction.statement(source_excerpt)
                if corr is not None and corr.subject.lower() == name.lower() and value_correction.may_shorten(corr, False, _ambiguous):
                    alt = await _resolve_person(name[:-1], user_id, _db)
                    if alt is not None and getattr(alt, "person_id", None) and not alt.ambiguous:
                        name, res = name[:-1], alt
                        fact_text = value if name.lower() in value.lower() else f"{name}: {value}"
        except Exception:  # noqa: BLE001 - never stop a write over a name repair
            pass
        if res is not None and res.ambiguous:
            # two people answer to this name: held as a pending candidate, never stored as an approved slug-keyed fact
            logger.info("PERSON_AMBIGUOUS user=%s tier=%s candidates=%d - %s for %s held, not guessed",
                        user_id, res.tier, len(res.matches), log_kind(pattern_type), _utag(name))
            await _hold_fact_belief(user_id, name, fact_text, origin=origin or source, basis="ambiguous_name",
                                    extra={"ambiguous_name": name, "fact_type": pattern_type})
            return False
        _strict = strict_attach_enabled()      # the ONE flag read for this fact write, passed down to the ingest
        _basis = await _attach_hold_basis(res, user_id, _db, source_excerpt or "", strict=True) if _strict else ""
        if _basis:
            # one person answers to this name, but not surely THIS person (strict attach): held, never filed on a guess
            logger.info("PERSON_NOT_GUESSED user=%s tier=%s basis=%s - %s held", user_id, res.tier, _basis, log_kind(pattern_type))
            await _hold_fact_belief(user_id, name, fact_text, origin=origin or source, basis=_basis,
                                    extra=_held_extra(res, name, fact_type=pattern_type))
            return False
        person_uuid = res.person_id if res is not None else None
        entity_id = person_uuid

        mem_id = await _ingest_to_mempalace(
            fact_text[:300],
            user_id,
            name,
            entity_id,
            memory_type="person",
            source=source,
            session_id=session_id,
            pattern_type=pattern_type,
            source_excerpt=source_excerpt,
            origin=origin,
            strict=_strict,
        )

        if mem_id == AUTHORITY_BLOCKED:
            # The memory write was refused as an overwrite of the user's own words and left
            # a pending candidate: the dates / activities / gifts tables are not the place
            # to apply it (the user confirms the candidate, then it applies).
            return False

        if not person_uuid:
            return bool(mem_id)

        try:
            if pattern_type == "preference":
                await _write_activity(person_uuid, user_id, "fact", fact_text, source, _db, mem_id, session_id=session_id)
            elif pattern_type == "birthday":
                month, day, year = _parse_birthday(value)
                await _write_date(person_uuid, user_id, f"{name}'s birthday", month, day, year, _db, mem_id)
                await _write_activity(person_uuid, user_id, "birthday_recorded", fact_text, source, _db, mem_id, session_id=session_id)
            elif pattern_type == "work":
                await _write_activity(person_uuid, user_id, "fact", fact_text, source, _db, mem_id, session_id=session_id)
            elif pattern_type == "meeting":
                await _write_activity(person_uuid, user_id, "meeting", fact_text, source, _db, mem_id, session_id=session_id)
            elif pattern_type == "gift_idea":
                await _write_gift(person_uuid, user_id, value[:200], "idea", source, _db, mem_id)
            elif pattern_type == "gift_given":
                await _write_gift(person_uuid, user_id, value[:200], "given", source, _db, mem_id)
            elif pattern_type == "bucket":
                await _write_bucket(person_uuid, user_id, fact_text[:300], _db, mem_id)
            else:
                await _write_activity(person_uuid, user_id, "fact", fact_text, source, _db, mem_id, session_id=session_id)
            await _post_write_hooks(person_uuid, user_id, _db)
            return True
        except Exception as exc:
            logger.debug("apply_person_fact failed for %s: %s", _utag(name), type(exc).__name__)
            return False
    finally:
        if should_close and _db is not None:
            try:
                await _db.close()
            except Exception:
                pass


async def process_text(
    text: str,
    *,
    user_id: str,
    source: str = "conversation",
    session_id: Optional[str] = None,
    db=None,
) -> int:
    """Extract person facts from text, writing to PostgreSQL + MemPalace.

    Opens its own DB connection if db is None.
    Returns count of facts written.
    """
    if not text or not user_id or is_unidentified(user_id):
        return 0
    # BM5: an off-the-record turn is never mined.
    try:
        import memory_provenance as _mp

        if _mp.is_off_record(user_id, text):
            return 0
    except Exception:  # noqa: BLE001
        pass
    if await _opted_out(user_id, source):
        return 0
    if await _names_forgotten(user_id, text, source):
        return 0
    # "his birthday is 7/8/1991" -> "7 August 1991" BEFORE any pattern or stored fact sees
    # it (household day-first order, date_locale.py): the raw numeric form was stored as is
    # and a month-first model later rewrote it as July 8.
    from date_locale import normalize_numeric_dates
    text = normalize_numeric_dates(text)
    # Only the owner's own words are mined: the people in a pasted email, or in another person's quoted speech,
    # are not the owner's contacts or the owner's facts (own_words; ZMB I1/I2).
    import own_words
    original_turn = text           # evidence pointers are into the turn as spoken, not the own-words excerpt mined below
    own = own_words.analyze(text)
    if own.changed:
        own_words.count_drops("person_extractor", own)
        text = own.text
        if not text.strip():
            return 0

    _db, _opened = await _ensure_db(db)
    if _db is None:
        return 0

    written = 0

    try:
        # Collect all matches across all patterns
        tasks: list[tuple[str, str, str]] = []  # (name, fact_text, pattern_type)

        # ── Preferences ────────────────────────────────────────────────────
        for m in _PREF_RE.finditer(text):
            name, what = m.group(1).strip(), m.group(2).strip()
            tasks.append((name, f"{name} {m.group(0).split(name, 1)[1].strip()[:200]}", "preference"))

        # ── Birthday ────────────────────────────────────────────────────────
        for m in _BDAY_RE.finditer(text):
            name, raw_date = m.group(1).strip(), m.group(2).strip()
            month, day, year = _parse_birthday(raw_date)
            if month or day:
                fact_text = f"{name}'s birthday is {raw_date}"
                tasks.append((name, fact_text, "birthday"))

        # ── Work ────────────────────────────────────────────────────────────
        for m in _WORK_RE.finditer(text):
            name, where = m.group(1).strip(), m.group(2).strip()
            tasks.append((name, f"{name} works at {where[:100]}", "work"))

        # ── Meeting ─────────────────────────────────────────────────────────
        for m in _MEETING_RE.finditer(text):
            name = m.group(1).strip()
            venue = m.group(2).strip() if len(m.groups()) > 1 and m.group(2) else None
            tasks.append((name, f"Met {name}" + (f" at {venue}" if venue else ""), "meeting"))

        # ── Gift ideas ───────────────────────────────────────────────────────
        for m in _GIFT_IDEA_RE.finditer(text):
            name, item = m.group(1).strip(), m.group(2).strip()
            tasks.append((name, f"Gift idea for {name}: {item[:150]}", "gift_idea"))

        # ── Gift given ───────────────────────────────────────────────────────
        for m in _GIFT_GIVEN_RE.finditer(text):
            name, item = m.group(1).strip(), m.group(2).strip()
            tasks.append((name, f"Gave {name} a {item[:150]}", "gift_given"))

        # ── Bucket list ──────────────────────────────────────────────────────
        for m in _BUCKET_RE.finditer(text):
            activity, name = m.group(1).strip(), m.group(2).strip()
            tasks.append((name, f"Want to {activity[:150]} with {name}", "bucket"))

        # ── Relationships ────────────────────────────────────────────────────
        _strict_once = StrictOnce()     # ZOE_PEOPLE_STRICT_ATTACH: read at most ONCE per pass (first edge, named list or fact)
        for m in _REL_RE.finditer(text):
            if m.group("role1"):
                name_a = m.group("a").strip()
                name_b = m.group("b").strip()
                role = m.group("role1").lower()
            else:
                name_a = m.group("c").strip()
                name_b = m.group("d").strip()
                role = m.group("role2").lower().rstrip("s")
            rel_info = _ROLE_TO_TYPE.get(role)
            if rel_info and _looks_like_person_name(name_a) and _looks_like_person_name(name_b):
                rel_type, rel_group = rel_info
                try:
                    import people_graph as _pg

                    edge_authority, edge_rank = _edge_authority_and_rank(source, text)
                    await _write_relationship(user_id, name_a, name_b, rel_type, rel_group, _db,
                                              authority=edge_authority, origin=source,
                                              evidence=_pg.evidence_for(user_id, original_turn, m.group(0), rank=edge_rank),
                                              context_text=text, strict=_strict_once())
                    written += 1
                except Exception as exc:
                    logger.debug("person_extractor: relationship write failed: %s", exc)
            elif rel_info:
                # A pronoun / sentence-opener captured as a name ("She is Tom's
                # sister") would silently mint a junk person node + edge. Drop it.
                logger.debug(
                    "person_extractor: skipped non-name relationship %s/%s", _utag(name_a), _utag(name_b)
                )

        # Names listed after a relationship noun ("has two kids, Mika and Biscuit"): kept as
        # people rows linked to the owner + a fact that carries the names (named_relations.py).
        from named_relations import apply_named_relations

        written += await apply_named_relations(
            text, user_id=user_id, source=source, session_id=session_id, db=_db, turn_text=original_turn,
            strict_once=_strict_once)

        if not tasks:
            return written

        excerpt = " ".join(text.split())  # the evidence beside each fact (as turn_digest)
        # Deduplicate names to avoid redundant DB lookups
        names = list({t[0] for t in tasks})
        uuid_cache: dict[str, Optional[str]] = {}
        res_cache: dict[str, object] = {}   # the full Resolution: the birthday path must tell "nobody" from "two Toms"
        for name in names:
            try:
                res_cache[name] = await _resolve_person(name, user_id, _db)
            except Exception as exc:  # noqa: BLE001
                logger.debug("process_text: resolve failed for %s: %s", _utag(name), type(exc).__name__)
                res_cache[name] = None
            uuid_cache[name] = res_cache[name].person_id if res_cache[name] is not None else None

        # Process each task
        _strict_attach = _strict_once() if tasks else False      # ONE flag read per pass; off = no attachment check
        for name, fact_text, pattern_type in tasks:
            # QA review F2/F4: the pattern branches capture raw regex groups, and
            # with IGNORECASE that minted junk person entities — literally "her"
            # (from "her birthday is actually…") and "friend Jessica". One guard
            # at the consumption point covers every branch; the pronoun/possessive
            # shapes are handled by memory_extractor's coreference path instead.
            if not _looks_like_person_name(name):
                logger.debug("person_extractor: skipping non-name %s (%s)", _utag(name), log_kind(pattern_type))
                _count_guard_drop("non_name")
                continue
            person_uuid = uuid_cache.get(name)

            # A name two people answer to is never guessed: NOTHING about it is stored as an approved fact or a
            # structured row (no slug-keyed ingest either) - the belief is held as a PENDING candidate for the user to
            # settle ("which Tom?"). Every pattern, flag on or off: inference never becomes a settled fact.
            res = res_cache.get(name)
            if res is not None and res.ambiguous:
                logger.info("PERSON_AMBIGUOUS user=%s tier=%s candidates=%d - %s for %s held, not guessed",
                            user_id, res.tier, len(res.matches), log_kind(pattern_type), _utag(name))
                await _hold_fact_belief(user_id, name, fact_text, origin=source, basis="ambiguous_name",
                                        extra={"ambiguous_name": name, "fact_type": pattern_type})
                continue
            _basis = await _attach_hold_basis(res, user_id, _db, text, strict=True) if _strict_attach else ""
            if _basis:
                # one person answers to this name, but not surely THIS person (strict attach): held, never filed on a guess
                logger.info("PERSON_NOT_GUESSED user=%s tier=%s basis=%s - %s held", user_id, res.tier, _basis, log_kind(pattern_type))
                await _hold_fact_belief(user_id, name, fact_text, origin=source, basis=_basis,
                                        extra=_held_extra(res, name, fact_type=pattern_type))
                continue

            # Birthday capture (Phase 3, flag-gated dark): a birthday mentioned for
            # someone who isn't yet a contact has nowhere to land - the structured
            # write below needs a row. When enabled, mint a stub so the date sticks.
            # Byte-for-byte no-op while ZOE_PERSON_BIRTHDAY_CAPTURE_ENABLED is OFF.
            # Mint ONLY for a name nobody answers to (status "none").
            if (
                person_uuid is None
                and pattern_type == "birthday"
                and birthday_capture_enabled()
                and _looks_like_person_name(name)
                and res is not None and res.status == "none"
            ):
                person_uuid = await _create_partial_person(name, user_id, _db)
                if person_uuid:
                    uuid_cache[name] = person_uuid

            entity_id = person_uuid or None  # None → person_extractor will use slug in ingest

            # MemPalace write first (get mem_id)
            mem_id = await _ingest_to_mempalace(
                fact_text, user_id, name, entity_id,
                memory_type="person",
                source=source,
                session_id=session_id,
                pattern_type=pattern_type,
                source_excerpt=excerpt,
                strict=_strict_attach,
            )
            if mem_id == AUTHORITY_BLOCKED:
                continue  # held back as a candidate: nothing to apply to the structured tables

            # PostgreSQL write (only when we have a DB UUID)
            if person_uuid:
                if pattern_type == "preference":
                    await _write_activity(person_uuid, user_id, "fact", fact_text, source, _db, mem_id, session_id=session_id)
                elif pattern_type == "birthday":
                    # Parse again for structured data
                    m_bd = _BDAY_RE.search(fact_text)
                    if m_bd:
                        raw_date = m_bd.group(2).strip() if len(m_bd.groups()) >= 2 else fact_text
                        month, day, year = _parse_birthday(raw_date)
                        await _write_date(person_uuid, user_id, f"{name}'s birthday", month, day, year, _db, mem_id)
                        await _write_activity(person_uuid, user_id, "birthday_recorded", fact_text, source, _db, mem_id, session_id=session_id)
                elif pattern_type == "work":
                    await _write_activity(person_uuid, user_id, "fact", fact_text, source, _db, mem_id, session_id=session_id)
                elif pattern_type == "meeting":
                    m_mt = _MEETING_RE.search(text)
                    venue = (m_mt.group(2).strip() if m_mt and len(m_mt.groups()) > 1 and m_mt.group(2) else None)
                    await _write_activity(person_uuid, user_id, "meeting", fact_text, source, _db, mem_id, venue=venue, session_id=session_id)
                elif pattern_type == "gift_idea":
                    m_gi = _GIFT_IDEA_RE.search(fact_text)
                    item = m_gi.group(2).strip() if m_gi else fact_text
                    await _write_gift(person_uuid, user_id, item[:200], "idea", source, _db, mem_id)
                elif pattern_type == "gift_given":
                    m_gg = _GIFT_GIVEN_RE.search(fact_text)
                    item = m_gg.group(2).strip() if m_gg else fact_text
                    await _write_gift(person_uuid, user_id, item[:200], "given", source, _db, mem_id)
                elif pattern_type == "bucket":
                    await _write_bucket(person_uuid, user_id, fact_text[:300], _db, mem_id)

                await _post_write_hooks(person_uuid, user_id, _db)

            written += 1

    except Exception as exc:
        logger.warning("person_extractor.process_text failed for user %s: %s", user_id, exc)
        return written
    finally:
        # POOL-LEAK guard: release the owned pooled connection _ensure_db opened
        # (db=None call sites — the per-turn chat memory pass). Leaking one per
        # turn drained the 10-slot pool and wedged /api/chat while /health stayed
        # green (live outage, 2026-07-12). Same guard as apply_person_fact.
        if _opened and _db is not None:
            try:
                await _db.close()
            except Exception:
                pass

    return written


__all__ = ["process_text", "apply_person_fact", "_resolve_person_uuid", "_parse_birthday"]
