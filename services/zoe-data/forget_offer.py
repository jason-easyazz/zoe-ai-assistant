"""The question a forget asks when its words matched no row but name something the member HAS saved (#3163, Stage 1 of #3043).

"forget what I said about my neighbour saving up" against "User's neighbour Orlith is secretly saving for a wooden boat" (invented): the
word match finds nothing, and the truth floor (``forget_topic.nothing_saved_floor``) knows a row names "neighbour". Instead of the dead end
Zoe says what she found and asks; a clear yes in the NEXT turn forgets THAT row. No eraser, marker or flag of its own:

* ``ask`` takes the floor's own candidates (``forget_topic.rows_naming``: the member's own rows) and only narrows them. Any candidate that
  is locked, pending or disputed, or more than ``forget_topic.MAX_ROWS`` of them: no question, the fixed sentence stands. Shared, replaced
  and already forgotten rows are never offered.
* it reads a fact out to its OWNER alone: a typed turn of their own account, or a spoken one whose own voice / PIN replay / session proves
  them (``routers.voice_tts.VoicePrincipal.proven``; being signed in at the panel is not enough). Spoken, a private row is not read out
  (``memories_voice.wall_safe``), so there is no question either.
* the erase is the Memories page's (``memory_space.forget_row``: one row by id, its twins and history, ownership and lock checked again).
* ``ZOE_FORGET_ALIAS_SWEEP=offer`` turns it on (``forget_route.offers_on``): that flag already decides what a forget may ask back.

One question per conversation (a panel, a chat), in this process only, for ``TTL_S``. The next turn there answers it or ends it, whatever
it says: a wrong delete is worse than a miss, so what is not a clear yes removes nothing. Counts only are logged."""
from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

TTL_S = 120.0
SHOWN = 3
TEXT_CHARS = 120
MAX_OPEN = 64
TIER = "forget_offer"

KEPT_REPLY = "Okay, I'll leave it. Nothing was removed."
DONE_REPLY = "Done - I've forgotten that."
CHANGED_REPLY = "That has changed since I asked, so I've left it alone. Nothing was removed."
UNCLEAR_REPLY = "I wasn't sure that was a yes, so nothing was removed. Ask me again if you want it forgotten."
WHICH_REPLY = "I can only forget one of those at a time, so nothing was removed. Ask me again and say which one."
RETRY_REPLY = "I couldn't finish forgetting that just now, so it could still come up. Shall I try again?"


@dataclass
class Offer:
    user: str
    rows: list              # [(row id, stored text)]: what was read out, in that order
    until: float
    retry: bool = False     # the erase started and did not finish: the row may be hidden already


@dataclass
class _Turn:
    place: str
    spoken: bool
    asked: bool = False


_OPEN: "dict[str, Offer]" = {}       # place (panel id / chat session id) -> Offer
_TURN: "contextvars.ContextVar[Optional[_Turn]]" = contextvars.ContextVar("zoe_forget_offer_turn", default=None)


# -- where a question may be asked -----------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def may_ask(place: str, *, spoken: bool):
    """A lane that knows the words are the member's own, and hands its NEXT turn to ``heard``, runs its forget in here. Anywhere else
    ``ask`` asks nothing. ``place`` "": not this turn."""
    token = _TURN.set(_Turn(str(place), spoken) if place else None)
    try:
        yield
    finally:
        _TURN.reset(token)


def pause() -> None:
    """The rest of this turn's forget asks nothing here (``memories_voice.forget_fact`` has its own questions)."""
    _TURN.set(None)


def asked() -> bool:
    turn = _TURN.get()
    return turn is not None and turn.asked


def drop(place: str) -> None:
    _OPEN.pop(str(place), None)


def drop_user(user_id: str) -> None:
    """A member delete: their open questions hold their words."""
    for place in [p for p, o in _OPEN.items() if o.user == user_id]:
        del _OPEN[place]


def _peek(place: str) -> Optional[Offer]:
    now = time.monotonic()
    for gone in [p for p, o in _OPEN.items() if now >= o.until]:
        del _OPEN[gone]
    return _OPEN.get(str(place))


def _open(place: str, offer: Offer) -> None:
    _OPEN.pop(str(place), None)
    _OPEN[str(place)] = offer
    while len(_OPEN) > MAX_OPEN:
        del _OPEN[next(iter(_OPEN))]


# -- the question ----------------------------------------------------------------------------------------------------------------------

def _meta(row: Any) -> dict:
    return getattr(row, "metadata", {}) or {}


def _status(row: Any) -> str:
    return str(_meta(row).get("status") or "approved").lower()


def _shared(row: Any) -> bool:
    return str(_meta(row).get("visibility") or "").strip().lower() == "family"


def _said(text: str) -> str:
    import memories_voice
    import provenance_answers as pa

    said = memories_voice.second(text)
    if said.split()[:1] == text.lower().split()[:1]:      # nothing was rewritten there: a fact that opens on a name keeps its capital
        said = text.strip()[:1] + said[1:]
    return pa.trim(said, TEXT_CHARS).rstrip(" .")


def _question(rows: list, found: int) -> str:
    if len(rows) == 1:
        return f"I haven't removed anything yet. I found this: {_said(rows[0][1])}. Shall I forget it?"
    newest = f", and these are the newest {len(rows)}" if found > len(rows) else ""
    listed = " ".join(f"{word}: {_said(text)}." for word, (_id, text) in zip(("First", "Second", "Third"), rows))
    return f"I haven't removed anything yet. I found {found} things it could be{newest}. {listed} Which one should I forget?"


async def ask(svc: Any, user_id: str, words: str, rows: Optional[list] = None) -> str:
    """The question for a forget of ``words`` that matched nothing, or "" (the caller's fixed sentence stands). ``rows``: the floor's read,
    when the caller has it. Removes nothing. Never raises."""
    turn = _TURN.get()
    if turn is None:
        return ""
    try:
        import forget_topic
        import memories_voice
        import memory_space
        import provenance_answers as pa
        from user_filters import is_unidentified

        if is_unidentified(user_id):
            return ""
        rows = await forget_topic._floor_rows(svc, user_id) if rows is None else rows
        named = await forget_topic._spend(None, len(rows), forget_topic.rows_naming, user_id, forget_topic.lead_words(words), list(rows))
        if not named or len(named) > forget_topic.MAX_ROWS or any(_status(r) in ("pending", "disputed") for r in named):
            return ""
        if await memory_space.any_locked(user_id, named):
            return ""
        mine = await pa._drop_forgotten(user_id, [r for r in named if _status(r) == "approved" and not _shared(r)], pa._row_words)
        mine.sort(key=lambda r: -(pa._row_epoch(_meta(r)) or 0.0))
        facts, covered = [], set()
        for row in mine:            # two wordings of one fact are one choice: the erase takes a row's twins with it
            if row.id not in covered:
                covered |= {t.id for t in await pa.twins_of(user_id, row, svc=svc, strict=True, candidates=mine)}
                facts.append((row.id, row.text or ""))
        if not facts or (turn.spoken and not all(memories_voice.wall_safe(text) for _id, text in facts)):
            return ""
        question = _question(facts[:SHOWN], len(facts))
        _open(turn.place, Offer(user_id, facts[:SHOWN], time.monotonic() + TTL_S))
        turn.asked = True
        logger.info("FORGET_OFFER asked user=%s found=%d", user_id, len(facts))
        return question
    except Exception as exc:  # noqa: BLE001 - the fixed sentence is true whatever failed here
        logger.info("FORGET_OFFER not asked (%s)", type(exc).__name__)
        return ""


# -- the answer ------------------------------------------------------------------------------------------------------------------------

_DO_IT_RE = re.compile(r"\b(?P<verb>forget|delete|remove|erase)\s+(?:it|that|this)(?:\s+one)?(?:[\s,]+(?:please|thanks|thank\s+you|now))*\W*$", re.I)
_KEEP_RE = re.compile(r"^\W*(?:no+[\s,.]+)?(?:never\s*mind|cancel(?:\s+that)?|leave\s+(?:it|that)|keep\s+(?:it|that))(?:[\s,]+(?:please|thanks|then))*\W*$", re.I)
_CLEAR_YES = frozenset({"yes", "yeah", "yep", "yup", "sure", "absolutely", "definitely"})
#: words the shared yes/no rule (``intent_router._offer_reply_kind``, made for "add X as a contact?") takes as part of a yes
_NOT_A_YES = frozenset({"add", "save", "maybe", "later", "need", "worry", "contact", "contacts"})
_GO_AHEAD_RE = re.compile(r"\b(?:go\s+ahead|do\s+it|please\s+do)\b", re.I)
_ORDINALS = {"first": 0, "1st": 0, "1": 0, "second": 1, "2nd": 1, "2": 1, "two": 1, "third": 2, "3rd": 2, "3": 2, "three": 2}
_PICK_FILLER = frozenset("the one number option please yes yeah ok okay just only forget delete remove erase it's its".split())
_ALL_RE = re.compile(r"^\W*(?:yes[\s,]+)?(?:(?:forget|delete|remove|erase)\s+)?(?:both|all|them\s+all|everything)(?:\s+(?:of\s+)?(?:them|those))?(?:\s+please)?\W*$", re.I)


def _yes_no(text: str) -> str:
    """``"yes"`` | ``"no"`` | ``"unclear"`` | ``""`` (no answer at all). "forget it" alone also means "never mind": unclear. Pure."""
    import intent_router as ir

    if _KEEP_RE.match(text):
        return "no"
    verb = _DO_IT_RE.search(text)
    rest = text[:verb.start()] if verb else text
    tokens = ir._offer_reply_tokens(rest)
    hard = bool(verb) and verb.group("verb").lower() != "forget"
    if verb and not rest.strip():
        return "yes" if hard and "?" not in text else "unclear"
    kind = ir._offer_reply_kind(rest, "")
    if kind != "accept":
        return "no" if kind == "dismiss" else ""
    if "?" in text or _NOT_A_YES & set(tokens):
        return "unclear"
    clear = _CLEAR_YES & set(tokens) or hard or (verb and "please" in tokens) or _GO_AHEAD_RE.search(rest)
    return "yes" if clear else "unclear"


def _pick(text: str, count: int) -> Optional[int]:
    """The place in the list an ordinal names ("the second one", "number one"), or None. Nothing but the choice may be said. Pure."""
    import intent_router as ir

    tokens = ir._offer_reply_tokens(text)
    if "?" in text or any(t not in _ORDINALS and t not in _PICK_FILLER for t in tokens):
        return None
    named = {_ORDINALS[t] for t in tokens if t in _ORDINALS}
    if not named and [t for t in tokens if t != "please"] in (["one"], ["number", "one"], ["option", "one"]):
        named = {0}
    n = named.pop() if len(named) == 1 else None
    return n if n is not None and n < count else None


def _described(text: str, rows: list) -> Optional[int]:
    """The ONE listed fact a short description fits ("the boat one"): every content word of it is in that fact, none in another. Pure."""
    import forget_topic

    want = {w for w in forget_topic._tokens(text) if w not in forget_topic._STOP and w not in _PICK_FILLER}
    if not want or "?" in text or len(text.split()) > 6:
        return None
    have = [n for n, (_id, stored) in enumerate(rows) if want & set(forget_topic._tokens(stored))]
    return have[0] if len(have) == 1 and want <= set(forget_topic._tokens(rows[have[0]][1])) else None


def _read(offer: Offer, text: str) -> tuple:
    """``(kind, n)``: ``yes`` (row ``n``) | ``no`` | ``unclear`` | ``narrow`` (ask about row ``n`` alone) | ``""`` (not an answer). Pure."""
    text = (text or "").replace("’", "'").strip()
    kind = _yes_no(text)
    if len(offer.rows) == 1 or kind == "no":
        return kind, 0
    n = _pick(text, len(offer.rows))
    if n is not None:
        return "yes", n
    if kind or _ALL_RE.match(text):
        return "unclear", 0
    n = _described(text, offer.rows)
    return ("narrow", n) if n is not None else ("", 0)


async def heard(place: str, text: str) -> str:
    """What this turn is to the question open at ``place`` (``_read``'s kind; "" = nothing open, or the member moved on and the question is
    over). Every turn of a lane that may ask comes here first. Erases nothing."""
    if _peek(place) is None:
        return ""
    import provenance_answers as pa

    await pa._speculation_barrier()       # a spoken turn that may still be taken back neither answers nor ends it
    offer = _peek(place)
    kind = _read(offer, text)[0] if offer is not None else ""
    if not kind:
        drop(place)
    return kind


async def answer(place: str, text: str, user_id: str, *, session_id: str = "", speaker_verified: Optional[bool] = None) -> Optional[Any]:
    """The ``DispatchResult`` for a turn ``heard`` read as an answer, or None when the question was not this person's (their words are then
    an ordinary turn). The question is over either way; what is asked back here is a new one. Never raises."""
    offer = _peek(place)
    kind, n = _read(offer, text) if offer is not None else ("", 0)
    drop(place)
    if not kind:
        return None
    if speaker_verified is False:
        from provenance_answers import UNVERIFIED_SPEAKER_REPLY

        return _result(UNVERIFIED_SPEAKER_REPLY)
    if kind == "no" and not user_id:                      # a voice nobody placed: a "no" needs no name, and removes nothing
        return _result(KEPT_REPLY)
    if offer.user != user_id:
        return None
    if kind == "no":
        reply = KEPT_REPLY
    elif kind == "unclear":
        reply = UNCLEAR_REPLY if len(offer.rows) == 1 else WHICH_REPLY
    elif kind == "narrow":
        reply = _question([offer.rows[n]], 1)
        _open(place, Offer(user_id, [offer.rows[n]], time.monotonic() + TTL_S))
    else:
        reply, again = await _forget(user_id, *offer.rows[n], retry=offer.retry)
        if again:
            _open(place, Offer(user_id, [offer.rows[n]], time.monotonic() + TTL_S, retry=True))
    logger.info("FORGET_OFFER answer=%s user=%s", kind, user_id)
    try:
        import memory_provenance as mp

        mp.note_user_turn(user_id, text, session_id)      # "forget that" counts turns (``fast_tiers._provenance_tier``)
        mp.note_direct_reply(user_id, TIER, session_id, domain="memory")
    except Exception as exc:  # noqa: BLE001 - bookkeeping
        logger.warning("FORGET_OFFER turn not recorded (%s)", type(exc).__name__)
    return _result(reply)


def _result(reply: str) -> Any:
    import expert_dispatch

    return expert_dispatch.DispatchResult(domain="memory", reply=reply, intent="memory_forget_entity", tier=TIER, forget_claimed=True)


async def _forget(user_id: str, row_id: str, text: str, *, retry: bool) -> tuple:
    """Forget the row the member said yes to through the Memories page's forget, unless it is no longer what was read out to them:
    ``(reply, may be tried again)``."""
    import forget_route
    import intent_router
    import memory_space
    import provenance_answers as pa
    import turn_forget

    try:
        svc = pa._svc_default()
        if not retry:
            row = await memory_space._read_target(svc, row_id)
            if row is None or not pa._owns(_meta(row), user_id) or _status(row) != "approved" or _shared(row) or (row.text or "") != text:
                return CHANGED_REPLY, False
        async with forget_route.exit_rules(user_id):
            await intent_router._note_forget_session(user_id)
            done = await memory_space.forget_row(user_id, row_id, svc=svc)
            if done == "forgotten" or (done == "gone" and retry):
                turn_forget.finished(text)
                return DONE_REPLY, False
        return (memory_space.LOCKED_REPLY if done == "protected" else CHANGED_REPLY), False
    except Exception as exc:  # noqa: BLE001 - "forgotten" is never said of an erase that did not finish
        logger.warning("FORGET_OFFER erase did not finish (%s)", type(exc).__name__)
        return RETRY_REPLY, True
