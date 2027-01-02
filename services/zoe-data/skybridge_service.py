"""Server-side resolver for Skybridge data cards."""

from __future__ import annotations

import memory_actor
import asyncio
import concurrent.futures
import contextvars
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import alarm_voice
import alarms
import command_shapes
import kernel_door
import os_shadow
import conversation_cues
import panel_principal
import write_receipts
import calendar_service
import calendar_when
from calendar_utils import row_to_event
from card_contract import CardContractError, validate_component
from card_service import card_service
from database import get_db_ctx
from list_service import ListRefused, create_list_record, note_item_left, refusal_line, remove_item_record, set_item_checked, stamps_now
from people_utils import row_to_person
from time_utils import today_for_zoe_tz
from typed_env import env_bool, env_str
from weather_speech import WeatherAsk, classify_weather_ask, speak_weather
import people_service

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkybridgeIntent:
    domain: str
    action: str
    range_label: str = ""
    start_date: date | None = None
    end_date: date | None = None
    query: str = ""
    list_type: str = ""
    list_type_explicit: bool = False  # the user NAMED a list type (``list_type`` is otherwise the "shopping" default)
    context: str = ""
    circle: str = ""
    item_text: str = ""
    list_name: str = ""
    target_time: str = ""
    end_time: str = ""  # calendar/create_event: the END of a spoken range ("from 9am to 6pm"), HH:MM; "" = no end said
    all_day: bool = False
    title: str = ""
    target_text: str = ""
    person_name: str = ""
    fact_text: str = ""
    relationship: str = ""  # people/create: "add {name} as my {relationship}"
    birthday: str = ""
    duration_seconds: int = 0
    start_seconds: int = 0  # timer/increase|decrease|pause|resume: "the 5 minute timer" = the timer SET for 300 s
    completed: bool | None = None
    entity_id: str = ""  # exact HA entity a smart_home TILE tap targets (never fuzzy)
    entity_ids: tuple[str, ...] = ()  # exact HA entities a smart_home FOLLOW-UP ("turn it back on") targets: what the last command controlled
    radio_mode: bool = False  # music/play: "play <x> radio" → MA endless station
    alarm: Any = None  # alarm/*: the parsed alarm_voice.AlarmCommand (docs/architecture/alarms.md)
    device_unverified: bool = False  # smart_home: the device NOUN is not one Zoe knows ("the kettle"): the resolver must find a real
    # device by that name or the turn is NOT hers (handled False -> the brain), never "I couldn't find ..."


@dataclass(frozen=True)
class ClimateIntent(SkybridgeIntent):
    """A climate setting (``_classify_climate_setting``): the SkybridgeIntent plus what is being set. Its own class, so every
    other intent keeps exactly main's fields (the same-as-main pins record an intent whole)."""
    degrees: float | None = None  # set_temperature: the temperature asked for
    setting: str = ""  # set_hvac_mode | set_fan_mode | set_preset_mode | set_swing_mode: the value asked for (Home Assistant's)
    delta: float | None = None  # set_temperature: a CHANGE ("two degrees cooler": -2.0) instead of ``degrees``
    temp_named: bool = False  # set_temperature: the words said "temperature" / "degrees" / "thermostat" outright


# ── Timers ───────────────────────────────────────────────────────────────────
# A REAL countdown timer (not the old speak-only stub). The store is the
# authoritative source for spoken "how long left" / "cancel" queries; the panel
# ticks and rings from the absolute expires_at so firing is immediate and
# survives a reload. The registry is snapshotted to a small JSON file on every
# change and reloaded on first use, so a zoe-data restart (several a day on this
# box) no longer drops a running timer. The panel does NOT keep its own copy: it
# learns timers only by polling ``GET /api/skybridge/timers``.

# The number vocabulary and the duration parser live in command_shapes (shared with
# intent_router, so the two matchers never disagree about a duration).
_WORD_NUMBERS = command_shapes.WORD_NUMBERS
_COMPOUND_WORD_NUMBERS = command_shapes.COMPOUND_WORD_NUMBERS

MAX_TIMER_SECONDS = 24 * 3600
# A finished timer stays listed to the PANEL ("ringing") until it is dismissed (cancel-by-id) or this long passes: the
# kiosk learns timers by polling every 15 s and every voice turn reloads its page, so a timer that ended between polls
# (or just after a reload) must still ring. Spoken queries ("how long left", "cancel") only ever see running timers.
TIMER_RING_GRACE_S = 90
# "Timer is done" in Zoe's own voice: a timer set by a voice turn from a panel's speaker daemon (a validated device token) remembers
# that panel; when it ends, ONE row of this trigger is queued for THAT panel's daemon (voice_announce, panel-scoped). The device
# token's panel is bound per request by ``bind_timer_panel`` (routers/voice_tts.py ``_require_voice_auth``); any other caller binds
# nothing, so its timers stay page-only.
TIMER_DONE_TRIGGER = "timer_done"
_timer_panel: contextvars.ContextVar[str] = contextvars.ContextVar("zoe_timer_panel", default="")


def bind_timer_panel(panel_id: Any) -> None:
    """Record, for this request, the device-token panel whose daemon would speak a timer this turn sets."""
    _timer_panel.set(str(panel_id or "").strip())


def _timer_store_path() -> Path:
    """Where running timers are snapshotted (``ZOE_TIMER_STORE``; default ``~/.zoe/timers.json``)."""
    raw = env_str("ZOE_TIMER_STORE", "")
    return Path(raw).expanduser() if raw else Path.home() / ".zoe" / "timers.json"


class _TimerStore:
    """Registry of active countdown timers, keyed by owner, snapshotted to disk so it survives a restart."""

    def __init__(self) -> None:
        self._by_owner: dict[str, list[dict[str, Any]]] = {}
        self._loaded = False
        # Disk writes (two fsyncs) run on ONE background worker, never on the event loop (services/zoe-data/AGENTS.md:
        # no blocking main-thread I/O): a slow disk must not stall unrelated requests or voice streams. One worker =
        # writes land in submission order, and every write is a full snapshot taken on the caller's thread, so the
        # last submitted state always wins.
        self._writer: "concurrent.futures.ThreadPoolExecutor | None" = None
        self._last_write: "concurrent.futures.Future[None] | None" = None
        self._rings: dict[str, asyncio.Task] = {}  # timer_id -> the task that announces it when it ends

    def _load(self) -> None:
        """Reload the snapshot ONCE per process, on first use (never at import). Expired timers are dropped."""
        if self._loaded:
            return
        try:
            raw = json.loads(_timer_store_path().read_text())
            now = time.time()
            by_owner = raw.get("by_owner") if isinstance(raw, dict) else None
            for owner, timers in (by_owner.items() if isinstance(by_owner, dict) else []):
                live = []
                for t in (timers if isinstance(timers, list) else []):
                    try:  # normalise: a wrongly-typed record is dropped here, never allowed to reach _prune()
                        t = dict(t)
                        t["expires_at"] = float(t["expires_at"])
                        t["duration_seconds"] = int(t["duration_seconds"])
                        t["set_seconds"] = int(t.get("set_seconds", t["duration_seconds"]))
                        t["created_at"] = float(t.get("created_at", now))
                        t["label"] = str(t.get("label") or "Timer")
                        t["timer_id"] = str(t["timer_id"])
                        t["panel_id"] = str(t.get("panel_id") or "")
                        t["announced"] = bool(t.get("announced"))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if t["expires_at"] > now - TIMER_RING_GRACE_S:
                        live.append(t)
                if live and not self._by_owner.get(str(owner)):
                    self._by_owner[str(owner)] = live
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001 - a corrupt snapshot must never break the voice path
            logger.warning("timer store: could not reload %s (%s)", _timer_store_path(), type(exc).__name__)
        self._loaded = True  # only once the registry is complete (zoe-data is one asyncio worker; no await in here)

    def _save(self) -> None:
        """Queue an atomic snapshot write. The JSON is built HERE (cheap, in memory, consistent with the registry at
        this instant); only the file I/O moves to the single background writer."""
        try:
            payload = json.dumps({"by_owner": self._by_owner})
        except Exception as exc:  # noqa: BLE001
            logger.warning("timer store: could not serialise (%s)", type(exc).__name__)
            return
        if self._writer is None:
            self._writer = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="timer-store")
        self._last_write = self._writer.submit(self._write_snapshot, _timer_store_path(), payload)

    def wait_saved(self, timeout: float = 5.0) -> None:
        """Block until the most recent queued snapshot has been written (tests, shutdown)."""
        fut = self._last_write
        if fut is not None:
            concurrent.futures.wait([fut], timeout=timeout)

    @staticmethod
    def _write_snapshot(path: Path, payload: str) -> None:
        """Atomic snapshot (tmp + rename, 0600). Best-effort: a full disk costs durability, never the timer itself."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # per-process: never a shared scratch name
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            dfd = os.open(path.parent, os.O_RDONLY)  # make the rename itself durable
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except Exception as exc:  # noqa: BLE001
            logger.warning("timer store: could not save %s (%s)", path, type(exc).__name__)

    def _prune(self, owner: str) -> None:
        self._load()
        now = time.time()
        before = self._by_owner.get(owner, [])
        live = [t for t in before if t["expires_at"] > now - TIMER_RING_GRACE_S]
        if live:
            self._by_owner[owner] = live
        else:
            self._by_owner.pop(owner, None)
        if len(live) != len(before):
            self._save()

    def all_live(self) -> list[dict[str, Any]]:
        """Every running OR ringing (finished, within the grace) timer of every owner, soonest first."""
        self._load()
        for owner in list(self._by_owner):
            self._prune(owner)
        return sorted((t for ts in self._by_owner.values() for t in ts), key=lambda t: t["expires_at"])

    def cancel_any(self, timer_id: str) -> dict[str, Any] | None:
        """Cancel a timer by id whoever owns it (the panel's per-card tap-cancel)."""
        self._load()
        for owner in list(self._by_owner):
            hit = self.cancel_by_id(owner, timer_id, by="")       # by the shared panel, nobody identified
            if hit is not None:
                return hit
        return None

    def create(self, owner: str, label: str, seconds: int) -> dict[str, Any]:
        self._prune(owner)
        now = time.time()
        timer = {
            "timer_id": uuid.uuid4().hex[:12],
            "label": (label or "Timer").strip() or "Timer",
            "duration_seconds": int(seconds),
            "set_seconds": int(seconds),  # the length it was SET for: "the 5 minute timer" still means it after an adjust
            "created_at": now,
            "expires_at": now + int(seconds),
            "panel_id": _timer_panel.get(),
            "announced": False,
        }
        self._by_owner.setdefault(owner, []).append(timer)
        self._save()
        self._arm(timer)
        write_receipts.record(owner, "timer", timer["timer_id"], "timer_store")
        self._note("timer.create", owner, timer)
        return timer

    def list(self, owner: str) -> list[dict[str, Any]]:
        self._prune(owner)
        now = time.time()  # RUNNING timers only: a ringing one is the panel's business (all_live)
        return sorted((t for t in self._by_owner.get(owner, []) if t["expires_at"] > now), key=lambda t: t["expires_at"])

    def cancel(self, owner: str, label: str | None = None) -> dict[str, Any] | None:
        self._prune(owner)
        timers = self.list(owner)
        if not timers:
            return None
        target = None
        if label:
            wanted = label.strip().lower()
            target = next((t for t in timers if t["label"].lower() == wanted), None)
        if target is None:  # no name (or no match) → cancel the soonest-expiring
            target = min(timers, key=lambda t: t["expires_at"])
        return self.cancel_by_id(owner, target["timer_id"])

    def find(self, owner: str, label: str = "", start_seconds: int = 0) -> tuple[dict[str, Any] | None, str]:
        """The ONE running timer a command means, or (None, why): ``none`` (nothing running), ``no_match`` (the
        named / sized timer is not running) or ``ambiguous`` (several running and nothing says which). Never a
        guess: a change to the wrong timer is a wrong write."""
        timers = self.list(owner)
        if not timers:
            return None, "none"
        hits = self.matching(owner, label, start_seconds)
        if not hits:
            return None, "no_match"
        if len(hits) > 1:
            return None, "ambiguous"
        return hits[0], ""

    def matching(self, owner: str, label: str = "", start_seconds: int = 0) -> list[dict[str, Any]]:
        """Every running timer the name and/or set length describe (all of them when neither is given)."""
        hits = self.list(owner)
        if label:
            wanted = label.strip().lower()
            named = [t for t in hits if t["label"].lower() == wanted]
            if not named:  # "the egg timer" for a timer called "Eggs"
                stem = wanted.rstrip("s")
                named = [t for t in hits if t["label"].lower().rstrip("s") == stem]
            if not named and len(hits) == 1 and hits[0]["label"].lower() == "timer":
                # "the kitchen timer" when the ONE running timer has no name: nothing the words say contradicts it.
                named = hits
            hits = named
        if start_seconds:  # a name AND a length ("my 10 minute pasta timer") must BOTH match
            hits = [t for t in hits if int(t.get("set_seconds", t["duration_seconds"])) == int(start_seconds)]
        return hits

    def adjust(self, owner: str, timer_id: str, delta_seconds: int) -> dict[str, Any] | None:
        """Move a running timer's end by ``delta_seconds`` (negative = shorter). The panel reads ``expires_at`` from
        ``GET /api/skybridge/timers`` (``active_timers_for``), so the new end reaches it on its next poll."""
        self._prune(owner)
        timer = next((t for t in self.list(owner) if t["timer_id"] == timer_id), None)
        if timer is None:
            return None
        timer["expires_at"] += int(delta_seconds)
        timer["duration_seconds"] = int(timer["duration_seconds"]) + int(delta_seconds)
        self._save()
        self._arm(timer)  # a shortened timer must not wait out its old end
        write_receipts.record(owner, "timer", timer["timer_id"], "timer_store")
        self._note("timer.edit", owner, timer)
        return timer

    def cancel_by_id(self, owner: str, timer_id: str, *, by: str | None = None) -> dict[str, Any] | None:
        """``by``: who is doing it when that is not the owner (``""`` = the shared panel)."""
        self._prune(owner)
        timers = self._by_owner.get(owner, [])
        target = next((t for t in timers if t["timer_id"] == timer_id), None)
        if target is not None:
            # a finished timer is RINGING: this silences it. Only the Zoe OS door tells the two apart, so the clock is read for
            # it only when that door is on (off: a flag read, as before the door existed).
            ended = os_shadow.area_on("timers") and target["expires_at"] <= time.time()
            timers.remove(target)
            self._disarm(timer_id)  # cancelled or dismissed: it never speaks
            if target.get("panel_id"):  # ... and a line already queued but not yet claimed is withdrawn
                _spawn(_revoke_timer_done(target))
            self._prune(owner)
            self._save()
            self._note("timer.stop" if ended else "timer.cancel", owner, target, by=by)
        return target

    def find_by_id(self, timer_id: str) -> tuple[str, dict[str, Any]] | None:
        """(owner, timer) for a running or ringing timer, without pruning."""
        self._load()
        for owner, timers in self._by_owner.items():
            for t in timers:
                if t["timer_id"] == timer_id:
                    return owner, t
        return None

    def _note(self, verb: str, owner: str, timer: dict[str, Any], *, by: str | None = None) -> None:
        """The Zoe OS timers door (``ZOE_OS_ALARMS=kernel``): tell the kernel about a change that HAS BEEN MADE. Every timer change
        is told afterwards, never asked first: the timer path is synchronous end to end (there is nowhere to wait for an answer),
        and a ringing timer must always be silenceable at once. ``os_shadow.record_door`` never blocks, never raises and never
        refuses; only ids cross (the timer's, the acting member's, the member it is for), never the label. A guest's timer is the
        HOUSE's (no owner is told: a guest principal is not a person). Flag off: one flag read."""
        if not os_shadow.area_on("timers"):
            return
        actor = owner if by is None else by
        house = kernel_door.is_panel(owner)
        os_shadow.record_door("timers", verb, "" if kernel_door.is_panel(actor) else actor, panel=kernel_door.is_panel(actor),
                              target=timer["timer_id"], owner=None if house else owner, household=house)

    def spoke(self, timer: dict[str, Any], queued: bool) -> None:
        """The "timer is done" line for this timer was queued (``announced``), or could not be / must not be (``voice_failed``:
        final, the page speaks it; never retried, never twice). Every change to a timer is made by this class."""
        if queued:
            timer["announced"] = True
        else:
            timer["voice_failed"] = True
        self._save()

    def _arm(self, timer: dict[str, Any]) -> None:
        """(Re)start the one task that announces this timer when it ends. Needs a panel and a running loop; a no-op otherwise."""
        if not timer.get("panel_id") or timer.get("announced") or timer.get("voice_failed"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._disarm(timer["timer_id"])
        self._rings[timer["timer_id"]] = loop.create_task(_ring_when_done(self, timer["timer_id"]))

    def _disarm(self, timer_id: str) -> None:
        task = self._rings.pop(timer_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def arm_restored(self) -> None:
        """After a restart: re-arm every reloaded timer that still owes its announcement (``_load`` already dropped the
        ones past the grace)."""
        for timers in list(self._by_owner.values()):
            for t in list(timers):
                self._arm(t)


_timers = _TimerStore()


def _timer_quiet_now() -> bool:
    """The household quiet window (``comm_prefs`` / ``ZOE_QUIET_START_HOUR`` / ``_END_HOUR``) - the intercom's rule."""
    import comm_prefs
    from time_utils import zoe_timezone

    now = datetime.now(zoe_timezone())
    return comm_prefs.in_quiet_hours({}, now.hour * 60 + now.minute)


async def _ring_when_done(store: _TimerStore, timer_id: str) -> None:
    """Sleep until the timer ends, then queue ONE spoken "timer is done" for the panel that set it.

    Once: the row's idempotency key is the timer id + its due time, so a replay (a crash or restart between queueing and
    the asynchronous snapshot) finds the row already there and adds nothing. ``announced`` is set only after a SUCCESSFUL
    queue; quiet hours or a failed queue set ``voice_failed`` instead, which turns the card's ``spoken_by_panel`` off so
    the page speaks it itself. A timer cancelled or dismissed first is gone from the store and never speaks; one that
    ended while the service was down speaks on restore only while it is still inside the ring grace."""
    try:
        while True:
            hit = store.find_by_id(timer_id)
            if hit is None:
                return
            owner, t = hit
            if t.get("announced") or t.get("voice_failed") or not t.get("panel_id"):
                return
            now = time.time()
            if t["expires_at"] > now:
                await asyncio.sleep(t["expires_at"] - now)
                continue
            left = t["expires_at"] + TIMER_RING_GRACE_S - now
            if left <= 0:
                return
            outcome = await _queue_timer_done(owner, t, left)
            store.spoke(t, outcome == "queued")
            logger.info("TIMER_ANNOUNCE outcome=%s", outcome)  # counts only: never the label or the owner
            return
    finally:
        if store._rings.get(timer_id) is asyncio.current_task():
            store._rings.pop(timer_id, None)


async def _queue_timer_done(owner: str, timer: dict[str, Any], left_s: float) -> str:
    """Queue the line for the timer's own panel; returns the outcome label. Never raises."""
    try:
        if _timer_quiet_now():
            return "quiet_hours"
        import voice_announce
        from db_compat import get_compat_db

        label = str(timer.get("label") or "Timer").strip()
        text = "Your timer is done." if label.lower() == "timer" else f"Your {label} timer is done."
        async with get_compat_db() as db:
            await voice_announce.enqueue_announcement(db, user_id=owner, message=text, panel_id=timer["panel_id"],
                                                      trigger_type=TIMER_DONE_TRIGGER, ttl_s=max(1, int(left_s)),
                                                      dedupe_key=_timer_done_key(timer))
        return "queued"
    except Exception as exc:  # noqa: BLE001 - the panel still shows and chimes the alarm
        logger.warning("TIMER_ANNOUNCE outcome=failed (%s)", type(exc).__name__)
        return "failed"


def _timer_done_key(timer: dict[str, Any]) -> str:
    """The queue row's idempotency key: timer id + due time (a replay after a crash finds the same row)."""
    return f"timer_done:{timer['timer_id']}:{float(timer['expires_at']):.3f}"


_BG: set = set()


def _spawn(coro) -> None:
    """Run ``coro`` on the running loop (kept referenced until done); closed unrun when there is no loop."""
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _BG.add(task)
    task.add_done_callback(_BG.discard)


async def _revoke_timer_done(timer: dict[str, Any]) -> None:
    """Withdraw the timer's pending "timer is done" row after a cancel or Dismiss. Never raises."""
    try:
        import voice_announce
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            withdrawn = await voice_announce.revoke_pending(db, dedupe_key=_timer_done_key(timer))
        if withdrawn:
            logger.info("TIMER_ANNOUNCE outcome=revoked")
    except Exception as exc:  # noqa: BLE001
        logger.warning("TIMER_ANNOUNCE outcome=revoke_failed (%s)", type(exc).__name__)


async def preload_timers() -> None:
    """Read the timer snapshot on a worker thread (startup, before serving) so the first timer request never does
    that file read on the event loop. ``_load`` stays the lazy fallback for any caller that runs before this. Then
    re-arm the "timer is done" announcement of every reloaded timer that still owes one."""
    await asyncio.to_thread(_timers._load)
    _timers.arm_restored()


def _parse_timer_duration(text: str) -> int:
    """Total seconds from a timer phrase (digits, number-words, halves: "half an hour" is 1800), else 0."""
    return command_shapes.parse_duration_seconds(text)


def _strip_trailing_duration(cand: str) -> str:
    """Remove a trailing duration phrase from a label candidate.

    "pasta for five minutes" -> "pasta". Uses the SAME number vocabulary as
    _parse_timer_duration (compounds first) so the two never disagree about
    what counts as a duration.
    """
    all_words = {**_COMPOUND_WORD_NUMBERS, **_WORD_NUMBERS}
    num = r"\d+|" + "|".join(
        re.escape(w) for w in sorted(all_words, key=len, reverse=True)
    )
    unit = r"hours?|hrs?|minutes?|mins?|seconds?|secs?"
    # Anchored at the END with no `.*` tail: only a genuinely TRAILING duration
    # is stripped. An interior one is part of the name
    # ("called pasta five minutes sauce" keeps every word).
    trailing = re.compile(
        r"(?i)\s*\b(?:for\s+)?(?:" + num + r")[\s-]*(?:" + unit + r")\b[\s.!?]*$"
    )
    stripped = trailing.sub("", cand).strip().strip(".!?")
    # If the whole name IS duration-shaped ("a timer called five minutes"), the
    # user explicitly asked for that name — keep it rather than erasing the
    # label to a generic "Timer". Only strip when something survives.
    return stripped or cand.strip().strip(".!?")


def _parse_timer_label(text: str) -> str:
    """Extract an optional timer name ('for the eggs', 'called pasta'); never a
    duration ('for 5 minutes').

    TWO tiers, because they carry different certainty:

    * EXPLICIT ``called``/``named`` — everything after the LAST such keyword is
      the label verbatim, including digits and number words ("called 5" -> 5,
      "called five" -> Five). Anchoring on the last keyword also stops a
      duration-first phrase from swallowing the label ("timer for ten minutes
      called pasta" -> Pasta, not "ten minutes called pasta").
    * BARE ``for`` — ambiguous with a duration, so the old conservative rules
      still apply: no digits, no unit words, no bare number words.
    """
    t = text.strip()
    m = re.search(r"(?si)\b(?:called|named)\s+(?:the\s+)?(.+?)\s*$", t)
    if m:
        cand = m.group(1).strip().strip(".!?")
        # A label-first phrase puts the duration AFTER the name ("timer called
        # pasta for five minutes") — the end-anchored capture swallows it, so
        # strip a trailing duration (with its optional leading "for").
        cand = _strip_trailing_duration(cand)
        return cand.title() if cand else ""
    m = re.search(r"\bfor\s+(?:the\s+)?(.+?)\s*$", t)
    if not m:
        return ""
    cand = m.group(1).strip().strip(".!?")
    if not cand or re.search(r"\d", cand):
        return ""
    if re.search(r"\b(hours?|hrs?|minutes?|mins?|seconds?|secs?|timer)\b", cand):
        return ""
    if cand in _WORD_NUMBERS or cand in _COMPOUND_WORD_NUMBERS:
        return ""
    return cand.title()


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour" + ("s" if hours != 1 else ""))
    if minutes:
        parts.append(f"{minutes} minute" + ("s" if minutes != 1 else ""))
    if secs and not hours:
        parts.append(f"{secs} second" + ("s" if secs != 1 else ""))
    return " and ".join(parts) if parts else "0 seconds"


def _spoken_by_panel(timer: dict[str, Any]) -> bool:
    if not timer.get("panel_id") or timer.get("voice_failed"):
        return False
    if timer.get("announced"):
        return True
    try:
        return not _timer_quiet_now()
    except Exception:  # noqa: BLE001 - unknown: let the page speak
        return False


def _timer_card(timer: dict[str, Any], *, status: str = "running") -> dict[str, Any]:
    return {
        "component": "timer",
        "props": {
            "id": timer["timer_id"],
            "timer_id": timer["timer_id"],
            "title": timer["label"],
            "label": timer["label"],
            "source": "timer",
            "status": status,
            "duration_seconds": int(timer["duration_seconds"]),
            "expires_at_ms": int(timer["expires_at"] * 1000),
            # True when the panel's speaker daemon will say (or has queued) "timer is done": the page should then not speak it
            # too. Known BEFORE the end (the page decides from its last poll): false with no panel, after quiet hours or a
            # failed queue, or inside the quiet window now.
            "spoken_by_panel": _spoken_by_panel(timer),
        },
    }


def active_timers_for(owner: str) -> list[dict[str, Any]]:
    """Public helper for the reload-resume endpoint: the panel's authoritative set."""
    return [_timer_card(t)["props"] for t in _timers.list(owner or "guest")]


def all_active_timers() -> list[dict[str, Any]]:
    """Every timer in the house as card props, finished-but-unacknowledged ones flagged ``ringing`` - what the WALL PANEL
    sees (it is not a person)."""
    now = time.time()
    return [_timer_card(t, status="running" if t["expires_at"] > now else "ringing")["props"] for t in _timers.all_live()]


def cancel_any_timer(timer_id: str) -> dict[str, Any] | None:
    """Cancel one timer by id whoever set it (the wall panel's per-card tap-cancel)."""
    return _timers.cancel_any(timer_id)


def cancel_timer_by_id(owner: str, timer_id: str) -> dict[str, Any] | None:
    """Cancel a specific timer (used by the panel's per-card tap-cancel)."""
    return _timers.cancel_by_id(owner or "guest", timer_id)


def create_timer_direct(user_id: str, *, minutes: Any = 5, label: str = "") -> dict[str, Any]:
    """Create a real countdown timer from already-parsed slots (minutes/label).

    Used by non-voice dispatch paths (e.g. intent_router.execute_intent's
    timer_create branch, reached via POST /api/system/intent-dispatch) that
    never go through the Skybridge text classifier, so they'd otherwise only
    speak a confirmation without registering a timer in `_timers`. Reuses the
    same in-memory store/creation logic as the voice/Skybridge path so both
    surfaces produce one real, poll-able timer.
    """
    try:
        mins = float(minutes)
    except (TypeError, ValueError):
        mins = 5.0
    seconds = max(1, int(round(mins * 60)))
    intent = SkybridgeIntent(domain="timer", action="create", duration_seconds=seconds, title=str(label or ""))
    return _resolve_timer(intent, user_id or "guest")


def _timer_reply(intent: SkybridgeIntent, owner: str, spoken: str, **extra: Any) -> dict[str, Any]:
    timers = _timers.list(owner)
    cards = [_timer_card(t) for t in timers] or [_status_card("No timers", "Ask me to set a timer to get started.")]
    return {"handled": True, "intent": _intent_dict(intent), "spoken_summary": spoken, "cards": cards, "actions": [],
            **extra}


def _cancelled_line(gone: list[dict[str, Any]], qualified: bool) -> str:
    if len(gone) == 1:
        named = "" if gone[0]["label"].lower() == "timer" else f"{gone[0]['label']} "
        return f"Cancelled your {named}timer."
    return f"Cancelled {len(gone)} timers." if qualified else f"Cancelled all {len(gone)} timers."


def _which_timer_line(intent: SkybridgeIntent, owner: str, why: str) -> str:
    """The honest line when a change cannot be pinned to ONE running timer (never a guess)."""
    if why == "none":
        return "You have no timers running."
    if why == "no_match":
        if intent.title:
            return f"I couldn't find a {intent.title.lower()} timer."
        return f"I couldn't find a {_format_duration(intent.start_seconds)} timer."
    names = [t["label"] for t in _timers.list(owner)]
    named = [n for n in names if n.lower() != "timer"]
    if len(named) == len(names):
        return f"You have {len(names)} timers running: {', '.join(names[:-1])} and {names[-1]}. Which one?"
    return f"You have {len(names)} timers running. Which one?"


def _resolve_timer_change(intent: SkybridgeIntent, owner: str) -> dict[str, Any]:
    """"add 5 minutes to the timer" / "take a minute off the pizza timer" / "pause the timer": a change to a RUNNING
    timer. It never creates one (HA's corpus: 74 of 78 increase phrasings used to start a NEW timer) and never guesses
    which timer when several run. Pause/resume is not supported (the panel has no paused timer), so it says so."""
    target, why = _timers.find(owner, intent.title, intent.start_seconds)
    if intent.action in ("pause", "resume"):
        if target is None and why == "none":
            return _timer_reply(intent, owner, "You have no timers running.")
        verb = "pause" if intent.action == "pause" else "resume"
        return _timer_reply(intent, owner, f"I can't {verb} timers yet. I can cancel a timer or add time to it.")
    if target is None:
        return _timer_reply(intent, owner, _which_timer_line(intent, owner, why))
    named = "" if target["label"].lower() == "timer" else f"{target['label']} "
    remaining = target["expires_at"] - time.time()
    delta = int(intent.duration_seconds)
    if delta <= 0:  # "add some time to the timer": no amount in the words - ask, never guess one
        verb = "add to" if intent.action == "increase" else "take off"
        return _timer_reply(intent, owner, f"How much time should I {verb} your {named}timer?")
    if intent.action == "set":  # "reduce the timer to 5 minutes": the new time LEFT
        if delta > MAX_TIMER_SECONDS:
            return _timer_reply(intent, owner, "That would take the timer past 24 hours, so I left it alone.")
        _timers.adjust(owner, target["timer_id"], int(round(delta - remaining)))
        return _timer_reply(intent, owner, f"Your {named}timer now has {_format_duration(delta)} left.",
                            timer_adjusted_id=target["timer_id"])
    if intent.action == "decrease":
        if delta >= remaining:
            return _timer_reply(intent, owner, f"Your {named}timer only has {_format_duration(remaining)} left, "
                                               "so I left it alone.")
        delta = -delta
    elif remaining + delta > MAX_TIMER_SECONDS:
        return _timer_reply(intent, owner, "That would take the timer past 24 hours, so I left it alone.")
    _timers.adjust(owner, target["timer_id"], delta)
    left = _format_duration(remaining + delta)
    if delta > 0:
        spoken = f"Added {_format_duration(delta)} to your {named}timer. {left[0].upper()}{left[1:]} left."
    else:
        spoken = f"Took {_format_duration(-delta)} off your {named}timer. {left[0].upper()}{left[1:]} left."
    return _timer_reply(intent, owner, spoken, timer_adjusted_id=target["timer_id"])


def _resolve_timer(intent: SkybridgeIntent, user_id: str) -> dict[str, Any]:
    owner = (user_id or "guest")

    if intent.action in ("increase", "decrease", "set", "pause", "resume"):
        return _resolve_timer_change(intent, owner)

    if intent.action == "cancel":
        qualified = bool(intent.title or intent.start_seconds)
        if intent.query == "both" and not qualified and len(_timers.list(owner)) != 2:
            return _timer_reply(intent, owner, _which_timer_line(intent, owner, "ambiguous")
                                if len(_timers.list(owner)) > 2 else
                                ("You have no timers running." if not _timers.list(owner) else
                                 "You only have one timer running."))
        if intent.query in ("all", "both"):  # "cancel all timers" (HA HassCancelAllTimers)
            # Every timer the qualifier fits ("every pasta timer"), or every timer when there is none.
            targets = _timers.matching(owner, intent.title, intent.start_seconds)
            if qualified and not targets and _timers.list(owner):
                return _timer_reply(intent, owner, _which_timer_line(intent, owner, "no_match"))
            gone = [t for t in targets if _timers.cancel_by_id(owner, t["timer_id"])]
            if gone:
                return _timer_reply(intent, owner,
                                    _cancelled_line(gone, qualified),
                                    timer_cancelled_id=gone[0]["timer_id"],
                                    timer_cancelled_ids=[t["timer_id"] for t in gone])
            cancelled = None
        else:
            # The ONE timer meant - by name, by length, or the only one running. Several running and nothing says
            # which = ask: it used to cancel the soonest one, a delete the words never asked for.
            target, why = _timers.find(owner, intent.title, intent.start_seconds)
            if target is None and why != "none":
                return _timer_reply(intent, owner, _which_timer_line(intent, owner, why))
            cancelled = _timers.cancel_by_id(owner, target["timer_id"]) if target else None
        if not cancelled:
            return {
                "handled": True, "intent": _intent_dict(intent),
                "spoken_summary": "You have no timers running.",
                "cards": [_status_card("No timers", "There are no active timers to cancel.")],
                "actions": [],
            }
        named = "" if cancelled["label"].lower() == "timer" else f"{cancelled['label']} "
        remaining = _timers.list(owner)
        # Show the timers that are still running; only fall back to a status card
        # when the last one was cancelled.
        cards = [_timer_card(t) for t in remaining] or [
            _status_card("Timer cancelled", f"Your {named}timer was stopped.")
        ]
        return {
            "handled": True, "intent": _intent_dict(intent),
            "spoken_summary": f"Cancelled your {named}timer.",
            "cards": cards,
            "actions": [],
            "timer_cancelled_id": cancelled["timer_id"],
        }

    if intent.action == "status":
        timers = _timers.list(owner)
        if not timers:
            return {
                "handled": True, "intent": _intent_dict(intent),
                "spoken_summary": "You have no timers running.",
                "cards": [_status_card("No timers", "Ask me to set a timer to get started.")],
                "actions": [],
            }
        soonest = timers[0]
        remaining = soonest["expires_at"] - time.time()
        named = "" if soonest["label"].lower() == "timer" else f"{soonest['label']} "
        return {
            "handled": True, "intent": _intent_dict(intent),
            "spoken_summary": f"Your {named}timer has {_format_duration(remaining)} left.",
            "cards": [_timer_card(t) for t in timers],
            "actions": [],
        }

    # create
    seconds = max(1, min(int(intent.duration_seconds or 300), MAX_TIMER_SECONDS))
    timer = _timers.create(owner, intent.title or "Timer", seconds)
    named = "" if timer["label"].lower() == "timer" else f"{timer['label']} "
    # Return every running timer so a second/third one appears alongside the rest
    # instead of replacing them — a kitchen runs several at once.
    cards = [_timer_card(t) for t in _timers.list(owner)]
    extra = "" if len(cards) <= 1 else f" That makes {len(cards)} timers running."
    return {
        "handled": True, "intent": _intent_dict(intent),
        "spoken_summary": f"Your {named}timer is set for {_format_duration(seconds)}.{extra}",
        "cards": cards,
        "actions": [],
    }


MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
MONTH_PATTERN = "|".join(sorted(MONTHS, key=len, reverse=True))
LIST_TYPES = ("shopping", "personal", "work", "bucket", "tasks")
DEFAULT_USER_LISTS = (
    ("shopping", "Shopping", "Shared groceries and household shopping.", "family"),
    ("work", "Work", "Work tasks and follow-ups.", "personal"),
    ("personal", "Personal", "Personal todos and errands.", "personal"),
)
LIST_TYPE_ALIASES = {
    "shopping": "shopping",
    "groceries": "shopping",
    "grocery": "shopping",
    "personal": "personal",
    "work": "work",
    "bucket": "bucket",
    "tasks": "tasks",
    "task": "tasks",
    "todo": "tasks",
    "todos": "tasks",
    "to do": "tasks",
    "to dos": "tasks",
}
PEOPLE_CONTEXTS = ("personal", "work")
PEOPLE_CIRCLES = ("inner", "circle", "public")


def _host_clock_timezone() -> str | None:
    tz_env = (os.environ.get("TZ") or "").strip()
    if tz_env and not tz_env.startswith(":"):
        return tz_env

    try:
        timezone_file = Path("/etc/timezone")
        if timezone_file.exists():
            timezone_name = timezone_file.read_text(encoding="utf-8").strip()
            if timezone_name:
                return timezone_name
    except OSError:
        pass

    try:
        localtime = Path("/etc/localtime")
        if localtime.is_symlink():
            target = str(localtime.resolve())
            marker = "/zoneinfo/"
            if marker in target:
                timezone_name = target.split(marker, 1)[1]
                if timezone_name:
                    return timezone_name
    except OSError:
        pass

    return None


def _default_clock_timezone() -> str:
    return os.environ.get("ZOE_SKYBRIDGE_TIMEZONE") or _host_clock_timezone() or "UTC"


def _today() -> date:
    return today_for_zoe_tz()


def _clock_now(timezone_name: str | None = None) -> tuple[datetime, str]:
    name = timezone_name or _default_clock_timezone()
    try:
        tz = ZoneInfo(name)
    except ZoneInfoNotFoundError:
        name = "UTC"
        tz = ZoneInfo("UTC")
    return datetime.now(tz), name


async def _get_current(lat, lon, city, country):
    from routers.weather import _get_current as get_current

    return await get_current(lat, lon, city, country)


async def _get_forecast(lat, lon):
    from routers.weather import _get_forecast as get_forecast

    return await get_forecast(lat, lon)


async def _get_system_default_location(db):
    from routers.weather import _get_system_default_location as get_system_default_location

    return await get_system_default_location(db)


def _resolve_location(prefs, *, fallback):
    from routers.weather import _resolve_location as resolve_location

    return resolve_location(prefs, fallback=fallback)


def _row_to_prefs(row):
    from routers.weather import _row_to_prefs as row_to_prefs

    return row_to_prefs(row)


_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
_WEEKDAY_RE = re.compile(r"\b(?:(?:next|this|coming|on)\s+)?(?P<day>" + "|".join(_WEEKDAYS) + r")\b")


def _calendar_date_from_text(text: str, today: date) -> tuple[str, date, date] | None:
    if "tomorrow" in text:
        target = today + timedelta(days=1)
        return "tomorrow", target, target
    if any(term in text for term in (" next week ", " following week ")):
        days_until_monday = (7 - today.weekday()) % 7 or 7
        start = today + timedelta(days=days_until_monday)
        return "next week", start, start + timedelta(days=6)
    if any(term in text for term in (" this week ", " week ", " upcoming ", " next few days ")):
        return "this week", today, today + timedelta(days=7)

    match = re.search(
        rf"\b(?:on\s+)?(?:the\s+)?(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<month>{MONTH_PATTERN})(?:\s+(?P<year>\d{{4}}))?\b",
        text,
    )
    if match:
        day = int(match.group("day"))
        month_name = match.group("month")
        month = MONTHS.get(month_name)
        if month is None:
            return None
        year = int(match.group("year") or today.year)
        try:
            target = date(year, month, day)
        except ValueError:
            return None
        label = f"{target.day} {target.strftime('%B %Y')}"
        return label, target, target

    iso_match = re.search(r"\b(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})\b", text)
    if iso_match:
        try:
            target = date(
                int(iso_match.group("year")),
                int(iso_match.group("month")),
                int(iso_match.group("day")),
            )
        except ValueError:
            return None
        return target.isoformat(), target, target

    # After the EXPLICIT dates above, which win ("Saturday 3 October" is that day, not next Saturday).
    weekday = _WEEKDAY_RE.search(text)
    if weekday:
        # A bare weekday is the NEXT one (never today) - the same rule as intent_router._parse_date.
        target = today + timedelta(days=((_WEEKDAYS[weekday.group("day")] - today.weekday()) % 7) or 7)
        return weekday.group("day"), target, target
    if re.search(r"\b(?:today|tonight)\b", text):
        return "today", today, today

    return None


def _calendar_weekend_range(text: str, today: date) -> tuple[str, date, date] | None:
    """"this weekend" / "on the weekend" for a calendar READ: the coming Saturday and Sunday (what is left of Sunday on a Sunday)."""
    if not re.search(r"\bweekend\b", text):
        return None
    if today.weekday() == 6:
        return "today", today, today
    sat = today + timedelta(days=(5 - today.weekday()) % 7)
    return "this weekend", sat, sat + timedelta(days=1)


def _calendar_this_week_range(text: str, today: date) -> tuple[str, date, date] | None:
    """"this week" / "my week" for a calendar READ: Monday to Sunday of the current week - the scope intent_router's calendar_show
    gives the same question (``_calendar_show_scope``), not today + 7 days."""
    if re.search(r"\bnext\s+week\b", text) or not re.search(r"\b(?:this|my|our|the)\s+week\b", text):
        return None
    monday = today - timedelta(days=today.weekday())
    return "this week", monday, monday + timedelta(days=6)


def _calendar_month_range(text: str, today: date) -> tuple[str, date, date] | None:
    """"this month" for a calendar READ: the whole of the current month (the same scope intent_router's calendar_show gives it)."""
    if not re.search(r"\bthis\s+month\b", text):
        return None
    import calendar as _cal

    return "this month", today.replace(day=1), today.replace(day=_cal.monthrange(today.year, today.month)[1])


def _list_type_from_text(text: str) -> str:
    for key, value in LIST_TYPE_ALIASES.items():
        if f" {key} " in text:
            return value
    return ""


def _default_list_name(list_type: str) -> str:
    for default_type, name, _description, _visibility in DEFAULT_USER_LISTS:
        if default_type == list_type:
            return name
    return (list_type or "List").replace("_", " ").title()


def _list_type_for_name(name: str, explicit_type: str = "") -> str:
    if explicit_type:
        return explicit_type
    text = f" {name.lower()} "
    detected = _list_type_from_text(text)
    if detected:
        return detected
    return "personal"


_LIST_TYPE_WORD = r"(?:(?:shopping|grocery|groceries|personal|work|task|todo|tasks|todos)\s+)?"
_CREATE_VERB = r"(?:new|create|make|add|start|begin|build|set\s*up)"
# "create a list ..." / "make me a list ..." / "start a new work list ...": the shapes that open a list-creating sentence.
_LIST_CREATE_OPEN_RE = re.compile(
    rf"\b{_CREATE_VERB}\s+(?:me\s+|us\s+)?(?:a\s+|an\s+|my\s+|our\s+)?(?:new\s+)?{_LIST_TYPE_WORD}\s*list\b"
    r"|\b(?:want|need|like)\s+(?:a|an)\s+(?:new\s+)?list\s+(?:called|named)\b",
    re.IGNORECASE,
)
# "start a Bunnings list", "make me a camping list": the name sits between the verb and "list". Not "add" (that is "add milk to
# my shopping list") and not bare "new" ("show my new work list").
_LIST_CREATE_NAMED_RE = re.compile(
    r"\b(?:start|create|make|begin|build|set\s*up)\s+(?:me\s+|us\s+)?(?:a\s+|an\s+|my\s+|our\s+)?(?:new\s+)?"
    r"(?P<name>[a-z0-9][a-z0-9'&-]*(?:\s+[a-z0-9'&-]+){0,3}?)\s+list\b(?!\s+(?:of|for)\b)",
    re.IGNORECASE,
)
_NOT_A_LIST_NAME = frozenset({"the", "a", "an", "this", "that", "my", "your", "our", "new", "another", "same", "whole", "long", "short", "me", "us"})
# The words that end the "create the list" half of a compound and begin its "add these" half: "... and add tent, tarp on it".
_LIST_CREATE_TAIL_RE = re.compile(r"(?:,\s*|\s+)(?:(?:and|then)\s+)?(?:also\s+)?(?:add|put)\s+(?=\S)(?P<items>.+)$", re.IGNORECASE)
_LIST_CREATE_WITH_RE = re.compile(r"\s+with\s+(?P<items>\S.*)$", re.IGNORECASE)
_ITEMS_DESTINATION_RE = re.compile(
    r"\s+(?:to|on|onto|in|into)\s+(?:it|that|there|this|them|(?:the\s+|that\s+|this\s+|my\s+)?(?:new\s+)?(?:[a-z0-9'&-]+\s+){0,3}list)\s*$",
    re.IGNORECASE,
)


def _list_create_from_text(message: str, context: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """``(name, list_type)`` of a spoken "create a list ..." - the list half of :func:`_list_create_parts`."""
    parts = _list_create_parts(message, context)
    return (parts[0], parts[1]) if parts else None


def _list_create_parts(message: str, context: dict[str, Any] | None = None) -> tuple[str, str, str] | None:
    """``(name, list_type, items_text)`` of a spoken list creation; ``items_text`` is what the same sentence asked to put ON it
    ("create a list called Camping Supplies and add tent, tarp and bug spray to it"), "" when it asked for none."""
    if _context_domain(context) == "lists" and _context_action(context) == "create_list":
        candidate = _clean_action_text(message)
        if re.fullmatch(r"[a-z0-9][a-z0-9 '&-]{1,48}", candidate, flags=re.IGNORECASE):
            return candidate[:48].strip(), _list_type_for_name(candidate, _context_list_type(context)), ""
    head, items = message, ""
    list_word = re.search(r"\blist\b", message, re.IGNORECASE)
    if list_word and (_LIST_CREATE_OPEN_RE.search(message) or _LIST_CREATE_NAMED_RE.search(message)):
        tail = _LIST_CREATE_TAIL_RE.search(message, list_word.end())
        if tail is None and re.search(r"\b(?:called|named)\b", message[:list_word.end() + 40], re.IGNORECASE):
            tail = _LIST_CREATE_WITH_RE.search(message, list_word.end())
        if tail is not None:
            head = message[:tail.start()]
            items = _ITEMS_DESTINATION_RE.sub("", tail.group("items").strip(" .!?,;")).strip(" .!?,;")
    head_parsed = _list_create_head(head, context)
    if head_parsed is None:
        return None
    return head_parsed[0], head_parsed[1], items


def _list_create_head(message: str, context: dict[str, Any] | None = None) -> tuple[str, str] | None:
    if not (_LIST_CREATE_OPEN_RE.search(message) or _LIST_CREATE_NAMED_RE.search(message)):
        if _context_domain(context) != "lists" or not re.search(r"\b(?:call|name)\s+(?:it\s+)?", message, re.IGNORECASE):
            return None
    list_type = _list_type_from_text(f" {message.lower()} ")
    name = ""
    patterns = (
        r"\b(?:called|named|name it|call it)\s+(?P<name>[a-z0-9][a-z0-9 '&-]{1,48})\b",
        r"\b(?:new|create|make|add)\s+(?:me\s+|us\s+)?(?:a\s+|my\s+)?(?:new\s+)?(?P<name>[a-z0-9][a-z0-9 '&-]{1,48})\s+list\b",
    )
    for pattern in patterns:
        match = re.search(pattern, message, re.IGNORECASE)
        if match:
            name = _clean_action_text(match.group("name"))
            break
    if not name:
        match = _LIST_CREATE_NAMED_RE.search(message)
        if match:
            candidate = _clean_action_text(match.group("name"))
            if candidate and candidate.lower() not in _NOT_A_LIST_NAME:
                name = candidate
    name = re.sub(r"\s+list$", "", name, flags=re.IGNORECASE).strip()
    if name.lower() in {"shopping", "grocery", "groceries", "personal", "work", "task", "tasks", "todo", "todos", "new"}:
        name = _default_list_name(_list_type_for_name(name, list_type))
    if not name and re.search(r"\b(?:new|create|make|add|start|begin|build)\b", message, re.IGNORECASE):
        return "", list_type or "personal"
    if not name:
        return None
    return name[:48].strip(), _list_type_for_name(name, list_type)


_SHARE_AUDIENCE = (
    r"(?:the\s+)?(?:whole\s+)?(?:house|household|family|home)|everyone(?:\s+else)?(?:\s+in\s+the\s+(?:house|family))?|everybody|"
    r"all\s+of\s+us|us\s+all|the\s+(?:others|rest\s+of\s+(?:us|the\s+(?:house|family)))"
)
_SHARE_PRONOUN = r"(?:it|this|that|this\s+list|that\s+list|the\s+list|my\s+list|the\s+new\s+list)"
_SHARE_NAMED = r"(?:the\s+|my\s+|our\s+)?(?P<name>[a-z0-9][a-z0-9 '&-]{0,48}?)\s+list"
_SHARE_TARGET = rf"(?:(?P<pronoun>{_SHARE_PRONOUN})|{_SHARE_NAMED})"
_SHARE_RES = (
    # "share it to the house" / "share the Camping Supplies list with everyone" (an audience is REQUIRED: "share it with Sam" is
    # not the household, and "share this song" is no list command)
    re.compile(rf"^share\s+{_SHARE_TARGET}\s+(?:to|with|for|across|among|between|in)\s+(?:{_SHARE_AUDIENCE})$", re.IGNORECASE),
    re.compile(rf"^make\s+{_SHARE_TARGET}\s+(?:a\s+)?(?:shared|public|visible|available)(?:\s+list)?"
               rf"(?:\s+(?:to|for|with)\s+(?:{_SHARE_AUDIENCE}))?$", re.IGNORECASE),
)
_UNSHARE_RES = (
    re.compile(rf"^unshare\s+{_SHARE_TARGET}(?:\s+(?:from|with)\s+(?:{_SHARE_AUDIENCE}))?$", re.IGNORECASE),
    re.compile(rf"^stop\s+sharing\s+{_SHARE_TARGET}(?:\s+(?:to|with|from)\s+(?:{_SHARE_AUDIENCE}))?$", re.IGNORECASE),
    re.compile(rf"^(?:make|keep|set)\s+{_SHARE_TARGET}\s+(?:private|personal|just\s+mine|only\s+mine|to\s+myself|for\s+me)$",
               re.IGNORECASE),
)


def _list_share_from_text(message: str, context: dict[str, Any] | None = None) -> SkybridgeIntent | None:
    """"share it to the house" / "share the Camping Supplies list with everyone" -> ``lists/share_list``; "make it private" /
    "stop sharing the Camping Supplies list" -> ``lists/unshare_list``. ``list_name`` is the list a name picked out, "" for a bare
    "it" (the resolver finds the list in play). Only ever the HOUSEHOLD as audience: a named person is no match."""
    try:
        from list_sharing import share_enabled

        if not share_enabled():
            return None
    except Exception:  # noqa: BLE001
        return None
    command = _command_shaped(message, r"share|unshare|stop\s+sharing|make|keep|set")
    if command is None:
        return None
    text = re.sub(r"[.!?,;:]+$", "", message[command.start():].strip())
    text = re.sub(r"\s+(?:please|thanks|thank you)$", "", text, flags=re.IGNORECASE)
    for action, patterns in (("share_list", _SHARE_RES), ("unshare_list", _UNSHARE_RES)):
        for pattern in patterns:
            m = pattern.match(text)
            if not m:
                continue
            name = _clean_action_text(m.groupdict().get("name") or "") if not m.groupdict().get("pronoun") else ""
            if not m.groupdict().get("pronoun") and (not name or name.lower() in _NOT_A_LIST_NAME):
                continue
            return SkybridgeIntent(domain="lists", action=action, list_name=name, query="" if name else "it")
    return None


def _context_domain(context: dict[str, Any] | None) -> str:
    if not isinstance(context, dict):
        return ""
    intent = context.get("intent") if isinstance(context.get("intent"), dict) else {}
    return str(intent.get("domain") or context.get("domain") or "").strip().lower()


def _context_action(context: dict[str, Any] | None) -> str:
    if not isinstance(context, dict):
        return ""
    intent = context.get("intent") if isinstance(context.get("intent"), dict) else {}
    return str(intent.get("action") or "").strip().lower()


def _context_list_type(context: dict[str, Any] | None) -> str:
    if not isinstance(context, dict):
        return ""
    intent = context.get("intent") if isinstance(context.get("intent"), dict) else {}
    return str(intent.get("list_type") or "").strip().lower()


def _context_cards(context: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(context, dict):
        return []
    cards = context.get("cards")
    return cards if isinstance(cards, list) else []


def _context_calendar_date(context: dict[str, Any] | None) -> date:
    for card in _context_cards(context):
        content = card.get("content") if isinstance(card, dict) else {}
        if isinstance(content, dict) and content.get("source") == "calendar_show":
            raw = content.get("start_date") or content.get("date")
            if raw:
                try:
                    return date.fromisoformat(str(raw)[:10])
                except ValueError:
                    pass
    return _today()


def _context_events(context: dict[str, Any] | None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for card in _context_cards(context):
        content = card.get("content") if isinstance(card, dict) else {}
        if isinstance(content, dict) and content.get("source") == "calendar_show":
            raw_events = content.get("events") or []
            if isinstance(raw_events, list):
                events.extend(item for item in raw_events if isinstance(item, dict))
    return events


def _context_list_hint(context: dict[str, Any] | None) -> tuple[str, str]:
    for card in _context_cards(context):
        content = card.get("content") if isinstance(card, dict) else {}
        if isinstance(content, dict) and content.get("source") == "list_show":
            list_id = str(content.get("list_id") or "")
            if list_id and list_id != "lists-overview":
                return list_id, str(content.get("list_type") or "")
            lists = content.get("lists")
            if isinstance(lists, list) and len(lists) == 1 and isinstance(lists[0], dict):
                return str(lists[0].get("id") or ""), str(lists[0].get("list_type") or content.get("list_type") or "")
            return "", str(content.get("list_type") or "")
    return "", ""


def _parse_time(text: str) -> str:
    match = re.search(r"\b(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>a\.?m\.?|p\.?m\.?)?\b", text, re.IGNORECASE)
    if not match:
        return ""
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or "0")
    ampm = (match.group("ampm") or "").lower()
    if hour > 23 or minute > 59:
        return ""
    if ampm.startswith("p") and hour < 12:
        hour += 12
    elif ampm.startswith("a") and hour == 12:
        hour = 0
    elif not ampm and 1 <= hour <= 11:
        return ""
    return f"{hour:02d}:{minute:02d}"


def _parse_contextual_time(text: str, target: str, context: dict[str, Any] | None) -> str:
    parsed = _parse_time(text)
    if parsed:
        return parsed
    match = re.search(r"\b(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*\b", text, re.IGNORECASE)
    if not match:
        return ""
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or "0")
    if not (1 <= hour <= 11) or minute > 59:
        return ""
    anchor_time = _parse_time(target)
    if not anchor_time:
        scored = sorted(((_score_event_for_target(event, target), event) for event in _context_events(context)), reverse=True, key=lambda pair: pair[0])
        if scored and scored[0][0] > 0 and sum(1 for score, _event in scored if score == scored[0][0]) == 1:
            anchor_time = str(scored[0][1].get("start_time") or "")[:5]
    if anchor_time and int(anchor_time[:2]) >= 12:
        hour += 12
    return f"{hour:02d}:{minute:02d}"


def _item_display_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("text") or item.get("title") or item.get("label") or "").strip()
    return str(item or "").strip()


def _enumerate_items_for_speech(list_name: str, items: list[Any], *, cap: int = 5) -> str:
    """Build a spoken enumeration, e.g. 'You've got bread, milk and eggs — three things on the Shopping list'."""
    names = [text for text in (_item_display_text(item) for item in items) if text]
    total = len(names)
    surface = (list_name or "list").strip() or "list"
    if total == 0:
        return f"There's nothing on the {surface} list yet."
    word_numbers = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}
    count_word = word_numbers.get(total, str(total))
    thing_word = "thing" if total == 1 else "things"
    shown = names[:cap]
    remainder = total - len(shown)
    if remainder > 0:
        listed = ", ".join(shown) + f" ...and {remainder} more"
    elif len(shown) == 1:
        listed = shown[0]
    else:
        listed = ", ".join(shown[:-1]) + " and " + shown[-1]
    return f"You've got {listed} — {count_word} {thing_word} on the {surface} list."


def _clean_action_text(value: str) -> str:
    text = re.sub(r"\s+", " ", value or "").strip(" .")
    return re.sub(r"^(?:my|the|a|an)\s+", "", text, flags=re.IGNORECASE).strip()


# Words that may stand BEFORE a command verb ("Hey Zoe, can you add …", "and add …", "I want you to put …"). A verb that
# follows anything else is NOT a command: "I was asking you to set meetings and add things to the shopping list" is a
# complaint, not an add (live 2026-10-12, it stored the whole sentence as an item).
_COMMAND_LEAD_WORDS = frozenset({
    "hey", "hi", "hello", "okay", "ok", "so", "and", "um", "uh", "uhh", "umm", "er", "erm", "well", "yeah", "yes", "please",
    "zoe", "can", "could", "would", "will", "you", "we", "i", "i'd", "id", "like", "want", "need", "to", "just", "go", "ahead",
    "also", "now", "then", "let's", "lets", "let", "us", "me", "oh", "right", "alright", "great", "thanks", "cool", "maybe",
    "actually", "wanna", "gonna", "going", "you'd", "it", "would", "ask", "for", "the", "a", "my", "jason", "jay",
    "hmm", "mm", "ah", "eh", "kindly", "sorry", "i'll", "ill", "i'm", "im", "gotta", "also",
})
# A write verb that, led like a command, means the turn is a WRITE - so a loose read fallback may not claim it as "show".
_WRITE_VERB_RE = r"(?:add|put|create|set\s*up|remind|append|stick)"   # not schedule/book: also nouns ("my schedule")


def _command_shaped(message: str, verbs: str) -> re.Match | None:
    """The match of ``verbs`` (a regex alternation) when it opens a COMMAND - only lead-in words before it - else None."""
    m = re.search(rf"\b(?:{verbs})\b", message or "", re.IGNORECASE)
    if not m:
        return None
    prefix = re.findall(r"[a-z']+", (message[:m.start()] or "").lower())
    if len(prefix) > 8 or any(w not in _COMMAND_LEAD_WORDS for w in prefix):
        return None
    return m


_LIST_NAME_RE = (
    r"(?P<list>shopping list|grocery list|groceries|work list|personal list|bucket list|task list|to[- ]?do list|todo list"
    r"|to[- ]?dos|todos|tasks|list)"
)


# STT renders a leading "Add" as "And" / "At" / "Ad" ("And eggs to the shopping list", live 2026-10-29: answered with a list READ).
# Only the WHOLE-sentence shape "<lead> <item> to (the|my|our) <list>" is an add; "and what's on the list?" has no "to <list>" tail and
# a question / navigation word as the item is refused, so real queries stay queries.
_STT_ADD_LEAD_RE = re.compile(
    rf"^\s*(?:and|at|ad|add)\s+(?P<item>.+?)\s+to\s+(?:the\s+|my\s+|our\s+){_LIST_NAME_RE}\s*[.!?]*\s*$", re.IGNORECASE)
_NOT_AN_ITEM_LEAD = frozenset({"what", "what's", "whats", "which", "who", "where", "how", "when", "why", "is", "are", "do", "does",
                               "go", "take", "show", "read", "tell", "give", "can", "could", "i", "we", "you",
                               "navigate", "head", "open", "bring", "switch", "jump", "scroll"})


def _stt_lead_list_add(message: str) -> tuple[str, str] | None:
    match = _STT_ADD_LEAD_RE.match(message or "")
    if not match:
        return None
    from list_service import clean_item_text, is_plausible_item

    item = clean_item_text(_clean_action_text(match.group("item")))
    if not is_plausible_item(item) or item.split()[0].lower().strip(",;:") in _NOT_AN_ITEM_LEAD:
        return None
    list_phrase = f" {re.sub(r'[- ]+', ' ', match.group('list').lower())} "
    return item, _list_type_from_text(list_phrase) or ("shopping" if "grocery" in list_phrase else "") or "shopping"


def _list_add_from_text(message: str) -> tuple[str, str] | None:
    """"add X to (the|my) <list>" / "put X on (the|my) <list>" - X cleaned (stutter, fillers, punctuation) and only ever a
    plausible ITEM: a sentence is not an item (see ``list_service.is_plausible_item``)."""
    head = _command_shaped(message, "add|put")
    if head is None:
        return _stt_lead_list_add(message)
    verb = head.group(0).lower()
    glue = r"to|into" if verb == "add" else r"on|onto|in|into|to"
    match = re.search(
        rf"\b{verb}\s+(?P<item>.+?)\s+(?:{glue})\s+(?:the\s+|my\s+|our\s+)?{_LIST_NAME_RE}\b",
        message[head.start():],
        re.IGNORECASE,
    )
    if not match:
        return None
    from list_service import clean_item_text, is_plausible_item

    item = clean_item_text(_clean_action_text(match.group("item")))
    if not is_plausible_item(item):
        return None
    list_phrase = f" {re.sub(r'[- ]+', ' ', match.group('list').lower())} "
    list_type = _list_type_from_text(list_phrase) or ("shopping" if "grocery" in list_phrase else "")
    return item, list_type or "shopping"


# A list named by the user ("my chores list"): one to three words, none of them glue, then "list". Tried AFTER the
# known list names, so "shopping list" stays the shopping type.
_LIST_GLUE = (
    r"(?:the|my|our|your|their|his|her|a|an|this|that|these|those|other|new|current|same|whole|entire|any|every"
    r"|from|off|on|in|of|to|into|onto|out)"
)
# An item that only POINTS ("complete it on the list"): a pronoun is not an item - a substring match would tick off
# whatever happens to contain it.
_POINTING_ITEMS = frozenset({"it", "that", "this", "them", "those", "these", "one", "something", "everything", "all"})
_NAMED_LIST_RE = rf"(?P<lname>(?!{_LIST_GLUE}\b)[a-z0-9']+(?:\s+(?!{_LIST_GLUE}\b)[a-z0-9']+){{0,2}})\s+list"
_KNOWN_LIST_RE = (
    r"(?P<list>shopping list|grocery list|groceries|work list|personal list|list|task list|todo list|to[- ]do list"
    r"|tasks|todos)"
)
_LIST_TARGET_RE = rf"(?:the\s+|my\s+|our\s+|this\s+|that\s+)?(?:{_KNOWN_LIST_RE}|{_NAMED_LIST_RE})\b"


def _list_target(match: "re.Match[str]") -> tuple[str, str]:
    """(list_type, list_name) from a ``_LIST_TARGET_RE`` match: a known list gives its type, a named list ("chores")
    gives its name, unless the name IS a known type ("todo list")."""
    groups = match.groupdict()
    name = (groups.get("lname") or "").strip().lower()
    if name:
        # "the grocery shopping list" / "my todo list" is a TYPED list, not one named "grocery shopping".
        list_type = LIST_TYPE_ALIASES.get(name, "") or _list_type_from_text(f" {name} ")
        return (list_type, "") if list_type else ("", name)
    phrase = f" {re.sub(r'[- ]+', ' ', (groups.get('list') or '').lower())} "
    return (_list_type_from_text(phrase) or ("shopping" if "grocery" in phrase else "")), ""


def _effective_list_type(list_type: str, list_name: str) -> tuple[str, bool]:
    """(effective type, explicit?) for a parsed list target: nothing named = the "shopping" default, but explicit=False so the
    resolver can still prefer the card in context; a NAMED list ("my chores list") carries no type default."""
    return (list_type or ("" if list_name else "shopping")), bool(list_type)


def _list_remove_from_text(message: str) -> tuple[str, str, str] | None:
    """(item, list_type, list_name) for "take/remove/delete X off|from|out of <list>", and - ending the turn - for
    "delete X in <list>" / "remove X on <list>" (HA's phrasings; they used to be answered with a list READ). A question
    or statement ABOUT removing ("can I remove milk from my list?", "I was going to remove ...") deletes nothing."""
    if command_shapes.asks_or_mentions(message, destructive=True):
        return None
    match = re.search(
        rf"\b(?:take|remove|delete|drop)\s+(?P<item>.+?)\s+(?:off|from|out of)\s+{_LIST_TARGET_RE}",
        message,
        re.IGNORECASE,
    ) or re.search(
        rf"\b(?:take|remove|delete|drop)\s+(?P<item>.+?)\s+(?:on|in)\s+{_LIST_TARGET_RE}\s*[.!?]*\s*$",
        message,
        re.IGNORECASE,
    )
    if not match:
        return None
    item = _clean_action_text(match.group("item"))
    if not item or item.lower() in _POINTING_ITEMS or not command_shapes.plain_list_item(item):
        return None
    list_type, list_name = _list_target(match)
    return item, list_type, list_name   # "" = no list named (a card in context, else the default list, decides)


# "is milk on the shopping list" / "do we have eggs on the list": a YES/NO question about one item, not a list read.
@lru_cache(maxsize=1)
def _list_contains_res() -> tuple["re.Pattern[str]", ...]:
    # Built on first use: _SHAPE_LEAD is defined further down, with the people shapes.
    # A tag after the list ("…on the list, right?", "…on the list yet", "…please") is not part of the question.
    tag = r"(?:[\s,]+(?:right|yet|as\s+well|too|please|again|now|then|zoe|already|still))*\s*$"
    return (
        re.compile(_SHAPE_LEAD + r"(?:is|are)\s+(?:there\s+)?(?:still\s+)?(?:any\s+|some\s+)?(?P<item>.+?)\s+(?:on|in)\s+"
                   + _LIST_TARGET_RE + tag),
        re.compile(_SHAPE_LEAD + r"(?:do|did|have)\s+(?:we|i)\s+(?:(?:already|still)\s+)?(?:got|have|put|add|added)\s+"
                   r"(?:any\s+|some\s+)?(?P<item>.+?)\s+(?:on|in|to)\s+" + _LIST_TARGET_RE + tag),
        # "milk's on the list, right?" / "milk is on the list, isn't it"
        re.compile(_SHAPE_LEAD + r"(?P<item>[a-z0-9' -]+?)(?:'s|\s+is|\s+are)\s+(?:still\s+|already\s+)?(?:on|in)\s+"
                   + _LIST_TARGET_RE + r"(?:[\s,]+(?:right|isn't\s+it|aren't\s+they|yeah|yes))+\s*$"),
    )


def _list_contains_from_text(text: str) -> tuple[str, str, str] | None:
    """(item, list_type, list_name) for a membership question; ``text`` is the classifier's normalised text."""
    t = text.strip().rstrip("?").strip()
    for pattern in _list_contains_res():
        match = pattern.search(t)
        if not match:
            continue
        from list_service import clean_item_text, is_plausible_item

        # "is milk STILL / ALREADY on the list": the adverb is about the question, not part of the item.
        raw_item = re.sub(r"(?:\s+(?:still|already|even|actually|definitely|really|also|left|remaining|anymore|any\s+more))+$", "",
                          match.group("item").strip())
        raw_item = re.sub(r"^(?:still|already|even|actually|definitely|really|also)\s+", "", raw_item)
        item = clean_item_text(_clean_action_text(raw_item))
        if not item or not is_plausible_item(item) or not command_shapes.plain_list_item(item):
            return None
        list_type, list_name = _list_target(match)
        return item, list_type, list_name
    return None


def _list_complete_from_text(message: str) -> tuple[str, str, bool, str] | None:
    """Parse a check-off / un-check command (from a tapped row or voice).

    Returns (item, list_type, completed, list_name) where completed=True means "tick it off".
    Tap rows emit "check off X on the shopping list" / "uncheck X on the shopping
    list"; this also catches natural forms ("tick off bread", "mark eggs as done",
    "cross milk off the list", "complete X on my chores list", "check X off from my list").
    Direction is explicit so a tap never guesses wrong.
    """
    if command_shapes.asks_or_mentions(message, destructive=True):
        return None  # "did you check milk off my list?" / "would you like to complete ..." tick nothing
    on_tail = r"(?:\s+(?:on|from|in)\s+" + _LIST_TARGET_RE + r")?\s*[.!]*\s*$"
    off_tail = r"\s+off(?:\s+(?:from\s+|of\s+)?" + _LIST_TARGET_RE + r")?\s*[.!]*\s*$"

    def _finish(match: "re.Match[str]", completed: bool) -> tuple[str, str, bool, str] | None:
        item = _clean_action_text(match.group("item"))
        if not item or item.lower() in _POINTING_ITEMS or not command_shapes.plain_list_item(item):
            return None
        list_type, list_name = _list_target(match)
        return item, list_type, completed, list_name

    # Restore / un-check FIRST so "uncheck X" is never read as "check X".
    match = re.search(r"\b(?:uncheck|un-?tick|unmark|undo|put back)\s+(?P<item>.+?)" + on_tail, message, re.IGNORECASE)
    if match:
        result = _finish(match, False)
        if result:
            return result
    # "mark X (as) done/complete".
    match = re.search(r"\bmark\s+(?P<item>.+?)\s+(?:as\s+)?(?:done|complete|completed)\b" + on_tail, message, re.IGNORECASE)
    if match:
        result = _finish(match, True)
        if result:
            return result
    # "check/tick/cross off X [on the LIST]".
    match = re.search(r"\b(?:check|tick|cross)\s+off\s+(?P<item>.+?)" + on_tail, message, re.IGNORECASE)
    if match:
        result = _finish(match, True)
        if result:
            return result
    # "check/tick/cross X off [the LIST]".
    match = re.search(r"\b(?:check|tick|cross)\s+(?P<item>.+?)" + off_tail, message, re.IGNORECASE)
    if match:
        result = _finish(match, True)
        if result:
            return result
    # "complete X on my chores list" - the list is REQUIRED here ("complete the form" is not a list command).
    match = _command_shaped(message, "complete|finish")
    if match:
        match = re.search(r"\b(?:complete|finish)\s+(?P<item>.+?)\s+(?:on|from|in)\s+" + _LIST_TARGET_RE
                          + r"\s*[.!]*\s*$", message[match.start():], re.IGNORECASE)
        if match:
            result = _finish(match, True)
            if result:
                return result
    return None


def _contextual_list_remove_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str] | None:
    if _context_domain(context) != "lists":
        return None
    match = re.search(r"\b(?:take|remove|delete|drop)\s+(?P<item>.+?)\s*$", message, re.IGNORECASE)
    if not match:
        return None
    if re.search(r"\b(?:off|from|out of)\s+", message, re.IGNORECASE):
        return None
    item = _clean_action_text(match.group("item"))
    if not item or item.lower() in {"item", "something", "this", "that", "it"} or not command_shapes.plain_list_item(item):
        return None
    _list_id, list_type = _context_list_hint(context)
    return item, list_type or "shopping"


def _contextual_list_add_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str] | None:
    if _context_domain(context) != "lists":
        return None
    match = re.search(r"\badd\s+(?P<item>.+?)\s*$", message, re.IGNORECASE)
    if not match:
        return None
    if re.search(r"\b(?:at|for)\s+\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?\b", message, re.IGNORECASE):
        return None
    if re.search(r"\bto\s+", message, re.IGNORECASE):
        return None
    # The SAME item validation as _list_add_from_text: a context follow-up must not store a whole sentence or a vague noun
    # just because a list card is open (review, #2004).
    from list_service import clean_item_text, is_plausible_item

    item = clean_item_text(_clean_action_text(match.group("item")))
    if not item or item.lower() in {"item", "something", "this", "that"} or not is_plausible_item(item):
        return None
    _list_id, list_type = _context_list_hint(context)
    return item, list_type or "shopping"


def _calendar_delete_from_text(message: str, context: dict[str, Any] | None) -> str | None:
    """Parse 'delete/remove/cancel <event> from my calendar' (or contextual).

    The target is GREEDY (``.+``) so the delimiter binds to the LAST
    'from/off/out of … calendar/schedule/agenda' — a title that itself contains
    that phrase (e.g. 'Away from schedule') stays intact instead of being
    truncated to 'Away'. The tap-generated query always appends the anchor last,
    so greedy resolves to the whole real target.
    """
    match = re.search(
        r"\b(?:delete|remove|cancel)\s+(?P<target>.+)\s+(?:from|off|out of)\s+(?:the\s+|my\s+)?(?:calendar|schedule|agenda)\b",
        message,
        re.IGNORECASE,
    )
    if match:
        target = _clean_action_text(match.group("target"))
        return target or None
    if _context_domain(context) != "calendar":
        return None
    ctx_match = re.search(r"\b(?:delete|remove|cancel)\s+(?P<target>.+?)\s*$", message, re.IGNORECASE)
    if not ctx_match:
        return None
    target = _clean_action_text(ctx_match.group("target"))
    return target or None


def _list_edit_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str] | None:
    """Parse 'edit <item> on/from my <list>' (or contextual 'edit <item>') tap-to-edit utterances."""
    match = re.search(
        r"\bedit\s+(?P<item>.+?)\s+(?:on|in|from)\s+(?:the\s+|my\s+)?(?P<list>shopping list|grocery list|groceries|work list|personal list|list|task list|todo list|tasks|todos)\b",
        message,
        re.IGNORECASE,
    )
    if match:
        item = _clean_action_text(match.group("item"))
        list_phrase = f" {match.group('list').lower()} "
        list_type = _list_type_from_text(list_phrase) or ("shopping" if "grocery" in list_phrase else "")
        if item:
            return item, list_type or "shopping"
        return None
    if _context_domain(context) != "lists":
        return None
    ctx_match = re.search(r"\bedit\s+(?P<item>.+?)\s*$", message, re.IGNORECASE)
    if not ctx_match:
        return None
    item = _clean_action_text(ctx_match.group("item"))
    if not item or item.lower() in {"item", "this", "that", "it"}:
        return None
    _list_id, list_type = _context_list_hint(context)
    return item, list_type or "shopping"


# ── Correcting a list item: "change noodles to rice noodles", "that should be X, not Y", "spell it X" ─────────────────────
# Words that make "change the <noun> to <value>" a command about something else (a timer, a light, a setting), not a list item.
_NOT_LIST_NOUNS = frozenset({
    "timer", "timers", "alarm", "alarms", "light", "lights", "lamp", "volume", "brightness", "temperature", "thermostat", "music",
    "song", "track", "playlist", "radio", "channel", "name", "voice", "reminder", "reminders", "event", "meeting", "appointment",
    "calendar", "time", "date", "day", "setting", "settings", "password", "pin", "mode", "colour", "color", "speaker", "fan", "tv",
    "heating", "cooling", "ac", "aircon", "wallpaper", "background", "theme", "language", "wake", "word", "scene", "input", "source",
    "address", "number", "email", "birthday", "schedule", "it", "that", "this", "everything", "all",
})
_VALUE_LIKE_RE = re.compile(r"^\W*\d|\b(?:minutes?|mins?|hours?|seconds?|degrees?|percent|am|pm|o'?clock)\b|%", re.IGNORECASE)
_NO_PREPOSITION_TAIL_RE = re.compile(r"\b(?:on|in|from|at|for|with)\s+(?:the|my|our|a|an)\b", re.IGNORECASE)
_RENAME_RE = re.compile(
    rf"\b(?:change|rename|correct)\s+(?P<old>.+?)\s+(?:to|into)\s+(?P<new>.+?)(?:\s+(?:on|in|from)\s+{_LIST_TARGET_RE})?\s*[.!?]*\s*$",
    re.IGNORECASE,
)
_SHOULD_BE_NOT_RE = re.compile(
    # ANCHORED at the start (after polite lead-ins): "are you sure that should be X, not Y" / "she said it should be X, not Y"
    # are questions and reported speech, not commands.
    rf"^\W*(?:(?:please|hey|zoe|no|nope|oops|sorry|actually|wait|and|but|so|well|ok|okay)\W+)*(?:it|that|this)\s+should\s+(?:be|say|read)\s+(?P<new>.+?)[,\s]+not\s+(?P<old>.+?)"
    rf"(?:\s+(?:on|in|from)\s+{_LIST_TARGET_RE})?\s*[.!?]*\s*$",
    re.IGNORECASE,
)
# "no, rice noodles" / "no, it's rice noodles": a correction ONLY of the item just added AND only when it resembles it (guard).
_CORRECT_NO_RE = re.compile(
    r"^\W*(?:no|nope|oops|sorry|wait|actually)\b[\s,.!]*(?:(?:it'?s|its|that'?s|thats|it\s+is|i\s+meant|i\s+mean|i\s+said)\s+)?(?P<new>.+?)\s*[.!?]*$",
    re.IGNORECASE,
)
# Explicit phrasings need no resemblance: nothing else says "spell it" / "I meant" about a list.
_CORRECT_EXPLICIT_RE = re.compile(
    r"^\W*(?:i\s+(?:meant|mean)|spell\s+(?:it|that|this)|(?:it|that|this)\s+should\s+(?:be|say|read)|make\s+(?:it|that)\s+say)\s+"
    r"(?P<new>.+?)\s*[.!?]*$",
    re.IGNORECASE,
)
_CORRECT_STOP_LEADS = frozenset({
    "thanks", "thank", "that's", "thats", "nothing", "nope", "stop", "cancel", "never", "nevermind", "not", "please", "wait",
    "sorry", "ok", "okay", "yes", "yeah", "no", "don't", "dont", "do", "i", "i'm", "im", "you", "what", "why", "how", "where",
    "when", "who", "go", "turn", "set", "play", "add", "remove", "delete", "take", "show", "tell", "open", "close", "pause",
    "resume", "skip", "call", "to", "it", "it's", "its", "that", "this", "the", "a", "an", "my", "we", "he", "she", "they",
})


def _clean_rename_text(value: str) -> str:
    """:func:`_clean_action_text` that keeps a leading possessive "my" (only the/a/an are dropped)."""
    text = re.sub(r"\s+", " ", value or "").strip(" .")
    return re.sub(r"^(?:the|a|an)\s+", "", text, flags=re.IGNORECASE).strip()


def _rename_item_operands(old_raw: str, new_raw: str, *, list_named: bool) -> tuple[str, str] | None:
    from list_service import clean_item_text, is_plausible_item

    # A possessive is part of the item's words ("my passport" is not "passport"): kept here, and the store tries the exact form first
    # and only then the stripped one (``list_service.rename_item_on_list``).
    old = clean_item_text(_clean_rename_text(re.sub(r"^(?:the\s+)?item\s+", "", old_raw.strip(), flags=re.IGNORECASE)))
    new = clean_item_text(_clean_rename_text(new_raw))
    if not old or not new or not is_plausible_item(new) or not command_shapes.plain_list_item(old) \
            or not command_shapes.plain_list_item(new) or old.lower() in _POINTING_ITEMS:
        return None
    if not list_named:
        # No list was named: be sure this is about a LIST item, not "change the timer to ten minutes".
        if set(re.findall(r"[a-z']+", f"{old} {new}".lower())) & _NOT_LIST_NOUNS \
                or _VALUE_LIKE_RE.search(new) or _NO_PREPOSITION_TAIL_RE.search(new):
            return None
    return old, new


_TRAILING_POLITENESS_RE = re.compile(r"(?:[\s,;]+(?:please|zoe|thanks|thank\s+you|for\s+me|if\s+you\s+can))+\s*[.!?]*\s*$", re.IGNORECASE)


def _strip_trailing_politeness(message: str) -> str:
    """"change milk to oat milk, please" -> "change milk to oat milk": a courtesy tail is not part of the item."""
    return _TRAILING_POLITENESS_RE.sub("", message.strip()) or message.strip()


def _list_rename_from_text(message: str) -> tuple[str, str, str, str] | None:
    """(old, new, list_type, list_name) for "change|rename|correct X to Y [on the <list>]" and "that should be Y, not X". A
    question or statement ABOUT changing ("can I change milk to oat milk?", "what did I change") writes nothing."""
    if command_shapes.asks_or_mentions(message, destructive=True):
        return None
    message = _strip_trailing_politeness(message)
    head = _command_shaped(message, "change|rename|correct")
    match = _RENAME_RE.search(message[head.start():]) if head is not None else None
    if match is None:
        match = _SHOULD_BE_NOT_RE.match(message)
    if match is None:
        return None
    groups = match.groupdict()
    list_type, list_name = _list_target(match) if (groups.get("list") or groups.get("lname")) else ("", "")
    operands = _rename_item_operands(groups["old"], groups["new"], list_named=bool(list_type or list_name))
    if operands is None:
        return None
    return operands[0], operands[1], list_type, list_name


def _list_correct_last_from_text(message: str) -> tuple[str, bool] | None:
    """(new_text, guarded) for a correction of the item JUST ADDED: "spell it X", "I meant X", "that should be X", "no, X".
    Needs a recent add by someone (the resolver re-checks for the speaker); ``guarded`` = a bare "no, X", which also has to
    resemble the item just added."""
    from list_service import any_recent_add, clean_item_text, is_plausible_item

    if not any_recent_add():
        return None
    msg = _strip_trailing_politeness(message)
    match = _CORRECT_EXPLICIT_RE.match(msg)
    # Only "spell it X" is unambiguous about a list; "I meant X" / "that should be X" are ordinary speech ("I meant tomorrow"),
    # so they too must resemble the item just added.
    guarded = match is None or re.match(r"^\W*spell\b", msg, re.IGNORECASE) is None
    if match is None:
        match = _CORRECT_NO_RE.match(msg)
    if match is None:
        return None
    new = clean_item_text(_clean_rename_text(match.group("new")))     # a possessive is part of the item ("my passport")
    words = new.lower().split()
    # "my passport" is an item (the possessive is kept); a bare "my ..." lead is otherwise ordinary speech, so judge the word after it.
    lead = words[1] if len(words) > 1 and words[0] == "my" else (words[0] if words else "")
    if not new or len(words) > 4 or not is_plausible_item(new) or lead.strip(",;:") in _CORRECT_STOP_LEADS \
            or not command_shapes.plain_list_item(new):
        return None
    return new, guarded


def _calendar_edit_from_text(message: str, context: dict[str, Any] | None) -> str | None:
    """Parse 'edit <event title or time>' tap-to-edit utterances for calendar events."""
    match = re.search(r"\bedit\s+(?P<target>.+?)\s*$", message, re.IGNORECASE)
    if not match:
        return None
    if _context_domain(context) != "calendar" and not re.search(r"\b(calendar|schedule|event|appointment|meeting)\b", message, re.IGNORECASE):
        return None
    target = _clean_action_text(match.group("target"))
    return target or None


_HOUR_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
               "ten": 10, "eleven": 11, "twelve": 12}
_HOUR_WORD_RE = "|".join(_HOUR_WORDS)
# A time as people SAY it: "3pm", "9:30", "twelve o'clock", "nine thirty am", "noon". A bare number (no am/pm/o'clock) is
# only accepted by _parse_spoken_time when it is unambiguous (12 or 24-hour).
_TIME_ATOM = (
    r"(?:\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|o'?\s?clock)?"
    rf"|(?:{_HOUR_WORD_RE})(?:\s+(?:thirty|fifteen|forty[- ]?five))?\s*(?:o'?\s?clock|a\.?m\.?|p\.?m\.?)"
    r"|noon|midday)"
)
_EVENT_NOUNS = r"(?:meeting|appointment|event|call|catch[- ]?up|lunch|dinner|session|interview|class|lesson|check[- ]?up|booking)"
_DAY_PHRASE_RE = re.compile(
    r"\s*\b(?:(?:on|for)\s+)?(?:(?:next|this|coming)\s+)?(?:" + "|".join(_WEEKDAYS) + r"|today|tonight|tomorrow)\b",
    re.IGNORECASE,
)
_CREATE_VERBS = r"add|schedule|book|put|set\s*up|create|make"


def _parse_spoken_time(raw: str) -> str:
    """HH:MM for a spoken/numeric time, or "" when it is ambiguous ("at 9" with no am/pm). "three o'clock" with no meridiem
    is read the way appointments go: 1-6 -> afternoon, 7-11 -> morning, 12 -> noon."""
    s = re.sub(r"\s+", " ", (raw or "").strip().lower().replace(".", ""))
    if s in ("noon", "midday"):
        return "12:00"
    minute_words = {"thirty": 30, "fifteen": 15, "forty five": 45, "fortyfive": 45}
    m = re.match(rf"^(?P<h>{_HOUR_WORD_RE})(?: (?P<mw>thirty|fifteen|forty[- ]?five))? ?(?P<suffix>o'? ?clock|am|pm)$", s)
    if m:
        hour, minute, suffix = _HOUR_WORDS[m.group("h")], minute_words.get((m.group("mw") or "").replace("-", " "), 0), m.group("suffix")
    else:
        m = re.match(r"^(?P<h>\d{1,2})(?::(?P<m>\d{2}))? ?(?P<suffix>am|pm|o'? ?clock)?$", s)
        if not m:
            return ""
        hour, minute, suffix = int(m.group("h")), int(m.group("m") or 0), m.group("suffix") or ""
        if not suffix and 1 <= hour <= 11 and m.group("m") is None:
            return ""                          # "at 9": am or pm? ask, never guess (same rule as _parse_time)
    if hour > 23 or minute > 59:
        return ""
    if suffix == "pm" and hour < 12:
        hour += 12
    elif suffix == "am" and hour == 12:
        hour = 0
    elif suffix and suffix.startswith("o") and 1 <= hour <= 6:
        hour += 12
    return f"{hour:02d}:{minute:02d}"


#: ``SkybridgeIntent.query`` of an add whose date does not exist or cannot be read ("31 February", "the 14th"): nothing is written;
#: ``target_text`` is what Zoe says. Such a date never becomes today (issue 3119).
DATE_NOT_READ = "date_not_read"


def _calendar_create_day(message: str, default: date) -> tuple[date, str]:
    """``(day, "")`` a calendar ADD is filed on, or ``(default, what to ask)`` when a date was said that is not one real day. A
    written date (``calendar_when``) beats a weekday word; with none, the day words are read as they always were."""
    said = calendar_when.read(message, _today())
    if said.kind == calendar_when.READ:
        return said.day, ""
    if said.kind == calendar_when.ASK:
        return default, said.line
    spoken = _calendar_date_from_text(f" {re.sub(r'[.!?,;:]+$', '', message.lower().strip())} ", _today())
    if said.kind == calendar_when.UNSURE and (spoken is None or (said.nth and (spoken[1] != spoken[2] or spoken[1].day != said.nth))):
        return default, said.line      # "Friday the 14th" stands only when that Friday is the 14th
    return (spoken[1] if spoken else default), ""


def _event_title(raw: str, tail: str = "") -> str:
    """The event's title from the words around it: the date, the day phrase and the "to my calendar" destination dropped, the article
    stripped, and a noun-derived default ("a doctor's appointment") given a capital - "Doctor's appointment"."""
    title = _clean_action_text(raw)
    title = _DAY_PHRASE_RE.sub("", calendar_when.cut(title))
    title = re.sub(r"\s+(?:to|on|in|into)\s+(?:my\s+|the\s+)?(?:calendar|schedule|diary|agenda)\s*$", "", title, flags=re.IGNORECASE)
    tail = re.sub(r"^[\s.,;:!?]+|[\s.,;:!?]+$", "", calendar_when.cut(tail or ""))
    if re.match(r"(?:for|with|at|to|on|about|in)\b", tail, re.IGNORECASE):
        tail = tail[:1].lower() + tail[1:]          # "… 9 a.m. For work." -> "… for work" (the capital was STT's sentence break)
    if tail:
        title = f"{title} {tail}"
    title = re.sub(r"\s+(?:on|at|for|the|a|an|my)\s*$", "", re.sub(r"\s+", " ", title).strip(), flags=re.IGNORECASE)
    title = _clean_action_text(title)
    if title and re.search(rf"\b{_EVENT_NOUNS}\b", title, re.IGNORECASE) and title[0].islower():
        title = title[0].upper() + title[1:]
    return title


def _calendar_create_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str, int] | None:
    """"add/schedule/book X (on <day>) at <time>" and "what about a meeting <day> at <time>" -> (title, HH:MM, day_offset). The
    day is resolved by the caller from the same text, plus ``day_offset`` (1 for the small hours of "2 tonight"). A time that cannot be read, or no event cue at all, claims nothing."""
    text = re.sub(r"\s+", " ", message or "").strip()
    cue = re.search(r"\b(calendar|schedule|event|appointment|meeting)\b", text, re.IGNORECASE)
    if _context_domain(context) != "calendar" and not cue:
        return None
    head = _command_shaped(text, _CREATE_VERBS)
    tail = ""
    if head is not None:
        match = re.search(
            rf"\b(?:{_CREATE_VERBS})\s+(?P<title>.+?)\s+(?:at|for)\s+(?P<time>{_TIME_ATOM})\b",
            text[head.start():], re.IGNORECASE,
        )
    else:
        # "What about a meeting tomorrow at 9 a.m. for work" - a suggestion shaped like a request, with an event noun.
        match = re.match(
            rf"^(?:\W*(?:uh|um|okay|ok|so|and|well)\b\W*)*(?:what|how) about\s+(?:uh\s+|um\s+)?(?:at\s+)?"
            rf"(?P<title>.+?\b{_EVENT_NOUNS}\b.*?)\s+(?:at|for)\s+(?P<time>{_TIME_ATOM})\b(?P<tail>.*)$",
            text, re.IGNORECASE,
        )
        if match:
            tail = match.group("tail") or ""
    if not match:
        return None
    title = _event_title(match.group("title"), tail)
    # A timer / alarm / reminder is not a calendar event, whatever verb it follows ("schedule a timer for 10 tonight").
    if _NOT_A_CALENDAR_EVENT_RE.search(text):
        return None
    raw_time = match.group("time")
    resolved = _resolve_daypart_time(raw_time, _parse_spoken_time(raw_time), text)
    if resolved is None:
        return None
    target_time, day_offset = resolved
    return (title, target_time, day_offset) if title and target_time else None


_NOT_A_CALENDAR_EVENT_RE = re.compile(r"\b(?:timers?|alarms?|stopwatch|remind(?:ers?|s)?|remind\s+me)\b", re.IGNORECASE)
_NIGHT_RE = re.compile(r"\b(?:tonight|night)\b", re.IGNORECASE)
_EVENING_RE = re.compile(r"\bevening\b", re.IGNORECASE)
_MORNING_RE = re.compile(r"\bmorning\b", re.IGNORECASE)


def _raw_hour_minute(raw: str) -> tuple[int, int] | None:
    """The hour and minute AS SPOKEN ("two o'clock" -> 2, never the afternoon reading), or None when it is not a plain hour."""
    s = re.sub(r"\s+", " ", (raw or "").strip().lower().replace(".", ""))
    m = re.match(rf"^(?P<h>{_HOUR_WORD_RE})(?: (?P<mw>thirty|fifteen|forty[- ]?five))? ?(?:o'? ?clock)?$", s)
    if m:
        minutes = {"thirty": 30, "fifteen": 15, "forty five": 45, "fortyfive": 45}
        return _HOUR_WORDS[m.group("h")], minutes.get((m.group("mw") or "").replace("-", " "), 0)
    m = re.match(r"^(\d{1,2})(?::(\d{2}))? ?(?:o'? ?clock)?$", s)
    if m and int(m.group(2) or 0) < 60:
        return int(m.group(1)), int(m.group(2) or 0)
    return None


def _resolve_daypart_time(raw_time: str, parsed: str, text: str) -> tuple[str, int] | None:
    """``(HH:MM, day_offset)`` for a time the words place in a part of the day, ``(parsed, 0)`` when they do not, ``None`` when
    the time cannot be placed (the turn is not claimed as a create).

    No am/pm and no noon/midday in the time itself, then the day-part word decides the 12-hour reading:
    * tonight / night: 6-11 -> that hour in the evening, TODAY ("11 tonight" 23:00); 12 and 1-5 are the small hours - they
      are the NEXT date's 00:00-05:00 ("2 o'clock tonight" is not 14:00 today), offset +1.
    * evening: 1-11 -> pm ("5 this evening" 17:00); 12 is not an evening time (None).
    * morning: 1-11 -> am AS SPOKEN ("3 o'clock in the morning" 03:00, not the afternoon reading a bare o'clock gets); 12 None.
    Anything else (explicit am/pm, noon, midday, 24-hour, no day-part word) is left to ``_parse_spoken_time``."""
    if re.search(r"[ap]\.?m\b|noon|midday", raw_time, re.IGNORECASE):
        return parsed, 0
    night, evening, morning = bool(_NIGHT_RE.search(text)), bool(_EVENING_RE.search(text)), bool(_MORNING_RE.search(text))
    if not (night or evening or morning):
        return parsed, 0
    if sum((night, evening, morning)) > 1:
        return None                                            # "tomorrow morning ... tonight": contradictory, ask
    hm = _raw_hour_minute(raw_time)
    if hm is None:
        return (parsed, 0) if parsed else None                # unplaceable
    hour, minute = hm
    if not 1 <= hour <= 12:
        return (f"{hour:02d}:{minute:02d}", 0) if hour <= 23 else None      # 24-hour ("18:30 tonight")
    if night:
        if 6 <= hour <= 11:
            return f"{hour + 12:02d}:{minute:02d}", 0
        return f"{hour % 12:02d}:{minute:02d}", 1
    if evening:
        return (f"{hour + 12:02d}:{minute:02d}", 0) if hour < 12 else None
    return (f"{hour:02d}:{minute:02d}", 0) if hour < 12 else None


# ── Time RANGES: "add work to my calendar from 9am to 6pm" (live 2026-11-03: booked ALL-DAY and read back "Added work to your
# calendar today." - the timed parser needs "at|for <time>", so the no-time fallback took the title and dropped the range).
# A range atom also accepts a bare hour ("9 to 5", "from nine till six"): the PAIR is the evidence a single bare "at 9" lacks.
_RANGE_ATOM = (
    r"(?:\d{1,2}(?::\d{2})?(?:\s*(?:a\.?m\.?|p\.?m\.?|o'?\s?clock))?"
    rf"|(?:{_HOUR_WORD_RE})(?:\s+(?:thirty|fifteen|forty[- ]?five))?(?:\s*(?:o'?\s?clock|a\.?m\.?|p\.?m\.?))?"
    r"|noon|midday)"
)
_RANGE_RE = (
    rf"(?:\b(?P<lead>from|between)\s+)?(?<![\w:])(?P<t1>{_RANGE_ATOM})(?![\w:])\s*"
    rf"(?P<sep>-|–|—|\bto\b|\btill\b|\btil\b|\buntil\b|\bthrough\b|\band\b)\s*(?P<t2>{_RANGE_ATOM})(?![\w:])"
)
_CALENDAR_DEST_RE = r"(?:to|on|in|into)\s+(?:my\s+|the\s+)?(?:calendar|schedule|diary|agenda)"
RANGE_END_BEFORE_START = "range_end_before_start"


def _range_atom(raw: str) -> tuple[int, int, str] | None:
    """(hour, minute, meridiem) for one range end: meridiem "am" / "pm" / "noon" / "" (not said; o'clock says nothing about it)."""
    s = re.sub(r"\s+", " ", (raw or "").strip().lower().replace(".", ""))
    if s in ("noon", "midday"):
        return 12, 0, "noon"
    mer = ""
    m = re.search(r"\s?(am|pm)$", s)
    if m:
        mer, s = m.group(1), s[:m.start()].strip()
    s = re.sub(r"\s?o'? ?clock$", "", s).strip()
    m = re.match(rf"^(?P<h>{_HOUR_WORD_RE})(?: (?P<mw>thirty|fifteen|forty[- ]?five))?$", s)
    if m:
        hour = _HOUR_WORDS[m.group("h")]
        minute = {"thirty": 30, "fifteen": 15}.get(m.group("mw") or "", 45 if m.group("mw") else 0)
    else:
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?$", s)
        if not m:
            return None
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if hour > 23 or minute > 59 or (mer and not 1 <= hour <= 12):
        return None
    return hour, minute, mer


def _range_explicit(hour: int, mer: str) -> int | None:
    """The 24-hour hour when the words fix it (am/pm, noon, or a 24-hour clock), else None."""
    if mer == "noon":
        return 12
    if mer == "pm":
        return hour % 12 + 12
    if mer == "am":
        return hour % 12
    return hour if hour == 0 or hour > 12 else None


def _resolve_time_range(raw1: str, raw2: str, text: str) -> tuple[str, str] | str | None:
    """("HH:MM", "HH:MM") for a spoken range, RANGE_END_BEFORE_START when the words put the end at or before the start, None when
    an end cannot be read. A side without am/pm takes the reading that fits the other: "9am to 6" ends at 18:00, "9 to 6pm" starts
    at 09:00. Neither said: a day-part word decides the start ("from 7 to 9 tonight"), else the way appointments go (7-11
    morning, 12 noon, 1-6 afternoon), and the end is the first reading after it ("9 to 5" is 09:00-17:00)."""
    a, b = _range_atom(raw1), _range_atom(raw2)
    if a is None or b is None:
        return None
    (h1, m1, mer1), (h2, m2, mer2) = a, b
    s, e = _range_explicit(h1, mer1), _range_explicit(h2, mer2)
    if s is None and e is not None:
        fits = [c for c in (h1 % 12, h1 % 12 + 12) if c * 60 + m1 < e * 60 + m2]
        if not fits:
            return RANGE_END_BEFORE_START
        s = max(fits)
    elif s is None:
        night, evening, morning = bool(_NIGHT_RE.search(text)), bool(_EVENING_RE.search(text)), bool(_MORNING_RE.search(text))
        if sum((night, evening, morning)) > 1:
            return None
        if night or evening:
            s = h1 % 12 + 12
        elif morning:
            s = h1 % 12
        else:
            s = h1 if 7 <= h1 <= 12 else h1 % 12 + 12
    if e is None:
        later = [c for c in (h2 % 12, h2 % 12 + 12) if c * 60 + m2 > s * 60 + m1 and c < 24]
        if not later:
            return RANGE_END_BEFORE_START
        e = min(later)
    if e * 60 + m2 <= s * 60 + m1:
        return RANGE_END_BEFORE_START
    return f"{s:02d}:{m1:02d}", f"{e:02d}:{m2:02d}"


def _calendar_range_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str, str] | None:
    """"add/schedule/book X (to my calendar) from <t1> to <t2>" (also "9 to 5", "9am-6pm", "between 9 and 5", "from 9 till 6")
    -> (title, start, end), with end RANGE_END_BEFORE_START when the range runs backwards. None claims nothing."""
    text = _strip_trailing_politeness(re.sub(r"\s+", " ", message or "").strip().rstrip(".!?"))
    if _context_domain(context) != "calendar" and not re.search(
            r"\b(calendar|schedule|diary|agenda|event|appointment|meeting)\b", text, re.IGNORECASE):
        return None
    head = _command_shaped(text, _CREATE_VERBS)
    if head is None or _NOT_A_CALENDAR_EVENT_RE.search(text):
        return None
    match = re.search(rf"\b(?:{_CREATE_VERBS})\s+(?P<title>.+?)\s+{_RANGE_RE}(?P<tail>.*)$", text[head.start():], re.IGNORECASE)
    if not match:
        return None
    if match.group("sep").lower() == "and" and (match.group("lead") or "").lower() != "between":
        return None                                        # "and" joins a range only after "between"
    if any(a <= head.start() + match.start("t1") < b for a, b in calendar_when.spans(text, _today())):
        return None                                        # "March 5 to 8": days, not five to eight o'clock
    tail = re.sub(rf"^\W*{_CALENDAR_DEST_RE}\b", "", match.group("tail") or "", flags=re.IGNORECASE)
    tail = re.sub(rf"\s*\b{_CALENDAR_DEST_RE}\b", "", _DAY_PHRASE_RE.sub("", tail), flags=re.IGNORECASE)
    if re.search(r"\d", tail):
        return None                                        # a date / time we would not read: not ours to drop
    # the date is read by the caller from the same words; it is not part of the title ("work on 14 November")
    title = _event_title(match.group("title"), tail)
    resolved = _resolve_time_range(match.group("t1"), match.group("t2"), text)
    if not title or resolved is None:
        return None
    if resolved == RANGE_END_BEFORE_START:
        return title, "", RANGE_END_BEFORE_START
    return title, resolved[0], resolved[1]


# A clock time in words the all-day fallback did not read: "at half past nine", "from 9 to 5", "9am", "noon", "six o'clock".
_CLOCK_LOOKING_RE = re.compile(
    rf"\b\d{{1,2}}:\d{{2}}\b|\b\d{{1,2}}\s*(?:a\.?m\b\.?|p\.?m\b\.?)|\bo'?\s?clock\b|\b(?:noon|midday|midnight)\b"
    rf"|\b(?:half|quarter)\s+(?:past|to)\b|\b(?:at|from|between|until|till|til)\s+(?:\d|(?:{_HOUR_WORD_RE})\b)"
    rf"|\b\d{{1,2}}\s*(?:-|–|to|till|until)\s*\d{{1,2}}\b"
    rf"|\b(?:morning|afternoon|evening)\b",
    re.IGNORECASE,
)
_DATE_LOOKING_RE = re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\b|\b(?:{MONTH_PATTERN})\b", re.IGNORECASE)


def _unread_when(title: str, remainder: str) -> bool:
    """True when the words carry a time (or a date) the all-day fallback would silently drop. Booking "work" all day and saying
    "Added work to your calendar today." to "add work to my calendar from 9am to 6pm" is a wrong record read back as a success;
    the turn goes on to the brain instead, which can ask."""
    if _CLOCK_LOOKING_RE.search(title) or _CLOCK_LOOKING_RE.search(remainder):
        return True
    rest = _DAY_PHRASE_RE.sub(" ", remainder)
    return (bool(_DATE_LOOKING_RE.search(rest)) and _calendar_date_from_text(f" {remainder.lower().strip()} ", _today()) is None
            and calendar_when.read(remainder, _today()).kind == calendar_when.NONE)


def _calendar_create_notime_from_text(message: str, context: dict[str, Any] | None) -> str | None:
    """A calendar add with NO time → an all-day event. Extract the title WITHOUT the
    trailing "to my/the calendar" so "add work to my calendar" is "work", not the
    whole phrase. Requires a calendar cue to avoid hijacking. Claims NOTHING when the
    words carry a time or date it did not read (``_unread_when``)."""
    if _context_domain(context) != "calendar" and not re.search(r"\bcalendar\b", message, re.IGNORECASE):
        return None
    match = re.search(
        r"\b(?:add|put|schedule|create)\s+(?P<title>.+?)\s+(?:to|on|in|into)\s+(?:my\s+|the\s+)?calendar\b",
        message,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"\b(?:add|create|new)\s+(?:a\s+)?(?:calendar\s+)?(?:event|appointment|meeting)\s+(?:called|named|titled|for)\s+(?P<title>.+?)\s*$",
            message,
            re.IGNORECASE,
        )
    if not match:
        return None
    title = _clean_action_text(match.group("title"))
    # belt-and-suspenders: strip any leftover "to/on my calendar" tail
    title = re.sub(r"\s+(?:to|on|in|into)\s+(?:my\s+|the\s+)?calendar\s*$", "", title, flags=re.IGNORECASE).strip()
    if _unread_when(title, message[match.end():]):
        return None
    return _clean_action_text(calendar_when.cut(title)) or title or None


#: ``SkybridgeIntent.query`` of a spoken move whose destination names a day or date the parser cannot apply ("to next week", "to Friday
#: evening"): nothing is written; Zoe asks instead of moving only the time.
MOVE_DESTINATION_UNCLEAR = "move_destination_unclear"
_MOVE_DAY_WORD_RE = re.compile(
    r"\b(?:" + "|".join(_WEEKDAYS) + r"|tomorrow|today|tonight|weekend|week|month|year|fortnight|" + MONTH_PATTERN
    + r"|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}(?:st|nd|rd|th))\b", re.IGNORECASE)
_MOVE_DAY_PHRASE_RE = re.compile(
    r"\b(?:(?:next|this|coming|on)\s+)*(?:" + "|".join(_WEEKDAYS) + r"|tomorrow|today|tonight)\b"
    r"|\b(?:on\s+)?(?:the\s+)?\d{1,2}(?:st|nd|rd|th)?(?:\s+of)?\s+(?:" + MONTH_PATTERN + r")(?:\s+\d{4})?\b"
    r"|\b\d{4}-\d{1,2}-\d{1,2}\b", re.IGNORECASE)
_MOVE_DATE_LEFTOVER_RE = re.compile(
    r"\b(?:\d{1,2}(?:st|nd|rd|th)|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}\s+(?:" + MONTH_PATTERN + r")|weekend|week|tomorrow|today|tonight|"
    + "|".join(_WEEKDAYS) + r")\b", re.IGNORECASE)
_NEXT_WEEKDAY_RE = re.compile(r"\bnext\s+(?:" + "|".join(_WEEKDAYS) + r")\b", re.IGNORECASE)
_MOVE_CLOCK_ONLY_RE = re.compile(r"^(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?$", re.IGNORECASE)


def _move_destination(dest: str, target: str, context: dict[str, Any] | None) -> tuple[str, date | None] | str | None:
    """What a spoken move's destination says: ``(time "HH:MM" or "" = keep the time, day or None = keep the day)``,
    ``MOVE_DESTINATION_UNCLEAR`` when it names a day/date (or leaves words) that cannot be applied, or None when it is no
    calendar destination at all ("to the kitchen")."""
    text = re.sub(r"\b(?:please|thanks|thank you)\b", " ", dest.strip(" .!?"), flags=re.IGNORECASE)
    day: date | None = None
    names_a_day = bool(_MOVE_DAY_WORD_RE.search(text))
    phrase = _MOVE_DAY_PHRASE_RE.search(text)
    if phrase:
        if _NEXT_WEEKDAY_RE.search(phrase.group(0)):
            return MOVE_DESTINATION_UNCLEAR      # "next Friday" is this coming Friday or the one after: ask, never pick
        _read, day = _phrase_day(phrase.group(0))
        text = text[:phrase.start()] + " " + text[phrase.end():]
    elif names_a_day:
        return MOVE_DESTINATION_UNCLEAR
    if day is None and names_a_day:
        return MOVE_DESTINATION_UNCLEAR
    if names_a_day and _MOVE_DAY_WORD_RE.search(text):      # a second day word ("Friday or Saturday", "Friday next week")
        return MOVE_DESTINATION_UNCLEAR
    rest = re.sub(r"\s+", " ", re.sub(r"\b(?:on|at|for|the|by|around)\b", " ", text, flags=re.IGNORECASE)).strip()
    if not rest:
        return ("", day) if day else None
    if not _MOVE_CLOCK_ONLY_RE.match(rest):
        return MOVE_DESTINATION_UNCLEAR if day else None
    clock = _parse_contextual_time(rest, target, context)
    if not clock:
        return MOVE_DESTINATION_UNCLEAR      # "to 25": it looks like a time and cannot be read - ask, never fall through
    return clock, day


def _calendar_update_from_text(message: str, context: dict[str, Any] | None) -> tuple[str, str, date | None] | tuple[str, str, str] | None:
    """``(target, time, day)`` for "move/change/reschedule <event> to <when>"; ``day`` is the new date (None = keep the event's day),
    or ``MOVE_DESTINATION_UNCLEAR`` (in the third slot, time "") when the destination names a day the parser cannot apply."""
    match = re.search(r"\b(?:change|move|reschedule)\s+(?P<target>.+)\s+to\s+(?P<dest>.+?)\s*$", message, re.IGNORECASE)
    if not match:
        return None
    if _context_domain(context) != "calendar" and not re.search(r"\b(calendar|schedule|event|appointment|meeting)\b", message, re.IGNORECASE):
        return None
    target = _clean_action_text(match.group("target"))
    dest = _move_destination(match.group("dest"), target, context)
    if dest is None:
        return None
    if dest == MOVE_DESTINATION_UNCLEAR:
        return target, "", MOVE_DESTINATION_UNCLEAR
    clock, day = dest
    return target, clock, day


def _birthday_from_text(text: str) -> str:
    match = re.search(
        rf"\b(?:birthday\s+is|birthday\s+on|born\s+on)\s+(?:the\s+)?(?P<day>\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?\s+(?P<month>{MONTH_PATTERN})\b",
        text,
        re.IGNORECASE,
    )
    if not match:
        return ""
    day = int(match.group("day"))
    month_name = match.group("month").lower()
    month = MONTHS.get(month_name)
    if not month:
        return ""
    try:
        target = date(2000, month, day)
    except ValueError:
        return ""
    return f"{target.day} {target.strftime('%B')}"


def _people_fact_from_text(message: str) -> tuple[str, str, str] | None:
    match = re.search(
        r"\bremember\s+(?:that\s+)?(?P<name>[a-z][a-z]+(?:\s+[a-z][a-z]+)?)\s+(?P<fact>(?:likes|loves|hates|prefers|birthday|born|has|is)\b.+)$",
        message.strip(),
        re.IGNORECASE,
    )
    if not match:
        return None
    raw_name = match.group("name").strip()
    first_word = raw_name.split()[0].lower()
    if first_word in {"a", "an", "the", "my", "our", "your", "his", "her", "their", "this", "that"}:
        return None
    name = raw_name.title()
    fact = match.group("fact").strip(" .")
    birthday = _birthday_from_text(fact)
    fact = re.sub(
        rf"\s*(?:and\s+)?(?:her|his|their)?\s*birthday\s+is\s+(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)?(?:\s+of)?\s+(?:{MONTH_PATTERN})\s*",
        " ",
        fact,
        flags=re.IGNORECASE,
    )
    fact = _clean_action_text(fact)
    return name, fact, birthday


def _people_filters_from_text(text: str) -> tuple[str, str, str]:
    context = next((value for value in PEOPLE_CONTEXTS if f" {value} " in text), "")
    circle = next((value for value in PEOPLE_CIRCLES if f" {value} " in text), "")
    query = ""
    match = re.search(r"\b(?:find|show|search for|look up)\s+(?:my\s+)?(?P<name>[a-z][a-z .'-]{1,80})\b", text)
    if match:
        candidate = match.group("name").strip()
        stop_words = {
            "people",
            "contact",
            "contacts",
            "person",
            "profile",
            "family",
            "friends",
            "work contacts",
            "personal contacts",
            "my contacts",
            "settings",
            "dashboard",
            "calendar",
            "weather",
            "list",
            "lists",
            "shopping list",
            "tasks",
        }
        if candidate not in stop_words and not candidate.endswith(" contacts"):
            query = candidate
    return query, context, circle


# Self-identity questions the panel should answer with an identity card rather
# than let fall through to the brain's fuzzy settings match. Kept deliberately
# tight (self-directed only): "who is <name>" and other people SEARCHES must not
# match here.
_IDENTITY_QUERY_RE = re.compile(
    r"\bwho\s+am\s+i\b"
    r"|\bwho(?:'s|\s+is)\s+(?:currently\s+)?(?:signed|logged)\s+in\b"
    r"|\b(?:what(?:'s|\s+is)|whats)\s+my\s+name\b"
    r"|\bam\s+i\s+(?:signed|logged)\s+in\b"
    r"|\bwho\s+do\s+you\s+think\s+i\s+am\b"
    r"|\bwho\s+are\s+you\s+talking\s+to\b"
)

# "what's my name" asks for the NAME, not for the sign-in state: the identity ask answers it as "Your name is <name>."
_IDENTITY_NAME_RE = re.compile(r"\b(?:what(?:'s|\s+is)|whats)\s+my\s+name\b")

# Surface the pending "add this known person as a contact" offers as tappable
# person_confirm cards (as opposed to a people SEARCH). Two shapes:
#   • noun phrases ("contact suggestions") — a distinctive ask, matched anywhere.
#   • verb phrases ("contacts to add") — ambiguous prefixes of directory queries
#     ("show contacts to add as friends" / "…to add to my family"), so they must
#     END the utterance to count. `text` is space-padded, hence \s*[?.!]*\s*$.
# This keeps a plain "show my contacts" (and qualified directory asks) on the
# directory branch below.
_PENDING_OFFERS_RE = re.compile(
    r"\b(?:contact suggestions|suggested contacts|pending contacts)\b"
    r"|\b(?:(?:new\s+)?contacts?\s+to\s+add|people\s+to\s+add|anyone\s+to\s+add"
    r"|who\s+(?:can|should)\s+i\s+add)\s*[?.!]*\s*$",
    re.IGNORECASE,
)

# People CREATE from a spoken/tapped command — the person_confirm card's Add button
# emits exactly these forms, so skybridge handles the create deterministically
# (rather than depending on the brain fallback). Matched against the ORIGINAL-case
# message so the contact name keeps its capitalisation. Name/relationship are
# captured up to the "as my" / "to contacts" delimiter (not a letter whitelist) so
# accented names ("José"), apostrophes ("mom's friend"), etc. all match.
_PEOPLE_CREATE_AS_RE = re.compile(
    r"^\s*(?:add|save|create)\s+(?P<name>.+?)\s+as\s+my\s+(?P<rel>.+?)\s*$",
    re.IGNORECASE,
)
_PEOPLE_CREATE_TO_RE = re.compile(
    r"^\s*(?:add|save|create)\s+(?P<name>.+?)(?:\s+as\s+my\s+(?P<rel>.+?))?"
    r"\s+to\s+(?:my\s+)?contacts\s*$",
    re.IGNORECASE,
)


# Zoe's speaking voice (the "Zoe's voice" settings card). SET is matched against
# the ORIGINAL-case message and anchored to the end so "set your voice to ember"
# captures just the name; SHOW is a deliberately tight vocabulary ("zoe's voice",
# "voice settings", "change your voice") so ordinary sentences containing the
# word "voice" fall through to the brain.
_VOICE_SET_RE = re.compile(
    r"\b(?:set|change|switch)\s+(?:zoe'?s?|your|the)\s+voice\s+to\s+"
    r"(?P<name>[A-Za-z0-9_ -]{2,40}?)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
_VOICE_SHOW_RE = re.compile(
    r"\bzoe'?s?\s+voice\b"
    r"|\bvoice\s+settings?\b"
    r"|\b(?:change|choose|pick|select)\s+(?:zoe'?s?|your)\s+voice\b",
    re.IGNORECASE,
)


# ── Command SHAPE for the people fast path ──────────────────────────────────
# The people branches used to claim a turn from a BARE KEYWORD anywhere in the
# utterance (" family", " friends", " person", " contact" …). Live 2026-09-28 the
# panel heard "I go down and I spend the weekends with him and just get updates
# from the family." and answered "I found 0 contacts." — a statement about
# Jason's life, answered as a directory query. Same class as #1150 (the fast
# path greedily claiming "add a journal entry"). These words are everyday
# vocabulary, so the people fast path now claims ONLY a command or a question:
# an imperative/interrogative anchored at the START of the utterance (after
# wake-word / filler / politeness), with the people noun as the verb's OBJECT.
# A declarative containing the word falls through to the brain.
#
# `_SHAPE_LEAD` eats what Moonshine actually puts in front of a command on the
# panel ("Hey, Zoe.", "Yeah.", "Sorry.", "Thank you. Hey, Zoe."). `text` in the
# classifier is lower-cased and space-padded with trailing punctuation stripped;
# internal punctuation survives, hence the `[\s,.!?]*` separators.
_SHAPE_LEAD = (
    r"^\s*(?:(?:hey|hi|hello|ok|okay|so|and|um|uh|oh|well|yeah|yes|sorry|please"
    r"|thanks|thank\s+you|bye|zoe|zoey)\b[\s,.!?]*)*"
)
_SHAPE_POLITE = (
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|please\s+"
    r"|(?:can|could|may)\s+i\s+"
    r"|i\s+(?:want|would\s+like)\s+to\s+|i'd\s+like\s+to\s+|i\s+wanna\s+"
    r"|let\s+me\s+|let's\s+)?"
)
# The people nouns, as WHOLE words: `(?!')` keeps "my family's place" out, and
# the trailing \b keeps "personal"/"persona"/"contacted" out (" person" used to
# match "personal" as a substring).
_PEOPLE_NOUN = (
    r"(?:people|contacts?|contact\s+list|directory|address\s+book"
    r"|family(?:\s+members)?|friends|person|profile)\b(?!')"
)
_PEOPLE_QUALIFIERS = r"(?:(?:work|personal|close|inner|best|old|new|other|family)\s+){0,2}"
_PEOPLE_DETERMINER = r"(?:(?:all\s+(?:of\s+)?)?(?:my|our|the|your|zoe's)\s+|all\s+)?"
# "see"/"get"/"go to"/"look at" are deliberately NOT here: "I want to see my
# family this weekend" and "I need to go to my family's" are life statements.
_PEOPLE_VERB = (
    r"(?:show|showing|list|open|find|search(?:\s+for)?|look\s+up|pull\s+up"
    r"|bring\s+up|display|view|browse|check|tell\s+me\s+about)"
)
_PEOPLE_DIRECTORY_ASK_RE = re.compile(
    "|".join(
        (
            # imperative: "show my family", "open people", "can you tell me about the contacts"
            _SHAPE_LEAD + _SHAPE_POLITE + _PEOPLE_VERB + r"\s+(?:(?:me|us)\s+)?"
            + _PEOPLE_DETERMINER + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN,
            # bare noun phrase as the whole turn: "contacts", "my family", "people"
            _SHAPE_LEAD + r"(?:my\s+|our\s+|the\s+)?" + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN + r"\s*$",
            # "who's in my family" / "who are my friends" / "who is in my contacts"
            _SHAPE_LEAD + r"who(?:'s|\s+is|\s+are|\s+do\s+i\s+have)\s+(?:in\s+)?(?:my|our)\s+"
            + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN,
            # "what contacts do I have" / "how many people are in my contacts"
            _SHAPE_LEAD + r"(?:what|which|how\s+many)\s+" + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN
            + r"\s+(?:do|did|have|are|is)\b",
            # "do I have any contacts"
            _SHAPE_LEAD + r"(?:do|have)\s+(?:i|we)\s+(?:have|got)\s+(?:any\s+)?" + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN,
            # "what's in my contacts" / "what are my contacts" — noun must END the turn,
            # so "what's my family doing this weekend" stays a conversation.
            _SHAPE_LEAD + r"(?:what's|whats|what\s+is|what\s+are)\s+(?:in\s+|on\s+)?(?:my|our|the)\s+"
            + _PEOPLE_QUALIFIERS + _PEOPLE_NOUN + r"\s*$",
            # "what's my name in contacts" / "is sarah in my contacts" — a question
            # that ENDS on the directory.
            _SHAPE_LEAD + r"(?:what|what's|whats|who|who's|is|are|does|do|how)\b.*\bin\s+(?:my\s+|the\s+)?"
            r"(?:contacts|contact\s+list|address\s+book|directory)\s*$",
        )
    )
)
# Person SEARCH by name ("find Sarah", "can you look up the plumber"): the verb
# must OPEN the turn, and "show" with a pronoun object ("show me the kitchen",
# "show you Tanika") is Zoe being shown something, not a contact search.
_PEOPLE_NAME_SEARCH_RE = re.compile(
    _SHAPE_LEAD + _SHAPE_POLITE
    + r"(?:find|search\s+for|look\s+up|show)\s+(?!(?:me|us|you|them|him|her|it)\b)(?:my\s+)?[a-z][a-z .'-]{1,80}\b"
)
# "remember that Sarah likes flowers" WRITES a fact, so it gets the same shape
# rule: a request to Zoe ("remember…", "can you remember…", "please remember…"),
# never a first-person memory of the speaker's own ("I remember that Sam is…",
# "I don't remember that Sarah has…").
_PEOPLE_FACT_SHAPE_RE = re.compile(
    _SHAPE_LEAD + r"(?:" + _SHAPE_POLITE + r"|i\s+(?:want|need)\s+you\s+to\s+)" + r"remember\b"
)


# The loose read fallbacks (kept loose on purpose: Moonshine drops leading wh-words, and the router veto covers a
# statement) match WHOLE WORDS, never a substring: " list" used to claim "are you always LISTening?" and read out a list.
_LIST_KEYWORD_RE = re.compile(r"\b(?:lists?|shopping|groceries|grocery|tasks|todos|to-dos)\b")
_CALENDAR_KEYWORD_RE = re.compile(
    r"\b(?:calendars?|schedules?|scheduled|events|appointments|agenda|happening)\b|\bwhat'?s\s+on\b"
)


def _is_people_directory_ask(text: str) -> bool:
    """True when ``text`` (classifier-normalised) is a command/question for the
    people directory, not a sentence that merely contains a people word."""
    return bool(_PEOPLE_DIRECTORY_ASK_RE.search(text))


def classify_skybridge_intent(
    message: str, context: dict[str, Any] | None = None, *, _filler_retry: bool = True, speaker: str | None = None
) -> SkybridgeIntent | None:
    """Classify only domains that Skybridge can resolve to real data cards."""
    raw_message = message or ""
    # Strip TRAILING sentence punctuation before matching. Moonshine punctuates
    # its transcripts — the live logs carry "Turn the light off." and "Please,
    # Zoe. Turn off the light." — and 22 patterns below anchor on end-of-string,
    # so a full stop silently defeats them. "turn the light off" classified as a
    # command while "turn the light off." fell through to a fallback that POSTed
    # to a non-existent entity and still said "Lights off."
    #
    # Only the trailing run is removed, so internal punctuation that patterns
    # genuinely rely on ("40%", "5:30", "dr. smith") is untouched. Two patterns
    # already carried a local `[.!]*` workaround for this — fixing it at the
    # source is what makes the other twenty safe.
    text = f" {re.sub(r'[.!?,;:]+$', '', raw_message.lower().strip())} "
    person_fact = _people_fact_from_text(raw_message) if _PEOPLE_FACT_SHAPE_RE.search(text) else None
    if person_fact:
        name, fact, birthday = person_fact
        return SkybridgeIntent(domain="people", action="remember_fact", person_name=name, fact_text=fact, birthday=birthday)
    # Alarms (flag-dark ZOE_ALARMS): "wake me at 7", "set an alarm for 6:30", "snooze". Before timers/calendar, which would
    # otherwise read "set an alarm for 7" as an event; the grammar is narrow and refuses questions and other kinds of alarm.
    if alarms.enabled():
        alarm_cmd = alarm_voice.parse(raw_message)
        if alarm_cmd is not None:
            return SkybridgeIntent(domain="alarm", action=alarm_cmd.action, target_time=alarm_cmd.time_hhmm, alarm=alarm_cmd)
    # Timers claim the phrase early so "set a 5 minute timer" isn't misread as a
    # calendar event ("set ... at a time").
    if re.search(r"\btimers?\b|\bcountdowns?\b", text):
        status = SkybridgeIntent(domain="timer", action="status")
        # A question or statement ABOUT a timer ("should I add 5 minutes to the timer?", "why did you cancel the
        # timer?") is answered with the timers' status - never a write.
        if command_shapes.asks_or_mentions(text):
            return status
        changing = command_shapes.asks_or_mentions(text, destructive=True)
        # DESTRUCTIVE timer commands act only on an ALLOW-LISTED shape (command_shapes.allowed_timer_*). Anything
        # change-like or cancel-like that is not on the list - an ordinal, "other", a subset, a qualified quantifier,
        # a negation, "except", a conjunction, an unknown word - is a status read, never a write. Before this, every
        # phrasing nobody had listed fell through to act (a new timer for "add 5 minutes to the timer", every timer
        # cancelled for "cancel every other timer").
        if command_shapes.timer_adjust(text) is not None or re.search(rf"\b{command_shapes.CHANGE_CUE}\b", text):
            adjust = None if changing else command_shapes.allowed_timer_adjust(text)
            if adjust is None:
                return status
            return SkybridgeIntent(domain="timer", action=adjust.direction, duration_seconds=adjust.seconds,
                                   title=adjust.target.label.title(), start_seconds=adjust.target.start_seconds)
        pause = command_shapes.timer_pause_resume(text)
        if pause is not None:  # never a write: answered honestly that Zoe can't pause
            action, target = pause
            return SkybridgeIntent(domain="timer", action=action, title=target.label.title(),
                                   start_seconds=target.start_seconds)
        if re.search(rf"\b{command_shapes.CANCEL_CUE}\b", text):
            allowed = None if changing else command_shapes.allowed_timer_cancel(text)
            if allowed is None:
                return status
            scope, target = allowed
            return SkybridgeIntent(domain="timer", action="cancel", query="" if scope == "one" else scope,
                                   title=target.label.title(), start_seconds=target.start_seconds)
        if re.search(r"\b(how (?:long|much)|left|remaining|status|check on|still going)\b", text):
            return status
        # "show/list my timers" is a status ask too. Without this, the query fell
        # through to the people fallback ("show my X" -> contact search) and the
        # dashboard Timers tile rendered an empty people directory (glass-verified).
        if re.search(r"\b(show|list|view|see|display|what)\b", text):
            return status
        duration = _parse_timer_duration(text)
        # Only CREATE for an explicit ask — a passing mention ("it's not the timer",
        # "the timer went off") must not spin one up. A duration or a start verb is
        # the cue; "set a timer" with no duration still defaults to 5 minutes.
        if duration or re.search(r"\b(set|start|make|create|run|new|put|begin)\b", text):
            return SkybridgeIntent(domain="timer", action="create", title=_parse_timer_label(text), duration_seconds=duration or 300)
    music_intent = _classify_music(text)
    if music_intent is not None:
        return _unless_delayed(music_intent, text, strict=True)
    # Zoe's speaking voice — matched early (the phrases are distinctive) so
    # "set your voice to ember" can't be misread as a calendar/list write.
    voice_set = _VOICE_SET_RE.search(raw_message)
    if voice_set:
        return SkybridgeIntent(domain="voice", action="set", query=voice_set.group("name").strip())
    if _VOICE_SHOW_RE.search(text):
        return SkybridgeIntent(domain="voice", action="show")
    calendar_update = _calendar_update_from_text(raw_message, context)
    if calendar_update:
        target, target_time, day = calendar_update
        if day == MOVE_DESTINATION_UNCLEAR:
            return SkybridgeIntent(domain="calendar", action="update_time", target_text=target, query=MOVE_DESTINATION_UNCLEAR)
        return SkybridgeIntent(domain="calendar", action="update_time", target_text=target, target_time=target_time,
                               start_date=day)
    list_add = _list_add_from_text(raw_message)
    if list_add:
        item, list_type = list_add
        return SkybridgeIntent(domain="lists", action="add_item", item_text=item, list_type=list_type)
    list_complete = _list_complete_from_text(raw_message)
    if list_complete:
        item, list_type, completed, list_name = list_complete
        list_type, explicit = _effective_list_type(list_type, list_name)
        return SkybridgeIntent(domain="lists", action="complete_item", item_text=item, list_type=list_type,
                               list_type_explicit=explicit, completed=completed, list_name=list_name)
    list_remove = _list_remove_from_text(raw_message)
    if list_remove:
        item, list_type, list_name = list_remove
        list_type, explicit = _effective_list_type(list_type, list_name)
        return SkybridgeIntent(domain="lists", action="remove_item", item_text=item, list_type=list_type,
                               list_type_explicit=explicit, list_name=list_name)
    list_rename = _list_rename_from_text(raw_message)
    if list_rename:
        old_item, new_item, list_type, list_name = list_rename
        list_type, explicit = _effective_list_type(list_type, list_name)
        return SkybridgeIntent(domain="lists", action="rename_item", item_text=old_item, target_text=new_item,
                               list_type=list_type, list_type_explicit=explicit, list_name=list_name)
    # "No, Friday" / "I meant tomorrow" also fit the list-correction shape: when the calendar answer just spoken is NEWER than the
    # list add, the words answer the calendar (the re-ask below); otherwise (older, or no fresh calendar answer) the list wins.
    list_correct = None if _calendar_reask_is_newer_than_list_add(raw_message, context, speaker) else _list_correct_last_from_text(raw_message)
    if list_correct:
        new_item, guarded = list_correct
        return SkybridgeIntent(domain="lists", action="correct_last_item", item_text=new_item, query="guard" if guarded else "")
    list_contains = _list_contains_from_text(text)
    if list_contains:
        item, list_type, list_name = list_contains
        return SkybridgeIntent(domain="lists", action="contains", item_text=item, list_type=list_type,
                               list_name=list_name)
    calendar_delete = _calendar_delete_from_text(raw_message, context)
    if calendar_delete:
        return SkybridgeIntent(domain="calendar", action="delete_event", target_text=calendar_delete)
    list_share = _list_share_from_text(raw_message, context)
    if list_share:
        return list_share
    list_create = _list_create_parts(raw_message, context)
    if list_create:
        list_name, list_type, list_items = list_create
        return SkybridgeIntent(domain="lists", action="create_list", list_name=list_name, list_type=list_type,
                               item_text=list_items)
    contextual_list_add = _contextual_list_add_from_text(raw_message, context)
    if contextual_list_add:
        item, list_type = contextual_list_add
        return SkybridgeIntent(domain="lists", action="add_item", item_text=item, list_type=list_type)
    contextual_list_remove = _contextual_list_remove_from_text(raw_message, context)
    if contextual_list_remove:
        item, list_type = contextual_list_remove
        return SkybridgeIntent(domain="lists", action="remove_item", item_text=item, list_type=list_type)
    list_edit = _list_edit_from_text(raw_message, context)
    if list_edit:
        item, list_type = list_edit
        return SkybridgeIntent(domain="lists", action="edit_item", item_text=item, list_type=list_type)
    calendar_edit = _calendar_edit_from_text(raw_message, context)
    if calendar_edit:
        return SkybridgeIntent(domain="calendar", action="edit_event", target_text=calendar_edit)
    calendar_range = _calendar_range_from_text(raw_message, context)
    if calendar_range:
        title, target_time, end_time = calendar_range
        start, ask = _calendar_create_day(raw_message, _context_calendar_date(context))
        if ask:
            return SkybridgeIntent(domain="calendar", action="create_event", title=title, query=DATE_NOT_READ, target_text=ask,
                                   target_time=target_time)
        if end_time == RANGE_END_BEFORE_START:
            # Read the words, but they run backwards ("from 6pm to 9am"): ask, never book a guess.
            return SkybridgeIntent(domain="calendar", action="create_event", title=title, query=RANGE_END_BEFORE_START,
                                   range_label=start.isoformat(), start_date=start, end_date=start)
        return SkybridgeIntent(domain="calendar", action="create_event", title=title, target_time=target_time,
                               end_time=end_time, range_label=start.isoformat(), start_date=start, end_date=start)
    calendar_create = _calendar_create_from_text(raw_message, context)
    if calendar_create:
        title, target_time, day_offset = calendar_create
        start, ask = _calendar_create_day(raw_message, _context_calendar_date(context))
        if ask:
            return SkybridgeIntent(domain="calendar", action="create_event", title=title, query=DATE_NOT_READ, target_text=ask,
                                   target_time=target_time)
        start += timedelta(days=day_offset)
        return SkybridgeIntent(domain="calendar", action="create_event", title=title, target_time=target_time, range_label=start.isoformat(), start_date=start, end_date=start)
    calendar_create_notime = _calendar_create_notime_from_text(raw_message, context)
    if calendar_create_notime:
        start, ask = _calendar_create_day(raw_message, _context_calendar_date(context))
        if ask:
            return SkybridgeIntent(domain="calendar", action="create_event", title=calendar_create_notime, query=DATE_NOT_READ,
                                   target_text=ask, all_day=True)
        return SkybridgeIntent(domain="calendar", action="create_event", title=calendar_create_notime, target_time="", all_day=True, range_label=start.isoformat(), start_date=start, end_date=start)
    # smart_home runs AFTER list/calendar parsing (so "add lights to the shopping
    # list" stays a list write) but BEFORE the generic clock/weather/people
    # fallbacks. Household-shared like clock/music — no identity gate.
    calendar_followup = _calendar_followup_intent(raw_message, context) or _calendar_reask_intent(raw_message, context)
    if calendar_followup is not None:
        return calendar_followup
    smart_home_intent = _smart_home_followup_intent(raw_message, context) or _classify_home(raw_message, text)
    if smart_home_intent is not None:
        return _unless_delayed(smart_home_intent, text)
    if (
        " clock " in text
        or re.search(r"\bwhat(?:'s| is)?\s+the\s+time\b", text)
        or re.search(r"\bwhat\s+time\s+is\s+it\b", text)
        or re.search(r"\bshow\s+(?:me\s+)?(?:the\s+)?time\b", text)
        or re.search(r"\bcurrent\s+time\b", text)
    ):
        return SkybridgeIntent(domain="clock", action="show")
    # A command-shaped WRITE ("add fix the gate to my to-do list", "remind me to check the weather") that no parser above
    # claimed is never answered with a weather / list READ (live 2026-10-12: "Lists has 2 items." and nothing added): it
    # falls through to the brain instead.
    write_led = _command_shaped(raw_message, _WRITE_VERB_RE) is not None
    weather_ask = None if write_led else classify_weather_ask(text)
    if weather_ask is not None:
        # query = what was asked for (high/low/rain/outlook/current), range_label = which day.
        return SkybridgeIntent(domain="weather", action=weather_ask.action, query=weather_ask.focus,
                               range_label=weather_ask.day)
    if not write_led and _LIST_KEYWORD_RE.search(text):
        list_type = _list_type_from_text(text)
        action = "overview" if re.search(r"\blists\b", text) else "show"
        return SkybridgeIntent(domain="lists", action=action, list_type=list_type)
    # A command-shaped CREATE ("schedule a meeting at midnight", "book a lunch at half past twelve tonight") whose time the
    # parser above could not place is not a calendar READ either: the bare "schedule" keyword used to answer it with today's
    # events. It goes on to the brain, which can ask.
    create_led = _command_shaped(raw_message, _CREATE_VERBS) is not None
    _cal_read = command_shapes.calendar_read_ask(raw_message) is not None
    if (not write_led and not create_led and (_cal_read or _CALENDAR_KEYWORD_RE.search(text))
            and not command_shapes.calendar_not_a_read(raw_message)):
        today = _today()
        parsed_range = (_calendar_weekend_range(text, today) or _calendar_month_range(text, today)
                        or (_calendar_this_week_range(text, today) if (_cal_read and not _CALENDAR_KEYWORD_RE.search(text)) else None)
                        or _calendar_date_from_text(text, today))
        if parsed_range is not None:
            label, start, end = parsed_range
            return SkybridgeIntent("calendar", "show", label, start, end)
        return SkybridgeIntent("calendar", "show", "today", today, today)
    if _IDENTITY_QUERY_RE.search(text) and not any(
        term in text for term in (" contact", " people", " directory", " profile")
    ):
        # "who am I" / "who's signed in" / "what's my name" — a self-directed
        # identity ask. Surfaces WHO Zoe thinks is speaking (an identity card),
        # not a fuzzy "AI Training" settings page. A people SEARCH ("who is
        # Sarah") does NOT match this pattern, a fact write ("my name is Sam")
        # is already claimed earlier by _people_fact_from_text, and an explicit
        # directory ask ("what's my name in contacts") yields to the people
        # branch below rather than being stolen by the leading identity phrase.
        return SkybridgeIntent(domain="people", action="identity",
                               query="name" if _IDENTITY_NAME_RE.search(text) else "")
    _create_match = _PEOPLE_CREATE_AS_RE.match(raw_message) or _PEOPLE_CREATE_TO_RE.match(raw_message)
    if _create_match:
        # "add Daniel as my brother" / "add Sarah to my contacts" — the
        # person_confirm card's Add button lands here, so the create is handled
        # deterministically server-side (not left to the brain fallback).
        _cname = " ".join(_create_match.group("name").split()).strip()
        _crel = (_create_match.groupdict().get("rel") or "").strip()
        return SkybridgeIntent(domain="people", action="create", person_name=_cname, relationship=_crel)
    if _PENDING_OFFERS_RE.search(text):
        # "any contacts to add?" / "show contact suggestions" — surface the
        # pending person_create offers as tappable Add cards, not a directory.
        return SkybridgeIntent(domain="people", action="pending_offers")
    if _is_people_directory_ask(text):
        # Command/question SHAPE only — never a bare keyword inside a statement
        # (see _PEOPLE_DIRECTORY_ASK_RE; live over-claim 2026-09-28).
        query, people_ctx, circle = _people_filters_from_text(text)
        if " family " in text and not query:
            query = "family"
        if " friends " in text and not query:
            query = "friend"
        return SkybridgeIntent(domain="people", action="show", query=query, context=people_ctx, circle=circle)
    if _PEOPLE_NAME_SEARCH_RE.search(text):
        query, people_ctx, circle = _people_filters_from_text(text)
        if query:
            return SkybridgeIntent(domain="people", action="show", query=query, context=people_ctx, circle=circle)
    if _filler_retry:
        # Nothing matched the words as said: try once more without politeness / wake words ("could you please ...
        # for me"), like HA's skip words. Only ever ADDS a claim - a phrase that already matched is untouched.
        bare = conversation_cues.strip_command_filler(raw_message)
        if bare != raw_message.strip():
            return classify_skybridge_intent(bare, context, _filler_retry=False, speaker=speaker)
    return None


# ── Router veto: the fast path defers to the two-stage router ───────────────
# The skybridge classifier is regex; the two-stage router (router_two_stage,
# ZOE_ROUTER_HEAD=active) is a trained domain head + grammar-constrained decoder.
# When both ran for a turn and the router did NOT pick a domain compatible with
# what Skybridge claimed — above all when it said `chat` — Skybridge must not
# answer deterministically: the turn goes on to the brain. Live 2026-09-28 the
# router said chat (head_conf 0.92, not gated) and the fast path still answered
# "I found 0 contacts." to a statement about Jason's family.
#
# Sentinels for ``resolve_skybridge_request(router_decision=...)``:
#   UNGATED          (default) the caller has no router turn — a touch tap, a card
#                    button re-issuing a command, the brain-tool card builder. No
#                    gate, no log. Behaviour unchanged.
#   None             a conversational turn whose router was off/failed — allow,
#                    logged as router_unavailable (today's behaviour).
#   dict             ``semantic_router.route()`` output for this turn.
UNGATED = object()

# Skybridge domain → the two-stage router domains that agree with it
# (router_two_stage.DOMAIN_TOOLS vocabulary). A Skybridge domain the router has
# no class for (``voice``) can never be agreed with, so it is never vetoed.
_ROUTER_AGREEING_DOMAINS: dict[str, frozenset[str]] = {
    "people": frozenset({"people"}),
    "calendar": frozenset({"calendar", "reminders"}),
    "lists": frozenset({"lists"}),
    "timer": frozenset({"timers"}),
    "clock": frozenset({"time"}),
    "weather": frozenset({"weather"}),
    "music": frozenset({"music"}),
    "smart_home": frozenset({"smart_home"}),
}


def router_veto_enabled() -> bool:
    """ZOE_SKYBRIDGE_ROUTER_VETO — default ON; ``false``/``0``/``off``/``no``
    restores the pre-2026-09-28 behaviour (Skybridge ignores the router)."""
    raw = (os.environ.get("ZOE_SKYBRIDGE_ROUTER_VETO", "1") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _router_agrees(intent: SkybridgeIntent, router_domain: str, router_tool: str | None = None) -> bool | None:
    """True/False when the router's verdict agrees with the Skybridge intent;
    None when the router has no class for this Skybridge domain."""
    allowed = _ROUTER_AGREEING_DOMAINS.get(intent.domain)
    if allowed is None:
        return None
    if intent.domain == "people" and intent.action == "remember_fact":
        # "remember that Sarah likes flowers" is the router's remember_fact tool.
        allowed = allowed | {"memory"}
    if intent.domain == "people" and intent.action == "identity" and router_tool == "recall_memory":
        # "what's my name" / "who am I" is a stored-fact READ, and the router files it under memory/recall_memory: a
        # compatible verdict, not a disagreement. Vetoing it sent the question to the brain (6-7 s on voice) while typed chat
        # answered it from the account in ~5 ms (live 2026-10-12). Only the READ tool: a memory/remember_fact verdict on the
        # same words is a write and still disagrees.
        allowed = allowed | {"memory"}
    return router_domain in allowed


# A reply to the new-list naming prompt is a NAME unless it OPENS with a
# hesitation/refusal marker (after optional filler). Deliberately narrow: "Things
# to do" and "Books I want to read" are real list names, so length, pronouns and
# verbs prove nothing — only a leading "actually…/wait/not now/never mind/…" does.
_NAMING_REFUSAL_RE = re.compile(
    r"^(?:(?:um|uh|hmm|well|oh|so|er)\b[\s,.!?]*)*"
    r"(?:actually|wait|hold\s+on|no|nope|never\s*mind|not\s+now|not\s+yet|cancel"
    r"|forget\s+it|let'?s\s+not|let'?s\s+wait|i\s+think\s+we\s+should\s+wait"
    r"|i'?ll\s+do\s+(?:it|that)\s+later|maybe\s+later|later|skip)\b",
    re.IGNORECASE,
)


def _is_naming_prompt_reply(intent: SkybridgeIntent, context: dict[str, Any] | None) -> bool:
    return (
        intent.domain == "lists"
        and intent.action == "create_list"
        and _context_domain(context) == "lists"
        and _context_action(context) == "create_list"
    )


def _looks_like_list_name(message: str) -> bool:
    """False only for a reply that opens with a hesitation/refusal marker
    (``_NAMING_REFUSAL_RE``); any other reply answers the naming prompt."""
    return not _NAMING_REFUSAL_RE.match((message or "").strip())


_READ_ACTIONS = frozenset({"show", "overview", "forecast", "current", "today"})
_WRITE_ACTIONS = frozenset({"add_item", "remove_item", "complete_item", "edit_item", "rename_item", "correct_last_item",
                            "create_list", "share_list", "unshare_list", "create_event", "update_time", "edit_event", "delete_event", "remember_fact", "create"})
# Domains holding the household's personal data: the only ones the unsure floor applies to (music / smart-home / timers
# keep the garbled-STT recovery - their worst case is a wrong song, not a wrong record).
_UNSURE_FLOOR_DOMAINS = frozenset({"calendar", "lists", "people"})


def _write_like_utterance(message: str, intent: SkybridgeIntent) -> bool:
    """True when the turn is a WRITE or reads like a garbled one: a write action, a write verb in the words, or a calendar
    turn carrying an "at <time>" clause ("Keynes pollutants in my calendar are at 12 o'clock" is a mis-heard "put an
    appointment in my calendar at 12 o'clock", whatever the keyword fallback made of it)."""
    if intent.action in _WRITE_ACTIONS:
        return True
    text = message or ""
    if re.search(rf"\b(?:{_WRITE_VERB_RE}|schedule|book)\b", text, re.IGNORECASE) and intent.action not in _READ_ACTIONS:
        return True
    return intent.domain == "calendar" and re.search(rf"\bat\s+{_TIME_ATOM}", text, re.IGNORECASE) is not None


def _unsure_floor(intent: SkybridgeIntent, message: str = "") -> float | None:
    """The router confidence an UNSURE (below the 0.5 chat gate) verdict must still reach for a WRITE-like turn on a personal-
    data domain to proceed, or None when no floor applies (a plain read keeps the garbled-STT recovery: "shammy my lists").
    ``ZOE_SKYBRIDGE_UNSURE_FLOOR_WRITE``, default 0.45; 0 turns the floor off."""
    if intent.domain not in _UNSURE_FLOOR_DOMAINS or not _write_like_utterance(message, intent):
        return None
    try:
        value = float(os.environ.get("ZOE_SKYBRIDGE_UNSURE_FLOOR_WRITE", 0.45))
    except ValueError:
        value = 0.45
    return value if value > 0 else None


_CALENDAR_NOUN_RE = re.compile(
    rf"\b(?:calendar|events?|appointments?|bookings?|meetings?|calls?|{_EVENT_NOUNS[3:-1]}|(?:my|the)\s+schedule)\b", re.IGNORECASE)


def _has_calendar_noun(message: str) -> bool:
    """A calendar NOUN in the words (meeting / appointment / event / booking / lunch / dinner / call ... / "my schedule"), not
    merely the verb "schedule": "schedule a timer for 10 tonight" has none. Timer / alarm / reminder phrasing never counts."""
    text = message or ""
    return bool(_CALENDAR_NOUN_RE.search(text)) and not _NOT_A_CALENDAR_EVENT_RE.search(text)


def _head_names_calendar(decision: dict[str, Any]) -> bool:
    """The router head's top class (or its non-chat shortlist) is calendar: a low-confidence verdict for some OTHER domain
    (timers, music, people ...) is not "unsure about the calendar"."""
    shortlist = decision.get("shortlist") if isinstance(decision.get("shortlist"), (list, tuple)) else ()
    return str(decision.get("head_top") or "") == "calendar" or "calendar" in {str(c) for c in shortlist}


# semantic_router's question-shape re-points (EVIDENCE_REASON / EVENT_TIME_REASON / OWN_FACT_REASON): never overridden by a noun.
_QUESTION_PRECEDENCE_REASONS = frozenset({"evidence_question", "event_time_question", "own_fact_question"})


# Words that put a turn into list territory: any of them and the router's lists verdict stands.
_LIST_TERRITORY_RE = re.compile(
    r"\b(?:lists?|shopping|groceries|grocery|to[- ]?dos?|todos?|items?|add|put|remove|tick|cross|buy|need|bought|pick\s+up)\b",
    re.IGNORECASE)
# ONE clause, nothing after the device phrase but "please" / punctuation: "turn on the lamp ... then tell me a joke" is two
# requests, and the router's verdict on the whole turn is not second-guessed for it.
_SWITCH_COMMAND_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|zoe|zoey|please|kindly|just|can you|could you|would you|will you)[,\s]+)*"
    r"(?:(?:turn|switch|flip)\s+(?:on|off)\s+(?:the\s+|my\s+|all\s+the\s+)?[a-z']+(?:\s+[a-z']+){0,3}"
    r"|(?:turn|switch|flip)\s+(?:the\s+|my\s+)?[a-z']+(?:\s+[a-z']+)?\s+(?:on|off))"
    r"(?:\s+please)?\s*[.!?]*\s*$",
    re.IGNORECASE)


def _device_switch_not_a_list(message: str, intent: SkybridgeIntent, router_domain: str) -> bool:
    """True when the router said lists for a plain device on/off command: the parse is a smart-home turn_on/turn_off, the
    (mishear-repaired) words open with a switch verb + on/off, and nothing in them belongs to a list - no list noun, no list
    verb, no item word. Pure."""
    if router_domain != "lists" or intent.domain != "smart_home" or intent.action not in ("turn_on", "turn_off"):
        return False
    words = message or ""
    if _LIST_TERRITORY_RE.search(words) or command_shapes.named_domains(words):
        return False
    return _SWITCH_COMMAND_RE.match(_repair_light_mishear(words)) is not None


def skybridge_router_gate(
    message: str,
    intent: SkybridgeIntent,
    router_decision: dict[str, Any] | None,
    *,
    context: dict[str, Any] | None = None,
) -> tuple[str, str, str, float | None]:
    """Decide whether a classified Skybridge intent may answer this turn.

    Returns ``(decision, reason, router_domain, conf)`` with decision ``allow``
    or ``veto``. Pure — no I/O; the caller logs. Only an ACTIVE two-stage
    decision (``router_decision["two_stage"]``) can veto: the similarity router
    has no music/smart_home/notes examples and routes "play some jazz" to
    ``time``, so vetoing on it would switch those domains off.
    """
    if not router_veto_enabled():
        return "allow", "flag_off", "-", None
    if (
        intent.domain in ("lists", "calendar")
        and intent.action in _READ_ACTIONS
        and _command_shaped(message, _WRITE_VERB_RE) is not None
    ):
        # The WORDS say "add/put/create …" and the parse says "show": the parse is the one that is wrong (live 2026-10-12:
        # "Can you add fix zoe to my to-do list" -> "Lists has 2 items." and nothing added). Whatever the router thinks.
        return "veto", "verb_contradiction", "-", None
    decision = (router_decision or {}).get("two_stage") if isinstance(router_decision, dict) else None
    if not isinstance(decision, dict):
        return "allow", "router_unavailable", "-", None
    router_domain = str(decision.get("domain") or "chat")
    conf_raw = decision.get("head_conf")
    conf = float(conf_raw) if isinstance(conf_raw, (int, float)) else None
    if context:
        # A follow-up that only classifies BECAUSE of the card on screen ("add
        # eggs", "move it to 5") — the router sees the bare utterance and cannot
        # know that context, so its verdict carries no information here.
        bare = classify_skybridge_intent(message, None)
        if bare is None or (bare.domain, bare.action) != (intent.domain, intent.action):
            # EXCEPT the new-list naming prompt: it takes the WHOLE reply as the
            # name, so "Actually I think we should wait" would become a list. A
            # reply that opens with a hesitation/refusal marker gets the router's
            # verdict like any other turn; any other reply is a name (Greptile, #1757).
            if not _is_naming_prompt_reply(intent, context) or _looks_like_list_name(message):
                return "allow", "context_followup", router_domain, conf
    agrees = _router_agrees(intent, router_domain, str(decision.get("tool") or "") or None)
    if agrees is None:
        return "allow", "no_router_class", router_domain, conf
    if agrees:
        return "allow", "router_agrees", router_domain, conf
    if intent.domain == "smart_home" and not intent.device_unverified and (
            isinstance(intent, ClimateIntent) or intent.action == "climate_status"):
        # a whole-utterance climate setting / question that NAMES the unit ("set the air con to 23", head memory @ 0.52 on
        # 2026-12-20): the parse is explicit command syntax and the head's bare-word guess has nothing to add
        return "allow", "named_climate_device", router_domain, conf
    if device_mishear_guard_enabled() and _device_switch_not_a_list(message, intent, router_domain):
        # A device switch command the router head filed under lists ("<turn on> the <light>" heard as a fused verb + "lot",
        # head lists @ 0.98, live 2026-11-06): no list word, no list noun, and a switch verb with its on/off particle. A
        # lists verdict on words that name nothing a list could hold is the router guessing; the parse is the evidence.
        return "allow", "device_command_not_list", router_domain, conf
    if (
        not decision.get("gated")
        and str(decision.get("reason") or "") not in _QUESTION_PRECEDENCE_REASONS
        and command_shapes.named_domain_overrides(message, _ROUTER_AGREEING_DOMAINS[intent.domain], router_domain)
    ):
        # The words NAME this intent's domain and no other ("do I have anything on my CALENDAR today", live 2026-11-03: the
        # router said lists @ 0.70, the veto sent the turn on and the lists expert read the shopping list aloud). A confident
        # OTHER domain does not outrank the noun the user said. A chat verdict still vetoes (below), and so does a question-
        # shape re-point (evidence / event-time / own-fact: the question is about memory, whatever noun it mentions).
        return "allow", "named_domain", router_domain, conf
    if (
        router_domain == "chat"
        and decision.get("gated")
        and str(decision.get("head_top") or "") not in ("", "chat")
        # Only the 0.5 stage-1 chat gate (`below_gate`; a record without a
        # reason predates router_two_stage.gate_reason and can only be that)
        # means "no opinion". `low_conf` (ZOE_ROUTER_HEAD_MIN_CONF) is a
        # DELIBERATE send-to-the-brain verdict: allowing here would hand the
        # Samantha-bar S1 shape ("who is flying in Thursday…" with a calendar
        # cue, head people @ 0.54) straight back to a deterministic calendar
        # reply (Greptile, #1763). `chat_top` cannot reach here (head_top is
        # non-chat) and is a chat verdict anyway.
        and (decision.get("reason") or "below_gate") == "below_gate"
    ):
        # Stage 1 fell under its confidence gate on a non-chat domain: the router
        # is UNSURE, not saying "chat". Typically garbled STT ("shammy my lists")
        # where the keyword fallback is the useful recovery — no opinion, no veto.
        # EXCEPT personal-data domains below a confidence FLOOR: "Keynes pollutants in my calendar are at 12 o'clock"
        # (router 0.39) is not a calendar request, and a write on that little evidence is worse than asking.
        floor = _unsure_floor(intent, message)
        if floor is not None and (conf is None or conf < floor):
            return "veto", "router_unsure_low_conf", router_domain, conf
        return "allow", "router_unsure", router_domain, conf
    if (
        router_domain == "chat"
        and decision.get("gated")
        and str(decision.get("reason") or "") == "low_conf"
        and intent.domain == "calendar"
        and intent.action == "create_event"
        and intent.target_time
        and not intent.all_day
        and _head_names_calendar(decision)
        and _has_calendar_noun(message)
    ):
        # "schedule a meeting for 10 o'clock tonight" (live 2026-10-14): the parser read a create verb, an event noun AND a
        # clock time, and the router fell under its low-confidence floor (chat @ 0.65) - it did not say "this is chat", it said
        # "not sure". The structured parse is the stronger evidence for a WRITE it fully understood, and the veto cost 9.4 s on
        # the brain for the same event. Only `low_conf` (a CONFIDENT chat head top / `chat_top` still vetoes, and so does a
        # confident other domain, which `router_disagrees` covers above); only a create with a parsed time (no time = an
        # all-day guess, which keeps the veto); the unsure floor still applies to a verdict this weak.
        floor = _unsure_floor(intent, message)
        if floor is None or (conf is not None and conf >= floor):
            return "allow", "write_parsed_time", router_domain, conf
    return "veto", ("router_chat" if router_domain == "chat" else "router_disagrees"), router_domain, conf


def _log_router_gate(intent: SkybridgeIntent, decision: str, reason: str, router_domain: str, conf: float | None) -> None:
    logger.info(
        "SKYBRIDGE_GATE router=%s conf=%s skybridge=%s action=%s decision=%s reason=%s",
        router_domain,
        "-" if conf is None else f"{conf:.4f}",
        intent.domain,
        intent.action,
        decision,
        reason,
    )


def _room_voice_on() -> bool:
    """``ZOE_ROOM_VOICE`` (default off): a spoken home command is scoped to the room of the panel that heard it, as a typed
    one already is. Off = a spoken turn has no room, exactly as before."""
    from typed_env import env_bool

    return env_bool("ZOE_ROOM_VOICE", False)


async def _room_eids_for_context(
    context: dict[str, Any] | None, db: Any | None
) -> set[str]:
    """Entity ids of the room the speaking panel is in, or an empty set.

    Every failure mode collapses to EMPTY on purpose: no panel_id (a phone or
    the web chat has no room), no db handle, the panel is in no room, or the
    lookup raised. The resolver treats empty as "no room context" and decides
    exactly as it did before rooms existed, so a bad lookup can never act on the
    wrong room — it can only decline to help.
    """
    panel_id = str((context or {}).get("panel_id") or "").strip()
    if not panel_id and _room_voice_on():
        # A SPOKEN turn: its stored context carries no panel id, but the voice lane names the panel that heard it as the
        # turn's ``surface`` (owner 2026-12-09: "when someone says turn on the light, she picks the one in her room").
        import list_service

        panel_id = str(list_service.current_surface.get() or "").strip()
    if not panel_id:
        return set()
    try:
        from routers.rooms import room_entity_ids_for_panel

        if db is not None:
            return await room_entity_ids_for_panel(db, panel_id)
        async with get_db_ctx() as ctx_db:
            return await room_entity_ids_for_panel(ctx_db, panel_id)
    except Exception:  # noqa: BLE001 — never break a turn over room context
        logger.warning("room context lookup failed for panel %s", panel_id, exc_info=True)
        return set()


def _bind_turn_surface(fn):
    """Bind the turn's surface (its panel id) for the list adds the request makes, for the length of the call: a later "No,
    Friday" at THIS panel is not pre-empted by an add made elsewhere. A decorator, so the entry point keeps its own name and body
    (the door-caller and one-writer audits read ``resolve_skybridge_request`` from the source)."""
    import functools

    @functools.wraps(fn)
    async def bound(message: str, user_id: str, **kw: Any) -> dict[str, Any]:
        import list_service

        # ``surface``: the caller's panel id, said outright. The voice lane MUST pass it: its stored Skybridge context carries no
        # panel id (adding one there would also room-scope its home commands; that scoping is now opt-in through
        # ``ZOE_ROOM_VOICE``, which reads this surface in ``_room_eids_for_context``). A caller that does not say falls back to
        # ``context.panel_id`` (the typed panel sends one), else "" (no panel).
        surface = kw.pop("surface", None)
        ctx = kw.get("context")
        if surface is None:
            surface = ctx.get("panel_id") if isinstance(ctx, dict) else ""
        token = list_service.current_surface.set(str(surface or "").strip())
        try:
            return await fn(message, user_id, **kw)
        finally:
            list_service.current_surface.reset(token)
    return bound


@_bind_turn_surface
async def resolve_skybridge_request(
    message: str,
    user_id: str,
    *,
    context: dict[str, Any] | None = None,
    db: Any | None = None,
    router_decision: Any = UNGATED,
    acting: "memory_actor.Acting | None" = None,
    stamps_at: dict | None = None,
) -> dict[str, Any]:
    """Resolve a typed or spoken Skybridge request into real card contracts.

    ``router_decision`` is the turn's router verdict for the router veto (see
    ``UNGATED`` above). A vetoed turn returns
    ``handled: False`` + ``vetoed: True`` BEFORE any auth challenge or side
    effect, so the caller falls through to its brain lane exactly as for an
    unclassified utterance.

    ``stamps_at`` / ``acting``: the request's erase-stamp snapshot and member, taken ONCE here as the first thing this does (before
    the speculative-turn barrier below, or anything else, is awaited) and handed to every resolver that asks a Zoe OS door (memory,
    lists, calendar, contacts). A caller that took the request's snapshot earlier hands it in; a resolver never takes its own then.
    """
    if stamps_at is None:
        stamps_at = kernel_door.stamps_now("memory", "lists", "calendar", "people")
    if acting is None:
        acting = memory_actor.Member(str(user_id or ""), stamps_at)
    intent = classify_skybridge_intent(message, context, speaker=str(user_id or ""))
    # A plain on / off of the air con in the closed grammar (``climate_switch``): when the device the resolver picks for it is a
    # CLIMATE unit, the forms the parse does not read ("stop the air con") are read, and the router's veto does not hold. The
    # resolver is asked only for a sentence in the grammar; every other turn, and any target that is not a climate unit, is
    # main's exactly.
    said = climate_switch(message) if intent is None or (
        intent.domain == "smart_home" and intent.action in ("turn_on", "turn_off") and not intent.entity_id
        and not intent.entity_ids) else None
    if said is not None and panel_principal.home_control_verdict() is not True:
        # STEP 1, before anything about the house is touched (room table, hub): only a caller this turn's entry point judged
        # allowed to drive the house reaches the new forms or the exemption; anyone else gets main's reading, with no read at all
        said = None
    if said is not None and intent is not None and intent.action != said[0]:
        said = None                 # the parse and the grammar disagree on the direction: main's
    climate_said = False            # the resolver puts this turn's on / off on climate units only
    # the resolver's inputs (the speaker's room, and the turn's ONE hub budget: what the check spends, the command does not get
    # again), built LAZILY: only when the device check is really asked (a new form, or main's own form under a veto), and then
    # reused by the command. Main's own forms on their normal path make exactly main's calls (the room lookup happens where main
    # makes it, in the smart-home branch below).
    home_kw: "dict[str, Any] | None" = None

    async def _is_climate() -> bool:
        nonlocal home_kw
        from smart_home_service import HomeBudget, resolves_to_climate

        if home_kw is None:
            home_kw = {"room_eids": await _room_eids_for_context(context, db), "budget": HomeBudget()}
        return await resolves_to_climate(*said, **home_kw)

    if said is not None and intent is None and await _is_climate():
        # a form the parse does not read ("stop the air con"): only a climate unit makes it the grammar's on / off
        intent, climate_said = SkybridgeIntent(domain="smart_home", action=said[0], query=said[1]), True
    if intent is None:
        return {
            "handled": False,
            "intent": None,
            "spoken_summary": "",
            "cards": [],
            "skybridge_context": context or {},
        }

    if router_decision is not UNGATED:
        decision, reason, router_domain, conf = skybridge_router_gate(
            message, intent, router_decision, context=context
        )
        if decision == "veto" and said is not None and intent.domain == "smart_home" and (climate_said or await _is_climate()):
            # explicit command syntax for a device the resolver puts on a climate unit: the head's bare-word guess has nothing to
            # add (live: "turn off the air con", head chat). Who may switch it is still the resolver's and the sender's. The device
            # words are the grammar's ("shut the air con off" is "air con"; "in the study" is "study air con").
            decision, reason = "allow", "climate_switch"
            if not climate_said:
                intent, climate_said = SkybridgeIntent(domain="smart_home", action=said[0], query=said[1]), True
        _log_router_gate(intent, decision, reason, router_domain, conf)
        try:  # the struggle detector: what Skybridge recognised and whether the router let it (an O(1) append, never raises)
            import struggle_detector

            struggle_detector.note_skybridge(message, intent.domain, intent.action, decision)
        except Exception:  # noqa: BLE001
            pass
        if decision == "veto":
            return {
                "handled": False,
                "vetoed": True,
                "intent": None,
                "spoken_summary": "",
                "cards": [],
                "skybridge_context": context or {},
                "gate": {
                    "router": router_domain,
                    "skybridge": intent.domain,
                    "action": intent.action,
                    "reason": reason,
                },
            }

    if intent.domain == "lists" and intent.action == "correct_last_item":
        # "no, X" / "spell it X" is a list command only for someone who just ADDED something (the panel counts as one speaker);
        # an unknown guest, or anyone with no recent add, is just talking - never a sign-in challenge, never a hijacked sentence.
        if _is_guest_user(user_id) and not panel_principal.in_panel_turn():
            return _not_a_list_command()
        from list_service import recent_add

        if recent_add(panel_principal.HOUSEHOLD_VIEWER if _is_guest_user(user_id) else user_id) is None:
            return _not_a_list_command()
    try:  # failure capture (ZOE_STRUGGLE_OUTCOMES, default off): Skybridge takes this user's turn - a deque append, never raises
        import struggle_detector

        struggle_detector.note_handler("", user_id, "skybridge", f"{intent.domain}.{intent.action}")
    except Exception:  # noqa: BLE001
        pass
    if skybridge_intent_requires_identity(intent) and _is_guest_user(user_id):
        if (intent.domain == "lists" and intent.action in _GUEST_HOUSEHOLD_LIST_ACTIONS
                and panel_principal.in_panel_turn()):
            # Anyone AT THE PANEL may read, add to, tick off and remove from the HOUSEHOLD list (a fridge list). The
            # resolvers below see the household viewer: it owns nothing, so only family-visible lists can match.
            user_id = panel_principal.HOUSEHOLD_VIEWER
        else:
            return _attach_skybridge_context(_auth_required_result(intent))

    # B1.1 phase 2: a speculative voice turn (verdict pending) must not run a
    # Skybridge WRITE (list add, calendar create, music, smart-home, timers) on a
    # transcript prefix — hold it for the verdict; reads render at once. No-op
    # whenever no speculative turn is bound.
    import voice_speculation as _vs
    if (_vs.bound_gate() is not None
            and not _vs.skybridge_intent_is_speculation_safe(intent.domain, intent.action)):
        await _vs.await_commit(f"skybridge:{intent.domain}:{intent.action}")

    if intent.action == "delayed":
        # Nothing is scheduled and nothing runs now: no scheduler for device commands exists yet.
        return _attach_skybridge_context({
            "handled": True, "intent": _intent_dict(intent), "spoken_summary": DELAYED_COMMAND_REPLY,
            "cards": [_status_card("Not scheduled", "Zoe can't run a command later yet. Nothing was changed.",
                                   status="Not scheduled")],
            "actions": [],
        })

    if intent.domain == "clock":
        return _attach_skybridge_context(_resolve_clock(intent))

    if intent.domain == "alarm":
        return _attach_skybridge_context(await alarm_voice.resolve(intent.alarm, user_id))

    if intent.domain == "timer":
        return _attach_skybridge_context(_resolve_timer(intent, user_id))

    if intent.domain == "music":
        from music_service import resolve_music
        # user_id threads the acting user into the listening journal (guest
        # fallback happens at music_history.resolve_music_user, not here).
        try:
            return _attach_skybridge_context(await resolve_music(intent, user_id=user_id))
        except kernel_door.Refused as exc:      # the Zoe OS kernel refused (ZOE_OS_MUSIC=kernel): final, the command was not sent
            return _action_refused("music", intent, exc.line(), "I can't change the music")

    if intent.domain == "voice":
        return _attach_skybridge_context(await _resolve_voice_settings(intent))

    if intent.domain == "smart_home":
        from smart_home_service import record_device_receipt, resolve_smart_home_bounded as resolve_smart_home
        # "the light" said on a panel means the light in THAT panel's room. The
        # panel already sends context.panel_id; resolve it to the room's device
        # ids so the resolver can break a tie it would otherwise have to ask
        # about. Empty set = no room context = unchanged behaviour, which is
        # every install that has not created a room.
        if home_kw is None:
            home_kw = {"room_eids": await _room_eids_for_context(context, db)}
        try:
            out = _attach_skybridge_context(await resolve_smart_home(intent, **home_kw, climate_only=climate_said))
        except kernel_door.Refused as exc:      # the Zoe OS kernel refused (ZOE_OS_HOME=kernel): final, nothing was sent
            return _action_refused("smart_home", intent, exc.line(), "I haven't done that")
        _remember_smart_home_target(intent, out)
        record_device_receipt(user_id, out, "skybridge")   # the write-claim guard's evidence of a REAL switch
        return out

    if db is not None:
        out = _attach_skybridge_context(await _resolve_with_db(intent, user_id, db, context=context, acting=acting, stamps_at=stamps_at))
    else:
        async with get_db_ctx() as ctx_db:
            out = _attach_skybridge_context(await _resolve_with_db(intent, user_id, ctx_db, context=context, acting=acting, stamps_at=stamps_at))
    _remember_calendar_read(intent, out)
    return out


def _card_as_component(card: Any) -> dict[str, Any]:
    """Normalize a producer's card to the canonical component shape so it can be
    validated. Mirrors the client-side normalizeCard: a `{component, props}` card
    passes through; a card_service envelope (`{card_type, content, ...}`) maps to
    `{component: card_type, props: content}`."""
    if not isinstance(card, dict):
        raise CardContractError("card must be an object")
    if card.get("component"):
        return {"component": card["component"], "props": card.get("props") or {}}
    if card.get("card_type") and isinstance(card.get("content"), dict):
        return {"component": card["card_type"], "props": card["content"]}
    raise CardContractError(f"card has neither 'component' nor 'card_type' (keys={sorted(card)[:6]})")


def _validate_cards_for_convergence(cards: Any) -> None:
    """Consolidation increment 2 — NON-FATAL measurement gate. Validate every card
    leaving the resolver against the canonical component contract and log any that
    don't conform, so the 4 producers can be migrated one at a time. NEVER mutates
    or drops a card — pure measurement, zero panel risk."""
    for card in cards or []:
        try:
            validate_component(_card_as_component(card))
        except CardContractError as exc:
            comp = card.get("component") or card.get("card_type") if isinstance(card, dict) else "?"
            logger.info("skybridge card non-conforming [convergence]: %s | component=%s", exc, comp)
        except Exception:  # measurement must never break a turn — but stay auditable
            logger.warning("convergence gate hit an unexpected error (non-fatal)", exc_info=True)


def _attach_skybridge_context(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("handled"):
        _validate_cards_for_convergence(result.get("cards"))
        result["skybridge_context"] = {
            "intent": result.get("intent") or {},
            "cards": result.get("cards") or [],
        }
    return result


def _is_guest_user(user_id: str | None) -> bool:
    return (user_id or "").strip() in {"", "guest", "voice-guest"}


def _pick_list_row(rows: Any, name: str = "") -> dict[str, Any]:
    """Which of the lists of a TYPE a type-only add/remove lands on: the household (family-visible) list by the ONE shared
    rule (``list_service.pick_household_list``: fullest, name only a tie-break, then oldest); with none, the caller's own list."""
    from list_service import pick_household_list

    dicts = [dict(r) for r in rows]
    family = [r for r in dicts if r.get("visibility", "family") == "family"]
    return pick_household_list(family, name) or dicts[0]


def _audit_list_item(op: str, user_id: str, list_id: str, item_id: str) -> None:
    """Who touched a list item (no column holds it): the member, or ``panel`` when nobody at the panel was identified."""
    actor = panel_principal.PANEL_ACTOR if user_id == panel_principal.HOUSEHOLD_VIEWER else user_id
    logger.info("list_item_audit op=%s actor=%s list=%s item=%s", op, actor, list_id, item_id)


# What a panel guest may do to the household list; everything else on a list (edit text, create a list) needs a member.
_GUEST_HOUSEHOLD_LIST_ACTIONS = frozenset({"show", "overview", "contains", "add_item", "remove_item", "complete_item",
                                           "rename_item", "correct_last_item"})


def skybridge_intent_requires_identity(intent: SkybridgeIntent | None) -> bool:
    """Return whether a Skybridge intent reads or mutates personal user data."""
    if intent is None:
        return False
    # A self-identity ask ("who am I") answers for guests too — it reports the
    # session's own identity, not another person's private data — so it must not
    # be forced behind the sign-in wall.
    if intent.domain == "people" and intent.action == "identity":
        return False
    return intent.domain in {"calendar", "lists", "people"}


# Music context anchors: a word clearly about audio playback. "play <x>" is only
# treated as music when paired with one of these OR a clear play verb, so
# "play a game" / "play along" never steal the music domain.
_MUSIC_CTX = re.compile(r"\b(music|song|songs|track|tune|tunes|album|playlist|artist|radio|spotify|now\s+playing)\b")
_MUSIC_STOPWORDS = re.compile(r"\b(play\s+(?:a\s+)?(?:game|along|nice|fair|pretend|dead|catch))\b")


# Actions that CHANGE a device or playback right now. A command for later ("turn off the lights in 5 minutes", "stop
# the music in half an hour") used to run immediately - 14 of 14 of HA's delayed-command sentences did (2026-10-14).
_ACTUATING_ACTIONS = frozenset({
    "turn_on", "turn_off", "set_brightness", "activate_scene",
    "play", "pause", "resume", "next", "previous", "stop", "volume_up", "volume_down", "transfer", "dont_stop",
})
DELAYED_COMMAND_REPLY = command_shapes.DELAYED_COMMAND_REPLY


def _unless_delayed(intent: "SkybridgeIntent", text: str, *, strict: bool = False) -> "SkybridgeIntent":
    """An actuation for LATER becomes ``<domain>/delayed``: answered honestly, never run now. A tile tap (exact
    entity id) is always now. ``strict`` (music PLAY only) counts only an explicit amount or clock time, because a
    title may hold "tonight" or "tomorrow"; a transport verb ("stop the music tomorrow") has no title to protect."""
    strict = strict and intent.action in ("play", "transfer", "dont_stop")
    if (intent.action in _ACTUATING_ACTIONS and not intent.entity_id and not intent.entity_ids
            and command_shapes.delayed_command(text, strict=strict)):
        return SkybridgeIntent(domain=intent.domain, action="delayed", query=intent.query)
    return intent


def _classify_music(text: str) -> "SkybridgeIntent | None":
    """Classify a music command for the Music Assistant bridge. `text` is the
    lowercased message padded with surrounding spaces."""
    if _MUSIC_STOPWORDS.search(text):
        return None
    # "play corner light off": a DEVICE whose name has "play" in it, switched on/off - smart home, not music.
    if _HOME_DEVICE_NOUN.search(text) and re.search(r"\b(?:on|off)\s*$", text):
        return None
    # Setup: "add music" / "add/connect <service>" / "music setup".
    m = re.search(r"\b(?:add|connect|set ?up|link)\s+(?:my\s+|a\s+|the\s+)?(spotify|youtube music|ytmusic|tidal|qobuz|deezer|radio|music service|music)\b", text)
    if m:
        svc = m.group(1).strip()
        prov = {"youtube music": "ytmusic", "radio": "radiobrowser",
                "music service": "", "music": ""}.get(svc, svc)
        return SkybridgeIntent(domain="music", action="setup", query=prov)
    # Speaker switch: "move/switch/send music to the kitchen", "play it in the bedroom".
    # The verb+"music/it/this"+to/in guard keeps "play jazz in the kitchen" (a play
    # target, not a transfer) from matching here.
    m = re.search(r"\b(?:move|switch|send|transfer|cast|play)\s+(?:the\s+|my\s+)?(?:music|song|playback|it|this)\s+(?:over\s+)?(?:to|in|on)\s+(?:the\s+)?(.+?)\s*$", text)
    if m:
        return SkybridgeIntent(domain="music", action="transfer", query=m.group(1).strip())
    # "Don't stop the music": MA auto-continues the queue with similar tracks.
    # Checked BEFORE transport so "don't stop the music" isn't read as a stop.
    # Only clearly-continuation phrasings — everything else stays untouched.
    if re.search(r"\b(?:keep\s+(?:the\s+)?music\s+(?:going|playing|on)"
                 r"|don'?t\s+stop\s+the\s+music"
                 r"|play\s+(?:something|songs?|more|music)\s+like\s+(?:this|that)"
                 r"|(?:play\s+)?more\s+(?:songs?|music|tracks?)\s+like\s+(?:this|that))\b", text):
        return SkybridgeIntent(domain="music", action="dont_stop")
    has_ctx = bool(_MUSIC_CTX.search(text))
    # Transport / volume — only with clear music context so bare "pause"/"next"
    # (which could be timers, reading, etc.) don't get hijacked.
    if has_ctx or re.search(r"\bplaying\b", text):
        if re.search(r"\b(pause|hold)\b", text):
            return SkybridgeIntent(domain="music", action="pause")
        if re.search(r"\b(resume|unpause|keep playing|carry on)\b", text):
            return SkybridgeIntent(domain="music", action="resume")
        # "next" as a TIME ("play relaxing music for the next hour") is not a skip.
        if re.search(r"\b(?:next(?!\s+(?:hours?|minutes?|weeks?|days?|time|years?|months?|morning|night|few))|skip|forward)\b",
                     text):
            return SkybridgeIntent(domain="music", action="next")
        if re.search(r"\b(previous|back|last)\s+(?:song|track|tune)\b|\bgo back\b", text):
            return SkybridgeIntent(domain="music", action="previous")
        if re.search(r"\b(stop|turn off)\b", text):
            return SkybridgeIntent(domain="music", action="stop")
        if re.search(r"\b(up|louder|higher|turn it up)\b", text):
            return SkybridgeIntent(domain="music", action="volume_up")
        if re.search(r"\b(down|quieter|lower|softer|turn it down)\b", text):
            return SkybridgeIntent(domain="music", action="volume_down")
    # Radio mode: "play <artist/track> radio" / "start <x> radio" → MA seeds an
    # endless station of similar tracks from the seed. Bare "play radio" /
    # "play the radio" (no seed) falls through to the normal play/search path.
    m = re.search(r"\b(?:play|put on|start)\s+(?:some\s+|the\s+|a\s+)?(.+?)\s+radio\s*$", text)
    if m:
        seed = m.group(1).strip()
        if seed and seed not in ("the", "some", "a", "my"):
            return SkybridgeIntent(domain="music", action="play", query=seed, radio_mode=True)
    # Play X — "play some jazz", "put on the beatles", "play the news".
    m = re.search(r"\b(?:play|put on|start playing|listen to)\s+(?:some\s+|the\s+|a\s+)?(.+?)\s*$", text)
    # The play verb must OPEN the command: "turn on the kitchen play corner lights" names a DEVICE with "play" in it
    # (HA's corpus: 28 such device commands started music instead).
    if m and _command_shaped(text, r"play|put\s+on|start\s+playing|listen\s+to") is not None and (
            has_ctx or re.search(r"\b(play|put on|listen to)\b", text)):
        query = m.group(1).strip()
        # "play music" / "play some music" with no real target is still a PLAY
        # (resume the queue or start the house default) — routing it to status
        # produced the maddening loop "Nothing's playing. Ask me to put
        # something on." in response to being asked to put something on.
        if query in ("music", "something", "a song", "songs", "tunes", "some tunes",
                     "some music", "anything", ""):
            return SkybridgeIntent(domain="music", action="play", query="")
        return SkybridgeIntent(domain="music", action="play", query=query)
    # Status: "what's playing", "now playing", "show music", bare "music".
    if (has_ctx or re.search(r"\bplaying\b", text)) and re.search(r"\b(what|show|see|playing|song|music)\b", text):
        return SkybridgeIntent(domain="music", action="status")
    return None


# "Turn it back on again" right after "Turn the light off" (live 2026-10-12: intent_miss, then the brain: "It sounds like you're ready
# to get back to chatting"). The last on/off command's TARGET rides in the panel's Skybridge context for a short window, and a bare
# pronoun command (the words are the lexicon's, ``conversation_cues.smart_home_followup``) resolves to it.
_SMART_HOME_TARGET_KEY = "smart_home_target"


def _remember_smart_home_target(intent: "SkybridgeIntent", out: dict[str, Any]) -> None:
    """Record the on/off command this result carried in ``out["skybridge_context"]`` (only a handled on/off turn that CONTROLLED
    something: a status read, a "which one?" question or a brightness change is not something "it ... back on" can mean). The
    target is what the resolver actually SELECTED (``out["controlled_entities"]`` - the room-disambiguated light, the fuzzy match),
    never the words of the command: a follow-up must switch the very device that was switched."""
    ctx = out.get("skybridge_context")
    if out.get("handled") and isinstance(ctx, dict) and intent.action == "clarify_state" and intent.query:
        # "turn the bedroom lamp" -> "On or off?": the NAMED device waits for the one-word answer ("on" / "turn it on").
        ctx[_SMART_HOME_TARGET_KEY] = {"action": "clarify_state", "query": intent.query, "entity_ids": [], "ts": time.time()}
        return
    entities = [str(e) for e in out.get("controlled_entities") or [] if e]
    if out.get("handled") and isinstance(ctx, dict) and intent.action in ("turn_on", "turn_off") and entities:
        ctx[_SMART_HOME_TARGET_KEY] = {
            "action": intent.action, "query": intent.query, "entity_ids": entities, "ts": time.time(),
        }


def _smart_home_followup_intent(raw_message: str, context: dict[str, Any] | None) -> "SkybridgeIntent | None":
    """A bare pronoun command ("turn it back on again", "switch them off", "turn it back") about the device just controlled."""
    mem = context.get(_SMART_HOME_TARGET_KEY) if isinstance(context, dict) else None
    if not isinstance(mem, dict) or mem.get("action") not in ("turn_on", "turn_off", "clarify_state"):
        return None
    from conversation_cues import smart_home_followup, smart_home_followup_ttl_s, smart_home_state_answer

    if time.time() - float(mem.get("ts") or 0.0) > smart_home_followup_ttl_s():
        return None
    if mem.get("action") == "clarify_state":
        answer = smart_home_state_answer(raw_message)
        if answer is None or not mem.get("query"):
            return None
        return SkybridgeIntent(domain="smart_home", action="turn_on" if answer == "on" else "turn_off", query=str(mem["query"]))
    verdict = smart_home_followup(raw_message)
    if verdict is None:
        return None
    action = ("turn_on" if verdict == "on" else "turn_off" if verdict == "off"
              else "turn_off" if mem["action"] == "turn_on" else "turn_on")
    ids = tuple(str(e) for e in mem.get("entity_ids") or [] if e)
    if not ids:
        return None
    return SkybridgeIntent(domain="smart_home", action=action, query=str(mem.get("query") or ""),
                           entity_id=ids[0] if len(ids) == 1 else "", entity_ids=ids)


# "What is it?" right after "You have one event today." (live 2026-10-14: the first two went to the brain with no context). The
# range the last calendar READ covered rides in the panel's Skybridge context for a short window, and a short question about
# "it / them / the one event" (the words are the lexicon's, ``conversation_cues.calendar_followup``) re-runs that read. It is the
# SAME member-scoped read as the original ask: a guest's follow-up is the PIN challenge, never the events.
_CALENDAR_READ_KEY = "calendar_read"


def _remember_calendar_read(intent: "SkybridgeIntent", out: dict[str, Any]) -> None:
    """Record the range a handled calendar READ covered in ``out["skybridge_context"]`` (not a challenge, not a write)."""
    ctx = out.get("skybridge_context")
    if out.get("handled") and not out.get("auth_required") and isinstance(ctx, dict) and (
        intent.domain == "calendar" and intent.action == "show" and intent.start_date
    ):
        ctx[_CALENDAR_READ_KEY] = {
            "label": intent.range_label, "start": intent.start_date.isoformat(),
            "end": (intent.end_date or intent.start_date).isoformat(), "ts": time.time(),
        }


def _calendar_followup_intent(raw_message: str, context: dict[str, Any] | None) -> "SkybridgeIntent | None":
    """A short question about the calendar answer just given ("what is it", "what are they", "which one") -> the same read."""
    mem = context.get(_CALENDAR_READ_KEY) if isinstance(context, dict) else None
    if not isinstance(mem, dict) or mem.get("carried"):    # "what is it?" after an unclaimed turn is about THAT turn
        return None
    from conversation_cues import calendar_followup, calendar_followup_ttl_s

    if time.time() - float(mem.get("ts") or 0.0) > calendar_followup_ttl_s() or not calendar_followup(raw_message):
        return None
    try:
        start = date.fromisoformat(str(mem.get("start")))
        end = date.fromisoformat(str(mem.get("end") or mem.get("start")))
    except ValueError:
        return None
    return SkybridgeIntent("calendar", "show", str(mem.get("label") or "today"), start, end)


def unclaimed_turn_context(previous: dict[str, Any] | None) -> dict[str, Any]:
    """The panel's Skybridge context after a turn the Skybridge did NOT claim. Main: ``{}`` (the context is wiped).

    ``ZOE_CALENDAR_REASK_CARRY`` (default off): keep ONLY the calendar-read memo, unchanged (same ``ts``, so the same
    ``ZOE_CALENDAR_FOLLOWUP_TTL_S`` window from the original answer), marked ``carried``. The lab scene (2026-12-07): a
    hesitation the endpointer cut off ("No." then "Friday."), a "mm-hm" sent as its own turn, or another person's question
    between the answer and "No, Friday" each reached the brain, wiped the memo, and the correction then went to the brain
    with no reference. A carried memo serves only the day re-ask (a whole-utterance day, ``calendar_reask_day``), never the
    "what is it?" follow-up, which after another turn is about that turn. The re-ask is the same read, scoped to whoever
    speaks it, so carrying it reveals nothing to another voice."""
    if not env_bool("ZOE_CALENDAR_REASK_CARRY", False):
        return {}
    mem = previous.get(_CALENDAR_READ_KEY) if isinstance(previous, dict) else None
    if not isinstance(mem, dict):
        return {}
    from conversation_cues import calendar_followup_ttl_s

    if time.time() - float(mem.get("ts") or 0.0) > calendar_followup_ttl_s():
        return {}
    return {_CALENDAR_READ_KEY: dict(mem, carried=True)}


def _calendar_reask_intent(raw_message: str, context: dict[str, Any] | None) -> "SkybridgeIntent | None":
    """"No, Friday." / "what about Friday?" right after a calendar READ -> the same member-scoped read for the day named.

    The lab case (2026-12-05): Zoe answers "what's on Thursday?" from this read, the person says "No, Friday" over the answer and
    the panel sends those words as the next turn. Alone they name nothing to look up, the brain's history does not hold a fast-tier
    answer, and it answered "nothing on Friday" with no tool call while the day had two events. A READ only, inside the same
    freshness window as the follow-up above; with no fresh calendar answer before it, the words are not claimed here."""
    mem = context.get(_CALENDAR_READ_KEY) if isinstance(context, dict) else None
    if not isinstance(mem, dict):
        return None
    from conversation_cues import calendar_followup_ttl_s, calendar_reask_day

    if time.time() - float(mem.get("ts") or 0.0) > calendar_followup_ttl_s():
        return None
    day = calendar_reask_day(raw_message)
    parsed = _calendar_date_from_text(f" {day} ", _today()) if day else None
    if parsed is None:
        return None
    label, start, end = parsed
    return SkybridgeIntent("calendar", "show", label, start, end)


def _calendar_reask_is_newer_than_list_add(raw_message: str, context: dict[str, Any] | None, speaker: str | None = None) -> bool:
    """True when a calendar re-ask applies AND the calendar read it follows is more recent than the SPEAKER's own newest list add
    (the resolver only ever corrects the speaker's own row, so another member's add is not a competing window). With a known
    speaker who has no add of their own in the window, the list correction could only be declined, so the calendar answers. With no
    speaker (a classify-only caller) or no list add at all, it is False and the older precedence is untouched."""
    from list_service import recent_add_age_s

    import list_service

    known = speaker is not None
    # The turn's surface as the resolver bound it (the voice lane passes its panel id outright); a classify-only caller falls
    # back to ``context.panel_id``.
    surface = list_service.current_surface.get()
    if surface is None:
        surface = str((context or {}).get("panel_id") or "").strip() if isinstance(context, dict) else ""
    list_age = recent_add_age_s(speaker, scoped=known, surface=surface)
    if (list_age is None and not (known and recent_add_age_s() is not None)) or _calendar_reask_intent(raw_message, context) is None:
        return False
    return list_age is None or time.time() - float(context[_CALENDAR_READ_KEY].get("ts") or 0.0) < list_age


# Smart-home device anchors: a word clearly about a controllable household
# device. A control verb ("turn on") is only treated as smart_home when paired
# with one of these, so "turn on charm" / "turn off the news" never steal it.
_HOME_DEVICE_NOUN = re.compile(
    r"\b(lights?|lamps?|switch(?:es)?|plugs?|outlets?|fans?|heaters?|kettles?|air[\s-]?con(?:ditioner)?s?|diffusers?|humidifiers?"
    r"|dehumidifiers?|lanterns?|fairy\s+lights?)\b"
    # "the AC", "the A/C", "the a.c.": an air conditioner's short names, as whole words only ("ac" inside "back" never is)
    r"|(?<![a-z0-9])a[./]?c(?![a-z0-9])")
_NOT_BRIGHTNESS_RE = re.compile(r"\b(?:speed|position|volume|temperature|temp|colou?r|humidity|mode)\b")


def _home_text(raw_message: str, text: str) -> str:
    """The smart-home matcher's input: ``text`` with the polite / wake / modal frame off ("can you turn the light on?" ->
    " turn the light on "). Uses the shared ``conversation_cues.strip_command_filler`` (lexicon section
    ``command_filler``) so there is ONE stripper; falls back to ``text`` unchanged.

    An explicit entity marker (``@light.zoe``, sent by a panel tap) is an exact selection, not natural language: the text goes
    through untouched so the stripper can never eat part of the id (``.zoe`` looks like a trailing wake word)."""
    if re.search(r"@[a-z_]+\.[a-z0-9_]+", text):
        return text
    try:
        from conversation_cues import strip_command_filler

        bare = strip_command_filler(re.sub(r"[.!?,;:]+$", "", raw_message.strip()))
        bare = re.sub(r"[.!?,;:]+$", "", bare.lower().strip())
        return f" {bare} " if bare else text
    except Exception:  # noqa: BLE001 - never break a turn over filler stripping
        return text


_FRAME_LEAD_WORDS = frozenset({"you", "can", "could", "would", "will", "please", "kindly", "hey", "zoe", "go", "just"})
_FRAME_TAILS = ("please", "for me", "thanks", "thank you")


def _original_parse_stands(intent: "SkybridgeIntent") -> bool:
    """Existing-claim preservation: a parse of the UNstripped text is kept unless its device query visibly carries the polite
    frame ("can you light", "lamp for me"). A scene activation or an exact entity is an explicit name - never re-parsed, so a
    scene called "Thank You" or "Time for Me" keeps its whole name."""
    if intent.action == "activate_scene" or intent.entity_id:
        return True
    q = (intent.query or "").strip().lower()
    if not q:
        return True
    return q.split()[0] not in _FRAME_LEAD_WORDS and not any(q == t or q.endswith(" " + t) for t in _FRAME_TAILS)


# Moonshine's usual mishearings of the device noun in a switch frame ("turn on the watch", "turned off the lies" - live
# 2026-11-01, three tries before the light came on). Only an AFFIRMATIVE command shape is repaired: the switch verb must open
# the utterance / a sentence (after optional polite filler), so "I already turned off the lies" (a report) and "Don't turn
# off the watch" (a negation) are untouched and never become a light command.
_MISHEARD_LIGHT = r"watch|lite|lye|lies|lice|white|wite"
_LIGHT_MISHEAR_RE = re.compile(
    r"(?P<lead>(?:^\s*|[.!?]\s+)(?:(?:hey|ok|okay|zoe|please|kindly|just|go ahead and|can you|could you|would you|will you)[,\s]+)*)"
    rf"\b(?:turn|switch|flip)(?:ed|ped)?\s+(?P<onoff>on|off)\s+(?:the\s+)?(?P<noun>{_MISHEARD_LIGHT})\b", re.IGNORECASE)
# The same mishearing in the other word order ("turn the white on"): the particle comes AFTER the object, and the sentence must END
# there (a trailing clause is a different request), so "turn the white on the shelf" is untouched.
_LIGHT_MISHEAR_AFTER_RE = re.compile(
    r"(?P<lead>(?:^\s*|[.!?]\s+)(?:(?:hey|ok|okay|zoe|please|kindly|just|go ahead and|can you|could you|would you|will you)[,\s]+)*)"
    rf"\b(?:turn|switch|flip)(?:ed|ped)?\s+(?:the\s+)?(?P<noun>{_MISHEARD_LIGHT})\s+(?P<onoff>on|off)\s*(?=[.!?]|$)", re.IGNORECASE)
_RETRACTION_RE = re.compile(
    r"\b(?:don'?t|do not|never\s*mind|nevermind|cancel|stop|wait|actually|no|not|undo|scratch that|forget (?:it|that))\b", re.IGNORECASE)
_CONTROL_ACTIONS = frozenset({"turn_on", "turn_off", "set_brightness"})
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s*(?=[A-Za-z])")


# ZOE_DEVICE_MISHEAR_GUARD (default off): the 2026-11-06 morning class. A short "turn on the light" was heard with BOTH
# command words gone - the verb and its particle fused into one word ("shown"/"shone" for "turn on"/"switch on") and the noun
# heard as "lot" - so no matcher claimed it, the router head guessed lists, and the brain answered a request nobody made.
# With the flag on: "lot"/"lots" join the misheard light nouns in a switch frame, and the WHOLE utterance "<fused on-verb> the
# <light noun>" (nothing else said but polite filler) reads as "turn on the light". Off is byte-identical to before.
_MISHEARD_LIGHT_EXT = _MISHEARD_LIGHT + r"|lot|lots"
_LIGHT_MISHEAR_EXT_RE = re.compile(_LIGHT_MISHEAR_RE.pattern.replace(_MISHEARD_LIGHT, _MISHEARD_LIGHT_EXT), re.IGNORECASE)
_LIGHT_MISHEAR_AFTER_EXT_RE = re.compile(
    _LIGHT_MISHEAR_AFTER_RE.pattern.replace(_MISHEARD_LIGHT, _MISHEARD_LIGHT_EXT), re.IGNORECASE)
_FUSED_ON_LIGHT_RE = re.compile(
    r"^(?P<lead>\s*(?:(?:hey|ok|okay|zoe|zoey|please|kindly|just)[,\s]+)*)"
    rf"(?:shown|shone|shawn|showin'?|showing)\s+(?:the\s+|a\s+)?(?P<noun>lights?|lamps?|{_MISHEARD_LIGHT_EXT})"
    r"(?:\s+please)?\s*[.!?]*\s*$", re.IGNORECASE)
_PLURAL_LIGHT_NOUNS = frozenset({"lies", "lice", "lots", "lights", "lamps"})


def device_mishear_guard_enabled() -> bool:
    return env_bool("ZOE_DEVICE_MISHEAR_GUARD", False)


def _repair_light_mishear(value: str) -> str:
    def _fix(m: "re.Match[str]") -> str:
        return f"{m.group('lead')}turn {m.group('onoff')} the {'lights' if m.group('noun').lower() in _PLURAL_LIGHT_NOUNS else 'light'}"

    if not device_mishear_guard_enabled():
        return _LIGHT_MISHEAR_AFTER_RE.sub(_fix, _LIGHT_MISHEAR_RE.sub(_fix, value))
    fused = _FUSED_ON_LIGHT_RE.match(value or "")
    if fused:
        noun = "lights" if fused.group("noun").lower() in _PLURAL_LIGHT_NOUNS else "light"
        trail = value[len(value.rstrip()):]  # the padded ``text`` form (" ... ") keeps its padding
        return f"{fused.group('lead')}turn on the {noun}{trail}"
    return _LIGHT_MISHEAR_AFTER_EXT_RE.sub(_fix, _LIGHT_MISHEAR_EXT_RE.sub(_fix, value))


_AC_DOTTED_RE = re.compile(r"(?<![a-z0-9])a\.c\.?(?![a-z0-9])", re.IGNORECASE)

# A plain on / off of the AIR CON as a CLOSED grammar (``climate_switch``): an optional polite opener from a fixed list, ONE
# switch form (``CLIMATE_SWITCH_ADVERTISED``), an optional "the" / "my" / "our", an air-con noun, an optional fixed closer - and
# no other word anywhere (no room: main's parsers keep "in the <room>" in the device words, which the resolver cannot match),
# so a negation, a question or report frame, a delay, a connective or a second request can never match. It only says what the WORDS ask; the
# callers act on it only when the device the resolver picks for them is a CLIMATE unit (``smart_home_service.
# resolves_to_climate``): a switch that is named "Air Con" keeps main's behaviour exactly.
_CS_OPEN = r"(?:(?:hey|ok|okay|zoe|zoey|please|can\s+you|could\s+you|would\s+you|will\s+you)[,\s]+){0,3}"
_CS_NOUN = r"(?:(?:the|my|our)\s+)?(?P<noun>air[\s-]?con(?:ditioner|ditioning)?|ac|a/c)"
_CS_CLOSE = r"(?:[,\s]+(?:please|thanks|thank\s+you))?"
# (form, action): {dev} / {noun} is the air-con noun
_CS_FORMS = (
    (r"(?:turn|switch)\s+on\s+{dev}", "turn_on"), (r"(?:turn|switch)\s+off\s+{dev}", "turn_off"),
    (r"turn\s+{dev}\s+on", "turn_on"), (r"turn\s+{dev}\s+off", "turn_off"),
    (r"put\s+{noun}\s+on", "turn_on"), (r"put\s+{noun}\s+off", "turn_off"),
    (r"start\s+{noun}", "turn_on"), (r"(?:stop|kill)\s+{noun}", "turn_off"),
    (r"{dev}\s+on", "turn_on"), (r"{dev}\s+off", "turn_off"),
)
#: the forms this grammar ADVERTISES, one example each (docs and ``tests/test_aircon_resolved_device.py`` read this list): each
#: switches the resolved climate unit on EVERY live path - voice with the router agreeing, disagreeing and the veto off, typed
#: chat with the head agreeing and disagreeing, and the ``/api/skybridge/resolve`` route. A form that does not is not in the grammar.
CLIMATE_SWITCH_ADVERTISED = (
    ("turn on the air con", "turn_on"), ("turn off the air con", "turn_off"), ("switch on the air con", "turn_on"),
    ("switch off the air con", "turn_off"), ("turn the air con on", "turn_on"), ("turn the air con off", "turn_off"),
    ("put the air con on", "turn_on"), ("put the air con off", "turn_off"), ("start the air con", "turn_on"),
    ("stop the air con", "turn_off"), ("kill the air con", "turn_off"), ("air con on", "turn_on"), ("air con off", "turn_off"),
)
_CS_RES: "list[tuple[re.Pattern[str], str]] | None" = None
#: a question that is a polite REQUEST ("can you turn on the air con?"): every other "?" asks, it does not tell
_CS_POLITE_RE = re.compile(r"^(?:(?:hey|ok|okay|zoe|zoey|please)[,\s]+)*(?:can|could|would|will)\s+you\b")


def _climate_switch_res() -> "list[tuple[re.Pattern[str], str]]":
    """The closed grammar, compiled once."""
    global _CS_RES
    if _CS_RES is None:
        _CS_RES = [(re.compile(rf"^{_CS_OPEN}{form.replace('{dev}', _CS_NOUN).replace('{noun}', _CS_NOUN)}{_CS_CLOSE}$"), action)
                   for form, action in _CS_FORMS]
    return _CS_RES


def climate_switch(message: str) -> "tuple[str, str] | None":
    """``(action, device words)`` when the WHOLE of ``message`` is a plain on / off of the air con in the closed grammar above
    ("turn off the air con" -> ("turn_off", "air con"), "stop the AC please" -> ("turn_off", "ac")); else None. Pure. The grammar is CLOSED: a negation,
    a question, a report, a delay or a second request has no place in any of its forms, so none can match. Decided on the RAW
    words: a trailing "?" asks (refused) unless the sentence opens "can / could / would / will you"."""
    raw = " ".join(_AC_DOTTED_RE.sub("ac", (message or "").lower().replace("\u2019", "'")).split())
    if raw.rstrip(" .!").endswith("?") and not _CS_POLITE_RE.match(raw):
        return None
    words = raw.strip(" .!?")
    if not words:
        return None
    for rx, action in _climate_switch_res():
        m = rx.match(words)
        if m:
            return action, " ".join(m.group("noun").split())
    return None


def _classify_home(raw_message: str, text: str) -> "SkybridgeIntent | None":
    """The smart-home parse, with two live-failure repairs on top of ``_classify_home_parse``: the device noun after a
    switch verb is repaired when Moonshine misheard it, and a control command that swallowed the sentences spoken AFTER it
    ("Turn on the light. <other talk>": the device query ran to the end of the string and no device matched) is re-parsed
    from the sentence that holds the command."""
    raw_message = _repair_light_mishear(raw_message)
    text = _repair_light_mishear(text)
    if "a.c" in text:      # "the a.c." is "the ac": its dots must not read as sentence ends below
        raw_message, text = (_AC_DOTTED_RE.sub("ac", v) for v in (raw_message, text))
    intent = _classify_home_parse(raw_message, text)
    if intent is not None and intent.action in _CONTROL_ACTIONS and re.search(r"[.!?]", intent.query or ""):
        sentences = _SENTENCE_SPLIT_RE.split(raw_message.strip())
        for i, sentence in enumerate(sentences):
            lead = f" {re.sub(r'[.!?,;:]+$', '', sentence.lower().strip())} "
            sub = _classify_home_parse(sentence, lead)
            if sub is not None and sub.action == intent.action and not re.search(r"[.!?]", sub.query or ""):
                trailing = " ".join(sentences[i + 1:])
                if _RETRACTION_RE.search(trailing):
                    return None  # later speech retracts / qualifies the command: do not act on the first sentence
                if _HOME_DEVICE_NOUN.search(trailing.lower()):
                    return intent  # later speech names the device ("... The bedroom light."): keep the whole-utterance parse
                return sub
    return intent


def _classify_home_parse(raw_message: str, text: str) -> "SkybridgeIntent | None":
    """The smart-home parse: the original text first (so every command that already worked keeps its exact result), and the
    filler-stripped text only when the original parse failed or kept the polite frame in its device query."""
    original = _classify_smart_home(text)
    if original is not None and _original_parse_stands(original):
        return original
    stripped = _home_text(raw_message, text)
    if stripped == text:
        return original
    return _classify_smart_home(stripped) or original


_NEGATED_OR_REPORTED_SWITCH_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|didn'?t|won'?t|no\s+need\s+to|stop)\s+(?:\w+\s+){0,2}?(?:turn|switch|flip|put|dim|brighten)\b"
    r"|\b(?:i|we|you|he|she|they|someone|somebody|who|nobody)\s+(?:(?:just|already|have|had|'ve)\s+)*(?:turned|switched|flipped)\b"
    r"|\b(?:i|we)'ve\s+(?:(?:just|already)\s+)*(?:turned|switched|flipped)\b")


# ── Climate settings: "set the air con to 24", "put the air con on heat", "set the air con fan to low" ───────────────────────
# Each is the WHOLE utterance (after polite filler), opening with the verb: "I set the air con to 24 earlier" (a report), "don't
# set the air con to 24" (a negation) and "what is the air con set to" (a question) match none of them. The device words go to
# the resolver, which finds the unit as it finds a light (a named room wins; a bare command takes the one in the speaker's room).
_CLIMATE_LEAD = r"^\s*(?:(?:please|kindly|just|hey|ok|okay|zoe|zoey|can you|could you|would you|will you)[,\s]+)*"
_CLIMATE_VERB = r"(?:set|turn|put|switch|change|make)\s+(?:the\s+|my\s+|our\s+)?"
#: a climate device by its NOUN: an air conditioner (every way of saying it), the heating, a heat pump
_CLIMATE_NOUN = r"(?:air[\s-]?con(?:ditioner|ditioning)?|(?<![a-z0-9])a[./]?c(?![a-z0-9])|heat(?:ing)?\s+pump|heating|cooling)"
_AIRCON_PHRASE = rf"(?:[a-z']+\s+){{0,3}}?{_CLIMATE_NOUN}"
_CLIMATE_TAIL = r"(?:\s+please)?\s*[.!?]*\s*$"
_CLIMATE_TEMP_RE = re.compile(
    _CLIMATE_LEAD + _CLIMATE_VERB
    + rf"(?P<dev>{_AIRCON_PHRASE}|(?:[a-z']+\s+){{0,3}}?(?P<loose>temperature|thermostat))"
    + r"(?:\s+(?:up|down))?\s+to\s+(?P<deg>\d{1,2}(?:\.5)?)\s*(?:°\s*c?|degrees?(?:\s+celsius)?|celsius)?" + _CLIMATE_TAIL)
_CLIMATE_FAN_RE = re.compile(
    _CLIMATE_LEAD + _CLIMATE_VERB + rf"(?P<dev>{_AIRCON_PHRASE})\s+fan(?:\s+speed)?\s+(?:to|on)\s+"
    r"(?P<fan>quiet|low|medium|mid|high|auto(?:matic)?)" + _CLIMATE_TAIL)
_CLIMATE_MODE_RE = re.compile(
    _CLIMATE_LEAD + _CLIMATE_VERB + rf"(?P<dev>{_AIRCON_PHRASE})\s+(?:to|on|onto|into)\s+"
    r"(?P<mode>cool(?:ing)?|heat(?:ing)?|dry|fan(?:\s+only)?|auto(?:matic)?)(?:\s+mode)?" + _CLIMATE_TAIL)
# A PRESET ("put the air con on eco", "set the heat pump to boost mode") and a SWING setting ("set the air con swing to
# vertical"): Home Assistant's own words for them vary by unit, so the word said is sent as it is and the resolver checks it
# against the unit's own ``preset_modes`` / ``swing_modes`` (nothing is sent for one it does not list).
_CLIMATE_PRESET_RE = re.compile(
    _CLIMATE_LEAD + _CLIMATE_VERB + rf"(?P<dev>{_AIRCON_PHRASE})\s+(?:to|on|onto|into)\s+"
    r"(?P<preset>eco|boost|sleep|comfort|away|home|quiet|turbo|powerful)(?:\s+mode)?" + _CLIMATE_TAIL)
_CLIMATE_SWING_RE = re.compile(
    _CLIMATE_LEAD + _CLIMATE_VERB + rf"(?P<dev>{_AIRCON_PHRASE})\s+swing\s+(?:to|on)\s+"
    r"(?P<swing>off|on|vertical|horizontal|both|auto)" + _CLIMATE_TAIL)
# A QUESTION about a climate unit: "is the air con on?", "what's the AC set to?", "what temperature is the heating on?". The
# whole utterance, naming the unit by its noun; answered from the unit's own state (``smart_home_service``, ``climate_status``).
_CLIMATE_STATUS_RES = (
    re.compile(_CLIMATE_LEAD + r"(?:is|are)\s+(?:the\s+|my\s+|our\s+)?" + rf"(?P<dev>{_AIRCON_PHRASE})"
               + r"(?:\s+still)?\s+(?:on|off|running|going|working)" + _CLIMATE_TAIL),
    re.compile(_CLIMATE_LEAD + r"what(?:'s|\s+is)\s+(?:the\s+|my\s+|our\s+)?" + rf"(?P<dev>{_AIRCON_PHRASE})"
               + r"\s+(?:set\s+(?:to|at|on)|on|at|doing)" + _CLIMATE_TAIL),
    re.compile(_CLIMATE_LEAD + r"what\s+(?:temperature|temp)\s+is\s+(?:the\s+|my\s+|our\s+)?" + rf"(?P<dev>{_AIRCON_PHRASE})"
               + r"(?:\s+(?:set\s+(?:to|at|on)|on|at))?" + _CLIMATE_TAIL),
)
# The INDOOR temperature ("what's the temperature in the house?", "what's the temp inside", "how warm is it in here"): read from
# the climate unit's own MEASURED temperature, never its set point (``smart_home_service``, action ``indoor_temperature``).
_INDOOR_PLACE = (r"(?:in\s+(?:here|the\s+(?:house|home|flat|apartment))|inside(?:\s+the\s+(?:house|home|flat|apartment))?"
                 r"|indoors|at\s+home)(?:\s+(?:right\s+)?now)?")
_INDOOR_TEMP_RES = (
    re.compile(_CLIMATE_LEAD + r"what(?:'s|\s+is)\s+the\s+(?:temperature|temp)\s+" + _INDOOR_PLACE + _CLIMATE_TAIL),
    re.compile(_CLIMATE_LEAD + r"how\s+(?:warm|hot|cold|cool)\s+is\s+it\s+" + _INDOOR_PLACE + _CLIMATE_TAIL),
)
# A temperature in words ("set the air con to twenty three", "twenty two and a half degrees"): 10 to 39, read as digits.
_SPOKEN_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
_SPOKEN_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
                 "seventeen": 17, "eighteen": 18, "nineteen": 19}
_SPOKEN_DEGREES_RE = re.compile(
    r"\b(?:(?P<teen>" + "|".join(_SPOKEN_TEENS) + r")|(?P<tens>twenty|thirty)(?:[\s-](?P<unit>" + "|".join(_SPOKEN_UNITS) + r"))?)"
    r"(?P<half>\s+(?:point\s+five|and\s+a\s+half))?\b")


def _spoken_degrees(text: str) -> str:
    """``text`` with a temperature said in words turned into digits ("to twenty three" -> "to 23", "twenty two and a half
    degrees" -> "22.5 degrees"): only a number right after "to" / "it" or right before "degrees", so nothing else is touched."""
    def sub(m: "re.Match[str]") -> str:
        if not (re.search(r"\b(?:to|it)\s+$", text[:m.start()]) or re.match(r"\s*(?:°|degrees?\b|celsius\b)", text[m.end():])):
            return m.group(0)
        n = _SPOKEN_TEENS[m.group("teen")] if m.group("teen") else (
            (20 if m.group("tens") == "twenty" else 30) + _SPOKEN_UNITS.get(m.group("unit") or "", 0))
        return f"{n}.5" if m.group("half") else str(n)

    return _SPOKEN_DEGREES_RE.sub(sub, text)


_HVAC_MODE_OF = {"cool": "cool", "cooling": "cool", "heat": "heat", "heating": "heat", "dry": "dry", "fan": "fan_only",
                 "fan only": "fan_only", "auto": "auto", "automatic": "auto"}
_FAN_MODE_OF = {"quiet": "quiet", "low": "low", "medium": "medium", "mid": "medium", "high": "high", "auto": "auto",
                "automatic": "auto"}


# A CHANGE of temperature: "a bit warmer", "two degrees cooler", "make it warmer in the bedroom", "turn the heating up",
# "turn up the air con by 2". Warmer / hotter / up = a higher target; cooler / colder / down = a lower one. ``a bit`` (or no
# amount) is ONE step of ``CLIMATE_DEFAULT_STEP`` degrees. Each is the WHOLE utterance, like the settings above.
_CLIMATE_AMOUNT = (r"(?P<amt>a\s+(?:little\s+)?(?:bit|little|touch|tad)|a\s+degree|half\s+a\s+degree"
                   r"|(?P<n>\d{1,2}(?:\.5)?|one|two|three|four|five)\s+degrees?)")
_CLIMATE_WARM = r"(?P<dir>warmer|hotter|cooler|colder)"
_CLIMATE_ROOM_TAIL = r"(?:\s+in\s+(?:here|(?:the\s+)?(?P<room>[a-z']+(?:\s+[a-z']+)?)))?"
_CLIMATE_TEMP_WORDS = r"(?:[a-z']+\s+){0,3}?(?:temperature|thermostat)"
_CLIMATE_REL_RES = (
    # "a bit warmer", "two degrees cooler please", "a little cooler in the bedroom"
    re.compile(_CLIMATE_LEAD + rf"(?:{_CLIMATE_AMOUNT}\s+)?{_CLIMATE_WARM}" + _CLIMATE_ROOM_TAIL + _CLIMATE_TAIL),
    # "make it a bit warmer", "make the bedroom two degrees cooler", "make the air con colder", "make it warmer in here"
    re.compile(_CLIMATE_LEAD + r"(?:make|get)\s+(?:it|things|(?:the\s+|my\s+|our\s+)?(?P<dev>[a-z']+(?:\s+[a-z']+){0,3}?))\s+"
               + rf"(?:{_CLIMATE_AMOUNT}\s+)?{_CLIMATE_WARM}" + _CLIMATE_ROOM_TAIL + _CLIMATE_TAIL),
    # "turn the heating up", "turn the air con down by two degrees", "turn the temperature up a bit"
    re.compile(_CLIMATE_LEAD + r"(?:turn|put)\s+(?:the\s+|my\s+|our\s+)?" + rf"(?P<dev>{_AIRCON_PHRASE}|{_CLIMATE_TEMP_WORDS})"
               + r"\s+(?P<dir>up|down)" + rf"(?:\s+(?:by\s+)?{_CLIMATE_AMOUNT})?" + _CLIMATE_TAIL),
    # "turn up the heating", "turn down the air con a bit", "turn up the temperature by two degrees"
    re.compile(_CLIMATE_LEAD + r"turn\s+(?P<dir>up|down)\s+(?:the\s+|my\s+|our\s+)?" + rf"(?P<dev>{_AIRCON_PHRASE}|{_CLIMATE_TEMP_WORDS})"
               + rf"(?:\s+(?:by\s+)?{_CLIMATE_AMOUNT})?" + _CLIMATE_TAIL),
)
#: what ``a bit`` / no amount means: one degree (a unit with a coarser step rounds it to its own step)
CLIMATE_DEFAULT_STEP = 1.0
_NUMBER_WORDS = {"one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0, "five": 5.0}
_CLIMATE_UNIT = r"(?P<unit>°\s*c?|degrees?(?:\s+celsius)?|celsius)"
# A SETTING with no device noun: "set the bedroom to 22", "make the lounge 21 degrees", "make it 21 degrees in the bedroom".
# Only a temperature in 1-2 digits, and never when the words name something else that is set to a number (a light, a timer,
# an alarm, the volume, the music, a speaker ...): those keep their own rules.
_CLIMATE_ROOM_SET_RES = (
    re.compile(_CLIMATE_LEAD + r"(?:set|put|change)\s+(?:the\s+|my\s+|our\s+)?(?P<room>[a-z']+(?:\s+[a-z']+)?)\s+to\s+"
               + r"(?P<deg>\d{1,2}(?:\.5)?)\s*" + _CLIMATE_UNIT + "?" + _CLIMATE_TAIL),
    re.compile(_CLIMATE_LEAD + r"make\s+(?:the\s+|my\s+|our\s+)?(?P<room>[a-z']+(?:\s+[a-z']+)?)\s+"
               + r"(?P<deg>\d{1,2}(?:\.5)?)\s*" + _CLIMATE_UNIT + _CLIMATE_TAIL),
    re.compile(_CLIMATE_LEAD + r"make\s+it\s+(?P<deg>\d{1,2}(?:\.5)?)\s*" + _CLIMATE_UNIT
               + r"(?:\s+in\s+(?:here|(?:the\s+)?(?P<room>[a-z']+(?:\s+[a-z']+)?)))?" + _CLIMATE_TAIL),
)
_NOT_A_ROOM = re.compile(
    r"\b(?:lights?|lamps?|switch(?:es)?|plugs?|fans?|timers?|alarms?|volume|music|songs?|speakers?|tv|television|radio"
    r"|brightness|reminders?|clock|time|oven|kettle|blinds?|curtains?|it|that|this|them|me|you|everything|all|page|level"
    r"|channel|count|counter|score|mode|colou?rs?|tone|voice|sound|text|message|story|tea|coffee|water|bath)\b")


def _climate_amount(m: "re.Match[str]") -> float:
    """The size of a change, in the unit's own degrees: a stated number, half a degree, or one step."""
    n = m.group("n")
    if n:
        return _NUMBER_WORDS.get(n) or float(n)
    if (m.group("amt") or "").startswith("half"):
        return 0.5
    return CLIMATE_DEFAULT_STEP


def _is_room_only(words: str) -> bool:
    """Are these words ONLY a room ("the bedroom", "my study", "the living room")? The resolver's own room words, read lazily."""
    try:
        import smart_home_service as _shs
    except Exception:  # noqa: BLE001 - no room list: not a room
        return False
    w = _clean_device(words).strip().lower()
    return bool(w) and ((_shs._room_of(w) or "").lower() == w or w in getattr(_shs, "_KNOWN_ROOMS", set()))


def _classify_climate_change(text: str) -> "SkybridgeIntent | None":
    """A change of temperature (``_CLIMATE_REL_RES``: ``set_temperature`` with ``delta``) or a setting that names a room and
    no device (``_CLIMATE_ROOM_SET_RES``). Words that name no climate device are ``device_unverified``: the resolver acts only
    in a house that HAS a climate device (and, for a room, one in that room); otherwise the turn goes on untouched."""
    for rx in _CLIMATE_REL_RES:
        m = rx.match(text)
        if not m:
            continue
        dev = m.groupdict().get("dev") or ""
        named = bool(re.search(_CLIMATE_NOUN, dev))
        if dev and not named and _NOT_A_ROOM.search(dev) and not re.search(r"\b(?:temperature|thermostat)\b", dev):
            return None                     # "make the colours warmer": not the temperature
        if dev and not named and not re.search(r"\b(?:temperature|thermostat)\b", dev) and not _is_room_only(dev):
            # words that are neither a climate device, the temperature, nor ONLY a room ("make the soup warmer", "the kitchen
            # freezer cooler"): not a climate command, so the turn never waits on the home hub's device listing
            return None
        words = re.sub(r"\b(?:temperature|thermostat)\b", " ", f"{dev} {m.groupdict().get('room') or ''}")
        sign = 1.0 if m.group("dir") in ("warmer", "hotter", "up") else -1.0
        return ClimateIntent(domain="smart_home", action="set_temperature", query=_clean_device(words),
                               delta=sign * _climate_amount(m), device_unverified=not named,
                               temp_named=bool(re.search(r"\b(?:temperature|thermostat|degrees?)\b", m.group(0))))
    for rx in _CLIMATE_ROOM_SET_RES:
        m = rx.match(text)
        if not m:
            continue
        room = m.group("room") or ""
        if room and (_NOT_A_ROOM.search(room) or re.search(_CLIMATE_NOUN + r"|\b(?:temperature|thermostat)\b", room)):
            continue                        # not a room ("make it 21 degrees" is the next shape's, not a room called "it")
        if not room and not m.group("unit"):
            return None
        return ClimateIntent(domain="smart_home", action="set_temperature", query=_clean_device(room),
                               degrees=float(m.group("deg")), device_unverified=True, temp_named=bool(m.group("unit")))
    return None


def _classify_climate_setting(text: str) -> "SkybridgeIntent | None":
    if _SPOKEN_DEGREES_RE.search(text):
        text = _spoken_degrees(text)
    if any(rx.match(text) for rx in _INDOOR_TEMP_RES):
        return ClimateIntent(domain="smart_home", action="indoor_temperature")
    for rx in _CLIMATE_STATUS_RES:
        m = rx.match(text)
        if m:
            return SkybridgeIntent(domain="smart_home", action="climate_status", query=_clean_device(m.group("dev")))
    m = _CLIMATE_SWING_RE.match(text)
    if m:
        return ClimateIntent(domain="smart_home", action="set_swing_mode", query=_clean_device(m.group("dev")),
                               setting=m.group("swing"))
    m = _CLIMATE_PRESET_RE.match(text)
    if m:
        return ClimateIntent(domain="smart_home", action="set_preset_mode", query=_clean_device(m.group("dev")),
                               setting=m.group("preset"))
    m = _CLIMATE_FAN_RE.match(text)
    if m:
        return ClimateIntent(domain="smart_home", action="set_fan_mode", query=_clean_device(m.group("dev")),
                               setting=_FAN_MODE_OF[m.group("fan")])
    m = _CLIMATE_MODE_RE.match(text)
    if m:
        return ClimateIntent(domain="smart_home", action="set_hvac_mode", query=_clean_device(m.group("dev")),
                               setting=_HVAC_MODE_OF[re.sub(r"\s+", " ", m.group("mode"))])
    m = _CLIMATE_TEMP_RE.match(text)
    if m:
        loose = bool(m.group("loose"))
        # "the temperature" / "the thermostat" names no device: Zoe's only if the house HAS a climate device (the resolver
        # hands the turn on untouched otherwise), and the device words are whatever came before the noun ("bedroom").
        dev = re.sub(r"\b(?:temperature|thermostat)\b", " ", m.group("dev")) if loose else m.group("dev")
        return ClimateIntent(domain="smart_home", action="set_temperature", query=_clean_device(dev),
                               degrees=float(m.group("deg")), device_unverified=loose, temp_named=loose)
    return _classify_climate_change(text)


def _classify_smart_home(text: str) -> "SkybridgeIntent | None":
    """Classify a smart-home command for the Home Assistant bridge. `text` is the
    lowercased message padded with surrounding spaces. Device control is
    household-shared (no identity gate), like clock and music."""
    # Onboarding — the owner's key ask: a way to GROW the home from the panel.
    # "add a device", "set up a new light", "connect a plug", "pair a sensor".
    # Placed first so the "device" keyword here can't be swallowed by the generic
    # overview rule below. (Smart-home runs AFTER list parsing upstream, so
    # "add milk to the list" never reaches here.)
    if re.search(
        r"\b(?:add|set\s*up|connect|pair|onboard|install)\s+"
        r"(?:(?:a|an|another|new|my|some|smart)\s+)*"
        r"(?:device|light|lamp|bulb|plug|switch|outlet|speaker|sensor|gadget|thing)s?\b",
        text,
    ):
        return SkybridgeIntent(domain="smart_home", action="add_device")
    # Tile taps carry the device's EXACT HA entity id as an "@domain.entity" marker
    # so a tap controls exactly its device (never a fuzzy name match). Voice never
    # includes it. This is the authoritative, unambiguous control path.
    ent_match = re.search(r"@([a-z_]+\.[a-z0-9_]+)", text)
    if ent_match:
        entity_id = ent_match.group(1)
        rest = (text[: ent_match.start()] + " " + text[ent_match.end():])
        if entity_id.startswith(("scene.", "script.")):
            return SkybridgeIntent(domain="smart_home", action="activate_scene", entity_id=entity_id)
        pct_match = re.search(r"to\s+(\d{1,3})\s*(?:%|percent)", rest)
        if pct_match:
            pct = max(0, min(100, int(pct_match.group(1))))
            return SkybridgeIntent(domain="smart_home", action="set_brightness", entity_id=entity_id, duration_seconds=pct)
        # Read the LEADING control verb, not any "off" that might sit in the device
        # name (e.g. "turn on Off Switch @…" is a turn_on).
        verb = re.search(r"\b(?:turn|switch|flip|put)\s+(on|off)\b", rest)
        off = (verb.group(1) == "off") if verb else bool(re.search(r"\boff\b", rest))
        return SkybridgeIntent(domain="smart_home", action="turn_off" if off else "turn_on", entity_id=entity_id)
    # Scene / routine activation: "activate the movie time scene", "run good night".
    m = re.search(r"\b(?:activate|run|start|trigger|enable|set)\s+(?:the\s+)?(.+?)\s+scene\b", text)
    if m:
        return SkybridgeIntent(domain="smart_home", action="activate_scene", query=m.group(1).strip())
    m = re.search(r"\bscene\s+(?:called\s+)?(.+?)\s*$", text)
    if m:
        return SkybridgeIntent(domain="smart_home", action="activate_scene", query=m.group(1).strip())
    # A NEGATED or REPORTED switch ("don't turn the heater on", "I turned the heater off") is not a command: the toggle shapes
    # below are unanchored and would otherwise act on it. It goes on to the brain.
    if _NEGATED_OR_REPORTED_SWITCH_RE.search(text):
        return None
    climate = _classify_climate_setting(text)
    if climate is not None:
        return climate
    has_device = bool(_HOME_DEVICE_NOUN.search(text))
    # Brightness: "dim the kitchen lamp to 40%", "set the lights to 80 percent".
    # (No trailing \b after % — a "%" before a space is not a word boundary.)
    m = re.search(r"\b(?:dim|set|turn|put)\s+(?:the\s+)?(.+?)\s+to\s+(\d{1,3})\s*(?:%|percent)", text)
    # A percentage of something that is NOT brightness ("fan speed to 50%", "blind position to 30%") is not a dim.
    if m and has_device and not _NOT_BRIGHTNESS_RE.search(m.group(1)):
        pct = max(0, min(100, int(m.group(2))))
        return SkybridgeIntent(domain="smart_home", action="set_brightness", query=_clean_device(m.group(1)), duration_seconds=pct)
    if has_device and re.search(r"\bdim(?:mer)?\b", text):
        return SkybridgeIntent(domain="smart_home", action="set_brightness", query=_clean_device(text), duration_seconds=25)
    if has_device and re.search(r"\bbrighten\b", text):
        return SkybridgeIntent(domain="smart_home", action="set_brightness", query=_clean_device(text), duration_seconds=100)
    # Explicit command: "turn on the lamp", "switch off the fan".
    m = re.search(r"\b(?:turn|switch|flip|put)\s+(on|off)\s+(?:the\s+)?(.*?)\s*$", text)
    if m and has_device:
        action = "turn_on" if m.group(1) == "on" else "turn_off"
        return SkybridgeIntent(domain="smart_home", action=action, query=_clean_device(m.group(2)))
    # State query BEFORE the bare "X on/off" toggle so "is the light on" / "what
    # lights are on" read as a question, not a command.
    if has_device and re.search(r"\b(?:is|are|what|which|how)\b.*\b(?:on|off|status)\b", text):
        return SkybridgeIntent(domain="smart_home", action="status", query=_clean_device(text))
    # Bare toggle: "lights on", "fan off".
    m = re.search(r"\b(.+?)\s+(on|off)\s*$", text)
    if m and has_device:
        action = "turn_on" if m.group(2) == "on" else "turn_off"
        return SkybridgeIntent(domain="smart_home", action=action, query=_clean_device(m.group(1)))
    # A switch verb + on/off + a thing Zoe has no noun for ("turn the kettle on", "switch off the heater"): a device command
    # whose device only the HOUSE knows. Claimed as an UNVERIFIED device: the resolver finds a real device by that name or the
    # turn goes on to the brain untouched (smart_home_service.resolve_smart_home), so "turn the page" can never be answered
    # "I couldn't find page".
    soft = _unverified_device_command(text)
    if soft is not None:
        return soft
    # A control verb + a device but NO on / off / level ("turn the light", "let's switch the lamp"): ask, never guess. Anything else
    # that already parsed returned above; this only claims the bare verb-device shape.
    m = re.search(r"\b(?:turn|switch|flip)\s+(?:the\s+|my\s+|our\s+)?([a-z' ]*?)\s*$", text)
    if (m and has_device and _HOME_DEVICE_NOUN.fullmatch((m.group(1) or "").split()[-1] if (m.group(1) or "").split() else "")
            and len((m.group(1) or "").split()) <= 3
            and not re.search(r"\b(?:on|off|of|up|down|to|into|around|over|back|all|status|brighter|dimmer)\b", text)):
        return SkybridgeIntent(domain="smart_home", action="clarify_state", query=_clean_device(m.group(1)))
    # Overview: "smart home", "show me the devices", "control the lights".
    if re.search(r"\bsmart\s*home\b|\bdevices?\b", text):
        return SkybridgeIntent(domain="smart_home", action="status")
    if has_device and re.search(r"\b(show|see|control|manage|list of)\b", text):
        return SkybridgeIntent(domain="smart_home", action="status", query=_clean_device(text))
    return None


# Words that are never a household device in a switch frame: media / UI / pronouns / sweeps.
_NOT_A_DEVICE_WORDS = frozenset({
    "page", "pages", "tv", "television", "telly", "music", "radio", "volume", "sound", "song", "songs", "channel", "channels",
    "timer", "timers", "alarm", "alarms", "news", "screen", "brightness", "it", "that", "this", "them", "those", "these",
    "up", "down", "everything", "all", "anything", "something", "off", "on", "back", "around", "over", "out", "in",
    "story", "card", "leaf", "corner", "tide", "heat", "table", "tables", "key", "wheel", "car", "engine", "head",
    "player", "spotify", "netflix", "youtube", "playlist", "album", "track", "mic",
    "microphone", "bluetooth", "airplane", "mode", "subtitles", "captions", "do", "not", "disturb",
})
_UNVERIFIED_BEFORE_RE = re.compile(r"^\s*(?:(?:please|zoe)\s+)*(?:turn|switch|flip)\s+(?P<onoff>on|off)\s+(?:the\s+|my\s+|our\s+)(?P<obj>[a-z']+(?:\s+[a-z']+){0,2})\s*$")
_UNVERIFIED_AFTER_RE = re.compile(r"^\s*(?:(?:please|zoe)\s+)*(?:turn|switch|flip)\s+(?:the\s+|my\s+|our\s+)(?P<obj>[a-z']+(?:\s+[a-z']+){0,2})\s+(?P<onoff>on|off)\s*$")


def _unverified_device_command(text: str) -> "SkybridgeIntent | None":
    """"turn the <thing> on/off" / "switch off the <thing>" for a <thing> that is neither a known device noun nor a non-device
    word. A determiner (the / my / our) is REQUIRED - "turn off everything", "turn it on" and "turn on music" keep their
    other owners. The intent is ``device_unverified``: only the house's own device list can confirm it."""
    m = _UNVERIFIED_BEFORE_RE.match(text) or _UNVERIFIED_AFTER_RE.match(text)
    if not m:
        return None
    words = m.group("obj").split()
    if any(w in _NOT_A_DEVICE_WORDS for w in words) or _HOME_DEVICE_NOUN.search(m.group("obj")):
        return None
    action = "turn_on" if m.group("onoff") == "on" else "turn_off"
    return SkybridgeIntent(domain="smart_home", action=action, query=" ".join(words), device_unverified=True)


def _clean_device(value: str) -> str:
    """Strip control VERBS/grammar so the device words survive for matching. The
    device-class noun (light/lamp/switch/…) and any "all"/room words are KEPT —
    the resolver needs them to tell a singular target from an all-class sweep."""
    # A leading switch VERB goes whole ("switch the heater off" -> "heater"); "switch" stays when it is the device ("light switch").
    value = re.sub(r"^\s*(?:turn|switch|flip|put)\s+(?=\S)", "", (value or "").strip().lower(), count=1)
    words = re.split(r"\s+", value.strip())
    drop = {"turn", "flip", "put", "set", "dim", "dimmer", "brighten",
            "on", "off", "the", "a", "an", "my", "our", "to", "please",
            "show", "me", "see", "control", "manage", "is", "are", "what",
            "which", "how", "status"}
    kept = [w for w in words if w and w not in drop]
    return " ".join(kept).strip()


async def _resolve_with_db(intent: SkybridgeIntent, user_id: str, db: Any, *, context: dict[str, Any] | None = None,
                           acting: "memory_actor.Acting | None" = None, stamps_at: dict | None = None) -> dict[str, Any]:
    # ``acting`` / ``stamps_at``: the request's snapshot, taken by ``resolve_skybridge_request`` before it awaited anything and
    # handed to every resolver below; a direct call (tests) hands none and each resolver then takes its own, first
    if intent.domain == "clock":
        return _resolve_clock(intent)
    if intent.domain == "calendar":
        try:
            if intent.action == "create_event":
                return await _resolve_calendar_create(intent, user_id, db, stamps_at=stamps_at)
            if intent.action == "update_time":
                return await _resolve_calendar_update_time(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "edit_event":
                return await _resolve_calendar_edit_event(intent, user_id, db, context)
            if intent.action == "delete_event":
                return await _resolve_calendar_delete_event(intent, user_id, db, context, stamps_at=stamps_at)
        except calendar_service.EventRefused as exc:    # the Zoe OS kernel refused (ZOE_OS_CALENDAR=kernel): final, nothing written
            line = exc.line()
            return {"handled": True, "intent": {"domain": "calendar", "action": intent.action, "status": "refused"},
                    "spoken_summary": line, "cards": [_status_card("I can't change that event", line)], "actions": []}
        return await _resolve_calendar(intent, user_id, db)
    if intent.domain == "weather":
        try:
            return await _resolve_weather(intent, user_id, db)
        except kernel_door.Refused as exc:      # the Zoe OS kernel refused (ZOE_OS_LOOKUPS=kernel): final, nothing was sent
            return _action_refused("weather", intent, exc.line(), "I can't check the weather")
    if intent.domain == "lists":
        try:
            if intent.action == "add_item":
                return await _resolve_list_add_item(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "remove_item":
                return await _resolve_list_remove_item(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "complete_item":
                return await _resolve_list_complete_item(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "rename_item":
                return await _resolve_list_rename_item(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "correct_last_item":
                return await _resolve_list_correct_last(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "edit_item":
                return await _resolve_list_edit_item(intent, user_id, db, context, stamps_at=stamps_at)
            if intent.action == "create_list":
                return await _resolve_list_create(intent, user_id, db, stamps_at=stamps_at)
            if intent.action in ("share_list", "unshare_list"):
                return await _resolve_list_share(intent, user_id, db, context, stamps_at=stamps_at)
            return await _resolve_lists(intent, user_id, db, stamps_at=stamps_at)
        except ListRefused as exc:      # the Zoe OS kernel refused the change (ZOE_OS_LISTS=kernel): final, nothing was written
            return _list_refused(intent, exc.reason)
    if intent.domain == "people":
        if intent.action == "identity":
            return await _resolve_self_identity(user_id, db, kind=intent.query)
        if intent.action == "remember_fact":
            try:
                # the contacts resolver reads ``stamps_at is None`` as "the contacts door is off" (main's order, exactly): the request's
                # snapshot covers every area, so it is handed on only while THIS area's door is on
                return await _resolve_people_remember_fact(intent, user_id, db, acting=acting,
                                                           stamps_at=stamps_at if os_shadow.area_on("people") else None)
            except people_service.ContactRefused as exc:    # the Zoe OS kernel refused (ZOE_OS_PEOPLE=kernel): final, nothing written
                line = exc.line()
                return {"handled": True, "intent": {"domain": "people", "action": intent.action, "status": "refused"},
                        "spoken_summary": line, "cards": [_status_card("I can't change that contact", line)], "actions": []}
        if intent.action == "pending_offers":
            return await _resolve_people_pending_offers(user_id, db)
        if intent.action == "create":
            return await _resolve_people_create(intent, user_id, db, stamps_at=stamps_at)
        return await _resolve_people(intent, user_id, db)
    return {"handled": False, "intent": None, "spoken_summary": "", "cards": []}


def _resolve_clock(intent: SkybridgeIntent) -> dict[str, Any]:
    now, timezone_name = _clock_now()
    hour_str = str(now.hour % 12 or 12)
    spoken = f"It is {hour_str}:{now.strftime('%M %p')}."
    return {
        "handled": True,
        "intent": {"domain": "clock", "action": intent.action, "timezone": timezone_name},
        "spoken_summary": spoken,
        "cards": [{
            "component": "status",
            "props": {
                "source": "clock_show",
                "title": "Clock",
                "summary": spoken,
                "timezone": timezone_name,
                "iso": now.isoformat(),
                "hour": hour_str,
                "minute": now.strftime("%M"),
                "meridiem": now.strftime("%p"),
                "weekday": now.strftime("%A"),
                "date_label": now.strftime("%d %B"),
            },
        }],
    }


async def _resolve_voice_settings(intent: SkybridgeIntent) -> dict[str, Any]:
    """The "Zoe's voice" settings card: pick from the voices bin catalogue.

    Household-shared like clock/music — no identity gate (the kiosk panel is the
    primary surface). SET persists via voice_settings and the confirmation is
    naturally spoken in the NEW voice (the TTS path re-reads the preference).
    Preview is tap-only: the card's Preview buttons call /api/voice/preview from
    the panel (the typed/tap resolver path carries no audio).
    """
    import voice_settings

    spoken = "Here are the voices I can speak with."
    if intent.action == "set":
        matched = voice_settings.match_voice(intent.query)
        if matched is None:
            spoken = f"I don't have a voice called {intent.query}. Here's what I can use."
        else:
            try:
                await voice_settings.set_tts_voice(matched)
                spoken = "Done. This is my voice from now on."
            except ValueError:
                spoken = f"I don't have a voice called {intent.query}. Here's what I can use."
            except Exception:  # DB down etc. — honest failure, never a false "done"
                logger.warning("voice preference write failed", exc_info=True)
                spoken = "Sorry, I couldn't save that voice right now."

    current = await voice_settings.get_tts_voice()
    names = voice_settings.list_kokoro_voices()
    summary = (
        "Tap a voice to make it mine, or preview it first."
        if names
        else "The voice catalogue isn't available right now."
    )
    card = {
        "component": "voice_settings",
        "props": {
            "source": "voice_settings",
            "title": "Zoe's voice",
            "summary": summary,
            "current": current,
            "default": voice_settings.env_default_voice(),
            "sample_text": voice_settings.PREVIEW_TEXT,
            "voices": [
                {
                    "id": name,
                    "label": voice_settings.voice_label(name),
                    "zoe": name.startswith("zoe_"),
                }
                for name in names
            ],
        },
    }
    return {
        "handled": True,
        "intent": {"domain": "voice", "action": intent.action},
        "spoken_summary": spoken,
        "cards": [card],
    }


async def _maybe_commit(db: Any) -> None:
    commit = getattr(db, "commit", None)
    if callable(commit):
        await commit()


def _affected_rows(result: Any) -> int | None:
    if result is None:
        return None
    if isinstance(result, int):
        return result
    text = str(result)
    insert_match = re.search(r"\bINSERT\s+\d+\s+(\d+)\b", text)
    if insert_match:
        return int(insert_match.group(1))
    match = re.search(r"\b(?:UPDATE|DELETE)\s+(\d+)\b", text)
    return int(match.group(1)) if match else None


def _list_refused(intent: SkybridgeIntent, reason: str) -> dict[str, Any]:
    """The answer for a list change the Zoe OS kernel refused: said plainly, a status card, no action."""
    line = refusal_line(reason)
    return {"handled": True,
            "intent": {"domain": "lists", "action": intent.action, "list_type": intent.list_type, "status": "refused"},
            "spoken_summary": line, "cards": [_status_card("I can't change that list", line)], "actions": []}


def _action_refused(domain: str, intent: SkybridgeIntent, line: str, title: str) -> dict[str, Any]:
    """The answer for a music or home command the Zoe OS kernel refused: said plainly, a status card, no action."""
    return {"handled": True, "intent": {"domain": domain, "action": intent.action, "status": "refused"},
            "spoken_summary": line, "cards": [_status_card(title, line)], "actions": []}


def _status_card(title: str, body: str, *, status: str = "Needs context") -> dict[str, Any]:
    return {
        "component": "status",
        "props": {
            "title": title,
            "body": body,
            "status": status,
            "tone": "warn",
            "wide": True,
        },
    }


def _person_confirm_card(name: str, relationship: str | None, *, suggestion_id: str | None = None) -> dict[str, Any]:
    """A tappable "Add {name} as your {relationship}?" confirm card for the panel.

    The Add button re-issues a natural-language people_create command (the panel's
    only wired dispatch is `query` → /api/skybridge/resolve), so the contact is
    ALWAYS created server-side under the authenticated panel user — never trusted
    from the client. "Not now" is a client-only `dismiss` (clears the card, no
    round-trip). Shape mirrors `_status_card`: a `{component, props}` card the
    Skybridge renderer draws via `renderPersonConfirm`.
    """
    name = str(name or "").strip()
    rel = str(relationship or "").strip()
    add_query = f"add {name} as my {rel}" if rel else f"add {name} to my contacts"
    props: dict[str, Any] = {
        "title": f"Add {name} as your {rel}?" if rel else f"Add {name}?",
        "name": name,
        "relationship": rel,
        "icon": (name[:1] or "+").upper(),
        "status": "Suggested",
        "actions": [
            {"type": "query", "label": f"Add {name}", "query": add_query, "kind": "primary"},
            {"type": "dismiss", "label": "Not now", "kind": "normal"},
        ],
    }
    if suggestion_id:
        props["suggestion_id"] = str(suggestion_id)
    return {"component": "person_confirm", "props": props}


async def _resolve_people_pending_offers(user_id: str, db: Any) -> dict[str, Any]:
    """Surface pending person_create offers as tappable person_confirm cards.

    Reads the user-scoped, session-agnostic pending list (so backfill offers under
    the static 'backfill' session surface too) and turns each into an Add card.
    """
    from pending_suggestions import list_pending_contacts

    intent_dict = {"domain": "people", "action": "pending_offers"}
    offers = await list_pending_contacts(user_id, limit=6)
    cards: list[dict[str, Any]] = []
    for offer in offers:
        name = str(offer.get("name") or "").strip()
        if not name:
            continue
        cards.append(_person_confirm_card(name, offer.get("relationship"), suggestion_id=offer.get("id")))
    if not cards:
        return {
            "handled": True,
            "intent": intent_dict,
            "spoken_summary": "You have no new contacts to add right now.",
            "cards": [_status_card(
                "No contact suggestions",
                "When someone new comes up in conversation, I'll offer to add them here.",
                status="People",
            )],
        }
    spoken = f"You have {len(cards)} " + ("person" if len(cards) == 1 else "people") + " I can add to your contacts."
    return {
        "handled": True,
        "intent": intent_dict,
        "spoken_summary": spoken,
        "cards": cards,
    }


async def _resolve_people_create(intent: SkybridgeIntent, user_id: str, db: Any, *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """Create a contact from "add {name} as my {relationship}" — the Add button's
    command, handled deterministically here rather than via the brain fallback.

    Reuses the shared `_execute_people_create_direct` path (private-by-default,
    circle='circle', deduped), so a panel tap and a spoken command create the same
    full, editable contact.
    """
    from intent_router import Intent, _execute_people_create_direct

    name = (intent.person_name or "").strip()
    rel = (intent.relationship or "").strip()
    intent_dict = {"domain": "people", "action": "create", "query": name}
    if not name:
        return {
            "handled": True,
            "intent": intent_dict,
            "spoken_summary": "I didn't catch who to add.",
            "cards": [_status_card("Who should I add?", "Say e.g. “add Daniel as my brother”.", status="People")],
        }
    result = await _execute_people_create_direct(
        Intent("people_create", {"name": name, "relationship": rel or None}), user_id, stamps_at=stamps_at
    )
    if not result:
        return {
            "handled": True,
            "intent": intent_dict,
            "spoken_summary": f"I couldn't add {name} just now.",
            "cards": [_status_card("Couldn't add contact", f"Something went wrong adding {name}. Try again in a moment.", status="People")],
        }
    # Clear any pending offer(s) for this person so the Add card doesn't re-surface
    # for a contact that now exists (the NL query can't carry the suggestion id).
    try:
        from pending_suggestions import resolve_person_offers_by_name
        await resolve_person_offers_by_name(user_id, name)
    except Exception as exc:  # non-fatal — the contact was still created
        logger.debug("skybridge people/create: offer-resolve failed: %s", exc)
    spoken = f"Added {name}" + (f" as your {rel}." if rel else " to your contacts.")
    card = {
        "component": "status",
        "props": {
            "title": f"Added {name}",
            "body": spoken,
            "status": "Contacts",
            "tone": "hero",
            "wide": True,
        },
    }
    return {"handled": True, "intent": intent_dict, "spoken_summary": spoken, "cards": [card]}


def _intent_dict(intent: SkybridgeIntent) -> dict[str, Any]:
    return {
        "domain": intent.domain,
        "action": intent.action,
        "list_type": intent.list_type,
        "list_name": intent.list_name,
        "target_time": intent.target_time,
    }


def _auth_required_result(intent: SkybridgeIntent) -> dict[str, Any]:
    domain_labels = {
        "calendar": "calendar",
        "lists": "lists",
        "people": "people",
    }
    domain = domain_labels.get(intent.domain, "this data")
    title = f"Sign in to view {domain}"
    if intent.action in {"create_event", "update_time", "add_item", "complete_item", "remember_fact"}:
        title = f"Sign in to change {domain}"
    body = "Zoe needs to know who is speaking before showing or changing personal data."
    return {
        "handled": True,
        "auth_required": True,
        "intent": _intent_dict(intent),
        "spoken_summary": "Please authenticate on the touch panel to continue.",
        "cards": [{
            "component": "auth_challenge",
            "props": {
                "title": title,
                "body": body,
                "domain": domain,
                "action": intent.action,
            },
        }],
        "actions": [{"type": "auth_required", "domain": intent.domain, "action": intent.action}],
    }


async def _resolve_calendar_create(intent: SkybridgeIntent, user_id: str, db: Any, *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:      # the request's snapshot when ``resolve_skybridge_request`` handed one in; only a direct call takes one HERE
        stamps_at = calendar_service.stamps_now()      # the Zoe OS calendar door: stamped before anything is awaited
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Calendar changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change calendar", "Zoe needs to know who is speaking before creating calendar events.")],
            "actions": [],
        }
    start = intent.start_date or _today()
    if intent.query == RANGE_END_BEFORE_START:
        # "from 6pm to 9am": the end is before the start. Nothing is written; Zoe says so and asks.
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": f"That time for {intent.title} ends before it starts, so I haven't added it. What times should I use?",
            "cards": [_status_card("Not added", "The end time was before the start time. Nothing was changed.",
                                   status="Not added")],
            "actions": [],
        }
    if intent.query == DATE_NOT_READ:
        # "31 February", "the 14th": nothing is written; Zoe says so and asks.
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": intent.target_text,
            "cards": [_status_card("Not added", intent.target_text, status="Not added")],
            "actions": [],
        }
    event_id = str(uuid.uuid4())
    await calendar_service.spoken_create_event_record(
        db, event_id=event_id, user_id=user_id, title=intent.title, start_date=start.isoformat(),
        start_time=None if intent.all_day else intent.target_time, end_date=start.isoformat(),
        end_time=None if intent.all_day else (intent.end_time or None), all_day=1 if intent.all_day else 0, stamps_at=stamps_at)
    await _maybe_commit(db)
    write_receipts.record(user_id, "calendar", event_id, "skybridge:create_event")
    refreshed = await _resolve_calendar(SkybridgeIntent("calendar", "show", start.isoformat(), start, start), user_id, db)
    refreshed["intent"] = {"domain": "calendar", "action": "create_event", "event_id": event_id}
    # The read-back names the DAY and the TIME it was booked for, so a mis-heard day is caught by the listener at once.
    when = _spoken_when(start)
    refreshed["spoken_summary"] = (
        f"Added {intent.title} to your calendar {when}." if intent.all_day
        else f"Added {intent.title} to your calendar {when} from {_spoken_clock(intent.target_time)} to "
             f"{_spoken_clock(intent.end_time)}." if intent.end_time
        else f"Added {intent.title} {when} at {_spoken_clock(intent.target_time)}."
    )
    refreshed["actions"] = [{"type": "created", "domain": "calendar", "id": event_id}]
    return refreshed


def _spoken_when(day: date) -> str:
    """"today" / "tomorrow" / "on Friday" (within a week) / "on Friday 16 October" for a booked day."""
    today = _today()
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    if 0 < (day - today).days < 7:
        return f"on {day.strftime('%A')}"
    return f"on {day.strftime('%A')} {day.day} {day.strftime('%B')}"


def _spoken_clock(hhmm: str) -> str:
    """"12:00" -> "12 PM", "09:30" -> "9:30 AM" (how it is said, not how it is stored)."""
    try:
        hour, minute = int(hhmm[:2]), int(hhmm[3:5])
    except (ValueError, TypeError):
        return hhmm or ""
    suffix = "PM" if hour >= 12 else "AM"
    hour12 = hour % 12 or 12
    return f"{hour12}{f':{minute:02d}' if minute else ''} {suffix}"


def _score_event_for_target(event: dict[str, Any], target: str) -> int:
    score = 0
    # Explicit ISO date match — the disambiguator for ALL-DAY events, which carry no
    # time. It is parsed and then STRIPPED before the clock/token passes so its
    # digits can't be misread as a time (e.g. "2026-12-09" → a spurious 12:00) or
    # leak in as title tokens.
    remainder = target
    date_match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", target)
    if date_match:
        if str(event.get("start_date") or "")[:10] == date_match.group(0):
            score += 4
        remainder = target[:date_match.start()] + " " + target[date_match.end():]
    # "all day" shape — lets a tapped all-day row win a same-DATE tie against a
    # same-title timed row. Stripped so it can't leak in as title tokens.
    if re.search(r"\ball[ -]?day\b", remainder, re.IGNORECASE):
        remainder = re.sub(r"\ball[ -]?day\b", " ", remainder, flags=re.IGNORECASE)
        if event.get("all_day"):
            score += 2
    target_time = _parse_time(remainder)
    if target_time and str(event.get("start_time") or "")[:5] == target_time:
        score += 4
    # Query-syntax words from the tap templates ("edit/delete X AT <time> ON <date>
    # FROM/ON MY CALENDAR") — not event words. They must be filtered because the
    # token test below is a SUBSTRING match, so a stray "at" would match "Bath",
    # "Saturday", etc. and give a spurious point.
    target_tokens = {token for token in re.split(r"\W+", remainder.lower()) if token and token not in {"my", "the", "at", "on", "from", "calendar", "appointment", "event"}}
    haystack = " ".join(str(event.get(key) or "") for key in ("title", "category", "location")).lower()
    if not target_tokens:
        return score or 1
    return score + sum(1 for token in target_tokens if token in haystack)


async def _calendar_refusal(db: Any, user_id: str, event_id: Any, intent: SkybridgeIntent,
                            verb: str) -> "tuple[dict[str, Any] | None, dict[str, Any] | None]":
    """``(the stored row, None)`` when the member may change the chosen event; else ``(None, the answer)``. Read from the stored row through
    ``calendar_read.load_for_write`` (family-or-own, with its calendar's writable flag) - never from the client's context
    card. An id the caller cannot see is "not found", with no hint of whose it is or where it came from; a read-only or
    provider-owned event gets the honest "change it there"."""
    import calendar_read

    row = await calendar_read.load_for_write(db, user_id, event_id, pg_fetch=True)
    if row is None:
        line = f"I could not find a calendar event to {verb}."
        return None, {"handled": True, "intent": _intent_dict(intent), "spoken_summary": line,
                      "cards": [_status_card("Which appointment?", line)], "actions": []}
    if calendar_read.is_writable(row) and not calendar_read.is_repeating_row(row):
        return row, None
    if not calendar_read.is_writable(row):
        line = calendar_read.refusal(row)
    else:   # a repeating event: the card lists one occurrence, the write would hit the whole series
        line = calendar_read.REPEATING_MOVE_LINE if verb == "move" else calendar_read.REPEATING_DELETE_LINE
    return None, {"handled": True, "intent": _intent_dict(intent), "spoken_summary": line,
                  "cards": [_status_card(f"I can't {verb} that event", line)], "actions": []}


_MOVE_TARGET_STOP = {"my", "the", "a", "an", "at", "on", "from", "calendar", "appointment", "event", "meeting", "schedule", "agenda", "for", "of", "in", "to"}
_MOVE_TARGET_CLOCK_RE = re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)(?!\w)|\b\d{1,2}:\d{2}\b", re.IGNORECASE)
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                 "eleven": 11, "twelve": 12, "noon": 12, "midnight": 0}
_MOVE_TARGET_LOOSE_CLOCK_RE = re.compile(
    r"\b(?:at\s+(?P<at>\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")(?::(?P<atm>\d{2}))?|(?P<oc>\d{1,2}|" + "|".join(_NUMBER_WORDS)
    + r")\s*o'?\s*clock)\b", re.IGNORECASE)


def _loose_clocks(match: "re.Match[str]") -> "set[str]":
    """The clock times "at 3", "at three", "3 o'clock", "at noon" can mean: a bare hour 1-11 is either am or pm."""
    raw = (match.group("at") or match.group("oc")).lower()
    hour = _NUMBER_WORDS[raw] if raw in _NUMBER_WORDS else int(raw)
    minute = int(match.group("atm") or 0) if match.group("atm") else 0
    if hour > 23 or minute > 59:
        return set()
    if raw in ("noon", "midnight") or hour == 0 or hour >= 13:
        return {f"{hour:02d}:{minute:02d}"}
    return {f"{hour % 12:02d}:{minute:02d}", f"{hour % 12 + 12:02d}:{minute:02d}"}      # "at 3" = 3 am or 3 pm; 12 = noon or midnight


def _title_tokens(text: str) -> list[str]:
    """Title words of ``text``: Unicode letters/digits (so "午餐" and "café" are words), a possessive's "'s" dropped, one-character words
    kept, stopwords removed."""
    words = [re.sub(r"['\u2019]s$", "", w) for w in re.findall(r"[^\W_]+(?:['\u2019][^\W_]+)?", text.lower())]
    return [w for w in words if w and w not in _MOVE_TARGET_STOP]


def _phrase_day(phrase_text: str) -> "tuple[bool, date | None]":
    """``(read, day)`` for a day phrase: "this <today's weekday>" is TODAY (the shared parser would advance a week); anything else
    follows ``_calendar_date_from_text``. ``read`` is False when it names no single day."""
    lowered = phrase_text.lower()
    this = re.search(r"\bthis\s+(" + "|".join(_WEEKDAYS) + r")\b", lowered)
    if this and _WEEKDAYS[this.group(1)] == _today().weekday():
        return True, _today()
    found = _calendar_date_from_text(" " + lowered + " ", _today())
    if found and found[1] == found[2]:
        return True, found[1]
    return False, None


def _named_in_target(target: str, literal: bool = False) -> "tuple[date | None, set[str], list[str], bool, bool]":
    """What a spoken move/delete NAMES about its event: ``(day, clocks, title words, said "all day", unclear)``. ``clocks`` is every
    "HH:MM" the words can mean ("3 pm" one, "at 3" two); ``unclear`` is True when a day-time looking phrase ("at 25", "at noonish")
    could not be read - the caller then asks instead of ignoring it. A bare number elsewhere stays a title word. ``literal``: a
    weekday/date or clock phrase is part of a displayed event's own title ("Friday lunch", "Dinner at 8"), so it is title words, not a day or time."""
    text = target
    day: date | None = None
    unclear = False
    phrase = None if literal else _MOVE_DAY_PHRASE_RE.search(text)
    if phrase:
        unclear = bool(_NEXT_WEEKDAY_RE.search(phrase.group(0)))      # "next Friday": which one? ask
        read, day = _phrase_day(phrase.group(0))
        if not read:
            unclear = True                  # "40 June": a date we cannot read is asked about, never dropped
        text = text[:phrase.start()] + " " + text[phrase.end():]
    if not literal and _MOVE_DATE_LEFTOVER_RE.search(text):
        unclear = True                      # a second or unreadable day/date word ("the 40th", "this week", "Friday and Saturday")
    clocks: set[str] = set()
    clock_match = None if literal else _MOVE_TARGET_CLOCK_RE.search(text)
    if clock_match:
        parsed = _parse_time(clock_match.group(0))
        bare = re.fullmatch(r"(\d{1,2}):(\d{2})", clock_match.group(0))
        if parsed:
            clocks = {parsed}
        elif bare and 1 <= int(bare.group(1)) <= 12 and int(bare.group(2)) <= 59:      # "3:00" with no am/pm: am or pm
            hour, minute = int(bare.group(1)) % 12, int(bare.group(2))
            clocks = {f"{hour:02d}:{minute:02d}", f"{hour + 12:02d}:{minute:02d}"}
            parsed = "x"
        else:
            clocks = set()
        unclear = unclear or not parsed
        text = text[:clock_match.start()] + " " + text[clock_match.end():]
    elif not literal:
        loose = _MOVE_TARGET_LOOSE_CLOCK_RE.search(text)
        if loose:
            clocks = _loose_clocks(loose)
            unclear = unclear or not clocks
            text = text[:loose.start()] + " " + text[loose.end():]
        elif re.search(r"\bat\s+(?:\d|noon|midnight|(?:" + "|".join(_NUMBER_WORDS) + r")ish\b)", text, re.IGNORECASE):
            unclear = True                  # "at" + something that is not a time we can read: ask, never ignore it
    all_day = bool(re.search(r"\ball[ -]?day\b", text, re.IGNORECASE))
    text = re.sub(r"\ball[ -]?day\b", " ", text, flags=re.IGNORECASE)
    words = _title_tokens(text)
    if not words and any(not (ch.isspace() or ch.isalnum() or ch in ".,!?'\u2019-") for ch in text):
        unclear = True                      # something was named that is not a word we can match ("🍽"): ask, never ignore it
    return day, clocks, words, all_day, unclear


def _agreeing_events(events: list[dict[str, Any]], target: str, literal: bool = False) -> list[dict[str, Any]]:
    """The events that agree with EVERY identifier the person named (day, clock, each title word as a word of the TITLE, "all day"):
    a different-titled event that merely shares the named day, time or location is not "the dentist". An unreadable time = none."""
    day, clocks, words, all_day, unclear = _named_in_target(target, literal)
    if unclear:
        return []
    out = []
    for event in events:
        if day and str(event.get("start_date") or "")[:10] != day.isoformat():
            continue
        if clocks and str(event.get("start_time") or "")[:5] not in clocks:
            continue
        if all_day and not event.get("all_day"):
            continue
        title = str(event.get("title") or "").lower()
        if any(not re.search(r"\b" + re.escape(word) + r"(?:s|['\u2019]s)?\b", title) for word in words):
            continue
        out.append(event)
    return out


def _move_when(day: date) -> str:
    today = _today()
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    return f"{day.strftime('%A')} {day.day} {day.strftime('%B')}"


async def _resolve_calendar_update_time(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                        *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:      # the request's snapshot when handed in; only a direct call takes one HERE
        stamps_at = calendar_service.stamps_now()      # the Zoe OS calendar door: stamped before the event (and so whose it is) is read
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Calendar changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change calendar", "Zoe needs to know who is speaking before moving appointments.")],
            "actions": [],
        }
    if intent.query == MOVE_DESTINATION_UNCLEAR:
        # The destination named a day or date this parser cannot apply: nothing is changed (moving only the time would put the
        # event on the wrong day); Zoe asks.
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Which day and time should I move it to?",
            "cards": [_status_card("Which day and time?", "I did not change anything. Say the new day and time, for example: move it to Friday at 3 pm.",
                                   status="Not moved")],
            "actions": [],
        }
    named_day, named_clocks = _named_in_target(intent.target_text)[:2]
    literal = False
    if named_day or named_clocks:
        # "move Friday lunch" / "move Dinner at 8": when a DISPLAYED event is titled exactly that, the weekday or time is part of its name
        words = _named_in_target(intent.target_text, True)[2]
        if words and any(set(_title_tokens(str(e.get("title") or ""))) == set(words) for e in _context_events(context)):
            literal, named_day = True, None
    # The card is only a hint: the named day's (or the card's day's) events are ALWAYS read from the store too, and a stale card can
    # never hide a second agreeing event. The store's row wins over the card's copy of the same id.
    start = named_day or _context_calendar_date(context)
    rows = await db.fetch(
        """
        SELECT *
        FROM events
        WHERE (visibility = 'family' OR user_id = $1)
          AND deleted = 0
          AND start_date = $2
        ORDER BY start_time
        """,
        user_id,
        start.isoformat(),
    )
    stored_events = [row_to_event(row) for row in rows]
    card_events = [] if named_day else _context_events(context)
    in_store = {str(e.get("id")): e for e in stored_events}
    by_id = {str(e.get("id")): e for e in card_events}
    by_id.update(in_store)
    candidates = list(by_id.values())
    if not candidates:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find a calendar event to move.",
            "cards": [_status_card("Which appointment?", "I could not find a visible calendar event to move. Show the calendar first or name the event.")],
            "actions": [],
        }
    # Only events that agree with everything named (title words, day, time) are in the running; none or several = ask, write nothing.
    candidates = _agreeing_events(candidates, intent.target_text, literal)
    matches = candidates      # exactly one agrees with everything named, or Zoe asks: no tie is ever broken by a score
    if len(matches) != 1:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I need to know which event to move.",
            "cards": [_status_card("Which event should move?", "There is more than one possible calendar event. Say the event title and the new time.")],
            "actions": [],
        }
    event = matches[0]
    event_id = event.get("id")
    stored, refused = await _calendar_refusal(db, user_id, event_id, intent, "move")
    if refused:
        return refused
    # The card may be stale: the row as it is stored NOW must still be the event that was chosen (same id and owner) and still agree
    # with everything the person named, or nothing is written.
    if stored.get("id") != event_id or (event.get("user_id") and stored.get("user_id") != event.get("user_id")) \
            or str(stored.get("start_date") or "")[:10] != str(event.get("start_date") or "")[:10] \
            or not _agreeing_events([stored], intent.target_text, literal):
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I need to know which event to move.",
            "cards": [_status_card("Which event should move?", "There is more than one possible calendar event. Say the event title and the new time.")],
            "actions": [],
        }
    if stored.get("all_day") and intent.target_time:
        # an all-day event has no clock time or length to keep: giving it a time needs a length, so ask (nothing is written)
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Do you want it at a set time? For how long?",
            "cards": [_status_card("Set a time?", "That is an all-day event. Tell me the time and how long it should run, or just give it a new day.",
                                   status="Not moved")],
            "actions": [],
        }
    update_result = await calendar_service.spoken_move_event_record(
        db, event_id=event_id, user_id=user_id, start_time=intent.target_time or None, row=stored,
        start_date=intent.start_date.isoformat() if intent.start_date else None, owner=stored.get("user_id"),
        visibility=stored.get("visibility"), stamps_at=stamps_at)
    if _affected_rows(update_result) == 0 and stored.get("user_id") == user_id:
        # the member's own event changed between the check and the write (the UPDATE is conditional on what was checked): nothing moved
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I need to know which event to move.",
            "cards": [_status_card("Which event should move?", "That event changed just now, so I did not move it. Say the event title and the new time.")],
            "actions": [],
        }
    if _affected_rows(update_result) == 0:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I can see that event, but I cannot move it from this account.",
            "cards": [_status_card("I could not move that event", "The event is visible to the family, but this account does not own it. Ask the owner to move it or create a new event.")],
            "actions": [],
        }
    await _maybe_commit(db)
    write_receipts.record(user_id, "calendar_changed", event_id, "skybridge:move_event")     # the write-claim guard's proof of a real move
    start = intent.start_date or date.fromisoformat(str(event.get("start_date") or _context_calendar_date(context).isoformat())[:10])
    refreshed = await _resolve_calendar(SkybridgeIntent("calendar", "show", start.isoformat(), start, start), user_id, db)
    refreshed["intent"] = {"domain": "calendar", "action": "update_time", "event_id": event_id}
    title = event.get("title") or "the event"
    if intent.start_date and intent.target_time:
        refreshed["spoken_summary"] = f"Moved {title} to {_move_when(intent.start_date)} at {intent.target_time}."
    elif intent.start_date:
        refreshed["spoken_summary"] = f"Moved {title} to {_move_when(intent.start_date)}."
    else:
        refreshed["spoken_summary"] = f"Moved {title} to {intent.target_time}."
    refreshed["actions"] = [{"type": "updated", "domain": "calendar", "id": event_id}]
    return refreshed


async def _resolve_calendar_edit_event(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None) -> dict[str, Any]:
    """Open the existing calendar event editor card for the tapped/named event (read, not a mutation)."""
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Calendar changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change calendar", "Zoe needs to know who is speaking before editing calendar events.")],
            "actions": [],
        }
    candidates = _context_events(context)
    start = _context_calendar_date(context)
    if not candidates:
        rows = await db.fetch(
            """
            SELECT *
            FROM events
            WHERE (visibility = 'family' OR user_id = $1)
              AND deleted = 0
              AND start_date = $2
            ORDER BY start_time
            """,
            user_id,
            start.isoformat(),
        )
        candidates = [row_to_event(row) for row in rows]
    if not candidates:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find a calendar event to edit.",
            "cards": [_status_card("Which appointment?", "I could not find a visible calendar event to edit. Show the calendar first or name the event.")],
            "actions": [],
        }
    scored = sorted(((event, _score_event_for_target(event, intent.target_text)) for event in candidates), key=lambda pair: pair[1], reverse=True)
    top_score = scored[0][1]
    matches = [event for event, score in scored if score == top_score and score > 0]
    if len(matches) != 1:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I need to know which event to edit.",
            "cards": [_status_card("Which event should I edit?", "There is more than one possible calendar event. Say the event title to edit it.")],
            "actions": [],
        }
    event = matches[0]
    title = str(event.get("title") or "Event")
    event_time = str(event.get("start_time") or "")[:5]
    event_date = str(event.get("start_date") or start.isoformat())[:10]
    actions = [
        {"type": "query", "label": "Move to 9am", "query": f"move {title} to 9am"},
        {"type": "query", "label": "Delete event", "query": f"delete {title} from my calendar", "kind": "warn"},
        {"type": "query", "label": "Back to calendar", "query": "show my calendar"},
    ]
    card = card_service.build_calendar_event_editor_card(
        {
            "title": title,
            "date": event_date,
            "time": event_time,
            "location": str(event.get("location") or ""),
            "event_id": str(event.get("id") or ""),
            "actions": actions,
        }
    )
    return {
        "handled": True,
        "intent": {"domain": "calendar", "action": "edit_event", "event_id": event.get("id")},
        "spoken_summary": f"Editing {title}. You can move it or delete it.",
        "cards": [card_service.convert_emit(card, target_major=1)],
        "actions": [],
    }


async def _resolve_calendar_delete_event(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                         *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:      # the request's snapshot when handed in; only a direct call takes one HERE
        stamps_at = calendar_service.stamps_now()      # the Zoe OS calendar door: stamped before the event (and so whose it is) is read
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "Calendar changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change calendar", "Zoe needs to know who is speaking before deleting calendar events.")],
            "actions": [],
        }
    candidates = _context_events(context)
    start = _context_calendar_date(context)
    if not candidates:
        rows = await db.fetch(
            """
            SELECT *
            FROM events
            WHERE (visibility = 'family' OR user_id = $1)
              AND deleted = 0
              AND start_date = $2
            ORDER BY start_time
            """,
            user_id,
            start.isoformat(),
        )
        candidates = [row_to_event(row) for row in rows]
    if not candidates:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find a calendar event to delete.",
            "cards": [_status_card("Which appointment?", "I could not find a visible calendar event to delete. Show the calendar first or name the event.")],
            "actions": [],
        }
    scored = sorted(((event, _score_event_for_target(event, intent.target_text)) for event in candidates), key=lambda pair: pair[1], reverse=True)
    top_score = scored[0][1]
    matches = [event for event, score in scored if score == top_score and score > 0]
    if len(matches) != 1:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I need to know which event to delete.",
            "cards": [_status_card("Which event should I delete?", "There is more than one possible calendar event. Say the event title to delete it.")],
            "actions": [],
        }
    event = matches[0]
    event_id = event.get("id")
    stored, refused = await _calendar_refusal(db, user_id, event_id, intent, "delete")
    if refused:
        return refused
    delete_result = await calendar_service.spoken_delete_event_record(
        db, event_id=event_id, user_id=user_id, deleted_at=calendar_service.now_text(), owner=stored.get("user_id"),
        visibility=stored.get("visibility"), stamps_at=stamps_at)
    if _affected_rows(delete_result) == 0:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I can see that event, but I cannot delete it from this account.",
            "cards": [_status_card("I could not delete that event", "The event is visible to the family, but this account does not own it. Ask the owner to delete it.")],
            "actions": [],
        }
    await _maybe_commit(db)
    start = date.fromisoformat(str(event.get("start_date") or start.isoformat())[:10])
    refreshed = await _resolve_calendar(SkybridgeIntent("calendar", "show", start.isoformat(), start, start), user_id, db)
    refreshed["intent"] = {"domain": "calendar", "action": "delete_event", "event_id": event_id}
    refreshed["spoken_summary"] = f"Deleted {event.get('title') or 'the event'}."
    refreshed["actions"] = [{"type": "deleted", "domain": "calendar", "id": event_id}]
    return refreshed


async def _resolve_calendar(intent: SkybridgeIntent, user_id: str, db: Any) -> dict[str, Any]:
    start = intent.start_date or today_for_zoe_tz()
    end = intent.end_date or start
    events = []
    if not _is_guest_user(user_id):
        import calendar_read

        # the shared read path: multi-day overlap, repeats expanded, cancelled dropped (each row dated to its occurrence)
        events = [row_to_event(o["event"]) for o in await calendar_read.events_in_window(db, user_id, start, end, pg_fetch=True)]
    qualifier = intent.range_label or start.isoformat()
    event_word = "event" if len(events) == 1 else "events"
    count_line = f"You have {len(events)} {event_word} {qualifier}."
    # The identified member HEARS the events (the asker is the member: this resolver only reads rows for a real user_id, and
    # the voice lane passes one only for a fresh PIN sign-in, an open voice session or the member's own session); the card
    # carries all of them. No identity: no rows, no count - only how to unlock (docs/knowledge/voice-verified-session.md).
    spoken = count_line
    try:
        import voice_cards

        if _is_guest_user(user_id):
            spoken = voice_cards.spoken_private() or "That's private. Unlock with your PIN."
        else:
            spoken = voice_cards.spoken_events(
                events, qualifier, start_date=start.isoformat(), end_date=end.isoformat()) or count_line
    except Exception:  # noqa: BLE001 - the count is the floor; speech never fails over a lexicon
        logger.warning("calendar read-back fell back to the count", exc_info=True)
    card = card_service.convert_emit(
        card_service.build_calendar_timeline_card(
            {
                "qualifier": qualifier,
                "date": start.isoformat(),
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "events": events,
                "summary": count_line,
            }
        ),
        target_major=1,
    )
    return {
        "handled": True,
        "intent": {"domain": "calendar", "action": intent.action, "range": qualifier},
        "spoken_summary": spoken,
        "cards": [card],
    }


async def _resolve_weather(intent: SkybridgeIntent, user_id: str, db: Any) -> dict[str, Any]:
    row = await db.fetchrow("SELECT * FROM weather_preferences WHERE user_id = $1", user_id)
    prefs = _row_to_prefs(row)
    fallback = await _get_system_default_location(db)
    lat, lon, city, country = _resolve_location(prefs, fallback=fallback)
    # Voice replies must feel instant: _get_current/_get_forecast short-circuit on
    # a fresh keyed-cache hit for THESE coords (kept warm by the panel's periodic
    # /weather/current + /forecast polls), so the warm path is a dict lookup and
    # only a cold location pays the ~1s live API. The cache is keyed by (kind,
    # lat, lon) — another user's/city's refresh can never feed this one, so the
    # old cached-city mismatch guard is structurally unnecessary.
    current = await _get_current(lat, lon, city, country)
    current = {k: v for k, v in current.items() if not str(k).startswith("_")}
    forecast = await _get_forecast(lat, lon)

    ask = WeatherAsk(intent.query or "current", intent.range_label,
                     wide=intent.action == "forecast" and intent.range_label != "tomorrow")
    slots = {"current": current, "forecast": forecast, "location": {"city": city, "country": country}}
    # Forecast card for tomorrow-and-later; current card for current and today's outlook
    # (it carries the forecast block too, so the panel shows the day's range).
    if intent.action == "forecast":
        card = card_service.build_weather_forecast_card(slots)
    else:
        card = card_service.build_weather_current_card(slots)
    # Whole degrees, the asked-for fact first (weather_speech) — keeps the plain
    # current reply inside voice_stitch's stitchable shape.
    spoken = speak_weather(ask, current, forecast, city)
    return {
        "handled": True,
        "intent": {"domain": "weather", "action": intent.action},
        "spoken_summary": spoken,
        "cards": [card_service.convert_emit(card, target_major=1)],
    }


async def _resolve_lists(intent: SkybridgeIntent, user_id: str, db: Any, *, ensure_defaults: bool = True,
                         stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if user_id in {"guest", "voice-guest"}:
        card = card_service.build_shopping_list_card(
            {
                "list_name": "Lists",
                "list_type": intent.list_type or "all",
                "lists": [],
                "items": [],
                "summary": "No list data is available for guest sessions.",
            }
        )
        return {
            "handled": True,
            "intent": {"domain": "lists", "action": intent.action, "list_type": intent.list_type},
            "spoken_summary": "No list data is available for guest sessions.",
            "cards": [card_service.convert_emit(card, target_major=1)],
        }

    if ensure_defaults:      # a correction's reply re-reads only: it must never create the default lists as a side effect
        await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    lists = await _fetch_list_catalog(user_id, db)
    list_ids = [list_row["id"] for list_row in lists]
    items_by_list: dict[Any, list[dict[str, Any]]] = {list_id: [] for list_id in list_ids}
    if list_ids:
        item_rows = await db.fetch(
            """
            SELECT id, list_id, text, completed, priority, category, quantity, sort_order,
                   parent_id, assigned_to, created_at, updated_at
            FROM list_items
            WHERE list_id = ANY($1) AND deleted = 0
            ORDER BY list_id, completed ASC, sort_order ASC, created_at ASC
            """,
            list_ids,
        )
        for item_row in item_rows:
            item = dict(item_row)
            bucket = items_by_list.setdefault(item.get("list_id"), [])
            bucket.append(item)

    for list_row in lists:
        items = items_by_list.get(list_row["id"], [])
        list_row["items"] = items[:24]
        list_row["item_count"] = len(items)
        list_row["open_count"] = sum(1 for item in items if not item.get("completed"))
        list_row["completed_count"] = len(items) - list_row["open_count"]

    list_type = intent.list_type
    selected = None if intent.action == "overview" else _select_list(lists, list_type, intent.list_name)
    if selected is None and intent.action == "show" and not list_type and not intent.list_name:
        # "what's on the list" / "what's on my list now" names no list: read the one that has anything on it (live 2026-10-31:
        # three asks answered "Lists has 4 items." with the items never named).
        selected = _only_populated_list(lists)
    contains_answer = ""
    if intent.action == "contains":
        contains_answer, found_in = _list_contains_answer(intent, lists, items_by_list)
        selected = found_in or selected
    items = selected.get("items", []) if selected else []
    list_name = selected.get("name") if selected else (list_type.title() if list_type else "Lists")
    summary_count = len(items) if selected else sum(item.get("item_count", 0) for item in lists)
    open_count = selected.get("open_count", 0) if selected else sum(item.get("open_count", 0) for item in lists)
    completed_count = selected.get("completed_count", 0) if selected else sum(item.get("completed_count", 0) for item in lists)
    if contains_answer:
        spoken = contains_answer
    elif selected and items:
        # Readback: enumerate the items so the voice half names them, not just a count.
        spoken = _enumerate_items_for_speech(list_name, items)
    else:
        spoken = f"{list_name} has {summary_count} item{'s' if summary_count != 1 else ''}."
    card = card_service.build_shopping_list_card(
        {
            "list_id": selected.get("id") if selected else "lists-overview",
            "list_name": list_name,
            "list_type": selected.get("list_type") if selected else (list_type or "all"),
            "lists": lists,
            "items": items,
            "item_count": summary_count,
            "open_count": open_count,
            "completed_count": completed_count,
            "summary": spoken,
            "actions": _list_card_actions(lists, selected),
        }
    )
    return {
        "handled": True,
        "intent": {"domain": "lists", "action": intent.action, "list_type": list_type},
        "spoken_summary": spoken,
        "cards": [card_service.convert_emit(card, target_major=1)],
    }


def _list_contains_answer(
    intent: SkybridgeIntent, lists: list[dict[str, Any]], items_by_list: dict[Any, list[dict[str, Any]]]
) -> tuple[str, dict[str, Any] | None]:
    """"Is milk on the list?" answered YES/NO first, naming the list (and the item as stored), never a list read-out.
    A named or typed list is the only one searched; a plain "the list" searches every list the user can see."""
    wanted = intent.item_text
    if intent.list_name:
        # A NAMED list is that list or none (``_select_list`` would fall back to the only list).
        list_key = intent.list_name.strip().lower()
        scope = [lst for lst in lists if str(lst.get("name") or "").strip().lower() in (list_key, f"{list_key} list")]
        if not scope:
            return f"I couldn't find a list called {intent.list_name}.", None
    elif intent.list_type:
        scope = [lst for lst in lists if lst.get("list_type") == intent.list_type][:1]
        if not scope:
            return "I couldn't find that list.", None
    else:
        scope = lists
    for lst in scope:
        hits = _match_list_items_by_text(items_by_list.get(lst["id"], []), wanted)
        if not hits:
            continue
        open_hits = [h for h in hits if not h.get("completed")]
        name = str(lst.get("name") or "")
        if open_hits:
            return f"Yes, {open_hits[0].get('text') or wanted} is on your {name} list.", lst
        text = str(hits[0].get("text") or wanted)
        return f"{text[:1].upper()}{text[1:]} is on your {name} list, but it's already ticked off.", lst
    if len(scope) == 1:
        return f"No, {wanted} isn't on your {scope[0].get('name')} list.", scope[0]
    return f"No, {wanted} isn't on any of your lists.", None


async def _ensure_default_lists(user_id: str, db: Any, *, stamps_at: Optional[dict] = None) -> None:
    if stamps_at is None:             # a caller of the SAME request that took its own snapshot hands it in; only a direct call takes one HERE
        stamps_at = stamps_now()
    if user_id == panel_principal.HOUSEHOLD_VIEWER:
        return  # a panel guest owns nothing and seeds nothing
    rows = await db.fetch(
        """
        SELECT list_type, name, user_id, visibility
        FROM lists
        WHERE deleted = 0 AND (user_id = $1 OR visibility = 'family')
        """,
        user_id,
    )
    existing_rows = [dict(row) for row in rows]
    existing_types = {str(row.get("list_type") or "").strip().lower()
                      for row in existing_rows if row.get("user_id", user_id) == user_id}
    # The household's shared list (shopping) is created ONCE for the house: a family-visible list of that type that anyone
    # owns satisfies every member. Seeding one per member is how the panel came to show two shopping lists.
    family_types = {str(row.get("list_type") or "").strip().lower()
                    for row in existing_rows if row.get("visibility") == "family"}
    for list_type, name, description, visibility in DEFAULT_USER_LISTS:
        if list_type in existing_types or (visibility == "family" and list_type in family_types):
            continue
        try:
            await create_list_record(db, user_id=user_id, name=name, list_type=list_type, description=description, visibility=visibility, raw_asyncpg=True, on_conflict=True, stamps_at=stamps_at)
        except ListRefused:
            continue      # the kernel does not let this caller start lists: seed nothing, and the read that follows still answers
    await _maybe_commit(db)


async def _fetch_list_catalog(user_id: str, db: Any) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        SELECT id, user_id, name, list_type, description, visibility, created_at, updated_at,
               (SELECT COUNT(*) FROM list_items i WHERE i.list_id = lists.id AND i.deleted = 0) AS n_items
        FROM lists
        WHERE deleted = 0
          AND (user_id = $1 OR visibility = 'family')
        ORDER BY
          CASE WHEN user_id = $1 THEN 0 ELSE 1 END,
          CASE list_type WHEN 'shopping' THEN 0 WHEN 'work' THEN 1 WHEN 'personal' THEN 2 WHEN 'tasks' THEN 3 ELSE 4 END,
          updated_at DESC
        LIMIT 18
        """,
        user_id,
    )
    household = user_id == panel_principal.HOUSEHOLD_VIEWER  # a panel guest: every family-visible list, nothing else
    catalog: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}
    for row in rows:
        item = dict(row)
        if household and item.get("visibility") != "family":
            continue  # belt and braces: the query already filters, a panel guest must never be handed a private list
        if not household and item.get("user_id") != user_id and item.get("visibility") != "family":
            continue  # the query already filters; only the caller's own lists and FAMILY-visible ones (a shared list) are ever read
        key = (str(item.get("list_type") or ""), str(item.get("name") or "").strip().lower())
        if key in seen:
            # ONE list per name: a fuller duplicate replaces an emptier one already kept (never the reverse), so the
            # panel/voice never lands on a stray empty twin.
            kept = catalog[seen[key]]
            if int(item.get("n_items") or 0) > int(kept.get("n_items") or 0):
                catalog[seen[key]] = item
            continue
        seen[key] = len(catalog)
        catalog.append(item)
    for item in catalog:
        item.pop("n_items", None)  # a tiebreak for the dedupe above, not part of the list contract
    return catalog


def _only_populated_list(lists: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The list a nameless "what's on the list" means: the single list that has items, else the shopping list when several
    do (the household default), else None (the caller keeps the per-list counts)."""
    populated = [lst for lst in lists if int(lst.get("item_count") or 0) > 0]
    if len(populated) == 1:
        return populated[0]
    shopping = [lst for lst in populated if lst.get("list_type") == "shopping"]
    return shopping[0] if len(shopping) == 1 else None


def _select_list(lists: list[dict[str, Any]], list_type: str = "", list_name: str = "") -> dict[str, Any] | None:
    if list_name:
        wanted = list_name.strip().lower()
        for item in lists:
            if str(item.get("name") or "").strip().lower() == wanted:
                return item
    if list_type:
        for item in lists:
            if item.get("list_type") == list_type:
                return item
    if len(lists) == 1:
        return lists[0]
    return None


def _list_card_actions(lists: list[dict[str, Any]], selected: dict[str, Any] | None) -> list[dict[str, str]]:
    actions = []
    for item in lists[:5]:
        name = str(item.get("name") or _default_list_name(str(item.get("list_type") or "list")))
        actions.append({"type": "query", "label": name, "query": f"show my {name} list"})
    actions.append({"type": "query", "label": "New list", "query": "new list"})
    return actions


def _new_list_prompt_card(list_type: str) -> dict[str, Any]:
    label = _default_list_name(list_type or "personal")
    return {
        "component": "action_form",
        "props": {
            "title": "New list",
            "summary": "What should I name it?",
            "source": "list_create",
            "form_id": "list_create",
            "fields": [
                {"label": "List type", "name": "list_type", "value": label},
                {"label": "Name", "name": "name", "value": "Say or type the list name"},
            ],
            "actions": [],
        },
    }


def _join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


async def _resolve_list_create(intent: SkybridgeIntent, user_id: str, db: Any, *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:      # the request's snapshot when handed in; only a direct call takes one HERE
        stamps_at = stamps_now()
    if not intent.list_name:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "What should I name the new list?",
            "cards": [_new_list_prompt_card(intent.list_type or "personal")],
            "actions": [],
        }
    await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    list_type = intent.list_type or _list_type_for_name(intent.list_name)
    existing = await db.fetch(
        """
        SELECT id, name, list_type
        FROM lists
        WHERE user_id = $1 AND deleted = 0 AND lower(name) = lower($2)
        LIMIT 1
        """,
        user_id,
        intent.list_name,
    )
    if not existing and list_type == "shopping" and intent.list_name.strip().lower() == "shopping":
        # "make a shopping list": the household has ONE (a fridge list, family-visible by definition). Never a private twin of it.
        from list_service import household_lists_sql, pick_household_list

        household = pick_household_list(await db.fetch(household_lists_sql("$1"), "shopping"), intent.list_name)
        if household:
            existing = [household]
    created = False
    list_id = str(dict(existing[0])["id"]) if existing else ""
    if existing:
        # An existing list keeps ITS type (an existing work list "Projects" is a to-do list: "call mum and dad" is one task there),
        # whatever type the spoken name suggested.
        list_type = str(dict(existing[0]).get("list_type") or list_type)
    if not existing:
        list_id = str(uuid.uuid4())
        status = await create_list_record(db, user_id=user_id, list_id=list_id, name=intent.list_name, list_type=list_type, description="", visibility="personal", raw_asyncpg=True, on_conflict=True, stamps_at=stamps_at)
        created = _affected_rows(status["status"]) == 1
        await _maybe_commit(db)
        if not created:
            raced = await db.fetch(
                "SELECT id FROM lists WHERE user_id = $1 AND deleted = 0 AND lower(name) = lower($2) LIMIT 1", user_id, intent.list_name)
            list_id = str(dict(raced[0])["id"]) if raced else ""
    added: list[str] = []
    already: list[str] = []
    if list_id and intent.item_text:
        # the shadow is told the list the items land on: an existing row's own name (the household list may be called otherwise),
        # else the name this add created it with; the split rule keeps the spoken name, exactly as before
        landed_name = str(dict(existing[0]).get("name") or intent.list_name) if existing else intent.list_name
        added, already, _new_ids, _first = await _add_spoken_items(db, user_id, list_id, list_type, intent.list_name, intent.item_text,
                                                                   landed_name=landed_name)
        await _maybe_commit(db)
    if list_id:
        from list_service import note_focus_list

        note_focus_list(user_id, list_id)       # "share it" in the next breath means THIS list
    result = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
    result["intent"] = {"domain": "lists", "action": "create_list", "list_type": list_type, "list_name": intent.list_name,
                        "list_id": list_id}
    name = intent.list_name
    if created:
        said = f"Created your {name} list" + (f" with {_join_names(added + already)}." if added or already else ".")
    elif already and not added:
        said = f"You already have a {name} list with {_join_names(already)} on it."
    else:
        said = f"You already have a {name} list" + (f", and I've put {_join_names(added)} on it." if added else ".")
    result["spoken_summary"] = said
    result["actions"] = [{"type": "created" if created else "existing", "domain": "lists", "list_name": name, "list_type": list_type,
                          "list_id": list_id, "items": added}]
    return result


def _share_card(title: str, body: str, status: str) -> dict[str, Any]:
    return {"component": "status", "props": {"title": title, "body": body, "status": status, "tone": "hero", "wide": True}}


async def _notify_lists_changed(action: str, list_id: str) -> None:
    """Best-effort UI push so every open Lists page / panel re-reads who can see what. Never raises."""
    try:
        from mcp_server import _notify_ui

        await _notify_ui("lists", "list_updated", {"action": action, "list_id": list_id})
    except Exception as exc:  # noqa: BLE001
        logger.debug("lists UI notify skipped: %s", exc)


async def _resolve_list_share(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                              *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """"share it to the house" / "make it private": flips ONE list's visibility for its OWNER (``list_sharing``). "It" is the list in
    play: the one on screen (the card's id), else the one this member just created or added to. With no such list the words are not
    ours to answer (``handled`` False), so "share it" about anything else reaches the brain untouched."""
    import list_sharing
    from list_service import focus_list

    share = intent.action == "share_list"
    if _is_guest_user(user_id) or panel_principal.is_guest_id(user_id) or user_id == panel_principal.HOUSEHOLD_VIEWER:
        return _attach_skybridge_context(_auth_required_result(intent))
    list_id = ""
    if intent.list_name:
        rows = await db.fetch(
            "SELECT id FROM lists WHERE deleted = 0 AND (lower(name) = lower($1) OR lower(name) = lower($1) || ' list') "
            "AND (visibility = 'family' OR user_id = $2) ORDER BY CASE WHEN user_id = $2 THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
            intent.list_name, user_id)
        if not rows:
            return {"handled": True, "intent": _intent_dict(intent), "cards": [], "actions": [],
                    "spoken_summary": f"I couldn't find a list called {intent.list_name}."}
        list_id = str(dict(rows[0])["id"])
    else:
        list_id = _context_list_hint(context)[0] or focus_list(user_id) or ""
        if not list_id:
            return _not_a_list_command()
    outcome = await list_sharing.set_list_visibility(db, list_id=list_id, user_id=user_id, share=share)
    await _maybe_commit(db)
    status, name = outcome["status"], outcome["name"]
    if status == "not_found" and not intent.list_name:
        return _not_a_list_command()
    said = {
        "shared": f"Done - {name} is shared with the house now. Everyone can see and add to it.",
        "already": (f"{name} is already shared with the house." if share else f"{name} is already private."),
        "unshared": f"{name} is private again - only you can see it.",
        "not_owner": f"{name} isn't yours to {'share' if share else 'make private'}. Only the person who made it can.",
        "locked": "The shopping list belongs to the house, so it stays shared.",
        "not_found": "I couldn't find that list.",
        "guest": "Sign in first and I'll share it.",
    }[status]
    if status in {"shared", "unshared"}:
        await _notify_lists_changed("list_shared" if share else "list_unshared", list_id)
        write_receipts.record(user_id, "list", list_id, f"skybridge:{intent.action}")
    return {
        "handled": True,
        "intent": {**_intent_dict(intent), "list_id": list_id, "list_name": name or intent.list_name},
        "spoken_summary": said,
        "cards": [_share_card(name or "List", said, "Shared" if status == "shared" else "Private" if status == "unshared" else "Lists")],
        "actions": [{"type": status, "domain": "lists", "list_id": list_id, "list_name": name}],
    }


async def _find_or_create_list(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                               *, stamps_at: Optional[dict] = None) -> tuple[str, str] | None:
    if stamps_at is None:      # the request's snapshot when handed in; only a direct call takes one HERE
        stamps_at = stamps_now()
    hinted_id, hinted_type = _context_list_hint(context)
    list_type = intent.list_type or hinted_type or "shopping"
    if hinted_id:
        rows = await db.fetch(
            """
            SELECT id, name, list_type
            FROM lists
            WHERE id = $1 AND deleted = 0
              AND (visibility = 'family' OR user_id = $2)
            LIMIT 1
            """,
            hinted_id,
            user_id,
        )
        if not rows:
            return None
        row = dict(rows[0])
        return str(row["id"]), str(row.get("list_type") or list_type)
    rows = await db.fetch(
        """
        SELECT id, name, list_type, visibility, created_at,
               (SELECT COUNT(*) FROM list_items i WHERE i.list_id = lists.id AND i.deleted = 0) AS n
        FROM lists
        WHERE list_type = $2 AND deleted = 0
          AND (visibility = 'family' OR user_id = $1)
        ORDER BY
          (SELECT COUNT(*) FROM list_items i WHERE i.list_id = lists.id AND i.deleted = 0) DESC,
          CASE WHEN user_id = $1 THEN 0 ELSE 1 END,
          created_at ASC, id ASC
        """,
        user_id,
        list_type,
    )
    if rows:
        row = _pick_list_row(rows, intent.list_name)
        return str(row["id"]), str(row.get("list_type") or list_type)
    household = user_id == panel_principal.HOUSEHOLD_VIEWER
    if household and list_type != "shopping":
        return None  # a panel guest adds to a household list that exists; it only ever starts the shopping list
    if household:
        user_id = panel_principal.HOUSEHOLD_OWNER_ID  # the household owns what a guest starts (a guest has no users row)
    list_id = str(uuid.uuid4())
    list_name = "Shopping" if list_type == "shopping" else list_type.title()
    await create_list_record(db, user_id=user_id, list_id=list_id, name=list_name, list_type=list_type, description="", visibility="family" if list_type == "shopping" else "personal", raw_asyncpg=True, on_conflict=True, stamps_at=stamps_at)
    await _maybe_commit(db)
    rows = await db.fetch(
        """
        SELECT id, name, list_type
        FROM lists
        WHERE user_id = $1 AND deleted = 0 AND lower(name) = lower($2)
        LIMIT 1
        """,
        user_id,
        list_name,
    )
    if rows:
        row = dict(rows[0])
        return str(row["id"]), str(row.get("list_type") or list_type)
    return list_id, list_type


async def _add_spoken_items(db: Any, user_id: str, list_id: str, list_type: str, list_name: str,
                            item_text: str, landed_name: str = "") -> tuple[list[str], list[str], list[str], str]:
    """Add what one spoken add named to the list ``list_id`` (already resolved and visible to ``user_id``): several items when the
    list is a list of THINGS (``list_service.splits_items``), one when it is a to-do list. Returns ``(added, already, new_ids,
    item_id)``: the texts put on, the texts that were already open there, the new row ids, and the id the reply should point at."""
    # Retry idempotency: the voice daemon (and any HTTP retry layer) can
    # re-submit a turn the server already processed — live 2026-07-07 every
    # barge-aborted voice add landed twice ~1.5-2.5s apart. An identical
    # item added to the same list moments ago is a replay, not a new intent;
    # skip the insert and answer as if it just succeeded (it did).
    # created_at is a TEXT column — cast before the timestamp comparison, or
    # `created_at > now() - interval` throws `operator does not exist:
    # text > timestamp` on Postgres and breaks the skybridge fast path.
    # An item ALREADY open on the list (case-, plural- and punctuation-insensitive) is never added twice: it is named in the
    # reply instead ("Milk's already on the shopping list."). A spoken add may name several items ("eggs and milk").
    from list_service import find_matching_item, normalize_item_text, split_items, splits_items

    added: list[str] = []
    already: list[str] = []
    new_ids: list[str] = []
    inserted: list[str] = []      # the texts that really became rows (the Zoe OS shadow proposes exactly these)
    item_id = ""
    from list_service import create_item_record, list_write_txn

    # ONE transaction + per-list advisory lock around the read-check-insert loop: overlapping adds serialise, a failed item
    # rolls the whole add back.
    async with list_write_txn(db, list_id):
        open_rows = [dict(r) for r in await db.fetch(
            "SELECT id, text FROM list_items WHERE list_id = $1 AND deleted = 0 AND (completed IS NULL OR completed = 0)", list_id)]
        for part in (split_items(item_text) if splits_items(list_type, list_name) else [normalize_item_text(item_text)]) or [item_text]:
            recent_dup = await db.fetchrow(
                """
                SELECT id FROM list_items
                WHERE list_id = $1 AND lower(text) = lower($2) AND deleted = 0
                  AND created_at::timestamptz > now() - interval '10 seconds'
                """,
                list_id,
                part,
            )
            if recent_dup is not None:
                # Answer as if the add just succeeded (it did) and point the card's "recent" highlight at the original row.
                new_ids.append(str(recent_dup["id"]))
                added.append(part)
                logger.info("skybridge list add: duplicate %r within 10s on list %s — replay skipped", part, list_id)
                continue
            have = find_matching_item(open_rows, part)
            if have is not None:
                already.append(normalize_item_text(have["text"]))
                if not item_id:
                    item_id = str(have["id"])
                continue
            new_id = str(uuid.uuid4())
            await create_item_record(
                db, item_id=new_id, list_id=list_id, text=part,
                priority="normal", category="", quantity="", raw_asyncpg=True, user_id=user_id,
            )
            open_rows.append({"id": new_id, "text": part})
            new_ids.append(new_id)
            added.append(normalize_item_text(part) or part)
            inserted.append(added[-1])
    if new_ids:
        await _maybe_commit(db)
        item_id = new_ids[0]
    # The item is on the list now (inserted, or already there from a replayed add): the receipt the write-claim guard reads.
    if new_ids:
        from list_service import note_recent_add

        note_recent_add(user_id, list_id, new_ids[-1])      # what "no, X" / "spell it X" corrects for the next couple of minutes
    for _rid in (new_ids or [item_id]):
        write_receipts.record("guest" if user_id == panel_principal.HOUSEHOLD_VIEWER else user_id, "list", _rid, "skybridge:add_item")
        if _rid in new_ids:
            _audit_list_item("add", user_id, list_id, _rid)
    import os_shadow      # after the commit and the receipts: a no-op with ZOE_OS_LIST_SHADOW off, never raises

    for text in inserted:
        os_shadow.note_add(user_id, source="skybridge", list_type=list_type, list_name=landed_name or list_name, item=text)
    for _ in range(len(added) - len(inserted) + len(already)):      # replayed or already-open items: counted, never proposed
        os_shadow.note_add(user_id, source="skybridge", list_type=list_type, list_name=landed_name or list_name, item="-", landed=False)
    return added, already, new_ids, item_id


async def _list_name_of(db: Any, list_id: str) -> str:
    rows = await db.fetch("SELECT name FROM lists WHERE id = $1 AND deleted = 0", list_id)
    return str(dict(rows[0]).get("name") or "") if rows else ""


async def _resolve_list_add_item(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                 *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "List changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change lists", "Zoe needs to know who is speaking before editing list items.")],
            "actions": [],
        }
    if not intent.item_text:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I did not catch the list item.",
            "cards": [_status_card("What should I add?", "Say the item and the list, for example: add bread to the shopping list.")],
            "actions": [],
        }
    await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    list_target = await _find_or_create_list(intent, user_id, db, context, stamps_at=stamps_at)
    if not list_target:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find that list anymore.",
            "cards": [_status_card("Which list should I use?", "The list from the visible card is no longer available. Show your lists again or name the list to update.")],
            "actions": [],
        }
    list_id, list_type = list_target
    list_name = await _list_name_of(db, list_id)
    from list_service import add_reply

    # list_name IS the resolved row's name here; handed on as landed_name too, so the shadow is told the list the items land on
    added, already, new_ids, item_id = await _add_spoken_items(db, user_id, list_id, list_type, list_name, intent.item_text,
                                                               landed_name=list_name)
    refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type), user_id, db, stamps_at=stamps_at)
    card_content = refreshed.get("cards", [{}])[0].get("content", {}) if refreshed.get("cards") else {}
    items = card_content.get("items")
    if isinstance(items, list):
        found_recent = False
        for item in items:
            if isinstance(item, dict) and str(item.get("id") or "") == item_id:
                item["recent"] = True
                found_recent = True
        if not found_recent:
            items.insert(
                0,
                {
                    "id": item_id,
                    "list_id": list_id,
                    "text": intent.item_text,
                    "completed": False,
                    "priority": "normal",
                    "category": "",
                    "quantity": "",
                    "recent": True,
                },
            )
        items.sort(key=lambda row: 0 if isinstance(row, dict) and str(row.get("id") or "") == item_id else 1)
        card_content["recent_item_id"] = item_id
    refreshed["intent"] = {"domain": "lists", "action": "add_item", "list_type": list_type, "item_id": item_id}
    refreshed["spoken_summary"] = add_reply(added, already, f"the {list_type} list")
    refreshed["actions"] = [{"type": "created", "domain": "lists", "id": rid, "list_id": list_id} for rid in new_ids]
    return refreshed


def _match_list_items_by_text(items: list[dict[str, Any]], wanted: str) -> list[dict[str, Any]]:
    """Find list items whose text matches `wanted`, preferring exact over substring."""
    target = wanted.strip().lower()
    if not target:
        return []
    exact = [item for item in items if str(item.get("text") or "").strip().lower() == target]
    if exact:
        return exact
    # Tolerant of the STT artefact ("noodles? Noodles") and of case / plural / punctuation: the same ITEM by list_service.item_key.
    from list_service import item_key

    want = item_key(target)
    same = [item for item in items if want and item_key(str(item.get("text") or "")) == want]
    if same:
        return same
    if re.search(r"\b(?:and|or)\b|&", target):
        # "milk and eggs" is ONE item only if an item is literally called that; a substring guess would act on one of
        # two things the user named.
        return []
    return [item for item in items if target in str(item.get("text") or "").strip().lower()]


async def _find_list_for_remove(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                with_name: bool = False) -> tuple | None:
    """Locate an existing list (never create) for a removal, mirroring _find_or_create_list's lookups. ``(id, type)``, or with
    ``with_name`` ``(id, type, name)``: the RESOLVED row's name (the Zoe OS shadow proposes against the list really changed, not the
    one the words named), read from the row already fetched: no extra query."""
    def found(row: dict) -> tuple:
        out = (str(row["id"]), str(row.get("list_type") or list_type))
        return out + (str(row.get("name") or ""),) if with_name else out

    hinted_id, hinted_type = _context_list_hint(context)
    named_type = intent.list_type if intent.list_type_explicit else ""
    list_type = named_type or hinted_type or "shopping"
    if hinted_id and not intent.list_name:
        # The card in context is the target only when the user did not name a list TYPE ("change milk to oat milk on the shopping
        # list" with a personal list showing edits the shopping list); ``list_type_explicit`` tells a named type from the default.
        rows = await db.fetch(
            """
            SELECT id, name, list_type
            FROM lists
            WHERE id = $1 AND deleted = 0
              AND (visibility = 'family' OR user_id = $2)
            LIMIT 1
            """,
            hinted_id,
            user_id,
        )
        if rows:
            row = dict(rows[0])
            if not named_type or str(row.get("list_type") or "") == named_type:
                return found(row)
    if intent.list_name:
        # A list the user NAMED ("my chores list"): that list or none - never the default shopping list instead.
        rows = await db.fetch(
            """
            SELECT id, name, list_type
            FROM lists
            WHERE deleted = 0 AND (lower(name) = lower($2) OR lower(name) = lower($2) || ' list')
              AND (visibility = 'family' OR user_id = $1)
            ORDER BY
              CASE WHEN user_id = $1 THEN 0 ELSE 1 END,
              updated_at DESC
            LIMIT 1
            """,
            user_id,
            intent.list_name.strip(),
        )
        if not rows:
            return None
        return found(dict(rows[0]))
    rows = await db.fetch(
        """
        SELECT id, name, list_type, visibility, created_at,
               (SELECT COUNT(*) FROM list_items i WHERE i.list_id = lists.id AND i.deleted = 0) AS n
        FROM lists
        WHERE list_type = $2 AND deleted = 0
          AND (visibility = 'family' OR user_id = $1)
        ORDER BY
          (SELECT COUNT(*) FROM list_items i WHERE i.list_id = lists.id AND i.deleted = 0) DESC,
          CASE WHEN user_id = $1 THEN 0 ELSE 1 END,
          created_at ASC, id ASC
        """,
        user_id,
        list_type,
    )
    if rows:
        return found(dict(_pick_list_row(rows, intent.list_name)))
    return None


async def _resolve_list_remove_item(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                    *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "List changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change lists", "Zoe needs to know who is speaking before editing list items.")],
            "actions": [],
        }
    if not intent.item_text:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I did not catch which item to remove.",
            "cards": [_status_card("What should I remove?", "Say the item and the list, for example: take milk off the shopping list.")],
            "actions": [],
        }
    await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    list_target = await _find_list_for_remove(intent, user_id, db, context, with_name=True)
    if not list_target:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find that list.",
            "cards": [_status_card("Which list should I use?", "I could not find that list. Show your lists again or name the list to update.")],
            "actions": [],
        }
    list_id, list_type, resolved_name = list_target
    item_rows = await db.fetch(
        """
        SELECT id, list_id, text, completed
        FROM list_items
        WHERE list_id = $1 AND deleted = 0
        """,
        list_id,
    )
    items = [dict(row) for row in item_rows]
    matches = _match_list_items_by_text(items, intent.item_text)
    if len(matches) != 1:
        # Ambiguity rule: never delete the wrong item. Ask for clarification.
        refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
        if not matches:
            body = f"I could not find \"{intent.item_text}\" on that list. Say the exact item to remove."
            spoken = f"I could not find {intent.item_text} on that list."
            status = "not_found"
        else:
            options = ", ".join(str(match.get("text") or "") for match in matches[:5])
            body = f"More than one item matches \"{intent.item_text}\" ({options}). Say the exact item to remove."
            spoken = f"More than one item matches {intent.item_text}. Which one should I remove?"
            status = "ambiguous"
        refreshed["intent"] = {"domain": "lists", "action": "remove_item", "list_type": list_type, "status": status}
        refreshed["spoken_summary"] = spoken
        refreshed["cards"] = [_status_card("Which item should I remove?", body)] + list(refreshed.get("cards") or [])
        refreshed["actions"] = []
        return refreshed
    target_item = matches[0]
    item_id = str(target_item.get("id") or "")
    remove_result = await remove_item_record(db, user_id=user_id, item_id=item_id, list_id=list_id, raw_asyncpg=True)
    if _affected_rows(remove_result) == 0:
        refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
        refreshed["intent"] = {"domain": "lists", "action": "remove_item", "list_type": list_type}
        refreshed["spoken_summary"] = "I could not remove that item."
        refreshed["cards"] = [_status_card("I could not remove that item", "The list item is no longer available. Show your lists again to confirm.")] + list(refreshed.get("cards") or [])
        refreshed["actions"] = []
        return refreshed
    await _maybe_commit(db)
    from list_service import normalize_item_text

    item_text = normalize_item_text(str(target_item.get("text") or intent.item_text))
    refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
    _audit_list_item("remove", user_id, list_id, item_id)
    await note_item_left(db, user_id, source="skybridge", list_id=list_id, item_id=item_id,
                         list_type=list_type, list_name=resolved_name or intent.list_name, item=item_text)
    refreshed["intent"] = {"domain": "lists", "action": "remove_item", "list_type": list_type, "item_id": item_id}
    refreshed["spoken_summary"] = f"Removed {item_text} from the {list_type} list."
    refreshed["actions"] = [{"type": "deleted", "domain": "lists", "id": item_id, "list_id": list_id}]
    return refreshed


def _not_a_list_command() -> dict[str, Any]:
    """The answer for words that LOOKED like a list correction but are not one for this speaker (nothing of theirs was just
    added, or a bare "no, X" that does not resemble it): not handled, so the turn falls through exactly as if unclassified."""
    return {"handled": False, "intent": None, "spoken_summary": "", "cards": []}


async def _rename_and_answer(
    intent: SkybridgeIntent, user_id: str, db: Any, *, list_id: str, list_type: str, old_text: str, new_text: str, item_id: str = "",
    stamps_at: Optional[dict] = None,
) -> dict[str, Any]:
    """The one write+reply for both correction paths: ``list_service.rename_item_on_list`` (per-list lock, one transaction,
    receipt after commit), then the authoritative re-read card like add/remove."""
    from list_service import rename_item_on_list, rename_reply

    result = await rename_item_on_list(db, user_id=user_id, list_id=list_id, old_text=old_text, new_text=new_text, item_id=item_id)
    status = str(result.get("status") or "")
    if status in {"renamed", "merged"}:
        await _maybe_commit(db)
        _audit_list_item("rename" if status == "renamed" else "rename_merge", user_id, list_id, str(result.get("item_id") or ""))
    refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name),
                                     user_id, db, ensure_defaults=False, stamps_at=stamps_at)
    where = f"the {intent.list_name} list" if intent.list_name else f"the {list_type} list"
    spoken = rename_reply(result, where)
    refreshed["intent"] = {"domain": "lists", "action": "rename_item", "list_type": list_type, "status": status,
                           "item_id": result.get("item_id") or ""}
    refreshed["spoken_summary"] = spoken
    if status == "renamed":
        refreshed["actions"] = [{"type": "updated", "domain": "lists", "id": result.get("item_id"), "list_id": list_id}]
    elif status == "merged":
        refreshed["actions"] = [{"type": "deleted", "domain": "lists", "id": result.get("removed_id"), "list_id": list_id}]
    else:
        refreshed["cards"] = [_status_card("Nothing changed", spoken)] + list(refreshed.get("cards") or [])
        refreshed["actions"] = []
    return refreshed


async def _resolve_list_rename_item(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                    *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """"change X to Y [on the <list>]": rename one item on an EXISTING list (never creates one). The old item is matched by
    ``item_key``; missing = said so, nothing touched; the new text already there = the old row is retired instead."""
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "List changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change lists", "Zoe needs to know who is speaking before editing list items.")],
            "actions": [],
        }
    list_target = await _find_list_for_remove(intent, user_id, db, context)
    if not list_target:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find that list, so nothing changed.",
            "cards": [_status_card("Which list should I use?", "I could not find that list. Show your lists again or name the list to update.")],
            "actions": [],
        }
    list_id, list_type = list_target
    return await _rename_and_answer(intent, user_id, db, list_id=list_id, list_type=list_type,
                                    old_text=intent.item_text, new_text=intent.target_text, stamps_at=stamps_at)


async def _resolve_list_correct_last(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                     *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """"no, X" / "I meant X" / "spell it X" within the correction window of an add: fix the row this speaker just added."""
    from list_service import looks_like_correction_of, recent_add

    recent = recent_add(user_id)
    if recent is None:
        return _not_a_list_command()
    list_id, item_id = recent
    rows = await db.fetch("SELECT id, text, completed FROM list_items WHERE list_id = $1 AND deleted = 0", list_id)
    current = next((dict(r) for r in rows if str(dict(r).get("id")) == item_id), None)
    if current is None or current.get("completed"):
        return _not_a_list_command()     # ticked off / removed since: there is nothing "just added" to fix
    if intent.query == "guard" and not looks_like_correction_of(str(current.get("text") or ""), intent.item_text):
        return _not_a_list_command()     # a bare "no, <something else>" is not about the item
    list_rows = await db.fetch("SELECT list_type FROM lists WHERE id = $1 AND deleted = 0", list_id)
    list_type = str(dict(list_rows[0]).get("list_type") or "shopping") if list_rows else "shopping"
    return await _rename_and_answer(intent, user_id, db, list_id=list_id, list_type=list_type,
                                    old_text=str(current.get("text") or ""), new_text=intent.item_text, item_id=item_id,
                                    stamps_at=stamps_at)


async def _resolve_list_complete_item(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                      *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """Tick an item off (or restore it) — the core list gesture. Mutate, then
    authoritative re-read → refreshed card, mirroring the add/remove loop."""
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "List changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change lists", "Zoe needs to know who is speaking before editing list items.")],
            "actions": [],
        }
    if not intent.item_text:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I did not catch which item to check off.",
            "cards": [_status_card("Which item?", "Say the item, for example: check off milk on the shopping list.")],
            "actions": [],
        }
    await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    list_target = await _find_list_for_remove(intent, user_id, db, context)
    if not list_target:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find that list.",
            "cards": [_status_card("Which list should I use?", "I could not find that list. Show your lists again or name the list to update.")],
            "actions": [],
        }
    list_id, list_type = list_target
    item_rows = await db.fetch(
        """
        SELECT id, list_id, text, completed
        FROM list_items
        WHERE list_id = $1 AND deleted = 0
        """,
        list_id,
    )
    items = [dict(row) for row in item_rows]
    matches = _match_list_items_by_text(items, intent.item_text)
    if len(matches) != 1:
        # Ambiguity rule: never tick the wrong item. Ask instead of guessing.
        refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
        if not matches:
            body = f"I could not find \"{intent.item_text}\" on that list. Say the exact item."
            spoken = f"I could not find {intent.item_text} on that list."
            status = "not_found"
        else:
            options = ", ".join(str(match.get("text") or "") for match in matches[:5])
            body = f"More than one item matches \"{intent.item_text}\" ({options}). Say the exact item."
            spoken = f"More than one item matches {intent.item_text}. Which one?"
            status = "ambiguous"
        refreshed["intent"] = {"domain": "lists", "action": "complete_item", "list_type": list_type, "status": status}
        refreshed["spoken_summary"] = spoken
        refreshed["cards"] = [_status_card("Which item?", body)] + list(refreshed.get("cards") or [])
        refreshed["actions"] = []
        return refreshed
    target_item = matches[0]
    item_id = str(target_item.get("id") or "")
    # Explicit direction from the parser; fall back to a toggle if unset.
    desired = intent.completed
    if desired is None:
        desired = not bool(target_item.get("completed"))
    completed_val = 1 if desired else 0
    update_result = await set_item_checked(db, user_id=user_id, item_id=item_id, list_id=list_id, completed=completed_val, raw_asyncpg=True)
    if _affected_rows(update_result) == 0:
        refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
        refreshed["intent"] = {"domain": "lists", "action": "complete_item", "list_type": list_type}
        refreshed["spoken_summary"] = "I could not update that item."
        refreshed["cards"] = [_status_card("I could not update that item", "The list item is no longer available. Show your lists again to confirm.")] + list(refreshed.get("cards") or [])
        refreshed["actions"] = []
        return refreshed
    await _maybe_commit(db)
    item_text = str(target_item.get("text") or intent.item_text)
    refreshed = await _resolve_lists(SkybridgeIntent(domain="lists", action="show", list_type=list_type, list_name=intent.list_name), user_id, db, stamps_at=stamps_at)
    _audit_list_item("complete" if desired else "restore", user_id, list_id, item_id)
    refreshed["intent"] = {"domain": "lists", "action": "complete_item", "list_type": list_type, "item_id": item_id, "completed": desired}
    refreshed["spoken_summary"] = (
        f"Ticked off {item_text} on the {list_type} list." if desired
        else f"Put {item_text} back on the {list_type} list."
    )
    refreshed["actions"] = [{"type": "updated", "domain": "lists", "id": item_id, "list_id": list_id, "completed": desired}]
    return refreshed


async def _resolve_list_edit_item(intent: SkybridgeIntent, user_id: str, db: Any, context: dict[str, Any] | None,
                                  *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    """Open the existing shopping item editor card for the tapped/named item (read, not a mutation)."""
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "List changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to change lists", "Zoe needs to know who is speaking before editing list items.")],
            "actions": [],
        }
    await _ensure_default_lists(user_id, db, stamps_at=stamps_at)
    list_target = await _find_list_for_remove(intent, user_id, db, context)
    if not list_target:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I could not find that list.",
            "cards": [_status_card("Which list should I use?", "I could not find that list. Show your lists again or name the list to edit.")],
            "actions": [],
        }
    list_id, list_type = list_target
    item_rows = await db.fetch(
        """
        SELECT id, list_id, text, completed, quantity, category
        FROM list_items
        WHERE list_id = $1 AND deleted = 0
        """,
        list_id,
    )
    items = [dict(row) for row in item_rows]
    matches = _match_list_items_by_text(items, intent.item_text)
    if len(matches) != 1:
        if not matches:
            body = f"I could not find \"{intent.item_text}\" on that list. Say the exact item to edit."
            spoken = f"I could not find {intent.item_text} on that list."
        else:
            options = ", ".join(str(match.get("text") or "") for match in matches[:5])
            body = f"More than one item matches \"{intent.item_text}\" ({options}). Say the exact item to edit."
            spoken = f"More than one item matches {intent.item_text}. Which one should I edit?"
        return {
            "handled": True,
            "intent": {"domain": "lists", "action": "edit_item", "list_type": list_type, "status": "ambiguous"},
            "spoken_summary": spoken,
            "cards": [_status_card("Which item should I edit?", body)],
            "actions": [],
        }
    item = matches[0]
    item_text = str(item.get("text") or intent.item_text)
    list_label = _default_list_name(list_type)
    actions = [
        {"type": "query", "label": "Remove from list", "query": f"take {item_text} off the {list_type} list", "kind": "warn"},
        {"type": "query", "label": "Back to list", "query": f"show my {list_label} list"},
    ]
    card = card_service.build_shopping_item_editor_card(
        {
            "items": [item_text],
            "list_name": list_label,
            "list_type": list_type,
            "quantity": str(item.get("quantity") or ""),
            "item_id": str(item.get("id") or ""),
            "actions": actions,
        }
    )
    return {
        "handled": True,
        "intent": {"domain": "lists", "action": "edit_item", "list_type": list_type, "item_id": item.get("id")},
        "spoken_summary": f"Editing {item_text}. You can remove it or go back to the list.",
        "cards": [card_service.convert_emit(card, target_major=1)],
        "actions": [],
    }


def _humanize_user_id(user_id: str | None) -> str:
    """Best-effort display name from a bare user id when the users table has none."""
    raw = str(user_id or "").strip()
    if not raw or raw in {"guest", "voice-guest"}:
        return "Guest"
    cleaned = re.sub(r"[._-]+", " ", raw).strip()
    # A UUID/opaque id is not a name — fall back to a neutral second-person label.
    if re.fullmatch(r"[0-9a-f]{8,}", cleaned.replace(" ", "")):
        return "You"
    return cleaned.title() if cleaned.islower() else cleaned


_IDENTITY_ROLE_LABELS = {
    "admin": "Administrator",
    "family-admin": "Administrator",
    "member": "Member",
    "user": "Member",
}


GUEST_NAME_REPLY = "I don't know who you are yet. Sign in with your PIN on the panel and I'll know you."


async def _self_display_name(user_id: str, db: Any) -> tuple[str, str]:
    """``(display name, role)`` of the signed-in account. The name is what Zoe calls the person (identity_facts: the preferred name,
    else the account's own, capitalised) - NEVER the raw lowercase user id, which is a key, not a name."""
    name = role = ""
    try:
        import identity_facts as _idf

        ident = await _idf.resolve_identity(user_id)  # its own pooled connection: never the request `db`
        if ident is not None and ident.name:
            name = ident.name
    except Exception:
        pass  # identity unavailable - the users row below, then the humanised id
    try:
        rows = await db.fetch("SELECT name, role FROM users WHERE id = $1 LIMIT 1", user_id)
        if rows:
            role = str(rows[0]["role"] or "").strip()
            if not name:
                raw = str(rows[0]["name"] or "").strip()
                name = raw.title() if raw.islower() else raw
    except Exception:
        # Users table unavailable / schema mismatch - still answer with the id we have.
        pass
    return (name or _humanize_user_id(user_id)), role


async def _resolve_self_identity(user_id: str, db: Any, kind: str = "") -> dict[str, Any]:
    """Answer a self-identity ask ("who am I", "what's my name") with the panel's identity card.

    Reuses the person-profile card so "who am I" surfaces WHO Zoe thinks is
    speaking - name + role - instead of falling through to a generic settings
    page. A guest gets an informative "not signed in" card rather than the
    sign-in wall, so the question is always answered. ``kind="name"`` ("what's my
    name") is a NAME question: it is answered "Your name is <name>." and never as a
    sign-in statement.
    """
    if _is_guest_user(user_id):
        asked_name = kind == "name"
        person = {
            "name": "Guest",
            "circle": "self",
            "relationship": "Not signed in",
            "notes": "You're using Zoe as a guest. Sign in to get your calendar, lists and people.",
            "health_score": 100,
        }
        summary = GUEST_NAME_REPLY if asked_name else "You're signed in as a guest."
        card = card_service.build_person_profile_card({"person": person, "summary": summary})
        return {
            "handled": True,
            "intent": {"domain": "people", "action": "identity"},
            "spoken_summary": summary,
            "cards": [card_service.convert_emit(card, target_major=1)],
        }

    display, role = await _self_display_name(user_id, db)
    role_label = _IDENTITY_ROLE_LABELS.get(role.lower(), role.title() if role else "Signed in")
    person = {
        "name": display,
        "circle": "self",
        "relationship": "You",
        "context": role_label,
        "notes": f"You're signed in on this panel as {display}.",
        "health_score": 100,
    }
    summary = f"Your name is {display}." if kind == "name" else f"You're signed in as {display}."
    card = card_service.build_person_profile_card({"person": person, "summary": summary})
    return {
        "handled": True,
        "intent": {"domain": "people", "action": "identity"},
        "spoken_summary": summary,
        "cards": [card_service.convert_emit(card, target_major=1)],
    }


async def _resolve_people(intent: SkybridgeIntent, user_id: str, db: Any) -> dict[str, Any]:
    if user_id in {"guest", "voice-guest"}:
        card = card_service.build_people_directory_card(
            {
                "title": "People",
                "people": [],
                "count": 0,
                "summary": "No people data is available for guest sessions.",
            }
        )
        return {
            "handled": True,
            "intent": {"domain": "people", "action": intent.action, "query": intent.query},
            "spoken_summary": "No people data is available for guest sessions.",
            "cards": [card_service.convert_emit(card, target_major=1)],
        }

    filters = ["deleted = 0", "(visibility = 'family' OR user_id = $1)", "(is_partial = 0 OR is_partial IS NULL)"]
    params: list[Any] = [user_id]
    if intent.context:
        params.append(intent.context)
        filters.append(f"context = ${len(params)}")
    if intent.circle:
        params.append(intent.circle)
        filters.append(f"circle = ${len(params)}")
    if intent.query:
        params.append(f"%{intent.query}%")
        query_index = len(params)
        filters.append(
            f"(name ILIKE ${query_index} OR relationship ILIKE ${query_index} OR email ILIKE ${query_index} OR phone ILIKE ${query_index})"
        )
    where = " AND ".join(filters)
    rows = await db.fetch(
        f"""
        SELECT *
        FROM people
        WHERE {where}
        ORDER BY name
        LIMIT 12
        """,
        *params,
    )
    people = [row_to_person(row) for row in rows]
    exact = None
    if intent.query:
        normalized_query = intent.query.strip().lower()
        exact = next((person for person in people if str(person.get("name") or "").strip().lower() == normalized_query), None)
    if exact or (intent.query and len(people) == 1):
        person = exact or people[0]
        summary = f"{person.get('name')} is in your people."
        card = card_service.build_person_profile_card({"person": person, "summary": summary})
        return {
            "handled": True,
            "intent": {"domain": "people", "action": intent.action, "query": intent.query},
            "spoken_summary": summary,
            "cards": [card_service.convert_emit(card, target_major=1)],
        }

    title = "People"
    if intent.context:
        title = f"{intent.context.title()} Contacts"
    if intent.query:
        title = f"People matching {intent.query}"
    count = len(people)
    spoken = f"I found {count} contact{'s' if count != 1 else ''}."
    card = card_service.build_people_directory_card(
        {
            "title": title,
            "people": people,
            "count": count,
            "query": intent.query,
            "context": intent.context,
            "circle": intent.circle,
            "summary": spoken,
        }
    )
    return {
        "handled": True,
        "intent": {"domain": "people", "action": intent.action, "query": intent.query, "context": intent.context},
        "spoken_summary": spoken,
        "cards": [card_service.convert_emit(card, target_major=1)],
    }


async def _store_skybridge_memory_fact(
    fact: str,
    *,
    user_id: str,
    person_id: str | None = None,
    person_name: str = "",
    acting: "memory_actor.Acting",
) -> bool:
    if not fact.strip():
        return False
    try:
        from memory_service import MemoryServiceError, get_memory_service

        try:
            await get_memory_service().ingest(
                fact,
                user_id=user_id,
                source="skybridge_action",
                memory_type="person" if person_id else "fact",
                confidence=0.86,
                status="approved",
                tags=["skybridge", "person"] if person_id else ["skybridge"],
                entity_type="person" if person_id else None,
                entity_id=person_id,
                source_excerpt=person_name or fact[:80],
                acting=acting,
            )
            return True
        except MemoryServiceError:
            return False
    except Exception:
        return False


async def _find_or_create_person(user_id: str, name: str, db: Any, *, stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:             # a caller of the SAME request hands its snapshot in; only a direct call takes one HERE, before anything is awaited
        stamps_at = people_service.stamps_now()      # the Zoe OS contacts door
    person = await _find_person(user_id, name, db)
    if person is not None:
        return person
    person_id = str(uuid.uuid4())
    await people_service.write_contact(db, "spoken_create", (person_id, user_id, name, None, "circle", "personal", "family", 0), raw=True,
                                       actor=user_id, person_id=person_id, owner=user_id, visibility="family", stamps_at=stamps_at)
    await _maybe_commit(db)
    return _spoken_person(person_id, user_id, name)


async def _find_person(user_id: str, name: str, db: Any) -> dict[str, Any] | None:
    rows = await db.fetch(
        """
        SELECT *
        FROM people
        WHERE deleted = 0
          AND (visibility = 'family' OR user_id = $1)
          AND lower(name) = lower($2)
        ORDER BY is_partial ASC, updated_at DESC
        LIMIT 1
        """,
        user_id,
        name,
    )
    return row_to_person(rows[0]) if rows else None


def _spoken_person(person_id: str, user_id: str, name: str) -> dict[str, Any]:
    """The new household contact a spoken fact made, as the rest of the turn sees it."""
    return {
        "id": person_id,
        "user_id": user_id,
        "name": name,
        "relationship": None,
        "circle": "circle",
        "context": "personal",
        "visibility": "family",
        "is_partial": False,
    }


def _append_note(existing: str | None, addition: str) -> str:
    existing_text = str(existing or "").strip()
    addition_text = addition.strip().rstrip(".")
    if not addition_text:
        return existing_text
    sentence = addition_text[:1].upper() + addition_text[1:] + "."
    if sentence.lower() in existing_text.lower():
        return existing_text
    return f"{existing_text} {sentence}".strip()


async def _resolve_people_remember_fact(intent: SkybridgeIntent, user_id: str, db: Any, *, acting: "Optional[memory_actor.Acting]" = None,
                                        stamps_at: Optional[dict] = None) -> dict[str, Any]:
    if stamps_at is None:      # the request's snapshot when ``resolve_skybridge_request`` handed one in; only a direct call takes one HERE
        stamps_at = people_service.stamps_now()      # the Zoe OS contacts door: stamped before the contact is read
    if acting is None:
        acting = memory_actor.member(user_id)        # the member's memory snapshot, taken with it: the fact below is saved after the contact lookups
    if user_id in {"guest", "voice-guest"}:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "People memory changes are not available for guest sessions.",
            "cards": [_status_card("Sign in to remember this", "Zoe needs to know who is speaking before saving people facts.")],
            "actions": [],
        }
    if not intent.person_name:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I did not catch who this is about.",
            "cards": [_status_card("Who is this about?", "Say the person's name and the fact you want Zoe to remember.")],
            "actions": [],
        }
    asked: list = []        # the Zoe OS contacts door, flag on: every ask made BEFORE anything is written (create, then edit)
    if stamps_at is None:
        person = await _find_or_create_person(user_id, intent.person_name, db, stamps_at=stamps_at)      # flag off: main's order, exactly
    else:
        person = await _find_person(user_id, intent.person_name, db)
        new_id = str(uuid.uuid4()) if person is None else ""
        if person is None or not person.get("user_id") or person.get("user_id") == user_id:     # what the check below lets through
            # a refusal of either leaves nothing behind: no contact made, no fact saved, no card changed
            try:
                if new_id:
                    asked.append(await people_service.ask_contact("contact.create", actor=user_id, person_id=new_id, owner=user_id,
                                                                  visibility="family", stamps_at=stamps_at))
                if intent.fact_text or intent.birthday:
                    asked.append(await people_service.ask_contact(
                        "contact.edit", actor=user_id, person_id=new_id or str(person["id"]), owner=user_id,
                        visibility="family" if new_id else person.get("visibility"), stamps_at=stamps_at))
            except BaseException:
                for each in asked:
                    kernel_door.wrote(each, "failed")
                raise
        if new_id:
            create = asked.pop(0)
            try:
                async with kernel_door.reported(create):
                    await people_service.write_contact(
                        db, "spoken_create", (new_id, user_id, intent.person_name, None, "circle", "personal", "family", 0), raw=True,
                        under=True)
                    await _maybe_commit(db)
            except BaseException:
                # the contact was not made, so the edit asked alongside it will never run: it is closed ``failed`` too, here,
                # or the kernel is left with an allowed ask that nothing ever answers (and cannot tell this from lost work)
                for each in asked:
                    kernel_door.wrote(each, "failed")
                raise
            person = _spoken_person(new_id, user_id, intent.person_name)
    if person.get("user_id") and person.get("user_id") != user_id:
        return {
            "handled": True,
            "intent": _intent_dict(intent),
            "spoken_summary": "I can see that person, but I cannot update their profile from this account.",
            "cards": [_status_card("I could not update that profile", "That person is visible to the family, but this account does not own the profile. Ask the owner to update it or create a new profile.")],
            "actions": [],
        }
    try:
        memory_bits = []
        if intent.fact_text:
            memory_bits.append(f"{intent.person_name} {intent.fact_text}")
        if intent.birthday:
            memory_bits.append(f"{intent.person_name}'s birthday is {intent.birthday}")
        if memory_bits:
            memory_stored = await _store_skybridge_memory_fact(
                ". ".join(memory_bits),
                user_id=user_id,
                person_id=str(person.get("id") or ""),
                person_name=intent.person_name,
                acting=acting,
            )
            if not memory_stored:
                for each in asked:
                    kernel_door.wrote(each, "failed")       # the edit that was asked about is not made
                del asked[:]
                return {
                    "handled": True,
                    "intent": _intent_dict(intent),
                    "spoken_summary": "I could not save that memory.",
                    "cards": [_status_card("Memory was not saved", "Zoe could not store that people fact through the memory service, so the profile card was left unchanged.")],
                    "actions": [],
                }
        updates = []
        params: list[Any] = []
        note_fact = intent.fact_text
        if note_fact:
            updates.append("notes = $" + str(len(params) + 1))
            params.append(_append_note(person.get("notes"), note_fact))
        if intent.birthday:
            updates.append("birthday = $" + str(len(params) + 1))
            params.append(intent.birthday)
        if updates:
            updates.append("updated_at = NOW()")
            params.extend([person["id"], user_id])
            # MemoryService is the write gate for the fact; this table update is the
            # people-card projection so the visible profile reflects the saved memory.
            if stamps_at is None:
                await people_service.write_contact(db, "spoken_fact", params, sets=updates, raw=True, actor=user_id,
                                                   person_id=str(person["id"]), owner=user_id, visibility=person.get("visibility"),
                                                   stamps_at=stamps_at)
            else:
                async with kernel_door.reported(asked.pop(0) if asked else None):       # asked above, before the fact was saved
                    await people_service.write_contact(db, "spoken_fact", params, sets=updates, raw=True, under=True)
            await _maybe_commit(db)
    except BaseException:
        # a turn CANCELLED (or failing) between the asks and the edit: whatever was asked and not yet answered is closed
        # ``failed`` here (``CancelledError`` is not an ``Exception``, so nothing below would have caught it)
        for each in asked:
            kernel_door.wrote(each, "failed")
        del asked[:]
        raise
    refreshed = await _resolve_people(
        SkybridgeIntent(domain="people", action="show", query=intent.person_name),
        user_id,
        db,
    )
    refreshed["intent"] = {"domain": "people", "action": "remember_fact", "query": intent.person_name}
    refreshed["spoken_summary"] = f"Remembered that for {intent.person_name}."
    refreshed["actions"] = [{"type": "updated", "domain": "people", "id": person.get("id")}]
    return refreshed
