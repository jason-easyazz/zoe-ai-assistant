"""The "talking to Zoe should feel like talking to a human" pack, panel side (`scripts/setup/zoe_voice_daemon.py`).

Every behaviour is flag-dark (default OFF) and pinned here torch-free, no mic, no network:

  * VAD_TAIL_AB      - the patient-tail A/B: arm A switches the adaptive tails off (the control), arm B keeps the
                           configured ZOE_VAD_CLEAN_TAIL_MS / ZOE_VAD_HESITATION_TAIL_MS; each streamed turn logs one
                           TAIL_AB row carrying the cut-off metric (speech within 1.5 s after the panel stopped listening);
  * SPEAKER_ID_ASYNC    - the speaker embedding no longer holds the turn POST: the turn says ``speaker_pending`` and
                           the claim follows on POST /api/voice/turn_stream/speaker;
  * VOICE_PLAYED_REPORT - after a barge-in the panel reports which reply chunks were fully PLAYED;
  * BARGE_SEED_HARD_STOP  - on the hard-stop barge path the interrupting words are kept as the next turn;
  * FOLLOW_UP_HANDOFF - the monitor's open mic stream is handed to the follow-up window (no re-open, no 150 ms
                           drain), so an answer that starts the moment Zoe stops keeps its first word;
  * ``empty_repair_ok``  - a wake turn whose recording closed on real speech tells the server it may answer an empty
                           transcript with a spoken "Sorry?" instead of the chime.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time as _real_time
import types
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

pytestmark = pytest.mark.ci_safe  # GitHub-CI opt-in: runs in validate.yml's `-m ci_safe` lane

DAEMON = Path(__file__).resolve().parents[2] / "scripts" / "setup" / "zoe_voice_daemon.py"
_ENV = ("VAD_TAIL_AB", "SPEAKER_ID_ASYNC", "VOICE_PLAYED_REPORT", "BARGE_SEED_HARD_STOP",
        "FOLLOW_UP_HANDOFF", "ZOE_VAD_CLEAN_TAIL_MS", "ZOE_VAD_HESITATION_TAIL_MS", "BARGE_DUCK_ENABLED",
        "FOLLOWUP_LOOKBACK_CHUNKS", "CHUNK_SIZE", "SAMPLE_RATE", "BARGE_GRACE_MS")

SPEECH, DEEP, DECAY = 0.9, 0.02, 0.2


def _load(name: str):
    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.paInt16 = 8
    fake_pyaudio.PyAudio = object
    fake_requests = types.ModuleType("requests")
    fake_requests.exceptions = types.SimpleNamespace(
        SSLError=type("SSLError", (Exception,), {}),
        HTTPError=type("HTTPError", (Exception,), {}),
        RequestException=type("RequestException", (Exception,), {}),
    )
    stubs = {"pyaudio": fake_pyaudio, "requests": fake_requests}
    saved = {n: sys.modules.get(n) for n in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(name, DAEMON)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for n, prev in saved.items():
            if prev is not None:
                sys.modules[n] = prev
            else:
                sys.modules.pop(n, None)


_PATH_ENV = ("ZOE_VOICE_LOG", "SPEAKER_ID_SHADOW_LOG", "WAKE_GATE_KEEP_DIR")   # the paths the daemon reads at import


@pytest.fixture(scope="module")
def daemon(tmp_path_factory):
    """The daemon imported with every path it reads at import (its persistent log, the speaker-shadow metrics, the false-wake
    keep dir, and HOME for ``~``) pointing into a temp dir, so nothing these tests do can touch a real panel's files."""
    root = tmp_path_factory.mktemp("daemon_paths")
    mp = pytest.MonkeyPatch()
    for var in _ENV:
        mp.delenv(var, raising=False)
    mp.setenv("HOME", str(root))
    mp.setenv("ZOE_VOICE_LOG", str(root / "voice.log"))
    mp.setenv("SPEAKER_ID_SHADOW_LOG", str(root / "speaker_shadow.jsonl"))
    mp.setenv("WAKE_GATE_KEEP_DIR", str(root / "false-wakes"))
    try:
        mod = _load("zoe_voice_daemon_human_feel_test")
        mod._TEST_ROOT = root
        yield mod
    finally:
        mp.undo()


def test_every_path_the_daemon_reads_at_import_is_inside_the_temp_dir(daemon):
    root = str(daemon._TEST_ROOT)
    for value in (daemon._voice_log, daemon.SPEAKER_ID_SHADOW_LOG, daemon.WAKE_GATE_KEEP_DIR):
        assert str(value).startswith(root), value
    import logging

    mine = [h for h in logging.getLogger().handlers if getattr(h, "baseFilename", "") == str(daemon._TEST_ROOT / "voice.log")]
    assert mine, "the daemon's persistent log handler writes inside the temp dir"


def test_control_an_unset_environment_would_have_pointed_outside_the_temp_dir(daemon, tmp_path, monkeypatch):
    """Control: the daemon really does follow these env vars at import, so the assertion above is able to fail."""
    outside = tmp_path / "elsewhere.log"
    monkeypatch.setenv("ZOE_VOICE_LOG", str(outside))
    other = _load("zoe_voice_daemon_human_feel_control")
    try:
        assert other._voice_log == str(outside) and not str(other._voice_log).startswith(str(daemon._TEST_ROOT))
    finally:
        import logging

        for h in list(logging.getLogger().handlers):
            if getattr(h, "baseFilename", "") == str(outside):
                logging.getLogger().removeHandler(h)
                h.close()


def test_every_new_flag_defaults_off(daemon):
    assert daemon.VAD_TAIL_AB == "off"
    assert not (daemon.SPEAKER_ID_ASYNC or daemon.VOICE_PLAYED_REPORT or daemon.BARGE_SEED_HARD_STOP
                or daemon.FOLLOW_UP_HANDOFF)


# ── VAD_TAIL_AB ──────────────────────────────────────────────────────────

def _close_at(daemon, monkeypatch, probs, *, clean_ms=560, hes_ms=1200):
    monkeypatch.setattr(daemon, "VAD_ENDPOINT_ENABLED", True)
    monkeypatch.setattr(daemon, "_get_silero_vad", lambda: (object(), None))
    monkeypatch.setattr(daemon, "ZOE_VAD_TAIL_MS", 640)
    monkeypatch.setattr(daemon, "VAD_ENDPOINT_SILENCE_S", 0.8)
    monkeypatch.setattr(daemon, "ZOE_VAD_CLEAN_TAIL_MS", clean_ms)
    monkeypatch.setattr(daemon, "ZOE_VAD_HESITATION_TAIL_MS", hes_ms)
    seq = iter(probs)
    monkeypatch.setattr(daemon, "_vad_prob", lambda _m, _c: next(seq))
    ep = daemon._Endpointer()
    for n in range(1, len(probs) + 1):
        if ep.push(b"\x00\x00" * 1280, n):
            return n, ep.tail_rule, ep.ab_arm
    return None, ep.tail_rule, ep.ab_arm


CLEAN = [SPEECH] * 10 + [DECAY] + [DEEP] * 20             # a clean stop
HESITANT = [SPEECH] * 10 + [DEEP, DECAY] + [DECAY] * 40   # went deep, came back up


def test_ab_off_keeps_the_configured_tails(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "VAD_TAIL_AB", "off")
    assert _close_at(daemon, monkeypatch, CLEAN) == (10 + 7, "clean", "")
    assert _close_at(daemon, monkeypatch, HESITANT) == (10 + 15, "hesitation", "")


@pytest.mark.parametrize("arm, clean, hesitant", [
    ("A", (10 + 9, "deep"), (10 + 10, "quiet")),          # the control: today's 640 / 800
    ("B", (10 + 7, "clean"), (10 + 15, "hesitation")),    # the patient tail as configured (560 / 1200)
])
def test_each_arm_closes_by_its_own_rules(daemon, monkeypatch, arm, clean, hesitant):
    monkeypatch.setattr(daemon, "VAD_TAIL_AB", "turn")
    monkeypatch.setattr(daemon, "_tail_ab_arm", lambda *a, **k: arm)
    assert _close_at(daemon, monkeypatch, CLEAN) == (*clean, arm)
    assert _close_at(daemon, monkeypatch, HESITANT) == (*hesitant, arm)


def test_day_mode_alternates_by_local_date_and_turn_mode_flips_a_coin(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "VAD_TAIL_AB", "day")
    noon = _real_time.mktime((2026, 12, 5, 12, 0, 0, 0, 0, -1))
    arms = [daemon._tail_ab_arm(noon + d * 86400) for d in range(4)]
    assert set(arms) == {"A", "B"} and arms[0] != arms[1] and arms[0] == arms[2]
    assert daemon._tail_ab_arm(noon) == daemon._tail_ab_arm(noon + 3600)   # one arm all day
    monkeypatch.setattr(daemon, "VAD_TAIL_AB", "turn")
    assert daemon._tail_ab_arm(rng=types.SimpleNamespace(random=lambda: 0.1)) == "B"
    assert daemon._tail_ab_arm(rng=types.SimpleNamespace(random=lambda: 0.9)) == "A"
    monkeypatch.setattr(daemon, "VAD_TAIL_AB", "off")
    assert daemon._tail_ab_arm() == ""


def test_the_tail_ab_row_carries_the_arm_and_the_cutoff_metric(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "_turn_close", dict(t=100.0, rule="hesitation", ms=1200, quiet_ms=1200,
                                                    fall="hesitating", ab="B", seq=1))
    fs = daemon._FirstSound(speculative=False, win="followup")
    fs.first_at = 101.5
    row = fs.ab_line((5, 1, 1500))
    assert row == ("TAIL_AB arm=B close=hesitation=1200ms quiet_ms=1200 fall=hesitating still_talking=1 "
                   "talk_chunks=5 obs_ms=1500 win=followup server_first_ms=1500")
    monkeypatch.setattr(daemon, "_turn_close", dict(t=100.0, rule="deep", ms=640, quiet_ms=720, fall="clean",
                                                    ab="", seq=2))
    assert daemon._FirstSound(speculative=False).ab_line((0, 0, 1500)) == ""   # A/B off: no row


def test_the_close_stamp_records_the_recordings_arm(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "_turn_close", {})
    ep = types.SimpleNamespace(tail_rule="clean", close_ms=560, _quiet=7, _hesitating=False, ab_arm="B")
    monkeypatch.setattr(daemon, "_media_at_close", lambda t: (None, -1))
    daemon._stamp_close(5.0, ep, "silence")
    assert daemon._turn_close["ab"] == "B"


# ── stream payload helpers ──────────────────────────────────────────────────

class _FakePA:
    def get_sample_size(self, fmt):  # noqa: ARG002
        return 2


class _FakeResp:
    def __init__(self, lines):
        self._lines = lines

    def raise_for_status(self):
        pass

    def iter_lines(self, decode_unicode=False):  # noqa: ARG002
        return iter(self._lines)

    def close(self):
        pass


def _stream(daemon, monkeypatch, lines=None, **kw):
    posted: list[dict] = []
    lines = lines or [json.dumps({"transcript": "", "done": True, "reply": ""}).encode()]
    http = types.SimpleNamespace(post=lambda url, json=None, **k: posted.append(json) or _FakeResp(lines))
    monkeypatch.setattr(daemon, "_zoe_http", lambda: http)
    monkeypatch.setattr(daemon, "_do_single_turn", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "play_follow_up_beep", lambda: None)
    daemon._do_single_turn_stream(_FakePA(), b"RIFFwav", **kw)
    assert len(posted) == 1
    return posted[0]


# ── SPEAKER_ID_ASYNC ────────────────────────────────────────────────────────

def _gate(daemon, monkeypatch, result, release: "threading.Event | None" = None):
    monkeypatch.setattr(daemon, "SPEAKER_ID_ENABLED", True)
    monkeypatch.setattr(daemon, "SPEAKER_ID_SHADOW", False)
    monkeypatch.setattr(daemon, "_start_secondary_only", lambda _w: None)

    def identify(_wav):
        if release is not None:
            assert release.wait(5)
        daemon._claim_ctx.source = "local"
        return result

    monkeypatch.setattr(daemon, "_identify_speaker_from_wav", identify)


def test_async_speaker_posts_the_turn_before_the_claim_and_sends_the_claim_after(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "SPEAKER_ID_ASYNC", True)
    release = threading.Event()
    _gate(daemon, monkeypatch, ("casey", 0.9123), release)
    late: list[tuple[str, dict]] = []
    monkeypatch.setattr(daemon, "_api_post", lambda path, body, **k: late.append((path, body)) or {"ok": True})
    p = _stream(daemon, monkeypatch, prompt_on_empty=False)
    # The turn went out WITHOUT waiting for the embedding.
    assert p["speaker_pending"] is True and p["utt_id"]
    assert "speaker" not in p and "voice_user_id" not in p
    assert late == []
    release.set()
    job = daemon._last_turn_flags["speaker_job"]
    assert job.wait(5) == ("casey", 0.9123)
    deadline = _real_time.monotonic() + 5
    while not late and _real_time.monotonic() < deadline:
        _real_time.sleep(0.01)
    path, body = late[0]
    assert path == "/api/voice/turn_stream/speaker" and body["utt_id"] == p["utt_id"]
    assert body["speaker"] == {"verified": None, "member": "casey", "score": 0.9123}
    assert (body["voice_user_id"], body["voice_score"]) == ("casey", 0.9123)


def test_a_claim_already_scored_rides_inline_and_nothing_is_posted_late(daemon, monkeypatch):
    _gate(daemon, monkeypatch, ("casey", 0.8))
    late: list = []
    monkeypatch.setattr(daemon, "_api_post", lambda path, body, **k: late.append(path) or {"ok": True})
    job = daemon._SpeakerJob(b"RIFFwav")
    job.wait(5)
    assert job.attach_or_defer("u1") == ("casey", 0.8) and late == []


def test_a_scorer_thread_that_cannot_start_falls_back_to_inline_scoring(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "SPEAKER_ID_ASYNC", True)
    _gate(daemon, monkeypatch, ("casey", 0.8))
    real_start = threading.Thread.start

    def _start(self):
        if self.name == "speaker-async":
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    p = _stream(daemon, monkeypatch, prompt_on_empty=False)     # must not raise out of the turn
    assert "speaker_pending" not in p and p["speaker"]["member"] == "casey"      # scored inline, claim rides the POST


def test_flag_off_scores_inline_before_the_post(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "SPEAKER_ID_ASYNC", False)
    _gate(daemon, monkeypatch, ("casey", 0.8))
    p = _stream(daemon, monkeypatch, prompt_on_empty=False)
    assert "speaker_pending" not in p and p["speaker"]["member"] == "casey"


# ── empty_repair_ok ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("rule, prompt, expected", [
    ("deep", True, True), ("quiet", True, True), ("hesitation", True, True),
    ("no_speech", True, False),     # a no-speech wake keeps the chime
    ("deep", False, False),         # a follow-up window never chimed and never says "Sorry?"
])
def test_empty_repair_is_offered_only_after_real_speech_on_a_chiming_turn(daemon, monkeypatch, rule, prompt, expected):
    monkeypatch.setattr(daemon, "SPEAKER_ID_ENABLED", False)
    monkeypatch.setattr(daemon, "_turn_close", dict(t=1.0, rule=rule, ms=640, quiet_ms=720, fall="clean", seq=9))
    p = _stream(daemon, monkeypatch, prompt_on_empty=prompt)
    assert bool(p.get("empty_repair_ok")) is expected


# ── VOICE_PLAYED_REPORT ──────────────────────────────────────────────────

def test_only_fully_played_chunks_are_reported(daemon, monkeypatch):
    ledger = daemon._PlayoutLedger()
    ledger.note(10.0, 1.0, 0)      # plays 10.0-11.0
    ledger.note(10.1, 2.0, 1)      # queued: plays 11.0-13.0
    ledger.note(10.2, 2.0, 2)      # queued: plays 13.0-15.0
    assert ledger.played_tags(12.0, 0.1) == [0]
    assert ledger.played_tags(13.2, 0.1) == [0, 1]
    monkeypatch.setattr(daemon, "_PLAYOUT", ledger)
    monkeypatch.setattr(daemon, "VOICE_PLAYED_REPORT", True)
    monkeypatch.setattr(daemon, "_barge_in_requested", threading.Event())
    sent: list = []
    monkeypatch.setattr(daemon, "_api_post", lambda path, body, **k: sent.append((path, body)) or {"ok": True})
    daemon._report_played("u1", True)
    assert sent == []                                   # no barge: the whole reply was heard, nothing to say
    daemon._barge_in_requested.set()
    daemon._note_barge_at(13.2)
    daemon._report_played("u1", True)
    deadline = _real_time.monotonic() + 5
    while not sent and _real_time.monotonic() < deadline:
        _real_time.sleep(0.01)
    path, body = sent[0]
    assert path == "/api/voice/turn_stream/played"
    assert body["utt_id"] == "u1" and body["played_chunks"] == [0, 1] and body["written_chunks"] == 3


@pytest.mark.parametrize("flag, expected_calls", [(False, 0), (True, 1)])   # True is the control: the harness does see a send
def test_played_report_off_sends_nothing(daemon, monkeypatch, flag, expected_calls):
    monkeypatch.setattr(daemon, "VOICE_PLAYED_REPORT", flag)
    ev = threading.Event()
    ev.set()
    monkeypatch.setattr(daemon, "_barge_in_requested", ev)
    calls: list = []
    monkeypatch.setattr(daemon, "_api_post", lambda *a, **k: calls.append(a) or {"ok": True})
    started: list = []
    real_start = threading.Thread.start

    def _recording_start(self):
        started.append(self)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _recording_start)
    daemon._report_played("u1", True)
    for t in started:          # the report goes out on a worker: wait for it, then count (a failure raised inside it would be lost)
        t.join(5)
    assert len(calls) == expected_calls
    assert len([t for t in started if t.name == "played-report"]) == expected_calls


def test_a_report_thread_that_cannot_start_is_skipped_not_raised(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "VOICE_PLAYED_REPORT", True)
    ev = threading.Event()
    ev.set()
    monkeypatch.setattr(daemon, "_barge_in_requested", ev)
    calls: list = []
    monkeypatch.setattr(daemon, "_api_post", lambda *a, **k: calls.append(a) or {"ok": True})
    real_start = threading.Thread.start

    def _start(self):
        if self.name == "played-report":
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    daemon._report_played("u1", True)        # best-effort: must not raise out of the turn
    assert calls == []


def test_the_stream_turn_tags_each_write_with_its_chunk_index(daemon, monkeypatch):
    fed: list = []
    monkeypatch.setattr(daemon, "_feed_pcm_chunk", lambda aplay, wav: fed.append(daemon._fs_local.chunk_tag) or aplay)
    monkeypatch.setattr(daemon, "SPEAKER_ID_ENABLED", False)
    import base64
    wav = base64.b64encode(b"RIFFxxxx")
    lines = [json.dumps({"transcript": "what time is it"}).encode(),
             json.dumps({"chunk": -1, "text": "Mm.", "provider": "ack-cache"}).encode(), wav,
             json.dumps({"chunk": 0, "text": "Hello.", "provider": "kokoro-sidecar"}).encode(), wav,
             json.dumps({"done": True, "reply": "Hello."}).encode()]
    _stream(daemon, monkeypatch, lines=lines, prompt_on_empty=False)
    assert fed == [-1, 0]


# ── barge monitor rig (BARGE_SEED_HARD_STOP, FOLLOW_UP_HANDOFF) ────────────

class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def monotonic(self) -> float:
        return self.t


class _Proc:
    pid = 4242

    def __init__(self):
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True


def _chunk(daemon, prob: float) -> bytes:
    return np.full(daemon.CHUNK_SIZE, int(round(prob * 10000)), dtype=np.int16).tobytes()


def _decode_prob(_model, arr) -> float:
    return float(arr[0]) / 10000.0


class _Mic:
    """Scripted mic: playback starts at read ``start_at`` and ends at ``end_at``; when the script runs out it asks the
    monitor to stop (``on_exhaust``) and keeps answering silence, like a healthy open stream."""

    def __init__(self, daemon, clock, live, *, start_at, end_at=None, on_exhaust=None):
        self.d, self.clock, self.live = daemon, clock, list(live)
        self.start_at, self.end_at, self.on_exhaust = start_at, end_at, on_exhaust
        self.i = 0
        self.proc = None
        self.closed = False

    def read(self, n, exception_on_overflow=False):
        self.clock.t += self.d._CHUNK_S
        if self.i >= len(self.live):
            if self.on_exhaust is not None:
                self.on_exhaust()
                return _chunk(self.d, 0.01)
            raise OSError("script exhausted")
        prob = self.live[self.i]
        if self.end_at is not None and self.i == self.end_at and self.proc is not None:
            self.proc.terminated = True
        if self.i == self.start_at:
            self.proc = _Proc()
            self.d._register_tts_process(self.proc)
        self.i += 1
        return _chunk(self.d, prob)

    def get_read_available(self):
        return 0

    def stop_stream(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture()
def rig(daemon, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(daemon, "time", types.SimpleNamespace(monotonic=clock.monotonic, time=_real_time.time,
                                                              sleep=lambda s: None))
    monkeypatch.setattr(daemon, "_vad_prob", _decode_prob)
    monkeypatch.setattr(daemon, "_get_silero_vad", lambda: (object(), None))
    monkeypatch.setattr(daemon, "_tts_process", None)
    monkeypatch.setattr(daemon, "_tts_started_at", None)
    monkeypatch.setattr(daemon, "_barge_in_requested", threading.Event())
    monkeypatch.setattr(daemon, "_shutdown", threading.Event())
    monkeypatch.setattr(daemon, "BARGE_IN_ENABLED", True)
    monkeypatch.setattr(daemon, "BARGE_DUCK_ENABLED", False)
    monkeypatch.setattr(daemon, "VAD_ENDPOINT_ENABLED", True)
    monkeypatch.setattr(daemon, "_mic_handoff", None)
    return clock


def _monitor(daemon, mic):
    pa = MagicMock()
    pa.get_sample_size.return_value = 2
    pa.open.return_value = mic
    return daemon._BargeMonitor(pa), pa


def _lead(daemon, n_play_s=1.0):
    return [0.01] * 5 + [0.01] * int(round(n_play_s / daemon._CHUNK_S))


@pytest.mark.parametrize("hard_seed", [True, False])
def test_a_hard_stop_keeps_the_interrupting_words_only_with_the_flag(daemon, rig, monkeypatch, hard_seed):
    monkeypatch.setattr(daemon, "BARGE_SEED_HARD_STOP", hard_seed)
    speech = [0.99] * 12
    mic = _Mic(daemon, rig, _lead(daemon) + speech + [0.01] * 30, start_at=4)
    mon, _pa = _monitor(daemon, mic)
    mon._run()
    assert daemon._barge_in_requested.is_set() and mic.proc.terminated   # the hard stop itself is unchanged
    seed = mon.take_seed()
    if not hard_seed:
        assert seed is None
        return
    probs = list(np.frombuffer(seed[44:], dtype=np.int16)[::daemon.CHUNK_SIZE] / 10000.0)
    assert probs.count(0.99) == len(speech), "every interrupting chunk is in the next turn"
    assert probs[0] == 0.01, "with the onset lookback in front of it"


def test_the_monitor_hands_its_open_stream_to_the_follow_up_when_the_reply_ends(daemon, rig, monkeypatch):
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", True)
    lead = _lead(daemon)
    holder: dict = {}
    # playback ends at read len(lead); the guard drops the first 150 ms after it; then the person answers at once
    live = lead + [0.01, 0.01, 0.97, 0.97]
    mic = _Mic(daemon, rig, live, start_at=4, end_at=len(lead), on_exhaust=lambda: holder["mon"]._stop.set())
    mon, _pa = _monitor(daemon, mic)
    holder["mon"] = mon
    mon._run()
    assert not mic.closed, "handed off, not closed"
    h = daemon._take_mic_handoff()
    assert h is not None and h.stream is mic
    ring = [float(np.frombuffer(c, dtype=np.int16)[0]) / 10000.0 for c in h.ring]
    assert 0.97 in ring


def test_no_hand_off_with_the_flag_off(daemon, rig, monkeypatch):
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", False)
    lead = _lead(daemon)
    holder: dict = {}
    mic = _Mic(daemon, rig, lead + [0.01] * 4, start_at=4, end_at=len(lead),
               on_exhaust=lambda: holder["mon"]._stop.set())
    mon, _pa = _monitor(daemon, mic)
    holder["mon"] = mon
    mon._run()
    assert mic.closed and daemon._take_mic_handoff() is None


class _ListenMic:
    def __init__(self, daemon, probs):
        self.d, self.probs, self.i, self.closed = daemon, list(probs), 0, False

    def read(self, n, exception_on_overflow=False):
        p = self.probs[self.i] if self.i < len(self.probs) else 0.01
        self.i += 1
        return _chunk(self.d, p)

    def get_read_available(self):
        return 0

    def stop_stream(self):
        pass

    def close(self):
        self.closed = True


def test_an_answer_already_under_way_at_hand_off_keeps_its_first_word(daemon, rig, monkeypatch):
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", True)
    beeps: list = []
    monkeypatch.setattr(daemon, "play_follow_up_beep", lambda: beeps.append(1))
    mic = _ListenMic(daemon, [0.9] * 6 + [0.01] * 20)
    first_word = [_chunk(daemon, 0.95), _chunk(daemon, 0.96)]
    daemon._stash_mic_handoff(daemon._MicHandoff(mic, first_word))
    pa = MagicMock()
    pa.get_sample_size.return_value = 2
    wav = daemon._follow_up_listen(pa, window_s=5.0, handoff_beep=True)
    assert wav is not None and pa.open.call_count == 0, "the open stream was reused"
    assert beeps == [], "no cue over someone who is already talking"
    probs = list(np.frombuffer(wav[44:], dtype=np.int16)[::daemon.CHUNK_SIZE] / 10000.0)
    assert probs[:2] == [0.95, 0.96], "the first word heard at hand-off opens the clip"
    assert mic.closed


def test_a_vad_error_scoring_the_hand_off_closes_the_stream_and_falls_back_to_a_normal_listen(daemon, rig, monkeypatch):
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", True)
    real = daemon._vad_prob
    seen = {"n": 0}

    def flaky(vad, arr):
        seen["n"] += 1
        if seen["n"] == 1:
            raise RuntimeError("vad blew up")
        return real(vad, arr)

    monkeypatch.setattr(daemon, "_vad_prob", flaky)
    handed = _ListenMic(daemon, [])
    daemon._stash_mic_handoff(daemon._MicHandoff(handed, [_chunk(daemon, 0.9)]))
    fresh = _ListenMic(daemon, [0.97] + [0.9] * 6 + [0.01] * 20)
    pa = MagicMock()
    pa.get_sample_size.return_value = 2
    pa.open.return_value = fresh
    wav = daemon._follow_up_listen(pa, window_s=5.0, handoff_beep=True)    # must not raise
    assert handed.closed, "the hand-off stream is not left open"
    assert pa.open.call_count == 1 and wav is not None, "the normal listen ran on a fresh stream"


def test_without_a_hand_off_the_listen_reopens_and_drains_as_before(daemon, rig, monkeypatch):
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", True)
    mic = _ListenMic(daemon, [0.97] + [0.9] * 6 + [0.01] * 20)
    pa = MagicMock()
    pa.get_sample_size.return_value = 2
    pa.open.return_value = mic
    wav = daemon._follow_up_listen(pa, window_s=5.0)
    assert pa.open.call_count == 1
    probs = list(np.frombuffer(wav[44:], dtype=np.int16)[::daemon.CHUNK_SIZE] / 10000.0)
    assert 0.97 not in probs, "the first 150 ms after a fresh open are drained (today's loss)"


def test_follow_up_source_lets_a_pending_hand_off_decide_the_cue(daemon, monkeypatch):
    calls: list = []
    monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", True)
    monkeypatch.setattr(daemon, "_mic_handoff", daemon._MicHandoff(object(), []))
    monkeypatch.setattr(daemon, "play_follow_up_beep", lambda: calls.append("beep"))
    monkeypatch.setattr(daemon, "_notify_wake_background", lambda: None)
    monkeypatch.setattr(daemon, "_follow_up_listen", lambda pa, window_s=None, **kw: calls.append(kw) or b"L")
    assert daemon._follow_up_source(None, None) == b"L"
    assert calls == [{"stream_upload": True, "handoff_beep": True}], "the cue moved into the listen"


def test_a_stale_hand_off_is_released_before_any_other_mic_open(daemon, rig, monkeypatch):
    stale = _ListenMic(daemon, [])
    daemon._stash_mic_handoff(daemon._MicHandoff(stale, []))
    mic = _Mic(daemon, rig, [0.01] * 3, start_at=99)
    mon, pa = _monitor(daemon, mic)
    mon._run()
    assert stale.closed and daemon._take_mic_handoff() is None


def test_the_grace_instrument_reports_onset_probabilities_without_deciding(daemon):
    det = daemon._BargeDetector(threshold=0.75, grace_ms=800)
    det.new_playback(10.0)
    assert det.grace_line() == ""
    assert not det.feed(0.9, 10.1)    # first half of the grace: echo of Zoe's onset
    assert not det.feed(0.3, 10.5)    # second half
    assert det.grace_line() == "BARGE_GRACE max_prob_0_400=0.90 max_prob_400_800=0.30 th=0.75"


def test_the_hand_off_ring_exists_only_with_the_flag(daemon, rig, monkeypatch):
    lead = _lead(daemon)
    for flag in (False, True):
        monkeypatch.setattr(daemon, "FOLLOW_UP_HANDOFF", flag)
        daemon._take_mic_handoff()
        holder: dict = {}
        mic = _Mic(daemon, rig, lead + [0.01, 0.01, 0.97, 0.97], start_at=4, end_at=len(lead),
                   on_exhaust=lambda: holder["mon"]._stop.set())
        mon, _pa = _monitor(daemon, mic)
        holder["mon"] = mon
        assert (mon._post_ring is not None) is flag, "allocated only when the flag is on"
        mon._run()
        if flag:     # control: the ring is really filled with the flag on
            assert len(mon._post_ring) > 0
        else:
            assert mon._post_ring is None and daemon._take_mic_handoff() is None


def test_the_cancelled_speculation_retry_is_not_relabelled_a_wake_turn(daemon):
    """Main passes no ``wake_turn`` on this retry; relabelling it would open a wake-only follow-up listen with the pack off."""
    import ast

    tree = ast.parse(DAEMON.read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "voice_command")
    retries = [c for n in ast.walk(fn) if isinstance(n, ast.If) and ast.unparse(n.test) == "_spec.cancelled"
               for c in ast.walk(n) if isinstance(c, ast.Call) and ast.unparse(c.func) == "_turn_fn"]
    assert len(retries) == 1, "the cancelled-speculation retry call was not found"
    assert "wake_turn" not in {k.arg for k in retries[0].keywords}


def _claim_logs(daemon, monkeypatch, caplog, *, async_on: bool):
    import logging

    monkeypatch.setattr(daemon, "SPEAKER_ID_ASYNC", async_on)
    _gate(daemon, monkeypatch, ("casey", 0.9123))
    monkeypatch.setattr(daemon, "_api_post", lambda *a, **k: {"ok": True})
    real = daemon._SpeakerJob

    class _DoneEarly(real):                     # the claim is scored before the turn posts: the early-attach path
        def __init__(self, wav):
            super().__init__(wav)
            assert self.wait(5) == ("casey", 0.9123)

    monkeypatch.setattr(daemon, "_SpeakerJob", _DoneEarly)
    with caplog.at_level(logging.DEBUG, logger=daemon.log.name):
        _stream(daemon, monkeypatch, prompt_on_empty=False)
    return " | ".join(r.getMessage() for r in caplog.records)


def test_an_early_async_claim_logs_its_timing_but_never_the_member_or_the_score(daemon, monkeypatch, caplog):
    text = _claim_logs(daemon, monkeypatch, caplog, async_on=True)
    assert "claim ready before the POST" in text
    assert "casey" not in text and "0.912" not in text and "0.9123" not in text


def test_control_the_inline_path_still_logs_what_the_capture_would_catch(daemon, monkeypatch, caplog):
    """Control: the same capture on main's own inline line DOES see the member and score, so the test above can fail."""
    text = _claim_logs(daemon, monkeypatch, caplog, async_on=False)
    assert "casey" in text and "0.912" in text


# ── a stream that died with no server response falls back with the SAME utt_id ──────────────────────

def test_stream_fallback_reuses_the_stream_utt_id(daemon, monkeypatch):
    """The fallback blocking turn is the same utterance: it must carry the stream's utt_id (one reminder request id)."""
    posted: list[dict] = []

    def dead_post(url, json=None, **k):
        posted.append(json)
        raise ConnectionError("connection reset before any reply")
    monkeypatch.setattr(daemon, "_zoe_http", lambda: types.SimpleNamespace(post=dead_post))
    seen: dict = {}
    monkeypatch.setattr(daemon, "_do_single_turn", lambda *a, **k: seen.update(k) or True)
    monkeypatch.setattr(daemon, "play_follow_up_beep", lambda: None)
    daemon._do_single_turn_stream(_FakePA(), b"RIFFwav")
    assert posted and posted[0].get("utt_id")
    assert seen.get("utt_id") == posted[0]["utt_id"]
