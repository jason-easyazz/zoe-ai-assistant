"""Air con by voice and typed chat, reliably (ability check, 2026-12-21). One block per fix, each driving the REAL parse, gate and
resolver against a fake home hub (only the hub's listings and its one send are faked):

  1. a whole-utterance on / off that NAMES its device is not vetoed by a "chat" router verdict (the Skybridge gate and the typed
     keyword gate), while a sentence that only talks about switching something keeps the veto; who may switch it is unchanged;
  2. "start / stop / shut off / kill the air con", a temperature in words, "fan mode";
  3. typed "put the air con on" switches the unit (it was a list add); "put milk on the list" stays a list add;
  4. a unit that reads ``unavailable`` is read ONCE more after a short wait (never blocking the event loop): back = the command
     goes through; still away = one plain sentence and nothing sent;
  5. "what's the temperature in the house" is the unit's MEASURED temperature, never its set point.

Every device, entity id, room and person here is invented.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

import fast_tiers
import home_control
import intent_router
import kernel_door
import panel_principal
import skybridge_service
import smart_home_service

pytestmark = pytest.mark.ci_safe

UNIT = "climate.test_unit_q"
USER = "member-ac-reliable"
NAME = "Quill Air Conditioner"


def _unit(**over):
    base = {"entity_id": UNIT, "name": NAME, "domain": "climate", "state": "cool", "on": True, "available": True,
            "dimmable": False, "brightness": None, "target": 22.5, "current": 24.0, "min": 16.0, "max": 30.0, "step": 0.5,
            "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"], "fan_modes": ["low", "medium", "high", "auto"]}
    base.update(over)
    return base


LAMP = {"entity_id": "light.test_reading_lamp", "name": "Reading Lamp", "domain": "light", "state": "off", "on": False,
        "available": True, "dimmable": True, "brightness": 0}
OFFLINE = {"state": "unavailable", "on": False, "available": False}


class _Hub:
    """The home hub, faked: each listing returns the NEXT state in ``states`` (the last one repeats), and every command the turn
    SENDS is recorded (``_ha_post``, the one sender's far edge)."""

    def __init__(self, monkeypatch, *states, send_ok=True, real_post=False):
        self.states = [list(s) for s in states]
        self.reads = 0
        self.sent: list = []

        def now():
            return self.states[min(self.reads, len(self.states) - 1)]

        async def list_devices(climate=False):
            devices = now()
            self.reads += 1
            return [dict(d) for d in devices if climate or d.get("domain") != "climate"]

        async def climate_devices():
            devices = now()
            self.reads += 1
            return [dict(d) for d in devices if d.get("domain") == "climate"]

        async def list_scenes():
            return []

        async def rooms_of(ids):
            return {}

        async def post(path, payload, **asked):
            self.sent.append(payload)
            return {"message": "Successfully executed"} if send_ok else None

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)
        if not real_post:
            monkeypatch.setattr(smart_home_service, "_ha_post", post)
        monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 0.0, raising=False)


def _verdict(domain="chat", conf=0.82, head_top="memory"):
    """A ``semantic_router.route()`` result whose ACTIVE two-stage router said ``domain`` (the live veto: chat @ 0.82)."""
    return {"domain": domain, "two_stage": {"tool": None if domain == "chat" else "x", "domain": domain, "args": {},
                                            "shortlist": ["memory", "people"], "head_top": head_top, "head_conf": conf,
                                            "gated": False}}


def _voice(said, router=None):
    """The spoken Skybridge lane: the real parse, the real router gate with the turn's verdict, the real resolver."""
    return asyncio.run(skybridge_service.resolve_skybridge_request(said, USER, router_decision=router or _verdict()))


def _typed(said):
    """The typed keyword lane: the detector, the keyword gate (the head is stubbed to disagree with everything), the executor."""
    intent = intent_router.detect_intent(said, log_miss=False, user_id=USER)
    if intent is None:
        return None, None
    if not fast_tiers.keyword_intent_allowed(intent.name, said, lane="chat"):
        return intent, "VETOED"
    return intent, asyncio.run(intent_router.execute_intent(intent, USER))


@pytest.fixture(autouse=True)
def _gates_on(monkeypatch):
    monkeypatch.delenv("ZOE_SKYBRIDGE_ROUTER_VETO", raising=False)
    monkeypatch.delenv("ZOE_INTENT_ROUTER_GATE", raising=False)
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: False)     # the typed head disagrees with everything


# ── 1. a named on / off is not vetoed by a chat verdict ──────────────────────────────────────────────────────────────────────
NAMED = [("turn on the air con", UNIT, "turn_on"), ("turn the AC off", UNIT, "turn_off"),
         ("switch off the reading lamp", LAMP["entity_id"], "turn_off"), ("reading lamp on please", LAMP["entity_id"], "turn_on"),
         ("could you turn on the air conditioner", UNIT, "turn_on")]


@pytest.mark.parametrize("said, eid, action", NAMED)
def test_chat_verdict_does_not_veto_a_named_on_off_by_voice(monkeypatch, caplog, said, eid, action):
    hub = _Hub(monkeypatch, [_unit(state="off", on=False), LAMP])
    caplog.set_level(logging.INFO, logger="skybridge_service")
    out = _voice(said)
    assert out["handled"] is True and not out.get("vetoed"), said
    assert hub.sent == [{"entity_id": eid, "action": action}], said
    assert "decision=allow reason=named_device_switch" in caplog.text


@pytest.mark.parametrize("said, eid, action", NAMED[:3])
def test_head_does_not_veto_a_named_on_off_typed(monkeypatch, said, eid, action):
    hub = _Hub(monkeypatch, [_unit(state="off", on=False), LAMP])
    intent, reply = _typed(said)
    assert intent is not None and intent.name == "smart_home" and reply != "VETOED", said
    assert hub.sent == [{"entity_id": eid, "action": action}], said


CHATTY = ["he used to turn on the air con", "my brother always forgets to turn off the lamp",
          "turn off the lights in ten minutes", "switch it off"]


@pytest.mark.parametrize("said", CHATTY)
def test_a_sentence_that_only_contains_the_words_keeps_the_veto(monkeypatch, said):
    """The parser claims each of these (an unanchored switch, a delay, a pronoun), and the chat verdict still sends it on."""
    hub = _Hub(monkeypatch, [_unit(), LAMP])
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert intent is not None and intent.domain == "smart_home", said       # the parse fires: the gate is what decides
    out = _voice(said)
    assert out["handled"] is False and out.get("vetoed") is True, said
    assert hub.sent == []


def test_control_the_same_chatty_sentence_runs_when_the_router_agrees(monkeypatch):
    """Control for the test above: with a smart_home verdict the same path DOES reach the hub, so the veto is what stopped it."""
    hub = _Hub(monkeypatch, [_unit(state="off", on=False), LAMP])
    out = _voice("he used to turn on the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert out["handled"] is True and hub.sent == [{"entity_id": UNIT, "action": "turn_on"}]


@pytest.mark.parametrize("said", ["turn off the lights in ten minutes", "switch it off", "turn on the lamp and tell me a joke"])
def test_typed_delayed_pronoun_and_two_request_commands_are_still_gated(said):
    """Each is claimed by the typed detector as a home command, and the head (which disagrees) still decides it."""
    intent = intent_router.detect_intent(said, log_miss=False)
    assert intent is not None and intent.name == "smart_home", said
    assert fast_tiers.keyword_intent_allowed("smart_home", said, lane="chat") is False, said


def test_control_typed_named_on_off_is_allowed_by_the_same_gate():
    assert fast_tiers.keyword_intent_allowed("smart_home", "turn off the lights", lane="chat") is True


@pytest.mark.parametrize("said", ["turn on the air con", "stop the air con"])
def test_a_caller_who_may_not_drive_the_house_is_still_refused_on_the_exempted_path(monkeypatch, said):
    hub = _Hub(monkeypatch, [_unit(), LAMP])
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)
    out = _voice(said)
    assert out.get("auth_required") is True and out["spoken_summary"] == panel_principal.HOME_CONTROL_REFUSAL
    assert hub.sent == []
    _, reply = _typed(said)
    assert reply == panel_principal.HOME_CONTROL_REFUSAL and hub.sent == []


def test_the_devices_who_may_use_setting_still_decides_on_the_exempted_path(monkeypatch):
    """The one sender refuses for this speaker: the refusal is said and nothing is switched, by voice and typed."""
    _Hub(monkeypatch, [_unit(state="off", on=False), LAMP], real_post=True)      # the real _ha_post -> home_control.send
    tried: list = []

    async def refusing_send(url, path, payload, **kw):
        tried.append(payload)
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "send", refusing_send)
    out = _voice("turn on the air con")
    assert out["spoken_summary"] == kernel_door.Refused("adults_only").line() and len(tried) == 1
    _, reply = _typed("turn on the air con")
    assert reply == kernel_door.Refused("adults_only").line() and len(tried) == 2


# (said, the typed detector's intent name: every one of these is PARSED by the voice parser, so the voice gate always decides it;
# "lights and fan off" is refused by the typed detector before its gate, so that lane never reaches a device at all)
TWO_REQUESTS = [("lights off and fan on", "smart_home"), ("turn on the light and turn off the fan", "smart_home"),
                ("fan on, lights off", "smart_home"), ("turn off the reading lamp then turn on the air con", "smart_home"),
                ("lights and fan off", None)]


@pytest.mark.parametrize("said, typed_name", TWO_REQUESTS)
def test_two_switch_clauses_are_never_exempted(monkeypatch, said, typed_name):
    """Two requests (or several devices the two parsers need not read alike) keep the router's veto on BOTH lanes: a part of
    the request, or the wrong direction, must never run on a chat verdict."""
    hub = _Hub(monkeypatch, [_unit(), LAMP])
    assert skybridge_service.named_device_switch(said) is False, said
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert intent is not None and intent.domain == "smart_home", said          # the voice parse fires: the gate decides
    decision, reason, *_ = skybridge_service.skybridge_router_gate(said, intent, _verdict())
    assert (decision, reason) == ("veto", "router_chat"), said
    out = _voice(said)
    assert out["handled"] is False and out.get("vetoed") is True, said
    typed = intent_router.detect_intent(said, log_miss=False)
    assert (typed.name if typed is not None else None) == typed_name, said
    if typed_name == "smart_home":                  # the parametrized expectation, not the detector's own output, picks this
        assert fast_tiers.keyword_intent_allowed("smart_home", said, lane="chat") is False, said
    else:                                           # refused before the gate: the typed lane runs nothing for it
        assert _typed(said) == (None, None), said
    assert hub.sent == []


@pytest.mark.parametrize("said", ["lights off", "turn on the light, please", "hey zoe, turn off the fan",
                                  "stop the air con", "shut off the air conditioner"])
def test_control_one_switch_clause_still_passes(said):
    """Control: one clause, polite frame and all, is still exempted."""
    assert skybridge_service.named_device_switch(said) is True, said


@pytest.mark.parametrize("said", ["turn off the lights in ten minutes", "turn on the air con at 7", "switch on the fan tonight",
                                  "turn the lamp off later", "turn on the air con after an hour"])
def test_a_command_for_later_is_never_exempted(said):
    assert skybridge_service.named_device_switch(said) is False, said


def test_control_a_room_after_the_device_is_still_exempted():
    """Control: "in the kitchen" is a room, not a time - the same tail shape still passes."""
    assert skybridge_service.named_device_switch("turn on the light in the kitchen") is True


# ── 2. the missing verbs and numbers ─────────────────────────────────────────────────────────────────────────────────────────
VERBS = [("start the air con", "turn_on"), ("stop the air con", "turn_off"), ("shut off the air conditioner", "turn_off"),
         ("kill the aircon", "turn_off"), ("shut the AC off", "turn_off"), ("please stop the air con", "turn_off")]


@pytest.mark.parametrize("said, action", VERBS)
def test_climate_verbs_switch_the_unit_by_voice_and_typed(monkeypatch, said, action):
    state = "off" if action == "turn_on" else "cool"
    hub = _Hub(monkeypatch, [_unit(state=state, on=state != "off")])
    out = _voice(said)
    assert out["handled"] is True and hub.sent == [{"entity_id": UNIT, "action": action}], said
    hub.sent.clear()
    intent, _ = _typed(said)
    assert intent is not None and intent.name == "smart_home" and hub.sent == [{"entity_id": UNIT, "action": action}], said


@pytest.mark.parametrize("said", ["stop the music", "start the timer", "stop the timer", "kill the lights", "start the car"])
def test_the_new_verbs_claim_only_a_climate_unit(said):
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert intent is None or intent.domain != "smart_home", said


@pytest.mark.parametrize("said, degrees", [("set the aircon to twenty three degrees", 23.0),
                                           ("set the air con to twenty one", 21.0),
                                           ("set the AC to twenty two and a half", 22.5),
                                           ("set the air con to eighteen degrees", 18.0)])
def test_a_temperature_in_words(monkeypatch, said, degrees):
    hub = _Hub(monkeypatch, [_unit()])
    out = _voice(said)
    assert out["handled"] is True
    assert hub.sent == [{"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": degrees}}], said
    hub.sent.clear()
    _typed(said)
    assert hub.sent == [{"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": degrees}}], said


def test_number_words_elsewhere_are_untouched():
    assert skybridge_service._spoken_degrees(" set a timer for twenty minutes ") == " set a timer for twenty minutes "
    assert skybridge_service._spoken_degrees(" set the air con to twenty three ") == " set the air con to 23 "


@pytest.mark.parametrize("said, mode", [("air con fan mode", "fan_only"), ("set the air con fan mode", "fan_only"),
                                        ("put the AC in cool mode", "cool")])
def test_mode_named_with_the_word_mode(monkeypatch, said, mode):
    hub = _Hub(monkeypatch, [_unit()])
    out = _voice(said)
    assert out["handled"] is True
    assert hub.sent == [{"entity_id": UNIT, "action": "set_hvac_mode", "data": {"hvac_mode": mode}}], said


def test_fan_speed_keeps_its_own_shape():
    intent = skybridge_service.classify_skybridge_intent("set the air con fan to low", None)
    assert intent.action == "set_fan_mode" and intent.setting == "low"


# ── 3. typed "put the air con on" is the unit, "put milk on the list" is a list add ─────────────────────────────────────────
def test_put_the_air_con_on_switches_the_unit(monkeypatch):
    hub = _Hub(monkeypatch, [_unit(state="off", on=False)])
    intent, reply = _typed("put the air con on")
    assert intent.name == "smart_home" and hub.sent == [{"entity_id": UNIT, "action": "turn_on"}]
    assert reply == f"Turned {NAME} on."


@pytest.mark.parametrize("said, item", [("put milk on the list", "milk"), ("put eggs on my shopping list", "eggs"),
                                        ("put lamp oil on the list", "lamp oil")])
def test_put_something_on_the_list_stays_a_list_add(said, item):
    intent = intent_router.detect_intent(said, log_miss=False)
    assert intent is not None and intent.name == "list_add" and intent.slots["item"] == item


# ── 4. an offline unit: one re-read, then the truth ──────────────────────────────────────────────────────────────────────────
class _WaitSpy:
    """The module's asyncio with its ``sleep`` noted: where the one wait falls (hub reads so far), and the unit's state from then
    on (``after``). Everything else is the real asyncio."""

    def __init__(self, hub, after):
        self.hub, self.after, self.marks = hub, after, []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, s):
        self.marks.append(self.hub.reads)
        self.hub.states = [self.hub.states[-1]] * self.hub.reads + [self.after]
        await asyncio.sleep(0)


@pytest.mark.parametrize("said, sent", [
    ("turn on the air con", {"entity_id": UNIT, "action": "turn_on"}),
    ("set the air con to 23", {"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": 23.0}}),
    ("turn on the reading lamp", {"entity_id": LAMP["entity_id"], "action": "turn_on"}),
])
def test_back_on_the_re_read_the_command_goes_through(monkeypatch, said, sent):
    hub = _Hub(monkeypatch, [_unit(**OFFLINE), dict(LAMP, **OFFLINE)])
    spy = _WaitSpy(hub, [_unit(state="off", on=False), LAMP])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert len(spy.marks) == 1 and hub.sent == [sent], said
    assert "isn't connected" not in out["spoken_summary"]


@pytest.mark.parametrize("said", ["turn on the air con", "set the air con to 23", "turn off the reading lamp"])
def test_still_away_is_one_plain_sentence_and_nothing_sent(monkeypatch, said):
    lamp_off = dict(LAMP, **OFFLINE)
    hub = _Hub(monkeypatch, [_unit(**OFFLINE), lamp_off])
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    name = "Reading Lamp" if "lamp" in said else NAME
    assert out["spoken_summary"] == f"{name} isn't connected right now, so I haven't changed anything.", said
    assert hub.sent == []
    _, reply = _typed(said)
    assert reply == f"{name} isn't connected right now, so I haven't changed anything." and hub.sent == []


def test_exactly_one_re_read(monkeypatch):
    """The unit would be back on the read AFTER the one re-read: that read is never made, nothing is sent."""
    hub = _Hub(monkeypatch, [_unit(**OFFLINE)])
    spy = _WaitSpy(hub, [_unit(**OFFLINE)])

    async def sleep(s):
        spy.marks.append(hub.reads)
        hub.states = [[_unit(**OFFLINE)]] * (hub.reads + 1) + [[_unit()]]
        await asyncio.sleep(0)

    spy.sleep = sleep
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = _voice("turn on the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert len(spy.marks) == 1 and hub.reads == spy.marks[0] + 1, (spy.marks, hub.reads)
    assert hub.sent == [] and "isn't connected" in out["spoken_summary"]


def test_the_wait_never_blocks_the_event_loop(monkeypatch):
    hub = _Hub(monkeypatch, [_unit(**OFFLINE)])
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 0.3)
    ticks: list = []

    async def run():
        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.02)

        t = asyncio.create_task(ticker())
        out = await skybridge_service.resolve_skybridge_request(
            "turn on the air con", USER, router_decision=_verdict("smart_home", head_top="smart_home"))
        t.cancel()
        return out

    out = asyncio.run(run())
    assert len(ticks) >= 8, ticks           # the loop kept running through the wait
    assert "isn't connected" in out["spoken_summary"] and hub.sent == []


def _dim(level):
    """A set_brightness intent, as the voice parser makes it for "dim the reading lamp to <level>%"."""
    intent = skybridge_service.classify_skybridge_intent(f"dim the reading lamp to {level}%", None)
    assert intent is not None and intent.action == "set_brightness"
    return intent


def test_a_dim_of_an_offline_light_fails_at_once_as_on_main(monkeypatch):
    """The re-read is for an on / off (and a climate setting) only: a dim shares the branch and keeps main's behaviour."""
    hub = _Hub(monkeypatch, [_unit(), dict(LAMP, **OFFLINE)])
    spy = _WaitSpy(hub, [_unit(), LAMP])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = asyncio.run(smart_home_service.resolve_smart_home(_dim(40)))
    assert out["spoken_summary"] == "Reading Lamp looks offline right now."
    assert spy.marks == [] and hub.reads == 1 and hub.sent == []


def test_control_the_same_light_switched_off_is_re_read(monkeypatch):
    """Control: the same offline light and the same spy, but an OFF: the one wait happens and the command goes through."""
    hub = _Hub(monkeypatch, [_unit(), dict(LAMP, **OFFLINE)])
    spy = _WaitSpy(hub, [_unit(), dict(LAMP, on=True, state="on")])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    intent = skybridge_service.classify_skybridge_intent("turn off the reading lamp", None)
    asyncio.run(smart_home_service.resolve_smart_home(intent))
    assert len(spy.marks) == 1 and hub.sent == [{"entity_id": LAMP["entity_id"], "action": "turn_off"}]


def test_the_wait_is_about_three_seconds():
    assert 2.0 <= smart_home_service.OFFLINE_REREAD_S <= 4.0


# ── 5. the indoor temperature is the unit's MEASURED temperature ─────────────────────────────────────────────────────────────
INDOOR = ["what is the temperature in the house", "what's the temperature inside?", "how warm is it in here",
          "What is the temperature inside the house?"]


@pytest.mark.parametrize("said", INDOOR)
def test_indoor_temperature_is_the_measured_one(monkeypatch, said):
    hub = _Hub(monkeypatch, [_unit(target=22.5, current=24.0)])
    out = _voice(said)          # a chat verdict: the question names the house's own temperature, not a chat topic
    assert out["spoken_summary"] == f"It's 24 degrees inside, going by {NAME}.", said
    assert "22" not in out["spoken_summary"] and hub.sent == []
    _, reply = _typed(said)
    assert reply == f"It's 24 degrees inside, going by {NAME}.", said


def test_a_unit_with_no_reading_says_its_setting_and_claims_no_room_temperature(monkeypatch):
    _Hub(monkeypatch, [_unit(target=22.5, current=None)])
    out = _voice("what's the temperature in the house")
    assert out["spoken_summary"] == (f"{NAME} is set to 22 point 5 degrees, but I don't have a reading of the room temperature.")


def test_an_offline_unit_gives_no_temperature(monkeypatch):
    _Hub(monkeypatch, [_unit(**OFFLINE, target=22.5, current=24.0)])
    out = _voice("what's the temperature in the house")
    assert out["spoken_summary"] == f"{NAME} isn't connected right now, so I don't have a reading from it."


def test_no_climate_unit_leaves_the_question_to_the_brain(monkeypatch):
    _Hub(monkeypatch, [LAMP])
    out = _voice("what's the temperature in the house")
    assert out["handled"] is False
