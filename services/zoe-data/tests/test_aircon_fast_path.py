"""Air-con commands the fast path missed (2026-12-20 typed-chat findings), and no command read back as the reply.

What failed on main, one test each (every one FAILS on main and passes with the fix):
  * "turn off the AC": the short name was no device noun, so the turn reached the brain;
  * "turn it off" right after "turn on the air con" on the non-streaming chat route: the route kept no note of the device;
  * "make it cooler" right after the unit was switched: no fast path in chat;
  * "set the air con to 23" / "22.5": no fast path in chat (the brain claimed it, the write-claim guard replaced the claim);
  * "is the air con on?" / "what's the air con set to?": no answer from the unit's own state;
  * the brain's reply "Turn on the <unit>." / "Make it cooler." to a device command: a command read back, nothing done.

Plus the guards: "turn off the AC" sends an OFF, never an ON; "ac" inside another word is never the air con; "it" with nothing
just controlled changes nothing; a caller who may not drive the house is refused as before; an unreachable unit is said so.

Every device, entity id, room and person here is invented.
"""
from __future__ import annotations

import asyncio
import contextvars

import pytest

import brain_dispatch
import expert_dispatch
import fast_tiers
import home_control
import intent_router
import conversation_context
import kernel_door
import panel_principal
import semantic_router
import skybridge_service
import smart_home_service
import tool_text_guard
from conversation_context import ConversationContext

pytestmark = pytest.mark.ci_safe

STUDY, LOFT = "climate.test_unit", "climate.test_unit_b"
USER = "member-ac-test"


def _unit(eid, name, **over):
    base = {"entity_id": eid, "name": name, "domain": "climate", "state": "cool", "on": True, "available": True,
            "dimmable": False, "brightness": None, "target": 24.0, "current": 26.0, "min": 16.0, "max": 30.0, "step": 0.5,
            "modes": ["off", "auto", "cool", "dry", "fan_only", "heat"], "fan_modes": ["low", "medium", "high", "auto"]}
    base.update(over)
    return base


LAMP = {"entity_id": "light.test_desk_lamp", "name": "Desk Lamp", "domain": "light", "state": "off", "on": False,
        "available": True, "dimmable": True, "brightness": 0}
ONE = [_unit(STUDY, "Study Air Conditioner"), LAMP]


class _House:
    """The bridge, faked: the listings a turn reads and every command it SENDS (``_ha_post``)."""

    def __init__(self, monkeypatch, devices, *, send_ok=True, real_post=False):
        self.sent: list = []

        async def list_devices(climate=False):
            return [dict(d) for d in devices if climate or d.get("domain") != "climate"]

        async def list_scenes():
            return []

        async def climate_devices():
            return [dict(d) for d in devices if d.get("domain") == "climate"]

        async def rooms_of(ids):
            return {}

        async def post(path, payload, **asked):
            self.sent.append(payload)
            return {"message": "Successfully executed"} if send_ok else None

        monkeypatch.setattr(smart_home_service, "list_devices", list_devices)
        monkeypatch.setattr(smart_home_service, "list_scenes", list_scenes)
        monkeypatch.setattr(smart_home_service, "_climate_devices", climate_devices)
        monkeypatch.setattr(smart_home_service, "_rooms_of", rooms_of)
        if not real_post:
            monkeypatch.setattr(smart_home_service, "_ha_post", post)


def _chat_home(text):
    """The detector, then the REAL executor for a home intent (the only kind that can reach the bridge fake); other intents
    (music, a timer) are not run here: nothing of theirs can send a device command."""
    intent = intent_router.detect_intent(text, log_miss=False, user_id=USER)
    if intent is None or intent.name != "smart_home":
        return intent, None
    return intent, asyncio.run(intent_router.execute_intent(intent, USER))


def _chat(text, context=None):
    """The typed-chat keyword lane: the detector (with the conversation's note), then the executor."""
    intent = intent_router.detect_intent(text, log_miss=False, context=context, user_id=USER)
    if intent is None:
        return None, None
    if context is not None:
        context.activate(intent.name, intent.slots, text)
    return intent, asyncio.run(intent_router.execute_intent(intent, USER))


# ── FAIL 1: "turn off the AC" ────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said", ["turn off the AC", "Turn off the A/C.", "switch off the a.c.", "turn off the air-con"])
def test_turn_off_the_ac_switches_the_unit_off(monkeypatch, said):
    house = _House(monkeypatch, ONE)
    intent, reply = _chat(said)
    assert intent is not None and intent.name == "smart_home", said
    assert house.sent == [{"entity_id": STUDY, "action": "turn_off"}], said
    assert reply == "Turned Study Air Conditioner off."


def test_turn_off_the_ac_never_sends_an_on(monkeypatch):
    house = _House(monkeypatch, ONE)
    _chat("turn on the air con")
    _chat("turn off the AC")
    assert [p["action"] for p in house.sent] == ["turn_on", "turn_off"]


def test_the_voice_parser_reads_the_short_names_too():
    for said in ("turn off the AC", "turn on the A/C", "set the AC to 22"):
        i = skybridge_service.classify_skybridge_intent(said, None)
        assert i is not None and i.domain == "smart_home" and not i.device_unverified, said


@pytest.mark.parametrize("said", ["turn on the backlight", "turn off the jacket heater", "turn on the tracker",
                                  "play ac dc", "turn back the clock"])
def test_ac_inside_another_word_is_never_the_air_con(monkeypatch, said):
    house = _House(monkeypatch, ONE)
    i = skybridge_service.classify_skybridge_intent(said, None)
    assert i is None or i.query not in ("ac", "a/c"), said
    if " ac " not in f" {said} ":
        assert "aircon" not in smart_home_service._climate_tokens(said), said
    intent, _ = _chat_home(said)          # the REAL executor runs for whatever the detector found (the bridge fake records sends)
    assert intent is None or (intent.slots or {}).get("entity") != "climate", said
    assert not any(p.get("entity_id") == STUDY for p in house.sent), said


def test_control_the_same_execution_does_reach_the_unit_for_a_real_air_con_command(monkeypatch):
    """Control for the test above: the very same helper DOES send to the unit when the words do mean the air con."""
    house = _House(monkeypatch, ONE)
    intent, _ = _chat_home("turn on the AC")
    assert intent is not None and house.sent == [{"entity_id": STUDY, "action": "turn_on"}]


def test_the_it_record_stays_bounded(monkeypatch):
    """One record per person, at most ``_DEVICE_CAP`` people; the least recently used goes first."""
    import contextvars

    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", type(conversation_context._DEVICE_BY_PERSON)())
    monkeypatch.setattr(conversation_context, "_DEVICE_CAP", 3)

    def one(n):
        conversation_context.bind_turn(f"member-cap-{n}", "t-cap-session")
        conversation_context.remember_device(f"member-cap-{n}", [STUDY], "turn_on")

    for n in range(6):
        contextvars.copy_context().run(one, n)
    assert list(conversation_context._DEVICE_BY_PERSON) == ["member-cap-3", "member-cap-4", "member-cap-5"]


# ── FAIL 2: "turn it off" / "make it cooler" right after the unit was switched ──────────────────────────────────────────────
class _Req:
    def __init__(self, body):
        self._body = body
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture
def chat_route(monkeypatch):
    """routers.chat.chat(stream=False) down to the keyword lane, with the REAL detector and executor; the brain is a marker."""
    chat_router = pytest.importorskip("routers.chat")

    async def _noop(*a, **k):
        return None

    async def _not_accepted(*a, **k):
        return {"accepted": False}

    async def _brain(msg, *a, **k):
        return "BRAIN"

    async def _member(*a, **k):
        return True                 # the caller is a household member (home control allowed on this turn)

    monkeypatch.setenv("ZOE_INTENT_ROUTER_GATE", "off")          # the head's gate has its own tests below
    monkeypatch.setattr(panel_principal, "may_control_home", _member)
    monkeypatch.setattr(chat_router, "_ensure_user_and_chat_session", _noop)
    monkeypatch.setattr(chat_router, "_save_chat_message", _noop)
    monkeypatch.setattr(chat_router, "_INTENT_FAST_PATH_ENABLED", True, raising=False)
    monkeypatch.setattr(chat_router, "classify_query", lambda m: "chat")
    monkeypatch.setattr(chat_router, "_run_chat_pi_hybrid_lane", _not_accepted)
    # the REAL fast tiers (fast_tiers.resolve): Tier-0 answers "what time is it" and returns before the keyword lane, as live
    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: True)
    monkeypatch.setattr(semantic_router, "is_enabled", lambda: False)    # past the deterministic tiers nothing answers
    monkeypatch.setattr(fast_tiers, "_WARM", True)
    monkeypatch.setattr(chat_router, "_USE_LOCAL_BRAIN", True, raising=False)
    monkeypatch.setattr(chat_router, "_safe_load_portrait", _noop)
    monkeypatch.setattr(chat_router, "_brain_oneshot", _brain)
    monkeypatch.setattr(chat_router, "_persist_memory_candidates", _noop)
    chat_router._CHAT_CONTEXTS.pop("t-ac-session", None)
    conversation_context._DEVICE_BY_PERSON.clear()
    conversation_context._WHICH_BY_PERSON.clear()

    async def _nothing_running(user_id):
        return False                # no ringing timer / alarm, no music (the real check has its own tests below)

    monkeypatch.setattr(intent_router, "_something_running_now", _nothing_running)
    yield lambda message, session="t-ac-session", user=USER: asyncio.run(chat_router.chat(
        _Req({"message": message, "session_id": session, "stream": False}), user={"user_id": user}, stream=False))
    chat_router._CHAT_CONTEXTS.pop("t-ac-session", None)
    conversation_context._DEVICE_BY_PERSON.clear()
    conversation_context._WHICH_BY_PERSON.clear()


def test_turn_it_off_right_after_turn_on_on_the_typed_route(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    assert chat_route("turn on the air con")["response"] == "Turned Study Air Conditioner on."
    out = chat_route("turn it off")
    assert out["response"] == "Turned Study Air Conditioner off."
    assert [p["action"] for p in house.sent] == ["turn_on", "turn_off"]


def test_make_it_cooler_right_after_the_unit_was_switched(monkeypatch, chat_route):
    house = _House(monkeypatch, [_unit(STUDY, "Study Air Conditioner"), _unit(LOFT, "Loft Air Conditioner"), LAMP])
    chat_route("turn on the study air con")
    out = chat_route("make it cooler")
    assert house.sent[-1] == {"entity_id": STUDY, "action": "set_temperature", "data": {"temperature": 23.0}}
    assert out["response"] == "Set Study Air Conditioner to 23 degrees."


# ── "it" = the last device Zoe CONTROLLED for that person, while the same conversation carries on (owner, #3035) ───────────────
def test_a_question_in_between_answered_by_the_fast_tier_keeps_it(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con")
    asked = chat_route("what time is it")
    assert asked["response"] != "BRAIN" and house.sent == [{"entity_id": STUDY, "action": "turn_on"}]   # the fast tier answered
    assert chat_route("turn it off")["response"] == "Turned Study Air Conditioner off."
    assert house.sent == [{"entity_id": STUDY, "action": "turn_on"}, {"entity_id": STUDY, "action": "turn_off"}]


def test_a_new_conversation_has_no_it(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con")
    assert chat_route("turn it off", session="t-ac-session-2")["response"] == intent_router.WHICH_DEVICE
    assert chat_route("turn it off")["response"] == intent_router.WHICH_DEVICE   # the first conversation's "it" ended with the new one
    assert [p["action"] for p in house.sent] == ["turn_on"]


def test_another_person_in_the_same_conversation_never_inherits_it(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con")
    assert chat_route("turn it off", user="member-ac-other")["response"] == intent_router.WHICH_DEVICE
    assert [p["action"] for p in house.sent] == ["turn_on"]
    assert chat_route("turn it off")["response"] == "Turned Study Air Conditioner off."    # still the first person's


@pytest.mark.parametrize("who", ["guest", "voice-guest", "__household__"])
def test_no_person_no_it(monkeypatch, chat_route, who):
    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con", user=who)
    assert chat_route("turn it off", user=who)["response"] == "BRAIN"
    assert [p["action"] for p in house.sent] == ["turn_on"]
    assert conversation_context._DEVICE_BY_PERSON == {}


def test_a_second_device_controlled_is_it_now(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con")
    chat_route("turn on the desk lamp")
    assert chat_route("turn it off")["response"] == "Turned Desk Lamp off."
    assert house.sent[-1] == {"entity_id": LAMP["entity_id"], "action": "turn_off"}


def test_a_setting_makes_the_unit_it_and_a_status_read_does_not(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("is the air con on?")                                   # a read: nothing controlled, nothing remembered
    assert chat_route("turn it off")["response"] == intent_router.WHICH_DEVICE and house.sent == []
    chat_route("set the air con to 23")
    assert chat_route("turn it off")["response"] == "Turned Study Air Conditioner off."
    assert house.sent[-1] == {"entity_id": STUDY, "action": "turn_off"}


def test_a_forget_drops_it(monkeypatch, chat_route):
    import forget_redact

    house = _House(monkeypatch, ONE)
    chat_route("turn on the air con")
    forget_redact.clear_turn_caches(USER)
    assert chat_route("turn it off")["response"] == intent_router.WHICH_DEVICE
    assert [p["action"] for p in house.sent] == ["turn_on"]


# ── "it" is recorded ONLY after the bridge confirmed the device was controlled ──────────────────────────────────────────────
def _refused_level(monkeypatch):
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)


def _refused_sender(monkeypatch):
    async def refusing_send(url, path, payload, **kw):
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "send", refusing_send)


@pytest.mark.parametrize("case", ["refused_level", "refused_sender", "failed", "unavailable", "ambiguous"])
def test_nothing_confirmed_records_nothing(monkeypatch, chat_route, case):
    units = {"unavailable": [_unit(STUDY, "Study Air Conditioner", state="unavailable", on=False, available=False)],
             "ambiguous": [_unit(STUDY, "Study Air Conditioner"), _unit(LOFT, "Loft Air Conditioner")]}.get(case, ONE)
    real_send = home_control.send
    _House(monkeypatch, units, send_ok=case != "failed", real_post=case == "refused_sender")
    if case == "refused_level":
        _refused_level(monkeypatch)
    elif case == "refused_sender":
        _refused_sender(monkeypatch)
    first = chat_route("turn on the air con")["response"]
    assert first != "Turned Study Air Conditioner on.", case
    assert conversation_context._DEVICE_BY_PERSON == {}, case
    # the house can be driven again: "turn it off" still has nothing to switch
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": False)
    monkeypatch.setattr(home_control, "send", real_send)
    house = _House(monkeypatch, ONE)
    assert chat_route("turn it off")["response"] == intent_router.WHICH_DEVICE, case
    assert house.sent == [], case


# ── no remembered "it": Zoe asks only when there is a real choice (review-side refinement of #3035) ──────────────────────────
def test_one_unit_make_it_cooler_acts_and_the_unit_becomes_it(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    out = chat_route("make it cooler", session="t-ac-fresh")
    assert out["response"] == "Set Study Air Conditioner to 23 degrees."
    assert house.sent == [{"entity_id": STUDY, "action": "set_temperature", "data": {"temperature": 23.0}}]
    assert chat_route("turn it off", session="t-ac-fresh")["response"] == "Turned Study Air Conditioner off."
    assert house.sent[-1] == {"entity_id": STUDY, "action": "turn_off"}


def test_two_units_make_it_cooler_asks_changes_and_records_nothing(monkeypatch, chat_route):
    house = _House(monkeypatch, [_unit(STUDY, "Study Air Conditioner"), _unit(LOFT, "Loft Air Conditioner")])
    out = chat_route("make it cooler", session="t-ac-fresh")
    assert out["response"] == "Which room — the study or the loft?"
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}


def test_a_limited_speaker_changes_nothing_with_one_unit_and_nothing_is_recorded(monkeypatch, chat_route):
    """No home control on the turn: "make it cooler" names no device (``device_unverified``), and a guess about a device is never
    answered with a refusal (``resolve_smart_home``): the fast path does not take it, the brain (with its own gate) does, as on
    main. Nothing is sent, nothing becomes "it"."""
    house = _House(monkeypatch, ONE)
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)
    assert chat_route("make it cooler", session="t-ac-fresh")["response"] == "BRAIN"
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}


def test_a_speaker_the_unit_refuses_hears_the_refusal_with_one_unit_and_nothing_is_recorded(monkeypatch, chat_route):
    """The unit's who-may-use setting refuses this speaker (the one sender): the refusal is said, nothing becomes "it"."""
    _House(monkeypatch, ONE, real_post=True)

    async def refusing_send(url, path, payload, **kw):
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "send", refusing_send)
    assert chat_route("make it cooler", session="t-ac-fresh")["response"] == kernel_door.Refused("adults_only").line()
    assert conversation_context._DEVICE_BY_PERSON == {}


def test_the_one_device_shortcut_is_climate_only_a_bare_turn_it_off_is_never_guessed(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    assert chat_route("turn it off", session="t-ac-fresh")["response"] == intent_router.WHICH_DEVICE   # asked, never guessed
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}


def test_it_with_nothing_just_controlled_changes_nothing(monkeypatch, chat_route):
    """Two units and no note of either: ONE short question, nothing sent; "turn it off" alone is asked about, never guessed."""
    house = _House(monkeypatch, [_unit(STUDY, "Study Air Conditioner"), _unit(LOFT, "Loft Air Conditioner")])
    out = chat_route("make it cooler")
    assert out["response"] == "Which room — the study or the loft?"
    assert chat_route("turn it off")["response"] == intent_router.WHICH_DEVICE
    assert house.sent == []


# ── FAIL 3: set a temperature ────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said, sent, spoken", [
    ("set the air con to 23", 23.0, "Set Study Air Conditioner to 23 degrees."),
    ("set the air con to 22.5", 22.5, "Set Study Air Conditioner to 22 point 5 degrees."),
    ("set the AC to 40", 30.0, "That's as warm as it goes. Set Study Air Conditioner to 30 degrees."),
    ("turn the AC down a bit", 23.0, "Set Study Air Conditioner to 23 degrees."),
])
def test_set_the_air_con_to_a_temperature(monkeypatch, said, sent, spoken):
    house = _House(monkeypatch, ONE)
    intent, reply = _chat(said)
    assert intent is not None and intent.name == "smart_home"
    assert house.sent == [{"entity_id": STUDY, "action": "set_temperature", "data": {"temperature": sent}}]
    assert reply == spoken


def test_make_it_21_degrees_after_the_unit_is_the_unit_not_the_volume(monkeypatch):
    house = _House(monkeypatch, ONE)
    ctx = ConversationContext()
    _chat("turn on the air con", ctx)
    intent, reply = _chat("make it 21 degrees", ctx)
    assert intent.name == "smart_home" and reply == "Set Study Air Conditioner to 21 degrees."
    assert house.sent[-1] == {"entity_id": STUDY, "action": "set_temperature", "data": {"temperature": 21.0}}
    assert intent_router.detect_intent("make it 80", log_miss=False).name == "set_volume"      # a bare number keeps its owner


def test_a_failed_send_never_says_it_was_set(monkeypatch):
    house = _House(monkeypatch, ONE, send_ok=False)
    _, reply = _chat("set the air con to 23")
    assert len(house.sent) == 1 and reply == "I couldn't reach Study Air Conditioner."


# ── FAIL 4: status from the unit's own state ─────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said", ["is the air con on?", "what's the air con set to?", "what temperature is the AC set to"])
def test_status_is_read_from_the_unit(monkeypatch, said):
    house = _House(monkeypatch, ONE)
    intent, reply = _chat(said)
    assert intent is not None and intent.name == "smart_home"
    assert reply == "Study Air Conditioner is on, in cool mode, set to 24 degrees. It's 26 degrees there now."
    assert house.sent == []


def test_status_of_a_unit_that_is_off(monkeypatch):
    _House(monkeypatch, [_unit(STUDY, "Study Air Conditioner", state="off", on=False, current=None)])
    assert _chat("is the AC on")[1] == "Study Air Conditioner is off."


def test_an_unreachable_unit_is_said_honestly(monkeypatch):
    house = _House(monkeypatch, [_unit(STUDY, "Study Air Conditioner", state="unavailable", on=False, available=False)])
    monkeypatch.setattr(smart_home_service, "OFFLINE_REREAD_S", 0.0)     # the one re-read finds it still away
    assert _chat("is the air con on?")[1] == "Study Air Conditioner has lost its connection, so I can't tell how it's set."
    assert _chat("set the air con to 23")[1] == "Study Air Conditioner isn't connected right now, so I haven't changed anything."
    assert house.sent == []


# ── who may: the same gate as "turn on the air con" ──────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said", ["turn on the air con", "turn off the AC", "set the air con to 23", "is the air con on?"])
def test_a_caller_who_may_not_drive_the_house_is_refused_as_before(monkeypatch, said):
    house = _House(monkeypatch, ONE)
    monkeypatch.setattr(panel_principal, "home_control_refused", lambda what="": True)
    _, reply = _chat(said)
    assert reply == panel_principal.HOME_CONTROL_REFUSAL and house.sent == []


@pytest.mark.parametrize("said", ["turn on the air con", "set the air con to 23", "make it cooler"])
def test_the_devices_who_may_use_setting_still_decides(monkeypatch, said):
    """The one sender (``home_control.send``) refuses for this speaker (a child, on an adults-only unit): nothing is sent and
    the refusal is said, for the new phrases exactly as for "turn on the air con"."""
    _House(monkeypatch, ONE, real_post=True)
    sent: list = []

    async def refusing_send(url, path, payload, **kw):
        sent.append(payload)
        raise kernel_door.Refused("adults_only")

    monkeypatch.setattr(home_control, "send", refusing_send)
    ctx = ConversationContext()
    if said == "make it cooler":
        _chat("turn on the air con", ctx)          # the unit is "it" (that switch was refused too)
    _, reply = _chat(said, ctx)
    assert reply == kernel_door.Refused("adults_only").line()


def test_the_head_cannot_veto_a_named_climate_command(monkeypatch):
    """Live: "set the air con to 23" got head memory @ 0.52 and the keyword gate would send it to the brain."""
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda *a, **k: False)       # the head disagrees with everything
    assert fast_tiers.keyword_intent_allowed("smart_home", "set the air con to 23", lane="chat") is True
    assert fast_tiers.keyword_intent_allowed("smart_home", "is the air con on?", lane="chat") is True
    assert fast_tiers.keyword_intent_allowed("smart_home", "make it cooler", lane="chat") is False   # names no unit: gated
    assert fast_tiers.keyword_intent_allowed("smart_home", "turn on the air con", lane="chat") is True   # a named on/off (2026-12-21)
    assert fast_tiers.keyword_intent_allowed("smart_home", "turn off the lights in ten minutes", lane="chat") is False


# ── (d) never a command read back as the reply ───────────────────────────────────────────────────────────────────────────────
# (said, reply, "it" is the study unit for this person in this conversation)
ECHOES = [("turn off the AC", "Turn on the Study Air Conditioner.", False),        # named unit, the wrong direction read back
          ("turn it off", "Turn off the Study Air Conditioner.", True),
          ("make it cooler", "Make it cooler.", True),
          ("set the air con to 23", "Set the air conditioner to 23 degrees.", False)]
NOT_ECHOES = [("turn off the AC", "Turn it on?", False),                           # a question back is fine
              ("turn off the AC", "I can't control that one yet, so nothing has changed.", False),
              ("how do I reset my router", "Turn it off, wait ten seconds, then turn it on again.", False),
              ("what should I do before bed", "Turn off the lights.", False),       # not a command from the person
              ("turn off the AC", "Turn on the Study Air Conditioner. Then tell me if it's cold.", False),
              ("turn it off", "Turn off the Study Air Conditioner.", False),        # no "it" in this conversation: not device-shaped
              ("make it cooler", "Make it cooler.", False)]


def _in_turn(remembered, fn):
    """Run ``fn`` inside one typed-chat turn of USER (its own context: the turn binding never leaks into another test)."""
    def run():
        conversation_context.bind_turn(USER, "t-echo-session")
        if remembered:
            conversation_context.remember_device(USER, [STUDY], "turn_on")
        return fn()

    return contextvars.copy_context().run(run)


@pytest.fixture
def fresh_it(monkeypatch):
    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", type(conversation_context._DEVICE_BY_PERSON)())


@pytest.mark.parametrize("said, reply, remembered", ECHOES)
def test_a_command_read_back_becomes_the_honest_line(said, reply, remembered, fresh_it):
    assert _in_turn(remembered, lambda: tool_text_guard.guard_echo_text(reply, said)) == tool_text_guard.ECHO_LINE


@pytest.mark.parametrize("said, reply, remembered", NOT_ECHOES)
def test_other_replies_are_untouched(said, reply, remembered, fresh_it):
    assert _in_turn(remembered, lambda: tool_text_guard.guard_echo_text(reply, said)) == reply


def test_a_tool_that_ran_keeps_its_reply():
    assert tool_text_guard.guard_echo_text("Turn on the Study Air Conditioner.", "turn off the AC", acted=True) != \
        tool_text_guard.ECHO_LINE


async def _stream(chunks, said):
    async def gen():
        for c in chunks:
            yield c

    return "".join([d async for d in tool_text_guard.guard_stream(gen(), said)])


@pytest.mark.parametrize("said, reply, remembered", ECHOES + NOT_ECHOES)
def test_stream_equals_one_shot_at_every_cut(said, reply, remembered, fresh_it):
    want = _in_turn(remembered, lambda: tool_text_guard.guard_echo_text(reply, said))
    for cut in range(1, len(reply)):
        assert _in_turn(remembered, lambda: asyncio.run(_stream([reply[:cut], reply[cut:]], said))) == want, (reply, cut)
    assert _in_turn(remembered, lambda: asyncio.run(_stream(list(reply), said))) == want


def test_a_tool_sentinel_in_the_stream_releases_the_reply():
    got = asyncio.run(_stream(["__TOOL__:home", "Turn on the Study Air Conditioner."], "turn off the AC"))
    assert got == "__TOOL__:homeTurn on the Study Air Conditioner."


def test_the_brain_lane_wraps_every_reply_with_the_echo_net(fresh_it):
    """The one place every brain turn ends (``brain_dispatch``): the one-shot form replaces an echo when nothing was written."""
    import write_receipts

    started = write_receipts.begin()
    out = brain_dispatch._claim_guarded_text("Turn on the Study Air Conditioner.", "turn off the AC", USER, started, {})
    assert out == tool_text_guard.ECHO_LINE

    async def gen():
        yield "Make it cooler."

    streamed = _in_turn(True, lambda: "".join(asyncio.run(_collect(brain_dispatch._claim_guarded(gen(), "make it cooler", USER, {})))))
    assert streamed == tool_text_guard.ECHO_LINE


async def _collect(agen):
    return [d async for d in agen]


# ── the router head cannot veto a "turn it off" whose "it" RESOLVED (review of #3040) ─────────────────────────────────────────
def _head_vetoes_turn_it_off(monkeypatch):
    monkeypatch.setenv("ZOE_INTENT_ROUTER_GATE", "on")
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda name, text, lane="": text not in ("turn it off", "switch it off"))


@pytest.mark.parametrize("said", ["turn it off", "switch it off"])
def test_gate_on_a_remembered_it_acts(monkeypatch, chat_route, said):
    house = _House(monkeypatch, ONE)
    _head_vetoes_turn_it_off(monkeypatch)
    assert chat_route("turn on the air con")["response"] == "Turned Study Air Conditioner on."
    assert chat_route(said)["response"] == "Turned Study Air Conditioner off."
    assert house.sent[-1] == {"entity_id": STUDY, "action": "turn_off"}


@pytest.mark.parametrize("said", ["turn it off", "switch it off"])
def test_gate_on_nothing_remembered_the_head_decides_as_on_main(monkeypatch, chat_route, said):
    house = _House(monkeypatch, ONE)
    _head_vetoes_turn_it_off(monkeypatch)
    assert chat_route(said)["response"] == "BRAIN"                       # vetoed: the brain, as on main; nothing asked
    assert house.sent == [] and conversation_context._WHICH_BY_PERSON == {}


def test_gate_exemption_needs_the_record_to_resolve(monkeypatch):
    _head_vetoes_turn_it_off(monkeypatch)

    def check(remembered):
        conversation_context.bind_turn(USER, "t-gate-session")
        if remembered:
            conversation_context.remember_device(USER, [STUDY], "turn_on")
        return fast_tiers.keyword_intent_allowed("smart_home", "switch it off", lane="chat")

    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", type(conversation_context._DEVICE_BY_PERSON)())
    assert contextvars.copy_context().run(check, True) is True
    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", type(conversation_context._DEVICE_BY_PERSON)())
    assert contextvars.copy_context().run(check, False) is False


# ── a bare "turn it off" with nothing remembered: "Which device?" only when nothing else would take it (review of #3040) ──────
@pytest.mark.parametrize("said", ["turn it off", "turn it on", "switch it off", "could you turn it off please"])
def test_nothing_active_nothing_remembered_asks_which_device(monkeypatch, chat_route, said):
    house = _House(monkeypatch, ONE)
    assert chat_route(said, session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}


@pytest.mark.parametrize("said, answer, action", [("turn it off", "the air con", "turn_off"), ("turn it on", "the AC", "turn_on"),
                                                  ("switch it off", "the desk lamp", "turn_off")])
def test_the_answer_acts_through_the_normal_path(monkeypatch, chat_route, said, answer, action):
    house = _House(monkeypatch, ONE)
    chat_route(said, session="t-ac-which")
    chat_route(answer, session="t-ac-which")
    eid = LAMP["entity_id"] if "lamp" in answer else STUDY
    assert house.sent == [{"entity_id": eid, "action": action}]
    chat_route(answer, session="t-ac-which")                    # the question was answered: the same words again do nothing
    assert house.sent == [{"entity_id": eid, "action": action}] and conversation_context._WHICH_BY_PERSON == {}


def test_the_answer_goes_through_the_home_control_gate(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    assert chat_route("turn it off", session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    _refused_level(monkeypatch)
    out = chat_route("the air con", session="t-ac-which")["response"]
    assert out != "Turned Study Air Conditioner off." and house.sent == []
    assert conversation_context._DEVICE_BY_PERSON == {}


def test_gate_on_the_answer_is_not_vetoed(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    monkeypatch.setenv("ZOE_INTENT_ROUTER_GATE", "on")
    monkeypatch.setattr(fast_tiers, "intent_gate", lambda name, text, lane="": text != "the air con")
    assert chat_route("turn it off", session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    assert chat_route("the air con", session="t-ac-which")["response"] == "Turned Study Air Conditioner off."
    assert house.sent == [{"entity_id": STUDY, "action": "turn_off"}]


def test_the_question_lasts_one_turn(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn it off", session="t-ac-which")
    chat_route("what time is it", session="t-ac-which")
    chat_route("the air con", session="t-ac-which")
    assert house.sent == [] and conversation_context._WHICH_BY_PERSON == {}


def test_the_question_belongs_to_its_conversation_and_person(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    chat_route("turn it off", session="t-ac-which")
    assert chat_route("the air con", session="t-ac-which-2")["response"] == "BRAIN"
    chat_route("turn it off", session="t-ac-which")
    assert chat_route("the air con", session="t-ac-which", user="member-ac-other")["response"] == "BRAIN"
    assert house.sent == []


def test_a_voice_or_unbound_turn_keeps_mains_reading():
    """No typed-chat turn bound (the voice lane): "turn it off" is not claimed here, exactly as on main."""
    assert contextvars.copy_context().run(lambda: intent_router.detect_intent("turn it off", log_miss=False)) is None


def test_the_volume_reading_of_turn_it_down_still_wins(chat_route):
    def run():
        conversation_context.bind_turn(USER, "t-ac-which")
        return intent_router.detect_intent("turn it down", log_miss=False, user_id=USER)

    intent = contextvars.copy_context().run(run)
    assert intent is not None and intent.name == "music_control"


# what is RINGING or PLAYING keeps the turn for the brain, as on main (the real check, its sources faked)
class _Db:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _real_running(monkeypatch, *, timer=False, alarm=False, music="idle"):
    import alarms
    import db_pool
    import music_service

    monkeypatch.setattr(intent_router, "_something_running_now", _REAL_RUNNING)
    monkeypatch.setattr(skybridge_service, "all_active_timers",
                        lambda: [{"status": "ringing" if timer else "running", "label": "test"}])
    monkeypatch.setattr(alarms, "enabled", lambda: True)

    async def active(db):
        return [{"id": "alarm-test-1"}] if alarm else []

    async def now_playing(player_id=""):
        return {"state": music}

    monkeypatch.setattr(alarms, "active", active)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: _Db())
    monkeypatch.setattr(music_service, "now_playing", now_playing)


_REAL_RUNNING = intent_router._something_running_now


@pytest.mark.parametrize("what", [{"alarm": True}, {"timer": True}, {"music": "playing"}])
def test_something_ringing_or_playing_leaves_turn_it_off_to_the_brain(monkeypatch, chat_route, what):
    house = _House(monkeypatch, ONE)
    _real_running(monkeypatch, **what)
    assert chat_route("turn it off", session="t-ac-which")["response"] == "BRAIN", what
    assert house.sent == [] and conversation_context._WHICH_BY_PERSON == {}


def test_nothing_ringing_or_playing_asks(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    _real_running(monkeypatch, music="paused")
    assert chat_route("turn it off", session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    assert house.sent == []


def test_an_unknown_state_leaves_it_to_the_brain(monkeypatch, chat_route):
    import music_service

    _House(monkeypatch, ONE)
    _real_running(monkeypatch)

    async def broken(player_id=""):
        raise RuntimeError("music server unreachable")

    monkeypatch.setattr(music_service, "now_playing", broken)
    assert chat_route("turn it off", session="t-ac-which")["response"] == "BRAIN"


# ── an answer to "Which device?" that declines or excludes never acts (review of #3040) ──────────────────────────────────────
@pytest.mark.parametrize("answer", ["not the lights", "anything but the lights", "no", "never mind", "none", "nothing", "don't",
                                    "leave it", "leave the lamp on", "not the desk lamp", "all except the air con", "cancel",
                                    "forget it", "other than the air con", "nope, not that one"])
@pytest.mark.parametrize("said", ["turn it off", "turn it on"])
def test_a_declining_answer_changes_nothing(monkeypatch, chat_route, said, answer):
    house = _House(monkeypatch, ONE)
    assert chat_route(said, session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    assert chat_route(answer, session="t-ac-which")["response"] == intent_router.WHICH_DECLINED, answer
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}, answer


def test_control_without_the_question_the_same_words_are_read_as_on_main(monkeypatch, chat_route):
    """Negative control: the decline line belongs to the answer only; with no question asked the words are not claimed by it."""
    _House(monkeypatch, ONE)
    assert chat_route("never mind", session="t-ac-which")["response"] != intent_router.WHICH_DECLINED


@pytest.mark.parametrize("answer", ["the toaster", "the garden sprinkler"])
def test_an_answer_naming_no_device_of_the_house_acts_on_nothing(monkeypatch, chat_route, answer):
    house = _House(monkeypatch, ONE)
    chat_route("turn it off", session="t-ac-which")
    out = chat_route(answer, session="t-ac-which")["response"]
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}, (answer, out)
    assert not out.startswith("Turned"), out


def test_a_declining_answer_from_a_speaker_without_home_control_changes_nothing(monkeypatch, chat_route):
    house = _House(monkeypatch, ONE)
    assert chat_route("turn it off", session="t-ac-which")["response"] == intent_router.WHICH_DEVICE
    _refused_level(monkeypatch)
    chat_route("not the air con", session="t-ac-which")
    assert house.sent == [] and conversation_context._DEVICE_BY_PERSON == {}


# ── "them" is EVERY device the bridge confirmed, not the first eight (review of #3040) ────────────────────────────────────────
HEATERS = [{"entity_id": f"switch.test_heater_{n}", "name": f"Test Heater {n}", "domain": "switch", "state": "off", "on": False,
            "available": True, "dimmable": False, "brightness": None} for n in range(10)]


def test_turn_them_off_after_ten_devices_reaches_all_ten(monkeypatch, chat_route):
    house = _House(monkeypatch, HEATERS)
    ids = [h["entity_id"] for h in HEATERS]

    def controlled():                               # the bridge confirmed all ten on this person's turn in this conversation
        conversation_context.bind_turn(USER, "t-ac-session")
        conversation_context.remember_device(USER, ids, "turn_on")

    contextvars.copy_context().run(controlled)
    chat_route("turn them off")
    assert sorted(p["entity_id"] for p in house.sent if p.get("action") == "turn_off") == sorted(ids)


def test_past_the_memory_guard_there_is_no_partial_it(monkeypatch):
    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", type(conversation_context._DEVICE_BY_PERSON)())
    monkeypatch.setattr(conversation_context, "_DEVICE_IDS_CAP", 3)

    def run():
        conversation_context.bind_turn(USER, "t-cap-ids")
        conversation_context.remember_device(USER, [STUDY], "turn_on")
        conversation_context.remember_device(USER, [f"switch.test_{n}" for n in range(4)], "turn_on")
        return conversation_context.recall_device()

    assert contextvars.copy_context().run(run) == ((), "")         # the full set or none: never three of the four
