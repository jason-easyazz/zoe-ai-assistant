"""alarms - wake-up alarms for the household: schedule maths, storage and the ring engine (flag-dark ``ZOE_ALARMS``).

Design: ``docs/architecture/alarms.md``. Tables: alembic ``0063_alarms`` (``alarms``, ``alarm_events``).

``ZOE_ALARMS`` = off (DEFAULT) | on, read per call. Off = every ``/api/alarms`` route answers 404, the voice grammar is not
consulted and the ring loop idles.

One row is the whole truth. ``next_fire_at`` (epoch seconds) is when an idle alarm next rings; the engine claims a due row with a
compare-and-swap on that exact value, so two ticks (or two processes, or a restart mid-tick) can never ring one occurrence twice.
Lifecycle: ``idle`` -> ``ringing`` -> (``snoozed`` -> ``ringing`` ...) -> ``idle`` on dismiss or auto-stop. A ring older than
``RING_MAX_S`` stops by itself (logged); an occurrence missed while zoe-data was down by more than ``MISSED_GRACE_S`` is skipped
(logged), never rung late into the morning. A one-off disables itself as it rings; a repeating alarm advances to its next
occurrence as it rings. Times are local wall times in the household timezone (``time_utils.zoe_timezone``).

Visibility (``can_see`` / ``can_edit`` / ``can_silence``): a member owns their personal alarms and shares the household ones; the
wall panel sees household alarms in full, personal ones MASKED (time only), edits only household ones, and can silence any
RINGING alarm, because a ringing alarm must always be stoppable by whoever is in the room.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Optional

import kernel_door
import os_shadow
from time_utils import zoe_timezone

logger = logging.getLogger(__name__)

FLAG = "ZOE_ALARMS"
HOUSEHOLD = "__household__"  # == panel_principal.HOUSEHOLD_VIEWER: the owner of a household alarm
RING_MAX_S = 600  # a ring that nobody answers stops by itself after 10 minutes
MISSED_GRACE_S = 600  # a due occurrence found later than this (zoe-data was down) is skipped, not rung into the morning
MAX_SNOOZES = 8  # after this many snoozes tap-anywhere stops snoozing; only Turn off (or the auto-stop) ends the ring
MAX_ALARMS_PER_OWNER = 30
SNOOZE_RANGE = (1, 30)
RAMP_RANGE = (0, 300)
DEFAULT_SNOOZE_MIN = 9
DEFAULT_RAMP_S = 30
LABEL_MAX = 60
# The bundled tone ids (the audio itself lands in phase 3). An unknown id is refused, never stored.
TONES = {"sunrise": "Sunrise", "chime": "Chime", "bell": "Bell", "beep": "Beep"}
DEFAULT_TONE = "sunrise"
SOUND_KINDS = ("tone", "music")
MUSIC_ID_MAX = 200

COLS = ("id", "user_id", "label", "time_hhmm", "repeat_rule", "once_date", "sound_kind", "sound_id", "sound_name", "snooze_minutes",
        "ramp_seconds", "enabled", "next_fire_at", "state", "ring_started_at", "snooze_until", "snooze_count", "last_fired_at",
        "created_at", "updated_at")
_SELECT = f"SELECT {', '.join(COLS)} FROM alarms"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DAYS = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 7}


# Listeners ``async (event, alarm)`` for what an alarm DID: rang | snoozed | dismissed | auto_stopped | missed | updated | deleted.
# alarm_music registers one so the clock-radio music starts with a ring and always stops with it. A listener never breaks a transition.
HOOKS: list = []
HOOK_TIMEOUT_S = 5.0


async def _emit(event: str, alarm: dict) -> None:
    try:   # ALARM_RING_SEEN instrument: note when the ringing set changed (one monotonic read; counts only, never raises)
        import alarm_ring_lateness
        alarm_ring_lateness.changed(event, alarm)
    except Exception:  # noqa: BLE001
        pass
    for hook in list(HOOKS):
        try:
            await asyncio.wait_for(hook(event, alarm), HOOK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - includes a hook that hangs: the transition is already committed
            logger.warning("alarm hook failed on %s (%s)", event, type(exc).__name__)


class AlarmError(Exception):
    """A refusal the caller can show: ``status`` is the HTTP code, ``reason`` is safe to speak or display."""

    def __init__(self, reason: str, status: int = 400):
        super().__init__(reason)
        self.reason, self.status = reason, status


def enabled() -> bool:
    from typed_env import env_str

    return env_str("ZOE_ALARMS", "off").strip().lower() == "on"  # literal on purpose: tools/audit/flag_inventory.py greps it


# ── schedule maths ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def normalise_time(value: Any) -> str:
    """``HH:MM`` (24 h) or raise. The panel and the voice grammar both hand over 24-hour wall time."""
    s = str(value or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        s = f"{int(m.group(1)):02d}:{m.group(2)}"
    if not _TIME_RE.match(s):
        raise AlarmError("That is not a time I can use.")
    return s


def normalise_repeat(value: Any) -> str:
    """once | daily | weekdays | weekends | days:<ISO weekday digits, comma separated, ascending> (Monday = 1)."""
    s = str(value or "once").strip().lower()
    if s in ("once", "daily", "weekdays", "weekends"):
        return s
    if s.startswith("days:"):
        raw = s[5:].replace(" ", "").split(",")
        try:
            days = sorted({_DAYS.get(p, None) or int(p) for p in raw if p})
        except ValueError:
            days = []
        if days and all(1 <= d <= 7 for d in days):
            return "days:" + ",".join(str(d) for d in days) if len(days) < 7 else "daily"
    raise AlarmError("That is not a repeat I can use.")


def repeat_days(rule: str) -> frozenset[int]:
    if rule == "daily":
        return frozenset(range(1, 8))
    if rule == "weekdays":
        return frozenset(range(1, 6))
    if rule == "weekends":
        return frozenset((6, 7))
    if rule.startswith("days:"):
        return frozenset(int(p) for p in rule[5:].split(",") if p)
    return frozenset()


def _at(d: date, hhmm: str) -> float:
    h, m = int(hhmm[:2]), int(hhmm[3:])
    return datetime(d.year, d.month, d.day, h, m, tzinfo=zoe_timezone()).timestamp()


def next_occurrence(hhmm: str, rule: str, once_date: Optional[str], after: float,
                    overrides: Optional[dict] = None) -> Optional[float]:
    """The first firing time strictly after ``after`` (epoch seconds), or None (a one-off already in the past).

    ``overrides`` (a repeating alarm's ``{"YYYY-MM-DD": (action, hhmm)}``, see ``alarm_overrides``): that day rings at the shifted
    time (``shift``) or not at all (``skip``); every other day keeps the rule."""
    if rule == "once":
        if not once_date:
            return None
        t = _at(date.fromisoformat(once_date), hhmm)
        return t if t > after else None
    days = repeat_days(rule)
    ovs = overrides or {}
    start = datetime.fromtimestamp(after, zoe_timezone()).date()
    for i in range(9 + 7 * len(ovs)):  # a week plus the turn of the day always contains the next hit; each skipped day may cost a week
        d = start + timedelta(days=i)
        if d.isoweekday() not in days:
            continue
        ov = ovs.get(d.isoformat())
        if ov and ov[0] == "skip":
            continue
        t = _at(d, ov[1] if ov and ov[0] == "shift" and ov[1] else hhmm)
        if t > after:
            return t
    return None


def next_once_date(hhmm: str, now: float) -> str:
    """"Wake me at 7" with no date: today if 7:00 is still ahead in the household's day, else tomorrow."""
    today = datetime.fromtimestamp(now, zoe_timezone()).date()
    return (today if _at(today, hhmm) > now else today + timedelta(days=1)).isoformat()


def household_tz_name() -> str:
    """The IANA name of the household zone (sent to the panel so its dates are the household's); "" if the zone has none."""
    return str(getattr(zoe_timezone(), "key", "") or "")


def clock_phrase(hhmm: str) -> str:
    h, m = int(hhmm[:2]), int(hhmm[3:])
    return f"{h % 12 or 12}:{m:02d} {'am' if h < 12 else 'pm'}"


def when_phrase(ts: float, now: Optional[float] = None) -> str:
    """"7:00 am today" / "7:00 am tomorrow" / "7:00 am on Friday" in the household timezone."""
    tz = zoe_timezone()
    dt = datetime.fromtimestamp(ts, tz)
    today = datetime.fromtimestamp(time.time() if now is None else now, tz).date()
    clock = clock_phrase(dt.strftime("%H:%M"))
    if dt.date() == today:
        return f"{clock} today"
    if dt.date() == today + timedelta(days=1):
        return f"{clock} tomorrow"
    return f"{clock} on {dt.strftime('%A')}"


def repeat_phrase(rule: str) -> str:
    if rule == "once":
        return ""
    if rule in ("daily", "weekdays", "weekends"):
        return {"daily": "every day", "weekdays": "on weekdays", "weekends": "on weekends"}[rule]
    names = {1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}
    return "on " + ", ".join(names[d] for d in sorted(repeat_days(rule)))


# ── who may do what ──────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Viewer:
    user_id: str  # a member id, or "" for the panel principal
    panel: bool = False  # the wall panel / a guest at it (household rules)
    # The Zoe OS alarms door (below): the erase stamps as they were when this viewer was MADE. A viewer is made first thing in a
    # request, before anything is read, and the alarm it then acts on (and so its owner) is read by the caller: the stamps an ask
    # carries must not be newer than that read. None unless the alarms / timers door is on (a flag read, nothing copied).
    stamps_at: Optional[dict] = field(default_factory=lambda: kernel_door.stamps_now("alarms", "timers"), compare=False, repr=False)

    @property
    def owner_id(self) -> str:
        """Who a NEW alarm belongs to: the member, or the household when the panel (a guest) sets it."""
        return HOUSEHOLD if self.panel or not self.user_id else self.user_id


def can_see(alarm: dict, v: Viewer) -> bool:
    return alarm["user_id"] == HOUSEHOLD or alarm["user_id"] == v.user_id or v.panel


def can_edit(alarm: dict, v: Viewer) -> bool:
    if alarm["user_id"] == HOUSEHOLD:
        return bool(v.panel or v.user_id)
    return bool(v.user_id) and alarm["user_id"] == v.user_id and not v.panel


def can_silence(alarm: dict, v: Viewer) -> bool:
    """Snooze / turn off a RINGING alarm: its owner, anyone for a household alarm, and the panel for any (the person in the room)."""
    return v.panel or can_edit(alarm, v)


def present(alarm: dict, v: Viewer, now: Optional[float] = None) -> dict:
    """The API shape for one viewer: personal alarms are masked for the panel (time and state only, no label/sound/owner)."""
    out = {k: alarm[k] for k in ("id", "label", "time_hhmm", "repeat_rule", "once_date", "sound_kind", "sound_id", "sound_name",
                                 "snooze_minutes", "ramp_seconds", "enabled", "next_fire_at", "state", "snooze_until",
                                 "snooze_count")}
    out["enabled"] = bool(out["enabled"])
    out["household"] = alarm["user_id"] == HOUSEHOLD
    out["mine"] = alarm["user_id"] == v.user_id
    out["editable"] = can_edit(alarm, v)
    out["repeat_phrase"] = repeat_phrase(alarm["repeat_rule"])
    out["when"] = when_phrase(alarm["next_fire_at"], now) if alarm["next_fire_at"] and alarm["enabled"] else ""
    today = datetime.fromtimestamp(time.time() if now is None else now, zoe_timezone()).date().isoformat()
    out["overrides"] = [{"date": d, "action": a, "time_hhmm": h or ""} for d, (a, h) in sorted((alarm.get("overrides") or {}).items())
                        if d >= today]
    if v.panel and alarm["user_id"] != HOUSEHOLD:
        out.update(label="", sound_kind="tone", sound_id="", sound_name="", masked=True)
    return out


# ── The Zoe OS alarms door (ZOE_OS_ALARMS=kernel; docs/knowledge/zoe-os-alarms-door.md) ────────────────────────────────────────────
# The kernel decides and records (ids only); the rows stay here. ``actor`` on each writer below is WHO is doing it (a ``Viewer``);
# the alarm's owner is who it is FOR (``HOUSEHOLD`` = the house: told as "household", with no owner, because the marker is not a
# person). With the flag at any other value: one flag read, no kernel call, no extra statement, every write exactly what it was.
#
#   ASKED FIRST  create, edit (also a day's override and its undo), delete: ``_gate`` before the write, the outcome reported after
#                it. A kernel refusal raises ``AlarmRefused``: FINAL, nothing written. Kernel down or slow: the change proceeds.
#   TOLD AFTER   snooze and dismiss: SILENCING A RINGING ALARM IS NEVER HELD UP. The write is made first, exactly as before, and
#                the kernel is told afterwards on the door's own thread (``_note`` -> ``os_shadow.record_door``: it never blocks,
#                never raises, never refuses). Whatever the kernel says or however long it takes, the alarm is already quiet.
#   NOT A PERSON the ring engine (``tick``) acts for nobody: it asks nothing and records nothing.
class AlarmRefused(kernel_door.Refused):
    """The kernel refused this alarm change. FINAL: nothing was written. ``reason`` is a closed code; ``line()`` the plain sentence."""

    area = "alarms"
    lines = {
        "not_owner": "That alarm is someone else's, so I can't change it.",
        "unknown_person": "I don't know who is asking, so I can't change that alarm.",
    }
    fallback = "I'm not allowed to change that alarm."


def _door_ids(actor: "Viewer", owner: str) -> dict:
    """The ask's ids: the acting member (or the shared panel), and who the alarm is for (nobody, for a household alarm)."""
    panel = bool(actor.panel or not actor.user_id)
    return {"user_id": "" if panel else actor.user_id, "panel": panel, "owner": None if owner == HOUSEHOLD else owner,
            "household": owner == HOUSEHOLD,
            "stamps_at": actor.stamps_at if actor.stamps_at is not None else kernel_door.held_or_now()}


async def _gate(verb: str, actor: Optional["Viewer"], alarm_id: str, owner: str) -> Optional[kernel_door.Decision]:
    """The ask at the door. None with the flag off (ONE flag read). Raises ``AlarmRefused`` on a kernel refusal."""
    if not os_shadow.area_on("alarms"):
        return None
    if actor is None:
        os_shadow.door_unchecked(verb, "no_actor", "alarms")
        return None
    decision, reason, ask, stamps = await os_shadow.ask_door("alarms", verb, target=alarm_id, **_door_ids(actor, owner))
    if decision == "refuse":
        raise AlarmRefused(reason)
    return kernel_door.Decision(decision, reason, ask, stamps=stamps, area="alarms")


def _note(verb: str, actor: Optional["Viewer"], alarm: dict) -> None:
    """Tell the kernel a ringing alarm was silenced, or an alarm turned off (already done). Never blocks, never raises. Flag
    off: one flag read."""
    if not os_shadow.area_on("alarms"):
        return
    if actor is None:
        os_shadow.door_unchecked(verb, "no_actor", "alarms")
        return
    os_shadow.record_door("alarms", verb, target=alarm["id"], **_door_ids(actor, alarm["user_id"]))


# ── storage ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _atomic(db: Any):
    """ONE transaction around a row change and its event record (asyncpg ``conn.transaction()``; ``AsyncpgCompat.commit`` is a no-op, so
    without this a failed ``log_event`` leaves the change committed). A connection without transactions (the sqlite test double)
    runs the statements as they come."""
    tx = getattr(db, "transaction", None)
    return tx() if callable(tx) else contextlib.nullcontext()


def _row(r: Any) -> dict:
    return dict(zip(COLS, tuple(r)))


async def _rowcount(db: Any, sql: str, args: tuple) -> int:
    async with db.execute(sql, args) as cur:
        return int(getattr(cur, "rowcount", 0) or 0)


async def log_event(db: Any, alarm_id: str, event: str, detail: str = "", *, now: Optional[float] = None) -> None:
    await db.execute("INSERT INTO alarm_events (id, alarm_id, ts, event, detail) VALUES (?, ?, ?, ?, ?)",
                     (uuid.uuid4().hex, alarm_id, time.time() if now is None else now, event, detail[:200]))


async def get_alarm(db: Any, alarm_id: str) -> Optional[dict]:
    async with db.execute(f"{_SELECT} WHERE id = ?", (alarm_id,)) as cur:
        r = await cur.fetchone()
    return _row(r) if r else None


async def overrides_of(db: Any, alarm_ids: list[str]) -> dict[str, dict[str, tuple[str, Optional[str]]]]:
    """``{alarm_id: {"YYYY-MM-DD": (action, hhmm)}}`` for the given alarms. A store without the table yet (migration 0070 not run)
    has no overrides: every alarm keeps its plain rule."""
    ids = [a for a in alarm_ids if a]
    if not ids:
        return {}
    out: dict[str, dict[str, tuple[str, Optional[str]]]] = {}
    try:
        async with db.execute(f"SELECT alarm_id, on_date, action, time_hhmm FROM alarm_overrides WHERE alarm_id IN ({', '.join('?' * len(ids))})",
                              tuple(ids)) as cur:
            for r in await cur.fetchall():
                out.setdefault(r[0], {})[r[1]] = (r[2], r[3])
    except Exception as exc:  # noqa: BLE001
        if any(m in str(exc) for m in ("does not exist", "no such table")):
            return {}
        raise
    return out


async def list_alarms(db: Any, v: Viewer) -> list[dict]:
    if v.panel:
        sql, args = f"{_SELECT} ORDER BY time_hhmm, created_at", ()
    else:
        sql, args = f"{_SELECT} WHERE user_id IN (?, ?) ORDER BY time_hhmm, created_at", (v.user_id, HOUSEHOLD)
    async with db.execute(sql, args) as cur:
        rows = [_row(r) for r in await cur.fetchall()]
    ovs = await overrides_of(db, [a["id"] for a in rows if a["repeat_rule"] != "once"])
    for a in rows:
        a["overrides"] = ovs.get(a["id"], {})
    return rows


def _clean_label(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:LABEL_MAX]


def _clean_sound(kind: Any, sound_id: Any, name: Any) -> tuple[str, str, str]:
    kind = str(kind or "tone").strip().lower()
    if kind not in SOUND_KINDS:
        raise AlarmError("That is not a sound I can use.")
    sid = str(sound_id or "").strip()
    if kind == "tone":
        sid = sid or DEFAULT_TONE
        if sid not in TONES:
            raise AlarmError("I don't have that tone.")
        return kind, sid, TONES[sid]
    if not sid or len(sid) > MUSIC_ID_MAX:
        raise AlarmError("Pick the music to wake to.")
    return kind, sid, _clean_label(name) or sid[:LABEL_MAX]


def _clamp(value: Any, lo_hi: tuple[int, int], default: int, what: str) -> int:
    if value is None:
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise AlarmError(f"That is not a valid {what}.") from None
    if not lo_hi[0] <= n <= lo_hi[1]:
        raise AlarmError(f"The {what} must be between {lo_hi[0]} and {lo_hi[1]}.")
    return n


def _schedule(hhmm: str, rule: str, once_date: Optional[str], now: float,
              overrides: Optional[dict] = None) -> tuple[Optional[str], Optional[float]]:
    """(once_date to store, next_fire_at). A one-off with no date takes the next occurrence of the time; a one-off in the past is refused."""
    if rule == "once":
        if once_date:
            try:
                date.fromisoformat(str(once_date))
            except ValueError:
                raise AlarmError("That is not a date I can use.") from None
        else:
            once_date = next_once_date(hhmm, now)
        nxt = next_occurrence(hhmm, rule, once_date, now)
        if nxt is None:
            raise AlarmError("That time has already passed.")
        return str(once_date), nxt
    return None, next_occurrence(hhmm, rule, None, now, overrides)


async def create_alarm(db: Any, owner: str, *, time_hhmm: Any, repeat: Any = "once", once_date: Optional[str] = None, label: Any = "",
                       sound_kind: Any = "tone", sound_id: Any = "", sound_name: Any = "", snooze_minutes: Any = None,
                       ramp_seconds: Any = None, now: Optional[float] = None, actor: Optional[Viewer] = None) -> dict:
    now = time.time() if now is None else now
    hhmm, rule = normalise_time(time_hhmm), normalise_repeat(repeat)
    kind, sid, sname = _clean_sound(sound_kind, sound_id, sound_name)
    snooze = _clamp(snooze_minutes, SNOOZE_RANGE, DEFAULT_SNOOZE_MIN, "snooze length")
    ramp = _clamp(ramp_seconds, RAMP_RANGE, DEFAULT_RAMP_S, "volume ramp")
    stored_date, nxt = _schedule(hhmm, rule, once_date, now)
    async with db.execute("SELECT COUNT(*) FROM alarms WHERE user_id = ?", (owner,)) as cur:
        if int((await cur.fetchone())[0]) >= MAX_ALARMS_PER_OWNER:
            raise AlarmError("That is the most alarms I can keep.", 409)
    aid = uuid.uuid4().hex[:12]
    asked = await _gate("alarm.create", actor, aid, owner)
    async with kernel_door.reported(asked), _atomic(db):
        await db.execute(
            "INSERT INTO alarms (id, user_id, label, time_hhmm, repeat_rule, once_date, sound_kind, sound_id, sound_name, snooze_minutes,"
            " ramp_seconds, enabled, next_fire_at, state, snooze_count, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'idle', 0, ?, ?)",
            (aid, owner, _clean_label(label), hhmm, rule, stored_date, kind, sid, sname, snooze, ramp, nxt, now, now))
        await log_event(db, aid, "created", f"{hhmm} {rule}", now=now)
    await db.commit()
    # Zoe OS shadow: after the commit, never raises. ``dated``: a one-off for a date that is not the time's next occurrence - the kernel's
    # alarm carries a time of day only, so it is counted "not expressible" instead of matching a kernel alarm on another day.
    os_shadow.note_alarm_create(owner, source="service", time_hhmm=hhmm, repeat=rule,
                                dated=lambda: rule == "once" and stored_date != next_once_date(hhmm, now))   # lazy: flag off = not computed
    return await get_alarm(db, aid)  # type: ignore[return-value]


_EDITABLE = ("time_hhmm", "repeat", "once_date", "label", "sound_kind", "sound_id", "sound_name", "snooze_minutes", "ramp_seconds", "enabled")


async def update_alarm(db: Any, alarm: dict, changes: dict, *, now: Optional[float] = None, actor: Optional[Viewer] = None) -> dict:
    """Apply an edit and reschedule. Editing or re-enabling always lands on idle with a fresh ``next_fire_at``: a ring in progress
    is stopped by it (turning an alarm off while it rings must silence it)."""
    now = time.time() if now is None else now
    ch = {k: v for k, v in (changes or {}).items() if k in _EDITABLE}
    hhmm = normalise_time(ch["time_hhmm"]) if "time_hhmm" in ch else alarm["time_hhmm"]
    rule = normalise_repeat(ch["repeat"]) if "repeat" in ch else alarm["repeat_rule"]
    once_date = ch.get("once_date", alarm["once_date"]) if rule == "once" else None
    if rule == "once" and ("time_hhmm" in ch or "repeat" in ch) and "once_date" not in ch:
        once_date = None  # a changed time re-picks "the next one"; keeping the old date could land in the past
    kind, sid, sname = alarm["sound_kind"], alarm["sound_id"], alarm["sound_name"]
    if any(k in ch for k in ("sound_kind", "sound_id", "sound_name")):
        kind, sid, sname = _clean_sound(ch.get("sound_kind", kind), ch.get("sound_id", sid if "sound_kind" not in ch else ""),
                                        ch.get("sound_name", sname if "sound_kind" not in ch else ""))
    snooze = _clamp(ch.get("snooze_minutes"), SNOOZE_RANGE, alarm["snooze_minutes"], "snooze length")
    ramp = _clamp(ch.get("ramp_seconds"), RAMP_RANGE, alarm["ramp_seconds"], "volume ramp")
    label = _clean_label(ch["label"]) if "label" in ch else alarm["label"]
    on = bool(ch["enabled"]) if "enabled" in ch else bool(alarm["enabled"])
    was_sounding = alarm.get("state") in ("ringing", "snoozed")
    # Does this edit change anything beyond stopping a ring? (Values, not keys: a form that re-sends the row unchanged changes
    # nothing.) Turning an alarm off, a new label, time, rule, day, sound, snooze or ramp: each is an ordinary edit.
    ordinary = (label != alarm["label"] or hhmm != alarm["time_hhmm"] or rule != alarm["repeat_rule"] or on != bool(alarm["enabled"])
                or (kind, sid, sname) != (alarm["sound_kind"], alarm["sound_id"], alarm["sound_name"])
                or snooze != alarm["snooze_minutes"] or ramp != alarm["ramp_seconds"]
                or ("once_date" in ch and ch["once_date"] != alarm["once_date"]))
    if on and rule == "once" and once_date and "once_date" not in ch and next_occurrence(hhmm, rule, once_date, now) is None:
        once_date = None  # a spent one-off turned back on rings at the NEXT such time, not on its (past) old date
    # A day's exception belongs to the rule it was made for: a changed rule (or a one-off) drops them; otherwise they stay in force.
    ovs = (await overrides_of(db, [alarm["id"]])).get(alarm["id"], {})
    drop_overrides = bool(ovs) and (rule != alarm["repeat_rule"] or rule == "once")
    if drop_overrides:
        ovs = {}
    stored_date, nxt = (alarm["once_date"], None)
    if on:
        stored_date, nxt = _schedule(hhmm, rule, once_date, now, ovs)
    elif rule == "once" and "once_date" in ch:
        try:  # a disabled one-off still keeps an explicitly supplied date (validated here; checked against the clock when turned on)
            stored_date = date.fromisoformat(str(ch["once_date"])).isoformat()
        except ValueError:
            raise AlarmError("That is not a date I can use.") from None
    if was_sounding and ordinary and os_shadow.area_on("alarms"):
        # ONLY THE SILENCING PART of an edit skips the ask. Made first and told afterwards: the ring stops (an edit with no change
        # of its own lands the alarm idle). Then the rest of the edit, on the now idle row, is an ordinary edit: it asks first and
        # a refusal is final for it. (Flag off: one edit, as on main.) The split sits BELOW zoe-data's own checks of the edit
        # (above): a request those refuse writes nothing and the alarm keeps ringing, as on main. An alarm deleted between the
        # two halves is main's 409, never a ``None`` row.
        #
        # THE VERSION GUARD HOLDS ACROSS THE TWO HALVES. The silencing write stamps the row with ``now``; the silencing half then
        # awaits (its broadcast) before it returns, and another request can edit the alarm in that gap. The rest of THIS edit
        # was worked out against the alarm as it rang, so it is made only on the row the silencing write left: any other version
        # is main's 409, never a silent overwrite of the edit that got in between. The second half takes a later clock reading
        # than the first, so ``updated_at`` only ever moves forward.
        await update_alarm(db, alarm, {}, now=now, actor=actor)
        fresh = await get_alarm(db, alarm["id"])
        if fresh is None or fresh["updated_at"] != now:
            raise AlarmError("That alarm just changed. Try again.", 409)
        return await update_alarm(db, fresh, changes, now=max(time.time(), now + 0.001), actor=actor)
    # An edit that only SILENCES is never held up by the kernel: every edit lands the alarm idle, so one made while it rings or is
    # snoozed stops it. That is made first and told afterwards, as snooze and dismiss are (``_note``); the kernel can neither delay
    # nor refuse it. Every other edit asks first, turning an idle alarm off included, and a refusal is final.
    silences = was_sounding and not ordinary
    # The write is guarded by the version the edit was computed from (``updated_at``): a concurrent disable / dismiss / ring that
    # landed in between changes it, and this edit then refuses instead of writing back its stale copy of every column.
    asked = None if silences else await _gate("alarm.edit", actor, alarm["id"], alarm["user_id"])
    async with kernel_door.reported(asked):       # a write that raises, or that lost its race, is reported ``failed``
        async with _atomic(db):
            won = await _rowcount(
                db, "UPDATE alarms SET label = ?, time_hhmm = ?, repeat_rule = ?, once_date = ?, sound_kind = ?, sound_id = ?, sound_name = ?,"
                " snooze_minutes = ?, ramp_seconds = ?, enabled = ?, next_fire_at = ?, state = 'idle', ring_started_at = NULL,"
                " snooze_until = NULL, snooze_count = 0, updated_at = ? WHERE id = ? AND updated_at = ?",
                (label, hhmm, rule, stored_date, kind, sid, sname, snooze, ramp, 1 if on else 0, nxt, now, alarm["id"], alarm["updated_at"]))
            if won:
                if drop_overrides:
                    await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ?", (alarm["id"],))
                await log_event(db, alarm["id"], "updated", "on" if on else "off", now=now)
        if not won:
            raise AlarmError("That alarm just changed. Try again.", 409)
    await db.commit()
    if silences:
        _note("alarm.stop", actor, alarm)     # AFTER the write: told, never asked first
    await _emit("updated", alarm)
    return await get_alarm(db, alarm["id"])  # type: ignore[return-value]


async def delete_alarm(db: Any, alarm_id: str, *, actor: Optional[Viewer] = None, alarm: Optional[dict] = None) -> bool:
    """``alarm``: the row the caller already holds (it names who the alarm is for). Without it the door reads the row itself,
    with the flag on only; a database fault in that read raises (it never skips the kernel)."""
    asked = None
    if os_shadow.area_on("alarms"):
        if alarm is None and actor is not None:
            alarm = await get_alarm(db, alarm_id)
        if alarm is None:
            os_shadow.door_unchecked("alarm.delete", "no_actor" if actor is None else "no_row", "alarms")
        else:
            asked = await _gate("alarm.delete", actor, alarm_id, alarm["user_id"])
    async with kernel_door.reported(asked), _atomic(db):
        n = await _rowcount(db, "DELETE FROM alarms WHERE id = ?", (alarm_id,))
        if n:
            await db.execute("DELETE FROM alarm_events WHERE alarm_id = ?", (alarm_id,))
            await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ?", (alarm_id,))
    await db.commit()
    if n:
        await _emit("deleted", {"id": alarm_id})
    return n > 0


async def forget_user(user_id: str) -> int:
    """Erase every alarm (and its event log) a member owns - the right-to-be-forgotten path (``MemoryService.delete_user``). A label is
    the member's words ("take my medication"), so this is fail-closed: a store error raises. A missing table (migration not yet run)
    is nothing to erase. Household alarms belong to nobody and stay."""
    uid = (user_id or "").strip()
    if not uid or uid == HOUSEHOLD:
        return 0
    from db_pool import get_db_ctx

    try:
        async with get_db_ctx() as db:
            async with db.execute("SELECT id FROM alarms WHERE user_id = ?", (uid,)) as cur:
                ids = [r[0] for r in await cur.fetchall()]
            for aid in ids:
                await db.execute("DELETE FROM alarm_events WHERE alarm_id = ?", (aid,))
                await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ?", (aid,))  # a day's exception is the member's too
            await db.execute("DELETE FROM alarms WHERE user_id = ?", (uid,))
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        from db_pool import pool_ever_initialised

        # No table yet (migration not run) is nothing to erase. "Not initialised" is the same only for a process that never HAD a pool
        # (tests); a pool that was built and is now gone means the erasure did not happen, so it raises for the caller to retry.
        if any(m in str(exc) for m in ("does not exist", "no such table")) or ("not initialised" in str(exc) and not pool_ever_initialised()):
            return 0
        raise
    for aid in ids:
        await _emit("deleted", {"id": aid})  # music must not keep playing for an alarm that no longer exists
    return len(ids)


# ── one day's exception to a repeating alarm ("an hour earlier next Friday") ────────────────────────────────────────────────────

OVERRIDE_HORIZON_DAYS = 366


def rings_on(alarm: dict, d: date) -> bool:
    """Would this alarm ring on local date ``d`` by its rule (ignoring overrides)? A one-off: on its own date only."""
    if alarm["repeat_rule"] == "once":
        return alarm.get("once_date") == d.isoformat()
    return d.isoweekday() in repeat_days(alarm["repeat_rule"])


def day_time(alarm: dict, d: date) -> str:
    """The HH:MM this alarm rings at on ``d``: an override's shifted time, else its own."""
    ov = (alarm.get("overrides") or {}).get(d.isoformat())
    return ov[1] if ov and ov[0] == "shift" and ov[1] else alarm["time_hhmm"]


def fired_on(alarm: dict, d: date) -> bool:
    """Has this alarm already rung on local date ``d`` (``last_fired_at`` falls on it)? A day rings at most once."""
    lf = alarm.get("last_fired_at")
    return bool(lf) and datetime.fromtimestamp(lf, zoe_timezone()).date() == d


def effective_time(alarm: dict, d: date) -> Optional[str]:
    """The HH:MM this alarm will actually ring at on ``d`` (rule + that day's override), or None: not a ring day, skipped, or already rung."""
    if not rings_on(alarm, d) or fired_on(alarm, d):
        return None
    ov = (alarm.get("overrides") or {}).get(d.isoformat())
    if ov and ov[0] == "skip":
        return None
    return day_time(alarm, d)


def _not_before(alarm: dict, now: float) -> float:
    """Reschedule from here: never back into a day that has already rung (a moved day must not ring twice)."""
    lf = alarm.get("last_fired_at")
    if not lf:
        return now
    fired_day = datetime.fromtimestamp(lf, zoe_timezone()).date()
    return max(now, _at(fired_day, "23:59") + 59)


async def _reschedule(db: Any, alarm: dict, ovs: dict, now: float, write, actor: Optional[Viewer] = None) -> dict:
    """Run ``write`` (the override row change) and move ``next_fire_at`` with it, in one transaction guarded by the alarm's version."""
    nxt = (next_occurrence(alarm["time_hhmm"], alarm["repeat_rule"], None, _not_before(alarm, now), ovs) if alarm["enabled"]
           else alarm["next_fire_at"])
    asked = await _gate("alarm.edit", actor, alarm["id"], alarm["user_id"])      # a day's change is an edit of the alarm
    async with kernel_door.reported(asked):
        async with _atomic(db):
            won = await _rowcount(db, "UPDATE alarms SET next_fire_at = ?, updated_at = ? WHERE id = ? AND updated_at = ?",
                                  (nxt, now, alarm["id"], alarm["updated_at"]))
            if won:
                await write()
        if not won:
            raise AlarmError("That alarm just changed. Try again.", 409)
    await db.commit()
    a = await get_alarm(db, alarm["id"]) or alarm
    a["overrides"] = ovs
    return a


async def set_override(db: Any, alarm: dict, on_date: Any, *, time_hhmm: Any = None, skip: bool = False,
                       now: Optional[float] = None, actor: Optional[Viewer] = None) -> dict:
    """Ring a repeating alarm at ``time_hhmm`` on ``on_date`` only (or not at all, ``skip``). Refused for a one-off (change the alarm
    itself), an alarm that is off, a day it does not ring, a day more than a year out, or a time already gone."""
    now = time.time() if now is None else now
    if alarm["repeat_rule"] == "once":
        raise AlarmError("That alarm only rings once. Change its time instead.")
    if not alarm["enabled"]:
        raise AlarmError("That alarm is off.")
    try:
        d = date.fromisoformat(str(on_date))
    except ValueError:
        raise AlarmError("That is not a date I can use.") from None
    today = datetime.fromtimestamp(now, zoe_timezone()).date()
    if not today <= d <= today + timedelta(days=OVERRIDE_HORIZON_DAYS):
        raise AlarmError("That day is too far away." if d > today else "That day has already gone.")
    if not rings_on(alarm, d):
        raise AlarmError("That alarm doesn't ring on that day.")
    ovs = dict((await overrides_of(db, [alarm["id"]])).get(alarm["id"], {}))
    # That day's ring has already happened (it fired, or its EFFECTIVE time - an existing override's, else the rule's - has gone):
    # there is nothing left to move, and moving it again could ring the day twice.
    if fired_on(alarm, d) or _at(d, day_time({**alarm, "overrides": ovs}, d)) <= now:
        raise AlarmError("That alarm has already gone off that day.")
    hhmm = None if skip else normalise_time(time_hhmm)
    if hhmm is not None and _at(d, hhmm) <= now:
        raise AlarmError("That time has already passed.")
    key = d.isoformat()
    ovs[key] = ("skip", None) if skip else ("shift", hhmm)

    async def write():
        await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ? AND on_date = ?", (alarm["id"], key))
        await db.execute("INSERT INTO alarm_overrides (alarm_id, on_date, action, time_hhmm, created_at) VALUES (?, ?, ?, ?, ?)",
                         (alarm["id"], key, ovs[key][0], hhmm, now))
        await log_event(db, alarm["id"], "override", f"{key} {'skip' if skip else hhmm}", now=now)

    return await _reschedule(db, alarm, ovs, now, write, actor)


async def clear_override(db: Any, alarm: dict, on_date: Any, *, now: Optional[float] = None,
                         actor: Optional[Viewer] = None) -> Optional[dict]:
    """Put ``on_date`` back to the alarm's own time. None when there was no override for that day."""
    now = time.time() if now is None else now
    key = str(on_date)
    ovs = dict((await overrides_of(db, [alarm["id"]])).get(alarm["id"], {}))
    if key not in ovs:
        return None
    del ovs[key]

    async def write():
        await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ? AND on_date = ?", (alarm["id"], key))
        await log_event(db, alarm["id"], "override_cleared", key, now=now)

    return await _reschedule(db, alarm, ovs, now, write, actor)


# ── ring lifecycle ───────────────────────────────────────────────────────────────────────────────────────────────────────────


async def ringing(db: Any) -> list[dict]:
    async with db.execute(f"{_SELECT} WHERE state = 'ringing' ORDER BY ring_started_at") as cur:
        return [_row(r) for r in await cur.fetchall()]


async def active(db: Any) -> list[dict]:
    """Ringing OR snoozed: the occurrences a spoken "turn off" can end (a snoozed one-off is otherwise unreachable)."""
    async with db.execute(f"{_SELECT} WHERE state IN ('ringing', 'snoozed') ORDER BY ring_started_at") as cur:
        return [_row(r) for r in await cur.fetchall()]


async def snooze(db: Any, alarm: dict, *, minutes: Optional[int] = None, now: Optional[float] = None,
                 actor: Optional[Viewer] = None) -> dict:
    """Ringing -> snoozed for the alarm's own snooze minutes. Refused when it is not ringing or the snooze budget is spent."""
    now = time.time() if now is None else now
    if alarm["state"] != "ringing":
        raise AlarmError("That alarm is not ringing.", 409)
    if alarm["snooze_count"] >= MAX_SNOOZES:
        raise AlarmError("That alarm has been snoozed as much as it can be.", 409)
    mins = minutes if minutes and SNOOZE_RANGE[0] <= minutes <= SNOOZE_RANGE[1] else alarm["snooze_minutes"]
    until = now + mins * 60
    async with _atomic(db):
        won = await _rowcount(db, "UPDATE alarms SET state = 'snoozed', snooze_until = ?, snooze_count = snooze_count + 1, ring_started_at = NULL,"
                                   " updated_at = ? WHERE id = ? AND state = 'ringing'", (until, now, alarm["id"]))
        if won:
            await log_event(db, alarm["id"], "snoozed", f"{mins}m", now=now)
    await db.commit()
    if not won:  # the ring engine auto-stopped (or a dismiss landed) between the caller's read and this write
        raise AlarmError("That alarm is not ringing.", 409)
    _note("alarm.snooze", actor, alarm)       # AFTER the alarm is quiet: the kernel is told, it is never asked first
    await _emit("snoozed", alarm)
    return await get_alarm(db, alarm["id"]) or alarm


async def dismiss(db: Any, alarm: dict, *, now: Optional[float] = None, actor: Optional[Viewer] = None) -> dict:
    """Ringing or snoozed -> idle (the next occurrence stays scheduled; a one-off is already off). Idle alarms are left alone."""
    now = time.time() if now is None else now
    async with _atomic(db):
        won = await _rowcount(db, "UPDATE alarms SET state = 'idle', ring_started_at = NULL, snooze_until = NULL, snooze_count = 0,"
                                   " updated_at = ? WHERE id = ? AND state IN ('ringing', 'snoozed')", (now, alarm["id"]))
        if won:
            await log_event(db, alarm["id"], "dismissed", "", now=now)
    await db.commit()
    if won:
        _note("alarm.stop", actor, alarm)     # AFTER the alarm is quiet: the kernel is told, it is never asked first
        await _emit("dismissed", alarm)
    return await get_alarm(db, alarm["id"]) or alarm


async def tick(db: Any, now: Optional[float] = None) -> list[tuple[str, dict]]:
    """Advance every alarm one step; returns ``[(event, alarm), ...]`` for what changed (``rang`` rows are what the sound layer plays).

    Every transition is an UPDATE guarded by the state it expects, so a lost race simply changes nothing."""
    now = time.time() if now is None else now
    out: list[tuple[str, dict]] = []

    async def fetch(where: str, args: tuple) -> list[dict]:
        async with db.execute(f"{_SELECT} WHERE {where}", args) as cur:
            return [_row(r) for r in await cur.fetchall()]

    for a in await fetch("state = 'ringing' AND ring_started_at <= ?", (now - RING_MAX_S,)):
        async with _atomic(db):
            won = await _rowcount(db, "UPDATE alarms SET state = 'idle', ring_started_at = NULL, snooze_count = 0, updated_at = ?"
                                       " WHERE id = ? AND state = 'ringing' AND ring_started_at = ?", (now, a["id"], a["ring_started_at"]))
            if won:
                await log_event(db, a["id"], "auto_stopped", f"no answer after {RING_MAX_S // 60} min", now=now)
        if won:
            out.append(("auto_stopped", a))
    for a in await fetch("state = 'snoozed' AND snooze_until <= ?", (now,)):
        if a["snooze_until"] < now - MISSED_GRACE_S:  # the snooze ran out while zoe-data was down: skip it like any missed occurrence
            async with _atomic(db):
                won = await _rowcount(db, "UPDATE alarms SET state = 'idle', ring_started_at = NULL, snooze_until = NULL, snooze_count = 0,"
                                           " updated_at = ? WHERE id = ? AND state = 'snoozed' AND snooze_until = ?",
                                      (now, a["id"], a["snooze_until"]))
                if won:
                    await log_event(db, a["id"], "missed", f"snooze ended {int(now - a['snooze_until'])}s ago, zoe-data was not running", now=now)
            if won:
                out.append(("missed", a))
            continue
        async with _atomic(db):
            won = await _rowcount(db, "UPDATE alarms SET state = 'ringing', ring_started_at = ?, snooze_until = NULL, updated_at = ?"
                                       " WHERE id = ? AND state = 'snoozed' AND snooze_until = ?", (now, now, a["id"], a["snooze_until"]))
            if won:
                await log_event(db, a["id"], "rang", "after snooze", now=now)
        if won:
            out.append(("rang", {**a, "state": "ringing", "ring_started_at": now}))
    due_rows = await fetch("enabled = 1 AND state = 'idle' AND next_fire_at <= ?", (now,))
    day_ovs = await overrides_of(db, [a["id"] for a in due_rows if a["repeat_rule"] != "once"]) if due_rows else {}
    for a in due_rows:
        due = a["next_fire_at"]
        ovs = day_ovs.get(a["id"], {})
        spent = [d for d in ovs if d <= datetime.fromtimestamp(due, zoe_timezone()).date().isoformat()]  # the day ringing now, and older
        if due < now - MISSED_GRACE_S:  # found late (zoe-data was down): skip this occurrence, schedule the next from NOW
            nxt = next_occurrence(a["time_hhmm"], a["repeat_rule"], a["once_date"], now, ovs)
            async with _atomic(db):
                won = await _rowcount(db, "UPDATE alarms SET next_fire_at = ?, enabled = ?, updated_at = ? WHERE id = ? AND state = 'idle'"
                                           " AND next_fire_at = ?", (nxt, 1 if nxt else 0, now, a["id"], due))
                if won:
                    for d in spent:
                        await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ? AND on_date = ?", (a["id"], d))
                    await log_event(db, a["id"], "missed", f"due {int(now - due)}s ago, zoe-data was not running", now=now)
            if won:
                out.append(("missed", a))
            continue
        nxt = next_occurrence(a["time_hhmm"], a["repeat_rule"], a["once_date"], due, ovs)  # after the occurrence that is ringing now
        async with _atomic(db):
            won = await _rowcount(db, "UPDATE alarms SET state = 'ringing', ring_started_at = ?, last_fired_at = ?, snooze_count = 0,"
                                       " next_fire_at = ?, enabled = ?, updated_at = ? WHERE id = ? AND state = 'idle' AND next_fire_at = ?",
                                  (now, now, nxt, 1 if nxt else 0, now, a["id"], due))
            if won:
                for d in spent:
                    await db.execute("DELETE FROM alarm_overrides WHERE alarm_id = ? AND on_date = ?", (a["id"], d))
                await log_event(db, a["id"], "rang", "late" if now - due > 5 else "", now=now)
        if won:
            out.append(("rang", {**a, "state": "ringing", "ring_started_at": now, "next_fire_at": nxt, "enabled": 1 if nxt else 0}))
    if out:
        await db.commit()
        for event, alarm in out:
            await _emit(event, alarm)
    return out


async def tick_once() -> list[tuple[str, dict]]:
    """One engine step on a pooled connection (the loop body; separate so a test can drive it)."""
    from db_pool import get_db_ctx

    async with get_db_ctx() as db:
        return await tick(db)


async def run_loop(interval_s: float = 1.0) -> None:
    """Background ring engine (started from the lifespan). Idles while the flag is off; never dies on one bad tick."""
    import asyncio

    while True:
        try:
            if enabled():
                for event, alarm in await tick_once():
                    logger.info("alarm %s %s (%s)", alarm["id"], event, "household" if alarm["user_id"] == HOUSEHOLD else "personal")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick retries
            logger.warning("alarm tick failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval_s)
