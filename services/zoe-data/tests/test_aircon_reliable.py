"""Air con by voice and typed chat, reliably (ability check, 2026-12-21). One block per fix, each driving the REAL parse, gate and
resolver against a fake home hub (only the hub's listings and its one send are faked):

  1. a climate unit that reads ``unavailable`` for an on / off (every target offline) or a setting is read ONCE more after a
     short wait (never blocking the event loop): back = the command goes through; still away = one plain sentence and nothing
     sent; every other device (decided on the RESOLVED entity's domain, never on its name) keeps main's immediate reply;
  2. "what's the temperature in the house" is the climate unit's MEASURED temperature, never its set point;
  3. a temperature said in words ("twenty three") is the digit setting main already parses.

Every device, entity id, room and person here is invented.
"""
from __future__ import annotations

import asyncio

import pytest

import fast_tiers
import intent_router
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


# frames for the number-words parity: plain, questions, negations, reports, delays, two requests
_FRAMES = ["{cmd}", "did you {cmd}", "don't {cmd}", "never {cmd}", "{cmd}?", "i already {past}", "{cmd} in ten minutes",
           "{cmd} and tell me a joke", "{cmd} and play some music", "tell me if you {cmd}", "can you {cmd} please",
           "he used to {cmd}", "why did you {cmd}"]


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


# ── 1. an offline climate unit: one re-read, then the truth ──────────────────────────────────────────────────────────────────────────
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


# The re-read is decided on the RESOLVED entity's domain (climate.*), never on the words: a SWITCH the household named "Air Con"
# (main's resolution picks an ordinary device first) is an ordinary device, and keeps main's immediate reply.
AIRCON_SWITCH = {"entity_id": "switch.test_air_con_plug", "name": "Air Con", "domain": "switch", "state": "off", "on": False,
                 "available": True, "dimmable": False, "brightness": None}


@pytest.mark.parametrize("said", ["turn off the air con", "turn on the air con"])
def test_an_offline_switch_named_air_con_keeps_mains_reply(monkeypatch, said):
    devices = [dict(AIRCON_SWITCH, **OFFLINE)]
    hub = _Hub(monkeypatch, devices)
    spy = _WaitSpy(hub, [AIRCON_SWITCH])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    out = asyncio.run(smart_home_service.resolve_smart_home(skybridge_service.classify_skybridge_intent(said, None)))
    assert out["spoken_summary"] == "Air Con looks offline right now.", said
    assert spy.marks == [] and hub.reads == 1 and hub.sent == [], said


def test_control_an_offline_climate_unit_with_the_same_words_is_re_read(monkeypatch):
    """Control: the same words, the same spy, but the resolved entity IS a climate unit: the one re-read happens."""
    hub = _Hub(monkeypatch, [_unit(**OFFLINE)])
    spy = _WaitSpy(hub, [_unit()])
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    asyncio.run(smart_home_service.resolve_smart_home(skybridge_service.classify_skybridge_intent("turn off the air con", None)))
    assert len(spy.marks) == 1 and hub.sent == [{"entity_id": UNIT, "action": "turn_off"}]


def test_number_words_reach_only_a_climate_unit(monkeypatch):
    """A switch named "Heating" is no climate unit: "set the heating to twenty one" does exactly what the digits do (main's
    reply, nothing sent); a climate unit gets the setting."""
    heating = {"entity_id": "switch.test_heating", "name": "Heating", "domain": "switch", "state": "off", "on": False,
               "available": True, "dimmable": False, "brightness": None}
    hub = _Hub(monkeypatch, [heating])
    words = _voice("set the heating to twenty one", router=_verdict("smart_home", head_top="smart_home"))
    digits = _voice("set the heating to 21", router=_verdict("smart_home", head_top="smart_home"))
    assert words["spoken_summary"] == digits["spoken_summary"] and hub.sent == []
    hub2 = _Hub(monkeypatch, [_unit()])
    _voice("set the air con to twenty one", router=_verdict("smart_home", head_top="smart_home"))
    assert hub2.sent == [{"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": 21.0}}]


# ── the retry fits the bounded voice turn (``resolve_smart_home_bounded``) ─────────────────────────────────────────────────────
# Real (short) time, every duration scaled by _SCALE: the turn budget, the wait and the retry allowances. Margins are hundreds of
# milliseconds, never a race.
_SCALE = 0.2
GENERIC_TIMEOUT = "That's taking longer than usual"


def _bounded_hub(monkeypatch, *, budget_s, back_after_s=None, first_read_s=0.0, reread_s=0.0, refresh_s=0.0, send_s=0.0,
                 call_timeout_s=4.0):
    """The bridge faked with REAL delays: the unit is offline until ``back_after_s`` (scaled) after the turn starts (None = never
    back); the first listing takes ``first_read_s`` (scaled). Budget, wait and allowances scaled the same way."""
    hub = _Hub(monkeypatch, [_unit(**OFFLINE)])
    monkeypatch.setattr(smart_home_service, "turn_budget_s", lambda: budget_s * _SCALE)
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 3.0 * _SCALE)
    for name in ("OFFLINE_RETRY_READ_S", "OFFLINE_RETRY_MARGIN_S", "_REFRESH_BUDGET_S"):
        monkeypatch.setattr(smart_home_service, name, getattr(smart_home_service, name) * _SCALE)
    monkeypatch.setattr(smart_home_service, "_call_timeout_s", lambda: call_timeout_s * _SCALE)
    state = {"t0": None, "reads": 0}

    def unit_now():
        loop_t = asyncio.get_running_loop().time()
        state["t0"] = state["t0"] if state["t0"] is not None else loop_t
        back = back_after_s is not None and loop_t - state["t0"] >= back_after_s * _SCALE
        return _unit(state="off", on=False) if back else _unit(**OFFLINE)

    async def list_devices(climate=False):
        unit_now()
        state["reads"] += 1
        state["lists"] = state.get("lists", 0) + 1     # listings only: 1st = the turn's, 2nd = the re-read, 3rd = the refresh
        delay = {1: first_read_s, 2: reread_s}.get(state["lists"], refresh_s)
        if delay:
            await asyncio.sleep(delay * _SCALE)
        return [unit_now()] if climate else []

    async def post(path, payload, **asked):
        if send_s:
            await asyncio.sleep(send_s * _SCALE)
        hub.sent.append(payload)
        return {"message": "Successfully executed"}

    monkeypatch.setattr(smart_home_service, "_ha_post", post)

    async def climate_devices():
        state["reads"] += 1
        return [unit_now()]

    monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
    monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
    return hub


_SENT = {"turn on the air con": {"entity_id": UNIT, "action": "turn_on"},
         "set the air con to 23": {"entity_id": UNIT, "action": "set_temperature", "data": {"temperature": 23.0}}}


@pytest.mark.parametrize("said", list(_SENT))
@pytest.mark.parametrize("budget_s", [1.0, 3.0])
def test_a_short_turn_says_not_connected_at_once(monkeypatch, said, budget_s):
    """A turn too short for the wait + read + send: no wait, the honest sentence at once - never the turn-budget timeout."""
    hub = _bounded_hub(monkeypatch, budget_s=budget_s, back_after_s=0.5)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert out["spoken_summary"] == f"{NAME} isn't connected right now, so I haven't changed anything.", out
    assert GENERIC_TIMEOUT not in out["spoken_summary"] and hub.sent == []


@pytest.mark.parametrize("said", list(_SENT))
def test_the_default_turn_retries_and_carries_the_command_out(monkeypatch, said):
    """At the defaults the 8 s reserve leaves the wait under a second: a unit back within that is switched."""
    hub = _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=0.2)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert hub.sent == [_SENT[said]] and GENERIC_TIMEOUT not in out["spoken_summary"], out


@pytest.mark.parametrize("said", list(_SENT))
def test_the_default_turn_with_the_unit_still_away_is_honest(monkeypatch, said):
    hub = _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=None)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert out["spoken_summary"] == f"{NAME} isn't connected right now, so I haven't changed anything." and hub.sent == []


def test_a_slow_first_read_at_the_default_budget_is_still_honest(monkeypatch):
    """The hub took 4 of the 9 s on its first read: too little left for the wait + read + send, so no wait - and never the
    timeout."""
    hub = _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=None, first_read_s=4.0)
    out = _voice("turn on the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert out["spoken_summary"] == f"{NAME} isn't connected right now, so I haven't changed anything." and hub.sent == []


def test_control_without_the_budget_fit_a_short_turn_times_out(monkeypatch):
    """Control: the same 1 s turn with the deadline ignored by the retry: the wait outlives the turn and the generic timeout is
    what she says - the failure the budget fit prevents."""
    _bounded_hub(monkeypatch, budget_s=1.0, back_after_s=0.5)
    real = smart_home_service._back_online

    async def no_fit(targets, deadline=None):
        return await real(targets, None)

    monkeypatch.setattr(smart_home_service, "_back_online", no_fit)
    out = _voice("turn on the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert GENERIC_TIMEOUT in out["spoken_summary"]


# The worst case: the re-read slow (1 s), the after-send refresh cut off at its 2 s cap (the hub takes 3 s), the send taking
# 3.9 of its 4 s timeout, a first read of 0 / 0.5 / 1 s, the default budget: the command done or the honest sentence, never the
# turn-budget timeout.
@pytest.mark.parametrize("said", list(_SENT))
@pytest.mark.parametrize("first_read_s", [0.0, 0.5, 1.0])
def test_a_slow_send_and_refresh_never_end_in_the_timeout(monkeypatch, said, first_read_s):
    hub = _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=0.1, first_read_s=first_read_s, reread_s=1.0, refresh_s=3.0,
                       send_s=3.9)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert GENERIC_TIMEOUT not in out["spoken_summary"], out
    honest = out["spoken_summary"] == f"{NAME} isn't connected right now, so I haven't changed anything."
    assert honest or hub.sent == [_SENT[said]], out
    assert not (honest and hub.sent), out


@pytest.mark.parametrize("said", list(_SENT))
def test_a_shorter_call_timeout_leaves_a_longer_retry(monkeypatch, said):
    """ZOE_HA_CALL_TIMEOUT_S 2 s: the reserve is 6 s, so a 9 s voice turn waits up to ~3 s and a unit back after 2 s is switched."""
    hub = _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=2.0, call_timeout_s=2.0)
    out = _voice(said, router=_verdict("smart_home", head_top="smart_home"))
    assert hub.sent == [_SENT[said]] and GENERIC_TIMEOUT not in out["spoken_summary"], out


def test_the_reserve_reads_the_real_call_timeout(monkeypatch):
    """The reserve follows ZOE_HA_CALL_TIMEOUT_S through the same accessor the send uses: a 2 s call timeout leaves room for the
    retry where the default 4 s does not (9 s turn, a 1 s first read)."""
    monkeypatch.setattr(smart_home_service, "_call_timeout_s", lambda: 4.0)
    assert smart_home_service._retry_allowance_s() == pytest.approx(1.5 + 4.0 + 2.0 + 0.5)
    assert smart_home_service._retry_allowance_s(2) == pytest.approx(1.5 + 8.0 + 2.0 + 0.5)
    monkeypatch.setattr(smart_home_service, "_call_timeout_s", lambda: 2.0)
    assert smart_home_service._retry_allowance_s() == pytest.approx(1.5 + 2.0 + 2.0 + 0.5)


def test_control_with_the_old_fixed_send_reserve_the_timeout_appears(monkeypatch):
    """Control: the reserve put back to the fixed 2 s send (and no check before the send): the same slow send and refresh run
    past the turn and the generic timeout is what she says."""
    _bounded_hub(monkeypatch, budget_s=9.0, back_after_s=0.1, reread_s=1.0, refresh_s=3.0, send_s=3.9)
    monkeypatch.setattr(smart_home_service, "_retry_allowance_s",
                        lambda n=1: (1.5 + 2.0 + 2.0 + 0.5) * _SCALE)
    monkeypatch.setattr(smart_home_service, "_send_and_refresh_s", lambda n=1: -100.0)
    out = _voice("turn on the air con", router=_verdict("smart_home", head_top="smart_home"))
    assert GENERIC_TIMEOUT in out["spoken_summary"], out


def test_no_deadline_keeps_the_full_wait(monkeypatch):
    """Typed chat and other callers have no turn deadline: the wait is the full ``OFFLINE_REREAD_S``, as before."""
    hub = _Hub(monkeypatch, [_unit(**OFFLINE)])
    spy = _WaitSpy(hub, [_unit()])
    waits: list = []
    real_sleep = spy.sleep

    async def sleep(sec):
        waits.append(sec)
        await real_sleep(sec)

    spy.sleep = sleep
    monkeypatch.setattr(smart_home_service, "asyncio", spy)
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 3.0)
    asyncio.run(smart_home_service.resolve_smart_home(skybridge_service.classify_skybridge_intent("turn off the air con", None)))
    assert waits == [3.0] and hub.sent == [{"entity_id": UNIT, "action": "turn_off"}]


def test_the_wait_is_about_three_seconds():
    assert 2.0 <= smart_home_service.OFFLINE_REREAD_S <= 4.0


# ── 2. the indoor temperature is the unit's MEASURED temperature ─────────────────────────────────────────────────────────────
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


def test_a_unit_that_is_off_with_no_reading_says_it_is_off_never_its_setpoint(monkeypatch):
    """The set point is described only when the unit is ON; an OFF unit with no reading is said to be off."""
    _Hub(monkeypatch, [_unit(state="off", on=False, target=22.5, current=None)])
    out = _voice("what's the temperature in the house")
    assert out["spoken_summary"] == f"{NAME} is off, and I don't have a reading of the room temperature."
    assert "22" not in out["spoken_summary"]


def test_a_non_climate_device_with_a_climate_name_is_never_read_as_the_room_temperature(monkeypatch):
    """A switch named "Air Con" (with a temperature attribute of its own) is no climate unit: the indoor question is not Zoe's
    turn, exactly as in a house with no climate unit."""
    hub = _Hub(monkeypatch, [dict(AIRCON_SWITCH, current=24.0, target=22.5), LAMP])
    out = _voice("what's the temperature in the house")
    assert out["handled"] is False and hub.sent == []


def test_no_climate_unit_leaves_the_question_to_the_brain(monkeypatch):
    _Hub(monkeypatch, [LAMP])
    out = _voice("what's the temperature in the house")
    assert out["handled"] is False
