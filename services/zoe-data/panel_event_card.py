"""The panel's NEW-EVENT CARD (flag-dark ``ZOE_PANEL_EVENT_CARD``, default OFF, read per call).

Off = main, byte for byte: the spoken calendar create still pushes the old ``calendar_event`` action form and nothing in this
module runs (one flag read per turn). On: the spoken create pushes ``calendar_event_card`` instead. The panel draws the EVENT
SHEET filled with what Zoe understood (``touch/home.html`` EVCARD block + ``js/touch-event-detail.js`` ``renderNewCard``).

What this module owns (``docs/knowledge/panel-event-card.md``):

- the card's data (``build_card``): the event fields and which of them Zoe GUESSED (``defaulted``). The card waits for a tap
  on "Add to calendar" or a spoken yes; nothing adds it by itself;
- ONE save per card (``save_card``): the form is taken out of the active-form table before the write, so a tap and a spoken
  yes save once; once a save has started the card can no longer be cancelled (Undo is the way back);
- the spoken edits while a card is open (``parse_card_utterance``): spelling fixes ("change the spelling of X to Y", "it's
  spelled Y", letter by letter), "make it Friday", "change the time to 4", "make it an hour and a half", "it's at <place>",
  "call it X" - capitals kept as heard, matching case-insensitive; dates and times through the repo's own parsers;
- the UNDO window after a save (``undo_recent``): the event just created, and only that one, deleted through the calendar
  door's own spoken-delete statement (the speaker's own row).

Logs carry field NAMES, lengths and exception classes only, never what a person said.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional


logger = logging.getLogger(__name__)

ENV = "ZOE_PANEL_EVENT_CARD"
PANEL_TYPE = "calendar_event_card"

# How long the "Added to your calendar - Undo" strip (and a spoken "undo that") can take the event back.
UNDO_WINDOW_S = 8.0
# Slack on the server side of the undo window: the strip's own 8 s start when the panel draws it, a little later.
_UNDO_GRACE_S = 4.0

EVENT_FIELDS = ("title", "date", "time", "duration", "category", "location", "notes", "recurring")
TEXT_FIELDS = ("title", "location", "notes")
# A touch edit may change these (title/place/notes are said or done on the phone, never typed on the panel).
TOUCH_FIELDS = ("date", "time", "duration", "category")
CATEGORIES = ("general", "work", "personal", "family", "health", "social", "appointment", "birthday")


def enabled() -> bool:
    from typed_env import env_bool

    return env_bool(ENV, False)


# ── the card's data ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def duration_minutes(raw: object) -> Optional[int]:
    """Minutes for a spoken length ("90", "2 hours", "an hour and a half", "half an hour", "45 minutes"), else None."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    if s.isdigit():
        n = int(s)
        return n if 0 < n <= 24 * 60 else None
    words = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "ninety": 90, "forty five": 45,
             "forty-five": 45, "thirty": 30, "fifteen": 15, "twenty": 20}
    if re.fullmatch(r"(?:a\s+)?half\s+(?:an\s+)?hour|half\s+an\s+hour", s):
        return 30
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?|a|an|one|two|three|four|five|six)\s+)?(?:hours?|hrs?)(?:\s+and\s+(?:a\s+)?(half|quarter))?"
                     r"(?:\s+and\s+(\d+|fifteen|twenty|thirty|forty five|forty-five)\s+(?:minutes?|mins?))?", s)
    if m and (m.group(1) or s.startswith("hour")):
        h = m.group(1) or "1"
        hours = float(h) if re.fullmatch(r"\d+(?:\.\d+)?", h) else words.get(h, 1)
        n = int(round(hours * 60))
        if m.group(2) == "half":
            n += 30
        elif m.group(2) == "quarter":
            n += 15
        if m.group(3):
            n += int(m.group(3)) if m.group(3).isdigit() else words.get(m.group(3), 0)
        return n if 0 < n <= 24 * 60 else None
    m = re.fullmatch(r"(?:an?\s+)?(\d+|fifteen|twenty|thirty|forty five|forty-five|ninety)\s+(?:minutes?|mins?)", s)
    if m:
        v = m.group(1)
        n = int(v) if v.isdigit() else words.get(v, 0)
        return n if 0 < n <= 24 * 60 else None
    return None


def _bare_title(title: str) -> bool:
    try:
        from calendar_service import is_bare_title

        return bool(is_bare_title(title))
    except Exception:  # noqa: BLE001 - cannot judge: never auto-add
        return True


def build_card(slots: dict, parsed_date: str, parsed_time: str, *, date_said: bool, time_said: bool) -> dict:
    """The card payload's ``data``: the event fields + ``card`` (form id, what was guessed)."""
    slots = slots or {}
    title = str(slots.get("title") or slots.get("event") or "").strip()
    dur = duration_minutes(slots.get("duration"))
    cat = str(slots.get("category") or "").strip().lower()
    defaulted = []
    if not date_said:
        defaulted.append("date")
    if not time_said or not parsed_time:
        defaulted.append("time")
    if not cat:
        defaulted.append("category")
    data = {
        "title": title,
        "date": parsed_date,
        "time": parsed_time or "",
        "duration": str(dur) if dur else "",
        "category": cat or "general",
        "location": str(slots.get("location") or "").strip(),
        "notes": str(slots.get("notes") or "").strip(),
        "recurring": str(slots.get("recurring") or slots.get("recurrence") or "").strip(),
    }
    data["card"] = {
        "form_id": uuid.uuid4().hex,
        "defaulted": defaulted,
        "undo_ms": int(UNDO_WINDOW_S * 1000),
    }
    return data


def persisted_card(data: dict) -> dict:
    """What of the card may be PERSISTED (the ``ui_actions`` row and its ledger, which no forget path reaches): its id and
    shape only, never the title, place or notes. The page fetches the content by id (``GET /api/ui/panel/form/card``)."""
    return {"card": dict((data or {}).get("card") or {})}


def card_content(panel_id: Optional[str], form_id: Optional[str]) -> Optional[dict]:
    """The OPEN card's fields as the page draws them (``data`` with its ``card``), or None when it is not open."""
    e = _entry(panel_id, form_id)
    if e is None:
        return None
    slots = dict(e.get("slots") or {})
    out = {k: slots.get(k, "") for k in EVENT_FIELDS}
    out["card"] = dict(slots.get("card") or {"form_id": form_id})
    return out


def card_owner(panel_id: Optional[str], form_id: Optional[str]) -> Optional[str]:
    """Whose card this id is, wherever it is now (open, being saved, the most recent save), or None."""
    e = _entry(panel_id, form_id)
    if e is not None:
        return e.get("owner_user_id")
    r = inflight(panel_id, form_id)
    if r is not None:
        return r.get("owner_user_id")
    last = recent(panel_id)
    return last.get("user_id") if last and last.get("form_id") == form_id else None


def old_panel_fields() -> list:
    """``fields`` for a panel build without the card: its generic action form draws these (the old form, still usable)."""
    return [
        {"name": "title", "label": "Event title", "type": "text"},
        {"name": "date", "label": "Date", "type": "date"},
        {"name": "time", "label": "Time", "type": "time"},
        {"name": "location", "label": "Location", "type": "text"},
        {"name": "notes", "label": "Notes", "type": "text"},
    ]


def _say_day(iso: str) -> str:
    try:
        from intent_router import _spoken_day

        return _spoken_day(iso)
    except Exception:  # noqa: BLE001
        return ""


def _say_clock(hhmm: str) -> str:
    try:
        from intent_router import _say_clock as _sc

        return _sc(hhmm)
    except Exception:  # noqa: BLE001
        return ""


def card_reply(data: dict) -> str:
    """Zoe's line when the card opens: a short read-back that ASKS. Never says "added", never promises to add it."""
    title = str(data.get("title") or "").strip()
    day = _say_day(str(data.get("date") or ""))
    clock = _say_clock(str(data.get("time") or "")) if data.get("time") else ""
    when = (day + (f" at {clock}" if clock else "")).strip()
    head = ", ".join(p for p in (title, when) if p)
    head = (head[0].upper() + head[1:]) if head else "A new event"
    if not title or _bare_title(title):
        return f"{head}. What should I call it? Say yes when it's right."
    if "date" in ((data.get("card") or {}).get("defaulted") or ()) or not data.get("time"):
        return f"{head}. Check the day and time, then say yes to add it."
    return f"{head}. Shall I add it?"


# ── the active form ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _entry(panel_id: Optional[str], form_id: Optional[str] = None) -> Optional[dict]:
    from panel_form_state import get_active_form

    e = get_active_form(panel_id) if panel_id else None
    if not e or e.get("panel_type") != PANEL_TYPE:
        return None
    if form_id and e.get("form_id") != form_id:      # strict: a card not yet bound (no id) is not the card asked for
        return None
    return e


def owner_allows(panel_id: Optional[str], form_id: Optional[str], caller_user_id: Optional[str]) -> Optional[bool]:
    """Is ``caller_user_id`` allowed to act on THIS open card? ``panel_form_state.caller_may_act`` - the rule Confirm uses.
    None when that card is not open."""
    from panel_form_state import caller_may_act

    e = _entry(panel_id, form_id) if form_id else None
    if e is None:
        return None
    return caller_may_act(e.get("owner_user_id"), caller_user_id)


def register(panel_id: str, data: dict, *, owner_user_id: Optional[str]) -> None:
    """The card becomes this panel's active form, bound to ITS id, before anything is awaited (the panel's generation moves, so
    nothing that awaited on an earlier card can act on this one)."""
    from panel_form_state import set_active_form

    card = (data or {}).get("card") or {}
    set_active_form(panel_id, PANEL_TYPE, dict(data or {}), owner_user_id=owner_user_id)
    e = _entry(panel_id)
    if e is not None:
        e["form_id"] = card.get("form_id")


def set_field(panel_id: Optional[str], field: str, value: str, form_id: Optional[str] = None) -> bool:
    e = _entry(panel_id, form_id)
    if e is None or field not in EVENT_FIELDS:
        return False
    e.setdefault("slots", {})[field] = value
    return True


def still_current(panel_id: Optional[str], form_id: Optional[str], gen: int) -> bool:
    """THE re-check after an await: the panel's open form is still THIS card, and nothing has changed which form is open since
    ``gen`` was taken (``panel_form_state.generation``: bumped by every register, cancel, close, save and expiry)."""
    from panel_form_state import generation

    return generation(panel_id) == gen and _entry(panel_id, form_id) is not None


# ── Cancel versus a save in flight ───────────────────────────────────────────────────────────────────────────────────────────
# ONE rule: once Confirm has STARTED a save for a card id, that card can no longer be cancelled. A Cancel for it is refused with
# a truthful line and marks nothing; Undo by card id (owner-only) is the only way back. A Cancel accepted BEFORE Confirm needs no
# mark: it clears the card, so a later Confirm finds no card and saves nothing ("gone").
# card id -> {panel_id, owner_user_id}: the saves running right now, keyed by CARD (two cards on one panel never hide each other).
_INFLIGHT: dict[str, dict] = {}


def inflight(panel_id: Optional[str], form_id: Optional[str]) -> Optional[dict]:
    """THIS card's save, when it is running right now on this panel (its owner, for the owner rule), else None."""
    r = _INFLIGHT.get(form_id or "")
    return r if r and r.get("panel_id") == panel_id else None


def inflight_on(panel_id: Optional[str]) -> list:
    """Every card being saved on this panel right now: [(card id, {panel_id, owner_user_id})]."""
    return [(fid, r) for fid, r in list(_INFLIGHT.items()) if r.get("panel_id") == panel_id]


def card_state(panel_id: Optional[str], form_id: Optional[str]) -> str:
    """What became of THIS card id on this panel: ``open`` (the active form), ``saving`` (its save is running), ``saved`` (the
    panel's most recent save, inside its undo window) or ``gone`` (cancelled, closed, replaced, expired, or never known)."""
    if not form_id:
        return "gone"
    if _entry(panel_id, form_id) is not None:
        return "open"
    if inflight(panel_id, form_id) is not None:
        return "saving"
    r = recent(panel_id)
    return "saved" if r and r.get("form_id") == form_id else "gone"


# ── save + undo ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
# panel_id -> the panel's MOST RECENT save only: {event_id, user_id (the owner), form_id, until}. Ids, owner, expiry - no title, no
# words. Swept at expiry on every access and every new save; cleared by member on a forget or a member delete (``forget_member``).
_RECENT: dict[str, dict] = {}


@dataclass
class SaveResult:
    saved: bool
    line: str
    event_id: str = ""
    already: bool = False
    forgotten: bool = False      # a forget landed during the save: nothing kept, nothing to say about the event
    erase_failed: bool = False   # a forget landed and what the save wrote could NOT be erased: a FAILURE (left to the forget retry)


def _take(panel_id: Optional[str], form_id: Optional[str]) -> Optional[dict]:
    """The card's active form, REMOVED from the table (no await between the check and the pop: one save per form)."""
    from panel_form_state import clear_active_form

    e = _entry(panel_id, form_id)
    if e is None:
        return None
    clear_active_form(panel_id)
    return e


def _slots_for_save(e: dict, overrides: Optional[dict]) -> dict:
    slots = dict(e.get("slots") or {})
    for k, v in (overrides or {}).items():
        if k in EVENT_FIELDS and v is not None:
            slots[k] = str(v)
    return {k: slots.get(k, "") for k in ("title", "date", "time", "duration", "category", "location", "notes")}


async def _broadcast(panel_id: str, action_type: str, payload: dict, key: str) -> None:
    try:
        from push import broadcaster, panel_channel

        await broadcaster.broadcast(panel_channel(panel_id), "ui_action", {
            "action": {"id": f"event_card_{key}_{uuid.uuid4().hex[:8]}", "action_type": action_type,
                       "payload": {"panel_id": panel_id, **payload}},
        })
    except Exception as exc:  # noqa: BLE001 - the save stands; the panel re-reads nothing, its card times out
        logger.debug("event card broadcast failed: %s", type(exc).__name__)


async def save_card(panel_id: Optional[str], *, form_id: Optional[str] = None, user_id: Optional[str] = None,
                    overrides: Optional[dict] = None, via: str = "tap") -> SaveResult:
    """Save the open card ONCE, through the same calendar_create executor the Confirm button and the spoken yes use (the create
    executor, the kernel door, the write receipt). A card already saved or discarded is a no-op (``already``). The card reads as
    ``saving`` from the take until its outcome is recorded."""
    from panel_form_state import generation

    taken_at = time.monotonic()
    if not form_id:
        return SaveResult(saved=False, line="", already=True)      # a save names its card; it never saves "whichever is open"
    e = _take(panel_id, form_id)
    if e is None:
        return SaveResult(saved=False, line="", already=True)
    gen = generation(panel_id)      # after the take: anything that changes which form is open from here on moves it
    fid = e.get("form_id")
    _INFLIGHT[fid] = {"panel_id": panel_id, "owner_user_id": e.get("owner_user_id")}      # from here it cannot be cancelled
    try:
        return await _save_taken(panel_id, e, gen, taken_at, user_id, overrides, via)
    finally:
        _INFLIGHT.pop(fid, None)      # only once the outcome is recorded (a save, a restore, or nothing)


def _erased_since(uid: str, owner: Optional[str], erase_gen: int, taken_at: float) -> bool:
    """A forget or member delete of the person this save is for landed since it began (the erase gate, as the voice path's
    writers use it, plus the card's own forget stamp for an entity forget)."""
    try:
        import user_erase_gate as gate

        moved = gate.generation(uid) != erase_gen or gate.in_progress(uid)
    except Exception:  # noqa: BLE001
        moved = False
    return moved or forgotten_since(uid, taken_at) or forgotten_since(owner, taken_at)


async def _save_taken(panel_id, e: dict, gen: int, taken_at: float, user_id, overrides, via: str) -> SaveResult:
    from panel_form_state import generation, get_active_form

    fid = e.get("form_id")
    uid = str(user_id or e.get("owner_user_id") or "").strip()
    slots = _slots_for_save(e, overrides)
    line, event_id = "", ""
    started = None
    try:
        import user_erase_gate as gate

        erase_gen = gate.generation(uid)      # taken BEFORE the write, re-checked after it
    except Exception:  # noqa: BLE001
        erase_gen = 0
    try:
        import write_receipts
        from intent_router import execute_intent

        @dataclass
        class _SynthIntent:
            name: str
            slots: dict

        # This save is its own turn for the write receipts: only a row written in THIS context can be taken as the card's, so an
        # independent create landing during the await (same title or not) is never the one Undo later deletes.
        was_turn = write_receipts._CURRENT_TURN.get()
        started = write_receipts.begin()
        try:
            line = await execute_intent(_SynthIntent(name="calendar_create", slots=slots), uid) or ""
        finally:
            write_receipts._CURRENT_TURN.set(was_turn)
    except Exception as exc:  # noqa: BLE001
        logger.warning("event card save failed: %s via=%s", type(exc).__name__, via)
    made = []
    if started is not None:
        # What THIS save's turn wrote - read whether or not the executor returned (a failure after the write is a save).
        import write_receipts

        made = [r for r in write_receipts.since(uid, started, ("calendar",), turn=started.turn)
                if r.turn == started.turn and r.source == "create_event_record"]
    if len(made) == 1:      # exactly the one row this save wrote; anything else and Undo is not offered
        event_id = made[0].row_id
    saved = bool(made)
    if saved and event_id and not await _row_exists(event_id):
        # The receipt is recorded before the calendar's commit: a row that is not there was not added (rolled back).
        logger.warning("event card: the written row is not there after the save")
        saved, event_id = False, ""
    # The erase check is the LAST step after the last await before anything is recorded or announced: a forget / member delete that
    # landed at any point of the save (the write OR the row check) wins. What was written is HARD-deleted through the calendar's
    # eraser, nothing is kept, no Undo is offered and nothing about the event is said or shown.
    if _erased_since(uid, e.get("owner_user_id"), erase_gen, taken_at):
        if await _erase_written(uid, made):
            return SaveResult(saved=False, line="", erase_failed=True)
        return SaveResult(saved=False, line="", forgotten=True)
    if not saved:
        # Nothing was written (a bare title, the kernel said no, the store failed). The card comes back ONLY if nothing has
        # changed which form is open since the take (no cancel, no newer card, no forget); otherwise it stays gone. The panel is
        # told either way, for THIS card id.
        from panel_form_state import set_active_form

        if (get_active_form(panel_id) is None and generation(panel_id) == gen
                and not forgotten_since(e.get("owner_user_id"), taken_at) and not forgotten_since(uid, taken_at)):
            set_active_form(panel_id, PANEL_TYPE, dict(e.get("slots") or {}), owner_user_id=e.get("owner_user_id"))
            back = _entry(panel_id)
            if back is not None:
                back["form_id"] = fid
        # The push carries no words (the executor's line may name the event); the caller gets the line in its own answer.
        await _broadcast(panel_id, "panel_update_field", {"field": "_status", "value": "error", "form_id": fid}, "err")
        logger.info("event card not saved: via=%s fields=%s", via, sorted(k for k, v in slots.items() if v))
        if _erased_since(uid, e.get("owner_user_id"), erase_gen, taken_at):
            line = ""                    # a forget landed during the push: the executor's words are not handed back
        return SaveResult(saved=False, line=line)
    if event_id:      # no await between the erase check above and this record
        _sweep()
        _RECENT[panel_id] = {"event_id": event_id, "user_id": uid, "form_id": fid,
                             "until": time.monotonic() + UNDO_WINDOW_S + _UNDO_GRACE_S}
    await _broadcast(panel_id, "panel_close_action_form",
                     {"saved": True, "form_id": fid, "undo_ms": int(UNDO_WINDOW_S * 1000) if event_id else 0}, "saved")
    logger.info("event card saved: via=%s undo=%s", via, bool(event_id))
    if _erased_since(uid, e.get("owner_user_id"), erase_gen, taken_at):
        line = ADDED_LINE                # a forget landed during the push: a plain line, never the executor's words
    return SaveResult(saved=True, line=line, event_id=event_id)


def _sweep(now: Optional[float] = None) -> None:
    t = time.monotonic() if now is None else now
    for k in [k for k, r in _RECENT.items() if t > r["until"]]:
        _RECENT.pop(k, None)


def recent(panel_id: Optional[str], *, now: Optional[float] = None) -> Optional[dict]:
    """The panel's most recent save, while its undo window is open (every expired record is dropped on the way)."""
    _sweep(now)
    return _RECENT.get(panel_id or "")


_CLOSE_TASKS: set = set()
_FORGOTTEN: dict[str, float] = {}      # member id -> when (monotonic) a forget / member delete ran: no id of theirs is kept beyond it


def _any_open_card() -> bool:
    try:
        from panel_form_state import _ACTIVE_FORMS

        return any(e.get("panel_type") == PANEL_TYPE for e in _ACTIVE_FORMS.values())
    except Exception:  # noqa: BLE001
        return False


def forgotten_since(user_id: Optional[str], since: float) -> bool:
    return _FORGOTTEN.get(str(user_id or "").strip(), float("-inf")) >= since


def forget_member(user_id: Optional[str]) -> int:
    """A forget or a member delete (``forget_redact.clear_calendar_memo``): everything of theirs the card keeps in process goes -
    their recent-save records and any OPEN card they own on any panel (its owner and verbatim event fields
    leave ``panel_form_state``; every panel's generation moves, so a save in flight for them restores nothing; the panel is told
    to close it). Synchronous; the close push is scheduled when a loop is running."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    if not enabled() and not _RECENT and not _INFLIGHT and not _any_open_card():
        return 0      # flag off and nothing of the card's in process: main's forget, nothing more runs
    _FORGOTTEN[uid] = time.monotonic()
    try:   # EVERY panel's generation moves: a save in flight for them (its card already taken) can never restore what it held
        import panel_form_state as _pfs

        for pid in set(_pfs._GEN) | set(_pfs._ACTIVE_FORMS):
            _pfs._bump(pid)
    except Exception:  # noqa: BLE001
        pass
    gone = [k for k, r in _RECENT.items() if r.get("user_id") == uid]
    for k in gone:
        _RECENT.pop(k, None)
    n = len(gone)
    try:
        from panel_form_state import _ACTIVE_FORMS, clear_active_form

        owned = [(pid, e.get("form_id")) for pid, e in list(_ACTIVE_FORMS.items())
                 if e.get("panel_type") == PANEL_TYPE and str(e.get("owner_user_id") or "") == uid]
    except Exception:  # noqa: BLE001
        owned = []
    for pid, fid in owned:
        clear_active_form(pid)
        n += 1
        try:
            t = asyncio.get_running_loop().create_task(_broadcast(pid, "panel_close_action_form", {"form_id": fid}, "forgot"))
            _CLOSE_TASKS.add(t)
            t.add_done_callback(_CLOSE_TASKS.discard)
        except RuntimeError:
            pass      # no loop (a script): the panel's card closes on its next touch (409) or its own idle timer
    return n


def undo_owner_ok(owner_user_id: Optional[str], caller_user_id: Optional[str]) -> bool:
    """Undo is OWNER-ONLY (owner decision 2026-12-08, "only who added it"): the caller must be the user the event was saved
    under. A guest's save: a guest caller (no identity / a guest id) on the same panel. Stricter than ``caller_may_act``,
    which still governs Confirm, Cancel and touch edits."""
    owner = str(owner_user_id or "").strip()
    caller = str(caller_user_id or "").strip()
    if not owner:
        return False
    if _is_guest(owner):
        return _is_guest(caller)
    return caller == owner


def _is_guest(user_id: Optional[str]) -> bool:
    """``panel_form_state.is_guest_caller``: the one guest normaliser (kept as a name for the card's callers)."""
    from panel_form_state import is_guest_caller

    return is_guest_caller(user_id)


def speaker_may_act(entry: Optional[dict], speaker_user_id: Optional[str]) -> bool:
    """May the effective SPEAKER confirm, cancel or change this open card? ``caller_may_act`` (the Confirm rule), with any guest
    id (``voice-guest``, ``guest-...``) read as the guest it is."""
    from panel_form_state import caller_may_act

    return caller_may_act((entry or {}).get("owner_user_id"), speaker_user_id)


def undo_target_ok(panel_id: Optional[str], form_id: Optional[str]) -> bool:
    """Is ``form_id`` the card of the panel's MOST RECENT save? A strip from an earlier card is dead once a newer one saved."""
    r = recent(panel_id)
    return bool(r and form_id and r.get("form_id") == form_id)


def undo_allowed(panel_id: Optional[str], caller_user_id: Optional[str]) -> Optional[bool]:
    """May ``caller_user_id`` take back the event the card just added on this panel? Owner-only (``undo_owner_ok``). None when
    there is nothing to undo (no save, or the window has passed)."""
    r = recent(panel_id)
    if r is None:
        return None
    return undo_owner_ok(r.get("user_id"), caller_user_id)


def undo_decision(panel_id: Optional[str], text: str, caller_user_id: Optional[str]) -> Optional[str]:
    """What a spoken undo does: ``"undo"`` (the one who added it), ``"refuse"`` (anyone else: told, nothing deleted), or None (not
    an undo, nothing to undo, or another card is open - then "no, cancel that" discards THAT card instead)."""
    from panel_form_state import get_active_form

    if not is_undo(text) or (panel_id and get_active_form(panel_id)):
        return None
    allowed = undo_allowed(panel_id, caller_user_id)
    return None if allowed is None else ("undo" if allowed else "refuse")


def undo_applies(panel_id: Optional[str], text: str, caller_user_id: Optional[str]) -> bool:
    return undo_decision(panel_id, text, caller_user_id) == "undo"


def _db_ctx():
    from database import get_db_ctx

    return get_db_ctx()


#: saves overtaken by a forget whose written row could not be erased (after the retry): counted, logged at ERROR, left pending
ERASE_FAILURES = 0
ERASE_RETRY_DELAY_S = 0.25      # one retry of a failed erase after this pause (a pool blip); tests set 0


async def _erase_written(uid: str, made: list) -> int:
    """Hard-delete every row this save wrote (``calendar_forget.erase_event``, the erase path, never the spoken soft delete),
    retrying a failure once. A row still not erased is handed to the forget machinery's own durable retry
    (``memory_forget_cascade.mark_card_erase_pending``: a ledger marker, the salted hash of a label naming the row id, finished by
    ``retry_pending``), counted and logged at ERROR. Returns how many rows were NOT erased (0 = all gone)."""
    global ERASE_FAILURES
    import calendar_forget

    failed = 0
    for r in made:
        for attempt in (1, 2):
            try:
                await calendar_forget.erase_event(uid, r.row_id)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 1:
                    logger.warning("event card: erase of a written row failed, retrying once (%s)", type(exc).__name__)
                    await asyncio.sleep(ERASE_RETRY_DELAY_S)
                    continue
                failed += 1
                ERASE_FAILURES += 1
                logger.error("event card: forgotten during its save; a written row was NOT erased (%s) - left to the forget retry",
                             type(exc).__name__)
                try:
                    import memory_forget_cascade

                    await memory_forget_cascade.mark_card_erase_pending(uid, r.row_id)
                except Exception as exc2:  # noqa: BLE001
                    logger.error("event card: the erase retry marker was NOT recorded (%s)", type(exc2).__name__)
    logger.info("event card: forgotten during its save; written=%s not_erased=%s", len(made), failed)
    return failed


def erase_mark(user_id: Optional[str], owner_user_id: Optional[str] = None) -> tuple:
    """Taken BEFORE an await whose result may carry card text (a read-back, an executor line): ``erased_after`` then says whether a
    forget or member delete of the speaker or the card's owner landed since."""
    uid = str(user_id or "").strip()
    try:
        import user_erase_gate as gate

        g = gate.generation(uid)
    except Exception:  # noqa: BLE001
        g = 0
    return uid, owner_user_id, g, time.monotonic()


def erased_after(mark: tuple) -> bool:
    uid, owner, g, at = mark
    return _erased_since(uid, owner, g, at)


async def _row_exists(event_id: str) -> bool:
    """Is the row there (not deleted)? Only a definite "no" counts: a store that cannot be asked keeps the executor's word."""
    try:
        async with _db_ctx() as db:
            return bool(await db.fetchrow("SELECT id FROM events WHERE id = $1 AND deleted = 0", event_id))
    except Exception as exc:  # noqa: BLE001
        logger.info("event card: row check unavailable (%s)", type(exc).__name__)
        return True


async def _delete_by_id(event_id: str, owner_user_id: str) -> bool:
    """Delete ONE row by its id through the calendar door's spoken-delete statement: the owner's own, not-yet-deleted row,
    kernel-gated like every delete. True only when a row was deleted."""
    from calendar_service import _changed, now_text, spoken_delete_event_record, stamps_now

    stamps_at = stamps_now()
    try:
        async with _db_ctx() as db:
            row = await db.fetchrow("SELECT user_id, visibility FROM events WHERE id = $1 AND deleted = 0", event_id)
            if not row or str(row["user_id"]) != str(owner_user_id or ""):
                logger.info("event card delete refused: row gone or not the owner's")
                return False
            result = await spoken_delete_event_record(db, event_id=event_id, user_id=str(owner_user_id), deleted_at=now_text(),
                                                      owner=row["user_id"], visibility=row["visibility"], stamps_at=stamps_at)
        return _changed(result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("event card delete failed: %s", type(exc).__name__)
        return False


async def undo_recent(panel_id: Optional[str], caller_user_id: Optional[str], *, form_id: Optional[str] = None,
                      now: Optional[float] = None) -> bool:
    """Take back the event the card just added on this panel - BY ITS ID (the one row this save's own write receipt named),
    only inside the undo window, only for the card the strip was shown for, and only for the person it was saved for."""
    r = recent(panel_id, now=now)
    if r is not None and form_id is not None and r.get("form_id") != form_id:
        return False      # not the save this strip was shown for: nothing is deleted
    if r is None or not undo_owner_ok(r.get("user_id"), caller_user_id):
        return False      # nothing to undo, or not theirs (owner-only): the save stays undoable by the one who added it
    if not await _delete_by_id(r["event_id"], r["user_id"]):
        return False      # nothing was deleted: the window stays, a retry can still take it back
    if _RECENT.get(panel_id or "") is r:      # consumed only after the delete landed (a transient failure keeps the retry)
        _RECENT.pop(panel_id or "", None)
    await _broadcast(panel_id or "", "panel_close_action_form", {"undone": True}, "undone")
    return True


# ── what a person says while the card is open ──────────────────────────────────────────────────────────────────────────────────
_EXTRA_CONFIRM = ("that's right", "thats right", "that is right", "add it", "add it to the calendar", "add it to my calendar",
                  "yes add it", "yes that's right", "yes thats right", "add that")
_EXTRA_CANCEL = ("no", "no thanks", "no thank you", "nope", "don't add it", "dont add it", "no don't add it", "no cancel")
_UNDO = ("undo", "undo that", "undo it", "no cancel that", "cancel that", "take it off", "take that off", "remove it",
         "delete it", "no undo that", "undo please")


def _norm(text: str) -> str:
    s = str(text or "").lower().replace("’", "'").replace("‘", "'")
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    s = re.sub(r"^(?:hey |ok |okay )?(?:zoe )?", "", re.sub(r"\s+", " ", s).strip())
    return re.sub(r"(?: please| zoe| thanks| thank you)+$", "", s).strip()


def is_extra_confirm(text: str) -> bool:
    """Card-only yes words beyond the form's own ("that's right", "add it"). Whole utterance only; a question never confirms."""
    return "?" not in str(text or "") and _norm(text) in _EXTRA_CONFIRM


def is_extra_cancel(text: str) -> bool:
    """Card-only discard words beyond the form's own ("no", "nope", "don't add it"). Whole utterance only."""
    return _norm(text) in _EXTRA_CANCEL


def is_undo(text: str) -> bool:
    return _norm(text) in _UNDO


def _clean(v: str) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip().strip(" .,;:!?\"'“”").strip()


_LETTERS = re.compile(r"^(?:[A-Za-z][\s.\-,]+){2,}[A-Za-z]\.?$")


def _join_letters(v: str) -> Optional[str]:
    """"S-A-O-I-R-S-E" / "s a o i r s e" -> "saoirse" (lower; the caller sets the capital)."""
    v = v.strip()
    if not _LETTERS.match(v):
        return None
    return "".join(re.findall(r"[A-Za-z]", v)).lower()


def _find_word(fields: dict, needle: str) -> list:
    pat = re.compile(r"(?<![\w])" + re.escape(needle) + r"(?![\w])", re.IGNORECASE)
    return [f for f in TEXT_FIELDS if fields.get(f) and pat.search(str(fields.get(f)))]


def _similar_word(fields: dict, target: str) -> list:
    """The (field, word) closest to ``target`` (for "it's spelled Y" with no X), or [] when no word is clearly the one: the best
    must score at least 0.4 and beat every OTHER word by 0.1, else the caller asks which word."""
    scored = []
    for f in TEXT_FIELDS:
        for w in re.findall(r"[A-Za-z][A-Za-z\-]*", str(fields.get(f) or "")):
            if w.lower() == target.lower() or len(w) < 3:
                continue
            r = difflib.SequenceMatcher(None, w.lower(), target.lower()).ratio()
            if w[:1].lower() == target[:1].lower():
                r += 0.15
            scored.append((r, f, w))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.4:
        return []
    best = scored[0]
    rivals = [x for x in scored[1:] if x[2].lower() != best[2].lower() and best[0] - x[0] < 0.1]
    return [] if rivals else [(best[1], best[2])]


_SPELL_PATTERNS = (
    re.compile(r"^(?:can you\s+|could you\s+|please\s+)?(?:change|correct|fix)\s+(?:the\s+)?spelling\s+of\s+(?P<x>.+?)\s+to\s+(?P<y>.+)$",
               re.IGNORECASE),
    re.compile(r"^(?P<x>.+?)\s+is\s+(?:spelled|spelt)\s+(?P<y>.+)$", re.IGNORECASE),
    re.compile(r"^(?:it's|its|it is|that's|thats|that is)\s+(?:spelled|spelt)\s+(?P<y>.+)$", re.IGNORECASE),
    re.compile(r"^spell\s+(?:it|that)\s+(?:as\s+)?(?P<y>.+)$", re.IGNORECASE),
    re.compile(r"^(?:no,?\s+)?(?:it's|its|it is|that's|thats|that is)\s+(?P<y>(?:[A-Za-z][\s.\-,]+){2,}[A-Za-z]\.?)$", re.IGNORECASE),
)

FIELD_WORD = {"title": "Title", "location": "Place", "notes": "Notes"}


@dataclass
class CardTurn:
    updates: dict
    reply: str


def _spell(text: str, fields: dict) -> Optional[CardTurn]:
    for pat in _SPELL_PATTERNS:
        m = pat.match(text)
        if not m:
            continue
        raw_y = _clean(m.group("y"))
        x = _clean(m.groupdict().get("x") or "")
        if x.lower() in ("it", "that", "this"):
            x = ""
        letters = _join_letters(raw_y)
        if not raw_y:
            return None
        if x:
            where = _find_word(fields, x)
            if not where:
                return CardTurn({}, f"I can't see {x} on the card. Which word should change?")
            if len(where) > 1:
                return CardTurn({}, f"{x} is in more than one place. Is it the title or the place?")
            field = where[0]
        else:
            probe = letters or raw_y
            near = _similar_word(fields, probe)
            if not near:
                return CardTurn({}, "Which word should change? Say: change the spelling of, then the word.")
            field, x = near[0]
            if len(_find_word(fields, x)) > 1:
                return CardTurn({}, f"{x} is in more than one place. Is it the title or the place?")
        pat_x = re.compile(r"(?<![\w])" + re.escape(x) + r"(?![\w])", re.IGNORECASE)
        hit = pat_x.search(str(fields.get(field) or ""))
        was_cap = bool(hit and hit.group(0)[:1].isupper())
        if letters:
            # Letter by letter arrives as capitals ("S-A-O-I-R-S-E"): written like the word it replaces (a capital first if it had one).
            y = letters.capitalize() if was_cap else letters
        elif not re.search(r"[A-Z]", raw_y) and was_cap:
            y = raw_y[:1].upper() + raw_y[1:]      # the STT heard no capitals at all: keep the one the word already had
        else:
            y = raw_y      # capitals as heard
        new = pat_x.sub(lambda _m: y, str(fields.get(field) or ""))
        return CardTurn({field: new}, f"{FIELD_WORD[field]} {'are' if field == 'notes' else 'is'} now {new}.")
    return None


def _bare_hour_keeps_afternoon(hhmm: str, raw: str, current: str) -> str:
    """"Change the time to 4" on a 3 PM event means 4 PM: a bare hour 1-11 with no am/pm keeps the afternoon it was in."""
    if re.search(r"(?:am|pm|a\.m|p\.m)\b|\b(?:morning|o'clock)\b", raw.lower()) or ":" in raw:
        return hhmm
    try:
        h, m = (int(p) for p in hhmm.split(":"))
        ch = int(str(current or "").split(":")[0]) if current else None
    except Exception:  # noqa: BLE001
        return hhmm
    if 1 <= h <= 11 and ch is not None and ch >= 12:
        return f"{h + 12:02d}:{m:02d}"
    return hhmm


def _time_of(raw: str, current: str) -> Optional[str]:
    from intent_router import _parse_time

    t = _parse_time(raw)
    return _bare_hour_keeps_afternoon(t, raw, current) if t else None


def _date_of(raw: str, current_date: str) -> Optional[str]:
    from intent_router import _parse_date

    r = raw.strip()
    d = _parse_date(r)
    if d:
        return d
    m = re.fullmatch(r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)", r.strip().lower())
    if m and re.match(r"\d{4}-\d{2}-\d{2}", current_date or ""):
        # "the 12th": the month the card is already in, named, then the repo's own parser
        months = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                  "november", "december")
        return _parse_date(f"{m.group(1)} {months[int(current_date[5:7]) - 1]} {current_date[:4]}")
    return None


def _looks_like_time(raw: str) -> bool:
    return bool(re.fullmatch(r"(?:\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm|a\.m\.?|p\.m\.?)?|\d{1,2}\s+o'clock|noon|midday)", raw.strip().lower()))


def _say_len(n: int) -> str:
    h, m = divmod(n, 60)
    if h and m:
        return f"{h} hour{'s' if h > 1 else ''} {m} minutes"
    if h:
        return f"{h} hour{'s' if h > 1 else ''}"
    return f"{m} minutes"


def _reply_for(field: str, value: str) -> str:
    if field in TEXT_FIELDS:
        return f"{FIELD_WORD[field]} {'are' if field == 'notes' else 'is'} now {value}."
    if field == "date":
        return f"Day is now {_say_day(value) or value}."
    if field == "time":
        return f"Time is now {_say_clock(value) or value}."
    if field == "duration":
        return f"It's now {_say_len(int(value))} long."
    if field == "category":
        return f"Category is now {value}."
    return "Changed."


def _edit(text: str, fields: dict) -> Optional[CardTurn]:
    t = _clean(text)
    low = t.lower()
    m = re.match(r"^(?:please\s+)?(?:call|name)\s+it\s+(.+)$", t, re.IGNORECASE) or re.match(
        r"^(?:(?:change|set)\s+)?(?:the\s+)?(?:title|name)\s+(?:to\s+|is\s+|should be\s+)(.+)$", t, re.IGNORECASE) or re.match(
        r"^(?:the\s+)?event\s+(?:is|should be)\s+called\s+(.+)$", t, re.IGNORECASE)
    if m:
        return CardTurn({"title": _clean(m.group(1))}, "")
    m = re.match(r"^(?:(?:change|set|move|make)\s+)?(?:the\s+)?(?:time|start)\s+(?:to\s+|is\s+)?(.+)$", t, re.IGNORECASE) or re.match(
        r"^(?:change|move)\s+it\s+to\s+(.+)$", t, re.IGNORECASE) or re.match(r"^make\s+it\s+(?:at\s+)?(.+)$", t, re.IGNORECASE) or re.match(
        r"^(?:it's|its|it is)\s+(?:at\s+)?(.+)$", t, re.IGNORECASE) or re.match(r"^(?:at)\s+(.+)$", t, re.IGNORECASE)
    if m:
        rest = _clean(m.group(1))
        rest_d = re.sub(r"\s+long$", "", re.sub(r"^(?:last|for)\s+", "", rest, flags=re.IGNORECASE))
        mins = duration_minutes(rest_d)
        if mins and re.search(r"\b(?:hours?|minutes?|mins?|hrs?|half)\b", rest_d.lower()):
            return CardTurn({"duration": str(mins)}, "")
        if _looks_like_time(rest):
            tv = _time_of(rest, str(fields.get("time") or ""))
            if tv:
                return CardTurn({"time": tv}, "")
        cm = re.fullmatch(r"(?:an?\s+)?(\w+)(?:\s+(?:event|thing|one))?", rest.lower())
        if cm and cm.group(1) in CATEGORIES and not re.match(r"^(?:at)\s", low):
            return CardTurn({"category": cm.group(1)}, "")
        dv = _date_of(re.sub(r"^(?:on\s+)", "", rest, flags=re.IGNORECASE), str(fields.get("date") or ""))
        if dv:
            return CardTurn({"date": dv}, "")
        if re.match(r"^(?:(?:it's|its|it is)\s+at|at)\s", low):
            return CardTurn({"location": _clean(re.sub(r"^at\s+", "", rest, flags=re.IGNORECASE))}, "")      # "it's at the hall"
        return None
    m = re.match(r"^(?:(?:change|set|move)\s+)?(?:the\s+)?(?:day|date)\s+(?:to\s+|is\s+)?(.+)$", t, re.IGNORECASE) or re.match(
        r"^on\s+(.+)$", t, re.IGNORECASE)
    if m:
        dv = _date_of(_clean(m.group(1)), str(fields.get("date") or ""))
        return CardTurn({"date": dv}, "") if dv else None
    m = re.match(r"^(?:(?:change|set)\s+)?(?:the\s+)?(?:location|place)\s+(?:to\s+|is\s+|should be\s+)(.+)$", t, re.IGNORECASE)
    if m:
        return CardTurn({"location": _clean(m.group(1))}, "")
    m = re.match(r"^(?:add\s+(?:a\s+)?notes?\s+(?:saying\s+)?|(?:the\s+)?notes?\s+(?:say|says|is|are)\s+)(.+)$", t, re.IGNORECASE)
    if m:
        return CardTurn({"notes": _clean(m.group(1))}, "")
    m = re.match(r"^(?:make\s+it|it's|its|it is)?\s*(?:last\s+|for\s+)(.+)$", t, re.IGNORECASE)
    if m:
        mins = duration_minutes(re.sub(r"\s+long$", "", _clean(m.group(1))))
        if mins:
            return CardTurn({"duration": str(mins)}, "")
    m = re.match(r"^(?:make\s+it|change\s+the\s+category\s+to|it's|its|it is)\s+(?:a\s+)?(\w+)(?:\s+event)?$", t, re.IGNORECASE)
    if m and m.group(1).lower() in CATEGORIES:
        return CardTurn({"category": m.group(1).lower()}, "")
    return None


def parse_card_utterance(text: str, fields: dict) -> Optional[CardTurn]:
    """What ``text`` changes on the open card: a spelling fix first, then a field edit. ``updates`` empty + a ``reply`` = a
    question (nothing changes); None = not about the card (the words go to ordinary chat)."""
    text = str(text or "").strip()
    if not text:
        return None
    turn = _spell(text, fields)
    if turn is None:
        turn = _edit(text, fields)
    if turn is None:
        return None
    if turn.updates and not turn.reply:
        f, v = next(iter(turn.updates.items()))
        turn.reply = _reply_for(f, v)
    return turn


async def apply_spoken(panel_id: str, entry: dict, text: str, turn_key: str = "") -> Optional[str]:
    """Run ``parse_card_utterance`` against the open card; push the changed field and write it to the active form. Returns the
    spoken reply, or None when the words are not about the card."""
    fields = dict(entry.get("slots") or {})
    turn = parse_card_utterance(text, fields)
    if turn is None:
        return None
    form_id = entry.get("form_id")
    if turn.updates:
        from panel_form_state import generation

        gen = generation(panel_id)                       # taken before the first await
        mark = erase_mark(entry.get("owner_user_id"), entry.get("owner_user_id"))
        slots = entry.setdefault("slots", {})
        slots.update(turn.updates)                       # every state change happens before any await
        if still_current(panel_id, form_id, gen):
            # The push names the card and WHICH rows changed, never a value: the page fetches the card by id (refused once gone).
            await _broadcast(panel_id, "panel_update_field",
                             {"field": "_changed", "fields": sorted(turn.updates), "by": "voice", "form_id": form_id},
                             "changed")
        logger.info("event card spoken edit: fields=%s lens=%s", sorted(turn.updates),
                    [len(str(v)) for v in turn.updates.values()])
        # Re-checked AFTER the await, before any line that holds card text is returned: a forget (or a close) wins.
        if erased_after(mark):
            return FORGOTTEN_LINE
        if not still_current(panel_id, form_id, gen):
            return CARD_SUPERSEDED_LINE
    else:
        logger.info("event card spoken edit: asked, nothing changed")
    return turn.reply


def _reset_for_tests() -> None:
    _RECENT.clear()
    _INFLIGHT.clear()


__all__: list[Any] = [
    "ENV", "PANEL_TYPE", "UNDO_WINDOW_S", "enabled", "build_card", "card_reply", "register", "save_card",
    "undo_recent", "parse_card_utterance", "apply_spoken",
]


# Spoken lines of the card flow (one place; none says "added" before a row exists).
NOT_SAVED_LINE = "I haven't added it yet. Check the card and say yes, or tap Add to calendar."
UNDONE_LINE = "Okay, I've taken it off your calendar."
NOT_UNDONE_LINE = "I couldn't take that one off, so it's still on your calendar."
CARD_NOT_YOURS_LINE = "I can't change that card for you. Sign in on the panel, or ask the person it's for."
UNDO_NOT_YOURS_LINE = "Only the person who added it can take it off."
CARD_SUPERSEDED_LINE = "Okay, I've left that one."
ALREADY_ADDING_LINE = "I'm already adding that one. Say undo to take it off."
ALREADY_ADDED_LINE = "That one's already on your calendar. Say undo to take it off."
GONE_LINE = "That one's gone now."


def already_line(panel_id: Optional[str], form_id: Optional[str]) -> str:
    """The true answer when a save was refused as already taken: still adding, already added, or gone."""
    st = card_state(panel_id, form_id)
    return ALREADY_ADDING_LINE if st == "saving" else ALREADY_ADDED_LINE if st == "saved" else GONE_LINE
NOTHING_TO_CANCEL_LINE = "There's nothing to cancel."
FORGOTTEN_LINE = "Okay, I've let that go."
ADDED_LINE = "Added to your calendar."
ERASE_FAILED_LINE = "Something went wrong there, so I couldn't finish letting that go."
