"""Climate devices (an air conditioner, a thermostat) in home control: the spoken resolver, the sentence classifier, the dock's
temperature pin and the door's tables. Every entity id here is invented.

What must hold:
  * "the air con" / "the air conditioner" / "the air conditioning" are one word to the resolver, in a command and in a name;
  * a bare command takes the unit in the speaker's room, a named room wins, a tie is a question (the light's own rule);
  * a temperature, a mode or a fan speed is checked against what the UNIT says it takes, and nothing is sent otherwise;
  * a command that was not confirmed is never reported as done;
  * every climate service is a listed own-state service, becomes a ``heating`` verb, and is never "made first" nor "secure".
"""
from __future__ import annotations

import asyncio

import pytest

import action_doors
import home_devices
import home_opening
import smart_home_service

from routers import panel_config
from skybridge_service import ClimateIntent, SkybridgeIntent, classify_skybridge_intent

pytestmark = pytest.mark.ci_safe


def _unit(eid: str, name: str, **over):
    base = {"entity_id": eid, "name": name, "domain": "climate", "state": "cool", "on": True, "available": True,
            "dimmable": False, "brightness": None, "target": 23.0, "current": 25.0, "min": 18.0, "max": 30.0, "step": 0.5,
            "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"], "fan_modes": ["quiet", "low", "medium", "high", "auto"]}
    base.update(over)
    return base


def _lamp(eid: str, name: str):
    return {"entity_id": eid, "name": name, "domain": "light", "state": "on", "on": True, "available": True,
            "dimmable": True, "brightness": 200}


HOUSE = [
    _unit("climate.demo_a", "Attic Air Conditioner"),
    _unit("climate.demo_b", "Cellar Air Conditioner"),
    _lamp("light.demo_attic", "Attic Lamp"),
    {"entity_id": "switch.demo_plug", "name": "Porch Aircon Plug", "domain": "switch", "state": "off", "on": False,
     "available": True, "dimmable": False, "brightness": None},
]


# ── one word for an air conditioner (the CLIMATE matcher only; every other device keeps main's) ─────────────────

@pytest.mark.parametrize("said", ["air con", "aircon", "air-con", "air conditioner", "air conditioning", "Air Conditioner"])
def test_every_way_of_saying_it_is_one_token(said):
    assert smart_home_service._climate_tokens(f"the attic {said}") == ["attic", "aircon"]
    assert smart_home_service._tokens("the attic air con") == ["attic", "air", "con"]          # main's matcher: no fold


def test_plural_keeps_its_plural():
    assert smart_home_service._climate_tokens("all the air conditioners") == ["all", "aircons"]


# ── which unit ──────────────────────────────────────────────────────────────────
UNITS = [d for d in HOUSE if d["domain"] == "climate"]


def test_bare_command_with_several_units_is_a_question_without_a_room():
    targets, ambiguous = smart_home_service._climate_select(UNITS, "air con")
    assert ambiguous and {d["entity_id"] for d in targets} == {"climate.demo_a", "climate.demo_b"}


def test_bare_command_takes_the_unit_in_the_speakers_room():
    targets, ambiguous = smart_home_service._climate_select(UNITS, "air conditioning", {"climate.demo_b", "light.demo_attic"})
    assert not ambiguous and [d["entity_id"] for d in targets] == ["climate.demo_b"]


def test_a_named_room_wins_over_the_room_the_speaker_is_in():
    targets, ambiguous = smart_home_service._climate_select(UNITS, "attic air con", {"climate.demo_b"})
    assert not ambiguous and [d["entity_id"] for d in targets] == ["climate.demo_a"]


def test_a_named_room_never_lands_on_that_rooms_lamp(monkeypatch):
    """Through the REAL entry (the resolver, with a listing that holds the attic LAMP beside the two units): "the attic air
    con" goes to the attic UNIT, never to the attic lamp, and a room with no unit sends nothing. Control run:
    ``lamp_in_the_pool`` (``_resolve_climate_setting`` handing every device to the climate matcher) ties the lamp with the
    unit and asks instead: ``assert [] == [...climate.demo_a...]``."""
    b = _Bridge(monkeypatch, HOUSE)
    _ask(_set("set_temperature", "attic air con", degrees=22.0))
    assert b.sent == [("/devices/control", {"entity_id": "climate.demo_a", "action": "set_temperature",
                                            "data": {"temperature": 22.0}})]
    b = _Bridge(monkeypatch, HOUSE)
    _ask(_set("set_temperature", "garage air con", degrees=22.0))
    assert b.sent == []


def test_a_plug_named_an_air_conditioner_is_mains_to_resolve():
    """Review 2026-12-03 (flag-off parity, decided by what main RESOLVES): main's matcher still finds a plug named "Porch Aircon
    Plug" for "the air con"; the climate units are read only when main finds nothing."""
    plug_only = [HOUSE[3], HOUSE[2]]
    targets, _ = smart_home_service._select_targets(plug_only, "air con", "turn_on")
    assert [d["entity_id"] for d in targets] == ["switch.demo_plug"]


def test_plural_sweeps_the_class_and_only_the_class():
    targets, ambiguous = smart_home_service._climate_select(UNITS, "all air conditioners")
    assert not ambiguous and {d["entity_id"] for d in targets} == {"climate.demo_a", "climate.demo_b"}


def test_the_light_commands_are_untouched_by_the_new_class():
    targets, ambiguous = smart_home_service._select_targets(HOUSE, "light", "turn_off")
    assert not ambiguous and [d["entity_id"] for d in targets] == ["light.demo_attic"]


# ── a climate row as a device ───────────────────────────────────────────────────

def test_climate_row_reads_its_numbers_from_attributes_and_is_on_unless_off():
    row = {"entity_id": "climate.demo_a", "state": "heat", "attributes": {
        "friendly_name": "Attic Air Conditioner", "temperature": 21, "current_temperature": 19.5, "min_temp": 16,
        "max_temp": 30, "target_temp_step": 0.5, "hvac_modes": ["off", "heat"], "fan_modes": ["low"]}}
    d = smart_home_service._device_from_climate(row)
    assert (d["domain"], d["on"], d["target"], d["current"], d["min"], d["max"], d["step"]) == ("climate", True, 21.0, 19.5, 16.0, 30.0, 0.5)
    assert smart_home_service._device_from_climate({**row, "state": "off"})["on"] is False
    gone = smart_home_service._device_from_climate({**row, "state": "unavailable"})
    assert gone["on"] is False and gone["available"] is False


# ── settings: checked against the unit, honest about the outcome ───────────────

class _Bridge:
    """Stands in for the reads and the one send of a settings turn. ``answer``: what the bridge said (None = no answer)."""

    def __init__(self, monkeypatch, devices, answer="ok", timed_out=False, rooms=None):
        self.sent = []

        async def rooms_of(ids):
            return {k: v for k, v in (rooms or {}).items() if k in ids}

        async def list_devices(climate=False):
            return [dict(d) for d in devices]

        async def list_scenes():
            return []

        async def post(path, payload, **asked):
            self.sent.append((path, payload))
            if timed_out:
                smart_home_service._TIMED_OUT.get().append(path)
                return None
            return {"message": "Successfully executed"} if answer == "ok" else None

        async def not_refused(*a, **k):
            return False

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_ha_post", post)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)

        async def climate_devices():
            return [dict(d) for d in devices if d.get("domain") == "climate"]

        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
        monkeypatch.setattr(smart_home_service, "_turn_refused", lambda what: False)
        monkeypatch.setattr(home_opening, "refused", not_refused)


def _ask(intent, room=None):
    return asyncio.run(smart_home_service.resolve_smart_home(intent, room))


def _set(action, query="", **fields):
    return ClimateIntent(domain="smart_home", action=action, query=query, **fields)


def test_temperature_goes_to_the_one_unit_in_the_room(monkeypatch):
    b = _Bridge(monkeypatch, HOUSE)
    out = _ask(_set("set_temperature", "air con", degrees=24.0), {"climate.demo_b"})
    assert b.sent == [("/devices/control", {"entity_id": "climate.demo_b", "action": "set_temperature", "data": {"temperature": 24.0}})]
    assert out["spoken_summary"] == "Set Cellar Air Conditioner to 24 degrees." and out["controlled_entities"] == ["climate.demo_b"]


def test_temperature_with_no_room_and_several_units_asks_and_sends_nothing(monkeypatch):
    b = _Bridge(monkeypatch, HOUSE, rooms={"climate.demo_a": "Attic", "climate.demo_b": "Cellar"})
    out = _ask(_set("set_temperature", "", degrees=24.0, device_unverified=True))
    assert b.sent == [] and out["spoken_summary"] == "Which room — the attic or the cellar?" and "Porch" not in out["spoken_summary"]
    b = _Bridge(monkeypatch, HOUSE)                     # no room table, and "cellar" is no room word: asked by name instead
    out = _ask(_set("set_temperature", "", degrees=24.0, device_unverified=True))
    assert b.sent == [] and out["spoken_summary"] == "Which one — Attic Air Conditioner or Cellar Air Conditioner?"


@pytest.mark.parametrize("degrees, sent, said", [(5.0, 18.0, "That's as cool as it goes. "), (17.5, 18.0, "That's as cool as it goes. "),
                                                 (30.5, 30.0, "That's as warm as it goes. "), (99.0, 30.0, "That's as warm as it goes. ")])
def test_temperature_outside_the_units_range_is_clamped_to_it_and_says_so(monkeypatch, degrees, sent, said):
    """The owner's brief (2026-12-01): clamp to the unit's own min / max and say so. Control run: ``no_clamp`` (the range
    check left to ``checked_climate_setting`` alone) answers "goes from 18 to 30" and sends nothing."""
    b = _Bridge(monkeypatch, [HOUSE[0]])
    out = _ask(_set("set_temperature", "air con", degrees=degrees))
    assert b.sent == [("/devices/control", {"entity_id": "climate.demo_a", "action": "set_temperature", "data": {"temperature": sent}})]
    assert out["spoken_summary"] == f"{said}Set Attic Air Conditioner to {sent:g} degrees."


def test_temperature_is_snapped_to_the_units_step(monkeypatch):
    b = _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", step=1.0)])
    _ask(_set("set_temperature", "air con", degrees=22.5))
    assert b.sent[0][1]["data"] == {"temperature": 23.0}      # a half rounds UP, as the panel's own dial does (``_tsnap``)


@pytest.mark.parametrize("low, high, step, asked, sent", [
    (17, 30, 2, 20, 21), (17, 30, 2, 19.9, 19), (17, 30, 2, 18, 19), (17, 30, 2, 17, 17), (17, 30, 2, 30, 29),
    (17, 30, 2, 29.5, 29),
    (17, 31, 2, 17, 17), (17, 31, 2, 31, 31), (17, 31, 2, 21, 21),          # the reviewer's own unit: both ends, and 21
    (18, 30, 0.5, 21.2, 21.0), (18, 30, 0.5, 21.25, 21.5), (18, 30, 0.5, 18.1, 18.0), (18, 30, 0.5, 30, 30),
    (16, 30, 1, 22.5, 23), (16, 30, 1, 22.4, 22), (16, 30, 1, 16, 16),
    (16, 30, None, 22.37, 22.37), (16, 30, 0, 22.37, 22.37),
])
def test_the_step_grid_starts_at_the_units_minimum(low, high, step, asked, sent):
    """Review 1 December (F3): a unit with min 17 and step 2 takes 17, 19, 21 ... 29, never 18, 20 or 30. THE ONE step rule
    (``snap_degrees``) anchors the grid at the unit's minimum, rounds a half up and stays inside the range; no step sends the
    value as said. Control run: ``grid_from_zero`` (``round(v / step) * step``, the code before this review) -> the min-17
    rows send 20, 18 and 30: fails."""
    unit = _unit("climate.demo_a", "Attic Air Conditioner", min=low, max=high, step=step)
    assert smart_home_service.checked_climate_setting(unit, "set_temperature", asked) == (sent, "")
    assert smart_home_service.snap_degrees(asked, low, high, step) == sent


def test_a_change_beyond_the_top_of_the_grid_is_the_highest_value_the_unit_takes(monkeypatch):
    """Min 17, max 30, step 2: "warmer" from 28 is 29 (the top of its grid), said as as warm as it goes; from 29 it is
    already there and nothing is sent."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", min=17.0, max=30.0, step=2.0, target=28.0)])
    out = _ask(_set("set_temperature", "air con", delta=3.0))
    assert b.sent[0][1]["data"] == {"temperature": 29.0} and out["spoken_summary"].startswith("That's as warm as it goes.")
    b = _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", min=17.0, max=30.0, step=2.0, target=29.0)])
    out = _ask(_set("set_temperature", "air con", delta=1.0))
    assert b.sent == [] and out["spoken_summary"] == "Attic Air Conditioner is already as warm as it goes, 29 degrees."


def test_a_unit_that_is_off_is_said_to_be_off(monkeypatch):
    _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", state="off", on=False)])
    out = _ask(_set("set_temperature", "air con", degrees=22.0))
    assert out["spoken_summary"] == "Set Attic Air Conditioner to 22 degrees. It's off at the moment."


def test_an_unanswered_setting_is_never_reported_as_done(monkeypatch):
    _Bridge(monkeypatch, [HOUSE[0]], timed_out=True)
    out = _ask(_set("set_temperature", "air con", degrees=22.0))
    assert "can't tell yet" in out["spoken_summary"] and "controlled_entities" not in out


def test_a_refused_or_failed_setting_is_never_reported_as_done(monkeypatch):
    _Bridge(monkeypatch, [HOUSE[0]], answer=None)
    out = _ask(_set("set_hvac_mode", "air con", setting="heat"))
    assert out["spoken_summary"] == "I couldn't reach Attic Air Conditioner." and "controlled_entities" not in out


def test_mode_and_fan_reach_the_bridge_under_their_own_field(monkeypatch):
    b = _Bridge(monkeypatch, [HOUSE[0]])
    assert _ask(_set("set_hvac_mode", "air con", setting="heat"))["spoken_summary"] == "Set Attic Air Conditioner to heat."
    assert _ask(_set("set_fan_mode", "air con", setting="low"))["spoken_summary"] == "Set the fan on Attic Air Conditioner to low."
    assert [p["data"] for _, p in b.sent] == [{"hvac_mode": "heat"}, {"fan_mode": "low"}]


def test_a_mode_the_unit_does_not_list_is_said_and_never_sent(monkeypatch):
    b = _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", modes=["off", "cool"])])
    out = _ask(_set("set_hvac_mode", "air con", setting="heat"))
    assert b.sent == [] and out["spoken_summary"] == "Attic Air Conditioner has these modes: off, cool."


def test_a_unit_that_spells_its_settings_its_own_way_is_sent_its_own_spelling(monkeypatch):
    """Review 1 December (F1): Home Assistant hands each unit's lists over as the unit spells them ("Low", "Auto", "Eco"). What
    was said is matched without regard to case, and the unit's EXACT value is sent (the bridge checks it against the same list,
    exactly). Zoe says it in lower case. Control run: ``lowered_list`` (the listing lower-casing the lists, the code before this
    review) -> ``fan_mode`` "low" is sent where the unit listed "Low": the payload assertion fails."""
    row = {"entity_id": "climate.demo_a", "state": "cool", "attributes": {
        "friendly_name": "Attic Air Conditioner", "temperature": 22, "min_temp": 16, "max_temp": 30, "target_temp_step": 1,
        "hvac_modes": ["off", "Cool", "HEAT"], "fan_modes": ["Low", "Medium", "Auto"], "preset_modes": ["Eco", "Boost"],
        "swing_modes": ["Off", "Vertical"]}}
    unit = smart_home_service._device_from_climate(row)
    assert unit["fan_modes"] == ["Low", "Medium", "Auto"] and unit["modes"] == ["off", "Cool", "HEAT"]
    b = _Bridge(monkeypatch, [unit])
    said = [_ask(_set(a, "air con", setting=v))["spoken_summary"] for a, v in
            (("set_fan_mode", "low"), ("set_hvac_mode", "heat"), ("set_preset_mode", "ECO"), ("set_swing_mode", "vertical"))]
    assert [p["data"] for _, p in b.sent] == [{"fan_mode": "Low"}, {"hvac_mode": "HEAT"}, {"preset_mode": "Eco"},
                                             {"swing_mode": "Vertical"}]
    assert said == ["Set the fan on Attic Air Conditioner to low.", "Set Attic Air Conditioner to heat.",
                    "Set Attic Air Conditioner to eco mode.", "Set the swing on Attic Air Conditioner to vertical."]
    b.sent.clear()
    out = _ask(_set("set_fan_mode", "air con", setting="turbo"))
    assert b.sent == [] and out["spoken_summary"] == "Attic Air Conditioner has these fan speeds: low, medium, auto."


def test_a_plug_named_an_air_conditioner_takes_no_temperature(monkeypatch):
    b = _Bridge(monkeypatch, [HOUSE[3]])
    out = _ask(_set("set_temperature", "air con", degrees=22.0))
    assert b.sent == [] and out["spoken_summary"] == "I can't find a heater or air conditioner to adjust."


def test_the_temperature_with_no_climate_device_is_not_zoes_turn(monkeypatch):
    b = _Bridge(monkeypatch, [HOUSE[2]])
    out = _ask(_set("set_temperature", "", degrees=22.0, device_unverified=True))
    assert out["handled"] is False and b.sent == []


def test_an_offline_unit_is_said_to_be_offline_and_nothing_is_sent(monkeypatch):
    b = _Bridge(monkeypatch, [_unit("climate.demo_a", "Attic Air Conditioner", state="unavailable", on=False, available=False)])
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 0.0)     # the one re-read finds it still away
    out = _ask(_set("set_temperature", "air con", degrees=22.0))
    assert b.sent == [] and out["spoken_summary"] == "Attic Air Conditioner isn't connected right now, so I haven't changed anything."


# ── the sentence classifier ─────────────────────────────────────────────────────

@pytest.mark.parametrize("said,action,query", [
    ("turn on the air con", "turn_on", "air con"),
    ("turn off the air conditioning", "turn_off", "air conditioning"),
    ("turn the attic air conditioner off", "turn_off", "attic air conditioner"),
])
def test_switching_an_air_conditioner_is_a_device_command(said, action, query):
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.query) == ("smart_home", action, query), said


@pytest.mark.parametrize("said,query,degrees,loose", [
    ("set the air con to 24", "air con", 24.0, False),
    ("set the air conditioning to 22 degrees", "air conditioning", 22.0, False),
    ("can you turn the attic air conditioner down to 21.5 degrees please", "attic air conditioner", 21.5, False),
    ("set the temperature to 23", "", 23.0, True),
    ("set the attic temperature to 23 degrees celsius", "attic", 23.0, True),
])
def test_a_temperature_command(said, query, degrees, loose):
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.query, i.degrees, i.device_unverified) == (
        "smart_home", "set_temperature", query, degrees, loose), said


@pytest.mark.parametrize("said,action,setting", [
    ("put the air con on heat", "set_hvac_mode", "heat"),
    ("set the air conditioner to cooling mode", "set_hvac_mode", "cool"),
    ("switch the air con to fan only", "set_hvac_mode", "fan_only"),
    ("set the air con to auto", "set_hvac_mode", "auto"),
    ("set the air con fan to low", "set_fan_mode", "low"),
    ("put the attic air conditioner fan speed on high", "set_fan_mode", "high"),
])
def test_a_mode_or_fan_command(said, action, setting):
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.setting) == ("smart_home", action, setting), said


@pytest.mark.parametrize("said", [
    "i set the air con to 24 earlier",           # a report
    "don't set the air con to 24",               # a negation
    "what is the air con set to",                # a question
    "set the air con to 24 and tell me a joke",  # more was asked: not the whole utterance
    "set the lights to 80 percent",              # brightness keeps its own rule
    "set a timer to 24 minutes",
])
def test_these_are_not_climate_settings(said):
    i = classify_skybridge_intent(said, None)
    assert i is None or i.action not in smart_home_service.CLIMATE_SETTINGS, said


# ── the dock's temperature pin ──────────────────────────────────────────────────

def _climate_entity(state="cool"):
    return {"entity_id": "climate.demo_a", "state": state, "attributes": {
        "friendly_name": "Attic Air Conditioner", "temperature": 23, "current_temperature": 25, "min_temp": 18,
        "max_temp": 30, "target_temp_step": 0.5}}


def test_a_climate_pin_is_a_temp_pin_that_writes_set_temperature():
    pin = panel_config._resolve_one("climate.demo_a", "climate.demo_a", "Attic", {"climate.demo_a": _climate_entity()})
    assert (pin["kind"], pin["write_action"]) == ("temp", "set_temperature")
    assert (pin["state"], pin["setpoint"], pin["min"], pin["max"], pin["step"], pin["available"]) == (25, 23, 18, 30, 0.5, True)


def test_a_number_pin_still_writes_set_value_with_its_own_bounds():
    number = {"entity_id": "input_number.demo", "state": "21", "attributes": {"min": 10, "max": 28, "step": 1}}
    pin = panel_config._resolve_one("input_number.demo", "input_number.demo", "Heat", {"input_number.demo": number})
    assert (pin["kind"], pin["write_action"], pin["min"], pin["max"], pin["step"], pin["setpoint"]) == ("temp", "set_value", 10, 28, 1, "21")


def test_a_climate_pin_with_home_assistant_offline_keeps_its_write_action():
    pin = panel_config._resolve_one("climate.demo_a", "climate.demo_a", "Attic", None)
    assert (pin["kind"], pin["write_action"], pin["available"]) == ("temp", "set_temperature", False)


def test_an_unavailable_unit_dims_its_pin():
    pin = panel_config._resolve_one("climate.demo_a", "climate.demo_a", "Attic", {"climate.demo_a": _climate_entity("unavailable")})
    assert pin["available"] is False


# ── the door's tables ───────────────────────────────────────────────────────────

CLIMATE_SERVICES = ("set_temperature", "set_hvac_mode", "set_fan_mode", "set_swing_mode", "set_preset_mode")


@pytest.mark.parametrize("service", (*CLIMATE_SERVICES, "turn_on", "turn_off"))
def test_every_climate_service_is_a_listed_own_state_service(service):
    assert not home_opening.unlisted("climate.demo_a", service, {"temperature": 22})
    assert not home_opening.opens("climate.demo_a", service)


def test_an_unheard_of_climate_service_is_not_listed():
    assert home_opening.unlisted("climate.demo_a", "set_something_new", None)


@pytest.mark.parametrize("service,act", [*((s, "set") for s in CLIMATE_SERVICES), ("turn_on", "on"), ("turn_off", "off")])
def test_a_climate_command_is_a_heating_verb_never_quiet_never_secure(monkeypatch, service, act):
    async def facts(ids, db=None):
        return {i: home_devices.settle(i) for i in ids}

    monkeypatch.setattr(home_devices, "facts", facts)
    verb, target = asyncio.run(action_doors.home_command(
        "/devices/control", {"entity_id": "climate.demo_a", "action": service, "data": {"temperature": 22}}))
    assert (verb, target) == (f"heating.{act}.adults", "climate.demo_a")
    assert not action_doors.home_quiet(verb, target) and not action_doors.home_secure(verb)
    assert not action_doors.restricted_may(verb, None, target), "the restricted level has nothing to do with heating"


def test_a_named_room_that_cannot_be_checked_sends_nothing(monkeypatch):
    """Review 5 December: a failed room-table read was taken as "no room assigned", so ONE generically named unit (saved in
    another room) was set by "set the bedroom to 22" without a question. Unreadable is now its own answer: nothing is sent,
    said plainly. Control run: ``_rooms_of`` answering {} on the failure (the old behaviour) sends the temperature."""
    unit = dict(HOUSE[0], name="Unit A")
    b = _Bridge(monkeypatch, [unit])

    async def unreadable(ids):
        return None

    monkeypatch.setattr(smart_home_service, "_rooms_of", unreadable)
    out = _ask(_set("set_temperature", "bedroom", degrees=22.0, device_unverified=True))
    assert b.sent == [] and out["spoken_summary"] == smart_home_service.ROOMS_UNREADABLE


@pytest.mark.parametrize("query, fields", [("freezer", {"degrees": 18.0}), ("soup", {"delta": 1.0})])
def test_words_that_name_no_room_and_no_unit_never_reach_the_one_unit(monkeypatch, query, fields):
    """Review 5 December: with ONE unplaced unit, "set the freezer to 18" and "make the soup warmer" adjusted it - the
    fallback to the only unit took any words. It now takes only a ROOM that matched no unit; anything else is not Zoe's
    climate and goes on to the brain (handled False), nothing sent. Control run: the ``names_a_room`` test dropped from
    ``_climate_targets`` -> the unit is set."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_unit", "Unit A")])
    out = _ask(_set("set_temperature", query, device_unverified=True, **fields))
    assert b.sent == [] and out["handled"] is False


def test_a_named_room_still_reaches_the_one_unplaced_unit(monkeypatch):
    b = _Bridge(monkeypatch, [_unit("climate.demo_unit", "Unit A")])
    out = _ask(_set("set_temperature", "bedroom", degrees=22.0, device_unverified=True))
    assert b.sent and b.sent[0][1]["data"] == {"temperature": 22.0} and out["handled"] is True


def test_a_small_change_on_a_coarse_grid_still_moves_one_step(monkeypatch):
    """Review 5 December: min 17, step 2, set to 21: "a bit cooler" computed 20, which snapped back to 21 - the reply said it
    was set and nothing changed. A change smaller than the step now moves one step in the asked direction."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_unit", "Unit A", min=17.0, max=31.0, step=2.0, target=21.0)])
    _ask(_set("set_temperature", "air con", delta=-1.0))
    assert b.sent[-1][1]["data"] == {"temperature": 19.0}
    _ask(_set("set_temperature", "air con", delta=1.0))
    assert b.sent[-1][1]["data"] == {"temperature": 23.0}


def test_a_room_word_in_another_units_name_is_never_this_room(monkeypatch):
    """Review 5 December (3): with no saved rooms, "set the living room to 21" picked "Dining Room Air Con" (the shared
    token "room"). A unit whose name puts it in ANOTHER room is never the named room's: nothing in the living room, so it asks."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_dining", "Dining Room Air Con")])
    out = _ask(_set("set_temperature", "living room", degrees=21.0, device_unverified=True))
    assert b.sent == [] and out["handled"] is True


def test_a_full_device_name_with_a_room_word_still_reaches_that_unit(monkeypatch):
    """Review 5 December (4): the room-only filter dropped "Bedroom Left Air Con" for "set the bedroom left air con to 22" (its
    name holds a room word plus 'left'). The filter now applies only when the words are a room and nothing else."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_bl", "Bedroom Left Air Con")])
    _ask(_set("set_temperature", "bedroom left air con", degrees=22.0))
    assert b.sent and b.sent[-1][1]["entity_id"] == "climate.demo_bl"


def test_a_partial_name_with_another_rooms_word_never_reaches_that_unit(monkeypatch):
    """Review 5 December (5): "set the living room left air con to 22" selected "Dining Room Air Con" (the shared word "room").
    A matched unit known to be in a DIFFERENT room than the one named is dropped; nothing in the living room, so it asks."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_dining", "Dining Room Air Con")])
    _ask(_set("set_temperature", "living room left air con", degrees=22.0, device_unverified=True))
    assert b.sent == []          # never the dining-room unit (asked or handed on, nothing is sent)


def test_the_longest_saved_room_name_wins(monkeypatch):
    """Review 5 December (6): with saved rooms "Bedroom" and "Guest Bedroom", "set the guest bedroom left air con to 22" took the
    first substring ("Bedroom") and dropped the guest-bedroom unit. The longest whole-word room name wins."""
    units = [_unit("climate.demo_bed", "Bedroom Air Con"), _unit("climate.demo_gbl", "Guest Bedroom Left Air Con")]
    b = _Bridge(monkeypatch, units, rooms={"climate.demo_bed": "Bedroom", "climate.demo_gbl": "Guest Bedroom"})
    _ask(_set("set_temperature", "guest bedroom left air con", degrees=22.0))
    assert b.sent and b.sent[-1][1]["entity_id"] == "climate.demo_gbl"


_FEATURES = ("Economy mode", "Powerful mode", "Minimum heat", "Outdoor low noise", "Vertical swing")


def _fglair_house():
    """The live house of 2026-12-04: one Fujitsu unit plus the integration's five FEATURE switches named after it."""
    unit = _unit("climate.ac_uty_demo", "Bedroom Air Conditioner", state="off", on=False)
    feats = [{"entity_id": f"switch.ac_uty_demo_{n.lower().replace(' ', '_')}", "name": f"Bedroom Air Conditioner {n}",
              "domain": "switch", "state": "off", "on": False, "available": True, "dimmable": False, "brightness": None}
             for n in _FEATURES]
    return [unit] + feats


@pytest.mark.parametrize("said", ["turn on the air con", "turn on the air conditioner", "turn the air on",
                                  "turn on the bedroom air conditioner"])
def test_turning_on_the_air_con_reaches_the_unit_not_its_feature_switches(monkeypatch, said):
    """The panel, 2026-12-04: "turn on the air con" answered "Which one - Bedroom Air Conditioner Economy mode, ... Powerful mode,
    ...?" and sent nothing, twice: the on/off lookup matched the integration's FEATURE switches (named after the unit) and the
    unit itself was never a target. Now the unit is meant when every match is its own feature switch and no feature is named.
    Control run: the feature-owner step removed -> the which-one question again."""
    b = _Bridge(monkeypatch, _fglair_house())
    out = _ask(classify_skybridge_intent(said, None))
    assert b.sent and b.sent[-1][1]["entity_id"] == "climate.ac_uty_demo", out["spoken_summary"]
    assert "Which one" not in out["spoken_summary"]


def test_naming_a_feature_keeps_that_feature_switch(monkeypatch):
    b = _Bridge(monkeypatch, _fglair_house())
    _ask(classify_skybridge_intent("turn on the air con economy mode", None))
    assert b.sent and b.sent[-1][1]["entity_id"] == "switch.ac_uty_demo_economy_mode"


def test_switches_that_share_a_non_climate_name_never_cost_a_climate_read(monkeypatch):
    """The redirect's one climate read happens only when the shared name itself says air conditioner / heat pump: two "Air
    Purifier" switches keep main's requests exactly (no climate listing)."""
    reads = []
    purifiers = [{"entity_id": f"switch.air_purifier_{s}", "name": f"Air Purifier {s.title()}", "domain": "switch", "state": "off",
                  "on": False, "available": True, "dimmable": False, "brightness": None} for s in ("left", "right")]
    b = _Bridge(monkeypatch, purifiers)

    async def counted():
        reads.append(1)
        return []

    monkeypatch.setattr(smart_home_service, "_climate_devices", counted)
    _ask(classify_skybridge_intent("turn on the air purifier", None))
    assert reads == []


def test_the_redirect_never_switches_a_unit_saved_in_another_room(monkeypatch):
    """Review 5 December (7): "turn on the bedroom air conditioner" with that unit saved in the Study redirected to it without a
    question. The redirect now checks the unit's saved room against the room the words name: a different room asks."""
    b = _Bridge(monkeypatch, _fglair_house(), rooms={"climate.ac_uty_demo": "Study"})
    out = _ask(classify_skybridge_intent("turn on the bedroom air conditioner", None))
    assert b.sent == [] and "Which one" in out["spoken_summary"]


@pytest.mark.parametrize("said", ["set the air fryer to 18", "make the air fryer warmer"])
def test_a_word_outside_the_units_name_is_another_device(monkeypatch, said):
    """Review 5 December (8): with a unit named "Air Conditioner" (id climate.air_conditioner), "the air fryer" scored on the
    shared "air" and changed the unit. Every word beyond the climate nouns must be in the unit's name."""
    b = _Bridge(monkeypatch, [_unit("climate.air_conditioner", "Air Conditioner")])
    out = _ask(classify_skybridge_intent(said, None))
    assert b.sent == [], out.get("spoken_summary")


def test_the_redirect_costs_exactly_one_climate_read(monkeypatch):
    """Owner 2026-12-05: the feature-switch redirect may make ONE climate read (the after-send refresh stays main's listing)."""
    reads = []
    house = _fglair_house()
    b = _Bridge(monkeypatch, [d for d in house if d["domain"] != "climate"])

    async def counted():
        reads.append(1)
        return [house[0]]

    async def listing(climate=False):
        if climate:
            reads.append("listing")
        return [dict(d) for d in house if d["domain"] != "climate"]

    monkeypatch.setattr(smart_home_service, "_climate_devices", counted)
    monkeypatch.setattr(smart_home_service, "list_devices", listing)
    _ask(classify_skybridge_intent("turn on the air con", None))
    assert b.sent and b.sent[-1][1]["entity_id"] == "climate.ac_uty_demo" and reads == [1], reads


def test_a_room_word_plus_another_noun_is_not_the_rooms_unit(monkeypatch):
    """Review 5 December (9): with one unplaced unit, "set the kitchen freezer to 18" changed it ("kitchen" is a room word). The
    fallback to the only unit takes words that are ONLY a room; anything more is handed on, nothing sent."""
    b = _Bridge(monkeypatch, [_unit("climate.demo_unit", "Unit A")])
    out = _ask(_set("set_temperature", "kitchen freezer", degrees=18.0, device_unverified=True))
    assert b.sent == [] and out["handled"] is False
    _ask(_set("set_temperature", "kitchen", degrees=22.0, device_unverified=True))
    assert b.sent and b.sent[-1][1]["entity_id"] == "climate.demo_unit"


@pytest.mark.parametrize("said, climate", [("make the soup warmer", False), ("make the kitchen freezer cooler", False),
                                           ("make the bedroom warmer", True), ("make it a bit warmer", True),
                                           ("make the air con cooler", True), ("make my study warmer", True)])
def test_a_relative_change_is_a_climate_command_only_for_a_room_or_a_climate_word(said, climate):
    """Review 5 December (10): "make the soup warmer" was classified as a climate command and waited on the home hub's listing
    before going to the brain. A relative change is classified only when its words are a climate device, the temperature, ONLY
    a room, or nothing at all."""
    i = classify_skybridge_intent(said, None)
    assert (i is not None and i.action == "set_temperature") is climate, (said, i)


def test_heating_pad_switches_never_cost_a_climate_read(monkeypatch):
    """Review 5 December (12): two "Heating Pad Low/High" switches share a stem with "heating" in it; the redirect's read is
    only for a stem that names an air conditioner / heat pump, so they keep main's requests."""
    reads = []
    pads = [{"entity_id": f"switch.heating_pad_{s}", "name": f"Heating Pad {s.title()}", "domain": "switch", "state": "off",
             "on": False, "available": True, "dimmable": False, "brightness": None} for s in ("low", "high")]
    _Bridge(monkeypatch, pads)

    async def counted():
        reads.append(1)
        return []

    monkeypatch.setattr(smart_home_service, "_climate_devices", counted)
    _ask(classify_skybridge_intent("turn on the heating pad", None))
    assert reads == []


def test_a_saved_room_name_is_a_room_for_a_relative_change(monkeypatch):
    """Review 5 December (13): "make the studio warmer" with a saved room "Studio" went to the brain (the classifier knew only the
    fixed room words). The household's saved room names seen at the last room read count as rooms."""
    monkeypatch.setattr(smart_home_service, "_KNOWN_ROOMS", {"studio"})
    i = classify_skybridge_intent("make the studio warmer", None)
    assert i is not None and i.action == "set_temperature" and i.query == "studio"
    monkeypatch.setattr(smart_home_service, "_KNOWN_ROOMS", set())
    assert classify_skybridge_intent("make the studio warmer", None) is None


def test_the_redirect_never_picks_a_unit_whose_name_puts_it_in_another_room(monkeypatch):
    """Review 5 December (15): with no saved room, "turn on the living room air conditioner" redirected to "Dining Room Air
    Conditioner" through its feature switches. The unit's name-derived room counts when nothing is saved."""
    unit = _unit("climate.dining_ac", "Dining Room Air Conditioner", state="off", on=False)
    feats = [{"entity_id": f"switch.dining_ac_{n}", "name": f"Dining Room Air Conditioner {n.title()}", "domain": "switch",
              "state": "off", "on": False, "available": True, "dimmable": False, "brightness": None} for n in ("economy", "powerful")]
    b = _Bridge(monkeypatch, [unit] + feats)
    _ask(classify_skybridge_intent("turn on the living room air conditioner", None))
    assert b.sent == [], b.sent


@pytest.mark.parametrize("said, sent", [("turn on the studio air conditioner", False), ("turn on the den air conditioner", True),
                                        ("turn on the air conditioner", True)])
def test_the_redirect_never_picks_a_unit_for_a_custom_room_it_is_not_in(monkeypatch, said, sent):
    """Review 5 December (16): with saved rooms Studio and Den, "turn on the studio air conditioner" redirected to the Den unit
    ("studio" is not a fixed room word, so nothing was compared). Every word beyond the climate nouns must be in the unit's name or
    its saved room; anything unverified keeps main's question."""
    unit = _unit("climate.unit_b", "Air Conditioner", state="off", on=False)
    feats = [{"entity_id": f"switch.air_conditioner_{n}", "name": f"Air Conditioner {n.title()}", "domain": "switch",
              "state": "off", "on": False, "available": True, "dimmable": False, "brightness": None} for n in ("economy", "powerful")]
    b = _Bridge(monkeypatch, [unit] + feats, rooms={"climate.unit_b": "Den"})
    out = _ask(classify_skybridge_intent(said, None))
    assert bool(b.sent) is sent, (said, b.sent, out.get("spoken_summary"))
    if sent:
        assert b.sent[-1][1]["entity_id"] == "climate.unit_b"
