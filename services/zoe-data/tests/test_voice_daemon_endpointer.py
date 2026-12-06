"""Regression net for the daemon's VAD endpointing (turn-tail latency).

The daemon (scripts/setup/zoe_voice_daemon.py) can't be imported in CI (pyaudio
mic loop at module scope), so — like test_voice_daemon_capture.py — we pin the
contract via source inspection, and exercise the REAL _Endpointer class by
exec'ing its extracted source with stubbed module globals.

Why it exists: amplitude endpointing waits SILENCE_TIMEOUT_S (1.5s) of raw
quiet after every utterance — a fixed +1.5s on every panel turn. VAD mode
closes the turn after VAD_ENDPOINT_SILENCE_S (0.8s) of Silero speech-absence
once speech was heard, and still uses the long timeout before any speech so
slow starters aren't cut off.
"""
import array
import os
import re

import pytest

pytestmark = pytest.mark.ci_safe

_DAEMON = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "setup", "zoe_voice_daemon.py")
)
_SRC = open(_DAEMON, encoding="utf-8").read()

# Pure-stdlib numpy stand-in: the CI validate env has no numpy (the daemon
# itself runs on the Pi, where it does). Only what _Endpointer.push touches.
class _AbsView(list):
    def mean(self):
        return sum(self) / len(self)


class _NpShim:
    int16 = "int16"

    @staticmethod
    def frombuffer(data, dtype=None):
        return array.array("h", data)

    @staticmethod
    def abs(arr):
        return _AbsView(abs(x) for x in arr)


np = _NpShim()

# 80ms chunks at the daemon defaults (16000Hz / 1280 samples).
_QUIET = array.array("h", [0] * 1280).tobytes()
_LOUD = array.array("h", [3000] * 1280).tobytes()


# Every recording loop in the daemon. A new recorder is added HERE and must go
# through the shared endpointer; a loop that counts amplitude inline (the 1.5s
# tail) or one missing from this list turns the test red.
_RECORDERS = (
    r"\ndef record_command\(",            # wake → command
    r"\ndef _follow_up_listen\(",         # follow-up window
    r"\n    def _capture_seed\(",         # barge-in phase 1: seed the next turn
    r"\ndef _enroll_record_once\(",       # Zoe-driven voice enrolment mode: one phrase per recording
)


def _recorder_body(pattern: str) -> str:
    m = re.search(pattern + r".*?(?=\n(?:def |class |    def )\w)", _SRC, re.DOTALL)
    assert m, pattern
    return m.group(0)


def test_flag_defaults_and_all_recorders_use_endpointer():
    # Ships OFF; enable per-device via /home/pi/.zoe-voice/.env.voice.
    assert re.search(r'VAD_ENDPOINT_ENABLED"\s*,\s*"false"', _SRC)
    assert re.search(r'VAD_ENDPOINT_SILENCE_S"\s*,\s*"0\.8"', _SRC)
    assert re.search(r'VAD_ENDPOINT_THRESHOLD"\s*,\s*"0\.35"', _SRC)
    # Every recording loop must go through the shared endpointer — a revert to
    # inline amplitude counting in any loop reintroduces the 1.5s tail.
    assert _SRC.count("endpointer.push(data, len(frames))") == len(_RECORDERS)
    for pattern in _RECORDERS:
        body = _recorder_body(pattern)
        assert "endpointer.push(data, len(frames))" in body, pattern
        assert "RECORD_SILENCE_AMPLITUDE" not in body, f"inline amplitude counting in {pattern}"
    # The follow-up and the barge-in seed start from confirmed speech: fast tail. Both
    # CONTINUE the audio their listener was scoring, so they hand over its VAD stream.
    assert _SRC.count("_Endpointer(spoke=True, vad=vad)") == 2


def _make_endpointer(vad_enabled, vad_probs=None, spoke=False, tail_ms=0):
    """Exec the real _Endpointer source with stubbed daemon globals."""
    m = re.search(r"\nclass _Endpointer:.*?(?=\n\ndef _api_post)", _SRC, re.DOTALL)
    assert m, "_Endpointer class not found in daemon source"
    probs = iter(vad_probs or [])
    g = {
        "np": np,
        "VAD_ENDPOINT_ENABLED": vad_enabled,
        "VAD_ENDPOINT_SILENCE_S": 0.8,
        "VAD_ENDPOINT_THRESHOLD": 0.35,
        "SILENCE_TIMEOUT_S": 1.5,
        "RECORD_SILENCE_AMPLITUDE": 300,
        "SAMPLE_RATE": 16000,
        "CHUNK_SIZE": 1280,
        "_get_silero_vad": lambda: (object(), None),
        "_new_vad_stream": lambda: object(),
        "_vad_prob": lambda model, chunk: next(probs),
        # Deep-quiet fast tail (2026-07-27): default 0 = disabled, so every
        # pre-existing case in this file exercises the flag-off path unchanged.
        "ZOE_VAD_TAIL_MS": tail_ms,
        "ZOE_VAD_TAIL_DEEP_PROB": 0.10,
        # B1.1 speculative turn-start: off, so the first-verdict hook never
        # fires and every case here stays on the pre-flag decision table.
        "ZOE_SPECULATIVE_TURN": False,
        "ZOE_SPECULATIVE_TAIL_MS": 320,
        # Adaptive tail (2026-09-28): flag-dark, so every case here stays on
        # the live 640/800 decision table.
        "ZOE_VAD_CLEAN_TAIL_MS": 0,
        "ZOE_VAD_CLEAN_FALL_CHUNKS": 2,
        "ZOE_VAD_CLEAN_MIN_SPEECH_MS": 480,
        "ZOE_VAD_HESITATION_TAIL_MS": 0,
        "_CLEAN_TAIL_FLOOR_MS": 500,
        "_HESITATION_TAIL_CAP_MS": 1500,
        # Patient-tail A/B (VAD_TAIL_AB): off = "" = the configured tails, exactly as before.
        "_tail_ab_arm": lambda *a, **k: "",
    }
    exec(compile(m.group(0), _DAEMON, "exec"), g)
    return g["_Endpointer"](spoke=spoke)


def _chunks_until_stop(ep, chunks):
    for i, data in enumerate(chunks, start=1):
        if ep.push(data, n_frames=i + 20):  # past the min-frames floor
            return i
    return None


def test_vad_mode_closes_after_short_tail_once_spoken():
    # 3 speech chunks then silence: stop 10 quiet chunks (0.8s) later,
    # NOT the 18 chunks (1.5s) amplitude would need.
    probs = [0.9, 0.9, 0.9] + [0.05] * 30
    ep = _make_endpointer(True, vad_probs=probs)
    assert ep.mode == "vad"
    stopped_at = _chunks_until_stop(ep, [_LOUD] * 3 + [_QUIET] * 30)
    assert stopped_at == 3 + 10, f"0.8s VAD tail = 10 chunks, got {stopped_at}"


def test_vad_mode_keeps_long_timeout_before_any_speech():
    # Never spoke: the long 1.5s (18-chunk) timeout applies, not the fast tail.
    ep = _make_endpointer(True, vad_probs=[0.05] * 40)
    stopped_at = _chunks_until_stop(ep, [_QUIET] * 40)
    assert stopped_at == 18, f"pre-speech timeout must stay 1.5s, got {stopped_at}"


def test_follow_up_seed_applies_fast_tail_immediately():
    ep = _make_endpointer(True, vad_probs=[0.05] * 30, spoke=True)
    stopped_at = _chunks_until_stop(ep, [_QUIET] * 30)
    assert stopped_at == 10


def test_amplitude_mode_unchanged_when_flag_off():
    ep = _make_endpointer(False)
    assert ep.mode == "amplitude"
    # 5 loud then quiet: stops 18 quiet chunks later (1.5s), exactly as before.
    stopped_at = _chunks_until_stop(ep, [_LOUD] * 5 + [_QUIET] * 30)
    assert stopped_at == 5 + 18


def test_vad_mode_falls_back_to_amplitude_without_silero():
    m = re.search(r"\nclass _Endpointer:.*?(?=\n\ndef _api_post)", _SRC, re.DOTALL)
    g = {
        "np": np,
        "VAD_ENDPOINT_ENABLED": True,
        "VAD_ENDPOINT_SILENCE_S": 0.8,
        "VAD_ENDPOINT_THRESHOLD": 0.35,
        "SILENCE_TIMEOUT_S": 1.5,
        "RECORD_SILENCE_AMPLITUDE": 300,
        "SAMPLE_RATE": 16000,
        "CHUNK_SIZE": 1280,
        "_get_silero_vad": lambda: (None, None),  # model unavailable
        "_new_vad_stream": lambda: None,
        "_vad_prob": lambda model, chunk: 0.0,
        "ZOE_VAD_CLEAN_TAIL_MS": 0,
        "ZOE_VAD_CLEAN_MIN_SPEECH_MS": 480,
        "ZOE_VAD_HESITATION_TAIL_MS": 0,
        "_tail_ab_arm": lambda *a, **k: "",    # VAD_TAIL_AB off
    }
    exec(compile(m.group(0), _DAEMON, "exec"), g)
    assert g["_Endpointer"]().mode == "amplitude"


def _barge_globals(active_playback):
    """Exec the REAL barge-in source (playback registry, _BargeDetector, the fire
    helper and _BargeMonitor) with stubbed daemon globals — no numpy, no mic."""
    import threading
    import types
    from collections import deque

    reg = re.search(r"\ndef _register_tts_process\(.*?(?=\n\n# ── Resemblyzer)", _SRC, re.DOTALL)
    mon = re.search(r"\n_CHUNK_S = .*?(?=\n\ndef _drain_barge_queue)", _SRC, re.DOTALL)
    assert reg and mon, "barge-in source blocks not found in daemon"
    clock = {"t": 1000.0}
    g = {
        "np": np, "deque": deque, "threading": threading,
        "time": types.SimpleNamespace(monotonic=lambda: clock["t"]),
        "pyaudio": types.SimpleNamespace(paInt16=8, PyAudio=object),
        "log": types.SimpleNamespace(info=lambda *a, **k: None, debug=lambda *a, **k: None),
        "subprocess": types.SimpleNamespace(Popen=object),
        "SAMPLE_RATE": 16000, "CHUNK_SIZE": 1280, "_INPUT_DEVICE_INDEX": None,
        "BARGE_IN_ENABLED": True, "BARGE_IN_THRESHOLD": 0.5,
        "BARGE_MIN_CHUNKS": 3, "BARGE_WINDOW_CHUNKS": 6, "BARGE_GRACE_MS": 800,
        "BARGE_FAST_PROB": 0.95, "BARGE_FAST_CHUNKS": 2,
        # Barge-in phase 1 (duck → decide → resume) stays OFF here: this rig pins
        # the hard-stop path. The block also defines the phase-1 classes, which
        # need these modules at call time.
        "BARGE_DUCK_ENABLED": False, "BARGE_SEED_NEXT_TURN": True, "BARGE_DUCK_DB": -15.0,
        "BARGE_DUCK_RAMP_MS": 0, "BARGE_COMMIT_SPEECH_MS": 900, "BARGE_RESUME_SILENCE_MS": 400,
        "BARGE_DECIDE_MAX_MS": 2000, "BARGE_PLAYOUT_LATENCY_MS": 100,
        "re": re, "os": os, "math": __import__("math"),
        "_barge_in_requested": threading.Event(), "_shutdown": threading.Event(),
        "_tts_process": None, "_tts_started_at": None, "_tts_process_lock": threading.Lock(),
        "_get_silero_vad": lambda: (object(), None),
        "_new_vad_stream": lambda: types.SimpleNamespace(reset=lambda: None),
        # Flag-dark pack (hand-off ring, hard-stop seed): off, so the monitor runs as it did before it.
        "FOLLOW_UP_HANDOFF": False, "BARGE_SEED_HARD_STOP": False,
        # The scripted probability rides in the chunk's first sample.
        "_vad_prob": lambda model, arr: arr[0] / 10000.0,
    }
    exec(compile(reg.group(0) + "\n" + mon.group(0), _DAEMON, "exec"), g)
    if active_playback is not None:
        g["_active_playback"] = active_playback
    return g, clock


class _ScriptedMic:
    def __init__(self, clock, probs):
        self.clock, self.probs = clock, list(probs)

    def read(self, n, exception_on_overflow=False):
        if not self.probs:
            raise OSError("done")
        self.clock["t"] += 0.08
        return array.array("h", [int(self.probs.pop(0) * 10000)] * 1280).tobytes()

    def get_read_available(self):
        return 0

    def stop_stream(self):
        pass

    def close(self):
        pass


class _Proc:
    def __init__(self, alive=True):
        self.alive, self.terminated = alive, False

    def poll(self):
        return None if self.alive and not self.terminated else 0

    def terminate(self):
        self.terminated = True


def _run_monitor(g, clock, probs):
    pa = type("PA", (), {"open": lambda self, **kw: _ScriptedMic(clock, probs)})()
    g["_BargeMonitor"](pa)._run()
    return g["_barge_in_requested"].is_set()


def test_barge_monitor_requires_live_tts_process():
    """The monitor must NOT set the barge flag when nothing is playing: speech
    right after the endpointer closes a recording is the user still talking,
    and a stale flag aborts a reply that never started (live 22:28:10 — barge
    prob=0.99 fired 189ms after a 7.84s recording closed, killing the turn).
    Behavioural, against the real _BargeMonitor._run: 3 s of prob-0.99 speech
    with no player never fires; the same speech during a live player does."""
    g, clock = _barge_globals(active_playback=lambda: None)
    assert not _run_monitor(g, clock, [0.99] * 40)

    proc = _Proc()
    g2, clock2 = _barge_globals(active_playback=lambda: (proc, 1000.0))
    assert _run_monitor(g2, clock2, [0.99] * 40)  # positive control: it CAN fire
    assert proc.terminated


def test_barge_monitor_runs_with_the_first_sound_instrument_absent_or_failing():
    """The first-sound instrument (_TALK) only counts. With it absent (this rig's sliced globals never define it)
    or raising on every call, the monitor must behave exactly as before: silent with no player, firing during one."""
    class _Boom:
        def __getattr__(self, name):
            raise RuntimeError("instrument down")

    for talk in (None, _Boom()):
        g, clock = _barge_globals(active_playback=lambda: None)
        if talk is None:
            assert "_TALK" not in g
        else:
            g["_TALK"] = talk
        def _no_mic(self, **kw):
            raise OSError("no mic")
        mon = g["_BargeMonitor"](type("PA", (), {"open": _no_mic})())
        mon.start()            # begin() absent or raising must not stop the thread from starting
        assert mon._thread is not None
        mon._thread.join(timeout=2)
        g, clock = _barge_globals(active_playback=lambda: None)
        if talk is not None:
            g["_TALK"] = talk
        assert not _run_monitor(g, clock, [0.99] * 40)
        proc = _Proc()
        g2, clock2 = _barge_globals(active_playback=lambda: (proc, 1000.0))
        if talk is not None:
            g2["_TALK"] = talk
        assert _run_monitor(g2, clock2, [0.99] * 40)
        assert proc.terminated


def test_active_playback_requires_a_running_player():
    """_active_playback (the monitor's only view of "is Zoe speaking") is None
    unless a registered player is still running."""
    g, _ = _barge_globals(active_playback=None)
    assert g["_active_playback"]() is None                      # nothing registered
    dead = _Proc(alive=False)
    g["_register_tts_process"](dead)
    assert g["_active_playback"]() is None                      # player already exited
    live = _Proc()
    g["_register_tts_process"](live)
    got = g["_active_playback"]()
    assert got is not None and got[0] is live and got[1] == 1000.0


def test_daemon_never_reposts_a_processed_turn():
    """A transcript from turn_stream means the server executed the turn (writes
    included). Re-POSTing the same wav via the blocking /api/voice/turn runs it
    again — live 2026-07-07: every barge-aborted list add landed twice. Both
    the exception path and the clean no-audio path must refuse to re-POST."""
    assert "blocking fallback." not in _SRC, "the unguarded transcript+no-audio re-POST must stay dead"
    assert _SRC.count("NOT re-POSTing") >= 2, "both paths must carry the no-re-POST guard"
    assert "barged before first audio" in _SRC, "barge before audio returns to follow-up, not a re-POST"


def test_deep_quiet_fast_tail_closes_early_but_ambiguous_pause_does_not():
    """ZOE_VAD_TAIL_MS=640: 8 consecutive DEEP-quiet chunks (prob<0.10) close the
    turn early; an ambiguous pause (0.10<=prob<0.35) resets the deep counter and
    must wait the full 0.8s tail. Guards the exact contract the corpus numbers
    were measured against (640ms = 8 chunks at 80ms)."""
    # deep silence after speech: closes at 8 quiet chunks, not 10
    probs = [0.9, 0.9, 0.9] + [0.05] * 30
    ep = _make_endpointer(True, vad_probs=probs, spoke=False, tail_ms=640)
    stopped = _chunks_until_stop(ep, [b"\x00\x02" * 1280] * 33)
    assert stopped == 3 + 8, f"deep tail should close at 8 quiet chunks, got {stopped}"
    # ambiguous quiet (0.2): deep counter never accumulates -> full 10-chunk tail
    probs2 = [0.9, 0.9, 0.9] + [0.2] * 30
    ep2 = _make_endpointer(True, vad_probs=probs2, spoke=False, tail_ms=640)
    stopped2 = _chunks_until_stop(ep2, [b"\x00\x02" * 1280] * 33)
    assert stopped2 == 3 + 10, f"ambiguous pause must wait the full tail, got {stopped2}"
