"""The panel's JUST-ADDED ITEM CARD: save first, then a short chance to revise (flag-dark per item type; the first and only type
is the calendar event, ``panel_event_card``, behind ``ZOE_PANEL_EVENT_CARD``, default OFF).

Owner 2026-12-10: "if you add an event via voice, zoe should then say she has added it, the card will be displayed and she will
be listening for additional commands at that stage ... once she stops listening then realistically the card should disappear and
everything be accepted". The lifecycle, the same for every item type (``docs/knowledge/panel-event-card.md``):

- ADD: the item is saved at once, for the REQUESTER, through the type's own create executor (``Adapter.save``). The card shows it
  as added. A save that fails says so and opens no card. A retried turn (same turn key) never saves twice.
- REVISE: while the card is open, ONLY the requester may change the saved item BY ID (``Adapter.revise``) or remove it
  (``Adapter.delete``), by voice or touch. A panel tap with no signed-in person counts as the requester: the panel is the one the
  requester just spoke to (every card is opened by that panel's own voice turn) and the card is open for seconds. Anyone else
  (another member, a guest, an unidentified voice) is refused with the not-yours line and changes nothing.
- CLOSE: a card opened by a voice turn through the panel's daemon (``listening``) stays open while the follow-up chain runs: the
  page closes it when listening ends (it knows: no follow-up window opened, or one closed unanswered) and tells the server; the
  server also closes it on the next wake-word turn on that panel and never accepts a revision past ``CAP_S`` after the card's last
  activity (a lost end signal). A spoken revision is accepted only as a follow-up-window turn. A card opened without a voice session
  (a typed turn) closes ``WINDOW_S`` after it is shown; each accepted revision restarts that. Every limit is checked on the SERVER
  right before the write; a late revision is answered truthfully and changes nothing.
- FORGET: a forget or member delete of the requester while their card is open HARD-erases the item by id (``Adapter.erase``; a
  failure is retried once, then counted, logged at ERROR and left to the forget retry: ``Adapter.mark_erase_pending``) and closes
  the card; only a neutral line is said. After the card closed it is ordinary forget.
- PRIVACY: no push carries item words: the page fetches the item by id (``read``), which answers ``gone`` for a closed, erased or
  removed one. Logs carry field names, lengths and exception classes only.

A new item type supplies one ``Adapter`` and registers it (``register``); nothing here names a type.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
import uuid
import wave
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

WINDOW_S = 5.0          # a card opened WITHOUT a voice session: open this long after it is shown (owner, 2026-12-10)
CAP_S = 60.0            # safety cap: never revisable this long after the card's last activity (a lost end-of-listening signal)
ACTION = "panel_item_card"      # the one push type: {op: open | changed | removed | close, card_id, kind[, fields]}
ERASE_RETRY_DELAY_S = 0.25      # one retry of a failed erase after this pause (a pool blip); tests set 0
ERASE_FAILURES = 0              # items a forget overtook that could NOT be erased (after the retry): counted, logged at ERROR
SAVE_WAIT_S = 15.0              # a forget waits at most this long for a save in flight before it FAILS (says nothing is done)
WRITE_TIMEOUT_S = 10.0          # a revision / removal holds the card's lock at most this long (the forget's erase waits for it)

NOT_YOURS_LINE = "I can't change that for you. Only the person who added it can."
FORGOTTEN_LINE = "Okay, I've let that go."
ERASE_FAILED_LINE = "Something went wrong there, so I couldn't finish letting that go."
CLOSED_LINE = "That's saved now. Ask me again to change it."
OK_LINE = "Okay."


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
    delete: Callable[[str, str], Awaitable[bool]]                       # the type's own delete, by id
    erase: Callable[[str, str], Awaitable[Any]]                         # a HARD erase by id (raises on failure)
    mark_erase_pending: Callable[[str, str], Awaitable[bool]]           # the forget machinery's durable retry for one id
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
    line: str                   # what Zoe said (process memory only, dropped on a forget; a retried turn says it again)
    last_at: float
    deadline: Optional[float] = None    # a card WITHOUT a voice session: when it closes (set once it is shown)
    closed: bool = False
    forgot: bool = False                # a forget landed while it was open: its item is owed a hard erase
    settled: Optional[bool] = None      # that erase: True = gone or durably left to the retry, False = neither
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)      # held across every write; a forget's erase waits for it
    saving: Optional[asyncio.Future] = None   # a PLACEHOLDER while its save runs: resolves to the ids the save wrote. Never
                                              # shown, fetched or revisable; a forget waits for it (bounded) before it erases
    outcome: Optional[asyncio.Future] = None  # what ``add`` answered: a retried turn with the same key gets the same answer


_CARDS: dict[str, Card] = {}
_BY_TURN: dict[str, "Card"] = {}      # turn key -> the card its first call opened (kept until the cap, even once erased)
_FORGOTTEN: dict[str, float] = {}
_TASKS: set = set()


def _is_guest(user_id: Optional[str]) -> bool:
    """THE one guest normaliser: no identity, or any guest-shaped / sentinel id (case-insensitive)."""
    u = str(user_id or "").strip().lower()
    return u in ("", "guest", "voice-guest", "voice-daemon", "anonymous") or u.startswith("guest-")


def owns(owner: Optional[str], caller: Optional[str]) -> bool:
    """The requester alone: the same id; a guest's card is any guest's on that panel (guest ids name no one person)."""
    owner, caller = str(owner or "").strip(), str(caller or "").strip()
    if not owner:
        return False
    return _is_guest(caller) if _is_guest(owner) else caller == owner


def may_act(card: Card, caller: Optional[str], *, panel_tap: bool) -> bool:
    """``panel_tap``: an unidentified tap that the route has bound to THIS card's panel (``panel_principal.panel_of``)."""
    return owns(card.owner, caller) or (panel_tap and _is_guest(caller))


def _sweep(now: float) -> None:
    for cid, c in list(_CARDS.items()):
        if now - c.last_at > CAP_S:      # a closed card is kept until then, so a late revision is answered truthfully
            _CARDS.pop(cid, None)
    for k, c in list(_BY_TURN.items()):
        if now - c.last_at > CAP_S:
            _BY_TURN.pop(k, None)


def _open(card: Optional[Card], now: Optional[float] = None) -> bool:
    """Still revisable: not closed, inside the cap, and (no voice session) inside its window. Checked right before a write."""
    now = time.monotonic() if now is None else now
    if card is None or card.closed or card.saving is not None or now - card.last_at > CAP_S:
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


# ── forget ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _erased_since(uid: str, owner: Optional[str], erase_gen: int, since: float) -> bool:
    try:
        import user_erase_gate as gate

        moved = gate.generation(uid) != erase_gen or gate.in_progress(uid)
    except Exception:  # noqa: BLE001
        moved = False
    return moved or forgotten_since(uid, since) or forgotten_since(owner, since)


def erase_mark(user_id: Optional[str], owner: Optional[str] = None) -> tuple:
    """Taken BEFORE an await whose result may carry item words; ``erased_after`` says whether a forget of either landed since."""
    uid = str(user_id or "").strip()
    try:
        import user_erase_gate as gate

        g = gate.generation(uid)
    except Exception:  # noqa: BLE001
        g = 0
    return uid, owner, g, time.monotonic()


def erased_after(mark: tuple) -> bool:
    uid, owner, g, at = mark
    return _erased_since(uid, owner, g, at)


def forgotten_since(user_id: Optional[str], since: float) -> bool:
    return _FORGOTTEN.get(str(user_id or "").strip(), float("-inf")) >= since


async def _erase(ad: Adapter, owner: str, ids: list) -> int:
    """HARD-erase each id (retried once); one still failing is counted, logged at ERROR and handed to the forget retry. The
    number of ids that are NEITHER erased NOR durably left to the retry (0 = every one is gone or will be)."""
    global ERASE_FAILURES
    lost = 0
    for item_id in ids:
        for attempt in (1, 2):
            try:
                await ad.erase(owner, item_id)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 1:
                    logger.warning("item card: erase failed, retrying once (%s)", type(exc).__name__)
                    await asyncio.sleep(ERASE_RETRY_DELAY_S)
                    continue
                ERASE_FAILURES += 1
                logger.error("item card: a forgotten item was NOT erased (%s) - left to the forget retry", type(exc).__name__)
                try:
                    durable = bool(await ad.mark_erase_pending(owner, item_id))
                except Exception as exc2:  # noqa: BLE001
                    logger.error("item card: the erase retry marker failed (%s)", type(exc2).__name__)
                    durable = False
                if not durable:
                    lost += 1
                    logger.error("item card: the erase retry was NOT recorded anywhere durable")
    logger.info("item card erase: items=%s lost=%s", len(ids), lost)
    return lost


def forget_member(user_id: Optional[str]) -> int:
    """The SYNCHRONOUS half of a forget or member delete (``forget_redact.clear_calendar_memo``): stamps the forget (a save or a
    line in flight sees it), and every OPEN card of theirs closes at once and is marked as owing a hard erase. The erase itself
    is awaited by the forget's async path (``forget``), never fired and forgotten."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    if not _CARDS and not any(a.enabled() for a in list(_TYPES.values())):
        return 0      # every item type off and no card in process: main's forget, nothing more
    _FORGOTTEN[uid] = time.monotonic()
    n = 0
    for c in list(_CARDS.values()):
        if c.owner != uid:
            continue
        n += 1
        c.line = ""      # its words leave process memory now
        if c.saving is not None:
            c.forgot, c.closed = True, True      # its save is still running: the erase waits for what it writes
        elif _open(c) or c.forgot:
            c.forgot, c.closed = True, True
            _spawn(_push(c, "close"))      # the screen only; the page also re-checks by id
        else:
            _CARDS.pop(c.id, None)
    return n


async def _settle(card: Card) -> bool:
    """The forgotten card's erase, once: after any write in flight (the card's lock) and, for a card whose save is still running,
    after that save (``SAVE_WAIT_S`` at most), every row it wrote is hard-erased (twice at most) or durably left to the forget
    retry. True only then. A save still running after the bound: False (the forget fails and says so; when the save does end,
    ``add`` sees the forget and erases what it wrote itself)."""
    async with card.lock:
        if card.settled is None:
            ad = adapter(card.kind)
            if card.saving is not None:
                try:
                    ids = await asyncio.wait_for(asyncio.shield(card.saving), SAVE_WAIT_S)
                except asyncio.TimeoutError:
                    logger.error("item card: a forget waited %.0f s for a save in flight; the forget is NOT done", SAVE_WAIT_S)
                    return False
            else:
                ids = [card.item_id]
            card.settled = ad is not None and await _erase(ad, card.owner, list(ids)) == 0
        if card.settled:
            _CARDS.pop(card.id, None)
        return bool(card.settled)


async def forget(user_id: Optional[str]) -> bool:
    """The forget's ASYNC half (``forget_redact.on_forget``, ``MemoryService.delete_user``), awaited before the forget reports
    done: every card the forget closed has its item erased or durably marked. False when one is neither (the caller does not
    say "forgotten")."""
    forget_member(user_id)
    uid = str(user_id or "").strip()
    ok = True
    for c in [c for c in list(_CARDS.values()) if c.owner == uid and c.forgot]:
        ok = await _settle(c) and ok
    return ok


async def settled_after_forget(card_id: Optional[str]) -> bool:
    """For a line about a card a forget overtook: its erase is done (or durably owed). Waits for it if it is still running."""
    card = get(card_id)
    if card is None:
        return True       # settled and dropped, or never opened
    return await _settle(card) if card.forgot else True


# ── add ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Added:
    line: str
    card_id: str = ""
    forgotten: bool = False
    erase_failed: bool = False


async def add(kind: str, panel_id: str, owner: str, request: dict, *, turn_key: str = "", listening: bool) -> Added:
    """Save the item NOW for ``owner`` and open its card on ``panel_id``. The card is registered as a PLACEHOLDER (with the turn
    key) before the save is awaited, so a forget landing during the save waits for it and erases what it wrote, and a retried
    turn (same ``turn_key``, even while the first save runs) never saves twice: it gets the first call's answer."""
    ad = adapter(kind)
    owner = str(owner or "").strip()
    _sweep(time.monotonic())
    if turn_key and turn_key in _BY_TURN:
        first = _BY_TURN[turn_key]
        out = await asyncio.shield(first.outcome)      # the first call's answer, never a second save
        if first.forgot:      # ... unless a forget overtook it since: then none of its words
            return Added(line=FORGOTTEN_LINE if first.settled else ERASE_FAILED_LINE, forgotten=bool(first.settled),
                         erase_failed=not first.settled)
        return out
    loop = asyncio.get_running_loop()
    card = Card(id=uuid.uuid4().hex, kind=kind, panel_id=str(panel_id), owner=owner, item_id="", guessed=[],
                listening=listening, line="", last_at=time.monotonic(), saving=loop.create_future(), outcome=loop.create_future())
    _CARDS[card.id] = card
    if turn_key:
        _BY_TURN[turn_key] = card
    try:
        out = await _add(ad, card, owner, request)
    except BaseException:
        if not card.saving.done():
            card.saving.set_result([])
        card.closed = True
        _CARDS.pop(card.id, None)
        card.outcome.set_result(Added(line="I couldn't add that just now, so nothing was saved."))
        raise
    card.outcome.set_result(out)
    return out


async def _add(ad: Adapter, card: Card, owner: str, request: dict) -> Added:
    mark = erase_mark(owner, owner)
    saved = await ad.save(owner, request)
    ids = list(saved.ids)
    card.saving.set_result(ids)      # a forget waiting on this save goes on with exactly what it wrote
    card.line = saved.line
    if erased_after(mark) or card.forgot:      # a forget landed during the save: what it wrote is erased by id, nothing is said
        card.forgot, card.closed = True, True
        ok = await _settle(card)
        return Added(line=FORGOTTEN_LINE if ok else ERASE_FAILED_LINE, forgotten=ok, erase_failed=not ok)
    if len(ids) != 1:      # nothing written (say why), or not exactly one row (it is saved, but there is no one id to revise)
        card.closed = True
        _CARDS.pop(card.id, None)
        return Added(line=saved.line)
    card.item_id, card.guessed, card.last_at = str(ids[0]), list(saved.guessed), time.monotonic()
    card.saving = None      # now a real card: shown, fetched and revisable
    await _push(card, "open")
    logger.info("item card opened: kind=%s listening=%s guessed=%s", card.kind, card.listening, sorted(card.guessed))
    return Added(line=saved.line, card_id=card.id)


def shown(card_id: str, *, spoken_s: float = 0.0) -> None:
    """Zoe has said the line (``spoken_s``: the reply audio's length): the card's clock starts now. A card without a voice session
    closes ``WINDOW_S`` after the line ends."""
    c = get(card_id)
    if c is None or c.closed:
        return
    c.last_at = time.monotonic() + max(0.0, spoken_s)
    if not c.listening:
        c.deadline = c.last_at + WINDOW_S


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


async def _locked_write(card: Card, write) -> Optional[Any]:
    """Run ``write`` holding the card's lock (bounded): a forget's erase waits for it, so nothing writes after an erase. None when
    the lock or the write timed out, or the card closed while the write waited for the lock."""
    try:
        await asyncio.wait_for(card.lock.acquire(), WRITE_TIMEOUT_S)
    except asyncio.TimeoutError:
        return None
    try:
        if not _open(card):
            return "late"
        return await asyncio.wait_for(write(), WRITE_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("item card: a write timed out")
        return None
    finally:
        card.lock.release()


async def _forgot_line(card: Card) -> Outcome:
    """A forget overtook this write: the line is the neutral one only once the item is gone or durably owed."""
    return Outcome("forgotten", FORGOTTEN_LINE) if await settled_after_forget(card.id) else Outcome("failed", ERASE_FAILED_LINE)


async def revise(card_id: str, caller: Optional[str], updates: dict, *, panel_tap: bool = False, line: str = "") -> Outcome:
    """Change the saved item by id, holding the card's lock; the open check runs again right before the write."""
    card = get(card_id)
    if card is None:
        return Outcome("gone")
    if not may_act(card, caller, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    if not _open(card):
        return Outcome("closed", CLOSED_LINE)
    ad = adapter(card.kind)
    mark = erase_mark(card.owner, card.owner)
    res = await _locked_write(card, lambda: ad.revise(card.owner, card.item_id, dict(updates), lambda: _open(card)))
    if erased_after(mark) or card.forgot:
        return await _forgot_line(card)
    if res == "late":
        return Outcome("closed", CLOSED_LINE)
    if res == "gone":
        return Outcome("gone", CLOSED_LINE)
    if res != "ok":
        return Outcome("failed", res if isinstance(res, str) and res != "failed" else "I couldn't change that just now.")
    _touch(card)
    await _push(card, "changed", fields=sorted(updates))
    logger.info("item card revised: kind=%s fields=%s lens=%s", card.kind, sorted(updates), [len(str(v)) for v in updates.values()])
    if erased_after(mark) or card.forgot:
        return await _forgot_line(card)
    return Outcome("ok", line)


async def remove(card_id: str, caller: Optional[str], *, panel_tap: bool = False) -> Outcome:
    card = get(card_id)
    if card is None:
        return Outcome("gone")
    if not may_act(card, caller, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    if not _open(card):
        return Outcome("closed", CLOSED_LINE)
    ad = adapter(card.kind)
    mark = erase_mark(card.owner, card.owner)
    res = await _locked_write(card, lambda: ad.delete(card.owner, card.item_id))
    if erased_after(mark) or card.forgot:
        return await _forgot_line(card)
    if res == "late":
        return Outcome("closed", CLOSED_LINE)
    if res is not True:
        return Outcome("failed", "I couldn't take that off just now, so it's still there.")
    card.closed = True
    await _push(card, "removed")
    logger.info("item card removed: kind=%s", card.kind)
    return Outcome("removed", ad.removed_line)


async def close(card_id: str, caller: Optional[str], *, panel_tap: bool = False) -> Outcome:
    """Listening ended (the page says so) or the card's Done: the item stands. Closing changes nothing, so the requester or the
    card's own panel may do it; it waits for a write in flight (the card's lock, bounded) and then no other write starts."""
    card = get(card_id)
    if card is None or card.closed:
        return Outcome("gone")
    if not may_act(card, caller, panel_tap=panel_tap):
        return Outcome("not_yours", NOT_YOURS_LINE)
    try:
        await asyncio.wait_for(card.lock.acquire(), WRITE_TIMEOUT_S)
    except asyncio.TimeoutError:
        _close(card)
        return Outcome("ok")
    try:
        _close(card)
    finally:
        card.lock.release()
    return Outcome("ok")


async def read(card_id: str, caller: Optional[str], *, panel_tap: bool = False) -> tuple:
    """(state, data): ``open`` with the item's fields fetched BY ID, ``gone`` (closed, removed, erased, never known), or
    ``not_yours``."""
    card = get(card_id)
    if card is None or not _open(card):
        return "gone", None
    if not may_act(card, caller, panel_tap=panel_tap):
        return "not_yours", None
    fields = await adapter(card.kind).fetch(card.owner, card.item_id)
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
    mark: Optional[tuple] = None


async def spoken(panel_id: Optional[str], speaker: Optional[str], text: str, *, window_turn: bool, cancel: bool,
                 confirm: bool) -> Optional[Spoken]:
    """A voice turn on a panel with an open card. None = not about the card (ordinary chat; the card stays while listening).
    ``window_turn``: the turn came in a follow-up / conversation window (no new wake word)."""
    card = _newest(panel_id, speaker) or _newest(panel_id)
    if card is None:
        late = [c for c in _CARDS.values() if c.panel_id == panel_id and not c.listening and owns(c.owner, speaker)]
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
    mark = erase_mark(card.owner, card.owner)
    fields = await ad.fetch(card.owner, card.item_id) if not (cancel or confirm) else {}
    turn = None if (cancel or confirm) else ad.parse(text, fields or {})
    if not (cancel or confirm or turn is not None):
        return None
    if not owns(card.owner, speaker):
        return Spoken(NOT_YOURS_LINE, card.id, mark)
    if confirm:
        await close(card.id, speaker)
        return Spoken(OK_LINE, card.id, mark)
    if cancel:
        return Spoken((await remove(card.id, speaker)).line or CLOSED_LINE, card.id, mark)
    if not turn.updates:      # the card asked which word: the requester's answer is the next follow-up
        _touch(card)
        return Spoken(turn.reply, card.id, mark)
    out = await revise(card.id, speaker, turn.updates, line=turn.reply)
    return Spoken(out.line or CLOSED_LINE, card.id, mark)


def _reset_for_tests() -> None:
    _CARDS.clear()
    _BY_TURN.clear()
    _FORGOTTEN.clear()
