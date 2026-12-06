"""Voice reply shape (deep dive 2026-12-05, turn taking section 4, and first sound causes 7 + instrumentation):

* ZOE_SPOKEN_MAX_SENTENCES - a voice reply is SPOKEN up to about N sentences; the card, the done line and the transcript keep it all;
  a sentence is never cut; "read me everything" turns are never limited.
* REPLY_SHAPE - one numbers-only line per voice reply.
* FIRST_TEXT - one ids/ms line per voice brain turn naming when the first speakable text left each stage.
* ZOE_VOICE_RESPONDING_NOWAIT - the per-sentence voice:responding broadcast no longer sits in front of synthesis.

Driven through the real voice stream loop (routers/voice_tts.voice_command, stream=True) with the brain, the panel socket and
Kokoro faked, like tests/test_voice_stream_screen.py."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

import first_text_trace as ftt
import voice_reply_shape as vrs
from test_voice_stream_screen import _turn, _wire

pytestmark = pytest.mark.ci_safe

SENTS = ["The forecast is sunny and twenty four today.", "A light breeze comes in after lunch.",
         "Rain is likely on Thursday evening.", "The weekend looks clear and warm."]


def _agent(parts):
    async def agent(*_a, **_k):
        for p in parts:
            yield p
    return agent


async def _run(monkeypatch, parts, text="what's the weather like this week", tts_log=None):
    bc = _wire(monkeypatch, _agent(parts))
    if tts_log is not None:
        import routers.voice_tts as vt

        async def tts(t, *_a, **_k):
            tts_log.append(t)
            return b"RIFF-wav"
        monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    resp = await _turn(text)
    chunks = [c async for c in resp.body_iterator]
    return bc, json.loads(chunks[-1].decode())


@pytest.mark.asyncio
async def test_spoken_limit_speaks_two_sentences_and_the_card_keeps_all(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=vrs.__name__)
    monkeypatch.setenv("ZOE_SPOKEN_MAX_SENTENCES", "on")
    spoken: list = []
    bc, done = await _run(monkeypatch, [s + " " for s in SENTS], tts_log=spoken)
    assert spoken == SENTS[:2]
    assert done["reply"] == " ".join(SENTS)
    card = [p for p in bc.of("ui_action") if p["action"]["action_type"] == "show_card"][0]
    assert card["action"]["payload"]["data"]["text"] == " ".join(SENTS)
    line = [r.message for r in caplog.records if r.message.startswith("REPLY_SHAPE")]
    assert len(line) == 1
    assert "sentences=4" in line[0] and "spoken_sentences=2" in line[0] and "capped=1" in line[0]
    assert f"spoken_chars={len(' '.join(SENTS[:2]))}" in line[0] and f"card_chars={len(' '.join(SENTS))}" in line[0]
    for word in ("forecast", "sunny", "breeze", "Thursday", "weekend"):
        assert word not in line[0], "numbers only, never words"


@pytest.mark.asyncio
async def test_spoken_limit_off_speaks_everything(monkeypatch):
    monkeypatch.delenv("ZOE_SPOKEN_MAX_SENTENCES", raising=False)
    spoken: list = []
    _bc, done = await _run(monkeypatch, [s + " " for s in SENTS], tts_log=spoken)
    assert spoken == SENTS and done["reply"] == " ".join(SENTS)


@pytest.mark.asyncio
async def test_a_turn_asking_for_everything_is_never_limited(monkeypatch):
    monkeypatch.setenv("ZOE_SPOKEN_MAX_SENTENCES", "2")
    spoken: list = []
    await _run(monkeypatch, [s + " " for s in SENTS], text="read me the whole forecast for the week", tts_log=spoken)
    assert spoken == SENTS


@pytest.mark.asyncio
async def test_the_limit_never_cuts_a_sentence(monkeypatch):
    """A clause-cut first unit does not count as a sentence: the rest of that sentence is still spoken, then one more."""
    monkeypatch.setenv("ZOE_SPOKEN_MAX_SENTENCES", "2")
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1")    # the filters release the clause and the loop cuts it
    spoken: list = []
    parts = ["Well, the forecast for this week is mostly sunny, ", "with a high", " of twenty four on Friday. ", SENTS[1] + " ",
             SENTS[2] + " ", SENTS[3]]
    _bc, done = await _run(monkeypatch, parts, tts_log=spoken)
    assert spoken == ["Well, the forecast for this week is mostly sunny,", "with a high of twenty four on Friday.", SENTS[1]], spoken
    assert done["reply"].endswith(SENTS[3])


@pytest.mark.asyncio
async def test_an_abbreviation_fragment_does_not_use_up_the_spoken_limit(monkeypatch):
    """Review (codex): "You'll see Dr." is a fragment, not a sentence; the limit must not stop after it."""
    monkeypatch.setenv("ZOE_SPOKEN_MAX_SENTENCES", "2")
    spoken: list = []
    parts = ["It's booked for tomorrow. ", "You'll see Dr. Patel at nine. ", "Bring your card. "]
    _bc, done = await _run(monkeypatch, parts, text="when is my appointment", tts_log=spoken)
    assert "Patel at nine." in " ".join(spoken), spoken
    assert "Bring your card." not in spoken, spoken        # the control: the limit still applies to real sentences
    assert done["reply"].endswith("Bring your card.")


def test_ends_sentence_knows_abbreviations():
    for frag in ("You'll see Dr.", "Dr.", "Mr.", "e.g.", "Turn left on Main St.", "Ask J.", "Mrs."):
        assert vrs.ends_sentence(frag) is False, frag
    for real in ("You'll see Dr. Patel at nine.", "Done.", "It costs 3.5 dollars.", "Really?", "Wow!", "It is 5 o'clock."):
        assert vrs.ends_sentence(real) is True, real


def test_spoken_limit_setting():
    import os

    os.environ.pop("ZOE_SPOKEN_MAX_SENTENCES", None)
    try:
        assert vrs.spoken_limit("hi") == 0
        for raw, want in (("on", 2), ("true", 2), ("3", 3), ("0", 0), ("off", 0), ("junk", 0)):
            os.environ["ZOE_SPOKEN_MAX_SENTENCES"] = raw
            assert vrs.spoken_limit("what's on today") == want, raw
        os.environ["ZOE_SPOKEN_MAX_SENTENCES"] = "on"
        for asks_all in ("tell me everything", "read me the recipe", "go through it step by step", "all the ingredients please"):
            assert vrs.spoken_limit(asks_all) == 0, asks_all
    finally:
        os.environ.pop("ZOE_SPOKEN_MAX_SENTENCES", None)


def test_shape_counts():
    s = vrs.shape("Here you go:\n- milk\n- eggs\nWant **more**? Okay", "Here you go:", 0, False)
    assert s["list"] == 1 and s["markdown"] == 1 and s["questions"] == 1 and s["spoken_chars"] == len("Here you go:")
    assert vrs.count_sentences("One. Two? Three") == 3 and vrs.count_sentences("") == 0


@pytest.mark.asyncio
async def test_first_text_line_names_each_stage_in_ms(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=ftt.__name__)
    monkeypatch.delenv("ZOE_FIRST_TEXT_LOG", raising=False)
    await _run(monkeypatch, [s + " " for s in SENTS[:2]])
    line = [r.message for r in caplog.records if r.message.startswith("FIRST_TEXT")]
    assert len(line) == 1
    for stage in ("contraction=", "tool_text=", "claim_guard=", "loop=", "unit=", "audio=", "held_by="):
        assert stage in line[0], (stage, line[0])
    assert "forecast" not in line[0]


@pytest.mark.asyncio
async def test_first_text_off_logs_nothing(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=ftt.__name__)
    monkeypatch.setenv("ZOE_FIRST_TEXT_LOG", "off")
    await _run(monkeypatch, [SENTS[0]])
    assert not [r for r in caplog.records if r.message.startswith("FIRST_TEXT")]


def test_trace_summary_names_the_holder():
    trace = {"t0": 100.0, "marks": {"brain": 100.4, "narration": 100.41, "polish": 100.95, "claim_guard": 100.96, "loop": 100.97}}
    assert ftt.summary(trace) == "brain=400 narration=410 polish=950 claim_guard=960 loop=970 held_by=polish held_ms=540"
    assert ftt.summary(None) is None and ftt.summary({"t0": 0, "marks": {}}) is None


@pytest.mark.asyncio
async def test_tap_records_the_first_speakable_text_and_is_a_noop_without_a_trace(monkeypatch):
    async def src():
        for d in ["__TOOL__:{}", " ", "Hi", " there"]:
            yield d

    ftt._TRACE.set(None)
    s = src()
    assert ftt.tap(s, "brain") is s
    trace = ftt.begin()
    out = [d async for d in ftt.tap(src(), "polish")]
    assert out == ["__TOOL__:{}", " ", "Hi", " there"] and set(trace["marks"]) == {"polish"}
    ftt._TRACE.set(None)


@pytest.mark.parametrize("nowait", [False, True])
@pytest.mark.asyncio
async def test_responding_broadcast_and_synthesis_order(monkeypatch, nowait):
    """Flag on: synthesis of a sentence starts while its voice:responding send is still in flight; every responding event still
    arrives in order and before voice:done. Flag off: synthesis waits for the send (the old critical path)."""
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_VOICE_RESPONDING_NOWAIT", "1" if nowait else "0")
    bc = _wire(monkeypatch, _agent([s + " " for s in SENTS[:3]]))
    log: list = []
    orig = bc.broadcast

    async def slow_broadcast(channel, event, payload):
        if event == "voice:responding" and not payload.get("processing_ack"):
            log.append(("send-start", payload["text"]))
            await asyncio.sleep(0.05)
            log.append(("send-end", payload["text"]))
        await orig(channel, event, payload)

    bc.broadcast = slow_broadcast

    async def tts(t, *_a, **_k):
        log.append(("tts", t))
        return b"RIFF-wav"

    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    resp = await _turn("what's the weather like this week")
    _ = [c async for c in resp.body_iterator]
    first_tts = log.index(("tts", SENTS[0]))
    first_end = log.index(("send-end", SENTS[0]))
    assert (first_tts < first_end) is nowait, log
    spoken = [p["text"] for p in bc.of("voice:responding") if not p.get("processing_ack")]
    assert spoken == SENTS[:3]
    names = bc.names()
    assert max(i for i, n in enumerate(names) if n == "voice:responding") < names.index("voice:done")


@pytest.mark.asyncio
async def test_a_responding_send_slower_than_two_seconds_never_lets_the_next_overtake_it(monkeypatch):
    """Review: with ZOE_VOICE_RESPONDING_NOWAIT on, the first sentence's send takes 2.6 s (past the old 2 s wait). The later sends must
    still arrive AFTER it, in sentence order, and before voice:done."""
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_VOICE_RESPONDING_NOWAIT", "1")
    bc = _wire(monkeypatch, _agent([s + " " for s in SENTS[:3]]))
    orig = bc.broadcast

    async def slow_first(channel, event, payload):
        if event == "voice:responding" and payload.get("text") == SENTS[0]:
            await asyncio.sleep(2.6)
        await orig(channel, event, payload)

    bc.broadcast = slow_first

    async def tts(t, *_a, **_k):
        if t == SENTS[2]:
            await asyncio.sleep(3.2)     # the turn outlives the slow first send, so the finish does not cut it short
        return b"RIFF-wav"

    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    resp = await _turn("what's the weather like this week")
    _ = [c async for c in resp.body_iterator]
    spoken = [p["text"] for p in bc.of("voice:responding") if not p.get("processing_ack")]
    assert spoken == SENTS[:3], spoken
    names = bc.names()
    assert max(i for i, n in enumerate(names) if n == "voice:responding") < names.index("voice:done")


@pytest.mark.asyncio
async def test_a_stuck_responding_send_is_dropped_not_delivered_after_the_card(monkeypatch):
    """A send that is still stuck when the turn finishes is cancelled (stale; the card carries the full reply): nothing reaches the
    panel as voice:responding after the card or voice:done, and what did arrive is in order."""
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_VOICE_RESPONDING_NOWAIT", "1")
    bc = _wire(monkeypatch, _agent([s + " " for s in SENTS[:3]]))
    orig = bc.broadcast

    async def stuck_first(channel, event, payload):
        if event == "voice:responding" and payload.get("text") == SENTS[0]:
            await asyncio.sleep(4.0)
        await orig(channel, event, payload)

    bc.broadcast = stuck_first

    async def tts(t, *_a, **_k):
        return b"RIFF-wav"

    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    resp = await _turn("what's the weather like this week")
    _ = [c async for c in resp.body_iterator]
    await asyncio.sleep(4.5)             # anything not cancelled would land now
    names = bc.names()
    last_text = max((i for i, n in enumerate(names) if n == "voice:responding"), default=-1)
    assert last_text < names.index("voice:done"), names
    spoken = [p["text"] for p in bc.of("voice:responding") if not p.get("processing_ack")]
    assert spoken == [s for s in SENTS[:3] if s in spoken], spoken
