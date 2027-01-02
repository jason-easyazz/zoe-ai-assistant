"""A command for a device that is not connected is kept for a few minutes and done when the device comes back (owner decision
2027-01-02: "Keep trying"). Flag ``ZOE_HOME_KEEP_TRYING`` (default off: this module is never imported). Record:
docs/knowledge/home-device-keep-trying.md.

``offer`` (the smart-home resolver) checks the caller may do it, keeps ONE command per device (the latest wins) and gives the
sentence for the reply, which never says it is done. A background task then reads that one device's state every ``POLL_S``. Back
inside ``ZOE_HOME_KEEP_TRYING_S``: the requester's permission is judged AGAIN, the command goes through the one sender, and "done"
is said only once the device's own state shows it. The requester hears how it ended either way (``_tell``).

In memory only: a restart drops what was pending. The task copies the turn's context, so the adults-only check and the Zoe OS home
door judge (and record) the requester, never Zoe."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
import logging
import re
import time
from typing import Any, Optional

import home_control
import home_devices
import home_opening
import kernel_door
import panel_principal
import smart_home_service as home
import user_erase_gate

logger = logging.getLogger(__name__)

POLL_S = 10.0                          # one small read of one device; never on the reply path
CONFIRM_READS, CONFIRM_EVERY_S = 5, 1.5
OWED_FOR_S = 12 * 3600
TRIGGER = "device_retry"               # panel-scoped in ``voice_announce``, like a timer's "done"


@dataclass(eq=False)
class Pending:
    entity_id: str
    name: str
    intent: Any
    action: str
    key: tuple
    member: Optional[str]              # the requester; None = nobody identified at ``panel``
    panel: str                         # the panel it was asked at ("" = not at a panel)
    deadline: float
    erased: int = 0                    # the member's erase generation when they asked
    task: Optional[asyncio.Task] = None
    sent: bool = False
    late: bool = False


class TooLate(Exception):
    """The time ran out on the way to the post: nothing was sent."""


_PENDING: dict[str, Pending] = {}
_TASKS: set = set()                    # held until each ends (a sent command has left ``_PENDING``)
#: who (the member; the panel when nobody was identified) -> [(line, when, erase generation)], the last ``OWED_MOST``: endings no
#: channel could carry, said before the reply to their next home command, wherever that is
_OWED: dict[tuple, list] = {}
OWED_MOST = 3
#: a switch is whatever it drives: one that is NAMED like a way in is treated as one, whether or not anybody has said so
_WAY_IN = re.compile(r"(?<!in)(?<!out)door|gate|(?<!c)lock|latch|alarm|siren|shutter|roller", re.I)


def _window_s() -> float:
    from typed_env import flag

    return float(max(30, min(900, int(flag("ZOE_HOME_KEEP_TRYING_S")))))


def _wish(action: str, intent: Any) -> tuple:
    return (action, *(getattr(intent, k, None) or None for k in ("duration_seconds", "degrees", "delta", "setting")))


def _body(entity_id: str, action: str, value: Any) -> dict:
    """The bridge command, exactly as the resolver sends it."""
    if action in home.CLIMATE_SETTINGS:
        return {"entity_id": entity_id, "action": action, "data": {home.CLIMATE_SETTINGS[action]: value}}
    body = {"entity_id": entity_id, "action": "turn_off" if action == "turn_off" else "turn_on"}
    return {**body, "data": {"brightness_pct": value}} if value else body


def _asked_value(action: str, intent: Any) -> Any:
    if action in home.CLIMATE_SETTINGS:
        return getattr(intent, "degrees", None) if action == "set_temperature" else getattr(intent, "setting", "")
    pct = int(getattr(intent, "duration_seconds", 0) or 0)
    return max(1, min(100, pct)) if pct and action != "turn_off" else None


async def offer(devices: list, intent: Any, action: str, *, acted: Optional[list] = None) -> Optional[str]:
    """Keep trying these unavailable devices for this turn's caller. The sentence for the reply, or None: nothing was kept (the
    caller answers as without this). Raises the kernel's refusal, as the command itself would. ``acted``: the devices of this
    command that were reachable and have been dealt with; the rest are kept, and one the caller may not use is only left out."""
    done = {d.get("entity_id") for d in acted or ()}
    devices = [d for d in devices if d.get("entity_id") not in done]
    if not devices:
        return None
    who = kernel_door.acting()
    if who is None:
        return None
    from skybridge_service import timer_panel

    member = None if kernel_door.is_panel(who[0]) else str(who[0])
    panel = timer_panel()
    if member is None and not (panel and home_opening.turn()):
        return None                    # nobody to tell later, or nothing to judge again by: no promise is made
    new, still = [], []
    for d in devices:
        eid, name = str(d.get("entity_id") or ""), str(d.get("name") or "that device")
        try:
            # asked now, so a refusal is heard now; nothing is sent, so the ask is closed. Asked again before the real send.
            home_control.unsent(await home_control.ask_all([_body(eid, action, _asked_value(action, intent))], via="spoken"))
        except home_opening.Refused:
            continue
        except kernel_door.Refused:
            if acted is not None:
                continue
            raise
        if _way_in(eid, name):
            continue                   # never done later, when nobody may be watching: today's answer
        # the LATEST request is the one kept, with its own caller (this turn's context), panel and permission. The same one from the
        # same person is not a new one: its time is not extended
        key, old = _wish(action, intent), _PENDING.get(eid)
        again = old is not None and (old.key, old.member, old.panel) == (key, member, panel)
        _drop(old)
        p = Pending(eid, name, copy.copy(intent), action, key, member, panel,
                    old.deadline if again else time.monotonic() + _window_s(),
                    user_erase_gate.generation(member) if member else 0)
        _PENDING[eid] = p
        p.task = asyncio.create_task(_run(p))
        _TASKS.add(p.task)
        p.task.add_done_callback(_TASKS.discard)
        (still if again else new).append(name)
    lines = []
    if new:
        lines.append(f"{home._join_names(new)} {_isnt(new)} connected right now, so I haven't changed {_it(new)}. "
                     "I'll keep trying for a few minutes and let you know.")
    if still:
        lines.append(f"{home._join_names(still)} still {_isnt(still)} connected. I'm still trying, and I'll let you know.")
    return " ".join(lines) or None


def _way_in(entity_id: str, name: str) -> bool:
    """A lock, a door, a cover, an alarm, by its domain or a switch named like one. Nothing is read: this is the reply path's check."""
    return bool(home_devices.fixed_kind(entity_id)
                or (not entity_id.startswith(("light.", "climate.")) and _WAY_IN.search(f"{name} {entity_id}")))


async def _secure(entity_id: str, name: str) -> bool:
    """``_way_in``, or the household calls it a lock or a cover (a stored row, so the background task's check, never the reply's):
    never done later, in either direction. Not knowing is yes."""
    if _way_in(entity_id, name):
        return True
    try:
        key = entity_id.strip().lower()
        row = (await home_devices._read([key])).get(key) or (None, None)
        return home_devices.settle(entity_id, *row)[0] in home_devices.SECURE_KINDS
    except Exception as exc:  # noqa: BLE001
        logger.warning("HOME_KEEP_TRYING device kind unreadable (%s)", type(exc).__name__)
        return True


def _isnt(names: list) -> str:
    return "isn't" if len(names) == 1 else "aren't"


def _it(names: list) -> str:
    return "it" if len(names) == 1 else "them"


def _drop(p: Optional[Pending]) -> None:
    if p is None:
        return
    if _PENDING.get(p.entity_id) is p:
        del _PENDING[p.entity_id]
    if p.task is not None:
        p.task.cancel()


def sending(entity_id: Any) -> None:
    """The one sender, right before ANY command leaves: a newer command for a device replaces the one waiting for it."""
    p = _PENDING.get(str(entity_id or ""))
    if p is None:
        return
    if p.task is asyncio.current_task():
        if time.monotonic() >= p.deadline:       # judged HERE, after everything that is awaited on the way to the post
            p.late = True
            raise TooLate()
        p.sent = True                  # our own command: from here it can no longer be called off
        del _PENDING[p.entity_id]
    else:
        _drop(p)


# ── the background half ──────────────────────────────────────────────────────

@kernel_door.detached
async def _run(p: Pending) -> None:
    ended, value = "expired", None
    try:
        if await _secure(p.entity_id, p.name):   # first of all: until this is known nothing is tried
            p.deadline, ended = 0.0, "by_hand"
        while (left := p.deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(POLL_S, left))
            row = await _row(p.entity_id)
            if row is not None:
                ended, value = await _act(p, row)
                break
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the requester hears that it is not known to be done
        logger.warning("HOME_KEEP_TRYING failed (%s)", type(exc).__name__)
        ended = "unconfirmed" if p.sent else "failed"
    finally:
        if _PENDING.get(p.entity_id) is p:
            del _PENDING[p.entity_id]
    logger.info("HOME_KEEP_TRYING outcome=%s", ended)       # a code only: no name, no id
    await _tell(p, ended, value)


async def _row(entity_id: str) -> Optional[dict]:
    """The device's own state, or None while it is unavailable or the hub cannot say."""
    row = await home._ha_get(f"/entities/{entity_id}")
    ok = isinstance(row, dict) and home._norm_state(row.get("state")) not in ("", "unavailable", "unknown")
    return row if ok else None


@kernel_door.fresh
async def _act(p: Pending, row: dict) -> tuple:
    if not await _still_allowed(p):
        return "not_allowed", None
    now_called = str((row.get("attributes") or {}).get("friendly_name") or "")
    if await _secure(p.entity_id, f"{p.name} {now_called}"):      # it may have been renamed, or called a lock, since
        return "by_hand", None
    value = _asked_value(p.action, p.intent)
    if p.action in home.CLIMATE_SETTINGS:
        device, why = {**home._device_from_climate(row), "name": p.name}, ""
        if p.action == "set_temperature":                   # "two degrees cooler" is from what the unit is set to NOW
            value, why, _note = home._target_degrees(device, p.intent)
        if not why:
            value, why = home.checked_climate_setting(device, p.action, value)
        if why:
            return "failed", None
    body = _body(p.entity_id, p.action, value)
    if p.action in home.CLIMATE_SETTINGS:
        import os_shadow

        if os_shadow.area_on("home"):
            body["check_limits"] = True
    try:
        await home._ha_post(home_control.DEVICE, body)      # the one sender: the adults-only check and the kernel, asked afresh
    except kernel_door.Refused:
        return "not_allowed", None
    if not p.sent:
        return ("too_late" if p.late else "failed"), None
    for _ in range(CONFIRM_READS):
        await asyncio.sleep(CONFIRM_EVERY_S)
        now = await _row(p.entity_id)
        if now is not None and _took(p.action, value, now):
            return "done", value
    return "unconfirmed", value


async def _still_allowed(p: Pending) -> bool:
    """May the requester still drive the house? A member by their account NOW; the panel by its credential, as at the start of a
    turn. Not knowing is no. (What they may do with THIS device is the sender's question.)"""
    ok = False
    try:
        if p.member:
            from db_compat import get_compat_db

            async with get_compat_db() as db:
                cur = await db.execute("SELECT role FROM auth_users WHERE user_id = ? AND COALESCE(is_active, 1) = 1", (p.member,))
                row = await cur.fetchone()
            ok = bool(row) and str(row[0] or "").strip().lower() not in ("", "guest")
        else:
            turn = home_opening.turn() or {}
            ok = await panel_principal.may_control_home(turn.get("request"), turn.get("user"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("HOME_KEEP_TRYING permission unreadable (%s)", type(exc).__name__)
    panel_principal.record_home_control(ok)                  # this task's own context only
    return ok


def _took(action: str, value: Any, row: dict) -> bool:
    """Does the device's own state show what was asked? (The bridge says "success" for anything.)"""
    state, attrs = home._norm_state(row.get("state")), row.get("attributes") or {}
    if action == "turn_off":
        return state == "off"
    if action == "set_temperature":
        now = home._num(attrs.get("temperature"))
        return now is not None and abs(now - float(value)) < 0.05
    if action == "set_hvac_mode":
        return state == str(value).lower()
    if action in home.CLIMATE_SETTINGS:
        return str(attrs.get(home.CLIMATE_SETTINGS[action]) or "").lower() == str(value).lower()
    bright = home._num(attrs.get("brightness"))
    return state != "off" and (not value or (bright is not None and abs(bright * 100 / 255 - value) <= 3))


# ── telling the requester ────────────────────────────────────────────────────

def _line(p: Pending, ended: str, value: Any) -> str:
    value = value if value is not None else _asked_value(p.action, p.intent)
    if p.action in home.CLIMATE_SETTINGS or value:
        to = ("the temperature you asked for" if value is None else f"{home._say_degrees(float(value))} degrees") \
            if p.action == "set_temperature" else (str(value).replace("_", " ").lower() if p.action in home.CLIMATE_SETTINGS
                                                   else f"{value} percent")
        did = do = f"set it to {to}"
    else:
        way = "off" if p.action == "turn_off" else "on"
        did, do = f"turned it {way}", f"turn it {way}"
    return {"done": f"{p.name} is connected again, and I've {did}.",
            "unconfirmed": f"{p.name} came back and I tried to {do}, but I can't tell whether it worked.",
            "not_allowed": f"{p.name} is connected again, but I'm not allowed to {do} for you, so I haven't.",
            "failed": f"{p.name} is connected again, but I couldn't {do}.",
            "by_hand": f"{p.name} isn't something I do later on my own, so I didn't {do}. Ask me again when it's connected.",
            "too_late": f"{p.name} came back too late, so I didn't {do}. I've stopped trying.",
            "expired": f"{p.name} still isn't connected, so I didn't {do}. I've stopped trying."}[ended]


async def _tell(p: Pending, ended: str, value: Any) -> None:
    """At the panel it was asked at: that panel's speaker queue, as a timer's ending is (the answer to what someone there asked,
    not Zoe speaking unprompted). In quiet hours, or asked elsewhere: a notification for the member. Neither possible: kept and
    said on their next home command (``owed``). A member erased meanwhile: nothing is written about them. Never raises."""
    if p.member and (user_erase_gate.in_progress(p.member) or user_erase_gate.generation(p.member) != p.erased):
        return
    text = _line(p, ended, value)
    try:
        from skybridge_service import _timer_quiet_now

        if p.panel and not _timer_quiet_now():
            import voice_announce
            from db_compat import get_compat_db

            async with get_compat_db() as db:
                await voice_announce.enqueue_announcement(db, user_id=p.member or "guest", message=text, panel_id=p.panel,
                                                          trigger_type=TRIGGER)
            return
    except Exception as exc:  # noqa: BLE001
        logger.warning("HOME_KEEP_TRYING not spoken (%s)", type(exc).__name__)
    try:
        if p.member:
            import notifications_store

            if await notifications_store.create(p.member, TRIGGER, "Home", text, scheduled_at=p.erased):
                return
    except Exception as exc:  # noqa: BLE001
        logger.warning("HOME_KEEP_TRYING no notification (%s)", type(exc).__name__)
    who = _who(p.member, p.panel)
    _OWED[who] = [*_OWED.get(who, []), (text, time.monotonic(), p.erased)][-OWED_MOST:]


def _who(member: Optional[str], panel: str) -> tuple:
    return ("member", member) if member else ("panel", panel)


def forget_user(user_id: str) -> None:
    """A member is forgotten: nothing of theirs waits and no ending is kept for them."""
    for p in [p for p in _PENDING.values() if p.member == user_id]:
        _drop(p)
    _OWED.pop(("member", user_id), None)


def owed() -> str:
    """The endings this turn's caller has not been told yet ("" = none), once."""
    from skybridge_service import timer_panel

    who = kernel_door.acting()
    if who is None or not _OWED:
        return ""
    member = None if kernel_door.is_panel(who[0]) else str(who[0])
    erased = user_erase_gate.generation(member) if member else 0
    return " ".join(text for text, at, asked in _OWED.pop(_who(member, timer_panel()), [])
                    if time.monotonic() - at < OWED_FOR_S and asked == erased)


# ── "stop" ───────────────────────────────────────────────────────────────────

_LEAD = r"^\W*(?:(?:ok|okay|hey|zoe|please|no|actually|you can)[\s,]+)*"
_BARE = re.compile(_LEAD + r"(?:stop|cancel|never ?mind|forget it|leave it|don'?t bother)(?:\s+(?:it|that))?(?:\s+please)?\W*$", re.I)
_TRYING = re.compile(_LEAD + r"(?:stop|quit|give up|cancel|don'?t keep)\s+trying\b(?P<what>.*)$", re.I)
_NAMED = re.compile(_LEAD + r"(?:cancel|never ?mind|forget|don'?t bother with)\s+(?:about\s+)?(?P<what>the\s+.+?)(?:\s+please)?\W*$", re.I)


def _called_off(text: str, member: Optional[str], panel: str) -> list:
    """The waiting commands these words call off: "stop" / "cancel" = the speaker's own or this panel's; "stop trying" and a named
    device = anyone's."""
    waiting = list(_PENDING.values())
    said = (text or "").replace("’", "'")
    if _BARE.match(said):
        return [p for p in waiting if (panel and p.panel == panel) or (member and p.member == member)]
    m = _TRYING.match(said) or _NAMED.match(said)
    if m is None:
        return []
    words = set(home._climate_tokens(m.group("what")))

    def has(p: Pending) -> set:
        return set(home._climate_tokens(f"{p.name} {p.entity_id}")) | ({"aircon"} if p.entity_id.startswith("climate.") else set())

    if _TRYING.match(said):
        return [p for p in waiting if words & has(p)] or waiting
    return [p for p in waiting if words and words <= has(p)]


async def tier(text: str, user_id: str, *, panel_id: Any = None, allow_writes: bool = True):
    """"stop" / "cancel" / "stop trying" / "cancel the heater" while a command is waiting: it is called off. None: nothing waiting
    is meant. It needs no permission: it only ever prevents something (stop always works). A bare "stop" with something ringing or playing calls it off AND goes on, so that stops too. Never raises."""
    try:
        if not allow_writes or not _PENDING:      # (allow_writes False: a dry replay, not a person)
            return None
        member = None if kernel_door.is_panel(user_id) else str(user_id)
        if not _called_off(text, member, str(panel_id or "")):
            return None
        import voice_speculation

        await voice_speculation.await_commit("home_keep_trying")
        gone = _called_off(text, member, str(panel_id or ""))
        for p in gone:
            _drop(p)
        if not gone:
            return None
        import intent_router

        if _BARE.match(text or "") and await intent_router._something_running_now(user_id):
            return None
        import expert_dispatch

        return expert_dispatch.DispatchResult(domain="smart_home", intent="home_keep_trying_stop", tier="home_keep_trying",
                                              reply=f"Okay, I've stopped trying {home._join_names([p.name for p in gone])}.")
    except Exception as exc:  # noqa: BLE001 - the tier never breaks a turn
        logger.warning("HOME_KEEP_TRYING stop failed (%s)", type(exc).__name__)
        return None
