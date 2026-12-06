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
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: A topic forget touching more rows than this is refused (ask which part): a broad word must never sweep a lot.
MAX_ROWS = 12

_OPENER = (r"(?:(?:ok(?:ay)?|no+|nope|oh+|wait|please|actually|yes|yeah|so|and|um+|hey|zoe)\b[\s,.!?;:-]*)*"
           r"(?:(?:forget|scrap|delete)\s+that\b[\s,.!?;:-]*(?:and\s+)?)?(?:please\s+)?")
_VERB = (r"(?:forget|delete|remove|erase|scrap|"
         r"(?:do\s*n'?t|do\s+not|stop)\s+(?:keep|keeping|remember|remembering|save|saving|store|storing))")
_QUANT = (r"(?:everything|anything|all(?:\s+of\s+it)?"
          r"|what(?:ever)?\s+(?:i(?:'?ve)?|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned)"
          # "forget that I told you about my sister" (QA round 8): with no topic intent it reached the brain, which has no forget
          # tool, and said "I don't have that noted" while the fact was still on its way to the store
          r"|that\s+(?:i(?:'?ve)?|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned)"
          r"|what\s+you\s+know|your\s+memories|the\s+memories"
          # "forget the thing about asha and mushrooms", "forget the bit about my brother" (QA round 7): the same instruction in the
          # words people actually use; the noun is REQUIRED (bare "forget about my day" stays a dismissal)
          r"|(?:all\s+)?(?:the|that|this|those|these)\s+(?:(?:little|small|whole|other|sad|silly)\s+)?"
          r"(?:thing|things|bit|bits|part|parts|stuff|story|stories|detail|details|info|information|note|notes)"
          r"(?:\s+(?:i|we)\s+(?:just\s+)?(?:told\s+you|said|mentioned))?)")
# the quantifier is REQUIRED: "forget about my day" is a dismissal, not an instruction to erase anything
_TOPIC_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + _VERB + r"\s+" + _QUANT + r"\s+(?:you\s+know\s+)?about\s+"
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

# The everyday phrasings the 2026-12-06 live test used, which reached no forget at all ("forget about the bassoon": the brain said
# "removed" and called nothing) or the WRONG one ("please forget that I play the bassoon": the previous-turn retraction, which erased
# whatever turn came before). Each is anchored to the whole utterance; a trailing clause ("forget about dinner, let's go out"), a
# reminder ("don't forget to ...") or a dismissal ("forget it", "forget about my day") never matches.
#   * "forget about X" / "stop remembering (about) X": X must hold a content word that is not a dismissal word (``_DISMISS``)
#   * "forget that I play the bassoon" / "don't remember that I ..." / "stop remembering that I ...": a FIRST-PERSON fact clause;
#     "forget that I said / told you / mentioned ..." stays the previous-turn retraction (memory_quality / turn_forget)
_ABOUT_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?:forget|stop\s+remembering)\s+(?:all\s+)?about\s+"
    r"(?P<topic>[a-z0-9][a-z0-9'\- ]{1,60}?)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
_STOP_REMEMBERING_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"stop\s+remembering\s+(?!that\b|about\b)"
    r"(?P<topic>[a-z0-9][a-z0-9'\- ]{1,60}?)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
_FIRST_PERSON_CLAUSE_RE = re.compile(
    r"^[\s,.!?;:-]*" + _OPENER + r"(?:forget|delete|erase|(?:do\s*n'?t|do\s+not)\s+remember|stop\s+remembering)\s+"
    r"(?:the\s+fact\s+)?that\s+"
    r"(?P<topic>(?:i|i'm|im|i've|ive|i'd|my|we|we're|our)\b"
    r"(?!\s+(?:just\s+|only\s+)?(?:said|say|told|tell|mentioned|asked|ask|wrote|typed|meant)\b)"
    r"[a-z0-9'\- ]{2,70}?)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
#: "forget about X" is a DISMISSAL when X is one of these ("forget about it", "forget about dinner", "forget about my day"): the
#: whole topic must be free of them, or nothing is forgotten (conservative: "forget about my work rota" asks the brain instead)
_DISMISS = frozenset(
    "it that this them him her everything anything nothing something today tonight tomorrow yesterday day night morning "
    "evening afternoon week weekend month year time now later dinner lunch breakfast brunch supper meal food work school "
    "plan idea rest past bill question problem issue way trip".split())

_STOP = frozenset(
    "my our your his her their the a an of and or to in on at with for about that this these those thing things stuff "
    "i me you we it its is are was were be been am what whatever everything anything all told said mentioned "
    "just really some any being been having".split()      # "about being lonely": the turn said "I've been lonely" (QA round 8)
    + "i'm im i've ive i'd we're".split())
#: light verbs a first-person clause carries ("forget that I LIKE jazz") that the stored row rarely repeats ("User enjoys jazz"):
#: dropped from the topic when a content word remains, so the AND-match is over what the fact is about
_LIGHT = frozenset("like love enjoy prefer have got get am do does did go use drink eat want need think feel".split())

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
    # spellings: the digest writes US English ("favorite") about a member who said "favourite" (2026-12-06 live test: "forget what I
    # told you about my favourite tea" found=0 while recall still served the tea row)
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
        m = _FIRST_PERSON_CLAUSE_RE.match(t)
        if m:
            topic = m.group("topic").strip(" -'")
            return topic if _content_topic(topic) else None
        m = _ABOUT_RE.match(t) or _STOP_REMEMBERING_RE.match(t)
        if m:
            topic = m.group("topic").strip(" -'")
            if not _content_topic(topic) or any(w in _DISMISS for w in _tokens(topic)):
                return None
            return topic
        return None
    except Exception:  # noqa: BLE001
        return None


def _content_topic(topic: str) -> bool:
    """At least one topic word of three letters or more (so "forget that I'm ok" sweeps nothing)."""
    return any(len(w) >= 3 for g in topic_groups(topic) for w in g)


def topic_groups(topic: str) -> list:
    """The topic as a list of word GROUPS (a word and its synonyms): a row matches only when every group is present.
    [] when the topic has no content word (so nothing can match). Light verbs ("like", "have") are dropped while a content word
    remains."""
    groups: list = []
    light: list = []
    for w in _tokens(topic):
        if not w or w in _STOP or len(w) < 2:
            continue
        syn = next((s for s in _SYNONYMS if w in s), None)
        group = frozenset({_stem(x) for x in syn}) if syn else frozenset({w})
        if group not in groups:
            (light if w in _LIGHT else groups).append(group)
    return groups or light


def row_matches(groups: list, text: str) -> bool:
    """Does ``text`` hold every topic word (or a synonym)? An empty topic matches nothing."""
    if not groups:
        return False
    have = set(_tokens(text))
    return all(g & have for g in groups)


#: a value is at most this many words ("earl grey", "the blue house"): a longer remainder is a sentence, not a value
MAX_VALUE_WORDS = 3
_CLAUSE_SPLIT = re.compile(r"[.!?;,\n]+|\b(?:and|but|because|so|although)\b", re.IGNORECASE)
#: words a remainder carries that are not the value ("my favourite tea IS earl grey", "user's tea of CHOICE")
_VALUE_STOP = _STOP | _LIGHT | frozenset("user user's users is are was were be now currently actually choice kind type sort "
                                         "lot much very also too still usually always often every".split())


def value_groups(groups: list, texts) -> list:
    """The VALUES the member's own words give the topic: in each text, the clause holding the whole topic, minus the topic words, is
    the value ("my favourite tea is Earl Grey" -> [earl, grey]). A list of word-group lists, each 1..``MAX_VALUE_WORDS`` words of three
    letters or more; a longer remainder (a sentence, not a value) gives nothing. Why: recall serves a row the member's fact became
    that names the value but not every topic word ("User drinks Earl Grey"); a topic forget that cannot find it says "forgotten"
    while the row is still served (2026-12-06). Pure."""
    out: list = []
    for text in texts or ():
        for clause in _CLAUSE_SPLIT.split(str(text or "")):
            if not row_matches(groups, clause):
                continue
            words = [w for w in dict.fromkeys(_tokens(clause))
                     if w not in _VALUE_STOP and len(w) >= 3 and not any(w in g for g in groups)]
            if 1 <= len(words) <= MAX_VALUE_WORDS:
                v = topic_groups(" ".join(words))
                if v and v not in out:
                    out.append(v)
    return out


def matches(groups: list, values: list, text: str) -> bool:
    """The topic's row: it holds every topic word, or every word of one of the member's own values for it. Pure."""
    return row_matches(groups, text) or any(row_matches(v, text) for v in values or ())


def row_is_topic(groups: list, values: list, text: str, md: Any = None) -> bool:
    """A stored row is the topic's when its text, its retired quote, or the member's own words it was made from (``source_excerpt``,
    the turn the extractor quoted) hold the topic. The excerpt is the member's verbatim turn: a paraphrase ("User likes a black
    tea with bergamot") of "my favourite tea is Earl Grey" carries no topic word in its text but the turn it came from does. Pure."""
    md = md or {}
    return (matches(groups, values, text or "") or row_matches(groups, str(md.get("retire_quote") or ""))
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
    held: int = field(default=0, repr=False)                  # rows recall would serve this member that another member shared: not theirs to erase, withheld
    left: int = field(default=0, repr=False)                  # rows recall would STILL serve after the forget (read back): never "forgotten" while > 0
    residue: bool = field(default=False, repr=False)          # rows gone; only the on-disk scrub did not verify clean (parked for the shadow's replay)
    unverified: bool = field(default=False, repr=False)       # the read-back of what recall serves could not be made: never "forgotten"
    # (the four fields above are left out of the repr: the recorded entry results of test_memory_same_as_main stay byte-identical)
    # what the recall shield withholds while the forget is not complete (memory_tombstones.shield); never compared
    shield_ids: list = field(default_factory=list, compare=False, repr=False)
    shield_groups: list = field(default_factory=list, compare=False, repr=False)


def _preview(text: str) -> str:
    p = " ".join((text or "").split())
    return p if len(p) <= 80 else p[:77].rstrip() + "…"


async def _owned_rows(svc: Any, user_id: str, groups: list, values: tuple = ()) -> list:
    """Every row of the owner's (approved / pending / disputed / superseded) that is the topic's (``row_is_topic``: the whole topic in
    its text, retired quote or source excerpt, or one of the member's own ``values`` for it). RAISES on a store failure: a forget
    must never be confirmed from a read that did not happen."""
    out, seen = [], set()
    for status in ("approved", "pending", "disputed", "superseded"):
        offset = 0
        while True:
            page = await svc.list_by_status(user_id=user_id, status=status, limit=1000, offset=offset, strict=True)
            if not page:
                break
            for r in page:
                md = getattr(r, "metadata", {}) or {}
                if getattr(r, "id", "") in seen or (md.get("user_id") or md.get("wing")) != user_id:
                    continue
                if row_is_topic(groups, values, getattr(r, "text", "") or "", md):
                    seen.add(r.id)
                    out.append(r)
            if len(page) < 1000:
                break
            offset += len(page)
    return out


async def _index_hits(user_id: str, groups: list) -> dict:
    """``{turn_id: text}``: the member's PERSISTED exact-words entries that hold the whole topic (the index outlives a restart
    and the in-process recent turns). RAISES when the index cannot be read."""
    import exact_words

    backend = exact_words.get_backend()
    hits: dict = {}
    for needle in sorted(min(groups, key=len)):     # the narrowest group: "heart", not the eight spellings of "mum"
        for tid, text in await backend.rows_matching(user_id, needle):
            if row_matches(groups, text or ""):
                hits[tid] = text
    return hits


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


async def _withdraw_offers(user_id: str, groups: list, forgotten_texts: list, *, plan_only: bool = False) -> int | list[str]:
    """The pending offers about the topic go with it (QA round 9: "forget that I told you about my sister" left "add Bea (your
    sister) as a contact?" pending, and it was offered twice more): an offer holding the topic words, or one whose proposed name
    was said in a forgotten turn / row. RAISES when the offers could not be read or deleted: the forget is then NOT confirmed
    (``store_down``, the same honest outcome as a failed notes erase) and the member's repeat runs it again."""
    import pending_suggestions

    said = set().union(*(name_keys(t) for t in forgotten_texts)) if forgotten_texts else set()

    def matches(text: str) -> bool:
        # the proposed name, read from the stored slots as written (JSON-escaped: "Zo\u00eb", "O\"Neil"), compared on ONE fold:
        # ANY whole name or part the forgotten words hold withdraws the offer (over-withdrawing is harmless, a survivor is not)
        names = re.findall(r'"name":\s*"((?:[^"\\]|\\.)*)"', text or "")
        return row_matches(groups, text) or any(name_keys(n) & said for n in names)

    gone = await pending_suggestions.withdraw_matching(user_id, matches, **({"plan_only": True} if plan_only else {}))
    if gone and not plan_only:
        logger.info("forget_topic: user=%s offers_withdrawn=%d", user_id, gone)
    return gone


async def forget(svc: Any, user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]" = None) -> Result:
    """Forget the topic. Never raises: a failure is a ``Result`` that says what was and was not done. ``acting``: the snapshot of
    the request when its entry point took one (``execute_intent``); a direct call gets one built HERE, before anything is awaited."""
    if acting is None:
        acting = memory_actor.member(user_id)
    try:
        res = await _forget(svc, user_id, topic, acting=acting)
        _apply_shield(user_id, res)
        return res
    finally:   # any forget drops the member's pending corrections - AFTER their transcript turns went off the record
        try:   # never raises: a failing clear must not replace the forget's own result or exception
            import correction_marker

            correction_marker.forget_user(user_id, reason="forget_topic")
        except Exception as exc:  # noqa: BLE001
            logger.warning("PENDING_CORRECTION clear_failed reason=forget_topic user=%s err=%s", user_id, type(exc).__name__)


def _apply_shield(user_id: str, res: Result) -> None:
    """Make the reply's "I won't bring it up meanwhile" TRUE: a forget that did not complete (not confirmed, a row left, the
    read-back undone) withholds what it found, and the topic itself, from the member's recall (``memory_tombstones.shield``) until a
    forget of the topic completes - which lifts it. Rows another member shared (``held``) are shielded where they are found. Never
    raises."""
    try:
        import memory_tombstones

        if res.store_down or res.failed or res.left or res.unverified:
            memory_tombstones.shield(user_id, ids=res.shield_ids, groups=res.shield_groups)
        elif not res.too_many and res.shield_groups:
            memory_tombstones.unshield(user_id, res.shield_groups)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_topic: recall shield not applied (%s)", type(exc).__name__)


def _same_utterance(a: Any, b: Any) -> bool:
    """Do rows ``a`` and ``b`` come from ONE saved turn (the same ``user_turn_id``, or one ``source_excerpt`` inside the other)? Pure."""
    ma, mb = getattr(a, "metadata", {}) or {}, getattr(b, "metadata", {}) or {}
    ta, tb = str(ma.get("user_turn_id") or ""), str(mb.get("user_turn_id") or "")
    if ta and tb:
        return ta == tb
    ea, eb = str(ma.get("source_excerpt") or "").strip().lower(), str(mb.get("source_excerpt") or "").strip().lower()
    return bool(ea and eb and (ea in eb or eb in ea))


async def _held_rows(svc: Any, user_id: str, groups: list, values: list) -> list:
    """The FAMILY-VISIBLE rows recall serves this member that ANOTHER member stated and that are the topic's: not theirs to erase
    (``MemoryService.erase_rows`` touches owned rows only), so they are withheld from this member instead and the reply says so.
    RAISES on a store failure; [] for a store without the served-rows read."""
    served = getattr(svc, "served_rows", None)
    if served is None:
        return []
    out = []
    for r in await served(user_id, shield=False):
        md = getattr(r, "metadata", {}) or {}
        if (md.get("user_id") or md.get("wing")) == user_id:
            continue
        if row_is_topic(groups, values, getattr(r, "text", "") or "", md):
            out.append(r)
    return out


async def _still_served(svc: Any, user_id: str, groups: list, values: list, skip: set) -> Optional[list]:
    """READ BACK after the forget: the rows recall would still serve this member that are the topic's (``skip``: rows already held).
    None when the store has no served-rows read (a test double). RAISES when the read fails: the forget is then not confirmed."""
    served = getattr(svc, "served_rows", None)
    if served is None:
        return None
    return [r for r in await served(user_id, shield=False)
            if r.id not in skip and row_is_topic(groups, values, getattr(r, "text", "") or "", getattr(r, "metadata", {}) or {})]


async def _forget(svc: Any, user_id: str, topic: str, *, acting: "memory_actor.Acting") -> Result:
    res = Result()
    groups = topic_groups(topic)
    if not groups:
        return res
    res.shield_groups = [groups]
    try:     # an EARLIER forget's registry erase that failed (its durable marker): finish it before this one
        import memory_forget_cascade

        await memory_forget_cascade.retry_pending(user_id)
    except Exception:  # noqa: BLE001 - never raises; a failure leaves the marker for the next healthy pass
        pass
    import turn_forget

    try:
        rows = await _owned_rows(svc, user_id, groups)
        # The member's own VALUES for the topic ("Earl Grey" for "my favourite tea"), from their own words: the recent turns, the rows
        # holding the whole topic and the persisted exact-words index. A row recall serves that names the value but not every topic word
        # is the topic's too (2026-12-06: recall kept serving the tea after a "forgotten" topic forget that found none of it).
        evidence = [t.text for t in turn_forget.turns_matching(user_id, lambda text: row_matches(groups, text))]
        evidence += [getattr(r, "text", "") or "" for r in rows]
        try:
            evidence += list((await _index_hits(user_id, groups)).values())
        except Exception:  # noqa: BLE001 - the words step reads the index again and fails closed there
            pass
        values = value_groups(groups, evidence)
        if values:
            rows = await _owned_rows(svc, user_id, groups, tuple(values))
        held = await _held_rows(svc, user_id, groups, values)
    except Exception as exc:  # noqa: BLE001
        logger.info("forget_topic: store unavailable (%s)", type(exc).__name__)
        res.store_down = True
        return res
    res.shield_groups = [groups, *values]
    res.shield_ids = [r.id for r in rows]
    res.found = len(rows)
    if len(rows) > MAX_ROWS:
        res.too_many = True            # nothing is touched - rows AND words: ask which part
        return res
    # Each found row's HISTORY (``memory_space.chain_of``, #2766's walk) and its same-utterance TWINS (``provenance_answers.twins_of``):
    # the digest's paraphrase one utterance left beside the member's own words, and the earlier value a correction superseded, are the
    # same fact even when their wording holds no topic word. A walk that cannot complete is "could not look": not confirmed.
    hidden_history: list = []          # rows of that history already archived / rejected: not hidden again, erased with the rest
    if rows and hasattr(svc, "list_all_rows_strict"):
        try:
            import memory_space

            import provenance_answers

            have = {r.id for r in rows}
            for r in list(rows):
                chain = await memory_space.chain_of(user_id, r, svc=svc)
                # a twin from the SAME utterance only (its saved turn id, or one excerpt inside the other): the clock-window twin
                # rule ("captured within five minutes, words inside the other's") would take "Asha is 5" with "Asha dislikes
                # mushrooms" - another fact, which a topic forget must never sweep (test_qa7_memory)
                twins = [t for t in await provenance_answers.twins_of(user_id, r, svc=svc, strict=True) if _same_utterance(r, t)]
                for h in [*twins, *chain]:
                    if h.id in have:
                        continue
                    have.add(h.id)
                    status = str((getattr(h, "metadata", {}) or {}).get("status") or "approved").lower()
                    (hidden_history if status in ("archived", "rejected") else rows).append(h)
        except Exception as exc:  # noqa: BLE001
            logger.info("forget_topic: history not complete (%s) - nothing changed", type(exc).__name__)
            res.store_down = True
            return res
        res.shield_ids = [r.id for r in rows] + [h.id for h in hidden_history]
        res.found = len(rows)
    if held:
        res.held = len(held)
        import memory_tombstones

        memory_tombstones.shield(user_id, ids=[r.id for r in held], held=True)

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

    async def _words_plan() -> dict:
        import exact_words

        hits = await _index_hits(user_id, groups)
        import conversation_notes
        import memory_value_registry
        import value_correction

        indexed = list(hits.values())
        found = await exact_words.words_plan(user_id, [*said, *indexed], list(hits))
        found["notes"] = await conversation_notes.erase_topic(user_id, lambda text: row_matches(groups, text), plan_only=True) or ()
        found["offers"] = await _withdraw_offers(user_id, groups, said + indexed + [r.text or "" for r in rows], plan_only=True) or ()
        found["values"] = await memory_value_registry.erase_topic(
            user_id, row_ids=[r.id for r in rows], name_matches=lambda name: any(row_matches([g], name) for g in groups),
            turn_ids=[value_correction.turn_id_of(user_id, t) for t in said + indexed], plan_only=True) or ()
        return found

    try:    # PARK FIRST (os_shadow.plan_erase): the rows, the index turns and the transcript turns this forget will touch, before any step
        plan = await os_shadow.plan_erase(user_id, rows=[r.id for r in rows] + [h.id for h in hidden_history], words=_words_plan)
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
        await _withdraw_offers(user_id, groups, said + indexed + [getattr(r, "text", "") or "" for r in rows])
    except Exception as exc:  # noqa: BLE001 - not confirmed: an offer about the topic may still be pending
        plan.failed()
        logger.warning("forget_topic: pending offers not withdrawn (%s) - not confirmed", type(exc).__name__)
        try:        # "I won't bring it up meanwhile": the offer reads (pending_suggestions) withhold what a tombstone names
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
    row_texts = [getattr(r, "text", "") or "" for r in rows]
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

        await memory_value_registry.erase_topic(user_id, row_ids=[r.id for r in rows],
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
    archived: list = []
    for r in rows:
        try:
            ref = await svc.review(r.id, decision="archive", actor=user_id, note="forget_topic", acting=acting)
        except Exception as exc:  # noqa: BLE001
            plan.failed()
            logger.warning("forget_topic: archive failed (%s)", type(exc).__name__)
            ref = None
        if ref is None:
            plan.failed()
            res.failed += 1            # never erased on top of a failed archive: it stays hidden-or-recalled, and is SAID
        else:
            archived.append(r)
    carried = turn_forget.unerased(user_id)      # rows an earlier, unconfirmed forget of this member already hid
    erase_ids = list(dict.fromkeys([r.id for r in archived] + [h.id for h in hidden_history] + carried))
    failed_before_erase = plan.has_failed
    if erase_ids and hasattr(svc, "erase_rows"):
        try:
            from memory_service import physical_erase_enabled

            if physical_erase_enabled():
                erased = await svc.erase_rows(user_id, erase_ids, actor=user_id, reason="forgotten by request (topic)", acting=acting)
                plan.note_erase(result=erased)
                # the rows are DELETED; only the on-disk scrub did not verify clean (MEMORY_PHYSICAL_ERASE incomplete). The plan stays
                # parked for the shadow's replay (note_erase), but this is not "couldn't reach my notes" (2026-12-06: the erase ran,
                # ``reason=erased``, and the reply still said the notes were unreachable)
                res.residue = isinstance(erased, dict) and (erased.get("physical") or {}).get("ok") is False
                await turn_forget.clear_unerased(user_id)
                res.finished_earlier = len(carried)
        except Exception as exc:  # noqa: BLE001 - archived rows are hidden from every read either way
            plan.failed()
            res.residue = False
            logger.warning("forget_topic: physical erase failed (%s) - rows stay archived", type(exc).__name__)
            if await turn_forget.keep_unerased(user_id, erase_ids, exc):
                # ... but NOT when the Zoe OS shadow could not confirm (os_shadow.py): the forget is not confirmed, and the member's
                # repeat finishes these same rows
                res.store_down = True
                return res
    # READ BACK what recall would still serve this member about the topic: "forgotten" only when nothing is (a row the lookups above
    # could not see, a row an eraser kept). A read-back that cannot be made is never "forgotten" either.
    try:
        left = await _still_served(svc, user_id, groups, values, {r.id for r in held})
    except Exception as exc:  # noqa: BLE001
        plan.failed()          # not confirmed: the plan stays parked (its replay is idempotent)
        logger.warning("forget_topic: read-back failed (%s) - not confirmed", type(exc).__name__)
        res.unverified, left = True, []
    if left:
        res.left = len(left)
        res.shield_ids += [r.id for r in left]
    if plan.has_failed and not res.failed and not (res.residue and not failed_before_erase):
        res.store_down = True
        return res
    if not res.failed:
        await plan.ok()      # every step confirmed: the plan leaves the park (any return above left it for the shadow's replay)
    res.forgotten = len(archived)
    if archived:
        res.preview = _preview(archived[0].text)
    logger.info("forget_topic: user=%s found=%d forgotten=%d failed=%d retracted=%d words=%d held=%d left=%d residue=%d unverified=%d",
                user_id, res.found, res.forgotten, res.failed, res.turns_retracted, res.words_erased, res.held, res.left,
                int(res.residue), int(res.unverified))
    return res


def reply(res: Result, topic: str) -> str:
    """The honest sentence for a ``Result``."""
    if res.store_down:
        return ("I couldn't reach my notes just now, so I can't say that's forgotten. "
                "I won't bring it up meanwhile - please tell me again in a moment.")
    if res.too_many:
        return (f"That touches {res.found} things I've saved, so I haven't forgotten any of it. "
                "Tell me which part (a few more words) and I'll forget just that.")
    held = (" Something someone else in the household shared about that is theirs, so I can't delete it, "
            "but I'll leave it out of what I bring up with you.") if res.held else ""
    if res.left or res.unverified:
        # the read-back: recall would still serve something about the topic (or could not be checked) - never "forgotten"
        why = "something about that is still saved" if res.left else "I couldn't double-check my notes just now"
        lead = (f"I removed {res.forgotten} thing{'s' if res.forgotten != 1 else ''}, but {why}" if res.forgotten
                else why[:1].upper() + why[1:])
        return (f"{lead}, so I can't say it's all forgotten yet. "
                "I won't bring it up meanwhile - say it again in a minute and I'll finish." + held)
    tidy = " A few leftover traces are still being cleared from storage." if res.residue else ""
    if not res.found:
        if res.turns_retracted or res.words_erased or res.finished_earlier:
            # it was said but not filed yet (the capture runs minutes behind): it is forgotten, never "nothing saved" (QA round 8)
            return "Done — I've forgotten what you told me about that, so it won't be kept. Nothing else was changed." + tidy + held
        if res.held:
            return held.strip()
        return "I couldn't find anything saved about that, so nothing was changed."
    if res.failed and not res.forgotten:
        return ("I found it but couldn't remove it just now, so it's still saved. "
                "Say it again in a minute and I'll finish.")
    if res.failed:
        return (f"I forgot {res.forgotten} of the {res.found} things, but couldn't remove {res.failed} just now, "
                "so that part is still saved. Say it again in a minute and I'll finish.")
    more = res.forgotten - 1
    tail = f" (and {more} more)" if more > 0 else ""
    return f"Done — I forgot: \"{res.preview}\"{tail}." + tidy + held


async def execute(user_id: str, topic: str, *, acting: "Optional[memory_actor.Acting]" = None) -> str:
    """The ``memory_forget_entity`` intent with a ``topic`` slot. Guests have no memory store: fail closed. ``acting``: the
    snapshot of the request when its entry point took one; a direct call gets one built in ``forget``, before it awaits."""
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
    return reply(await forget(svc, user_id, topic, acting=acting), topic)

