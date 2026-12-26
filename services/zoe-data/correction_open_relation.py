"""correction_open_relation - a spoken correction also reaches a row that opens on a relation no list holds (#3166).

"correction: Kevin sells pumpkins, not beetroot" is ``value_correction.apply``'s: it edits "Kevin: sells beetroot" and "User's nephew Kevin
sells beetroot", and cannot match "User's grandad Kevin sells beetroot", because "grandad" is on no list. This module is that one row and
nothing else.

THE SCOPE. ``value_correction`` is not changed and not asked twice: ``apply`` here calls it, with the turn as it came, and whatever it can
match is its decision - every edit, every stop, every side effect. A CANDIDATE here is a live approved row that ``value_correction.rewrite``
cannot match and that opens "User's <ONE word on no list> <Name>" (``_candidate``). A correction that itself names such a relation ("my grandad
Kevin sells ...") is not read there at all; here it reaches candidates only.

* The relation is an OPEN SLOT: any one lower-case word that is not in ``NOT_A_RELATION`` (a closed list missed "grandad" twice).
* So a candidate is edited only when nothing the member has speaks against it: ``_name_evidence`` reads once, ``_decision`` is pure.
* The two decisions are independent. "Kevin: sells beetroot" may be edited by the one while the other leaves "User's grandad Kevin sells
  beetroot" as it was.
* A candidate that is left alone in a turn where ``value_correction`` changed nothing either logs ``VALUE_CORRECTION_STRICT_STOP user= rows=
  why=<code of STOPS>``: codes and counts, never words. Every other turn is silent here: with no candidate the turn is ``value_correction``'s.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import re
from typing import NamedTuple, Optional

import memory_actor
import value_correction as vc
from value_correction import MAX_ROWS, MAX_WORDS, SCAN_LIMIT, Correction, _subject_re, _TOKEN_RE

logger = logging.getLogger(__name__)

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

#: what may follow the old value in a row; anything else makes it part of a longer thing ("the accordion teacher", "beetroot and goats")
_AFTER_VALUE = vc._AFTER_VALUE - {"and"}
#: the words that may follow the counted (or owned) noun, also after a comma. A comma alone does not end it: "eight alpacas and goats",
#: ", goats and sheep", "' owners", "farms" all count something else
_AFTER_NOUN = r"at|in|on|for|with|from|near|by|to|of\s+the"
#: punctuation that ends a value: never inside a number or a word ("8.5", "8,500", "8:30", "beetroot.com"), and a dash is no range ("8 - 10")
_END_MARK = r"[.;:!?)](?![^\W_]|_)|(?:-(?=\s)|[–—])(?!\s*\d)"
_NOUN_ENDS_RE = re.compile(rf"\s*(?:$|{_END_MARK})|\s*,?\s+(?:{_AFTER_NOUN})(?![\w'’\-])", re.IGNORECASE)
_VALUE_ENDS_RE = re.compile(rf"\s*(?:$|{_END_MARK}|,(?![^\W_]|_))|\s+(?:{'|'.join(sorted(_AFTER_VALUE))})(?![\w'’\-])", re.IGNORECASE)

#: the open relation slot of a row: its own opening, ONE word, straight before the name ("User's grandad Kevin ...")
_ROW_SLOT_RE = re.compile(rf"^\s*(?i:the\s+)?(?i:user['’]?s)\s+(?P<kin>{_KIN_WORD})\s+$")
#: a possessive before a name, wherever it stands: the member's own ("User's", "my") or somebody else's ("Quenda's", "her"), and the same after
#: it ("Kevin is the user's ...", "Kevin, my ..."). Read ONLY to stop an edit (``_stop_kin``)
_POSSESSIVE_RE = re.compile(r"(?i)(?<![\w'’-])(?:(?P<own>user['’]?s|my|our)|[\w-]+['’]s|[\w-]+s['’]|his|her|their|your|its)(?![\w'’-])")
_AFTER_NAME_RE = re.compile(r"(?i)(?:\s+(?:is|was)|\s*[,(:\-–—])\s*(?:the\s+)?(?:user['’]?s|my|our)\s+(?P<words>[^.,;:()!?]*)")
_UNREAD = "?"       # a relation is said and cannot be read: it is the same as nothing (``_same_relation``)
#: a row that only says who the person is, all of it: "User's grandad is named Kevin", "User's grandad's name is Kevin" (the regex miner's form)
_INTRO_RE = re.compile(r"(?i)^\s*(?:the\s+)?user['’]?s\s+(?P<words>[^\W\d_]+(?:[\s-]+[^\W\d_]+)*?)(?:\s+is\s+(?:named|called)|['’]s\s+name\s+is)\s+$")


#: the words that end "the user's <relation>" after a name ("Kevin is the user's grandad who / from / is ..."). Not "and" / "or" ("the user's ex and
#: boss") and not "of" ("friend of my uncle"): what follows those may be part of who he is
_PHRASE_ENDS = (frozenset(w for kind in ("conjunction", "preposition", "auxiliary", "adverb") for w in NOT_A_RELATION_BY_CLASS[kind])
                | {"who", "whom", "whose", "which", "that"}) - {"and", "or", "nor", "of", "plus"}


def _phrase(words: str) -> Optional[list]:
    """The relation at the start of ``words`` ("best friend from work" -> best, friend), to the END of the phrase: the end of the text or a word of
    ``_PHRASE_ENDS``. None when it cannot be read whole: a possessive, "and" / "of", or anything but spaces between the words. It is never
    cut at its first relation word: "ex wife's brother" is no "ex". Pure."""
    out: list = []
    for part in words.lower().split():
        if part in _PHRASE_ENDS:
            break
        if not re.fullmatch(_KIN_WORD, part) or part in ("and", "or", "nor", "of", "plus"):
            return None
        out.append(part)
    return out


def _open_kin(word: str) -> Optional[str]:
    """``word`` when it can stand in the open relation slot: in lower case (a capital may start a name), not one of ``NOT_A_RELATION``. Pure."""
    return word if word == word.lower() and word not in NOT_A_RELATION else None


def _same_relation(a: str, b: str) -> bool:
    """Are two relations the SAME, each read whole: "ex-wife" is "Ex wife", never "wife"; "best friend" is not "friend". Case and hyphens
    only. The ONE comparison of relations here: there is no second, looser one that drops a describing word. Pure."""
    a, b = (re.sub(r"[\s\-‐‑–]+", " ", x or "").strip().casefold() for x in (a, b))
    return a == b and a not in ("", _UNREAD)


def _stop_kin(row_text: str, name: str) -> set:
    """Every relation a row MAY give ``name``, as a WHOLE phrase, read widely because each can only stop an edit (two that are not the same do,
    ``_same_relation``). All the words between a possessive and the name, however many ("User's very old workmate Kevin" -> "very old
    workmate"); after the name, the words to the end of the phrase (``_phrase``: "Kevin is the user's best friend"). A row that only says
    who he is gives exactly that relation (``_INTRO_RE``). Somebody else's possessive ("Quenda's uncle Kevin", "Kevin is the user's nephew's
    boss"), or only describing words ("User's old Kevin"), is ``_UNREAD``. So "User's sister knows Kevin" and "User's dear grandad Kevin" beside
    "User's grandad Kevin" stop too: a miss, never a wrong edit. Pure."""
    text, out = row_text or "", set()

    def said(words: list, own: bool = True) -> str:
        return " ".join(words) if own and any(w not in NOT_A_RELATION for w in words) else _UNREAD

    for m in _subject_re(name).finditer(text):
        intro = _INTRO_RE.match(text[:m.start()])
        if intro and re.match(r"\s*[.!]?\s*$", text[m.end():]):
            out.add(said(intro.group("words").lower().split()))
            continue
        before = list(_POSSESSIVE_RE.finditer(text, 0, m.start()))
        if before:
            words = re.findall(r"[^\W_]+(?:-[^\W_]+)*", text[before[-1].end():m.start()].lower())
            if words or not before[-1].group("own"):
                out.add(said(words, bool(before[-1].group("own"))))
        after = _AFTER_NAME_RE.match(text, m.end())
        if after:
            out.add(said(_phrase(after.group("words")) or []))
    return out


def _slot(row_text: str, name: str) -> Optional[str]:
    """The relation of a row that opens "User's <ONE word on no list> <name>", else None: "User's grandad Kevin ..." -> "grandad". A word the lists
    of ``value_correction`` hold ("nephew") is never one: that row is its own. Pure."""
    m = _subject_re(name).search(row_text or "")
    got = _ROW_SLOT_RE.match(row_text[:m.start()]) if m else None
    return _open_kin(got.group("kin")) if got and vc._row_kin(row_text, name) is None else None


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


#: why no candidate was edited. A closed set
STOPS = frozenset(("too_many", "two_relations", "unknown_person", "relation_unproven", "person_on_file", "linked_elsewhere", "graph_unreadable", "two_people",
                   "refused", "error"))


def _log_stop(user_id: str, why: str, rows: int = 0) -> None:
    """The line of a correction that left its candidates alone: a code of ``STOPS`` and a count, never a name, a value or a row."""
    logger.info("VALUE_CORRECTION_STRICT_STOP user=%s rows=%d why=%s", user_id, rows, why if why in STOPS else "error")


def _ends(rest: str, noun: bool = False) -> bool:
    """Does the old value (or, with ``noun``, the thing counted or owned) END where ``rest`` starts? The one test of that: the end of the row, a
    closing mark (``_END_MARK``; for a value a comma too), or a space and one of a closed list of words. Anything else ("beetroot seedlings",
    "beetroot/seedlings", "beetroot&goats", "beetroot-based") goes on with the thing. Pure."""
    return bool((_NOUN_ENDS_RE if noun else _VALUE_ENDS_RE).match(rest))


def _row_test(text: str, corr: Correction) -> Optional[str]:
    """The row with the new value, or None: the row test. "Rolf's ute is purple" is tried on a row about "Rolf's ute", then on one that says
    Rolf HAS a ute now ("Rolf drives a turquoise ute"). Pure."""
    if not corr.lead or not corr.old:
        return None
    out = _swap_in_row(text, corr, corr.subject, corr.noun, {corr.lead})
    on = vc.owner_noun(corr.subject)
    if out is None and on and corr.lead == ("present", "is"):
        out = _swap_in_row(text, corr, on[0], on[1], {vc._lead_key([w]) for w in vc._POSSESSION})
    return None if out is not None and vc.drops_value(text, out) else out


def _swap_in_row(text: str, corr: Correction, name: str, noun: Optional[str], leads: set) -> Optional[str]:
    """The row must OPEN on ``name`` (after a relation, the same one when the correction names one), say one of ``leads``
    (verb phrase and time, ``_lead_key``) and nothing else before the old value, hold no negation, hold the old value once and end the
    thing there (with ``noun``: that noun follows): "Lumessa dropped the accordion", "Lumessa's son is learning the accordion" and
    "Lumessa is learning the accordion teacher's name" are other facts. The new text, or None. Pure."""
    sm = _subject_re(name).search(text)
    if not sm:
        return None
    head, tail = text[:sm.start()], text[sm.end():]
    old_n = vc.number_of(corr.old)
    old_words = [w.lower() for w in corr.old.split()]
    toks = list(_TOKEN_RE.finditer(tail))
    low = [t.group(0).lower().replace("’", "'") for t in toks]
    k = len(old_words)
    at = [i for i in range(len(low) - k + 1)
          if (vc.number_of(low[i]) == old_n if old_n is not None else low[i:i + k] == old_words)]
    if not at:
        return None
    kin = _slot(text, name)
    if kin is None and (listed := vc._row_kin(text, name)) and vc._ROW_KIN_RE.match(head):
        kin = listed
    if head.strip() and not kin:
        return None
    if corr.kin and kin and not _same_relation(corr.kin, kin):
        return None
    if any(w in ("not", "no", "never", "without", "anymore") or w.endswith("n't") for w in low):
        return None
    if len(at) != 1 or re.search(rf"(?<![A-Za-z0-9'’]){re.escape(corr.new)}(?![A-Za-z0-9'’])", text, re.IGNORECASE):
        return None
    i, after = at[0], low[at[0] + k:]
    gap = tail[:toks[i].start()]
    if re.search(r"[^A-Za-z0-9'’\-\s:]", gap) or ":" in gap.lstrip()[1:]:
        return None         # other punctuation: another clause (a compact "Name: ..." row has its colon first)
    if vc._lead_key(low[:i]) not in leads:
        return None
    end = toks[i + k - 1].end()
    if noun:
        if not after or vc._fold_noun(after[0]) != vc._fold_noun(noun):
            return None
        if after[0].endswith("'s") or not _ends(tail[toks[i + k].end():], noun=True):
            return None
    elif not _ends(tail[end:]):
        return None
    was = tail[toks[i].start():end]
    new = vc.number_like(vc.number_of(corr.new), was) if old_n is not None else corr.new[:1].upper() + corr.new[1:] if was[:1].isupper() else corr.new
    before = tail[:toks[i].start()]
    if i and low[i - 1] in ("a", "an"):     # "an electrician" -> "a plumber"
        art = "an" if new[:1].lower() in "aeiou" else "a"
        before = before[:toks[i - 1].start()] + (art.capitalize() if toks[i - 1].group(0)[:1].isupper() else art) + before[toks[i - 1].end():]
    return text[:sm.end()] + before + new + tail[end:]


class _Evidence(NamedTuple):
    """All that is known about the name of one correction, for one member. Read once, by ``_name_evidence``."""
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
    name = _name_of(corr)
    res = (_subject_re(name), _subject_re(corr.subject))
    approved, others = [], []
    for row, status in zip(rows, statuses):
        text, meta = row.text or "", row.metadata or {}
        if name.lower() in text.lower() or any(x.search(text) for x in res) or _pending_for(row, name):
            live = status == "approved" and not (meta.get("expires_at") and _memory_expired(meta["expires_at"]))
            (approved if live else others).append(row)
    return tuple(approved), tuple(others), True


async def _name_evidence(svc, user_id: str, corr: Correction) -> _Evidence:
    """The ONLY reads behind the decision, made before it is taken and whatever it turns on. The rows come
    from the forget's truth floor (``forget_topic._floor_rows``: every status a forget reaches, owner-only in the query, so another member's
    row is never fetched; it raises when one cannot be read or an older row without an owner could be missed). The rows are gone through in
    a worker thread (``_sort_rows``), as they are again when it is decided (``_plan``). Never raises."""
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


def _decision(corr: Correction, ev: _Evidence) -> tuple:
    """``([(row, new text)], "")``: the candidates to edit; ``(candidates, code of STOPS)``: they are left alone; ``([], "")``: there is none.
    Also asked about a fact that is not stored yet, beside the edited rows (``_late_fact``): never a second, looser rule.
    From ``ev`` alone:

    1. Every row must have been read, else there is none. A candidate opens on an unlisted relation (``_slot``) and passes ``_row_test``.
    2. The candidates and the rows ``value_correction`` matches are at most ``MAX_ROWS`` and ONE FACT: what they say after the value is the same
       words, or nothing ("... at the market" and "Kevin: sells beetroot"; not "... to the school"): else "too_many".
    3. The name has ONE relation in all the rows and the correction, none that cannot be read (``_stop_kin``): else "two_relations".
    4. The people on file ("graph_unreadable" when unread): more than one carries the name: "unknown_person". One, whose relationship on file is
       not that relation: "relation_unproven".
    5. No row that names it is linked to somebody else: "linked_elsewhere"; nor to one person filed under a longer name: "person_on_file".
    6. No row of any status gives the name a longer form (``_longer_name``), and no other sign of two people (two ages, of approved rows):
       else "two_people".

    The people file never counts FOR an edit; it stops one only where it conflicts. Pure: no read here, or in anything it calls."""
    name = _name_of(corr)
    hits, theirs = [], []
    for r in ev.approved:
        text = r.text or ""
        if (new_text := vc.rewrite(text, corr)) and new_text != text:
            theirs.append((r, new_text))
            continue
        new_text = _row_test(text, corr)
        if new_text and new_text != text and _slot(text, name):
            hits.append((r, new_text))
    if not hits or not ev.complete:
        return [], ""
    if len(hits + theirs) > MAX_ROWS or len({t for r, new in hits + theirs if (t := _tail_after_swap(r.text or "", new))}) > 1:
        return hits, "too_many"
    every = ev.approved + ev.others
    kins = sorted({k for r in every for k in _stop_kin(r.text or "", name)} | ({corr.kin} if corr.kin else set()))
    if any(not _same_relation(kins[0], k) for k in kins):         # itself included: ``_UNREAD`` is the same as nothing
        return hits, "two_relations"
    if ev.people is None:
        return hits, "graph_unreadable"
    from people_graph import match_tier, name_tokens

    roles = [role for n, role in ev.people.values() if set(name_tokens(name)) <= set(name_tokens(n))]
    if len(roles) > 1:
        return hits, "unknown_person"
    if roles and roles[0].strip() and any(not _same_relation(k, roles[0]) for k in kins):
        return hits, "relation_unproven"
    on_file = {pid: n for pid, (n, _role) in ev.people.items()}
    if _link_stop(list(every), name, on_file):
        return hits, "linked_elsewhere"
    if _link_stop(list(every), name, on_file, whole=True):
        return hits, "person_on_file"
    if len(hits + theirs) > 1 and len(match_tier(name, [n for n, _role in ev.people.values()])[1]) > 1:
        return hits, "two_people"
    matched = {r.id for r, _new in hits + theirs}
    if any(_longer_name(r.text or "", name, r.id in matched) for r in every):
        return hits, "two_people"
    plain, linked = _split_linked([r for r in ev.approved if _about(corr, r.text or "")])
    if max(len(linked), vc._plain_subjects(plain + list(linked.values()), name)) > 1:
        return hits, "two_people"
    return hits, ""


def _name_of(corr: Correction) -> str:
    """The name a correction is about: "Rolf" of "Rolf's ute". Pure."""
    return (vc.owner_noun(corr.subject) or (corr.subject,))[0]


def _about(corr: Correction, text: str) -> bool:
    """Does a row name the correction's subject, or its exact OWNER whatever the row is about? "Carlos is 22" means Carlos exists, so "carlos
    swimming" is never Carlo's. Pure."""
    on = vc.owner_noun(corr.subject)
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


def _read_open(own: Optional[str]) -> Optional[Correction]:
    """"<cue> my <ONE word on no list> <name> <verb phrase> NEW, not OLD", which ``value_correction`` does not read: read as the same sentence
    without the relation, with it as ``kin``. The member's OWN words only, a sentence at a time, as ``value_correction.read`` does. Pure."""
    from own_words import MASK

    parts = (own or "").split(MASK)
    for i, part in enumerate(parts):
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Za-z])", " ".join(part.split()))
        if i + 1 < len(parts) and not re.search(r"(?:[.!?]|\n)[ \t]*$", part):
            sentences.pop()                 # it runs into a removed region: how it went on is not known
        for sentence in sentences:
            cue = vc._plain_cue(sentence) if sentence and len(sentence.split()) <= MAX_WORDS else None
            kin = _VOPEN_KIN_RE.match(sentence[cue.end():].strip()) if cue else None
            if kin and _open_kin(kin.group("kin")):
                corr = vc._new_not_old(f"{sentence[:cue.end()].strip()} {sentence[cue.end():].strip()[kin.end():]}")
                if corr is not None and corr.kin is None:
                    return corr._replace(strict=True, kin=kin.group("kin").lower())
    return None


class _Plan(NamedTuple):
    """What this module will do with one turn, decided before ``value_correction`` changes a row."""
    corr: Optional[Correction] = None
    hits: tuple = ()            # the candidates, as (row, new text)
    why: str = ""               # code of STOPS: there are some, and none is edited
    mains: bool = False         # ``value_correction`` reads this correction itself


async def _plan(svc, user_message: str, user_id: str, speaker_verified: Optional[bool], own: Optional[str]) -> _Plan:
    """Read the turn, the evidence once, and decide. Writes nothing. An older shape ("Kevin is 76, not 78") has nothing here."""
    from correction_apply import _is_unidentified

    corr = vc.read(user_message, own)
    mains = corr is not None
    corr = corr or _read_open(own)
    if corr is None or not corr.strict or speaker_verified is False or _is_unidentified(user_id):
        return _Plan()
    try:
        import user_prefs

        if await user_prefs.is_memory_opted_out(user_id):
            return _Plan()
    except Exception:  # noqa: BLE001 - as value_correction: the store asks again at the write
        pass
    ev = await _name_evidence(svc, user_id, corr)
    hits, why = await asyncio.to_thread(_decision, corr, ev)
    return _Plan(corr, tuple(hits), why, mains)


#: ``(answers, asked)`` of the ``correct_fact`` below that is running, ``{(note, fact): corrected fact or None}`` and a set of the keys it lacks
_ASKING: "contextvars.ContextVar[Optional[tuple]]" = contextvars.ContextVar("correction_open_relation_asking", default=None)


class _LateNote(NamedTuple):
    """What a correction here leaves for a fact of an EARLIER turn whose digest has not landed yet: ``fact -> corrected fact, or None`` (stored
    as said). It outlives the turn, so it holds NO row, nobody on file and not even the name or the values: those are read from
    ``value_correction``'s remembered correction of the same turn when it is asked, and every forget and the member erase drop that. Before
    anything else it asks ``value_correction._forget_ran``: any clear of the member since, and it does nothing and reads nothing."""
    user_id: str
    kin: str                    # the relation of the row that was edited
    turn: str                   # the content id of the correcting turn
    mains: bool                 # ``value_correction`` reads the correction itself
    theirs: bool                # ... and edited a row, so it left a note of its own
    snap: tuple                 # the erase epochs, and the time, from before a row was read
    since: float

    def corr(self) -> Optional[Correction]:
        """The correction, while it is remembered and no forget ran."""
        if not self.turn or vc._forget_ran(self.user_id, self.snap, self.since):
            return None
        held = [c for c in vc._live(vc._uid(self.user_id)) if c.strict and c.turn == self.turn]
        return held[-1]._replace(kin=None if self.mains else held[-1].kin) if held else None

    def __call__(self, fact: str) -> Optional[str]:
        corr, asking = self.corr(), _ASKING.get()
        if corr is None or asking is None:              # nobody who can read the store is asking: as said
            return None
        new = vc.rewrite(fact, corr)
        if new and new != fact:
            if self.theirs or not self.mains:           # its own note decides; or it leaves such a row alone too
                return None
        elif not _slot(fact, _name_of(corr)) or _row_test(fact, corr) in (None, fact):
            return None
        answers, asked = asking
        if (self, fact) not in answers:
            if any(not _same_relation(k, self.kin) for k in _stop_kin(fact, _name_of(corr))):
                _log_stop(self.user_id, "two_relations", 1)
                answers[self, fact] = None
            else:
                asked.add((self, fact))
        return answers.get((self, fact))


def _late_decision(corr: Correction, ev: _Evidence, fact: str, kin: str) -> tuple:
    """``(corrected fact or None, code)``: the fact judged as if it were stored beside the rows that were edited, by the same ``_decision``. The rows
    are read NOW, so those that say the new value are put back to the old one first; when the edited row says something else by now
    (corrected again), a row of its relation with the fact's own words stands in for it. Pure."""
    from types import SimpleNamespace

    back, name, rows = corr._replace(old=corr.new, new=corr.old), _name_of(corr), []
    for r in ev.approved:
        was = vc.rewrite(r.text or "", back) or (_row_test(r.text or "", back) if _slot(r.text or "", name) else None)
        rows.append(SimpleNamespace(id=r.id, text=was, metadata=r.metadata) if was else r)
    if not any(_slot(r.text or "", name) and _row_test(r.text or "", corr) for r in rows):
        said = fact[_subject_re(name).search(fact).end():].lstrip(" :")
        rows.append(SimpleNamespace(id="edited", text=f"User's {kin} {name} {said}", metadata={}))
    rows.append(SimpleNamespace(id="late", text=fact, metadata={}))
    hits, why = _decision(corr, ev._replace(approved=tuple(rows)))
    return (vc.rewrite(fact, corr) or _row_test(fact, corr), "") if hits and not why else (None, why)


async def correct_fact(user_id: str, session_id: Optional[str], fact: str, turn_text: str, *, svc=None):
    """``correction_apply.correct_fact``, for the turn digest: the same answer, and what a ``_LateNote`` must read is read for it here (owner only,
    off the loop) when it is asked. The last word is always a pass that awaited nothing, so a forget during a read is seen."""
    import correction_apply

    answers: dict = {}
    for _ in range(12):                                 # one pass per value in a chain of corrections; the notes of a session are 8 at most
        asked: set = set()
        token = _ASKING.set((answers, asked))
        try:
            out = correction_apply.correct_fact(user_id, session_id, fact, turn_text)
        finally:
            _ASKING.reset(token)
        if not asked:
            return out
        for note, words in asked:
            answers[note, words], corr = None, note.corr()
            if corr is None:
                continue
            if svc is None:
                from memory_service import get_memory_service

                svc = get_memory_service()
            answers[note, words], why = await asyncio.to_thread(_late_decision, corr, await _name_evidence(svc, note.user_id, corr), words, note.kin)
            if why:
                _log_stop(note.user_id, why, 1)
    return None


def _done(user_id: str, session_id: Optional[str], plan: _Plan, user_message: str, earlier: Optional[list], theirs: int, snap: tuple,
          since: float) -> None:
    """What an edit here leaves behind: the digest of an earlier turn still in flight asks a ``_LateNote`` before it stores the old value; and, when
    ``value_correction`` made no edit (so left nothing), its own notes for this correction (``_strict_done``). Never awaits."""
    from correction_apply import note_correction

    kin = plan.corr.kin or _slot(plan.hits[0][0].text or "", _name_of(plan.corr)) or ""
    if not theirs:
        # remembered with the relation of the row it edited, so that an earlier session's fact about another Kevin is not taken for this one
        vc._strict_done(user_id, session_id, plan.corr._replace(kin=kin), user_message, None)
    if earlier is not None:
        note_correction(user_id, session_id, plan.corr.new, plan.corr.old, user_message, earlier,
                        fix=_LateNote(user_id, kin, vc.turn_id_of(user_id, user_message) or "", plan.mains, bool(theirs), snap, since))


async def apply(user_message: str, user_id: str, session_id: Optional[str], *, svc=None, speaker_verified: Optional[bool] = None,
                acting: "Optional[memory_actor.Acting]" = None, own: Optional[str] = None) -> int:
    """``value_correction.apply`` for this turn, then the rows only this module reaches. The rows rewritten by both. Never raises.

    What is done here is decided BEFORE it runs, from the rows as the member's words found them, and carried out after it: nothing here can
    change what it does, and an error here costs nothing it did. Same arguments."""
    if acting is None:
        acting = memory_actor.member(user_id)
    snap, since = vc._registry_snapshot(user_id), vc._queued_at(user_id)       # before a row is read
    try:
        if svc is None:
            from memory_service import get_memory_service

            store = get_memory_service()
        else:
            store = svc
        plan = await _plan(store, user_message, user_id, speaker_verified, own)
    except Exception as exc:  # noqa: BLE001 - a correction never breaks the turn
        logger.warning("correction_open_relation failed user=%s: %s", user_id, type(exc).__name__)
        plan = _Plan()
    theirs = await vc.apply(user_message, user_id, session_id, svc=svc, speaker_verified=speaker_verified, acting=acting, own=own)
    if plan.why and not theirs:         # ``theirs``: the turn did change something, and this row's code would say it did not
        _log_stop(user_id, plan.why, len(plan.hits))
    if plan.why or not plan.hits:
        return theirs
    done = 0
    try:
        from correction_apply import SOURCE

        excerpt, earlier = " ".join(user_message.split()), None
        if session_id:
            try:        # read before the edit, so that nothing is awaited between a successful edit and its note
                from memory_extractor import _load_recent_user_messages

                earlier = list(await _load_recent_user_messages(user_id, session_id, user_message) or [])
            except Exception:  # noqa: BLE001
                pass
        for r, new_text in plan.hits:
            ref = await store.review(
                r.id, decision="edit", edits=new_text, actor=SOURCE, note="spoken value correction (durable supersede)",
                source_excerpt=excerpt, anchor_text=excerpt, session_id=session_id,
                **({} if speaker_verified is None else {"speaker_verified": speaker_verified}), acting=acting)
            if ref is not None:
                if not done and not vc._forget_ran(user_id, snap, since):      # nothing awaited from here to its last write
                    _done(user_id, session_id, plan, user_message, earlier, theirs, snap, since)
                done += 1
        if done:
            logger.info("VALUE_CORRECTION_APPLIED user=%s rows=%d", user_id, done)
        elif not theirs:
            _log_stop(user_id, "refused", len(plan.hits))      # the store took none of them (gone, forgotten, not this member's)
    except Exception as exc:  # noqa: BLE001 - a correction never breaks the turn
        logger.warning("correction_open_relation failed user=%s: %s", user_id, type(exc).__name__)
        if not done and not theirs:
            _log_stop(user_id, "error", len(plan.hits))
    return theirs + done
