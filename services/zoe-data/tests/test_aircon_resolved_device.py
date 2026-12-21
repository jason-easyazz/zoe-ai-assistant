"""Air-con on / off decided on the device the resolver PICKS (2026-12-21). Every test drives the REAL parsers, gates and resolver
against a fake home hub (only the hub's listings and its one send are faked):

  A. a plain "turn off the air con" is not vetoed by a "chat" router verdict (voice) or the head (typed) when the device the
     resolver picks is a CLIMATE unit; a SWITCH named "Air Con" keeps main's veto exactly;
  B. "start / stop / kill / shut off / shut down the air con", typed "put the air con on" and "air con off" switch a CLIMATE
     unit; for any other device they read exactly as on main.

The closed grammar refuses negations, questions, reports, delays and second requests by its own form. Negated / reported
sentences for other devices and typed list adds are main's, pinned as "known, same as main".

Values said to be "measured on main" were measured on an export of main's tree (``git archive`` at 7054ffbf8) in a separate
process, and are stated literally. Every device, entity id, room and person here is invented.
"""
from __future__ import annotations

import asyncio
import contextvars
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


ADULT = True        # the turn's entry point recorded a member / the panel (``panel_principal.record_turn_home_control``)


def _in_turn(fn, verdict=ADULT):
    """Run ``fn`` as ONE turn in a fresh context: ``verdict`` is the home-control verdict its entry point recorded (True: a member
    or the panel; False: refused; None: an entry point that recorded none). Nothing leaks to the next test."""
    def turn():
        if verdict is not None:
            panel_principal.record_home_control(verdict)
        return fn()
    return contextvars.Context().run(turn)


def _arun(coro, verdict=ADULT):
    return _in_turn(lambda: asyncio.run(coro), verdict)


def _voice(said, router=None, verdict=ADULT):
    """The spoken Skybridge lane: the real parse, the real router gate with this verdict, the real resolver."""
    return _arun(skybridge_service.resolve_skybridge_request(said, USER, router_decision=router or _verdict()), verdict)


def _typed(said, monkeypatch=None, head_agrees=False, verdict=ADULT):
    """The typed chat lane as ``routers/chat.py`` runs it: ``detect_and_extract_intent``, the keyword gate (the router head
    stubbed to ``head_agrees``), the veto exemption, then ``execute_intent``, as ONE turn. -> (intent, reply |
    "VETOED")."""
    if monkeypatch is not None:
        monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: head_agrees)

    def turn():
        intent = asyncio.run(intent_router.detect_and_extract_intent(said, USER))
        if intent is None:
            return None, None
        if not fast_tiers.keyword_intent_allowed(intent.name, said, lane="chat"):
            exempt = asyncio.run(intent_router.climate_veto_exemption(intent, said))      # routers/chat.py's step after a veto
            if exempt is None:
                return intent, "VETOED"
            intent = exempt
        return intent, asyncio.run(intent_router.execute_intent(intent, USER))
    return _in_turn(turn, verdict)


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


@pytest.mark.parametrize("verdict", [False, None], ids=["refused_verdict", "no_verdict"])
def test_a_a_caller_who_may_not_drive_the_house_gets_mains_veto(monkeypatch, verdict):
    """The turn's entry point recorded a REFUSED verdict, or none at all (the real ``panel_principal`` record, nothing stubbed): no
    exemption - main's veto by voice and typed - and no read of the house of any kind (no hub read, no room lookup), nothing sent."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    rooms = _room_spy(monkeypatch)
    out = _voice("turn off the air con", verdict=verdict)
    assert out["vetoed"] is True and out["gate"]["reason"] == "router_chat", out
    assert _typed("turn off the air con", verdict=verdict)[1] == "VETOED"
    assert hub.reads == 0 and rooms == [] and hub.sent == []


def test_a_control_an_allowed_caller_gets_the_read_and_the_switch(monkeypatch):
    """Control for the test above: the same sentence and router verdict with an ALLOWED verdict does read the house (the room
    lookup and the hub listing) and switches the unit, so the zero counts above are the verdict's doing."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    rooms = _room_spy(monkeypatch)
    _voice("turn off the air con", verdict=True)
    assert hub.reads > 0 and rooms == [1] and hub.sent == _off("turn_off")


def test_a_control_a_refused_caller_with_the_router_agreeing_is_told_so(monkeypatch):
    """A REFUSED verdict recorded through the real path, with the router agreeing: main's own path, which refuses before reading
    the hub ("I can only control the house ..."), and nothing is sent. (Main's speaker-room lookup still runs on that path, as
    on main.)"""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    out = _voice("turn off the air con", router=AGREES, verdict=False)
    assert out.get("auth_required") is True and out["spoken_summary"] == panel_principal.HOME_CONTROL_REFUSAL
    assert hub.reads == 0 and hub.sent == []


@pytest.mark.parametrize("said", ["turn off the air con", "stop the air con", "start the air con", "kill the aircon",
                                  "put the air con on", "air con on", "air con off"])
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
    "put the air con on": (("smart_home", "turn_on", "air con"), ("list_add", {"item": "the air con on", "list_type": "shopping"})),
    "air con off": (("smart_home", "turn_off", "air con"), None),
    "air con on please": (("smart_home", "turn_on", "air con"), None),
}


@pytest.mark.parametrize("said, action", NEW_FORMS)
def test_b_new_forms_aimed_at_a_switch_named_air_con_read_as_on_main(monkeypatch, said, action):
    """A SWITCH named "Air Con": a form main does not parse stays unparsed (nothing claimed, nothing sent); a form main's voice
    parser reads ("air con off", "put the air con on") does what main does with the router agreeing (switches the SWITCH);
    typed, main's own reading (nothing, or main's list add of "put the air con on"; that list add is not run here)."""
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
    t = _arun(intent_router.detect_and_extract_intent(said, USER))
    assert ((t.name, t.slots) if t else None) == typed_main and hub.sent == []


def test_b_new_forms_in_a_house_with_no_air_con_read_as_on_main(monkeypatch):
    hub = _Hub(monkeypatch, LAMP, FAN)
    for said, _ in NEW_FORMS:
        out = _voice(said, router=AGREES)
        assert out["handled"] is False or out["spoken_summary"].startswith("I couldn't find"), (said, out)
        t = _arun(intent_router.detect_and_extract_intent(said, USER))
        assert ((t.name, t.slots) if t else None) == MAIN_READING[said][1], said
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
        assert _arun(intent_router.detect_and_extract_intent(said, USER)) is None
    assert hub.reads == 0


# ── the grammar never accepts a sentence the two lanes do not turn into the same on / off ─────────────────────────────────────
_OPENERS = ["", "please ", "hey zoe, ", "can you ", "could you please ", "zoe "]
_NOUNS = ["the air con", "my aircon", "the air conditioner", "the AC", "air con", "our a/c", "the air-con"]
_ROOMS = [""]
_CLOSERS = ["", " please", ", thanks", " thank you"]
_FORMS = [(f, a) for f, a in (("turn on {dev}", "turn_on"), ("turn off {dev}", "turn_off"), ("switch on {dev}", "turn_on"),
                              ("switch off {dev}", "turn_off"), ("turn {dev} on", "turn_on"), ("turn {dev} off", "turn_off"),
                              ("put {noun} on", "turn_on"),
                              ("put {noun} off", "turn_off"), ("start {noun}", "turn_on"), ("stop {noun}", "turn_off"),
                              ("kill {noun}", "turn_off"), ("{dev} on", "turn_on"),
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
    assert count == 2184 and bad == [], bad[:20]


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


@pytest.mark.parametrize("said", ["turn off the a.c.", "hey zoe, turn off the AC, thanks", "could you please stop the air con"])
def test_control_one_clause_forms_pass(said):
    assert skybridge_service.climate_switch(said) is not None


# ── parity: no new form gets further than main's "turn on / off the air con" in the same frame ───────────────────────────────
_PAIRS = [("start the air con", "turn on the air con", "started the air con"),
          ("stop the air con", "turn off the air con", "stopped the air con"),
          ("kill the air con", "turn off the air con", "killed the air con"),
          ("put the air con on", "turn the air con on", "put the air con on"),
          ("air con on", "turn on the air con", "had the air con on"),
          ("air con off", "turn off the air con", "had the air con off")]
_PAST_OF_MAIN = {"turn on the air con": "turned on the air con", "turn off the air con": "turned off the air con",
                 "turn the air con off": "turned the air con off", "turn the air con on": "turned the air con on"}
_FRAMES = ["{cmd}", "did you {cmd}", "don't {cmd}", "never {cmd}", "{cmd}?", "i already {past}", "{cmd} in ten minutes",
           "{cmd} and tell me a joke", "tell me if you {cmd}", "can you {cmd} please", "he used to {cmd}", "why did you {cmd}"]


def _sends(monkeypatch, hub, lane, said, agrees):
    hub.sent.clear()
    if lane == "voice":
        _voice(said, router=AGREES if agrees else None)
    else:
        _typed(said, monkeypatch, head_agrees=agrees)
    return [p.get("action") for p in hub.sent]


# Sentences in these frames that MAIN itself reads as a command by voice (its bare toggle, ``(.+?)\s+(on|off)$``, reads a
# negated / reported "... air con off" whose verb its negation check does not list: "shut", "put", "had", none), measured on an
# export of main's tree: the voice parse recorded here. Such a sentence is not in the climate grammar, so this PR never touches it;
# it is accepted only when the parse is still EXACTLY main's (known, same as main).
_MAIN_SAME = {
    "i already put the air con on": ("smart_home", "turn_on", "i already air con"),
    "don't air con on": ("smart_home", "turn_on", "don't air con"),
    "i already had the air con on": ("smart_home", "turn_on", "i already had air con"),
    "don't air con off": ("smart_home", "turn_off", "don't air con"),
    "i already had the air con off": ("smart_home", "turn_off", "i already had air con"),
}


def _mains_own_reading(lane, said):
    i = skybridge_service.classify_skybridge_intent(said, None)
    return (lane == "voice" and said in _MAIN_SAME and skybridge_service.climate_switch(said) is None
            and ((i.domain, i.action, i.query) if i else None) == _MAIN_SAME[said])


def test_no_new_form_is_more_permissive_than_mains_turn_on_off(monkeypatch):
    """For each frame, by voice and typed, with the router agreeing and disagreeing: a new form sends no more than main's own
    form in the same frame, and the same direction when both send; the only exceptions are main's own voice misreads of that
    exact sentence (``_MAIN_SAME``), still read exactly as main reads them."""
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
                    if n and n != m and not _mains_own_reading(lane, said_new):
                        bad.append((lane, agrees, said_new, n, said_main, m))
    assert bad == [], "\n".join(map(repr, bad))


def test_control_the_parity_check_sees_a_command(monkeypatch):
    """Control: in the plain frame both forms DO send, so the comparison above is not vacuous."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    assert _sends(monkeypatch, hub, "voice", "stop the air con", False) == ["turn_off"]
    assert _sends(monkeypatch, hub, "typed", "turn off the air con", True) == ["turn_off"]


# ── known, same as main (part C / D were taken out of this PR): pinned so a change is seen ─────────────────────────────────
@pytest.mark.parametrize("said, voice_main, typed_main", [
    # main's bare toggle reads these negated / reported sentences as commands (measured on main)
    ("don't lights off", ("smart_home", "turn_off", "don't lights"), ("smart_home", "turn_off")),
    ("i had the lights on", ("smart_home", "turn_on", "i had lights"), ("smart_home", "turn_on")),
    ("did you leave the lights on", ("smart_home", "turn_on", "did you leave lights"), None),
    # main's own negation guard
    ("don't turn the heater on", None, None),
])
def test_known_negated_and_reported_readings_are_mains(said, voice_main, typed_main):
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert ((i.domain, i.action, i.query) if i else None) == voice_main
    t = intent_router.detect_intent(said, log_miss=False)
    assert ((t.name, t.slots.get("action")) if t else None) == typed_main


@pytest.mark.parametrize("said, typed", [
    ("put the air con on and tell me a joke", ("list_add", {"item": "the air con on and tell me a joke", "list_type": "shopping"})),
    ("put the fan on the list and tell me a joke", ("list_add", {"item": "the fan on the list and tell me a joke",
                                                                  "list_type": "shopping"})),
    ("put milk on the list", ("list_add", {"item": "milk", "list_type": "shopping"})),
    ("put eggs and bread on the shopping list", ("list_add", {"item": "eggs and bread", "list_type": "shopping"})),
])
def test_known_list_adds_are_mains(monkeypatch, said, typed):
    """Typed list adds read exactly as on main, including main's limitation: "put the air con on and tell me a joke" is a list
    item (two requests: never the climate grammar). Values measured on main. Nothing is sent to the house."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP, FAN)
    assert skybridge_service.climate_switch(said) is None
    t = _arun(intent_router.detect_and_extract_intent(said, USER))
    assert ((t.name, t.slots) if t else None) == typed
    assert hub.sent == [] and hub.reads == 0


@pytest.mark.parametrize("said", ["put the air con on", "air con on", "put the AC off please"])
def test_typed_put_and_bare_forms_reach_the_unit_before_the_list_add(monkeypatch, said):
    """Main's typed list add would take "put the air con on" as an item; with a climate unit resolved, the climate path takes it."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    intent, reply = _typed(said)
    assert intent.name == "smart_home" and intent.slots.get("climate_switch") is True and reply != "VETOED", said
    assert hub.sent == _off("turn_off" if said.endswith(("off", "off please")) else "turn_on")


# ── the device check is the resolver's FINAL choice: a question, a refusal or "not there" is never an exemption ──────────────
DEN_UNIT = dict(CLIMATE, entity_id="climate.test_den_unit", name="Den Air Conditioner")
STUDY_AC_SWITCH = dict(AC_SWITCH, entity_id="switch.test_study_air_con", name="Study Air Con")


@pytest.mark.parametrize("said, house, readable, agreeing_reply", [
    # two units and no room: the resolver asks which
    ("turn off the air con", (CLIMATE, DEN_UNIT), True, "Which room"),
], ids=["two_units"])
def test_peek_no_exemption_when_the_resolver_would_not_send_to_one_unit(monkeypatch, said, house, readable, agreeing_reply):
    hub = _Hub(monkeypatch, *house, LAMP, rooms_readable=readable)
    assert _arun(smart_home_service.resolves_to_climate("turn_off", skybridge_service.climate_switch(said)[1])) is False
    out = _voice(said)
    assert out["vetoed"] is True and out["gate"]["reason"] == "router_chat", out          # main's veto
    assert _typed(said)[1] == "VETOED"
    assert hub.sent == []
    # control: the real resolver, run for real on the same device words, answers without sending (its question / refusal)
    intent = skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_off", query=skybridge_service.climate_switch(said)[1])
    out = _arun(smart_home_service.resolve_smart_home(intent))
    assert out["spoken_summary"].startswith(agreeing_reply) and hub.sent == [], out


HOMES = {
    "one_unit": (CLIMATE, LAMP),
    "two_units_two_rooms": (CLIMATE, DEN_UNIT, LAMP),
    "unit_and_same_named_switch": (CLIMATE, STUDY_AC_SWITCH, LAMP),
    "switch_named_air_con": (AC_SWITCH, LAMP),
    "no_climate_unit": (LAMP, FAN),
}


def test_peek_says_climate_iff_the_real_resolver_sends_to_climate_only(monkeypatch):
    """Property over every grammar sentence in five invented homes, with no speaker
    room, the speaker in the den, and the speaker by the "Study Air Con" switch: the device check
    says "climate" exactly when the real resolver, run for real on the same action and device words, sends to climate units
    only (and at least one)."""
    sentences = list(_grammar_sentences())
    said_set = sorted({skybridge_service.climate_switch(s) for s, _ in sentences})
    bad = []
    runs = 0
    for home, devices in HOMES.items():
        hub = _Hub(monkeypatch, *devices)
        for speaker_room in (None, {DEN_UNIT["entity_id"]}, {STUDY_AC_SWITCH["entity_id"]}):
            for action, query in said_set:
                runs += 1
                peek = _arun(smart_home_service.resolves_to_climate(action, query, speaker_room))
                hub.sent.clear()
                intent = skybridge_service.SkybridgeIntent(domain="smart_home", action=action, query=query)
                _arun(smart_home_service.resolve_smart_home(intent, speaker_room))
                real = bool(hub.sent) and all(str(p["entity_id"]).startswith("climate.") for p in hub.sent)
                if peek != real:
                    bad.append((home, speaker_room, action, query, peek, list(hub.sent)))
    assert len(said_set) == 12 and runs == 180 and bad == [], bad[:20]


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


# ── who may use the new forms: the caller's home-control verdict, on EVERY entry point (fails closed) ──────────────────────────
EVERY_FORM = [said for said, _ in skybridge_service.CLIMATE_SWITCH_ADVERTISED]


def _room_spy(monkeypatch):
    """Count the speaker-room lookups (the room table read) the voice lane makes."""
    seen = []

    async def rooms(context, db):
        seen.append(1)
        return set()

    monkeypatch.setattr(skybridge_service, "_room_eids_for_context", rooms)
    return seen


@pytest.mark.parametrize("verdict", [None, False], ids=["no_verdict_recorded", "refused_caller"])
@pytest.mark.parametrize("said", EVERY_FORM)
def test_an_unrecognised_caller_gets_nothing_by_voice(monkeypatch, said, verdict):
    """A turn whose entry point recorded no positive home-control verdict: no new form, no exemption, nothing sent, and nothing
    about the house is read on its behalf - no room lookup, no hub read (the verdict is checked FIRST). Main's own reading stays."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    rooms = _room_spy(monkeypatch)
    out = _voice(said, verdict=verdict)
    assert hub.sent == [] and hub.reads == 0 and rooms == [], (said, out, rooms)
    assert out["handled"] is False, out


@pytest.mark.parametrize("verdict", [None, False], ids=["no_verdict_recorded", "refused_caller"])
@pytest.mark.parametrize("said", EVERY_FORM)
def test_an_unrecognised_caller_gets_nothing_typed(monkeypatch, said, verdict):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    rooms = _room_spy(monkeypatch)
    intent, reply = _typed(said, monkeypatch, head_agrees=False, verdict=verdict)
    assert intent is None or "climate_switch" not in (intent.slots or {}), (said, intent)
    assert hub.reads == 0 and hub.sent == [] and rooms == [], (said, reply)


@pytest.mark.parametrize("said", EVERY_FORM)
def test_control_the_same_sentences_switch_for_an_allowed_caller(monkeypatch, said):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    _voice(said)
    assert hub.sent and all(p["entity_id"] == UNIT for p in hub.sent), said


# ── one hub budget for the device check and the command ───────────────────────────────────────────────────────────────────
class _SlowHub(_Hub):
    """``_Hub`` whose device listings wait: ``delays[i]`` seconds for the i-th listing (the last repeats)."""

    def __init__(self, monkeypatch, delays):
        super().__init__(monkeypatch, CLIMATE, LAMP)
        fast_list, fast_climate = smart_home_service.list_devices, smart_home_service._climate_devices
        calls = [0]

        async def wait():
            await asyncio.sleep(delays[min(calls[0], len(delays) - 1)])
            calls[0] += 1

        async def list_devices(climate=False):
            await wait()
            return await fast_list(climate)

        async def climate_devices():
            await wait()
            return await fast_climate()

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)


BUDGET_S = 0.4


def _timed_turn(monkeypatch, delays):
    import time as _time

    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: BUDGET_S)
    hub = _SlowHub(monkeypatch, delays)
    started = _time.monotonic()
    out = _voice("stop the air con")
    return _time.monotonic() - started, out, hub


@pytest.mark.parametrize("delays", [[0.25, 0.0], [0.0, 0.0, 0.5], [0.15, 0.15, 0.15]],
                         ids=["slow_check", "slow_command", "slow_both"])
def test_the_check_and_the_command_share_one_budget(monkeypatch, delays):
    """Through the real voice entry and the real bounded resolver, a slow hub on the check, on the command, or on both: the
    whole turn waits on the hub for no longer than ONE budget (plus a small margin)."""
    took, out, _ = _timed_turn(monkeypatch, delays)
    assert took <= BUDGET_S + 0.15, (took, out)


def test_control_two_independent_budgets_break_the_bound(monkeypatch):
    """Control: give the command a fresh full budget after the check (two budgets) and the slow-both turn overruns."""
    real = smart_home_service.resolve_smart_home_bounded

    async def fresh_budget(intent, room_eids=None, *, climate_only=False, budget=None):
        return await real(intent, room_eids, climate_only=climate_only)

    monkeypatch.setattr(smart_home_service, "resolve_smart_home_bounded", fresh_budget)
    took, _, _ = _timed_turn(monkeypatch, [0.15, 0.15, 0.15])
    assert took > BUDGET_S + 0.15, took


def test_no_budget_left_after_the_check_is_mains_timeout_answer(monkeypatch):
    """The check used the whole budget (and still said climate): the command gets main's timeout answer, nothing invented."""
    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: BUDGET_S)
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    budget = smart_home_service.HomeBudget()
    budget.left_s = 0.0
    intent = skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_off", query="air con")
    out = _arun(smart_home_service.resolve_smart_home_bounded(intent, None, climate_only=True, budget=budget))
    assert out["spoken_summary"] == ("That's taking longer than usual, so I can't confirm it went through. Give it a moment "
                                     "and check.") and hub.sent == []


def test_control_with_the_verdict_after_the_room_lookup_the_spy_fires(monkeypatch):
    """Control for the zero-read tests: the room lookup DOES run for an allowed caller's grammar sentence, so a spy that stays
    empty for an unrecognised caller is evidence of the order, not of a lookup that never happens."""
    _Hub(monkeypatch, CLIMATE, LAMP)
    rooms = _room_spy(monkeypatch)
    _voice("stop the air con")
    assert rooms == [1]


# ── typed turns: what main bounds, and the cap on what this PR adds ───────────────────────────────────────────────────────
# Main's typed command (``intent_router._execute_smart_home_intent`` -> ``resolve_smart_home``) has NO turn budget: only each
# hub call's own timeout. So the typed command is left exactly as main runs it, and only the device check is bounded (one turn
# budget): a typed turn takes at most main's command time plus one budget.
def _typed_timed(monkeypatch, delays, head_agrees=True):
    import time as _time

    hub = _SlowHub(monkeypatch, delays)
    started = _time.monotonic()
    intent, reply = _typed("stop the air con", monkeypatch, head_agrees=head_agrees)
    return _time.monotonic() - started, intent, hub


def _command_only(monkeypatch, delays):
    """Main's own typed command time for the same house (no device check): the executor alone."""
    import time as _time

    _SlowHub(monkeypatch, delays)
    intent = intent_router.Intent("smart_home", {"action": "turn_off", "entity": "device", "room": None, "query": "air con",
                                                 "climate_switch": True})
    started = _time.monotonic()
    _arun(intent_router.execute_intent(intent, USER))
    return _time.monotonic() - started


@pytest.mark.parametrize("delays, command_delays", [([1.2, 0.0], [0.0]), ([0.0, 0.0, 0.3], [0.3]), ([0.2], [0.2])],
                         ids=["slow_check", "slow_command", "slow_both"])
def test_typed_adds_at_most_one_budget_to_mains_command(monkeypatch, delays, command_delays):
    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: BUDGET_S)
    took, _, _ = _typed_timed(monkeypatch, delays)
    main_took = _command_only(monkeypatch, command_delays)
    assert took <= main_took + BUDGET_S + 0.2, (took, main_took)


def test_control_an_unbounded_typed_check_adds_more(monkeypatch):
    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: 10.0)     # the check effectively unbounded
    took, _, _ = _typed_timed(monkeypatch, [1.2, 0.0])
    assert took > BUDGET_S + 0.2, took


# ── the ORDER of operations on each lane, recorded with spies (PR body table) ──────────────────────────────────────────────
def _order_spies(monkeypatch, events):
    import panel_principal as pp

    def mark(label):
        if label not in events:
            events.append(label)

    real_verdict = pp.home_control_verdict
    monkeypatch.setattr(pp, "home_control_verdict", lambda: (mark("1 verdict"), real_verdict())[1])
    real_record = pp.record_turn_home_control

    async def record(*a, **k):
        mark("1 verdict")
        return await real_record(*a, **k)

    monkeypatch.setattr(pp, "record_turn_home_control", record)
    real_rooms = skybridge_service._room_eids_for_context

    async def rooms(context, db):
        mark("2 inputs")
        return await real_rooms(context, db)

    monkeypatch.setattr(skybridge_service, "_room_eids_for_context", rooms)
    real_resolve = smart_home_service.resolve_smart_home

    async def resolve(intent, room_eids=None, **kw):
        mark("3 peek" if kw.get("peek") else "5 command")
        return await real_resolve(intent, room_eids, **kw)

    monkeypatch.setattr(smart_home_service, "resolve_smart_home", resolve)
    real_gate = skybridge_service.skybridge_router_gate
    monkeypatch.setattr(skybridge_service, "skybridge_router_gate", lambda *a, **k: (mark("4 gate"), real_gate(*a, **k))[1])
    real_kw = fast_tiers.keyword_intent_allowed
    monkeypatch.setattr(fast_tiers, "keyword_intent_allowed", lambda *a, **k: (mark("4 gate"), real_kw(*a, **k))[1])
    real_send = smart_home_service._ha_post

    async def send(path, payload, **asked):
        mark("6 send")
        return await real_send(path, payload, **asked)

    monkeypatch.setattr(smart_home_service, "_ha_post", send)


@pytest.mark.parametrize("verdict, order", [
    (True, ["1 verdict", "2 inputs", "3 peek", "4 gate", "5 command", "6 send"]),
    (None, ["1 verdict"]), (False, ["1 verdict"])], ids=["allowed", "no_verdict", "refused"])
def test_voice_order_of_operations(monkeypatch, verdict, order):
    _Hub(monkeypatch, CLIMATE, LAMP)
    events: list = []
    _order_spies(monkeypatch, events)
    _voice("stop the air con", verdict=verdict)
    assert events == order


@pytest.mark.parametrize("verdict, order", [
    (True, ["1 verdict", "3 peek", "4 gate", "5 command", "6 send"]),       # typed chat has no room input (no step 2)
    (None, ["1 verdict"]), (False, ["1 verdict"])], ids=["allowed", "no_verdict", "refused"])
def test_typed_order_of_operations(monkeypatch, verdict, order):
    _Hub(monkeypatch, CLIMATE, LAMP)
    events: list = []
    _order_spies(monkeypatch, events)
    _typed("stop the air con", verdict=verdict)
    assert events == order


# ── the CALL LEDGER: main's own forms make exactly main's calls (room lookup, may_control_home, hub reads, sends) ───────────
# Measured with tests/aircon_ledger.py (the same harness, unchanged) on an export of main's tree (7054ffbf8), 6 sentences x
# 6 lanes, a house with one climate unit and a lamp. MAIN_CANON: main's ledger for the command the exemption runs ("turn on the
# study air con" is how the grammar hands "turn on the air con in the study" to the resolver), router / head agreeing.
MAIN_LEDGER = {
    'route_panel|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1, 'may_control_home': 1, 'room_lookup': 1},
 'route_panel|set the air con to 23': {'hub.list.climate': 2,
                                       'hub.scenes': 1,
                                       'may_control_home': 1,
                                       'room_lookup': 1,
                                       'send:climate.test_study_unit:set_temperature': 1},
 'route_panel|turn off the air con': {'hub.climate': 1,
                                      'hub.list': 1,
                                      'hub.list.climate': 1,
                                      'hub.scenes': 1,
                                      'may_control_home': 1,
                                      'room_lookup': 1,
                                      'send:climate.test_study_unit:turn_off': 1},
 'route_panel|turn off the reading lamp': {'hub.list': 2,
                                           'hub.scenes': 1,
                                           'may_control_home': 1,
                                           'room_lookup': 1,
                                           'send:light.test_reading_lamp:turn_off': 1},
 'route_panel|turn on the air con': {'hub.climate': 1,
                                     'hub.list': 1,
                                     'hub.list.climate': 1,
                                     'hub.scenes': 1,
                                     'may_control_home': 1,
                                     'room_lookup': 1,
                                     'send:climate.test_study_unit:turn_on': 1},
 'route_panel|turn on the air con in the study': {'hub.list': 2,
                                                  'hub.scenes': 1,
                                                  'may_control_home': 1,
                                                  'room_lookup': 1,
                                                  'send:light.test_reading_lamp:turn_on': 1},
 'typed_agree|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1},
 'typed_agree|set the air con to 23': {'hub.list.climate': 2,
                                       'hub.scenes': 1,
                                       'send:climate.test_study_unit:set_temperature': 1},
 'typed_agree|turn off the air con': {'hub.climate': 1,
                                      'hub.list': 1,
                                      'hub.list.climate': 1,
                                      'hub.scenes': 1,
                                      'send:climate.test_study_unit:turn_off': 1},
 'typed_agree|turn off the reading lamp': {'hub.list': 2, 'hub.scenes': 1, 'send:light.test_reading_lamp:turn_off': 1},
 'typed_agree|turn on the air con': {'hub.climate': 1,
                                     'hub.list': 1,
                                     'hub.list.climate': 1,
                                     'hub.scenes': 1,
                                     'send:climate.test_study_unit:turn_on': 1},
 'typed_agree|turn on the air con in the study': {'hub.list': 2,
                                                  'hub.scenes': 1,
                                                  'send:light.test_reading_lamp:turn_on': 1},
 'typed_disagree|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1},
 'typed_disagree|set the air con to 23': {'hub.list.climate': 2,
                                          'hub.scenes': 1,
                                          'send:climate.test_study_unit:set_temperature': 1},
 'typed_disagree|turn off the air con': {},
 'typed_disagree|turn off the reading lamp': {},
 'typed_disagree|turn on the air con': {},
 'typed_disagree|turn on the air con in the study': {},
 'voice_agree|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1, 'room_lookup': 1},
 'voice_agree|set the air con to 23': {'hub.list.climate': 2,
                                       'hub.scenes': 1,
                                       'room_lookup': 1,
                                       'send:climate.test_study_unit:set_temperature': 1},
 'voice_agree|turn off the air con': {'hub.climate': 1,
                                      'hub.list': 1,
                                      'hub.list.climate': 1,
                                      'hub.scenes': 1,
                                      'room_lookup': 1,
                                      'send:climate.test_study_unit:turn_off': 1},
 'voice_agree|turn off the reading lamp': {'hub.list': 2,
                                           'hub.scenes': 1,
                                           'room_lookup': 1,
                                           'send:light.test_reading_lamp:turn_off': 1},
 'voice_agree|turn on the air con': {'hub.climate': 1,
                                     'hub.list': 1,
                                     'hub.list.climate': 1,
                                     'hub.scenes': 1,
                                     'room_lookup': 1,
                                     'send:climate.test_study_unit:turn_on': 1},
 'voice_agree|turn on the air con in the study': {'hub.list': 2,
                                                  'hub.scenes': 1,
                                                  'room_lookup': 1,
                                                  'send:light.test_reading_lamp:turn_on': 1},
 'voice_disagree|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1, 'room_lookup': 1},
 'voice_disagree|set the air con to 23': {'hub.list.climate': 2,
                                          'hub.scenes': 1,
                                          'room_lookup': 1,
                                          'send:climate.test_study_unit:set_temperature': 1},
 'voice_disagree|turn off the air con': {},
 'voice_disagree|turn off the reading lamp': {},
 'voice_disagree|turn on the air con': {},
 'voice_disagree|turn on the air con in the study': {},
 'voice_veto_off|is the air con on': {'hub.list.climate': 1, 'hub.scenes': 1, 'room_lookup': 1},
 'voice_veto_off|set the air con to 23': {'hub.list.climate': 2,
                                          'hub.scenes': 1,
                                          'room_lookup': 1,
                                          'send:climate.test_study_unit:set_temperature': 1},
 'voice_veto_off|turn off the air con': {'hub.climate': 1,
                                         'hub.list': 1,
                                         'hub.list.climate': 1,
                                         'hub.scenes': 1,
                                         'room_lookup': 1,
                                         'send:climate.test_study_unit:turn_off': 1},
 'voice_veto_off|turn off the reading lamp': {'hub.list': 2,
                                              'hub.scenes': 1,
                                              'room_lookup': 1,
                                              'send:light.test_reading_lamp:turn_off': 1},
 'voice_veto_off|turn on the air con': {'hub.climate': 1,
                                        'hub.list': 1,
                                        'hub.list.climate': 1,
                                        'hub.scenes': 1,
                                        'room_lookup': 1,
                                        'send:climate.test_study_unit:turn_on': 1},
 'voice_veto_off|turn on the air con in the study': {'hub.list': 2,
                                                     'hub.scenes': 1,
                                                     'room_lookup': 1,
                                                     'send:light.test_reading_lamp:turn_on': 1}}

MAIN_CANON = {'typed_agree|turn off the air con': {'hub.climate': 1,
                                      'hub.list': 1,
                                      'hub.list.climate': 1,
                                      'hub.scenes': 1,
                                      'send:climate.test_study_unit:turn_off': 1},
 'typed_agree|turn on the air con': {'hub.climate': 1,
                                     'hub.list': 1,
                                     'hub.list.climate': 1,
                                     'hub.scenes': 1,
                                     'send:climate.test_study_unit:turn_on': 1},
 'typed_agree|turn on the study air con': {'hub.climate': 1,
                                           'hub.list': 1,
                                           'hub.list.climate': 1,
                                           'hub.rooms_of': 1,
                                           'hub.scenes': 1,
                                           'send:climate.test_study_unit:turn_on': 1},
 'voice_agree|turn off the air con': {'hub.climate': 1,
                                      'hub.list': 1,
                                      'hub.list.climate': 1,
                                      'hub.scenes': 1,
                                      'room_lookup': 1,
                                      'send:climate.test_study_unit:turn_off': 1},
 'voice_agree|turn on the air con': {'hub.climate': 1,
                                     'hub.list': 1,
                                     'hub.list.climate': 1,
                                     'hub.scenes': 1,
                                     'room_lookup': 1,
                                     'send:climate.test_study_unit:turn_on': 1},
 'voice_agree|turn on the study air con': {'hub.climate': 1,
                                           'hub.list': 1,
                                           'hub.list.climate': 1,
                                           'hub.rooms_of': 1,
                                           'hub.scenes': 1,
                                           'room_lookup': 1,
                                           'send:climate.test_study_unit:turn_on': 1}}


_EXEMPT = {("voice_disagree", "turn on the air con"): "voice_agree|turn on the air con",
           ("voice_disagree", "turn off the air con"): "voice_agree|turn off the air con",
           ("typed_disagree", "turn on the air con"): "typed_agree|turn on the air con",
           ("typed_disagree", "turn off the air con"): "typed_agree|turn off the air con",
           }


def _peek_ledger(action, query):
    """What ONE device check alone reads (this branch): hub reads only, by kind."""
    import aircon_ledger
    from collections import Counter

    calls = Counter()
    p = aircon_ledger._Patch()

    async def counted(kind, value):
        calls[kind] += 1
        return value

    p.set(smart_home_service, "list_devices",
          lambda climate=False: counted("hub.list" + (".climate" if climate else ""), [dict(aircon_ledger.LAMP)]
                                        + ([dict(aircon_ledger.UNIT)] if climate else [])))
    p.set(smart_home_service, "_climate_devices", lambda: counted("hub.climate", [dict(aircon_ledger.UNIT)]))
    p.set(smart_home_service, "list_scenes", lambda: counted("hub.scenes", []))
    p.set(smart_home_service, "_rooms_of", lambda ids: counted("hub.rooms_of", {}))
    try:
        assert _arun(smart_home_service.resolves_to_climate(action, query)) is True
    finally:
        p.undo()
    return dict(calls)


def test_mains_forms_make_exactly_mains_calls_on_every_lane():
    """36 cases (6 sentences x 6 lanes): this branch's ledger equals main's, EXCEPT where the exemption is what lets main's plain
    on / off through (router / head disagreeing): there the only addition over main's own command (MAIN_CANON) is ONE device
    check's hub reads - no extra room lookup, no permission check, no send."""
    import aircon_ledger

    bad = []
    for key, main in MAIN_LEDGER.items():
        lane, case = key.split("|", 1)
        got = aircon_ledger.ledger(case, lane)
        canon = _EXEMPT.get((lane, case))
        if canon is None:
            if got != main:
                bad.append((key, "main", main, "branch", got))
            continue
        said = skybridge_service.climate_switch(case)
        peek = _peek_ledger(*said)
        assert set(peek) <= {"hub.list", "hub.list.climate", "hub.climate", "hub.scenes", "hub.rooms_of"}, peek
        want = dict(MAIN_CANON[canon])
        for k, n in peek.items():
            want[k] = want.get(k, 0) + n
        if got != dict(sorted(want.items())):
            bad.append((key, "main command + one check", want, "branch", got))
    assert len(MAIN_LEDGER) == 36 and bad == [], "\n".join(map(repr, bad))


# ── every advertised form really works on every live path ──────────────────────────────────────────────────────────────────
def _route(said):
    """The ``/api/skybridge/resolve`` route function itself, for the panel (its caller check stubbed to "the panel")."""
    import panel_principal as pp
    from routers import skybridge as sky_route

    async def allowed(*a, **k):
        return True

    async def no_mark(*a, **k):
        return None

    p = __import__("aircon_ledger")._Patch()
    p.set(pp, "may_control_home", allowed)
    p.set(pp, "mark_if_panel", no_mark)
    try:
        return _arun(sky_route.resolve_skybridge_command({"message": said}, user={"user_id": "guest", "role": "guest"},
                                                         db=None, request=None), verdict=None)
    finally:
        p.undo()


PATHS = ("voice_agree", "voice_disagree", "voice_veto_off", "typed_agree", "typed_disagree", "route")


def _run_path(monkeypatch, path, said):
    if path == "voice_veto_off":
        monkeypatch.setenv("ZOE_SKYBRIDGE_ROUTER_VETO", "false")
        try:
            _voice(said)
        finally:
            monkeypatch.delenv("ZOE_SKYBRIDGE_ROUTER_VETO", raising=False)
    elif path.startswith("voice"):
        _voice(said, router=AGREES if path == "voice_agree" else None)
    elif path.startswith("typed"):
        _typed(said, monkeypatch, head_agrees=path == "typed_agree")
    else:
        _route(said)


def _sweep(monkeypatch, sentences):
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    bad = []
    for said, action in sentences:
        for path in PATHS:
            hub.sent.clear()
            _run_path(monkeypatch, path, said)
            if hub.sent != _off(action):
                bad.append((path, said, list(hub.sent)))
    return bad


def test_every_advertised_form_switches_the_unit_on_every_live_path(monkeypatch):
    """``skybridge_service.CLIMATE_SWITCH_ADVERTISED`` (the forms the docs and the PR name), and every other sentence the grammar
    accepts, on voice (router agreeing / disagreeing / veto off), typed chat (head agreeing / disagreeing) and the resolve route:
    an allowed caller's sentence switches the climate unit, in the right direction. A form that failed anywhere was taken out of
    the grammar (the "shut" forms, "switch the air con on|off", "in the <room>", a closing "now")."""
    advertised = list(skybridge_service.CLIMATE_SWITCH_ADVERTISED)
    assert len(advertised) == 13 and all(skybridge_service.climate_switch(s) == (a, "air con") for s, a in advertised)
    assert _sweep(monkeypatch, advertised) == []
    assert _sweep(monkeypatch, list(_grammar_sentences())) == []


@pytest.mark.parametrize("said", ["shut the air con off", "shut off the air con", "shut down the AC", "shut the air con down",
                                  "please switch the air con on", "switch the air con off", "turn on the air con in the study",
                                  "turn on the air con now"])
def test_forms_that_did_not_work_on_every_path_are_not_in_the_grammar(said):
    """Each of these failed to switch the unit on at least one live path (main's own parse keeps a word the resolver cannot
    match: "shut air con", "air con in study", "air con now"), so it is not advertised and not accepted: main's reading."""
    assert skybridge_service.climate_switch(said) is None


@pytest.mark.parametrize("said, voice_main", [
    ("shut the air con off", ("smart_home", "turn_off", "shut air con")), ("shut off the air con", None),
    ("shut down the AC", None), ("shut the air con down", None),
])
def test_known_shut_forms_read_as_on_main(monkeypatch, said, voice_main):
    """Known, same as main (measured on main): the "shut" forms are not this PR's. Main's voice parser reads only "shut the air
    con off", with "shut" kept in the device words (the "shut in a device name" limit), and the typed detector reads none; on
    every lane they read exactly as main reads them, and nothing new is sent by this PR."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert ((i.domain, i.action, i.query) if i else None) == voice_main
    assert intent_router.detect_intent(said, log_miss=False) is None
    for path in PATHS:
        hub.sent.clear()
        _run_path(monkeypatch, path, said)
        assert hub.sent == [], (path, said, hub.sent)


# ── ONE device check per turn, reused (panel_principal.turn_climate_check) ──────────────────────────────────────────────────
def _peek_spy(monkeypatch):
    """Count the device checks that really read the house (``resolve_smart_home(peek=True)``)."""
    peeks = []
    real = smart_home_service.resolve_smart_home

    async def spy(intent, room_eids=None, **kw):
        if kw.get("peek"):
            peeks.append(1)
        return await real(intent, room_eids, **kw)

    monkeypatch.setattr(smart_home_service, "resolve_smart_home", spy)
    return peeks


def test_voice_fall_through_after_a_timed_out_check_does_not_check_again(monkeypatch):
    """A slow hub exhausts the device check's budget on voice: Skybridge does not take the turn, and the voice route falls through
    to the typed detector IN THE SAME TURN, which gets the same "not climate" answer: one check, one bound."""
    import time as _time

    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: BUDGET_S)
    hub = _SlowHub(monkeypatch, [1.5])
    peeks = _peek_spy(monkeypatch)

    def turn():
        out = asyncio.run(skybridge_service.resolve_skybridge_request("stop the air con", USER, router_decision=_verdict()))
        typed = asyncio.run(intent_router.detect_and_extract_intent("stop the air con", USER))   # voice_command's fall-through
        return out, typed

    started = _time.monotonic()
    out, typed = _in_turn(turn)
    took = _time.monotonic() - started
    assert out["handled"] is False and typed is None and hub.sent == []
    assert peeks == [1] and took <= BUDGET_S + 0.3, (peeks, took)


@pytest.mark.parametrize("said", ["turn off the air con", "stop the air con"])
def test_typed_detection_then_veto_step_checks_once(monkeypatch, said):
    """Typed chat: detection (a new form) and the routes' veto step (main's form) share the turn's one check; asking the veto
    step again for an intent detection already marked makes no second check either."""
    hub = _Hub(monkeypatch, CLIMATE, LAMP)
    peeks = _peek_spy(monkeypatch)

    def turn():
        intent = asyncio.run(intent_router.detect_and_extract_intent(said, USER))
        if intent is None or "climate_switch" not in (intent.slots or {}):
            intent = asyncio.run(intent_router.climate_veto_exemption(intent, said))     # the head vetoed main's form
        again = asyncio.run(intent_router.climate_veto_exemption(intent, said))         # a second veto step, same turn
        return intent, again

    intent, again = _in_turn(turn)
    assert intent.slots.get("climate_switch") is True and again.slots.get("climate_switch") is True
    assert peeks == [1] and hub.sent == []


def test_voice_and_route_check_once(monkeypatch):
    _Hub(monkeypatch, CLIMATE, LAMP)
    peeks = _peek_spy(monkeypatch)
    _voice("stop the air con")
    assert peeks == [1]
    peeks.clear()
    _route("stop the air con")
    assert peeks == [1]


def test_a_turns_check_never_reaches_the_next_turn(monkeypatch):
    """Two turns in sequence in one context (as a long-lived connection runs them): the second caller is refused and gets no reuse;
    a third, allowed turn checks afresh."""
    _Hub(monkeypatch, CLIMATE, LAMP)
    peeks = _peek_spy(monkeypatch)

    def turns():
        import panel_principal as pp

        out = []
        for allowed in (True, False, True):
            pp.record_home_control(allowed)          # each turn's entry point records its own verdict
            out.append(asyncio.run(smart_home_service.resolves_to_climate("turn_off", "air con")))
        return out

    assert contextvars.Context().run(turns) == [True, False, True]
    assert peeks == [1, 1]


def test_concurrent_turns_never_share_a_check(monkeypatch):
    """Two turns running at once (two tasks, each with its own verdict): each makes its own check; a repeat inside one is reused."""
    _Hub(monkeypatch, CLIMATE, LAMP)
    peeks = _peek_spy(monkeypatch)

    async def one_turn(allowed):
        import panel_principal as pp

        pp.record_home_control(allowed)
        first = await smart_home_service.resolves_to_climate("turn_off", "air con")
        await asyncio.sleep(0)
        second = await smart_home_service.resolves_to_climate("turn_off", "air con")
        return first, second

    async def both():
        return await asyncio.gather(asyncio.create_task(one_turn(True)), asyncio.create_task(one_turn(False)),
                                    asyncio.create_task(one_turn(True)))

    assert contextvars.Context().run(lambda: asyncio.run(both())) == [(True, True), (False, False), (True, True)]
    assert peeks == [1, 1]
