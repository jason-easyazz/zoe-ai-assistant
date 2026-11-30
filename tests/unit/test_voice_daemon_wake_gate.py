"""The panel daemon's wake fire log, wake-time energy gate and silent drop (2026-11-28).

A confirmed wake logs WAKE_FIRE (score + the level of the 1.6 s the detector just scored). With
WAKE_ENERGY_GATE on, a wake whose loudest 80 ms chunk is under WAKE_ENERGY_FLOOR goes no further. With the
gate off (WAKE_ENERGY_GATE=0) every wake runs exactly as on main and the retry chime plays: WAKE_SILENT_DROP
defaults to the gate's value. The gate reads its own 20-chunk ring, and blocked-wake evidence is written off the
audio loop through a bounded queue.

Synthetic audio only. Named controls:

  * ``test_silent_and_noise_windows_never_wake`` / ``test_a_quiet_but_real_phrase_still_wakes`` - the two sides of the
    floor, with levels taken from the corpus measurement (room floor, loudest silent wake, a real wake 12 dB down);
  * ``test_gate_off_is_log_only`` - the flag is the only thing that blocks;
  * ``test_main_loop_gates_the_wake_word_and_not_the_orb_tap`` + ``test_removing_the_gate_call_is_seen`` - the call
    site, and a negative control that deletes it from a copy of the source;
  * ``test_silent_drop_disarms_the_retry_chime_only_for_a_quiet_wake_word_turn`` - quiet / loud / orb tap / flag off.
"""
from __future__ import annotations

import ast
import importlib.util
import logging
import sys
import types
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.ci_safe

DAEMON = Path(__file__).resolve().parents[2] / "scripts" / "setup" / "zoe_voice_daemon.py"
CHUNK = 1280
SR = 16000


def _load(name: str):
    fake_pyaudio = types.ModuleType("pyaudio")
    fake_pyaudio.paInt16 = 8
    fake_pyaudio.PyAudio = object
    fake_requests = types.ModuleType("requests")
    fake_requests.exceptions = types.SimpleNamespace(
        SSLError=type("SSLError", (Exception,), {}), HTTPError=type("HTTPError", (Exception,), {}),
        RequestException=type("RequestException", (Exception,), {}))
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


@pytest.fixture(scope="module")
def daemon():
    return _load("zoe_voice_daemon_wake_gate_test")


@pytest.fixture(autouse=True)
def _defaults(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "WAKE_ENERGY_GATE", True)
    monkeypatch.setattr(daemon, "WAKE_SILENT_DROP", True)
    monkeypatch.setattr(daemon, "_wake_window_quiet", False)
    yield


@pytest.fixture(autouse=True)
def _own_writer(daemon, monkeypatch, _defaults):
    """Every test gets its own queue and writer; a writer the test started is stopped (sentinel) and joined BEFORE the
    patches are restored, so no thread outlives its test or reads another test's queue."""
    import queue
    monkeypatch.setattr(daemon, "_BLOCKED_WAKE_QUEUE", queue.Queue(maxsize=8))
    monkeypatch.setattr(daemon, "_blocked_wake_writer", None)
    yield
    w = daemon._blocked_wake_writer
    if w is not None and w.is_alive():
        daemon._BLOCKED_WAKE_QUEUE.put(None, timeout=5)
        w.join(5)
        assert not w.is_alive(), "blocked-wake writer thread outlived its test"


def _chunks(x: np.ndarray) -> list:
    x = np.clip(np.round(x), -32768, 32767).astype(np.int16)
    return [x[i:i + CHUNK].tobytes() for i in range(0, len(x) - CHUNK + 1, CHUNK)]


def _noise(rms: float, seconds: float = 1.6, seed: int = 3, dc: float = -0.5) -> np.ndarray:
    return np.random.default_rng(seed).normal(dc, rms, int(seconds * SR))


def _phrase(loud_rms: float, floor_rms: float = 30.0) -> np.ndarray:
    """A two-syllable voiced burst (0.25 s + 0.35 s of harmonics under a raised-cosine envelope) on a room floor,
    scaled so its loudest 80 ms chunk has RMS ``loud_rms``."""
    n = int(1.6 * SR)
    t = np.arange(n) / SR
    env = np.zeros(n)
    for start, dur in ((0.55, 0.25), (0.90, 0.35)):
        i, m = int(start * SR), int(dur * SR)
        env[i:i + m] = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(m) / m)
    voice = env * sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((140, 280, 420, 700, 1200, 2400), 1))
    loudest = max(float(np.sqrt(np.mean(voice[i:i + CHUNK] ** 2))) for i in range(0, n - CHUNK + 1, CHUNK))
    return voice * (loud_rms / loudest) + _noise(floor_rms, seed=5)


def _flush(daemon, timeout: float = 5.0) -> None:
    """Start the writer thread (as main() does) and wait, bounded, for its queue to empty. Never hangs."""
    import time as _t
    daemon._ensure_blocked_wake_writer()
    end = _t.monotonic() + timeout
    while daemon._BLOCKED_WAKE_QUEUE.unfinished_tasks and _t.monotonic() < end:
        _t.sleep(0.01)
    assert not daemon._BLOCKED_WAKE_QUEUE.unfinished_tasks, "writer thread did not drain its queue"


def _fire_lines(caplog, daemon) -> list:
    _flush(daemon)
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("WAKE_FIRE ")]


def test_levels_are_peak_rms_and_loudest_chunk_with_dc_removed(daemon):
    quiet = np.full(CHUNK, 500.0)                       # pure DC: no sound at all
    tone = 1000.0 * np.sin(2 * np.pi * 400 * np.arange(CHUNK) / SR) + 500.0
    peak, rms, loud = daemon._wake_window_levels(_chunks(np.concatenate([quiet, tone])))
    assert peak == pytest.approx(1000, abs=2)
    assert loud == pytest.approx(1000 / np.sqrt(2), rel=0.01)
    assert rms == pytest.approx(500.0, rel=0.01)        # half the samples are silent
    assert daemon._wake_window_levels([]) == (0, 0.0, 0.0)


def test_levels_use_only_the_window_the_detector_scored(daemon):
    old_shout = _chunks(np.random.default_rng(1).normal(0, 8000, 10 * CHUNK))
    recent_quiet = _chunks(_noise(30.0))
    assert len(recent_quiet) == daemon._WAKE_GATE_CHUNKS
    _peak, _rms, loud = daemon._wake_window_levels(old_shout + recent_quiet)
    assert loud < 60


@pytest.mark.parametrize("label,rms", [("digital_silence", 0.0), ("room_floor", 30.0), ("raised_floor", 90.0),
                                       ("loudest_silent_wake_in_the_corpus", 270.0)])
def test_silent_and_noise_windows_never_wake(daemon, caplog, label, rms):
    caplog.set_level(logging.INFO)
    assert daemon._wake_fire_allowed(_chunks(_noise(rms)), 0.62, 0.91) is False
    assert daemon._wake_window_quiet is True
    (line,) = _fire_lines(caplog, daemon)
    assert "gate=block" in line and "quiet=1" in line


@pytest.mark.parametrize("label,loud_rms", [("quietest_real_wake_10_db_down", 694.0), ("quietest_real_wake", 2196.0),
                                            ("typical_real_wake", 5000.0)])
def test_a_quiet_but_real_phrase_still_wakes(daemon, caplog, label, loud_rms):
    """The first case pins the shipped default: a floor raised to within 10 dB of the quietest real wake measured
    turns it red."""
    caplog.set_level(logging.INFO)
    assert daemon._wake_fire_allowed(_chunks(_phrase(loud_rms)), 0.97, 0.99) is True
    assert daemon._wake_window_quiet is False
    (line,) = _fire_lines(caplog, daemon)
    assert "gate=pass" in line and "quiet=0" in line


def test_default_floor_keeps_the_measured_margins(daemon):
    """The corpus numbers the default stands on (docs/knowledge/wake-and-speaker-fa-instruments.md): loudest silent
    wake 273, quietest real wake 2196 (loudest-chunk int16 RMS). The default must stay at least 6 dB clear of both."""
    floor = _load("zoe_voice_daemon_wake_gate_defaults").WAKE_ENERGY_FLOOR
    assert 273 * 2 <= floor <= 2196 / 2


def test_fire_log_line_carries_score_and_levels(daemon, caplog):
    caplog.set_level(logging.INFO)
    daemon._wake_fire_allowed(_chunks(_phrase(4000.0)), 0.8125, 0.9911)
    (line,) = _fire_lines(caplog, daemon)
    fields = dict(kv.split("=", 1) for kv in line.split()[1:])
    assert fields["score"] == "0.8125" and fields["score_max"] == "0.9911"
    assert float(fields["loud_rms"]) == pytest.approx(4000.0, rel=0.05)
    assert int(fields["peak"]) > float(fields["loud_rms"]) > float(fields["rms"]) > 0
    assert float(fields["floor"]) == daemon.WAKE_ENERGY_FLOOR


def test_gate_off_is_log_only(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(daemon, "WAKE_ENERGY_GATE", False)
    assert daemon._wake_fire_allowed(_chunks(_noise(30.0)), 0.6, 0.7) is True
    assert daemon._wake_window_quiet is True            # still measured: the silent drop reads it
    (line,) = _fire_lines(caplog, daemon)
    assert "gate=off" in line and "quiet=1" in line


def test_unreadable_levels_never_block_a_wake(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO)

    def _boom(_chunks):
        raise ValueError("bad buffer")
    monkeypatch.setattr(daemon, "_wake_window_levels", _boom)
    assert daemon._wake_fire_allowed([b"\x00"], 0.6, 0.7) is True
    assert daemon._wake_window_quiet is False
    assert "gate=pass" in _fire_lines(caplog, daemon)[0]


def test_flags_default_off_and_parse(monkeypatch):
    """The gate DEFAULTS OFF (six unlabelled quiet wakes are unreviewed; the owner turns it on). Negative control: set
    the WAKE_ENERGY_GATE default back to "true" -> the first row fails."""
    for name, value, expect in (("WAKE_ENERGY_GATE", None, False), ("WAKE_ENERGY_GATE", "1", True),
                                ("WAKE_ENERGY_GATE", "0", False),
                                ("WAKE_SILENT_DROP", None, False), ("WAKE_SILENT_DROP", "true", True),
                                ("WAKE_SILENT_DROP", "false", False)):
        monkeypatch.delenv("WAKE_ENERGY_GATE", raising=False)
        monkeypatch.delenv("WAKE_SILENT_DROP", raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
        assert getattr(_load("zoe_voice_daemon_wake_gate_flags"), name) is expect
    monkeypatch.delenv("WAKE_ENERGY_GATE", raising=False)
    monkeypatch.delenv("WAKE_SILENT_DROP", raising=False)
    monkeypatch.setenv("WAKE_ENERGY_GATE", "1")
    assert _load("zoe_voice_daemon_wake_gate_dep").WAKE_SILENT_DROP is True     # silent drop follows an ON gate
    monkeypatch.delenv("WAKE_ENERGY_GATE", raising=False)
    monkeypatch.setenv("WAKE_ENERGY_FLOOR", "nan")
    assert _load("zoe_voice_daemon_wake_gate_floor").WAKE_ENERGY_FLOOR == 550.0


# ── the call site ──────────────────────────────────────────────────────────

def _wake_branches(source: str) -> dict:
    """{'wake_word': [call names in order], 'orb_tap': [...]} for main()'s two on_wake() sites."""
    main = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "main")
    out: dict = {}
    for node in ast.walk(main):
        if not isinstance(node, ast.If):
            continue
        test = ast.unparse(node.test)
        key = ("wake_word" if test == "wake_hits >= WAKE_CONFIRM_COUNT" else
               "orb_tap" if test == "_orb_activate_event.is_set()" else None)
        if key:
            calls = [c for c in ast.walk(node) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)]
            calls.sort(key=lambda c: (c.lineno, c.col_offset))   # source order (ast.walk is breadth-first)
            out[key] = [c.func.id for c in calls]
    return out


def _gated(source: str) -> bool:
    calls = _wake_branches(source)["wake_word"]
    return "_wake_fire_allowed" in calls and calls.index("_wake_fire_allowed") < calls.index("on_wake")


def test_main_loop_gates_the_wake_word_and_not_the_orb_tap():
    source = DAEMON.read_text()
    branches = _wake_branches(source)
    assert _gated(source)
    assert "on_wake" in branches["orb_tap"] and "_wake_fire_allowed" not in branches["orb_tap"]
    # a blocked wake must not start the minimum interval between wakes
    block = source[source.index("if WAKE_ENERGY_GATE and not _wake_fire_allowed(_WAKE_GATE_RING, mx, wake_score_max):"):]
    assert block.index("continue") < block.index("_last_wake_at = now")


def test_removing_the_gate_call_is_seen():
    source = DAEMON.read_text()
    call = ("                if WAKE_ENERGY_GATE and not _wake_fire_allowed(_WAKE_GATE_RING, mx, wake_score_max):\n"
            "                    _keep_blocked_wake(_WAKE_GATE_RING)\n                    continue\n")
    assert source.count(call) == 1
    assert not _gated(source.replace(call, ""))


# ── silent drop ────────────────────────────────────────────────────────────

class _Oww:
    def reset(self):
        pass


def _run_wake_turn(daemon, monkeypatch, *, wake_stream, played=False):
    seen: dict = {}

    def _turn_with_monitor(pa, wav, turn_fn, **kw):
        seen.update(kw)
        return played, None
    monkeypatch.setattr(daemon, "record_command", lambda *a, **k: b"RIFF")
    monkeypatch.setattr(daemon, "_speculation_available", lambda: False)
    monkeypatch.setattr(daemon, "_turn_with_monitor", _turn_with_monitor)
    monkeypatch.setattr(daemon, "FOLLOW_UP_LISTEN_S", 0.0)
    monkeypatch.setattr(daemon, "POST_PLAY_TAIL_S", 0.0)
    daemon._last_turn_flags.clear()
    daemon.voice_command(object(), _Oww(), wake_stream=wake_stream)
    return seen


class _Stream:
    def stop_stream(self):
        pass

    def close(self):
        pass


def test_silent_drop_disarms_the_retry_chime_only_for_a_quiet_wake_word_turn(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(daemon, "_wake_window_quiet", True)
    assert _run_wake_turn(daemon, monkeypatch, wake_stream=_Stream())["prompt_on_empty"] is False
    assert any(r.getMessage().startswith("false_wake:") for r in caplog.records)

    caplog.clear()                                     # control: something was said in the wake window
    monkeypatch.setattr(daemon, "_wake_window_quiet", False)
    assert _run_wake_turn(daemon, monkeypatch, wake_stream=_Stream())["prompt_on_empty"] is True
    assert not any(r.getMessage().startswith("false_wake:") for r in caplog.records)

    monkeypatch.setattr(daemon, "_wake_window_quiet", True)
    # control: an orb tap (no wake stream) is deliberate and keeps its chime
    assert _run_wake_turn(daemon, monkeypatch, wake_stream=None)["prompt_on_empty"] is True
    # control: the flag
    monkeypatch.setattr(daemon, "WAKE_SILENT_DROP", False)
    assert _run_wake_turn(daemon, monkeypatch, wake_stream=_Stream())["prompt_on_empty"] is True


def test_a_quiet_wake_that_did_play_is_not_logged_as_false(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(daemon, "_wake_window_quiet", True)
    _run_wake_turn(daemon, monkeypatch, wake_stream=_Stream(), played=True)
    assert not any(r.getMessage().startswith("false_wake:") for r in caplog.records)


# ── a blocked wake keeps its window on the panel ───────────────────────────

def test_the_evidence_writer_keeps_the_window_bounded_and_private(daemon, monkeypatch, tmp_path):
    """The evidence thread's writer: mode 600, newest WAKE_GATE_KEEP only; an unwritable directory never raises.
    Negative control run: the pruning loop deleted from the daemon -> the count assertion failed."""
    import os
    import wave
    keep = tmp_path / "false-wakes"
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP_DIR", str(keep))
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP", 3)
    pcm = b"".join(_chunks(_noise(30.0)))
    assert all(daemon._write_blocked_wake(pcm) for _ in range(5))
    left = sorted(keep.iterdir())
    assert len(left) == 3
    with wave.open(str(left[-1]), "rb") as w:
        assert (w.getnchannels(), w.getframerate(), w.getnframes()) == (1, SR, daemon._WAKE_GATE_CHUNKS * CHUNK)
    assert os.stat(left[-1]).st_mode & 0o777 == 0o600
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP_DIR", str(tmp_path / "file" / "sub"))
    assert daemon._write_blocked_wake(pcm) is None


class _NoFiles:
    """Fails the test on any file call the audio-loop side might make."""
    def __call__(self, *a, **k):
        raise AssertionError("file I/O on the audio loop: %r" % (a,))


def test_the_audio_loop_side_only_enqueues_and_a_full_queue_drops_without_blocking(daemon, monkeypatch):
    """_keep_blocked_wake (called on the mic-reading loop) makes NO file call: open/os.open/makedirs/listdir/unlink
    and wave.open are all booby-trapped and the writer thread is faked. It enqueues the last 20 chunks; a full queue
    drops at once. Negative control run: _keep_blocked_wake changed back to call _write_blocked_wake inline -> the
    booby trap fired and this test failed."""
    import builtins
    import queue
    import time as _t
    q = queue.Queue(maxsize=2)
    monkeypatch.setattr(daemon, "_BLOCKED_WAKE_QUEUE", q)
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP", 50)
    started = []
    monkeypatch.setattr(daemon, "_ensure_blocked_wake_writer", lambda: started.append(1))   # must never be called here
    trap = _NoFiles()
    for mod, name in ((builtins, "open"), (daemon.os, "open"), (daemon.os, "makedirs"), (daemon.os, "listdir"),
                      (daemon.os, "unlink"), (daemon.wave, "open")):
        monkeypatch.setattr(mod, name, trap)
    window = _chunks(_noise(30.0, seconds=2.4))                 # 30 chunks: the evidence is the last 20
    assert daemon._keep_blocked_wake(window) is True
    assert daemon._keep_blocked_wake(window) is True
    t0 = _t.monotonic()
    assert daemon._keep_blocked_wake(window) is False           # full: dropped, not waited on
    assert _t.monotonic() - t0 < 0.05
    monkeypatch.undo()
    assert q.qsize() == 2 and started == []   # no thread start on the mic loop
    assert q.get_nowait() == b"".join(window[-20:])


def test_the_evidence_thread_writes_what_was_queued(daemon, monkeypatch, tmp_path):
    """End to end through the real thread: a queued window lands on disk. Control: WAKE_GATE_KEEP=0 queues nothing."""
    import queue
    monkeypatch.setattr(daemon, "_BLOCKED_WAKE_QUEUE", queue.Queue(maxsize=4))
    monkeypatch.setattr(daemon, "_blocked_wake_writer", None)
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP_DIR", str(tmp_path / "fw"))
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP", 5)
    assert daemon._keep_blocked_wake(_chunks(_noise(30.0))) is True
    _flush(daemon)   # starts the writer (main() does this at daemon start) and waits with a bound
    assert len(list((tmp_path / "fw").iterdir())) == 1
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP", 0)
    assert daemon._keep_blocked_wake(_chunks(_noise(30.0))) is False


def test_the_gate_ring_is_independent_of_the_preroll(monkeypatch):
    """A small PREROLL_CHUNKS must not shrink the window the gate decides on: the phrase sits 0.55-1.25 s into the
    1.6 s, so a 4-chunk pre-roll alone would hold only its quiet tail. Negative control run: the main loop's gate call
    pointed back at _PREROLL -> the loud wake was blocked and this test failed."""
    import re
    source = DAEMON.read_text()
    loop = source[source.index("audio_chunk = stream.read(CHUNK_SIZE"):]
    gate_src = re.search(r"if WAKE_ENERGY_GATE and not _wake_fire_allowed\((\w+),", loop).group(1)
    import os
    old = os.environ.get("PREROLL_CHUNKS")
    os.environ["PREROLL_CHUNKS"] = "4"
    try:
        d = _load("zoe_voice_daemon_wake_gate_small_preroll")
    finally:
        if old is None:
            os.environ.pop("PREROLL_CHUNKS", None)
        else:
            os.environ["PREROLL_CHUNKS"] = old
    assert d._PREROLL.maxlen == 4 and d._WAKE_GATE_RING.maxlen == 20
    phrase = _chunks(np.concatenate([_phrase(2196.0), _noise(30.0, seconds=0.32, seed=9)]))   # 24 chunks
    for c in phrase:                                            # what the main loop does per chunk
        d._PREROLL.append(c)
        d._WAKE_GATE_RING.append(c)
    monkeypatch.setattr(d, "WAKE_ENERGY_GATE", True)
    assert d._wake_fire_allowed(getattr(d, gate_src), 0.97, 0.99) is True
    assert d._wake_fire_allowed(d._PREROLL, 0.97, 0.99) is False   # control: the pre-roll alone would block it


# ── gate off == main ───────────────────────────────────────────────────────

def test_gate_off_alone_restores_mains_behaviour(monkeypatch, caplog):
    """WAKE_ENERGY_GATE=0 and nothing else: the silent drop is off with it, a silent wake goes ahead, and the wake
    turn is called with exactly main's arguments (prompt_on_empty=True, the turn functions' own default, so the
    retry chime plays on an empty transcript as on main). Negative control run: WAKE_SILENT_DROP's default set back
    to "true" -> prompt_on_empty was False and this test failed."""
    import inspect
    monkeypatch.setenv("WAKE_ENERGY_GATE", "0")
    monkeypatch.delenv("WAKE_SILENT_DROP", raising=False)
    d = _load("zoe_voice_daemon_wake_gate_off")
    assert d.WAKE_ENERGY_GATE is False and d.WAKE_SILENT_DROP is False
    caplog.set_level(logging.INFO)
    assert d._wake_window_quiet is False   # the main loop never measures with the gate off
    seen = _run_wake_turn(d, monkeypatch, wake_stream=_Stream())
    assert seen == {"wake_turn": True, "prompt_on_empty": True}
    for fn in (d._do_single_turn, d._do_single_turn_stream):
        assert inspect.signature(fn).parameters["prompt_on_empty"].default is True
    assert not any(r.getMessage().startswith("false_wake:") for r in caplog.records)


def test_the_main_loop_keeps_only_blocked_wakes():
    """Negative control run: the _keep_blocked_wake call deleted from main() -> this and the call-site test failed."""
    source = DAEMON.read_text()
    block = source[source.index("if WAKE_ENERGY_GATE and not _wake_fire_allowed(_WAKE_GATE_RING, mx, wake_score_max):"):]
    assert block.index("_keep_blocked_wake(_WAKE_GATE_RING)") < block.index("continue") < block.index("on_wake()")


# ── gate off runs none of the gate's work; the writer starts once at daemon start ──

def _main_fn(source: str):
    return next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "main")


def _guards(source: str) -> dict:
    """For each gate-side statement in main(), the unparsed test of the `if` that directly guards it (None = unguarded)."""
    out: dict = {}
    for node in ast.walk(_main_fn(source)):
        if isinstance(node, ast.If):
            for stmt in node.body:
                text = ast.unparse(stmt)
                for key in ("_WAKE_GATE_RING.append", "_WAKE_GATE_RING.clear", "_ensure_blocked_wake_writer"):
                    if text.startswith(key):
                        out[key] = ast.unparse(node.test)
    return out


def test_gate_off_skips_the_ring_the_levels_and_the_thread():
    """With WAKE_ENERGY_GATE off the mic loop must not append to the ring, call _wake_fire_allowed (level maths + log)
    or clear the ring, and main() must not start the writer thread: each is guarded by the flag. Negative control run:
    the `if WAKE_ENERGY_GATE:` guard around the ring append removed -> this test failed."""
    source = DAEMON.read_text()
    guards = _guards(source)
    assert guards["_WAKE_GATE_RING.append"] == "WAKE_ENERGY_GATE"
    assert guards["_WAKE_GATE_RING.clear"] == "WAKE_ENERGY_GATE"
    assert guards["_ensure_blocked_wake_writer"] == "WAKE_ENERGY_GATE"   # not tied to WAKE_GATE_KEEP: keep=0 keeps the WAKE_FIRE lines
    wake_if = next(n for n in ast.walk(_main_fn(source)) if isinstance(n, ast.If)
                   and ast.unparse(n.test) == "wake_hits >= WAKE_CONFIRM_COUNT")
    gate_if = next(n for n in ast.walk(wake_if) if isinstance(n, ast.If) and "_wake_fire_allowed" in ast.unparse(n.test))
    assert isinstance(gate_if.test, ast.BoolOp) and ast.unparse(gate_if.test.values[0]) == "WAKE_ENERGY_GATE"
    # control: the same checks fail on a source with the ring guard stripped
    stripped = source.replace("            if WAKE_ENERGY_GATE:\n                _WAKE_GATE_RING.append(audio_chunk)\n",
                              "            _WAKE_GATE_RING.append(audio_chunk)\n")
    assert stripped != source and "_WAKE_GATE_RING.append" not in _guards(stripped)


def test_the_blocked_wake_writer_is_started_at_daemon_start_not_on_the_mic_loop():
    """_keep_blocked_wake (mic loop) never references the thread starter; main() starts it once. Negative control run:
    `_ensure_blocked_wake_writer()` put back inside _keep_blocked_wake -> this test failed."""
    source = DAEMON.read_text()
    keep = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_keep_blocked_wake")
    assert "_ensure_blocked_wake_writer" not in ast.unparse(keep)
    assert "_ensure_blocked_wake_writer" in ast.unparse(_main_fn(source))


def test_wake_fire_logging_never_touches_the_log_on_the_mic_loop(daemon, monkeypatch, caplog):
    """_wake_fire_allowed (mic loop) emits NO log record itself: the line goes to the writer's queue and appears only
    once the writer thread runs; a full queue drops the line, counts it and never blocks. Negative control run: the
    _log_wake_fire body replaced by a direct log.info(msg) -> the 'nothing logged yet' assertion failed."""
    import queue
    import time as _t
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(daemon, "_BLOCKED_WAKE_QUEUE", queue.Queue(maxsize=1))
    monkeypatch.setattr(daemon, "_blocked_wake_writer", None)
    assert daemon._wake_fire_allowed(_chunks(_noise(30.0)), 0.6, 0.7) is False
    assert [r for r in caplog.records if r.getMessage().startswith("WAKE_FIRE ")] == []   # writer not started: no I/O here
    before = daemon._wake_fire_log_dropped
    t0 = _t.monotonic()
    assert daemon._wake_fire_allowed(_chunks(_noise(30.0)), 0.6, 0.7) is False            # queue full: dropped, not waited on
    assert _t.monotonic() - t0 < 0.05
    assert daemon._wake_fire_log_dropped == before + 1
    assert len(_fire_lines(caplog, daemon)) == 1   # the queued line surfaces once the writer runs


def test_gate_off_does_not_compute_the_confirmation_score_max():
    """Every `wake_score_max = ...` assignment in main() sits under `if WAKE_ENERGY_GATE:` (gate off == main). Negative
    control: strip that guard from one assignment in a copy of the source -> the unguarded assignment is found."""
    def unguarded(source: str) -> int:
        main = _main_fn(source)
        guarded = {id(st) for n in ast.walk(main) if isinstance(n, ast.If) and ast.unparse(n.test) == "WAKE_ENERGY_GATE"
                   for st in n.body}
        return sum(1 for n in ast.walk(main) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "wake_score_max"
                   and id(n) not in guarded and ast.unparse(n.value) != "0.0")
    source = DAEMON.read_text()
    assert unguarded(source) == 0
    stripped = source.replace("                    if WAKE_ENERGY_GATE:\n                        wake_score_max = max(wake_score_max, mx)\n",
                              "                    wake_score_max = max(wake_score_max, mx)\n")
    assert stripped != source and unguarded(stripped) == 1


def test_a_full_evidence_queue_is_counted_not_logged_on_the_audio_loop(daemon, monkeypatch):
    """_keep_blocked_wake has no log call at all; a drop bumps _blocked_wake_dropped and the writer thread reports it.
    Negative control: put log.debug back in the Full branch -> the AST check fails."""
    import queue
    source = DAEMON.read_text()
    keep = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "_keep_blocked_wake")
    assert "log." not in ast.unparse(keep)
    monkeypatch.setattr(daemon, "_BLOCKED_WAKE_QUEUE", queue.Queue(maxsize=1))
    monkeypatch.setattr(daemon, "WAKE_GATE_KEEP", 5)
    monkeypatch.setattr(daemon, "_blocked_wake_dropped", 0)   # a module counter: an earlier test in the same process may have dropped one
    w = _chunks(_noise(30.0))
    assert daemon._keep_blocked_wake(w) is True and daemon._blocked_wake_dropped == 0
    assert daemon._keep_blocked_wake(w) is False and daemon._blocked_wake_dropped == 1


def test_writer_starts_whenever_the_gate_is_on_even_with_keep_zero():
    """main() starts the writer under `if WAKE_ENERGY_GATE:` only (it carries the WAKE_FIRE lines; WAKE_GATE_KEEP=0
    just keeps no audio). Negative control: restore `and WAKE_GATE_KEEP > 0` -> this test failed."""
    source = DAEMON.read_text()
    assert _guards(source)["_ensure_blocked_wake_writer"] == "WAKE_ENERGY_GATE"


def test_the_writer_stops_on_the_sentinel_and_each_test_has_its_own_queue(daemon):
    """The fixture's stop path: a started writer exits on None and is joined; a fresh test starts with an empty queue
    and no writer. Negative control run: the sentinel branch removed from _blocked_wake_writer_loop -> the thread
    stayed alive and this test failed."""
    assert daemon._BLOCKED_WAKE_QUEUE.empty() and daemon._blocked_wake_writer is None
    daemon._ensure_blocked_wake_writer()
    w = daemon._blocked_wake_writer
    assert w.is_alive()
    daemon._BLOCKED_WAKE_QUEUE.put(None, timeout=5)
    w.join(5)
    assert not w.is_alive()
