""""Forget that" means the owner's PREVIOUS TURN - never "the newest memory write" (QA round 3b, 2026-11-07).

The bug. ``memory_forget_last`` used to retract the newest memory WRITE of the last 10 minutes. The post-turn capture (regex
extractor + the LLM turn digest + the person extractors) runs 10-30 minutes behind an active chat, so the newest write was
almost never what the owner had just said: "i secretly hate the colour of our kitchen" -> "forget that" erased an unrelated,
important row about a relative's fall, and the kitchen fact landed later anyway. And "no, don't remember that, forget that"
answered by the brain left the previous turn's capture running, so both rows were stored and survived three forgets.

The contract here:

* Every saved user turn is noted (``note_user_turn``, called from ``routers/chat._save_chat_message`` - every lane saves its
  user turns there) as one turn INSTANCE with its own id (``Turn.tid``): the same words said twice are two turns. The text is
  kept in-process for ``TURN_TTL_S`` only, at most ``_MAX_TURNS`` per user.
* ``previous_turn`` is the newest noted turn that is not itself a forget command: what "forget that" points at.
* ``retract`` installs the WALL for that turn instance for ``RETRACT_TTL_S`` (longer than the worst measured capture lag):
  ``blocks_write`` refuses every write that turn's capture makes. The capture runs inside ``capture_scope`` (a context
  variable ``routers/chat`` sets around the capture passes; asyncio tasks inherit it, so the digest's late write carries it),
  which names the turn INSTANCE it captures - another turn's capture, even one with the same words, is never blocked. A write
  made outside any capture scope is refused only when its evidence excerpt IS a retracted turn's words.
  ``MemoryService.ingest`` and ``MemoryService.review(edit)`` consult it (an explicit re-teach by the owner is exempt, exactly
  like the forget ledger).
* ``rows_from_turn`` finds the rows already written FROM that turn: its ``user_turn_id`` hash, or a source excerpt that is
  exactly the turn's words (never "contains" - a longer turn that merely includes the words is another turn), and never a
  row written before the turn was said.
* ``mark_forgotten`` drops the turn's words from the notes, ONLY once every row was removed: until then the target stays, so
  "forget that" again retries the same turn (a store failure must never leave rows behind a "done").

In-process only: a restart drops the notes (and also kills every in-flight capture), so "forget that" after a restart finds no
turn and asks which thing to forget instead of guessing. The durable half (the nightly digest re-reading ``chat_messages``) is
``exact_words.forget_transcript``, which flags the saved turn ``off_record``.
"""
from __future__ import annotations

import memory_actor
import contextvars
import hashlib
import itertools
import logging
import re
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: How long a saved user turn stays a "forget that" target.
TURN_TTL_S = 1800.0
#: How long a retracted turn's capture is refused (the measured capture lag reached 30+ minutes, QA round 3b).
RETRACT_TTL_S = 6 * 3600.0
#: A row is "from" a turn only if it was written no earlier than this before the turn was saved (clock slack).
ROW_SLACK_S = 5.0
#: How many recent rows (per status) are read when looking for a turn's rows.
SCAN_LIMIT = 200
_MAX_USERS = 512
_MAX_TURNS = 6
_MAX_RETRACTED = 16

_LOCK = threading.Lock()
_IDS = itertools.count(1)


@dataclass
class Turn:
    text: str
    ts: float
    h: str
    tid: int = 0


@dataclass(frozen=True)
class _Retracted:
    tid: int
    h: str
    until: float


_turns: "OrderedDict[str, deque]" = OrderedDict()
_retracted: "OrderedDict[str, list]" = OrderedDict()
_held: dict = {}      # {id(held_walls): (user_id, its walls)} - up only while that forget runs
# (user_id, turn instance id or 0 when the turn was never noted, turn hash) of the capture running in this context
_CAPTURE: contextvars.ContextVar = contextvars.ContextVar("zoe_turn_forget_capture", default=None)


def _now(now: Optional[float]) -> float:
    return time.time() if now is None else float(now)


def norm(text: str) -> str:
    t = (text or "").replace("’", "'").replace("‘", "'").lower()
    return re.sub(r"\s+", " ", t).strip(" \t\r\n.,!?;:\"'")


def turn_hash(text: str) -> str:
    return hashlib.sha1(norm(text).encode("utf-8", "ignore")).hexdigest()[:20]


def extractor_turn_ids(text: str) -> frozenset:
    """The ``user_turn_id`` prefixes the per-turn writers mint for ``text`` (``memory_extractor`` / ``memory_digest``:
    ``sha1(message)[:16]``, on the raw and on the stripped message)."""
    out = set()
    for variant in {text or "", (text or "").strip()}:
        if variant:
            out.add(hashlib.sha1(variant.encode("utf-8", "ignore")).hexdigest()[:16])
    return frozenset(out)


def _tracked(user_id: Optional[str]) -> bool:
    try:
        from user_filters import is_unidentified

        return not is_unidentified(user_id)
    except Exception:  # noqa: BLE001
        return bool((user_id or "").strip()) and (user_id or "").strip().lower() != "guest"


def is_forget_turn(text: str) -> bool:
    """Is ``text`` itself a retraction ("forget that", "no, don't remember that", "... forget that please")? Never raises."""
    t = (text or "").strip()
    if not t:
        return False
    try:
        import memory_quality

        if memory_quality.is_forget_command(t) or memory_quality.has_forget_wording(t):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from intent_router import _FORGET_LAST_RE

        return bool(_FORGET_LAST_RE.match(t))
    except Exception:  # noqa: BLE001
        return False


def instruction_patterns() -> list:
    """The compiled patterns ``is_forget_instruction`` decides by (through ``is_forget_turn``, ``memory_quality``, ``forget_topic``
    and ``intent_router``): ONE list, so a reader that needs a coarse prefilter (``scripts/maintenance/forget_command_rows_audit.py``)
    derives it from the detector itself instead of keeping a second word list. Pinned: blanking every pattern here makes the
    detector accept nothing (``tests/test_forget_command_rows_audit.py``)."""
    import forget_topic
    import memory_quality
    from intent_router import _FORGET_ENTITY_RE, _FORGET_LAST_RE

    return [memory_quality._FORGET_WHOLE_RE, memory_quality._FORGET_I_SAID_RE, memory_quality._FORGET_CLAUSE_RE,
            _FORGET_LAST_RE, _FORGET_ENTITY_RE, forget_topic._TOPIC_RE, forget_topic._CLAUSE_RE]


def is_forget_instruction(text: str) -> bool:
    """Is ``text`` a FORGET COMMAND of any kind: a short retraction of the previous turn (``is_forget_turn``, bounded by
    ``memory_quality.FORGET_MAX_WORDS`` exactly as the chat capture bounds it), a TOPIC forget ("forget that I told you about
    my brother", ``forget_topic.parse``) or an ENTITY forget ("forget everything about Dana", ``intent_router._FORGET_ENTITY_RE``)?
    The union of the existing detectors, no pattern of its own. Pure; never raises.

    Such a turn is an instruction, never a fact: its saved row is flagged off the record and every transcript reader skips it
    (QA round 10a: a topic forget writes no ledger entry, so idle consolidation re-mined the command itself into "the user told
    Zoe about their brother", and Zoe then reported "a record of a past conversation about him")."""
    t = (text or "").strip()
    if not t:
        return False
    try:
        import memory_quality

        if len(t.split()) <= memory_quality.FORGET_MAX_WORDS and is_forget_turn(t):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        import forget_topic

        if forget_topic.parse(t) is not None:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from intent_router import _FORGET_ENTITY_RE

        return bool(_FORGET_ENTITY_RE.match(t))
    except Exception:  # noqa: BLE001
        return False


#: what the forgets of THIS request have finished forgetting (``forget_route.exit_rules`` opens it and reads it); None = nobody is asking
_FINISHED: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("zoe_forgets_finished", default=None)


def finished(words: str) -> None:
    """A forget handler says WHAT it has just forgotten (the topic, the note's or the turn's words), once every step held: never a refusal, a
    "couldn't find it" or a forget that stopped half way. It cleans nothing up itself: the route's exit does. Never raises."""
    said = _FINISHED.get()
    if said is not None and (words or "").strip():
        said.append(words)


def claimed(text: str) -> bool:
    """Does the forget route answer this turn (``forget_route.decide``, the one place that says so)? What a caller of the detectors above adds to
    them: "could you forget that?" is a command none of them reads. They are never widened for it: every other caller would then treat a
    dismissal nobody answered ("could you forget about dinner") as a command too. Never raises."""
    try:
        import forget_route

        return forget_route.decide(text) is not None
    except Exception:  # noqa: BLE001
        return False


# ── the turn notes ───────────────────────────────────────────────────────────────────────────────────────────────────

def note_user_turn(user_id: Optional[str], text: str, *, now: Optional[float] = None) -> None:
    """Record a saved USER turn. Only identified users; a repeat of the newest turn (the voice lane saves its turn twice) is
    one turn. Never raises."""
    try:
        clean = (text or "").strip()
        if not clean or not _tracked(user_id):
            return
        t = _now(now)
        h = turn_hash(clean)
        with _LOCK:
            dq = _turns.get(user_id)
            if dq is None:
                dq = _turns[user_id] = deque(maxlen=_MAX_TURNS)
                while len(_turns) > _MAX_USERS:
                    _turns.popitem(last=False)
            _turns.move_to_end(user_id)
            if dq and dq[-1].h == h and dq[-1].text:
                return
            dq.append(Turn(clean, t, h, next(_IDS)))
    except Exception:  # noqa: BLE001 - bookkeeping must never lose a turn
        logger.debug("turn_forget.note_user_turn failed", exc_info=True)


def previous_turn(user_id: Optional[str], *, now: Optional[float] = None) -> Optional[Turn]:
    """The owner's newest saved turn that is not itself a forget command (within ``TURN_TTL_S``), or None. Skipped: a retraction
    (``is_forget_turn``) and a turn the forget route claims (``claimed``), nothing wider: every turn walked past puts the forget on an OLDER
    fact, so a dismissal ("forget about dinner") stays the target and "forget that" after it erases nothing. A turn already fully
    forgotten comes back with ``text == ""`` - a second "forget that" must answer "already forgotten", never walk on to the
    turn before it."""
    t = _now(now)
    with _LOCK:
        turns = list(_turns.get(user_id or "") or ())
    for turn in reversed(turns):
        if t - turn.ts > TURN_TTL_S:
            return None
        if turn.text and (is_forget_turn(turn.text) or claimed(turn.text)):
            continue
        return Turn(turn.text, turn.ts, turn.h, turn.tid)
    return None


def turns_matching(user_id: Optional[str], predicate, *, now: Optional[float] = None) -> list:
    """The owner's noted turns (within ``TURN_TTL_S``) whose words satisfy ``predicate`` - the turns a TOPIC forget retracts. Never a
    forget command of ANY kind (``is_forget_instruction`` or ``claimed``, not only a short retraction): chat notes the request itself before the
    forget runs, and "forget what I told you about X's plan" holds every word of its own topic, so it was retracted as if it were
    the fact and the reply said "Done" with the fact untouched (#3156). Copies; never raises."""
    try:
        t = _now(now)
        with _LOCK:
            turns = list(_turns.get(user_id or "") or ())
        return [Turn(x.text, x.ts, x.h, x.tid) for x in turns
                if x.text and t - x.ts <= TURN_TTL_S and not is_forget_turn(x.text) and predicate(x.text)
                and not is_forget_instruction(x.text) and not claimed(x.text)]
    except Exception:  # noqa: BLE001
        return []


def _newest_tid(user_id: str, h: str) -> int:
    with _LOCK:
        for turn in reversed(list(_turns.get(user_id) or ())):
            if turn.h == h:
                return turn.tid
    return 0


# ── retraction ───────────────────────────────────────────────────────────────────────────────────────────────────────

def retract(user_id: str, turn: Turn, *, now: Optional[float] = None) -> None:
    """Install the wall for this turn INSTANCE: its pending capture never lands. Idempotent; the words stay in the notes until
    ``mark_forgotten`` (so a failed cleanup can be retried). Never raises."""
    try:
        t = _now(now)
        with _LOCK:
            live = [e for e in (_retracted.get(user_id) or []) if e.until >= t and e.tid != turn.tid]
            live.append(_Retracted(turn.tid, turn.h, t + RETRACT_TTL_S))
            _retracted[user_id] = live[-_MAX_RETRACTED:]
            _retracted.move_to_end(user_id)
            while len(_retracted) > _MAX_USERS:
                _retracted.popitem(last=False)
        logger.info("TURN_FORGET user=%s retracted=1", user_id)
        import correction_marker

        correction_marker.forget_user(user_id, reason="forget_turn")   # any forget drops the member's pending corrections
    except Exception:  # noqa: BLE001
        logger.warning("turn_forget.retract failed", exc_info=True)


class held_walls:
    """``with held_walls(user_id) as walls:`` the TEMPORARY walls of one forget that is still finding out whether it can say "done".
    ``walls.put(turns)`` refuses those turns' late writes exactly as ``retract`` does and does nothing else (no marker cleared, no
    standing wall replaced or pushed out, nothing logged as retracted); leaving the block, on any path, takes every one down. What the
    forget really retracted has its own wall (``retract``) by then. ``checking``: the forget has changed nothing yet."""

    def __init__(self, user_id: str) -> None:
        self._user, self._mine, self.checking = user_id, [], False

    def __enter__(self) -> "held_walls":
        return self

    def put(self, turns: list) -> None:
        until = _now(None) + RETRACT_TTL_S
        self._mine += [_Retracted(t.tid, t.h, until) for t in turns]
        with _LOCK:
            _held[id(self)] = (self._user, tuple(self._mine))

    def __exit__(self, *exc: Any) -> None:
        with _LOCK:
            _held.pop(id(self), None)


def mark_forgotten(user_id: str, turn: Turn) -> None:
    """Every row of the turn is gone: drop its words from the notes (it keeps its slot - it IS still the previous turn)."""
    with _LOCK:
        for tr in _turns.get(user_id) or ():
            if tr.tid == turn.tid:
                tr.text = ""
    try:  # the rows are flagged off the record by now: clear the pending corrections AGAIN, after the flagging (retract
        import correction_marker  # cleared them before it; a marker set in between must not outlive the forget)

        correction_marker.forget_user(user_id, reason="forget_turn")
    except Exception:  # noqa: BLE001
        logger.warning("turn_forget.mark_forgotten: marker clear failed", exc_info=True)


def _live(user_id: str, t: float) -> list:
    with _LOCK:
        held = [e for owner, walls in _held.values() if owner == user_id for e in walls]
        return [e for e in (_retracted.get(user_id) or []) + held if e.until >= t]


class capture_scope:
    """``with capture_scope(user_id, user_message):`` marks the post-turn capture of that turn INSTANCE (the newest noted turn
    with those words) in this context and every task created inside it, so ``blocks_write`` can refuse its writes once that
    turn is retracted - and only that turn's."""

    def __init__(self, user_id: str, text: str) -> None:
        h = turn_hash(text)
        self._val = (user_id or "", _newest_tid(user_id or "", h), h)
        self._tok = None

    def __enter__(self) -> "capture_scope":
        self._tok = _CAPTURE.set(self._val)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._tok is not None:
            _CAPTURE.reset(self._tok)


def blocks_write(user_id: Optional[str], excerpt: str = "", *, now: Optional[float] = None) -> bool:
    """Would this write store what a retracted turn said? Inside a capture scope: only when the scope's turn INSTANCE was
    retracted (another turn with the same words is never blocked). Outside one: only when the write's evidence excerpt IS a
    retracted turn's words. Never raises."""
    try:
        live = _live(user_id or "", _now(now))
        if not live:
            return False
        cap = _CAPTURE.get()
        if cap is not None and cap[0] == user_id:
            if cap[1]:
                return any(e.tid == cap[1] for e in live)
            return any(e.h == cap[2] for e in live)      # a capture of a turn that was never noted: its words are all there is
        if excerpt and excerpt.strip():
            h = turn_hash(excerpt)
            return any(e.h == h for e in live)
        return False
    except Exception:  # noqa: BLE001
        return False


# ── the rows a turn produced ─────────────────────────────────────────────────────────────────────────────────────────

def _added_ts(meta: dict) -> Optional[float]:
    raw = (meta or {}).get("added_ts")
    if isinstance(raw, (int, float)):
        return float(raw)
    added = str((meta or {}).get("added_at") or "")
    if not added:
        return None
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(added.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


def row_is_from_turn(meta: dict, turn_text: str, turn_ts: Optional[float] = None) -> bool:
    """Was a row (its metadata) written FROM this turn? Its ``user_turn_id`` is the turn's hash, or its source excerpt is
    exactly the turn's words. Never "one contains the other" (a longer turn that includes the words is another turn), never
    by time alone, and never a row written before the turn was said."""
    meta = meta or {}
    if turn_ts is not None:
        ts = _added_ts(meta)
        if ts is not None and ts < turn_ts - ROW_SLACK_S:
            return False
    tid = str(meta.get("user_turn_id") or "")
    if tid and any(tid.startswith(p) for p in extractor_turn_ids(turn_text)):
        return True
    ex, key = norm(str(meta.get("source_excerpt") or "")), norm(turn_text)
    return bool(ex and key and ex == key)


async def rows_from_turn(svc: Any, user_id: str, turn_text: str, turn_ts: Optional[float] = None) -> list:
    """The owner's approved / pending rows written from this turn (``row_is_from_turn``). RAISES on a store failure (a forget
    must not be confirmed when the store could not be read)."""
    out, seen = [], set()
    for status in ("approved", "pending"):
        for r in await svc.list_by_status(user_id=user_id, status=status, limit=SCAN_LIMIT, strict=True):
            if r.id in seen:
                continue
            m = r.metadata or {}
            if (m.get("user_id") or m.get("wing") or user_id) != user_id:
                continue
            if row_is_from_turn(m, turn_text, turn_ts):
                seen.add(r.id)
                out.append(r)
    return out


# ── rows a forget hid but could not erase ────────────────────────────────────────────────────────────────────────────

#: {user_id: [row ids]} - rows a forget already hid (rejected / archived) whose physical erase the Zoe OS shadow did not confirm.
#: Ids only, never words; in-process like the turn notes (the retry target lives here too), bounded like them.
_unerased: "OrderedDict[str, list]" = OrderedDict()
_MAX_UNERASED = 512


def unerased(user_id: Optional[str]) -> list:
    with _LOCK:
        return list(_unerased.get(user_id or "") or ())


async def keep_unerased(user_id: str, ids: list, exc: BaseException) -> bool:
    """A forget's physical erase of ``ids`` (rows it had already hidden) failed with ``exc``. True when that is the Zoe OS shadow not
    confirming (``os_shadow.unconfirmed``): the caller must NOT say "forgotten" and must keep its target. The row eraser has by then
    PARKED the ids durably (``os_shadow.park_unconfirmed`` in ``MemoryService.erase_rows``: the replay finishes them with no further request, across a
    restart); here they are also remembered in this process, so the member's repeat - whose lookups (approved / pending rows) no
    longer find hidden rows - adds ``unerased`` to what it erases.

    False for any other failure: the rows stay hidden and the forget goes on, as it always did. Never raises."""
    try:
        import os_shadow

        if not os_shadow.unconfirmed(exc):
            return False
    except Exception:  # noqa: BLE001
        return False
    want = list(dict.fromkeys(str(i) for i in ids if i))
    with _LOCK:
        _unerased[user_id] = want[-_MAX_UNERASED:]
        _unerased.move_to_end(user_id)
        while len(_unerased) > _MAX_USERS:
            _unerased.popitem(last=False)
    return True


async def clear_unerased(user_id: str, ids: Optional[list] = None) -> None:
    """The rows were erased (by the member's repeat, or by ``finish_parked``): forget them here and in the durable park. Touches the
    disk only when something was remembered. Never raises (a stale parked id erases nothing: the replay is idempotent). ``ids``: only
    those were erased - the member's other remembered rows stay remembered."""
    with _LOCK:
        had = _unerased.pop(user_id, None)
        if ids is not None:
            erased = set(ids)
            rest = [i for i in had or () if i not in erased]
            if rest:
                _unerased[user_id] = rest
            had = None
    if not had and not ids:
        return
    try:
        import asyncio

        import os_shadow

        await asyncio.to_thread(os_shadow.erases_done, user_id, {"rows": list(ids or had)})
    except Exception as exc:  # noqa: BLE001
        logger.warning("TURN_FORGET user=%s parked erase not cleared (%s)", user_id, type(exc).__name__)


async def finish_parked(user_id: str, entry: dict) -> dict:
    """Finish a parked erase once the kernel has confirmed (``os_shadow._finish_erases``). ``entry``: ``rows`` / ``turns`` /
    ``messages`` / ``observations`` / ``threads`` / ``notes`` / ``values`` / ``offers`` / ``ambient`` ids. Returns what is LEFT, in the same shape (``{}`` = everything is done): the caller clears only the rest.

    EVERY parked id is erased, whatever its row's status (approved, superseded, rejected, archived, anything): a parked id was
    chosen by a forget - a curation forget parks the current row AND its superseded revisions - and a status filter belongs to
    DISCOVERY, never to the replay of an explicit plan. The parked index turns and transcript rows go by id
    (``exact_words.finish_parked``); for each parked row that still exists, the member's verbatim words behind it are erased first
    (the row's own turn id and source quote), then the rows.

    The stores selected by words are erased from their parked ids FIRST: their source index/row may already be gone.
    Missing rows still go through erase_rows for their audit/residue cleanup. A row that is still there after the erase
    (the eraser would not take it: not this member's, physical erase switched off, a store that kept it) is LEFT, never cleared.
    RAISES on a store failure - a failed READ included (``MemoryService.get(strict=True)``: "could not look" is never "gone") - and then
    nothing is cleared; because the words go before the rows a repeat still finds them. Idempotent."""
    import exact_words
    import conversation_notes
    import memory_value_registry
    import night_mind
    import pending_suggestions

    if entry.get("observations") or entry.get("threads"):
        await night_mind.erase_ids(user_id, entry.get("observations") or (), entry.get("threads") or ())
    if entry.get("notes"):
        await conversation_notes.erase_ids(user_id, entry["notes"])
    if entry.get("values"):
        await memory_value_registry.erase_ids(user_id, entry["values"])
    if entry.get("offers"):
        await pending_suggestions.erase_ids(user_id, entry["offers"])
    if entry.get("ambient"):
        import ambient_forget

        await ambient_forget.erase_ids(user_id, entry["ambient"])
    await exact_words.finish_parked(user_id, entry.get("turns") or (), entry.get("messages") or ())
    row_ids = list(dict.fromkeys(str(i) for i in entry.get("rows") or () if i))
    if not row_ids:
        return {}
    import memory_space
    import provenance_answers as pa
    from memory_service import get_memory_service, physical_erase_enabled

    svc = get_memory_service()
    physical = physical_erase_enabled()
    # ``strict=True``: None is a DEFINITE not-found; a read that failed RAISES (a plain ``get`` answers None for it, and a hiccup
    # would clear the park). Both the look before the erase and the read-back after it.
    present, refused = [], []
    for rid in row_ids:
        ref = await svc.get(rid, strict=True)
        if ref is None:
            continue                  # the row is gone; its audit/residue cleanup below still runs
        present.append(rid)
        if pa._owns(ref.metadata or {}, user_id):
            await pa._erase_words(user_id, memory_space._explained_for(rid, ref), ref.text or "")
            # With physical erase OFF the row stays in the store, so a parked twin or version the interrupted forget never reached
            # is REJECTED here or it stays readable. With it ON the eraser below takes the row out of the store, exactly as before
            # (no extra write: the record of ``main`` in ``test_memory_same_as_main``). A reject the store refuses is LEFT parked.
            if not physical and str((ref.metadata or {}).get("status") or "").lower() != "rejected":
                if await svc.review(rid, decision="reject", actor=user_id, note="forget_replay", acting=memory_actor.AUTOMATIC) is None:
                    refused.append(rid)
    if refused:
        logger.warning("TURN_FORGET user=%s parked rows not rejected=%d (left parked)", user_id, len(refused))
    if not physical:
        return {"rows": row_ids}
    result = await svc.erase_rows(user_id, row_ids, actor=user_id, reason="forgotten by request (finished after the shadow confirmed)", finish_missing=True, acting=memory_actor.AUTOMATIC)
    if (result.get("physical") or {}).get("ok") is False:
        return {"rows": row_ids}   # rows can be gone while their physical cleanup still needs retrying
    left = [rid for rid in present if await svc.get(rid, strict=True) is not None]      # read back: done only when the row is gone
    left = list(dict.fromkeys([*left, *refused]))
    if not left:
        with _LOCK:
            _unerased.pop(user_id, None)
    return {"rows": left} if left else {}


def reset() -> None:  # tests
    with _LOCK:
        _turns.clear()
        _retracted.clear()
        _held.clear()
        _unerased.clear()


__all__ = [
    "Turn", "note_user_turn", "previous_turn", "retract", "mark_forgotten", "capture_scope", "blocks_write",
    "rows_from_turn", "row_is_from_turn", "is_forget_turn", "unerased", "keep_unerased", "clear_unerased", "finish_parked", "reset",
]
