"""Air con by voice and typed chat, reliably (ability check, 2026-12-21). One block per fix, each driving the REAL parse, gate and
resolver against a fake home hub (only the hub's listings and its one send are faked):

  1. a whole-utterance on / off that NAMES its device is not vetoed by a "chat" router verdict (the Skybridge gate and the typed
     keyword gate), while a sentence that only talks about switching something keeps the veto; who may switch it is unchanged;
  2. "start / stop / shut off / kill the air con", a temperature in words;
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


# ── 1. a plain air-con on / off is not vetoed by a chat verdict; every other device is exactly main's ─────────────────────────
CLIMATE = [("turn on the air con", "turn_on"), ("turn the AC off", "turn_off"), ("could you turn on the air conditioner", "turn_on"),
           ("stop the air con please", "turn_off"), ("switch off the aircon", "turn_off")]


@pytest.mark.parametrize("said, action", CLIMATE)
def test_chat_verdict_does_not_veto_an_air_con_on_off_by_voice(monkeypatch, caplog, said, action):
    hub = _Hub(monkeypatch, [_unit(state="off" if action == "turn_on" else "cool", on=action == "turn_off"), LAMP])
    caplog.set_level(logging.INFO, logger="skybridge_service")
    out = _voice(said)
    assert out["handled"] is True and not out.get("vetoed"), said
    assert hub.sent == [{"entity_id": UNIT, "action": action}], said
    assert "decision=allow reason=climate_switch" in caplog.text


@pytest.mark.parametrize("said, action", CLIMATE)
def test_head_does_not_veto_an_air_con_on_off_typed(monkeypatch, said, action):
    hub = _Hub(monkeypatch, [_unit(state="off" if action == "turn_on" else "cool", on=action == "turn_off"), LAMP])
    intent, reply = _typed(said)
    assert intent is not None and intent.name == "smart_home" and reply != "VETOED", said
    assert hub.sent == [{"entity_id": UNIT, "action": action}], said


# Every other device: main's behaviour under a chat verdict, by voice and typed (the two sentences of the P1 finding included).
# (said, parsed by the voice parser, claimed by the typed detector as a home command): each expectation is the input's own.
MAIN_VETOED = [("switch off the reading lamp", True, True), ("reading lamp on please", True, False),
               ("turn off the lights", True, True), ("don't turn the light off", False, True),
               ("never turn the lights off", False, True)]
# Negated, questioned, reported, delayed and two-request air-con sentences: never exempted.
REFUSED = [
    ("don't turn the air con off", False, False), ("never turn off the air con", False, False),
    ("do not switch the air conditioner on", False, False), ("did you turn off the air con", True, False),
    ("he turned on the air con", False, False), ("he used to turn on the air con", True, False),
    ("turn off the air con in ten minutes", True, True), ("turn on the air con and the lights", True, True),
    ("air con off, lights on", True, True), ("can you tell me if the air con is on", True, False),
]


@pytest.mark.parametrize("said, voice_parses, typed_claims", MAIN_VETOED + REFUSED)
def test_everything_but_a_plain_air_con_on_off_keeps_mains_veto(monkeypatch, said, voice_parses, typed_claims):
    """Under a disagreeing router: a parsed turn is vetoed (as on main), an unparsed one is never claimed, and nothing is sent."""
    hub = _Hub(monkeypatch, [_unit(), LAMP])
    assert skybridge_service.climate_switch(said) is False, said
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert (intent is not None and intent.domain == "smart_home") is voice_parses, (said, intent)
    out = _voice(said)
    assert out["handled"] is False and bool(out.get("vetoed")) is voice_parses, said
    typed = intent_router.detect_intent(said, log_miss=False)
    assert (typed is not None and typed.name == "smart_home") is typed_claims, (said, typed)
    assert _typed(said)[1] == ("VETOED" if typed_claims else None), said
    assert hub.sent == []


def test_control_the_same_parse_runs_when_the_router_agrees_voice(monkeypatch):
    """Control: "did you turn off the air con" IS parsed as an off by voice, so the router's veto is what keeps it from running."""
    hub = _Hub(monkeypatch, [_unit(), dict(LAMP, on=True, state="on")])
    _voice("did you turn off the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert hub.sent == [{"entity_id": UNIT, "action": "turn_off"}]


def test_control_the_same_parse_runs_when_the_head_agrees_typed(monkeypatch):
    """Control: "don't turn the light off" IS claimed as an off by the typed detector (as on main), so the head's veto is what
    keeps it from running."""
    hub = _Hub(monkeypatch, [_unit(), dict(LAMP, on=True, state="on")])
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: True)
    _typed("don't turn the light off")
    assert hub.sent == [{"entity_id": LAMP["entity_id"], "action": "turn_off"}]


# ── the grammar never accepts a sentence the parsers do not turn into the same intent ──────────────────────────────────────────
_OPENERS = ["", "please ", "hey zoe, ", "can you ", "could you please "]
_NOUNS = ["the air con", "my aircon", "the air conditioner", "the AC", "air con"]
_ROOMS = ["", " in the study", " in the living room"]
_CLOSERS = ["", " please", ", thanks"]
# (template, action): {dev} takes a room, {noun} does not (the grammar's own split)
_FORMS = [("turn on {dev}", "turn_on"), ("turn off {dev}", "turn_off"), ("switch on {dev}", "turn_on"),
          ("switch off {dev}", "turn_off"), ("turn {dev} on", "turn_on"), ("turn {dev} off", "turn_off"),
          ("switch {dev} on", "turn_on"), ("switch {dev} off", "turn_off"), ("put {dev} on", "turn_on"),
          ("put {dev} off", "turn_off"), ("start {noun}", "turn_on"), ("stop {noun}", "turn_off"), ("kill {noun}", "turn_off"),
          ("shut off {noun}", "turn_off"), ("shut down {noun}", "turn_off"), ("shut {noun} off", "turn_off"),
          ("shut {noun} down", "turn_off"), ("{dev} on", "turn_on"), ("{dev} off", "turn_off")]


def _grammar_sentences():
    for form, action in _FORMS:
        for noun in _NOUNS:
            for room in (_ROOMS if "{dev}" in form else [""]):
                for opener in _OPENERS:
                    for closer in _CLOSERS:
                        said = opener + form.format(dev=noun + room, noun=noun) + closer
                        yield said, action, room.split("the ", 1)[-1] if room else ""


def test_every_sentence_the_grammar_accepts_parses_to_the_same_intent_on_both_lanes():
    """Property (the grammar is finite; every form, every noun, sampled rooms, openers, closers): whatever ``climate_switch``
    accepts, the voice parser AND the typed detector turn into a verified smart-home on / off in that direction, naming the
    room when one was said. An accepted-but-unparsed sentence is a gate bypass with nothing behind it: it fails here."""
    bad: list = []
    count = 0
    for said, action, room in _grammar_sentences():
        if not skybridge_service.climate_switch(said):
            bad.append((said, "grammar refused its own sentence"))
            continue
        count += 1
        voice = skybridge_service.classify_skybridge_intent(said, None)
        if (voice is None or voice.domain != "smart_home" or voice.action != action or voice.device_unverified
                or (room and room not in (voice.query or ""))):
            bad.append((said, "voice", voice and (voice.domain, voice.action, voice.query, voice.device_unverified)))
        typed = intent_router.detect_intent(said, log_miss=False)
        slots = (typed.slots or {}) if typed is not None else {}
        if (typed is None or typed.name != "smart_home" or slots.get("action") != action
                or (room and room not in str(slots.get("query") or ""))):
            bad.append((said, "typed", typed and (typed.name, slots)))
    assert count > 1000 and bad == [], bad[:25]


def test_a_trailing_question_mark_is_a_question_unless_it_is_a_polite_request(monkeypatch):
    """A question never gets the switch exemption: "air con off?" and "turn on the air con?" stay vetoed on both lanes; "is the
    air con off?" is the status QUESTION it always was (answered from the unit's state, as on main; nothing is switched)."""
    hub = _Hub(monkeypatch, [_unit(state="off", on=False), LAMP])
    # (typed: "air con off?" is claimed by no detector, as on main; "turn on the air con?" is, and the head's veto stands)
    for said, typed_reply in (("air con off?", None), ("turn on the air con?", "VETOED")):
        assert skybridge_service.climate_switch(said) is False, said
        out = _voice(said)
        assert out["handled"] is False and out.get("vetoed") is True, (said, out)
        assert _typed(said)[1] == typed_reply, said
    said = "is the air con off?"
    assert skybridge_service.climate_switch(said) is False
    out = _voice(said)
    assert out["intent"]["action"] == "climate_status" and out["spoken_summary"].startswith(f"{NAME} is off"), out
    assert _typed(said)[1].startswith(f"{NAME} is off")
    assert hub.sent == []
    assert skybridge_service.climate_switch("can you turn on the air con?") is True
    out = _voice("can you turn on the air con?")
    assert out["handled"] is True and hub.sent == [{"entity_id": UNIT, "action": "turn_on"}]


# ── parity: no form this PR added is more permissive than main's own "turn on / off the air con" in the same frame ──────────────
# (new form, main's equivalent form, past tense of the new form)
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
           "{cmd} and tell me a joke", "{cmd} and play some music", "tell me if you {cmd}", "can you {cmd} please",
           "he used to {cmd}", "why did you {cmd}"]


def _parse_class(domain_action):
    """none | turn_on | turn_off (a command) | other: the class of what a parser made of the words."""
    if domain_action is None:
        return "none"
    domain, action = domain_action
    return action if (domain == "smart_home" and action in ("turn_on", "turn_off")) else f"{domain}.{action}"


def _rank(cls, allowed):
    """How far the words get: 0 = nothing claimed / vetoed, 1 = a read or an answer that changes nothing, 2 = a command runs."""
    if cls == "none" or not allowed:
        return 0
    return 2 if cls in ("turn_on", "turn_off") or cls.split(".")[-1].startswith("set_") else 1


def _voice_outcome(said, router):
    i = skybridge_service.classify_skybridge_intent(said, None)
    cls = _parse_class((i.domain, i.action) if i is not None else None)
    if i is None:
        return cls, False
    return cls, skybridge_service.skybridge_router_gate(said, i, router)[0] == "allow"


def _typed_outcome(monkeypatch, said, head_agrees):
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: head_agrees)
    d = intent_router.detect_intent(said, log_miss=False)
    cls = _parse_class((d.name, (d.slots or {}).get("action")) if d is not None else None)
    if d is None:
        return cls, False
    return cls, fast_tiers.keyword_intent_allowed(d.name, said, lane="chat")


# Sentences in these frames that main ITSELF already reads this way, measured on an export of main's tree (2026-12-21): the
# voice parser's bare toggle (``_classify_smart_home``, "Bare toggle: lights on, fan off", ``(.+?)\s+(on|off)$``) reads a
# negated / reported "... the air con off" whose verb its negation check does not list ("shut", "put", "had", none), and the
# typed list add (``^put (.+)$``) reads "put the air con on <more>" as an item. Pre-existing on main, not this PR's forms: a
# result here is accepted only when it is EXACTLY main's for that sentence and lane.
_MAIN_SAME = {
    "don't shut the air con off": ("voice", "turn_off"), "never shut the air con off": ("voice", "turn_off"),
    "i already shut the air con off": ("voice", "turn_off"), "i already put the air con on": ("voice", "turn_on"),
    "don't air con off": ("voice", "turn_off"), "don't air con on": ("voice", "turn_on"),
    "never air con off": ("voice", "turn_off"), "never air con on": ("voice", "turn_on"),
    "i already had the air con off": ("voice", "turn_off"), "i already had the air con on": ("voice", "turn_on"),
    "put the air con on and tell me a joke": ("typed", "list_add.None"),
    "put the air con on and play some music": ("typed", "list_add.None"),
    "put the air con on in ten minutes": ("typed", "list_add.None"),
}


def _parity_violations(monkeypatch):
    bad = []
    for new, main_form, past in _PAIRS:
        for frame in _FRAMES:
            said_new = frame.format(cmd=new, past=past)
            said_main = frame.format(cmd=main_form, past=_PAST_OF_MAIN[main_form])
            for lane, agrees in (("voice", True), ("voice", False), ("typed", True), ("typed", False)):
                if lane == "voice":
                    router = _verdict("smart_home", head_top="smart_home") if agrees else _verdict()
                    n, m = _voice_outcome(said_new, router), _voice_outcome(said_main, router)
                else:
                    n, m = _typed_outcome(monkeypatch, said_new, agrees), _typed_outcome(monkeypatch, said_main, agrees)
                rn, rm = _rank(*n), _rank(*m)
                if rn > rm or (rn == 2 and n[0] != m[0]):
                    if _MAIN_SAME.get(said_new) == (lane, n[0]):
                        continue                       # exactly main's reading of this very sentence (see _MAIN_SAME)
                    bad.append((lane, "router agrees" if agrees else "router disagrees", said_new, n, said_main, m))
    return bad


def test_every_new_on_off_form_is_no_more_permissive_than_mains_turn_on_off(monkeypatch):
    """For each frame (plain, question, negation, report, delay, two requests ...), by voice and typed, with the router agreeing
    and disagreeing: a form this PR added never gets further than main's own "turn on / off the air con" in the same frame,
    and when both run they run in the same direction."""
    bad = _parity_violations(monkeypatch)
    assert bad == [], "\n".join(map(repr, bad))


# number words: exactly the digit setpoint main already parses, in every frame (the words are only rewritten to digits)
@pytest.mark.parametrize("frame", _FRAMES)
def test_temperature_words_parse_exactly_as_the_digits_do(frame):
    for words, digits in (("set the air con to twenty three", "set the air con to 23"),
                          ("set the air con to twenty two and a half", "set the air con to 22.5")):
        said_w, said_d = frame.format(cmd=words, past=words), frame.format(cmd=digits, past=digits)
        w, d = skybridge_service.classify_skybridge_intent(said_w, None), skybridge_service.classify_skybridge_intent(said_d, None)
        assert (w and (w.domain, w.action, getattr(w, "degrees", None))) == (d and (d.domain, d.action, getattr(d, "degrees", None))), \
            (said_w, said_d)
        tw, td = intent_router.detect_intent(said_w, log_miss=False), intent_router.detect_intent(said_d, log_miss=False)
        assert (tw and (tw.name, tw.slots)) == (td and (td.name, td.slots)), (said_w, said_d)


# the indoor-temperature read is a READ in every frame: never a command, nothing ever sent. (frame, what the voice parser and
# the typed detector make of it - measured; main makes nothing of any of them.) "... and turn on the lights" is left out: main
# itself reads it as a LIGHT command (the voice switch matcher), so it is no test of the indoor read.
INDOOR_FRAMES = [("{q}", "indoor_temperature", "indoor_temperature"), ("{q}?", "indoor_temperature", "indoor_temperature"),
                 ("don't tell me {q}", None, None), ("never mind {q}", None, None), ("{q} in ten minutes", None, None),
                 ("tell me {q}", None, None)]


def _indoor_read_is_never_a_command(monkeypatch, frame, voice_action, typed_action):
    hub = _Hub(monkeypatch, [_unit(), LAMP])
    said = frame.format(q="what's the temperature in the house")
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert (i.action if i is not None else None) == voice_action, (said, i)
    for router in (_verdict("smart_home", head_top="smart_home"), _verdict()):     # the router agreeing, then disagreeing
        out = _voice(said, router=router)
        assert (out.get("intent") or {}).get("action") == voice_action and hub.sent == [], (said, out, hub.sent)
    t = intent_router.detect_intent(said, log_miss=False)
    assert ((t.slots or {}).get("action") if t is not None else None) == typed_action, (said, t)
    for head in (True, False):
        monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, _h=head, **k: _h)
        _typed(said)
        assert hub.sent == [], (said, hub.sent)


@pytest.mark.parametrize("frame, voice_action, typed_action", INDOOR_FRAMES)
def test_the_indoor_read_never_becomes_a_command(monkeypatch, frame, voice_action, typed_action):
    _indoor_read_is_never_a_command(monkeypatch, frame, voice_action, typed_action)


def test_control_an_indoor_parse_that_became_a_command_fails_the_check(monkeypatch):
    """Control: make the plain indoor question parse as an air-con ON; the same check must fail (it sends, and the parse
    is not the read)."""
    real = skybridge_service._classify_climate_setting

    def as_command(text):
        if "temperature in the house" in text:
            return skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_on", query="air con")
        return real(text)

    monkeypatch.setattr(skybridge_service, "_classify_climate_setting", as_command)
    with pytest.raises(AssertionError):
        _indoor_read_is_never_a_command(monkeypatch, "{q}", "indoor_temperature", "indoor_temperature")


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


@pytest.mark.parametrize("said", ["don't turn the air con off", "dont turn off the ac", "do not switch the air conditioner on",
                                  "never turn off the air con", "stop turning the air con off", "did you turn off the air con",
                                  "he turned on the air con", "turn on the air con and the lights",
                                  "turn off the air con in ten minutes"])
def test_the_refusals_hold_on_their_own(said):
    """The refusal step by itself (the closed grammar is the first line and already admits none of these)."""
    assert skybridge_service._switch_refused(said) is True, said


@pytest.mark.parametrize("said", ["turn off the air con", "stop the air con", "air con on please"])
def test_control_the_refusals_pass_a_plain_command(said):
    assert skybridge_service._switch_refused(said) is False, said


@pytest.mark.parametrize("said", ["turn the lamp off later", "turn on the air con at 7", "switch on the air con tonight",
                                  "turn on the air con after an hour", "turn off the air con in ten minutes"])
def test_a_command_for_later_is_never_exempted(said):
    assert skybridge_service.climate_switch(said) is False, said


@pytest.mark.parametrize("said", ["air con off", "turn on the AC, please", "hey zoe, turn off the air con", "shut the a.c. off",
                                  "turn on the air con in the study"])
def test_control_plain_air_con_forms_pass(said):
    assert skybridge_service.climate_switch(said) is True, said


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


# (said, main's voice parse - measured on main's tree): the new verbs change none of them
@pytest.mark.parametrize("said, parse", [("stop the music", ("music", "stop")), ("start the timer", ("timer", "create")),
                                         ("stop the timer", ("timer", "cancel")), ("kill the lights", None), ("start the car", None)])
def test_the_new_verbs_claim_only_a_climate_unit(said, parse):
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert ((intent.domain, intent.action) if intent is not None else None) == parse, said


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


@pytest.mark.parametrize("said", ["is the air con in heat mode?", "is the air con in cool mode?"])
def test_a_mode_question_reads_as_on_main(monkeypatch, said):
    """Main claims neither (measured on main's tree): no parse by voice or typed, nothing sent, whatever the router says."""
    hub = _Hub(monkeypatch, [_unit(state="off", on=False)])
    assert skybridge_service.classify_skybridge_intent(said, None) is None
    assert intent_router.detect_intent(said, log_miss=False) is None
    assert _voice(said, router=_verdict("smart_home", head_top="smart_home"))["handled"] is False
    assert hub.sent == []


def test_control_a_mode_command_reads_as_on_main(monkeypatch):
    """Control: main's own mode command still sets the mode."""
    hub = _Hub(monkeypatch, [_unit()])
    _voice("set the air con to fan mode", router=_verdict("smart_home", head_top="smart_home"))
    assert hub.sent == [{"entity_id": UNIT, "action": "set_hvac_mode", "data": {"hvac_mode": "fan_only"}}]


def test_fan_speed_keeps_its_own_shape():
    intent = skybridge_service.classify_skybridge_intent("set the air con fan to low", None)
    assert intent.action == "set_fan_mode" and intent.setting == "low"


# ── 3. typed "put the air con on" is the unit, "put milk on the list" is a list add ─────────────────────────────────────────
def test_put_the_air_con_on_switches_the_unit(monkeypatch):
    hub = _Hub(monkeypatch, [_unit(state="off", on=False)])
    intent, reply = _typed("put the air con on")
    assert intent.name == "smart_home" and hub.sent == [{"entity_id": UNIT, "action": "turn_on"}]
    assert reply == f"Turned {NAME} on."


# Main's typed reading of these, measured on an export of main's tree (intent_router on main: the lights pattern reads "put the
# light on" / "shut the lights off"; only turn / switch / flip open the general device switch, so "put the kettle on" is a list
# add and "start / stop the fan" are claimed by nothing). The air con alone gained put / start / stop / kill / shut, through
# ``climate_switch``; these must read exactly as on main.
@pytest.mark.parametrize("said, name, slots", [
    ("put the light on", "smart_home", {"action": "turn_on", "entity": "light", "room": None}),
    ("shut the lights off", "smart_home", {"action": "turn_off", "entity": "light", "room": None}),
    ("put the kettle on", "list_add", {"item": "the kettle on", "list_type": "shopping"}),
    ("start the fan", None, None), ("stop the fan", None, None)])
def test_typed_other_devices_read_as_on_main(said, name, slots):
    intent = intent_router.detect_intent(said, log_miss=False)
    assert (intent.name if intent is not None else None) == name, (said, intent)
    assert (intent.slots if intent is not None else None) == slots, (said, intent)


@pytest.mark.parametrize("said, action", [("put the air con on", "turn_on"), ("start the air con", "turn_on"),
                                          ("stop the AC", "turn_off"), ("kill the aircon", "turn_off")])
def test_control_typed_air_con_verbs_switch(said, action):
    intent = intent_router.detect_intent(said, log_miss=False)
    assert intent is not None and intent.name == "smart_home" and intent.slots.get("action") == action, (said, intent)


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
])
def test_back_on_the_re_read_the_command_goes_through(monkeypatch, said, sent):
    hub = _Hub(monkeypatch, [_unit(**OFFLINE), dict(LAMP, **OFFLINE)])
    spy = _WaitSpy(hub, [_unit(state="off", on=False), LAMP])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert len(spy.marks) == 1 and hub.sent == [sent], said
    assert "isn't connected" not in out["spoken_summary"]


@pytest.mark.parametrize("said, name", [("turn on the air con", NAME), ("set the air con to 23", NAME)])
def test_still_away_is_one_plain_sentence_and_nothing_sent(monkeypatch, said, name):
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: True)       # the head agrees: the gate is not under test here
    lamp_off = dict(LAMP, **OFFLINE)
    hub = _Hub(monkeypatch, [_unit(**OFFLINE), lamp_off])
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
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


@pytest.mark.parametrize("said", ["dim the reading lamp to 40%", "turn off the reading lamp", "turn on the reading lamp"])
def test_any_other_device_offline_fails_at_once_as_on_main(monkeypatch, said):
    """The re-read is for the AIR CON only: an offline light, switched or dimmed, keeps main's immediate reply - no wait, no
    second read, nothing sent (main: ``f"{name} looks offline right now."``, smart_home_service on main)."""
    hub = _Hub(monkeypatch, [_unit(), dict(LAMP, **OFFLINE)])
    spy = _WaitSpy(hub, [_unit(), dict(LAMP, on=True, state="on")])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    intent = skybridge_service.classify_skybridge_intent(said, None)
    assert intent is not None and intent.domain == "smart_home", said
    out = asyncio.run(smart_home_service.resolve_smart_home(intent))
    assert out["spoken_summary"] == "Reading Lamp looks offline right now.", said
    assert spy.marks == [] and hub.reads == 1 and hub.sent == [], said


def test_control_the_air_con_offline_is_re_read(monkeypatch):
    """Control: the same spy and an offline AIR CON: the one wait happens and the command goes through."""
    hub = _Hub(monkeypatch, [_unit(**OFFLINE), LAMP])
    spy = _WaitSpy(hub, [_unit(), LAMP])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    intent = skybridge_service.classify_skybridge_intent("turn off the air con", None)
    asyncio.run(smart_home_service.resolve_smart_home(intent))
    assert len(spy.marks) == 1 and hub.sent == [{"entity_id": UNIT, "action": "turn_off"}]


HALL = {"entity_id": "light.test_hall", "name": "Hall Light", "domain": "light", "state": "on", "on": True, "available": True,
        "dimmable": True, "brightness": 100}
PORCH = {"entity_id": "light.test_porch", "name": "Porch Light", "domain": "light", "state": "on", "on": True,
         "available": True, "dimmable": True, "brightness": 100}
UNIT_B = "climate.test_unit_r"


@pytest.mark.parametrize("devices, intent, live_eid", [
    ([HALL, dict(PORCH, **OFFLINE)], skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_off", query="lights"),
     HALL["entity_id"]),
    # two air-con units, one offline ("turn them off" right after both were controlled: the follow-up's exact ids)
    ([_unit(), _unit(entity_id=UNIT_B, name="Rook Air Conditioner", **OFFLINE)],
     skybridge_service.SkybridgeIntent(domain="smart_home", action="turn_off", entity_ids=(UNIT, UNIT_B)), UNIT),
])
def test_a_partly_offline_group_keeps_mains_behaviour(monkeypatch, devices, intent, live_eid):
    """Only when EVERY target is offline is there a re-read: a group with one target offline drops it as on main - no wait, no
    second read, the live target switched."""
    hub = _Hub(monkeypatch, devices)
    spy = _WaitSpy(hub, devices)
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = asyncio.run(smart_home_service.resolve_smart_home(intent))
    assert spy.marks == [] and hub.sent == [{"entity_id": live_eid, "action": "turn_off"}], out["spoken_summary"]
    assert "isn't connected" not in out["spoken_summary"]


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
