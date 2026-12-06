"""Single canonical calendar-event writer.

One INSERT for the `events` table, shared by every writer (the voice/direct
executor in ``intent_router``, the ``calendar_create_event`` MCP tool, and the
``/api/calendar/events`` router). Callers keep their own date parsing, UI
notifications, MemPalace policy, and response formatting — those DIFFER per
caller and preserving them is how observable behaviour stays identical. This
module owns ONLY the row write.

The `events` schema (see alembic 0001_initial_schema.py) has 15 writable
columns; this helper writes the full superset so a single INSERT covers all
three callers. Voice-path callers that only supply a subset leave the rest
NULL / defaulted exactly as their narrower INSERTs did.

Alembic 0052 added the calendar data model (docs/architecture/calendar-data-model.md):
description, IANA timezone + UTC instants, status, links, source tracking,
recurrence, and the ``calendars`` / ``event_attendees`` / ``event_alarms`` tables.
Those columns ride ``create_event_record(extra=...)``; the helpers below the
writer validate and normalise them (one vocabulary for the router, the .ics
import/export in ``calendar_ical.py`` and, later, the sync connectors).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from typing import Optional

import kernel_door
import os_shadow
import write_receipts

# Conversational events: a health event is private.
# Every event writer defaults to visibility='family' (the household calendar the panel shows)
# and every calendar READ (the chat/voice show_calendar tool, the router, the MCP tool)
# returns user_id = me OR visibility = 'family'. Measured 2026-10-06 (day-sim ask 8): the
# user said "I've got the dentist on Friday for a cracked molar and I'm really nervous",
# the brain called add_calendar_event unprompted (category "Health"), and a DIFFERENT
# household member asking "what time is my dentist appointment on Friday?" was handed
# "Dentist appointment for cracked molar on Friday" by show_calendar.
# The chat/voice/MCP writers therefore store a health event as personal (the creator still sees it; the household does not).
# ZOE_CALENDAR_HEALTH_PRIVATE=0 restores the old default.
_HEALTH_CATEGORIES = frozenset([
    "health", "medical", "medication", "therapy", "mental health", "wellbeing", "wellness",
    "dental", "doctor",
])
_HEALTH_TITLE_RE = re.compile(
    r"\b(?:dentist|dental|orthodontist|doctor|dr\.?|gp|physio(?:therapist)?|psycholog\w*|"
    r"psychiatr\w*|therapist|therapy|counsell?or|specialist|surgeon|surgery|hospital|clinic|"
    r"x-?ray|mri|blood\s+test|biopsy|chemo(?:therapy)?|dialysis|midwife|obstetrician|"
    r"gyn(?:ae|e)\w*|optometrist|oncolog\w*|check-?up|vaccin\w*|molar|root\s+canal|"
    r"prescription|medication)\b",
    re.IGNORECASE,
)


def health_private_enabled() -> bool:
    """ZOE_CALENDAR_HEALTH_PRIVATE - default ON (a privacy default), read per call."""
    from typed_env import env_bool

    return env_bool("ZOE_CALENDAR_HEALTH_PRIVATE", True)


def is_health_event(title: str, category: str = "") -> bool:
    return ((category or "").strip().lower() in _HEALTH_CATEGORIES
            or bool(_HEALTH_TITLE_RE.search(title or "")))


def conversational_visibility(title: str, category: str = "") -> str:
    """The visibility for an event written FROM A CONVERSATION (chat, voice, the brain's
    add_calendar_event tool, the MCP tool): personal for a health event, else the household
    default family. The /api/calendar router is unaffected: there the caller chooses."""
    if health_private_enabled() and is_health_event(title, category):
        return "personal"
    return "family"


# ── The Zoe OS calendar door (ZOE_OS_CALENDAR=kernel; docs/knowledge/zoe-os-calendar-door.md) ─────────────────────────────────
# Every function below that writes ``events`` for a person asks the kernel first: "may ``actor`` do this to an event on
# ``owner``'s calendar?" (``_gate``), writes, then reports how the write ended (``kernel_door.reported``). A kernel refusal
# raises ``EventRefused``: FINAL, nothing written. Kernel down or slow: the change proceeds, logged ``not_checked``. With the
# flag off (or every door off: ``stamps_at`` None) nothing of this runs but a flag read. Only ids cross: the event's id, the
# acting member, the member whose calendar it is on. READING is never asked. Not a person, so never asked: the feed's reconcile
# (``calendar_feed``) and the erasers, which do not come through here at all.
class EventRefused(kernel_door.Refused):
    """The kernel refused this calendar change. FINAL: nothing was written. ``reason`` is a closed code; ``line()`` the plain sentence."""

    area = "calendar"
    lines = {
        "not_owner": "That event is on someone else's calendar, so I can't change it.",
        "adults_only": "Only the person who added that event, or an adult, can change it.",
        "unknown_person": "I don't know who is asking, so I can't change the calendar.",
    }
    fallback = "I'm not allowed to change that event."


class BareTitle(EventRefused):
    """The title is empty or only a day, a date, a time or filler ("Friday", "no, on Friday", "next Friday at 3"): a day alone
    is never an event, so nothing was written. ``line()`` is the question every caller can say as it is."""

    lines = {"bare_title": "What should I call it?"}
    fallback = "What should I call it?"

    def __init__(self) -> None:
        super().__init__("bare_title")


#: Words that only frame a day or time ("no, on Friday", "for next Friday at 3"): they never name an event.
_TITLE_FILLER = frozenset({
    "no", "nope", "yes", "yeah", "yep", "ok", "okay", "um", "uh", "er", "erm", "oh", "so", "well", "actually", "sorry", "i", "mean",
    "on", "for", "this", "next", "last", "at", "the", "a", "an", "in", "of", "to", "by", "around", "about", "every", "each", "and",
    "or", "then", "from", "until", "till", "please", "it", "its", "same",
})
#: Day-shaped words besides the lexicon's weekdays / day parts. Clock words are NOT here: a number counts as a time only in a clock shape.
_TITLE_RELATIVE = frozenset({"today", "tomorrow", "tonight", "yesterday", "weekend", "weekends", "week", "month", "noon", "midnight"})
_TITLE_NUMBER_WORDS = frozenset({"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
                                 "fifteen", "twenty", "thirty", "forty"})
_TITLE_NUMBER_RE = re.compile(r"^\d{1,4}(?:[:.]\d{2})?(?:st|nd|rd|th)?(?:[ap]\.?m\.?)?$", re.IGNORECASE)
_TITLE_CLOCK_NUMBER_RE = re.compile(r"^\d{1,2}[:.]\d{2}$|^\d{1,2}[ap]\.?m\.?$", re.IGNORECASE)      # "10:30", "3pm": a clock by itself
_TITLE_DATE_NUMBER_RE = re.compile(r"^\d{1,2}(?:st|nd|rd|th)?$|^(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)$",
                                   re.IGNORECASE)
_TITLE_MERIDIEM = frozenset({"am", "pm", "a.m", "p.m", "oclock", "o'clock", "o\u2019clock"})
_TITLE_AT = frozenset({"at", "by", "around"})


def _calendar_words() -> "tuple[frozenset, frozenset]":
    """(day words, month words) of every lexicon (lexicons_data/*.json: the same words the rest of the calendar reads): weekdays, day
    parts, single-word plan cues; and the months. Read ONCE, when this module is imported (``routers.calendar`` imports it at
    start-up), never inside a write on the event loop."""
    import lexicons

    days: set = set()
    months: set = set()
    for lang in lexicons.available():
        lex = lexicons.load(lang)
        gate = lex.get("recall_gate") or {}
        for key in ("weekdays", "dayparts", "plan_cues"):
            days.update(str(w).lower() for w in gate.get(key) or () if " " not in str(w))
        months.update(str(w).lower() for w in gate.get("months") or ())
        when = lex.get("time") or {}
        for key in ("days", "weekdays", "parts"):
            days.update(str(w).lower() for w in (when.get(key) or {}) if " " not in str(w))
    return frozenset(days), frozenset(months)


try:
    _CALENDAR_DAY_WORDS, _CALENDAR_MONTH_WORDS = _calendar_words()
except Exception:  # noqa: BLE001 - a lexicon that will not load leaves the relative words (fail open: more titles pass)
    _CALENDAR_DAY_WORDS, _CALENDAR_MONTH_WORDS = frozenset(), frozenset()


def _is_number(t: str) -> bool:
    return t in _TITLE_NUMBER_WORDS or bool(_TITLE_NUMBER_RE.match(t))


def is_bare_title(title: object) -> bool:
    """True when ``title`` is empty or is only a day / date / time EXPRESSION with its framing words ("no, on Friday", "next Friday
    at 3 o'clock", "3 p.m.", "half past three", "the 5th of March"): not what an event is called. Any other word makes it a title:
    "dentist Friday", "Friday dinner with Sam", "May Day", "Good Friday", "Christmas Day", "New Year", "Half term".
    A month counts only in a date shape (next to a day number), never as a bare word ("May", "May Day"). A number is a time ONLY in
    a clock shape (digits with am/pm or hh:mm, after "at"/"by"/"around", before am/pm/o'clock, or in "half past / quarter to
    <number>"), so "One on One", "Two by two", "Ten pin bowling", "Three Kings" and "Twelve days" are titles."""
    toks = re.findall(r"[^\W_]+(?:['\u2019.:][^\W_]+)*", str(title or "").lower())
    toks = [t.rstrip(".") for t in toks]      # "p.m." tokenises as "p.m": the dot off
    rest = re.sub(r"[^\W_]+(?:['\u2019.:][^\W_]+)*", "", str(title or ""))
    if any(not (c.isspace() or unicodedata.category(c).startswith("P")) for c in rest):
        return False      # an emoji or other symbol ("🎂", "Friday 🎂") is a name, not a day or a time
    n = len(toks)

    def at(i: int) -> str:
        return toks[i] if 0 <= i < n else ""

    def near_month(i: int) -> bool:      # the nearest non-filler word either side is a month
        for step in (-1, 1):
            j = i + step
            while 0 <= j < n and toks[j] in _TITLE_FILLER:
                j += step
            if 0 <= j < n and toks[j] in _CALENDAR_MONTH_WORDS:
                return True
        return False

    def clock_number(i: int) -> bool:
        t = toks[i]
        if _TITLE_CLOCK_NUMBER_RE.match(t) or at(i - 1) in _TITLE_AT or at(i + 1) in _TITLE_MERIDIEM:
            return True
        if at(i + 1) == "o" and at(i + 2) == "clock":
            return True
        if at(i - 1) in ("past", "to") and (at(i - 2) in ("half", "quarter") or _is_number(at(i - 2))):
            return True
        if at(i + 1) in ("past", "to") and _is_number(at(i + 2)):
            return True
        return bool(_TITLE_DATE_NUMBER_RE.match(t)) and near_month(i)

    for i, t in enumerate(toks):
        if t in _TITLE_FILLER or t in _CALENDAR_DAY_WORDS or t in _TITLE_RELATIVE:
            continue
        if t in _CALENDAR_MONTH_WORDS:
            if not any(_TITLE_DATE_NUMBER_RE.match(toks[j]) for j in _near_non_filler(toks, i)):
                return False      # a month on its own, or beside a word that is not a day number: a name ("May", "May Day")
        elif _is_number(t):
            if not clock_number(i):
                return False
        elif t in _TITLE_MERIDIEM:
            if not _is_number(at(i - 1)):
                return False
        elif t == "o":
            if not (_is_number(at(i - 1)) and at(i + 1) == "clock"):
                return False
        elif t == "clock":
            if at(i - 1) != "o":
                return False
        elif t in ("half", "quarter"):
            if not (at(i + 1) in ("past", "to") and _is_number(at(i + 2))):
                return False
        elif t == "past":
            if not (at(i - 1) in ("half", "quarter") or _is_number(at(i - 1))):
                return False
        else:
            return False
    return True


def _near_non_filler(toks: list, i: int) -> list:
    """Indexes of the nearest non-filler word before and after ``toks[i]``."""
    out = []
    for step in (-1, 1):
        j = i + step
        while 0 <= j < len(toks) and toks[j] in _TITLE_FILLER:
            j += step
        if 0 <= j < len(toks):
            out.append(j)
    return out


def stamps_now() -> Optional[dict]:
    """A caller's first statement, before anything it awaits; handed back as ``stamps_at``. None unless the CALENDAR door is on."""
    return kernel_door.stamps_now("calendar")


async def _gate(verb: str, *, actor: Optional[str], event_id: str, owner: object, visibility: object,
                stamps_at: Optional[dict]) -> "Optional[kernel_door.Decision]":
    """The ask at the door. None with the flag off. ``owner`` is ``events.user_id`` (whose calendar the event is on; the
    household's own marker is not a person, so such an event names no owner); ``visibility`` ``family`` is a household event.
    A caller with nobody identified (the shared panel writes as the household viewer) asks as the panel."""
    if stamps_at is None or not os_shadow.area_on("calendar"):
        return None
    if not actor:
        os_shadow.door_unchecked(verb, "no_actor", "calendar")
        return None
    panel = kernel_door.is_panel(actor)
    whose = str(owner or "")
    decision, reason, ask, stamps = await os_shadow.ask_door(
        "calendar", verb, "" if panel else str(actor), panel=panel, target=str(event_id),
        owner=None if (not whose or kernel_door.is_panel(whose)) else whose,
        household=str(visibility or "") == "family", stamps_at=stamps_at)
    if decision == "refuse":
        raise EventRefused(reason)
    return kernel_door.Decision(decision, reason, ask, stamps=stamps, area="calendar")


def _changed(result) -> bool:
    """Did a raw (asyncpg) statement change a row? Its command tag ends in the count (``UPDATE 1``); anything unreadable counts
    as changed (the caller's own check decides what to say)."""
    tail = str(result or "").rsplit(" ", 1)[-1]
    return not tail.isdigit() or int(tail) > 0


async def create_event_record(
    db,
    *,
    user_id: str,
    title: str,
    start_date: str,
    start_time: Optional[str] = None,
    end_date: Optional[str] = None,
    end_time: Optional[str] = None,
    duration: Optional[int] = None,
    category: str = "general",
    location: Optional[str] = None,
    all_day: bool = False,
    recurring: Optional[str] = None,
    metadata: Optional[str] = None,
    visibility: str = "family",
    extra: Optional[dict] = None,
    actor: Optional[str] = None,
    stamps_at: Optional[dict] = None,
    check_title: bool = True,
) -> dict:
    """Insert one row into ``events`` and return a record dict.

    A title that is empty or only a day/date/time or filler raises ``BareTitle`` (an ``EventRefused``: nothing written, ``line()``
    asks "What should I call it?"). ``check_title=False`` is for an outside calendar's own events (the .ics import).

    Takes an already-open ``db`` handle (AsyncpgCompat / aiosqlite style) and
    issues the single canonical INSERT with ``?`` placeholders. Does NOT parse
    dates, notify the UI, format responses, touch MemPalace, or commit — those
    are the caller's job (asyncpg auto-commits; ``db.commit()`` is a no-op).

    ``metadata`` is written verbatim: pass an already-serialized JSON string (or
    None). ``all_day`` is coerced to the stored 0/1 integer. The returned dict
    reflects the values written; callers that re-read the row for their response
    may ignore it.

    ``extra`` carries the 0052 columns (description, timezone, status, url, source
    tracking, recurrence ...; allow-listed by ``EXTENDED_EVENT_COLUMNS``). They are
    appended to the INSERT only when given, so the 15-column statement every
    existing caller issues is byte-for-byte unchanged.
    """
    if check_title and is_bare_title(title):
        raise BareTitle()
    event_id = str(uuid.uuid4())
    all_day_int = 1 if all_day else 0
    extra_cols, extra_vals = _extra_columns(extra)
    cols_sql = "".join(f", {c}" for c in extra_cols)
    ph_sql = "".join(", ?" for _ in extra_cols)
    asked = await _gate("event.create", actor=actor, event_id=event_id, owner=user_id, visibility=visibility, stamps_at=stamps_at)
    insert = f"""INSERT INTO events (
            id, user_id, title, start_date, start_time, end_date, end_time,
            duration, category, location, all_day, recurring, metadata,
            visibility, deleted{cols_sql}
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0{ph_sql})"""      # (the statement's text is main's, to the byte)
    async with kernel_door.reported(asked):
        await db.execute(
            insert,
            (
                event_id,
                user_id,
                title,
                start_date,
                start_time,
                end_date,
                end_time,
                duration,
                category,
                location,
                all_day_int,
                recurring,
                metadata,
                visibility,
                *extra_vals,
            ),
        )
    # The receipt the write-claim guard checks a reply against (write_receipts.py): a row exists now.
    write_receipts.record(user_id, "calendar", event_id, "create_event_record")
    # A new event must reach the next first-turn brief, not wait out its 300 s context cache.
    try:
        import brief_first_turn

        brief_first_turn.forget_day_context(user_id)
    except Exception:  # noqa: BLE001 - advisory; the write above is what matters
        pass
    return {
        "id": event_id,
        "title": title,
        "start_date": start_date,
        "start_time": start_time,
        "end_date": end_date,
        "end_time": end_time,
        "category": category,
        "location": location,
        "all_day": all_day_int,
        "visibility": visibility,
    }


# ── The rest of the ONE DOOR: every other write of ``events`` (each caller's own statement, kept exactly) ─────────────────────────
# ``events`` / ``event_attendees`` / ``event_alarms`` are written HERE and nowhere else by anything a person does. Each entry
# point had its own statement (different placeholders, different WHERE, different column order); unifying them is a separate,
# later decision, so each is kept statement for statement under the name of the entry point it serves. Callers keep their own
# lookups, refusals, notices and commits. Outside this door on purpose: the read-only feed's reconcile (``calendar_feed``, through
# ``connected_accounts.upsert_row``: the system's own, nobody acting) and the erasers (``calendar_forget``, ``memory_forget_cascade``).
async def update_event_record(db, *, event_id: str, updates: list, params: list, actor: Optional[str] = None, owner: object = None,
                              visibility: object = None, stamps_at: Optional[dict] = None):
    """The screen's edit (``PUT /api/calendar/events/{id}``): the SET fragments and values the route built, by id. ``owner`` and
    ``visibility`` are the stored row's, as the route read them (the door asks about the event as it IS, not as it will be)."""
    asked = await _gate("event.edit", actor=actor, event_id=event_id, owner=owner, visibility=visibility, stamps_at=stamps_at)
    async with kernel_door.reported(asked):
        return await db.execute(f"UPDATE events SET {', '.join(updates)} WHERE id = ?", params)


async def delete_event_record(db, *, event_id: str, deleted_at: str, actor: Optional[str] = None, owner: object = None,
                              visibility: object = None, stamps_at: Optional[dict] = None):
    """The screen's soft delete (``deleted_at`` is the sync tombstone's time). ``owner`` / ``visibility``: the stored row's."""
    asked = await _gate("event.delete", actor=actor, event_id=event_id, owner=owner, visibility=visibility, stamps_at=stamps_at)
    async with kernel_door.reported(asked):
        return await db.execute("UPDATE events SET deleted = 1, deleted_at = ?, updated_at = NOW() WHERE id = ?", [deleted_at, event_id])


async def tool_update_event_record(db, *, event_id: str, user_id: str, updates: list, params: list, visibility: object = None,
                                   stamps_at: Optional[dict] = None):
    """The brain's ``calendar_update_event`` tool: the member's OWN event only (the statement says so, and the tool read the
    row as theirs first: the member acting is the member whose calendar it is on)."""
    asked = await _gate("event.edit", actor=user_id, event_id=event_id, owner=user_id, visibility=visibility, stamps_at=stamps_at)
    async with kernel_door.reported(asked):
        return await db.execute(f"UPDATE events SET {','.join(updates)} WHERE id=? AND user_id=?", params)


async def tool_delete_event_record(db, *, event_id: str, user_id: str, deleted_at: str, visibility: object = None,
                                   stamps_at: Optional[dict] = None):
    """The brain's ``calendar_delete_event`` tool: the member's OWN event only."""
    asked = await _gate("event.delete", actor=user_id, event_id=event_id, owner=user_id, visibility=visibility, stamps_at=stamps_at)
    async with kernel_door.reported(asked):
        return await db.execute("UPDATE events SET deleted=1, deleted_at=?, updated_at=NOW() WHERE id=? AND user_id=?",
                                (deleted_at, event_id, user_id))


async def spoken_create_event_record(db, *, event_id: str, user_id: str, title: str, start_date: str, start_time, end_date: str,
                                     end_time, all_day: int, stamps_at: Optional[dict] = None):
    """The spoken "add ... to my calendar" (Skybridge, a raw asyncpg handle): a family event of the speaker's."""
    if is_bare_title(title):
        raise BareTitle()
    asked = await _gate("event.create", actor=user_id, event_id=event_id, owner=user_id, visibility="family", stamps_at=stamps_at)
    return await kernel_door.write(asked, db.execute(
        """
        INSERT INTO events (
            id, user_id, title, start_date, start_time, end_date, end_time,
            duration, category, location, all_day, recurring, metadata,
            visibility, deleted
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, 0)
        """,
        event_id,
        user_id,
        title,
        start_date,
        start_time,
        end_date,
        end_time,
        None,
        "general",
        None,
        all_day,
        None,
        None,
        "family",
    ))


async def _own_row_write(asked, pending):
    """A spoken change's statement names the speaker in its WHERE: on someone else's event it changes nothing. The kernel hears
    ``done`` only when a row changed, ``failed`` when none did (or the statement raised)."""
    try:
        result = await pending
    except BaseException:
        kernel_door.wrote(asked, "failed")
        raise
    kernel_door.wrote(asked, "done" if _changed(result) else "failed")
    return result


async def spoken_move_event_record(db, *, event_id: str, user_id: str, start_time, owner: object = None, visibility: object = None,
                                   stamps_at: Optional[dict] = None):
    """The spoken "move ... to 3pm" (Skybridge): the speaker's OWN event only. ``owner`` / ``visibility``: the stored row's."""
    asked = await _gate("event.edit", actor=user_id, event_id=event_id, owner=owner, visibility=visibility, stamps_at=stamps_at)
    return await _own_row_write(asked, db.execute(
        # Giving an all-day event a time makes it a timed event — clear all_day so
        # the row can't be both (renderers/spoken summaries would disagree).
        "UPDATE events SET start_time = $1, all_day = 0, updated_at = NOW() WHERE id = $2 AND user_id = $3 AND deleted = 0",
        start_time,
        event_id,
        user_id,
    ))


async def spoken_delete_event_record(db, *, event_id: str, user_id: str, deleted_at: str, owner: object = None,
                                     visibility: object = None, stamps_at: Optional[dict] = None):
    """The spoken "delete ... from my calendar" (Skybridge): the speaker's OWN event only. ``owner`` / ``visibility``: the stored row's."""
    asked = await _gate("event.delete", actor=user_id, event_id=event_id, owner=owner, visibility=visibility, stamps_at=stamps_at)
    return await _own_row_write(asked, db.execute(
        "UPDATE events SET deleted = 1, updated_at = NOW(), deleted_at = $3 WHERE id = $1 AND user_id = $2 AND deleted = 0",
        event_id,
        user_id,
        deleted_at,
    ))


async def suggested_create_event_record(conn, *, event_id: str, user_id: str, title: str, start_date: str,
                                        stamps_at: Optional[dict] = None):
    """An accepted calendar suggestion (inside the suggestion's own transaction, so the kernel hears ``done`` only once THAT has
    committed: ``kernel_door.reports_after``): a family all-day-less event on that day, the accepting member's."""
    if is_bare_title(title):
        raise BareTitle()
    asked = await _gate("event.create", actor=user_id, event_id=event_id, owner=user_id, visibility="family", stamps_at=stamps_at)
    return await kernel_door.write(asked, conn.execute(
        """INSERT INTO events (id, user_id, title, start_date, category, all_day, visibility, deleted)
               VALUES ($1, $2, $3, $4, 'general', 0, 'family', 0)""",
        event_id,
        user_id,
        title,
        start_date,
    ))


# ── The 0052 calendar data model (docs/architecture/calendar-data-model.md) ──────────────────────────────
#
# Vocabulary follows RFC 5545 (iCalendar) / RFC 8984 (JSCalendar), lower-cased. Stored visibility keeps the
# 0001 names every existing reader filters on ('family', 'personal') and adds 'busy': the event's TIME is
# shown to the household as "Busy", nothing else. Every reader outside routers/calendar.py filters
# ``visibility = 'family' OR user_id = me``, so a 'busy' row is simply invisible to other members there
# (fail closed) until a reader opts in to the busy projection.

VISIBILITIES = ("family", "personal", "busy")
_VISIBILITY_ALIASES = {
    "household": "family", "shared": "family", "public": "family",
    "private": "personal", "confidential": "personal",
    "busy_only": "busy", "busy-only": "busy", "busyonly": "busy",
}
STATUSES = ("confirmed", "tentative", "cancelled")
_STATUS_ALIASES = {"canceled": "cancelled"}
TRANSPARENCIES = ("opaque", "transparent")
_TRANSPARENCY_ALIASES = {"free": "transparent", "busy": "opaque"}
SOURCES = ("local", "ha", "caldav", "google", "microsoft", "ics", "subscription")
ATTENDEE_ROLES = ("chair", "req-participant", "opt-participant", "non-participant")
_ROLE_ALIASES = {"participant": "req-participant", "required": "req-participant", "optional": "opt-participant",
                 "organizer": "chair", "attendee": "req-participant", "informational": "non-participant"}
PARTSTATS = ("needs-action", "accepted", "declined", "tentative", "delegated")
_PARTSTAT_ALIASES = {"needs_action": "needs-action", "needsaction": "needs-action", "none": "needs-action",
                     "notresponded": "needs-action", "accept": "accepted", "decline": "declined",
                     "tentativelyaccepted": "tentative", "maybe": "tentative"}
ATTENDEE_KINDS = ("individual", "group", "resource", "room", "unknown")
PERSON_LINK_SOURCES = ("user", "email_match", "inferred")
LINK_SCHEMES = ("http", "https")
CONFERENCE_SCHEMES = ("http", "https", "tel", "sip", "sips")

#: The 0052 ``events`` columns a writer may set through ``create_event_record(extra=...)`` / an update.
EXTENDED_EVENT_COLUMNS = frozenset((
    "description", "timezone", "end_timezone", "start_at", "end_at", "status", "transparency", "url",
    "conference_url", "calendar_id", "source", "external_uid", "external_id", "etag", "sequence",
    "last_synced_at", "read_only", "rrule", "rdates", "exdates", "recurrence_id", "series_id", "deleted_at",
))
#: Fields whose change moves the UTC instants (``start_at`` / ``end_at`` are derived, never client-written).
INSTANT_INPUTS = frozenset(("start_date", "start_time", "end_date", "end_time", "duration", "all_day",
                            "timezone", "end_timezone"))


def _extra_columns(extra: Optional[dict]) -> "tuple[list[str], list]":
    if not extra:
        return [], []
    bad = set(extra) - EXTENDED_EVENT_COLUMNS
    if bad:
        raise ValueError(f"not an events column: {sorted(bad)}")
    cols = sorted(extra)
    return cols, [extra[c] for c in cols]


def _pick(value, allowed, aliases, what: str) -> str:
    key = str(value).strip().lower()
    key = aliases.get(key, key)
    if key not in allowed:
        raise ValueError(f"{what} must be one of: {', '.join(allowed)}")
    return key


def normalize_visibility(value) -> str:
    return _pick(value, VISIBILITIES, _VISIBILITY_ALIASES, "visibility")


def normalize_status(value) -> str:
    return _pick(value, STATUSES, _STATUS_ALIASES, "status")


def normalize_transparency(value) -> str:
    return _pick(value, TRANSPARENCIES, _TRANSPARENCY_ALIASES, "transparency")


def validate_timezone(value) -> Optional[str]:
    """An IANA zone name (``Australia/Perth``), or None. A connector maps Graph's Windows zone names first."""
    if value is None or str(value).strip() == "":
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    name = str(value).strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):   # OSError: a directory name ("America") on 3.10
        raise ValueError(f"unknown IANA time zone: {name!r}") from None
    if name in ("localtime", "posixrules", "Factory"):
        raise ValueError(f"unknown IANA time zone: {name!r}")
    return name


def validate_link(value, schemes=LINK_SCHEMES) -> Optional[str]:
    """A URL a surface may render as a link: only the listed schemes (never ``javascript:`` / ``data:``)."""
    if value is None or str(value).strip() == "":
        return None
    from urllib.parse import urlsplit

    url = str(value).strip()
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in schemes or (scheme in ("http", "https") and not parts.netloc):
        raise ValueError(f"link must use one of: {', '.join(schemes)}")
    return url


def parse_time(value):
    from datetime import datetime as _dt

    if not value:
        return None
    raw = str(value).strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return _dt.strptime(raw, fmt).time()
        except ValueError:
            continue
    return None


def parse_date(value):
    from datetime import date as _date

    if not value:
        return None
    try:
        return _date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def utc_iso(dt) -> str:
    """A UTC instant as stored in ``start_at`` / ``end_at``: fixed-width ``YYYY-MM-DDTHH:MM:SSZ`` (sorts as text)."""
    from datetime import timezone as _tz

    return dt.astimezone(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def derive_instants(event: dict) -> "tuple[Optional[str], Optional[str]]":
    """``(start_at, end_at)`` UTC instants for a timed event with an explicit IANA ``timezone``.

    ``start_date`` / ``start_time`` stay the wall clock in the event's own zone (RFC 5545 ``DTSTART;TZID=``).
    No ``timezone`` = a FLOATING event (RFC 5545 3.3.5: the same wall clock wherever you are - how every row
    written before 0052 is read), and an all-day event is a DATE: neither has an instant (None)."""
    from datetime import datetime as _dt, timedelta, timezone as _tz
    from zoneinfo import ZoneInfo

    tz = event.get("timezone")
    if not tz or event.get("all_day"):
        return None, None
    d0, t0 = parse_date(event.get("start_date")), parse_time(event.get("start_time"))
    if d0 is None or t0 is None:
        return None, None
    start = _dt.combine(d0, t0).replace(tzinfo=ZoneInfo(tz))
    end = None
    t1 = parse_time(event.get("end_time"))
    if t1 is not None:
        d1 = parse_date(event.get("end_date"))
        end = _dt.combine(d1 or d0, t1).replace(tzinfo=ZoneInfo(event.get("end_timezone") or tz))
        if d1 is None and end < start:
            end += timedelta(days=1)          # "22:00 to 01:00" with no end date ends the next morning
    elif event.get("duration"):
        try:
            # elapsed time: add it to the UTC instant, not the wall clock (a DST change in between moves the wall)
            end = start.astimezone(_tz.utc) + timedelta(minutes=int(event["duration"]))
        except (TypeError, ValueError):
            end = None
    return utc_iso(start), (utc_iso(end) if end is not None else None)


def normalize_attendee(raw: dict, position: int = 0) -> dict:
    """One attendee in the stored vocabulary. Raises ValueError on a value outside it."""
    name = (raw.get("display_name") or raw.get("name") or "").strip() or None
    email = (raw.get("email") or "").strip() or None
    if email and email.lower().startswith("mailto:"):
        email = email[7:] or None
    person_id = raw.get("person_id") or None
    if not name and not email and not person_id:
        raise ValueError("an attendee needs a name, an email or a person_id")
    is_org = bool(raw.get("is_organizer"))
    link_source = None
    if person_id:
        link_source = _pick(raw.get("person_link_source") or "user", PERSON_LINK_SOURCES, {}, "person_link_source")
    return {
        "display_name": name,
        "email": email,
        "person_id": person_id,
        "person_link_source": link_source,
        "role": _pick(raw.get("role") or ("chair" if is_org else "req-participant"), ATTENDEE_ROLES, _ROLE_ALIASES, "role"),
        "partstat": _pick(raw.get("partstat") or "needs-action", PARTSTATS, _PARTSTAT_ALIASES, "partstat"),
        "kind": _pick(raw.get("kind") or "individual", ATTENDEE_KINDS, {}, "kind"),
        "is_organizer": 1 if is_org else 0,
        "rsvp": 1 if raw.get("rsvp") else 0,
        "position": int(raw.get("position") if raw.get("position") is not None else position),
    }


def now_text() -> str:
    from datetime import datetime as _dt, timezone as _tz

    return utc_iso(_dt.now(_tz.utc))


async def replace_attendees(db, event_id: str, owner_id: str, attendees: list) -> int:
    """Make ``attendees`` (already normalised) the event's attendee rows. ``user_id`` on each row is the event's
    OWNER - the member whose "forget <person>" reaches it (``memory_forget_cascade``)."""
    await db.execute("DELETE FROM event_attendees WHERE event_id = ?", (event_id,))
    now = now_text()
    for i, a in enumerate(attendees):
        await db.execute(
            "INSERT INTO event_attendees (id, event_id, user_id, display_name, email, person_id, person_link_source, "
            "role, partstat, kind, is_organizer, rsvp, position, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), event_id, owner_id, a.get("display_name"), a.get("email"), a.get("person_id"),
             a.get("person_link_source"), a["role"], a["partstat"], a["kind"], a["is_organizer"], a["rsvp"],
             a.get("position", i), now, now),
        )
    return len(attendees)


async def replace_alarms(db, event_id: str, owner_id: str, alarms: list) -> int:
    """Store the event's alarms (VALARM / JSCalendar alerts). STORED ONLY: nothing fires them yet."""
    await db.execute("DELETE FROM event_alarms WHERE event_id = ?", (event_id,))
    now = now_text()
    for a in alarms:
        await db.execute(
            "INSERT INTO event_alarms (id, event_id, user_id, action, offset_minutes, related, trigger_at, description, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), event_id, owner_id, (a.get("action") or "display").lower(), a.get("offset_minutes"),
             (a.get("related") or "start").lower(), a.get("trigger_at"), a.get("description"), now),
        )
    return len(alarms)


async def unlinkable_person_ids(db, person_ids, *, actor_id: str, owner_id: str) -> list:
    """The ``person_ids`` an attendee may NOT link to: missing or forgotten (soft-deleted), or a PRIVATE contact that is
    not both the actor's and the event owner's. A link may point at the household's contacts, or at the owner's own
    when the owner is the one writing - never at another member's private contact."""
    bad = []
    for pid in dict.fromkeys(p for p in person_ids if p):
        cur = await db.execute("SELECT user_id, visibility, deleted FROM people WHERE id = ?", (pid,))
        row = await cur.fetchone()
        if row is None:
            bad.append(pid)
            continue
        r = dict(row)
        family = r.get("visibility") == "family"
        mine = r.get("user_id") == actor_id and r.get("user_id") == owner_id
        if r.get("deleted") or not (family or mine):
            bad.append(pid)
    return bad


async def load_children(db, events: list) -> None:
    """Attach ``attendees`` and ``alarms`` (lists, possibly empty) to each event dict: two queries for the whole list."""
    for e in events:
        e.setdefault("attendees", [])
        e.setdefault("alarms", [])
    by_id = {e["id"]: e for e in events if e.get("id") and not e.get("busy_only")}
    if not by_id:
        return
    ids = list(by_id)
    ph = ", ".join("?" for _ in ids)
    for table, key, order in (("event_attendees", "attendees", "event_id, position"),
                              ("event_alarms", "alarms", "event_id, offset_minutes")):
        cur = await db.execute(f"SELECT * FROM {table} WHERE event_id IN ({ph}) ORDER BY {order}", ids)
        async for row in cur:
            d = dict(row)
            target = by_id.get(d.get("event_id"))
            if target is None:
                continue
            if key == "attendees":
                d["is_organizer"] = bool(d.get("is_organizer"))
                d["rsvp"] = bool(d.get("rsvp"))
            for drop in ("event_id", "user_id", "created_at", "updated_at"):
                d.pop(drop, None)
            target[key].append(d)


#: What another member sees of a 'busy' event: when, and that it is busy. Never the title, notes, place,
#: people, links, category or metadata.
BUSY_FIELDS = ("id", "user_id", "start_date", "start_time", "end_date", "end_time", "duration", "all_day",
               "timezone", "end_timezone", "start_at", "end_at", "status", "transparency", "visibility",
               "rrule", "rdates", "exdates", "recurrence_id", "deleted")


def busy_projection(event: dict) -> dict:
    out = {k: event.get(k) for k in BUSY_FIELDS if k in event}
    out.update({"title": "Busy", "busy_only": True, "category": None, "location": None, "description": None,
                "url": None, "conference_url": None, "metadata": None, "attendees": [], "alarms": []})
    return out
