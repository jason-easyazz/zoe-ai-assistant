"""two_requests.split: where a fast-path command ends and a separate request begins (pure; the voice turn runs each part).

Outcomes are counted two ways, never mixed: a WRONG ACTION is an utterance cut where it is one request (a part would run as a
command nobody gave: "do it tomorrow" run now, "eggs" asked as a question), and must stay at zero; a SAFE FALLBACK is a
two-request utterance left whole (today's behaviour: the turn runs as one request, as it did before this module), allowed but
counted, so a regression in recall is visible. The household scenarios (``tests/scenarios``) prove the end-to-end outcome.

Negative control: with ``_BACK_REFERENCE`` matching nothing, "turn off the lights and do it tomorrow" is cut and the
wrong-action count fails; with ``_QUESTION`` matching nothing, the reminder + question case is a fallback and its check fails.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

import two_requests as tr

pytestmark = pytest.mark.ci_safe

# (said, the parts it must be cut into)
TWO = [
    ("add milk to the shopping list and what's on tomorrow", ["add milk to the shopping list", "what's on tomorrow"]),
    ("Add milk to the shopping list. What's on tomorrow?", ["Add milk to the shopping list", "What's on tomorrow?"]),
    ("add milk to the shopping list and turn off the kitchen ceiling light",
     ["add milk to the shopping list", "turn off the kitchen ceiling light"]),
    ("add cheese to my to do list and play some jazz", ["add cheese to my to do list", "play some jazz"]),
    ("remind me in 20 minutes to call the plumber and what's on tomorrow",
     ["remind me in 20 minutes to call the plumber", "what's on tomorrow"]),
    ("set a timer for 5 minutes and what's on tomorrow", ["set a timer for 5 minutes", "what's on tomorrow"]),
    ("set a timer for ten minutes and will it rain today", ["set a timer for ten minutes", "will it rain today"]),
    ("turn off the kitchen ceiling light and what's on tomorrow", ["turn off the kitchen ceiling light", "what's on tomorrow"]),
    ("turn off the kitchen ceiling light and turn on the porch light",
     ["turn off the kitchen ceiling light", "turn on the porch light"]),
    ("turn on the light and add bulbs to the shopping list", ["turn on the light", "add bulbs to the shopping list"]),
    ("switch off the fan then what time is it", ["switch off the fan", "what time is it"]),
    ("add milk to the shopping list, then remind me in 5 minutes to check the oven and what is the weather",
     ["add milk to the shopping list", "remind me in 5 minutes to check the oven", "what is the weather"]),
]

# one request each: must come back [] (the turn runs exactly as before)
ONE = [
    "add milk and eggs", "add milk and eggs to the shopping list", "add salt and pepper", "add fish and chips to the list",
    "add a can of beans and salt and pepper", "add bread and play dough", "add milk to the list and also eggs",
    "add peanut butter, jam and bread to the shopping list", "add milk and i think i swallowed a button battery",
    "remind me to call mum and dad", "remind me to turn off the oven and lock the door",
    "remind me at 5 to feed the cat and turn the oven on", "remind me tomorrow to ask what time the party starts",
    "turn off the kitchen and lounge lights", "turn the lights off and the fan on", "turn off the lights and do it tomorrow",
    "turn off the lights, do it tomorrow", "turn off the lights tonight, good night", "turn off the lights in 5 minutes, thanks",
    "put the kettle on and set a timer for 3 minutes", "Add milk and eggs to shopping list, then show me what's on it",
    "add dentist appointment to calendar and remind me", "add the dentist to my calendar and remind me about it",
    "set a timer for 5 minutes and 30 seconds", "set a timer for the pasta and the sauce",
    "what's on tomorrow and add milk", "what's the weather and turn off the lights", "tell me a joke",
    "add a reminder to turn off the oven and turn off the kitchen light",
    "remind me tomorrow to turn off the oven and set a timer for 5 minutes",       # inside the reminder's task (codex, #2814)
    "remind me to take the bins out and set a timer for 5 minutes",
    "turn off the kitchen light and can you wait until tomorrow", "turn off the kitchen light and in an hour",
    "turn off the kitchen light and do it at six", "set a timer for ten minutes and after dinner",
    "turn on the lamp", "add milk", "remind me in 4 minutes to take the bread out", "set a timer for 5 minutes",
]


def test_two_request_utterances_are_cut_into_their_parts():
    fallbacks = [s for s, parts in TWO if tr.split(s) == []]
    wrong = [(s, tr.split(s), parts) for s, parts in TWO if tr.split(s) not in ([], parts)]
    assert wrong == [], f"WRONG ACTIONS (cut in the wrong place): {wrong}"
    assert fallbacks == [], f"SAFE FALLBACKS (left whole, today's behaviour): {fallbacks}"


def test_one_request_is_never_cut():
    wrong = [(s, tr.split(s)) for s in ONE if tr.split(s)]
    assert wrong == [], f"WRONG ACTIONS (one request cut in two): {wrong}"


def test_only_the_four_fast_path_commands_open_a_split():
    assert tr.first_command("add milk") == "list_add" and tr.first_command("remind me to go") == "reminder"
    assert tr.first_command("set a timer for 5 minutes") == "timer" and tr.first_command("turn on the lamp") == "home"
    assert tr.first_command("put the kettle on") == "" and tr.first_command("put milk on the shopping list") == "list_add"
    assert tr.first_command("what's on tomorrow") == "" and tr.first_command("") == ""


def test_the_repos_own_command_phrases_are_untouched():
    """Every command phrase written anywhere in this suite (the skybridge / list / reminder / timer / home corpora and the rest)
    stays one request, except the ones listed here that really are two."""
    really_two = {t for t, _ in TWO} | {
        "Add contact Ottoline. Shall I confirm?",                     # a reply text in a fixture, read as an utterance: two
        "turn on the lights and turn off the tv",
        "Turn on the kitchen lights and set a timer for ten minutes.",
        "add floss and set a reminder",
        "add floss to the shopping list and remind me about the dentist",
        "add milk to the shopping list and how do i use the gas stove",
        "add milk to the shopping list and tell me how to use the gas stove",
        "add floss to the shopping list and delete the shopping list",
        "add floss to the shopping list, set a reminder for the dentist on friday and tell me what is on friday",
        "add milk to the shopping list and remind me about the dentist",
        "remind me at 5 about mum and remind me at 6 about the cat",   # test_reminder_request_id_wiring: two reminders, two ids
        "put the fan on the list and tell me a joke",   # test_aircon_resolved_device: main's list add of a two-request sentence
    }
    here = pathlib.Path(__file__).resolve().parent
    cut = set()
    for f in here.rglob("*.py"):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and 3 < len(node.value) < 200 \
                    and "\n" not in node.value and tr.split(node.value):
                cut.add(node.value)
    assert cut <= really_two, sorted(cut - really_two)


# -- the guest-voice learner's "one observation per utterance" guard reads the PART the split is running, not the payload ----

def _learner_calls(monkeypatch, payload_extra, *, flag, part=None):
    """Drive one unrecognised-voice /api/voice/command turn; return how many times the guest-voice learner observed it."""
    import named_guest_learning as ngl
    import routers.voice_tts as vt
    import test_voice_stream_speaker_verdict as base
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ZOE_TWO_REQUESTS", flag)
    monkeypatch.setattr(ngl, "mode", lambda: "shadow")
    calls: list = []

    async def observe(_payload, _caller, **_kw):
        calls.append(1)
        return {"action": "skip"}
    monkeypatch.setattr(ngl, "observe", observe)
    app = base._app(monkeypatch, [], claim_ok=False, filler=False)
    token = vt._SPLIT_PART_N.set(part) if part is not None else None
    try:
        with TestClient(app) as client:
            r = client.post("/api/voice/command", json={"text": "tell me about the weather", "panel_id": "hall-panel",
                                                        "speaker": {"verified": False}, **payload_extra})
            assert r.status_code == 200, r.text
    finally:
        if token is not None:
            vt._SPLIT_PART_N.reset(token)
    return len(calls)


def test_with_the_flag_off_a_request_field_named_split_part_changes_nothing(monkeypatch):
    """ZOE_TWO_REQUESTS off = main's behaviour: a caller-supplied ``_split_part`` is ignored (the learner still observes)."""
    assert _learner_calls(monkeypatch, {"_split_part": 2}, flag="0") == _learner_calls(monkeypatch, {}, flag="0") == 1


def test_a_request_field_cannot_silence_the_learner_with_the_flag_on_either(monkeypatch):
    assert _learner_calls(monkeypatch, {"_split_part": 2}, flag="1") == 1


def test_a_later_part_of_a_real_split_is_not_observed_twice(monkeypatch):
    """The guard still does its job: the 2nd part of one utterance (set by the split itself) does not observe the voice again."""
    assert _learner_calls(monkeypatch, {}, flag="1", part=2) == 0
    assert _learner_calls(monkeypatch, {}, flag="1", part=1) == 1


# -- a part that needs the PERSON (PIN / identity challenge) stops the rest ------------------------------------------------------

PIN_SAY = "Please enter your PIN on the screen."


def tr_note(status):
    import routers.voice_tts as vt
    return vt._SPLIT_STOP_NOTES[status]


def _run_split(monkeypatch, outcomes, said="add milk to the shopping list and what's on tomorrow"):
    """Run the real _two_requests_turn with a fake per-part voice_command; ``outcomes`` is part-index -> result dict."""
    import asyncio
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_TWO_REQUESTS", "1")
    ran: list = []

    async def fake_voice_command(sub, caller=None, stream=False, db=None):
        ran.append(sub["text"])
        return dict(outcomes[len(ran) - 1])

    class _Audio:
        body = b"RIFF"
        media_type = "audio/wav"

    async def synth(_p, caller=None):
        return _Audio()
    monkeypatch.setattr(vt, "voice_command", fake_voice_command)
    monkeypatch.setattr(vt, "synthesize", synth)
    out = asyncio.run(vt._two_requests_turn({"text": said, "panel_id": "hall-panel"}, {"source": "device"}, False, None))
    return out, ran


def test_two_parts_that_both_need_a_pin_open_one_challenge_and_keep_the_first(monkeypatch):
    pin = {"ok": True, "reply": PIN_SAY, "status": "awaiting_pin"}
    out, ran = _run_split(monkeypatch, [pin, pin])
    assert ran == ["add milk to the shopping list"], f"the second part ran after a PIN challenge was open: {ran}"
    assert out["reply"].startswith(PIN_SAY) and out["status"] == "awaiting_pin", out
    assert "haven't done the rest" in out["reply"], f"the dropped part must be said, not silent: {out['reply']}"


def test_a_pin_challenge_on_a_later_part_stops_after_it_and_keeps_the_earlier_reply(monkeypatch):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "Added milk."}, {"ok": True, "reply": PIN_SAY, "status": "awaiting_pin"}],
                          said="add milk to the shopping list, then remind me in 5 minutes to check the oven and what is the weather")
    assert len(ran) == 2 and out["reply"] == f"Added milk. {PIN_SAY} {tr_note('awaiting_pin')}" and out["status"] == "awaiting_pin", (ran, out)


def test_an_unopenable_challenge_also_stops_the_rest(monkeypatch):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "I could not open the authentication screen.", "status": "auth_unavailable"},
                                        {"ok": True, "reply": "Nothing on."}])
    assert len(ran) == 1 and out["status"] == "auth_unavailable" and "haven't done the rest" in out["reply"], (ran, out)


def test_a_plain_refusal_does_not_stop_the_other_part(monkeypatch):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "That is not available in the current role.", "status": "role_blocked"},
                                        {"ok": True, "reply": "Nothing on."}])
    assert len(ran) == 2 and "Nothing on." in out["reply"], (ran, out)


# -- ships OFF (issue #2819): default-off = main's behaviour -------------------------------------------------------------------

def test_the_flag_is_registered_default_off():
    import flag_registry
    assert flag_registry.spec("ZOE_TWO_REQUESTS").default is False


def test_with_the_flag_unset_a_two_request_utterance_runs_whole_as_on_main(monkeypatch):
    """No env at all: the utterance is not split and no part is run (the turn proceeds exactly as before this feature)."""
    import asyncio
    import routers.voice_tts as vt

    monkeypatch.delenv("ZOE_TWO_REQUESTS", raising=False)
    ran: list = []

    async def fake_voice_command(sub, **_k):
        ran.append(sub)
        return {"ok": True, "reply": "x"}
    monkeypatch.setattr(vt, "voice_command", fake_voice_command)
    out = asyncio.run(vt._two_requests_turn({"text": "add milk to the shopping list and what's on tomorrow", "panel_id": "p"},
                                            {"source": "device"}, False, None))
    assert out is None and ran == []


def test_a_pin_on_the_last_part_has_nothing_left_to_say_about(monkeypatch):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "Added milk."}, {"ok": True, "reply": PIN_SAY, "status": "awaiting_pin"}])
    assert len(ran) == 2 and "haven't done the rest" not in out["reply"], out


# -- a privacy cue over the WHOLE utterance is judged on the whole turn, never on one cut-off part ------------------------------

PRIVATE = ["off the record, add milk to the shopping list and what's on tomorrow",
           "add milk to the shopping list" + " and remind me at 5, off the record",
           "add milk to the shopping list" + " and what's on tomorrow, don't remember this"]


@pytest.mark.parametrize("said", PRIVATE)
def test_an_off_the_record_utterance_is_not_cut_so_no_part_escapes_the_cue(monkeypatch, said):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "x"}, {"ok": True, "reply": "y"}], said=said)
    import routers.voice_tts as vt
    assert vt._whole_utterance_is_private(said), said
    assert out is None and ran == [], f"the utterance was split ({ran}): a cue would cover only the first part"


def test_a_forget_instruction_or_a_failing_detector_is_not_cut(monkeypatch):
    import routers.voice_tts as vt
    import memory_provenance as mp

    assert vt._whole_utterance_is_private("forget that i told you about my brother and add milk to the shopping list")
    monkeypatch.setattr(mp, "parse_off_record", lambda _t: (_ for _ in ()).throw(RuntimeError("boom")))
    assert vt._whole_utterance_is_private("add milk to the shopping list and what's on tomorrow"), "fails closed"


def test_control_the_same_utterance_without_a_cue_is_still_cut(monkeypatch):
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "Added milk."}, {"ok": True, "reply": "Nothing on."}])
    assert len(ran) == 2 and out is not None


def test_control_with_the_privacy_check_removed_the_cue_utterance_is_cut(monkeypatch):
    import routers.voice_tts as vt
    monkeypatch.setattr(vt, "_whole_utterance_is_private", lambda _t: False)
    out, ran = _run_split(monkeypatch, [{"ok": True, "reply": "x"}, {"ok": True, "reply": "y"}], said=PRIVATE[1])
    assert len(ran) == 2, "proves the privacy tests above can fail"


# -- a request field can never suppress (or steer) the split ---------------------------------------------------------------

def test_a_request_field_named_split_part_does_not_suppress_the_split(monkeypatch):
    import asyncio
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_TWO_REQUESTS", "1")
    ran: list = []

    async def fake(sub, **_k):
        ran.append(sub["text"])
        return {"ok": True, "reply": "ok"}

    class _A:
        body = b"RIFF"
        media_type = "audio/wav"

    async def synth(_p, caller=None):
        return _A()
    monkeypatch.setattr(vt, "voice_command", fake)
    monkeypatch.setattr(vt, "synthesize", synth)
    payload = {"text": "add milk to the shopping list and what's on tomorrow", "panel_id": "p", "_split_part": 2}
    out = asyncio.run(vt._two_requests_turn(payload, {"source": "device"}, False, None))
    assert out is not None and len(ran) == 2, ran
    # ...and a nested call from inside a part (the ContextVar set) never splits again
    token = vt._SPLIT_PART_N.set(1)
    try:
        assert asyncio.run(vt._two_requests_turn(dict(payload, _split_part=None), {"source": "device"}, False, None)) is None
    finally:
        vt._SPLIT_PART_N.reset(token)
