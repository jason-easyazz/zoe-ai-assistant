"""Voice timing instrument gaps (2026-11-29): the per-turn fields that let a turn be timed end to end from the logs.

Pins (``voice_turn_timing`` + ``routers.voice_tts._log_voice_timing`` + the sidecar join hash):
  * a real streamed turn's ``VOICE TIMING`` line ends with ``traffic_class= sid= first_audio_ms= first_tts_ms= slot=
    slot_wait_ms= dispatch_epoch_ms=`` with sane types (ints, a 10-hex hash, an allowlisted class);
  * ``sid`` is the same 10-hex sha256 the brain sidecar logs (cross-language constant, also pinned in
    ``labs/flue-zoe-brain-2x/test/early_text.test.ts``);
  * the slot snapshot names what held the brain slot at dispatch and how long a warm kept it;
  * a turn that ends before the brain (empty transcript, utterance gate) logs one ``VOICE_EXIT_TIMING`` line and NO
    ``VOICE TIMING`` line (tooling counts VOICE TIMING lines as brain turns);
  * a marker word planted in the utterance (and in the reply) is absent from every new log line.

Negative controls run for real (each broke the named test, then was restored):
  * ``voice_timing_suffix`` rendering ``sid={session_id}`` instead of the hash -> the suffix-shape and stream tests fail;
  * the stream path's ``first_audio_s`` passed as ``None`` -> ``test_stream_turn_line_carries_the_new_fields`` fails;
  * ``slot_fields`` returning ``(cls, 0)`` before computing the overlap -> ``test_slot_wait_*`` fail;
  * the ``log_exit_timing`` call removed from the utterance-gate exit -> ``test_gated_exit_logs_one_exit_line`` fails;
  * ``log_exit_timing`` writing ``exit_kind`` unfiltered -> ``test_exit_line_never_carries_free_text`` fails.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import sys
import types
import wave

import pytest

import brain_slot_guard
import skybridge_service
import voice_presence
import voice_turn_timing as vtt
import zoe_flue_client
import routers.voice_tts as vt

pytestmark = pytest.mark.ci_safe

MARKER = "zebrafinch"
NEW_FIELDS = re.compile(
    r" traffic_class=(household|harness|probe|ci|-) sid=([0-9a-f]{10}|-) first_audio_ms=(-?\d+) first_tts_ms=(-?\d+)"
    r" slot=(wake_warm|keeper_warm|warm_prep|late_warm|bg|turn|idle|-) slot_wait_ms=(-?\d+) dispatch_epoch_ms=(-?\d+)$"
)


@pytest.fixture(autouse=True)
def _clean_slot_state(monkeypatch):
    brain_slot_guard.reset()
    monkeypatch.setattr(zoe_flue_client, "_kv_warm_inflight", False)
    monkeypatch.setattr(zoe_flue_client, "_kv_warm_clock", {"started": 0.0, "acquired": 0.0, "ended": 0.0, "keeper": False})
    yield
    brain_slot_guard.reset()


def _lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


# ── the join hash ───────────────────────────────────────────────────────────────────────────────────────


def test_sidecar_session_hash_matches_the_sidecar_constant():
    zoe_flue_client._ADDRESSED_SID_HASH.clear()
    assert zoe_flue_client.sidecar_session_hash("voice-panel-demo-1") == "-"  # never addressed: nothing to join on
    for sid in ("voice-panel-demo-1", "sess-1", ""):
        zoe_flue_client._endpoint(sid)
    assert zoe_flue_client.sidecar_session_hash("voice-panel-demo-1") == "d4236932f5"
    assert zoe_flue_client.sidecar_session_hash("sess-1") == "abe633f3a4"
    assert zoe_flue_client.sidecar_session_hash("") == zoe_flue_client.sidecar_session_hash("default") != "-"


def test_the_log_hash_is_the_session_that_was_addressed_and_reads_nothing(monkeypatch):
    """The hash is noted when the request is built. Reading it later never looks the session up again (that lookup
    reads the forget epoch from disk, on the voice loop), and a forget that rotates the session after the request was
    built does not change which session the line names."""
    zoe_flue_client._ADDRESSED_SID_HASH.clear()
    monkeypatch.setattr(zoe_flue_client, "_sidecar_sid", lambda s: "addressed-one")
    zoe_flue_client._endpoint("sess-9")
    addressed = zoe_flue_client._short_hash("addressed-one")

    def _must_not_run(s):
        raise AssertionError("sidecar_session_hash looked the session up again")
    monkeypatch.setattr(zoe_flue_client, "_sidecar_sid", _must_not_run)
    assert zoe_flue_client.sidecar_session_hash("sess-9") == addressed


def test_the_addressed_hash_table_is_bounded():
    zoe_flue_client._ADDRESSED_SID_HASH.clear()
    for i in range(zoe_flue_client._ADDRESSED_SID_MAX + 40):
        zoe_flue_client._note_addressed(f"s{i}", f"s{i}")
    assert len(zoe_flue_client._ADDRESSED_SID_HASH) == zoe_flue_client._ADDRESSED_SID_MAX
    assert zoe_flue_client.sidecar_session_hash("s0") == "-"


# ── the slot snapshot ───────────────────────────────────────────────────────────────────────────────────


def test_slot_snapshot_classes():
    assert vtt.slot_snapshot()["cls"] == "idle"
    brain_slot_guard.turn_started()
    assert vtt.slot_snapshot()["cls"] == "turn"
    brain_slot_guard.turn_finished()
    brain_slot_guard._holders.add(object())
    assert vtt.slot_snapshot()["cls"] == "bg"
    brain_slot_guard._holders.clear()
    zoe_flue_client._kv_warm_inflight = True
    zoe_flue_client._kv_warm_clock.update(started=1.0, acquired=0.0)
    assert vtt.slot_snapshot()["cls"] == "warm_prep"
    zoe_flue_client._kv_warm_clock.update(acquired=1.5)
    assert vtt.slot_snapshot()["cls"] == "wake_warm"
    zoe_flue_client._kv_warm_clock.update(keeper=True)
    assert vtt.slot_snapshot()["cls"] == "keeper_warm"


def test_slot_wait_is_the_warm_hold_after_dispatch_bounded_by_first_token():
    zoe_flue_client._kv_warm_clock.update(started=100.0, acquired=100.2, ended=0.0, keeper=False)
    zoe_flue_client._kv_warm_inflight = True
    snap = {"cls": "wake_warm", "t": 101.0, "epoch": 1.0, "warm_started": 100.0}
    zoe_flue_client._kv_warm_clock["ended"] = 101.75          # the warm let go 750 ms after dispatch
    assert vtt.slot_fields(snap, until=103.0) == ("wake_warm", 750)
    assert vtt.slot_fields(snap, until=101.5) == ("wake_warm", 500)   # never past the first token
    # the record moved on to a later warm: not known any more
    zoe_flue_client._kv_warm_clock.update(started=200.0)
    assert vtt.slot_fields(snap, until=103.0) == ("wake_warm", -1)


def test_slot_wait_late_warm_and_idle_and_unknowable():
    snap = {"cls": "idle", "t": 10.0, "epoch": 1.0, "warm_started": 0.0}
    assert vtt.slot_fields(snap, until=12.0) == ("idle", 0)
    zoe_flue_client._kv_warm_clock.update(started=10.1, acquired=10.2, ended=11.0)   # took the slot after dispatch
    assert vtt.slot_fields(snap, until=12.0) == ("late_warm", 800)
    assert vtt.slot_fields(snap, until=10.15) == ("idle", 0), "a warm that took the slot after the first token is not a wait"
    assert vtt.slot_fields({"cls": "bg", "t": 1.0}, until=2.0) == ("bg", -1)
    assert vtt.slot_fields({"cls": "turn", "t": 1.0}, until=2.0) == ("turn", -1)
    assert vtt.slot_fields(None) == ("-", -1)


# ── the VOICE TIMING line ───────────────────────────────────────────────────────────────────────────────


def test_suffix_shape_and_old_line_unchanged_without_it(caplog):
    zoe_flue_client._endpoint("voice-panel-demo-1")     # the turn addressed the sidecar: that is where the sid comes from
    snap = vtt.slot_snapshot()
    suffix = vtt.voice_timing_suffix(session_id="voice-panel-demo-1", snap=snap, first_audio_s=1.2346,
                                     first_tts_s=0.25, first_token_at=None)
    m = NEW_FIELDS.search(suffix)
    assert m, suffix
    assert m.group(2) == "d4236932f5" and int(m.group(3)) == 1235 and int(m.group(4)) == 250
    assert m.group(5) == "idle" and int(m.group(6)) == 0 and int(m.group(7)) > 1_600_000_000_000
    with caplog.at_level(logging.INFO, logger=vt.logger.name):
        vt._log_voice_timing(turn="t", session_id="s", path="stream", pre_brain_s=0.1, ctx_timings={},
                             brain_ttft_s=0.2, llm_first_token_s=0.3, packet_state="skipped")
        vt._log_voice_timing(turn="t", session_id="s", path="stream", pre_brain_s=0.1, ctx_timings={},
                             brain_ttft_s=0.2, llm_first_token_s=0.3, packet_state="skipped", suffix=suffix)
    old, new = _lines(caplog, "VOICE TIMING")
    assert old.endswith("packet=skipped"), "no suffix = the line exactly as before"
    assert new.startswith(old + " traffic_class=")


class _Broadcaster:
    def __init__(self):
        self.events = []

    async def broadcast(self, channel, event, payload):
        self.events.append((channel, event, payload))


def _wire_stream(monkeypatch, agent):
    async def none(*_a, **_k):
        return None

    async def panel_user(*_a, **_k):
        return "panel-user"

    async def history(*_a, **_k):
        return []

    async def tts(*_a, **_k):
        await asyncio.sleep(0.02)
        return b"RIFF-wav"

    monkeypatch.setattr(voice_presence, "_AUDIO_CACHE", {})
    monkeypatch.setattr(vt, "_resolve_recent_panel_session_user", panel_user)
    monkeypatch.setattr(vt, "_load_voice_history", history)
    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", tts)
    monkeypatch.setattr(vt, "_VOICE_SESSIONS", {})
    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_Broadcaster()))
    monkeypatch.setitem(sys.modules, "skybridge_service", types.SimpleNamespace(resolve_skybridge_request=none))
    monkeypatch.setattr(skybridge_service, "resolve_skybridge_request", none)
    monkeypatch.setenv("ZOE_USE_CORE_BRAIN", "false")
    monkeypatch.setenv("ZOE_BRAIN_BACKEND", "core")
    monkeypatch.delenv("ZOE_PROCESSING_ACK_PHRASE", raising=False)
    monkeypatch.setitem(sys.modules, "zoe_agent", types.SimpleNamespace(run_zoe_agent_streaming=agent))


@pytest.mark.asyncio
async def test_stream_turn_line_carries_the_new_fields(monkeypatch, caplog):
    async def agent(*_a, **_k):
        await asyncio.sleep(0.01)
        yield f"The {MARKER} is a small bird. "
        yield "It sings."

    _wire_stream(monkeypatch, agent)
    panel = "panel-timing"
    with caplog.at_level(logging.INFO):
        resp = await vt.voice_command(
            {"text": f"could you think about the {MARKER} for me", "panel_id": panel, "session_id": "s-timing"},
            caller={"user_id": "guest", "panel_id": panel}, stream=True, db=object(),
        )
        _ = [c async for c in resp.body_iterator]
    (line,) = _lines(caplog, "VOICE TIMING")
    m = NEW_FIELDS.search(line)
    assert m, line
    pre_brain = int(re.search(r"pre_brain_ms=(\d+)", line).group(1))
    first_audio, first_tts = int(m.group(3)), int(m.group(4))
    assert first_tts >= 15, "the first sentence's synthesis (the fake sleeps 20 ms)"
    assert first_audio >= pre_brain + first_tts, "first audio counts from voice_command start and includes the synthesis"
    assert m.group(5) == "idle" and int(m.group(7)) > 1_600_000_000_000
    for rec in caplog.records:
        msg = rec.getMessage()
        if msg.startswith(("VOICE TIMING", "VOICE_EXIT_TIMING")):
            assert MARKER not in msg.lower(), msg


# ── early exits ─────────────────────────────────────────────────────────────────────────────────────────


def _wav(seconds=0.2, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00" * int(seconds * rate * 2))
    return buf.getvalue()


def _turn_stream(monkeypatch, transcript, **extra):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import push

    for k in ("ZOE_SPECULATIVE_TURN", "ZOE_VOICE_FILLER_ENABLED", "ZOE_CONVERSATION_OPENER_ENABLED", "ZOE_MISHEAR_CLARIFY"):
        monkeypatch.delenv(k, raising=False)

    async def _fake_stt(_path, **_kw):
        return transcript
    monkeypatch.setattr(vt, "_transcribe_audio", _fake_stt)

    async def _brain(*_a, **_k):
        raise AssertionError("the brain must not run on an early exit")
    monkeypatch.setattr(vt, "voice_command", _brain)

    async def _broadcast(*_a, **_k):
        return 1
    monkeypatch.setattr(push.broadcaster, "broadcast", _broadcast)
    app = FastAPI()
    app.include_router(vt.router)
    app.dependency_overrides[vt._require_voice_auth] = lambda: {
        "source": "device", "panel_id": "test-panel", "user_id": "voice-daemon"}
    from database import get_db as _real_get_db
    app.dependency_overrides[_real_get_db] = lambda: None
    payload = {"audio_base64": base64.b64encode(_wav()).decode(), "panel_id": "test-panel", **extra}
    with TestClient(app) as client:
        r = client.post("/api/voice/turn_stream", json=payload)
        assert r.status_code == 200
        return [json.loads(x) for x in r.iter_lines() if x.strip().startswith("{")]


def test_gated_exit_logs_one_exit_line(monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        frames = _turn_stream(monkeypatch, f"turn on the {MARKER} and", can_continue=True)
    assert frames[-1].get("incomplete") is True
    (line,) = _lines(caplog, "VOICE_EXIT_TIMING")
    assert re.fullmatch(r"VOICE_EXIT_TIMING exit=incomplete path=turn_stream traffic_class=\S+ "
                        r"upload_ms=\d+ stt_ms=\d+ gate_ms=\d+ total_ms=\d+", line), line
    assert not _lines(caplog, "VOICE TIMING"), "an early exit is not a brain turn"
    assert MARKER not in line


def test_empty_transcript_logs_one_exit_line(monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        _turn_stream(monkeypatch, "")
    (line,) = _lines(caplog, "VOICE_EXIT_TIMING")
    assert re.fullmatch(r"VOICE_EXIT_TIMING exit=empty_transcript path=turn_stream traffic_class=\S+ "
                        r"upload_ms=\d+ stt_ms=\d+ total_ms=\d+", line), line


def test_exit_line_never_carries_free_text(caplog):
    with caplog.at_level(logging.INFO):
        vtt.log_exit_timing(f"say {MARKER}", path=MARKER, stages={"stt": 0.1, MARKER: 1.0}, total_s=0.2)
    (line,) = _lines(caplog, "VOICE_EXIT_TIMING")
    assert line == f"VOICE_EXIT_TIMING exit=other path=other traffic_class={vtt._traffic()} stt_ms=100 total_ms=200"
