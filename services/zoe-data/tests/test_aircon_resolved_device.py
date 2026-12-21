"""Home-control sentences, part 2 (2026-12-21): air-con on / off decided on the device the resolver PICKS, and negated or reported
sentences are never commands. Every test drives the REAL parsers, gates and resolver against a fake home hub (only the hub's
listings and its one send are faked):

  A. a plain "turn off the air con" is not vetoed by a "chat" router verdict (voice) or the head (typed) when the device the
     resolver picks is a CLIMATE unit; a SWITCH named "Air Con" keeps main's veto exactly;
  B. "start / stop / kill / shut off / shut down the air con", typed "put the air con on" and "air con off" switch a CLIMATE
     unit; for any other device they read exactly as on main;
  C. a sentence that opens with a negation, a report or a question about what was done is never a device command, for every
     device ("don't air con off", "I had the lights on", "did you turn off the air con");
  D. typed "put the air con on and tell me a joke" is not a list item; "put milk on the list" still is.

Values said to be "measured on main" were measured on an export of main's tree (``git archive`` at 7054ffbf8) in a separate
process, and are stated literally. Every device, entity id, room and person here is invented.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

import command_shapes
import fast_tiers
import home_control
import intent_router
import kernel_door
import panel_principal
import skybridge_service
import smart_home_service

pytestmark = pytest.mark.ci_safe

USER = "member-hc2-test"
UNIT = "climate.test_study_unit"
UNIT_NAME = "Study Air Conditioner"
CLIMATE = {"entity_id": UNIT, "name": UNIT_NAME, "domain": "climate", "state": "cool", "on": True, "available": True,
           "dimmable": False, "brightness": None, "target": 22.0, "current": 24.0, "min": 16.0, "max": 30.0, "step": 0.5,
           "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"], "fan_modes": ["low", "high", "auto"]}
AC_SWITCH = {"entity_id": "switch.test_air_con_plug", "name": "Air Con", "domain": "switch", "state": "on", "on": True,
             "available": True, "dimmable": False, "brightness": None}
HEATING_SWITCH = {"entity_id": "switch.test_heating_relay", "name": "Heating", "domain": "switch", "state": "off", "on": False,
                  "available": True, "dimmable": False, "brightness": None}
LAMP = {"entity_id": "light.test_reading_lamp", "name": "Reading Lamp", "domain": "light", "state": "on", "on": True,
        "available": True, "dimmable": True, "brightness": 80}
FAN = {"entity_id": "fan.test_desk_fan", "name": "Desk Fan", "domain": "fan", "state": "off", "on": False, "available": True,
       "dimmable": False, "brightness": None}
DND = {"entity_id": "light.test_do_not_disturb", "name": "Do Not Disturb Light", "domain": "light", "state": "off",
       "on": False, "available": True, "dimmable": False, "brightness": None}


class _Hub:
    """The home hub, faked: ``devices`` is the house (climate units come only from the climate listing, as on the real
    bridge), every listing is counted and every command the turn SENDS is recorded at ``_ha_post``, the one sender's far edge."""

    def __init__(self, monkeypatch, *devices, real_post=False, rooms_readable=True):
        self.devices = [dict(d) for d in devices]
        self.reads = 0
        self.sent: list = []

        async def list_devices(climate=False):
            self.reads += 1
            return [dict(d) for d in self.devices if climate or d.get("domain") != "climate"]

        async def climate_devices():
            self.reads += 1
            return [dict(d) for d in self.devices if d.get("domain") == "climate"]

        async def list_scenes():
            return []

        async def rooms_of(ids):
            return {} if rooms_readable else None       # None = the room table cannot be read

        async def post(path, payload, **asked):
            self.sent.append(payload)
            return {"message": "Successfully executed"}

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)
        if not real_post:
            monkeypatch.setattr(smart_home_service, "_ha_post", post)


def _verdict(domain="chat", conf=0.82):
    """A ``semantic_router.route()`` result whose ACTIVE two-stage router said ``domain`` (the live veto: chat @ 0.82)."""
    return {"domain": domain, "two_stage": {"tool": None if domain == "chat" else "x", "domain": domain, "args": {},
                                            "shortlist": ["memory", "people"], "head_top": domain, "head_conf": conf,
                                            "gated": False}}


AGREES = _verdict("smart_home", 0.95)


def _voice(said, router=None):
    """The spoken Skybridge lane: the real parse, the real router gate with this verdict, the real resolver."""
    return asyncio.run(skybridge_service.resolve_skybridge_request(said, USER, router_decision=router or _verdict()))


def _typed(said, monkeypatch=None, head_agrees=False):
    """The typed chat lane as ``routers/chat.py`` runs it: ``detect_and_extract_intent``, the keyword gate with the claimed
    intent's slots (the router head stubbed to ``head_agrees``), then ``execute_intent``. -> (intent, reply | "VETOED")."""
    if monkeypatch is not None:
        monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: head_agrees)
    intent = asyncio.run(intent_router.detect_and_extract_intent(said, USER))
    if intent is None:
        return None, None
    if not fast_tiers.keyword_intent_allowed(intent.name, said, lane="chat", slots=intent.slots):
        return intent, "VETOED"
    return intent, asyncio.run(intent_router.execute_intent(intent, USER))


@pytest.fixture(autouse=True)
def _gates_on(monkeypatch):
    monkeypatch.delenv("ZOE_SKYBRIDGE_ROUTER_VETO", raising=False)
    monkeypatch.delenv("ZOE_INTENT_ROUTER_GATE", raising=False)
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: False)     # the typed head disagrees unless a test says so


def _off(action):
    return [{"entity_id": UNIT, "action": action}]


# ── A. a plain air-con on / off reaches a CLIMATE unit through a chat verdict ─────────────────────────────────────────────────
MAIN_FORMS = [("turn on the air con", "turn_on"), ("turn the AC off", "turn_off"), ("could you switch off the air conditioner", "turn_off"),
              ("turn off the air con please", "turn_off")]


@pytest.mark.parametrize("said, action", MAIN_FORMS)
def test_a_chat_verdict_does_not_veto_an_air_con_on_off_by_voice(monkeypatch, caplog, said, action):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    caplog.set_level(logging.INFO, logger="skybridge_service")
    out = _voice(said)
    assert out["handled"] is True and not out.get("vetoed"), said
    assert hub.sent == _off(action), said
    assert "decision=allow reason=climate_switch" in caplog.text


@pytest.mark.parametrize("said, action", MAIN_FORMS)
def test_a_the_head_does_not_veto_an_air_con_on_off_typed(monkeypatch, said, action):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    intent, reply = _typed(said)
    assert intent.name == "smart_home" and intent.slots.get("climate_switch") is True and reply != "VETOED", said
    assert hub.sent == _off(action), said


@pytest.mark.parametrize("house", [(AC_SWITCH,), (AC_SWITCH, CLIMATE)], ids=["switch_only", "switch_and_unit"])
@pytest.mark.parametrize("said", ["turn on the air con", "turn off the air con"])
def test_a_a_switch_named_air_con_keeps_mains_veto(monkeypatch, house, said):
    """The resolver picks the ordinary device first, so "the air con" is the SWITCH here: main's veto, by voice and typed (the
    typed head disagrees), nothing sent. (With a unit in the house too: still the switch - the resolver decides, not words.)"""
    hub = _Hub(monkeypatch, *house, LAMP)
    out = _voice(said)
    assert out["handled"] is False and out["vetoed"] is True and out["gate"]["reason"] == "router_chat", out
    intent, reply = _typed(said)
    assert intent.name == "smart_home" and "climate_switch" not in intent.slots and reply == "VETOED"
    assert hub.sent == []


@pytest.mark.parametrize("said, action", [("turn on the air con", "turn_on"), ("turn off the air con", "turn_off")])
def test_a_control_the_switch_is_switched_when_the_router_agrees_as_on_main(monkeypatch, said, action):
    """Control for the test above: the same words with the router / head agreeing switch the SWITCH, exactly as main does."""
    hub = _Hub(monkeypatch, AC_SWITCH, LAMP)
    _voice(said, router=AGREES)
    assert hub.sent == [{"entity_id": AC_SWITCH["entity_id"], "action": action}]
    hub.sent.clear()
    _typed(said, monkeypatch, head_agrees=True)
    assert hub.sent == [{"entity_id": AC_SWITCH["entity_id"], "action": action}]


def test_a_a_switch_named_heating_is_mains(monkeypatch):
    """"turn on the heating" is not in the grammar (no air-con noun): main's reading. Voice: an unverified device parse, vetoed
    by the chat verdict; typed: claimed by nothing (both measured on main). Nothing sent."""
    hub = _Hub(monkeypatch, HEATING_SWITCH, CLIMATE)
    assert skybridge_service.climate_switch("turn on the heating") is None
    out = _voice("turn on the heating")
    assert out["vetoed"] is True and out["gate"]["reason"] == "router_chat"
    assert _typed("turn on the heating") == (None, None)
    assert hub.sent == []


def test_a_no_hub_read_for_an_ordinary_chat_turn(monkeypatch):
    """The device check runs only for a sentence in the closed grammar: a light command and a chat sentence make main's reads."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    _voice("tell me about the weather in paris")
    _typed("tell me about the weather in paris")
    assert hub.reads == 0
    out = _voice("turn off the reading lamp")                      # vetoed as on main, BEFORE any read
    assert out["vetoed"] is True and hub.reads == 0 and hub.sent == []


def test_a_a_caller_who_may_not_drive_the_house_gets_mains_veto(monkeypatch):
    """Home control refused on this turn: the device check cannot read the hub (refused), so nothing is exempted - main's veto
    by voice and typed, and nothing sent."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)
    out = _voice("turn off the air con")
    assert out["vetoed"] is True and hub.sent == []
    assert _typed("turn off the air con")[1] == "VETOED" and hub.sent == []


def test_a_control_a_refused_caller_with_the_router_agreeing_is_told_so(monkeypatch):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)
    out = _voice("turn off the air con", router=AGREES)
    assert out.get("auth_required") is True and out["spoken_summary"] == panel_principal.HOME_CONTROL_REFUSAL
    assert hub.sent == []


@pytest.mark.parametrize("said", ["turn off the air con", "stop the air con"])
def test_a_the_devices_own_who_may_use_setting_still_decides(monkeypatch, said):
    """The one sender refuses this speaker: said, nothing switched, by voice and typed, on the exempted path."""
    _Hub(monkeypatch, CLIMATE, LAMP, real_post=True)
    tried: list = []

    async def refusing_send(url, path, payload, **kw):
        tried.append(payload)
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "send", refusing_send)
    out = _voice(said)
    assert out["spoken_summary"] == kernel_door.Refused("adults_only").line() and len(tried) == 1
    _, reply = _typed(said)
    assert reply == kernel_door.Refused("adults_only").line() and len(tried) == 2


# ── B. the new on / off forms, for a CLIMATE unit only ───────────────────────────────────────────────────────────────────────
NEW_FORMS = [("start the air con", "turn_on"), ("stop the air con", "turn_off"), ("kill the aircon", "turn_off"),
             ("shut off the air conditioner", "turn_off"), ("shut down the AC", "turn_off"), ("shut the air con off", "turn_off"),
             ("put the air con on", "turn_on"), ("air con off", "turn_off"), ("air con on please", "turn_on")]


@pytest.mark.parametrize("said, action", NEW_FORMS)
@pytest.mark.parametrize("router", ["chat", "agrees"])
def test_b_new_forms_switch_a_climate_unit_by_voice_and_typed(monkeypatch, said, action, router):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    out = _voice(said, router=AGREES if router == "agrees" else None)
    assert out["handled"] is True and hub.sent == _off(action), (said, out)
    hub.sent.clear()
    intent, reply = _typed(said, monkeypatch, head_agrees=router == "agrees")
    assert intent.name == "smart_home" and reply != "VETOED" and hub.sent == _off(action), (said, intent)


# Main's reading of each new form, measured on main (voice parse, typed detect): what a house WITHOUT a climate unit for these
# words gets, by voice and typed, router agreeing.
MAIN_READING = {
    "start the air con": (None, None), "stop the air con": (None, None), "kill the aircon": (None, None),
    "shut off the air conditioner": (None, None), "shut down the AC": (None, None),
    "shut the air con off": (("smart_home", "turn_off", "shut air con"), None),
    "put the air con on": (("smart_home", "turn_on", "air con"), ("list_add", {"item": "the air con on", "list_type": "shopping"})),
    "air con off": (("smart_home", "turn_off", "air con"), None),
    "air con on please": (("smart_home", "turn_on", "air con"), None),
}


@pytest.mark.parametrize("said, action", NEW_FORMS)
def test_b_new_forms_aimed_at_a_switch_named_air_con_read_as_on_main(monkeypatch, said, action):
    """A SWITCH named "Air Con": a form main does not parse stays unparsed (nothing claimed, nothing sent); a form main's voice
    parser reads ("air con off", "put the air con on") does what main does with the router agreeing (switches the SWITCH);
    typed, nothing claims it (main's list add of "put the air con on" is part D's fix: a device and its on / off)."""
    hub = _Hub(monkeypatch, AC_SWITCH, LAMP)
    voice_main, typed_main = MAIN_READING[said]
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert ((i.domain, i.action, i.query) if i else None) == voice_main
    out = _voice(said, router=AGREES)
    if voice_main is None:
        assert out == {"handled": False, "intent": None, "spoken_summary": "", "cards": [], "skybridge_context": {}}
        assert hub.sent == []
    else:
        assert hub.sent == [{"entity_id": AC_SWITCH["entity_id"], "action": action}]
    hub.sent.clear()
    assert _typed(said, monkeypatch, head_agrees=True) == (None, None) and hub.sent == []
    if typed_main is not None:
        assert said == "put the air con on"        # the one typed reading that changed: part D (not a list item)


def test_b_new_forms_in_a_house_with_no_air_con_read_as_on_main(monkeypatch):
    hub = _Hub(monkeypatch, LAMP, FAN)
    for said, _ in NEW_FORMS:
        out = _voice(said, router=AGREES)
        assert out["handled"] is False or out["spoken_summary"].startswith("I couldn't find"), (said, out)
        assert _typed(said, monkeypatch, head_agrees=True) == (None, None), said
    assert hub.sent == []


# Main's parse of these, measured on main; the new forms change none of them (voice: (domain, action, query); typed: name, slots)
@pytest.mark.parametrize("said, voice, typed", [
    ("stop the music", ("music", "stop", ""), ("music_control", {"command": "stop"})),
    ("start the timer", ("timer", "create", ""), None),
    ("stop the timer", ("timer", "cancel", ""), None),
    ("put the light on", ("smart_home", "turn_on", "light"), ("smart_home", {"action": "turn_on", "entity": "light", "room": None})),
    ("put milk on the list", ("lists", "add_item", ""), ("list_add", {"item": "milk", "list_type": "shopping"})),
    ("start the fan", None, None), ("stop the fan", None, None),
])
def test_b_other_sentences_parse_exactly_as_on_main(monkeypatch, said, voice, typed):
    hub = _Hub(monkeypatch, CLIMATE, LAMP, FAN)
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert ((i.domain, i.action, i.query) if i else None) == voice
    t = intent_router.detect_intent(said, log_miss=False)
    assert ((t.name, t.slots) if t else None) == typed
    assert skybridge_service.climate_switch(said) is None
    if typed is None:
        assert asyncio.run(intent_router.detect_and_extract_intent(said, USER)) is None
    assert hub.reads == 0


# ── the grammar never accepts a sentence the two lanes do not turn into the same on / off ─────────────────────────────────────
_OPENERS = ["", "please ", "hey zoe, ", "can you ", "could you please ", "zoe "]
_NOUNS = ["the air con", "my aircon", "the air conditioner", "the AC", "air con", "our a/c", "the air-con"]
_ROOMS = ["", " in the study"]
_CLOSERS = ["", " please", ", thanks", " now"]
_FORMS = [(f, a) for f, a in (("turn on {dev}", "turn_on"), ("turn off {dev}", "turn_off"), ("switch on {dev}", "turn_on"),
                              ("switch off {dev}", "turn_off"), ("turn {dev} on", "turn_on"), ("turn {dev} off", "turn_off"),
                              ("switch {dev} on", "turn_on"), ("switch {dev} off", "turn_off"), ("put {noun} on", "turn_on"),
                              ("put {noun} off", "turn_off"), ("start {noun}", "turn_on"), ("stop {noun}", "turn_off"),
                              ("kill {noun}", "turn_off"), ("shut off {noun}", "turn_off"), ("shut down {noun}", "turn_off"),
                              ("shut {noun} off", "turn_off"), ("shut {noun} down", "turn_off"), ("{dev} on", "turn_on"),
                              ("{dev} off", "turn_off"))]


def _grammar_sentences():
    for form, action in _FORMS:
        for noun in _NOUNS:
            for room in (_ROOMS if "{dev}" in form else [""]):
                for opener in _OPENERS:
                    for closer in _CLOSERS:
                        yield opener + form.format(dev=noun + room, noun=noun) + closer, action


def test_every_sentence_the_grammar_accepts_does_the_same_on_both_lanes(monkeypatch):
    """Property over every sentence the grammar's forms produce (every form, noun, opener, closer, room or none): the grammar
    accepts it, and BOTH lanes, with the router / head disagreeing, send exactly that on / off to the one climate unit (the room
    named is the unit's). An accepted sentence a lane does not turn into the same command fails here."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    bad: list = []
    count = 0
    for said, action in _grammar_sentences():
        count += 1
        if skybridge_service.climate_switch(said) is None or skybridge_service.climate_switch(said)[0] != action:
            bad.append((said, "grammar", skybridge_service.climate_switch(said)))
            continue
        hub.sent.clear()
        _voice(said)
        if hub.sent != _off(action):
            bad.append((said, "voice", list(hub.sent)))
        hub.sent.clear()
        _typed(said)
        if hub.sent != _off(action):
            bad.append((said, "typed", list(hub.sent)))
    assert count == 4872 and bad == [], bad[:20]


@pytest.mark.parametrize("said", ["air con off?", "turn on the air con?", "stop the air con?"])
def test_a_trailing_question_mark_asks(monkeypatch, said):
    """Decided on the raw words: a "?" asks, so no exemption and no new form (main's veto where main parsed it)."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    assert skybridge_service.climate_switch(said) is None
    _voice(said)
    _typed(said)
    assert hub.sent == []


def test_control_a_polite_request_with_a_question_mark_is_a_request(monkeypatch):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    assert skybridge_service.climate_switch("can you turn on the air con?") == ("turn_on", "air con")
    _voice("can you turn on the air con?")
    assert hub.sent == _off("turn_on")


@pytest.mark.parametrize("said", [
    "turn off the air con in ten minutes", "turn on the air con at 7", "switch on the air con tonight", "turn on the air con later",
    "stop the air con in ten minutes", "turn on the air con and the lights", "air con off, lights on", "turn the air con off then",
    "turn on the air con and tell me a joke", "stop the air con also", "air con on plus the fan", "turn on the air con & lamp",
    "turn on the air con in the bedroom and study", "stop the air con please now",
])
def test_one_clause_now_or_nothing(monkeypatch, said):
    """A command for later, a second request or any word outside the grammar: refused, and nothing is sent by the exemption."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    assert skybridge_service.climate_switch(said) is None, said
    _voice(said)
    _typed(said)
    assert hub.sent == [], said


@pytest.mark.parametrize("said", ["turn on the air con in the study", "hey zoe, turn off the AC, thanks", "shut the a.c. off"])
def test_control_one_clause_forms_pass(said):
    assert skybridge_service.climate_switch(said) is not None


# ── parity: no new form gets further than main's "turn on / off the air con" in the same frame ───────────────────────────────
_PAIRS = [("start the air con", "turn on the air con", "started the air con"),
          ("stop the air con", "turn off the air con", "stopped the air con"),
          ("kill the air con", "turn off the air con", "killed the air con"),
          ("shut off the air con", "turn off the air con", "shut off the air con"),
          ("shut down the air con", "turn off the air con", "shut down the air con"),
          ("shut the air con off", "turn the air con off", "shut the air con off"),
          ("put the air con on", "turn the air con on", "put the air con on"),
          ("air con on", "turn on the air con", "had the air con on"),
          ("air con off", "turn off the air con", "had the air con off")]
_PAST_OF_MAIN = {"turn on the air con": "turned on the air con", "turn off the air con": "turned off the air con",
                 "turn the air con off": "turned the air con off", "turn the air con on": "turned the air con on"}
_FRAMES = ["{cmd}", "did you {cmd}", "don't {cmd}", "never {cmd}", "{cmd}?", "i already {past}", "{cmd} in ten minutes",
           "{cmd} and tell me a joke", "tell me if you {cmd}", "can you {cmd} please", "he used to {cmd}", "why did you {cmd}"]
#: frames that are not a command at all (part C): main's own form must send nothing in them, by any lane, router agreeing or not
_NOT_A_COMMAND = {"did you {cmd}", "don't {cmd}", "never {cmd}", "i already {past}", "he used to {cmd}", "why did you {cmd}"}


def _sends(monkeypatch, hub, lane, said, agrees):
    hub.sent.clear()
    if lane == "voice":
        _voice(said, router=AGREES if agrees else None)
    else:
        _typed(said, monkeypatch, head_agrees=agrees)
    return [p.get("action") for p in hub.sent]


def test_no_new_form_is_more_permissive_than_mains_turn_on_off(monkeypatch):
    """For each frame, by voice and typed, with the router agreeing and disagreeing: a new form sends no more than main's own
    form in the same frame, and the same direction when both send; and in a negation / report / question frame neither sends."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    bad = []
    for new, main_form, past in _PAIRS:
        for frame in _FRAMES:
            said_new = frame.format(cmd=new, past=past)
            said_main = frame.format(cmd=main_form, past=_PAST_OF_MAIN[main_form])
            for lane in ("voice", "typed"):
                for agrees in (True, False):
                    n = _sends(monkeypatch, hub, lane, said_new, agrees)
                    m = _sends(monkeypatch, hub, lane, said_main, agrees)
                    if (n and n != m) or (frame in _NOT_A_COMMAND and (n or m)):
                        bad.append((lane, agrees, said_new, n, said_main, m))
    assert bad == [], "\n".join(map(repr, bad))


def test_control_the_parity_check_sees_a_command(monkeypatch):
    """Control: in the plain frame both forms DO send, so the comparison above is not vacuous."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    assert _sends(monkeypatch, hub, "voice", "stop the air con", False) == ["turn_off"]
    assert _sends(monkeypatch, hub, "typed", "turn off the air con", True) == ["turn_off"]


# ── C. negated, reported and questioned sentences are never commands, for every device ───────────────────────────────────────
# (said, main's voice parse, main's typed detect) - measured on main: each of these WAS a command on at least one lane
MAIN_MISREADS = [
    ("don't shut the air con off", ("smart_home", "turn_off", "don't shut air con"), None),
    ("never shut the air con off", ("smart_home", "turn_off", "never shut air con"), None),
    ("I already shut the air con off", ("smart_home", "turn_off", "i already shut air con"), None),
    ("I already put the air con on", ("smart_home", "turn_on", "i already air con"), None),
    ("don't air con off", ("smart_home", "turn_off", "don't air con"), None),
    ("I already had the air con on", ("smart_home", "turn_on", "i already had air con"), None),
    ("did you turn off the air con", ("smart_home", "turn_off", "air con"), None),
    ("why did you turn off the air con", ("smart_home", "turn_off", "air con"), None),
    ("he used to turn on the air con", ("smart_home", "turn_on", "air con"), None),
    ("don't lights off", ("smart_home", "turn_off", "don't lights"), ("smart_home", "turn_off")),
    ("i had the lights on", ("smart_home", "turn_on", "i had lights"), ("smart_home", "turn_on")),
    ("did you leave the lights on", ("smart_home", "turn_on", "did you leave lights"), None),
    ("please don't turn the fan on", None, None),
    ("no don't turn the lamp off", None, None),
]


@pytest.mark.parametrize("said, voice_main, typed_main", MAIN_MISREADS)
def test_c_never_a_command_by_either_parser(monkeypatch, said, voice_main, typed_main):
    hub = _Hub(monkeypatch, CLIMATE, LAMP, FAN)
    assert command_shapes.switch_refused(said) is True
    assert skybridge_service.classify_skybridge_intent(said, None) is None
    assert intent_router.detect_intent(said, log_miss=False) is None
    _voice(said, router=AGREES)
    _typed(said, monkeypatch, head_agrees=True)
    assert hub.sent == []


# A device NAMED with such words, and plain commands: still commands (the opening is what is read)
@pytest.mark.parametrize("said, entity, action", [
    ("turn on the do not disturb light", DND["entity_id"], "turn_on"),
    ("turn off the reading lamp", LAMP["entity_id"], "turn_off"),
    ("no, turn off the reading lamp", LAMP["entity_id"], "turn_off"),
    ("never mind, turn on the desk fan", FAN["entity_id"], "turn_on"),
])
def test_c_control_real_commands_still_run(monkeypatch, said, entity, action):
    hub = _Hub(monkeypatch, LAMP, FAN, DND)
    assert command_shapes.switch_refused(said) is False
    _voice(said, router=AGREES)
    assert hub.sent == [{"entity_id": entity, "action": action}], said


# ── D. a device and its on / off is never a typed list item ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said", ["put the air con on and list the options", "put the air con on and tell me the list",
                                  "put the air con on and put milk on the shopping list", "put the air con on and buy groceries",
                                  "put the air con on and add a note", "put the air con on shopping"])
def test_d_a_later_list_word_does_not_make_it_a_list_add(monkeypatch, said):
    """Only the put's OWN destination counts ("<thing> on the list"); a "list" / "shopping" / "groceries" / "note" in another
    clause or after the on / off does not defeat the guard (main read the first, third and later ones as list adds)."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP, FAN)
    t = intent_router.detect_intent(said, log_miss=False)
    assert t is None, (said, t)
    _typed(said, monkeypatch, head_agrees=True)
    assert hub.sent == []


# (said, typed detect measured on main): main's reading is kept. ("put it on my list" names no item, main claims nothing.)
@pytest.mark.parametrize("said, typed", [
    ("put milk on the list", ("list_add", {"item": "milk", "list_type": "shopping"})),
    ("put eggs and bread on the shopping list", ("list_add", {"item": "eggs and bread", "list_type": "shopping"})),
    ("put the fan on my shopping list", ("list_add", {"item": "the fan", "list_type": "shopping"})),
    ("put the lamp on the list please", ("list_add", {"item": "the lamp", "list_type": "shopping"})),
    ("put it on my list", None),
])
def test_d_control_a_list_destination_is_still_a_list_add(said, typed):
    t = intent_router.detect_intent(said, log_miss=False)
    assert ((t.name, t.slots) if t else None) == typed


@pytest.mark.parametrize("said, main_item", [
    ("put the air con on and tell me a joke", "the air con on and tell me a joke"),
    ("put the air con on in ten minutes", "the air con on in ten minutes"),
    ("put the fan off and play some music", "the fan off and play some music"),
])
def test_d_a_device_and_its_on_off_is_not_a_list_item(monkeypatch, said, main_item):
    """Main read each as a list add of ``main_item`` (measured on main); now no list add, and nothing is sent either (two
    requests, or a command for later: the brain's turn)."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP, FAN)
    t = intent_router.detect_intent(said, log_miss=False)
    assert t is None or t.name != "list_add", (said, t)
    _typed(said, monkeypatch, head_agrees=True)
    assert hub.sent == []


@pytest.mark.parametrize("said, item", [("put milk on the list", "milk"), ("put eggs and bread on the shopping list", "eggs and bread"),
                                        ("put lamp oil on the list", "lamp oil"), ("put bread on", "bread on")])
def test_d_control_list_adds_stay_list_adds(said, item):
    t = intent_router.detect_intent(said, log_miss=False)
    assert t is not None and t.name == "list_add" and t.slots["item"] == item, (said, t)


# ── the device check is the resolver's FINAL choice: a question, a refusal or "not there" is never an exemption ──────────────
DEN_UNIT = dict(CLIMATE, entity_id="climate.test_den_unit", name="Den Air Conditioner")
STUDY_AC_SWITCH = dict(AC_SWITCH, entity_id="switch.test_study_air_con", name="Study Air Con")


@pytest.mark.parametrize("said, house, readable, agreeing_reply", [
    # the only unit is in the study; the loft has none: the resolver says so, nothing sent
    ("turn off the air con in the loft", (CLIMATE,), True, "The only one I can find is in the study. Set that one?"),
    # a named room and a room table that cannot be read: the resolver says it cannot check, nothing sent
    ("turn off the air con in the study", (CLIMATE, DEN_UNIT), False,
     "I can't check which room each heater is in right now, so I haven't changed anything."),
    # two units and no room: the resolver asks which
    ("turn off the air con", (CLIMATE, DEN_UNIT), True, "Which room"),
], ids=["unit_elsewhere", "rooms_unreadable", "two_units"])
def test_peek_no_exemption_when_the_resolver_would_not_send_to_one_unit(monkeypatch, said, house, readable, agreeing_reply):
    hub = _Hub(monkeypatch, *house, LAMP, rooms_readable=readable)
    assert asyncio.run(smart_home_service.resolves_to_climate("turn_off", skybridge_service.climate_switch(said)[1])) is False
    out = _voice(said)
    assert out["vetoed"] is True and out["gate"]["reason"] == "router_chat", out          # main's veto
    assert _typed(said)[1] == "VETOED"
    assert hub.sent == []
    # control: the real resolver, run for real on the same device words, answers without sending (its question / refusal)
    intent = skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_off", query=skybridge_service.climate_switch(said)[1])
    out = asyncio.run(smart_home_service.resolve_smart_home(intent))
    assert out["spoken_summary"].startswith(agreeing_reply) and hub.sent == [], out


def test_peek_a_room_with_a_unit_and_a_same_named_switch_is_the_switch(monkeypatch):
    """"Study Air Con" (a switch) and "Study Air Conditioner" (a unit): the resolver picks the switch, so main's veto; with the
    router agreeing the SWITCH is switched, as on main."""
    hub = _Hub(monkeypatch, CLIMATE, STUDY_AC_SWITCH, LAMP)
    said = "turn off the air con in the study"
    assert asyncio.run(smart_home_service.resolves_to_climate("turn_off", "study air con")) is False
    assert _voice(said)["vetoed"] is True and _typed(said)[1] == "VETOED" and hub.sent == []
    _voice(said, router=AGREES)
    assert hub.sent and all(p["entity_id"] == STUDY_AC_SWITCH["entity_id"] for p in hub.sent)


def test_control_peek_a_room_with_its_own_unit_is_exempt(monkeypatch):
    hub = _Hub(monkeypatch, CLIMATE, DEN_UNIT, LAMP)
    said = "turn off the air con in the study"
    assert asyncio.run(smart_home_service.resolves_to_climate("turn_off", "study air con")) is True
    _voice(said)
    assert hub.sent == _off("turn_off")


HOMES = {
    "one_unit": (CLIMATE, LAMP),
    "two_units_two_rooms": (CLIMATE, DEN_UNIT, LAMP),
    "unit_and_same_named_switch": (CLIMATE, STUDY_AC_SWITCH, LAMP),
    "switch_named_air_con": (AC_SWITCH, LAMP),
    "no_climate_unit": (LAMP, FAN),
}


def test_peek_says_climate_iff_the_real_resolver_sends_to_climate_only(monkeypatch):
    """Property over every grammar sentence (plus "in the loft", a room with no unit) in five invented homes, with no speaker
    room, the speaker in the den, and the speaker by the "Study Air Con" switch: the device check
    says "climate" exactly when the real resolver, run for real on the same action and device words, sends to climate units
    only (and at least one)."""
    sentences = list(_grammar_sentences()) + [(s.replace(" in the study", " in the loft"), a) for s, a in _grammar_sentences()
                                               if " in the study" in s]
    said_set = sorted({skybridge_service.climate_switch(s) for s, _ in sentences})
    bad = []
    runs = 0
    for home, devices in HOMES.items():
        hub = _Hub(monkeypatch, *devices)
        for speaker_room in (None, {DEN_UNIT["entity_id"]}, {STUDY_AC_SWITCH["entity_id"]}):
            for action, query in said_set:
                runs += 1
                peek = asyncio.run(smart_home_service.resolves_to_climate(action, query, speaker_room))
                hub.sent.clear()
                intent = skybridge_service.SkybridgeIntent(domain="smart_home", action=action, query=query)
                asyncio.run(smart_home_service.resolve_smart_home(intent, speaker_room))
                real = bool(hub.sent) and all(str(p["entity_id"]).startswith("climate.") for p in hub.sent)
                if peek != real:
                    bad.append((home, speaker_room, action, query, peek, list(hub.sent)))
    assert len(said_set) == 36 and runs == 540 and bad == [], bad[:20]


MAIN_REFUSED = [
    "do not switch the kettle off", "don't forget to put milk on the list", "don't put friday's alarm back to normal",
    "don't put it on cool", "don't turn off the alarm", "don't turn off the watch.", "don't turn on the lot",
    "don't turn the heater on", "don't turn the watch on", "done, i've turned the porch light on.", "i already turned off the lies.",
    "i cant see right now, someone turned the light off", "i just switched the heater on", "i turned the heater off",
    "i turned the white off yesterday", "i've switched the lamp off.", "i've turned the lamp off.", "never mind, don't put it on cool",
    "never turn it on", "no need to put it on the calendar", "set the den aircon to 22 but don't turn it on", "someone turned the heater off",
    "we made pancakes for breakfast and i flipped them", "you switched this kind of offer off.", "tell me why you dont turn on the lights",
]


@pytest.mark.parametrize("said", MAIN_REFUSED)
def test_c_everything_main_refused_is_still_refused(said):
    """Superset: every sentence in main's own tests that main's refusal (``_NEGATED_OR_REPORTED_SWITCH_RE``) matched - 37 of them,
    measured by running main's regex over every string literal in main's test files; the switch-shaped ones are listed here -
    and "tell me why you dont turn on the lights" is refused by the new check too. (All 37: 0 missed.)"""
    assert command_shapes.switch_refused(f" {said} ") is True


@pytest.mark.parametrize("said, sent", [
    ("turn on the rock and do not disturb light", [{"entity_id": "light.test_rock_and_dnd", "action": "turn_on"}]),
    ("turn the do not disturb light on", [{"entity_id": "light.test_rock_and_dnd", "action": "turn_on"}]),
    ("turn on the do not turn light", []),      # main's limitation, kept: a name holding a negated verb is refused (main: None)
    ("don't turn on the lamp", []),
])
def test_c_device_names_read_as_on_main(monkeypatch, said, sent):
    hub = _Hub(monkeypatch, dict(DND, entity_id="light.test_rock_and_dnd", name="Rock And Do Not Disturb Light"),
               dict(DND, entity_id="light.test_do_not_turn", name="Do Not Turn Light"), LAMP)
    assert command_shapes.switch_refused(said) is (not sent)
    _voice(said, router=AGREES)
    assert hub.sent == sent, said


# ── the device check and the command get the SAME selection inputs (the speaker's room) ────────────────────────────────────
def test_the_speakers_room_picks_one_of_two_units_and_is_exempt(monkeypatch):
    """Two units, the speaking panel in the den: "turn off the air con" resolves to the den's unit, so the check agrees with
    the command (same room input) and the chat verdict does not drop it; only the den's unit is switched."""
    hub = _Hub(monkeypatch, CLIMATE, DEN_UNIT, LAMP)

    async def den(context, db):
        return {DEN_UNIT["entity_id"]}

    monkeypatch.setattr(skybridge_service, "_room_eids_for_context", den)
    out = _voice("turn off the air con")
    assert out["handled"] is True and hub.sent == [{"entity_id": DEN_UNIT["entity_id"], "action": "turn_off"}], out


def test_control_without_the_speakers_room_two_units_keep_the_veto(monkeypatch):
    hub = _Hub(monkeypatch, CLIMATE, DEN_UNIT, LAMP)
    out = _voice("turn off the air con")
    assert out["vetoed"] is True and hub.sent == []


@pytest.mark.parametrize("lane", ["voice", "typed"])
def test_the_check_and_the_command_get_identical_inputs(monkeypatch, lane):
    """Spy on the resolver: the device check (peek) and the command are called with the same room input on each lane (typed
    chat has no room: None both times, so its house has one unit)."""
    _Hub(monkeypatch, *((CLIMATE, DEN_UNIT, LAMP) if lane == "voice" else (CLIMATE, LAMP)))
    calls = []
    real = smart_home_service.resolve_smart_home

    async def spy(intent, room_eids=None, **kw):
        calls.append((bool(kw.get("peek")), room_eids))
        return await real(intent, room_eids, **kw)

    async def den(context, db):
        return {DEN_UNIT["entity_id"]}

    monkeypatch.setattr(smart_home_service, "resolve_smart_home", spy)
    monkeypatch.setattr(skybridge_service, "_room_eids_for_context", den)
    if lane == "voice":
        _voice("stop the air con")
    else:
        _typed("stop the air con", monkeypatch, head_agrees=True)
    peeks = [r for p, r in calls if p]
    commands = [r for p, r in calls if not p]
    assert len(peeks) == 1 and len(commands) == 1 and peeks == commands, calls
    assert peeks[0] == ({DEN_UNIT["entity_id"]} if lane == "voice" else None)
