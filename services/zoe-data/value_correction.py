"""value_correction - a spoken correction of a stored value reaches the STORED rows, in any later session.

Why (QA round 5, 2026-11-08): "Oliver is twenty-five, not twenty-four" and "Anaya is 7 now" held inside the session (the brain
reads its own context) and then the OLD value won in a new session: both rows were served, and the correction was stored as a
meta-fact ("The user corrected a previous statement..."). ``correction_apply`` already rewrites a stored row from a correction,
but it is flag-dark (``ZOE_CORRECTION_APPLY``), reads a lead-cued value pair only, and ``maybe_fix_recent`` is bounded to the
SAME session. This is the always-on, post-turn tier of the same machinery (it reuses ``correction_apply.same_shape``,
``note_correction`` and the ``conversation_correction`` user-turn writer):

* ``statement(text)`` -> ``Correction(subject, new, old)`` for "Oliver is twenty-five, not twenty-four" / "correction: anaya is 7
  not 6" / "Anaya is 7 now" (``old`` None: an AGE restatement). A subject is a name, or "my <relation>". A bare value pair
  ("Tea, not coffee") is never read: the subject is what keeps it from rewriting an unrelated row. Also "<cue> <name> <verb phrase>
  <new>, not <old>" ("actually I mixed that up, Lumessa is learning the oboe, not accordion", "... looks after six alpacas, not
  eight"; ``_new_not_old``, #3166): applied only to a row that says the same phrase of that person with the old value. The relation such a
  row opens with ("User's grandad Kevin ...") may be ANY one word (``_opens_on``), and a correction of this kind that changes nothing
  logs one ``VALUE_CORRECTION_STRICT_STOP why=<code of STRICT_STOPS>`` line.
* ``apply(...)`` finds the member's approved rows that name the subject AND hold the old value as a whole word (an age: the
  subject's age number), and supersedes each through ``MemoryService.review(edit)`` under the user-class writer
  ``conversation_correction`` with the member's own words as the anchor - the new row is USER-STATED, the old one is
  ``superseded`` (not served), nothing else is touched. Evidence only: no matching row, or more than ``MAX_ROWS``, changes nothing.
  The correction is also registered for the digest of an earlier turn that has not landed yet (``note_correction``).

Same-name guard: a correction abstains (nothing written) when the member's rows show two people under the subject's first name -
linked person ids and plain rows counted together, plain rows by cue (relation, surname, current age; see ``_plain_subjects``).
Known over-abstain: two stale values about ONE person ("is 40" and "is 41") read as two people; asking is the safe side.

Pure matching (``statement``, ``rewrite``); the write is one ``review`` per row. Never raises.
"""
from __future__ import annotations

import asyncio
import memory_actor
import logging
import re
import time
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

MAX_ROWS = 3            # the twin rows one utterance leaves behind; more than that is not one fact
MAX_WORDS = 18          # a correction is a short sentence
SCAN_LIMIT = 2000

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen",
         "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = {20: "twenty", 30: "thirty", 40: "forty", 50: "fifty", 60: "sixty", 70: "seventy", 80: "eighty", 90: "ninety"}
_WORD_N = {w: i for i, w in enumerate(_ONES)}
_WORD_N.update({w: n for n, w in _TENS.items()})


def number_of(token: str) -> Optional[int]:
    """0-120 from digits ("25") or words ("twenty-five", "twenty five", "six"); None for anything else. Pure."""
    t = " ".join((token or "").lower().replace("-", " ").split())
    if t.isdigit():
        n = int(t)
        return n if n <= 120 else None
    if t in _WORD_N:
        return _WORD_N[t]
    parts = t.split()
    if len(parts) == 2 and parts[0] in _WORD_N and parts[1] in _WORD_N and _WORD_N[parts[0]] in _TENS and 0 < _WORD_N[parts[1]] < 10:
        return _WORD_N[parts[0]] + _WORD_N[parts[1]]
    if t in ("one hundred", "a hundred", "hundred"):
        return 100
    return None


_HALF_TAIL_RE = re.compile(r"(?:[\s-]+and[\s-]+a[\s-]+half|\.5)$", re.IGNORECASE)


def half_of(token: str) -> Optional[int]:
    """The whole part of "3 and a half" / "three and a half" / "3.5" (3), else None. Pure."""
    t = (token or "").strip().lower()
    m = _HALF_TAIL_RE.search(t)
    return number_of(t[:m.start()]) if m else None


def value_of(token: str) -> Optional[float]:
    """An age as a number: 7, 3.5 ("three and a half"), or None. Pure."""
    n = number_of(token)
    if n is not None:
        return float(n)
    h = half_of(token)
    return h + 0.5 if h is not None else None


def number_like(n: int, like: str) -> str:
    """``n`` written the way ``like`` was ("24" -> digits, "twenty-four" -> hyphenated words, "twenty four" -> spaced words)."""
    if like.strip().isdigit():
        return str(n)
    if n >= 100:
        return "one hundred" if n == 100 else str(n)
    if n < 20:
        word = _ONES[n]
    else:
        word = _TENS[n - n % 10] + (("-" if "-" in like else " ") + _ONES[n % 10] if n % 10 else "")
    return word


_NUM = (r"(?:\d{1,3}|(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?"
        r"|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen"
        r"|nineteen|one hundred)")
# "3 and a half" / "three and a half" / "3.5": an age with its half (QA 6b: "wren is 3 and a half, not 3" was never read as a
# correction, so the stored "three" stayed)
_HALF = r"(?:(?:\s+|-)and(?:\s+|-)a(?:\s+|-)half|\.5)"
_NUMH = rf"{_NUM}{_HALF}"
_YEARS = r"(?:\s+(?:years?[ -]old|yrs?\s+old|yo))?"
_WORD = r"[A-Za-z][A-Za-z'’\-]{1,24}"
_REL = (r"(?:sister|brother|mum|mom|mother|dad|father|wife|husband|partner|son|daughter|boyfriend|girlfriend|nan|nana|grandma|"
        r"grandmother|grandpa|grandfather|aunt|auntie|uncle|cousin|niece|nephew|friend|boss)")
# "ashas swimming is on wednesday not thursday": a lazily typed possessive "<name>s <noun>" (the apostrophe dropped) is a subject too
_POSS = rf"(?!(?:the|my|our|this|that|his|her|its|their|your)\s){_WORD}['’]?s\s+{_WORD}"
_SUBJ = rf"(?P<subj>(?:my|our)\s+{_REL}|(?:the|my|our)\s+{_WORD}(?:\s+{_WORD})?|{_POSS}|{_WORD})"
_CUE = (r"(?P<cue>(?:(?:a\s+(?:small|quick)\s+)?correction|actually|actualy|actully|acutally|actualley|sorry|no|nope|wait|oh|hang\s+on|i\s+(?:misspoke|meant|said)|"
        r"(?:that(?:['’]s|\s+is|\s+was)\s+(?:wrong|incorrect|not\s+right)))[,.;:!\-\s]+)*")
_LEAD = rf"^\W*(?:(?:good\s+)?(?:morning|evening|afternoon)[,.\s]+)?(?:(?:and|also|oh\s+and|and\s+also)[,.\s]+)?{_CUE}"
_PAIR_RE = re.compile(_LEAD + rf"{_SUBJ}\s+(?:is|was|are)\s+(?:actually\s+|really\s+)?(?P<n>{_NUMH}|{_WORD}(?:\s+{_WORD}){{0,2}}|{_NUM}){_YEARS}[,;]?\s+"
                      rf"(?:and\s+)?not\s+(?P<o>{_NUMH}|{_WORD}(?:\s+{_WORD}){{0,2}}|{_NUM}){_YEARS}\W*(?:i\s+misspoke\W*)?$", re.IGNORECASE)
_AGE_NOW_RE = re.compile(_LEAD + rf"{_SUBJ}\s+(?:is|just\s+turned|turned|turns)\s+(?:(?P<pre>actually|now)\s+)?(?P<n>{_NUMH}|{_NUM}){_YEARS}"
                         # "actually isla is 6 after all, i got mixed up" (QA round 9: correcting BACK was never read)
                         rf"(?:\s+(?P<post>now|after\s+all))?(?:\W*$|\s*[,;]\s+(?!not\b)\S.*$)", re.IGNORECASE)
# "its 76 for margaret, not 78": the value comes first, the subject after "for" (QA 6b)
_FOR_RE = re.compile(_LEAD + rf"(?:it['’]?s|that['’]?s|thats|it\s+is)\s+(?:actually\s+)?(?P<n>{_NUMH}|{_NUM}){_YEARS}\s+for\s+{_SUBJ}[,;]?\s+"
                     rf"(?:and\s+)?not\s+(?P<o>{_NUMH}|{_NUM}){_YEARS}\W*$", re.IGNORECASE)
# "kais 21 not 22" / "also kai 21 not 22": a lazily typed name (the possessive apostrophe and the "is" both dropped) and two numbers
# (QA round 7: this shape was never read, and the digest filed the stray "Kais: 21" as a person)
_BARE_RE = re.compile(_LEAD + rf"(?P<subj>{_WORD})\s+(?P<n>{_NUMH}|{_NUM}){_YEARS}[,;]?\s+(?:and\s+)?not\s+(?P<o>{_NUMH}|{_NUM}){_YEARS}\W*$",
                      re.IGNORECASE)
_PREP_RE = re.compile(r"^(?:on|at|in|by|for|around|about)\s+", re.IGNORECASE)


# -- quantity values: a date's day, an amount, an age, written any way (QA round 8, 2026-11-12) -------------------------------------
# "sorry the dentist appointment is the 27th of november not the 20th" was read by nothing: the pair above takes a value made of
# letters or a bare 0-120 number, so an ordinal ("27th"), a date ("the 20th of november") or an amount ("12 thousand") never formed a
# correction, and the stored rows ("... on the 20th of November", "... on the twentieth of November") stayed approved beside the new
# value. A QUANTITY is compared by its number, whatever its spelling, so ONE correction reaches every phrasing a writer left behind.
_ORD_ONES = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
             "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15, "sixteenth": 16,
             "seventeenth": 17, "eighteenth": 18, "nineteenth": 19}
_ORD_TENS = {"twentieth": 20, "thirtieth": 30}
_ORD_WORD = (r"(?:(?:twenty|thirty)[- ](?:" + "|".join(list(_ORD_ONES)[:9]) + r")|"
             + "|".join(sorted(list(_ORD_ONES) + list(_ORD_TENS), key=len, reverse=True)) + r")")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")
_MONTH_ABBR = {**{m[:3]: m for m in _MONTHS}, "sept": "september"}
_MONTH_RE = re.compile(r"(?<![A-Za-z])(?:" + "|".join(_MONTHS) + "|" + "|".join(sorted(_MONTH_ABBR, key=len, reverse=True))
                       + r")(?![A-Za-z])", re.IGNORECASE)
_SCALE = {"hundred": 100, "thousand": 1000, "grand": 1000, "k": 1000, "million": 1_000_000, "mil": 1_000_000, "m": 1_000_000}
_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9:.,])\$?(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|" + _ORD_WORD + "|" + _NUM + r")"
    r"(?P<ord>st|nd|rd|th)?(?P<half>" + _HALF + r")?"
    r"(?:\s*(?P<scale>k|m)\b|\s+(?P<scalew>hundred|thousand|grand|million|mil)\b)?(?![A-Za-z0-9:])",
    re.IGNORECASE)
#: the words a quantity VALUE may carry besides its number: "the 27th of november", "on the 20th", "12 thousand dollars", "9 years
#: old". Anything else ("is", "said", a name) makes it a clause, never a value.
_QTY_VALUE_WORDS = frozenset({"the", "on", "of", "at", "in", "by", "about", "around", "roughly", "like", "dollars", "dollar", "bucks",
                              "years", "year", "yrs", "old", "yo", "now", "aud", "usd"})


class Quantity(NamedTuple):
    start: int
    end: int
    value: float
    ordinal: bool
    scale: float
    text: str

    @property
    def scaled(self) -> bool:
        return self.scale != 1


def _num_value(raw: str) -> Optional[float]:
    t = (raw or "").strip().lower().replace(",", "")
    try:
        return float(t)
    except ValueError:
        pass
    if t in _ORD_ONES:
        return float(_ORD_ONES[t])
    if t in _ORD_TENS:
        return float(_ORD_TENS[t])
    parts = t.replace("-", " ").split()
    if len(parts) == 2 and parts[0] in ("twenty", "thirty") and parts[1] in _ORD_ONES and _ORD_ONES[parts[1]] < 10:
        return float((20 if parts[0] == "twenty" else 30) + _ORD_ONES[parts[1]])
    n = number_of(t)
    return None if n is None else float(n)


def quantities(text: str) -> list:
    """Every number in ``text`` with its value, written any way: "20", "20th", "twentieth", "twenty-seven", "13 and a half
    thousand", "$12,000", "12k". A time's digits ("10:20") are not a quantity. Pure."""
    out = []
    for m in _QTY_RE.finditer(text or ""):
        raw = m.group("num") or ""
        base = _num_value(raw)
        if base is None:
            continue
        if m.group("half"):
            base += 0.5
        scale = (m.group("scale") or m.group("scalew") or "").lower()
        if scale in ("k", "m") and not raw[:1].isdigit():
            continue            # "one m" is not a million
        mult = float(_SCALE[scale]) if scale else 1.0
        base *= mult
        last = raw.lower().replace("-", " ").split()[-1]
        ordinal = bool(m.group("ord")) or last in _ORD_ONES or last in _ORD_TENS
        out.append(Quantity(m.start(), m.end(), base, ordinal, mult, m.group(0)))
    return out


def _month_of(text: str) -> Optional[str]:
    m = _MONTH_RE.search(text or "")
    if not m:
        return None
    w = m.group(0).lower()
    return w if w in _MONTHS else _MONTH_ABBR.get(w)


def quantity_value(value: str) -> Optional[Quantity]:
    """The ONE quantity a correction value is ("the 27th of november", "12 thousand dollars", "9"), or None: no number, two
    numbers, or a word that makes it a clause rather than a value. Pure."""
    qs = quantities(value)
    if len(qs) != 1:
        return None
    q = qs[0]
    rest = _MONTH_RE.sub(" ", (value[:q.start] + " " + value[q.end:]).lower())
    if any(w not in _QTY_VALUE_WORDS for w in re.findall(r"[a-z]+", rest)):
        return None
    return q


def is_quantity_pair(new: str, old: str) -> bool:
    """Both halves of a correction are one quantity each (and not both plain ages, which the age path reads). Pure."""
    return quantity_value(new) is not None and quantity_value(old) is not None


# "<subject> is <quantity>[,] not <quantity>[, anything after]": the value pair above with quantity values, and a trailing clause
# allowed after the old value ("actually eli is 9 not 8, he had his birthday last month" - the pair above is anchored at the end
# of the sentence, so that common shape was never a correction). The values are validated by ``quantity_value``.
#: one character of a value: anything but sentence punctuation, EXCEPT a point or comma between two digits ("13.5 thousand",
#: "$13,500" - without it those corrections matched nothing and the old amount stayed stored)
_QVAL = r"(?:[^,;.!?]|(?<=\d)[.,](?=\d))"
# QA round 9: a two-word subject with no determiner ("book club is on the 19th, not the 12th") and a verb word between "is" and the
# value ("the rego is due on the 21st not the 14th") were read by nothing, so the old date stayed approved beside the new one.
_SUBJ2 = _SUBJ[:-1] + rf"|{_WORD}\s+{_WORD})"
_STATE = r"(?:(?:actually|really|now|still|due|booked|scheduled|set|happening|meant\s+to\s+be)\s+)*"
_QPAIR_RE = re.compile(_LEAD + rf"{_SUBJ2}\s+(?:is|was|are|will\s+be|['’]s)\s+{_STATE}(?P<n>{_QVAL}{{1,40}}?)[,;]?\s+"
                       rf"(?:and\s+)?not\s+(?P<o>{_QVAL}{{1,30}}?)\s*(?:(?:[;!?]|[.,](?!\d))\s*(?:.*))?$", re.IGNORECASE)
# "book club moved again, its on the 19th of december now" / "the dentist got moved from the 5th to the 12th": a MOVED date. With no
# old value the subject's one stored date is restated (``rewrite``); a chain (5th -> 12th -> 19th) is the same sentence again.
_MOVED_RE = re.compile(_LEAD + rf"{_SUBJ2}\s+(?:(?:has|have|got|was|is|been|just)\s+)*(?:moved|changed|rescheduled|shifted|pushed\s+back)"
                       rf"(?:\s+again)?(?:\s+from\s+(?P<o>{_QVAL}{{1,30}}?)\s+to\s+|[,;]?\s+(?:(?:and\s+)?(?:it['’]?s|its|it\s+is)\s+(?:now\s+)?)?"
                       rf"(?:(?:to|on|until|till|for)\s+)?)(?P<n>{_QVAL}{{1,40}}?)(?:\s+now)?\s*[.!]*$", re.IGNORECASE)


_AGE_SUFFIX_RE = re.compile(r"\s+(?:years?[ -]old|yrs?\s+old|yo)\s*$", re.IGNORECASE)


def _bare_value(v: str) -> str:
    """"on friday" -> "friday": a value's lead preposition is not part of the value (the stored row says "exam on Thursday")."""
    stripped = _PREP_RE.sub("", v.strip())
    return stripped if stripped and value_of(v) is None else v.strip()


_BARE_NOT_NAME = frozenset({"about", "around", "over", "under", "roughly", "maybe", "only", "just", "almost", "nearly", "still",
                            "page", "price", "cost", "costs", "score", "total", "temp", "monday", "tuesday", "wednesday", "thursday", "friday",
                            "saturday", "sunday", "number", "size", "age", "aged"})
_NOT_SUBJECT = frozenset({"it", "this", "that", "there", "here", "he", "she", "they", "we", "i", "you", "what", "who", "which", "the",
                          "a", "an", "my", "our", "your", "his", "her", "their", "so", "its", "zoe", "today", "tomorrow", "yesterday",
                          "tonight", "everything", "nothing", "something", "someone", "everyone", "anything"})


_OWNER_NOUN_RE = re.compile(r"^(?P<o>[A-Za-z][A-Za-z\-]{1,24}?)(?P<p>['’]s|s)\s+(?P<n>[A-Za-z][A-Za-z\-]{1,24})$")


def owner_noun(subject: str):
    """(owner, noun) for the subject "ashas swimming" / "Asha's swimming", else None. With an apostrophe the owner is exact ("asha");
    without one the typed word is kept whole ("ashas": a lazily typed possessive OR a name that ends in s, so a row decides which -
    see ``_owner_re``). The noun is lower-cased. Pure."""
    s = (subject or "").strip()
    if re.match(r"(?i)^(?:the|my|our|this|that|his|her|its|their|your)\s", s):
        return None
    m = _OWNER_NOUN_RE.match(s)
    if not m:
        return None
    lazy = not m.group("p").startswith(("'", "’"))
    word = m.group("o") + ("s" if lazy else "")
    return word[:1].upper() + word[1:].lower(), m.group("n").lower()


def explicit_possessive(subject: str) -> bool:
    """True when the subject was typed with its apostrophe ("Carlos's swimming"): the owner is then exactly that word, never a shortened name."""
    m = _OWNER_NOUN_RE.match((subject or "").strip())
    return bool(m) and m.group("p").startswith(("'", "’")) and owner_noun(subject) is not None


def _may_be_lazy(word: str) -> bool:
    """Could ``word`` be a name typed with a stray final s ("kais" for Kai)? A name that ends in s may also be exactly that name."""
    return len(word) > 3 and word.lower().endswith("s") and not word.lower().endswith("ss")


def may_shorten(corr: "Correction", exact_exists: bool, ambiguous: bool = False) -> bool:
    """THE one rule for shortening a typed name to a known one ("kais" -> Kai, "ashas" -> Asha), shared by every writer that resolves a
    correction's subject (``apply`` here, ``person_extractor.apply_person_fact``): only when the correction is a LAZY form (the bare
    "kais 21 not 22", or an owner+noun possessive typed without its apostrophe), the name could carry a stray s, and NOTHING exact
    exists - no row / person under the name as typed. An explicit possessive ("Carlos's ...") and a plain "Carlos is 21 not 22" name
    Carlos: they never reach Carlo. ``ambiguous``: the typed name resolved to SEVERAL people (two Carloses) - that is a match to ask about, never an
    absence to repair, so it never shortens. Pure."""
    on = owner_noun(corr.subject)
    lazy_form = bool(corr.lazy) or (on is not None and not explicit_possessive(corr.subject))
    return lazy_form and not exact_exists and not ambiguous and _may_be_lazy((on or (corr.subject,))[0])


async def person_status(name: str, user_id: str) -> str:
    """How the member's people graph answers a typed name: ``exact`` (one person), ``ambiguous`` (several), ``none`` (POSITIVELY nobody) or
    ``error`` (the lookup could not be made). The same resolver ``person_extractor.apply_person_fact`` uses. Anything but ``none`` blocks a
    shortening to a different name: an unreadable graph is not an absence. Never raises."""
    try:
        import person_extractor as pe

        db, opened = await pe._ensure_db(None)
        if db is None:
            return "error"
        try:
            res = await pe._resolve_person(name, user_id, db)
        finally:
            if opened:
                await db.close()
        if res is None:
            return "error"
        if getattr(res, "ambiguous", False):
            return "ambiguous"
        return "exact" if getattr(res, "person_id", None) else "none"
    except Exception:  # noqa: BLE001
        return "error"


def _owner_noun_re(owner: str, noun: str, lazy: bool = False):
    """The row says the OWNER has the NOUN: "<owner>('s) <noun>" side by side. The owner is the word as typed; with ``lazy`` (nobody has
    a row under the exact word) also without its final s; never a longer word. "Dev's swimming with Asha" is not Asha's swimming."""
    alts = [owner]
    if lazy and _may_be_lazy(owner):
        alts.append(owner[:-1])
    alt = "|".join(re.escape(a) for a in sorted(alts, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9'’-])(?:{alt})(?:['’]s)?\s+{re.escape(noun)}(?![A-Za-z0-9-])", re.IGNORECASE)


class Correction(NamedTuple):
    subject: str             # a name ("Oliver") or "my <relation>"
    new: str
    old: Optional[str]       # None: an age restated with no old value ("Anaya is 7 now")
    cued: bool = False
    lazy: bool = False       # the subject is a bare name typed WITHOUT its possessive apostrophe ("kais 21 not 22"): the only plain-name form that may shorten
    turn: Optional[str] = None   # the content id of the user turn the correction was said in (``turn_id_of``): what a forget of that turn reaches
    strict: bool = False          # read by ``_new_not_old`` (#3166), set only in ``read``: every gate of the new shapes asks for this mark
    # the three below are filled by that reader only
    lead: Optional[tuple] = None  # the verb phrase before the value, as time + stems (("present", "learn")): a row is the same fact only when both match
    noun: Optional[str] = None    # a COUNT's noun ("six alpacas" -> "alpacas"): the row must count the same thing
    kin: Optional[str] = None     # "my aunt Lumessa": the relation named, so another relation's row of that name is never touched


# -- "<cue>[, preamble] <name> <verb phrase> NEW, not OLD" (#3166) ----------------------------------------------------------------------
# "actually I mixed that up, Lumessa is learning the oboe, not accordion" was read by nothing: the pair shapes above know "<subject> is
# <value>" only. The turn digest then dropped the new fact or stored it beside the old one, and the old value was served in every later
# conversation. A wrong edit is worse than a miss, so all of this is required: a cue from the closed table, an explicit "not OLD", a named
# person, and a stored row that says the SAME verb phrase of THAT person with OLD as its value (``_rewrite_strict``). Anything else: None.
#: the closed cue table: how a member says "I am correcting what I told you". One or more may open the sentence.
NEW_NOT_OLD_CUES = (
    r"(?:a\s+(?:small|quick)\s+)?correction", r"actually", r"actualy", r"actully", r"acutally", r"sorry", r"my\s+(?:mistake|bad)",
    r"i\s+(?:mixed|muddled)\s+(?:that|it|them|those)\s+up", r"i\s+got\s+(?:that|it)\s+(?:wrong|mixed\s+up)", r"i\s+was\s+wrong", r"i\s+misspoke",
)
_VCUE_RE = re.compile(rf"^\s*(?:(?:{'|'.join(NEW_NOT_OLD_CUES)})(?![A-Za-z'’])[\s,.;:!\-–—]*)+", re.IGNORECASE)
_VKIN_RE = re.compile(rf"^(?:my|our)\s+(?P<kin>{_REL}|neighbou?r|colleague|flatmate|housemate|mate)\s+(?=[A-Za-z])", re.IGNORECASE)
#: ONE relation word, whatever it is ("grandad", "workmate", "mother-in-law"): letters, inner hyphens. ``_open_kin`` judges it
_KIN_WORD = r"[^\W\d_]+(?:-[^\W\d_]+)*"
#: words that are never a relation in that place ("User's old Rolf", "User's will Kevin"): the whole CLOSED CLASS of English, by category, and the
#: describing words seen before a name. A DENY set, one for every reader of a relation (``_open_kin``, ``_stop_kin``): what it misses is read as
#: a relation, and the other gates still decide. The match itself has no list - a closed one missed "grandad" twice (#3166)
NOT_A_RELATION_BY_CLASS = {
    "determiner": tuple((
        "the a an this that these those such what whatever which whichever some any every each either neither no all both half several "
        "many more most much few fewer fewest less least enough another other others same own only certain various one two three four "
        "five six seven eight nine ten eleven twelve dozen hundred zero first second third next last couple lot lots plenty").split()),
    "pronoun": tuple((
        "i me my mine myself we us our ours ourselves ourself you your yours yourself yourselves he him his himself she her hers herself "
        "it its itself they them their theirs themselves themself thou thee thy thine who whom whose whoever whomever someone somebody "
        "something anyone anybody anything everyone everybody everything nobody nothing none ones oneself there ye yous").split()),
    "auxiliary": tuple((
        "am is are was were be been being do does did done doing have has had having will would shall should can could may might must "
        "ought need needs dare used cannot gonna gotta wanna isn aren wasn weren don doesn didn haven hasn hadn won wouldn shan shouldn "
        "couldn mayn mightn mustn oughtn needn daren ain let lets t s m d re ve ll").split()),
    "preposition": tuple((
        "of in on at to for from with by about above across after against along alongside amid amidst among amongst around as astride "
        "atop before behind below beneath beside besides between beyond but concerning considering despite down during except excepting "
        "excluding following given inside including into like minus near nearby notwithstanding off onto opposite out outside over past "
        "pending per plus regarding round save since through throughout till toward towards under underneath unlike until unto up upon "
        "versus via vs within without worth aboard barring circa ere failing sans thru").split()),
    "conjunction": tuple((
        "and or nor yet so because although though if unless whether while whilst whereas when whenever where wherever why how than once "
        "lest provided providing albeit whereby wherein whereupon").split()),
    "adverb": tuple((
        "not never ever always often sometimes seldom rarely hardly barely scarcely usually normally generally occasionally now then "
        "today tomorrow yesterday tonight soon later earlier early already still just recently lately currently formerly previously again "
        "anymore very too quite rather really truly so almost nearly fairly pretty somewhat even also only merely simply mostly mainly "
        "partly perhaps maybe probably possibly certainly definitely actually apparently clearly obviously here there away back else "
        "instead together apart however therefore anyway ago twice hence thus indeed nevertheless nonetheless moreover meanwhile further far "
        "everywhere somewhere anywhere nowhere eventually finally suddenly immediately presently afterwards beforehand sometime someday").split()),
    "filler": tuple((
        "oh ah um uh er erm hmm well yes yeah yep no nope nah ok okay please sorry hey hi hello wow gosh right sure basically literally "
        "thanks").split()),
    "describing": tuple((
        "old older oldest elder eldest new young younger youngest dear dearest late former little big small tall good best great nice "
        "lovely favourite favorite closest actual real current previous").split()),
}
NOT_A_RELATION = frozenset(w for words in NOT_A_RELATION_BY_CLASS.values() for w in words)
_VOPEN_KIN_RE = re.compile(rf"^(?i:my|our)\s+(?P<kin>{_KIN_WORD})\s+(?=[A-Za-z])")
_VPAIR_RE = re.compile(rf"^(?P<subj>{_WORD})\s+(?P<phrase>[A-Za-z0-9'’\- ]+?)\s*,?\s+(?:and\s+)?not\s+(?P<o>[A-Za-z0-9'’\- ]+?)\s*[.!]*$", re.IGNORECASE)
_ARTICLES = frozenset({"a", "an", "the"})
#: words of a verb phrase that say nothing about WHICH fact it is. Never a negator, a past or a modal: "was", "used to", "never" must match
_LEAD_LIGHT = frozenset({"now", "actually", "really", "also", "still", "currently", "just"}) | _ARTICLES
_LEAD_AUX = frozenset({"is", "are", "was", "were", "has", "have", "had", "been"})
#: what may follow the old value in a row; anything else makes it part of a longer thing ("the accordion teacher")
_AFTER_VALUE = frozenset({"at", "in", "on", "with", "for", "from", "to", "of", "every", "each", "since", "now", "because", "but",
                          "by", "near", "as", "after", "before", "while", "this", "these", "lately", "currently"})
#: the words that may follow the counted (or owned) noun, also after a comma. A comma alone does not end it: "eight alpacas and goats",
#: ", goats and sheep", "' owners", "farms" all count something else
_AFTER_NOUN = r"at|in|on|for|with|from|near|by|to|of\s+the"
#: punctuation that ends a value: never inside a number or a word ("8.5", "8,500", "8:30", "beetroot.com"), and a dash is no range ("8 - 10")
_END_MARK = r"[.;:!?)](?![^\W_]|_)|(?:-(?=\s)|[–—])(?!\s*\d)"
_NOUN_ENDS_RE = re.compile(rf"\s*(?:$|{_END_MARK})|\s*,?\s+(?:{_AFTER_NOUN})(?![\w'’\-])", re.IGNORECASE)
_VALUE_ENDS_RE = re.compile(rf"\s*(?:$|{_END_MARK}|,(?![^\W_]|_))|\s+(?:{'|'.join(sorted(_AFTER_VALUE))})(?![\w'’\-])", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-'’][A-Za-z0-9]+)*|['’]s(?![A-Za-z])")


def _phrase_time(words) -> Optional[str]:
    """"present" or "past" for the verb phrase before a value, from its auxiliary and verb form; None when it cannot be told. "is
    learning", "has been learning", "learns" and a compact row's "learning" are one present fact; "learned", "has/had learned", "was
    learning" and "used to learn" are past. An irregular or bare form ("taught", "read") is not told apart: None. Pure."""
    w = [x.lower().replace("’", "'") for x in words]
    w = [x for x in w if x not in _LEAD_LIGHT or x in _ARTICLES]
    if not w or w[0] in ("always", "sometimes", "perhaps", "nowadays"):
        return None
    first, rest = w[0], w[1:]

    def ed(x: str) -> bool:
        return len(x) > 4 and x.endswith("ed")
    if first in ("was", "were", "had") or (first == "used" and rest[:1] == ["to"]):
        return "past"
    if first in ("is", "are"):
        return "present"
    if first in ("has", "have"):
        if not rest or rest[0] in _ARTICLES or (rest[0] == "been" and len(rest) > 1 and rest[1].endswith("ing")):
            return "present"
        return "past" if ed(rest[0]) else None
    if any(ed(x) or x in ("was", "were", "had") for x in rest):
        return None
    if ed(first):
        return "past"
    if (len(first) > 5 and first.endswith("ing")) or (len(first) > 3 and first.endswith("s") and not first.endswith("ss")):
        return "present"
    return None


def _lead_key(words) -> Optional[tuple]:
    """A verb phrase as compared: its time, then its words without articles, adverbs and the leading auxiliary, as stems, so every form
    of one verb in one time is one key. ("present", "is") and ("present", "has") stay themselves: "has a plumber" is not "is a plumber",
    and "is charged" keeps its form, it is not "charges". None when the time cannot be told, which matches nothing. Pure."""
    from memory_authority import _stem

    time = _phrase_time(words)
    if time is None:
        return None
    kept = [w for w in (x.lower().replace("’", "'") for x in words) if w not in _LEAD_LIGHT]
    n = 2 if kept[:2] == ["used", "to"] else 0
    while not n or (n < len(kept) and kept[n] == "been"):
        if kept[n] not in _LEAD_AUX:
            break
        n += 1
    real = kept[n:]
    if not real:
        return (time, *kept)
    passive = n and kept[n - 1] in ("is", "are", "was", "were", "been")
    return (time, *(w if passive and w.endswith("ed") else _stem(w) for w in real))


def _open_kin(word: str) -> Optional[str]:
    """``word`` when it can stand in the open relation slot: in lower case (a capital may start a name), not one of ``NOT_A_RELATION``. Pure."""
    return word if word == word.lower() and word not in NOT_A_RELATION else None


def _fold_noun(word: str) -> str:
    from memory_authority import _stem

    return _stem(word or "")


def _plain_cue(sentence: str):
    """The opening cue of a correction the member states plainly, as a match, else None. Pure."""
    from memory_authority import _HEDGE_RE, _REPORT_RE

    if re.search(r"[?\"“”]", sentence) or _HEDGE_RE.search(sentence) or _REPORT_RE.search(sentence):
        return None
    return _VCUE_RE.match(sentence)


def _new_not_old(sentence: str) -> Optional[Correction]:
    """The correction in one sentence of the shape above, else None. A question, a hedge ("I think"), someone else's words ("Bo said")
    and quoted speech are never read. The one older shape a preamble may stand before is the possessive ("I mixed that up, Rolf's ute is
    purple, not turquoise"); a preambled age or date is not read. Callers go through ``read``. Pure."""
    from correction_apply import _CLAUSE_WORDS, same_shape

    cue = _plain_cue(sentence)
    if cue is None:
        return None
    rest = sentence[cue.end():].strip()
    kin = _VKIN_RE.match(rest) or _VOPEN_KIN_RE.match(rest)
    if kin and kin.re is _VOPEN_KIN_RE and not _open_kin(kin.group("kin")):
        kin = None
    said = rest[kin.end():] if kin else rest
    kin_word = kin.group("kin").lower() if kin else None
    known = statement(f"actually {said}")
    if known is not None and explicit_possessive(known.subject) and said.lower().startswith(known.subject.lower()):
        if known.old is None or any(value_of(v) is not None or quantity_value(v) is not None for v in (known.new, known.old)):
            return None
        between = said[len(known.subject):]
        at = re.search(rf"(?<![A-Za-z0-9]){re.escape(known.new)}(?![A-Za-z0-9])", between, re.IGNORECASE)
        lead = _lead_key(between[:at.start()].split()) if at else None
        return known._replace(lead=lead, kin=kin_word) if lead else None
    m = _VPAIR_RE.match(said)
    if not m:
        return None
    subj, phrase = m.group("subj"), m.group("phrase").split()
    if (subj.lower() in _NOT_SUBJECT | _CLAUSE_WORDS | _BARE_NOT_NAME or re.search(r"['’]s$", subj)
            or any(w.lower() == "not" or re.search(r"n['’]t$", w.lower()) for w in phrase)):
        return None
    old = [w for w in m.group("o").split()]
    while old and old[0].lower() in _ARTICLES:
        old = old[1:]
    if not old or old[-1].lower() in ("one", "ones") and len(old) > 1:
        return None                         # "not a silver one": the value is an adjective, and which noun it had is not said
    numbers = [i for i, w in enumerate(phrase) if number_of(w) is not None]
    if number_of(old[0]) is not None:
        # a COUNT: "looks after six alpacas, not eight [alpacas]". The noun is what tells it from an age or a clock time
        if len(numbers) != 1 or number_of(phrase[numbers[0]]) == number_of(old[0]) or len(old) > 2:
            return None
        i = numbers[0]
        noun = phrase[i + 1] if i + 1 < len(phrase) else ""
        if (not noun or len(phrase) > i + 2 or noun.lower() in _AFTER_VALUE | _CLAUSE_WORDS | {"and"} or re.match(r"(?i)(?:years?|yrs?|yo|am|pm|o['’]clock)\b", noun)
                or (len(old) == 2 and _fold_noun(old[1]) != _fold_noun(noun))):
            return None
        lead = _lead_key(phrase[:i])
        return Correction(subj, phrase[i], old[0], True, lead=lead, noun=noun, kin=kin_word) if lead else None
    k = len(old)
    new, before = phrase[-k:], phrase[:-k]
    if (numbers or any(number_of(w) is not None for w in old) or any(w.lower() in _ARTICLES for w in new + old)
            or " ".join(new).lower() == " ".join(old).lower() or not same_shape(" ".join(new), " ".join(old))):
        return None
    lead = _lead_key(before)
    return Correction(subj, " ".join(new), " ".join(old), True, lead=lead, kin=kin_word) if lead else None


def statement(text: str) -> Optional[Correction]:
    """The subject-keyed value correction in ``text``, or None. Pure. Each sentence is read on its own; the first wins.

    A value pair ("<subject> is <new>, not <old>") needs the two values to be the same KIND of thing (``same_shape``: no
    clause, no verb) and, unless both are numbers, a correction cue ("correction", "actually", "sorry", "no", "I meant"...) -
    "Tom is tall, not short" with no cue and no number is a description. "<subject> is <N> now" restates an age."""
    from correction_apply import same_shape

    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Za-z])", " ".join((text or "").split())):
        if not sentence or len(sentence.split()) > MAX_WORDS:
            continue
        m = _PAIR_RE.match(sentence)
        if m:
            subj = m.group("subj").strip()
            if subj.lower() in _NOT_SUBJECT:
                continue
            new, old = _bare_value(m.group("n")), _bare_value(m.group("o"))
            if new.lower() == old.lower():
                continue
            cued = bool((m.group("cue") or "").strip()) or bool(re.search(r"\b(?:actually|really)\s+\S", sentence, re.IGNORECASE))
            both_num = value_of(new) is not None and value_of(old) is not None
            if not both_num and (not cued or not same_shape(new, old)):
                continue
            return Correction(subj, new, old, cued)
        m = _BARE_RE.match(sentence)
        if m:
            subj = m.group("subj").strip()
            if subj.lower() in _NOT_SUBJECT or subj.lower() in _BARE_NOT_NAME:
                continue
            typed_apostrophe = bool(re.search(r"['’]s$", subj))
            subj = re.sub(r"['’]s$", "", subj)      # "kais" stays as typed: a lazy possessive OR a name ending in s - the row decides
            if subj.lower() in _NOT_SUBJECT or subj.lower() in _BARE_NOT_NAME or subj.lower().rstrip("s") in _NOT_SUBJECT:
                continue                    # "thats 21 not 22" is no name
            new, old = m.group("n").strip(), m.group("o").strip()
            if value_of(new) is not None and value_of(old) is not None and value_of(new) != value_of(old):
                return Correction(subj, new, old, True, not typed_apostrophe)
            continue
        m = _FOR_RE.match(sentence)
        if m:
            subj = m.group("subj").strip()
            new, old = m.group("n").strip(), m.group("o").strip()
            if subj.lower() not in _NOT_SUBJECT and value_of(new) != value_of(old):
                return Correction(subj, new, old, True)
            continue
        m = _AGE_NOW_RE.match(sentence)
        if m:
            subj = m.group("subj").strip()
            if subj.lower() in _NOT_SUBJECT:
                continue
            cued = bool((m.group("cue") or "").strip() or m.group("pre") or m.group("post")
                        or re.search(r"\bturn(?:ed|s)\b", sentence, re.IGNORECASE))
            if not cued:
                continue            # "Oliver is 25" with nothing saying it replaces a number is just a statement
            return Correction(subj, m.group("n").strip(), None, True)
        m = _QPAIR_RE.match(sentence)
        if m:
            # a quantity pair: "the dentist appointment is the 27th of november not the 20th", "eli is 9 not 8, he had his birthday".
            # Two numbers of the same subject are a correction on their own (as the plain number pair above), no cue needed.
            subj = m.group("subj").strip()
            new, old = m.group("n").strip(), m.group("o").strip()
            if _not_a_subject(subj) or not is_quantity_pair(new, old):
                continue
            qn, qo = quantity_value(new), quantity_value(old)
            if qn.value == qo.value and (_month_of(new) or "") == (_month_of(old) or ""):
                continue
            # "9 years old not 8 years old" is the plain age pair "9 not 8": with the suffix left on, it missed the age path and the
            # unrestricted matcher rewrote ANY 8 of that subject ("Eli has 8 dogs" became 9 dogs)
            bare_n, bare_o = _AGE_SUFFIX_RE.sub("", new), _AGE_SUFFIX_RE.sub("", old)
            if value_of(bare_n) is not None and value_of(bare_o) is not None:
                new, old = _bare_value(bare_n), _bare_value(bare_o)       # a plain age pair: the age path rewrites it
            return Correction(subj, new, old, bool((m.group("cue") or "").strip()))
        m = _MOVED_RE.match(sentence)
        if m:
            subj, new, old = m.group("subj").strip(), m.group("n").strip(), (m.group("o") or "").strip() or None
            subj = re.sub(r"(?i)\s+(?:has|have|got|was|is|been|just)$", "", subj)     # "my exam got moved": the subject is "my exam"
            qn = quantity_value(new)
            if _not_a_subject(subj) or qn is None or not (qn.ordinal or _month_of(new)):
                continue                    # only a DATE moves; "the meeting moved to friday" is no number
            if old is not None and (quantity_value(old) is None or _same_value(new, old)):
                continue
            return Correction(subj, new, old, True)
    return None


def read(text: str, own: Optional[str] = None) -> Optional[Correction]:
    """What ``apply`` acts on: ``statement`` (the older shapes, untouched), else the #3166 shapes, marked ``strict`` HERE and nowhere else.
    Everything that must hold for a new shape (the row match in ``_rewrite_row``, the no-side-effect stop in ``apply``) asks for that
    mark, so a shape added to ``_new_not_old`` gets the same gates. Other callers of ``statement`` never see one. Pure.

    ``own``: the member's OWN words of the turn (``own_words.analyze(text).masked``, the text the fact miner reads). A new shape is read
    from nothing else, so pasted or quoted text never edits a row; without it no new shape is read. The older shapes read ``text``."""
    from own_words import MASK

    corr = statement(text)
    if corr is not None:
        return corr
    parts = (own or "").split(MASK)
    for i, part in enumerate(parts):
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Za-z])", " ".join(part.split()))
        if i + 1 < len(parts) and not re.search(r"(?:[.!?]|\n)[ \t]*$", part):
            sentences.pop()                 # it runs into a removed region: how it went on is not known
        for sentence in sentences:
            if sentence and len(sentence.split()) <= MAX_WORDS:
                corr = _new_not_old(sentence)
                if corr is not None:
                    return corr._replace(strict=True)
    return None


def _not_a_subject(subj: str) -> bool:
    """A subject that is a pronoun / filler ("it", "thats"), or a bare two-word one holding such a word ("so it", "i think")."""
    words = subj.lower().split()
    if subj.lower() in _NOT_SUBJECT:
        return True
    return len(words) == 2 and words[0] not in ("the", "my", "our") and any(
        w in _NOT_SUBJECT or w in _BARE_NOT_NAME or w in ("is", "was", "think", "guess", "reckon", "got", "has") for w in words)


def _subject_re(subject: str, lazy: bool = False):
    """Whole-word match of the subject in a stored row: a name as is, "my <rel>" as the relation word ("User's dad ...")."""
    s = subject.strip()
    on = owner_noun(s)
    if on:
        return _owner_noun_re(on[0], on[1], lazy)
    m = re.match(rf"(?i)(?:my|our)\s+({_REL})$", s)
    if m:
        # the USER's relative only: "User's dad ...", "my dad ...", or a row that opens on it - never "Arjun's dad ..."
        return re.compile(rf"(?:^|\buser['’]s\s+|\b(?:my|our)\s+){re.escape(m.group(1))}(?![A-Za-z0-9-])", re.IGNORECASE)
    m = re.match(r"(?i)(my|our)\s+(.+)$", s)
    if m:
        # the USER's own <noun> ("my birthday"): "User's birthday ..." or an unpossessed mention, never "Oliver's birthday ..."
        noun = re.escape(m.group(2))
        return re.compile(rf"(?:\buser['’]s\s+{noun}|(?<!['’]s\s)(?<![A-Za-z0-9'’]){noun})(?![A-Za-z0-9])", re.IGNORECASE)
    m = re.match(r"(?i)the\s+(.+)$", s)
    if m:
        s = m.group(1)          # "the pitch" -> any row that names the pitch ("User has a board pitch on Thursday")
    stem = s[:-1] if lazy and _may_be_lazy(s) else None
    if stem:
        # a name typed with a stray s ("kais 21 not 22" for Kai): the word as typed, or without its s
        return re.compile(rf"(?<![A-Za-z0-9'’-])(?:{re.escape(s)}|{re.escape(stem)}(?:s(?=:))?)(?![A-Za-z0-9-])", re.IGNORECASE)
    # exactly the word: "Carlo" never reaches "Carlos: 22", and a hyphenated part is never the word ("ana" is not "Ana-Lise")
    return re.compile(rf"(?<![A-Za-z0-9'’-]){re.escape(s)}(?![A-Za-z0-9-])", re.IGNORECASE)


_AGE_IN_ROW = rf"(?P<pre>\b(?:is|aged?|turned|turns|was)\s+)(?P<num>{_NUM})(?P<half>{_HALF})?\b(?P<post>{_YEARS})"
# the compact "Name: 22" row: the colon must come right after the subject, and a number that is the hour of a time ("10:22") is no age
_COMPACT_AGE = re.compile(rf"^(?P<pre>\s*:\s*)(?P<num>{_NUM})(?P<half>{_HALF})?\b(?!:\d)(?:(?P<post>\s+(?:years?[ -]old|yrs?\s+old|yo))|(?=\s*(?:[,;.(]|$)))", re.IGNORECASE)


def _age_matches(tail: str) -> list:
    """The age numbers in the text after the subject: a compact ``: N`` straight after it, then every "is/aged/turned N"."""
    out = []
    cm = _COMPACT_AGE.match(tail)
    if cm:
        out.append(cm)
    out.extend(re.finditer(_AGE_IN_ROW, tail, re.IGNORECASE))
    return out


def _row_value(am) -> Optional[float]:
    n = number_of(am.group("num"))
    return None if n is None else n + (0.5 if am.group("half") else 0.0)


def _render_value(v: float, like: str) -> str:
    """``v`` (7 or 3.5) written the way the row's number was ("three" -> "three and a half")."""
    whole = int(v)
    return number_like(whole, like) + (" and a half" if v - whole else "")


def _ordinal_suffix(n: int) -> str:
    return "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _render_quantity(new: Quantity, like: Quantity) -> str:
    """The corrected number as the member said it, matched to the row's ordinal / plain form ("twentieth" -> "27th", "20 November"
    -> "27 November")."""
    txt = new.text
    m = re.fullmatch(r"(\d+)(st|nd|rd|th)?", txt, re.IGNORECASE)
    if m:
        n = int(m.group(1))
        return f"{n}{_ordinal_suffix(n)}" if like.ordinal else str(n)
    return txt


def _is_day_of_month(text: str, q: Quantity) -> bool:
    """The number at ``q`` is written as a day of the month: an ordinal ("20th", "twentieth"), or a number with a month name as its
    neighbour ("20 November", "November 20", "20th of November"). Pure."""
    if q.ordinal:
        return True
    after = re.match(r"\s*(?:of\s+)?([A-Za-z]+)", text[q.end:])
    before = re.search(r"([A-Za-z]+)\s*$", text[:q.start])
    return bool((after and _month_of(after.group(1))) or (before and _month_of(before.group(1))))


#: the unit a number's neighbouring word names: money words, and measures read reliably from the word after the number
_MONEY_WORDS = frozenset({"dollar", "dollars", "bucks", "buck", "cents", "cent", "grand", "aud", "usd"})
_MEASURE_WORDS = {
    **dict.fromkeys(("km", "kms", "kilometre", "kilometres", "kilometer", "kilometers"), "km"),
    **dict.fromkeys(("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"), "kg"),
    **dict.fromkeys(("min", "mins", "minute", "minutes"), "minute"),
    **dict.fromkeys(("hr", "hrs", "hour", "hours"), "hour"),
    **dict.fromkeys(("sec", "secs", "second", "seconds"), "second"),
    **dict.fromkeys(("day", "days"), "day"), **dict.fromkeys(("week", "weeks"), "week"),
    **dict.fromkeys(("month", "months"), "month"), **dict.fromkeys(("year", "years"), "year"),
    **dict.fromkeys(("metre", "metres", "meter", "meters"), "metre"), **dict.fromkeys(("cm",), "cm"),
    **dict.fromkeys(("litre", "litres", "liter", "liters"), "litre"), **dict.fromkeys(("mile", "miles"), "mile"),
    **dict.fromkeys(("percent", "per cent", "%"), "percent"),
}


def _unit_at(text: str, q: Quantity) -> Optional[str]:
    """The UNIT of the number at ``q`` in ``text``, read from the number itself and its neighbours: "date" (a day of the month),
    "money" (a currency sign, dollars / bucks / cents / grand / AUD, or a scale word used as an amount: "12 thousand", "12k"), "age"
    ("9 years old", "aged 9", "turned 9"), a measure from the next word ("5 km", "20 minutes"), or None when no
    unit can be read (a bare number, "20 Example Street", "3 dogs"). Pure."""
    if _is_day_of_month(text, q):
        return "date"
    before, after = text[:q.start], text[q.end:]
    if "$" in q.text or re.search(r"[$£€]\s*$", before):
        return "money"
    words = re.match(r"\s*(%|[A-Za-z]+)(?:[ -]([A-Za-z]+))?", after)
    w1 = (words.group(1) or "").lower() if words else ""
    w2 = (words.group(2) or "").lower() if words else ""
    if w1 in _MONEY_WORDS:
        return "money"
    if (w1 in ("year", "years", "yrs") and w2 == "old") or w1 == "yo" or re.search(r"\baged?\s*$", before, re.IGNORECASE):
        return "age"
    # an age-row hit counts when it SAYS age ("turned 9", "Eli: 9 yo"); a bare "is 20" is no unit ("the bill is 20")
    if any(am.start("num") <= q.start < am.end("num") and (am.group("post") or re.search(r"turn|age", am.group("pre"), re.I))
           for am in _age_matches(text)):
        return "age"
    if w1 in _MEASURE_WORDS:
        return _MEASURE_WORDS[w1]
    if q.scaled:
        return "money"
    return None


def _correction_unit(corr: Correction, qn: Quantity, qo: Quantity) -> Optional[str]:
    """The unit the correction's own words give ("27 dollars not 20", "the 27th not the 20th"), or None for bare numbers."""
    return _unit_at(corr.new, qn) or _unit_at(corr.old, qo)


def _rewrite_quantity(head: str, tail: str, corr: Correction) -> Optional[str]:
    """The quantity half of ``rewrite``: the ONE number after the subject whose value is the old one (any spelling: "20th",
    "twentieth", "12 thousand", "twelve thousand"), replaced by the new one. An old value said without its scale takes the new
    one's ("13 thousand, not 12"); a month the correction names must not contradict the row's ("the 27th of november not the
    20th" never touches a row about the 20th of December). Several candidate numbers, or none, change nothing."""
    qn, qo = quantity_value(corr.new), quantity_value(corr.old)
    if qn is None or qo is None:
        return None
    want = {qo.value}
    if not qo.scaled and qn.scaled:
        want.add(qo.value * qn.scale)
    month_new, month_old = _month_of(corr.new), _month_of(corr.old)
    row_month = _month_of(tail)
    ctx = month_old or month_new
    if ctx and row_month and row_month != ctx:
        return None
    spans = quantities(tail)
    if not spans and len(quantities(head)) == 1:
        # the subject comes LAST ("User has saved twelve thousand dollars for the caravan fund"): a row holding exactly one
        # number is read whole; with two or more the number before the subject may be someone else's, so nothing changes
        head, tail = "", head + tail
        spans = quantities(tail)
        row_month = _month_of(tail)
        if ctx and row_month and row_month != ctx:
            return None
    # the number must be the corrected ATTRIBUTE, not just the same digits: a DATE correction ("the 27th not the 20th") rewrites a
    # day-of-month (an ordinal, or a number beside a month name), never "costs 20 dollars" or "20 Example Street"; and a correction
    # that is not a date never rewrites a day-of-month. The same holds for "already up to date": "on the 20th that costs 27
    # dollars" does not hold the corrected DATE just because 27 appears in it.
    date_corr = bool(qn.ordinal or qo.ordinal or month_new or month_old)
    unit = "date" if date_corr else _correction_unit(corr, qn, qo)
    units = [_unit_at(tail, q) for q in spans]
    # The SUBJECT's own number is the first number after the subject mention that COULD be the corrected value: of the
    # correction's unit, or unitless (never a date for a non-date correction, only a date for a date one); a number of another
    # unit ("on the 3rd", "a 27 km drive") is not the subject's value and is skipped. Only that number is ever judged:
    #   - it equals the new value: the row is up to date ("gas bill is 27, with a 20 dollar late fee" - the fee is not touched);
    #   - it is the old value and the only candidate of the unit: it is rewritten;
    #   - anything else: nothing changes, even when another number of the unit holds the old value (it may not be the subject's).
    if unit == "date":
        fits = lambda u: u == "date"                                    # noqa: E731
    elif unit is None:
        fits = lambda u: u != "date"                                    # noqa: E731 - bare numbers ("9 not 8")
    else:
        fits = lambda u: u == unit or u is None                         # noqa: E731
    own = next((q for q, u in zip(spans, units) if fits(u)), None)
    if own is None:
        return None
    if own.value == qn.value and (not month_new or month_new == row_month):
        return None                 # the row already holds the corrected value
    # the candidates: numbers of the correction's unit holding the old value; a unitless number only when none is (never for a
    # date: "20 Example Street" is not the 20th). Two candidates are never guessed between.
    hits = [q for q, u in zip(spans, units) if q.value in want and (u == unit if unit is not None else fits(u))]
    if not hits and unit not in (None, "date"):
        hits = [q for q, u in zip(spans, units) if q.value in want and u is None]
    if len(hits) != 1 or hits[0] is not own:
        return None
    q = hits[0]
    if unit == "date" and (not head or not _date_attached(tail, q)):
        return None                 # the date may be someone else's ("run by Bea, whose birthday is on the 20th"): unchanged
    return head + _put_date(tail, q, qn, month_new if unit == "date" else None)


_RELATIVE_RE = re.compile(r"\b(?:whose|who|whom|which|her|his|their|its)\b", re.IGNORECASE)
_KIN_RE = re.compile(rf"\b{_REL}\b", re.IGNORECASE)
_DAY_NAMES = frozenset({"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"})


def _date_attached(tail: str, q: "Quantity") -> bool:
    """Is the date at ``q`` the corrected SUBJECT's own (``tail`` starts right after the subject mention)? Conservative (QA round 9
    review: "book club is run by Bea, whose birthday is on the 12th" had Bea's birthday rewritten): no other person (a capitalised
    name, a kin word) and no relative clause (whose / who / which / her / his / their ...) between the subject and the date. One
    exception, shown to be the subject's: a comma-bounded aside straight after the subject with no relative word and no number,
    followed by the subject's own verb ("book club, run by Bea, is on the 12th"). Pure."""
    between = tail[:q.start]
    aside = re.match(r"^\s*,\s*([^,]*?)\s*,\s*(?=(?:is|was|are|will\s+be|has\s+been|got|gets)\b)", between, re.IGNORECASE)
    if aside and not _RELATIVE_RE.search(aside.group(1)) and not re.search(r"\d", aside.group(1)):
        between = between[aside.end():]
    if _RELATIVE_RE.search(between) or _KIN_RE.search(between):
        return False
    names = [w for w in re.findall(r"\b[A-Z][a-z]+\b", between)
             if not _MONTH_RE.fullmatch(w) and w.lower() not in _DAY_NAMES and w not in ("User", "I")]
    return not names


def _put_date(tail: str, q: "Quantity", qn: "Quantity", month_new: Optional[str]) -> str:
    """``tail`` with the number at ``q`` replaced by the new one; a month the correction NAMED replaces the month beside the date
    ("the 12th of December" / "December 12"), or is added when the row has none ("on the 12th" -> "on the 5th of January", QA round
    9 review: the stated month was dropped). With no month said, the row's month is kept. Pure."""
    rendered, before, after = _render_quantity(qn, q), tail[:q.start], tail[q.end:]
    if month_new:
        month = month_new.capitalize()
        ma = re.match(r"(\s*(?:of\s+)?)([A-Za-z]+)", after)
        mb = re.search(r"([A-Za-z]+)(\s*)$", before)
        if ma and _MONTH_RE.fullmatch(ma.group(2)):
            after = after[:ma.start(2)] + month + after[ma.end(2):]
        elif mb and _MONTH_RE.fullmatch(mb.group(1)):
            before = before[:mb.start(1)] + month + before[mb.end(1):]
        else:
            rendered += f" of {month}"
    return before + rendered + after


def _restate_date(head: str, tail: str, new: str) -> Optional[str]:
    """A MOVED date with no old value ("book club moved again, its on the 19th of december"): the row's ONE day-of-month after the
    subject becomes the new one. No date, or two (which one moved?), changes nothing; a row already on the new date is left alone."""
    qn = quantity_value(new)
    if qn is None or not (qn.ordinal or _month_of(new)):
        return None
    dates = [q for q in quantities(tail) if _unit_at(tail, q) == "date"]
    if len(dates) != 1:
        return None
    q, month_new, row_month = dates[0], _month_of(new), _month_of(tail)
    if q.value == qn.value and (not month_new or month_new == row_month):
        return None
    if not _date_attached(tail, q):
        return None                 # the one date is not clearly the subject's: unchanged
    if not _SCHEDULED_BEFORE_RE.search(_date_expr_start(tail, q)):
        return None                 # "was founded on the 12th": not when it HAPPENS, so a moved date never touches it
    return head + _put_date(tail, q, qn, month_new)


#: the ONLY phrases that introduce a date a "moved to" / restated date may replace (QA round 9 review: "moved to the 19th" rewrote
#: "was founded on the 12th"); any other verb in front of the date (founded, born, started, since, married, joined, died) leaves it
_SCHEDULED_BEFORE_RE = re.compile(r"\b(?:is\s+on|is\s+at|meets\s+on|happens\s+on|is\s+scheduled\s+for|moved\s+to|was\s+set\s+for)"
                                  r"\s+(?:the\s+)?$", re.IGNORECASE)


def _date_expr_start(tail: str, q: "Quantity") -> str:
    """``tail`` up to where the date at ``q`` starts, the month counted as part of the date when it comes first ("on December 12")."""
    before = re.search(r"([A-Za-z]+)\s+$", tail[:q.start])
    if before and _MONTH_RE.fullmatch(before.group(1)):
        return tail[:before.start(1)]
    return tail[:q.start]


def rewrite(row_text: str, corr: Correction, lazy_s: bool = False) -> Optional[str]:
    """``_rewrite_row``, refused (None) when the result would hold LESS than the row did (``drops_value``). Pure."""
    out = _rewrite_row(row_text, corr, lazy_s)
    return None if out is not None and drops_value(row_text, out) else out


def _rewrite_row(row_text: str, corr: Correction, lazy_s: bool = False) -> Optional[str]:
    """``row_text`` with the corrected value, or None when the row is not the fact being corrected. Pure.

    The row must name the subject; a value pair needs the old value as a whole word AFTER the subject's first mention (the
    value is the subject's, not an earlier name's) and not already hold the new one; an age restatement rewrites the one age
    number that follows the subject ("Anaya is six", "Oliver, aged 24"). A row that mentions another number first is left alone."""
    text = row_text or ""
    if corr.strict:
        return _rewrite_strict(text, corr)
    sm = _subject_re(corr.subject, lazy_s).search(text)
    if not sm:
        return None
    tail = text[sm.end():]
    if corr.old is not None:
        old_n, new_n = value_of(corr.old), value_of(corr.new)
        if old_n is not None and new_n is not None:
            # an AGE pair: the subject's number, whatever its spelling ("24" == "twenty-four", "3" -> "3 and a half")
            for am in _age_matches(tail):
                if _row_value(am) == old_n:
                    return (text[:sm.end()] + tail[:am.start("num")] + _render_value(new_n, am.group("num"))
                            + tail[(am.end("half") if am.group("half") else am.end("num")):])
            return None
        if is_quantity_pair(corr.new, corr.old):
            return _rewrite_quantity(text[:sm.end()], tail, corr)
        old_re = re.compile(rf"(?<![A-Za-z0-9'’]){re.escape(corr.old)}(?![A-Za-z0-9'’])", re.IGNORECASE)
        if re.search(rf"(?<![A-Za-z0-9'’]){re.escape(corr.new)}(?![A-Za-z0-9'’])", tail, re.IGNORECASE):
            return None
        om = old_re.search(tail)
        if not om:
            return None
        new = corr.new[:1].upper() + corr.new[1:] if om.group(0)[:1].isupper() else corr.new
        return text[:sm.end()] + tail[:om.start()] + new + tail[om.end():]
    new_n = value_of(corr.new)
    if new_n is None:
        return _restate_date(text[:sm.end()], tail, corr.new)
    ages = _age_matches(tail)
    if not ages:
        return None
    am = ages[0]
    old_n = _row_value(am)
    if old_n is None or old_n == new_n:
        return None
    return (text[:sm.end()] + tail[:am.start("num")] + _render_value(new_n, am.group("num"))
            + tail[(am.end("half") if am.group("half") else am.end("num")):])


#: how a row says someone has a thing: "Rolf drives a turquoise ute" is about Rolf's ute ("wants a", "painted a" is not)
_POSSESSION = ("has", "owns", "drives", "rides", "keeps")
#: a row's opening on a listed relation. "best friend" is the only pair: "User's former boss Kevin" does not say who "my boss Kevin" is
_ROW_KIN_RE = re.compile(r"^(?:the\s+)?(?:user['’]?s|my|our)\s+(?P<kin>(?:best\s+)?[a-z\-]+)\s+$", re.IGNORECASE)


#: the open relation slot of a row: its own opening, ONE word, straight before the name ("User's grandad Kevin ...")
_ROW_SLOT_RE = re.compile(rf"^\s*(?i:the\s+)?(?i:user['’]?s)\s+(?P<kin>{_KIN_WORD})\s+$")
#: a possessive before a name, wherever it stands: the member's own ("User's", "my") or somebody else's ("Quenda's", "her"), and the same after
#: it ("Kevin is the user's ...", "Kevin, my ..."). Read ONLY to stop an edit (``_stop_kin``)
_POSSESSIVE_RE = re.compile(r"(?i)(?<![\w'’-])(?:(?P<own>user['’]?s|my|our)|[\w-]+['’]s|[\w-]+s['’]|his|her|their|your|its)(?![\w'’-])")
_AFTER_NAME_RE = re.compile(r"(?i)(?:\s+(?:is|was)|\s*[,(:\-–—])\s*(?:the\s+)?(?:user['’]?s|my|our)\s+(?P<words>[^.,;:()!?]*)")
_UNREAD = "?"       # a relation is said and cannot be read: it is the same as nothing (``_same_relation``)


def _listed_kin(row_text: str, name: str) -> Optional[str]:
    """The relation a row gives ``name`` when it is one of the words the older readers know ("aunt", "best friend"). Pure."""
    from memory_gate import _EVT_REL

    m = _subject_re(name).search(row_text or "")
    if not m:
        return None
    rel = rf"(?P<kin>{_REL}|{_EVT_REL}|colleague)"
    got = (re.search(rf"(?:my|our|user['’]?s)\s+(?:[a-z\-]+\s+)?{rel}\s+$", row_text[:m.start()], re.IGNORECASE)
           or re.match(rf"\s+is\s+(?:the\s+)?(?:my|our|user['’]?s)\s+(?:[a-z\-]+\s+)?{rel}(?![\w-])", row_text[m.end():], re.IGNORECASE))
    return got.group("kin").lower() if got else None


def _allow_kin(row_text: str, name: str) -> Optional[str]:
    """ALLOW-reader: the relation a row OPENS on, "User's grandad Kevin ..." -> "grandad" (one word, or one the older readers know), else None.
    The only reading of a relation that may count in favour of an edit; what may count against one is ``_stop_kin``. Pure."""
    m = _subject_re(name).search(row_text or "")
    head = row_text[:m.start()] if m else ""
    whole = _ROW_KIN_RE.match(head)
    if whole and _listed_kin(row_text, name):
        return " ".join(whole.group("kin").lower().split())         # "best friend", not its last word: "my friend Kevin" may be another one
    slot = _ROW_SLOT_RE.match(head)
    return _open_kin(slot.group("kin")) if slot else None


def _same_relation(a: str, b: str) -> bool:
    """Are two relations the SAME, each read whole: "ex-wife" is "Ex wife", never "wife"; "best friend" is not "friend", "former boss" not
    "boss". Case and hyphens only. The ONE comparison of relations, for an edit and against one: there is no second, looser one that drops a
    describing word. Relations that are the same whole end in the same word, so a different last word is a difference too. Pure."""
    a, b = (re.sub(r"[\s\-‐‑–]+", " ", x or "").strip().casefold() for x in (a, b))
    return a == b and a not in ("", _UNREAD)


def _stop_kin(row_text: str, name: str) -> set:
    """STOP-reader: every relation a row MAY give ``name``, as a WHOLE phrase, read widely because each can only stop an edit (two that are not
    the same do, ``_same_relation``). All the words between a possessive and the name, however many ("User's very old workmate Kevin" ->
    "very old workmate"); after the name, the words up to the first that is no describing word ("Kevin is the user's best friend"). Somebody
    else's possessive ("Quenda's uncle Kevin"), or only describing words ("User's old Kevin"), is ``_UNREAD``. So "User's sister knows Kevin"
    and "User's dear grandad Kevin" beside "User's grandad Kevin" stop too: a miss, never a wrong edit. Pure."""
    text, out = row_text or "", set()

    def said(words: list, own: bool = True) -> str:
        return " ".join(words) if own and any(w not in NOT_A_RELATION for w in words) else _UNREAD

    for m in _subject_re(name).finditer(text):
        before = list(_POSSESSIVE_RE.finditer(text, 0, m.start()))
        if before:
            words = re.findall(r"[^\W_]+(?:-[^\W_]+)*", text[before[-1].end():m.start()].lower())
            if words or not before[-1].group("own"):
                out.add(said(words, bool(before[-1].group("own"))))
        after = _AFTER_NAME_RE.match(text, m.end())
        if after:
            words = re.findall(r"[^\W_]+(?:-[^\W_]+)*", after.group("words").lower())
            end = next((n for n, w in enumerate(words, 1) if w not in NOT_A_RELATION), 0)
            out.add(said(words[:end]))
    return out


def _opens_on(head: str, listed: Optional[str]) -> bool:
    """Does a row that has ``head`` before the name open on it? Nothing before it, a relation the older readers know, or the open slot:
    "User's <one word> <name>". A capital is evidence of nothing and is not asked for (``_strict_decision`` decides). Pure."""
    if not head.strip() or (listed and _ROW_KIN_RE.match(head)):
        return True
    slot = _ROW_SLOT_RE.match(head)
    return bool(slot and _open_kin(slot.group("kin")))


def _in_open_slot(row_text: str, name: str) -> bool:
    """Does a row ``_opens_on`` accepted open on a word no list holds? "User's shop Amazon" reads as "User's workmate Kevin" does, so
    the row alone does not say whose name it is (``_strict_decision``). Pure."""
    m = _subject_re(name).search(row_text or "")
    head = row_text[:m.start()] if m else ""
    return bool(head.strip()) and not (_listed_kin(row_text, name) and _ROW_KIN_RE.match(head))


def _tail_after_swap(old_text: str, new_text: str) -> tuple:
    """The words a row says AFTER the corrected value ("at the weekend market"): the common end of the row before and after. Pure."""
    a, b = (re.findall(r"[a-z0-9'-]+", t.lower().replace("’", "'")) for t in (old_text, new_text))
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return tuple(a[len(a) - n:])


def _pending_for(row, name: str) -> bool:
    """Is the row filed under a pending link that contains ``name`` ("slug:kevin_moss"), whatever its text says? Pure."""
    from people_graph import name_tokens

    eid = str((getattr(row, "metadata", None) or {}).get("entity_id") or "").strip()
    return eid.startswith("slug:") and set(name_tokens(name)) <= set(name_tokens(eid[5:].replace("_", " ")))


def _link_stop(rows: list, name: str, on_file: dict, whole: bool = False) -> bool:
    """Is any of the member's ``rows`` that name ``name`` linked to somebody else? ALL of them are asked, not only those to be edited: a
    second Kevin may be known from a row about his tea. ``on_file``: the member's people, id -> name.

    The name's own links: a person on file who carries it (``whole``: whose name is exactly it), or the pending slug its writers make of
    exactly it. Any other person link counts, wherever the name stands in the row: "Quenda likes Kevin", linked to Quenda, stops the edit too
    (a miss, never a wrong edit). A pending link that contains it ("slug:kevin_moss") counts whatever the row says and whoever is on file. Pure."""
    from memory_extractor import _slug_body
    from people_graph import name_tokens

    want, slug = set(name_tokens(name)), "slug:" + _slug_body(name)
    for r in rows:
        text, meta = r.text or "", getattr(r, "metadata", None) or {}
        eid = str(meta.get("entity_id") or "").strip()
        kind = str(meta.get("entity_type") or "").strip().lower()
        if not eid or not (eid.startswith("slug:") or kind in ("person", "person_pending")):
            continue
        filed = not eid.startswith("slug:") and kind == "person"
        theirs = name_tokens(on_file.get(eid, ""))
        if (theirs == name_tokens(name) if whole else want <= set(theirs)) if filed else eid == slug:
            continue
        if _subject_re(name).search(text) or _pending_for(r, name):
            return True
    return False


#: why a row that names the person was left alone, the nearest miss last. With ``_APPLY_STOPS`` the closed set of ``why=`` codes
_ROW_STOPS = ("no_row", "opener", "relation_differs", "value_unclear", "negated", "other_phrase", "time_mismatch", "follower")
_APPLY_STOPS = ("unverified", "unidentified", "not_own_words", "opted_out", "too_many", "two_relations", "unknown_person", "relation_unproven", "person_on_file",
                "namesake", "linked_elsewhere", "graph_unreadable", "scan_incomplete", "two_people", "refused", "error")
STRICT_STOPS = frozenset(_ROW_STOPS + _APPLY_STOPS)


def _strict_stop(user_id: str, why: str, rows: int = 0) -> int:
    """The ONE line of a ``strict`` correction that changed nothing: a code of ``STRICT_STOPS`` and a count, never a name, a value or a row."""
    logger.info("VALUE_CORRECTION_STRICT_STOP user=%s rows=%d why=%s", user_id, rows, why if why in STRICT_STOPS else "error")
    return 0


def _ends(rest: str, noun: bool = False) -> bool:
    """Does the old value (or, with ``noun``, the thing counted or owned) END where ``rest`` starts? The one test of that: the end of the row, a
    closing mark (``_END_MARK``; for a value a comma too), or a space and one of a closed list of words. Anything else ("beetroot seedlings",
    "beetroot/seedlings", "beetroot&goats", "beetroot-based") goes on with the thing. Pure."""
    return bool((_NOUN_ENDS_RE if noun else _VALUE_ENDS_RE).match(rest))


def _strict_row(text: str, corr: Correction) -> tuple:
    """``(new text or None, code of _ROW_STOPS)``: the one row test of every #3166 shape. "Rolf's ute is purple" is tried on a row about
    "Rolf's ute", then on one that says Rolf HAS a ute now ("Rolf drives a turquoise ute"). Pure."""
    if not corr.strict or not corr.lead or not corr.old:
        return None, "no_row"
    out, why = _swap_in_row(text, corr, corr.subject, corr.noun, {corr.lead})
    on = owner_noun(corr.subject)
    if out is None and on and corr.lead == ("present", "is"):
        out, also = _swap_in_row(text, corr, on[0], on[1], {_lead_key([w]) for w in _POSSESSION})
        why = also if out is not None else max(why, also, key=_ROW_STOPS.index)
    if out is not None and drops_value(text, out):
        return None, "value_unclear"
    return out, why


def _rewrite_strict(text: str, corr: Correction) -> Optional[str]:
    """``text`` with the value of a ``strict`` correction replaced, or None (``_strict_row``). Pure."""
    return _strict_row(text, corr)[0]


def _swap_in_row(text: str, corr: Correction, name: str, noun: Optional[str], leads: set) -> tuple:
    """The row must OPEN on ``name`` (``_opens_on``; the same relation when the correction names one), say one of ``leads``
    (verb phrase and time, ``_lead_key``) and nothing else before the old value, hold no negation, hold the old value once and end the
    thing there (with ``noun``: that noun follows): "Lumessa dropped the accordion", "Lumessa's son is learning the accordion" and
    "Lumessa is learning the accordion teacher's name" are other facts. ``(new text, "")``, or None and which of these it failed. Pure."""
    sm = _subject_re(name).search(text)
    if not sm:
        return None, "no_row"
    head, tail = text[:sm.start()], text[sm.end():]
    old_n = number_of(corr.old)
    old_words = [w.lower() for w in corr.old.split()]
    toks = list(_TOKEN_RE.finditer(tail))
    low = [t.group(0).lower().replace("’", "'") for t in toks]
    k = len(old_words)
    at = [i for i in range(len(low) - k + 1)
          if (number_of(low[i]) == old_n if old_n is not None else low[i:i + k] == old_words)]
    if not at:
        return None, "no_row"
    if not _opens_on(head, _listed_kin(text, name)):
        return None, "opener"
    kin = _allow_kin(text, name)
    if corr.kin and kin and not _same_relation(corr.kin, kin):
        return None, "relation_differs"
    if any(w in ("not", "no", "never", "without", "anymore") or w.endswith("n't") for w in low):
        return None, "negated"
    if len(at) != 1 or re.search(rf"(?<![A-Za-z0-9'’]){re.escape(corr.new)}(?![A-Za-z0-9'’])", text, re.IGNORECASE):
        return None, "value_unclear"
    i, after = at[0], low[at[0] + k:]
    gap = tail[:toks[i].start()]
    if re.search(r"[^A-Za-z0-9'’\-\s:]", gap) or ":" in gap.lstrip()[1:]:
        return None, "other_phrase"         # other punctuation: another clause (a compact "Name: ..." row has its colon first)
    said = _lead_key(low[:i])
    if said not in leads:
        aux = said is not None and len(said) == 2 and said[1] in _LEAD_AUX
        return None, "time_mismatch" if said and any(said[0] != k[0] and (said[1:] == k[1:] or (aux and k[1:] == ("is",))) for k in leads) else "other_phrase"
    end = toks[i + k - 1].end()
    if noun:
        if not after or _fold_noun(after[0]) != _fold_noun(noun):
            return None, "follower"
        if after[0].endswith("'s") or not _ends(tail[toks[i + k].end():], noun=True):
            return None, "follower"
    elif not _ends(tail[end:]):
        return None, "follower"
    was = tail[toks[i].start():end]
    new = number_like(number_of(corr.new), was) if old_n is not None else corr.new[:1].upper() + corr.new[1:] if was[:1].isupper() else corr.new
    before = tail[:toks[i].start()]
    if i and low[i - 1] in ("a", "an"):     # "an electrician" -> "a plumber"
        art = "an" if new[:1].lower() in "aeiou" else "a"
        before = before[:toks[i - 1].start()] + (art.capitalize() if toks[i - 1].group(0)[:1].isupper() else art) + before[toks[i - 1].end():]
    return text[:sm.end()] + before + new + tail[end:], ""


_FILLER = frozenset({"the", "a", "an", "is", "are", "was", "were", "be", "to", "of", "for", "in", "on", "at", "and", "or", "user", "users",
                     "not", "it", "its", "that", "this", "has", "have", "had", "now", "year", "years", "old", "aged", "age", "yo",
                     "corrected", "actually", "turned", "turns"})


def invented_on_correction_turn(fact: str, user_message: str) -> bool:
    """True for a digest fact the correction turn cannot have said: it holds the corrected (new or old) value but names a field
    or word the turn never used. QA 6b: "actually its 76 for margaret, not 78" produced "User's blood pressure is 78" - the digest
    attached the stray number to an invented attribute of the user. The correction itself is applied to the stored rows
    (``apply``); the digest writes nothing new about a corrected value. Pure; False when the turn is not a correction."""
    corr = statement(user_message)
    if corr is None or not (fact or "").strip():
        return False
    values = [v for v in (corr.new, corr.old) if v]
    low = (fact or "").lower()
    subj = re.sub(r"(?i)^(?:the|my|our)\s+", "", corr.subject.strip()).lower()
    if subj and re.search(rf"(?<![a-z0-9-]){re.escape(subj)}(?![a-z0-9-])", low):
        # a fact that names the corrected subject ("User's wife Margaret is 76") is about the correction - unless it gives the subject
        # a KIND the member never said: "kit is 10 not 9" is never "User's pet is named Kit" (QA round 9)
        return invented_kind(fact, user_message)
    if not any(re.search(rf"(?<![A-Za-z0-9]){re.escape(v.lower())}(?![A-Za-z0-9])", low) for v in values):
        return False
    said = {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", (user_message or "").lower().replace("'s", ""))}
    for w in re.findall(r"[a-z0-9]+", low.replace("'s", "")):
        if w in _FILLER or w.rstrip("s") in said:
            continue
        return True
    return False


def invented_kind(fact: str, said_text: str) -> bool:
    """Does ``fact`` call something an animal ("pet", "cat") with a word ``said_text`` never used? A model's guess about what KIND
    of thing a name is never becomes a fact. Pure."""
    from memory_quality import ANIMAL_WORDS

    said = {w.rstrip("s") for w in re.findall(r"[a-z]+", (said_text or "").lower())}
    return any(w in ANIMAL_WORDS and w.rstrip("s") not in said for w in re.findall(r"[a-z]+", (fact or "").lower()))


def kind_guess_on_correction(fact: str, turns: list) -> bool:
    """The transcript-level ``invented_on_correction_turn`` (idle consolidation re-mines a whole session): ``fact`` names a subject
    one of ``turns`` corrected, and types it with an animal word none of the turns said. Pure."""
    low = (fact or "").lower()
    for t in turns or ():
        corr = statement(t)
        subj = re.sub(r"(?i)^(?:the|my|our)\s+", "", corr.subject.strip()).lower() if corr else ""
        if subj and re.search(rf"(?<![a-z0-9-]){re.escape(subj)}(?![a-z0-9-])", low):
            return invented_kind(fact, "\n".join(turns))
    return False


# -- a correction outlives the transcripts written before it (QA round 8) -------------------------------------------------------------
# The idle consolidation re-reads a whole EARLIER session minutes after it went quiet. In the round, the member corrected a date in
# session 2; session 1 was consolidated a minute later and wrote the corrected-away date again ("... on the 20th of November"),
# approved, beside the correction. A fact a later transcript writer mines from words said BEFORE the correction is stale when it names
# the corrected subject and holds the old value: ``superseded_by_correction`` says so and the writer drops it. In process, bounded,
# for ``REMEMBER_S`` (the consolidation runs within minutes; a restart forgets, the cost is one stale near-duplicate).
REMEMBER_S = 6 * 3600
_REMEMBERED: "dict[str, list[tuple[float, Correction]]]" = {}
_REMEMBER_MAX_USERS = 256


def _subject_key(subject: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"(?i)^(?:the|my|our)\s+", "", (subject or "").strip())).lower().replace("\u2019", "'")


def _said_again(corr: Correction, later: Correction) -> bool:
    """Is ``later`` a correction of the same thing as the remembered ``corr``, so it may undo it? Two older shapes: the same subject, as
    always. With a #3166 (``strict``) one: the same subject AND phrase (verb phrase with its time, counted noun), and a value in common -
    "Rolf is tall" says nothing about "Rolf is Canadian". One of each kind: only the "is" phrase both can say ("Rolf is ...",
    "Rolf's ute is ..."), now and not in the past (``_said_lead``). Pure."""
    if _subject_key(corr.subject) != _subject_key(later.subject):
        return False
    if not corr.strict and not later.strict:
        return True
    if corr.lead != later.lead or _fold_noun(corr.noun or "") != _fold_noun(later.noun or ""):
        return False
    if corr.strict != later.strict and corr.lead != _lead_key(["is"]):
        return False
    return any(_same_value(a, b) for a in (corr.old, corr.new) for b in (later.old, later.new))


def _said_lead(corr: Correction, turn_text: str) -> Optional[tuple]:
    """The verb phrase (``_lead_key``: time + stems) an older-shape correction said before its value - its own reader keeps none, and
    reads "was" as it reads "is". None when it cannot be told. Pure; never raises."""
    try:
        tail = turn_text[_subject_re(corr.subject).search(turn_text).end():]
        at = re.search(rf"(?<![A-Za-z0-9'’]){re.escape(corr.new)}(?![A-Za-z0-9'’])", tail, re.IGNORECASE)
        return _lead_key([t.group(0).lower().replace("’", "'") for t in _TOKEN_RE.finditer(tail[:at.start()])])
    except Exception:  # noqa: BLE001 - it only decides an undo between the two kinds
        return None


def _same_value(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    qa, qb = quantity_value(a), quantity_value(b)
    if qa is not None and qb is not None:
        ma, mb = _month_of(a), _month_of(b)            # "the 20th" and "the 20th of november" are the same value: a month only
        return qa.value == qb.value and (not ma or not mb or ma == mb)      # disagrees when both name one
    return re.sub(r"\s+", " ", a.strip().lower()) == re.sub(r"\s+", " ", b.strip().lower())


def turn_id_of(user_id, text) -> Optional[str]:
    """The content id of a user turn (``people_graph.content_turn_id`` over the lower-cased member id): the SAME id the correction is
    remembered under and a forget computes from the retracted turn's words. None when it cannot be computed. Never raises."""
    try:
        from people_graph import content_turn_id

        return content_turn_id(str(user_id or "").strip().lower(), str(text or ""))
    except Exception:  # noqa: BLE001
        return None


def _remember(user_id: str, corr: Correction, turn_text: Optional[str] = None) -> None:
    import time

    uid = (user_id or "").strip().lower()
    if not uid:
        return                      # a RESTATEMENT (old None) is remembered too: see superseded_by_correction
    if turn_text is not None:
        corr = corr._replace(turn=turn_id_of(uid, turn_text), **({} if corr.strict else {"lead": _said_lead(corr, turn_text)}))
    now = time.time()
    keep = [(t, c) for t, c in _REMEMBERED.get(uid, []) if now - t <= REMEMBER_S]
    keep.append((now, corr))
    while len(keep) > 16:           # the oldest goes; a #3166 one first, so those never push an older shape out
        del keep[next((i for i, (_t, c) in enumerate(keep) if c.strict), 0)]
    _REMEMBERED[uid] = keep
    while len(_REMEMBERED) > _REMEMBER_MAX_USERS:
        _REMEMBERED.pop(next(iter(_REMEMBERED)))


def superseded_by_correction(user_id: str, fact: str, said_at: Optional[float] = None) -> bool:
    """True when ``fact`` holds a value THIS member corrected away in the last ``REMEMBER_S`` (it names the corrected subject and
    the old value, so ``rewrite`` would change it). ``said_at`` (epoch seconds) is when the words the fact was mined from were LAST
    said: only a correction made AFTER them can make the fact stale. "12k, no 13.5k", then days later "it is 12k again" is a new
    fact, not the corrected-away one - without the time the newer balance was dropped. Unknown time (None) keeps the old behaviour.
    Pure apart from the in-process registry; never raises."""
    import time

    try:
        uid = (user_id or "").strip().lower()
        now = time.time()
        live = [(t, c) for t, c in _REMEMBERED.get(uid, []) if now - t <= REMEMBER_S and (said_at is None or t > said_at)]
        for t, corr in live:
            # EVERY value a subject was corrected away from stays stale (20 -> 27 -> 28: both 20 and 27), except the one the member
            # corrected BACK to (27 not 20, then 20 not 27: the 20 is the latest fact, only the 27 is stale)
            last = [c for _t, c in live if c is corr or _said_again(corr, c)][-1]       # in order said: where the value stands now
            if corr is not last and _same_value(corr.old, last.new):
                continue
            if corr.old is None and corr is not last:
                continue            # a restatement ("moved to the 19th") is only ever judged as the subject's LATEST value
            if rewrite(fact or "", corr) is not None:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def drops_value(old_text: str, new_text: str) -> bool:
    """Would replacing ``old_text`` with ``new_text`` leave the subject with LESS (QA round 10: "Tobin: turned 6" was replaced by
    "Tobin: next month" and the age was gone)? True when the new text is empty while the old one is not, or when a value the old
    text holds (a number, a date, an amount) has no counterpart of its unit in the new text. Values are COUNTED, one new value
    standing in for one old value: a date needs a date; an age, amount or measure needs the same unit or a bare number; a bare
    number needs any number that is not a date. So "runs from the 3rd to the 5th" -> "on the 10th" (two dates, one left) is
    refused, as is two amounts -> one. Accepted conservative outcome: a real correction that REDUCES the count ("from the 3rd to
    the 5th" -> "only on the 4th") is refused too, and both rows stay. And at most ONE old value may be missing from the new text
    (a value = date or not, plus its number, any spelling: "6" and "six" are one value), so another subject's value never stands
    in for a lost one ("X is 6 and Y is 9" -> "X's age is unknown; Y is 10 and Z is 4" loses two: refused). A real correction
    changes one value. Accepted conservative outcome: a two-value correction in one go ("from the 3rd to the 5th" -> "from the
    4th to the 6th") is refused too and both rows stay: never less outranks a tidy merge. Text with no number is never judged. A
    refused replacement leaves the row as it was. Pure; never raises."""
    try:
        from collections import Counter

        old, new = old_text or "", new_text or ""
        if not old.strip():
            return False
        if not new.strip():
            return True
        qo = quantities(old)
        if not qo:
            return False
        pool = Counter(_unit_at(new, q) for q in quantities(new))

        def take(*choices) -> bool:
            for c in choices:
                if pool[c] > 0:
                    pool[c] -= 1
                    return True
            return False

        # the most specific first: a date only a date covers; a named unit its own, then a bare number; a bare old number last,
        # by any unused value that is not a date
        for u in sorted((_unit_at(old, q) for q in qo), key=lambda x: 0 if x == "date" else 2 if x is None else 1):
            if u == "date":
                ok = take("date")
            elif u is None:
                ok = take(None, *[x for x in pool if x not in ("date", None)])
            else:
                ok = take(u, None)
            if not ok:
                return True

        def values(text: str) -> Counter:
            return Counter((_unit_at(text, q) == "date", q.value) for q in quantities(text))

        return sum((values(old) - values(new)).values()) > 1
    except Exception:  # noqa: BLE001 - a pair that cannot be read is never replaced
        return True


def _displaced(old_text: str, new_text: str) -> Optional[str]:
    """The words a rewrite REPLACED in a row ("on the 12th of December" -> "on the 19th of December": "12th"; with the month
    changed too: "12th December"), punctuation stripped, or None. Pure."""
    import difflib

    a, b = old_text.split(), new_text.split()
    gone = [w for op, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, a, b).get_opcodes() if op != "equal" for w in a[i1:i2]]
    out = " ".join(re.sub(r"[^\w'’-]+$", "", w) for w in gone).strip()
    return out or None


def _displaced_value(old_text: str, new_text: str, corr: Correction) -> Optional[str]:
    """What a restatement displaced from ``old_text``. A DATE: the WHOLE date expression as the row has it (day, its month and a
    year when present: "12th of December"), never the word diff - a month-only move ("12th of December" -> "12th of January")
    diffs to "December" alone, which no stale full-date fact matches (QA round 9 review). Anything else: the word diff. Pure."""
    qn = quantity_value(corr.new)
    if qn is None or not (qn.ordinal or _month_of(corr.new)):
        return _displaced(old_text, new_text)
    sm = _subject_re(corr.subject).search(old_text or "")
    if not sm:
        return None
    tail = old_text[sm.end():]
    dates = [q for q in quantities(tail) if _unit_at(tail, q) == "date"]
    return _date_expr(tail, dates[0]) if len(dates) == 1 else None


def _date_expr(text: str, q: "Quantity") -> str:
    """The date at ``q`` with the month beside it and a year after it, as written ("12th of December 2026", "December 12"). Pure."""
    start, end = q.start, q.end
    after = re.match(r"\s*(?:of\s+)?([A-Za-z]+)", text[end:])
    before = re.search(r"([A-Za-z]+)\s+$", text[:start])
    if after and _MONTH_RE.fullmatch(after.group(1)):
        end += after.end()
    elif before and _MONTH_RE.fullmatch(before.group(1)):
        start = before.start(1)
    year = re.match(r",?\s+(\d{4})\b", text[end:])
    if year:
        end += year.end()
    return text[start:end].strip()


def reset_state() -> None:
    _REMEMBERED.clear()


# -- FORGET_CORRECTION_HELD: how much of a forgotten subject the in-process correction memory still holds (counts only) ------------
# A forget erases the stores; ``_REMEMBERED`` keeps the corrected subject's name and both values for ``REMEMBER_S`` (gap audit
# 2026-11-14, #2487). This is the INSTRUMENT, read-only: at a forget's completion it counts the member's live entries the forget
# names. Before #2487 the count can be > 0; after it, 0. It never changes ``_REMEMBERED`` and never raises.

#: The forget paths that write the line (a fixed vocabulary: the line carries no other text).
FORGET_HELD_PATHS = frozenset({"topic", "name", "last", "member"})


def _live(uid: str) -> list:
    """The member's live remembered corrections (at most 16, ``_remember``), copied. In-process, constant-bounded."""
    import time

    now = time.time()
    return [c for t, c in list(_REMEMBERED.get(uid) or ()) if now - t <= REMEMBER_S] if uid else []


def _bounded_blob(texts) -> "str | None":
    """The forgotten words joined, or ``None`` past ``FORGET_HELD_MAX_CHARS`` (stops reading at the bound: never scans more)."""
    items = (texts,) if isinstance(texts, str) else (texts or ())
    parts, size = [], 0
    for x in items:
        part = str(x or "")
        size += len(part) + 1
        if size > FORGET_HELD_MAX_CHARS + 1:
            return None
        parts.append(part)
    return " ".join(parts)


def _count_named(live: list, pattern, texts) -> int:
    """How many of ``live`` the forget names (``pattern`` over the entry's words; ``texts`` naming the subject). -1 when the
    forgotten text is past ``FORGET_HELD_MAX_CHARS`` (not counted)."""
    test = getattr(pattern, "search", pattern)
    blob = _bounded_blob(texts) if texts is not None else ""
    if blob is None:
        return -1

    def named(c) -> bool:
        if test is not None and test(" ".join(str(x) for x in (c.subject, c.new, c.old) if x)):
            return True
        return bool(blob.strip()) and bool(_subject_re(c.subject, True).search(blob) or _subject_re(c.subject).search(blob))
    return sum(1 for c in live if named(c))


def held_after_forget(user_id, *, pattern=None, texts=None) -> "tuple[int, int]":
    """(live entries of the member that the forget names, all live entries of the member). ``pattern``: a callable or anything
    with ``.search`` over the entry's subject + values; ``texts``: words the forget retracted, which name the entry's subject (the
    correction's own matchers, lazy or exact). Neither = the member erase, every live entry. (-1, -1) when it cannot count;
    held=-1 when the forgotten text is past ``FORGET_HELD_MAX_CHARS``. Synchronous: callers on the event loop use
    :func:`alog_held_after_forget`."""
    try:
        live = _live(str(user_id or "").strip().lower())
        if pattern is None and texts is None:
            return len(live), len(live)
        return _count_named(live, pattern, texts), len(live)
    except Exception:  # noqa: BLE001 - an instrument never breaks a forget
        return -1, -1


def _held_path(path: str) -> str:
    return path if path in FORGET_HELD_PATHS else "other"


def log_held_after_forget(path: str, user_id, *, pattern=None, texts=None) -> None:
    """One ``FORGET_CORRECTION_HELD path=<enum> held=<n> live=<n>`` INFO line at a forget's completion. Never raises."""
    try:
        held, live = held_after_forget(user_id, pattern=pattern, texts=texts)
        import perf_summary  # the one log mechanism for instruments: the line is queued, no caller waits on a handler

        perf_summary.emit(logger, "FORGET_CORRECTION_HELD path=%s held=%d live=%d", _held_path(path), held, live)
    except Exception:  # noqa: BLE001
        pass


#: Above this many characters of forgotten text the measurement stops reading and the line says held=-1 (not counted).
FORGET_HELD_MAX_CHARS = 20_000
#: At most this many measurements in flight; a forget past it is not measured (held=-1), never queued behind another.
FORGET_HELD_MAX_INFLIGHT = 2
_HELD_TASKS: "set" = set()     # measurements in flight (strong refs until done; each drops the forget's words when it ends)


async def _measure_held(path: str, live: list, pattern, texts) -> None:
    """The deferred half: match in a worker thread, then queue the counts-only line. Never raises."""
    held = -1
    try:
        held = await asyncio.to_thread(_count_named, live, pattern, texts)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - an instrument never breaks a forget
        held = -1
    finally:
        pattern = texts = None              # noqa: F841 - the forget's words go with the measurement, not later
    try:
        import perf_summary

        perf_summary.emit(logger, "FORGET_CORRECTION_HELD path=%s held=%d live=%d", _held_path(path), held, len(live))
    except Exception:  # noqa: BLE001
        pass


async def alog_held_after_forget(path: str, user_id, *, pattern=None, texts=None) -> "asyncio.Task | None":
    """``log_held_after_forget`` for a forget running on the event loop. The forget NEVER waits on the measurement: this reads
    only the member's live entries (in process, at most 16) and returns at once.

    * No live entry, or no matcher (the member erase): the counts are known without matching; the line is queued now. No thread,
      no task (the usual case: a forget with nothing held makes no executor hop).
    * Otherwise the matching (the forgotten text, read at most ``FORGET_HELD_MAX_CHARS``; the subject searches; the caller's
      matcher, once per live entry) runs in a worker thread from a background task started here, after the forget's in-process
      erase; that task holds the forget's words only until the match ends. At most ``FORGET_HELD_MAX_INFLIGHT`` run at once; past
      that the line says held=-1 (not counted).

    Returns the background task (tests) or ``None``. Never raises."""
    try:
        import perf_summary

        live = _live(_uid(user_id))
        if not live or (pattern is None and texts is None):
            perf_summary.emit(logger, "FORGET_CORRECTION_HELD path=%s held=%d live=%d", _held_path(path), len(live), len(live))
            return None
        if len(_HELD_TASKS) >= FORGET_HELD_MAX_INFLIGHT:
            perf_summary.emit(logger, "FORGET_CORRECTION_HELD path=%s held=%d live=%d", _held_path(path), -1, len(live))
            return None
        task = asyncio.get_running_loop().create_task(_measure_held(path, live, pattern, texts))
        _HELD_TASKS.add(task)
        task.add_done_callback(_HELD_TASKS.discard)
        return task
    except Exception:  # noqa: BLE001 - an instrument never breaks a forget
        return None


# -- forgotten means forever: the in-process correction memory goes with every forget ------------------------------------------------
# ``_REMEMBERED`` holds the corrected subject's name and both values for ``REMEMBER_S``. A forget must not leave them behind: every
# forget path calls one of these (the member erase, "forget <name>", a topic forget, "forget that", the physical row erase). They
# are in-process and never raise; over-forgetting a correction is the safe error (the cost is one possible stale near-duplicate).

def _entry_text(c: "Correction") -> str:
    return " ".join(str(x) for x in (c.subject, c.new, c.old) if x)


def _keep_only(uid: str, keep: list) -> None:
    if keep:
        _REMEMBERED[uid] = keep
    else:
        _REMEMBERED.pop(uid, None)


def _uid(user_id) -> str:
    """The member key, from anything: ``""`` when it cannot be read (then nothing is identifiable and nothing is dropped)."""
    try:
        return str("" if user_id is None else user_id).strip().lower()
    except Exception:  # noqa: BLE001
        return ""


#: ``time.monotonic()`` of the member's latest clear, whatever it dropped: "did a forget clear this memory since T?" (``_forget_ran``)
_CLEARED: dict = {}


def _note_clear(uid: str) -> None:
    if uid:
        _CLEARED[uid] = time.monotonic()


def _drop_all(uid: str) -> int:
    try:
        return len(_REMEMBERED.pop(uid, None) or ()) if uid else 0
    except Exception:  # noqa: BLE001
        return 0


def forget_user(user_id) -> int:
    """The member erase: every remembered correction of the member. Returns the entries dropped. Never raises."""
    _note_clear(_uid(user_id))
    return _drop_all(_uid(user_id))


def forget_matching(user_id, matches) -> int:
    """Drop the member's remembered corrections whose subject or values ``matches(text)`` - a callable, or anything with ``.search``
    (a compiled name pattern, the forget ledger's ``LedgerPattern``). The matcher sees the entry's words AND every form of its subject
    (``subject_forms``, the one normaliser all forget paths share). An entry the matcher cannot judge is dropped, and a matcher that
    cannot be used at all drops every entry of the member (over-forget). Returns the entries dropped. Never raises."""
    uid = _uid(user_id)
    _note_clear(uid)
    try:
        entries = list(_REMEMBERED.get(uid) or ()) if uid else []
        if not entries:
            return 0
        test = matches.search if hasattr(matches, "search") else matches

        def doomed(c) -> bool:
            # the entry's own words, then EVERY form its subject may take (``subject_forms``): "ashas swimming" is a correction of
            # Asha's row, so "forget Asha" must reach it although the literal subject never matches \bAsha\b
            try:
                if test(_entry_text(c)):
                    return True
                forms = subject_forms(c.subject)
                return any(test(f) for f in forms) if forms else True
            except Exception:  # noqa: BLE001
                return True
        keep = [(t, c) for t, c in entries if not doomed(c)]
        _keep_only(uid, keep)
        return len(entries) - len(keep)
    except Exception:  # noqa: BLE001
        return _drop_all(uid)


def forget_subject(user_id, name) -> int:
    """"Forget <name>": every remembered correction naming it (the forget ledger's whole-word, separator-blind name pattern). A
    name that cannot be read drops every entry of the member (over-forget). Never raises."""
    uid = _uid(user_id)
    try:
        if name is None:
            return 0
        text = str(name).strip()
        if not text:
            return 0
        try:
            from memory_forgotten import name_pattern

            rx = name_pattern(text)
        except Exception:  # noqa: BLE001
            rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])", re.IGNORECASE)
        return forget_matching(uid, rx)
    except Exception:  # noqa: BLE001
        return _drop_all(uid)


def subject_forms(subject) -> list:
    """Every form the correction machinery lets ``subject`` take, as plain strings - THE one normaliser every forget path uses.
    The subject as said and without its determiner ("the book club" -> "book club"); for "<owner>'s <noun>" (``owner_noun``) the
    owner alone, the owner with its noun and the possessive both with and without the apostrophe; for a word that may be a lazily
    typed possessive or a name with a stray s (``_may_be_lazy``: "ashas", "kais") the word without its s; each also through the
    people graph's ``fold_name`` (case, accents, apostrophe / hyphen styles, whitespace). Never raises: [] when unreadable."""
    try:
        s = " ".join(str(subject or "").split())
        if not s:
            return []
        base = re.sub(r"(?i)^(?:the|my|our)\s+", "", s)
        forms = [s, base]
        on = owner_noun(s)
        if on:
            owner, noun = on
            forms += [owner, f"{owner} {noun}", f"{owner}'s {noun}"]
            if _may_be_lazy(owner):
                forms += [owner[:-1], f"{owner[:-1]} {noun}", f"{owner[:-1]}'s {noun}"]
        else:
            words = base.split()
            if len(words) == 1 and _may_be_lazy(words[0]):
                forms.append(words[0][:-1])
        try:
            from people_graph import fold_name

            forms += [fold_name(f) for f in forms]
        except Exception:  # noqa: BLE001
            pass
        out: list = []
        for f in forms:
            f = " ".join(str(f or "").split())
            if f and f not in out:
                out.append(f)
        return out
    except Exception:  # noqa: BLE001
        return []


def _names_subject(subject: str, text: str, folded: set) -> bool:
    """Does ``text`` name the correction's subject in ANY form the correction machinery itself accepts? Its own matchers
    (``_subject_re`` lazy and exact: case, the possessive with or without its apostrophe, "my <relation>", "the <noun>"), plus the
    people graph's fold (``people_graph.fold_name``: accents, apostrophe and hyphen styles, whitespace) of the subject's words, and
    for "<owner>'s <noun>" the OWNER alone. Over-forgetting is the safe error: any of them is a match."""
    s = (subject or "").strip()
    if not s:
        return False
    if _subject_re(s, True).search(text) or _subject_re(s, False).search(text):
        return True
    try:
        from people_graph import fold_name

        for form in subject_forms(s):
            key = set(fold_name(form).split())
            if key and key <= folded:
                return True
    except Exception:  # noqa: BLE001 - cannot tell: drop
        return True
    return False


def forget_in_texts(user_id, texts) -> int:
    """A forget of specific words ("forget that"'s turn, a topic's retracted turns, the rows a physical erase removes): every
    remembered correction whose SUBJECT those words name, in any form the correction machinery accepts (``_names_subject``).
    Texts that cannot be read drop every entry of the member (over-forget). Never raises."""
    uid = _uid(user_id)
    _note_clear(uid)
    try:
        entries = list(_REMEMBERED.get(uid) or ()) if uid else []
        if not entries:
            return 0
        if isinstance(texts, (str, bytes)):
            texts = [texts]
        parts = [str(t if t is not None else "") for t in (texts or ())]
        blob = " ".join(" ".join(p.split()) for p in parts).replace("\u2019", "'").replace("\u2018", "'")
        if not blob.strip():
            return 0
        try:
            from people_graph import fold_name

            folded = set(fold_name(blob).split())
        except Exception:  # noqa: BLE001
            folded = None

        def named(c) -> bool:
            try:
                return folded is None or _names_subject(c.subject, blob, folded)
            except Exception:  # noqa: BLE001
                return True
        keep = [(t, c) for t, c in entries if not named(c)]
        _keep_only(uid, keep)
        return len(entries) - len(keep)
    except Exception:  # noqa: BLE001
        return _drop_all(uid)


def forget_turns(user_id, turn_ids) -> int:
    """A forget that RETRACTED user turns (a topic forget, "forget that"): every remembered correction said in one of those turns
    (``Correction.turn``, the turn's content id - ``turn_id_of``). An entry with no recorded turn cannot be ruled out, so with any
    turn retracted it is dropped too (over-forget). Ids that cannot be read drop every entry of the member. Never raises."""
    uid = _uid(user_id)
    _note_clear(uid)
    try:
        if isinstance(turn_ids, (str, bytes)):
            turn_ids = [turn_ids]
        raw = list(turn_ids or ())
        entries = list(_REMEMBERED.get(uid) or ()) if uid else []
        if not entries or not raw:
            return 0
        if any(not isinstance(i, str) or not i for i in raw):
            return _drop_all(uid)           # a retracted turn whose id could not be computed: nothing can be ruled out
        gone = set(raw)
        keep = [(t, c) for t, c in entries if getattr(c, "turn", None) and c.turn not in gone]
        _keep_only(uid, keep)
        return len(entries) - len(keep)
    except Exception:  # noqa: BLE001
        return _drop_all(uid)


async def _distinct_people(rows: list, subject: str, user_id: str) -> int:
    """How many DISTINCT people the rows a correction would rewrite belong to, from data only. (1) The rows' own linkage: a
    person id (``entity_id`` of an ``entity_type`` person row, never a pending ``slug:``) - two ids are two people. (2) Rows with
    no such linkage: the people graph for the typed NAME (``people_graph`` via ``person_extractor._resolve_person``): an
    ambiguous answer is that many people. Neither can tell (no linkage, the graph unique / empty / unreadable, or the subject is
    no name: "my son", "the dentist"): 1, i.e. today's behaviour, every matching row rewritten. Never raises."""
    ids = set()
    unlinked = 0
    for r in rows:
        meta = getattr(r, "metadata", None) or {}
        eid = str(meta.get("entity_id") or "").strip()
        if str(meta.get("entity_type") or "").strip().lower() == "person" and eid and not eid.startswith("slug:"):
            ids.add(eid)
        else:
            unlinked += 1
    if len(ids) > 1:
        return len(ids)
    name = (owner_noun(subject) or (subject,))[0]
    if not unlinked or re.match(r"(?i)^(?:the|my|our|a|an)\s", name or "") or not re.match(r"^[A-Za-z][A-Za-z'’\-]*$", name or ""):
        return max(len(ids), 1)
    try:
        import person_extractor as pe

        db, opened = await pe._ensure_db(None)
        if db is None:
            return max(len(ids), 1)
        try:
            res = await pe._resolve_person(name, user_id, db)
        finally:
            if opened:
                await db.close()
        if res is not None and getattr(res, "ambiguous", False):
            return max(len(getattr(res, "matches", ()) or ()), 2)
    except Exception:  # noqa: BLE001
        pass
    return max(len(ids), 1)


class _Evidence(NamedTuple):
    """All that is known about the name of one ``strict`` correction, for one member. Read once, by ``_name_evidence``."""
    approved: tuple         # their approved, unexpired rows that name it: the only ones that can allow an edit or be edited
    others: tuple           # every other row of theirs that names it and is not forgotten (unconfirmed, disputed, superseded, expired): they
    #                         can stop an edit, never allow one
    people: Optional[dict]  # everybody on their file, id -> (name, relationship); None: the file could not be read
    complete: bool          # False when any status could not be read or filled its page: a row may be missing


def _sort_rows(rows: list, corr: Correction) -> tuple:
    """``(approved, others, complete)`` of ``_Evidence`` from all the member's ``rows``. The page limit FIRST: when any status filled its page
    no text is looked at. Run in a WORKER THREAD, never on the event loop (a member may have thousands of rows). Pure."""
    from collections import Counter

    from memory_service import _memory_expired

    statuses = [str((r.metadata or {}).get("status") or "") for r in rows]
    if max(Counter(statuses).values(), default=0) >= SCAN_LIMIT:
        return (), (), False
    name = _strict_name(corr)
    res = (_subject_re(name), _subject_re(corr.subject))
    approved, others = [], []
    for row, status in zip(rows, statuses):
        text, meta = row.text or "", row.metadata or {}
        if name.lower() in text.lower() or any(x.search(text) for x in res) or _pending_for(row, name):
            live = status == "approved" and not (meta.get("expires_at") and _memory_expired(meta["expires_at"]))
            (approved if live else others).append(row)
    return tuple(approved), tuple(others), True


async def _name_evidence(svc, user_id: str, corr: Correction) -> _Evidence:
    """The ONLY reads behind the decision about a ``strict`` correction (#3166), made before it is taken and whatever it turns on. The rows come
    from the forget's truth floor (``forget_topic._floor_rows``: every status a forget reaches, owner-only in the query, so another member's
    row is never fetched; it raises when one cannot be read or an older row without an owner could be missed). The rows are gone through in
    a worker thread (``_sort_rows``), as they are again when it is decided (``apply``). Never raises."""
    approved, others, complete = (), (), False
    try:
        from forget_topic import _floor_rows

        approved, others, complete = await asyncio.to_thread(_sort_rows, await _floor_rows(svc, user_id), corr)
    except Exception:  # noqa: BLE001 - rows that could not be read are not "no such row"
        approved, others, complete = (), (), False
    people = None
    try:
        import people_graph
        import person_extractor as pe

        db, opened = await pe._ensure_db(None)
        if db is not None:
            try:
                people = await people_graph.people_on_file(db, user_id)
            finally:
                if opened:
                    await db.close()
    except Exception:  # noqa: BLE001 - never "nobody else" on a read that failed
        people = None
    return _Evidence(approved, others, people, complete)


def _strict_decision(corr: Correction, ev: _Evidence) -> tuple:
    """``([(row, new text)], "")`` when a ``strict`` correction (#3166) may edit those rows, else ``(rows, code of STRICT_STOPS)``. Decided from
    ``ev`` alone, in this order, the same for every kind of row:

    1. Every row must have been read, else "scan_incomplete". A row says the old value the same way (``_strict_row``), at most ``MAX_ROWS``.
    2. The rows to edit are ONE FACT: what they say after the value is the same words, or nothing ("User's grandad Kevin sells beetroot at
       the market" and "Kevin: sells beetroot"; not "... to the school" beside "... at the market"): else "too_many".
    3. The name has ONE relation in all the rows and the correction, none that cannot be read, and no row gives it to somebody else
       ("Quenda's uncle Kevin"): else "two_relations". Read by ``_stop_kin``; what counts FOR an edit is read by ``_allow_kin`` alone.
    4. The people on file ("graph_unreadable" when unread). More than one carries the name: no edit. One, whose relationship on file is not
       the one the correction or ANY row gives: "relation_unproven". Every comparison of relations is ``_same_relation``, whole phrases.
    5. A correction that gives a relation the row to edit does not ("my workmate Kevin" may not be the row's Kevin): one of their approved
       rows says exactly that relation. Else "person_on_file" when one person of the name is filed, "relation_unproven" when nobody is.
    6. No row that names it is linked to somebody else, to be edited or not (``_link_stop``): else "linked_elsewhere".
    7. No row of any status gives the name a longer form (``_longer_name``: "Kevin Moss likes tea", "kevin moss sells tea"), and no other sign of two people: a short
       name two people's names begin with, two ages (approved rows only: an age that was corrected is history): else "two_people".

    THE PEOPLE FILE NEVER COUNTS FOR AN EDIT, a row's link to it included. It stops one only where it conflicts: more than one person of the
    name, a relation on file that differs from one said or stored, a longer name linked to an own row ("person_on_file"), a link to somebody
    else. With no conflict the member's own rows decide exactly as if nobody were on file: "Kevin sells pumpkins, not beetroot" edits "Kevin
    sells beetroot" with one Kevin filed or none.

    Pure: no read here, or in anything it calls."""
    name = _strict_name(corr)
    hits, why = [], "no_row"
    for r in ev.approved:
        new_text, missed = _strict_row(r.text or "", corr)
        if new_text and new_text != r.text:
            hits.append((r, new_text))
        else:
            why = max(why, missed or "no_row", key=_ROW_STOPS.index)
    if not ev.complete:
        return hits, "scan_incomplete"
    if not 0 < len(hits) <= MAX_ROWS:
        return hits, "too_many" if hits else why
    if len({t for r, new in hits if (t := _tail_after_swap(r.text or "", new))}) > 1:
        return hits, "too_many"
    every = ev.approved + ev.others
    kins = sorted({k for r in every for k in _stop_kin(r.text or "", name)} | ({corr.kin} if corr.kin else set()))
    if any(not _same_relation(kins[0], k) for k in kins):         # itself included: ``_UNREAD`` is the same as nothing
        return hits, "two_relations"
    if ev.people is None:
        return hits, "graph_unreadable"
    from people_graph import match_tier, name_tokens

    carriers = [(n, role) for n, role in ev.people.values() if set(name_tokens(name)) <= set(name_tokens(n))]
    roles = [role for _n, role in carriers]
    opened = [_allow_kin(r.text or "", name) for r, _new in hits]
    unsaid = bool(corr.kin) and None in opened
    slot = any(_in_open_slot(r.text or "", name) for r, _new in hits)
    if len(roles) > 1:
        return hits, "unknown_person" if slot else "relation_unproven" if unsaid else "namesake"
    filed = roles[0].strip() if roles else ""
    if filed and any(not _same_relation(k, filed) for k in kins):
        return hits, "relation_unproven"
    on_file = {pid: n for pid, (n, _role) in ev.people.items()}
    if unsaid and not any(_same_relation(corr.kin, _allow_kin(r.text or "", name)) for r in ev.approved):
        return hits, "person_on_file" if roles else "relation_unproven"
    if _link_stop(list(every), name, on_file):
        return hits, "linked_elsewhere"
    if _link_stop(list(every), name, on_file, whole=True):
        return hits, "person_on_file"
    if len(hits) > 1 and len(match_tier(name, [n for n, _role in ev.people.values()])[1]) > 1:
        return hits, "two_people"
    edited = {r.id for r, _new in hits}
    if any(_longer_name(r.text or "", name, r.id in edited) for r in every):
        return hits, "two_people"
    plain, linked = _split_linked([r for r in ev.approved if _about(corr, r.text or "")])
    if max(len(linked), _plain_subjects(plain + list(linked.values()), name)) > 1:
        return hits, "two_people"
    return hits, ""


def _strict_name(corr: Correction) -> str:
    """The name a correction is about: "Rolf" of "Rolf's ute". Pure."""
    return (owner_noun(corr.subject) or (corr.subject,))[0]


def _about(corr: Correction, text: str) -> bool:
    """Does a row name the correction's subject, or its exact OWNER whatever the row is about? "Carlos is 22" means Carlos exists, so "carlos
    swimming" is never Carlo's. Pure."""
    on = owner_noun(corr.subject)
    return bool(_subject_re(corr.subject, False).search(text)
                or (on and re.search(rf"(?<![A-Za-z0-9'’-]){re.escape(on[0])}(?![A-Za-z0-9-])", text, re.IGNORECASE)))


def _split_linked(rows: list) -> tuple:
    """``(texts of rows linked to nobody, {person id: text})``: one row per linked person, two rows of ONE person are not two. Pure."""
    plain, linked = [], {}
    for r in rows:
        meta = getattr(r, "metadata", None) or {}
        eid = str(meta.get("entity_id") or "").strip()
        if str(meta.get("entity_type") or "").strip().lower() == "person" and eid and not eid.startswith("slug:"):
            linked.setdefault(eid, r.text or "")
        else:
            plain.append(r.text or "")
    return plain, linked


def _queued_at(user_id: str) -> float:
    """``time.monotonic()`` when this correction's work was QUEUED (as ``_registry_snapshot``); now for a direct call. Never raises."""
    try:
        import user_erase_gate

        queued = user_erase_gate.scheduled_snapshot(user_id)
        if queued is not None and queued[1] is not None:
            return queued[1]
    except Exception:  # noqa: BLE001
        pass
    return time.monotonic()


def _registry_snapshot(user_id: str) -> tuple:
    """``(partial_at, scheduled_at)`` for the shadow registry record: the erase epochs as of when this correction's work was QUEUED.

    Inside a post-turn task (``user_erase_gate.scheduled_at_call`` on the chat / voice / legacy hooks) that is the hook's snapshot,
    taken when the turn queued it: a member erase that ran to completion before this task reached ``apply`` has moved the generation
    past it, so ``record`` drops. A partial erase (topic / turn / rows / entity) that started or ended since then makes ``partial_at``
    ``-1``, which no epoch equals. A direct call (no such task) snapshots now, as before. Never raises."""
    try:
        import memory_value_registry as reg
        import user_erase_gate

        uid = (user_id or "").strip().lower()
        queued = user_erase_gate.scheduled_snapshot(user_id)
        if queued is None:
            return reg.partial_epoch(uid), user_erase_gate.generation(uid)
        gen, at = queued
        part = -1 if at is not None and reg.partial_bumped_since(uid, at) else reg.partial_epoch(uid)
        return part, gen
    except Exception:  # noqa: BLE001
        return None, None


_PLAIN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z'’\-]{0,24}(?: [A-Za-z][A-Za-z'’\-]{0,24})?$")


def _age_norm(value: Optional[str]) -> Optional[dict]:
    """``{"v": x}`` (the ``memory_claims`` age shape) for an AGE value ("8", "eight", "7 and a half", "9 years old"), else None (a date, an amount, a word). Pure."""
    t = re.sub(r"(?i)\s*(?:years?[ -]old|yrs?\s+old|yo)\s*$", "", (value or "").strip())
    x = value_of(t) if t else None
    return {"v": x} if x is not None else None


async def _shadow_record(user_id: str, user_message: str, corr: "Correction", displaced: list, row_ids,
                         partial_at: Optional[int] = None, scheduled_at: Optional[int] = None) -> None:
    """``ZOE_MEMORY_SUPERSEDED_REGISTRY`` shadow: record this correction in the durable registry BESIDE ``_remember`` (which keeps
    deciding). v1 records only what it can normalise without words: an AGE of a plain name that resolves to exactly ONE person of
    the member by an exact (folded) name match - never a prefix or token match (the Ana / Ana-Lise class), never a relation, label
    or lazily typed possessive. Anything else is counted, not recorded. Flag off: returns before any read. Never raises."""
    try:
        import memory_value_registry as reg

        if not reg.recording():
            return
        subject = (corr.subject or "").strip()
        if (not _PLAIN_NAME_RE.match(subject) or _not_a_subject(subject) or owner_noun(subject)
                or re.match(r"(?i)^(?:the|my|our)\s", subject)):
            reg.COUNTS["unrecorded_subject"] += 1
            return
        new = _age_norm(corr.new)
        olds = [_age_norm(v) for v in ([corr.old] if corr.old is not None else [d for d in displaced if d])]
        if new is None or any(o is None for o in olds):
            reg.COUNTS["unrecorded_value"] += 1
            return
        import hashlib
        import time

        import db_compat
        from people_graph import resolve_person

        uid = user_id.strip().lower()
        async with db_compat.get_compat_db() as db:
            res = await resolve_person(db, uid, subject, allow_prefix=False)
        if res.status != "unique" or res.tier != "exact" or not res.person_id:
            reg.COUNTS["unrecorded_unresolved"] += 1
            return
        said_at = time.time()
        turn = turn_id_of(uid, user_message)
        claim = "vc-" + hashlib.sha256(f"{uid}|{turn}|{said_at!r}".encode("utf-8")).hexdigest()[:16]
        await reg.record(uid, res.person_id, "age", superseded=olds, asserted=new, said_at=said_at, by_claim=claim,
                         source_turn_id=turn, row_ids=[i for i in row_ids if i], partial_at=partial_at, scheduled_at=scheduled_at)
    except Exception as exc:  # noqa: BLE001 - shadow bookkeeping never touches the correction
        logger.debug("value_correction: shadow registry skipped (%s)", type(exc).__name__)


_NOT_SURNAME = frozenset({
    "is", "was", "are", "were", "am", "be", "been", "has", "had", "have", "does", "did", "do", "will", "would", "can", "could",
    "and", "or", "but", "not", "also", "then", "than", "who", "whose", "which", "that", "this", "with", "for", "from", "the", "a", "an",
    "of", "on", "at", "in", "by", "to", "as", "so", "if", "my", "our", "her", "his", "their", "its", "now", "just", "still", "really",
    "actually", "likes", "loves", "hates", "wants", "needs", "goes", "plays", "swims", "lives", "works", "turns", "turned", "aged",
    "born", "years", "year", "old", "yo", "birthday", "age", "mum", "mom", "dad"}) | _DAY_NAMES | frozenset(_MONTHS)


def _surname_after(tail: str) -> Optional[str]:
    """A possible SURNAME: the word straight after a first name, folded (``people_graph.fold_name``: case, accents, hyphen). Name-like
    = not a function word / day / month / known verb (``_NOT_SURNAME``), not an -ing/-ed form, and either Title-cased in the row
    or (rows are often lower-case voice text) lower-case but followed by "is/was/turned/aged", a comma, colon, bracket or the end -
    the position a surname sits in ("quorbel tandry is 41"), not an object ("quorbel likes tea"). An unknown word in that position
    counts as a surname: it only matters when a SECOND, different one exists, and then asking beats a wrong silent edit."""
    m = re.match(r"\s+([A-Za-z][A-Za-z'’\-]{1,24})(?![A-Za-z'’\-])", tail)
    if not m:
        return None
    w = m.group(1)
    try:
        from people_graph import fold_name

        f = fold_name(w)
    except Exception:  # noqa: BLE001
        f = w.lower()
    if not f or f in _NOT_SURNAME or re.search(r"(?:ing|ed)$", f):
        return None
    rest = tail[m.end():]
    if w[:1].isupper() or re.match(r"\s*(?:$|[,:(;.])|\s+(?:is|was|turned|aged|turns)\b", rest, re.IGNORECASE):
        return f
    return None


def _longer_name(text: str, name: str, edited: bool) -> bool:
    """STOP-reader: does a row give ``name`` a longer form, a sign of a second person? Read from capitals alone, no list of words. The name is
    capitalised, as the writers store it: a capitalised word directly after it ("Kevin Moss likes tea"; not after punctuation). A lower-case
    word there is no surname ("Kevin repairs clocks", and "Kevin moss sells tea"). The name is in lower case: the row was never normalised and
    cannot tell a surname from a verb, so any word directly after it counts ("kevin moss sells tea", "kevin likes tea"). ``edited``: the first
    mention is left out, the row test has read every word between it and the old value. Pure."""
    for m in list(_subject_re(name).finditer(text or ""))[1 if edited else 0:]:
        after = re.match(r"\s+([^\W\d_])", text[m.end():])
        if after and (after.group(1).isupper() or not m.group(0)[:1].isupper()):
            return True
    return False


def _plain_subjects(texts: list, subject: str) -> int:
    """How many DISTINCT people the rows given (the member's PLAIN rows plus one row per linked person) that name ``subject`` show, from
    positive evidence only. KNOWN OVER-ABSTAIN: two stale values about the SAME person ("is 40", "is 41") read as two people - asking is
    the safe side, and nothing is written. Two rows are two people only when they carry different relations ("my sister Quorbel" / "my aunt Quorbel"), different
    surnames, or different current ages for the same name; rows that merely differ in wording, or that carry no such cue, are
    one person (never a false ambiguity). A subject that is not a bare first name ("my son", "the dentist") is 1. Pure."""
    name = (owner_noun(subject) or (subject,))[0]
    if re.match(r"(?i)^(?:the|my|our|a|an)\s", name or "") or not re.match(r"^[A-Za-z][A-Za-z'’\-]*$", name or ""):
        return 1
    rels, surnames, ages = set(), set(), set()
    for t in texts:
        sm = _subject_re(subject).search(t or "")
        if not sm:
            continue
        head, tail = t[:sm.start()], t[sm.end():]
        m = re.search(rf"(?:my|our|user['’]s)\s+({_REL})\s+$", head, re.IGNORECASE) or re.match(
            rf"\s*[(,]?\s*(?:is\s+)?(?:(?:my|our|user['’]s)\s+)?({_REL})\b", tail, re.IGNORECASE)
        if m:
            rels.add(m.group(1).lower())
        sn = _surname_after(tail)
        if sn:
            surnames.add(sn)
        am = _age_matches(tail)
        if am and _row_value(am[0]) is not None:
            ages.add(_row_value(am[0]))
    return max(len(rels), len(surnames), len(ages), 1)


def _forget_ran(user_id: str, snap: tuple, since: float) -> bool:
    """Read LIVE, at the moment of the write: has any forget of the member cleared this memory since ``since``, or moved an erase epoch past
    ``snap`` (``_registry_snapshot``), or is a whole-member erase running? ``snap`` is never compared with a second snapshot: inside a
    post-turn task both hold the value captured when it was queued. Sync, as every clear is: a forget that has not cleared yet clears what
    is written after this answer. Cannot tell = yes (the cost is one possible stale near-duplicate)."""
    try:
        import memory_value_registry as reg

        uid = _uid(user_id)
        part, gen = snap
        return (part is None or gen is None or _CLEARED.get(uid, float("-inf")) >= since or reg.partial_epoch(uid) != part
                or reg._member_erased_since(uid, gen))
    except Exception:  # noqa: BLE001
        return True


def _strict_done(user_id: str, session_id: Optional[str], corr: Correction, user_message: str, earlier: Optional[list]) -> None:
    """What a #3166 (``strict``) correction leaves behind once an edit has gone through, and never before: main's shapes' own side
    effects, each about this person's this phrase only. No registry record: that holds ages, and these are never one. Never awaits."""
    import correction_marker
    from correction_apply import note_correction

    _remember(user_id, corr, user_message)
    if earlier is not None:         # a digest of an earlier turn still in flight stores the new value, not the old one again
        note_correction(user_id, session_id, corr.new, corr.old, user_message, earlier, fix=lambda fact: rewrite(fact, corr))
    if owner_noun(corr.subject) and corr.lead == _lead_key(["is"]):         # the one phrase an older shape's marker can be about too
        correction_marker.retire_subject(user_id, (correction_marker.subject_key(corr.subject),))


async def _plain_hits(svc, user_id: str, corr: Correction) -> Optional[list]:
    """The rows an older-shape correction ("Kevin is 76, not 78") rewrites, as ``[(row, new text)]``; None when they may belong to two people."""
    uid = user_id.strip().lower()
    own = []
    for r in await svc.list_by_status(user_id=user_id, status="approved", limit=SCAN_LIMIT):
        meta = r.metadata or {}
        if str(meta.get("user_id") or meta.get("wing") or "").strip().lower() == uid:
            own.append(r)
    about = [r for r in own if _about(corr, r.text or "")]
    plain_texts, linked_first = _split_linked(about)
    hits = [(r, t) for r in own if (t := rewrite(r.text or "", corr)) and t != r.text]
    if not hits and may_shorten(corr, bool(about)):
        # the memory rows alone cannot say whether the typed name is a real person: Carlos may be in the people graph with no row naming him
        # yet. Ask the SAME resolver apply_person_fact uses; only a positive "no such person" lets the shortening through.
        if await person_status((owner_noun(corr.subject) or (corr.subject,))[0], user_id) == "none":
            # nobody has a row under the name exactly as typed: "kais 21 not 22" is Kai's (the apostrophe was not typed). Never the
            # other way round - "Carlos" does not rewrite Carlo's row while a Carlos row exists, nor when Carlos is the typed name.
            hits = [(r, t) for r in own if (t := rewrite(r.text or "", corr, lazy_s=True)) and t != r.text]
    if len(hits) > 1:
        people = await _distinct_people([r for r, _t in hits], corr.subject, user_id)
        if people > 1:
            # the rows belong to MORE THAN ONE person who answers to this name (golden C27: two people with one name, both
            # rewritten): nothing is rewritten, the correction stays as said
            logger.info("VALUE_CORRECTION_AMBIGUOUS_SUBJECT user=%s rows=%d people=%d", user_id, len(hits), people)
            return None
    if hits:
        # ONE matching row is not proof of one person: two same-name people may exist only as plain rows, and the old value
        # ("45 not 41") then points at just one of them. Positive evidence of two (different relation / surname / current age)
        # abstains even when the old value matches a single row: the value may be the speaker's slip about the OTHER person.
        # linked people and plain rows are counted TOGETHER (one linked person + one plain row with a different cue = two)
        plain = max(len(linked_first), _plain_subjects(plain_texts + list(linked_first.values()), corr.subject))
        if plain > 1:
            logger.info("VALUE_CORRECTION_AMBIGUOUS_SUBJECT user=%s rows=%d people=%d", user_id, len(hits), plain)
            return None
    return hits


async def apply(user_message: str, user_id: str, session_id: Optional[str], *, svc=None,
                speaker_verified: Optional[bool] = None, acting: "Optional[memory_actor.Acting]" = None, own: Optional[str] = None) -> int:
    """Supersede the member's stored rows the correction in ``user_message`` is about. Returns the rows rewritten (0 = nothing
    changed). An unverified speaker, an unidentified member or an opted-out member changes nothing. Never raises.

    ``acting``: the snapshot of the request when its entry point took one (the teach lane); the post-turn background task
    passes none and gets one built here, first, as its own request.

    ``own``: the member's own words of the turn (see ``read``); without them the #3166 shapes are not read."""
    if acting is None:
        acting = memory_actor.member(user_id)
    corr = read(user_message, own)
    if speaker_verified is False:
        return _strict_stop(user_id, "unverified") if corr is not None and corr.strict else 0
    if corr is None:
        if own is not None and read(user_message, user_message) is not None:
            return _strict_stop(user_id, "not_own_words")
        return 0
    _reg_snap = _registry_snapshot(user_id)       # before the rows are read: an erase from here on drops the shadow record
    _since = _queued_at(user_id)
    done = 0
    try:
        from correction_apply import SOURCE, _is_unidentified, note_correction

        if _is_unidentified(user_id):
            return _strict_stop(user_id, "unidentified") if corr.strict else 0
        try:
            import user_prefs

            if await user_prefs.is_memory_opted_out(user_id):
                return _strict_stop(user_id, "opted_out") if corr.strict else 0
        except Exception:  # noqa: BLE001
            pass
        if svc is None:
            from memory_service import get_memory_service

            svc = get_memory_service()
        if corr.strict:
            hits, why = await asyncio.to_thread(_strict_decision, corr, await _name_evidence(svc, user_id, corr))
            if why:         # nothing is changed, registered or remembered
                return _strict_stop(user_id, why, len(hits))
        else:
            hits = await _plain_hits(svc, user_id, corr)
            if hits is None:
                return 0
        if not corr.strict and corr.old is not None and session_id and not _is_unidentified(user_id):
            # the misheard / misspoken fact may not be stored yet (the post-turn digest of an earlier turn lands minutes later):
            # that digest rewrites the old value before it writes (correction_apply.correct_fact)
            try:
                from memory_extractor import _load_recent_user_messages

                earlier = await _load_recent_user_messages(user_id, session_id, user_message)
                # ... and a value a new shape (#3166) put in is followed through this one: the same phrase, matched as those are
                as_new = corr._replace(strict=True, lead=_said_lead(corr, user_message))
                note_correction(user_id, session_id, corr.new, corr.old, user_message, list(earlier or []),
                                link=lambda fact: rewrite(fact, as_new))
            except Exception:  # noqa: BLE001
                pass
        # Remembered whether or not a row was rewritten: the corrected-away fact may still be waiting in an earlier session's idle
        # pass (stated 15 s before the correction, filed minutes after it), and that pass must not store the old value. A
        # RESTATEMENT with no old value ("book club moved to the 19th") is remembered with the value it DISPLACED from each row it
        # rewrites (QA round 9 review: a late idle pass re-filed the 12th); with nothing rewritten, as a restatement of the subject
        # (any OTHER value of it, mined from turns older than this, is stale).
        displaced = ([_displaced_value(r.text or "", t, corr) for r, t in hits]
                     if corr.old is None and 0 < len(hits) <= MAX_ROWS else [])
        # A #3166 shape is remembered below, once an edit has gone through: a refused one must not look as if it had.
        for old in ([d for d in displaced if d] or [None]) if not corr.strict else ():
            _remember(user_id, corr._replace(old=old) if old else corr, user_message)
        if not hits or len(hits) > MAX_ROWS:
            await _shadow_record(user_id, user_message, corr, displaced, (), *_reg_snap)
            return 0
        excerpt = " ".join(user_message.split())
        earlier = None
        if corr.strict and session_id:
            try:        # read before the edit, so that nothing is awaited between a successful edit and its note
                from memory_extractor import _load_recent_user_messages

                earlier = list(await _load_recent_user_messages(user_id, session_id, user_message) or [])
            except Exception:  # noqa: BLE001
                pass
        tied = [r.id for r, _t in hits]
        for r, new_text in hits:
            ref = await svc.review(
                r.id, decision="edit", edits=new_text, actor=SOURCE, note="spoken value correction (durable supersede)",
                source_excerpt=excerpt, anchor_text=excerpt, session_id=session_id,
                **({} if speaker_verified is None else {"speaker_verified": speaker_verified}), acting=acting)
            if ref is not None:
                if corr.strict and not done and not _forget_ran(user_id, _reg_snap, _since):      # nothing awaited from here to its last write
                    _strict_done(user_id, session_id, corr, user_message, earlier)
                done += 1
                tied.append(getattr(ref, "id", None))
        if not corr.strict:         # a count ("six alpacas") is no age: the registry's one kind is not this
            await _shadow_record(user_id, user_message, corr, displaced, tied, *_reg_snap)
        if done:
            logger.info("VALUE_CORRECTION_APPLIED user=%s rows=%d", user_id, done)
        elif corr.strict:
            return _strict_stop(user_id, "refused", len(hits))      # the store took none of them (gone, forgotten, not this member's)
        return done
    except Exception as exc:  # noqa: BLE001 - a correction never breaks the turn
        logger.warning("value_correction failed user=%s: %s", user_id, type(exc).__name__)
        return _strict_stop(user_id, "error") if corr.strict and not done else 0
