"""smart_home_service — Zoe's bridge to the local Home Assistant engine.

Doctrine (see project_zoe_over_ha_ma_doctrine): Home Assistant is an invisible
organ. Zoe never exposes HA directly; this module is the ONLY place in the
Skybridge resolver that speaks the HA MCP-bridge REST protocol, and it hands the
rest of Zoe normalized device shapes + a Skybridge ``smart_home`` card. Local-first,
plain names, no "Home Assistant" jargon reaches the panel.

Every call is best-effort and never raises to the caller: a dead bridge degrades
to a friendly "couldn't reach the home hub" card, never a broken turn.
"""
from __future__ import annotations

import home_control
import home_opening
from typed_env import flag
import kernel_door
import asyncio
import types
import contextvars
import logging
import math
import os
import re
import time
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

# A turn's bridge-timeout markers: _ha_post appends here when a command timed out (outcome UNKNOWN, not a proven
# failure). A ContextVar (not a parameter) so the set_device / _ha_post call shapes stay as they were.
_TIMED_OUT: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("zoe_ha_timed_out", default=None)
_REFRESH_BUDGET_S = 2.0  # the post-command card refresh is cosmetic; never let it hold the spoken answer


def _call_timeout_s() -> float:
    """ZOE_HA_CALL_TIMEOUT_S - per bridge call (default 4s; was a flat 6s, so a slow bridge stacked ~13 sequential
    calls into the 23.9s "turn off the light" of 2026-11-05)."""
    from typed_env import flag  # registered float; unparseable -> the declared default

    return max(0.5, min(30.0, float(flag("ZOE_HA_CALL_TIMEOUT_S"))))


def turn_budget_s() -> float:
    """ZOE_HA_TURN_BUDGET_S - the whole smart-home turn (default 9s)."""
    from typed_env import flag

    return max(1.0, min(60.0, float(flag("ZOE_HA_TURN_BUDGET_S"))))

# Pure grammar — stripped before matching. Device-class nouns (light/lamp/…) are
# DELIBERATELY kept: they carry the domain and singular-vs-plural, which is how we
# tell "the lamp" (one specific device → disambiguate) from "the lights" (an
# intentional all-lights sweep). _select_targets consumes them.
_MATCH_STOPWORDS = {"the", "a", "an", "my", "our", "your", "please", "zoe", "to", "on", "off", "and", "of"}

# Device-class vocabulary. Plurals (and "all"/"everything") mark a sweep of the
# whole class; a bare singular names one device and disambiguates when several tie.
_LIGHT_WORDS = {"light", "lamp", "lights", "lamps"}
_LIGHT_PLURAL = {"lights", "lamps"}
_SWITCH_WORDS = {"switch", "plug", "outlet", "fan", "switches", "plugs", "outlets", "fans"}
_SWITCH_PLURAL = {"switches", "plugs", "outlets", "fans"}
_CLASS_WORDS = _LIGHT_WORDS | _SWITCH_WORDS
# A climate device (an air conditioner, the heating, a heat pump): Home Assistant's ``climate`` domain, matched by its OWN
# matcher (``_climate_tokens`` / ``_climate_select``), never by the one every other device goes through (``_tokens`` /
# ``_select_targets``, main's exactly): every way of saying "air conditioner", and "the heating" / "the cooling" / "heat pump",
# is ONE token, ``aircon``, for climate units only.
_CLIMATE_WORDS = {"aircon", "aircons"}
_CLIMATE_PLURAL = {"aircons"}
_AIRCON_RE = re.compile(r"\b(?:air[\s-]*con(?:ditioner|ditioning)?|a[./]?c|heat(?:ing)?\s+pump|heating|cooling)(?P<s>s?)\b")
_SWEEP_WORDS = {"all", "every", "everything"}


def _ha_url() -> str:
    return os.environ.get("ZOE_HA_BRIDGE_URL", "http://127.0.0.1:8007").rstrip("/")


def _turn_refused(what: str) -> bool:
    """Home control on a turn (2026-10-18, ``panel_principal.home_control_refused``): nothing reaches the bridge then."""
    import panel_principal

    return panel_principal.home_control_refused(what)


async def _ha_get(path: str) -> Any:
    """GET a bridge path. Returns parsed JSON or None on any failure."""
    if _turn_refused(f"GET {path.split('?', 1)[0]}"):
        return None
    try:
        async with httpx.AsyncClient(timeout=_call_timeout_s()) as c:
            r = await c.get(f"{_ha_url()}{path}")
            if r.status_code != 200:
                logger.debug("HA GET %s -> HTTP %s", path, r.status_code)
                return None
            return r.json()
    except Exception as exc:  # noqa: BLE001 — HA is optional; never break Zoe
        logger.debug("HA GET %s unreachable: %s", path, exc)
        return None


async def _ha_post(path: str, payload: dict[str, Any], **asked: Any) -> Optional[dict[str, Any]]:
    """POST a bridge command. Returns parsed JSON on success, None on any failure.
    A timeout is also noted in ``_TIMED_OUT``: the command may still have landed.
    ``asked=``: the home door's answer when it was asked ahead (``home_control.ask_all``); absent, the send asks."""
    if _turn_refused(f"POST {path}"):
        home_control.unsent(asked.values())
        return None
    try:
        # ``send`` asks the adults-only check itself (home_opening.py), for the caller of this turn: nothing here can skip it
        r = await home_control.send(_ha_url(), path, payload, timeout=_call_timeout_s(), via="spoken", **asked)
        if r.status_code != 200:
            logger.debug("HA POST %s -> HTTP %s", path, r.status_code)
            return None
        return r.json()
    except kernel_door.Refused:      # the Zoe OS kernel said no (ZOE_OS_HOME=kernel): not "the bridge is down": the caller says so
        raise
    except home_opening.Refused:     # adults only (unlocking, opening, a scene Zoe cannot read ...): nothing was sent
        return None
    except httpx.TimeoutException as exc:
        marks = _TIMED_OUT.get()
        if marks is not None:
            marks.append(path)
        logger.warning("HA POST %s timed out after %.1fs: %s", path, _call_timeout_s(), type(exc).__name__)
        return None
    except Exception as exc:  # noqa: BLE001 — HA is optional; never break Zoe
        logger.debug("HA POST %s unreachable: %s", path, exc)
        return None


# ── Read: normalized device / scene / script lists ───────────────────────────

def _norm_state(raw: Any) -> str:
    return str(raw or "").strip().lower()


def _device_from_light(row: dict[str, Any]) -> dict[str, Any]:
    state = _norm_state(row.get("state"))
    brightness = row.get("brightness")
    return {
        "entity_id": row.get("entity_id", ""),
        "name": _friendly_name(row),
        "domain": "light",
        "state": state,
        "on": state == "on",
        "available": state not in ("", "unavailable", "unknown"),
        "dimmable": True,  # light-domain entities support brightness
        "brightness": int(brightness) if isinstance(brightness, (int, float)) else None,
    }


def _device_from_switch(row: dict[str, Any]) -> dict[str, Any]:
    """A real ``switch.*`` entity from the hub.

    The display class is RESOLVED from the name/icon, not pinned to "switch".
    Home Assistant's ``switch`` domain is a wiring fact, not a product one: a
    smart LIGHT switch — the single most common thing anyone puts on a wall —
    lands there, and so do plugs, kettles and relays. Hardcoding "switch" here
    meant a real wall light could never answer to "the light" no matter what it
    was called, while the simulated ``input_boolean`` helpers (which DO go
    through ``_entity_domain``) always could. That asymmetry only stayed hidden
    while this house had no real hardware; the first Grid Connect light switch
    ("Bedroom Light", ``switch.bedroom_1_switch_1``) exposed it immediately.

    Control is unaffected — the bridge maps the service from the entity's OWN
    HA domain, so this changes what Zoe CALLS the device, never how she drives
    it.
    """
    state = _norm_state(row.get("state"))
    name = _friendly_name(row)
    entity_id = str(row.get("entity_id") or "")
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    icon = str(row.get("icon") or attrs.get("icon") or "")
    return {
        "entity_id": entity_id,
        "name": name,
        "domain": _entity_domain(name, entity_id, icon),
        "state": state,
        "on": state == "on",
        "available": state not in ("", "unavailable", "unknown"),
        "dimmable": False,  # a switch has no brightness channel, whatever it drives
        "brightness": None,
    }


def _friendly_name(row: dict[str, Any]) -> str:
    # /entities rows carry the name under attributes.friendly_name; /lights and
    # /switches rows expose it flat as "name". Accept both shapes.
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    name = str(row.get("name") or row.get("friendly_name") or attrs.get("friendly_name") or "").strip()
    if name:
        return name
    # Fall back to a humanized entity id ("switch.living_room" → "Living Room").
    ent = str(row.get("entity_id") or "device")
    tail = ent.split(".", 1)[-1]
    return tail.replace("_", " ").title() or "Device"


# Simulated devices in a headless Home Assistant are almost always `input_boolean`
# helpers (the owner's real home is exactly this: Living Room Light, Kitchen Light,
# Ceiling Fan, TV, …). They never appear under /lights or /switches, which is why
# the card used to look empty. We pull them from /entities and infer a display
# class from the friendly name + mdi icon so each tile gets the right glyph. They
# toggle through the same device-command turn_on/turn_off path (the bridge maps
# the service from the entity's own domain), so control stays exact + safe.
def _entity_domain(name: str, entity_id: str, icon: str) -> str:
    hay = f"{name} {entity_id} {icon}".lower()
    if "fan" in hay:
        return "fan"
    if "tv" in hay or "television" in hay or "media" in hay:
        return "tv"
    if any(w in hay for w in ("light", "lamp", "bulb", "lantern", "sconce", "chandelier")):
        return "light"
    return "switch"


def _device_from_entity(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize a raw /entities row (input_boolean helper, etc.) to a device."""
    ent = str(row.get("entity_id") or "")
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    name = _friendly_name(row)
    icon = str(attrs.get("icon") or "")
    state = _norm_state(row.get("state"))
    return {
        "entity_id": ent,
        "name": name,
        "domain": _entity_domain(name, ent, icon),
        "state": state,
        "on": state == "on",
        "available": state in ("on", "off"),
        "dimmable": False,  # input_boolean has no brightness channel
        "brightness": None,
    }


def _num(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _device_from_climate(row: dict[str, Any]) -> dict[str, Any]:
    """A ``climate.*`` entity. Its state IS its mode ("off", "cool", "heat" ...): anything but off counts as on. What it can
    be set to (range, step, modes, fan speeds) is read from the unit's own attributes on every listing and never stored. The
    lists keep the unit's OWN spelling ("Low", "Auto"): a setting is matched to them without regard to case and the unit's
    exact value is what is sent (``checked_climate_setting``)."""
    attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
    state = _norm_state(row.get("state"))
    available = state not in ("", "unavailable", "unknown")
    return {
        "entity_id": str(row.get("entity_id") or ""),
        "name": _friendly_name(row),
        "domain": "climate",
        "state": state,
        "on": available and state != "off",
        "available": available,
        "dimmable": False,
        "brightness": None,
        "target": _num(attrs.get("temperature")),
        "current": _num(attrs.get("current_temperature")),
        "min": _num(attrs.get("min_temp")),
        "max": _num(attrs.get("max_temp")),
        "step": _num(attrs.get("target_temp_step")),
        "modes": [m for m in (attrs.get("hvac_modes") or []) if isinstance(m, str) and m.strip()],
        "fan_modes": [m for m in (attrs.get("fan_modes") or []) if isinstance(m, str) and m.strip()],
        "swing_modes": [m for m in (attrs.get("swing_modes") or []) if isinstance(m, str) and m.strip()],
        "preset_modes": [m for m in (attrs.get("preset_modes") or []) if isinstance(m, str) and m.strip()],
    }


async def _entities_in(domain: str) -> list[dict[str, Any]]:
    data = await _ha_get(f"/entities?domain={domain}")
    return (data or {}).get("entities", []) if isinstance(data, dict) else []


def _is_internal(device: dict[str, Any]) -> bool:
    """Zoe's own voice-satellite exposes internal switches (Mute, Thinking Sound)
    as `switch.lva_*` named "zoe-touch-pi …". They are plumbing, not household
    devices — hide them so the card shows the owner's real home, never Zoe's guts.
    The check is tied to the satellite's auto-generated id/name shape (the `lva_`
    id token, or the hyphenated "zoe-touch" device slug) so a genuine device is
    never dropped for merely containing a plain word — `input_boolean.assistance_light`,
    `switch.satellite_dish`, and a friendly "Zoe Touch Lamp" all survive."""
    entity_id = str(device.get("entity_id") or "").lower()
    name = str(device.get("name") or "").lower()
    return "lva_" in entity_id or "zoe-touch" in name


async def list_devices(climate: bool = False) -> Optional[list[dict[str, Any]]]:
    """Every controllable device as normalized dicts. None = bridge down.

    ``climate``: also read the climate units (``/entities?domain=climate``). Only a CLIMATE command asks for them
    (``_wants_climate``): a light, switch, scene or media turn makes exactly the bridge requests it made before.

    Sources: real HA lights (/lights, dimmable) + switches (/switches) + helper
    toggles (input_boolean via /entities), which is how a headless HA models a
    simulated home. If EVERY source is unreachable the bridge is down; a reachable
    bridge with no devices returns [] (an inviting empty card, not the offline one).
    """
    # concurrent: three sequential reads were the bulk of the 23.9s turn on a slow bridge
    reads = [_ha_get("/lights"), _ha_get("/switches"), _ha_get("/entities?domain=input_boolean")]
    if climate:
        reads.append(_ha_get("/entities?domain=climate"))
    lights, switches, helpers, *more = await asyncio.gather(*reads)
    climates = more[0] if more else None
    if lights is None and switches is None and helpers is None and (not climate or climates is None):
        return None  # bridge unreachable — caller renders the offline card
    devices: list[dict[str, Any]] = []
    for row in (lights or {}).get("lights", []) if isinstance(lights, dict) else []:
        devices.append(_device_from_light(row))
    for row in (switches or {}).get("switches", []) if isinstance(switches, dict) else []:
        devices.append(_device_from_switch(row))
    for row in (helpers or {}).get("entities", []) if isinstance(helpers, dict) else []:
        devices.append(_device_from_entity(row))
    for row in (climates or {}).get("entities", []) if isinstance(climates, dict) else []:
        devices.append(_device_from_climate(row))
    # Stable de-dupe by entity id + drop Zoe's own voice-satellite internals.
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for d in devices:
        ent = str(d.get("entity_id") or "")
        if ent and ent in seen:
            continue
        if _is_internal(d):
            continue
        seen.add(ent)
        unique.append(d)
    return unique


# ── Rooms + climate (presentation enrichment) ────────────────────────────────

# Room words we recognise in a device's friendly name so we can group tiles by
# space ("Living Room Light" → Living Room). Multi-word rooms are matched first.
_ROOM_PHRASES = [
    "living room", "family room", "dining room", "laundry room", "guest room",
    "media room", "rec room", "games room", "utility room",
]
_ROOM_WORDS = [
    "kitchen", "bedroom", "bathroom", "porch", "hallway", "hall", "office",
    "garage", "patio", "garden", "lounge", "study", "nursery", "laundry",
    "entry", "entryway", "den", "basement", "attic", "deck", "yard", "loft",
    "conservatory", "pantry", "landing", "closet", "balcony", "veranda",
]


def _room_of(name: str) -> Optional[str]:
    low = f" {name.lower()} "
    for phrase in _ROOM_PHRASES:
        if f" {phrase} " in low:
            return phrase.title()
    for word in _ROOM_WORDS:
        if f" {word} " in low:
            return word.title()
    return None


_AROUND_HOME = "Around the home"


def _group_rooms(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bucket device tiles by inferred room, preserving first-seen order. Devices
    with no recognisable room fall into a single 'Around the home' group so nothing
    is stranded. Returns [] when there are no devices (renderer shows empty state)."""
    order: list[str] = []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for d in devices:
        room = _room_of(str(d.get("name") or "")) or _AROUND_HOME
        if room not in buckets:
            buckets[room] = []
            order.append(room)
        buckets[room].append(d)
    # Keep the catch-all group last for a tidy reading order.
    order.sort(key=lambda r: (r == _AROUND_HOME,))
    return [{"name": r, "devices": buckets[r]} for r in order]


async def get_climate() -> Optional[dict[str, Any]]:
    """Read-only comfort strip: the current room temperature + the thermostat
    set-point, if the home exposes them. Adjusting the thermostat is deferred to a
    later slice — this only surfaces the numbers so the card reads as a real home."""
    numbers = await _entities_in("input_number")
    sensors = await _ha_get("/sensors")
    target = None
    unit = "°"
    for row in numbers:
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        hay = f"{attrs.get('friendly_name','')} {row.get('entity_id','')}".lower()
        if "thermostat" in hay or "temperature" in hay or "temp" in hay:
            try:
                target = float(row.get("state"))
                unit = str(attrs.get("unit_of_measurement") or unit)
            except (TypeError, ValueError):
                pass
            break
    current = None
    sensor_rows = (sensors or {}).get("sensors", []) if isinstance(sensors, dict) else []
    for row in sensor_rows:
        attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
        name = str(row.get("name") or attrs.get("friendly_name") or "").lower()
        dclass = str(attrs.get("device_class") or "").lower()
        if dclass == "temperature" or ("current" in name and "temp" in name):
            try:
                current = float(row.get("state"))
                unit = str(attrs.get("unit_of_measurement") or unit)
            except (TypeError, ValueError):
                pass
            break
    if current is None and target is None:
        return None
    return {"current": current, "target": target, "unit": unit}


async def list_scenes() -> list[dict[str, Any]]:
    data = await _ha_get("/scenes")
    rows = (data or {}).get("scenes", []) if isinstance(data, dict) else []
    return [{"scene_id": r.get("entity_id", ""), "name": _friendly_name(r)} for r in rows]


# ── Write: control primitives (never raise) ──────────────────────────────────

async def set_device(entity_id: str, on: bool, *, brightness_pct: int | None = None, **asked: Any) -> bool:
    """Turn a light/switch on or off (optionally with brightness). True on success. ``asked=``: as ``_ha_post``."""
    data: dict[str, Any] = {}
    if on and brightness_pct is not None:
        data["brightness_pct"] = max(1, min(100, int(brightness_pct)))
    payload: dict[str, Any] = {
        "entity_id": entity_id,
        "action": "turn_on" if on else "turn_off",
    }
    if data:
        payload["data"] = data
    # Unlocking or opening needs an adult member or a verified voice session: ``home_control.send`` asks, and sends nothing
    # otherwise (``_ha_post`` then answers None, so this is False; an ask made ahead is closed by ``send``).
    result = await _ha_post(home_control.DEVICE, payload, **asked)
    return _control_ok(result, entity_id)


async def activate_scene(scene_id: str) -> bool:
    # A scene that unlocks or opens anything, or that Zoe cannot read, is adult-only: ``home_control.send`` asks (home_opening.py).
    result = await _ha_post(home_control.SCENE, {"scene_id": scene_id})
    return isinstance(result, dict)


def _control_ok(result: Any, entity_id: str) -> bool:
    # The bridge returns HTTP 200 with a "Successfully executed …" message even
    # for unknown entities, so we only send control to entities we listed first;
    # here we just confirm the bridge accepted and acknowledged the call.
    if not isinstance(result, dict):
        return False
    message = str(result.get("message") or "")
    return "success" in message.lower() or "result" in result


# ── Target matching ──────────────────────────────────────────────────────────

def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t and t not in _MATCH_STOPWORDS]


def _room_subset(
    pool: list[dict[str, Any]], room_eids: set[str] | None
) -> list[dict[str, Any]]:
    """The devices in ``pool`` that belong to the speaker's room.

    Empty when no room is known — which is the state of every install that has
    not created a room, and the reason this whole feature is inert by default.
    """
    if not room_eids:
        return []
    return [d for d in pool if d.get("entity_id") in room_eids]


def _select_targets(
    devices: list[dict[str, Any]], query: str, action: str,
    room_eids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Resolve a control query to (targets, ambiguous).

    - ``[], False`` — no target named (caller asks which device).
    - ``ambiguous=True`` — a SPECIFIC command tied across several devices; the
      caller asks rather than toggling unintended ones.
    - a bare PLURAL/all class word ("the lights") sweeps that class (not ambiguous);
      a bare SINGULAR ("the lamp") names one device and disambiguates when several
      tie. set_brightness only ever targets dimmable devices.

    ``room_eids`` is the set of entity ids in the room the SPEAKER is in (from
    the panel's Zoe room). It is used ONLY to break a tie that would otherwise
    be answered with "which one?", and only for a bare SINGULAR class command —
    "turn off the light" said in the bedroom. Deliberately narrow:

      * A query that NAMES a room or device never reaches here (it takes the
        scored branch below), so an explicit "kitchen light" always wins over
        the room you happen to be standing in.
      * A PLURAL sweep ("turn off the lights") is left alone. It already
        succeeds house-wide today, and quietly shrinking it to one room would
        change a working command's meaning — the opposite of this fix, which
        only rescues a command that currently FAILS with a question.
      * With no rooms configured ``room_eids`` is empty/None and every path
        below behaves exactly as before.
    """
    want = _tokens(query)
    if not want:
        return [], False
    q = set(want)
    is_plural = bool((q & _LIGHT_PLURAL) or (q & _SWITCH_PLURAL) or (q & _SWEEP_WORDS))
    if q & _LIGHT_WORDS:
        domains = {"light"}
    elif q & _SWITCH_WORDS:
        domains = {"switch", "fan"}
    else:
        domains = set()  # only a name/room was given
    name_tokens = [t for t in want if t not in _CLASS_WORDS and t not in _SWEEP_WORDS]

    def _dimmable_only(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if action != "set_brightness":
            return pool
        return [d for d in pool if d.get("dimmable")] or pool

    if not name_tokens:
        # A device literally NAMED with only class words ("Light Switch", "Fan
        # Light"): a MULTI-word class-only phrase is a specific name, not a generic
        # class term, so pin the device it uniquely identifies (keeps a tapped tile
        # exact even for class-only names). If several collide — e.g. a light AND a
        # switch both named "Light Switch" — ASK rather than guess the wrong one. A
        # single bare class word ("lights"/"lamp") falls through to the class logic.
        if len(want) >= 2:
            exact = _dimmable_only([
                d for d in devices
                if all(t in f"{d.get('name', '')} {d.get('entity_id', '')}".lower() for t in want)
            ])
            if len(exact) == 1:
                return exact, False
            if len(exact) > 1:
                return exact, True
        # Bare class command: "the lamp" / "the lights" / "all lights".
        pool = [d for d in devices if d.get("domain") in domains] if domains else list(devices)
        pool = _dimmable_only(pool)
        if is_plural or len(pool) <= 1:
            return pool, False
        # Several match a bare SINGULAR ("the light") — today that is always a
        # question. If the speaker's room owns exactly one of them, that is the
        # non-arbitrary answer "in here" was asking for. Anything else (the room
        # owns none, or owns several) falls through to the same question as
        # before, which is the operator's stated preference over guessing.
        in_room = _room_subset(pool, room_eids)
        if len(in_room) == 1:
            return in_room, False
        if len(in_room) > 1:
            return in_room, True  # a small set in THIS room: ask among those, not the whole house
        return pool, True  # one singular device implied but several match → ask

    # A name/room was given — score by token overlap within the named class.
    scored: list[tuple[int, dict[str, Any]]] = []
    for d in devices:
        if domains and d.get("domain") not in domains:
            continue
        hay = f"{d.get('name', '')} {d.get('entity_id', '')}".lower()
        hits = sum(1 for tok in name_tokens if tok in hay)
        if hits:
            scored.append((hits, d))
    if not scored:
        return [], False
    best = max(s for s, _ in scored)
    pool = _dimmable_only([d for s, d in scored if s == best])
    return (pool, False) if len(pool) <= 1 else (pool, True)


def _climate_tokens(text: str) -> list[str]:
    """``_tokens`` with the climate fold (every way of saying air con / the heating / the cooling / heat pump is ``aircon``)."""
    return _tokens(_AIRCON_RE.sub(lambda m: f" aircon{m.group('s')} ", (text or "").lower()))


#: what an air conditioner / heat pump is called in a device name (NOT "heating" / "cooling": a "Heating Pad" is not one)
_AC_NAME = re.compile(r"\b(?:air[ -]?con(?:ditioner|ditioning)?s?|aircons?|a/?c|heat[ -]?pumps?|split[ -]?systems?|minisplits?)\b", re.I)


def _shared_stem(targets: list[dict[str, Any]], query: str) -> bool:
    """Do the matched devices' names share a leading run of 2+ words that itself names a climate unit ("Bedroom Air Conditioner"),
    with nothing the person said falling outside it (the words do not tell them apart)? Pure: decides whether one climate read is
    worth making (owner 2026-12-05: live on merge with the home flag off)."""
    names = [str(d.get("name") or "").strip().lower().split() for d in targets]
    stem = []
    for words in zip(*names):
        if len(set(words)) != 1:
            break
        stem.append(words[0])
    if len(stem) < 2 or not _AC_NAME.search(" ".join(stem)):
        return False                       # the shared name must itself name an air conditioner / heat pump (owner 2026-12-05)
    rest = {t for n in names for t in _tokens(" ".join(n[len(stem):]))}
    return not (rest & set(_tokens(query)))


def _join_names(names: list) -> str:
    names = [str(n) for n in names if str(n)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _feature_owner(units: list[dict[str, Any]], targets: list[dict[str, Any]], query: str) -> Optional[dict[str, Any]]:
    """The ONE climate unit whose name every target's name starts with ("Bedroom Air Conditioner" for "Bedroom Air Conditioner
    Economy mode"), when the words name none of those features; else None."""
    names = [str(d.get("name") or "").strip().lower() for d in targets]
    said = set(_tokens(query))
    hits = []
    for u in units:
        base = str(u.get("name") or "").strip().lower()
        if not base or not all(n.startswith(base + " ") for n in names):
            continue
        features = {t for n in names for t in _tokens(n[len(base):])}
        if not (features & said):
            hits.append(u)
    return hits[0] if len(hits) == 1 else None


def _is_only_a_room(said: str, rooms: dict[str, str]) -> bool:
    """Are the words a room and NOTHING else ("the kitchen", a saved room's name)? "The kitchen freezer" is not: a room word plus
    another noun names an appliance, never the room's climate unit."""
    said = (said or "").strip().lower()
    if not said:
        return False
    return (_room_of(said) or "").lower() == said or said in {r.lower() for r in rooms.values() if r}


async def _owner_in_named_room(unit: dict[str, Any], query: str) -> bool:
    """May the feature-switch redirect pick ``unit``? Yes when the words name nothing beyond the climate nouns; otherwise EVERY
    remaining word must be in the unit's own name or its SAVED room (the room table, one read). Anything else - another room
    ("the bedroom air conditioner" saved in the study), a custom room the unit is not in ("the studio air conditioner" for the
    den's unit), any word that cannot be verified - keeps main's question: ask, never act. A room table that cannot be read is a
    no (the question stands)."""
    words = _climate_words(query)
    if not words:
        return True
    eid = str(unit.get("entity_id"))
    rooms = await _rooms_of({eid})
    if rooms is None:
        return False
    name, saved = str(unit.get("name") or ""), str(rooms.get(eid) or "").lower()
    said = " ".join(words)
    if saved:   # the saved room wins over a room word in the unit's name: a different room named is a different unit
        named = {(_room_of(said) or "").lower()} | {r for r in _KNOWN_ROOMS
                                                    if re.search(rf"(?<![a-z0-9]){re.escape(r)}(?![a-z0-9])", said)}
        if named - {"", saved}:
            return False
    text = f"{name} {eid} {saved}".lower()
    known = set(_climate_tokens(text)) | set(re.findall(r"[a-z0-9]+", text))
    return all(w in known for w in words)


def _has_climate_noun(query: str) -> bool:
    return bool(_CLIMATE_WORDS & set(_climate_tokens(query)))


def _climate_select(units: list[dict[str, Any]], query: str, room_eids: set[str] | None = None
                    ) -> tuple[list[dict[str, Any]], bool]:
    """Which CLIMATE units (only ``climate.*`` ones are ever passed) a query means: words beyond the climate nouns are scored
    against each unit's name; none: the only unit, the one in the speaker's room, or every unit as a question."""
    want = [t for t in _climate_tokens(query) if t not in _CLIMATE_WORDS and t not in _SWEEP_WORDS]
    plural = bool(set(_climate_tokens(query)) & (_CLIMATE_PLURAL | _SWEEP_WORDS))
    if not want:
        if plural or len(units) <= 1:
            return list(units), False
        in_room = _room_subset(units, room_eids)
        if len(in_room) == 1:
            return in_room, False
        return (in_room, True) if in_room else (list(units), True)
    scored = [(sum(1 for w in want if w in set(_climate_tokens(f"{d.get('name', '')} {d.get('entity_id', '')}"))), d)
              for d in units]
    best = max((n for n, _ in scored), default=0)
    if not best or best < len(want):
        # a word that is not in the unit's name ("fryer" in "the air fryer") means another device: never a partial match
        return [], False
    pool = [d for n, d in scored if n == best]
    return pool, len(pool) > 1


def _match_scene(scenes: list[dict[str, Any]], query: str) -> Optional[dict[str, Any]]:
    want = _tokens(query)
    if not want:
        return None
    best_scene, best_hits = None, 0
    for s in scenes:
        hay = f"{s.get('name', '')} {s.get('scene_id', '')}".lower()
        hits = sum(1 for tok in want if tok in hay)
        if hits > best_hits:
            best_scene, best_hits = s, hits
    return best_scene


# ── Card + result shaping ─────────────────────────────────────────────────────

def _device_query(device: dict[str, Any]) -> str:
    """The re-entrant resolver query a device tile taps to toggle. We append the
    EXACT HA entity id as an "@entity" marker so a tap controls precisely that
    device (never a fuzzy name match); the readable prefix is for the transcript."""
    verb = "turn off" if device.get("on") else "turn on"
    name = device.get("name", "device")
    ent = device.get("entity_id", "")
    return f"{verb} {name} @{ent}" if ent else f"{verb} the {name} {'light' if device.get('domain') == 'light' else 'switch'}"


def _scene_query(scene: dict[str, Any]) -> str:
    ent = scene.get("scene_id", "")
    name = scene.get("name", "scene")
    return f"activate {name} @{ent}" if ent else f"activate the {name} scene"


def _tile(d: dict[str, Any]) -> dict[str, Any]:
    tile = {
        "name": d.get("name"),
        "entity_id": d.get("entity_id"),
        "domain": d.get("domain"),
        "state": d.get("state"),
        "on": bool(d.get("on")),
        "available": bool(d.get("available")),
        "dimmable": bool(d.get("dimmable")),
        "brightness": d.get("brightness"),
        # Room caption on the tile itself (Apple-Home style) so a sparse home reads
        # as composed — tiles flow across the full width instead of a thin column.
        "room": _room_of(str(d.get("name") or "")) or "",
        "query": _device_query(d),
    }
    if d.get("domain") == "climate":
        # a climate device's numbers ride on its tile: what it is set to, and the room's reading (every other tile as before)
        tile["target"], tile["current"] = d.get("target"), d.get("current")
    return tile


def _home_card(
    devices: list[dict[str, Any]],
    scenes: list[dict[str, Any]],
    *,
    title: str = "Home",
    status: str = "Home",
    summary: str = "",
    climate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tiles = [_tile(d) for d in devices]
    # Room-grouped view (tiles carry their full contract, so the renderer can use
    # either `rooms` or the flat `devices` list). Grouping fills the stage even
    # when the home is sparse — a couple of tiles read as "Living Room" not "a gap".
    rooms = [
        {"name": g["name"], "devices": [_tile(d) for d in g["devices"]]}
        for g in _group_rooms(devices)
    ]
    scene_tiles = [
        {"name": s.get("name"), "scene_id": s.get("scene_id"), "query": _scene_query(s)}
        for s in scenes
    ]
    props: dict[str, Any] = {
        "title": title,
        "status": status,
        "summary": summary,
        "devices": tiles,
        "rooms": rooms,
        "scenes": scene_tiles,
        # Every home card offers a way to grow — the owner's #1 ask. The panel tile
        # re-enters the resolver with this query (tap + voice share one path).
        "add_query": "add a device",
        "device_count": len(tiles),
    }
    if climate:
        props["climate"] = climate
    return {"component": "smart_home", "props": props}


def _add_device_card() -> dict[str, Any]:
    """The '＋ Add a device' surface: a QR the owner scans with their phone to open
    Zoe's own branded setup guide. Home Assistant is headless and its MCP bridge
    exposes no config-flow/pairing endpoint, so Zoe can't silently finish pairing —
    the phone page walks the owner through it honestly (see routers/smart_home_setup)."""
    import smart_home_setup  # local import: keeps the bridge module import-light
    minted = smart_home_setup.mint()
    qr_path = smart_home_setup.qr_path(minted["token"])
    return {
        "component": "smart_home",
        "props": {
            "title": "Add a device",
            "status": "Setup",
            "mode": "setup",
            "summary": "Scan with your phone to add a light, plug, or speaker.",
            "qr_path": qr_path,
            "back_query": "smart home",
        },
    }


def _offline_card() -> dict[str, Any]:
    return {
        "component": "smart_home",
        "props": {
            "title": "Home",
            "status": "Offline",
            "summary": "I couldn't reach the home hub.",
            "devices": [],
            "scenes": [],
            "offline": True,
        },
    }


_STRICT_NOUNS = frozenset({"heater", "kettle", "aircon", "airconditioner", "conditioner", "diffuser", "humidifier",
                           "dehumidifier", "lantern"})


def _noun_stem(word: str) -> str:
    w = (word or "").lower()
    return w[:-1] if w.endswith("s") and len(w) > 3 and not w.endswith("ss") else w


def _not_a_device_command() -> dict[str, Any]:
    """The turn is not Zoe's: handled False, so the caller goes on exactly as for an unclassified utterance."""
    return {"handled": False, "intent": None, "spoken_summary": "", "cards": [], "actions": []}


def _result(spoken: str, card: dict[str, Any], action: str) -> dict[str, Any]:
    return {
        "handled": True,
        "intent": {"domain": "smart_home", "action": action},
        "spoken_summary": spoken,
        "cards": [card],
        "actions": [],
    }


def _summarize(devices: list[dict[str, Any]]) -> str:
    on = [d for d in devices if d.get("on")]
    if not devices:
        return "Your home is ready — add a device to get started."
    if not on:
        return "Everything is off."
    names = ", ".join(str(d.get("name")) for d in on[:3])
    return f"{len(on)} on: {names}." if len(on) > 1 else f"{names} is on."


def _which_one(targets: list[dict[str, Any]]) -> str:
    """The clarifying question for a tie: "Which one — A or B?" (never a bare list)."""
    names = [str(d.get("name") or d.get("entity_id")) for d in targets[:5]]
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return f"Which one — {joined}?"


# ── Climate settings (a temperature, a mode, a fan speed) ─────────────────────

#: the spoken climate settings -> the one field each carries to the bridge (the same names as the Home Assistant services)
CLIMATE_SETTINGS = {"set_temperature": "temperature", "set_hvac_mode": "hvac_mode", "set_fan_mode": "fan_mode",
                    "set_preset_mode": "preset_mode", "set_swing_mode": "swing_mode"}


def _say_degrees(value: float) -> str:
    """A temperature as Zoe says numbers elsewhere (``intent_router``'s weather ``_say_num``): "21", "21 point 5" (a bare
    decimal is read badly by the speech engine). No unit name: a unit may report none, and nothing is converted."""
    return str(int(value)) if float(value).is_integer() else f"{value:g}".replace(".", " point ")


#: every climate setting a sender may send -> its one field, and where the unit lists what that field may be
CLIMATE_SETTING_FIELDS = {**CLIMATE_SETTINGS, "set_swing_mode": "swing_mode", "set_preset_mode": "preset_mode"}
_OFFERED = {"set_hvac_mode": ("modes", "modes"), "set_fan_mode": ("fan_modes", "fan speeds"),
            "set_swing_mode": ("swing_modes", "swing settings"), "set_preset_mode": ("preset_modes", "presets")}


def snap_degrees(value: float, low: Optional[float], high: Optional[float], step: Optional[float]) -> float:
    """``value`` on the unit's own grid: THE ONE step rule for every climate sender (the spoken resolver, the brain's slots,
    which run the same resolver). The grid starts at the unit's MINIMUM (min 17, step 2: 17, 19, 21 ...; never 18 or 20), a
    half rounds up, and the result never leaves the range: above it, the highest grid value at or under the maximum (min 17,
    max 30, step 2: 29). No step (or none above zero): the value as it is, kept in the range. No minimum: the grid from 0."""
    step = _num(step) or 0.0
    low, high = _num(low), _num(high)
    out = float(value)
    if step > 0:
        base = low if low is not None else 0.0
        out = base + math.floor((out - base) / step + 0.5) * step
        if high is not None and out > high + 1e-9:
            out = base + math.floor((high - base) / step + 1e-9) * step
    if low is not None and out < low:
        out = low
    if high is not None and out > high and step <= 0:
        out = high
    return round(out, 4)


def _top_degrees(device: dict[str, Any]) -> Optional[float]:
    """The warmest value the unit can actually be SET to: its maximum, on its own grid (``snap_degrees``)."""
    high = _num(device.get("max"))
    return None if high is None else snap_degrees(high, device.get("min"), high, device.get("step"))


def _climate_value(device: dict[str, Any], action: str, intent: Any) -> tuple[Any, str]:
    raw = getattr(intent, "degrees", None) if action == "set_temperature" else getattr(intent, "setting", "")
    return checked_climate_setting(device, action, raw)


def checked_climate_setting(device: dict[str, Any], action: str, raw: Any) -> tuple[Any, str]:
    """``(value to send, "")`` or ``(None, why not)``, judged against what THIS unit says it takes (``_device_from_climate``).
    THE ONE CHECK for every sender of a climate setting (the spoken resolver, and the brain's slots through it): nothing is
    sent for a temperature outside the unit's range or a mode it does not list, and a temperature goes on the unit's own grid
    (``snap_degrees``). Zoe never leaves that to Home Assistant. (The spoken resolver clamps FIRST, ``_target_degrees``: "set it
    to 35" on a unit that tops out at 30 sets 30 and says "That's as warm as it goes"; this check then sees an in-range value.)"""
    name = device.get("name") or "that"
    if action == "set_temperature":
        degrees = _num(raw)
        if degrees is None:
            return None, "What temperature?"
        low, high = _num(device.get("min")), _num(device.get("max"))
        if (low is not None and degrees < low) or (high is not None and degrees > high):
            if low is not None and high is not None:
                return None, f"{name} goes from {_say_degrees(low)} to {_say_degrees(_top_degrees(device))} degrees."
            return None, f"{name} can't be set to {_say_degrees(degrees)} degrees."
        return snap_degrees(degrees, low, high, device.get("step")), ""
    key, what = _OFFERED[action]
    setting = raw.strip().lower() if isinstance(raw, str) else ""
    offered = [m for m in (device.get(key) or []) if isinstance(m, str)]
    if not offered:      # the unit lists none: what it takes is not known, so nothing is sent
        return None, f"I can't tell which {what} {name} has."
    exact = [m for m in offered if m.strip().lower() == setting]      # matched without case; sent as the UNIT spells it
    if not setting or not exact:
        return None, f"{name} has these {what}: {', '.join(m.replace('_', ' ').lower() for m in offered)}."
    return exact[0], ""


#: said when the house has no climate device at all
NO_CLIMATE = "I can't find a heater or air conditioner to adjust."
NO_CLIMATE_FOUND = "I can't find a heater or air conditioner."
#: "turn on the heating" / "the cooling" -> the hvac mode it asks for
_MODE_WORD = re.compile(r"\b(heating|cooling)\b")
_MODE_OF_WORD = {"heating": "heat", "cooling": "cool"}
#: modes in which a unit may hold no target temperature
_NO_TARGET_MODES = {"dry": "dry", "fan_only": "fan"}


#: the household's saved room names seen at the last room-table read (lower case): lets the classifier recognise "the studio"
#: as a room without a database read of its own; empty until the first read after a start (then such a turn goes to the brain)
_KNOWN_ROOMS: set = set()

#: said when a room was NAMED and the room table could not be read: nothing is sent (never a guess across rooms)
ROOMS_UNREADABLE = "I can't check which room each heater is in right now, so I haven't changed anything."


async def _rooms_of(entity_ids: set[str]) -> Optional[dict[str, str]]:
    """``{entity id: room name}`` from the household's own room table (``rooms`` / ``room_devices``, set on the panel or the
    phone), for these ids. None when the table could not be READ (kept apart from "no room assigned": a caller that was told a
    room asks or refuses rather than treating every unit as unplaced)."""
    if not entity_ids:
        return {}
    try:
        from database import get_db_ctx

        async with get_db_ctx() as db:
            cursor = await db.execute(
                "SELECT rd.entity_id, r.name FROM room_devices rd JOIN rooms r ON r.id = rd.room_id")
            rows = await cursor.fetchall()
        _KNOWN_ROOMS.clear()
        _KNOWN_ROOMS.update(str(r[1]).strip().lower() for r in rows if r[1])     # the household's own room names, for the classifier
        return {str(r[0]): str(r[1]) for r in rows if str(r[0]) in entity_ids and r[1]}
    except Exception:  # noqa: BLE001 - unreadable is NOT "no rooms": the caller decides
        logger.warning("smart_home: room table read failed")
        return None


def _unit_room(device: dict[str, Any], rooms: dict[str, str]) -> str:
    """The room a climate unit is in: the household's room table first, else a room word in its name ("Attic Air Con")."""
    return rooms.get(str(device.get("entity_id"))) or _room_of(str(device.get("name") or "")) or ""


def _climate_words(query: str) -> list[str]:
    return [t for t in _climate_tokens(query) if t not in _CLIMATE_WORDS and t not in _SWEEP_WORDS]


def _climate_targets(units: list[dict[str, Any]], query: str, action: str, room_eids: set[str] | None,
                     rooms: dict[str, str]) -> tuple[list[dict[str, Any]], bool]:
    """The unit(s) a climate command means. Words that name a ROOM pick the units in that room (the room table, or the room
    word in a unit's name); other words are matched as a device name; no words at all is the bare class command (the one unit,
    else the one in the speaker's room, else a question). The room table wins over a room word in a unit's NAME: a unit it places
    in another room is never the named room's. A named room that matches NO unit: the only unit in the house when
    nothing says where it is (no room in the table, no room word in its name: Home Assistant's own area is not in what the
    bridge returns), else every unit, as a question. Never a guess across rooms, never silent."""
    words = _climate_words(query)
    if words:
        in_room = [d for d in units if all(w in set(_climate_tokens(_unit_room(d, rooms))) for w in words)]
        if in_room:
            return in_room, len(in_room) > 1
    found = _climate_select(units, query, room_eids)
    said = " ".join(words)
    # the ROOM the words name, if any (a saved room's name first, else a room word): a matched unit known to be in a DIFFERENT
    # room is never this room's ("living room left air con" is not "Dining Room Air Con"; "Bedroom Air Conditioner" moved to the
    # study is not the bedroom's), while a unit in that same room, or with no known room, keeps its device-name match
    # ("bedroom left air con" still reaches "Bedroom Left Air Con")
    # the LONGEST saved room name the words contain as whole words ("guest bedroom" over "bedroom"), else a room word
    said_room = max((r for r in set(rooms.values()) if r and re.search(rf"(?<![a-z0-9]){re.escape(r.lower())}(?![a-z0-9])", said)),
                    key=len, default=None) or _room_of(said)
    if found[0] and said_room:
        kept = [d for d in found[0] if not _unit_room(d, rooms) or _unit_room(d, rooms).lower() == said_room.lower()]
        found = (kept, found[1] and len(kept) > 1)
    names_a_room = _is_only_a_room(said, rooms)        # "the kitchen" yes; "the kitchen freezer" no (another appliance)
    if words and not found[0] and names_a_room:
        # only a ROOM that matched no unit falls back (the one unplaced unit, or a question over all): words that name no
        # room and no unit ("the soup", "the freezer") are not a climate target at all
        if len(units) == 1 and not _unit_room(units[0], rooms):
            return units, False
        if len(units) > 1:
            return units, True
    return found


def _not_in_that_room(units: list[dict[str, Any]], words: list[str], rooms: dict[str, str]) -> str:
    """No unit in the room that was named: the ONLY unit, placed elsewhere, is offered by a question (nothing is sent);
    otherwise it is said plainly."""
    if not words:
        return NO_CLIMATE
    where = _unit_room(units[0], rooms) if len(units) == 1 else ""
    if where:
        return f"The only one I can find is in the {where.lower()}. Set that one?"
    return f"I can't find a heater or air conditioner in the {' '.join(words)}."


def _which_room(targets: list[dict[str, Any]], rooms: dict[str, str]) -> str:
    """ONE short question when several units could be meant: by room when each is in a different one, else by name."""
    where = [_unit_room(d, rooms) for d in targets]
    if all(where) and len(set(w.lower() for w in where)) == len(where):
        names = [f"the {w.lower()}" for w in where]
        return "Which room — " + (", ".join(names[:-1]) + " or " + names[-1]) + "?"
    return _which_one(targets)


def _target_degrees(device: dict[str, Any], intent: Any) -> tuple[Optional[float], str, str]:
    """``(degrees to ask for, why not, note)``: an absolute setting as said, or a CHANGE (``intent.delta``) from what THIS unit
    is set to now. Clamped to the unit's own range: the note says so ("that's as warm as it goes"). A unit already at its end
    is told, and nothing is sent. Nothing is converted: the number is in whatever unit Home Assistant reports for the unit."""
    name = device.get("name") or "that"
    delta = _num(getattr(intent, "delta", None))
    if delta is not None:
        base = _num(device.get("target"))
        if base is None:
            return None, f"I can't tell what {name} is set to right now, so I haven't changed it.", ""
        wanted = base + delta
        step = _num(device.get("step")) or 0.0
        if step > 0 and delta and snap_degrees(wanted, device.get("min"), device.get("max"), step) == base:
            # a change smaller than the unit's step would snap straight back to where it is ("a bit cooler" on a 2-degree grid):
            # one step in the asked direction instead, so a relative change always moves (the range check below still applies)
            wanted = base + (step if delta > 0 else -step)
    else:
        wanted = _num(getattr(intent, "degrees", None))
        if wanted is None:
            return None, "What temperature?", ""
    low, high = _num(device.get("min")), _top_degrees(device)       # the warmest it can be SET to, on its own grid
    if high is not None and wanted > high:
        if delta is not None and _num(device.get("target")) is not None and _num(device.get("target")) >= high:
            return None, f"{name} is already as warm as it goes, {_say_degrees(high)} degrees.", ""
        return high, "", "That's as warm as it goes. "
    if low is not None and wanted < low:
        if delta is not None and _num(device.get("target")) is not None and _num(device.get("target")) <= low:
            return None, f"{name} is already as cool as it goes, {_say_degrees(low)} degrees.", ""
        return low, "", "That's as cool as it goes. "
    return wanted, "", ""


async def _resolve_climate_setting(intent: Any, devices: list[dict[str, Any]], scenes: list[dict[str, Any]],
                                   room_eids: set[str] | None, *, refresh_climate: bool = True,
                                   bounded: bool = False) -> dict[str, Any]:
    """"Set the air con to 24" / "two degrees cooler" / "set the bedroom to 21" / "... to heat" / "... fan to low" / "turn on
    the heating": ONE climate device (``_climate_targets``: an exact id from a tap; a named room by the household's room table;
    else the light's own rule, ``_select_targets``: a named device wins, a bare command takes the only unit or the one in the
    speaker's room, a tie is ONE question). A thing merely NAMED like one (a plug) is never a climate device. The value is
    checked against what THAT unit takes (``checked_climate_setting``); a temperature is first clamped to the unit's range, and
    the reply says so. Sent through the one sender (``_ha_post`` -> ``home_control.send``), so the adults-only check and the
    kernel's door (the device's "who may use it" setting) decide before anything leaves.

    The room table is read (``_rooms_of``, one database read) ONLY when it can decide something: several units and a named
    room, or several units to ask about. One unit (even with a room named: it is that unit unless a room word in its own name
    says otherwise), a tap, or a bare command the speaker's room settles: no read."""
    action = getattr(intent, "action", "")
    entity_id = (getattr(intent, "entity_id", "") or "").strip()
    query = (getattr(intent, "query", "") or "").strip()
    turn_on_word = getattr(intent, "turn_on_word", "")

    def card(summary: str) -> dict[str, Any]:
        return _home_card(devices, scenes, status="Home", summary=summary)

    units = [d for d in devices if d.get("domain") == "climate"]
    if not units:
        return _result(NO_CLIMATE, card(NO_CLIMATE), action)
    rooms: dict[str, str] = {}
    words = _climate_words(query)
    if not entity_id and words:        # a room was named: the room table says where each unit is (one read, only now)
        read = await _rooms_of({str(d.get("entity_id")) for d in units})
        if read is None:               # a named room that cannot be checked: nothing is sent
            return _result(ROOMS_UNREADABLE, card("Rooms unavailable."), action)
        rooms = read
    if entity_id:
        targets, ambiguous = [d for d in units if d.get("entity_id") == entity_id], False
    else:
        targets, ambiguous = _climate_targets(units, query, action, room_eids, rooms)
    if len(targets) > 1:
        if not words:
            rooms = await _rooms_of({str(d.get("entity_id")) for d in targets}) or {}      # to ask by room (by name if unreadable)
        lead = ""
        if words and not any(all(w in set(_climate_tokens(_unit_room(d, rooms))) for w in words) for d in targets):
            lead = f"I can't find one in the {' '.join(words)}. "
        return _result(lead + _which_room(targets, rooms), card("Which one?"), action)
    if not targets and words and getattr(intent, "device_unverified", False) and not _is_only_a_room(" ".join(words), rooms):
        return _not_a_device_command()           # "set the freezer to 18", "make the soup warmer": not Zoe's climate, the brain's
    if not targets or ambiguous:
        return _result(_not_in_that_room(units, words, rooms), card("Pick a device."), action)
    device = targets[0]
    name = device.get("name") or "that"
    if not device.get("available"):
        # an idle unit can be ``unavailable`` on first contact: ONE re-read after a short wait; still away = said plainly, and
        # nothing is sent (the send would only time out)
        back = await _back_online([device], bounded)
        if not back:
            return _result((flag("ZOE_HOME_KEEP_TRYING") and await _keep_trying([device], intent, action)) or not_connected(name),
                           card(f"{name} isn't responding."), action)
        device = back[0]
    note = ""
    if action == "set_temperature":
        degrees, why_not, note = _target_degrees(device, intent)
        value, why = (None, why_not) if why_not else checked_climate_setting(device, action, degrees)
        why_not = why_not or why
    else:
        value, why_not = _climate_value(device, action, intent)
        if why_not and turn_on_word:
            why_not = f"{name} has no {turn_on_word} mode, so I haven't turned it on."
    if why_not:
        return _result(why_not, card(why_not), action)
    eid = str(device.get("entity_id"))
    payload = {"entity_id": eid, "action": action, "data": {CLIMATE_SETTINGS[action]: value}}
    import os_shadow

    if os_shadow.area_on("home"):
        payload["check_limits"] = True       # the bridge re-checks against the unit's state only with the home door on
    import home_opening

    if await home_opening.refused(eid, action, payload["data"], via="spoken"):      # said plainly; ``send`` would refuse it too
        return {"handled": True, "auth_required": True, "intent": {"domain": "smart_home", "action": action},
                "spoken_summary": home_opening.REFUSAL, "cards": [], "actions": []}
    timed_out: list = []
    _TIMED_OUT.set(timed_out)
    ok = _control_ok(await _ha_post(home_control.DEVICE, payload), eid)
    said = str(value).replace("_", " ").lower()       # the unit's own spelling is sent; Zoe says it in her own
    if action == "set_temperature":
        done = note + f"Set {name} to {_say_degrees(value)} degrees." + ("" if device.get("on") else " It's off at the moment.")
    elif turn_on_word:
        done = f"Turned {name} on, set to {said}."
    elif action == "set_hvac_mode":
        done = f"Set {name} to {said}."
    elif action == "set_fan_mode":
        done = f"Set the fan on {name} to {said}."
    elif action == "set_preset_mode":
        done = f"Set {name} to {said} mode."
    else:
        done = f"Set the swing on {name} to {said}."
    held_mode = _NO_TARGET_MODES.get(str(device.get("state") or ""))
    if ok:
        spoken = done
    elif timed_out:
        spoken = f"That's taking longer than usual, so I can't tell yet whether {name} changed."
    elif action == "set_temperature" and held_mode and device.get("target") is None:
        # in dry or fan mode a unit may hold no target and refuse one: said as that, not as "couldn't reach"
        spoken = f"{name} is in {held_mode} mode, so it didn't take a temperature. Set it to cool or heat first."
    else:
        spoken = f"I couldn't reach {name}."
    try:
        refreshed = await asyncio.wait_for(_listing(refresh_climate), _REFRESH_BUDGET_S) or devices
    except asyncio.TimeoutError:
        refreshed = devices
    out = _result(spoken, _home_card(refreshed, scenes, status="Home", summary=spoken), action)
    if ok:
        out["controlled_entities"] = [eid]
    return out


def _indoor_temperature(devices: list[dict[str, Any]], scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """"What's the temperature in the house?": each climate unit's own MEASURED temperature (``current``). A unit that measures
    none is said as what it is set to, and Zoe says she has no room reading: a set point is never given as the room's
    temperature. No climate unit = not Zoe's turn (the caller goes on as before). Nothing is sent."""
    units = [d for d in devices if d.get("domain") == "climate"]
    if not units:
        return _not_a_device_command()
    said: list[str] = []
    for d in units:
        name = d.get("name") or "The air conditioner"
        if not d.get("available"):
            said.append(f"{name} isn't connected right now, so I don't have a reading from it.")
        elif _num(d.get("current")) is not None:
            said.append(f"It's {_say_degrees(d['current'])} degrees inside, going by {name}." if len(units) == 1
                        else f"{name} reads {_say_degrees(d['current'])} degrees.")
        elif d.get("on") and _num(d.get("target")) is not None:
            said.append(f"{name} is set to {_say_degrees(d['target'])} degrees, but I don't have a reading of the room temperature.")
        else:
            said.append(f"{name} is {'on' if d.get('on') else 'off'}, and I don't have a reading of the room temperature.")
    spoken = " ".join(said)
    return _result(spoken, _home_card(devices, scenes, status="Home", summary=spoken), "indoor_temperature")


async def _climate_status(query: str, devices: list[dict[str, Any]], scenes: list[dict[str, Any]],
                          room_eids: set[str] | None) -> dict[str, Any]:
    """"Is the air con on?" / "what's the AC set to?": read from the unit's own state (the listing this turn already made),
    never guessed. The unit is found as a setting finds it (``_climate_targets``); several = ONE question. Nothing is sent."""
    def card(summary: str) -> dict[str, Any]:
        return _home_card(devices, scenes, status="Home", summary=summary)

    units = [d for d in devices if d.get("domain") == "climate"]
    if not units:
        return _result(NO_CLIMATE_FOUND, card(NO_CLIMATE_FOUND), "climate_status")
    words = _climate_words(query)
    rooms = (await _rooms_of({str(d.get("entity_id")) for d in units}) or {}) if words else {}
    targets, ambiguous = _climate_targets(units, query, "climate_status", room_eids, rooms)
    if len(targets) > 1:
        rooms = rooms or await _rooms_of({str(d.get("entity_id")) for d in targets}) or {}      # to ask by room
        return _result(_which_room(targets, rooms), card("Which one?"), "climate_status")
    if not targets or ambiguous:
        spoken = f"I can't find a heater or air conditioner in the {' '.join(words)}." if words else NO_CLIMATE_FOUND
        return _result(spoken, card("Pick a device."), "climate_status")
    d = targets[0]
    name = d.get("name") or "The air conditioner"
    if not d.get("available"):
        spoken = f"{name} has lost its connection, so I can't tell how it's set."
    elif not d.get("on"):
        spoken = f"{name} is off."
    else:
        mode = str(d.get("state") or "").replace("_", " ")
        spoken = f"{name} is on" + (f", in {mode} mode" if mode and mode != "on" else "")
        spoken += f", set to {_say_degrees(d['target'])} degrees." if _num(d.get("target")) is not None else "."
    if d.get("available") and _num(d.get("current")) is not None:
        spoken += f" It's {_say_degrees(d['current'])} degrees there now."
    return _result(spoken, card(spoken), "climate_status")


# ── Skybridge resolver ────────────────────────────────────────────────────────

def record_device_receipt(user_id: Any, result: Any, source: str = "smart_home") -> None:
    """A switch the resolver REALLY made (``controlled_entities``: the ids ``set_device`` confirmed) is the evidence the
    write-claim guard needs before a brain reply may say "I've turned the light on" (receipt kind ``device``). Nothing switched
    = no receipt. Never raises."""
    try:
        controlled = (result or {}).get("controlled_entities") if isinstance(result, dict) else None
        if not controlled:
            return
        import write_receipts
        from conversation_context import remember_device

        for eid in controlled:
            write_receipts.record(str(user_id or ""), "device", str(eid), source)
        # typed chat's "it" (#3035): the devices REALLY controlled for this person, in this conversation (no-op off that path)
        remember_device(user_id, controlled, ((result.get("intent") or {}).get("action") or ""))
    except Exception:  # noqa: BLE001 - bookkeeping never fails the switch that already happened
        return


def _listing(climate: bool):
    """``list_devices()`` exactly as before for every other command; ``list_devices(climate=True)`` for a climate one."""
    return list_devices(climate=True) if climate else list_devices()


#: a command to a device that reads ``unavailable`` waits this long, then reads it ONCE more (a unit's adapter that dropped off
#: the network is often back within seconds); still away = ``not_connected``, nothing sent
OFFLINE_REREAD_S = 3.0


def not_connected(name: str) -> str:
    """The one sentence for a command to a device that is not connected: plain, no guessed cause, and nothing claimed."""
    return f"{name} isn't connected right now, so I haven't changed anything."


async def _keep_trying(devices: list[dict[str, Any]], intent: Any, action: str, **how: Any) -> Optional[str]:
    """ZOE_HOME_KEEP_TRYING, read by each CALLER (off = that read, never this call): the command is kept for a few minutes
    (``home_keep_trying``) and this is what Zoe says; None = nothing was kept, the caller's own sentence stands."""
    import home_keep_trying

    return await home_keep_trying.offer(devices, intent, action, **how)


async def _back_online(targets: list[dict[str, Any]], bounded: bool = False) -> list[dict[str, Any]]:
    """ONE re-read of ``targets`` after ``OFFLINE_REREAD_S`` (``asyncio.sleep``: the event loop runs on meanwhile). Returns the
    ones available again, in their fresh state; [] when none is back or the read failed. On a BOUNDED turn (the voice path,
    ``resolve_smart_home_bounded``) there is no wait and no re-read at all: [] at once, so the caller says ``not_connected``
    straight away - main's timing, the better sentence, and nothing that can outrun the turn's budget."""
    if bounded:
        return []
    await asyncio.sleep(OFFLINE_REREAD_S)
    ids = [str(d.get("entity_id") or "") for d in targets]
    fresh = await _listing(any(i.startswith("climate.") for i in ids))
    by_id = {str(d.get("entity_id") or ""): d for d in fresh or []}
    return [by_id[i] for i in ids if i in by_id and by_id[i].get("available")]


def _wants_climate(intent: Any) -> bool:
    """Is this a CLIMATE-ONLY command, so the device listing reads the climate units from the start? A climate setting
    (temperature, mode, fan, preset, swing) or a tap / follow-up on a ``climate.*`` id: nothing else can be meant. An on / off
    is NOT decided here: it is resolved exactly as on main first, and the climate units are read only if that found nothing
    (``resolve_smart_home``)."""
    if getattr(intent, "action", "") in CLIMATE_SETTINGS or getattr(intent, "action", "") in ("climate_status", "indoor_temperature"):
        return True
    ids = [str(getattr(intent, "entity_id", "") or ""), *(str(i) for i in (getattr(intent, "entity_ids", ()) or ()))]
    return any(i.startswith("climate.") for i in ids)


async def _climate_devices() -> list[dict[str, Any]]:
    """The climate units alone (one bridge read): for an on / off that main's own resolution found NOTHING for, whose words
    carry a climate noun (``resolve_smart_home``)."""
    data = await _ha_get("/entities?domain=climate")
    rows = (data or {}).get("entities", []) if isinstance(data, dict) else []
    return [_device_from_climate(row) for row in rows if isinstance(row, dict)]


async def resolve_smart_home(
    intent: Any, room_eids: set[str] | None = None, *, bounded: bool = False, peek: bool = False, climate_only: bool = False
) -> dict[str, Any]:
    """The Skybridge smart_home domain resolver. `intent` has .action, .query,
    and (for brightness) .duration_seconds carrying the target percent.

    ``room_eids`` is the entity ids of the room the speaker is standing in, used
    only to break an otherwise-ambiguous bare singular ("the light") — see
    `_select_targets`. None/empty leaves every decision exactly as it was.

    ``peek`` / ``climate_only`` (an on / off only; ``resolves_to_climate``): the SAME selection as the command, to the point where
    its targets are final; there ``peek`` returns ``{"peek_climate": <the targets are one unambiguous set of climate units>}`` and
    sends nothing, and ``climate_only`` goes on only in that case (otherwise not Zoe's turn, ``_not_a_device_command``). Any
    earlier answer (a question, a refusal, a room that cannot be checked, nothing found) is returned as it is: for ``peek``,
    "not climate". The availability check after that point is the command's own (an offline unit is said, nothing sent).
    """
    action = getattr(intent, "action", "status")
    query = (getattr(intent, "query", "") or "").strip()
    entity_id = (getattr(intent, "entity_id", "") or "").strip()

    # An UNVERIFIED device ("turn the kettle on": a noun Zoe has no word for) is hers only if the house has a device by that name.
    unverified = bool(getattr(intent, "device_unverified", False))

    # Home control on a turn (2026-10-18): checked first, so the refusal is spoken (no read, no command, no setup QR).
    import panel_principal

    if unverified and _turn_refused(f"smart_home {action}"):
        return _not_a_device_command()    # a guess about a device is never answered with a refusal: the brain's own gate applies
    if _turn_refused(f"smart_home {action}"):
        return {
            "handled": True,
            "auth_required": True,
            "intent": {"domain": "smart_home", "action": action},
            "spoken_summary": panel_principal.HOME_CONTROL_REFUSAL,
            "cards": [],
            "actions": [],
        }

    # "turn the light" with no on / off: nothing to do yet, so ask (live 2026-10-29: it fell through to the brain twice).
    if action == "clarify_state":
        return _result("On or off?", {"component": "status", "props": {
            "title": "On or off?", "body": "Say turn on or turn off, and the device.", "status": "Needs context",
            "tone": "warn", "wide": True}}, action)

    # "Add a device" is answerable even if the hub is momentarily unreachable — it
    # just shows a QR for the owner's phone, so resolve it before the hub read.
    if action == "add_device":
        return _result(
            "Scan the code with your phone and I'll walk you through adding a device.",
            _add_device_card(), "add_device",
        )

    wants_climate = _wants_climate(intent)
    devices, scenes = await asyncio.gather(_listing(wants_climate), list_scenes())
    if devices is None:
        if unverified:
            return _not_a_device_command()
        return _result("I couldn't reach the home hub.", _offline_card(), action)
    # "set the temperature to 24" names no device: Zoe's only in a house that has a climate device to set.
    climate_guess = unverified and action in CLIMATE_SETTINGS
    if climate_guess and not any(d.get("domain") == "climate" for d in devices):
        # "set the temperature to 22" / "two degrees warmer": plainly about the temperature, so said plainly. "Make it warmer"
        # names nothing of the house (it could be a colour, a message): not Zoe's turn in a house with nothing to warm.
        if getattr(intent, "temp_named", False):
            return _result(NO_CLIMATE, _home_card(devices, scenes, status="Home", summary=NO_CLIMATE), action)
        return _not_a_device_command()
    if unverified and not climate_guess:
        # Only a device the house really has, matched on WHOLE words of its name: "turn the wash on" must not wake "Washer
        # lamp" by substring, and a thing that is no device ("the page") is not answered "I couldn't find it".
        want = _tokens(query)
        devices_by_word = [
            d for d in devices
            if want and all(w in set(_tokens(f"{d.get('name', '')} {d.get('entity_id', '')}")) for w in want)
        ]
        if not devices_by_word and not (action in ("turn_on", "turn_off") and _has_climate_noun(query)):
            return _not_a_device_command()      # (a climate noun: main found nothing; the climate units are tried below)

    if action == "activate_scene":
        # A scene chip tap carries the exact scene id — activate that one directly.
        if entity_id:
            scene = next((s for s in scenes if s.get("scene_id") == entity_id), None) or {
                "scene_id": entity_id, "name": entity_id.split(".", 1)[-1].replace("_", " ").title()}
        else:
            scene = _match_scene(scenes, query)
        if scene is None:
            names = ", ".join(str(s.get("name")) for s in scenes) or "none"
            return _result(
                f"I couldn't find a scene called “{query}”. You have: {names}.",
                _home_card(devices, scenes, status="Home", summary="Pick a scene."),
                "activate_scene",
            )
        import home_opening

        if await home_opening.refused(str(scene.get("scene_id")), "turn_on", via="spoken"):      # said plainly, nothing sent
            return {"handled": True, "auth_required": True, "intent": {"domain": "smart_home", "action": action},
                    "spoken_summary": home_opening.REFUSAL, "cards": [], "actions": []}
        scene_timed_out: list = []
        _TIMED_OUT.set(scene_timed_out)
        ok = await activate_scene(str(scene.get("scene_id")))
        name = scene.get("name") or "that scene"
        if ok:
            spoken = f"Activated {name}."
        elif scene_timed_out:
            spoken = f"That's taking longer than usual, so I can't tell yet whether {name} activated."
        else:
            spoken = f"I couldn't activate {name}."
        refreshed = await _listing(wants_climate) or devices
        return _result(spoken, _home_card(refreshed, scenes, status="Scene", summary=spoken), "activate_scene")

    if action in CLIMATE_SETTINGS:
        return await _resolve_climate_setting(intent, devices, scenes, room_eids, bounded=bounded)
    if action == "climate_status":
        return await _climate_status(query, devices, scenes, room_eids)
    if action == "indoor_temperature":
        return _indoor_temperature(devices, scenes)

    if action in ("turn_on", "turn_off", "set_brightness"):
        on = action != "turn_off"
        pct = int(getattr(intent, "duration_seconds", 0) or 0) or None
        # A TILE tap carries the exact HA entity id → control precisely that device,
        # never a fuzzy name match. Voice (no id) falls back to name selection.
        entity_ids = tuple(getattr(intent, "entity_ids", ()) or ())
        if entity_id:
            dev = next((d for d in devices if d.get("entity_id") == entity_id), None)
            if dev is None:
                return _result(
                    "That device isn't available right now.",
                    _home_card(devices, scenes, status="Home", summary="Device unavailable."),
                    action,
                )
            targets, ambiguous = [dev], False
        elif entity_ids:
            # a follow-up ("turn it back on"): exactly what the last command controlled, by id - never re-matched by name
            targets, ambiguous = [d for d in devices if d.get("entity_id") in entity_ids], False
            if not targets:
                return _result(
                    "That device isn't available right now.",
                    _home_card(devices, scenes, status="Home", summary="Device unavailable."),
                    action,
                )
        elif unverified:
            targets, ambiguous = devices_by_word, len(devices_by_word) > 1
        else:
            targets, ambiguous = _select_targets(devices, query, action, room_eids)
            # A PLURAL of a recently learned device class ("turn all heaters off") sweeps every device carrying that noun: the
            # generic target selection only knows the light / switch classes and would search for the literal plural.
            plural_need = {_noun_stem(w) for w in _tokens(query) if _noun_stem(w) in _STRICT_NOUNS and w != _noun_stem(w)}
            if plural_need:
                targets = [d for d in devices
                           if plural_need <= {_noun_stem(w) for w in _tokens(f"{d.get('name', '')} {d.get('entity_id', '')}")}]
                ambiguous = False
            # A device noun Zoe only recently learned (heater, kettle, aircon ...) must be MET by the target: "the bedroom heater" is
            # not satisfied by a room-only token match on "Bedroom Lamp" - that is the documented "couldn't find", not a lamp switched on.
            need = {_noun_stem(w) for w in _tokens(query) if _noun_stem(w) in _STRICT_NOUNS}
            if need and targets:
                targets = [d for d in targets
                           if need <= {_noun_stem(w) for w in _tokens(f"{d.get('name', '')} {d.get('entity_id', '')}")}]
                ambiguous = ambiguous and len(targets) > 1
        # The words name a climate unit and main's resolution found only that unit's own FEATURE switches (the integration names
        # them "<unit name> Economy mode", "<unit name> Powerful mode" ...): the unit is meant, not a feature ("turn on the air con"
        # asked "which one - ... Economy mode, ... Powerful mode ...?" on the panel, 2026-12-04). One climate read, only then;
        # a command that names a feature ("turn on the air con's economy mode") keeps main's switch.
        # ("the air" alone counts here: the guard is that EVERY match is a climate unit's own feature switch, never an air fryer)
        # The unit is already among the matches (a listing that carries climate units): it wins over its own feature switches.
        redirected = False           # the feature-switch redirect picked the unit (its ONE climate read is already spent)
        unit_hits = [d for d in targets if d.get("domain") == "climate"]
        if len(unit_hits) == 1 and len(targets) > 1 and action in ("turn_on", "turn_off") and not entity_id and not entity_ids:
            owner = _feature_owner(unit_hits, [d for d in targets if d.get("domain") != "climate"], query)
            if owner is not None and await _owner_in_named_room(owner, query):
                targets, ambiguous, redirected = [owner], False, True
        # The read happens ONLY for that shape: two or more matched switches whose names share a multi-word stem and nothing said
        # tells them apart (a single "Heating Pad" plug or "Cooling Rack" switch is main's, requests and reply).
        if (len(targets) > 1 and action in ("turn_on", "turn_off") and not entity_id and not entity_ids
                and (_has_climate_noun(query) or "air" in _tokens(query)) and all(d.get("domain") == "switch" for d in targets)
                and _shared_stem(targets, query)):
            units = await _climate_devices()
            owner = _feature_owner(units or [], targets, query)
            if owner is not None and await _owner_in_named_room(owner, query):
                # the unit joins THIS turn's devices; the after-send refresh stays main's listing (no second climate read: the
                # owner allowed ONE extra read for this path, 2026-12-05)
                devices = devices + list(units)
                targets, ambiguous, redirected = [owner], False, True
        # Main's own resolution found NOTHING and the words carry a climate noun: only now are the climate units read (one
        # bridge read). Anything main resolves (a switch called "Heating", a "Heating Pad" plug) is main's, requests and reply.
        if (not targets and not ambiguous and action in ("turn_on", "turn_off") and not entity_id and not entity_ids
                and _has_climate_noun(query)):
            units = await _climate_devices()
            if not units and unverified:
                return _not_a_device_command()
            if units:
                devices, wants_climate = devices + units, True
                rooms = await _rooms_of({str(d.get("entity_id")) for d in units}) if _climate_words(query) else {}
                if rooms is None:      # a named room that cannot be checked: nothing is sent
                    return _result(ROOMS_UNREADABLE, _home_card(devices, scenes, status="Home", summary="Rooms unavailable."), action)
                targets, ambiguous = _climate_targets(units, query, action, room_eids, rooms)
                if not targets and not ambiguous and _climate_words(query):
                    return _result(_not_in_that_room(units, _climate_words(query), rooms),
                                   _home_card(devices, scenes, status="Home", summary="Pick a device."), action)
                if ambiguous or len(targets) > 1:
                    if not rooms and len(targets) > 1:
                        rooms = await _rooms_of({str(d.get("entity_id")) for d in targets}) or {}
                    return _result(_which_room(targets, rooms),
                                   _home_card(devices, scenes, status="Home", summary="Which one?"), action)
        if peek or climate_only:
            # the device the words RESOLVE to decides, never the words (a switch named "Air Con" is a switch). This is the ONE
            # point where this resolver's own selection is final: every question, refusal, room that cannot be checked or "not in
            # that room" above has already returned (without ``peek_climate``, so the peek reads it as "not climate"), and an
            # ambiguous choice ("which one?") is not a target either.
            all_climate = bool(targets) and not ambiguous and all(d.get("domain") == "climate" for d in targets)
            if peek:
                return {"peek_climate": all_climate}
            if not all_climate:
                return _not_a_device_command()
        # "Turn on the heating" / "the cooling": a climate unit is asked for THAT mode (``set_hvac_mode`` turns it on in that
        # mode), never switched on in whatever mode it was last in. "The air con" alone keeps ``turn_on`` (the last mode).
        mode_word = _MODE_WORD.search(query or "") if action == "turn_on" and not entity_id and not entity_ids else None
        if mode_word and targets and all(d.get("domain") == "climate" for d in targets):
            ask = types.SimpleNamespace(action="set_hvac_mode", query=query, entity_id="", setting=_MODE_OF_WORD[mode_word.group(1)],
                                        turn_on_word=mode_word.group(1))
            return await _resolve_climate_setting(ask, devices, scenes, room_eids, refresh_climate=not redirected,
                                                  bounded=bounded)
        # A SPECIFIC command tied across several devices — ask rather than toggle
        # unintended ones. (Bare plural "the lights" sweeps and is not ambiguous.)
        if ambiguous:
            return _result(
                _which_one(targets),
                _home_card(devices, scenes, status="Home", summary="Which device?"),
                action,
            )
        if not targets:
            if query:
                spoken = f"I couldn't find “{query}” among your devices."
            else:
                spoken = "Which light or switch would you like me to control?"
            return _result(spoken, _home_card(devices, scenes, status="Home", summary="Pick a device."), action)
        # Never send control to an offline device — the bridge 200s regardless, so
        # we'd otherwise falsely report success on something that isn't there.
        live = [d for d in targets if d.get("available")]
        if not live and action in ("turn_on", "turn_off") and all(d.get("domain") == "climate" for d in targets):
            # a climate unit's adapter often drops off for a moment: ONE re-read after a short wait, and only what is back is sent.
            # ONLY an on / off, ONLY of climate units, and ONLY when EVERY target is offline: a dim, any other device, and a
            # partly offline group (its offline target is simply dropped, below) keep main's behaviour exactly
            live = await _back_online(targets, bounded)
            if not live:
                nm = targets[0].get("name") or "that device"
                return _result((flag("ZOE_HOME_KEEP_TRYING") and await _keep_trying(targets, intent, action)) or not_connected(nm),
                               _home_card(devices, scenes, status="Home", summary=f"{nm} is offline."), action)
        if not live:
            nm = targets[0].get("name") or "that device"
            return _result(
                (flag("ZOE_HOME_KEEP_TRYING") and await _keep_trying(targets, intent, action)) or f"{nm} looks offline right now.",
                _home_card(devices, scenes, status="Home", summary=f"{nm} is offline."),
                action,
            )
        wanted, targets = targets, live
        import home_opening

        import os_shadow

        asked_n = len(targets)
        # OFF over several devices with the home door on (owner 2026-12-05, "every device"): a device the adults-only check refuses
        # is left out and named, the rest go ahead; with the door off this is main's rule (any refusal refuses the command)
        skip_refused = (not on) and len(targets) > 1 and os_shadow.area_on("home")
        refused_off: list = []       # names left on because the speaker may not switch them off (a mixed "turn off", door on)
        kept: list = []
        for d in targets:      # a spoken on / off aimed at a lock or a cover: said plainly, and nothing is sent to any device
            if await home_opening.refused(str(d.get("entity_id")), "turn_on" if on else "turn_off", via="spoken"):
                if skip_refused:
                    refused_off.append(d.get("name") or str(d.get("entity_id")))
                    continue
                return {"handled": True, "auth_required": True, "intent": {"domain": "smart_home", "action": action},
                        "spoken_summary": home_opening.REFUSAL, "cards": [], "actions": []}
            kept.append(d)
        if refused_off:
            if not kept:
                return {"handled": True, "auth_required": True, "intent": {"domain": "smart_home", "action": action},
                        "spoken_summary": home_opening.REFUSAL, "cards": [], "actions": []}
            targets = kept
        ok_any = False
        controlled: list[str] = []
        timed_out: list = []
        _TIMED_OUT.set(timed_out)
        # Several devices with the Zoe OS home door on: every QUIET command (a light or a media player off) is sent FIRST, never
        # waiting on the kernel; then the kernel is asked about ALL the rest before the first of them is sent, so a refusal of one
        # (raised here) leaves none of the rest switched. One device, or the door off: the send asks for itself, as before.
        import os_shadow

        if not os_shadow.area_on("home"):
            # The home door is off: main's loop, exactly (each send asks for itself, which is a flag read when off).
            for d in targets:
                if await set_device(str(d.get("entity_id")), on, brightness_pct=pct if on else None):
                    ok_any = True
                    controlled.append(str(d.get("entity_id")))
        else:
            bodies = [{"entity_id": str(d.get("entity_id")), "action": "turn_on" if on else "turn_off"} for d in targets]
            asking = len(targets) > 1
            first = [n for n, body in enumerate(bodies) if await home_control.quiet(body)] if asking else []     # the QUIET ones
            rest = [n for n in range(len(targets)) if n not in first]
            done: set = set()

            async def _switch(n: int, **asked: Any) -> None:
                nonlocal ok_any
                if await set_device(bodies[n]["entity_id"], on, brightness_pct=pct if on else None, **asked):
                    ok_any = True
                    done.add(n)

            ahead: list = []
            try:
                for n in first:
                    await _switch(n)               # QUIET: this send is told, never asked
                if asking and rest and not on:
                    # OFF, several devices (owner 2026-12-05, "every device"): each is asked on its own; the ones the speaker may
                    # switch off go off, and only a device beyond them is refused (named in the reply). ON stays all-or-nothing.
                    import action_doors

                    first_refusal: Optional[BaseException] = None
                    for n in rest:
                        try:
                            ahead = await home_control.ask_all([bodies[n]], via="spoken")
                        except (action_doors.HomeRefused, home_opening.Refused) as exc:
                            refused_off.append(targets[n].get("name") or bodies[n]["entity_id"])
                            first_refusal = first_refusal or exc
                            ahead = []
                            continue
                        asked = {"asked": ahead[0]} if ahead else {}
                        if ahead:
                            ahead[0] = None
                        await _switch(n, **asked)
                    if first_refusal is not None and not done and not timed_out:
                        raise first_refusal        # nothing at all was theirs to switch off (and nothing is uncertain): the refusal
                else:
                    if asking and rest:
                        ahead = await home_control.ask_all([bodies[n] for n in rest], via="spoken")
                    for i, n in enumerate(rest):
                        asked = {"asked": ahead[i]} if ahead else {}
                        if ahead:
                            ahead[i] = None            # handed to its send: that send closes it
                        await _switch(n, **asked)
            finally:
                home_control.unsent(ahead)         # asked ahead and never sent (the turn was cancelled part-way)
            controlled.extend(bodies[n]["entity_id"] for n in sorted(done))      # in the targets' order, whatever went first
        try:
            refreshed = await asyncio.wait_for(_listing(wants_climate), _REFRESH_BUDGET_S) or devices
        except asyncio.TimeoutError:
            refreshed = devices
        label = "dimmed" if action == "set_brightness" else ("on" if on else "off")
        if ok_any and refused_off:       # a mixed OFF: what went off, and what was left on, by name
            spoken = (f"Turned {len(controlled)} of {asked_n} devices {label}. I can't switch off "
                      f"{_join_names(refused_off)} for you."
                      + (" Some of the others are taking longer than usual, so I can't confirm them yet." if timed_out else ""))
        elif len(targets) == 1:
            nm = targets[0].get("name") or "that"
            if ok_any:
                spoken = f"Turned {nm} {label}."
            elif timed_out:
                spoken = f"That's taking longer than usual, so I can't tell yet whether {nm} changed."
            else:
                spoken = f"I couldn't reach {nm}."
        else:
            if ok_any and timed_out:
                spoken = (f"Turned {len(controlled)} of {len(targets)} devices {label}; the rest are taking longer than usual, "
                          "so I can't confirm them.")
            elif ok_any:
                spoken = f"Turned {len(targets)} devices {label}."
            elif timed_out:
                spoken = "That's taking longer than usual, so I can't tell yet whether those changed."
            else:
                spoken = "I couldn't reach those devices."
        if flag("ZOE_HOME_KEEP_TRYING") and (kept := await _keep_trying(wanted, intent, action, acted=live)):
            # the reachable ones have acted; the others wait
            spoken = f"{spoken} {kept}"
        out = _result(spoken, _home_card(refreshed, scenes, status="Home", summary=spoken), action)
        if controlled:
            out["controlled_entities"] = controlled    # the ids the command really switched (a follow-up targets these)
        return out

    # status / "show me the lights" / "smart home"
    summary = _summarize(devices)
    climate = await get_climate()
    return _result(summary, _home_card(devices, scenes, status="Home", summary=summary, climate=climate), "status")


class HomeBudget:
    """ONE turn's home-hub budget (``turn_budget_s``), shared by the device check (``resolves_to_climate``) and the command
    (``resolve_smart_home_bounded``): what the check spends is gone, so the two together never wait on the hub longer than the
    one bound."""

    def __init__(self) -> None:
        self.left_s = turn_budget_s()


async def resolves_to_climate(action: str, query: str, room_eids: set[str] | None = None, *,
                              budget: "HomeBudget | None" = None) -> bool:
    """Would the on / off ``action`` of the device words ``query`` go to CLIMATE units only? The resolver's own choice of
    targets (``resolve_smart_home(peek=True)``: the same listing, matching and permission check as the command; nothing is
    sent), under the turn's budget. False when it would go to anything else, finds nothing, is refused, or cannot tell. Asked
    only for a sentence in ``skybridge_service.climate_switch``'s closed grammar.

    FAILS CLOSED on the caller: it answers only when THIS turn's entry point recorded a POSITIVE home-control verdict for the
    caller (``panel_principal.home_control_verdict() is True``: a member or the panel). No verdict recorded, or a refused one, is
    False at once, with no hub read: the new air-con forms and the exemption exist only for a caller already allowed to drive
    the house, on every entry point, and the check never reads the house for anyone else."""
    import panel_principal

    if panel_principal.home_control_verdict() is not True:
        return False
    # ONE check per sentence per turn (``panel_principal.turn_climate_check``): asked again in the same turn - the voice turn's
    # fall-through to the typed detector, a chat route's veto step - it answers what it answered, a timeout included ("not
    # climate"), and never reads the house or spends a fresh budget again. (Keyed on the words: a speaker-room input only narrows
    # the choice, so an answer made with it is never less climate than one made without it.)
    key = (action, query)
    earlier = panel_principal.turn_climate_check(key)
    if earlier is not None:
        return earlier
    intent = types.SimpleNamespace(action=action, query=query, entity_id="", entity_ids=(), device_unverified=False,
                                   duration_seconds=0)
    started = time.monotonic()
    climate = False
    try:
        out = await asyncio.wait_for(resolve_smart_home(intent, room_eids, peek=True),
                                     max(0.0, budget.left_s) if budget is not None else turn_budget_s())
        climate = bool((out or {}).get("peek_climate"))
    except Exception as exc:  # noqa: BLE001 - cannot tell = not climate: main's behaviour
        logger.debug("resolves_to_climate: %s", type(exc).__name__)
    finally:
        if budget is not None:
            budget.left_s -= time.monotonic() - started
    panel_principal.note_turn_climate_check(key, climate)
    return climate


def _slow_result(intent: Any) -> dict[str, Any]:
    """The answer when the turn's budget ran out: the command may or may not have landed (main's wording)."""
    action = getattr(intent, "action", "status")
    logger.warning("smart_home %s exceeded the %.1fs turn budget", action, turn_budget_s())
    return _result(
        "That's taking longer than usual, so I can't confirm it went through. Give it a moment and check.",
        {"component": "status", "props": {
            "title": "Taking a while", "body": "The home hub is slow to answer.", "status": "Slow",
            "tone": "warn", "wide": True}}, action)


async def resolve_smart_home_bounded(intent: Any, room_eids: set[str] | None = None, *, climate_only: bool = False,
                                     budget: "HomeBudget | None" = None) -> dict[str, Any]:
    """``resolve_smart_home`` under ONE whole-turn budget (ZOE_HA_TURN_BUDGET_S). On expiry the answer is honest: the
    command may or may not have landed, so it says so rather than "done" or "failed". ``budget``: the turn's shared budget
    when a device check already spent part of it (the command gets what is left; none left = the expiry answer, as on main)."""
    limit = budget.left_s if budget is not None else turn_budget_s()
    if limit <= 0:
        return _slow_result(intent)
    try:
        # bounded=True: an offline climate unit is answered at once, never retried inside the turn's budget (``_back_online``)
        return await asyncio.wait_for(resolve_smart_home(intent, room_eids, bounded=True, climate_only=climate_only), limit)
    except asyncio.TimeoutError:
        return _slow_result(intent)

