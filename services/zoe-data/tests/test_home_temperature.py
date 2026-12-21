"""Temperature by voice and by the brain's tool (owner 2026-12-01: "if someone wants to allow children and guests to adjust
the temperature they can. now get it working").

What must hold:
  * the deterministic parser: absolute ("set the bedroom to 21"), relative ("two degrees cooler", "turn the heating up"), mode,
    fan; never a weather question, a sensor read, a light, a timer, an alarm, the volume or "make the colours warmer";
  * the resolver: a change is from what the UNIT is set to now; a value is clamped to the unit's range and the reply says so;
    a named room is found through the household's room table; several units and no room is ONE question; no climate device
    is said plainly;
  * the brain's ``smart_home`` slots (``temperature`` / ``delta`` / ``mode`` / ``fan`` / ``room``) run the same resolver;
  * WHO: through the one sender (``home_control.send``) and the REAL Zoe OS kernel's home door, the device's "who may use it"
    setting decides: adults by default for the heating; an admin may open it to the household (children) or to everyone
    (guests and the bare panel too). The kernel is asked before anything is sent; a refusal sends nothing and says where the
    setting is changed; the kernel down follows the home door's rule.

Every entity id, room and person here is invented. Each security test names the control that was run against it.
"""
from __future__ import annotations

import asyncio
import json
import types

import pytest

import action_doors
import home_control
import home_devices
import home_opening
import kernel_door
import os_shadow
import smart_home_service
from skybridge_service import ClimateIntent, SkybridgeIntent, classify_skybridge_intent
from test_os_shadow_contract import DAEMON, _request, start, state, stop  # noqa: F401 - ``state`` is a fixture

pytestmark = pytest.mark.ci_safe

DEN, LOFT = "climate.demo_den_unit", "climate.demo_unit_b"
ADULT, KID, VISITOR = "member-tq-adult", "member-tq-kid", "member-tq-visit"


def _unit(eid, name, **over):
    base = {"entity_id": eid, "name": name, "domain": "climate", "state": "cool", "on": True, "available": True,
            "dimmable": False, "brightness": None, "target": 23.0, "current": 25.0, "min": 16.0, "max": 30.0, "step": 0.5,
            "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"], "fan_modes": ["low", "medium", "high", "auto"]}
    base.update(over)
    return base


def _lamp(eid, name):
    return {"entity_id": eid, "name": name, "domain": "light", "state": "on", "on": True, "available": True,
            "dimmable": True, "brightness": 200}


# ── 1. the parser ────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said, action, query, degrees, delta, loose", [
    ("set the bedroom to 21", "set_temperature", "bedroom", 21.0, None, True),
    ("set the lounge to 22 degrees", "set_temperature", "lounge", 22.0, None, True),
    ("make it 21 degrees in the bedroom", "set_temperature", "bedroom", 21.0, None, True),
    ("make the study 20 degrees", "set_temperature", "study", 20.0, None, True),
    ("set the air conditioner to 24", "set_temperature", "air conditioner", 24.0, None, False),
    ("set the heating to 22", "set_temperature", "heating", 22.0, None, False),
    ("set the bedroom heating to 20", "set_temperature", "bedroom heating", 20.0, None, False),
    ("a bit warmer", "set_temperature", "", None, 1.0, True),
    ("two degrees cooler", "set_temperature", "", None, -2.0, True),
    ("half a degree warmer please", "set_temperature", "", None, 0.5, True),
    ("make it a bit cooler in the bedroom", "set_temperature", "bedroom", None, -1.0, True),
    ("can you make it warmer", "set_temperature", "", None, 1.0, True),
    ("turn the heating up", "set_temperature", "heating", None, 1.0, False),
    ("turn the heating down", "set_temperature", "heating", None, -1.0, False),
    ("turn up the air con by 2 degrees", "set_temperature", "air con", None, 2.0, False),
    ("turn the temperature down a bit", "set_temperature", "", None, -1.0, True),
])
def test_what_the_parser_reads_as_a_temperature(said, action, query, degrees, delta, loose):
    """Control run: ``relative_dropped`` (``_classify_climate_change`` returning None) fails every relative row."""
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.query, i.degrees, i.delta, i.device_unverified) == (
        "smart_home", action, query, degrees, delta, loose), said


@pytest.mark.parametrize("said, action, setting", [
    ("set the aircon to cool", "set_hvac_mode", "cool"), ("set the heat pump to heat", "set_hvac_mode", "heat"),
    ("put the air conditioner on dry", "set_hvac_mode", "dry"), ("set the air con to fan", "set_hvac_mode", "fan_only"),
    ("set the air con to auto", "set_hvac_mode", "auto"), ("set the air con fan to high", "set_fan_mode", "high"),
])
def test_mode_and_fan(said, action, setting):
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.setting) == ("smart_home", action, setting), said


@pytest.mark.parametrize("said, action", [("turn the heating off", "turn_off"), ("turn on the heating", "turn_on")])
def test_the_heating_on_and_off_is_a_device_command(said, action):
    """Classified exactly as on main (an unverified device word); the resolver tries main's devices first, then climate."""
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.query) == ("smart_home", action, "heating"), said
    assert smart_home_service._climate_tokens("the heating") == ["aircon"]          # the heating is the climate class


@pytest.mark.parametrize("said", [
    "what's the temperature outside", "temperature tomorrow", "what is the temperature today",
    "what's the temperature in the lounge",          # a READ of a room's temperature: not a change (the read is not built)
    "is it warmer outside", "will it be cooler tomorrow",
    "set the lights to 50", "set the kitchen lights to 40", "set the timer to 5", "set the alarm to 7", "set the volume to 20",
    "set the brightness to 40", "set it to 22", "make it 22", "set the oven to 18", "make the colours warmer",
    "make the music louder", "turn the volume down", "i set the bedroom to 21 earlier", "don't make it warmer",
])
def test_these_never_change_a_temperature(said):
    """Weather questions keep the weather; a sensor read is not a change; every other "set X to N" keeps its own rule.
    Control run: ``room_words_unchecked`` (``_NOT_A_ROOM`` not consulted) makes "set the alarm to 7" a temperature."""
    i = classify_skybridge_intent(said, None)
    assert i is None or i.action != "set_temperature", (said, i)
    if said.startswith(("what", "temperature", "is it", "will it")):
        assert i is None or i.domain == "weather", (said, i)


# ── 2. the resolver ──────────────────────────────────────────────────────────────────────────────────────────────────────────
class _House:
    """The reads of a settings turn, faked; the one SEND is faked too (``_ha_post``) for the resolver's own tests."""

    def __init__(self, monkeypatch, devices, rooms=None, answer="ok"):
        self.sent: list = []
        self.room_reads = 0
        self.listings: list = []

        async def list_devices(climate=False):        # as the real one: climate units only when a climate command asks
            self.listings.append(climate)
            return [dict(d) for d in devices if climate or d.get("domain") != "climate"]

        async def list_scenes():
            return []

        async def climate_devices():                    # the one climate read an on / off may make (``_climate_on_off``)
            self.listings.append("climate-only")
            return [dict(d) for d in devices if d.get("domain") == "climate"]

        async def rooms_of(ids):
            self.room_reads += 1
            return {k: v for k, v in (rooms or {}).items() if k in ids}

        async def post(path, payload, **asked):
            self.sent.append(payload)
            return {"message": "Successfully executed"} if answer == "ok" else None

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)
        monkeypatch.setattr(smart_home_service, "_ha_post", post)
        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
        monkeypatch.setattr(smart_home_service, "_turn_refused", lambda what: False)

    @property
    def read_climate(self) -> bool:
        return any(c is True or c == "climate-only" for c in self.listings)


def _say(text, room_eids=None):
    i = classify_skybridge_intent(text, None)
    assert i is not None, text
    return asyncio.run(smart_home_service.resolve_smart_home(i, room_eids))


#: two units whose NAMES say nothing of where they are: only the room table does
TWO = [_unit(DEN, "Den Unit", target=22.0), _unit(LOFT, "Unit B", target=24.0), _lamp("light.demo_den_lamp", "Den Lamp")]
ROOMS = {DEN: "Den", LOFT: "Loft"}


def test_a_named_room_is_found_through_the_room_table(monkeypatch):
    """The household's room table says which unit is in which room (stage 1's set-up). Control run: ``room_table_unread``
    (``_rooms_of`` answering {}) asks which one instead."""
    h = _House(monkeypatch, TWO, ROOMS)
    out = _say("set the loft to 21")
    assert h.sent == [{"entity_id": LOFT, "action": "set_temperature", "data": {"temperature": 21.0}}]
    assert out["spoken_summary"] == "Set Unit B to 21 degrees."


def test_several_units_and_no_room_is_one_question_and_nothing_is_sent(monkeypatch):
    h = _House(monkeypatch, TWO, ROOMS)
    out = _say("set the temperature to 21")
    assert h.sent == [] and out["spoken_summary"] == "Which room — the den or the loft?"


def test_one_unit_and_no_room_is_that_unit(monkeypatch):
    h = _House(monkeypatch, [TWO[0], TWO[2]], ROOMS)
    _say("a bit warmer")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 23.0}}]


def test_the_speakers_room_breaks_the_tie(monkeypatch):
    h = _House(monkeypatch, TWO, ROOMS)
    _say("turn the air con down by two degrees", {LOFT})
    assert h.sent == [{"entity_id": LOFT, "action": "set_temperature", "data": {"temperature": 22.0}}]


def test_a_room_with_no_unit_is_said_plainly(monkeypatch):
    h = _House(monkeypatch, TWO, ROOMS)
    out = _say("set the bedroom to 21 degrees")
    assert h.sent == [] and out["spoken_summary"] == "I can't find one in the bedroom. Which room — the den or the loft?"


@pytest.mark.parametrize("said, sent", [("a bit warmer", 23.0), ("two degrees cooler", 20.0), ("turn the heating up", 23.0),
                                        ("half a degree cooler", 21.5), ("turn down the air con by 3 degrees", 19.0)])
def test_a_change_is_from_what_the_unit_is_set_to_now(monkeypatch, said, sent):
    h = _House(monkeypatch, [TWO[0]], ROOMS)
    out = _say(said)
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": sent}}]
    assert out["spoken_summary"] == f"Set Den Unit to {smart_home_service._say_degrees(sent)} degrees."


def test_a_change_with_no_current_target_is_said_and_never_sent(monkeypatch):
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", target=None)], ROOMS)
    out = _say("a bit warmer")
    assert h.sent == [] and out["spoken_summary"] == "I can't tell what Den Unit is set to right now, so I haven't changed it."


@pytest.mark.parametrize("said, target, sent, spoken", [
    ("set the den to 35", 22.0, 30.0, "That's as warm as it goes. Set Den Unit to 30 degrees."),
    ("set the den to 10 degrees", 22.0, 16.0, "That's as cool as it goes. Set Den Unit to 16 degrees."),
    ("five degrees warmer", 28.0, 30.0, "That's as warm as it goes. Set Den Unit to 30 degrees."),
    ("a bit warmer", 30.0, None, "Den Unit is already as warm as it goes, 30 degrees."),
    ("a bit cooler", 16.0, None, "Den Unit is already as cool as it goes, 16 degrees."),
])
def test_clamped_to_the_units_own_range_and_said(monkeypatch, said, target, sent, spoken):
    """Clamp to the unit's reported min / max and say so; at the end already: said, nothing sent. Units: the number is the
    one Home Assistant reports for the unit (min, max, target), never converted. Control run: ``no_clamp``."""
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", target=target)], ROOMS)
    out = _say(said)
    assert h.sent == ([] if sent is None else [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": sent}}])
    assert out["spoken_summary"] == spoken


def test_no_climate_device_is_said_plainly_and_a_vague_warmer_is_not_zoes(monkeypatch):
    h = _House(monkeypatch, [TWO[2]])
    for said in ("set the temperature to 22", "two degrees cooler", "set the air con to 22", "turn the heating up"):
        out = _say(said)
        assert out["handled"] and out["spoken_summary"] == "I can't find a heater or air conditioner to adjust.", said
    assert _say("make it warmer")["handled"] is False         # could be a colour or a message: the turn goes on untouched
    assert h.sent == []


@pytest.mark.parametrize("said, data", [("set the den air con to heat", {"hvac_mode": "heat"}),
                                        ("set the den air con fan to high", {"fan_mode": "high"}),
                                        ("set the den air con to 21.5", {"temperature": 21.5})])
def test_the_bridge_payload_for_each_act(monkeypatch, said, data):
    """The bridge's ``/devices/control`` body: the unit's entity id, the Home Assistant service, and its ONE field."""
    h = _House(monkeypatch, TWO, ROOMS)
    _say(said)
    action = {"hvac_mode": "set_hvac_mode", "fan_mode": "set_fan_mode", "temperature": "set_temperature"}[next(iter(data))]
    assert h.sent == [{"entity_id": DEN, "action": action, "data": data}]


# ── 3. the brain's tool: smart_home slots on intent-dispatch ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("slots, sent", [
    ({"temperature": 21, "room": "loft"}, [{"entity_id": LOFT, "action": "set_temperature", "data": {"temperature": 21.0}}]),
    ({"delta": -2, "room": "den"}, [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 20.0}}]),
    ({"mode": "fan", "room": "den"}, [{"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": "fan_only"}}]),
    ({"mode": "cool", "temperature": 22, "room": "den"}, [{"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": "cool"}},
                                                          {"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 22.0}}]),
    ({"fan": "low", "room": "loft"}, [{"entity_id": LOFT, "action": "set_fan_mode", "data": {"fan_mode": "low"}}]),
    ({"temperature": 22}, []),                                                  # two units, no room: a question, nothing sent
    ({"temperature": "warm", "room": "den"}, []),                               # not a number: asked, never guessed
])
def test_the_brains_slots_run_the_same_resolver(monkeypatch, slots, sent):
    """``POST /api/system/intent-dispatch`` with ``smart_home`` -> ``intent_router.execute_intent`` -> the climate resolver.
    Control run: ``slots_ignored`` (``_execute_smart_home_intent`` not looking at the climate slots) turns the lights off."""
    import intent_router

    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    asked = [{"cool": "put it on cool", "fan": "put it on fan only"}[slots["mode"]]] if slots.get("mode") else []
    asked += ["set its fan to low"] if slots.get("fan") else []
    write_intent_gate.note_turn("member-x", " and ".join(asked) or "set it please")      # the person asked for these slots
    h = _House(monkeypatch, TWO, ROOMS)
    reply = asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", **slots}), "member-x"))
    assert h.sent == sent, reply
    if not sent:
        assert reply in ("Which room — the den or the loft?", "What temperature?"), reply


def _temp(v):
    return {"entity_id": DEN, "action": "set_temperature", "data": {"temperature": v}}


def _mode(v):
    return {"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": v}}


_FAN_LOW = {"entity_id": DEN, "action": "set_fan_mode", "data": {"fan_mode": "low"}}
SAME = "same"        # the unit's power state after the call is whatever it was before

# (the person's words, the model's slots, the commands that may be sent, the unit's power state afterwards). Each runs against
# a unit that is ON and one that is OFF.
_POWER_CASES = [
    # a set point; the model added a slot the person never asked for: only the temperature goes, power untouched
    ("set the den to 22 degrees", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("set the temperature on the den unit to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),   # "on the den unit"
    ("set the den aircon to 22 but don't turn it on", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("do not, under any circumstances, turn it on; set it to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("it's cold; set the temperature to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),      # a word, not an ask
    ("the fan is noisy; set the temperature to 22", {"fan": "low", "temperature": 22}, [_temp(22.0)], SAME),
    ("make the den two degrees warmer", {"mode": "heat", "delta": 2}, [_temp(24.0)], SAME),                    # relative change
    ("set the den to 22", {"mode": "off", "temperature": 22}, [_temp(22.0)], SAME),                            # injected off
    ("set the den to 22", {"mode": "fan", "temperature": 22}, [_temp(22.0)], SAME),                            # injected fan mode
    ("set the den to 22", {"fan": "low", "temperature": 22}, [_temp(22.0)], SAME),                             # injected fan speed
    ("set the den to 22", {"mode": "cool"}, [], SAME),                                                         # mode-only tool output
    (None, {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),                                          # no noted turn
    (None, {"mode": "cool"}, [], SAME),
    ("don't cool it, put the den on heat at 22", {"mode": "heat", "temperature": 22}, [_temp(22.0)], SAME),    # any negation: nothing backed
    ("don't cool it, put the den on heat at 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("put the den on heat at 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),                   # asked heat, model said cool
    ("turn on the lights and set the den aircon to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),   # another device's "on"
    ("put the den aircon fan on low and set it to 22", {"fan": "high", "temperature": 22}, [_temp(22.0)], SAME),      # asked low, model said high
    # the person asked for it: sent, mode first
    ("put the den aircon on cool at 22", {"mode": "cool", "temperature": 22}, [_mode("cool"), _temp(22.0)], True),
    ("turn the den aircon on and set it to 22", {"mode": "cool", "temperature": 22}, [_mode("cool"), _temp(22.0)], True),
    ("switch on the den aircon", {"mode": "cool"}, [_mode("cool")], True),
    ("turn the den aircon off", {"mode": "off"}, [_mode("off")], False),
    ("put the den aircon fan on low and set it to 22", {"fan": "low", "temperature": 22}, [_FAN_LOW, _temp(22.0)], SAME),
    ("put the den aircon on fan only please", {"mode": "fan"}, [_mode("fan_only")], True),
    # a description is not a command; "no" is a negation
    ("the den aircon is in cool mode; set it to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("the high fan is noisy; set the den to 22", {"fan": "high", "temperature": 22}, [_temp(22.0)], SAME),
    ("no, turn it on; set the den to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    # an ask about another device, or about no device in particular, is not about the unit
    ("set the lights to cool and set the den aircon to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("put the den on cool at 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),          # "the den" is a room, not the unit
    ("put the fan on low and set the den to 22", {"fan": "low", "temperature": 22}, [_temp(22.0)], SAME),   # which fan?
    ("I cannot have it on, set the den to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
    ("we won't need it on; set the den to 22", {"mode": "cool", "temperature": 22}, [_temp(22.0)], SAME),
]


def _stateful(h, unit):
    """Make the fake house's one unit change with what is sent to it, so its final power state is OBSERVED, not derived."""
    async def post(path, payload, **asked):
        h.sent.append(payload)
        if payload.get("entity_id") == unit["entity_id"] and payload.get("action") == "set_hvac_mode":
            unit["state"] = payload["data"]["hvac_mode"]
            unit["on"] = unit["state"] != "off"
        return {"message": "Successfully executed"}
    return post


def _run_slots(monkeypatch, noted, slots, was_on, *, target=22.0):
    import intent_router
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    for said in noted:
        write_intent_gate.note_turn("member-x", said)
    unit = _unit(DEN, "Den Unit", target=target, on=was_on, state="cool" if was_on else "off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))

    async def list_devices(climate=False):                  # the SAME dict each read, so a sent mode shows in the next read
        return [unit]
    monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
    reply = asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", **slots}),
                                                     "member-x"))
    write_intent_gate.reset_state()
    return h, unit, reply


@pytest.mark.parametrize("was_on", [True, False], ids=["unit_on", "unit_off"])
@pytest.mark.parametrize("said, slots, sent, final", _POWER_CASES)
def test_only_the_persons_own_words_change_the_power_state(monkeypatch, said, slots, sent, final, was_on):
    """Live 2026-12-06: "set the temperature to 23" reached the dispatch as ``{mode: cool, temperature: 23}`` (the model added
    the mode), the mode went first and the unit, which was off, started running. Rule: a mode or fan command is sent only when
    the person's own noted words ask for it; with no words noted, none is inferred from the model's slots. The exact commands
    and the fake unit's OBSERVED power state are asserted, for a unit that is on and one that is off.
    Controls: ``climate_ask.backs_mode`` returning True always -> every unasked case sends a mode and the off unit ends on;
    the negation rule removed -> "but don't turn it on" sends cool."""
    import intent_router

    h, unit, reply = _run_slots(monkeypatch, [] if said is None else [said], slots, was_on)
    assert h.sent == sent, reply
    assert unit["on"] is (was_on if final == SAME else final), (said, slots, unit["state"])
    if not sent:
        assert reply == intent_router.CLIMATE_NOT_ASKED


def test_two_overlapping_turns_by_one_member_must_both_ask(monkeypatch):
    """A tool call carries no turn id. Every turn noted inside the window must back the command: "set it to 22" overlapped by
    "turn the den aircon on" (another turn's words) does not turn the first turn's set point into a mode command.
    Control: reading only the newest noted turn -> the mode is sent and the off unit ends on."""
    h, unit, _ = _run_slots(monkeypatch, ["set the den to 22", "turn the den aircon on"], {"mode": "cool", "temperature": 22}, False,
                            target=23.0)
    assert h.sent == [_temp(22.0)] and unit["on"] is False
    h, unit, _ = _run_slots(monkeypatch, ["put the den aircon on cool", "yes turn it on and make it 22"],
                            {"mode": "cool", "temperature": 22}, False, target=23.0)
    assert h.sent == [_mode("cool"), _temp(22.0)] and unit["on"] is True


def test_an_old_turn_never_backs_a_later_tool_call(monkeypatch):
    """Review: the newest noted turn was honoured for five minutes. A turn older than the window backs nothing: an old "turn it
    on" does not start the unit when a later tool call arrives with a mode slot."""
    import intent_router
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    clock = [1000.0]
    monkeypatch.setattr(write_intent_gate.time, "monotonic", lambda: clock[0])
    write_intent_gate.note_turn("member-x", "turn the den aircon on")
    assert write_intent_gate.climate_asks("member-x") == [frozenset({"power_on"})]
    clock[0] += write_intent_gate.CLIMATE_WINDOW_S + 1
    assert write_intent_gate.climate_asks("member-x") == []
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                 "temperature": 22}), "member-x"))
    write_intent_gate.reset_state()
    assert h.sent == [_temp(22.0)] and unit["on"] is False


def test_more_turns_than_are_kept_backs_nothing(monkeypatch):
    """Review: a cap on kept turns could drop a conflicting turn that is still inside the window. When a turn inside the window
    is dropped, the reader is told the set is incomplete (None) and nothing is backed until the window has passed."""
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    clock = [5000.0]
    monkeypatch.setattr(write_intent_gate.time, "monotonic", lambda: clock[0])
    write_intent_gate.note_turn("member-x", "set the den to 22")                       # the pending turn: asked for no mode
    for _ in range(write_intent_gate._CLIMATE_KEPT):
        clock[0] += 0.5
        write_intent_gate.note_turn("member-x", "put the den aircon on cool")
    assert write_intent_gate.climate_asks("member-x") is None
    h, unit, _ = None, None, None
    import intent_router
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                 "temperature": 22}), "member-x"))
    assert h.sent == [_temp(22.0)] and unit["on"] is False
    clock[0] += write_intent_gate.CLIMATE_WINDOW_S + 1
    assert write_intent_gate.climate_asks("member-x") == []
    write_intent_gate.reset_state()


def test_a_member_evicted_at_the_cap_leaves_every_window_incomplete(monkeypatch):
    """Review: at the member cap a whole member's turns were evicted with no mark, so their earlier "set it to 22" could be
    lost and a later "turn it on" back a mode for the pending call. An eviction marks every member's set incomplete until the
    window has passed: nothing is backed meanwhile."""
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    monkeypatch.setattr(write_intent_gate, "_MAX", 3)
    clock = [9000.0]
    monkeypatch.setattr(write_intent_gate.time, "monotonic", lambda: clock[0])
    write_intent_gate.note_turn("member-x", "set the den to 22")
    for i in range(3):
        write_intent_gate.note_turn(f"member-other-{i}", "hello")              # pushes member-x out at the cap
    write_intent_gate.note_turn("member-x", "turn the den aircon on")
    assert write_intent_gate.climate_asks("member-x") is None
    clock[0] += write_intent_gate.CLIMATE_WINDOW_S + 1
    write_intent_gate.note_turn("member-x", "turn the den aircon on")
    assert write_intent_gate.climate_asks("member-x") == [frozenset({"power_on"})]
    write_intent_gate.reset_state()


def test_the_turn_store_keeps_tokens_never_the_words(monkeypatch):
    """Review: the first version kept each member's last messages in the process, where a forget could not reach them. Only the
    ask tokens are kept: nothing of what was said is in the store."""
    import climate_ask
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    write_intent_gate.note_turn("member-x", "my door code is 4417, put the den aircon on cool at 22")
    kept, _overflow = write_intent_gate._climate["member-x"]
    assert [a for a, _at in kept] == [frozenset({"cool"})]
    assert all(tok in climate_ask.TOKENS for a, _at in kept for tok in a)
    assert "4417" not in repr(write_intent_gate._climate)
    write_intent_gate.reset_state()


def test_with_turns_not_noted_the_slots_run_as_on_main(monkeypatch):
    """Review: with ZOE_WRITE_INTENT_GATE off no turn is noted, and the filter then dropped even an explicit "turn it on".
    When turns are not being noted there is nothing to check against: the slots run exactly as on main (mode, then the
    temperature). Control: ``_climate_turns`` returning [] with the gate off -> only the temperature is sent."""
    import intent_router
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "off")
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                 "temperature": 22}), "member-x"))
    assert h.sent == [_mode("cool"), _temp(22.0)] and unit["on"] is True


def test_shadow_mode_observes_and_sends_as_main(monkeypatch, caplog):
    """Review: ZOE_WRITE_INTENT_GATE=shadow enforced the filter. Shadow observes only: what would be dropped is worked out and
    logged, and the slots are sent exactly as on main."""
    import logging

    import intent_router
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "shadow")
    write_intent_gate.note_turn("member-x", "set the den to 22")
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    with caplog.at_level(logging.INFO):
        asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                     "temperature": 22}), "member-x"))
    write_intent_gate.reset_state()
    assert h.sent == [_mode("cool"), _temp(22.0)] and unit["on"] is True
    assert "CLIMATE_SLOT_WOULD_DROP slot=mode reason=not_asked" in caplog.text and "CLIMATE_SLOT_DROPPED" not in caplog.text


def test_an_answered_turn_does_not_veto_the_next_request(monkeypatch):
    """Review: any completed, unrelated turn in the window vetoed the next explicit ask ("what time is it" answered, then "put
    the den aircon on cool at 22" sent only the temperature and an off unit stayed off; main turns it on). When a turn's reply
    replies and it was the member's last open turn, the window is cleared. While another turn is still in flight nothing is
    removed, because a reply does not say which turn it ends.
    Controls: the clear removed from ``note_reply`` -> the first case sends only the temperature; clearing on EVERY reply ->
    the last case (a pending set-point turn, then "turn it on" from a third turn) sends the mode."""
    import intent_router
    import write_intent_gate

    write_intent_gate.reset_state()
    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    write_intent_gate.note_turn("member-x", "what time is it")
    write_intent_gate.note_reply("member-x", "It's a quarter past four.")              # that turn is over
    write_intent_gate.note_turn("member-x", "put the den aircon on cool at 22")
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                 "temperature": 22}), "member-x"))
    assert h.sent == [_mode("cool"), _temp(22.0)] and unit["on"] is True
    # two turns truly in flight, one replies: NOTHING is removed, so the pending set-point turn still has to back the command
    for first, second, sent, on in [
        ("set the den to 22", "turn the den aircon on", [_temp(22.0)], False),               # the pending turn asked for no mode
        # the other open turn is about something else: it can produce no climate call, so it has no say (2026-12-07)
        ("put the den aircon on cool at 22", "what time is it", [_mode("cool"), _temp(22.0)], True),
        ("put the den aircon on cool at 22", "make it a bit warmer", [_temp(22.0)], False),  # the other open turn IS about the climate and asked for no mode
        ("put the den aircon on cool at 22", "yes turn it on", [_mode("cool"), _temp(22.0)], True),   # both asked
    ]:
        write_intent_gate.reset_state()
        write_intent_gate.note_turn("member-x", first)
        write_intent_gate.note_turn("member-x", second)
        write_intent_gate.note_reply("member-x", "Done.")                              # ONE of the two has replied
        assert len(write_intent_gate.climate_asks("member-x")) == 2, "a reply while another turn is in flight removes nothing"
        unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
        h = _House(monkeypatch, [unit], ROOMS)
        monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
        asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                     "temperature": 22}), "member-x"))
        assert h.sent == sent and unit["on"] is on, (first, second)
        write_intent_gate.note_reply("member-x", "Done.")                              # the last open turn replies
        assert write_intent_gate.climate_asks("member-x") == []
    # the reviewer's hole: a pending set-point turn, another turn replies, then a THIRD turn says "turn it on" - the first
    # turn's call must not be backed by the third alone
    write_intent_gate.reset_state()
    write_intent_gate.note_turn("member-x", "set the den to 22")
    write_intent_gate.note_turn("member-x", "what time is it")
    write_intent_gate.note_reply("member-x", "It's a quarter past four.")
    write_intent_gate.note_turn("member-x", "turn the den aircon on")
    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", "mode": "cool",
                                                                                 "temperature": 22}), "member-x"))
    write_intent_gate.reset_state()
    assert h.sent == [_temp(22.0)] and unit["on"] is False


@pytest.mark.parametrize("said, want", [
    # about the climate, asks for no command: the marker alone (it vetoes)
    ("set it to 22", {"about"}), ("make it warmer", {"about"}), ("turn the heating up", {"about"}), ("set the den to 22", {"about"}),
    ("turn it on at the weekend", {"about"}), ("do not, under any circumstances, turn it on; set it to 22", {"about"}),
    ("no, turn it on", {"about"}), ("the fan is noisy", {"about"}),
    # about something else: nothing at all (no say)
    ("what time is it", set()), ("play some jazz", set()), ("add milk to my list", set()), ("stop", set()), ("no thanks", set()),
    ("not now", set()), ("turn on the lights", set()), ("", set()),
    # an ask carries its tokens and no marker
    ("put the den aircon on cool at 22", {"cool"}), ("turn it on", {"power_on"}),
    # review on #2829: a set point after an explicit power-on is still a power-on
    ("turn the aircon on at 22 degrees", {"power_on"}), ("turn it on at 22", {"power_on"}), ("switch the den aircon on to 21", {"power_on"}),
])
def test_which_turns_have_a_say(said, want):
    import climate_ask

    assert set(climate_ask.asks(said)) == want, said


def _send(monkeypatch, slots):
    import intent_router

    unit = _unit(DEN, "Den Unit", target=23.0, on=False, state="off")
    h = _House(monkeypatch, [unit], ROOMS)
    monkeypatch.setattr(smart_home_service, "_ha_post", _stateful(h, unit))
    asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", "room": "den", **slots}), "member-x"))
    return h.sent, unit["on"]


def test_turn_it_on_at_22_turns_an_off_unit_on(monkeypatch):
    """Review on #2829: "turn the aircon on at 22 degrees" sent only the temperature and an off unit stayed off (main turns it
    on). Control: "set the aircon to 22", the same slots, still sends the temperature alone."""
    import write_intent_gate

    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    for said, sent, on in [("turn the den aircon on at 22 degrees", [_mode("cool"), _temp(22.0)], True),
                           ("set the den aircon to 22", [_temp(22.0)], False)]:
        write_intent_gate.reset_state()
        write_intent_gate.note_turn("member-x", said)
        assert _send(monkeypatch, {"mode": "cool", "temperature": 22}) == (sent, on), said
    write_intent_gate.reset_state()


def test_an_interrupted_turn_about_something_else_does_not_veto_the_next_request(monkeypatch):
    """Review on #2829: a barge-in or a dropped connection ends a stream without ``note_reply``, so the interrupted turn stayed
    counted as open and - whatever it was about - vetoed the next explicit ask for the rest of the window. A turn about
    something else can produce no climate call, so it has no say, replied or not.
    Control (the protection that must stay): an interrupted turn that IS about the climate still vetoes - its own set-point
    call may yet arrive and must not be spoken for by the next turn's "turn it on"."""
    import write_intent_gate

    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    for interrupted in ("what's on my calendar tomorrow", "stop", "play some jazz"):
        write_intent_gate.reset_state()
        write_intent_gate.note_turn("member-x", interrupted)                   # ... and it never replies
        write_intent_gate.note_turn("member-x", "put the den aircon on cool at 22")
        assert _send(monkeypatch, {"mode": "cool", "temperature": 22}) == ([_mode("cool"), _temp(22.0)], True), interrupted
    for interrupted in ("set the den to 22", "make it a bit warmer", "don't put it on cool"):
        write_intent_gate.reset_state()
        write_intent_gate.note_turn("member-x", interrupted)
        write_intent_gate.note_turn("member-x", "turn the den aircon on")
        assert _send(monkeypatch, {"mode": "cool", "temperature": 22}) == ([_temp(22.0)], False), interrupted
    write_intent_gate.reset_state()


def test_a_late_reply_from_an_older_turn_never_retires_a_newer_turns_ask(monkeypatch):
    """Review on #2829: turn A is noted and takes longer than the 30 s window; turn B is noted with an explicit ask; A's reply
    then arrives. The open count used to restart at B (A had left the window), so A's reply took it to zero and wiped B's ask:
    B's own call sent only the temperature. Open turns are now kept by their own age (the brain call's timeout), not the window.
    Control run 2026-12-07: CLIMATE_OPEN_TTL_S set to the 30 s window -> B's ask is wiped and the unit stays off."""
    import write_intent_gate

    monkeypatch.setattr(write_intent_gate, "mode", lambda: "on")
    clock = [1000.0]
    monkeypatch.setattr(write_intent_gate.time, "monotonic", lambda: clock[0])
    write_intent_gate.reset_state()
    write_intent_gate.note_turn("member-x", "tell me a long story")                    # A
    clock[0] += 31.0
    write_intent_gate.note_turn("member-x", "put the den aircon on cool at 22")        # B
    write_intent_gate.note_reply("member-x", "Once upon a time...")                    # A's reply, late
    assert write_intent_gate.climate_asks("member-x") == [frozenset({"cool"})]
    assert _send(monkeypatch, {"mode": "cool", "temperature": 22}) == ([_mode("cool"), _temp(22.0)], True)
    write_intent_gate.note_reply("member-x", "Done.")                                  # B's reply: now the window is cleared
    assert write_intent_gate.climate_asks("member-x") == []
    # a turn that never replies is taken for dead after the brain call's timeout, not kept open for ever
    write_intent_gate.reset_state()
    write_intent_gate.note_turn("member-x", "set the den to 22")                       # never replies
    clock[0] += write_intent_gate.CLIMATE_OPEN_TTL_S + 1.0
    write_intent_gate.note_turn("member-x", "turn the den aircon on")
    write_intent_gate.note_reply("member-x", "Done.")
    assert write_intent_gate.climate_asks("member-x") == []
    write_intent_gate.reset_state()


def test_the_window_is_thirty_seconds():
    import write_intent_gate

    assert write_intent_gate.CLIMATE_WINDOW_S == 30.0


@pytest.mark.parametrize("said, tokens", [
    # nothing asked of the unit: a word, a description, another device, a negation
    ("it's cold; set the temperature to 22", set()), ("the fan is noisy; set the temperature to 22", set()),
    ("I want to dry my clothes, set it to 22", set()), ("make it cooler in the den", set()), ("turn the heating up", set()),
    ("the aircon is in cool mode; set it to 22", set()), ("the high fan is noisy; set it to 22", set()),
    ("it's on cool, set it to 22", set()), ("the aircon was on heat yesterday, set it to 21", set()),
    ("set it to 22 because the fan on low is noisy", set()),
    ("turn on the lights and set the aircon to 22", set()), ("turn off the lights", set()),
    ("set the lights to cool and set the aircon to 22", set()), ("set the tv to auto", set()),
    ("enable the lights and set the aircon to 22", set()),
    ("put the den on cool at 22", set()), ("cool mode please", set()), ("put the fan on low", set()),
    ("set the ceiling fan to high", set()),
    ("do not, under any circumstances, turn it on; set it to 22", set()), ("never mind, don't put it on cool", set()),
    ("no, turn it on; set it to 22", set()), ("nope turn it on", set()), ("I cannot have it on, set it to 22", set()),
    ("we won't need it on; set it to 22", set()), ("it shouldn't be on, turn it on later", set()), ("never turn it on", set()),
    # asked of the unit
    ("turn it on", {"power_on"}), ("switch on the den aircon", {"power_on"}), ("start the aircon", {"power_on"}),
    ("turn my heater on", {"power_on"}), ("turn the den aircon off", {"off"}),
    ("enable the air conditioner at 22 degrees", {"power_on"}), ("activate it", {"power_on"}),
    ("put it on heat", {"heat"}), ("set it to heat mode", {"heat"}), ("put the den aircon on cool at 22", {"cool"}),
    ("turn it on to cool", {"cool"}), ("set it to 22 and put it on cool", {"cool"}), ("switch it to auto", {"auto"}),
    ("put the den aircon on fan only please", {"fan_only"}),
    ("set the aircon fan to low", {"fan_speed:low"}), ("put its fan on high", {"fan_speed:high"}),
    ("put it on cool and set its fan to low please", {"cool", "fan_speed:low"}),
])
def test_what_counts_as_an_ask(said, tokens):
    import climate_ask

    assert set(climate_ask.asks(said)) - {climate_ask.ABOUT} == tokens, said       # the commands it backs (the "about" marker is tested below)


# ── 4. WHO: the one sender, the REAL kernel, and each device's setting ───────────────────────────────────────────────────────
class _Wire:
    """The bridge on the other side of ``home_control.send``: every POST is recorded, in order with every kernel ask."""

    def __init__(self, monkeypatch, events):
        self.posts: list = []
        self.checked: list = []          # entity ids whose command asked the bridge to check the unit's limits (door on)
        wire = self

        class Response:
            status_code = 200

            @staticmethod
            def json():
                return {"message": "Successfully executed"}

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None, **k):
                events.append("send")
                body = dict(json or {})
                if body.pop("check_limits", False):
                    wire.checked.append(body.get("entity_id"))
                wire.posts.append(body)
                return Response()

        monkeypatch.setattr(home_control.httpx, "AsyncClient", Client)


@pytest.fixture
def house(state, monkeypatch):
    """The real kernel (``labs/zoe-os/shadow_daemon.py``) with an adult, a child and a guest member on its roster; the home
    door on; one heater (the den unit) whose setting each test chooses; the real resolver, sender and door."""
    if not DAEMON.is_file():
        pytest.skip("the lab kernel is not in this tree")
    proc = start(state, [{"id": ADULT, "role": "adult"}, {"id": KID, "role": "child", "guardians": [ADULT]}, VISITOR],
                 monkeypatch)
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    monkeypatch.setenv("ZOE_OS_HOME", "kernel")
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)
    events: list = []
    setting: dict = {}

    async def rows(ids, db=None):
        return {i: ("heating", setting["who"]) for i in ids if i == DEN and setting.get("who")}

    real_ask = os_shadow.ask_door

    persons: list = []

    async def ask(area, verb, person, **kw):
        events.append(("ask", verb))
        persons.append((verb, person or ("panel" if kw.get("panel") else "")))
        return await real_ask(area, verb, person, **kw)

    async def adult(user_id):                   # the account record says who is an adult (``manner_block.is_adult``)
        return user_id == ADULT

    monkeypatch.setattr(home_opening, "_adult", adult)
    monkeypatch.setattr(home_devices, "_read", rows)
    monkeypatch.setattr(os_shadow, "ask_door", ask)
    monkeypatch.setattr(smart_home_service, "_rooms_of", lambda ids: asyncio.sleep(0, {DEN: "Den"}))
    monkeypatch.setattr(smart_home_service, "_turn_refused", lambda what: False)

    async def list_devices(climate=False):
        return [_unit(DEN, "Den Unit", target=22.0, preset_modes=["eco", "boost"], swing_modes=["off", "vertical"])]

    async def list_scenes():
        return []

    monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
    monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
    wire = _Wire(monkeypatch, events)
    try:
        yield {"proc": proc, "events": events, "setting": setting, "wire": wire, "state": state, "persons": persons}
    finally:
        kernel_door._ACTOR.set(None)
        stop(proc)                          # (a test may have stopped it already: stopping twice is harmless)


def _as(who, said="set the den air con to 21"):
    """One spoken turn by ``who`` (a member id, or ``guest``: the bare shared panel): the reply, or the refusal's line."""
    async def turn():
        kernel_door.note_actor(who)
        home_opening.note_turn({"user_id": who}, None)      # as the turn recorder notes it: who the adults-only check reads
        i = classify_skybridge_intent(said, None)
        try:
            return (await smart_home_service.resolve_smart_home(i))["spoken_summary"]
        except kernel_door.Refused as exc:
            return exc.line()

    return asyncio.run(_request(turn()))


SENT = [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 21.0}}]
REFUSED = "That one needs a grown-up, so I haven't done it. An adult can allow it in the device settings."


@pytest.mark.parametrize("setting, adult, child, guest, panel", [
    (None, True, False, False, False),                 # nothing set: the heating is for adults
    ("adults", True, False, False, False),
    ("household", True, True, False, False),           # opened to the household: children too, not a guest or the panel
    ("everyone", True, True, True, True),              # opened to everyone: guests and the bare panel too
])
def test_the_devices_setting_decides_who_may_change_the_temperature(house, setting, adult, child, guest, panel):
    """Controls run (each broke the code, saw this fail, restored):
      ``setting_ignored`` (``action_doors._home_command`` sending every device as ``everyone``) -> the child's row of the
      default (None) and ``adults`` cases is allowed: ``assert (h["wire"].posts == SENT) is want`` fails for the child;
      ``household_is_everyone`` (the lab ``open_to`` opening ``household`` to the guest level) -> the guest's row of the
      ``household`` case is allowed."""
    house["setting"]["who"] = setting
    for who, want in ((ADULT, adult), (KID, child), (VISITOR, guest), ("guest", panel)):
        house["wire"].posts.clear()
        said = _as(who)
        assert (house["wire"].posts == SENT) is want, (setting, who, said)
        assert said == ("Set Den Unit to 21 degrees." if want else REFUSED), (setting, who, said)


def test_the_kernel_is_asked_before_anything_is_sent_and_a_refusal_sends_nothing(house):
    """The ask is the FIRST thing, and its verb carries the device's kind, act and setting. Control run: ``sender_bypass``
    (``home_control.send`` posting without ``before_home`` when the door is on) -> ``events`` is ``["send"]`` for the adult and
    the child's command is sent: both assertions fail."""
    house["events"].clear()
    assert _as(ADULT) == "Set Den Unit to 21 degrees."
    assert house["events"] == [("ask", "heating.set.adults"), "send"]
    house["events"].clear()
    house["wire"].posts.clear()
    assert _as(KID, "turn the heating up") == REFUSED
    assert house["events"] == [("ask", "heating.set.adults")] and house["wire"].posts == []


def test_kernel_down_the_home_doors_rule(house):
    """The kernel unreachable (its daemon stopped): a temperature is not SECURE (nothing opens the house), so a full adult's
    command is sent ``not_checked``; anyone else keeps only what the strictest level may do (a device set for ``everyone``),
    and a device set for the household is refused for the child until the kernel can be asked. Control run:
    ``kernel_down_trusts_household`` (the fallback at the household level) -> the child's household-set heating is sent."""
    stop(house["proc"])
    house["setting"]["who"] = "household"
    assert _as(ADULT) == "Set Den Unit to 21 degrees." and house["wire"].posts == SENT
    house["wire"].posts.clear()
    assert _as(KID) == REFUSED and house["wire"].posts == []
    house["setting"]["who"] = "everyone"
    assert _as(KID) == "Set Den Unit to 21 degrees." and house["wire"].posts == SENT


def test_the_flag_off_asks_nobody_and_the_adults_only_check_still_runs(house, monkeypatch):
    """``ZOE_OS_HOME`` unset is main's behaviour: no kernel call, the temperature is sent for whoever may control the house
    (the per-device setting is read by nothing). The adults-only check (``home_opening``) still runs in the one sender."""
    monkeypatch.delenv("ZOE_OS_HOME")
    house["events"].clear()
    asked = []
    real = home_opening.refused

    async def spy(*a, **k):
        asked.append(a[:2])
        return await real(*a, **k)

    monkeypatch.setattr(home_opening, "refused", spy)
    assert _as(KID) == "Set Den Unit to 21 degrees."
    assert house["events"] == ["send"] and (DEN, "set_temperature") in asked


# ── 5. review round: heating / cooling words, the class is the DOMAIN, rooms read only when needed, real-unit shapes ──────────
PAD = "switch.demo_heating_pad"


def _pad():
    return {"entity_id": PAD, "name": "Heating Pad", "domain": "switch", "state": "off", "on": False, "available": True,
            "dimmable": False, "brightness": None}


@pytest.mark.parametrize("said, sent, spoken", [
    ("turn on the heating", {"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": "heat"}},
     "Turned Den Unit on, set to heat."),
    ("turn on the cooling", {"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": "cool"}},
     "Turned Den Unit on, set to cool."),
    ("turn on the air con", {"entity_id": DEN, "action": "turn_on"}, None),        # no heating / cooling word: its last mode
    ("turn the heating off", {"entity_id": DEN, "action": "turn_off"}, None),
])
def test_the_heating_and_the_cooling_ask_for_their_mode(monkeypatch, said, sent, spoken):
    """"Turn on the heating" on a unit last used cooling must not come on COOLING: it asks for ``set_hvac_mode heat`` (which
    Home Assistant also turns on). Control run: ``mode_word_ignored`` (``_MODE_WORD`` never matching) sends ``turn_on``."""
    h = _House(monkeypatch, [TWO[0]], ROOMS)
    out = _say(said)
    assert h.sent == [sent], h.sent
    if spoken:
        assert out["spoken_summary"] == spoken


def test_no_heat_mode_is_said_and_it_is_not_turned_on(monkeypatch):
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", modes=["off", "cool", "dry", "fan_only"])], ROOMS)
    out = _say("turn on the heating")
    assert h.sent == [] and out["spoken_summary"] == "Den Unit has no heating mode, so I haven't turned it on."


def test_a_plug_named_for_the_heating_is_a_plug_and_never_the_air_con(monkeypatch):
    """The climate class is the DOMAIN only. "Heating Pad" (a plug) answers to its own name through the switch path, and is
    never "the air con". Control run: ``name_fold_back`` (``_in_class`` matching a climate word in a device's NAME, as before)
    sends "turn on the air con" to the pad in the pad-only house."""
    h = _House(monkeypatch, [_pad(), TWO[0]], ROOMS)
    _say("turn on the heating pad")
    assert h.sent == [{"entity_id": PAD, "action": "turn_on"}]
    h = _House(monkeypatch, [_pad(), TWO[0]], ROOMS)
    _say("turn on the air con")
    assert h.sent == [{"entity_id": DEN, "action": "turn_on"}]
    h = _House(monkeypatch, [_pad()], ROOMS)
    for said in ("turn on the air con", "set the air con to 22"):
        _say(said)
    assert h.sent == []


@pytest.mark.parametrize("devices, said, room_eids, reads", [
    ([TWO[0]], "a bit warmer", None, 0),                         # one unit: nothing to look up
    ([TWO[0]], "set the den to 22", None, 1),                    # one unit and a room named: ONE read (is it in that room?)
    ([TWO[0]], "set the air con to 22", None, 0),                # one unit, no room named: no read
    (TWO, "set the air con to 22", {DEN}, 0),                    # the speaker's room settles it
    (TWO, "set the loft to 22", None, 1),                        # a named room: the room table, once
    (TWO, "set the temperature to 22", None, 1),                 # several, nothing said: the table, once, to ask by room
])
def test_the_room_table_is_read_only_when_it_can_decide_something(monkeypatch, devices, said, room_eids, reads):
    h = _House(monkeypatch, devices, ROOMS)
    _say(said, room_eids)
    assert h.room_reads == reads


def test_a_named_room_nothing_matches(monkeypatch):
    """The room table and Home Assistant's area may disagree, or the unit may be in no room at all (the bridge's entity payload
    carries no area). One unit that nothing places: it is that unit. Several: ONE question, nothing sent, never silent."""
    h = _House(monkeypatch, [_unit("climate.demo_unit_c", "Unit C")], {})
    _say("set the bedroom to 21")
    assert h.sent == [{"entity_id": "climate.demo_unit_c", "action": "set_temperature", "data": {"temperature": 21.0}}]
    h = _House(monkeypatch, [_unit("climate.demo_unit_c", "Den Unit C")], {})          # its NAME places it in the den
    assert _say("set the bedroom to 21")["spoken_summary"] == "The only one I can find is in the den. Set that one?"
    assert h.sent == [] and h.room_reads == 1
    h = _House(monkeypatch, TWO, ROOMS)
    out = _say("set the bedroom to 21 degrees")
    assert h.sent == [] and out["spoken_summary"] == "I can't find one in the bedroom. Which room — the den or the loft?"


def test_half_degree_steps_are_kept_and_said_as_zoe_says_numbers(monkeypatch):
    """A step of 0.5: "a bit" is one degree; the result is a multiple of the step, said "23 point 5" (the weather's way)."""
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", target=22.5)], ROOMS)
    out = _say("a bit warmer")
    assert h.sent[-1]["data"] == {"temperature": 23.5} and out["spoken_summary"] == "Set Den Unit to 23 point 5 degrees."
    asyncio.run(smart_home_service.resolve_smart_home(
        ClimateIntent(domain="smart_home", action="set_temperature", query="den air con", degrees=21.3)))
    assert h.sent[-1]["data"] == {"temperature": 21.5}


def test_no_unit_attribute_and_no_hvac_action_still_answer(monkeypatch):
    """A unit that reports no temperature unit and no ``hvac_action``: the row still reads, the reply says "degrees" and
    claims nothing about what the unit is doing now."""
    row = {"entity_id": DEN, "state": "cool", "attributes": {"friendly_name": "Den Unit", "temperature": 22, "min_temp": 16,
                                                             "max_temp": 30, "hvac_modes": ["off", "cool", "heat"]}}
    unit = smart_home_service._device_from_climate(row)
    assert (unit["target"], unit["available"], unit["step"]) == (22.0, True, None)
    h = _House(monkeypatch, [unit], ROOMS)
    out = _say("two degrees cooler")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 20.0}}]
    assert out["spoken_summary"] == "Set Den Unit to 20 degrees." and "heating now" not in out["spoken_summary"]


def test_dry_or_fan_mode_with_no_target(monkeypatch):
    """No target in dry / fan mode: a change cannot be worked out (never a guessed base); an absolute is sent, and a refusal
    from the unit is said as that, not as "couldn't reach"."""
    dry = _unit(DEN, "Den Unit", state="dry", target=None)
    h = _House(monkeypatch, [dry], ROOMS)
    assert _say("a bit cooler")["spoken_summary"] == "I can't tell what Den Unit is set to right now, so I haven't changed it."
    assert h.sent == []
    _say("set the den air con to 22")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 22.0}}]
    _House(monkeypatch, [dry], ROOMS, answer=None)
    assert _say("set the den air con to 22")["spoken_summary"] == (
        "Den Unit is in dry mode, so it didn't take a temperature. Set it to cool or heat first.")


def test_an_unavailable_unit_is_not_responding_and_nothing_is_sent(monkeypatch):
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", state="unavailable", on=False, available=False)], ROOMS)
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 0.0)     # the one re-read finds it still away
    assert _say("set the den air con to 22")["spoken_summary"] == (
        "Den Unit isn't connected right now, so I haven't changed anything.") and h.sent == []


@pytest.mark.parametrize("said, offered, sent, spoken", [
    ("put the den air con on eco", {"preset_modes": ["eco", "boost"]},
     {"entity_id": DEN, "action": "set_preset_mode", "data": {"preset_mode": "eco"}}, "Set Den Unit to eco mode."),
    ("set the den air con swing to vertical", {"swing_modes": ["off", "vertical"]},
     {"entity_id": DEN, "action": "set_swing_mode", "data": {"swing_mode": "vertical"}}, "Set the swing on Den Unit to vertical."),
    ("put the den air con on eco", {}, None, "I can't tell which presets Den Unit has."),
    ("set the den air con swing to vertical", {"swing_modes": ["off"]}, None, "Den Unit has these swing settings: off."),
])
def test_preset_and_swing_through_the_same_path(monkeypatch, said, offered, sent, spoken):
    h = _House(monkeypatch, [_unit(DEN, "Den Unit", **offered)], ROOMS)
    assert _say(said)["spoken_summary"] == spoken
    assert h.sent == ([sent] if sent else [])


@pytest.mark.parametrize("said, climate", [("turn on the kitchen lamp", False), ("activate the movie time scene", False),
                                           ("turn on the kettle plug", False), ("set the air con to 22", True),
                                           ("a bit warmer", True), ("turn on the heating", True)])
def test_only_a_climate_command_reads_the_climate_units(monkeypatch, said, climate):
    """The device listing reads the climate units ONLY for a climate command; a light, switch or scene turn makes exactly the
    requests main made (pinned in full by ``test_actions_same_as_main`` and, door on, ``test_actions_kernel_door``).
    Control runs: ``always_list_climate`` (``_listing`` always asking for climate) fails the light, scene and plug rows here and
    ``test_every_music_and_home_entry_point_sends_exactly_what_main_sent[home_spoken_turn_on]``; ``words_only`` (the climate
    read decided from the words alone) fails ``test_a_device_named_with_a_climate_word_makes_mains_requests`` below."""
    h = _House(monkeypatch, [_lamp("light.demo_kitchen_lamp", "Kitchen lamp"), TWO[0]], ROOMS)
    i = classify_skybridge_intent(said, None)
    asyncio.run(smart_home_service.resolve_smart_home(i))
    assert h.listings and h.read_climate is climate, (said, h.listings)


def test_the_real_listing_asks_the_bridge_for_climate_only_when_told(monkeypatch):
    paths: list = []

    async def get(path):
        paths.append(path)
        return {}

    monkeypatch.setattr(smart_home_service, "_ha_get", get)
    asyncio.run(smart_home_service.list_devices())
    assert paths == ["/lights", "/switches", "/entities?domain=input_boolean"]
    paths.clear()
    asyncio.run(smart_home_service.list_devices(climate=True))
    assert paths == ["/lights", "/switches", "/entities?domain=input_boolean", "/entities?domain=climate"]



# ── 6. preset and swing: the same sender, the same kernel ask, the same per-device setting ─────────────────────────────────────
@pytest.mark.parametrize("said, sent", [
    ("put the den air con on eco", {"entity_id": DEN, "action": "set_preset_mode", "data": {"preset_mode": "eco"}}),
    ("set the den air con swing to vertical", {"entity_id": DEN, "action": "set_swing_mode", "data": {"swing_mode": "vertical"}}),
])
def test_preset_and_swing_are_asked_as_heating_set_and_decided_by_the_setting(house, said, sent):
    """A preset or a swing setting goes through ``home_control.send`` and asks the kernel ``heating.set.<who>`` (any service
    that is not on / off / open / close is the ``set`` act), BEFORE anything is sent; the device's "who may use it" setting
    decides: a child is refused by default and allowed once an adult sets the unit to the household. Control run:
    ``sender_bypass`` (``home_control.send`` posting without ``before_home``) -> ``events`` is ``["send"]`` for the adult and
    the child's preset is sent."""
    house["events"].clear()
    assert _as(ADULT, said).startswith("Set ") and house["events"] == [("ask", "heating.set.adults"), "send"]
    assert house["wire"].posts == [sent]
    house["events"].clear()
    house["wire"].posts.clear()
    assert _as(KID, said) == REFUSED
    assert house["events"] == [("ask", "heating.set.adults")] and house["wire"].posts == []
    house["setting"]["who"] = "household"
    house["events"].clear()
    assert _as(KID, said).startswith("Set ") and house["events"] == [("ask", "heating.set.household"), "send"]
    assert house["wire"].posts == [sent]


@pytest.mark.parametrize("said", ["put the den air con on boost mode", "set the den air con swing to horizontal",
                                  "put the den air con on turbo"])
def test_a_preset_or_swing_the_unit_does_not_list_sends_nothing_and_asks_nobody(house, said):
    house["events"].clear()
    reply = _as(ADULT, said)
    if said.endswith("boost mode"):                           # listed: the control for this test (it IS sent)
        assert house["wire"].posts and house["events"][-1] == "send"
        return
    assert house["wire"].posts == [] and house["events"] == [], (said, reply)
    assert "has these" in reply, reply



@pytest.mark.parametrize("said, sent", [
    ("turn on the heating pad", {"entity_id": PAD, "action": "turn_on"}),
    ("turn off the cooling rack switch", {"entity_id": "switch.demo_cooling_rack", "action": "turn_off"}),
    ("turn on the fan light", {"entity_id": "light.demo_fan_light", "action": "turn_on"}),
])
def test_a_device_named_with_a_climate_word_makes_mains_requests(monkeypatch, said, sent):
    """An on / off for a device that is NOT a climate unit never reads the climate units, whatever its name says: the climate
    read is decided after main's own listing (``_climate_on_off``). The full request lists against main are pinned by the
    ``home_said_*_named_*`` scenarios in ``test_actions_same_as_main``. A real climate on / off still reads them (the control)."""
    devices = [_pad(), {**_pad(), "entity_id": "switch.demo_cooling_rack", "name": "Cooling Rack Switch"},
               _lamp("light.demo_fan_light", "Fan light"), TWO[0]]
    h = _House(monkeypatch, devices, ROOMS)
    _say(said)
    assert h.sent == [sent] and not h.read_climate, (said, h.listings)
    h = _House(monkeypatch, devices, ROOMS)
    _say("turn on the air con")
    assert h.read_climate and h.sent == [{"entity_id": DEN, "action": "turn_on"}]


def test_a_switch_named_heating_and_a_climate_unit_in_one_house(monkeypatch):
    """Main resolves an on / off first (``_select_targets``, main's code), and a device it finds is main's: a switch called
    "Heating" is turned on by "turn on the heating", with main's requests and no climate read, whatever ``ZOE_OS_HOME`` says
    (the flag changes who may, never which device). The climate unit stays reachable by its own words: "the air con", a
    setting ("set the heating to 22", "put the heat pump on heat"), or its name. Control run: ``words_only`` (climate read
    decided from the climate noun alone) reads the climate units here and the ``home_said_exactly_heating_*`` main pins fail."""
    heat_switch = {**_pad(), "entity_id": "switch.demo_heating", "name": "Heating"}
    h = _House(monkeypatch, [heat_switch, TWO[0]], ROOMS)
    _say("turn on the heating")
    assert h.sent == [{"entity_id": "switch.demo_heating", "action": "turn_on"}] and not h.read_climate
    h = _House(monkeypatch, [heat_switch, TWO[0]], ROOMS)
    _say("turn on the heating switch")
    assert h.sent == [{"entity_id": "switch.demo_heating", "action": "turn_on"}] and not h.read_climate
    h = _House(monkeypatch, [heat_switch, TWO[0]], ROOMS)
    _say("set the heating to 22")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 22.0}}]
    h = _House(monkeypatch, [heat_switch, TWO[0]], ROOMS)
    _say("put the den air con on heat")
    assert h.sent == [{"entity_id": DEN, "action": "set_hvac_mode", "data": {"hvac_mode": "heat"}}]



# ── 7. SECURITY: a panel voice session is the adult level ONLY for the adult who spoke THIS turn ──────────────────────────────
PANEL = "panel-demo-hall"
LOCK, GARAGE, HALL = "lock.demo_front", "cover.demo_garage", "light.demo_hall"
VOICE = types.SimpleNamespace(url=types.SimpleNamespace(path="/api/voice/command"), headers={})
TOUCH = types.SimpleNamespace(url=types.SimpleNamespace(path="/api/ha/control"), headers={})


@pytest.fixture
def panel(house, monkeypatch):
    """The house, plus: an ADULT's live voice session open on the panel, and the panel's own devices (a lock, a garage door, a
    hall light for everyone, the den heater for adults)."""
    import panel_principal
    import voice_session

    monkeypatch.setattr(voice_session, "active_member", lambda p: ADULT if p == PANEL else None)

    async def panel_of(request, user):
        return (user or {}).get("panel_id") or ""

    monkeypatch.setattr(panel_principal, "panel_of", panel_of)

    async def listing(climate=False):
        lamp = {**_lamp(HALL, "Hall light")}
        return [lamp, *([_unit(DEN, "Den Unit", target=22.0)] if climate else [])]

    monkeypatch.setattr(smart_home_service, "list_devices", listing)
    return house


def _turn(actor, *, user, request, speaker, send=None, said=None, pin=None, guest=False):
    """One turn as the voice path (or the panel route) leaves it: the actor the doors ask as, the turn's caller record and
    request, and the speaker this turn VERIFIED (None: nobody). Then either a command straight to the one sender (``send``:
    (entity, service)) or a spoken sentence. Returns "sent", the refusal reason, or the reply."""
    async def turn():
        kernel_door.note_actor(actor)
        home_opening.note_turn(user, request)
        if request is VOICE:                                 # what the voice path notes, once per turn, for the home door
            home_opening.note_voice_turn(pin, speaker, guest)
        if send:
            try:
                await home_control.send("http://127.0.0.1:9", home_control.DEVICE, {"entity_id": send[0], "action": send[1]})
                return "sent"
            except home_opening.Refused:
                return "refused:adults_only_check"
            except kernel_door.Refused as exc:
                return "refused:" + exc.reason
        i = classify_skybridge_intent(said, None)
        try:
            return (await smart_home_service.resolve_smart_home(i))["spoken_summary"]
        except kernel_door.Refused as exc:
            return exc.line()

    return asyncio.run(_request(turn()))


PANEL_USER = {"user_id": "guest", "role": "guest", "panel_id": PANEL}      # what the voice lanes record for a device turn


@pytest.mark.parametrize("who", ["named_guest", "unknown_voice"])
def test_during_an_adults_voice_session_a_guest_or_an_unknown_voice_gets_the_guest_level(panel, who):
    """(i) a named guest and (ii) an unknown / unverified voice speak at the panel while an ADULT's voice session is open:
    the voice path leaves the actor as the panel and verifies nobody this turn. Nothing that opens the house, and nothing kept
    for adults, is done; a light for everyone is. The kernel is asked as the PANEL, never as the session's adult.
    Control run: ``session_inherited`` (``full_adult`` ignoring who spoke this turn) -> the lock is sent:
    ``assert 'sent' == 'refused:adults_only_check'``."""
    for target in ((LOCK, "unlock"), (GARAGE, "open_cover")):
        assert _turn("guest", user=PANEL_USER, request=VOICE, speaker=None, guest=who == "named_guest",
                     send=target) == "refused:adults_only_check", target
    assert panel["wire"].posts == []
    assert _turn("guest", user=PANEL_USER, request=VOICE, speaker=None, said="set the den air con to 21") == REFUSED
    assert panel["wire"].posts == [] and panel["persons"][-1] == ("heating.set.adults", "panel")
    assert _turn("guest", user=PANEL_USER, request=VOICE, speaker=None, send=(HALL, "turn_on")) == "sent"
    assert panel["persons"][-1] == ("light.on.everyone", "panel")


def test_during_an_adults_voice_session_a_recognised_child_is_the_child(panel):
    """(iii) the child's voice is verified this turn: the doors ask as the child (household level), never as the adult."""
    assert _turn(KID, user=PANEL_USER, request=VOICE, speaker=KID, send=(LOCK, "unlock")) == "refused:adults_only_check"
    assert _turn(KID, user=PANEL_USER, request=VOICE, speaker=KID, said="set the den air con to 21") == REFUSED
    panel["setting"]["who"] = "household"
    assert _turn(KID, user=PANEL_USER, request=VOICE, speaker=KID, said="set the den air con to 21").startswith("Set ")
    assert panel["persons"][-1] == ("heating.set.household", KID)


def test_the_adult_verified_this_turn_has_the_adult_level(panel):
    """(iv) the session's adult, verified this turn: allowed; the kernel is asked AS that adult."""
    assert _turn(ADULT, user=PANEL_USER, request=VOICE, speaker=ADULT, send=(LOCK, "unlock")) == "sent"
    assert panel["persons"][-1] == ("lock.open.adults", ADULT)
    assert _turn(ADULT, user=PANEL_USER, request=VOICE, speaker=ADULT, said="set the den air con to 21").startswith("Set ")
    assert panel["persons"][-1] == ("heating.set.adults", ADULT)


def test_a_pin_session_touch_is_the_adult_and_an_unverified_voice_never_opens(panel, monkeypatch):
    """(v) an adult signed in with a fresh PIN, a TOUCH on the panel: allowed, as that adult. (vi) the same PIN session and a
    voice turn verified as nobody: the voice path keeps the PIN adult as the actor (owner decision 2026-11-30, "Follow the PIN
    sign-in"), so an adults-only heater is that adult's; but nothing that OPENS the house goes through without positive
    identification this turn (the adults-only check refuses: no verified speaker, no voice session)."""
    import voice_session

    adult = {"user_id": ADULT, "role": "member", "panel_id": PANEL}
    assert _turn(ADULT, user=adult, request=TOUCH, speaker=None, send=(LOCK, "unlock")) == "sent"
    monkeypatch.setattr(voice_session, "active_member", lambda p: None)        # an unverified voice closes the voice session
    assert _turn(ADULT, user=PANEL_USER, request=VOICE, speaker=None, pin=ADULT, send=(LOCK, "unlock")) == "refused:adults_only_check"
    assert _turn(ADULT, user=PANEL_USER, request=VOICE, speaker=None, pin=ADULT, send=(GARAGE, "open_cover")) == "refused:adults_only_check"
    assert _turn(ADULT, user=PANEL_USER, request=VOICE, speaker=None, pin=ADULT,
                 said="set the den air con to 21").startswith("Set ")
    assert panel["persons"][-1] == ("heating.set.adults", ADULT)


def test_a_guest_cannot_change_who_may_use_a_device_during_the_session(panel):
    """(vii) a guest's own phone (an API caller who is a guest) and a guest's VOICE turn at the panel: neither is the adult
    the settings writes need (``routers/rooms.acting_adult``), so neither can change a device's setting."""
    from routers import rooms

    async def acting(user, request, speaker):
        if request is VOICE:
            home_opening.note_voice_turn(None, speaker, False)
        return await rooms.acting_adult(request, user)

    assert asyncio.run(acting({"user_id": VISITOR, "role": "guest"}, TOUCH, None)) is None
    assert asyncio.run(acting(PANEL_USER, VOICE, None)) is None
    assert asyncio.run(acting(PANEL_USER, VOICE, ADULT)) == ADULT           # the control: the adult, verified this turn
    assert asyncio.run(acting(PANEL_USER, TOUCH, None)) == ADULT            # and a touch inside her session, as on main



@pytest.mark.parametrize("rooms, named, sent, spoken", [
    ({DEN: "Den"}, "set the bedroom to 22", False, "The only one I can find is in the den. Set that one?"),   # placed elsewhere: ask
    ({DEN: "Bedroom"}, "set the bedroom to 22", True, None),                                                 # in that room: act
    ({}, "set the bedroom to 22", True, None),                                                               # unplaced: act
    ({DEN: "Den"}, "turn on the bedroom air con", False, "The only one I can find is in the den. Set that one?"),
])
def test_one_unit_and_a_named_room_is_checked_against_the_room_table(monkeypatch, rooms, named, sent, spoken):
    """ONE climate unit and a room named: the room table is read (one read, only in this case). A unit the table places in a
    DIFFERENT room is offered by a question and nothing is sent; one placed in that room, or in none, is the one. Control run:
    ``one_unit_no_read`` (the read skipped for one unit) sends to the den unit for "the bedroom"."""
    h = _House(monkeypatch, [_unit(DEN, "Unit A")], rooms)
    out = _say(named)
    assert bool(h.sent) is sent and h.room_reads == 1, (named, h.sent)
    if spoken:
        assert out["spoken_summary"] == spoken


def test_a_unit_moved_to_another_room_is_not_the_room_its_old_name_says(monkeypatch):
    """Review 1 December (outdated thread, the wrong room by a device's name): "Bedroom Air Conditioner" that the room table
    places in the STUDY is not "the bedroom's": the saved room wins over the name, nothing is sent, and Zoe asks. A name that
    is not a room word still picks the unit ("the dyson"); a unit with no saved room is still found by the room word in its
    name. Control run: ``name_beats_the_table`` (the room-word filter dropped from ``_climate_targets``) -> the study unit is
    set: the first assertion fails."""
    moved = _unit(DEN, "Bedroom Air Conditioner")
    h = _House(monkeypatch, [moved], {DEN: "Study"})
    out = _say("set the bedroom to 22")
    assert h.sent == [] and out["spoken_summary"] == "The only one I can find is in the study. Set that one?"
    h = _House(monkeypatch, [moved, _unit(LOFT, "Unit B")], {DEN: "Study", LOFT: "Loft"})
    out = _say("set the bedroom air con to 22")
    assert h.sent == [] and "bedroom" in out["spoken_summary"].lower()
    h = _House(monkeypatch, [_unit(DEN, "Dyson Cooler"), _unit(LOFT, "Unit B")], {DEN: "Study", LOFT: "Loft"})
    _say("set the dyson to 22")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 22.0}}]
    h = _House(monkeypatch, [_unit(DEN, "Bedroom Air Conditioner"), _unit(LOFT, "Unit B")], {LOFT: "Loft"})
    _say("set the bedroom to 22")
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 22.0}}]


@pytest.mark.parametrize("who, actor, speaker, asked_as", [
    ("named_guest", "guest", None, "panel"),     # (a) a named guest recognised this turn: the panel, the guest level
    ("child", "guest", KID, KID),                # (b) a recognised child, verified this turn: the child, household level
    ("member_below_adult", "guest", VISITOR, VISITOR),     # (c) another member below adult (no adult role): their own level
])
def test_during_a_fresh_adult_pin_a_speaker_identified_as_someone_else_keeps_their_own_level(panel, monkeypatch, who, actor,
                                                                                               speaker, asked_as):
    """An ADULT's fresh PIN sign-in on the panel (no voice session open), and this turn's voice POSITIVELY identified as
    someone else: the voice path makes THEM the doors' actor (a named guest stays the panel) and notes who spoke. They are
    refused the adults-only heater and anything that opens the house, allowed a light for everyone, and the kernel's record
    names them, never the PIN adult. Only a voice identified as nobody follows the PIN
    (``test_a_pin_session_touch_is_the_adult_and_an_unverified_voice_never_opens``)."""
    import voice_session

    monkeypatch.setattr(voice_session, "active_member", lambda p: None)          # a PIN sign-in, not a voice session
    for target in ((LOCK, "unlock"), (GARAGE, "open_cover")):
        assert _turn(actor, user=PANEL_USER, request=VOICE, speaker=speaker, pin=ADULT, guest=who == "named_guest",
                     send=target) == "refused:adults_only_check"
    assert _turn(actor, user=PANEL_USER, request=VOICE, speaker=speaker, pin=ADULT, guest=who == "named_guest",
                 said="set the den air con to 21") == REFUSED
    assert panel["persons"][-1] == ("heating.set.adults", asked_as)
    assert _turn(actor, user=PANEL_USER, request=VOICE, speaker=speaker, pin=ADULT, guest=who == "named_guest",
                 send=(HALL, "turn_on")) == "sent"
    assert panel["persons"][-1] == ("light.on.everyone", asked_as)
    assert panel["wire"].posts == [{"entity_id": HALL, "action": "turn_on"}]
    assert ADULT not in {p for _, p in panel["persons"]}


# ── 8. THE TABLE (the PR text's): every row x {real kernel, kernel down} x {everyone light, adults-only heater, lock, cover} ──
#: row -> (shared actor main's voice path leaves, caller record, request, PIN member, verified speaker, named guest,
#:         adult whose voice session is open)
OWN_ADULT = {"user_id": ADULT, "role": "member"}          # a member's OWN session (their phone): no panel
OWN_CHILD = {"user_id": KID, "role": "member"}
ROWS = {
    "own_adult_session_voice":   (ADULT, OWN_ADULT, "voice", None, None, False, None),
    "own_child_session_voice":   (KID, OWN_CHILD, "voice", None, None, False, None),
    "adult_verified_no_session": (ADULT, PANEL_USER, "voice", None, ADULT, False, None),
    "pin_touch":                 (ADULT, {"user_id": ADULT, "role": "member", "panel_id": PANEL}, "touch", ADULT, None, False, None),
    "pin_voice_nobody":          (ADULT, PANEL_USER, "voice", ADULT, None, False, None),
    "named_guest":               ("guest", PANEL_USER, "voice", ADULT, None, True, ADULT),
    "child_verified":            ("guest", PANEL_USER, "voice", ADULT, KID, False, None),
    "session_voice_unverified":  ("guest", PANEL_USER, "voice", None, None, False, ADULT),
    "touch_in_voice_session":    ("guest", PANEL_USER, "touch", None, None, False, ADULT),
    # a signed-in CHILD's own session on the panel while an adult's voice session is open there: the child, never the adult
    "own_child_in_adult_session": (KID, {"user_id": KID, "role": "member", "panel_id": PANEL}, "touch", None, None, False, ADULT),
}
S, AC, AO = "sent", "refused:adults_only_check", "refused:adults_only"
UN = "refused:unavailable"
#: row -> mode -> {device: (outcome, recorded asker: a member id, "panel", or "-" when the kernel was never asked)}
TABLE = {
    "own_adult_session_voice": {
        "kernel": {"light": (S, ADULT), "heating": (S, ADULT), "lock": (S, ADULT), "cover": (S, ADULT)},
        "down":   {"light": (S, ADULT), "heating": (S, ADULT), "lock": (UN, ADULT), "cover": (UN, ADULT)}},
    "own_child_session_voice": {
        "kernel": {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")}},
    "adult_verified_no_session": {
        "kernel": {"light": (S, ADULT), "heating": (S, ADULT), "lock": (S, ADULT), "cover": (S, ADULT)},
        "down":   {"light": (S, ADULT), "heating": (S, ADULT), "lock": (UN, ADULT), "cover": (UN, ADULT)}},
    "pin_touch": {
        "kernel": {"light": (S, ADULT), "heating": (S, ADULT), "lock": (S, ADULT), "cover": (S, ADULT)},
        "down":   {"light": (S, ADULT), "heating": (S, ADULT), "lock": (UN, ADULT), "cover": (UN, ADULT)}},
    "pin_voice_nobody": {
        "kernel": {"light": (S, ADULT), "heating": (S, ADULT), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, ADULT), "heating": (S, ADULT), "lock": (AC, "-"), "cover": (AC, "-")}},
    "named_guest": {
        "kernel": {"light": (S, "panel"), "heating": (AO, "panel"), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, "panel"), "heating": (AO, "panel"), "lock": (AC, "-"), "cover": (AC, "-")}},
    "child_verified": {
        "kernel": {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")}},
    "session_voice_unverified": {
        "kernel": {"light": (S, "panel"), "heating": (AO, "panel"), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, "panel"), "heating": (AO, "panel"), "lock": (AC, "-"), "cover": (AC, "-")}},
    "touch_in_voice_session": {
        "kernel": {"light": (S, ADULT), "heating": (S, ADULT), "lock": (S, ADULT), "cover": (S, ADULT)},
        "down":   {"light": (S, ADULT), "heating": (S, ADULT), "lock": (UN, ADULT), "cover": (UN, ADULT)}},
    "own_child_in_adult_session": {
        "kernel": {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")},
        "down":   {"light": (S, KID), "heating": (AO, KID), "lock": (AC, "-"), "cover": (AC, "-")}},
}
DEVICES = {"light": (HALL, "turn_on", None), "heating": (DEN, "set_temperature", {"temperature": 21}),
           "lock": (LOCK, "unlock", None), "cover": (GARAGE, "open_cover", None)}


@pytest.mark.parametrize("mode", ["kernel", "down"])
@pytest.mark.parametrize("row", list(ROWS))
def test_the_table(panel, monkeypatch, row, mode):
    """Read against the PR text's table. Every cell: what happened (sent, or refused by whom) and who the kernel was asked as.
    ONE rule decides every cell (``home_opening.decide``): the kernel ask, the kernel-down fallback and the adults-only check.
    Controls run: ``own_session_ignored`` (``decide`` not reading the request's own member) -> ``own_adult_session_voice`` /
    ``kernel`` / lock refused by the adults-only check; ``pin_ignored`` (``decide`` not reading the PIN member) ->
    ``pin_voice_nobody`` / ``down`` / heating is refused ``adults_only``; ``verified_needs_session`` (a verified adult FULL only with a voice session open) ->
    ``adult_verified_no_session`` / ``kernel`` / lock is refused by the adults-only check."""
    import voice_session

    actor, user, how, pin, speaker, guest, session = ROWS[row]
    monkeypatch.setattr(voice_session, "active_member", lambda p: session if p == PANEL else None)
    if mode == "down":
        stop(panel["proc"])
    got = {}
    for device, (eid, service, data) in DEVICES.items():
        async def turn():
            kernel_door.note_actor(actor)
            home_opening.note_turn(user, VOICE if how == "voice" else TOUCH)
            if how == "voice":
                home_opening.note_voice_turn(pin, speaker, guest)
            asked = len(panel["persons"])
            try:
                await home_control.send("http://127.0.0.1:9", home_control.DEVICE,
                                        {"entity_id": eid, "action": service, **({"data": data} if data else {})})
                out = S
            except home_opening.Refused:
                out = AC
            except kernel_door.Refused as exc:
                out = "refused:" + exc.reason
            return out, (panel["persons"][-1][1] if len(panel["persons"]) > asked else "-")

        got[device] = asyncio.run(_request(turn()))
    assert got == TABLE[row][mode], (row, mode, got)



@pytest.mark.parametrize("user, unlock, open_cover, light", [
    (OWN_ADULT, False, False, False),       # a signed-in adult's own voice request: not refused (main: an adult record is FULL)
    (OWN_CHILD, True, True, False),         # a signed-in child's own: refused the openings (main: not an adult, no panel)
    (PANEL_USER, True, True, False),        # the panel account, no voice session open: refused (main: the same)
])
def test_the_adults_only_check_gives_mains_answer_for_a_members_own_voice_request(panel, monkeypatch, user, unlock, open_cover,
                                                                                  light):
    """Flag OFF (the adults-only check runs whatever the flag): the answers main's ``home_opening.refused`` gives for these
    callers, read from main's code (``may_open``: an adult record is FULL; otherwise the panel's voice session, none open
    here). Control run: ``own_session_ignored`` (``decide`` not reading the request's own member) refuses the adult's unlock."""
    import voice_session

    monkeypatch.delenv("ZOE_OS_HOME")
    monkeypatch.setattr(voice_session, "active_member", lambda p: None)

    async def ask(entity, service):
        home_opening.note_turn(user, VOICE)
        home_opening.note_voice_turn(None, None, False)
        return await home_opening.refused(entity, service, via="spoken")

    assert asyncio.run(ask(LOCK, "unlock")) is unlock
    assert asyncio.run(ask(GARAGE, "open_cover")) is open_cover
    assert asyncio.run(ask(HALL, "turn_on")) is light


def test_the_brains_dispatch_acts_as_the_turns_member(panel):
    """``POST /api/system/intent-dispatch`` notes the turn's member as the actor and no turn record: the home door asks as that
    member (a child's household heater: the child, sent; an adult's: the adult)."""
    async def dispatch(member):
        kernel_door.note_actor(member)
        try:
            await home_control.send("http://127.0.0.1:9", home_control.DEVICE,
                                    {"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 21}})
            return "sent"
        except kernel_door.Refused as exc:
            return "refused:" + exc.reason

    panel["setting"]["who"] = "household"
    assert asyncio.run(_request(dispatch(KID))) == "sent" and panel["persons"][-1] == ("heating.set.household", KID)
    assert asyncio.run(_request(dispatch(ADULT))) == "sent" and panel["persons"][-1] == ("heating.set.household", ADULT)


def test_the_brains_dispatch_keeps_an_adults_level_when_the_kernel_is_down(panel):
    """Review 5 December: the dispatch noted the actor but no turn, so with the kernel DOWN the shared rule found nobody and the
    fallback refused an adult's adults-only heater. ``routers/system.intent_dispatch`` now notes the trusted caller
    (``home_opening.note_turn``) when the home door is on: the adult's change is sent, a child's is still refused."""
    import inspect

    from routers import system

    assert "_ho.note_turn({\"user_id\": user_id}, None)" in inspect.getsource(system.intent_dispatch)

    async def dispatch(member):
        kernel_door.note_actor(member)
        home_opening.note_turn({"user_id": member}, None)        # what the endpoint does
        try:
            await home_control.send("http://127.0.0.1:9", home_control.DEVICE,
                                    {"entity_id": DEN, "action": "set_temperature", "data": {"temperature": 21}})
            return "sent"
        except kernel_door.Refused as exc:
            return "refused:" + exc.reason

    panel["setting"]["who"] = "adults"
    stop(panel["proc"])
    assert asyncio.run(_request(dispatch(ADULT))) == "sent"
    assert asyncio.run(_request(dispatch(KID))) == "refused:adults_only"


# ── review 1 December (S2, SECURITY): a scene, an area or several lights is never a way round one device's setting ─────────
STUDY, HALL_LAMP = "light.demo_study_lamp", "light.demo_hall_lamp"
MOOD, GLOW = "scene.demo_study_mood", "script.demo_hall_glow"
SCENES = {MOOD: {"readable": True, "actions": [{"entity_id": HALL_LAMP, "service": "", "state": "on"},
                                               {"entity_id": STUDY, "service": "light.turn_on", "state": ""}]},
          GLOW: {"readable": True, "actions": [{"entity_id": HALL_LAMP, "service": "light.turn_on", "state": ""}]}}


@pytest.fixture
def lamps(house, monkeypatch):
    """The house, with a study lamp the household keeps for ADULTS and a hall lamp for everyone (a light's default); a scene
    that turns both on, and a script that turns only the hall lamp on. The bridge reads each as lights only."""
    import home_runnables

    async def rows(ids, db=None):
        return {i: ("light", "adults") for i in ids if i == STUDY}

    async def read(entity_id):
        return SCENES.get(entity_id)

    monkeypatch.setattr(home_devices, "_read", rows)
    monkeypatch.setattr(home_runnables, "_read", read)
    monkeypatch.setattr(home_runnables, "_CACHE", {})

    async def listing(climate=False):
        return [_lamp(STUDY, "Study lamp"), _lamp(HALL_LAMP, "Hall lamp")]

    monkeypatch.setattr(smart_home_service, "list_devices", listing)
    return house


def _send_as(who, body, via=None):
    """One command straight to the one sender as ``who`` (``guest``: the bare panel): "sent", or the refusal."""
    async def turn():
        kernel_door.note_actor(who)
        home_opening.note_turn({"user_id": who}, None)
        try:
            await home_control.send("http://127.0.0.1:9", home_control.DEVICE, body)
            return "sent"
        except home_opening.Refused:
            return "refused:adults_only_check"
        except kernel_door.Refused as exc:
            return "refused:" + exc.reason

    return asyncio.run(_request(turn()))


@pytest.mark.parametrize("who", [KID, VISITOR, "guest"])
def test_a_lights_only_scene_with_an_adults_only_lamp_is_refused_and_nothing_is_sent(lamps, who):
    """A scene that turns on a lamp kept for adults is asked as ``scene.lights.adults`` (the STRICTEST of its lights), so the
    real kernel refuses it for a child, a guest and the bare panel and nothing reaches the bridge; the adult runs it. Control
    run: ``scene_members_ignored`` (``_home_command`` returning ``scene.lights.everyone`` for any lights-only scene, the code
    before this review) -> the scene is SENT for each of them: the first assertion fails."""
    lamps["wire"].posts.clear()
    assert _send_as(who, {"entity_id": MOOD, "action": "turn_on"}) == "refused:adults_only", who
    assert lamps["wire"].posts == [] and lamps["persons"][-1][0] == "scene.lights.adults"
    assert _send_as(ADULT, {"entity_id": MOOD, "action": "turn_on"}) == "sent"
    assert lamps["wire"].posts == [{"entity_id": MOOD, "action": "turn_on"}]


@pytest.mark.parametrize("who", [KID, VISITOR, "guest"])
def test_a_lights_only_script_of_lamps_for_everyone_is_anyones(lamps, who):
    """The named control of the test above: a script whose only light is for everyone is ``scene.lights.everyone`` and runs
    for a child, a guest and the bare panel."""
    lamps["wire"].posts.clear()
    assert _send_as(who, {"entity_id": GLOW, "action": "turn_on"}) == "sent", who
    assert lamps["persons"][-1][0] == "scene.lights.everyone"


def test_a_scene_whose_lights_cannot_be_listed_is_an_adults(lamps, monkeypatch):
    """A lights-only scene whose member lights Zoe cannot list is ``scene.lights.adults``: not knowing is adults."""
    import home_runnables

    async def none(entity_id):
        return None

    monkeypatch.setattr(home_runnables, "light_members", none)
    lamps["wire"].posts.clear()
    assert _send_as(KID, {"entity_id": GLOW, "action": "turn_on"}) == "refused:adults_only"
    assert lamps["wire"].posts == [] and lamps["persons"][-1][0] == "scene.lights.adults"


def test_an_area_command_is_an_adults_and_several_lights_are_all_or_nothing(lamps):
    """An area command (no device named one by one) is an adult's only: main's adults-only check (``home_opening``: a command
    that names no target) refuses it for the child before any kernel ask, nothing sent. "Turn on the lamps" said by the child names the adults-only study lamp with the hall lamp: the kernel is asked about
    ALL before any is sent (``home_control.ask_all``), refuses the study lamp (the asking stops there), and NEITHER is switched; the adult switches
    both. (The quiet-first rule sends nothing here: turning a lamp ON is never quiet.)"""
    lamps["wire"].posts.clear()
    area = {"entity_id": HALL_LAMP, "action": "turn_on", "data": {"area_id": "demo_upstairs"}}
    asked = len(lamps["persons"])
    assert _send_as(KID, area) == "refused:adults_only_check" and lamps["wire"].posts == []      # main's rule refuses it first
    assert len(lamps["persons"]) == asked                                                         # never even asked
    assert _as(KID, "turn on the lamps") == REFUSED
    assert lamps["wire"].posts == []
    assert ("light.on.adults", KID) in lamps["persons"]          # the study lamp was asked about, and refused, before any send
    assert _as(ADULT, "turn on the lamps") == "Turned 2 devices on."
    assert sorted(p["entity_id"] for p in lamps["wire"].posts) == [HALL_LAMP, STUDY]



def test_the_bridge_is_asked_to_check_limits_only_with_the_home_door_on(panel, monkeypatch):
    """Review 5 December: the bridge's climate pre-read now runs only when the caller asks (``check_limits``). Zoe asks only
    while her home door is on; with it off the payload is main's exactly (no ask, no extra read on the bridge)."""
    assert _say("set the den air con to 21") and panel["wire"].checked == [DEN]
    panel["wire"].checked.clear()
    monkeypatch.delenv("ZOE_OS_HOME")
    _say("set the den air con to 22")
    assert panel["wire"].checked == []


def test_a_mixed_off_switches_off_what_the_speaker_may_and_names_the_rest(lamps):
    """Owner 2026-12-05 ("every device"): "turn off the lamps" said by the child, with the hall lamp for everyone and the study lamp
    for adults: the hall lamp goes off and only the study lamp is refused, by name. ON stays all-or-nothing
    (``test_an_area_command_is_an_adults_and_several_lights_are_all_or_nothing``)."""
    lamps["wire"].posts.clear()
    out = _as(KID, "turn off the lamps")
    assert [p["entity_id"] for p in lamps["wire"].posts] == [HALL_LAMP]
    assert out.startswith("Turned 1 of 2 devices off.") and "can't switch off" in out, out
