"""A TOPIC forget: "forget what I told you about my mum's heart".

The gap it closes (QA round 4, 2026-11-08). ``memory_forget_entity`` only fires for a NAME ("forget everything about
Dana"); "forget what I told you about my mum's heart" names no one, so no intent matched, the brain (which has no forget
tool) answered "done", the claim guard replaced that with "I didn't manage to save that", and the row stayed in the recall
packet. A bare "forget that" is bound to the previous turn (``turn_forget``) and cannot mean this either.

The contract (forgotten means forever; fails closed):

* The topic is the content words after "about" (possessives and stop words dropped, kin words matched with their
  synonyms: mum = mom = mother). A stored row is the topic's ONLY when it holds EVERY topic word - never a fuzzy "mostly".
* More than ``MAX_ROWS`` matching rows is NOT forgotten: the owner is asked to say which part. Nothing changes.
* Matching rows (approved, pending, disputed, superseded) are archived and then erased for real (``erase_rows``); a row
  whose archive did not land is never erased and is reported as left. The owner's recent turns that say the topic are
  retracted (their capture in flight never lands), their words leave the exact-words index, and the saved transcript turn
  is flagged off the record - the same cascade "forget that" runs for one turn.
* The reply says exactly what happened: how many things went, how many could not be reached, or that nothing matched and
  nothing was changed. It never says "saved" about a forget, and never "forgotten" while a row is still there. A topic said
  in a recent turn but not filed yet (the capture runs minutes behind) IS forgotten: its turn is retracted and the reply says so.

Pure matching (``parse`` / ``topic_groups`` / ``row_matches``) has no I/O; ``forget`` is the only part that touches the store.
"""
from __future__ import annotations

import memory_actor
import asyncio
import collections
import logging
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: A topic forget touching more rows than this is refused (ask which part): a broad word must never sweep a lot.
MAX_ROWS = 12
#: (member, topic key) -> {"known": every row id the topic forget's walk knows, "walked": the ids it has walked from} (in-process, ids
#: only). Kept from the walk until the WHOLE forget has succeeded: those rows may be archived by then, so the member's repeat could
#: not find them again; it continues the walk from them (never re-walking a walked row) instead of restarting blind. The durable half
#: is the parked plan, which an unfinished forget leaves parked. Bounded (``RESUME_MAX_IDS`` per topic, ``RESUME_MAX_KEYS`` in all);
#: ``forget_user`` (a member delete) drops the member's entries.
_RESUME: dict = {}
RESUME_MAX_IDS = 5000
#: the most found rows ONE attempt hands downstream (the correction clears, the derived-copy step, the value registry, the archive
#: and the erase): the rest stay found (the lookup, or ``_RESUME``) and the member's repeat takes the next batch; until every row has
#: gone through the reply is the unfinished line, never "Done". Bounds the other modules' per-row work on the event loop.
STEP_ROWS = 256
RESUME_MAX_KEYS = 512


def _resume_entry(known: list, walked: set) -> dict:
    """The entry ``_remember`` stores: every known id, in or out of this attempt's batch (never truncated or dropped: an id dropped
    here would be a version or twin the repeat can no longer reach once the row it was found from is erased). Its growth is bounded by the walk's admission rule (``_admit_found``: ``RESUME_MAX_IDS``)."""
    known = list(dict.fromkeys(known))
    return {"known": known, "walked": [i for i in known if i in walked]}


def _remember(key: tuple, known: list, walked: set, entry: Optional[dict] = None) -> None:
    """Store the resume entry (``entry``: a ``_resume_entry`` already built in ``_spend``; else built here). On the loop only."""
    entry = entry if entry is not None else _resume_entry(known, walked)
    _RESUME.pop(key, None)
    _RESUME[key] = entry
    while len(_RESUME) > RESUME_MAX_KEYS:
        _RESUME.pop(next(iter(_RESUME)))


def forget_user(user_id: str) -> None:
    """A member delete: drop every topic-forget resume entry and open forget question of ``user_id``. Never raises."""
    for key in [k for k in list(_RESUME) if k[0] == user_id]:
        _RESUME.pop(key, None)
    offers = sys.modules.get("forget_offer")      # not loaded: it has asked nothing
    if offers is not None:
        offers.drop_user(user_id)


def _same_turn_twins(ref: Any, twins: list) -> list:
    return [t for t in twins if _same_utterance(ref, t)]


def _topic_key(groups: list) -> tuple:
    return tuple(sorted(tuple(sorted(g)) for g in groups))

_OPENER = (r"(?:(?:ok(?:ay)?|no+|nope|oh+|wait|please|actually|yes|yeah|so|and|um+|hey|zoe)\b[\s,.!?;:-]*)*"
           r"(?:(?:forget|scrap|delete)\s+that\b[\s,.!?;:-]*(?:and\s+)?)?(?:please\s+)?")
_VERB = (r"(?:forget|delete|remove|erase|scrap|"
         r"(?:do\s*n'?t|do\s+not|stop)\s+(?:keep|keeping|remember|remembering|save|saving|store|storing))")
#: "... (that) I told you" after a quantifier: "forget everything I told you about X" is "forget what I told you about X" (#3156).
#: Shared with ``intent_router._FORGET_ENTITY_RE``, so the name shape and the topic shape can never again know different wordings.
TOLD = (r"(?:\s+(?:that\s+)?(?:i|we)(?:['\u2019]?ve|\s+have)?\s+(?:just\s+|ever\s+)?(?:told\s+you|said|mentioned)"
        r"(?:\s+to\s+you)?)")
HELD = r"(?:\s+you(?:['\u2019]ve\s+got|\s+(?:have|remember)))"           # "everything you have", only straight after the quantifier
KNOWN = r"(?:you(?:['\u2019]ve\s+got|\s+(?:know|have|remember))\s+)?"      # "everything you have about X"
_QUANT = (r"(?:(?:everything|anything|all(?:\s+of\s+it)?)" + TOLD + r"?"
          r"|what(?:ever)?\s+(?:i(?:'?ve)?|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned)"
          # "forget that I told you about my sister" (QA round 8): with no topic intent it reached the brain, which has no forget
          # tool, and said "I don't have that noted" while the fact was still on its way to the store
          r"|that\s+(?:i(?:'?ve)?|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned)"
          r"|what\s+you\s+know|your\s+memories|the\s+memories"
          # "forget the thing about asha and mushrooms", "forget the bit about my brother" (QA round 7): the same instruction in the
          # words people actually use; the noun is REQUIRED (bare "forget about my day" stays a dismissal)
          r"|(?:all\s+)?(?:the|that|this|those|these)\s+(?:(?:little|small|whole|other|sad|silly)\s+)?"
          r"(?:thing|things|bit|bits|part|parts|stuff|story|stories|detail|details|info|information|note|notes)"
          r"(?:\s+(?:i|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned))?"
          r"|(?:all\s+)?my\s+notes?)")     # "delete my note about X" (a NAMED note: ``names_note``)
# the quantifier is REQUIRED: "forget about my day" is a dismissal, not an instruction to erase anything
_TOPIC_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + _VERB + r"\s+" + _QUANT + r"\s+" + KNOWN + r"about\s+"
    r"(?P<topic>[a-z0-9][a-z0-9'\- ]{1,60}?)\s*[.!?]*\s*$",
    re.IGNORECASE,
)

# "forget that Edward dislikes fish. I find it was not correct": the thing to forget is the CLAUSE itself. The opener word "that" is
# required (so "forget it" / "forget Dana" stay elsewhere); a first-person clause ("forget that I said ...") is the previous-turn
# retraction's; and the clause must carry at least two content words so a stray "forget that it rained" cannot sweep rows.
_CLAUSE_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?:forget|delete|erase|scrap)\s+(?:the\s+fact\s+)?that\s+"
    r"(?P<topic>(?!(?:i|we|it|that|this|what|you|my\s+(?:last|previous))\b)[a-z0-9][a-z0-9'\- ]{5,70}?)\s*(?:[.!?]+.{0,60})?$",
    re.IGNORECASE,
)
MIN_CLAUSE_GROUPS = 2

# A forget with nothing to look up. "forget everything about her": a pronoun. "forget everything I told you": the lot. Both are
# instructions (the route answers them, ``forget_route``), neither may sweep. "forget it" / "forget (all) about it" stay dismissals.
_WHO_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?!forget\s+all\s+about\s+(?:it|that|this)\b)(?:forget|delete|remove|erase|scrap)\s+" + _QUANT + r"\s+" + KNOWN + r"about\s+"
    r"(?:it|him|her|them|that|this|those|these|you|yourself)\s*[.!?]*\s*$", re.IGNORECASE)
_EVERYTHING_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?:forget|delete|remove|erase|scrap)\s+(?:"
    r"(?:everything|all)(?:" + TOLD + r"|\s+(?:that\s+)?you\s+(?:know|have|remember))"
    r"|(?:(?:everything|anything|all(?:\s+of\s+it)?)(?:" + TOLD + r"|" + HELD + r"|\s+you\s+know)?|" + _QUANT + r")\s+about\s+(?:me|us|myself|ourselves)"
    r")\s*[.!?]*\s*$", re.IGNORECASE)


def quantified(text: str) -> bool:
    """Does the forget say WHAT to forget about its subject ("everything / what I said / the notes about X")? Pure; never raises."""
    try:
        return _TOPIC_RE.match((text or "").replace("’", "'").replace("‘", "'").strip()) is not None
    except Exception:  # noqa: BLE001
        return False


def no_target(text: str) -> Optional[str]:
    """``"who"`` / ``"everything"`` for a forget instruction that names nothing to look up, else None. Pure; never raises."""
    try:
        t = (text or "").replace("’", "'").replace("‘", "'").strip()
        return "everything" if _EVERYTHING_RE.match(t) else "who" if _WHO_RE.match(t) else None
    except Exception:  # noqa: BLE001
        return None

_STOP = frozenset(
    "my our your his her their the a an of and or to in on at with for about that this these those thing things stuff "
    "i me you we it its is are was were be been am what whatever everything anything all told said mentioned "
    "just really some any being been having".split())     # "about being lonely": the turn said "I've been lonely" (QA round 8)

#: kin words that mean the same person-role: a row saying "mother" is "my mum"
_SYNONYMS: tuple = (
    frozenset({"mum", "mom", "mother", "mam", "mummy", "mommy", "mama", "mamma"}),
    frozenset({"dad", "father", "daddy", "papa", "pop"}),
    frozenset({"kid", "child", "children", "kids"}),
    frozenset({"grandma", "grandmother", "nan", "nana", "gran", "granny", "nanna"}),
    frozenset({"grandpa", "grandfather", "grandad", "granddad", "pop"}),
    frozenset({"wife", "spouse"}),
    frozenset({"husband", "spouse"}),
    frozenset({"doctor", "gp", "doctors"}),
)
#: spellings: the digest writes US English ("favorite") about a member who said "favourite". Kept apart from main's ``_SYNONYMS``
#: so the broad-sweep cap (``_too_many``) can count with main's matcher exactly (``topic_groups(..., spellings=False)``)
_SPELLINGS: tuple = (
    frozenset({"favourite", "favorite", "fave", "fav"}),
    frozenset({"colour", "color"}),
    frozenset({"grey", "gray"}),
    frozenset({"neighbour", "neighbor"}),
)


def _stem(tok: str) -> str:
    t = tok.lower().strip("'-")
    if t.endswith(("'s", "’s")):
        t = t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        t = t[:-1]
    return t


def _tokens(text: str) -> list:
    t = (text or "").replace("’", "'").replace("‘", "'").lower()
    return [_stem(w) for w in re.findall(r"[a-z0-9][a-z0-9'-]*", t)]


def parse(text: str) -> Optional[str]:
    """The topic phrase of a topic-forget utterance ("my mum's heart"), else None. Never raises."""
    try:
        t = (text or "").replace("’", "'").replace("‘", "'").strip()
        if not t or len(t.split()) > 24:
            return None
        m = _TOPIC_RE.match(t)
        if m:
            topic = m.group("topic").strip(" -'")
            return topic if topic_groups(topic) else None
        m = _CLAUSE_RE.match(t)
        if m:
            topic = m.group("topic").strip(" -'")
            return topic if len(topic_groups(topic)) >= MIN_CLAUSE_GROUPS else None
        return None
    except Exception:  # noqa: BLE001
        return None


def topic_groups(topic: str, *, spellings: bool = True) -> list:
    """The topic as a list of word GROUPS (a word and its synonyms): a row matches only when every group is present.
    [] when the topic has no content word (so nothing can match). ``spellings=False``: main's groups exactly (no ``_SPELLINGS``)."""
    groups: list = []
    table = _SYNONYMS + _SPELLINGS if spellings else _SYNONYMS
    for w in _tokens(topic):
        if not w or w in _STOP or len(w) < 2:
            continue
        syn = next((s for s in table if w in s), None)
        group = frozenset({_stem(x) for x in syn}) if syn else frozenset({w})
        if group not in groups:
            groups.append(group)
    return groups


def row_matches(groups: list, text: str) -> bool:
    """Does ``text`` hold every topic word (or a synonym)? An empty topic matches nothing."""
    if not groups:
        return False
    have = set(_tokens(text))
    return all(g & have for g in groups)


def _same_utterance(a: Any, b: Any) -> bool:
    """Do rows ``a`` and ``b`` come from ONE saved turn (the same ``user_turn_id``, or one ``source_excerpt`` inside the other)? Pure."""
    ma, mb = getattr(a, "metadata", {}) or {}, getattr(b, "metadata", {}) or {}
    ta, tb = str(ma.get("user_turn_id") or ""), str(mb.get("user_turn_id") or "")
    if ta and tb:
        return ta == tb
    ea, eb = str(ma.get("source_excerpt") or "").strip().lower(), str(mb.get("source_excerpt") or "").strip().lower()
    return bool(ea and eb and (ea in eb or eb in ea))


def row_is_topic(groups: list, text: str, md: Any = None) -> bool:
    """A stored row is the topic's when its text, its retired quote or the member's own words it was made from (``source_excerpt``)
    hold the whole topic: a paraphrase ("User likes a black tea with bergamot") of "my favourite tea is Earl Grey" carries no topic
    word in its text but the turn it came from does. A row that only shares a VALUE with the topic ("User drinks Earl Grey") is
    never the topic's on that alone: it goes only when it is in the topic row's history or from its saved turn (the walk). Pure."""
    md = md or {}
    return (row_matches(groups, text or "") or row_matches(groups, str(md.get("retire_quote") or ""))
            or row_matches(groups, str(md.get("source_excerpt") or "")))


@dataclass
class Result:
    found: int = 0
    forgotten: int = 0
    failed: int = 0
    too_many: bool = False
    store_down: bool = False
    turns_retracted: int = 0
    preview: str = ""
    words_erased: int = 0
    notes: list = field(default_factory=list)
    finished_earlier: int = 0      # rows an earlier, unconfirmed forget had already hidden, erased by this one (turn_forget.unerased)
    ambient_erased: int = field(default=0, repr=False)   # ambient rows about the topic, deleted (ambient_forget.erase_topic)


#: the honest tail of every unfinished forget: nothing can promise the words stay out of a reply until the forget has finished, so
#: no reply says it will (forget one-door Stage 0: the old "I won't bring it up meanwhile" was not always true)
UNTIL_FINISHED = "Until that's finished it could still come up - please tell me again in a moment."
#: the reply when a forget did what it found but its history walk (or the next batch) did not finish
UNFINISHED_REPLY = "I couldn't finish forgetting that just now. " + UNTIL_FINISHED


def _preview(text: str) -> str:
    p = " ".join((text or "").split())
    return p if len(p) <= 80 else p[:77].rstrip() + "…"


async def _spend(budget: Optional[list], work: int, fn: Any, *args: Any) -> Any:
    """``fn(*args)`` (pure CPU) ON the event loop while ``work`` fits what is left of ``budget`` (a forget's one
    ``provenance_answers.new_inline_budget()``: it is spent), else in a worker thread - ``provenance_answers.twins_of``'s rule. Decided
    from the size alone, so nothing is copied or scanned on the loop first."""
    if budget is not None and work <= budget[0]:
        budget[0] -= work
        return fn(*args)
    return await asyncio.to_thread(fn, *args)


#: the review note on every row a topic forget archives (``svc.review(..., note=ARCHIVE_NOTE)``): what ``_leftovers`` finds them by
ARCHIVE_NOTE = "forget_topic"


def _leftovers(archived: list, user_id: str, groups: list, erase_on: bool) -> list:
    """The member's rows an earlier topic forget archived and did not finish (``ARCHIVE_NOTE``): with physical erase on, every such row
    still in the store (a finished forget erases each one, so these are what an interrupted walk held back - the topic's own rows
    and the un-walked versions or twins it had found, whatever the topic); with it off, those holding this topic (the rows a walk
    starts from: nothing was erased, so the rest is found again from them). Pure (run in ``_spend``)."""
    out = []
    for r in archived:
        md = getattr(r, "metadata", {}) or {}
        if (md.get("user_id") or md.get("wing")) != user_id or str(md.get("status") or "").lower() != "archived":
            continue
        if str(md.get("review_note") or "") != ARCHIVE_NOTE:
            continue
        if erase_on or row_is_topic(groups, getattr(r, "text", "") or "", md):
            out.append(r)
    return out


def _walk_start(rows: list) -> tuple:
    """The walk's visited order, its set and the rows by id, from the found rows. Pure (run in ``_spend``)."""
    order = [r.id for r in rows]
    return order, set(order), {r.id: r for r in rows}


def _frontier(order: list, by_id: dict, walked_ids: set) -> collections.deque:
    return collections.deque(by_id[i] for i in order if i not in walked_ids)


def _resume_todo(state: dict, have: set) -> tuple:
    """The remembered ids the lookup did not find again (to read back), and the walked set. Pure (run in ``_spend``)."""
    return [i for i in state.get("known") or () if i not in have], set(state.get("walked") or ())


def _admit_resumed(fetched: list, have: set, order: list, by_id: dict, rows: list, hidden: list) -> None:
    """The remembered rows read back join the walk (archived / rejected ones as hidden history). Run in ``_spend``."""
    for a in fetched:
        have.add(a.id)
        order.append(a.id)
        by_id[a.id] = a
        status = str((getattr(a, "metadata", {}) or {}).get("status") or "approved").lower()
        (hidden if status in ("archived", "rejected") else rows).append(a)


def _admit_found(found: list, have: set, order: list, frontier: list, rows: list, hidden: list) -> bool:
    """The walk's newly found rows (a row's twins and history) join its visited set, its order, its frontier and the rows (or the
    already-hidden history) - ALL of them, or NONE when that would take the walk past ``RESUME_MAX_IDS`` known rows (False: the row
    they came from is then NOT walked, and the repeat walks it again once finished rows have left the known set). Mutates only the
    walk's own locals (run in ``_spend``, awaited: nothing else touches them meanwhile)."""
    new = list({h.id: h for h in found if h.id not in have}.values())
    if new and len(order) + len(new) > RESUME_MAX_IDS:
        return False
    for h in new:
        have.add(h.id)
        order.append(h.id)
        frontier.append(h)
        status = str((getattr(h, "metadata", {}) or {}).get("status") or "approved").lower()
        (hidden if status in ("archived", "rejected") else rows).append(h)
    return True


def _row_facts(rows: list, hidden: list, order: list, walked: set, walk_ran: bool, incomplete: bool,
               step: int = 0, base_groups: Optional[list] = None, also: Any = None, carried: list = ()) -> dict:
    """Every per-row list the rest of the forget uses, built ONCE (run in ``_spend``): THIS attempt's batch (the first ``step`` rows,
    ``STEP_ROWS``, over ``rows`` and then the already-hidden history ``hidden``: ONE cap for every row handed downstream; ``more``:
    rows are left for the repeat, all of them still known in the resume entry), its ids and texts, the name keys of those texts (the
    pending-offer withdrawal's ``said``), the batch's hidden rows (parked and erased), the ids the plan parks, the held set and the
    resume entry. ``carried`` (``turn_forget.unerased``: rows an earlier, unconfirmed forget hid) fill the batch last. HELD (archived, never erased) are only the rows not yet walked from: a walked row's finds are all
    known, so erasing it loses no resume point, and its leaving is what lets the known set shrink. The batch takes MAIN's matches
    first (``_base_match`` with ``base_groups``, main's groups: at most ``MAX_ROWS`` by main's cap), then the wider ones, each in
    its existing order, so a forget main did is never starved out of the first attempt by the wider search. Pure."""
    if base_groups is not None:
        main_first = [r for r in rows if _base_match(base_groups, r, also)]
        firsts = {id(r) for r in main_first}
        rows = main_first + [r for r in rows if id(r) not in firsts]
    batch = rows[:step] if step else list(rows)
    more = len(rows) + len(hidden) + len(carried) > step if step else False
    hidden = hidden[:step - len(batch)] if step else list(hidden)
    carried = list(carried)[:step - len(batch) - len(hidden)] if step else list(carried)
    ids = [r.id for r in batch]
    texts = [getattr(r, "text", "") or "" for r in batch]
    hold = set(order) - set(walked) if walk_ran and incomplete else set()
    return {"batch": batch, "more": more, "ids": ids, "texts": texts, "hidden": hidden, "carried": carried,
            "keys": set().union(*(name_keys(t) for t in texts)) if texts else set(),
            "plan": [i for i in ids + [h.id for h in hidden] if i not in hold], "hold": hold,
            "resume": _resume_entry(order, walked) if walk_ran else None}


def _erase_list(archived: list, hidden: list, hold: set, carried: list) -> list:
    return list(dict.fromkeys(i for i in [*(r.id for r in archived), *(h.id for h in hidden), *carried] if i not in hold))


async def _owned_rows(svc: Any, user_id: str, groups: list, also: Any = None, inline_budget: Optional[list] = None) -> list:
    """Every row of the owner's (approved / pending / disputed / superseded) holding the whole topic, or (``also``, a predicate on
    a row's metadata) one named by identity: the memory mirror of a note the forget erases (``_mirrors``). RAISES on a store
    failure: a forget must never be confirmed from a read that did not happen.

    Each page's work runs ON the loop only while it fits what is left of ``inline_budget`` (the forget's one
    shared ``provenance_answers.new_inline_budget()``, as the history walk and twin scans spend it), else in a worker thread
    (:func:`_spend`); no ``inline_budget``: always in a worker thread."""
    out, seen = [], set()

    def keep(page: list) -> list:
        kept = []
        for r in page:
            md = getattr(r, "metadata", {}) or {}
            if getattr(r, "id", "") in seen or (md.get("user_id") or md.get("wing")) != user_id:
                continue
            if row_is_topic(groups, getattr(r, "text", "") or "", md) or (also is not None and also(md)):
                seen.add(r.id)
                kept.append(r)
        return kept

    for status in ("approved", "pending", "disputed", "superseded"):
        offset = 0
        while True:
            page = await svc.list_by_status(user_id=user_id, status=status, limit=1000, offset=offset, strict=True)
            if not page:
                break
            out.extend(await _spend(inline_budget, len(page), keep, page))
            if len(page) < 1000:
                break
            offset += len(page)
    return out


def _holding(groups: list, entries: list) -> dict:
    return {tid: text for tid, text in entries if row_matches(groups, text or "")}


async def _index_hits(user_id: str, groups: list, off_loop: bool = False) -> dict:
    """``{turn_id: text}``: the member's PERSISTED exact-words entries that hold the whole topic (the index outlives a restart
    and the in-process recent turns). RAISES when the index cannot be read. ``off_loop``: the match runs in a worker thread."""
    import exact_words

    backend = exact_words.get_backend()
    hits: dict = {}
    for needle in sorted(min(groups, key=len)):     # the narrowest group: "heart", not the eight spellings of "mum"
        entries = await backend.rows_matching(user_id, needle)
        hits.update(await asyncio.to_thread(_holding, groups, entries) if off_loop else _holding(groups, entries))
    return hits


async def _rows_left_from_words(svc: Any, user_id: str, groups: list) -> bool:
    """Is any of the member's own, not-forgotten rows written FROM a turn that holds the topic (a recent noted turn or an
    exact-words entry; ``turn_forget.row_is_from_turn``) - asked when no row matched the topic itself. Such a row says the fact in
    words the topic lacks: retracting only the turn would leave it stored behind a "won't be kept" (#3156). A row carrying no link
    to its turn (no turn id, no excerpt) cannot be told. RAISES when the index, the store or the ledger cannot be read. The
    whole decision (every row against every turn, then the forgotten-row check) is ONE ``provenance_answers.any_unforgotten`` call:
    off the event loop, on rows and turns read first, stopping at the first row left."""
    import provenance_answers as pa
    import turn_forget

    said = [(t.text, t.ts) for t in turn_forget.turns_matching(user_id, lambda text: row_matches(groups, text))]
    said += [(text, None) for text in (await _index_hits(user_id, groups, True)).values()]
    if not said:
        return False

    def from_said(r: Any) -> bool:
        return any(turn_forget.row_is_from_turn(getattr(r, "metadata", {}) or {}, text, ts) for text, ts in said)
    return await pa.any_unforgotten(user_id, await _floor_rows(svc, user_id), pa._row_words, only=from_said)


async def _erase_words(user_id: str, groups: list) -> tuple:
    """The owner's words about the topic: the in-process recent turns (retracted, so a capture in flight never lands) and the
    exact-words index entries (deleted), plus the saved transcript turn of each (flagged off the record). RAISES when the index
    could not be read or written (a forget that could not erase the words is not confirmed)."""
    import exact_words
    import turn_forget

    retracted = 0
    for turn in turn_forget.turns_matching(user_id, lambda text: row_matches(groups, text)):
        turn_forget.retract(user_id, turn)
        # the saved transcript turn too, whether or not the exact-words index holds it: the nightly readers (digest, idle
        # consolidation) re-mine chat_messages long after the in-process wall has expired (RAISES: not confirmed if not flagged)
        await exact_words.forget_transcript(user_id, turn.text)
        turn_forget.mark_forgotten(user_id, turn)
        retracted += 1
    erased = 0
    backend = exact_words.get_backend()
    hits = await _index_hits(user_id, groups)
    if hits:
        # the transcript flag before the index delete: forget_transcript forgets the Zoe OS shadow first (os_shadow.py), and when the
        # kernel does not confirm that, the indexed words must still be here for the member's repeat to find
        for text in hits.values():
            try:
                await exact_words.forget_transcript(user_id, text)
            except Exception as exc:  # noqa: BLE001 - the transcript flag is the second line (the index row goes below)
                logger.warning("forget_topic: transcript flag failed (%s)", type(exc).__name__)
                import os_shadow

                if os_shadow.unconfirmed(exc):
                    raise
        erased = int(await backend.delete(user_id, list(hits)) or 0)
    return retracted, erased


def _rows_words(rows: list, hidden: list) -> tuple:
    """``(texts, turn ids)`` of the rows a topic forget takes, for its parked words plan: the row forget's own lists
    (``memory_space._chain_words`` / ``_chain_turns``). Pure (run in ``_spend``)."""
    import memory_space

    taken = [*rows, *hidden]
    return memory_space._chain_words(taken), memory_space._chain_turns(taken)


def _rows_explained(rows: list) -> list:
    """``(explained row, its text)`` of each row a topic forget takes (``memory_space._explained_for``: its turn id and quote, as the
    row forget builds it). Pure (run in ``_spend``, so no row's words are read on the loop past the forget's allowance)."""
    import memory_space

    return [(memory_space._explained_for(r.id, r), getattr(r, "text", "") or "") for r in rows]


async def _erase_row_words(user_id: str, explained: list, plan: Any) -> int:
    """The words behind each row a topic forget takes - its saved turn by id, its quote (``source_excerpt``) and its text, from
    ``_rows_explained`` - through the row forget's per-row step (``provenance_answers._erase_history_words``, exactly as
    ``memory_space.forget_row`` runs it), then every words id the parked plan holds (``_apply_parked_words``). RAISES on a store
    failure (the forget is then not confirmed)."""
    import provenance_answers as pa

    n = 0
    for exp, text in explained:
        n += await pa._erase_history_words(user_id, exp, text)
    return n + await pa._apply_parked_words(user_id, plan)


def fold_name_text(text: str) -> str:
    """ONE fold for both sides of a name comparison: JSON / unicode escapes undone, accents stripped, NFKC, casefold, and every
    apostrophe / hyphen variant made the plain one ("Zo\\u00eb" / "Zoë" / "zoe", "O’Neil" / "O'Neil", "Anne‑Marie"). Pure."""
    t = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), str(text or "")).replace('\\"', '"')
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    t = unicodedata.normalize("NFKC", t).casefold()
    return re.sub(r"[\u2010-\u2015\u2212]", "-", re.sub(r"[\u2018\u2019\u02bc`\u00b4]", "'", t))


def name_keys(text: str) -> set:
    """Every way a name in ``text`` can be matched: each whole word ("anne-marie", "o'neil"), its joined form ("annemarie",
    "oneil") and its hyphen / apostrophe parts of two letters or more ("anne", "marie", "neil"), on ``fold_name_text``. Pure."""
    out: set = set()
    for w in re.findall(r"[a-z0-9]+(?:['-][a-z0-9]+)*", fold_name_text(text)):
        out.add(w)
        out.add(re.sub(r"['-]", "", w))
        out.update(p for p in re.split(r"['-]", w) if len(p) >= 2)
    return out


async def _withdraw_offers(user_id: str, groups: list, forgotten_texts: list, *, plan_only: bool = False,
                           keys: frozenset | set = frozenset()) -> int | list[str]:
    """The pending offers about the topic go with it (QA round 9: "forget that I told you about my sister" left "add Bea (your
    sister) as a contact?" pending, and it was offered twice more): an offer holding the topic words, or one whose proposed name
    was said in a forgotten turn / row. RAISES when the offers could not be read or deleted: the forget is then NOT confirmed
    (``store_down``, the same honest outcome as a failed notes erase) and the member's repeat runs it again. ``keys``: the name
    keys of further forgotten texts (the found rows'), already built in ``_spend`` (``_row_facts``)."""
    import pending_suggestions

    said = set(keys).union(*(name_keys(t) for t in forgotten_texts)) if forgotten_texts else set(keys)

    def matches(text: str) -> bool:
        # the proposed name, read from the stored slots as written (JSON-escaped: "Zo\u00eb", "O\"Neil"), compared on ONE fold:
        # ANY whole name or part the forgotten words hold withdraws the offer (over-withdrawing is harmless, a survivor is not)
        names = re.findall(r'"name":\s*"((?:[^"\\]|\\.)*)"', text or "")
        return row_matches(groups, text) or any(name_keys(n) & said for n in names)

    gone = await pending_suggestions.withdraw_matching(user_id, matches, **({"plan_only": True} if plan_only else {}))
    if gone and not plan_only:
        logger.info("forget_topic: user=%s offers_withdrawn=%d", user_id, gone)
    return gone


async def forget(svc: Any, user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]" = None, also: Any = None) -> Result:
    """Forget the topic. Never raises: a failure is a ``Result`` that says what was and was not done. ``acting``: the snapshot of
    the request when its entry point took one (``execute_intent``); a direct call gets one built HERE, before anything is awaited."""
    if acting is None:
        acting = memory_actor.member(user_id)
    import turn_forget

    with turn_forget.held_walls(user_id) as walls:
        try:
            return await _forget(svc, user_id, topic, acting=acting, also=also, walls=walls)
        finally:   # any forget drops the member's pending corrections - AFTER their transcript turns went off the record
            if not walls.checking:       # ... but one that ended in the rows-left check changed nothing: they stay too
                try:   # never raises: a failing clear must not replace the forget's own result or exception
                    import correction_marker

                    correction_marker.forget_user(user_id, reason="forget_topic")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("PENDING_CORRECTION clear_failed reason=forget_topic user=%s err=%s", user_id, type(exc).__name__)


class _Reach:
    """What a topic forget touches (``_reach``): ``res`` says why it must not start (``refused``); else the rows, the already hidden
    history, and the walk's state."""

    def __init__(self, res: Result, groups: list):
        import provenance_answers

        self.res, self.groups, self.inline = res, groups, provenance_answers.new_inline_budget()
        self.rows, self.hidden, self.order, self.walked = [], [], [], set()
        self.walk_ran = self.incomplete = self.resumed = False

    @property
    def refused(self) -> bool:
        return bool(self.res.store_down or self.res.too_many or getattr(self.res, "locked", False))


async def _reach(svc: Any, user_id: str, topic: str, also: Any = None) -> _Reach:
    """EVERY row a forget of ``topic`` touches (the topic's rows, their twins and their whole history), and every reason not to start it.
    Changes nothing. The ONE reading: the act (``_forget``) and the dry check made before a note is deleted (``_refusal``) both take it,
    so the check can never cover fewer rows than the act."""
    import provenance_answers

    groups = topic_groups(topic)
    res = Result()
    reach = _Reach(res, groups)
    try:
        # ONE on-loop allowance for this whole forget (``provenance_answers.new_inline_budget``): the lookup, the cap count and the
        # history walk below all spend it; past it each runs in a worker thread (``_spend``),
        # so no store size holds the loop
        inline = reach.inline
        rows = await _owned_rows(svc, user_id, groups, also, inline)
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: store unavailable (%s)", type(exc).__name__)
        res.store_down = True
        return reach
    res.found = len(rows)
    # the 12-row refusal is for a FRESH forget only (main's rule): one already begun (``_RESUME``) has archived rows, so it is never
    # refused midway - it continues through the batches
    if (user_id, _topic_key(groups)) not in _RESUME and await _too_many(rows, topic_groups(topic, spellings=False), also, inline):
        res.too_many = True            # nothing is touched - rows AND words: ask which part
        return reach
    # Each found row's HISTORY (``memory_space.chain_of``, the walk the screen / guardian / "forget it" forgets take) and its
    # same-utterance TWINS (``provenance_answers.twins_of``): the earlier value a correction superseded, and the paraphrase one
    # utterance left, are the same fact even when their wording holds no topic word. A twin is kept only when it comes from the SAME
    # saved turn: the clock-window twin rule would also take "Asha is 5" with "Asha dislikes mushrooms", another fact. A walk that
    # cannot complete never costs reach: what the topic lookup (and the walk so far) found is still forgotten (archived), and the
    # forget is then NOT confirmed (``store_down``) so the member's repeat finishes the rest: the parked plan is left parked, the
    # walk's state is remembered (``_RESUME``: every row it knows, and which it has walked from) until the whole forget succeeds, so
    # the repeat CONTINUES the walk, and no row not yet walked from is physically erased while the walk is unfinished (an erased row
    # could not be walked from; a walked row's finds are all known already). The known set never drops an un-walked row: a row whose
    # finds would take it past ``RESUME_MAX_IDS`` is left un-walked and the attempt is unfinished (``_admit_found``); walked rows that
    # were erased leave it, which is what makes room.
    # The walk is a CLOSURE: a row it discovers (a twin, an earlier version) is walked from in turn - a twin's own history, a
    # history row's own twin - until nothing new is found. The work cap (``TWIN_WORK_LIMIT``) bounds each ATTEMPT (every attempt
    # walks at least one row, and a walked row is never walked again), so a closure of any size finishes in a bounded number of
    # repeats; a walk past it this time is the incomplete path above.
    # A RESTART loses ``_RESUME`` (in process only), and the rows an unfinished walk started from are archived by then, so the lookup
    # above cannot find them again. Its other durable trace is the rows themselves: every row a topic forget archives carries
    # ``ARCHIVE_NOTE``, and with physical erase on a finished forget erases every one, so one still in the store is a leftover of a
    # forget that did not finish (``_leftovers``). The walk starts from them too, as from a remembered row: after a restart, saying
    # the forget again finishes it. Nothing new is stored. An unreadable listing: nothing changed, not confirmed.
    import memory_space
    from memory_service import physical_erase_enabled

    erase_on = physical_erase_enabled()
    reach_incomplete = False
    hidden_history: list = []          # history rows already archived / rejected: not archived again, erased with the rest
    state = _RESUME.get((user_id, _topic_key(groups))) or {}
    walked_ids: set = set()
    leftovers: list = []
    if hasattr(svc, "list_all_rows_strict") and hasattr(svc, "list_all_by_status_strict"):
        try:
            archived_rows = await svc.list_all_by_status_strict(user_id=user_id, status="archived", include_expired=True)
            leftovers = await _spend(inline, len(archived_rows), _leftovers, archived_rows, user_id, groups, erase_on)
        except Exception as exc:  # noqa: BLE001
            logger.info("forget_topic: archived rows unreadable (%s) - nothing changed", type(exc).__name__)
            res.store_down = True
            return reach
    # with erase on a leftover is erased by this forget (something changes: never "nothing was changed"); with it off it is only a
    # starting point (it stays archived either way)
    resumed = bool(state.get("known")) or bool(leftovers and erase_on)
    order: list = []                   # every row the walk knows (found, resumed or discovered), in order: its visited set
    walk_ran = bool(rows or resumed or leftovers) and hasattr(svc, "list_all_rows_strict")
    if walk_ran:
        try:
            order, have, by_id = await _spend(inline, len(rows), _walk_start, rows)
            # the earlier attempt's rows (archived by now): the walk continues from them (every per-row step in ``_spend``)
            todo, walked_ids = await _spend(inline, len(state.get("known") or ()), _resume_todo, state, have)
            fetched = [a for a in [await svc.get(aid, strict=True) for aid in todo] if a is not None]
            await _spend(inline, len(fetched), _admit_resumed, fetched, have, order, by_id, rows, hidden_history)
            # ... and the leftovers of a forget a restart interrupted (``_leftovers``): archived, so they join as hidden history
            await _spend(inline, len(leftovers), lambda: _admit_resumed([a for a in leftovers if a.id not in have], have, order,
                                                                        by_id, rows, hidden_history))
            # ONE index of the member's store and ONE on-loop allowance for every row's walk and twin scan (memory_space.history_of's
            # sharing): the twins are tested against the complete approved listing in a worker thread once the allowance is spent,
            # never up to MAX_ROWS scans of a SCAN_LIMIT listing on the event loop (``inline``: the allowance the lookup
            # above already spent from)
            index = await memory_space.history_index(user_id, svc, inline_budget=inline)
            approved = index[1]
            frontier = await _spend(inline, len(order), _frontier, order, by_id, walked_ids)
            walked = work = 0
            chained: set = set()               # rows whose whole history one ``chain_of`` walk already returned (this attempt)
            while frontier:                    # the closure: every known row not yet walked from, oldest first
                if walked and work + len(approved) > memory_space.TWIN_WORK_LIMIT:
                    reach_incomplete = True    # this attempt's work is spent: the repeat continues from here
                    logger.info("forget_topic: walk paused at the work cap - forgetting what was found, not confirmed")
                    break
                if walked and walked % memory_space.WALK_YIELD_EVERY == 0:
                    await asyncio.sleep(0)     # memory_space._walk's rule: many rows to walk never hold the loop (empty listing)
                r = frontier.popleft()
                # ONE history walk per connected history: chain_of returns r's whole history, so a row already in a returned one
                # has nothing new there; only its twin scan still runs. The traversal is charged to the attempt's work cap
                chain = [] if r.id in chained else await memory_space.chain_of(user_id, r, svc=svc, index=index)
                found_twins = await provenance_answers.twins_of(user_id, r, svc=svc, strict=True, candidates=approved,
                                                                inline_budget=inline)
                twins = await _spend(inline, len(found_twins), _same_turn_twins, r, found_twins)
                if not await _spend(inline, len(twins) + len(chain), lambda: _admit_found([*twins, *chain], have, order, frontier,
                                                                                          rows, hidden_history)):
                    reach_incomplete = True    # its finds would pass RESUME_MAX_IDS: not walked; the repeat walks it again
                    logger.info("forget_topic: walk paused at the known-rows cap - forgetting what was found, not confirmed")
                    break
                walked += 1
                work += len(approved) + len(chain)
                walked_ids.add(r.id)
                if chain:
                    await _spend(inline, len(chain), lambda: chained.update([r.id, *(c.id for c in chain)]))
        except Exception as exc:  # noqa: BLE001
            logger.info("forget_topic: history not complete (%s) - forgetting what was found, not confirmed", type(exc).__name__)
            reach_incomplete = True
            # a failed read never loses a remembered id: the repeat still reads it back
            order = await _spend(inline, len(order) + len(state.get("known") or ()),
                                 lambda: list(dict.fromkeys([*order, *(state.get("known") or ())])))
        res.found = len(rows)
    reach.rows, reach.hidden, reach.order, reach.walked = rows, hidden_history, order, walked_ids
    reach.walk_ran, reach.incomplete, reach.resumed = walk_ran, reach_incomplete, resumed
    known = [*rows, *hidden_history]
    if await memory_space.any_locked(user_id, known):              # a grown-up's note, or an earlier version or a twin of one
        res.locked = True          # an attribute, not a field: the recorded Result shape (memory same-as-main) is main's
    elif reach_incomplete and await memory_space.may_reach_locked(user_id, known, svc=svc):
        res.store_down = True      # what was not walked may hold one: nobody can say, so nothing is started
    return reach


async def _forget(svc: Any, user_id: str, topic: str, *, acting: "memory_actor.Acting", also: Any = None,
                  walls: Any = None) -> Result:
    res = Result()
    groups = topic_groups(topic)
    if not groups:
        return res
    try:     # an EARLIER forget's registry erase that failed (its durable marker): finish it before this one
        import memory_forget_cascade

        await memory_forget_cascade.retry_pending(user_id)
    except Exception:  # noqa: BLE001 - never raises; a failure leaves the marker for the next healthy pass
        pass
    import turn_forget

    reach = await _reach(svc, user_id, topic, also)
    res, inline = reach.res, reach.inline
    if reach.refused:              # store down, too many, or a grown-up's note: refused whole, before anything is written
        if getattr(res, "locked", False) and walls is not None:
            walls.checking = True      # nothing was changed, so the member's pending corrections stay too (``forget``)
        return res
    import provenance_answers
    from memory_service import physical_erase_enabled

    erase_on = physical_erase_enabled()
    rows, hidden_history, order, walked_ids = reach.rows, reach.hidden, reach.order, reach.walked
    walk_ran, reach_incomplete, resumed = reach.walk_ran, reach.incomplete, reach.resumed
    resume_key = (user_id, _topic_key(groups))
    # every per-row list below (ids, texts, their name keys, the parked ids, the held set, the resume entry), built ONCE in ``_spend``.
    # An already-hidden row's only step left is the physical erase: with erase off it has none, so it is not handed downstream
    hidden_history = hidden_history if erase_on else []
    carried_all = turn_forget.unerased(user_id) if erase_on else []    # rows an earlier, unconfirmed forget of this member already hid
    facts = await _spend(inline, len(order) + len(rows) + len(hidden_history) + len(carried_all), _row_facts, rows, hidden_history,
                         order, walked_ids, walk_ran, reach_incomplete, STEP_ROWS, topic_groups(topic, spellings=False), also,
                         carried_all)
    # THIS attempt's batch (``STEP_ROWS``, live rows then hidden history): only these rows go downstream (the correction clears, the
    # value registry, the derived copies, the archive, the plan and the erase), each step in its usual order; the rest stay known in
    # ``_RESUME`` for the repeat (unfinished until then)
    rows, hidden_history, more_rows = facts["batch"], facts["hidden"], facts["more"]
    # an incomplete walk's un-walked rows (``hold``): archived (hidden from every read), erased only once walked from
    hold_erase: set = facts["hold"]
    row_ids, row_texts = facts["ids"], facts["texts"]
    if walk_ran:
        _remember(resume_key, order, walked_ids, facts["resume"])      # dropped only once the whole forget has succeeded (below)
    if reach_incomplete or resumed:
        res.walk_incomplete = True     # with ``store_down`` (any failure from here on): the unfinished reply, never main's wording

    if not rows and not resumed:       # only the member's WORDS match: "it won't be kept" must be true before any of them goes
        try:
            # the turns' own wall FIRST, then the rows: a capture still in flight is refused from here on, so none can land between
            # this check and the retraction (``turn_forget.held_walls``: ``forget`` takes them down on every way out). One that passed it
            # just before it went up holds, or waits for, the member's memory lock: let it finish, and the check sees its row
            if walls is not None:
                walls.checking = True
                walls.put(turn_forget.turns_matching(user_id, lambda text: row_matches(groups, text)))
            async with getattr(svc, "_user_locks", {}).setdefault(user_id, asyncio.Lock()):
                pass
            left = await _rows_left_from_words(svc, user_id, groups)
        except Exception as exc:  # noqa: BLE001 - it could not be shown: nothing is changed, and nothing is confirmed
            logger.info("forget_topic: rows behind the matching turns unreadable (%s) - nothing changed", type(exc).__name__)
            res.store_down = True
            return res
        if left:
            logger.info("forget_topic: user=%s turns match but rows from them do not - nothing changed", user_id)
            res.rows_left = left       # an attribute, not a field: the recorded Result shape (memory same-as-main) is main's
            return res
        if walls is not None:
            walls.checking = False     # from here on the forget proceeds
    # The Zoe OS list shadow's kernel record of the topic (os_shadow.py) FIRST, before the first step that removes anything (the
    # pending offers, the value registry, the words, the rows): fail closed whenever shadow state exists (a no-op with none),
    # retried by the marker. Nothing was erased, so the member's repeat finds the same turns and rows.
    try:
        import os_shadow

        await os_shadow.erase_topic(user_id, topic)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_topic: Zoe OS shadow erase failed (%s) - nothing erased, retry recorded", type(exc).__name__)
        try:
            import memory_forget_cascade

            await memory_forget_cascade._mark_pending(user_id, ["os_shadow"])
        except Exception:  # noqa: BLE001 - logged inside; the repeat still finds every turn (nothing was erased)
            pass
        res.store_down = True
        return res
    said = [t.text for t in turn_forget.turns_matching(user_id, lambda text: row_matches(groups, text))]

    ambient_planned: list = []     # the shadow plan's ambient ids (one scan): the erase below reuses them, never scans again

    async def _words_plan() -> dict:
        import exact_words

        hits = await _index_hits(user_id, groups)
        import conversation_notes
        import memory_value_registry
        import value_correction

        indexed = list(hits.values())
        # ... and every row this attempt takes, by its OWN words and saved turn (``memory_space._chain_words`` / ``_chain_turns``, the
        # row forget's lists): an earlier version or twin the walk found holds no topic word, and neither may the turn it came from
        row_words, row_turns = await _spend(inline, len(rows) + len(hidden_history), _rows_words, rows, hidden_history)
        found = await exact_words.words_plan(user_id, [*said, *indexed, *row_words], [*hits, *row_turns], night=True)
        found["notes"] = await conversation_notes.erase_topic(user_id, lambda text: row_matches(groups, text), plan_only=True) or ()
        import ambient_forget

        found["ambient"] = await ambient_forget.erase_topic(user_id, lambda text: row_matches(groups, text), plan_only=True) or ()
        ambient_planned.append(list(found["ambient"]))
        found["offers"] = await _withdraw_offers(user_id, groups, said + indexed, plan_only=True, keys=facts["keys"]) or ()
        found["values"] = await memory_value_registry.erase_topic(
            user_id, row_ids=row_ids, name_matches=lambda name: any(row_matches([g], name) for g in groups),
            turn_ids=[value_correction.turn_id_of(user_id, t) for t in said + indexed], plan_only=True) or ()
        return found

    try:    # PARK FIRST (os_shadow.plan_erase): the rows, the index turns and the transcript turns this forget will touch, before any step
        # an incomplete walk's rows are not parked for erasure: the replay erasing one would lose the repeat's resume point
        plan = await os_shadow.plan_erase(user_id, rows=facts["plan"], words=_words_plan)
    except Exception as exc:  # noqa: BLE001 - the plan could not be made durable: nothing is started
        logger.warning("forget_topic: plan not parked (%s)", type(exc).__name__)
        res.store_down = True
        return res
    # the pending offers FIRST: a failure leaves the forget not confirmed with nothing half-done, so the member's repeat sees the
    # same turns and rows (and so the same names) again
    try:
        # the names come from every place the words still are: the recent turns, the rows, and the PERSISTED exact-words index
        # (after a restart the turn "my sister Bea lives in Hobart" may be nowhere else; QA round 9 review). An unreadable index
        # raises here: not confirmed.
        indexed = list((await _index_hits(user_id, groups)).values())
        await _withdraw_offers(user_id, groups, said + indexed, keys=facts["keys"])
    except Exception as exc:  # noqa: BLE001 - not confirmed: an offer about the topic may still be pending
        plan.failed()
        logger.warning("forget_topic: pending offers not withdrawn (%s) - not confirmed", type(exc).__name__)
        try:        # a short in-process shield: the offer reads (pending_suggestions) withhold what a tombstone names (never promised)
            import memory_tombstones

            for word in min(groups, key=len):
                memory_tombstones.add(user_id, word)       # in-process and short (the durable answer is the honest reply)
        except Exception:  # noqa: BLE001
            plan.failed()
            pass
        res.store_down = True
        return res
    # EVERY clear keyed by the retracted turns (their ids or their words) runs HERE: after the evidence is gathered (the recent
    # turns, the persisted exact-words index, the rows) and BEFORE any step that destroys it (the words erase, the notes erase,
    # the archive). A destructive step that fails afterwards then leaves nothing correction-shaped behind for its retry to miss.
    # Each clear is guarded on its own: one failing never skips another.
    turn_texts = list(said) + list(indexed)
    try:    # the corrections kept for a digest still in flight. A forget that changes nothing has returned above: it clears none
        import correction_apply

        correction_apply.clear_pending(user_id)
    except Exception:  # noqa: BLE001 - it never raises itself; a module that cannot load is a clear that did not run
        plan.failed()
    try:
        import value_correction
    except Exception:  # noqa: BLE001
        plan.failed()
        value_correction = None
    if value_correction is not None:
        # the in-process correction memory: a correction about any topic word, one SAID in a retracted turn (a correction said
        # before any row existed holds no topic word in its subject or values), or one whose subject the turns / rows name
        for clear in (lambda: value_correction.forget_matching(user_id, lambda text: any(row_matches([g], text) for g in groups)),
                      lambda: value_correction.forget_turns(user_id, [value_correction.turn_id_of(user_id, t) for t in turn_texts]),
                      lambda: value_correction.forget_in_texts(user_id, turn_texts + row_texts)):
            try:
                clear()
            except Exception:  # noqa: BLE001 - in-process and never raises; nothing here may break the forget
                pass
    # The superseded-value registry (0080), the durable turn-keyed clear, also BEFORE anything that destroys the evidence it is found by: the retracted turns' ids
    # come from the turn notes and the exact-words index, which ``_erase_words`` below blanks. A failure here leaves both intact
    # (so the member's repeat finds the same turns) AND a durable pending marker in the forget ledger (``value_registry_topic``):
    # the next healthy pass over-forgets the member's registry entries even if nobody repeats the forget.
    try:     # entries tied to these rows, about a person a topic word names, or recorded from a retracted turn (raises on a store error)
        import memory_value_registry
        import value_correction

        await memory_value_registry.erase_topic(user_id, row_ids=row_ids,
                                                name_matches=lambda name: any(row_matches([g], name) for g in groups),
                                                turn_ids=[value_correction.turn_id_of(user_id, t) for t in list(said) + list(indexed)])
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.warning("forget_topic: value registry erase failed (%s) - nothing else erased, retry recorded", type(exc).__name__)
        try:
            import memory_forget_cascade

            await memory_forget_cascade._mark_pending(user_id, [memory_forget_cascade.VALUE_REGISTRY_TOPIC])
        except Exception:  # noqa: BLE001 - logged inside; the repeat still finds every turn (nothing was erased)
            plan.failed()
            pass
        res.store_down = True
        return res
    # what Zoe DERIVED from those turns and rows is OWED before the first of them goes (durable, no words): an interruption or an
    # early return below leaves the marker, and the retry clears those stores although the turns that identify the copies are gone
    import memory_forget_cascade

    await memory_forget_cascade.owe_derived(user_id)
    try:
        # the words before the rows, like every forget: the in-flight capture of those turns cannot land
        res.turns_retracted, res.words_erased = await _erase_words(user_id, groups)
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.warning("forget_topic: words erase failed (%s)", type(exc).__name__)
        res.store_down = True
        return res
    try:     # the member's short notes about past conversations that are about the topic (conversation_notes; raises on a store error)
        import conversation_notes

        await conversation_notes.erase_topic(user_id, lambda text: row_matches(groups, text))
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        logger.warning("forget_topic: conversation notes erase failed (%s)", type(exc).__name__)
        res.store_down = True
        return res
    ambient_down = False
    try:     # the member's ambient room speech about the topic (ambient_forget; its keyword index is a column of the row). A failure
        import ambient_forget     # never stops the rest: the forget is then not confirmed and the member's repeat finishes it

        res.ambient_erased = await (ambient_forget.erase_ids(user_id, ambient_planned[-1]) if ambient_planned
                                    else ambient_forget.erase_topic(user_id, lambda text: row_matches(groups, text)))
    except Exception as exc:  # noqa: BLE001
        plan.failed()
        ambient_down = True
        logger.warning("forget_topic: ambient memory erase failed (%s)", type(exc).__name__)
    # what Zoe DERIVED from those turns and rows (summaries, loops, queued lines, promises, night notes): a topic forget writes no
    # ledger entry, so nothing walls them at serve time. Before the archive, so the member's repeat still finds the rows; a half
    # that failed has left its own durable marker (memory_forget_cascade.forget_derived).
    if not (await memory_forget_cascade.forget_derived(user_id, turn_texts + row_texts,
                                                       also=lambda text: row_matches(groups, text))).complete:
        plan.failed()
        res.store_down = True
        return res
    # ... and the words BEHIND every row this attempt takes: its saved turn (by id), its quote and its text, the row forget's own
    # step (``provenance_answers._erase_history_words``, as ``memory_space.forget_row`` runs it for each history row). A corrected
    # earlier version ("I drink lapsang every morning") or a twin holds no topic word, so the topic match above never reaches the
    # turn it came from; without this its sentence stayed recallable and minable while the row went. Then every parked words id.
    # ORDER: AFTER the topic-wide derived pass above has settled what this forget owed, BEFORE the rows go (they are its leads). Each
    # row's step owes and settles its OWN derived markers (``owe_derived(join=True)`` finds no hold left to join); run before the
    # topic-wide pass it joined this forget's hold and cleared the topic's markers on its row-local match, so a crash between the two
    # left a topic-only derived copy ("Tea helps me relax") with no retry obligation.
    try:
        explained = await _spend(inline, len(rows) + len(hidden_history), _rows_explained, [*rows, *hidden_history])
        res.words_erased += await _erase_row_words(user_id, explained, plan)
    except Exception as exc:  # noqa: BLE001 - not confirmed; the rows are still here, so the repeat finds them and finishes
        plan.failed()
        logger.warning("forget_topic: row words erase failed (%s)", type(exc).__name__)
        res.store_down = True
        return res
    archived: list = []
    for r in rows:
        try:
            ref = await svc.review(r.id, decision="archive", actor=user_id, note=ARCHIVE_NOTE, acting=acting)
        except Exception as exc:  # noqa: BLE001
            plan.failed()
            logger.warning("forget_topic: archive failed (%s)", type(exc).__name__)
            ref = None
        if ref is None:
            plan.failed()
            res.failed += 1            # never erased on top of a failed archive: it stays hidden-or-recalled, and is SAID
        else:
            archived.append(r)
    carried = facts["carried"]      # this batch's share of the rows an earlier, unconfirmed forget hid (the rest stay remembered)
    erase_ids = await _spend(inline, len(archived) + len(hidden_history) + len(carried), _erase_list, archived, hidden_history,
                             hold_erase, carried)
    if erase_ids and hasattr(svc, "erase_rows"):
        try:
            if erase_on:
                erased = await svc.erase_rows(user_id, erase_ids, actor=user_id, reason="forgotten by request (topic)", acting=acting)
                plan.note_erase(result=erased)
                await turn_forget.clear_unerased(user_id, carried)
                res.finished_earlier = len(carried)
        except Exception as exc:  # noqa: BLE001 - archived rows are hidden from every read either way
            plan.failed()
            logger.warning("forget_topic: physical erase failed (%s) - rows stay archived", type(exc).__name__)
            if await turn_forget.keep_unerased(user_id, [*erase_ids, *carried_all], exc):
                # ... but NOT when the Zoe OS shadow could not confirm (os_shadow.py): the forget is not confirmed, and the member's
                # repeat finishes these same rows
                res.store_down = True
                return res
    if (plan.has_failed or ambient_down) and not res.failed:
        res.store_down = True
        return res
    if not res.failed and not reach_incomplete and not more_rows:
        await plan.ok()      # every step confirmed: the plan leaves the park (any return above left it for the shadow's replay)
        _RESUME.pop(resume_key, None)      # the WHOLE forget succeeded (walk, derived copies, archive, erase): nothing to resume
    res.forgotten = len(archived)
    if archived:
        res.preview = _preview(archived[0].text)
    if reach_incomplete or more_rows:
        res.store_down = True      # what was found is forgotten, but linked versions (or the next batch) remain: never "Done"
        res.walk_incomplete = True     # an attribute, not a field: the recorded Result shape (memory same-as-main) is main's
    try:    # instrument (counts only, read-only): corrections about the topic the in-process memory still holds (0 since #2487)
        import value_correction
        await value_correction.alog_held_after_forget("topic", user_id, pattern=lambda t: any(row_matches([g], t) for g in groups),
                                                      texts=turn_texts + row_texts)   # returns at once; any match runs off the loop
    except Exception:  # noqa: BLE001
        pass
    logger.info("forget_topic: user=%s found=%d forgotten=%d failed=%d retracted=%d words=%d",
                user_id, res.found, res.forgotten, res.failed, res.turns_retracted, res.words_erased)
    return res


async def _too_many(rows: list, base_groups: list, also: Any = None, budget: Optional[list] = None) -> bool:
    """THE broad-sweep rule (``MAX_ROWS``): ``_forget`` refuses on it, and ``_refusal`` asks it before a note is touched. It counts
    main's topic matches only (``_base_match`` with ``base_groups`` = ``topic_groups(topic, spellings=False)``, main's groups): the
    rows this PR's wider search adds (a spelling or a ``source_excerpt``: each holds the topic's own words) are forgotten ON TOP, so a forget main did is never
    refused because the search grew. The count (a tokenising test per row) spends ``budget`` like the lookup (``_spend``)."""
    return await _spend(budget, len(rows), _base_count, rows, base_groups, also) > MAX_ROWS


def _base_count(rows: list, base_groups: list, also: Any = None) -> int:
    return sum(1 for r in rows if _base_match(base_groups, r, also))


def _base_match(base_groups: list, row: Any, also: Any = None) -> bool:
    """main's topic match for a row (main's ``_owned_rows`` test, with main's groups): its text or its retired quote holds the whole
    topic, or ``also`` names it by identity."""
    md = getattr(row, "metadata", {}) or {}
    return (row_matches(base_groups, getattr(row, "text", "") or "") or row_matches(base_groups, str(md.get("retire_quote") or ""))
            or (also is not None and bool(also(md))))


async def _refusal(svc: Any, user_id: str, topic: str, also: Any = None) -> Optional[Result]:
    """Would ``forget`` refuse before changing anything (the store unreadable, too many rows, a grown-up's note among them, their twins or
    their history)? The forget's own reading (``_reach``), changing nothing: run BEFORE a note is deleted, so a refused forget has touched
    no note. The Result the refusal would give, else None. Costs one more read of the member's memory rows (the forget reads them again)."""
    reach = await _reach(svc, user_id, topic, also)
    return reach.res if reach.refused else None


def _nothing_found(res: Result) -> bool:
    """main's "nothing saved" outcome: the store was read, nothing was refused, and nothing at all was found or changed."""
    return not (res.store_down or res.too_many or res.found or res.turns_retracted or res.words_erased or res.finished_earlier
                or res.ambient_erased or getattr(res, "walk_incomplete", False))


#: the reply when recall could not be asked: never "nothing saved" on a read that did not happen
RECALL_UNREADABLE = ("I couldn't check everything I have about that just now, so I can't say nothing is saved. "
                     "Please ask me again in a moment.")


def _served_near(hits: list, user_id: str) -> bool:
    """Does recall serve the member something NEAR: one of their OWN hits within ``recall_gate.SIM_NEAR``, or their nearest hit BY
    DISTANCE within ``SIM_BEST`` (the gate's own ``min(..., key=dist)`` rule: the search's order blends in confidence and use, so its
    first hit is not always the nearest)? A family-shared row of another member never counts. Pure."""
    import recall_gate

    def dist(h: Any) -> float:
        return float(getattr(h, "score", 1e9) or 0.0)

    owned = [h for h in hits if ((getattr(h, "metadata", {}) or {}).get("user_id") or (getattr(h, "metadata", {}) or {}).get("wing"))
             == user_id and (getattr(h, "text", "") or "").strip()]
    nearest = min(owned, key=dist, default=None)
    return any(dist(h) <= recall_gate.SIM_NEAR or (h is nearest and dist(h) <= recall_gate.SIM_BEST) for h in owned)


#: the ONE sentence for "the words found nothing, but recall has something close": no memory's words, no count, no class. A forget
#: may be spoken in a shared room, so the read-back never quotes a memory - and which sentence she chose reveals nothing either
CLOSE_REPLY = ("I couldn't find that under those words, but I do have something close to it. "
               "Tell me again with the words you used when you told me.")


async def read_back(svc: Any, user_id: str, words: str) -> str:
    """A forget whose words found nothing: does recall serve THIS member something near exactly ``words`` (the semantic search the
    recall packet runs, ``routers/memories.memory_for_prompt``'s ``svc.search(message, user_id=..., limit=6)``, here ``strict``: a
    failed or timed-out search raises, never reads as "nothing served")? Nothing is erased on that alone (recall's bar is looser
    than "the fact they mean") and NOTHING of it is said: ``CLOSE_REPLY``, one fixed sentence. "" when recall serves nothing near
    (then, and only then, "nothing saved" may stand); ``RECALL_UNREADABLE`` when it could not be asked. Counts only are logged."""
    import provenance_answers as pa

    try:
        hits = list(await svc.search(words, user_id=user_id, limit=6, strict=True))
        # the serve wall FIRST (the one every "what do you know" read uses, ``provenance_answers._drop_forgotten``: the durable forget
        # ledger, then the tombstone): a row naming something already forgotten never triggers the sentence and never counts against
        # "nothing saved" (a ledger outage raises: unreadable)
        near = _served_near(await pa._drop_forgotten(user_id, hits, pa._row_words), user_id)
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: recall unreadable for the read-back (%s)", type(exc).__name__)
        return RECALL_UNREADABLE
    if not near:
        return ""
    logger.info("forget_topic: user=%s nothing_matched recall_near=1", user_id)
    return await _ask_or(CLOSE_REPLY, svc, user_id, words)


# -- the truth floor under "nothing saved" (#3156) ----------------------------------------------------------------------------------
# A forget whose words matched nothing, and whose words recall does not serve anything near, still must not say nothing is saved
# while the member HAS saved (or just said) something naming what they named: "forget what I said about Orlith saving up" against
# "User's neighbour Orlith is secretly saving for a wooden boat" (invented). Nothing is removed on that alone and nothing of it is
# quoted: one fixed sentence. Every "nothing saved" reply of the chat forget asks ``nothing_saved_floor`` first
# (``tests/test_forget_nothing_saved_floor.py`` pins the inventory).

#: the ONE sentence for "the words matched nothing, but something saved names it": no memory's words, no count. Neither this sentence nor
#: ``CLOSE_REPLY`` points to the Memories page: its section can be hidden, needs a sign-in, and has no Forget on a fact under a person
CANT_TELL_REPLY = ("I couldn't tell which memory you mean, so I haven't removed anything. "
                   "Tell me again with the words you used when you told me.")
#: the statuses a floor row may have: the rows a forget would reach (archived / rejected are already hidden)
_FLOOR_STATUSES = ("approved", "pending", "disputed", "superseded")
_WORD_RE = re.compile(r"[^\W\d_][\w'’-]*", re.UNICODE)
_POSSESSIVE_TAIL_RE = re.compile(r"['’]s?$")


def lead_words(words: str) -> str:
    """The LEADING part of a forget's words that names someone or something: the run of capitalised words it starts with ("Orlith"
    of "Orlith saving up", "Mary Jane" of "Mary Jane's bike"), else its first content word ("neighbour" of "my neighbour saving up").
    Leading stop words are skipped ("my", "the"); a trailing possessive is dropped. "" when there is no content word. Pure."""
    toks = [t for t in _WORD_RE.findall((words or "").replace("’", "'")) if t]
    while toks and _stem(toks[0]) in _STOP:
        toks.pop(0)
    if not toks:
        return ""
    run = []
    for t in toks:
        if not t[0].isupper() or _stem(t) in _STOP:
            break
        run.append(t)
        if _POSSESSIVE_TAIL_RE.search(t):
            break
    lead = " ".join(run) if run else toks[0]
    return _POSSESSIVE_TAIL_RE.sub("", lead).strip(" -'")


def _row_texts(r: Any) -> tuple:
    md = getattr(r, "metadata", {}) or {}
    return tuple(s for s in (getattr(r, "text", "") or "", str(md.get("source_excerpt") or ""), str(md.get("retire_quote") or "")) if s)


def rows_naming(user_id: str, lead: str, rows: list, statuses: tuple = _FLOOR_STATUSES) -> list:
    """The member's OWN rows (status in ``statuses``) whose text, the member's own words (``source_excerpt``) or a retired quote name
    ``lead`` as a whole word or phrase (the entity forget's own matcher, ``memory_forgotten.name_pattern``). Pure."""
    if not lead:
        return []
    import memory_forgotten

    pat = memory_forgotten.name_pattern(lead)
    out, seen = [], set()
    for r in rows:
        md = getattr(r, "metadata", {}) or {}
        rid = getattr(r, "id", "") or ""
        if not rid or rid in seen or (md.get("user_id") or md.get("wing")) != user_id:
            continue
        if str(md.get("status") or "approved").lower() not in statuses:
            continue
        if any(pat.search(s) for s in _row_texts(r)):
            seen.add(rid)
            out.append(r)
    return out


def _turns_naming(user_id: str, lead: str) -> list:
    """The member's recent noted turns (``turn_forget``: in process, not forget commands) naming ``lead``: said, maybe not filed yet."""
    import memory_forgotten
    import turn_forget

    pat = memory_forgotten.name_pattern(lead)
    return turn_forget.turns_matching(user_id, lambda t: bool(pat.search(t)))


async def _floor_rows(svc: Any, user_id: str) -> list:
    """Every row OWNED by the member (``user_id`` in the query: ``MemoryService.list_own_by_status_strict``, never another member's
    row in their wing) in each of ``_FLOOR_STATUSES``: ONE store read per status. RAISES when any of them cannot be read.

    An OLDER row may still have a blank owner, which that query cannot see, until the one-time owner backfill has given it one. So it
    must be known to have completed (a full scan found no such row): this process saw it (``memory_service.owner_backfill_done``), or
    its done-marker on disk is current (``zoe_agent.owner_backfill_marker_current``: with the provenance answers off no process looks).
    Neither - running, failed, stale, unknown - RAISES. This only READS: the backfill writes rows, so it is never started or waited
    for from here (start-up decides that, by flag)."""
    import memory_service as _ms

    def marker_current() -> bool:       # a file read (and maybe a first import): off the loop
        import zoe_agent

        return zoe_agent.owner_backfill_marker_current()

    if not _ms.owner_backfill_done() and not await asyncio.to_thread(marker_current):
        raise RuntimeError("the one-time owner backfill has not finished, so an older row could be missed")
    out: list = []
    for status in _FLOOR_STATUSES:
        out.extend(await svc.list_own_by_status_strict(user_id=user_id, status=status, include_expired=True))
    return out


async def _ask_or(fixed: str, svc: Any, user_id: str, words: str, rows: Optional[list] = None) -> str:
    """``fixed``, or the question naming what was found (``forget_offer.ask``, ``ZOE_FORGET_ALIAS_SWEEP=offer``). Removes nothing."""
    import forget_route

    if not forget_route.offers_on():
        return fixed
    import forget_offer

    return await forget_offer.ask(svc, user_id, words, rows) or fixed


async def nothing_saved_floor(svc: Any, user_id: str, words: str, *, removed: int = 0, known: bool = False) -> str:
    """May a forget of ``words`` that matched nothing (and whose recall read-back found nothing near) say "nothing saved"? ``""``: it
    may. ``CANT_TELL_REPLY``: one of the member's recent turns, or one of their own not-forgotten rows in ANY status a forget
    reaches (``_FLOOR_STATUSES``: approved, pending, disputed, superseded - read here, every status, never a caller's partial
    listing), names the LEADING part of the words (``lead_words``) - something is saved or on its way, so "nothing saved" would be
    false. ``RECALL_UNREADABLE`` when that could not be checked: EVERY status AND the forget ledger are read before any of these answers
    is chosen, so a failed read is never covered up by a turn that names the lead, nor by a lead that is empty or matches nothing. ``removed``: rows this request already erased (the
    entity forget's sweep of pending / older rows holding the words): something WAS removed whatever the store holds now, so the
    answer is the entity forget's own removed sentence. ``known``: the forget already found something stored that its words do not
    reach (``Result.rows_left``): ``CANT_TELL_REPLY`` once the reads are done. Removes nothing, quotes nothing; counts only are logged. Never raises."""
    if removed > 0:
        return f"Okay — I've forgotten {removed} {'thing' if removed == 1 else 'things'} about {words}."
    try:
        import memory_forgotten
        import provenance_answers as pa

        rows = await _floor_rows(svc, user_id)      # all of them, first: a failed read decides the reply whatever else is known
        if memory_forgotten.configured():           # ... and the forget ledger, whether or not anything below matches (with no
            await memory_forgotten.active_hashes(user_id, strict=True)      # salt there is no ledger to read, as every reader has it)
        if known:
            return await _ask_or(CANT_TELL_REPLY, svc, user_id, words, rows)
        lead = lead_words(words)
        if not lead:
            return ""
        named = await _spend(None, len(rows), rows_naming, user_id, lead, list(rows))
        if named and await pa.any_unforgotten(user_id, named, pa._row_words):      # off the loop: a member may have hundreds
            logger.info("forget_topic: user=%s nothing_matched lead_named=%d", user_id, len(named))
            return await _ask_or(CANT_TELL_REPLY, svc, user_id, words, rows)
        turns = _turns_naming(user_id, lead)
        if turns and await pa.any_unforgotten(user_id, turns, lambda t: t.text):
            logger.info("forget_topic: user=%s nothing_matched lead_named=turn", user_id)
            return CANT_TELL_REPLY
    except Exception as exc:  # noqa: BLE001 - never "nothing saved" on a check that did not happen
        logger.info("forget_topic: the nothing-saved floor could not check (%s)", type(exc).__name__)
        return RECALL_UNREADABLE
    return ""


#: the topic forget's "nothing saved": said ONLY by ``nothing_saved_reply`` (pinned: no other reference, no other such literal)
NOTHING_FOUND_REPLY = "I couldn't find anything saved about that, so nothing was changed."
#: the entity forget's "nothing saved" (``{name}``): said ONLY by ``nothing_saved_reply``
ENTITY_NOTHING_REPLY = "I don't have anything saved about {name}."


async def nothing_saved_reply(svc: Any, user_id: str, words: str, *, entity: bool = False, removed: int = 0,
                              known: bool = False) -> tuple:
    """THE one producer of a chat forget's "nothing saved": the floor's answer (``nothing_saved_floor``) when it has one, else the
    sentence (``ENTITY_NOTHING_REPLY`` naming ``words`` with ``entity``, else ``NOTHING_FOUND_REPLY``). Call it only once the forget
    found and changed nothing and the recall read-back found nothing near. ``(reply, nothing)``: ``nothing`` is True only when the
    reply IS the "nothing saved" sentence. ``removed`` / ``known``: see the floor. The shape is pinned: the floor call is the FIRST statement,
    its answer is returned at once, and no other code may touch the two sentences. Never raises."""
    floor = await nothing_saved_floor(svc, user_id, words, removed=removed, known=known)
    if floor:
        return floor, False
    return (ENTITY_NOTHING_REPLY.format(name=words) if entity else NOTHING_FOUND_REPLY), True


def reply(res: Result, topic: str) -> str:
    """The honest sentence for a ``Result``."""
    if getattr(res, "locked", False):
        import memory_space

        return memory_space.LOCKED_ABOUT_REPLY
    if res.store_down and getattr(res, "walk_incomplete", False):
        return UNFINISHED_REPLY
    if res.store_down:
        return ("I couldn't reach my notes just now, so I can't say that's forgotten. "
                + UNTIL_FINISHED)
    if res.too_many:
        return (f"That touches {res.found} things I've saved, so I haven't forgotten any of it. "
                "Tell me which part (a few more words) and I'll forget just that.")
    if not res.found:
        if (res.turns_retracted or res.words_erased or res.finished_earlier or res.ambient_erased
                or getattr(res, "walk_incomplete", False)):
            # it was said but not filed yet (the capture runs minutes behind): it is forgotten, never "nothing saved" (QA round 8).
            # ``walk_incomplete`` without ``store_down``: the last attempt of a resumed forget, whose earlier attempts archived (and
            # this one may have erased) its rows: something WAS changed, never "nothing was changed"
            return "Done — I've forgotten what you told me about that, so it won't be kept. Nothing else was changed."
        return ""      # nothing found: never said from here - the caller asks ``nothing_saved_reply`` (#3156)
    if res.failed and not res.forgotten:
        return ("I found it but couldn't remove it just now, so it's still saved. "
                "Say it again in a minute and I'll finish.")
    if res.failed:
        return (f"I forgot {res.forgotten} of the {res.found} things, but couldn't remove {res.failed} just now, "
                "so that part is still saved. Say it again in a minute and I'll finish.")
    more = res.forgotten - 1
    tail = f" (and {more} more)" if more > 0 else ""
    return f"Done — I forgot: \"{res.preview}\"{tail}."


def _finished(res: Result, topic: str) -> None:
    """Tell the forget route's exit that the topic is forgotten (``turn_forget.finished``): something was found and every step held."""
    if not (_nothing_found(res) or getattr(res, "locked", False) or res.store_down or res.too_many or res.failed or getattr(res, "walk_incomplete", False)):
        import turn_forget

        turn_forget.finished(topic)


def names_it(words: str, text: str) -> bool:
    """Does ``text`` (one field of a card) name the forgotten ``words``? It holds all of their content words, or it is itself made of nothing
    but two or more of them ("Dinner with Yorrin" after "dinner with Yorrin on Friday" is forgotten). One shared word is not enough. Pure."""
    return print_names(name_print(words), text)


def name_print(words: str, key=str) -> tuple:
    """All ``names_it`` needs of the forgotten ``words``: its content-word groups and its words, each through ``key`` (a keyed hash when it is
    kept, ``panel_item_card.stamp``, so no word of it is). ``print_names`` with the same ``key`` gives ``names_it``'s answer exactly. Pure."""
    groups = topic_groups(re.sub(r"(?i)\buser(?:['\u2019]s)?\b", " ", words or ""))
    return tuple(frozenset(map(key, g)) for g in groups), frozenset(map(key, _tokens(words)))


def print_names(kept: tuple, text: str, key=str) -> bool:
    """``names_it`` against a ``name_print`` made with the same ``key``. Pure."""
    groups, words = kept
    have = set(map(key, _tokens(text)))
    if groups and all(g & have for g in groups):
        return True
    own = topic_groups(text)
    return len(own) >= 2 and all(set(map(key, g)) & words for g in own)


async def execute(user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]" = None, note: bool = False, many: bool = False) -> str:
    """The ``memory_forget_entity`` intent with a ``topic`` slot. Guests have no memory store: fail closed. ``acting``: the
    snapshot of the request when its entry point took one; a direct call gets one built in ``forget``, before it awaits.
    ``note``: the utterance NAMED a note (``names_note``): the member's own matching notes are deleted too (``_forget_notes``). ``many``: it said so in the plural ("all my notes about X"); otherwise
    several matching notes are asked about, not erased."""
    if acting is None:
        acting = memory_actor.member(user_id)
    try:
        from memory_service import get_memory_service, is_guest_memory_user

        if is_guest_memory_user(user_id):
            return "I don't keep memories in guest sessions, so there's nothing for me to forget."
        svc = get_memory_service()
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: service unavailable (%s)", type(exc).__name__)
        return "I couldn't reach the memory store right now, so nothing was changed."
    if note:
        return await _forget_notes(svc, user_id, topic, acting=acting, many=many)
    return (await _general(svc, user_id, topic, acting=acting))[0]


async def _general(svc: Any, user_id: str, topic: str, *, acting: "memory_actor.Acting", removed: int = 0) -> tuple:
    """A general topic forget (no note named): ``(reply, nothing)``. ``nothing`` is True only when the forget found and changed
    nothing, no note of the member's mentions it, AND recall serves the member nothing near those words (``read_back``): the one
    case "nothing saved" is true. When recall does serve something the reply reads it back instead (nothing erased)."""
    try:      # the ONE read of the member's notes, before the forget: their earlier-deleted rows' memory mirrors go with it
        live, residue, _ = _split(await _topic_notes(user_id, topic_groups(topic), shared=False), user_id)
    except Exception as exc:  # noqa: BLE001 - the forget still runs; the reply says the notes could not be checked
        logger.info("forget_topic: notes unreadable for the tail (%s)", type(exc).__name__)
        live = residue = None
    res = await forget(svc, user_id, topic, acting=acting, **({"also": _mirrors(residue)} if residue else {}))
    _finished(res, topic)
    tail = await _notes_still_saying(user_id, res, topic, live, residue, stamps_at=getattr(acting, "stamps", None))
    if _nothing_found(res):
        if getattr(res, "rows_left", 0) and not removed:       # said, and stored in words this topic lacks: nothing was changed
            return (await nothing_saved_reply(svc, user_id, topic, known=True))[0] + tail, False
        if removed:          # the caller already erased rows for this request: the removed reply, never a "nothing" one (#3156)
            said, _ = await nothing_saved_reply(svc, user_id, topic, removed=removed)
            return said + tail, False
        back = await read_back(svc, user_id, topic)
        if back:
            return back + tail, False
        said, nothing = await nothing_saved_reply(svc, user_id, topic)       # something saved names it: never "nothing saved" (#3156)
        return said + tail, nothing and not tail
    return reply(res, topic) + tail, False


#: an entity-forget name that is a person's THING, not a person: "Marlo's savings" (a possessive word, then at least one more word)
_POSSESSIVE_THING_RE = re.compile(r"^\S+?['’]s\s+\S", re.IGNORECASE)


def is_possessive_thing(name: str) -> bool:
    """Is an entity-forget name a possessive phrase ("Marlo's savings") rather than a name ("Marlo", "Marlo Finch")? Pure."""
    return bool(_POSSESSIVE_THING_RE.match((name or "").strip()))


async def forget_reworded(user_id: str, name: str, *, acting: "Optional[memory_actor.Acting]" = None,
                          removed: int = 0) -> Optional[str]:
    """The ENTITY forget of a possessive phrase ("forget everything about Marlo's savings") found no row naming it (#3115: the fact
    was stored in Zoe's words, "Marlo is saving up for a kayak"): the same words as a TOPIC forget (its stemming: "savings" =
    "saving"), owner-scoped as every topic forget. The reply, or None when the topic forget, the member's notes AND recall all find
    nothing (the entity forget's own "nothing saved" then stands). Never raises."""
    if acting is None:
        acting = memory_actor.member(user_id)
    try:
        from memory_service import get_memory_service

        svc = get_memory_service()
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: service unavailable for the reworded forget (%s)", type(exc).__name__)
        return reply(Result(store_down=True), name)
    try:
        text, nothing = await _general(svc, user_id, name, acting=acting, removed=removed)
    except Exception as exc:  # noqa: BLE001 - never "nothing saved" on a forget that did not finish
        logger.warning("forget_topic: reworded forget failed (%s)", type(exc).__name__)
        return reply(Result(store_down=True), name)
    return None if nothing else text


async def forget_siblings(user_id: str, name: str, *, acting: "Optional[memory_actor.Acting]" = None) -> tuple:
    """The ENTITY forget of a possessive phrase DID find rows naming it ("Marlo's savings are in a jar"): its reworded siblings
    ("Marlo is saving up for a kayak") go too, through the topic forget's WORD match only (no recall read-back: nothing beyond what
    stemming reaches). ``(rows forgotten, tail)``: on a clean pass the count the entity reply adds and ``""``; otherwise ``0`` and
    the topic forget's own honest sentence (unfinished, store down, found but not removed, too many) so the reply never claims
    more than was done. Never raises."""
    if acting is None:
        acting = memory_actor.member(user_id)
    try:
        from memory_service import get_memory_service

        res = await forget(get_memory_service(), user_id, name, acting=acting)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_topic: sibling forget failed (%s)", type(exc).__name__)
        res = Result(store_down=True)
    if getattr(res, "locked", False) or res.store_down or res.too_many or res.failed:
        return 0, " " + reply(res, name)
    return res.forgotten, ""


# -- the member's NOTES (2026-12-06) ---------------------------------------------------------------------------------------------------
# The live test: "forget the note about the shed router wifi password" erased the MEMORY row about making the note and replied
# "Done - I forgot", while the note (a row of ``notes``, the member's own product data) was untouched and note_search read it back,
# secret included, thirty seconds later. A forget that NAMES a note now deletes the member's own matching notes through the note
# delete the brain's tool uses (``mcp_server`` ``note_delete`` -> ``note_service.tool_delete_note_record``: the same lookup, kernel
# door and UI notice as any delete); a general topic forget never deletes a note (a person wrote it on purpose) but says which
# still mention the topic. Another member's note, shared or not, is never deleted: the reply says one still mentions it.
_NAMED_NOTE_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?:forget|delete|remove|erase|scrap)\s+(?:all\s+)?(?:the|that|this|those|these|my)\s+"
    r"(?:(?:little|small|whole|other)\s+)?notes?\b", re.IGNORECASE)


# Plural means the plural NOUN: "all my note about X" / "those note about X" are read as singular (erase one, or ask which), never as
# "every match" - a determiner alone ("all", "those") never widens an erase (Codex review 2026-12-07).
_PLURAL_NOTE_RE = re.compile(r"\bnotes\b", re.IGNORECASE)


def names_notes_plural(text: str) -> bool:
    """Is the named-note request EXPLICITLY plural ("forget all my notes about X", "delete my notes about X", "those notes")? A
    singular one ("the note about X") must resolve to exactly one note (``_forget_notes``). Pure; never raises."""
    try:
        t = (text or "").replace("’", "'").replace("‘", "'").strip()
        m = _NAMED_NOTE_RE.match(t)
        return bool(m) and bool(_PLURAL_NOTE_RE.search(t[:m.end()]))
    except Exception:  # noqa: BLE001
        return False


#: the notes table's column default (alembic 0001, ``category TEXT DEFAULT 'general'``; ``note_service`` writes it too): what EVERY
#: note without a chosen category holds, so it is never evidence that a note is about a topic
DEFAULT_CATEGORY = "general"


def _match_text(r: dict) -> str:
    """The words of a note a topic is matched against: every typed column, the default category never (it is not a word anyone chose)."""
    return " ".join(str(r.get(c) or "") for c in _NOTE_WORD_COLUMNS
                    if not (c == "category" and str(r.get(c) or "").strip().lower() == DEFAULT_CATEGORY))


def names_note(text: str) -> bool:
    """Does a topic-forget utterance NAME a note ("forget the note about X", "delete my notes about X")? "Don't remember the note
    about X" does not (it asks Zoe not to keep something, not to delete what the member wrote). Pure; never raises."""
    try:
        t = (text or "").replace("’", "'").replace("‘", "'").strip()
        return parse(t) is not None and bool(_NAMED_NOTE_RE.match(t))
    except Exception:  # noqa: BLE001
        return False


def slots(text: str, topic: str) -> dict:
    """The ``memory_forget_entity`` slots of a topic forget said as ``text``: ``topic``, ``note`` when it names a note, ``many`` when it names
    several. The ONE builder: a hand-built copy lost ``note``, and the notes the member asked to delete stayed. Pure; never raises."""
    out: dict = {"topic": topic}
    if names_note(text):
        out["note"] = True
        if names_notes_plural(text):
            out["many"] = True
    return out


_NOTE_WORD_COLUMNS = ("title", "content", "category", "tags")     # every column of a note a member types words into


async def _topic_notes(user_id: str, groups: list, *, shared: bool) -> list:
    """The notes holding the whole topic (title + body + category + tags, ``row_matches``): the member's own, live AND already
    deleted (an ordinary delete is a soft delete: the row keeps its words; ``deleted`` says which), and with ``shared`` every
    live household note too (never another member's deleted one). ONE query on the member's notes (``idx_notes_user``), narrowed
    by the topic's narrowest word group; the exact match is ``row_matches``. RAISES when the notes cannot be read."""
    if not groups:
        return []
    from db_compat import get_compat_db

    words = sorted(min(groups, key=len))
    one = " OR ".join(f"LOWER(COALESCE({c}, '')) LIKE ?" for c in _NOTE_WORD_COLUMNS)
    like = " OR ".join([one] * len(words))
    whose = "(user_id = ? OR (visibility = 'family' AND deleted = 0))" if shared else "user_id = ?"
    async with get_compat_db() as db:
        cur = await db.execute(f"SELECT id, user_id, title, content, category, tags, deleted FROM notes WHERE {whose} AND ({like})",
                               (user_id, *[f"%{w}%" for w in words for _ in _NOTE_WORD_COLUMNS]))
        rows = [dict(r) for r in await cur.fetchall()]
    return [r for r in rows if row_matches(groups, _match_text(r))]


def _split(rows: list, user_id: str) -> tuple:
    """(own live notes, own already-deleted rows = residue, others' live household notes)."""
    own = [r for r in rows if r.get("user_id") == user_id]
    return ([r for r in own if not r.get("deleted")], [r for r in own if r.get("deleted")],
            [r for r in rows if r.get("user_id") != user_id])


#: at most this many earlier-deleted notes are cleared by one forget (each: a lookup, a door ask, one compare-and-erase); the rest
#: are SAID ("say it again"), so an ordinary topic forget never does unbounded work
RESIDUE_CAP = 20


def _mirrors(notes: list) -> Any:
    """The memory rows MIRRORED from these notes, by identity: ``routers/notes._store_note_memory`` (the screen's create and edit)
    ingests "User created note titled ..." with ``entity_type`` ``note`` and ``entity_id`` the note's id. The brain's tool and the
    spoken note write no mirror. A predicate on a row's metadata, for ``_owned_rows`` (``also``)."""
    ids = frozenset(str(n["id"]) for n in notes or ())
    return lambda md: str(md.get("entity_type") or "") == "note" and str(md.get("entity_id") or "") in ids


async def _clear_residue(user_id: str, residue: list, *, stamps_at: Optional[dict] = None) -> str:
    """Blank the words of the member's own notes they ALREADY deleted (the row kept them): not a note to ask about, just residue.
    At most ``RESIDUE_CAP`` per forget. "" when every one is cleared; else the sentence that says what is left (never a bare
    "forgotten")."""
    batch = residue[:RESIDUE_CAP]
    failed = sum([await _delete_note(user_id, r, stamps_at=stamps_at) != "deleted" for r in batch])   # changed counts: left alone
    if failed or len(residue) > len(batch):
        logger.info("forget_topic: user=%s residue=%d tried=%d uncleared=%d", user_id, len(residue), len(batch), failed)
    if len(residue) > len(batch):
        return " More old notes you'd deleted still hold it - say it again and I'll clear the rest."
    if failed:
        return " An old note you'd deleted still holds it and I couldn't clear it just now - say it again in a minute."
    return ""


async def _delete_note(user_id: str, note: dict, *, stamps_at: Optional[dict] = None) -> str:
    """Delete AND erase one of the member's own notes through the brain's ``note_delete`` tool (found as theirs, asked at the kernel
    notes door as ``note.delete``, the UI told), but only the exact revision ``note`` is (as ``_topic_notes`` read it: the
    tool's ``_expect``; ``note_service.tool_delete_note_record`` compares and erases in one statement). ``"deleted"``;
    ``"changed"`` (edited or deleted since the match: left alone); ``"failed"`` (refused, any error). Never raises."""
    try:
        import json
        import mcp_server

        expect = {c: note.get(c) for c in (*_NOTE_WORD_COLUMNS, "deleted")}
        out = json.loads(await mcp_server.handle_tool(
            "note_delete", {"note_id": str(note["id"]), "_erase": mcp_server.FORGET_ERASE, "_expect": expect},
            actor_context={"user_id": user_id, "source": "forget_topic"}, stamps_at=stamps_at))
        status = out.get("status") if isinstance(out, dict) else None
        return status if status in ("deleted", "changed") else "failed"
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_topic: note delete failed (%s)", type(exc).__name__)
        return "failed"


def _count(n: int, one: str, many: str) -> str:
    return one if n == 1 else many.format(n=n)


def _short(title: Any) -> str:
    t = " ".join(str(title or "").split())
    return (t[:40].rstrip() + "...") if len(t) > 40 else (t or "an untitled note")


async def _forget_notes(svc: Any, user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]", many: bool = False) -> str:
    """``_forget_notes_held`` under the member's curation lock: no grown-up's note lands between its dry check and the forget."""
    import memory_curation

    async with memory_curation._member_lock(user_id):
        return await _forget_notes_held(svc, user_id, topic, acting=acting, many=many)


async def _forget_notes_held(svc: Any, user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]", many: bool = False) -> str:
    """"Forget the note about X": FIRST the dry check (``_refusal``: would the memory forget refuse? then no note is touched), then
    the member's own matching notes are erased, THEN the memory of the topic is forgotten together with the memory rows mirrored
    from those notes (``_mirrors``, by identity). A note that could not be erased (refused, failed, changed since the match) stops
    the forget: nothing is called forgotten while it is still there."""
    groups = topic_groups(topic)
    try:
        found = await _topic_notes(user_id, groups, shared=True)
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: notes unreadable (%s)", type(exc).__name__)
        return "I couldn't reach your notes just now, so nothing was deleted or forgotten. Please ask me again in a moment."
    own, residue, shared_rows = _split(found, user_id)
    others = len(shared_rows)
    kept = (" " + _count(others, "A shared note still mentions it - it isn't yours, so I left it.",
                         "{n} shared notes still mention it - they aren't yours, so I left them.")) if others else ""
    if len(own) > 1 and not many:           # "the note about X" is ONE note: which? Nothing is changed or forgotten meanwhile
        about = "about " + re.sub(r"\bmy\b", "your", topic.strip(), flags=re.IGNORECASE)
        names = "; ".join(f'"{_short(n.get("title"))}"' for n in own[:8]) + (f" and {len(own) - 8} more" if len(own) > 8 else "")
        return (f"{len(own)} of your notes mention {about[6:]}: {names}. Which one do you mean? I haven't deleted or forgotten "
                "anything yet - or say 'delete all my notes " + about + "' to remove them all.")
    mirrors = _mirrors(own + residue)       # the memory rows mirrored from these notes go with the forget (by identity)
    refused = await _refusal(svc, user_id, topic, mirrors)
    if refused is not None:                 # the forget would refuse (store down, too many): NO note is touched
        return reply(refused, topic) + kept
    stamps_at = getattr(acting, "stamps", None)      # the request's snapshot, handed down (handle_tool takes one only when given none)
    outcome = [await _delete_note(user_id, n, stamps_at=stamps_at) for n in own]
    kept = await _clear_residue(user_id, residue, stamps_at=stamps_at) + kept
    about = "about " + re.sub(r"\bmy\b", "your", topic.strip(), flags=re.IGNORECASE)     # "my bike" said back as "your bike"
    deleted, changed = outcome.count("deleted"), outcome.count("changed")
    failed = len(own) - deleted - changed
    if changed or failed:      # a note left in place: the memory forget does not run, so "forgotten" is never said beside it
        logger.info("forget_topic: user=%s notes=%d deleted=%d changed=%d failed=%d", user_id, len(own), deleted, changed, failed)
        parts = [_count(deleted, f"I deleted one of your notes {about}", f"I deleted {{n}} of your notes {about}")] if deleted else []
        if changed:
            parts.append(_count(changed, f"your note {about} changed while I was looking, so I left it as it is now",
                                f"{{n}} of your notes {about} changed while I was looking, so I left them as they are now"))
        if failed:
            parts.append(_count(failed, f"I couldn't delete your note {about} just now, so it's still in Notes",
                                f"I couldn't delete {{n}} of your notes {about} just now, so they're still in Notes"))
        text = "; ".join(parts)
        return (text[0].upper() + text[1:] + ". Nothing else was changed - say it again if you still want it gone." + kept)
    res = await forget(svc, user_id, topic, acting=acting, also=mirrors)
    head = _count(deleted, f"I deleted your note {about}", f"I deleted your {{n}} notes {about}") if deleted else ""
    if res.store_down and head and getattr(res, "walk_incomplete", False):
        return head + ". " + UNFINISHED_REPLY + kept
    if res.store_down and head:
        return (head + ", but I couldn't reach my memory just now, so I can't say the rest is forgotten. "
                + UNTIL_FINISHED + kept)
    if getattr(res, "locked", False) or res.store_down or res.too_many or res.failed:
        return (head + ". " if head else "") + reply(res, topic) + kept
    remembered = res.forgotten or res.turns_retracted or res.words_erased or res.finished_earlier
    logger.info("forget_topic: user=%s notes_deleted=%d shared_left=%d", user_id, deleted, others)
    if deleted:
        import turn_forget

        turn_forget.finished(topic)
    else:
        _finished(res, topic)
    if not deleted:
        tail = " I've forgotten what I'd remembered about it." if remembered else " Nothing was changed."
        return f"I couldn't find a note of yours {about}." + tail + kept
    return "Done — " + head + (" and forgot what I'd remembered about it." if remembered else ".") + kept


async def _notes_still_saying(user_id: str, res: Result, topic: str, live: Optional[list], residue: Optional[list], *,
                              stamps_at: Optional[dict] = None) -> str:
    """A general topic forget ("forget about X", no note named) never deletes a live note, but the reply never stands alone as
    "forgotten" while the member's own notes still say it: the tail names how many, and how to delete them. ``live`` / ``residue``:
    the ONE read ``execute`` made before the forget (None: it failed, and the tail says the notes could not be checked). Notes the
    member ALREADY deleted (their rows keep the words) are erased here, at most ``RESIDUE_CAP`` (``_clear_residue``), never counted
    as theirs to ask about. Nothing is written when the forget did not run (store down, too many, a grown-up's note). Never raises."""
    if res.store_down or res.too_many or getattr(res, "locked", False):
        return ""
    if live is None:
        return " I couldn't check your notes just now, so one may still mention it."
    uncleared = await _clear_residue(user_id, residue, stamps_at=stamps_at) if residue else ""     # a note they deleted before: its words go now
    n = len(live)
    if not n:
        return uncleared
    about = topic.strip()
    return " " + _count(n, "One of your notes still mentions it - I don't delete notes unless you ask, so say "
                           f"'delete my note about {about}' or remove it in Notes.",
                        "{n} of your notes still mention it - I don't delete notes unless you ask, so say "
                        f"'delete my notes about {about}' or remove them in Notes.") + uncleared
