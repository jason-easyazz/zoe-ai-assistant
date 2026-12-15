"""A write that happened is never followed by "try again" (``ZOE_TURN_HONEST_FALLBACK``, default OFF).

The failure: a brain turn runs a tool that really writes (a list add, a reminder, a switch), then the lane dies or returns no
text. The person hears the brain fallback ("... Can you try that again?") and asks again, so the write happens twice. Nothing
said what had already been done.

The rule, applied where every brain turn ends (``brain_dispatch._claim_guarded`` / ``brain_oneshot``, after the write-claim
guard) and once more before the voice route falls back to its own ``turn_failed`` line:

* only when the reply is EMPTY or is exactly the ``brain_unreachable`` sentinel (equality is the sanctioned check);
* this turn's write receipts (``write_receipts.since`` with the turn's ``TurnStart``: its own receipts plus unstamped ones,
  i.e. a brain tool write through ``/api/system/intent-dispatch``) become one line built from code templates in
  ``voice_phrases.json`` - one sentence per kind, then "I lost the rest of my reply there." No model writes the sentence;
* the template names the item(s) when a bounded read (``NAME_READ_BUDGET_S`` = 200 ms, this failure branch only) of those
  rows for that user returns every one of them; otherwise it is the kind-only line. A device receipt names what was switched
  from the entity id (no read);
* no receipt, but a write-shaped tool ran (``__TOOL__`` sentinels, names only): "I may have done part of that. Please check
  before asking again." - never "try again";
* neither: the reply is left exactly as it was.

The success path pays nothing measurable: text deltas pass straight through once the reply stops being a prefix of the
sentinel (one ``startswith`` per delta until then, which for almost every reply is the first delta), tool sentinels are kept
by reference (at most 64), and nothing is read. Flag off: the stream is not wrapped at all. The replay harness
(``replay_isolation``) is never wrapped. The brain call and the write are never re-run here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from typing import Any, AsyncIterator, Iterable, Optional, Sequence

import voice_phrases as _vp

logger = logging.getLogger(__name__)

ENV_FLAG = "ZOE_TURN_HONEST_FALLBACK"
#: the whole name read (every receipt of the turn) is bounded by this; it only runs on the failure branch
NAME_READ_BUDGET_S = 0.2
_SENTINEL_PREFIXES = ("__TOOL__:", "__THINKING__:")
_MAX_SENTINELS = 64
_MAX_NAMES = 4          # more items than this in one kind: the kind-only line (a list of five names is not a spoken line)
_MAX_NAME_CHARS = 60
_MAX_TURNS = 256

#: brain tools that change something (labs/flue-zoe-brain-2x/src/tools/zoe-tools.ts "writes"); names only, never arguments
WRITE_TOOLS = frozenset({
    "shopping_list_add", "add_to_list", "list_remove", "set_timer", "add_reminder", "alarm", "add_calendar_event",
    "create_note", "home", "remember_fact", "remember_emotional_moment", "memory_retire",
})
#: grouped tools whose ``action`` decides: a write only for these actions (no args seen = counted, the cautious side)
_GROUPED_WRITE_ACTIONS = {"journal": frozenset({"create"}), "people": frozenset({"create"})}


def enabled() -> bool:
    try:
        from typed_env import flag

        return bool(flag("ZOE_TURN_HONEST_FALLBACK"))
    except Exception:  # noqa: BLE001 - an unreadable flag is OFF (main's behaviour)
        return False


def _unreachable_text() -> str:
    return _vp.say("brain_unreachable")


def is_failed_reply(text: Optional[str]) -> bool:
    """The reply is empty or is exactly the brain-unreachable sentinel."""
    t = (text or "").strip()
    return not t or t == _unreachable_text()


# ── what the turn did ───────────────────────────────────────────────────────────────────────────────────────────────

class _Turn:
    __slots__ = ("started", "sentinels")

    def __init__(self, started: float) -> None:
        self.started = started
        self.sentinels: list = []


# The newest turn per (user, session), so the voice route's own fallback (it runs after the brain stream was cancelled by its
# timeout, in another task) can find the turn's TurnStart and the tool sentinels it saw. Bounded; in process.
_TURNS: "OrderedDict[tuple, _Turn]" = OrderedDict()


def _key(user_id: Optional[str], session_id: Optional[str]) -> tuple:
    return ((user_id or "").strip() or "guest", (session_id or "").strip())


def note_turn(user_id: Optional[str], session_id: Optional[str], started: float) -> _Turn:
    """A brain turn began: remember its start (and, later, its tool sentinels) for the voice route's fallback. Never raises."""
    turn = _Turn(started)
    try:
        k = _key(user_id, session_id)
        _TURNS[k] = turn
        _TURNS.move_to_end(k)
        while len(_TURNS) > _MAX_TURNS:
            _TURNS.popitem(last=False)
    except Exception:  # noqa: BLE001
        pass
    return turn


def write_tools_ran(sentinels: Iterable[str]) -> bool:
    """A write-shaped brain tool was called (``phase`` start / args). Names and the grouped tools' ``action`` only."""
    grouped_seen: dict = {}
    for d in sentinels or ():
        if not isinstance(d, str) or not d.startswith("__TOOL__:"):
            continue
        try:
            ev = json.loads(d[len("__TOOL__:"):])
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(ev, dict) or ev.get("phase") not in ("start", "args", None):
            continue
        name = str(ev.get("name") or "").strip()
        if name in WRITE_TOOLS:
            return True
        if name in _GROUPED_WRITE_ACTIONS:
            args = ev.get("args")
            if isinstance(args, dict) and "action" in args:
                if str(args.get("action") or "").strip().lower() in _GROUPED_WRITE_ACTIONS[name]:
                    return True
                grouped_seen[name] = False
            else:
                grouped_seen.setdefault(name, True)
    return any(grouped_seen.values())


def _turn_receipts(user_id: Optional[str], started: float) -> list:
    """This turn's REAL write receipts, oldest first, one per (kind, row). A queued post-turn capture is not a write yet."""
    try:
        import write_receipts

        out, seen = [], set()
        for r in write_receipts.since(user_id, started):
            if r.source == "pending_capture":
                continue
            k = (r.kind, r.row_id) if r.row_id else (r.kind, id(r))
            if k in seen:
                continue
            seen.add(k)
            out.append(r)
        return out
    except Exception:  # noqa: BLE001
        return []


# ── naming the rows (bounded read, failure branch only) ─────────────────────────────────────────────────────────────

# One row by id FOR THAT USER: a list item on the user's own list or a household (``family``) one, the user's own event /
# reminder / note. Only the title words are read. A DELETED row (or an item on a deleted list) is never named: every query
# filters ``deleted = 0`` (plain SQL, the same on SQLite and Postgres), so it reads as missing and the line is kind-only.
_NAME_SQL = {
    "list": ("SELECT li.text AS name, l.name AS target FROM list_items li JOIN lists l ON l.id = li.list_id "
             "WHERE li.id = ? AND li.deleted = 0 AND l.deleted = 0 AND (l.user_id = ? OR l.visibility = 'family')"),
    "calendar": "SELECT title AS name FROM events WHERE id = ? AND user_id = ? AND deleted = 0",
    "reminder": "SELECT title AS name FROM reminders WHERE id = ? AND user_id = ? AND deleted = 0",
    "note": "SELECT title AS name FROM notes WHERE id = ? AND user_id = ? AND deleted = 0",
}


def _open_db():
    from database import get_db_ctx

    return get_db_ctx()


def _clean(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().strip(".,;:")
    if not any(c.isalnum() for c in text):
        return ""
    return text[:_MAX_NAME_CHARS].rstrip()


def _device_name(entity_id: str) -> str:
    """``light.kitchen_lamp`` -> ``kitchen lamp`` (what the hub confirmed switching)."""
    _, _, obj = (entity_id or "").partition(".")
    return _clean((obj or "").replace("_", " "))


async def _read_names(user_id: str, receipts: Sequence) -> dict:
    """{(kind, row_id): (name, target)} for the rows that were found."""
    out: dict = {}
    wanted = [r for r in receipts if r.kind in _NAME_SQL and r.row_id]
    if not wanted:
        return out
    async with _open_db() as db:
        for r in wanted:
            cursor = await db.execute(_NAME_SQL[r.kind], (r.row_id, user_id))
            row = await cursor.fetchone()
            if not row:
                continue
            name = _clean(row["name"])
            if not name:
                continue
            target = ""
            try:
                target = _clean(row["target"]) if r.kind == "list" else ""
            except (KeyError, IndexError):
                target = ""
            out[(r.kind, r.row_id)] = (name, target)
    return out


async def _bounded_names(user_id: str, receipts: Sequence) -> dict:
    try:
        return await asyncio.wait_for(_read_names((user_id or "").strip() or "guest", receipts), NAME_READ_BUDGET_S)
    except asyncio.TimeoutError:
        logger.info("TURN_HONEST_FALLBACK name_read=timeout")
        return {}
    except Exception as exc:  # noqa: BLE001 - a failed read is the kind-only line, never a failed turn
        logger.info("TURN_HONEST_FALLBACK name_read=error (%s)", type(exc).__name__)
        return {}


# ── the line ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _join_names(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _list_target(targets: Sequence[str]) -> str:
    """"shopping list" from the list's own name when every item landed on the same one; else plain "list"."""
    names = {t.lower() for t in targets if t}
    if len(names) != 1 or len(targets) != len([t for t in targets if t]):
        return "list"
    name = names.pop()
    return name if name.endswith("list") else f"{name} list"


def _kind_line(kind: str, names: Optional[list], targets: list) -> str:
    """One sentence for one kind of write. ``names`` None = the kind-only line. Every id is a literal (tests pin them)."""
    items = _join_names(names) if names else ""
    if kind == "list":
        return _vp.say("honest_list_named", items=items, target=_list_target(targets)) if names else _vp.say("honest_list")
    if kind == "calendar":
        return _vp.say("honest_calendar_named", items=items) if names else _vp.say("honest_calendar")
    if kind == "reminder":
        return _vp.say("honest_reminder_named", items=items) if names else _vp.say("honest_reminder")
    if kind == "note":
        return _vp.say("honest_note_named", items=items) if names else _vp.say("honest_note")
    if kind == "device":
        return _vp.say("honest_device_named", items=items) if names else _vp.say("honest_device")
    if kind == "timer":
        return _vp.say("honest_timer")
    if kind == "memory":
        return _vp.say("honest_memory")
    if kind == "forget":
        return _vp.say("honest_forget")
    if kind == "list_removed":
        return _vp.say("honest_list_removed")
    return _vp.say("honest_removed")       # calendar_removed / reminder_removed / timer_removed


def _compose(receipts: Sequence, found: dict) -> str:
    by_kind: "OrderedDict[str, list]" = OrderedDict()
    for r in receipts:
        by_kind.setdefault(r.kind, []).append(r)
    sentences = []
    for kind, rows in by_kind.items():
        names: Optional[list] = None
        targets: list = []
        if kind == "device":
            got = [_device_name(r.row_id) for r in rows]
            names = got if all(got) and len(got) <= _MAX_NAMES else None
        elif kind in _NAME_SQL and len(rows) <= _MAX_NAMES and all((kind, r.row_id) in found for r in rows):
            names = [found[(kind, r.row_id)][0] for r in rows]       # named only when EVERY row was read back
            targets = [found[(kind, r.row_id)][1] for r in rows]
        sentences.append(_kind_line(kind, names, targets))
    sentences.append(_vp.say("honest_lost_rest"))
    return " ".join(s for s in sentences if s)


async def honest_reply(user_id: Optional[str], started: float, sentinels: Iterable[str] = ()) -> Optional[str]:
    """What a failed turn says instead of its fallback, or None to leave the reply as it is. Never raises."""
    try:
        receipts = _turn_receipts(user_id, started)
        if receipts:
            found = await _bounded_names(user_id or "", receipts) if any(r.kind in _NAME_SQL for r in receipts) else {}
            line = _compose(receipts, found)
            logger.info("TURN_HONEST_FALLBACK action=receipts kinds=%s count=%d named=%d",
                        ",".join(sorted({r.kind for r in receipts})), len(receipts), len(found))
            return line
        if write_tools_ran(sentinels):
            logger.info("TURN_HONEST_FALLBACK action=maybe_partial")
            return _vp.say("turn_maybe_partial")
        return None
    except Exception as exc:  # noqa: BLE001 - the fallback the turn already had stands
        logger.warning("TURN_HONEST_FALLBACK failed (%s); reply unchanged", type(exc).__name__)
        return None


# ── the seams ───────────────────────────────────────────────────────────────────────────────────────────────────────

async def guard_stream(inner: AsyncIterator[str], user_id: Optional[str], started: float,
                       session_id: str = "") -> AsyncIterator[str]:
    """``inner`` unchanged, except that a reply that ENDS empty or as exactly the brain-unreachable sentinel is replaced by
    ``honest_reply`` when the turn wrote (or ran a write tool). Text is held only while everything so far is a prefix of the
    sentinel; sentinels are never held (held text, if any, goes out first, so the order is kept)."""
    fallback = _unreachable_text()
    turn = note_turn(user_id, session_id, started)
    held: list = []
    acc = ""
    holding = True
    try:
        async for delta in inner:
            if delta.startswith(_SENTINEL_PREFIXES):
                if delta.startswith("__TOOL__:") and len(turn.sentinels) < _MAX_SENTINELS:
                    turn.sentinels.append(delta)
                if held:
                    if acc.strip():
                        holding = False          # text came before a tool call: this reply is not the bare sentinel
                    for piece in held:
                        yield piece
                    held.clear()
                    acc = ""
                yield delta
                continue
            if holding:
                nxt = acc + delta
                if fallback.startswith(nxt.strip()):
                    held.append(delta)
                    acc = nxt
                    continue
                holding = False
                for piece in held:
                    yield piece
                held.clear()
            yield delta
        if holding and acc.strip() in ("", fallback):
            line = await honest_reply(user_id, started, turn.sentinels)
            if line:
                yield line
                return
        for piece in held:
            yield piece
    except Exception:
        for piece in held:          # real text already generated goes out before the error propagates (as unwrapped)
            yield piece
        raise
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                pass


async def guard_reply(reply: str, user_id: Optional[str], started: float, session_id: str = "") -> str:
    """The one-shot form: ``reply`` unless it is a failed reply and the turn wrote. (A one-shot lane shows no tool sentinels,
    so only receipts can speak here.)"""
    note_turn(user_id, session_id, started)
    if not is_failed_reply(reply):
        return reply
    line = await honest_reply(user_id, started)
    return line or reply


async def voice_line(user_id: Optional[str], session_id: Optional[str], dispatched_at: float, *,
                     replay: bool = False) -> Optional[str]:
    """Before the voice route speaks its own ``turn_failed`` line (an empty or timed-out brain stream): this turn's honest
    line, or None (the route's fallback stands). The turn is the newest one ``brain_dispatch`` began for this user and session
    at or after ``dispatched_at``; if none began (the brain was never reached), the receipts since ``dispatched_at``. Flag off
    or a replay instrument's turn: None, without reading anything."""
    if replay or not enabled():
        return None
    try:
        turn = _TURNS.get(_key(user_id, session_id))
        if turn is not None and turn.started >= dispatched_at:
            return await honest_reply(user_id, turn.started, turn.sentinels)
        return await honest_reply(user_id, dispatched_at)
    except Exception:  # noqa: BLE001
        return None


def reset() -> None:
    """Test hook."""
    _TURNS.clear()
