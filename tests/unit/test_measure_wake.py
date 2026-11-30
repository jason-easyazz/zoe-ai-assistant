"""Wake-word FAR/FRR instrument (scripts/perf/measure_wake.py + scripts/lib/panel_voice_log.py) - pure logic only.

No model, no household audio: frame-score traces are planted, the panel log is synthetic text in the daemon's own line
formats, and the corpus join runs on generated tones in tmp_path. Each instrument is checked against a planted answer
(a trace that must wake, one that must not, the daemon's window-expiry quirk), not assumed.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import struct
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mw = _load("measure_wake", "scripts/perf/measure_wake.py")
pvl = sys.modules["panel_voice_log"]


def line(ts: str, msg: str) -> str:
    return f"{ts},000 [voice-daemon] INFO {msg}"


# ------------------------------------------------------------------ the daemon's confirmation state machine

def test_three_hits_inside_the_window_wake_once():
    frames = [0.0] * 5 + [0.9, 0.9, 0.9] + [0.0] * 5
    assert mw.confirmed_wakes(frames, 0.45) == [pytest.approx(7 * 0.08)]


def test_two_hits_never_wake_and_a_threshold_above_the_peak_never_wakes():
    assert mw.confirmed_wakes([0.0, 0.9, 0.9, 0.0, 0.0], 0.45) == []
    assert mw.confirmed_wakes([0.6] * 20, 0.61) == []


def test_partial_count_expires_from_its_first_hit_not_a_sliding_window():
    # hits at 0.00, 0.96 then a gap, then 1.52 and 1.60: hits 2-4 sit inside 1.0 s of each other, but the daemon's
    # count started at 0.00, expired at 1.04 and restarted at 1.52 - so it NEVER wakes. A sliding window would.
    f = [0.0] * 25
    for i in (0, 12, 19, 20):
        f[i] = 0.9
    assert mw.confirmed_wakes(f, 0.45) == []
    f[21] = 0.9                                  # a third hit after the restart does wake
    assert len(mw.confirmed_wakes(f, 0.45)) == 1


def test_min_interval_suppresses_back_to_back_wakes():
    burst = [0.9, 0.9, 0.9, 0.0]
    frames = burst * 10                          # a confirm every 4 frames (0.32 s) for 3.2 s
    assert len(mw.confirmed_wakes(frames, 0.45, min_interval_s=5.0)) == 1
    assert len(mw.confirmed_wakes(frames, 0.45, min_interval_s=0.0)) == 10


@pytest.fixture(autouse=True)
def _cuda_env_restored():
    """cmd_run writes os.environ["CUDA_VISIBLE_DEVICES"] directly (monkeypatch cannot see it): put it back whatever happens."""
    before = os.environ.get("CUDA_VISIBLE_DEVICES")
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("CUDA_VISIBLE_DEVICES", None)
        else:
            os.environ["CUDA_VISIBLE_DEVICES"] = before


# ------------------------------------------------------------------ curve and recommendation

def test_a_later_hey_zoe_inside_the_command_does_not_rescue_a_missed_wake_phrase():
    # the opening phrase scores 0.5 (trigger at ~3.6 s -> frame 45); the command says "hey zoe" again at ~10 s scoring 0.9
    frames = [0.0] * 40 + [0.5] * 4 + [0.0] * 80 + [0.9] * 4 + [0.0] * 10
    pos = dict(set="positive", seconds=14.0, frames=frames, trigger_s=3.6)
    low, high = mw.curve([pos], (0.45, 0.60))
    assert low["frr"] == 0.0                       # the phrase itself wakes at 0.45
    assert high["frr"] == 1.0                      # 0.60 misses the phrase; the later 0.9 must not count



def _clip(name, peak, n_hits=4, seconds=3.0):
    return dict(set=name, seconds=seconds, frames=[0.0] * 10 + [peak] * n_hits + [0.0] * 10)


def _planted():
    pos = [_clip("positive", round(0.50 + 0.01 * i, 2)) for i in range(40)]           # peaks 0.50 .. 0.89
    neg = [_clip("libri", 0.30, seconds=60.0) for _ in range(9)] + [_clip("libri", 0.47, seconds=60.0)]
    tv = [_clip("tv", 0.20), _clip("tv", 0.52)]
    return pos + neg + tv


def test_curve_counts_frr_fa_per_hour_and_tv():
    rows = mw.curve(_planted(), (0.45, 0.48, 0.60))
    r45, r48, r60 = rows
    assert r45["frr"] == 0.0 and r60["frr"] == pytest.approx(10 / 40)
    assert r45["sets"]["libri"]["wakes"] == 1 and r45["pooled_fa_per_hour"] == pytest.approx(1 / (600 / 3600))
    assert r48["sets"]["libri"]["wakes"] == 0
    assert r45["sets"]["tv"]["clips_woke"] == 1 and r60["sets"]["tv"]["clips_woke"] == 0


def test_recommend_is_the_highest_threshold_within_budget_with_tv_clean():
    rows = mw.curve(_planted(), mw.GRID)
    rec = mw.recommend(rows, live_threshold=0.45, frr_budget=0.05)
    # 2 of 40 positives lost (5 %) at 0.52 -> highest within 5 pp is 0.52; TV's 0.52 clip wakes at <= 0.52, so 0.53
    # is the first TV-clean threshold, and it loses 3/40 = 7.5 % -> nothing qualifies except the budget is exceeded.
    assert rec["threshold"] is None and "TV" in rec["reason"]
    rec10 = mw.recommend(rows, live_threshold=0.45, frr_budget=0.10)
    assert rec10["threshold"] == pytest.approx(0.54)            # 0.54 loses 4/40 = 10 %; 0.55 loses 12.5 %
    assert rec10["options"]["0.05"] is None
    # TV-clean is out of reach at 5 pp, so the threshold-only answer is reported beside the refusal
    assert rec["threshold_only"]["0.05"]["threshold"] == pytest.approx(0.52)
    assert rec["threshold_only"]["0.05"]["tv"] == "1/2"
    assert "Threshold-only options" in mw.render_recommendation(rec)


def test_recommend_cancels_the_replays_own_losses_and_refuses_tiny_sets():
    pos = [_clip("positive", 0.30)] * 10 + [_clip("positive", 0.80)] * 30   # 25 % lost even at the live threshold
    pos = pos + [_clip("tv", 0.10)]
    rec = mw.recommend(mw.curve(pos, mw.GRID), live_threshold=0.45, frr_budget=0.0)
    assert rec["live_frr"] == pytest.approx(0.25) and rec["threshold"] == pytest.approx(0.80)
    small = mw.recommend(mw.curve(pos[:5] + pos[-1:], mw.GRID), live_threshold=0.45)
    assert small["threshold"] is None and "too few" in small["reason"]


def test_no_recommendation_without_the_tv_set():
    # zero TV clips measured is NOT "TV 0/N": a missing or misspelled directory must not yield a recommendation
    pos = [_clip("positive", 0.80)] * 40
    rec = mw.recommend(mw.curve(pos, mw.GRID), live_threshold=0.45)
    assert rec["threshold"] is None and "TV" in rec["reason"]


def test_render_does_not_crash_on_partial_sets():
    rows = mw.curve(_planted(), mw.GRID)
    md = mw.render_curve(rows) + mw.render_peaks(_planted())
    assert "0.45" in md and "positive" in md
    assert "No recommendation" in mw.render_recommendation(dict(threshold=None, reason="x"))


# ------------------------------------------------------------------ the panel log (synthetic lines, daemon formats)

LOG = [
    line("2026-10-16 21:00:00", "wakeword near-miss: max_score=0.4400 (need 0.4500) - lower WAKEWORD_THRESHOLD"),
    line("2026-10-16 21:00:05", "Wake word detected! Notifying Jetson and waking screen..."),   # retry proxy (5 s)
    line("2026-10-16 21:00:08", "Recorded command: duration=3.20s chunks=40 stop=silence"),
    line("2026-10-16 21:00:09", "Speaker claim: alex (0.312)"),
    line("2026-10-16 21:00:12", "turn_stream TTFA=0.59s transcript='what time is it'"),
    line("2026-10-16 21:00:13", "Follow-up speech detected (VAD=0.51), recording..."),
    line("2026-10-16 21:00:15", "Recorded follow-up: duration=1.92s chunks=24 stop=silence"),
    line("2026-10-16 21:00:16", "Speaker ID (dual, ResNet34): alex score=0.3932 accept=True source=local 97.3ms"),
    line("2026-10-16 21:00:20", "turn_stream TTFA=0.70s transcript='thanks'"),
    line("2026-10-17 02:10:00", "Wake word detected! Notifying Jetson and waking screen..."),
    line("2026-10-17 02:10:03", "Recorded command: duration=1.60s chunks=20 stop=silence"),
    line("2026-10-17 02:10:04", "Empty transcript with no audio - retry chime."),
    line("2026-10-17 09:00:00", "wakeword near-miss: max_score=0.2000 (need 0.4500) - lower WAKEWORD_THRESHOLD"),
    "a line in no known format",
]


def test_turns_join_trigger_recording_speaker_and_outcome():
    tns = pvl.turns(pvl.events(LOG))
    assert [(t.trigger, t.outcome) for t in tns] == [("wake", "turn"), ("followup", "turn"), ("wake", "empty")]
    w = tns[0]
    assert (w.duration_s, w.claim_user, w.claim_score, w.transcript) == (3.2, "alex", 0.312, "what time is it")
    f = tns[1]
    assert (f.dual_user, f.dual_score, f.dual_accept, f.claim_score) == ("alex", 0.3932, True, None)


def test_nearmiss_summary_counts_band_outcomes_night_and_retry():
    s = mw.nearmiss_summary(pvl.events(LOG), since=dt.datetime(2026, 10, 16))
    assert s["near_misses"] == 2 and s["max"] == 0.44 and s["need"] == [0.45]
    assert s["at_or_above"]["0.44"] == 1 and s["wakes"] == 2
    assert s["wake_outcomes"] == {"turn": 1, "empty": 1}
    assert s["night_wakes_01_05"] == 1 and s["retry_after_near_miss"] == 1 and s["ramp_into_wake"] == 0
    later = mw.nearmiss_summary(pvl.events(LOG), since=dt.datetime(2026, 10, 17, 3))
    assert later["near_misses"] == 1 and later["wakes"] == 0
    assert "0.44" in mw.render_nearmiss(s)


def _nm(ts: str, score: float, need: float) -> str:
    return line(ts, f"wakeword near-miss: max_score={score:.4f} (need {need:.4f}) - lower WAKEWORD_THRESHOLD")


def test_nearmiss_window_ends_at_collection_time_not_last_event():
    evs = pvl.events([_nm("2026-10-16 09:00:00", 0.30, 0.45), _nm("2026-10-16 12:00:00", 0.31, 0.45)])
    since = dt.datetime(2026, 10, 16)
    quiet = mw.nearmiss_summary(evs, since=since, now=dt.datetime(2026, 10, 18))
    assert quiet["days"] == 2.0 and quiet["per_day"] == 1.0          # two quiet days count; not 2 / 0.5
    assert mw.nearmiss_summary(evs, since=since, now=dt.datetime(2026, 10, 20))["per_day"] == 0.5
    pinned = mw.nearmiss_summary(evs, since=since, until=dt.datetime(2026, 10, 17), now=dt.datetime(2026, 10, 30))
    assert pinned["days"] == 1.0 and pinned["until"].startswith("2026-10-17")   # an explicit until wins
    assert mw.nearmiss_summary(evs, since=since)["until"] > "2026-10-16 12:00"  # default is the wall clock


def test_nearmiss_histogram_always_sums_to_the_total_after_a_raised_threshold():
    scores = [0.10, 0.18, 0.30, 0.45, 0.46, 0.52, 0.549]
    evs = pvl.events([_nm(f"2026-10-16 09:00:{i:02d}", sc, 0.55) for i, sc in enumerate(scores)])
    s = mw.nearmiss_summary(evs, since=dt.datetime(2026, 10, 16), now=dt.datetime(2026, 10, 17))
    assert s["near_misses"] == len(scores)
    assert sum(b["n"] for b in s["histogram"]) == s["near_misses"]
    top = s["histogram"][-1]
    assert top["hi"] is None and top["n"] == 3                        # 0.46, 0.52, 0.549 survive in the overflow band
    assert s["histogram"][0]["lo"] is None and s["histogram"][0]["n"] == 1
    assert "and above" in mw.render_nearmiss(s)


def _tone_wav(path: Path, seconds: float, ts: dt.datetime) -> None:
    n = int(16000 * seconds)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(struct.pack("<h", (i * 37) % 2000 - 1000) for i in range(n)))
    os.utime(path, (ts.timestamp(), ts.timestamp()))


def test_corpus_join_matches_by_time_and_exact_duration(tmp_path):
    _tone_wav(tmp_path / "210008_500.wav", 3.20, dt.datetime(2026, 10, 16, 21, 0, 8, 500000))   # the wake turn
    _tone_wav(tmp_path / "210015_400.wav", 1.92, dt.datetime(2026, 10, 16, 21, 0, 15, 400000))  # the follow-up
    _tone_wav(tmp_path / "210009_000.wav", 2.50, dt.datetime(2026, 10, 16, 21, 0, 9))           # wrong length
    _tone_wav(tmp_path / "021003_100.wav", 1.60, dt.datetime(2026, 10, 17, 2, 10, 3, 100000))   # the empty wake
    (tmp_path / "quarantine-x").mkdir()
    _tone_wav(tmp_path / "quarantine-x" / "210008_600.wav", 3.20, dt.datetime(2026, 10, 16, 21, 0, 8))
    sets = mw.panel_clips(LOG, str(tmp_path), positives_since=dt.datetime(2026, 7, 16))
    assert [Path(x).name for x in sets["positive"]] == ["210008_500.wav", "021003_100.wav"]
    assert [Path(x).name for x in sets["followup"]] == ["210015_400.wav"]
    old = mw.panel_clips(LOG, str(tmp_path), positives_since=dt.datetime(2026, 10, 17))
    assert old["excluded_old"] == 1 and len(old["positive"]) == 1


ORB_LOG = [
    line("2026-10-16 22:00:00", "Orb-tap activation received"),
    line("2026-10-16 22:00:00", "Wake word detected! Notifying Jetson and waking screen..."),   # on_wake() from the tap
    line("2026-10-16 22:00:03", "Recorded command: duration=2.00s chunks=20 stop=silence"),
    line("2026-10-16 22:00:04", "turn_stream TTFA=0.50s transcript='lights on'"),
    line("2026-10-16 22:10:00", "Wake word detected! Notifying Jetson and waking screen..."),   # a genuine wake
    line("2026-10-16 22:10:03", "Recorded command: duration=1.50s chunks=20 stop=silence"),
    line("2026-10-16 22:10:04", "turn_stream TTFA=0.50s transcript='hello'"),
]


def test_orb_tap_and_its_synthetic_wake_are_one_orb_turn():
    tns = pvl.turns(pvl.events(ORB_LOG))
    assert [t.trigger for t in tns] == ["orb", "wake"]
    assert tns[0].transcript == "lights on"


def test_orb_turn_is_never_a_wake_positive(tmp_path):
    _tone_wav(tmp_path / "220003_000.wav", 2.00, dt.datetime(2026, 10, 16, 22, 0, 3))
    _tone_wav(tmp_path / "221003_000.wav", 1.50, dt.datetime(2026, 10, 16, 22, 10, 3))
    sets = mw.panel_clips(ORB_LOG, str(tmp_path), positives_since=dt.datetime(2026, 7, 16))
    assert [Path(x).name for x in sets["positive"]] == ["221003_000.wav"]


def test_write_private_is_atomic(tmp_path, monkeypatch):
    p = tmp_path / "scores.json"
    mw._write_private(p, "old")
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    import os as _os
    monkeypatch.setattr(_os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        mw._write_private(p, "new")
    assert p.read_text() == "old"
    assert [x.name for x in tmp_path.iterdir()] == ["scores.json"]


def test_clip_time_rejects_a_name_far_from_its_mtime():
    ts = dt.datetime(2026, 10, 16, 23, 59, 59)
    assert pvl.clip_time("235959_100.wav", ts.timestamp()) is not None
    assert pvl.clip_time("000001_000.wav", (ts + dt.timedelta(seconds=3)).timestamp()).day == 17
    assert pvl.clip_time("120000_000.wav", ts.timestamp()) is None
    assert pvl.clip_time("notaclip.wav", ts.timestamp()) is None


def test_clip_time_reads_the_date_from_a_dated_name():
    """Captures since 2026-11-06 are YYYYmmdd-HHMMSS_mmm.wav: the date comes from the NAME, not the mtime."""
    ts = dt.datetime(2026, 11, 6, 20, 45, 37, 105000)
    assert pvl.clip_time("20261106-204537_105.wav", ts.timestamp()) == ts
    assert pvl.clip_time("20261106-204537_105.wav", (ts + dt.timedelta(seconds=1)).timestamp()) == ts
    # a dated name whose mtime is a different day (a copied / restored file) is unusable, never re-dated
    assert pvl.clip_time("20261105-204537_105.wav", ts.timestamp()) is None


def test_fetch_lines_fails_loudly_when_the_pi_is_unreadable():
    def runner(cmd, **kw):
        assert cmd[:3] == ["timeout", "30", "ssh"] and "BatchMode=yes" in cmd
        return SimpleNamespace(returncode=255, stdout="")
    with pytest.raises(RuntimeError):
        pvl.fetch_lines(None, runner=runner)



# ------------------------------------------------------------------ the scorer, the guards, the pins

class _FakeModel:
    """Stands in for openwakeword.model.Model: records the call contract, scores = chunk energy."""
    instances: list = []

    def __init__(self, **kw):
        self.kw, self.resets, self.chunks = kw, 0, []
        _FakeModel.instances.append(self)

    def reset(self):
        import numpy as np
        self.resets += 1
        self.noise = float(np.random.randint(0, 1000))           # the draw OWW reset makes from np.random

    def predict(self, chunk):
        self.chunks.append(len(chunk))
        return {"hey_zoe": float(abs(chunk.astype("int64")).mean()) / 1000.0}



def test_scorer_feeds_daemon_sized_chunks_with_lead_and_tail_and_is_deterministic(tmp_path):
    np = pytest.importorskip("numpy")
    sc = mw.OwwScorer(tmp_path / "hey_zoe.onnx", tmp_path, model_factory=_FakeModel)
    m = _FakeModel.instances[-1]
    assert m.kw["inference_framework"] == "onnx" and m.kw["wakeword_models"] == [str(tmp_path / "hey_zoe.onnx")]
    assert m.kw["melspec_model_path"].endswith("melspectrogram.onnx")
    x = np.full(16000, 500, dtype=np.int16)                      # 1 s of signal
    f1 = sc.frames(x, lead_s=2.0, tail_s=1.0)
    noise1 = m.noise
    f2 = sc.frames(x, lead_s=2.0, tail_s=1.0)
    assert f1 == f2 and m.noise == noise1 and m.resets == 2       # seeded before every reset
    assert set(m.chunks) == {1280} and len(f1) == 50              # (2 + 1 + 1) s / 80 ms
    assert max(f1[:25]) == 0.0 and f1[25] == pytest.approx(0.5)   # the lead-in is silence, then the clip


CLEAR = lambda budget: None   # noqa: E731 - a brain-window check that never refuses (the real one reads the wall clock)


def test_guard_refuses_quiet_hours_and_low_memory():
    no = lambda name, force=None: SimpleNamespace(allowed=False, reason="quiet hours")   # noqa: E731
    yes = lambda name, force=None: SimpleNamespace(allowed=True, reason="ok")           # noqa: E731
    assert mw.guard(force=False, min_avail_mb=1500, check=no, mem=lambda: 9999, window=CLEAR) == "quiet hours"
    assert "MemAvailable" in mw.guard(force=False, min_avail_mb=1500, check=yes, mem=lambda: 1200, window=CLEAR)
    assert mw.guard(force=False, min_avail_mb=1500, check=yes, mem=lambda: 2000, window=CLEAR) is None
    seen = {}

    def spy(name, force=None):
        seen["force"] = force
        return SimpleNamespace(allowed=True, reason="")
    mw.guard(force=True, min_avail_mb=0, check=spy, mem=lambda: None, window=CLEAR)
    assert seen["force"] is True


def test_guard_uses_the_shared_quiet_hours_rule(monkeypatch):
    import harness_quiet                                   # scripts/maintenance, on the path via measure_wake
    monkeypatch.delenv("ZOE_HARNESS_FORCE", raising=False)
    monkeypatch.delenv("ZOE_HARNESS_LANDING", raising=False)
    monkeypatch.setattr(harness_quiet, "panel_quiet", lambda now=None, **kw: True)
    monkeypatch.setattr(harness_quiet, "in_waking_hours", lambda now=None: True)
    assert "quiet hours" in mw.guard(force=False, min_avail_mb=0, mem=lambda: None, window=CLEAR)
    assert mw.guard(force=True, min_avail_mb=0, mem=lambda: None, window=CLEAR) is None
    monkeypatch.setattr(harness_quiet, "in_waking_hours", lambda now=None: False)
    assert mw.guard(force=False, min_avail_mb=0, mem=lambda: None, window=CLEAR) is None


def test_verify_pinned_against_a_lock(tmp_path):
    f = tmp_path / "hey_zoe.onnx"
    f.write_bytes(b"not a real model")
    lock = tmp_path / "models.lock"
    lock.write_text(json.dumps(dict(models=[dict(host="panel", path=".zoe-voice/hey_zoe.onnx", sha256=mw.sha256(f))])))
    assert mw.verify_pinned(f, lock) is None
    f.write_bytes(b"other bytes")
    assert "!=" in mw.verify_pinned(f, lock)
    assert "not found" in mw.verify_pinned(tmp_path / "missing.onnx", lock)


def test_the_repo_lock_pins_all_three_wake_files():
    for name in ("hey_zoe.onnx", "melspectrogram.onnx", "embedding_model.onnx"):
        entry = mw.lock_entry(name)
        assert entry and len(entry["sha256"]) == 64


def test_private_outputs_land_only_under_the_voice_gate_root(tmp_path):
    with pytest.raises(SystemExit):
        mw._private_dir(REPO / "docs", root=REPO)            # inside the checkout, even if named as the root
    with pytest.raises(SystemExit):
        mw._private_dir(tmp_path / "elsewhere")              # outside ~/.zoe/voice-gate
    assert mw.DEFAULT_OUT.parent == mw.VOICE_GATE_ROOT
    d = mw._private_dir(tmp_path / "wake", root=tmp_path)
    (tmp_path / "victim").write_text("keep")
    os.symlink(tmp_path / "victim", d / "link.json")
    mw._write_private(d / "link.json", "{}")                 # replaces the symlink itself, never writes through it
    assert not (d / "link.json").is_symlink()
    assert (tmp_path / "victim").read_text() == "keep"
    mw._write_private(d / "x.json", "{}")
    assert (os.stat(d).st_mode & 0o777) == 0o700
    assert (os.stat(d / "x.json").st_mode & 0o777) == 0o600


# ------------------------------------------------------------------ the brain window (01:50-04:55), fake clocks

import harness_quiet as _hq   # noqa: E402 - on sys.path via measure_wake (scripts/maintenance)

_REAL_BWV = _hq.brain_window_verdict   # captured once: _clock re-patches the module attribute within a test


def _at(h: int, m: int = 0) -> dt.datetime:
    return dt.datetime(2026, 10, 20, h, m)


def _clock(monkeypatch, when: dt.datetime):
    """Pin harness_quiet's brain-window verdict to ``when`` (the real one reads the wall clock)."""
    import harness_quiet
    monkeypatch.setenv("ZOE_NIGHT_BUSY", "/nonexistent/night_busy.sh")   # no operator gate: fall back to the fixed window
    monkeypatch.setattr(harness_quiet, "brain_window_verdict",
                        lambda name, budget_min=45, now=None: _REAL_BWV(name, budget_min=budget_min, now=when))
    # night_pause_verdict (gate says "go") reads the wall clock itself for the run-budget check: pin that too, or the test
    # fails whenever the real time is within the run length of 01:50. Only `.now()` is faked; constructors/timedelta are real.
    class _PinnedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return when

    monkeypatch.setattr(harness_quiet, "dt", SimpleNamespace(datetime=_PinnedDatetime, time=dt.time, timedelta=dt.timedelta))
    return harness_quiet


def test_window_refusal_uses_the_shared_brain_window_rule(monkeypatch):
    _clock(monkeypatch, _at(2, 0))
    assert "brain window" in mw.window_refusal(0)                       # inside 01:50-04:55
    _clock(monkeypatch, _at(1, 30))
    assert mw.window_refusal(10) is None                                # a 10-minute run is over by 01:50
    assert "brain window" in mw.window_refusal(45)                      # a 45-minute run would still be alive at 01:50
    _clock(monkeypatch, _at(4, 55))
    assert mw.window_refusal(45) is None                                # the window is over at 04:55


def test_estimate_budget_scales_with_the_clip_count():
    assert mw.estimate_budget_min(0) == mw.OVERHEAD_MIN
    assert mw.estimate_budget_min(2870) >= 35                           # the measured 2026-10-19 run was 35 min
    assert mw.estimate_budget_min(120) < mw.estimate_budget_min(2870)


def test_guard_refuses_the_brain_window_even_when_forced():
    yes = lambda name, force=None: SimpleNamespace(allowed=True, reason="ok")   # noqa: E731
    shut = lambda budget: "inside the 01:50-04:55 brain window"                 # noqa: E731
    for force in (False, True):
        assert mw.guard(force=force, min_avail_mb=0, check=yes, mem=lambda: None, window=shut) == shut(0)


def _run_args(tmp_path, **kw):
    base = dict(force=True, min_avail_mb=0.0, model=str(tmp_path / "m.onnx"), features_dir=str(tmp_path),
                oww_path=str(tmp_path), out=str(tmp_path / "out"), voice_log=None, lead_s=2.0, tail_s=1.0,
                since=dt.datetime(2026, 10, 16), threshold=0.45, confirm_count=3, confirm_window=1.0, min_interval=5.0,
                frr_budget=0.05, budget_min=0, speex_ns="off")
    base.update(kw)
    return SimpleNamespace(**base)


def test_run_refuses_a_start_inside_the_window_with_force(monkeypatch, tmp_path, capsys):
    harness_quiet = _clock(monkeypatch, _at(3, 0))
    monkeypatch.setattr(harness_quiet, "check", lambda *a, **k: SimpleNamespace(allowed=True, reason="ok"))
    monkeypatch.setattr(mw, "mem_available_mb", lambda: 99999.0)
    monkeypatch.setattr(mw, "OwwScorer", lambda *a, **k: pytest.fail("the model must not load inside the window"))
    assert mw.cmd_run(_run_args(tmp_path)) == 3
    assert "brain window" in capsys.readouterr().err


def test_run_refuses_a_start_whose_estimated_length_crosses_0150(monkeypatch, tmp_path, capsys):
    harness_quiet = _clock(monkeypatch, _at(1, 30))                     # fine for 0 minutes, not for ~1,500 clips (30 min)
    monkeypatch.setattr(harness_quiet, "check", lambda *a, **k: SimpleNamespace(allowed=True, reason="ok"))
    monkeypatch.setattr(mw, "mem_available_mb", lambda: 99999.0)
    monkeypatch.setattr(mw, "verify_pinned", lambda f: None)
    monkeypatch.setattr(mw, "_private_dir", lambda d: tmp_path)
    monkeypatch.setattr(mw.pvl, "fetch_lines", lambda *_a, **_k: [])
    monkeypatch.setattr(mw, "_sets", lambda args, lines: ([("libri", f"c{i}") for i in range(1500)], {}))
    monkeypatch.setattr(mw, "OwwScorer", lambda *a, **k: pytest.fail("the model must not load"))
    assert mw.cmd_run(_run_args(tmp_path)) == 3
    assert "brain window" in capsys.readouterr().err


class _FakeScorer:
    def __init__(self):
        self.n = 0

    def frames(self, x, **kw):
        self.n += 1
        return [0.0, 0.1]


def test_score_clips_aborts_when_memory_stays_low_and_says_so():
    sc = _FakeScorer()
    todo = [("libri", f"c{i}") for i in range(60)]
    clips, aborted = mw.score_clips(todo, sc, {}, lead_s=2.0, tail_s=1.0, min_avail_mb=1500,
                                    mem=lambda: 100.0 if sc.n >= 25 else 9999.0, sleep=lambda s: None,
                                    window=CLEAR, load=lambda p: [0.0] * mw.SR, log=lambda m: None, duration_of=lambda p: 5.0)
    assert len(clips) == 25 and aborted["reason"] == "memory"
    assert (aborted["clips_scored"], aborted["clips_planned"]) == (25, 60)


def test_score_clips_stops_when_the_window_is_about_to_open():
    sc = _FakeScorer()
    todo = [("libri", f"c{i}") for i in range(60)]
    clips, aborted = mw.score_clips(todo, sc, {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0, mem=lambda: 9999.0,
                                    window=lambda b: "too close to the brain window" if sc.n >= 50 else None,
                                    load=lambda p: [0.0] * mw.SR, log=lambda m: None, duration_of=lambda p: 5.0)
    assert len(clips) == 50 and aborted["reason"] == "brain-window"


def test_the_memory_wait_rechecks_the_night_pause_before_resuming():
    calls = []
    def window(b):
        calls.append(b)
        return "brain window" if len(calls) > 1 else None   # clear at the start, closed after the first wait
    clips, aborted = mw.score_clips([("libri", f"c{i}") for i in range(5)], _FakeScorer(), {}, lead_s=2.0, tail_s=1.0,
                                    min_avail_mb=1500, mem=lambda: 100.0, sleep=lambda s: None, window=window,
                                    load=lambda p: [0.0] * mw.SR, log=lambda m: None, duration_of=lambda p: 5.0)
    assert aborted["reason"] == "brain-window" and clips == []


def test_a_complete_score_has_no_abort():
    sc = _FakeScorer()
    clips, aborted = mw.score_clips([("libri", "a"), ("libri", "b")], sc, {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0,
                                    mem=lambda: 9999.0, window=CLEAR, load=lambda p: [0.0] * mw.SR, log=lambda m: None, duration_of=lambda p: 5.0)
    assert len(clips) == 2 and aborted is None


def test_a_memory_aborted_run_is_marked_incomplete_withholds_the_recommendation_and_exits_nonzero(monkeypatch, tmp_path):
    sc = _FakeScorer()
    monkeypatch.setattr(mw, "guard", lambda **kw: None)
    monkeypatch.setattr(mw, "window_refusal", lambda budget: None)
    monkeypatch.setattr(mw, "verify_pinned", lambda f: None)
    monkeypatch.setattr(mw, "sha256", lambda p: "0" * 64)
    monkeypatch.setattr(mw, "_private_dir", lambda d: (Path(d).mkdir(parents=True, exist_ok=True), Path(d))[1])
    monkeypatch.setattr(mw.pvl, "fetch_lines", lambda *_a, **_k: [])
    monkeypatch.setattr(mw, "_sets", lambda args, lines: ([("positive", f"p{i}") for i in range(60)], {}))
    monkeypatch.setattr(mw, "OwwScorer", lambda *a, **k: sc)
    monkeypatch.setattr(mw, "load_audio", lambda p: [0.0] * mw.SR)
    monkeypatch.setattr(mw, "audio_seconds", lambda p: 5.0)
    monkeypatch.setattr(mw, "mem_available_mb", lambda: 100.0 if sc.n >= 25 else 9999.0)
    monkeypatch.setattr(mw.time, "sleep", lambda s: None)
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(__version__="0.0-test"))
    args = _run_args(tmp_path, force=False, min_avail_mb=1500.0)
    assert mw.cmd_run(args) == mw.EXIT_INCOMPLETE
    out = tmp_path / "out"
    scores = json.loads((out / "scores.json").read_text())
    assert scores["meta"]["notes"]["aborted"]["reason"] == "memory" and len(scores["clips"]) == 25
    rep = json.loads((out / "report.json").read_text())
    assert rep["recommendation"]["threshold"] is None and "incomplete" in rep["recommendation"]["reason"]
    assert "INCOMPLETE RUN" in (out / "report.md").read_text()
    # re-rendering the saved partial run stays incomplete (and non-zero) instead of recommending from a prefix
    rargs = SimpleNamespace(scores=str(out / "scores.json"), no_nearmiss=True, voice_log=None, since=args.since,
                            threshold=0.45, confirm_count=3, confirm_window=1.0, min_interval=5.0, frr_budget=0.05)
    assert mw.cmd_report(rargs) == mw.EXIT_INCOMPLETE


def test_an_unreadable_tv_clip_makes_the_run_incomplete_and_withholds_the_threshold():
    def load(p):
        if p == "bad":
            raise OSError("corrupt")
        return [0.0] * mw.SR
    notes: dict = {}
    clips, aborted = mw.score_clips([("positive", "a"), ("tv", "bad"), ("tv", "ok")], _FakeScorer(), notes, lead_s=2.0,
                                    tail_s=1.0, min_avail_mb=0, mem=lambda: 9999.0, window=CLEAR, load=load,
                                    log=lambda m: None, duration_of=lambda p: 5.0)
    assert len(clips) == 2 and aborted["reason"] == "unscored-tv" and notes["unreadable_tv"] == 1
    # an unreadable non-TV clip alone stays a complete run
    _c, ab = mw.score_clips([("libri", "bad")], _FakeScorer(), {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0,
                            mem=lambda: 9999.0, window=CLEAR, load=load, log=lambda m: None, duration_of=lambda p: 5.0)
    assert ab is None


def test_build_report_marks_a_partial_run_and_gives_no_threshold():
    clips = [dict(set="positive", path=f"p{i}", seconds=1.0, frames=[0.9] * 20) for i in range(300)] + \
            [dict(set="tv", path="t", seconds=1.0, frames=[0.0] * 20)]
    _rows, rec, md = mw.build_report(clips, live=mw.LIVE, frr_budget=0.05)
    complete_has_threshold = rec["threshold"] is not None
    _rows, rec2, md2 = mw.build_report(clips, live=mw.LIVE, frr_budget=0.05,
                                       aborted=dict(reason="memory", detail="x", clips_scored=301, clips_planned=900))
    assert complete_has_threshold and rec2["threshold"] is None and "INCOMPLETE RUN" in md2 and "INCOMPLETE" not in md


def _gate(tmp_path, monkeypatch, rc: int):
    g = tmp_path / "night_busy.sh"
    g.write_text(f"#!/bin/sh\n[ \"$1\" = voice ] || exit 9\nexit {rc}\n")
    g.chmod(0o755)
    monkeypatch.setenv("ZOE_NIGHT_BUSY", str(g))


def test_window_refusal_follows_the_measured_night_gate_not_the_fixed_span(monkeypatch, tmp_path):
    _clock(monkeypatch, dt.datetime(2026, 10, 20, 3, 40))        # inside the OLD fixed 01:50-04:55 span
    _gate(tmp_path, monkeypatch, 1)                              # the window finished: may run
    assert mw.window_refusal(10) is None
    _clock(monkeypatch, dt.datetime(2026, 10, 20, 5, 30))        # past the old span, but the gate says the box is busy
    _gate(tmp_path, monkeypatch, 0)
    assert mw.window_refusal(10)


# ------------------------------------------------------------------ PR #2162 review: duration budget, timed re-check, orb wakes

def _wav(path, seconds: float) -> str:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)                      # tiny header-only-ish files: 8 kHz keeps the synthetic WAVs small
        w.writeframes(b"\x00\x00" * int(8000 * seconds))
    return str(path)


def test_budget_follows_total_audio_duration_not_file_count(tmp_path):
    long_files = [mw.audio_seconds(_wav(tmp_path / f"o{i}.wav", 600)) for i in range(3)]
    assert long_files == [600.0] * 3
    # 3 files used to budget 1 s each (OVERHEAD only); 1800 s of audio at ~3x real time is ~10 min + margin
    assert mw.estimate_budget_min(3, long_files) >= 15 + mw.OVERHEAD_MIN
    assert mw.estimate_budget_min(3, long_files) > mw.estimate_budget_min(3)
    short = [2.0] * 3
    assert mw.estimate_budget_min(3, short) <= mw.estimate_budget_min(3) + 1       # short clips stay cheap
    assert mw.audio_seconds(tmp_path / "missing.wav") is None
    assert mw.estimate_budget_min(1, [None]) > mw.OVERHEAD_MIN                      # unreadable header: assumed, not free


def test_the_night_pause_is_rechecked_by_elapsed_time_and_before_a_long_file():
    t = [0.0]
    sc = _FakeScorer()
    seen = []

    def window(b):
        seen.append(b)
        return "brain window" if t[0] >= 130 else None

    def load(p):
        t[0] += 40.0                                     # each clip takes 40 s of wall time
        return [0.0] * mw.SR

    todo = [("libri", f"c{i}") for i in range(10)]       # far fewer than 25: only the timed re-check can fire
    clips, aborted = mw.score_clips(todo, sc, {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0, mem=lambda: 9999.0,
                                    window=window, load=load, log=lambda m: None, clock=lambda: t[0],
                                    duration_of=lambda p: 5.0)
    assert aborted and aborted["reason"] == "brain-window" and 3 <= len(clips) < 10
    # a 600 s file is checked BEFORE it starts, sized to finish: its own check, not just "1 minute"
    seen.clear()
    mw.score_clips([("libri", "a"), ("libri", "b")], _FakeScorer(), {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0,
                   mem=lambda: 9999.0, window=lambda b: seen.append(b), load=lambda p: [0.0] * mw.SR,
                   log=lambda m: None, clock=lambda: 0.0, duration_of=lambda p: 600.0 if p == "b" else 5.0)
    assert len(seen) == 2 and seen[1] >= 6


def test_nearmiss_does_not_count_the_synthetic_wake_after_an_orb_tap():
    lines = [
        line("2026-10-17 02:10:00", "Orb-tap activation received"),
        line("2026-10-17 02:10:00", "Wake word detected! Notifying Jetson and waking screen..."),   # synthetic
        line("2026-10-17 02:10:03", "Recorded command: duration=1.60s chunks=20 stop=silence"),
        line("2026-10-17 03:00:00", "Wake word detected! Notifying Jetson and waking screen..."),   # acoustic
        line("2026-10-17 03:00:03", "Recorded command: duration=1.60s chunks=20 stop=silence"),
    ]
    s = mw.nearmiss_summary(pvl.events(lines), since=dt.datetime(2026, 10, 17), now=dt.datetime(2026, 10, 18))
    assert s["wakes"] == 1 and s["night_wakes_01_05"] == 1
    nm = [_nm("2026-10-17 02:09:59", 0.40, 0.45)] + lines
    s2 = mw.nearmiss_summary(pvl.events(nm), since=dt.datetime(2026, 10, 17), now=dt.datetime(2026, 10, 18))
    assert s2["retry_after_near_miss"] == 0 and s2["ramp_into_wake"] == 0       # the orb's wake is not a retry


def test_report_restores_the_settings_the_run_used_and_cli_flags_still_override(monkeypatch, tmp_path):
    unset = dict(threshold=None, confirm_count=None, confirm_window=None, min_interval=None, frr_budget=None)
    saved = dict(live=dict(threshold=0.6, confirm_count=2, confirm_window_s=2.0, min_interval_s=7.0), frr_budget=0.1)
    live, budget = mw._settings_from(SimpleNamespace(**unset), saved)
    assert live == saved["live"] and budget == 0.1
    live, budget = mw._settings_from(SimpleNamespace(**{**unset, "confirm_count": 4, "frr_budget": 0.2}), saved)
    assert live["confirm_count"] == 4 and live["threshold"] == 0.6 and budget == 0.2          # explicit flag wins
    live, budget = mw._settings_from(SimpleNamespace(**unset), None)                           # old scores.json
    assert live == mw.LIVE and budget == 0.05
    seen = {}
    monkeypatch.setattr(mw, "build_report", lambda clips, *, live, frr_budget, near=None, aborted=None, speex_ns=None,
                        vad_threshold=None:
                        (seen.update(live=live, budget=frr_budget), ([], {}, "md"))[1])
    p = tmp_path / "scores.json"
    p.write_text(json.dumps(dict(meta=dict(settings=saved), clips=[])))
    assert mw.cmd_report(SimpleNamespace(scores=str(p), no_nearmiss=True, voice_log=None, since=None, **unset)) == 0
    assert seen == dict(live=saved["live"], budget=0.1)


def test_audio_seconds_reads_flac_durations_and_a_long_flac_hits_the_long_file_guard(tmp_path):
    sf = pytest.importorskip("soundfile")
    np = pytest.importorskip("numpy")
    f = tmp_path / "long.flac"
    sf.write(str(f), np.zeros(8000 * 90, dtype="int16"), 8000, format="FLAC")      # 90 s: over LONG_FILE_S
    assert mw.audio_seconds(f) == pytest.approx(90.0)
    seen: list = []
    mw.score_clips([("omi", str(f))], _FakeScorer(), {}, lead_s=2.0, tail_s=1.0, min_avail_mb=0, mem=lambda: 9999.0,
                   window=lambda b: seen.append(b), load=lambda p: [0.0] * mw.SR, log=lambda m: None)
    assert len(seen) == 1 and seen[0] > 1            # sized to the file, not the 1-minute margin of a short clip


def test_a_file_whose_duration_cannot_be_established_is_refused_not_guessed(tmp_path):
    bad = tmp_path / "junk.flac"
    bad.write_bytes(b"not audio")
    assert mw.audio_seconds(bad) is None
    loaded: list = []
    notes: dict = {}
    clips, aborted = mw.score_clips([("libri", str(bad)), ("tv", str(bad))], _FakeScorer(), notes, lead_s=2.0,
                                    tail_s=1.0, min_avail_mb=0, mem=lambda: 9999.0, window=CLEAR,
                                    load=lambda p: loaded.append(p) or [0.0] * mw.SR, log=lambda m: None)
    assert clips == [] and loaded == [] and notes["unknown_duration"] == 2
    assert aborted["reason"] == "unscored-tv"        # a refused TV clip cannot approve a threshold


def test_scorer_enables_speex_noise_suppression_like_the_daemon(tmp_path):
    mw.OwwScorer(tmp_path / "m.onnx", tmp_path, model_factory=_FakeModel, speex_ns=True)
    assert _FakeModel.instances[-1].kw["enable_speex_noise_suppression"] is True
    mw.OwwScorer(tmp_path / "m.onnx", tmp_path, model_factory=_FakeModel)
    assert "enable_speex_noise_suppression" not in _FakeModel.instances[-1].kw      # absent when off, as in the daemon


def test_resolve_speex_follows_the_panel_default_and_warns_when_the_package_is_missing():
    assert mw.resolve_speex("auto", available=True) == (True, None)
    on, warn = mw.resolve_speex(None, available=False)
    assert on is False and "WITHOUT Speex" in warn and "panel" in warn
    assert mw.resolve_speex("off", available=True) == (False, None)
    with pytest.raises(SystemExit):
        mw.resolve_speex("on", available=False)


def test_the_speex_setting_is_saved_in_scores_meta_and_shown_by_report(monkeypatch, tmp_path, capsys):
    sc = _FakeScorer()
    seen = {}
    monkeypatch.setattr(mw, "guard", lambda **kw: None)
    monkeypatch.setattr(mw, "window_refusal", lambda budget: None)
    monkeypatch.setattr(mw, "verify_pinned", lambda f: None)
    monkeypatch.setattr(mw, "sha256", lambda p: "0" * 64)
    monkeypatch.setattr(mw, "_private_dir", lambda d: (Path(d).mkdir(parents=True, exist_ok=True), Path(d))[1])
    monkeypatch.setattr(mw.pvl, "fetch_lines", lambda *_a, **_k: [])
    monkeypatch.setattr(mw, "_sets", lambda args, lines: ([("positive", "p0")], {}))
    monkeypatch.setattr(mw, "OwwScorer", lambda *a, **k: (seen.update(k), sc)[1])
    monkeypatch.setattr(mw, "load_audio", lambda p: [0.0] * mw.SR)
    monkeypatch.setattr(mw, "audio_seconds", lambda p: 5.0)
    monkeypatch.setattr(mw, "speex_available", lambda: False)                  # this box lacks it, the panel has it
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(__version__="0.0-test"))
    assert mw.cmd_run(_run_args(tmp_path, speex_ns="auto")) == 0
    assert seen["speex_ns"] is False and "WITHOUT Speex" in capsys.readouterr().err
    scores = json.loads((tmp_path / "out" / "scores.json").read_text())
    assert scores["meta"]["settings"]["speex_ns"] is False
    assert "Speex noise suppression: OFF" in (tmp_path / "out" / "report.md").read_text()
    monkeypatch.setattr(mw, "speex_available", lambda: True)
    assert mw.cmd_run(_run_args(tmp_path, speex_ns="auto")) == 0
    assert seen["speex_ns"] is True
    assert json.loads((tmp_path / "out" / "scores.json").read_text())["meta"]["settings"]["speex_ns"] is True


# ------------------------------------------------------------------ the wake-time energy gate arm (no model)

def test_gate_floor_and_window_match_the_daemon():
    src = (REPO / "scripts" / "setup" / "zoe_voice_daemon.py").read_text()
    assert f'_float_env("WAKE_ENERGY_FLOOR", {mw.GATE_FLOOR})' in src
    assert f"_WAKE_GATE_CHUNKS = {mw.GATE_CHUNKS} " in src


def test_chunk_rms_removes_the_mean_and_window_loudest_looks_back_twenty_chunks():
    np = pytest.importorskip("numpy")
    quiet = np.full(mw.CHUNK, 400.0)                                  # DC only: silent
    loud = 1000.0 * np.sign(np.sin(2 * np.pi * 400 * np.arange(mw.CHUNK) / mw.SR)) + 400.0
    rms = mw.chunk_rms(np.concatenate([loud] + [quiet] * 25))
    assert rms[0] == pytest.approx(1000.0, rel=0.01) and max(rms[1:]) < 1.0
    assert mw.window_loudest(rms, 19) == pytest.approx(1000.0, rel=0.01)   # chunks 0..19
    assert mw.window_loudest(rms, 20) < 1.0                                # chunks 1..20: the loud one has left
    assert mw.window_loudest(rms, -3) == 0.0                               # a fire inside the zero lead


GATE_LOG = [
    line("2026-11-20 09:00:00", "Wake word detected! Notifying Jetson and waking screen..."),
    line("2026-11-20 09:00:03", "Recorded command: duration=3.20s chunks=40 stop=silence"),
    line("2026-11-20 09:00:05", "turn_stream TTFA=0.90s len=12 utt=0123456789ab"),
    line("2026-11-20 10:00:00", "Wake word detected! Notifying Jetson and waking screen..."),
    line("2026-11-20 10:00:03", "Recorded command: duration=4.64s chunks=58 stop=silence"),
    line("2026-11-20 10:00:04", "Empty transcript with no audio — retry chime."),
    line("2026-11-20 11:00:00", "Orb-tap activation received — triggering wake sequence"),
    line("2026-11-20 11:00:00", "Wake word detected! Notifying Jetson and waking screen..."),
    line("2026-11-20 11:00:03", "Recorded command: duration=2.40s chunks=30 stop=silence"),
    line("2026-11-20 11:00:04", "Empty transcript with no audio — retry chime."),
]


def test_live_wake_levels_split_heard_from_empty_and_skip_orb_taps(tmp_path):
    np = pytest.importorskip("numpy")
    for name, secs, ts in (("20261120-090004_000.wav", 3.20, dt.datetime(2026, 11, 20, 9, 0, 4)),
                           ("20261120-100004_000.wav", 4.64, dt.datetime(2026, 11, 20, 10, 0, 4)),
                           ("20261120-110004_000.wav", 2.40, dt.datetime(2026, 11, 20, 11, 0, 4))):
        _tone_wav(tmp_path / name, secs, ts)
    level = {"090004": 3000.0, "100004": 40.0, "110004": 40.0}

    def loader(path):
        amp = next(v for k, v in level.items() if k in path)
        return amp * np.sign(np.sin(np.arange(4 * mw.SR)))
    wakes = mw.live_wake_levels(GATE_LOG, [str(tmp_path)], since=dt.datetime(2026, 11, 1), loader=loader)
    assert [(w["outcome"], round(w["loud"], -1)) for w in wakes] == [("turn", 3000.0), ("empty", 40.0)]   # no orb row
    rows = {r["floor"]: r for r in mw.live_gate_table(wakes, (20.0, 550.0, 5000.0))}
    assert (rows[550.0]["heard_blocked"], rows[550.0]["empty_blocked"]) == (0, 1)
    assert (rows[20.0]["empty_blocked"], rows[5000.0]["heard_blocked"]) == (0, 1)       # controls on both sides
    assert mw.live_wake_levels(GATE_LOG, [str(tmp_path)], since=dt.datetime(2026, 11, 21), loader=loader) == []


def test_replay_gate_blocks_only_wakes_fired_on_a_quiet_window():
    np = pytest.importorskip("numpy")
    lead = 25                                                           # 2.0 s of zero lead, in frames
    frames = [0.0] * (lead + 60)
    for i in (lead + 20, lead + 21, lead + 22):
        frames[i] = 0.9
    audio = {"quiet.wav": np.random.default_rng(0).normal(0, 40, 60 * mw.CHUNK),
             "loud.wav": np.random.default_rng(0).normal(0, 3000, 60 * mw.CHUNK)}
    clips = [dict(set="omi", path=p, seconds=4.8, frames=frames) for p in ("quiet.wav", "loud.wav", "gone.wav")]
    live = dict(mw.LIVE, threshold=0.5)

    def loader(path):
        return audio[path]                                              # gone.wav raises KeyError: unreadable
    t = mw.replay_gate_table(clips, floor=550.0, live=live, lead_s=2.0, loader=loader)["omi"]
    assert (t["wakes"], t["gated_wakes"], t["unreadable"]) == (3, 2, 1)     # quiet blocked; loud + unreadable kept
    assert t["gated_per_hour"] == pytest.approx(2 / (3 * 4.8 / 3600))
    open_gate = mw.replay_gate_table(clips, floor=0.0, live=live, lead_s=2.0, loader=loader)["omi"]
    assert open_gate["gated_wakes"] == 3                                    # control: a floor of 0 blocks nothing
    md = mw.render_gate(mw.live_gate_table([]), [], {"omi": t}, floor=550.0, threshold=0.5)
    assert "| omi | 3 | 0.00 | 3 |" in md and "| 2 |" in md


def test_replay_gate_applies_the_interval_then_the_energy_check_and_a_blocked_fire_does_not_start_it():
    """The daemon's order: minimum interval (against the last ACCEPTED wake), then the energy gate, and only an accepted
    wake sets the interval. A quiet fire followed 1.6 s later by a loud confirmation must therefore still count one
    gated wake. Negative control run: the gate applied after the interval had been started by every fire (the old
    replay: gate filtered the finished wake list) -> gated_wakes was 0 and this test failed."""
    np = pytest.importorskip("numpy")
    lead = 25
    frames = [0.0] * (lead + 60)
    for i in (lead + 20, lead + 21, lead + 22, lead + 40, lead + 41, lead + 42):   # fires 1.6 s apart (< 5 s interval)
        frames[i] = 0.9
    rng = np.random.default_rng(0)
    audio = np.concatenate([rng.normal(0, 40, 30 * mw.CHUNK), rng.normal(0, 3000, 30 * mw.CHUNK)])
    clips = [dict(set="omi", path="a.wav", seconds=4.8, frames=frames)]
    live = dict(mw.LIVE, threshold=0.5)
    t = mw.replay_gate_table(clips, floor=550.0, live=live, lead_s=2.0, loader=lambda p: audio)["omi"]
    assert t["wakes"] == 1                    # ungated: the first fire starts the interval, the second is refused
    assert t["gated_wakes"] == 1              # gated: the quiet first fire is blocked and starts nothing; the loud one counts
    assert mw.confirmed_wakes(frames, 0.5, accept=lambda i: i >= lead + 40) == [pytest.approx((lead + 42) * mw.FRAME_S)]


def test_a_vad_arm_is_shown_in_both_report_paths_and_qualifies_the_recommendation(tmp_path, capsys):
    """build_report (run) and cmd_report (re-render a saved run) both name the VAD gate and say what the numbers do and
    do not show; a run without it shows neither. Negative control run: build_report's vad_threshold ignored -> the
    banner and caveat assertions failed."""
    clips = [dict(set="positive", path=f"p{i}", seconds=1.0, frames=[0.9] * 20) for i in range(300)] + \
            [dict(set="tv", path="t", seconds=1.0, frames=[0.0] * 20)]
    _r, _rec, plain = mw.build_report(clips, live=mw.LIVE, frr_budget=0.05)
    assert "VAD" not in plain
    _r, _rec, md = mw.build_report(clips, live=mw.LIVE, frr_budget=0.05, vad_threshold=0.5)
    assert "VAD arm" in md and "does not run this gate" in md and "do not show the panel's own" in md
    assert md.index("### Recommendation") < md.index("Read the recommendation above with care")
    p = tmp_path / "scores.json"
    p.write_text(json.dumps(dict(meta=dict(settings=dict(vad_threshold=0.5)), clips=clips)))
    unset = dict(threshold=None, confirm_count=None, confirm_window=None, min_interval=None, frr_budget=None)
    assert mw.cmd_report(SimpleNamespace(scores=str(p), no_nearmiss=True, voice_log=None, since=None, **unset)) == 0
    out = capsys.readouterr().out
    assert "VAD arm" in out and "do not show the panel's own" in out


def test_scorer_passes_the_vad_arm_only_when_asked(tmp_path):
    mw.OwwScorer(tmp_path / "m.onnx", tmp_path, model_factory=_FakeModel, vad_threshold=0.5)
    assert _FakeModel.instances[-1].kw["vad_threshold"] == 0.5
    mw.OwwScorer(tmp_path / "m.onnx", tmp_path, model_factory=_FakeModel)
    assert "vad_threshold" not in _FakeModel.instances[-1].kw


def test_synthetic_classes_separate_at_the_shipped_floor_and_not_at_a_wrong_one(capsys):
    """The gate arm's near-silence negative class (generated, no recordings). Controls: a floor at 0 blocks no
    near-silence and a floor above the quietest phrase blocks a quiet phrase - both turn the verdict red, so the
    verdict is not vacuous. Negative control run: GATE_FLOOR set to 3000 in measure_wake.py -> this test failed."""
    pytest.importorskip("numpy")
    rows = mw.synthetic_gate_rows(mw.GATE_FLOOR)
    sil = [r for r in rows if r["cls"] == "near_silence"]
    phr = [r for r in rows if r["cls"] == "quiet_phrase"]
    assert sil and phr and mw.synthetic_verdict(rows)
    assert max(r["loud_max"] for r in sil) == pytest.approx(273.0, rel=0.02)     # the loudest silent wake logged
    assert min(r["loud_min"] for r in phr) == pytest.approx(694.0, rel=0.02)     # 10 dB under the quietest real wake
    assert not mw.synthetic_verdict(mw.synthetic_gate_rows(0.0))
    assert not mw.synthetic_verdict(mw.synthetic_gate_rows(1000.0))
    assert mw.main(["gate", "--synthetic-only"]) == 0
    assert "Verdict: PASS" in capsys.readouterr().out
    assert mw.main(["gate", "--synthetic-only", "--floor", "1000"]) == 1
