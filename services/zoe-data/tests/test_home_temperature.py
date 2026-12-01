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

import pytest

import action_doors
import home_control
import home_devices
import home_opening
import kernel_door
import os_shadow
import smart_home_service
from skybridge_service import SkybridgeIntent, classify_skybridge_intent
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
    i = classify_skybridge_intent(said, None)
    assert i is not None and (i.domain, i.action, i.query) == ("smart_home", action, "heating"), said
    assert smart_home_service._tokens("the heating") == ["aircon"]          # the heating is the climate class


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

    def __init__(self, monkeypatch, devices, rooms=None):
        self.sent: list = []

        async def list_devices():
            return [dict(d) for d in devices]

        async def list_scenes():
            return []

        async def rooms_of(ids):
            return {k: v for k, v in (rooms or {}).items() if k in ids}

        async def post(path, payload, **asked):
            self.sent.append(payload)
            return {"message": "Successfully executed"}

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)
        monkeypatch.setattr(smart_home_service, "_ha_post", post)
        monkeypatch.setattr(smart_home_service, "_turn_refused", lambda what: False)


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
    assert h.sent == [] and out["spoken_summary"] == "I can't find a heater or air conditioner in the bedroom."


@pytest.mark.parametrize("said, sent", [("a bit warmer", 23.0), ("two degrees cooler", 20.0), ("turn the heating up", 23.0),
                                        ("half a degree cooler", 21.5), ("turn down the air con by 3 degrees", 19.0)])
def test_a_change_is_from_what_the_unit_is_set_to_now(monkeypatch, said, sent):
    h = _House(monkeypatch, [TWO[0]], ROOMS)
    out = _say(said)
    assert h.sent == [{"entity_id": DEN, "action": "set_temperature", "data": {"temperature": sent}}]
    assert out["spoken_summary"] == f"Set Den Unit to {sent:g} degrees."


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

    h = _House(monkeypatch, TWO, ROOMS)
    reply = asyncio.run(intent_router.execute_intent(intent_router.Intent("smart_home", {"action": "set", **slots}), "member-x"))
    assert h.sent == sent, reply
    if not sent:
        assert reply in ("Which room — the den or the loft?", "What temperature?"), reply


# ── 4. WHO: the one sender, the REAL kernel, and each device's setting ───────────────────────────────────────────────────────
class _Wire:
    """The bridge on the other side of ``home_control.send``: every POST is recorded, in order with every kernel ask."""

    def __init__(self, monkeypatch, events):
        self.posts: list = []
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
                wire.posts.append(json)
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

    async def ask(area, verb, person, **kw):
        events.append(("ask", verb))
        return await real_ask(area, verb, person, **kw)

    async def adult(user_id):                   # the account record says who is an adult (``manner_block.is_adult``)
        return user_id == ADULT

    monkeypatch.setattr(home_opening, "_adult", adult)
    monkeypatch.setattr(home_devices, "_read", rows)
    monkeypatch.setattr(os_shadow, "ask_door", ask)
    monkeypatch.setattr(smart_home_service, "_rooms_of", lambda ids: asyncio.sleep(0, {DEN: "Den"}))
    monkeypatch.setattr(smart_home_service, "_turn_refused", lambda what: False)

    async def list_devices():
        return [_unit(DEN, "Den Unit", target=22.0)]

    async def list_scenes():
        return []

    monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
    monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
    wire = _Wire(monkeypatch, events)
    try:
        yield {"proc": proc, "events": events, "setting": setting, "wire": wire, "state": state}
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
