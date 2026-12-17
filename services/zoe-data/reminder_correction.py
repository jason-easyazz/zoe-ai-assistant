"""A spoken correction edits the reminder just set; a signed-in member can ask what was settled (``ZOE_REMINDER_CORRECTION``).

Owner milestone "She can pick up where we left off" (issue #2979). Default OFF: nothing here is imported or run with the flag
off (``intent_router`` matches a narrow sentence shape first, then reads the flag once; ``routers/chat.py`` only presents
``intent_router.settled_on_reply``).

  * **Correction after the save** ("No, four" / "make it 4 pm" / "actually 4:30"): the reminder THIS conversation just set (the
    ``intent_router`` just-set note, 120 s, in memory) is EDITED through ``reminder_service.update_reminder_record``, the one edit
    the screen and the brain's tool use: the old job is cancelled, the schedule generation bumped (an old job already claimed
    voids itself at fire time), the new time rescheduled, the kernel door asked when it is on. Never a second create. The reply is
    read back from the STORED row after the write. An edit to the time already stored writes nothing (a retried turn is a no-op).
  * **No note** (a restart dropped it, or the context moved on): the member's own newest reminder created in the last
    ``JUST_NOW_S`` seconds, read from the store. None, or two or more: one short question, nothing written. A conversation whose
    last create made nothing (refused, failed, cancelled) is asked too: the store is not searched past what this conversation did.
  * **A create that made nothing** (refused, failed, outcome unknown): the create executor leaves this conversation's note with NO
    id (flag on), so the next correction asks; the store fallback is never reached.
  * **Correction before the save** ("... Friday at three, no, four"): ``create_slots`` reads the LAST time; one create.
  * **A bare hour** ("at three", "four"): with a stored time, 1-11 keeps that time's half of the day (the event card's rule,
    ``panel_event_card._bare_hour_keeps_afternoon``); on a create, the calendar's appointment rule
    (``skybridge_service._parse_spoken_time``: 1-6 afternoon, 7-11 morning, 12 noon). Number words read like digits.
  * **"What did we settle on?"** (chat, identified member only): that member's own most recently created or edited active
    reminder within ``SETTLED_WINDOW_H`` hours, read from the store. No transcript is read. Anyone else gets None (main's turn).

Logs carry classes and counts only, never words.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

JUST_NOW_S = 120          # the restart fallback: "just set" = created in the last two minutes (the just-set note's own window)
SETTLED_WINDOW_H = 12     # "what did we settle on": a reminder created or changed in the last 12 hours (the same day's talk)

_HOUR_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
               "eleven": 11, "twelve": 12}
_MINUTE_WORDS = {"fifteen": 15, "thirty": 30, "forty five": 45, "fortyfive": 45}
# A date the create-time parser does not read (it reads only weekday / today / tomorrow): a month, an ordinal day, a holiday.
# ``intent_router._TITLE_SAYS_WHEN_RE`` already refuses any digit, day, part of day and day modifier.
_TITLE_NAMES_A_DATE_RE = re.compile(
    r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|"
    r"sept?|oct|nov|dec|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|thirteenth|"
    r"fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|twentieth|thirtieth|christmas|easter|birthday|"
    r"anniversary|new\s+year'?s?)\b", re.I)
_CLOCK_RE = re.compile(
    r"(?P<h>\d{1,2}|" + "|".join(_HOUR_WORDS) + r")(?::(?P<m>\d{2})|\s+(?P<mw>fifteen|thirty|forty[- ]?five))?"
    r"\s*(?P<s>am|pm|o'?\s?clock)?")


def clock(words: str, anchor: Optional[str] = None) -> Optional[str]:
    """HH:MM for a spoken time ("four", "4", "4:30", "four thirty", "4 p.m.", "four o'clock"), else None. A bare hour 1-11 with a
    stored ``anchor`` keeps the anchor's half of the day; with none, the calendar's appointment rule decides. A zero-padded
    hour with minutes ("04:30", "08:00") or an hour above 12 is a 24-hour form and is read literally."""
    s = " ".join(str(words or "").lower().replace(".", "").split())
    m = _CLOCK_RE.fullmatch(s)
    if not m:
        return None
    h = _HOUR_WORDS.get(m.group("h")) or int(m.group("h"))
    minute = int(m.group("m")) if m.group("m") else _MINUTE_WORDS.get((m.group("mw") or "").replace("-", " "), 0)
    suffix = (m.group("s") or "").replace(" ", "")
    if h > 23 or minute > 59:
        return None
    if suffix in ("am", "pm"):
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if suffix == "pm" else 0)
    elif 1 <= h <= 12 and not (len(m.group("h")) == 2 and m.group("h")[0] == "0" and m.group("m")):
        # a zero-padded hour with minutes ("04:30") is a 24-hour form: taken literally. "4:30" / "four thirty" stay bare hours.
        if anchor:
            from panel_event_card import _bare_hour_keeps_afternoon

            return _bare_hour_keeps_afternoon(f"{h:02d}:{minute:02d}", str(h), anchor)
        from skybridge_service import _parse_spoken_time

        h = int(_parse_spoken_time(f"{h} o'clock")[:2])
    return f"{h:02d}:{minute:02d}"


def create_slots(raw: str, today: Optional[date] = None) -> Optional[dict]:
    """``{"title", "date", "time"}`` for "remind me to <title> [on] <day> at <time>[, no, <time>...]" when the words carry a
    correction or a bare hour (anything else stays with main's parsers: None). The LAST time said wins: one create. A title that
    says more about WHEN (a month, an ordinal, a number, "next week") is main's too: an explicit date is never read as today."""
    import intent_router as ir

    m = ir._REMINDER_CREATE_TIMES_RE.match(" ".join(str(raw or "").split()))
    if not m:
        return None
    times = ir._CORRECTION_TIME_RE.findall(m.group("times"))
    last = times[-1] if times else ""
    if len(times) < 2 and re.search(r"\b(?:am|pm|a\.m|p\.m)\b", last, re.I):
        return None                                   # one explicit time: main's parsers, as before
    hhmm = clock(last)
    title = m.group("title").strip(" ,.-")
    if not hhmm or not title or ir._TITLE_SAYS_WHEN_RE.search(title) or _TITLE_NAMES_A_DATE_RE.search(title):
        return None                                   # the title says more about WHEN ("on December 20", "on the third", "next
                                                      # Friday", a number): a day this parser does not read, never today
    if today is None:
        from proactive.triggers.reminder_scan import zoe_now

        today = zoe_now().date()                      # the household clock, as the store resolves "today"
    day = (m.group("day") or m.group("day2") or "today").lower()
    return {"title": title, "date": ir._parse_date(day, today=today) or today.isoformat(), "time": hhmm}


async def bind(match: "re.Match[str]", user_id: str, context, conversation: str):
    """The intent for a correction-shaped utterance, or None (main's turn). Bound when this conversation just made a reminder
    (the panel's context, or the chat's just-set note); with a correction cue ("no", "make it") also when the store holds a
    reminder of this member's made in the last two minutes (after a restart the in-memory reference is gone)."""
    import intent_router as ir
    from voice_speaker_sessions import TurnContext

    fresh = (context is not None and context.is_fresh() and context.last_intent in ("reminder_create", "reminder_correct"))
    if fresh and not isinstance(context, TurnContext):
        # A per-speaker TurnContext is this speaker's own. A SHARED one (a panel with per-speaker sessions off) authorizes only the
        # member whose create it saw: about ANOTHER member's reminder, this speaker takes no correction path at all (main's
        # turn), so nothing is written and nothing about that reminder is told. Named for nobody: the context alone binds nothing.
        by = getattr(context, "reminder_by", None)
        if by is not None and by != user_id:
            return None
        fresh = by is not None
    if not fresh and conversation and ir._conversation_spoke_of_a_reminder(user_id, conversation):
        fresh = True
    if not fresh:
        if not match.group("cue"):
            return None
        try:
            from database import get_db_ctx

            async with get_db_ctx() as db:
                if not await recent_ids(db, user_id, JUST_NOW_S):
                    return None
        except Exception as exc:  # noqa: BLE001 - no store: not a correction we can bind
            logger.warning("reminder correction: store unavailable at bind (%s)", type(exc).__name__)
            return None
    return ir.Intent("reminder_correct", {"said": match.group("time")})


def _ts(value) -> Optional[datetime]:
    """A stored ``created_at``/``updated_at`` as UTC: Postgres ``NOW()::TEXT`` ("... 07:24:41.12+08") or SQLite (naive UTC)."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value or "").strip().replace("T", " ").replace("Z", "+00:00")
    s = re.sub(r"\.(\d{1,6})", lambda m: "." + m.group(1).ljust(6, "0"), s)
    s = re.sub(r"([+-]\d{2})$", r"\1:00", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def recent_ids(db, user_id: str, seconds: float) -> list:
    """The member's OWN active reminders created in the last ``seconds``, newest first (at most 3)."""
    cur = await db.execute("SELECT id, created_at FROM reminders WHERE user_id = ? AND deleted = 0 AND is_active = 1 "
                           "ORDER BY created_at DESC LIMIT 3", (user_id,))
    since = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return [dict(r)["id"] for r in await cur.fetchall() if (_ts(dict(r).get("created_at")) or since) > since]


async def _own_row(db, user_id: str, reminder_id: str) -> Optional[dict]:
    cur = await db.execute("SELECT id, title, due_date, due_time FROM reminders WHERE id = ? AND user_id = ? AND deleted = 0",
                           (reminder_id, user_id))
    row = await cur.fetchone()
    return dict(row) if row is not None else None


def spoken_when(row: dict) -> str:
    """"Friday at 4 pm", "today at 4:30 pm", "Friday 1 January at 9 am": the stored day and time, household-local as stored."""
    from proactive.triggers.reminder_scan import zoe_now

    today = zoe_now().date()
    try:
        d = date.fromisoformat(str(row.get("due_date") or "")[:10])
        ahead = (d - today).days
        day = ("today" if ahead == 0 else "tomorrow" if ahead == 1 else d.strftime("%A") if 1 < ahead < 7
               else f"{d.strftime('%A')} {d.day} {d.strftime('%B')}")
    except ValueError:
        day = "today"
    t = str(row.get("due_time") or "")
    if not re.fullmatch(r"\d{2}:\d{2}", t):
        return day
    h, minute = int(t[:2]), int(t[3:])
    clock_words = f"{h % 12 or 12}{':%02d' % minute if minute else ''} {'pm' if h >= 12 else 'am'}"
    return f"{day} at {clock_words}"


async def _alert_pending(db, row: dict) -> bool:
    """Saved, but no alert booked although one should be (due within the scheduler's 25 h lookahead and no unfired job): the
    scan books it on its next pass. A reminder further ahead has no job yet by design, so that is not pending."""
    from proactive.triggers import reminder_scan as scan

    hm = scan._parse_due_time(str(row.get("due_time") or ""))
    now = datetime.now(timezone.utc)
    run_at = scan.build_run_at(row.get("due_date"), *hm, now) if hm and row.get("due_date") else None
    if run_at is None or run_at > now + timedelta(hours=scan._LOOKAHEAD_HOURS):
        return False
    cur = await db.execute("SELECT id FROM proactive_scheduled WHERE item_id = ? AND fired = 0 LIMIT 1", (row["id"],))
    return await cur.fetchone() is None


async def execute(intent, user_id: str, *, stamps_at: Optional[dict] = None) -> str:
    """Edit the reminder just set to the time said. Always answers: the stored result, a question, or why nothing changed."""
    from fastapi import HTTPException

    import intent_router as ir
    from database import get_db_ctx
    from reminder_service import SPOKEN, ReminderRefused, update_reminder_record

    said = str((intent.slots or {}).get("said") or "")
    conversation = str(getattr(intent, "conversation", "") or "")
    rid = ir._reminder_just_set(user_id, "", conversation) if conversation else None
    if rid is None and conversation and ir._conversation_spoke_of_a_reminder(user_id, conversation):
        return SPOKEN["correct_which"]               # this conversation's last create made nothing: never another reminder
    new_time = None
    try:
        async with get_db_ctx() as db:
            user = await ir._load_direct_execution_user(db, user_id)
            if not user:
                return SPOKEN["correct_which"]
            if rid is None:
                ids = await recent_ids(db, user_id, JUST_NOW_S)
                if len(ids) != 1:
                    logger.info("reminder correction: %d candidates, asked", len(ids))
                    return SPOKEN["correct_which"]
                rid = ids[0]
            row = await _own_row(db, user_id, rid)
            if row is None:
                return SPOKEN["correct_which"]
            new_time = clock(said, anchor=row.get("due_time") or None)
            if not new_time:
                return SPOKEN["correct_time_unclear"]
            if new_time != (row.get("due_time") or ""):
                await update_reminder_record(db, user, rid, {"due_time": new_time}, own_only=True, stamps_at=stamps_at)
            row = await _own_row(db, user_id, rid)   # the reply is the STORED row, read after the write
            if row is None:
                return SPOKEN["correct_unsure"]
            pending = await _alert_pending(db, row)
    except ReminderRefused as exc:                   # the kernel said no: final, nothing written
        return exc.line()
    except HTTPException as exc:
        if getattr(exc, "spoken", None):             # a time already gone today: nothing written
            return exc.spoken
        return SPOKEN["correct_which"] if exc.status_code == 404 else await _after_failure(user_id, rid, new_time)
    except Exception as exc:  # noqa: BLE001 - the outcome is read back, never assumed
        logger.warning("reminder correction failed: %s", type(exc).__name__)
        return await _after_failure(user_id, rid, new_time)
    if conversation:
        ir._note_reminder_just_set(user_id, rid, "", conversation)       # "that" is still this reminder
    return SPOKEN["corrected"].format(when=spoken_when(row)) + (SPOKEN["alert_pending"] if pending else "")


async def _after_failure(user_id: str, rid: Optional[str], new_time: Optional[str]) -> str:
    """Something raised: say what the STORE holds now, or that it is unknown. Never success on an unknown outcome."""
    if not rid:
        from reminder_service import SPOKEN

        return SPOKEN["correct_unsure"]
    from database import get_db_ctx
    from reminder_service import SPOKEN

    try:
        async with get_db_ctx() as db:
            row = await _own_row(db, user_id, rid)
    except Exception as exc:  # noqa: BLE001
        logger.warning("reminder correction read-back failed: %s", type(exc).__name__)
        return SPOKEN["correct_unsure"]
    if row is None:
        return SPOKEN["correct_unsure"]
    if new_time and row.get("due_time") == new_time:
        return SPOKEN["corrected"].format(when=spoken_when(row))
    return SPOKEN["correct_not_saved"].format(when=spoken_when(row))


async def settled_reply(user: dict) -> Optional[str]:
    """"What did we settle on?" from an identified member: their own newest reminder created or changed in the window, from the
    store. None for a guest, a panel account, no member, or nothing recent (the caller falls through to main's turn)."""
    import kernel_door
    from database import get_db_ctx
    from guest_policy import is_guest_user
    from reminder_service import SPOKEN

    uid = str((user or {}).get("user_id") or "")
    if not uid or is_guest_user(user) or kernel_door.is_panel(uid):
        return None
    async with get_db_ctx() as db:
        cur = await db.execute(
            "SELECT id, title, due_date, due_time, created_at, updated_at FROM reminders WHERE user_id = ? AND deleted = 0 "
            "AND is_active = 1 AND COALESCE(acknowledged, 0) = 0 ORDER BY updated_at DESC LIMIT 5", (uid,))
        rows = [dict(r) for r in await cur.fetchall()]
    since = datetime.now(timezone.utc) - timedelta(hours=SETTLED_WINDOW_H)

    def touched(r: dict) -> datetime:
        stamps = [t for t in (_ts(r.get("created_at")), _ts(r.get("updated_at"))) if t]
        return max(stamps) if stamps else since

    recent = sorted((r for r in rows if touched(r) > since), key=touched, reverse=True)
    if not recent:
        return None
    row = recent[0]
    title = str(row.get("title") or "").strip()
    return SPOKEN["settled"].format(title=title[:1].upper() + title[1:], when=spoken_when(row))
