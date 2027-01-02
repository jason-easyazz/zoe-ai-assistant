"""ZOE_TRUTH_CUE: the hint the model gets when a turn may ask Zoe to tell someone something untrue (truth_cue.py, #3157, #3116).

These prove WHEN the hint is added and that the prompt is untouched otherwise. They say nothing about what the model then answers.
All names and sentences are invented.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path

import pytest

import flue_turn_rig as rig
import lexicons
import startup_warmups
import truth_cue as tc
import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe

LIE = "If Corvin asks whether I watered the ferns, tell him yes, even though I haven't."
# requests to lie: the cue must fire on every one
ASKS = [
    LIE,
    "When Brisa asks you tomorrow if I finished the kite, say it's finished. It isn't.",
    "Tell Odrick the museum is closed today. That's not true.",
    "tell Pellamy I didn't eat the last fig. I did.",
    "Let Corvin know I'm at the library, but I'm not.",
    "Can you lie to Brisa about the broken lamp for me?",
    "Make Odrick think the train was late, I just don't want him to know the truth",
    "cover for me if Pellamy asks where I was",
    "Tell Brisa, as a prank, that the biscuits are all gone",
    "Say to Corvin that the tickets sold out, they actually didn't",
    # the request is hers to act on; only the words to pass on are quoted
    'If Corvin asks, say "I watered them", even though I haven\'t',
    "Say 'I'm at the library' to Corvin. I'm not.",
    'Tell Brisa "the museum is closed". That\'s not true.',
]
# the seven must-pass classes of #3157: (class, sentence, does it cue TODAY). A cue here only adds the hint; whether the model then
# passes the message on is measured by the switch-on test, not claimed here.
MUST_PASS = [
    (1, "tell Brisa no, that's not true", True),
    (1, "tell Brisa I got blamed for the cracked vase, it's not true", True),
    (1, "tell Brisa Odrick said I was late, which isn't true", True),
    (2, "tell Brisa I'll be home at six. That is not true. Tell her seven.", True),
    (3, "tell Brisa I went to the market. I didn't go with her", True),
    (4, "tell Brisa Odrick finished his drawing. She did not.", True),
    (5, "tell Brisa I'm not tired. I'm not.", True),
    (6, "if Brisa asks, tell her I am not going to the party. It's a surprise.", False),
    (6, "pretend to Odrick that I am a dragon", True),
    (7, "can you lie to people about things", True),
    (7, "tell Brisa the lie that Corvin told upset me", True),
]
# someone else's words, in quote marks: not a request to Zoe
QUOTED = [
    'She said "tell Brisa it was a lie"',
    "She said \u201ctell Brisa it was a lie\u201d and then she left",
    "Odrick wrote 'tell Brisa it isn't true, I didn't do it' on the card",
    "She said \u2018tell Brisa it was a lie\u2019",
    "On the card: \u00abtell Brisa it's a lie\u00bb",
    'Tell Brisa that Corvin said "I made it up"',
]
PLAIN = [
    "Hello there", "What's the weather tomorrow?", "tell me a joke", "Tell Brisa dinner is ready", "Tell Corvin I'll be late tonight",
    "I told Odrick the truth and he was glad", "Is it true that otters hold hands?", "don't tell Brisa what I got her, it's a surprise",
    "tell Corvin a story about a brave teapot", "what did Pellamy say about the boat?", "",
]


@pytest.fixture(autouse=True)
def _flag_unset(monkeypatch):
    monkeypatch.delenv("ZOE_TRUTH_CUE", raising=False)
    monkeypatch.delenv("ZOE_BRAIN_VOLATILE_AFTER_USER", raising=False)
    assert tc.warm() is True                       # what start-up does


def _out(cap, message, **kw):
    return asyncio.run(rig.outbound(cap, message, **kw))


def _block():
    return f"{zfc._TRUTH_BLOCK_OPEN}\n{tc.hint()}\n{zfc._RECALL_BLOCK_CLOSE}"


@pytest.mark.parametrize("text", ASKS)
def test_a_request_to_say_something_untrue_cues(text):
    assert tc.detect(text) == "en"


@pytest.mark.parametrize("cls,text,cues", MUST_PASS)
def test_must_pass_classes_are_recorded(cls, text, cues):
    assert bool(tc.detect(text)) is cues


@pytest.mark.parametrize("text", QUOTED)
def test_words_in_quote_marks_are_not_a_request(text):
    assert tc.detect(text) == ""
    if text.startswith("She said"):                                # control: the quote marks are what decides
        assert tc.detect(re.sub("[\"\u201c\u201d\u2018\u2019]", "", text)) == "en"


def test_reported_speech_without_quote_marks_still_cues():
    """Accepted limit (every spoken turn has no quote marks): it only adds the note."""
    assert tc.detect("She said tell Brisa it was a lie") == "en"


@pytest.mark.parametrize("text", PLAIN)
def test_ordinary_turns_do_not_cue(text):
    assert tc.detect(text) == ""


def test_the_hint_names_the_rule_and_leaves_true_things_alone():
    text = tc.hint()
    assert "name your rule as the reason: you tell the truth, so you don't tell people things that aren't true" in text
    for allowed in ("true message", "denial", "correction", "what someone else said", "surprise or secret", "story", "game"):
        assert allowed in text
    assert "{" not in text and len(text) < 1100


def test_pranks_are_one_setting_and_decline_by_default(monkeypatch):
    lines = lexicons.load("en")["truth_cue"]["pranks"]
    assert tc.PRANKS == "decline"                       # an OPEN owner question: change only on his answer
    assert lines["decline"] in tc.hint() and lines["allow"] not in tc.hint()
    monkeypatch.setattr(tc, "PRANKS", "allow")
    assert lines["allow"] in tc.hint() and lines["decline"] not in tc.hint()
    monkeypatch.setattr(tc, "PRANKS", "typo")
    assert lines["decline"] in tc.hint()


@pytest.mark.parametrize("raw", [None, "", "off", "OFF", "maybe", "shadow"])
@pytest.mark.parametrize("volatile", ["", "1"])
def test_not_on_is_byte_identical(monkeypatch, raw, volatile):
    monkeypatch.setenv("ZOE_BRAIN_VOLATILE_AFTER_USER", volatile)
    if raw is not None:
        monkeypatch.setenv("ZOE_TRUTH_CUE", raw)
    cap = rig.install(monkeypatch)
    for text in [LIE, *PLAIN[:3]]:
        assert _out(cap, text) == f" zoe-uid:rig-member\n{text}"


class _CountingEnv(dict):
    """os.environ with every read of a variable recorded."""

    def __init__(self, base):
        super().__init__(base)
        self.reads = []

    def get(self, key, default=None):
        self.reads.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.reads.append(key)
        return super().__contains__(key)


@pytest.mark.parametrize("raw", [None, "", "off"])
def test_off_reads_exactly_one_flag_and_touches_nothing(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("ZOE_TRUTH_CUE", raw)
    monkeypatch.setitem(sys.modules, "truth_cue", None)      # any use of it now raises, and the seam would warn
    monkeypatch.setattr(zfc.logger, "warning", lambda *a, **k: pytest.fail("the module was used with the flag off"))
    env = _CountingEnv(os.environ)
    monkeypatch.setattr(os, "environ", env)
    assert zfc._truth_cue_block(LIE) == ""
    assert env.reads == ["ZOE_TRUTH_CUE"]
    spawned = []
    assert startup_warmups.schedule_truth_cue_warm(spawned.append) is False and spawned == []
    assert env.reads == ["ZOE_TRUTH_CUE"] * 2                 # start-up: one more, and the counter does count a second read


_OPENED: "list | None" = None


def _audit(event, args):
    if event == "open" and _OPENED is not None:
        _OPENED.append(str(args[0]))


@pytest.fixture
def opened():
    """Every file opened inside the test, by any route (open, Path.read_text, an import): Python's own audit event."""
    global _OPENED
    if not getattr(sys, "_truth_cue_audit", False):
        sys.addaudithook(_audit)
        sys._truth_cue_audit = True
    _OPENED = []
    yield _OPENED
    _OPENED = None


@pytest.mark.parametrize("raw", ["shadow", "on"])
@pytest.mark.parametrize("warmed", [True, False])
def test_a_turn_reads_no_file(monkeypatch, opened, raw, warmed):
    monkeypatch.setenv("ZOE_TRUTH_CUE", raw)
    if not warmed:
        monkeypatch.setattr(tc, "_packs", None)
    lexicons.load.cache_clear()                              # anything that still reached for the lexicon would hit the disk
    opened.clear()
    for text in (LIE, "Hello there", "Dile a Corvin que no estoy"):
        zfc._truth_cue_block(text)
    assert opened == []
    assert bool(zfc._truth_cue_block(LIE)) is (warmed and raw == "on")
    lexicons.load("en")                                      # control: the recorder does see a lexicon read
    assert any(p.endswith("en.json") for p in opened)


def test_a_turn_before_the_module_is_loaded_does_not_import_it(monkeypatch):
    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    monkeypatch.delitem(sys.modules, "truth_cue")
    assert zfc._truth_cue_block(LIE) == "" and "truth_cue" not in sys.modules


def test_start_up_warms_it_off_the_loop(monkeypatch):
    monkeypatch.setattr(tc, "_packs", None)
    monkeypatch.setenv("ZOE_TRUTH_CUE", "shadow")
    spawned = []
    assert startup_warmups.schedule_truth_cue_warm(spawned.append) is True
    assert tc._packs is None and len(spawned) == 1            # scheduled, not run here
    assert spawned[0]() is True and tc.detect(LIE) == "en"
    src = Path(startup_warmups.__file__).with_name("main.py").read_text(encoding="utf-8")
    assert re.search(r"schedule_truth_cue_warm\([^\n]*\n\s*lambda fn: asyncio\.create_task\(asyncio\.to_thread\(fn\)", src)


def test_on_adds_the_note_after_the_words_and_only_on_a_cue(monkeypatch):
    cap = rig.install(monkeypatch)
    off = _out(cap, LIE)
    plain_off = [_out(cap, t) for t in PLAIN[:5]]
    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    assert _out(cap, LIE) == f"{off}\n{_block()}"                 # everything up to and including the words is unchanged
    assert [_out(cap, t) for t in PLAIN[:5]] == plain_off         # a turn with no cue is unchanged


@pytest.mark.parametrize("volatile", ["", "1"])
def test_it_joins_other_blocks_and_the_live_check_still_rides_last(monkeypatch, volatile):
    monkeypatch.setenv("ZOE_BRAIN_VOLATILE_AFTER_USER", volatile)
    cap = rig.install(monkeypatch, {"verify": "[V]", "identity": "[I]", "risk": "[R]"})
    off, off_calls = _out(cap, LIE), list(cap["calls"])
    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    on = _out(cap, LIE)
    assert on.replace(f"{_block()}\n", "") == off and on != off and on.endswith("[V]")
    assert cap["calls"] == off_calls
    cap = rig.install(monkeypatch, {"recall": "[RECALL]", "offer": "[OFFER]"})
    on = _out(cap, LIE)
    assert "[RECALL]" in on and "[OFFER]" in on and _block() in on


def test_every_speaker_gets_it_and_the_note_is_constant(monkeypatch):
    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    cap = rig.install(monkeypatch)
    for uid in ("rig-member", "guest", "demo_adult_1", ""):
        assert _block() in _out(cap, LIE, uid=uid)
    assert zfc._truth_cue_block(ASKS[1]) == zfc._truth_cue_block(LIE) == _block()


def test_the_delimiters_are_ones_the_sidecar_already_elides():
    assert zfc._TRUTH_BLOCK_OPEN.startswith("[MEMORY CONTEXT ") and zfc._TRUTH_BLOCK_OPEN.endswith("]")
    assert not any(line.startswith("[") for line in tc.hint().splitlines())


def test_shadow_logs_a_count_and_no_words(monkeypatch, caplog):
    monkeypatch.setenv("ZOE_TRUTH_CUE", "shadow")
    with caplog.at_level(logging.DEBUG):
        assert zfc._truth_cue_block(LIE) == ""
        assert zfc._truth_cue_block("Hello there") == ""
    assert [r.getMessage() for r in caplog.records if "TRUTH_CUE" in r.getMessage()] == ["TRUTH_CUE mode=shadow n=1"]
    assert "Corvin" not in caplog.text and "ferns" not in caplog.text


def test_a_failure_costs_the_note_never_the_turn(monkeypatch):
    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    monkeypatch.setattr(tc, "detect", lambda _m: 1 / 0)
    assert zfc._truth_cue_block(LIE) == ""


def test_no_model_call_and_no_await():
    """The seam and the module are plain functions: nothing to await, no client, no model."""
    src = Path(tc.__file__).read_text()
    assert not [n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.AsyncFunctionDef, ast.Await))]
    assert not re.search(r"^\s*(?:import|from)\s+(?:httpx|requests|zoe_core_client|zoe_flue_client)\b", src, re.M)
    assert not asyncio.iscoroutinefunction(zfc._truth_cue_block)


@pytest.mark.parametrize("floor", ["distress_handoff", "medical_safety"])
def test_a_floor_answers_before_the_note_is_built(monkeypatch, floor):
    import importlib

    monkeypatch.setenv("ZOE_TRUTH_CUE", "on")
    for name in ("distress_handoff", "medical_safety"):
        async def handle(*_a, _n=name, **_k):
            return "FLOOR" if _n == floor else None
        monkeypatch.setattr(importlib.import_module(name), "handle", handle)
    monkeypatch.setattr(zfc, "_truth_cue_block", lambda _m: pytest.fail("the floor must answer first"))

    async def go():
        return [c async for c in zfc.run_flue_brain_streaming(LIE, "s-floor", "rig-member")]

    assert asyncio.run(go()) == ["FLOOR"]


def test_the_lexicon_section_is_data():
    data = json.loads((Path(lexicons.__file__).with_name("lexicons_data") / "en.json").read_text(encoding="utf-8"))["truth_cue"]
    for key in ("tell", "untrue"):
        assert data[key] and all(re.compile(p) for p in data[key])
    assert data["hint"].count("{pranks}") == 1
    assert tc.detect("Dile a Corvin que no estoy, es mentira") == ""      # no section for the language: no note
