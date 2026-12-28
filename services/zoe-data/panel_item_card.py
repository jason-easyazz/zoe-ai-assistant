"""The panel's JUST-ADDED ITEM CARD: save first, then a short chance to revise (flag-dark per item type; the first and only type
is the calendar event, ``panel_event_card``, behind ``ZOE_PANEL_EVENT_CARD``, default OFF).

Owner 2026-12-10: "if you add an event via voice, zoe should then say she has added it, the card will be displayed and she will
be listening for additional commands at that stage ... once she stops listening then realistically the card should disappear and
everything be accepted". The lifecycle, the same for every item type (``docs/knowledge/panel-event-card.md``):

- ADD: the item is saved at once, for the REQUESTER, through the type's own create executor (``Adapter.save``). The card shows it
  as added. A save that fails says so and opens no card. A retried turn (same turn key, even while the first runs) never saves
  twice.
- REVISE: while the card is open, ONLY the requester may change the saved item BY ID (``Adapter.revise``) or remove it
  (``Adapter.take_off``), by voice or touch. A panel tap with no signed-in person counts as the requester: the panel is the one the
  requester just spoke to (every card is opened by that panel's own voice turn) and the card is open for seconds. A guest-shaped
  caller is bound to the card's OWN panel and its open window (``may_act``). Anyone else (another member, a guest elsewhere, an
  unidentified voice on a member's card) is refused with the not-yours line and changes nothing.
- CLOSE: a card opened by a voice turn through the panel's daemon (``listening``) stays open while the follow-up chain runs: the
  page closes it when listening ends and tells the server; the server also closes it on the next wake-word turn on that panel and
  never accepts a revision past ``CAP_S`` after the card's last activity. A spoken revision is accepted only as a follow-up-window
  turn. A card opened without a voice session (a typed turn) closes ``WINDOW_S`` after it is shown; each accepted revision restarts
  that. The adapter checks the card is still open IMMEDIATELY before its SQL; a late revision is answered truthfully.
- FORGET: every write is GUARDED the way main's member writers are (``routines_store._guarded_write``): the member's erase mark is
  read before the write (``user_erase_gate`` generation + the durable ``erase_watermark``) and again after it; a member erase that
  moved it means a created item is hard-erased by id (``Adapter.erase``; a failure is logged at ERROR and said) and nothing about
  it is announced. A forget of any kind (``forget_member``, synchronous) closes the member's open cards and drops their words.
- PRIVACY: no push carries item words: the page fetches the item by id (``read``), which answers ``gone`` for a closed or removed
  one. Logs carry field names, lengths and exception classes only.

A new item type supplies one ``Adapter`` and registers it (``register``); nothing here names a type.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import time
import uuid
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

WINDOW_S = 5.0          # a card opened WITHOUT a voice session: open this long after it is shown (owner, 2026-12-10)
CAP_S = 60.0            # safety cap: never revisable this long after the card's last activity (a lost end-of-listening signal)
#: a VOICE card's server-side end of listening, mirroring the page (touch/home.html EVCARD): a follow-up window the daemon opens
#: (``/api/voice/wake``) and nobody answers ends 7 s later there, a turn that is running 30 s; a second of margin each
LISTEN_IDLE_S = 8.0     # after the line ends or a window opens, a follow-up turn must ARRIVE within this
LISTEN_TURN_S = 31.0    # a follow-up turn on the panel (card words or not) keeps it open this long for its own answer
ACTION = "panel_item_card"      # the one push type: {op: open | changed | removed | close, card_id, kind[, fields]}

NOT_YOURS_LINE = "I can't change that for you. Only the person who added it can."
FORGOTTEN_LINE = "Okay, I've let that go."
ERASE_FAILED_LINE = "Something went wrong there, so I couldn't finish letting that go."
CLOSED_LINE = "That's saved now. Ask me again to change it."
NOT_NOW_LINE = "I can't add that just now. Please ask me again in a moment."
OK_LINE = "Okay."


class Unavailable(Exception):
    """An adapter's ``fetch`` could not READ its store (a database error). Never the same answer as "the item is gone"."""


@dataclass
class Saved:
    """What ``Adapter.save`` wrote: the ids of the rows THIS save wrote (its own receipts), the line to say, guessed fields."""
    ids: list
    line: str
    guessed: list = field(default_factory=list)


@dataclass
class Adapter:
    """One item type. Every call is for the REQUESTER (``owner``) and by item id."""
    kind: str
    enabled: Callable[[], bool]
    save: Callable[[str, dict], Awaitable[Saved]]                       # (owner, request) -> Saved
    fetch: Callable[[str, str], Awaitable[Optional[dict]]]              # (owner, item_id) -> the fields the card shows, or None
    revise: Callable[[str, str, dict, Callable[[], bool]], Awaitable[str]]   # (.., updates, still_open) -> ok|late|gone|failed|<line>
    # Removes the type's own row (for events: a CALENDAR row, through the brain's calendar tool) by id, never a memory row:
    # (owner, item_id, still_open) -> ok|late|failed. Named ``take_off``, not ``delete``: test_memory_loss_class treats every
    # ``.delete`` attribute in the service as a possible memory-row removal outside the audited paths.
    take_off: Callable[[str, str, Callable[[], bool]], Awaitable[str]]
    erase: Callable[[str, str], Awaitable[Any]]                         # a HARD erase by id (raises on failure)
    parse: Callable[[str, dict], Any]                                   # (text, fields) -> .updates/.reply, or None
    touch_fields: tuple = ()
    removed_line: str = "Okay, I've taken it off."


_TYPES: dict[str, Adapter] = {}


def register(adapter: Adapter) -> Adapter:
    _TYPES[adapter.kind] = adapter
    return adapter


def adapter(kind: str) -> Optional[Adapter]:
    if not _TYPES:
        import panel_event_card  # noqa: F401 - registers the event type
    return _TYPES.get(kind)


@dataclass
class Card:
    id: str
    kind: str
    panel_id: str
    owner: str
    item_id: str
    guessed: list
    listening: bool             # opened by a voice turn through the panel's daemon: open while the follow-up chain runs
    line: str                   # what Zoe said (process memory only, dropped on a forget)
    last_at: float
    deadline: Optional[float] = None    # a card WITHOUT a voice session: when it closes (set once it is shown)
    closed: bool = False
    utt: str = ""               # the daemon's id of the utterance that made it: that utterance's RETRY is not a new turn
    words: list = field(default_factory=list)    # every text the item was given (asked for, read back, revised): what a named forget is matched against


_CARDS: dict[str, Card] = {}
_TURNS: dict[str, tuple] = {}         # turn key -> (owner, started_at, the first call's answer, forgotten): a retried turn never saves twice
_FORGOTTEN: dict[str, float] = {}
#: owner -> [(when, forget_topic.name_print of the forgotten words, hashed)]: what the forgets that are not of a whole member took, so that a
#: save still running when one lands opens no card with it (``stamp``, ``forgot_since``). Never the words: a keyed hash, its key made at start-up
_STAMPS: dict[str, list] = {}
_BLIND: dict[str, float] = {}         # owner -> the newest stamp dropped (too old, too many): a save older than it is refused unread
_MAX_STAMPS = 16
_KEY = os.urandom(16)
_TASKS: set = set()


def _is_guest(user_id: Optional[str]) -> bool:
    """THE one guest normaliser: no identity, or any guest-shaped / sentinel id (case-insensitive)."""
    u = str(user_id or "").strip().lower()
    return u in ("", "guest", "voice-guest", "voice-daemon", "anonymous") or u.startswith("guest-")


def owns(owner: Optional[str], caller: Optional[str]) -> bool:
    """IDENTITY only (which card a speaker's words are about, ``_newest``): the same member id; a guest-owned card matches any
    guest-shaped caller (guest ids name no one person). Never enough to ACT on a card: that is ``may_act``, which bounds the
    guest case to the card's own panel and its open window."""
    owner, caller = str(owner or "").strip(), str(caller or "").strip()
    if not owner:
        return False
    return _is_guest(caller) if _is_guest(owner) else caller == owner


def may_act(card: Card, caller: Optional[str], *, panel: Optional[str], panel_tap: bool = False) -> bool:
    """Who may revise, remove, close or read this card.

    A member caller: the requester alone (the same id); a member never acts on another's card, and a guest-owned card is never
    a member's.

    A guest-shaped caller (``_is_guest``: a guest id, "voice-guest", "voice-daemon", "anonymous", empty, None). The owner's rule,
    2026-12-11: "if someone adds an event to their calendar, you are not going to have a different person immediately after it
    do anything, if no command is received to edit the card then its accepted to the person who requested the addition". So an
    unidentified follow-up on the SAME panel in the SAME listening window is taken to be the requester, and only then:
      1. ``panel`` (the CALLER's panel: the routes resolve it with ``panel_principal.panel_of``, the voice hook passes the turn's
         panel) is the card's own panel. Another panel, or no panel at all (a call site that cannot know it), is refused;
      2. the card is still open (``_open``: its listening window / seconds). After that it is refused like anyone else.
    Inside those bounds a guest-shaped caller acts on a GUEST-owned card. On a MEMBER-owned card a guest-shaped caller acts only
    as ``panel_tap`` (an unsigned-in tap on the card's own panel, which every card is opened by and shown on: the documented
    touch rule); a guest-shaped VOICE is never a member's requester."""
    if not _is_guest(caller):
        return not _is_guest(card.owner) and owns(card.owner, caller)
    if not panel or str(panel) != card.panel_id or not _open(card):
        return False
    return _is_guest(card.owner) or panel_tap


def _sweep(now: float) -> None:
    for cid, c in list(_CARDS.items()):
        if now - c.last_at > CAP_S:      # a closed card is kept until then, so a late revision is answered truthfully
            _CARDS.pop(cid, None)
    for k, (_owner, at, _fut, _gone) in list(_TURNS.items()):
        if now - at > CAP_S:
            _TURNS.pop(k, None)


def _open(card: Optional[Card], now: Optional[float] = None) -> bool:
    """Still revisable: not closed, inside the cap, and (no voice session) inside its window. Checked right before the SQL."""
    now = time.monotonic() if now is None else now
    if card is None or card.closed or now - card.last_at > CAP_S:
        return False
    return card.deadline is None or now <= card.deadline


def get(card_id: Optional[str]) -> Optional[Card]:
    return _CARDS.get(str(card_id or ""))


def _newest(panel_id: Optional[str], owner: Optional[str] = None) -> Optional[Card]:
    found = [c for c in _CARDS.values() if c.panel_id == panel_id and _open(c) and (owner is None or owns(c.owner, owner))]
    return max(found, key=lambda c: c.last_at) if found else None


async def _push(card: Card, op: str, **extra: Any) -> None:
    """Content-free: the card id, its kind and (``changed``) the NAMES of the rows that changed. Best-effort: the page re-checks."""
    try:
        from push import broadcaster, panel_channel

        await broadcaster.broadcast(panel_channel(card.panel_id), "ui_action", {"action": {
            "id": f"item_card_{op}_{uuid.uuid4().hex[:8]}", "action_type": ACTION,
            "payload": {"panel_id": card.panel_id, "op": op, "card_id": card.id, "kind": card.kind, **extra}}})
    except Exception as exc:  # noqa: BLE001
        logger.debug("item card push failed: %s", type(exc).__name__)


def _close(card: Card) -> None:
    card.closed = True
    _spawn(_push(card, "close"))


def _spawn(coro) -> None:
    try:
        t = asyncio.get_running_loop().create_task(coro)
        _TASKS.add(t)
        t.add_done_callback(_TASKS.discard)
    except RuntimeError:
        coro.close()      # no loop (a script): the page's own re-check closes it


# ── the erase guard (main's member-writer pattern) and forget ─────────────────────────────────────────────────────────────────
@dataclass
class Seen:
    """Taken BEFORE a write's first await: the member's in-process erase generation, the monotonic time (the forget stamp) and
    the wall time (the durable erase watermark)."""
    member: str
    gen: int
    at: float
    wall: datetime


def seen(member: Optional[str]) -> Seen:
    m = str(member or "").strip()
    try:
        import user_erase_gate as gate

        g = gate.generation(m)
    except Exception:  # noqa: BLE001
        g = 0
    return Seen(m, g, time.monotonic(), datetime.now(timezone.utc))


def _hashed(word: str) -> bytes:
    return hashlib.blake2b(word.encode("utf-8"), key=_KEY, digest_size=12).digest()


def _drop_stamps(now: float) -> None:
    """Stamps live ``CAP_S``, as the turns and cards do, at most ``_MAX_STAMPS`` a member. A dropped one leaves only its time (``_BLIND``)."""
    for uid, kept in list(_STAMPS.items()):
        live = [x for x in kept if now - x[0] <= CAP_S][-_MAX_STAMPS:]
        if len(live) < len(kept):
            _BLIND[uid] = kept[len(kept) - len(live) - 1][0]
        if live:
            _STAMPS[uid] = live
        else:
            _STAMPS.pop(uid)


def stamp(user_id: Optional[str], words: str) -> None:
    """A forget of ``words`` has finished (the route's exit, ``forget_route.exit_rules``): whatever was started before now and is about them
    is never shown or said. What is asked for after it is a new statement. ``forget_member`` (the whole member) clears it. Never raises."""
    uid = str(user_id or "").strip()
    if not uid or (not _CARDS and not _TURNS and not any(a.enabled() for a in list(_TYPES.values()))):
        return
    now = time.monotonic()
    try:
        import forget_topic

        _STAMPS.setdefault(uid, []).append((now, forget_topic.name_print(words, _hashed)))
        _drop_stamps(now)
    except Exception as exc:  # noqa: BLE001 - what it was is not known: everything started before it is refused
        logger.warning("item card: a forget was not stamped (%s)", type(exc).__name__)
        _BLIND[uid] = now


def _stamped_since(s: Seen, texts) -> bool:
    """Did a finished forget since ``s`` take what one of ``texts`` names (``forget_topic.names_it``'s rule, on hashes)?"""
    _drop_stamps(time.monotonic())
    if _BLIND.get(s.member, float("-inf")) >= s.at:
        return True
    late = [kept for at, kept in _STAMPS.get(s.member, ()) if at >= s.at]
    if not late:
        return False
    try:
        import forget_topic

        return any(forget_topic.print_names(kept, str(t), _hashed) for kept in late for t in texts if t)
    except Exception as exc:  # noqa: BLE001 - cannot tell: not shown
        logger.warning("item card: forget stamps unreadable (%s)", type(exc).__name__)
        return True


def forgot_since(s: Seen, *texts: Any) -> bool:
    """Any forget of the member since ``s`` (in process: a member erase's generation, or the forget stamp ``forget_member``
    leaves for an entity forget too), or a finished forget of something ``texts`` name (``stamp``). Cheap; no I/O. What a LINE about the
    item checks, with the line, before it is said or stored."""
    if _stamped_since(s, texts):
        return True
    try:
        import user_erase_gate as gate

        moved = gate.generation(s.member) != s.gen or gate.in_progress(s.member)
    except Exception:  # noqa: BLE001
        moved = False
    return moved or _FORGOTTEN.get(s.member, float("-inf")) >= s.at


async def member_erased_since(s: Seen) -> bool:
    """The member-erase check a write makes after it lands (``routines_store._guarded_write``): the in-process erase generation,
    then the DURABLE erase watermark (``MemoryService.delete_user`` writes it before it erases, so another process's erase is seen
    too). An unreadable watermark is not evidence of an erase (``erase_watermark.guarded_write``: never undo on a blip)."""
    try:
        import user_erase_gate as gate

        if gate.generation(s.member) != s.gen or gate.in_progress(s.member):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        import erase_watermark

        at = await erase_watermark.watermark(s.member)
        return at is not None and at >= s.wall
    except Exception as exc:  # noqa: BLE001
        logger.warning("item card: erase watermark unreadable (%s)", type(exc).__name__)
        return False


async def forget_touches(s: Seen, texts) -> bool:
    """Since ``s``, did a forget land that THIS turn is about? What decides whether a card turn's chat save and memory passes are
    dropped (``routers/voice_tts.py``). True for (1) a member erase of the member (``member_erased_since``: in process or the
    durable watermark), (1b) a finished forget of something one of ``texts`` names (``stamp``), or (2) an entity forget (``forgot_since``) whose name one of ``texts`` (the event's title, the turn's
    words) mentions, by the forget's own matcher: the tombstone, then the salted ledger (``memory_forgotten.matches``, the check
    every forgotten-name reader uses; ``MemoryService._names_forgotten``). Both are written before the forget stamps this module
    (``intent_router`` memory_forget_entity -> ``forget_redact.on_forget``). An unrelated forget is False: the turn is kept. A
    check that cannot be made (the ledger unreadable) is True: dropped, as any forget was before."""
    texts = tuple(texts)
    if await member_erased_since(s) or _stamped_since(s, texts):
        return True
    if not forgot_since(s):
        return False
    try:
        import memory_forgotten
        from memory_tombstones import matching_tombstone

        for t in texts:
            t = str(t or "")
            if t and (matching_tombstone(s.member, t) or await memory_forgotten.matches(s.member, t, strict=True)):
                return True
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("item card: forgotten-name check unavailable (%s): the turn is dropped", type(exc).__name__)
        return True


def _texts(value: Any) -> list:
    """Every text inside a request or an update (nested values too)."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, (list, tuple, set)):
        return [t for v in value for t in _texts(v)]
    return [value] if isinstance(value, str) and value else []


def _forget_card(card: Card) -> None:
    card.line, card.words = "", []
    if not card.closed:
        _close(card)


def close_naming(user_id: Optional[str], names: Callable[[str], bool]) -> set:
    """The forget of ONE name or topic: closes the member's cards that name it (``names`` is that forget's own matcher, asked about every
    text the item was given) and drops their words. Any other card stays open. Returns the ids it closed."""
    uid, gone = str(user_id or "").strip(), set()
    for c in list(_CARDS.values()):
        if uid and c.owner == uid and any(names(t) for t in (c.line, *c.words) if t):
            _forget_card(c)
            gone.add(c.id)
    for k, (owner, at, first, _gone) in list(_TURNS.items()):      # ... and a retry of the turn that made it no longer hears its line
        if uid and owner == uid and first is not None and first.done() and not first.cancelled() and not first.exception():
            if first.result().card_id in gone or names(first.result().line or ""):
                _TURNS[k] = (owner, at, None, True)
    return gone


def forget_member(user_id: Optional[str], names: Optional[Callable[[str], bool]] = None) -> int:
    """A forget or member delete (``forget_redact.clear_calendar_memo``, synchronous): stamps it (a write or a line in flight sees
    it), closes the member's open cards and drops their words. ``names``: a forget of one name, which closes only the cards that name it
    (``close_naming``); None is the whole member, every card. What was saved is the member's calendar like any other row: the
    forget's own erasers decide its fate (and a create racing a member erase removes itself: ``add``)."""
    uid = str(user_id or "").strip()
    if names is None:      # the whole member: ``_FORGOTTEN`` below covers every save, no stamp of theirs is kept
        _STAMPS.pop(uid, None)
        _BLIND.pop(uid, None)
    if not uid or (not _CARDS and not _TURNS and not any(a.enabled() for a in list(_TYPES.values()))):
        return 0      # every item type off and nothing in process: main's forget, nothing more
    _FORGOTTEN[uid] = time.monotonic()
    if names is None:
        closed = {c.id for c in _CARDS.values() if c.owner == uid}
        for cid in closed:
            _forget_card(_CARDS[cid])
    else:
        closed = close_naming(uid, names)

    def _spared(first: Optional[asyncio.Future]) -> bool:
        """A turn answered before this named forget, about something else: its retry still gets that answer."""
        if names is None or first is None or not first.done() or first.cancelled():
            return False      # still saving: what it will say is not known yet
        said = first.result()
        return said.card_id not in closed and not names(said.line)

    # The member's turns stay KNOWN (marked forgotten, their answer dropped): a save still running would otherwise be started
    # a second time by a retry of the same utterance, with a snapshot taken after this forget. The retry gets the neutral line.
    for k, (owner, at, first, _gone) in list(_TURNS.items()):
        if owner == uid and not _spared(first):
            _TURNS[k] = (owner, at, None, True)
    return len(closed)


async def _erase_created(ad: Adapter, owner: str, ids: list) -> bool:
    """A create that lost the race with a member erase removes what it wrote, by id, hard. True when every row is gone. Each
    erase is tried twice (a blip); after two failures it is logged at ERROR and the caller SAYS it failed. No durable retry
    marker, as main's guarded writers keep none (``erase_watermark.guarded_write`` raises on a failed undo). The row left is a
    calendar-less local event shared with the household, which the member delete (``calendar_forget.forget_user``) keeps by
    the owner rule of 2026-12-13 (what is shared stays)."""
    ok = True
    for item_id in ids:
        for attempt in (1, 2):
            try:
                await ad.erase(owner, item_id)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    ok = False
                    logger.error("item card: a create that lost the race with a member erase was NOT removed (%s)",
                                 type(exc).__name__)
    return ok


# ── add ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Added:
    line: str
    card_id: str = ""
    forgotten: bool = False      # a forget overtook the save: nothing about the item is said, shown or stored


async def add(kind: str, panel_id: str, owner: str, request: dict, *, turn_key: str = "", listening: bool,
              utt: str = "") -> Added:
    """Save the item NOW for ``owner`` (guarded) and open its card on ``panel_id``. A retried turn (same ``turn_key``, even while
    the first call runs) gets the first call's answer, never a second save."""
    owner = str(owner or "").strip()
    _sweep(time.monotonic())
    if turn_key and turn_key in _TURNS:
        _o, _at, first, gone = _TURNS[turn_key]
        if gone or first is None:
            return Added(line=OK_LINE, forgotten=True)      # a retry of a turn a forget has since covered: nothing is saved again
        return await asyncio.shield(first)
    fut = asyncio.get_running_loop().create_future()
    if turn_key:
        _TURNS[turn_key] = (owner, time.monotonic(), fut, False)
    # A started save runs to its end even when the turn that asked for it is cancelled (the panel dropped the stream): the row
    # may already be written, so its erase post-check, its card and the retried turn's answer must still happen.
    mark = seen(owner)      # read NOW, before the task is scheduled: an erase that finishes before the task starts must still be seen
    task = asyncio.ensure_future(_add(adapter(kind), kind, str(panel_id), owner, request, listening, str(utt or ""), mark))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)

    def _settle(t: asyncio.Future) -> None:
        if not fut.done():
            fut.set_result(t.result() if not t.cancelled() and t.exception() is None else Added(line=NOT_NOW_LINE))

    task.add_done_callback(_settle)
    return await asyncio.shield(task)


async def _add(ad: Adapter, kind: str, panel_id: str, owner: str, request: dict, listening: bool, utt: str = "",
               mark=None) -> Added:
    s = mark if mark is not None else seen(owner)      # the caller's snapshot, taken when the save was asked for
    try:
        import user_erase_gate as gate

        if gate.in_progress(owner):
            return Added(line=NOT_NOW_LINE)      # the pre-check: a member erase is running
    except Exception:  # noqa: BLE001
        pass
    saved = await ad.save(owner, request)
    if saved.ids and await member_erased_since(s):      # the post-check: the member was erased while it saved
        ok = await _erase_created(ad, owner, list(saved.ids))
        return Added(line=FORGOTTEN_LINE if ok else ERASE_FAILED_LINE, forgotten=True)
    if forgot_since(s, saved.line, *_texts(request)):      # any other forget meanwhile (of a topic, a fact, a turn: only one this item
        return Added(line=OK_LINE if saved.ids else saved.line, forgotten=bool(saved.ids))      # names): the row is theirs, nothing is shown
    if len(saved.ids) != 1:      # nothing written (say why), or not exactly one row (it is saved, but there is no one id to revise)
        return Added(line=saved.line)
    card = Card(id=uuid.uuid4().hex, kind=kind, panel_id=panel_id, owner=owner, item_id=str(saved.ids[0]),
                guessed=list(saved.guessed), listening=listening, line=saved.line, last_at=time.monotonic(), utt=utt,
                words=_texts(request))
    for old in list(_CARDS.values()):      # the panel shows ONE card: an older one is retired (its item stands), so nothing
        if old.panel_id == panel_id and not old.closed:      # said or tapped later can reach a card nobody sees any more
            _close(old)
    _CARDS[card.id] = card
    await _push(card, "open")
    logger.info("item card opened: kind=%s listening=%s guessed=%s", kind, listening, sorted(card.guessed))
    return Added(line=saved.line, card_id=card.id)


def shown(card_id: str, *, spoken_s: float = 0.0) -> None:
    """Zoe has said the line (``spoken_s``: the reply audio's length): the card's clock starts now. A card without a voice session
    closes ``WINDOW_S`` after the line ends."""
    c = get(card_id)
    if c is None or c.closed:
        return
    c.last_at = time.monotonic() + max(0.0, spoken_s)
    c.deadline = c.last_at + (LISTEN_IDLE_S if c.listening else WINDOW_S)


def note_wake(panel_id: Optional[str]) -> None:
    """A listening window opened on this panel (the daemon's ``/api/voice/wake``): its still-open voice cards get ``LISTEN_IDLE_S``
    from now. A card whose listening already ended stays ended."""
    now = time.monotonic()
    for c in list(_CARDS.values()):
        if c.panel_id == panel_id and c.listening and _open(c, now):
            c.deadline = max(c.deadline or 0.0, now + LISTEN_IDLE_S)


def made_by(panel_id: Optional[str], utt: str) -> bool:
    """True when an open card on this panel was made by the utterance ``utt`` (the daemon's id): a turn carrying that id is the
    daemon RETRYING it, so it is neither a new turn nor something said about the card."""
    return bool(utt) and any(c.panel_id == panel_id and not c.closed and c.utt == utt for c in _CARDS.values())


def note_turn(panel_id: Optional[str], *, window_turn: bool, at: Optional[float] = None, utt: str = "") -> None:
    """EVERY voice turn on this panel (``voice_command``, before anything else answers it): a turn that is not a follow-up or
    conversation-window turn (a new wake word, a typed turn, any other kind) ends listening for its voice cards; a follow-up
    keeps a card that is STILL listening open for that turn's answer. "Still" is judged NOW (never earlier than the turn's
    arrival ``at``): a card whose listening has ended is never opened again by a turn that arrived in time but is handled
    late. ``at`` comes from the request: a value that is not a number extends nothing."""
    now = time.monotonic()
    try:
        when: Optional[float] = now if at is None else max(float(at), now)
    except (TypeError, ValueError):
        logger.info("item card: a turn's arrival time was not a number (%s)", type(at).__name__)
        when = None
    for c in list(_CARDS.values()):
        if c.panel_id != panel_id or not c.listening or c.closed:
            continue
        if utt and c.utt == utt:      # the daemon retrying the utterance that MADE this card: not a new turn
            continue
        if not window_turn:
            _close(c)
        elif when is not None and _open(c, when):
            c.deadline = max(c.deadline or 0.0, now + LISTEN_TURN_S)


def audio_seconds(body: bytes, text: str = "") -> float:
    """How long a synthesized reply plays: the WAV header, else about 2.5 words a second."""
    try:
        with wave.open(io.BytesIO(body or b""), "rb") as wf:
            rate = wf.getframerate() or 0
            if rate > 0:
                return wf.getnframes() / float(rate)
    except Exception:  # noqa: BLE001
        pass
    return len(str(text or "").split()) / 2.5


# ── revise / remove / close / read ────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Outcome:
    status: str          # ok | removed | closed | not_yours | gone | failed | forgotten
    line: str = ""


def _touch(card: Card) -> None:
    card.last_at = time.monotonic()
    if not card.listening:
        card.deadline = card.last_at + WINDOW_S
    else:      # an accepted change by touch: listening is plainly still on (the page shows it), never shorter than before
        card.deadline = max(card.deadline or 0.0, card.last_at + LISTEN_IDLE_S)


async def revise(card_id: str, caller: Optional[str], updates: dict, *, panel: Optional[str] = None, panel_tap: bool = False,
                 line: str = "") -> Outcome:
    """Change the saved item by id. The adapter checks the card is still open immediately before its SQL. A forget of the member
    during the write: nothing about the change is announced (the row is the member's like any other)."""
    card = get(card_id)
    if card is None:
        return Outcome("gone")
    if not may_act(card, caller, panel=panel, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    if not _open(card):
        return Outcome("closed", CLOSED_LINE)
    s = seen(card.owner)
    card.words += _texts(updates)      # before the write: a forget that lands during it is matched against the new words too
    about = (card.line, line, *card.words)      # kept here: a forget that closes the card empties its own
    res = await adapter(card.kind).revise(card.owner, card.item_id, dict(updates), lambda: _open(card) and not forgot_since(s, *about))
    if forgot_since(s, *about):
        return Outcome("forgotten", OK_LINE)
    if res == "late":
        return Outcome("closed", CLOSED_LINE)
    if res == "gone":
        return Outcome("gone", CLOSED_LINE)
    if res != "ok":
        return Outcome("failed", res if isinstance(res, str) and res != "failed" else "I couldn't change that just now.")
    _touch(card)
    await _push(card, "changed", fields=sorted(updates))
    logger.info("item card revised: kind=%s fields=%s lens=%s", card.kind, sorted(updates), [len(str(v)) for v in updates.values()])
    return Outcome("forgotten", OK_LINE) if forgot_since(s, *about) else Outcome("ok", line)


async def remove(card_id: str, caller: Optional[str], *, panel: Optional[str] = None, panel_tap: bool = False) -> Outcome:
    card = get(card_id)
    if card is None:
        return Outcome("gone")
    if not may_act(card, caller, panel=panel, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    if not _open(card):
        return Outcome("closed", CLOSED_LINE)
    ad = adapter(card.kind)
    s = seen(card.owner)
    res = await ad.take_off(card.owner, card.item_id, lambda: _open(card) and not forgot_since(s))
    if forgot_since(s):
        return Outcome("forgotten", OK_LINE)
    if res == "late":
        return Outcome("closed", CLOSED_LINE)
    if res != "ok":
        return Outcome("failed", "I couldn't take that off just now, so it's still there.")
    card.closed = True
    await _push(card, "removed")
    logger.info("item card removed: kind=%s", card.kind)
    return Outcome("removed", ad.removed_line)


def close(card_id: str, caller: Optional[str], *, panel: Optional[str] = None, panel_tap: bool = False) -> Outcome:
    """Listening ended (the page says so) or the card's Done: the item stands. Closing changes nothing, so the requester or the
    card's own panel may do it; a write that has not reached its SQL yet sees it and stops. A card whose time already ran out
    is ``gone`` for everyone (nothing can change it any more; it is not marked closed, so a late revision is still told so)."""
    card = get(card_id)
    if card is None or card.closed or not _open(card):
        return Outcome("gone")
    if not may_act(card, caller, panel=panel, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    _close(card)
    return Outcome("ok")


async def read(card_id: str, caller: Optional[str], *, panel: Optional[str] = None, panel_tap: bool = False) -> tuple:
    """(state, data): ``open`` with the item's fields fetched BY ID, ``gone`` (closed, removed, erased, never known),
    ``unavailable`` (the item could not be READ just now: the card is still open), or ``not_yours``."""
    card = get(card_id)
    if card is None or not _open(card):
        return "gone", None
    if not may_act(card, caller, panel=panel, panel_tap=panel_tap):
        return "not_yours", None
    try:
        fields = await adapter(card.kind).fetch(card.owner, card.item_id)
    except Unavailable:
        return "unavailable", None      # the store could not be read: NOT "gone" (the page keeps the card and asks again)
    if fields is None or not _open(card):
        return "gone", None
    left = None if card.deadline is None else max(0, int((card.deadline - time.monotonic()) * 1000))
    return "open", {**fields, "card": {"card_id": card.id, "kind": card.kind, "guessed": list(card.guessed),
                                       "listening": card.listening, "window_ms": left}}


# ── what the requester says while the card is open ────────────────────────────────────────────────────────────────────────────
@dataclass
class Spoken:
    line: str
    card_id: str = ""
    mark: Optional[Seen] = None      # a line about the item checks ``forgot_since(mark)`` before it is said or stored


async def spoken(panel_id: Optional[str], speaker: Optional[str], text: str, *, window_turn: bool, cancel: bool,
                 confirm: bool) -> Optional[Spoken]:
    """A voice turn on a panel with an open card. None = not about the card (ordinary chat; the card stays while listening).
    ``window_turn``: the turn came in a follow-up / conversation window (no new wake word)."""
    card = _newest(panel_id, speaker) or _newest(panel_id)
    if card is None:
        # a card whose time ran out (its seconds, or listening ended on the server's clock) but that nobody closed: a late
        # revision is told so. One closed explicitly (a new wake word, Done, the page) is ordinary chat's again.
        late = [c for c in _CARDS.values() if c.panel_id == panel_id and not c.closed and owns(c.owner, speaker)]
        if not late:
            return None
        card = max(late, key=lambda c: c.last_at)      # a card without a voice session that closed: a late revision is told so
        if cancel or confirm or adapter(card.kind).parse(text, {}) is not None:
            return Spoken(CLOSED_LINE, card.id)
        return None
    if card.listening and not window_turn:
        _close(card)      # a new wake word: listening ended; later changes go through the ordinary voice path
        return None
    ad = adapter(card.kind)
    mark = seen(card.owner)
    # WHO first, then the read: the saved item is fetched only for someone who may act on it. Anyone else's words are parsed
    # against nothing (enough to tell "that was about the card" for the not-yours line), never against the requester's event.
    allowed = may_act(card, speaker, panel=panel_id)      # the turn's own panel: the guest bound (see ``may_act``)
    fields: Optional[dict] = {}
    if allowed and not (cancel or confirm):
        try:
            fields = await ad.fetch(card.owner, card.item_id)
        except Unavailable:
            fields = None
    turn = None if (cancel or confirm) else ad.parse(text, fields or {})
    if not (cancel or confirm or turn is not None):
        return None
    if not allowed:
        return Spoken(NOT_YOURS_LINE, card.id, mark)
    if confirm:
        close(card.id, speaker, panel=panel_id)
        return Spoken(OK_LINE, card.id, mark)
    if cancel:
        return Spoken((await remove(card.id, speaker, panel=panel_id)).line or CLOSED_LINE, card.id, mark)
    if not turn.updates:      # the card asked which word: the requester's answer is the next follow-up
        _touch(card)
        return Spoken(turn.reply, card.id, mark)
    out = await revise(card.id, speaker, turn.updates, panel=panel_id, line=turn.reply)
    return Spoken(out.line or CLOSED_LINE, card.id, mark)


def _reset_for_tests() -> None:
    _CARDS.clear()
    _TURNS.clear()
    _FORGOTTEN.clear()
    _STAMPS.clear()
    _BLIND.clear()
