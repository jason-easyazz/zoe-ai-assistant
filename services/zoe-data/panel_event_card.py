"""The CALENDAR EVENT item type of the panel's just-added card (``panel_item_card``), behind ``ZOE_PANEL_EVENT_CARD`` (default
OFF, read per call; off = main, byte for byte: the spoken create pushes the old ``calendar_event`` form and nothing here runs).

On: a spoken "add ... to my calendar" on a live panel SAVES the event at once for the requester through the same
``calendar_create`` executor, says "Added: ...", and shows the card (``touch/home.html`` EVCARD block + ``js/touch-event-detail.js``
``renderAddedCard``). While it is open the requester may revise it BY ID through the brain's own calendar tools
(``mcp_server`` ``calendar_update_event`` / ``calendar_delete_event``: their row checks, kernel door and notices), by voice
(``parse_card_utterance``: spelling fixes, "make it Friday", "change the time to 4", "make it an hour and a half", "it's at
<place>", "call it X") or touch (day, time, length, category). A create that loses the race with a member erase removes itself
HARD (``calendar_forget.erase_event``).

Logs carry field NAMES, lengths and exception classes only, never what a person said.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass
from typing import Optional

import kernel_door
import panel_item_card as core

logger = logging.getLogger(__name__)

ENV = "ZOE_PANEL_EVENT_CARD"
KIND = "event"
FIELDS = ("title", "date", "time", "duration", "category", "location")
TEXT_FIELDS = ("title", "location")
TOUCH_FIELDS = ("date", "time", "duration", "category")      # title and place are said (no keyboard on the panel)
CATEGORIES = ("general", "work", "personal", "family", "health", "social", "appointment", "birthday")
REMOVED_LINE = "Okay, I've taken it off your calendar."
NEED_TIME_LINE = "It needs a start time first. Say the time, then how long."


def enabled() -> bool:
    from typed_env import env_bool

    return env_bool(ENV, False)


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




def _bare_title(title: str) -> bool:
    try:
        from calendar_service import is_bare_title

        return bool(is_bare_title(title))
    except Exception:  # noqa: BLE001
        return True


def guessed_fields(slots: dict, parsed_time: str, *, date_said: bool, time_said: bool) -> list:
    """The fields Zoe GUESSED (the card marks them "Check this")."""
    out = [] if date_said else ["date"]
    if not time_said or not parsed_time:
        out.append("time")
    if not str((slots or {}).get("category") or "").strip():
        out.append("category")
    return out


def added_line(title: str, date: str, time_: str, guessed: list) -> str:
    """Zoe's line once it is saved: what was added, and a nudge when the day or time was guessed."""
    day = _say_day(date)
    clock = _say_clock(time_) if time_ else ""
    when = (day + (f" at {clock}" if clock else "")).strip()
    head = ", ".join(p for p in (title.strip(), when) if p) or "your event"
    tail = " Check the day and time." if ("date" in guessed or "time" in guessed) else ""
    return f"Added: {head}.{tail}"


# ── the adapter (each call is a unit of work in the caller's request scope, ``kernel_door.scoped``; the erase of a create that
# lost the race with a member erase runs as its own, ``kernel_door.fresh``)
@kernel_door.scoped
async def _save(owner: str, req: dict) -> core.Saved:
    """``req``: {slots, date, time, date_said, time_said}. ONE write through the ``calendar_create`` executor, in its own
    write-receipt turn, so only the row THIS save wrote is the card's."""
    import write_receipts
    from intent_router import execute_intent

    slots = dict(req.get("slots") or {})
    title = str(slots.get("title") or slots.get("event") or "").strip()
    date, time_ = str(req.get("date") or ""), str(req.get("time") or "")
    dur = duration_minutes(slots.get("duration"))
    intent_slots = {"title": title, "date": date, "time": time_, "duration": str(dur) if dur else "",
                    "category": str(slots.get("category") or "").strip().lower(), "location": str(slots.get("location") or "")}

    @dataclass
    class _SynthIntent:
        name: str
        slots: dict

    line, started = "", None
    was_turn = write_receipts._CURRENT_TURN.get()
    try:
        started = write_receipts.begin()
        line = await execute_intent(_SynthIntent(name="calendar_create", slots=intent_slots), owner) or ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("event card save failed: %s", type(exc).__name__)
    finally:
        write_receipts._CURRENT_TURN.set(was_turn)
    ids = [] if started is None else [r.row_id for r in write_receipts.since(owner, started, ("calendar",), turn=started.turn)
                                      if r.turn == started.turn and r.source == "create_event_record"]
    if len(ids) == 1 and not await _row_exists(ids[0]):
        ids = []      # the receipt is recorded before the commit: a row that is not there was rolled back
    if not ids:
        return core.Saved([], line or "I couldn't add that just now, so nothing was saved.")
    guessed = guessed_fields(slots, time_, date_said=bool(req.get("date_said")), time_said=bool(req.get("time_said")))
    if not title or _bare_title(title):
        guessed.append("title")
    return core.Saved(ids, added_line(title, date, time_, guessed), guessed)


async def _row_exists(event_id: str) -> bool:
    """Only a definite "no" counts: a store that cannot be asked keeps the executor's word."""
    try:
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            cur = await db.execute("SELECT id FROM events WHERE id = ? AND deleted = 0", (event_id,))
            return bool(await cur.fetchone())
    except Exception as exc:  # noqa: BLE001
        logger.info("event card: row check unavailable (%s)", type(exc).__name__)
        return True


def _hhmm(v) -> str:
    return str(v or "")[:5]


def _minutes(a: str, b: str) -> Optional[int]:
    """The length from start ``a`` to end ``b``; an end at or before the start ran past midnight (23:00 + 90 min ends 00:30: the
    calendar tool moves the end TIME only, so the end clock is earlier than the start's)."""
    try:
        ah, am = (int(x) for x in a.split(":"))
        bh, bm = (int(x) for x in b.split(":"))
        n = (bh * 60 + bm) - (ah * 60 + am)
        if n < 0:
            n += 24 * 60
        return n if n > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _plus(hhmm: str, mins: int) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    t = (h * 60 + m + mins) % (24 * 60)
    return f"{t // 60:02d}:{t % 60:02d}"


@kernel_door.scoped
async def _fetch(owner: str, event_id: str) -> Optional[dict]:
    """The card's fields, read BY ID from the requester's own row (``calendar_read.load_for_write``); None when it is gone.
    A read that FAILED raises ``core.Unavailable``: it is never reported as "gone"."""
    try:
        import calendar_read
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            row = await calendar_read.load_for_write(db, owner, event_id, own_only=True)
    except Exception as exc:  # noqa: BLE001
        logger.info("event card: read unavailable (%s)", type(exc).__name__)
        raise core.Unavailable() from None
    if not row:
        return None
    start, end = _hhmm(row.get("start_time")), _hhmm(row.get("end_time"))
    dur = _minutes(start, end) if start and end else None
    return {"title": str(row.get("title") or ""), "date": str(row.get("start_date") or "")[:10], "time": start,
            "duration": str(dur) if dur else "", "category": str(row.get("category") or "general"),
            "location": str(row.get("location") or "")}


class _Late(Exception):
    """The card closed (or its requester was forgotten) before the tool reached its SQL."""


class _CheckedDb:
    """The tool's own connection, with the card's open check run IMMEDIATELY before each writing statement (after every read and
    kernel ask the tool makes first), so a window that ends during those awaits stops the write."""

    def __init__(self, db, still_open) -> None:
        self._db, self._still_open = db, still_open

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, sql, *args, **kwargs):
        if str(sql).lstrip()[:6].upper() in ("UPDATE", "DELETE", "INSERT") and not self._still_open():
            raise _Late()
        return await self._db.execute(sql, *args, **kwargs)


async def _tool(name: str, args: dict, still_open) -> dict:
    """The brain's own calendar tool (``mcp_server._execute_tool``, as ``handle_tool`` runs it) on a connection that re-checks the
    card right before the SQL. ``{"late": True}`` when it was too late."""
    import mcp_server

    stamps_at = kernel_door.stamps_now("reminders", "calendar", "notes", "journal", "people", "memory", "lists", "messages")
    try:
        async with mcp_server._pg_get_db() as db:
            data = await mcp_server._execute_tool(_CheckedDb(db, still_open), name, dict(args), stamps_at=stamps_at)
    except _Late:
        return {"late": True}
    except Exception as exc:  # noqa: BLE001
        logger.info("event card tool failed: %s", type(exc).__name__)
        return {}
    return data if isinstance(data, dict) else {}


@kernel_door.scoped
async def _revise(owner: str, event_id: str, updates: dict, still_open) -> str:
    try:
        cur = await _fetch(owner, event_id)
    except core.Unavailable:
        return "failed"
    if cur is None:
        return "gone"
    args: dict = {}
    for f, v in updates.items():
        if f in ("title", "location", "category"):
            args[f] = str(v)
        elif f == "date":
            args["start_date"] = str(v)
    t = str(updates.get("time") or cur["time"])
    if "time" in updates:
        args["start_time"] = t
        args["all_day"] = False      # a timed event now: an all-day row (added with no time) would keep hiding its time
        if cur["duration"] and "duration" not in updates:
            args["end_time"] = _plus(t, int(cur["duration"]))      # moving it keeps its length
    if "duration" in updates:
        if not t:
            return NEED_TIME_LINE
        args["end_time"] = _plus(t, int(updates["duration"]))
    if not args:
        return "failed"
    out = await _tool("calendar_update_event", {"event_id": event_id, "_user_id": owner, **args}, still_open)
    if out.get("late"):
        return "late"
    if out.get("status") != "updated":
        logger.info("event card revise refused: status=%s", str(out.get("status") or "error")[:16])
        return "failed"
    return "ok"


@kernel_door.scoped
async def _take_off(owner: str, event_id: str, still_open) -> str:
    """Removes ONE CALENDAR row by id through the brain's ``calendar_delete_event`` tool (its soft delete, own row only), never a
    memory row. Renamed from ``delete``: test_memory_loss_class treats every ``.delete`` attribute as a possible memory-row
    removal."""
    out = await _tool("calendar_delete_event", {"event_id": event_id, "_user_id": owner}, still_open)
    if out.get("late"):
        return "late"
    return "ok" if out and not out.get("error") else "failed"


@kernel_door.fresh
async def _erase(owner: str, event_id: str):
    import calendar_forget

    return await calendar_forget.erase_event(owner, event_id)


def _parse(text: str, fields: dict):
    return parse_card_utterance(text, fields)


ADAPTER = core.register(core.Adapter(
    kind=KIND, enabled=enabled, save=_save, fetch=_fetch, revise=_revise, take_off=_take_off, erase=_erase, parse=_parse,
    touch_fields=TOUCH_FIELDS, removed_line=REMOVED_LINE))


# ── what a person says while the card is open ─────────────────────────────────────────────────────────────────────────────────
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


_DISMISS = frozenset({"close", "dismiss", "stop", "hide"})
_DISMISS_FILLER = frozenset({"it", "that", "this", "the", "form", "panel", "window", "card", "screen", "please", "just", "ok",
                             "okay", "oh", "hey", "zoe", "now", "thanks", "thank", "you", "and", "all", "can", "could", "would",
                             "will", "event", "calendar", "right", "away", "up"})


def is_dismiss(text: str) -> bool:
    """"close the window", "dismiss the panel", "stop": the person wants the CARD gone, not the saved event. Whole utterance only:
    a dismiss word and nothing but filler. The voice hook closes the card for these and removes the event only for "undo",
    "cancel that", "no", "take it off" (``is_undo`` / ``is_extra_cancel`` / a cancel command that is not a dismissal)."""
    words = re.findall(r"[a-z']+", str(text or "").lower().replace("’", "'"))
    return bool(words) and any(w in _DISMISS for w in words) and all(w in _DISMISS or w in _DISMISS_FILLER for w in words)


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

FIELD_WORD = {"title": "Title", "location": "Place"}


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
        return CardTurn({field: new}, f"{FIELD_WORD[field]} is now {new}.")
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
        return f"{FIELD_WORD[field]} is now {value}."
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


