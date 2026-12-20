"""The "talking to Zoe should feel like talking to a human" pack, zoe-data side (all flag-dark, default OFF).

  * ZOE_ACK_CACHED / ZOE_ACK_CHAT - the early acknowledgement: right after routing, before the brain context is built, a short
    line from the pre-rendered bank (voice_ack_bank) when the predicted wait (voice_spacer.predict_wait_s) passes the threshold;
    tool turns with ZOE_FIRST_SOUND_TOOL_ACK, chat turns with ZOE_ACK_CHAT; never on a disclosure, never two in a row, never
    the same line within three;
  * ZOE_SPEAKER_LATE_CLAIM - the speaker claim may follow its turn; the turn waits for it before any identity / window-gate
    decision and a claim that never comes is an UNVERIFIED voice (fail closed);
  * ZOE_VOICE_SAVE_HEARD - the reply's history row keeps only the chunks the panel reports as played;
  * ZOE_STT_EMPTY_REPAIR - real speech + empty STT on a chiming wake turn gets a spoken "Sorry?" instead of the chime;
  * ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP - the hearing note on follow-up window turns too;
  * the STT snap trial's counters; B1.1: a speculative turn's screen output waits for the verdict like its other effects.

Driven through the REAL voice_turn_stream -> voice_command -> chat-tier body (test_voice_stream_speaker_verdict's harness:
only STT / TTS / push / the brain are faked) and the pure modules. Synthetic ids and phrases only.
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import threading
import time
import types

import pytest

pytestmark = pytest.mark.ci_safe

from fastapi.testclient import TestClient

import test_voice_stream_speaker_verdict as base
import voice_ack_bank
import voice_spacer
import voice_turn_mailbox as mailbox

MEMBER = base.MEMBER
UTT = "a1b2c3d4e5f60718"


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_ACK_CACHE_DIR", str(tmp_path / "acks"))
    voice_spacer.reset()
    voice_ack_bank.reset()
    mailbox.speaker_claims.reset()
    mailbox.played_reports.reset()
    yield
    voice_spacer.reset()
    voice_ack_bank.reset()


class _Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def broadcast(self, _channel, event, data=None, **_k):
        self.events.append((event, data or {}))
        return 1


def _app(monkeypatch, seen, *, text="tell me about the cardiologist", brain_lines=("Here is what I know.",),
         recorder=None, brain_hook=None, stt_hook=None):
    import brain_dispatch
    import routers.voice_tts as vt

    app = base._app(monkeypatch, seen, claim_ok=True, filler=False)

    async def stt(_path, **_kw):
        if stt_hook is not None:
            stt_hook()
        return text

    async def brain(message, session_id, user_id="", **_kw):
        if brain_hook is not None:
            brain_hook()
        await asyncio.sleep(0.05)
        seen.append({"user_id": user_id})
        for line in brain_lines:
            yield line + " "

    monkeypatch.setattr(vt, "_transcribe_audio", stt)
    monkeypatch.setattr(brain_dispatch, "brain_streaming", brain)
    if recorder is not None:
        monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=recorder))
    return app


def _post(app, **extra):
    payload = {"audio_base64": base64.b64encode(b"\x00\x01" * 400).decode(), "panel_id": "hall-panel"}
    payload.update(extra)
    with TestClient(app) as client:
        r = client.post("/api/voice/turn_stream", json=payload)
        assert r.status_code == 200, r.text
        frames = []
        for ln in (x for x in r.content.split(b"\n") if x):
            try:
                frames.append(json.loads(ln))
            except Exception:
                frames.append({"_audio": True})
        time.sleep(0.6)   # let the turn's background effects (deferred saves, pushes) run on the client's loop
    return frames


def _audio_headers(frames):
    return [f for f in frames if "chunk" in f]


# ── the wait predictor ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_predictor_signals_warmth_tools_length_and_fast_lanes():
    now = 1000.0
    cold = voice_spacer.predict_wait_s("chat", "short", "p", now=now)
    voice_spacer.note_brain_dispatch("p", now - 10)
    warm = voice_spacer.predict_wait_s("chat", "short", "p", now=now)
    assert cold == pytest.approx(2.6 + 0.6) and warm == pytest.approx(1.8 + 0.6)
    assert voice_spacer.predict_wait_s("lists", "short", "p", now=now) == pytest.approx(warm + 1.0)
    assert voice_spacer.predict_wait_s("chat", "x" * 40, "p", now=now) == pytest.approx(warm + 0.2)
    assert voice_spacer.predict_wait_s("memory", "short", "p", fast=True, now=now) < 1.2
    voice_spacer.reset()
    voice_spacer.note_prewarm("p", now - 5)
    assert voice_spacer.predict_wait_s("chat", "short", "p", now=now) == pytest.approx(warm)
    voice_spacer.note_prewarm("p", now - 60)         # an old prewarm is cold again
    assert voice_spacer.predict_wait_s("chat", "short", "p", now=now) == pytest.approx(cold)


def _turn(text, domain, panel="p"):
    t = voice_spacer.SpacerTurn(panel_key=panel, text=text)
    t.note_router({"routed": domain})
    return t


def test_chat_ack_needs_its_flag_and_a_slow_prediction(monkeypatch):
    monkeypatch.delenv("ZOE_ACK_CHAT", raising=False)
    assert _turn("what is the tallest mountain", "chat").early_ack(now=1000.0) is None
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    line, kind, wait = _turn("what is the tallest mountain", "chat").early_ack(now=1000.0)
    assert kind == "chat" and wait > 2.0 and line in voice_spacer.chat_pool("what is the tallest mountain")
    voice_spacer.reset()
    voice_spacer.note_brain_dispatch("p", 999.0)       # warm: 2.4 s predicted still > 2.0
    monkeypatch.setenv("ZOE_ACK_CHAT_MIN_WAIT_S", "3.0")
    assert _turn("what is the tallest mountain", "chat").early_ack(now=1000.0) is None


def test_a_statement_never_hears_good_question(monkeypatch):
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    q = voice_spacer.chat_pool("why is the sky blue")
    s = voice_spacer.chat_pool("I went to the market this morning")
    assert "Good question." in q and "Good question." not in s and s


def test_never_on_a_disclosure_and_never_two_in_a_row(monkeypatch):
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    assert _turn("I feel really sad and lonely today", "chat").early_ack(now=1000.0) is None
    assert _turn("what is the tallest mountain", "chat").early_ack(now=1001.0) is not None
    assert _turn("and the deepest lake", "chat").early_ack(now=1010.0) is None, "two acknowledged turns in a row"
    assert _turn("and the longest river", "chat").early_ack(now=1020.0) is not None, "a silent turn resets it"


def test_tool_ack_rides_the_existing_tool_ack_flag_and_skips_fast_lanes(monkeypatch):
    monkeypatch.delenv("ZOE_FIRST_SOUND_TOOL_ACK", raising=False)
    assert _turn("what is on my shopping list", "lists").early_ack(now=1000.0) is None
    monkeypatch.setenv("ZOE_FIRST_SOUND_TOOL_ACK", "1")
    line, kind, _ = _turn("what is on my shopping list", "lists").early_ack(now=1000.0)
    assert kind == "tool_ack" and line in voice_spacer.tool_ack_pool("lists")
    t = _turn("what is my name", "memory", panel="q")
    t.fast = True
    assert t.early_ack(now=1000.0) is None


def test_the_line_is_not_repeated_within_three(monkeypatch):
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    said = []
    for i in range(8):
        voice_spacer._acked_last.clear()               # isolate the variety rule from the in-a-row rule
        said.append(_turn("what is the tallest mountain", "chat").early_ack(now=1000.0 + i)[0])
    for i in range(3, len(said)):
        assert said[i] not in said[i - 3:i], said


# ── the bank ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _fake_synth(calls):
    async def synth(text, voice=None):
        calls.append((text, voice))
        return b"RIFF" + f"{voice}:{text}".encode()
    return synth


def test_bank_renders_once_keeps_on_disk_and_rerenders_on_a_voice_change(monkeypatch):
    calls: list = []
    voice = {"v": "af_one"}

    async def resolve(_override=None):
        return voice["v"]
    import voice_settings
    monkeypatch.setattr(voice_settings, "resolve_tts_voice", resolve)

    async def go():
        n = await voice_ack_bank.warm(synth=_fake_synth(calls), pace_s=0)
        assert n == len(voice_ack_bank.bank_lines()) > 20
        assert "Sorry?" in voice_ack_bank.bank_lines() and "Hmm, let me think." in voice_ack_bank.bank_lines()
        first = len(calls)
        assert await voice_ack_bank.get("Sorry?") == b"RIFFaf_one:Sorry?"
        voice_ack_bank.reset()                          # a restart: memory gone, the disk copy serves
        assert await voice_ack_bank.get("Sorry?") == b"RIFFaf_one:Sorry?" and len(calls) == first
        voice["v"] = "af_two"                           # Settings changed the voice
        assert await voice_ack_bank.get("Sorry?", synth=_fake_synth(calls)) is None   # never synthesized inline
        for _ in range(200):                            # the background re-render is paced (0.05 s per line)
            await asyncio.sleep(0.05)
            if voice_ack_bank._warmed_voice == "af_two":
                break
        assert await voice_ack_bank.get("Sorry?") == b"RIFFaf_two:Sorry?"
        assert {v for _t, v in calls[first:]} == {"af_two"}
    asyncio.run(go())


def test_bank_miss_never_synthesizes_inline(monkeypatch):
    calls: list = []

    async def go():
        voice_ack_bank._warmed_voice = await voice_ack_bank._voice()   # warmed for this voice, but this line is missing
        assert await voice_ack_bank.get("A line nobody rendered.", synth=_fake_synth(calls)) is None
        await asyncio.sleep(0.05)
        assert await voice_ack_bank.get("A line nobody rendered.") is not None   # rendered in the background for next time
    asyncio.run(go())


# ── the early acknowledgement on the real stream ─────────────────────────────────────────────────────────────────────────

def _bank_hit(monkeypatch):
    async def get(text, **_k):
        return b"RIFFack:" + text.encode()
    monkeypatch.setattr(voice_ack_bank, "get", get)


def test_a_slow_chat_turn_hears_a_cached_starter_before_the_reply(monkeypatch):
    monkeypatch.setenv("ZOE_ACK_CACHED", "1")
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    _bank_hit(monkeypatch)
    seen: list = []
    frames = _post(_app(monkeypatch, seen, text="what do you think about tea"))
    heads = _audio_headers(frames)
    assert heads[0]["provider"] == "ack-cache" and heads[0]["kind"] == "filler", heads
    assert heads[0]["text"] in voice_spacer.chat_pool("what do you think about tea")
    assert heads[1]["provider"] != "ack-cache", "the reply's own audio follows on the same stream"
    done = [f for f in frames if f.get("done")][-1]
    assert done["reply"] == "Here is what I know.", "the acknowledgement is never part of the reply"


def test_flags_off_no_early_ack(monkeypatch):
    monkeypatch.delenv("ZOE_ACK_CACHED", raising=False)
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")
    _bank_hit(monkeypatch)
    seen: list = []
    frames = _post(_app(monkeypatch, seen, text="what do you think about tea"))
    assert all(h.get("provider") != "ack-cache" for h in _audio_headers(frames))


def test_a_bank_miss_stays_silent_and_frees_the_turn(monkeypatch):
    monkeypatch.setenv("ZOE_ACK_CACHED", "1")
    monkeypatch.setenv("ZOE_ACK_CHAT", "1")

    async def miss(text, **_k):
        return None
    monkeypatch.setattr(voice_ack_bank, "get", miss)
    seen: list = []
    frames = _post(_app(monkeypatch, seen, text="what do you think about tea"))
    assert all(h.get("provider") != "ack-cache" for h in _audio_headers(frames))
    assert voice_spacer._acked_last == {}, "an unspoken ack does not count as acknowledged"


# ── the late speaker claim ───────────────────────────────────────────────────────────────────────────────────────────────

def _window_run(monkeypatch, **kw):
    import test_voice_window_speaker_gate as wg
    return wg._run(monkeypatch, **kw)


def _resnet_block(score):
    import test_voice_window_speaker_gate as wg
    return wg._block(score)


def test_a_late_claim_is_used_exactly_as_an_inline_one(monkeypatch):
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    mailbox.speaker_claims.deliver("hall-panel", UTT, mailbox.claim_fields({"speaker": _resnet_block(0.55)}))
    turns, frames = _window_run(monkeypatch, window="followup",
                                extra={"speaker_pending": True, "utt_id": UTT})
    assert len(turns) == 1 and turns[0]["user_id"] == MEMBER and turns[0]["verdict"] is True, (turns, frames)


@pytest.mark.parametrize("window", ["followup", ""])
def test_a_claim_that_never_comes_is_an_unverified_voice(monkeypatch, window):
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM_WAIT_S", "0.2")
    turns, frames = _window_run(monkeypatch, window=window, extra={"speaker_pending": True, "utt_id": UTT})
    if window:
        assert turns == [] and any(f.get("skipped") if isinstance(f, dict) else b'"skipped"' in f for f in frames), \
            "a window turn with no claim must be dropped, never answered as the member"
    else:
        assert len(turns) == 1 and turns[0]["verdict"] is False and turns[0]["user_id"] != MEMBER, turns


def test_flag_off_ignores_speaker_pending(monkeypatch):
    monkeypatch.delenv("ZOE_SPEAKER_LATE_CLAIM", raising=False)
    t0 = time.monotonic()
    turns, _ = _window_run(monkeypatch, window="", speaker=_resnet_block(0.55),
                           extra={"speaker_pending": True, "utt_id": UTT})
    assert len(turns) == 1 and turns[0]["user_id"] == MEMBER and time.monotonic() - t0 < 5


def test_the_late_claim_endpoint_is_gated_and_takes_only_claim_keys(monkeypatch):
    import routers.voice_tts as vt
    seen: list = []
    app = base._app(monkeypatch, seen, claim_ok=True, filler=False)
    body = {"utt_id": UTT, "voice_user_id": MEMBER, "voice_score": 0.9, "identified_user_id": "admin", "speaker": {"verified": None}}
    with TestClient(app) as c:
        monkeypatch.delenv("ZOE_SPEAKER_LATE_CLAIM", raising=False)
        assert c.post("/api/voice/turn_stream/speaker", json=body).status_code == 409
        monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
        assert c.post("/api/voice/turn_stream/speaker", json=body).json() == {"ok": True}
    got = asyncio.run(mailbox.speaker_claims.wait_for("hall-panel", UTT, 0.1))
    assert set(got) == {"voice_user_id", "voice_score", "speaker"}, got
    assert vt is not None


def test_apply_claim_fails_closed_and_never_mixes():
    p = {"voice_user_id": "x", "speaker": {"verified": None, "member": "x"}, "speaker_pending": True, "panel_id": "a"}
    assert mailbox.apply_claim(p, None) == {"panel_id": "a", "speaker": mailbox.UNVERIFIED}
    assert mailbox.apply_claim(p, {}) == {"panel_id": "a"}      # = an inline turn with no verdict
    assert mailbox.apply_claim(p, {"voice_user_id": "y", "voice_score": 0.8})["voice_user_id"] == "y"


# ── heard-only history ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_heard_parts_keep_only_played_chunks():
    import routers.voice_tts as vt
    parts = ["One.", "Two.", "Three."]
    cp = {1: 0, 2: 1, 3: 2}                     # chunk 0 was an acknowledgement (no part)
    assert vt.heard_parts(parts, cp, frozenset({0, 1})) == ["One."]
    assert vt.heard_parts(parts, cp, frozenset({0, 1, 2})) == ["One.", "Two."]
    assert vt.heard_parts(parts, cp, None) == parts, "no report = today's behaviour (all of it)"
    assert vt.heard_parts(parts, cp, frozenset()) == []


def _saving_app(monkeypatch, seen, **kw):
    import routers.voice_tts as vt
    app = _app(monkeypatch, seen, **kw)

    async def save(_sid, _user_text, reply, _uid, **_kw):
        seen.append(("save", reply))
    monkeypatch.setattr(vt, "_schedule_voice_chat_save", save)
    return app


def test_a_barged_reply_saves_only_what_was_played(monkeypatch):
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    mailbox.played_reports.deliver("hall-panel", UTT, frozenset({0}))
    seen: list = []
    _post(_saving_app(monkeypatch, seen, brain_lines=("First part.", "Second part.")), utt_id=UTT)
    saves = [x[1] for x in seen if isinstance(x, tuple) and x[0] == "save"]
    assert saves == ["First part."], saves


def test_without_a_report_or_the_flag_the_whole_reply_is_saved(monkeypatch):
    seen: list = []
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    _post(_saving_app(monkeypatch, seen, brain_lines=("First part.", "Second part.")), utt_id=UTT)
    assert [x[1] for x in seen if isinstance(x, tuple) and x[0] == "save"] == ["First part. Second part."]
    seen.clear()
    monkeypatch.delenv("ZOE_VOICE_SAVE_HEARD", raising=False)
    mailbox.played_reports.deliver("hall-panel", UTT, frozenset({0}))
    _post(_saving_app(monkeypatch, seen, brain_lines=("First part.", "Second part.")), utt_id=UTT)
    assert [x[1] for x in seen if isinstance(x, tuple) and x[0] == "save"] == ["First part. Second part."]


# ── flag off = main's turn: this PR's modules are never imported by a turn ──────────────────────────────────────────────────
_PR_MODULES = ("voice_ack_bank", "voice_turn_mailbox")
_PR_FLAGS = ("ZOE_ACK_CACHED", "ZOE_ACK_CHAT", "ZOE_SPEAKER_LATE_CLAIM", "ZOE_VOICE_SAVE_HEARD", "ZOE_STT_EMPTY_REPAIR",
             "ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP")


def _turn_and_record_imports(monkeypatch, **extra):
    """One full turn through /turn_stream with every ``import`` statement recorded (``builtins.__import__`` fires even for a module
    that is already in ``sys.modules``, so this sees an import the test file's own top-level import would hide)."""
    import builtins

    real = builtins.__import__
    hit: set = set()

    def spy(name, globals=None, locals=None, fromlist=(), level=0):
        for m in _PR_MODULES:
            if name == m or name.endswith("." + m) or (fromlist and m in fromlist):
                hit.add(m)
        return real(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", spy)
    seen: list = []
    try:
        _post(_saving_app(monkeypatch, seen, text="what do you think about tea", brain_lines=("First part.", "Second part.")),
              utt_id=UTT, speaker_pending=True, empty_repair_ok=True, **extra)
    finally:
        monkeypatch.setattr(builtins, "__import__", real)
    return hit


def test_with_every_flag_off_a_turn_imports_none_of_this_prs_modules(monkeypatch):
    for f in _PR_FLAGS:
        monkeypatch.delenv(f, raising=False)
    _bank_hit(monkeypatch)
    assert _turn_and_record_imports(monkeypatch) == set()


def test_control_the_flags_on_do_import_them(monkeypatch):
    for f in ("ZOE_ACK_CACHED", "ZOE_ACK_CHAT", "ZOE_VOICE_SAVE_HEARD", "ZOE_SPEAKER_LATE_CLAIM"):
        monkeypatch.setenv(f, "1")
    _bank_hit(monkeypatch)
    assert _turn_and_record_imports(monkeypatch) == set(_PR_MODULES)


# ── "Sorry?" repair ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_real_speech_with_empty_stt_gets_a_spoken_repair_once(monkeypatch):
    import routers.voice_tts as vt
    monkeypatch.setenv("ZOE_STT_EMPTY_REPAIR", "1")
    monkeypatch.setattr(vt, "_EMPTY_REPAIR_LAST", {})
    _bank_hit(monkeypatch)
    seen: list = []
    rec = _Recorder()
    frames = _post(_app(monkeypatch, seen, text="", recorder=rec), empty_repair_ok=True)
    heads = _audio_headers(frames)
    assert len(heads) == 1 and heads[0]["kind"] == "canned" and heads[0]["text"] in voice_spacer._section("en")["repair"]
    assert frames[0] == {"transcript": ""} and frames[-1]["reply"] == heads[0]["text"]
    # the kiosk reads the turn from push events only: the repair shows its question and completes like any answered turn
    assert [e for e, _d in rec.events] == ["voice:transcript", "voice:responding", "voice:done"], rec.events
    assert rec.events[1][1] == {"panel_id": "hall-panel", "text": heads[0]["text"]}
    frames = _post(_app(monkeypatch, seen, text=""), empty_repair_ok=True)
    assert _audio_headers(frames) == [], "a second empty inside the cooldown chimes as today"


@pytest.mark.parametrize("flag, offered", [("0", True), ("1", False)])
def test_no_repair_without_the_flag_or_the_panels_offer(monkeypatch, flag, offered):
    import routers.voice_tts as vt
    monkeypatch.setenv("ZOE_STT_EMPTY_REPAIR", flag)
    monkeypatch.setattr(vt, "_EMPTY_REPAIR_LAST", {})
    _bank_hit(monkeypatch)
    seen: list = []
    frames = _post(_app(monkeypatch, seen, text=""), **({"empty_repair_ok": True} if offered else {}))
    assert frames == [{"transcript": "", "done": True, "reply": ""}]


def test_the_heard_save_wait_counts_gaps_between_chunks(monkeypatch):
    import routers.voice_tts as vt
    # a one-second cached acknowledgement at t=0, then a three-second answer at t=6: playback ends at 9, not 4
    end = vt._advance_play_end(None, 0.0, 1.0)
    assert end == 1.0
    assert vt._advance_play_end(end, 6.0, 3.0) == 9.0
    assert vt._advance_play_end(9.0, 7.0, 2.0) == 11.0, "a chunk sent while audio is still queued plays after it"
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    wait = vt._heard_save_wait_s({"utt_id": UTT}, time.monotonic() + 3.0, abnormal=False)
    assert 3.1 < wait <= 3.3, wait
    monkeypatch.delenv("ZOE_VOICE_SAVE_HEARD", raising=False)
    assert vt._heard_save_wait_s({"utt_id": UTT}, time.monotonic() + 3.0, abnormal=False) is None


@pytest.mark.parametrize("asked", [True, False])
def test_turn_stream_forwards_the_previous_question_marker(monkeypatch, asked):
    import routers.voice_tts as vt
    got: list = []
    real = vt._hearing_note_kwargs

    def spy(text, payload, caller):
        got.append(dict(payload or {}))
        return real(text, payload, caller)
    monkeypatch.setattr(vt, "_hearing_note_kwargs", spy)
    seen: list = []
    extra = {"window": "followup", **({"prev_reply_question": True} if asked else {})}
    _post(_app(monkeypatch, seen, text="what do you think about tea"), **extra)
    assert got, "the turn reached the brain dispatch"
    assert got[-1].get("window") == "followup"
    assert got[-1].get("prev_reply_question") is (True if asked else None), got[-1]


# ── the hearing note on follow-ups ───────────────────────────────────────────────────────────────────────────────────────

def test_follow_up_hearing_note(monkeypatch):
    import routers.voice_tts as vt
    import unclear_turn
    import device_confirm
    monkeypatch.setattr(unclear_turn, "_READY", True)
    monkeypatch.setattr(device_confirm, "at_the_panel", lambda _c: True)
    monkeypatch.setattr(unclear_turn, "shape", lambda _t: True)
    caller = {"source": "device"}
    monkeypatch.delenv("ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP", raising=False)
    assert vt._hearing_note_kwargs("gribble womble", {"window": "followup"}, caller) == {}
    monkeypatch.setenv("ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP", "1")
    assert vt._hearing_note_kwargs("gribble womble", {"window": "followup"}, caller) == {"hearing_note": "followup"}
    assert vt._hearing_note_kwargs("gribble womble", {"window": "followup", "prev_reply_question": True}, caller) == {}
    assert vt._hearing_note_kwargs("gribble womble", {}, caller) == {"hearing_note": True}   # the wake note, unchanged
    assert unclear_turn.block("followup") == unclear_turn.BLOCK_FOLLOWUP
    monkeypatch.setenv("ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP", "0")
    assert unclear_turn.block("followup") == "" and unclear_turn.block(True) == unclear_turn.BLOCK


# ── the STT snap trial's counters ────────────────────────────────────────────────────────────────────────────────────────

def test_every_snap_decision_is_counted(monkeypatch, caplog):
    from voice_metrics import voice_stt_snap_count
    monkeypatch.setenv("ZOE_STT_SNAP", "shadow")

    def total():
        return sum(s.value for m in voice_stt_snap_count.collect() for s in m.samples if s.name.endswith("_total"))
    before = total()
    seen: list = []
    with caplog.at_level("DEBUG"):
        _post(_app(monkeypatch, seen, text="turn of the kitchen light"))
    assert total() == before + 1
    assert "STT_SNAP_DECIDE" not in caplog.text, "the count is in memory; no per-decision log write on the turn path"


# ── B1.1: a speculative turn leaves no trace on the screen until it is committed ────────────────────────────────────────

@pytest.mark.parametrize("action", ["cancel", "commit"])
def test_speculative_screen_output_waits_for_the_verdict(monkeypatch, action):
    import voice_speculation as vs
    monkeypatch.setenv("ZOE_SPECULATIVE_TURN", "1")
    rec = _Recorder()
    turn_id = "spec0123456789ab"

    def hook():
        loop = asyncio.get_running_loop()
        loop.call_later(0.5 if action == "cancel" else 1.0, lambda: vs.get_gate(turn_id) and vs.get_gate(turn_id).resolve(action))
    seen: list = []
    app = _app(monkeypatch, seen, recorder=rec, text="what do you think about tea",
               brain_lines=("A speculative answer.",), stt_hook=hook)
    _post(app, speculative=True, turn_id=turn_id)
    assert [x for x in seen if isinstance(x, dict)], "a chat prefix runs its brain before the verdict"
    events = [e for e, _d in rec.events]
    shown = [d for e, d in rec.events if e == "voice:responding" and d.get("text") == "A speculative answer."]
    cards = [d for e, d in rec.events if e == "ui_action"]
    if action == "cancel":
        assert "voice:transcript" not in events, events
        assert shown == [] and cards == [], rec.events
        assert "voice:done" in events, "the screen is still told the turn ended"
    else:
        assert "voice:transcript" in events and cards, rec.events
        # the per-sentence text generated before the verdict is released on commit, ahead of the answer card
        assert shown, "responding events held before the verdict are replayed on commit"
        assert events.index("voice:responding") < events.index("ui_action"), events


def _wav_of(seconds):
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(1000)
        w.writeframes(b"\x00\x00" * int(1000 * seconds))
    return buf.getvalue()


@pytest.mark.parametrize("greeting", [False, True])
def test_the_heard_save_wait_counts_the_greeting_audio(monkeypatch, greeting):
    """ZOE_VOICE_SAVE_HEARD: the greeting clip the outer stream plays ahead of the answer extends the estimated playback end."""
    import routers.voice_tts as vt
    import voice_greeting
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    monkeypatch.setattr(voice_greeting, "greeting_prefix", lambda _panel: "Good morning" if greeting else "")
    waits: list = []

    async def spy(**kw):
        waits.append(kw["wait_s"])
    monkeypatch.setattr(vt, "_save_heard_reply", spy)
    seen: list = []
    app = _saving_app(monkeypatch, seen, brain_lines=("First part.",))

    async def tts(_text, *_a, **_k):
        return _wav_of(2.0)
    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    _post(app, utt_id=UTT)
    assert len(waits) == 1, waits
    # the answer clip alone is 2 s (+0.3); with the 2 s greeting queued ahead of it the panel is busy about 4 s
    assert (waits[0] > 3.5) if greeting else (2.0 < waits[0] < 2.6), waits


# ── review round fixes: deferred heard-save vs a member erase; no blocking disk I/O on the event loop ─────────────────────────

def _heard_save_harness(monkeypatch):
    import routers.voice_tts as vt
    seen: list = []

    async def save(_sid, _user_text, reply, _uid, **_kw):
        seen.append(("save", reply))

    def passes(_text, reply, *_a, **_k):
        async def _noop():
            seen.append(("passes", reply))
        return _noop()
    monkeypatch.setattr(vt, "_schedule_voice_chat_save", save)
    monkeypatch.setattr(vt, "_run_voice_memory_passes", passes)
    monkeypatch.setattr(vt, "_spawn_bg", lambda coro: asyncio.ensure_future(coro))
    return vt, seen


def _run_heard_save(vt, *, erase_during_wait):
    import user_erase_gate as gate

    async def go():
        snap = gate.generation("erase-test-member")
        task = asyncio.ensure_future(vt._save_heard_reply(
            panel_id="hall-panel", utt_id=UTT, wait_s=2.0, parts=["Kept."], chunk_part={1: 0}, text="hi",
            session_id="s1", user_id="erase-test-member", speaker_verified=True, interrupted=False, erase_gen=snap))
        await asyncio.sleep(0.05)                        # the save is waiting for the played report
        if erase_during_wait:
            with gate.erase_span("erase-test-member"):   # the member is deleted while it waits
                pass
        mailbox.played_reports.deliver("hall-panel", UTT, frozenset({1}))
        await task
        await asyncio.sleep(0.05)
    asyncio.run(go())


def test_a_member_erased_while_the_heard_save_waits_gets_no_deferred_write(monkeypatch):
    vt, seen = _heard_save_harness(monkeypatch)
    _run_heard_save(vt, erase_during_wait=True)
    assert seen == [], f"a deleted member's reply must not be written after the erase: {seen}"


def test_a_member_not_erased_still_gets_the_heard_save(monkeypatch):
    vt, seen = _heard_save_harness(monkeypatch)
    _run_heard_save(vt, erase_during_wait=False)
    assert ("save", "Kept.") in seen and ("passes", "Kept.") in seen, seen


def test_a_long_queued_reply_waits_for_its_whole_playback(monkeypatch):
    import routers.voice_tts as vt
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    wait = vt._heard_save_wait_s({"utt_id": UTT}, time.monotonic() + 45.0, abnormal=False)
    assert 45.0 < wait <= 45.3, f"a fixed cap would save the whole reply while 15 s of it is still queued: {wait}"


def _heard_save_past_the_cap(monkeypatch, *, barge_at):
    """A reply whose queued audio outlasts one mailbox wait (the slice) and the mailbox slot's TTL: what is stored, and when."""
    vt, seen = _heard_save_harness(monkeypatch)
    monkeypatch.setattr(vt, "_HEARD_WAIT_SLICE_S", 0.1, raising=False)
    monkeypatch.setattr(mailbox, "_TTL_S", 0.2)
    snapshots: dict = {}

    async def go():
        task = asyncio.ensure_future(vt._save_heard_reply(
            panel_id="hall-panel", utt_id=UTT, wait_s=0.6, parts=["Short.", "Rest."], chunk_part={0: 0, 1: 1}, text="hi",
            session_id="s1", user_id="cap-test-member", speaker_verified=True, interrupted=False))
        await asyncio.sleep(0.3)                          # past the slice and the slot TTL, audio still queued
        snapshots["after_cap"] = list(seen)
        if barge_at is not None:
            mailbox.played_reports.deliver("hall-panel", UTT, frozenset(barge_at))
        await task
        await asyncio.sleep(0.05)
    asyncio.run(go())
    return seen, snapshots["after_cap"]


def test_past_the_cap_with_audio_queued_nothing_unheard_is_stored_and_the_full_reply_lands_at_the_end(monkeypatch):
    seen, after_cap = _heard_save_past_the_cap(monkeypatch, barge_at=None)
    assert after_cap == [], f"nothing unheard may be stored while audio is still queued: {after_cap}"
    assert ("save", "Short. Rest.") in seen and ("passes", "Short. Rest.") in seen, seen


def test_a_barge_after_the_cap_still_keeps_only_the_played_part(monkeypatch):
    seen, after_cap = _heard_save_past_the_cap(monkeypatch, barge_at={0})
    assert after_cap == [], after_cap
    saves = [x[1] for x in seen if x[0] == "save"]
    assert saves == ["Short."], f"a late barge must still shorten what is stored: {seen}"


def test_ack_bank_turn_path_does_no_blocking_disk_io(monkeypatch):
    """get() (a disk hit), render() (write) and warm() (read + prune) touch the filesystem only off the event-loop thread."""
    import voice_settings

    async def resolve(_o=None):
        return "af_one"
    monkeypatch.setattr(voice_settings, "resolve_tts_voice", resolve)
    loop_thread = {}
    off_loop: list = []
    for name in ("_read_disk", "_write_disk", "_prune"):
        real = getattr(voice_ack_bank, name)

        def wrap(*a, _real=real, _name=name, **k):
            off_loop.append((_name, threading.get_ident() != loop_thread["id"]))
            return _real(*a, **k)
        monkeypatch.setattr(voice_ack_bank, name, wrap)

    async def go():
        loop_thread["id"] = threading.get_ident()
        await voice_ack_bank.render("Sorry?", voice="af_one", synth=_fake_synth([]))
        voice_ack_bank.reset()
        assert await voice_ack_bank.get("Sorry?") == b"RIFFaf_one:Sorry?"       # a memory miss -> disk hit
        voice_ack_bank.reset()
        await voice_ack_bank.warm(synth=_fake_synth([]), pace_s=0)
    asyncio.run(go())
    names = {n for n, _ in off_loop}
    assert {"_read_disk", "_write_disk", "_prune"} <= names, off_loop
    assert all(ok for _n, ok in off_loop), f"disk work ran on the event-loop thread: {off_loop}"


# ── round 3 (security): who may post a late claim / played report, and what counts as a claim ─────────────────────────────────

def _claim_client(monkeypatch, caller):
    import routers.voice_tts as vt
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    monkeypatch.setenv("ZOE_VOICE_SAVE_HEARD", "1")
    app = base._app(monkeypatch, [], claim_ok=True, filler=False)
    app.dependency_overrides[vt._require_voice_auth] = lambda: caller
    return TestClient(app)


_MEMBER_SESSION = {"source": "session", "user_id": "some-member", "role": "member"}
_DEVICE = {"source": "device", "panel_id": "hall-panel", "user_id": "voice-daemon"}
_GOOD = {"utt_id": UTT, "voice_user_id": MEMBER, "voice_score": 0.9, "panel_id": "hall-panel"}


def test_a_member_session_cannot_post_a_late_claim_or_played_report_for_any_panel(monkeypatch):
    with _claim_client(monkeypatch, _MEMBER_SESSION) as c:
        assert c.post("/api/voice/turn_stream/speaker", json=_GOOD).status_code == 403
        assert c.post("/api/voice/turn_stream/played", json={"utt_id": UTT, "panel_id": "hall-panel",
                                                             "played_chunks": [1]}).status_code == 403
    assert asyncio.run(mailbox.speaker_claims.wait_for("hall-panel", UTT, 0.05)) is None, "a refused claim reached the turn"
    assert asyncio.run(mailbox.played_reports.wait_for("hall-panel", UTT, 0.05)) is None


def test_the_panels_device_credential_posts_for_its_own_panel_only(monkeypatch):
    with _claim_client(monkeypatch, _DEVICE) as c:
        # naming another panel does not redirect it: the claim lands under the token's own panel
        assert c.post("/api/voice/turn_stream/speaker", json={**_GOOD, "panel_id": "other-panel"}).json() == {"ok": True}
    assert asyncio.run(mailbox.speaker_claims.wait_for("other-panel", UTT, 0.05)) is None
    got = asyncio.run(mailbox.speaker_claims.wait_for("hall-panel", UTT, 0.05))
    assert got and got["voice_user_id"] == MEMBER


@pytest.mark.parametrize("body", [
    {"utt_id": UTT}, {"utt_id": UTT, "speaker": {}}, {"utt_id": UTT, "voice_user_id": MEMBER},
    {"utt_id": UTT, "voice_user_id": "", "voice_score": 0.9}, {"utt_id": UTT, "voice_user_id": MEMBER, "voice_score": True},
    {"utt_id": UTT, "speaker": "yes"},
    # a speaker block with no usable verdict: never a claim (it would fill the slot and defeat the unverified fallback)
    {"utt_id": UTT, "speaker": {"model_id": "resnet34"}}, {"utt_id": UTT, "speaker": {"verified": True}},
    {"utt_id": UTT, "speaker": {"member": MEMBER}}, {"utt_id": UTT, "speaker": {"member": MEMBER, "score": "high"}},
    {"utt_id": UTT, "speaker": {"member": "", "score": 0.9, "verified": True}}])
def test_an_empty_or_malformed_late_claim_is_rejected_and_never_satisfies_the_mailbox(monkeypatch, body):
    with _claim_client(monkeypatch, _DEVICE) as c:
        assert c.post("/api/voice/turn_stream/speaker", json=body).status_code == 400
    assert mailbox.deliver_claim("hall-panel", UTT, body) is False
    assert asyncio.run(mailbox.speaker_claims.wait_for("hall-panel", UTT, 0.05)) is None   # nothing arrived = unverified
    # ...and a real claim can still follow the rejected one (the slot was not burned)
    assert mailbox.deliver_claim("hall-panel", UTT, _GOOD) is True


@pytest.mark.parametrize("block", [{"verified": False, "model_id": "resnet34"},
                                   {"member": MEMBER, "score": 0.4, "model_id": "resnet34"}])
def test_a_late_claim_with_a_verdict_is_accepted(block):
    """Control for the rejections above: an explicit "nobody matched" or a scored member claim IS a claim."""
    assert mailbox.claim_fields({"utt_id": UTT, "speaker": block}) == {"speaker": block}
    assert mailbox.deliver_claim("hall-panel", UTT, {"utt_id": UTT, "speaker": block}) is True
    assert asyncio.run(mailbox.speaker_claims.wait_for("hall-panel", UTT, 0.05)) == {"speaker": block}


def test_a_late_claim_with_a_non_finite_score_is_no_claim():
    assert mailbox.claim_fields({"utt_id": UTT, "speaker": {"member": MEMBER, "score": float("nan")}}) == {}
    assert mailbox.deliver_claim("hall-panel", UTT, {"utt_id": UTT, "speaker": {"member": MEMBER, "score": float("inf")}}) is False


def test_a_turn_whose_only_late_claim_has_no_verdict_is_an_unverified_voice(monkeypatch):
    """A block naming only its model is not a claim: the slot stays empty and the turn is the unverified voice (fail closed),
    never a turn with no verdict that the window gate and the fresh-panel fallback let through as the member."""
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM_WAIT_S", "0.2")
    mailbox.deliver_claim("hall-panel", UTT, {"utt_id": UTT, "speaker": {"model_id": "resnet34"}})
    turns, _ = _window_run(monkeypatch, window="", extra={"speaker_pending": True, "utt_id": UTT})
    assert len(turns) == 1 and turns[0]["verdict"] is False and turns[0]["user_id"] != MEMBER, turns


def test_a_turn_whose_only_claim_is_empty_is_an_unverified_voice(monkeypatch):
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM_WAIT_S", "0.2")
    assert mailbox.deliver_claim("hall-panel", UTT, {"utt_id": UTT}) is False
    turns, _ = _window_run(monkeypatch, window="", extra={"speaker_pending": True, "utt_id": UTT})
    assert len(turns) == 1 and turns[0]["verdict"] is False and turns[0]["user_id"] != MEMBER, turns


def test_apply_claim_never_puts_a_late_marker_in_the_payload():
    """The late path is told to voice_command through ``_SPEAKER_LATE_TURN`` (a context variable), never a payload key."""
    for fields in (None, {"speaker": {"verified": False}}):
        out = mailbox.apply_claim({"speaker_pending": True}, fields)
        assert "speaker_pending" not in out and "speaker_late" not in out and "_speaker_late" not in out, out


def _spy_command(monkeypatch):
    """Every payload ``voice_turn_stream`` hands to ``voice_command`` (the real one still runs), with the late-turn context
    variable as the command's task sees it under ``"<late>"``."""
    import routers.voice_tts as vt

    got: list = []
    real = vt.voice_command

    async def spy(payload, *a, **k):
        got.append({**payload, "<late>": vt._SPEAKER_LATE_TURN.get()})
        return await real(payload, *a, **k)
    monkeypatch.setattr(vt, "voice_command", spy)
    return got


def test_turn_stream_hands_a_late_unverified_verdict_to_voice_command(monkeypatch):
    """End to end through the real ``voice_turn_stream``: the late claim never comes, so the command it invokes gets the
    unverified block AND runs with ``_SPEAKER_LATE_TURN`` set (what makes voice_command refuse the fresh-PIN borrow), and the
    variable does not outlive the turn: a second, ordinary turn after it runs with it unset."""
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", "1")
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM_WAIT_S", "0.2")
    got = _spy_command(monkeypatch)
    _window_run(monkeypatch, window="", extra={"speaker_pending": True, "utt_id": UTT})
    assert got and got[0]["<late>"] is True and got[0]["speaker"]["verified"] is False, got
    assert "_speaker_late" not in got[0] and "speaker_late" not in got[0], got
    assert vt._SPEAKER_LATE_TURN.get() is False
    _window_run(monkeypatch, window="", speaker=_resnet_block(0.55), extra={"utt_id": UTT + "-2"})
    assert len(got) == 2 and got[1]["<late>"] is False, got


@pytest.mark.parametrize("flag", ["1", "0"])
def test_turn_stream_without_a_late_claim_never_marks_the_command_late(monkeypatch, flag):
    """No ``speaker_pending`` (flag on), or the flag off (a pending key is then ignored): the turn is never marked late,
    and a client's own ``speaker_late`` / ``_speaker_late`` keys are not handed on."""
    monkeypatch.setenv("ZOE_SPEAKER_LATE_CLAIM", flag)
    got = _spy_command(monkeypatch)
    extra = {"utt_id": UTT} if flag == "1" else {"speaker_pending": True, "utt_id": UTT}
    _window_run(monkeypatch, window="", speaker=_resnet_block(0.55), extra={**extra, "speaker_late": True, "_speaker_late": True})
    assert got and got[0]["<late>"] is False and "_speaker_late" not in got[0] and "speaker_late" not in got[0], got
