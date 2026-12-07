"""The router self-train loop: the manual / rehearsal GPU window (gpu_train_window.py) and the night window's two halves.

Everything external is injected (systemctl, sudo, health, clocks, locks), so nothing here stops a service, touches a
lock under /tmp, starts a trainer or reads the real clock. Pins:
  * every guard refuses BEFORE anything is stopped (and an unknown answer is a refusal)
  * the stop -> compact -> train -> restore order, and that the restore runs when training fails
  * the measured restore order: stop speech, compact, brain (4 tries, re-compact), THEN speech
  * a brain that does not come back is a LOUD non-zero failure
  * device choice (auto / gpu / cpu) and --rehearse (a few steps, nothing exported, scored or promoted)
  * --night-train (inside the sleep) stops/starts nothing, promotes nothing, leaves pending.json
  * --finish-pending (after the restore) runs the UNCHANGED ratchet on what the sleep scored
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
MAINT = REPO / "scripts" / "maintenance"
SYSTEMD = REPO / "scripts" / "setup" / "systemd"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod          # @dataclass resolves annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(MAINT))
gw = _load("gpu_train_window", MAINT / "gpu_train_window.py")
rs = _load("router_selftrain", MAINT / "router_selftrain.py")

NIGHT = datetime(2026, 12, 2, 23, 35)
BRAIN, KOKORO = gw.BRAIN_UNIT, gw.KOKORO_UNIT


# --------------------------------------------------------------------------------------------------- fakes
class FakeHost:
    """Records every systemctl / sudo call in order; brain health is scripted."""

    def __init__(self, *, active=(BRAIN, KOKORO), sudo_ok=True, compact_ok=True, brain_up_on_start=1, kokoro_ok=True):
        self.active = set(active)
        self.calls: list = []
        self.sudo_ok, self.compact_ok = sudo_ok, compact_ok
        self.brain_up_on_start = brain_up_on_start      # the Nth brain start (1-based) is the first that works; 0 = never
        self.brain_starts = 0
        self.kokoro_ok = kokoro_ok
        self.brain_healthy_now = BRAIN in self.active
        self.kokoro_healthy_now = KOKORO in self.active
        self.now = 0.0

    def systemctl(self, *args, check=False):
        self.calls.append(("systemctl", *args))
        verb, unit = args[0], args[-1]
        if verb == "is-active":
            return SimpleNamespace(returncode=0 if unit in self.active else 3)
        if verb == "stop":
            self.active.discard(unit)
            if unit == BRAIN:
                self.brain_healthy_now = False
            if unit == KOKORO:
                self.kokoro_healthy_now = False
        elif verb == "start":
            self.active.add(unit)
            if unit == BRAIN:
                self.brain_starts += 1
                self.brain_healthy_now = bool(self.brain_up_on_start) and self.brain_starts >= self.brain_up_on_start
            if unit == KOKORO:
                self.kokoro_healthy_now = self.kokoro_ok
        return SimpleNamespace(returncode=0)

    def run(self, cmd, timeout=120):
        if cmd[:3] == ["sudo", "-n", "true"]:
            return (0 if self.sudo_ok else 1), ""
        self.calls.append(("compact",))
        return (0 if self.compact_ok else 1), ""

    def healthy(self, url):
        if url == gw.BRAIN_HEALTH:
            return self.brain_healthy_now
        if url == gw.KOKORO_HEALTH:
            return self.kokoro_healthy_now
        return False

    def sleep(self, s):
        self.now += s

    def clock(self):
        self.now += 1.0
        return self.now

    def window(self, tmp_path, **kw):
        return gw.GpuWindow(marker=tmp_path / "gpu_window_open.json", systemctl=self.systemctl, run=self.run,
                            healthy=self.healthy, sleep=self.sleep, clock=self.clock, log=lambda m: None,
                            compact_cmd="echo compact", **kw)

    def mutations(self):
        return [c for c in self.calls if c[0] == "compact" or c[1] in ("stop", "start")]


def _label(c):
    return "compact" if c[0] == "compact" else f"{c[1]} {c[-1].split('.')[0]}"


# --------------------------------------------------------------------------------------------------- clock
def test_band_conflict_pins_the_night_band():
    s = datetime(2026, 12, 2, 23, 30)
    assert gw.band_conflict(s, datetime(2026, 12, 3, 1, 50)) is None            # ends exactly at the band's start
    assert gw.band_conflict(s, datetime(2026, 12, 3, 1, 51)) is not None
    assert gw.band_conflict(s, datetime(2026, 12, 3, 3, 0)) is not None         # the night window
    assert gw.band_conflict(datetime(2026, 12, 3, 5, 0), datetime(2026, 12, 3, 6, 0)) is None
    assert gw.band_conflict(datetime(2026, 12, 3, 12, 0), datetime(2026, 12, 3, 12, 30)) is None   # a daytime rehearsal


def test_plan_clock_scheduled_slot():
    c = gw.plan_clock(NIGHT, end_by="01:50", planned_min=120, voice_margin_min=20)
    assert c.end_by == datetime(2026, 12, 3, 1, 50) and c.voice_back_by == datetime(2026, 12, 3, 1, 30)
    # the trainer is stopped RESTORE_BUDGET_S before voice must be back
    assert c.train_budget_s(NIGHT) == pytest.approx((115 * 60) - gw.RESTORE_BUDGET_S)
    assert not c.expired(datetime(2026, 12, 3, 1, 49)) and c.expired(datetime(2026, 12, 3, 1, 50))


def test_plan_clock_refuses_an_end_by_far_in_the_future():
    with pytest.raises(gw.GuardRefusal):
        gw.plan_clock(datetime(2026, 12, 2, 12, 0), end_by="23:30", planned_min=120)


def test_manual_run_has_no_wall_clock_end_by_but_a_planned_length():
    c = gw.plan_clock(datetime(2026, 12, 2, 12, 0), end_by=None, planned_min=30)
    assert c.end_by == datetime(2026, 12, 2, 12, 30) and c.voice_back_by == datetime(2026, 12, 2, 12, 10)


# --------------------------------------------------------------------------------------------------- guards
def _probes(**over):
    base = dict(unit_active=lambda u: False, voice_busy=lambda: False, deploy_busy=lambda: False, pgrep=lambda p: False,
                brain_healthy=lambda: True, zoe_data=lambda: {"last_voice_turn_age_s": 3600.0}, marker_exists=lambda: False)
    base.update(over)
    return gw.Probes(**base)


def _clock():
    return gw.plan_clock(NIGHT, end_by="01:50", planned_min=120, voice_margin_min=20)


def test_all_clear_passes():
    gw.check_guards(_clock(), _probes(), now=NIGHT, log=lambda m: None)


@pytest.mark.parametrize("planned, margin", [("REHEARSE_PLANNED_MIN", "REHEARSE_VOICE_MARGIN_MIN"), ("GPU_PLANNED_MIN", "VOICE_MARGIN_MIN")])
def test_the_rehearsal_and_manual_windows_pass_the_real_guards(planned, margin):
    """The rehearsal test below replaces check_guards, so it could not see that the rehearsal's own clock no longer fitted:
    once the restore reserve covered every brain try, 45 planned minutes left 19 of training and EVERY --rehearse refused.
    Here the REAL plan_clock and the REAL check_guards run with healthy, idle probes on the constants main() uses.
    Control in-test: the old 45-minute rehearsal plan is refused by the same guard."""
    day = datetime(2026, 12, 3, 12, 0)
    probes = _probes()
    clock = gw.plan_clock(day, end_by=None, planned_min=getattr(rs, planned), voice_margin_min=getattr(rs, margin))
    gw.check_guards(clock, probes, now=day, log=lambda m: None)                       # raises SystemExit if it does not fit
    assert clock.train_budget_s(day) >= 20 * 60 + 5 * 60, "at least five minutes of slack over the guard's floor"
    old = gw.plan_clock(day, end_by=None, planned_min=45, voice_margin_min=rs.REHEARSE_VOICE_MARGIN_MIN)
    with pytest.raises(SystemExit) as ei:
        gw.check_guards(old, probes, now=day, log=lambda m: None)
    assert "training budget" in str(ei.value)


@pytest.mark.parametrize("over", [
    {"unit_active": lambda u: u == gw.NIGHT_UNIT},                       # night window running
    {"marker_exists": lambda: True},                                     # night window marker present
    {"unit_active": lambda u: u == "zoe-router-retrain.service"},        # the struggle retrain also stops the brain
    {"unit_active": lambda u: u == "zoe-voice-regression.service"},
    {"voice_busy": lambda: True},                                        # night_busy.sh voice: window due / replay slot / daytime
    {"voice_busy": lambda: None},                                        # unknown is a refusal
    {"deploy_busy": lambda: True},
    {"deploy_busy": lambda: None},
    {"pgrep": lambda pat: "land_voice_pr" in pat},                       # a voice landing
    {"pgrep": lambda pat: "voice_regression_probe" in pat},              # the harness
    {"brain_healthy": lambda: False},
    {"zoe_data": lambda: None},                                          # cannot tell whether the household is talking
    {"zoe_data": lambda: {"last_voice_turn_age_s": 60.0}},               # spoke a minute ago
])
def test_each_guard_refuses_and_nothing_is_stopped(over, monkeypatch):
    host = FakeHost()
    # the host is the ONLY door to systemd and to the shell here: the module's own helpers are pointed at it, and the unit probe goes through it, so a guard (or a
    # probe) that tried to stop, start or compact anything would land in host.calls. (Before 2026-12-01 `host` never reached the code and this assertion was vacuous.)
    monkeypatch.setattr(gw, "_systemctl", host.systemctl)
    monkeypatch.setattr(gw, "_run", lambda cmd, timeout=120: (1, "") if cmd[:1] == ["pgrep"] else host.run(cmd, timeout))
    scripted = over.get("unit_active", lambda u: False)
    over = {**over, "unit_active": lambda u: (host.systemctl("is-active", "--quiet", u), scripted(u))[1]}     # the verdict stays the case's; the call goes through the host
    with pytest.raises(gw.GuardRefusal):
        gw.check_guards(_clock(), _probes(**over), now=NIGHT, log=lambda m: None)
    assert any(c[:2] == ("systemctl", "is-active") for c in host.calls), "the host WAS reached: the guards probed the units through it"
    assert host.mutations() == []          # nothing stopped, started or compacted: the window was never entered


def test_the_no_stop_assertion_can_fail_a_guard_that_stops_a_unit_is_seen(monkeypatch):
    """Control kept in the suite: the same wiring, with a guard that DOES stop the brain, shows up in mutations()."""
    host = FakeHost()
    monkeypatch.setattr(gw, "_systemctl", host.systemctl)
    real = gw.band_conflict
    monkeypatch.setattr(gw, "band_conflict", lambda *a, **k: (gw._systemctl("stop", gw.BRAIN_UNIT), real(*a, **k))[1])
    with pytest.raises(gw.GuardRefusal):
        gw.check_guards(_clock(), _probes(brain_healthy=lambda: False), now=NIGHT, log=lambda m: None)
    assert host.mutations() == [("systemctl", "stop", gw.BRAIN_UNIT)]


def test_unknown_voice_turn_age_is_not_a_refusal():
    gw.check_guards(_clock(), _probes(zoe_data=lambda: {"last_voice_turn_age_s": None}), now=NIGHT, log=lambda m: None)


def test_guard_refuses_a_run_that_would_cross_the_night_window():
    late = gw.plan_clock(datetime(2026, 12, 3, 0, 30), end_by="03:30", planned_min=120)
    with pytest.raises(gw.GuardRefusal):
        gw.check_guards(late, _probes(), now=datetime(2026, 12, 3, 0, 30), log=lambda m: None)


def test_guard_refuses_when_too_little_training_budget_is_left():
    now = datetime(2026, 12, 3, 1, 5)
    c = gw.plan_clock(now, end_by="01:50", planned_min=120, voice_margin_min=20)
    with pytest.raises(gw.GuardRefusal):
        gw.check_guards(c, _probes(), now=now, log=lambda m: None)


def test_held_lock_refuses(tmp_path):
    import fcntl
    held = tmp_path / "harness.lock"
    fd = gw.os.open(str(held), gw.os.O_CREAT | gw.os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(gw.GuardRefusal):
            with gw.HeldLocks(paths=(str(held), str(tmp_path / "lane.lock"))):
                pytest.fail("entered with a lock held elsewhere")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        gw.os.close(fd)
    with gw.HeldLocks(paths=(str(held), str(tmp_path / "lane.lock"))):      # free again
        pass


# --------------------------------------------------------------------------------------------------- the window
def test_open_and_restore_order(tmp_path):
    host = FakeHost()
    with host.window(tmp_path):
        assert [_label(c) for c in host.mutations()] == ["stop kokoro-tts", "stop llama-server", "compact"]
        assert (tmp_path / "gpu_window_open.json").exists()
    assert [_label(c) for c in host.mutations()] == [
        "stop kokoro-tts", "stop llama-server", "compact",        # open
        "stop kokoro-tts", "compact", "start llama-server",       # restore: speech off, compact, brain ...
        "start kokoro-tts"]                                       # ... THEN speech
    assert not (tmp_path / "gpu_window_open.json").exists()       # a verified restore removes the marker


def test_training_failure_still_restores_in_the_right_order(tmp_path):
    host = FakeHost()
    with pytest.raises(RuntimeError, match="trainer died"):
        with host.window(tmp_path):
            raise RuntimeError("trainer died")
    labels = [_label(c) for c in host.mutations()]
    assert labels[-4:] == ["stop kokoro-tts", "compact", "start llama-server", "start kokoro-tts"]
    assert host.brain_healthy_now and host.kokoro_healthy_now and not (tmp_path / "gpu_window_open.json").exists()


def test_sigterm_style_systemexit_also_restores(tmp_path):
    host = FakeHost()
    with pytest.raises(SystemExit):
        with host.window(tmp_path):
            raise SystemExit("ABORT: received signal 15")
    assert host.brain_healthy_now and host.kokoro_healthy_now


def test_brain_gets_four_tries_with_a_compaction_before_each(tmp_path):
    host = FakeHost(brain_up_on_start=3)
    with host.window(tmp_path):
        pass
    labels = [_label(c) for c in host.mutations()][3:]
    assert labels[:1] == ["stop kokoro-tts"]
    assert labels.count("start llama-server") == 3 and labels.count("compact") == 3
    for i, l in enumerate(labels):                      # every brain start is immediately preceded by a compaction
        if l == "start llama-server":
            assert labels[i - 1] == "compact"
    assert labels[-1] == "start kokoro-tts" and host.brain_healthy_now


def test_brain_that_never_comes_back_fails_loud_and_never_starts_speech(tmp_path):
    host = FakeHost(brain_up_on_start=0)
    logs: list = []
    w = gw.GpuWindow(marker=tmp_path / "m.json", systemctl=host.systemctl, run=host.run, healthy=host.healthy,
                     sleep=host.sleep, clock=host.clock, log=logs.append, compact_cmd="x")
    with pytest.raises(gw.RestoreFailed) as ei:
        with w:
            pass
    assert isinstance(ei.value, SystemExit) and ei.value.code not in (0, None)
    assert "ALARM" in str(ei.value) and any("ALARM" in l for l in logs)
    assert host.brain_starts == gw.BRAIN_TRIES
    assert ("systemctl", "start", KOKORO) not in host.calls        # speech is not started on top of a dead brain
    assert (tmp_path / "m.json").exists()                          # marker stays, so --recover retries


def test_restore_failure_does_not_hide_behind_the_original_error(tmp_path):
    host = FakeHost(brain_up_on_start=0)
    with pytest.raises(gw.RestoreFailed):
        with host.window(tmp_path):
            raise RuntimeError("trainer died")


def test_no_passwordless_sudo_stops_nothing(tmp_path):
    host = FakeHost(sudo_ok=False)
    with pytest.raises(gw.WindowUnavailable):
        with host.window(tmp_path):
            pytest.fail("window opened without sudo")
    assert host.mutations() == []
    assert not (tmp_path / "gpu_window_open.json").exists()


def test_failed_compaction_restores_everything_it_stopped(tmp_path):
    host = FakeHost(compact_ok=False)
    with pytest.raises(gw.WindowUnavailable):
        with host.window(tmp_path):
            pytest.fail("window opened without compaction")
    assert host.brain_healthy_now and host.kokoro_healthy_now


def test_kokoro_that_was_not_running_is_not_started(tmp_path):
    host = FakeHost(active=(BRAIN,))
    with host.window(tmp_path):
        pass
    assert ("systemctl", "start", KOKORO) not in host.calls


def test_held_timers_are_stopped_then_started_last(tmp_path):
    host = FakeHost(active=(BRAIN, KOKORO, "zoe-health.timer"))
    with host.window(tmp_path, hold_timers=("zoe-health.timer",)):
        pass
    labels = [_label(c) for c in host.mutations()]
    assert labels[0] == "stop zoe-health" and labels[-1] == "start zoe-health"
    assert labels.index("start kokoro-tts") < labels.index("start zoe-health")


def test_recover_from_marker_restores_a_killed_window(tmp_path):
    host = FakeHost(active=())
    marker = tmp_path / "m.json"
    marker.write_text('{"kokoro_was_active": true, "held_timers": []}')
    ok = gw.recover_from_marker(marker, systemctl=host.systemctl, run=host.run, healthy=host.healthy, sleep=host.sleep,
                                clock=host.clock, log=lambda m: None, compact_cmd="x")
    assert ok is True and host.brain_healthy_now and host.kokoro_healthy_now and not marker.exists()
    assert gw.recover_from_marker(marker) is None            # nothing owed when there is no marker


def test_the_compaction_command_is_the_shared_one():
    assert gw.compact_script() == "sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory"
    src = (MAINT / "gpu_train_window.py").read_text()
    assert "from zmb.bakeoff import COMPACT_DROP" in src
    assert src.count("echo 3 > /proc/sys/vm/drop_caches") == 1   # only the operator hint in the ALARM text, never a second command


# --------------------------------------------------------------------------------------------------- device choice
def _probe(ok, why="x"):
    return lambda: (ok, why)


def test_auto_picks_gpu_when_usable_else_cpu():
    assert rs.choose_device("auto", probe=_probe(True))[0] == "gpu"
    dev, why = rs.choose_device("auto", probe=_probe(False, "no cuda"))
    assert dev == "cpu" and "CPU fallback" in why


def test_gpu_requested_but_unavailable_aborts():
    with pytest.raises(SystemExit):
        rs.choose_device("gpu", probe=_probe(False))


def test_cpu_requested_manually_is_honoured_without_probing():
    def boom():
        raise AssertionError("must not probe")
    assert rs.choose_device("cpu", probe=boom)[0] == "cpu"


def test_unknown_device_aborts():
    with pytest.raises(SystemExit):
        rs.choose_device("tpu", probe=_probe(True))


def test_the_default_device_probe_is_looked_up_at_call_time(monkeypatch):
    monkeypatch.setattr(rs, "gpu_usable", lambda *a, **k: (True, "patched"))
    assert rs.choose_device("auto") == ("gpu", "patched")


class _NoTty:
    def isatty(self):
        return False

    def write(self, s):
        return len(s)

    def flush(self):
        pass


def test_an_unattended_cpu_run_is_refused_inside_the_night_band(argv, monkeypatch, tmp_path):
    """zoe-data's weekly in-process job (Sat 01:00) shares the flag with the night stage: with no usable GPU it would otherwise start a ~10 h CPU round beside the window."""
    class At01(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 5, 1, 0)
    monkeypatch.setattr(rs, "datetime", At01)
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "none.json")
    monkeypatch.setattr(rs, "gpu_usable", lambda *a, **k: (False, "no cuda"))
    monkeypatch.setattr(rs.sys, "stdout", _NoTty())
    monkeypatch.setattr(rs, "preflight", lambda *a, **k: pytest.fail("refused runs must not reach the pre-flight"))
    argv()
    with pytest.raises(SystemExit) as ei:
        rs.main()
    assert "unattended CPU training" in str(ei.value)


def test_trainer_command_gpu_vs_cpu(tmp_path):
    g = rs.trainer_command("gpu", tmp_path / "m.jsonl", tmp_path / "run", max_steps=8)
    assert "--require-gpu" in g and "--cpu" not in g
    assert g[g.index("--batch") + 1] == "8" and g[g.index("--accum") + 1] == "2"
    assert g[g.index("--max-steps") + 1] == "8"
    c = rs.trainer_command("cpu", tmp_path / "m.jsonl", tmp_path / "run")
    assert "--cpu" in c and "--require-gpu" not in c and "--max-steps" not in c and "--batch" not in c


# --------------------------------------------------------------------------------------------------- train() end to end (fakes)
@pytest.fixture
def gpu_train_env(tmp_path, monkeypatch):
    host = FakeHost()
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "gpu_window_open.json")
    monkeypatch.setattr(rs, "SELFTRAIN_DIR", tmp_path / "st")
    monkeypatch.setattr(rs, "mem_available_mb", lambda: 6000)
    monkeypatch.setattr(gw, "check_guards", lambda *a, **k: None)
    monkeypatch.setattr(gw, "HeldLocks", lambda *a, **k: __import__("contextlib").nullcontext())
    real = gw.GpuWindow
    monkeypatch.setattr(gw, "GpuWindow", lambda **kw: real(systemctl=host.systemctl, run=host.run, healthy=host.healthy,
                                                           sleep=host.sleep, clock=host.clock, compact_cmd="x", **kw))
    return host


def _train_clock():
    return gw.RunClock(start=datetime.now(), end_by=datetime.now() + timedelta(hours=2),
                       voice_back_by=datetime.now() + timedelta(minutes=100))


def test_train_gpu_failure_restores_brain_and_speech_and_exits_non_zero(gpu_train_env, monkeypatch, tmp_path):
    host = gpu_train_env
    seen: list = []

    def boom(cmd, timeout_s=None):
        seen.append([_label(c) for c in host.mutations()])          # what was done BEFORE the trainer started
        raise SystemExit("ABORT: training failed rc=1")
    monkeypatch.setattr(rs, "run_trainer", boom)
    with pytest.raises(SystemExit) as ei:
        rs.train(tmp_path / "m.jsonl", "S", {}, device="gpu", clock=_train_clock())
    assert "training failed" in str(ei.value)
    assert seen == [["stop kokoro-tts", "stop llama-server", "compact"]]
    assert [_label(c) for c in host.mutations()][3:] == ["stop kokoro-tts", "compact", "start llama-server", "start kokoro-tts"]
    assert host.brain_healthy_now and host.kokoro_healthy_now


def test_train_gpu_window_that_cannot_open_falls_back_to_cpu_only_when_allowed(gpu_train_env, monkeypatch, tmp_path):
    host = gpu_train_env
    host.sudo_ok = False
    calls: list = []

    def fake_trainer(cmd, timeout_s=None):
        calls.append(cmd)
        (rs.SELFTRAIN_DIR / "work" / "run_S" / "merged").mkdir(parents=True, exist_ok=True)
        return 1.0
    monkeypatch.setattr(rs, "run_trainer", fake_trainer)
    monkeypatch.setattr(rs, "unit_active", lambda u: False)
    with pytest.raises(SystemExit):
        rs.train(tmp_path / "m.jsonl", "S", {}, device="gpu", clock=_train_clock(), allow_cpu_fallback=False)
    assert calls == []
    # a fallback is only taken when the ten-hour CPU round fits the clock (test_the_cpu_fallback_is_refused_...): a long clock here
    now = datetime.now()
    long_clock = gw.RunClock(start=now, end_by=now + timedelta(hours=14), voice_back_by=now + timedelta(hours=13))
    out = rs.train(tmp_path / "m.jsonl", "S", {}, device="gpu", clock=long_clock, allow_cpu_fallback=True)
    assert "--cpu" in calls[0] and "--require-gpu" not in calls[0] and out.name == "merged"


def test_train_gpu_trainer_is_capped_by_the_voice_back_deadline(gpu_train_env, monkeypatch, tmp_path):
    got: dict = {}

    def fake_trainer(cmd, timeout_s=None):
        got["t"] = timeout_s
        (rs.SELFTRAIN_DIR / "work" / "run_S" / "merged").mkdir(parents=True, exist_ok=True)
        return 1.0
    monkeypatch.setattr(rs, "run_trainer", fake_trainer)
    rs.train(tmp_path / "m.jsonl", "S", {}, device="gpu", clock=_train_clock())
    assert 0 < got["t"] <= 100 * 60 - gw.RESTORE_BUDGET_S + 5


def test_train_gpu_refuses_without_a_clock(gpu_train_env, tmp_path):
    with pytest.raises(SystemExit):
        rs.train(tmp_path / "m.jsonl", "S", {}, device="gpu", clock=None)
    assert gpu_train_env.mutations() == []


# --------------------------------------------------------------------------------------------------- main(): flag, rehearsal, caps
@pytest.fixture
def argv(monkeypatch):
    import signal
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}

    def setv(*a):
        monkeypatch.setattr(sys, "argv", ["router_selftrain.py", *a])
    yield setv
    for s, h in old.items():
        signal.signal(s, h)


def test_flag_values():
    assert rs.scheduled_flag_on({"ZOE_ROUTER_SELFTRAIN": "on"}) and rs.scheduled_flag_on({"ZOE_ROUTER_SELFTRAIN": "1"})
    assert not rs.scheduled_flag_on({}) and not rs.scheduled_flag_on({"ZOE_ROUTER_SELFTRAIN": "off"})


def test_a_manual_gpu_run_refuses_before_stopping_anything_when_a_guard_says_no(argv, monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "none.json")
    monkeypatch.setattr(rs, "gpu_usable", lambda *a, **k: (True, "ok"))

    def refuse(clock, *a, **k):
        raise gw.GuardRefusal("ABORT (guard): the night window is due")
    monkeypatch.setattr(gw, "check_guards", refuse)
    monkeypatch.setattr(rs, "preflight", lambda *a, **k: pytest.fail("guards must refuse BEFORE the pre-flight measurement"))
    monkeypatch.setattr(rs, "systemctl", lambda *a, **k: pytest.fail("a refused run must not touch a service"))
    argv("--device", "gpu")
    with pytest.raises(SystemExit) as ei:
        rs.main()
    assert "night window" in str(ei.value)


def test_the_night_stages_combine_with_nothing_else(argv):
    for extra in (["--dry-run"], ["--rehearse"], ["--skip-train", "x.gguf"], ["--finish-pending"]):
        argv("--night-train", *extra)
        with pytest.raises(SystemExit):
            rs.main()


def test_the_night_stages_are_noops_while_the_flag_is_off(argv, monkeypatch, tmp_path):
    """Through main(), with a REAL pending candidate on disk (a stub that hid it made this pass with the flag check removed): nothing is locked, touched or decided,
    and the pending file is left byte-for-byte as it was (the script returns before it ever reads it)."""
    monkeypatch.delenv("ZOE_ROUTER_SELFTRAIN", raising=False)
    monkeypatch.setattr(rs, "PENDING", tmp_path / "pending.json")
    rs.write_pending({"stamp": "S1", "created": time.time(), "attempts": 0, "candidate_gguf": str(tmp_path / "cand.gguf")})
    before = rs.PENDING.read_bytes()
    for flag in ("--night-train", "--finish-pending"):
        monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: pytest.fail("must not take the lock when the flag is off"))
        monkeypatch.setattr(rs, "systemctl", lambda *a, **k: pytest.fail("must not touch a service"))
        monkeypatch.setattr(rs, "load_pending", lambda: pytest.fail("must not even read the pending candidate when the flag is off"))
        argv(flag)
        assert rs.main() == 0
    assert rs.PENDING.read_bytes() == before


# --------------------------------------------------------------------------------------------------- the night window's two halves
@pytest.fixture
def night(tmp_path, monkeypatch):
    """--night-train with every side effect replaced; `calls` records what ran and in what order."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "on")
    calls: list = []
    monkeypatch.setattr(rs, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(rs, "SELFTRAIN_DIR", tmp_path / "st")
    monkeypatch.setattr(rs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "unit_active", lambda u: False)                      # the window stopped everything
    monkeypatch.setattr(rs, "mem_available_mb", lambda: 9000)
    monkeypatch.setattr(rs, "free_disk_mb", lambda p: 99999)
    monkeypatch.setattr(rs, "cuda_visible", lambda *a, **k: (True, "CUDA visible"))
    monkeypatch.setattr(rs, "check_candidate", lambda args: (tmp_path / "candidate_X.jsonl", [{"text": "a"}, {"text": "b"}], {}))
    monkeypatch.setattr(rs, "require_warm_start", lambda will_train=True: None)
    monkeypatch.setattr(rs, "build_training_set", lambda c, s: tmp_path / "merged.jsonl")
    served = tmp_path / "served.gguf"
    served.write_bytes(b"GGUF-incumbent")
    monkeypatch.setattr(rs, "SERVED_GGUF", served)

    def fake_trainer(cmd, timeout_s=None):
        calls.append(("train", cmd, timeout_s))
        (Path(cmd[cmd.index("--out") + 1]) / "merged").mkdir(parents=True, exist_ok=True)
        return 31.0
    monkeypatch.setattr(rs, "run_trainer", fake_trainer)
    monkeypatch.setattr(rs, "export_gguf", lambda ck, stamp, journal, out=None: calls.append(("export",)) or (tmp_path / "cand.gguf"))
    scores = iter([rs.EvalScore(86.0, 0.0, 400.0, 81, "inc"), rs.EvalScore(90.0, 0.0, 420.0, 81, "cand")])
    monkeypatch.setattr(rs, "run_eval", lambda gguf, port, out, launch, label, corpus=None: calls.append(("eval", label, port, launch)) or next(scores))
    # nothing the night half may ever touch:
    monkeypatch.setattr(rs, "systemctl", lambda *a, **k: pytest.fail("the night stage must not stop or start a service"))
    monkeypatch.setattr(gw, "GpuWindow", lambda **k: pytest.fail("the night stage must not open its own GPU window"))
    monkeypatch.setattr(gw, "check_guards", lambda *a, **k: pytest.fail("the window's guards are for manual runs: the night stage runs inside the sleep"))
    for name in ("decide_promotion", "deploy", "replay_gate", "scoreboard_append"):
        monkeypatch.setattr(rs, name, lambda *a, _n=name, **k: pytest.fail(f"--night-train must not call {_n}: promotion happens after the restore"))
    return SimpleNamespace(calls=calls, tmp=tmp_path)


def _night_args(budget=3000.0):
    return SimpleNamespace(budget_s=budget, candidate=None)


def test_night_train_trains_exports_scores_and_leaves_a_pending_candidate_without_touching_any_service(night):
    assert rs.night_train(_night_args(3000.0)) == 0
    kinds = [c[0] for c in night.calls]
    assert kinds == ["train", "export", "eval", "eval"]                         # train -> export -> incumbent scratch -> candidate scratch
    _t, cmd, timeout_s = night.calls[0]
    assert "--require-gpu" in cmd and "--cpu" not in cmd and cmd[cmd.index("--batch") + 1] == "8"
    assert timeout_s == 3000.0 - rs.NIGHT_AFTER_TRAIN_RESERVE_S                 # the trainer leaves the export + scoring their share of the budget
    assert [(c[1], c[2], c[3]) for c in night.calls[2:]] == [("incumbent-scratch", rs.SCRATCH_PORT, True), ("candidate", rs.SCRATCH_PORT, True)]
    pend = json.loads(rs.PENDING.read_text())
    assert pend["candidate"]["overall_pct"] == 90.0 and pend["incumbent_scratch"]["overall_pct"] == 86.0 and pend["attempts"] == 0
    assert pend["incumbent_sha256"] == rs.sha256(rs.SERVED_GGUF) and pend["examples"] == 2


def test_night_train_is_a_noop_with_the_flag_off(night, monkeypatch, capsys):
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    assert rs.night_train(_night_args()) == 0 and night.calls == [] and not rs.PENDING.exists()
    assert "NIGHT_JOB router_train SKIPPED" in capsys.readouterr().out               # what the window's report shows


def test_night_train_refuses_outside_a_sleep(night, monkeypatch):
    monkeypatch.setattr(rs, "unit_active", lambda u: u == rs.BRAIN_UNIT)        # the brain is UP: this is not the window's sleep
    with pytest.raises(SystemExit) as ei:
        rs.night_train(_night_args())
    assert "only inside the night window" in str(ei.value) and night.calls == []


@pytest.mark.parametrize("what", ["pending", "no_candidate", "no_cuda", "no_memory", "no_disk", "no_time"])
def test_night_train_that_has_nothing_to_do_is_degraded_not_failed(night, monkeypatch, what):
    args = _night_args()
    if what == "pending":
        rs.write_pending({"stamp": "old", "created": time.time(), "attempts": 0})
    elif what == "no_candidate":
        monkeypatch.setattr(rs, "check_candidate", lambda a: (_ for _ in ()).throw(SystemExit("ABORT: no candidate dataset")))
    elif what == "no_cuda":
        monkeypatch.setattr(rs, "cuda_visible", lambda *a, **k: (False, "no device"))
    elif what == "no_memory":
        monkeypatch.setattr(rs, "mem_available_mb", lambda: 500)
    elif what == "no_disk":                                                     # the manual preflight's free-disk floor holds on the night path too
        seen: list = []
        monkeypatch.setattr(rs, "free_disk_mb", lambda p: seen.append(p) or rs.MIN_FREE_DISK_MB - 1)
    else:
        args = _night_args(rs.NIGHT_AFTER_TRAIN_RESERVE_S + rs.NIGHT_MIN_TRAIN_S - 1)
    assert rs.night_train(args) == 3 and night.calls == []                      # exit 3 = the window reports it `degraded`, never a red night
    if what == "no_disk":                                                       # measured where the checkpoints + export land, before any write
        assert seen and (seen[0] == rs.SELFTRAIN_DIR / "work" or seen[0] in (rs.SELFTRAIN_DIR / "work").parents)


def test_a_stale_pending_candidate_is_dropped_and_a_new_round_starts(night):
    rs.write_pending({"stamp": "old", "created": time.time() - (rs.PENDING_MAX_AGE_H + 1) * 3600, "attempts": 1})
    assert rs.night_train(_night_args()) == 0
    assert json.loads(rs.PENDING.read_text())["stamp"] != "old"


def test_a_training_failure_inside_the_sleep_leaves_nothing_pending_and_exits_non_zero(night, monkeypatch):
    def boom(cmd, timeout_s=None):
        raise SystemExit("ABORT: training failed rc=1")
    monkeypatch.setattr(rs, "run_trainer", boom)
    with pytest.raises(SystemExit):
        rs.night_train(_night_args())
    assert not rs.PENDING.exists()


def _sparse_gguf(path: Path, tag: bytes) -> None:
    """A file that passes validate_gguf (GGUF magic, over the size floor) without writing 50 MB: a sparse file."""
    with open(path, "wb") as f:
        f.write(b"GGUF" + tag)
        f.truncate(rs.MIN_GGUF_BYTES + 16)


@pytest.fixture
def finish(tmp_path, monkeypatch):
    """--finish-pending with the ratchet's real functions but every measurement scripted."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "on")
    served = tmp_path / "served.gguf"
    cand = tmp_path / "cand.gguf"
    for p, tag in ((served, b"A"), (cand, b"B")):
        _sparse_gguf(p, tag)
    monkeypatch.setattr(rs, "SERVED_GGUF", served)
    monkeypatch.setattr(rs, "PENDING", tmp_path / "pending.json")
    monkeypatch.setattr(rs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(rs, "DEPLOY_MARKER", tmp_path / "deploy.json")
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "unit_active", lambda u: True)
    monkeypatch.setattr(rs, "http_ok", lambda url, timeout=5: True)
    monkeypatch.setattr(rs, "systemctl", lambda *a, **k: pytest.fail("--finish-pending never stops a service itself (deploy() restarts the sidecar only)"))
    rs.write_pending({"stamp": "S1", "created": time.time(), "attempts": 0, "candidate_gguf": str(cand), "candidate_dataset": "c.jsonl", "examples": 2,
                      "incumbent_sha256": rs.sha256(served),
                      "incumbent_scratch": asdict(rs.EvalScore(86.0, 0.0, 400.0, 81, "s")), "candidate": asdict(rs.EvalScore(90.0, 0.0, 420.0, 81, "c"))})
    state = SimpleNamespace(live=rs.EvalScore(86.5, 0.0, 380.0, 81, "live"), replay=rs.ReplayVerdict(True, True, "n=20"), deployed=[], board=[], decided=[])
    monkeypatch.setattr(rs, "run_eval", lambda gguf, port, out, launch, label, corpus=None: state.live)
    monkeypatch.setattr(rs, "replay_gate", lambda journal, candidate_gguf=None, **k: state.replay)
    real_decide = rs.decide_promotion
    monkeypatch.setattr(rs, "decide_promotion", lambda inc, cand_, rep: state.decided.append((inc, cand_, rep)) or real_decide(inc, cand_, rep))
    monkeypatch.setattr(rs, "deploy", lambda gguf, stamp, base, journal: state.deployed.append((gguf, stamp, base)) or 0)
    monkeypatch.setattr(rs, "scoreboard_append", lambda row: state.board.append(row))
    return state


def test_finish_with_the_flag_off_evaluates_replays_decides_and_deploys_nothing_and_leaves_the_candidate(finish, monkeypatch):
    """The fixture seeds a real pending candidate that WOULD promote; with the flag off none of the guarded branch may run."""
    monkeypatch.delenv("ZOE_ROUTER_SELFTRAIN", raising=False)
    for name in ("run_eval", "replay_gate", "deploy", "scoreboard_append", "recover"):
        monkeypatch.setattr(rs, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} ran with the flag off"))
    monkeypatch.setattr(rs, "decide_promotion", lambda *a, **k: pytest.fail("the ratchet ran with the flag off"))
    before = rs.PENDING.read_bytes()
    assert rs.finish_pending(SimpleNamespace()) == 0
    assert rs.PENDING.read_bytes() == before and finish.deployed == [] and finish.decided == [] and finish.board == []


def test_finish_promotes_through_the_unchanged_ratchet_and_clears_pending(finish):
    assert rs.finish_pending(SimpleNamespace()) == 0
    inc, cand, rep = finish.decided[0]
    assert (inc.overall_pct, cand.overall_pct, rep.passed) == (86.0, 90.0, True)       # the SCRATCH incumbent scored in the sleep, the candidate, the replay
    assert finish.deployed and finish.deployed[0][2].overall_pct == 86.5                # post-deploy is judged against the LIVE incumbent
    assert finish.board[0]["outcome"] == "promoted" and not rs.PENDING.exists()


def test_a_refused_swap_is_skipped_not_fatal_and_the_night_goes_on(finish, monkeypatch):
    """deploy() raising "ABORT: refusing to deploy" (the swap guard) ends the stage exit 3 with a journalled skip, drops the candidate, never scoreboards a promotion."""
    def refuse(gguf, stamp, base, journal):
        raise SystemExit("ABORT: refusing to deploy \u2014 zoe-data's ZOE_ROUTER_POLICY is not legacy")
    monkeypatch.setattr(rs, "deploy", refuse)
    written = []
    monkeypatch.setattr(rs, "write_journal", lambda j: written.append(dict(j)) or "j")
    assert rs.finish_pending(SimpleNamespace()) == 3
    assert written[-1]["outcome"] == "skipped_swap_refused" and "not legacy" in written[-1]["swap_refused"]
    assert not rs.PENDING.exists() and finish.board == []


def test_any_other_deploy_abort_stays_fatal(finish, monkeypatch):
    def broken(gguf, stamp, base, journal):
        raise SystemExit("ABORT: archived last-known-good is unusable \u2014 x")
    monkeypatch.setattr(rs, "deploy", broken)
    with pytest.raises(SystemExit):
        rs.finish_pending(SimpleNamespace())


@pytest.mark.parametrize("what", ["accuracy", "chat_fp", "replay_failed"])
def test_finish_rejects_when_any_gate_fails_and_deploys_nothing(finish, what):
    if what == "accuracy":
        pend = rs.load_pending()
        pend["candidate"] = asdict(rs.EvalScore(80.0, 0.0, 420.0, 81, "c"))
        rs.write_pending(pend)
    elif what == "chat_fp":
        pend = rs.load_pending()
        pend["candidate"] = asdict(rs.EvalScore(95.0, 3.0, 420.0, 81, "c"))
        rs.write_pending(pend)
    else:
        finish.replay = rs.ReplayVerdict(True, False, "said-vs-did regressed")
    assert rs.finish_pending(SimpleNamespace()) == 0
    assert finish.deployed == [] and finish.board[0]["outcome"] == "rejected" and not rs.PENDING.exists()


def test_a_replay_that_did_not_run_is_not_a_pass_and_keeps_the_candidate_pending(finish):
    finish.replay = rs.ReplayVerdict(False, False, "probe skipped")
    assert rs.finish_pending(SimpleNamespace()) == 3
    assert finish.deployed == [] and finish.decided == [] and rs.load_pending()["attempts"] == 1


def test_a_candidate_whose_replay_never_runs_is_dropped_after_the_attempt_limit(finish):
    finish.replay = rs.ReplayVerdict(False, False, "probe skipped")
    pend = rs.load_pending()
    pend["attempts"] = rs.PENDING_MAX_ATTEMPTS - 1
    rs.write_pending(pend)
    assert rs.finish_pending(SimpleNamespace()) == 3 and not rs.PENDING.exists() and finish.deployed == []


def test_an_inconclusive_rig_decides_nothing(finish):
    finish.live = rs.EvalScore(60.0, 0.0, 380.0, 81, "live")            # the live incumbent disagrees with the scratch one by 26 points
    assert rs.finish_pending(SimpleNamespace()) == 3
    assert finish.decided == [] and finish.deployed == []


def test_a_candidate_scored_against_an_incumbent_that_has_since_changed_is_dropped(finish):
    _sparse_gguf(rs.SERVED_GGUF, b"C")
    assert rs.finish_pending(SimpleNamespace()) == 3 and not rs.PENDING.exists() and finish.decided == []


def test_finish_with_nothing_pending_is_a_noop(finish):
    rs.PENDING.unlink()
    assert rs.finish_pending(SimpleNamespace()) == 0 and finish.decided == []


def test_finish_does_not_run_while_the_brain_or_sidecar_is_unhealthy(finish, monkeypatch):
    monkeypatch.setattr(rs, "http_ok", lambda url, timeout=5: False)
    assert rs.finish_pending(SimpleNamespace()) == 3 and finish.decided == [] and rs.load_pending() is not None


def test_rehearse_trains_a_few_steps_and_promotes_nothing(argv, monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(rs, "SELFTRAIN_DIR", tmp_path / "st")
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "none.json")
    monkeypatch.setattr(rs, "gpu_usable", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(gw, "check_guards", lambda *a, **k: None)
    monkeypatch.setattr(rs, "check_candidate", lambda args: (tmp_path / "c.jsonl", [{"text": "x"}], {}))
    monkeypatch.setattr(rs, "require_warm_start", lambda will_train=True: None)
    merged = tmp_path / "merged.jsonl"
    merged.write_text("{}")
    monkeypatch.setattr(rs, "build_training_set", lambda c, s: merged)
    got = {}

    def fake_train(m, stamp, journal, **kw):
        got.update(kw)
        ck = tmp_path / "st" / "work" / kw["run_name"] / "merged"
        ck.mkdir(parents=True)
        return ck
    monkeypatch.setattr(rs, "train", fake_train)
    for name in ("export_gguf", "run_eval", "replay_gate", "deploy", "scoreboard_append", "decide_promotion", "preflight"):
        monkeypatch.setattr(rs, name, lambda *a, _n=name, **k: pytest.fail(f"a rehearsal must not call {_n}"))
    argv("--rehearse")
    assert rs.main() == 0
    assert got["device"] == "gpu" and got["max_steps"] == rs.REHEARSE_STEPS and got["run_name"].startswith("rehearse_")
    assert not merged.exists()                                  # the throwaway training set is removed


def test_rehearse_cannot_be_combined_with_skip_train(argv):
    argv("--rehearse", "--skip-train", "x.gguf")
    with pytest.raises(SystemExit):
        rs.main()


def test_past_the_end_by_stops_the_run_before_the_stage():
    c = gw.RunClock(start=datetime(2026, 12, 3, 0, 0), end_by=datetime(2026, 12, 3, 1, 50), voice_back_by=datetime(2026, 12, 3, 1, 30))
    rs.require_before_end_by(c, "eval", now=datetime(2026, 12, 3, 1, 49))
    with pytest.raises(SystemExit) as ei:
        rs.require_before_end_by(c, "deploy", now=datetime(2026, 12, 3, 1, 50))
    assert "deploy" in str(ei.value) and "nothing is promoted" in str(ei.value)
    rs.require_before_end_by(None, "deploy")                    # a manual CPU run has no cap


def test_every_late_stage_checks_the_cap_and_no_gate_was_touched():
    src = (MAINT / "router_selftrain.py").read_text()
    for stage in ("export", "eval", "replay", "deploy"):
        assert f'require_before_end_by(clock, "{stage}")' in src
    assert "decide_promotion(incumbent_scratch, candidate, replay)" in src      # the ratchet call is unchanged
    assert "--force" in src and "force_promote" not in src.replace("--force-promote is deliberately", "")


def test_recover_heals_the_gpu_window_before_anything_else(monkeypatch, tmp_path):
    marker = tmp_path / "gpu.json"
    marker.write_text("{}")
    monkeypatch.setattr(rs, "GPU_MARKER", marker)
    monkeypatch.setattr(rs, "DEPLOY_MARKER", tmp_path / "deploy.json")
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: __import__("os").open("/dev/null", __import__("os").O_RDONLY))
    order: list = []
    monkeypatch.setattr(gw, "recover_from_marker", lambda m, **k: order.append("gpu") or True)
    monkeypatch.setattr(rs, "http_ok", lambda url, timeout=5: True)
    assert rs.recover() == 0 and order == ["gpu"]


def test_recover_leaves_a_window_alone_while_another_run_holds_the_lock(monkeypatch, tmp_path):
    marker = tmp_path / "gpu.json"
    marker.write_text("{}")
    monkeypatch.setattr(rs, "GPU_MARKER", marker)

    def held(*a, **k):
        raise SystemExit("ABORT: another router self-train run holds the lock")
    monkeypatch.setattr(rs, "take_run_lock", held)
    monkeypatch.setattr(gw, "recover_from_marker", lambda *a, **k: pytest.fail("must not restore under a live run"))
    assert rs.recover() == 1


# --------------------------------------------------------------------------------------------------- the shipped files
def test_there_is_no_separate_router_timer_any_more():
    """The router self-train is a stage of the night window, not its own slot (owner 2026-12-01)."""
    assert not (SYSTEMD / "zoe-router-selftrain.service").exists() and not (SYSTEMD / "zoe-router-selftrain.timer").exists()
    assert "zoe-router-selftrain" not in (SYSTEMD / "README.md").read_text()


def test_the_manual_gpu_guards_cover_the_night_band_the_window_now_owns():
    """The band a manual run may not overlap starts at the lander deadline (01:50): the window starts 02:00 and ends by 03:55, the 04:30 probe is inside."""
    assert gw.FORBIDDEN_BANDS[0][:2] == (1, 50)
    assert gw.band_conflict(datetime(2026, 12, 2, 23, 30), datetime(2026, 12, 3, 1, 50)) is None
    assert gw.band_conflict(datetime(2026, 12, 2, 23, 30), datetime(2026, 12, 3, 4, 30)) is not None


def test_the_flag_default_is_still_off():
    flag_registry = (REPO / "services" / "zoe-data" / "flag_registry.py").read_text()
    assert re.search(r"_f\('ZOE_ROUTER_SELFTRAIN', 'bool', False,", flag_registry)
    main_py = (REPO / "services" / "zoe-data" / "main.py").read_text()
    assert "ZOE_ROUTER_SELFTRAIN" not in main_py.replace("ZOE_ROUTER_SELFTRAIN still arms it, in the script", "")      # zoe-data no longer schedules it
    assert rs.scheduled_flag_on({}) is False                                                                        # and the script's own default is off


def test_the_struggle_retrain_timer_sits_after_the_night_flow():
    """It cannot be a flow stage yet, so it must not run beside one: Saturday 06:10, after the flow's 05:50 end."""
    t = (SYSTEMD / "zoe-router-retrain.timer").read_text()
    assert re.findall(r"^OnCalendar=(.*)$", t, re.M) == ["Sat *-*-* 06:10:00"]


def test_train_lora_has_the_two_new_switches():
    src = (REPO / "labs" / "functiongemma-finetune" / "train_lora.py").read_text()
    assert '"--require-gpu"' in src and '"--max-steps"' in src and "max_steps=args.max_steps" in src


# ── 2026-12-03 review triage (PR #2778 threads) ──────────────────────────────────────────────────────────────────────
# Controls (run when the lane opens, each restored after): run_eval without the unlink / returncode check; the CPU fallback without the refusal; can_compact back to `sudo -n true`
# and compact_argv back to `sudo -n sh -c`.

def _summary(out: Path, overall=90.0):
    out.write_text(json.dumps({"summary": {"accuracy_overall_pct": overall, "chat_false_positive_pct": 0.0, "latency_ms_p50": 400.0, "n": 81}}))


def test_run_eval_never_accepts_a_stale_result_file_from_an_earlier_attempt(tmp_path, monkeypatch):
    out = tmp_path / "S1-incumbent.json"
    _summary(out, 99.0)                                           # the previous attempt's scores
    monkeypatch.setattr(rs, "CAMPAIGN", tmp_path)
    monkeypatch.setattr(rs.subprocess, "run", lambda cmd, **k: SimpleNamespace(returncode=2, stdout="", stderr="memory floor"))     # this attempt aborted
    with pytest.raises(SystemExit, match="produced no results"):
        rs.run_eval(tmp_path / "m.gguf", 11999, out, launch=False, label="incumbent")
    assert not out.exists(), "the stale file is gone, not left to be read by anything else"


def test_run_eval_fails_on_a_nonzero_exit_even_when_a_file_was_written(tmp_path, monkeypatch):
    out = tmp_path / "x.json"
    monkeypatch.setattr(rs, "CAMPAIGN", tmp_path)
    monkeypatch.setattr(rs.subprocess, "run", lambda cmd, **k: (_summary(out), SimpleNamespace(returncode=1, stdout="", stderr=""))[1])
    with pytest.raises(SystemExit, match="exit 1"):
        rs.run_eval(tmp_path / "m.gguf", 11999, out, launch=False, label="candidate")


def test_run_eval_reads_the_fresh_file_of_a_clean_run(tmp_path, monkeypatch):
    out = tmp_path / "x.json"
    _summary(out, 50.0)                                           # stale
    monkeypatch.setattr(rs, "CAMPAIGN", tmp_path)
    monkeypatch.setattr(rs.subprocess, "run", lambda cmd, **k: (_summary(out, 91.5), SimpleNamespace(returncode=0, stdout="", stderr=""))[1])
    assert rs.run_eval(tmp_path / "m.gguf", 11999, out, launch=False, label="incumbent").overall_pct == 91.5


class _NoWindow:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        raise gw.WindowUnavailable("compaction failed")

    def __exit__(self, *a):
        return False


def _fallback_env(monkeypatch, cpu_calls):
    monkeypatch.setattr(rs.gw, "check_guards", lambda clock, **k: None)
    monkeypatch.setattr(rs.gw, "HeldLocks", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(rs.gw, "GpuWindow", _NoWindow)
    monkeypatch.setattr(rs, "unit_active", lambda u: False)
    monkeypatch.setattr(rs, "mem_available_mb", lambda: 10_000)
    monkeypatch.setattr(rs, "trainer_command", lambda *a, **k: ["train"])
    def trainer(cmd, timeout_s=None):
        cpu_calls.append(timeout_s)
        (rs.SELFTRAIN_DIR / "work" / "run_S" / "merged").mkdir(parents=True, exist_ok=True)     # what a finished round leaves
        return 1.0

    monkeypatch.setattr(rs, "run_trainer", trainer)


def test_the_cpu_fallback_is_refused_when_it_cannot_finish_before_the_clock(tmp_path, monkeypatch):
    """A GPU job planned for two hours falls back after the compaction failed: the ten-hour CPU round is refused (nothing stopped), not run without a deadline."""
    calls: list = []
    _fallback_env(monkeypatch, calls)
    clock = gw.plan_clock(datetime.now(), end_by=None, planned_min=120, voice_margin_min=20)
    with pytest.raises(SystemExit, match="CPU fallback is refused"):
        rs.train(tmp_path / "m", "S", {}, device="gpu", clock=clock, allow_cpu_fallback=True)
    assert calls == [], "no CPU round was started"


def test_the_cpu_fallback_that_fits_carries_the_same_clock_as_a_hard_deadline(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(rs, "SELFTRAIN_DIR", tmp_path / "st")          # the round's work dir: never the repo's own data/
    _fallback_env(monkeypatch, calls)
    now = datetime.now()
    clock = gw.RunClock(start=now, end_by=now + timedelta(hours=14), voice_back_by=now + timedelta(hours=13))
    journal: dict = {}
    rs.train(tmp_path / "m", "S", journal, device="gpu", clock=clock, allow_cpu_fallback=True)
    assert len(calls) == 1 and calls[0] is not None and calls[0] > 11 * 3600 and journal["train"]["device"] == "cpu"


def test_the_night_flows_train_call_never_allows_a_cpu_fallback():
    src = Path(rs.__file__).read_text()
    night = src[src.index("def night_train"):src.index("def finish_pending")]
    assert "allow_cpu_fallback" not in night and 'trainer_command("gpu"' in night and "--cpu" not in night, \
        "the night flow trains on the GPU or skips the night"


class _PrivHost:
    """Records argv; `sudo -n true` FAILS (the restricted allowlist), the policy question about the helper succeeds."""
    def __init__(self, helper_ok=True):
        self.argvs, self.helper_ok = [], helper_ok

    def run(self, cmd, timeout=120):
        self.argvs.append(list(cmd))
        if cmd[:3] == ["sudo", "-n", "true"]:
            return 1, "a password is required"
        if cmd[:3] == ["sudo", "-n", "-l"]:
            return (0 if self.helper_ok else 1), ""
        return 0, ""


def test_compaction_goes_through_the_fixed_helper_and_the_probe_asks_about_the_helper(monkeypatch):
    priv = gw._priv()
    monkeypatch.setattr(priv, "installed", lambda name: True)
    host = _PrivHost()
    assert gw.can_compact(host.run) is True, "true on a host where only the helper is allowed"
    helper = priv.helper_path("zoe-mem-compact")
    assert host.argvs == [["sudo", "-n", "-l", helper, "3"]]
    assert gw.compact_argv() == ["sudo", "-n", helper, "3"] and "sh" not in gw.compact_argv()
    assert gw._priv().route_line("zoe-mem-compact", priv.HELPER) == "priv-route zoe-mem-compact=helper"


def test_a_host_that_denies_the_helper_is_refused_and_the_legacy_route_keeps_the_old_probe(monkeypatch):
    priv = gw._priv()
    monkeypatch.setattr(priv, "installed", lambda name: True)
    assert gw.can_compact(_PrivHost(helper_ok=False).run) is False
    monkeypatch.setattr(priv, "installed", lambda name: False)
    legacy = _PrivHost()
    assert gw.can_compact(legacy.run) is False and legacy.argvs == [["sudo", "-n", "true"]]
    assert gw.compact_argv()[:4] == ["sudo", "-n", "sh", "-c"], "legacy only until the owner installs the helper"


def test_the_window_compacts_with_the_helper_argv(tmp_path, monkeypatch):
    priv = gw._priv()
    monkeypatch.setattr(priv, "installed", lambda name: True)
    host = FakeHost()
    seen = []
    orig = host.run
    host.run = lambda cmd, timeout=120: (seen.append(list(cmd)), orig(["sudo", "-n", "true"] if cmd[:3] == ["sudo", "-n", "-l"] else cmd, timeout))[1]
    w = gw.GpuWindow(marker=tmp_path / "m.json", systemctl=host.systemctl, run=host.run, healthy=host.healthy, sleep=host.sleep, clock=host.clock, log=lambda m: None)
    with w:
        pass
    assert ["sudo", "-n", priv.helper_path("zoe-mem-compact"), "3"] in seen
    assert not any(c[:4] == ["sudo", "-n", "sh", "-c"] for c in seen)


def test_recover_if_marked_touches_nothing_without_a_marker(tmp_path, monkeypatch):
    """Review 5 December: the night unit's ExecStopPost ran ``--recover`` every night, which checks the brain's health and may start
    it, even with self-training off. ``--recover-if-marked`` returns 0 at once when no deploy / GPU-window marker is on disk, and
    runs the full recovery only when one is. Control run: ``--recover-if-marked`` mapped to ``recover()`` unconditionally -> the
    poisoned recovery below is reached."""
    monkeypatch.setattr(rs, "DEPLOY_MARKER", tmp_path / "deploy_in_progress.json")
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "gpu_window_open.json")
    reached: list = []
    monkeypatch.setattr(rs, "recover", lambda: reached.append(1) or 0)
    monkeypatch.setattr(sys, "argv", ["router_selftrain.py", "--recover-if-marked"])
    assert rs.main() == 0 and reached == []
    (tmp_path / "gpu_window_open.json").write_text("{}")
    assert rs.main() == 0 and reached == [1]


def test_recover_if_marked_heals_an_interrupted_swap_whatever_the_flag_says(tmp_path, monkeypatch):
    """The stop net exists to heal an interrupted model swap. A marker on disk means a swap really was in flight, and an operator who switches
    ZOE_ROUTER_SELFTRAIN off after a bad night must not leave the sidecar on an unverified candidate: flag OFF + a marker -> the recovery RUNS.
    Flag off + no marker -> nothing runs and the flag is not even read. Control run: the flag check put before the marker test -> the recovery
    does not run with the marker on disk."""
    monkeypatch.setattr(rs, "DEPLOY_MARKER", tmp_path / "deploy_in_progress.json")
    monkeypatch.setattr(rs, "GPU_MARKER", tmp_path / "gpu_window_open.json")
    monkeypatch.delenv("ZOE_ROUTER_SELFTRAIN", raising=False)
    reads: list = []
    real_flag = rs.scheduled_flag_on
    monkeypatch.setattr(rs, "scheduled_flag_on", lambda env=None: reads.append(1) or real_flag({}))   # off, counted
    reached: list = []
    monkeypatch.setattr(rs, "recover", lambda: reached.append(1) or 0)
    monkeypatch.setattr(sys, "argv", ["router_selftrain.py", "--recover-if-marked"])
    marker = tmp_path / "deploy_in_progress.json"
    marker.write_text("{}")
    assert rs.main() == 0 and reached == [1]                         # a marker, flag off: the swap is healed
    marker.unlink()
    reached.clear(); reads.clear()
    assert rs.main() == 0 and reached == [] and reads == []          # no marker: nothing runs, no flag read


def test_the_real_recovery_puts_the_last_known_good_model_back_with_the_flag_off_and_control(tmp_path, monkeypatch):
    """The test above shows ``--recover-if-marked`` REACHES the recovery with the flag off; this one runs the REAL ``recover()`` (and the real ``restore_lkg`` /
    ``validate_lkg`` / ``restart_and_verify_sidecar``) on a fake interrupted swap: the served file holds an unverified candidate, the marker names the archived
    last-known-good. Only the outside world is replaced (the health probe, the sidecar's /props answer, the systemctl seam). Flag OFF throughout."""
    import io
    served, archive = tmp_path / "served.gguf", tmp_path / "archive"
    archive.mkdir()
    lkg = archive / "router-lkg.gguf"
    lkg.write_bytes(rs.GGUF_MAGIC + b"last-known-good" * 8)
    served.write_bytes(rs.GGUF_MAGIC + b"UNVERIFIED-candidate" * 8)
    marker, gpu_marker = tmp_path / "deploy_in_progress.json", tmp_path / "gpu_window_open.json"
    for name, value in (("DEPLOY_MARKER", marker), ("GPU_MARKER", gpu_marker), ("SERVED_GGUF", served), ("ARCHIVE_DIR", archive), ("MIN_GGUF_BYTES", 16)):
        monkeypatch.setattr(rs, name, value)
    monkeypatch.delenv("ZOE_ROUTER_SELFTRAIN", raising=False)                                   # OFF
    flag_reads: list = []
    real_flag = rs.scheduled_flag_on
    monkeypatch.setattr(rs, "scheduled_flag_on", lambda env=None: flag_reads.append(1) or real_flag({}))
    units: list = []
    monkeypatch.setattr(rs, "systemctl", lambda *a, **k: units.append(a) or rs.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(rs, "http_ok", lambda url, timeout=5: True)                              # the brain and the restarted sidecar answer
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda url, timeout=10: io.BytesIO(json.dumps({"model_path": str(served)}).encode()))
    monkeypatch.setattr(sys, "argv", ["router_selftrain.py", "--recover-if-marked"])

    # control first: no marker -> the candidate stays where it is, nothing is restarted
    assert rs.main() == 0 and served.read_bytes() != lkg.read_bytes() and units == []

    marker.write_text(json.dumps({"last_known_good": str(lkg), "served": str(served), "stamp": "t"}))
    assert rs.main() == 0
    assert served.read_bytes() == lkg.read_bytes(), "the last-known-good model is back on the served path"
    assert ("restart", rs.SIDECAR_UNIT) in units and not [u for u in units if u[0] in ("stop", "start") and rs.BRAIN_UNIT in u]
    assert not marker.exists(), "a verified restore clears the marker"
    assert flag_reads == [], "healing a swap never depends on (or reads) the self-training flag"

    # a marker that points OUTSIDE the archive is refused and the served file is left alone (the real validate_lkg)
    served.write_bytes(rs.GGUF_MAGIC + b"UNVERIFIED-candidate" * 8)
    stray = tmp_path / "stray.gguf"
    stray.write_bytes(rs.GGUF_MAGIC + b"somebody-elses-file" * 8)
    marker.write_text(json.dumps({"last_known_good": str(stray), "served": str(served), "stamp": "t"}))
    units.clear()
    assert rs.main() == 1 and served.read_bytes() != stray.read_bytes() and units == [] and marker.exists()


def test_armed_answers_from_the_scripts_own_flag(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["router_selftrain.py", "--armed"])
    monkeypatch.setattr(rs, "scheduled_flag_on", lambda env=None: False)
    assert rs.main() == 10
    monkeypatch.setattr(rs, "scheduled_flag_on", lambda env=None: True)
    assert rs.main() == 0


# --------------------------------------------------------------------------------------------------- PR #2778 review round (2026-12-06)
def test_a_held_brain_window_lock_refuses_the_run_before_the_harness_lock(tmp_path, monkeypatch):
    """A brain benchmark (measure_brain_prefix_cache.py --live) or a harness_quiet.py model-load lab holds /tmp/zoe-brain-window.lock; the GPU window must refuse
    (nothing stopped) rather than stop the brain under it, even when that holder took it SHARED. Control run while writing: BRAIN_WINDOW_LOCK dropped from the default
    paths -> the run enters with the lock held and this test fails."""
    import fcntl
    for name in ("BRAIN_WINDOW_LOCK", "HARNESS_LOCK", "TEST_LANE_LOCK"):
        monkeypatch.setattr(gw, name, str(tmp_path / f"{name.lower()}.lock"))
    assert gw.BRAIN_WINDOW_LOCK == gw.HeldLocks().paths[0], "the brain-window lock is taken first"
    fd = gw.os.open(gw.BRAIN_WINDOW_LOCK, gw.os.O_CREAT | gw.os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_SH)
    try:
        with pytest.raises(gw.GuardRefusal, match="brain_window_lock"):
            with gw.HeldLocks():
                pytest.fail("entered with the brain-window lock held by a benchmark")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        gw.os.close(fd)
    probe = gw.os.open(gw.HARNESS_LOCK, gw.os.O_CREAT | gw.os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)                 # the refusal released the harness lock (it was never kept)
    finally:
        gw.os.close(probe)
    with gw.HeldLocks() as h:                                             # free again: all three held for the window
        assert len(h._fds) == 3


class StopRefusedHost(FakeHost):
    """systemctl stop of one unit is rejected (rc 1) and the unit stays up."""

    def __init__(self, refuse, **kw):
        super().__init__(**kw)
        self.refuse = refuse

    def systemctl(self, *args, check=False):
        if args[0] == "stop" and args[-1] == self.refuse:
            self.calls.append(("systemctl", *args))
            return SimpleNamespace(returncode=1)
        return super().systemctl(*args, check=check)


@pytest.mark.parametrize("refuse", [BRAIN, KOKORO])
def test_a_rejected_service_stop_refuses_the_window_and_restores_what_was_stopped(tmp_path, refuse):
    """A stop that systemd rejects must not let training start beside the live voice stack (the MemAvailable floor alone does not prove the GPU was released).
    Control run while writing: the stop-result check removed -> the window opens with the unit still active and pytest.fail fires."""
    host = StopRefusedHost(refuse)
    with pytest.raises(gw.WindowUnavailable, match="could not stop"):
        with host.window(tmp_path):
            pytest.fail("window opened while a service stop was rejected")
    assert host.brain_healthy_now and host.kokoro_healthy_now and not (tmp_path / "gpu_window_open.json").exists()


def test_speech_counts_as_back_only_on_the_gpu(monkeypatch):
    """A Kokoro that fell back to CPU still answers /health with 200; the window's restore must not call that healthy and clear its marker. Control run while
    writing: _health_ok returning _http_ok for every url -> the cpu case passes as healthy and this test fails."""
    answers = {"cuda": {"pipeline_loaded": True, "device": "cuda"}, "cpu": {"pipeline_loaded": True, "device": "cpu"},
               "unloaded": {"pipeline_loaded": False, "device": "cuda"}, "none": None}
    monkeypatch.setattr(gw, "_http_ok", lambda url, timeout=5: True)
    for case, body in answers.items():
        monkeypatch.setattr(gw, "_http_json", lambda url, timeout=5, b=body: b)
        assert gw._health_ok(gw.KOKORO_HEALTH) is (case == "cuda"), case
    assert gw._health_ok(gw.BRAIN_HEALTH) is True                      # the brain keeps the plain status check
    assert gw.GpuWindow(marker=Path("/nonexistent")).healthy is gw._health_ok, "the real window uses the speech-aware check by default"


def test_a_cpu_fallback_kokoro_fails_the_restore_and_keeps_the_marker(tmp_path, monkeypatch):
    host = FakeHost()
    monkeypatch.setattr(gw, "_http_ok", lambda url, timeout=5: host.healthy(url))
    monkeypatch.setattr(gw, "_http_json", lambda url, timeout=5: {"pipeline_loaded": True, "device": "cpu"} if host.kokoro_healthy_now else None)
    w = gw.GpuWindow(marker=tmp_path / "m.json", systemctl=host.systemctl, run=host.run, sleep=host.sleep, clock=host.clock,
                     log=lambda m: None, compact_cmd="x")
    with pytest.raises(gw.RestoreFailed):
        with w:
            pass
    assert (tmp_path / "m.json").exists(), "the marker stays, so --recover retries and the failure is loud"


def test_the_restore_reserve_covers_every_brain_try_and_speech():
    """Control run while writing: RESTORE_BUDGET_S back to 12 * 60 -> fails (four 180 s brain waits + 150 s speech exceed it)."""
    waits = gw.BRAIN_TRIES * gw.BRAIN_HEALTH_TIMEOUT_S + gw.KOKORO_HEALTH_TIMEOUT_S
    assert gw.RESTORE_BUDGET_S >= waits + gw.BRAIN_TRIES * gw.COMPACT_ALLOW_S
