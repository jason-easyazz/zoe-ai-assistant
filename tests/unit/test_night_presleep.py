"""ONE ORCHESTRATOR for the night (docs/knowledge/night-window.md section 19): the backup and the memory export run in the window's PRE-SLEEP phase
(``night_window.sh --presleep``, the unit's ``ExecStartPre=-``), sequenced, idempotent per day, independent of whether the window itself can run. Host-seam doubles.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.ci_safe

import json
import re
import subprocess
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "perf"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "night"))

import night_window as nw  # noqa: E402
from test_night_window import SYSTEMD, _private_locks, at, make  # noqa: E402,F401

REPO = Path(__file__).resolve().parents[2]


def started(host):
    return [c for c in host.joined() if "start --wait" in c]


def test_backup_runs_first_then_the_export_and_both_are_recorded(tmp_path):
    w, host, cfg = make(tmp_path)
    st = nw.run_presleep(cfg, host, host.log)
    assert [c.split()[-1] for c in started(host)] == ["zoe-backup.service", "zoe-memory-export.service"]
    assert st["zoe-backup.service"]["rc"] == 0 and st["zoe-memory-export.service"]["rc"] == 0
    assert json.loads(nw.presleep_path(cfg, host).read_text())["zoe-backup.service"]["rc"] == 0


def test_the_retry_slots_do_not_start_a_unit_that_already_succeeded_today(tmp_path):
    w, host, cfg = make(tmp_path)
    nw.run_presleep(cfg, host, host.log)
    n = len(started(host))
    assert n == 2                                                           # control: the first call did start both
    nw.run_presleep(cfg, host, host.log)
    assert len(started(host)) == n


def test_a_failed_backup_is_recorded_loudly_does_not_stop_the_export_and_is_retried_by_the_next_slot(tmp_path):
    w, host, cfg = make(tmp_path, fail_run=("zoe-backup.service",))
    st = nw.run_presleep(cfg, host, host.log)
    assert st["zoe-backup.service"]["rc"] != 0 and st["zoe-memory-export.service"]["rc"] == 0
    host.fail_run = ()
    st2 = nw.run_presleep(cfg, host, host.log)
    assert st2["zoe-backup.service"]["rc"] == 0                             # a failure is not stamped done: the 03:05 slot tries again
    assert len([c for c in started(host) if c.endswith("zoe-memory-export.service")]) == 1


def test_the_window_report_carries_the_presleep_result(tmp_path):
    w, host, cfg = make(tmp_path, fail_run=("zoe-memory-export.service",))
    nw.run_presleep(cfg, host, host.log)
    host.fail_run = ()
    assert w.run() == nw.EXIT_OK, w.outcome
    assert any(n.startswith("presleep zoe-memory-export.service: FAILED") for n in w.rec["notes"])
    assert any(n.startswith("presleep zoe-backup.service: ok") for n in w.rec["notes"])


def test_the_unit_runs_presleep_before_the_window_and_ignores_its_failure():
    body = "\n".join(ln for ln in (SYSTEMD / "zoe-night-window.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    pre = re.search(r"^ExecStartPre=(-?)(\S+) --presleep$", body, re.M)
    assert pre and pre.group(1) == "-", "the leading '-' keeps the backup independent of the window: it never blocks, and a window that refuses still leaves the backup taken"
    assert body.index("ExecStartPre=") < body.index("ExecStart=")


def test_the_two_timers_are_gone_from_the_repo_and_registered_retired():
    assert not (SYSTEMD.parent.parent / "setup/systemd/zoe-backup.timer").exists() and not (SYSTEMD.parent.parent / "setup/systemd/zoe-memory-export.timer").exists()
    inv = (REPO / "scripts/maintenance/unit_inventory.py").read_text()
    assert '"zoe-backup.timer"' in inv and '"zoe-memory-export.timer"' in inv
    for svc in ("zoe-backup.service", "zoe-memory-export.service"):          # the services the window starts must stay
        assert (REPO / "scripts/setup/systemd" / svc).exists()


def test_an_unrelated_hour_is_refused_for_presleep_unless_forced(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(nw, "run_presleep", lambda *a, **k: called.append(1) or {})
    import datetime as dt

    class Noon(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 9, 12, 0)

    monkeypatch.setattr(nw.dt, "datetime", Noon)
    assert nw.main(["--presleep"]) == nw.EXIT_OK and called == []
    assert nw.main(["--presleep", "--anytime"], host_factory=lambda lg: object()) == nw.EXIT_OK and called == [1]


def test_each_unit_is_checkpointed_before_the_next_starts_so_a_kill_between_them_loses_nothing(tmp_path):
    w, host, cfg = make(tmp_path)
    orig = host.run

    def die_on_export(argv, timeout=60.0, mutating=True, env=None):
        if "zoe-memory-export.service" in " ".join(argv) and "start" in argv:
            raise KeyboardInterrupt("killed between the backup and the export")
        return orig(argv, timeout, mutating, env)

    host.run = die_on_export
    with pytest.raises(KeyboardInterrupt):
        nw.run_presleep(cfg, host, host.log)
    saved = json.loads(nw.presleep_path(cfg, host).read_text())
    assert saved["zoe-backup.service"]["rc"] == 0 and "zoe-memory-export.service" not in saved       # the backup is already stamped
    host.run = orig
    before = len(started(host))
    nw.run_presleep(cfg, host, host.log)
    assert [c.split()[-1] for c in started(host)[before:]] == ["zoe-memory-export.service"]            # the retry takes only the export


def test_a_late_retry_slot_does_not_start_pre_sleep_work_that_would_overrun_the_window(tmp_path):
    """The pre-sleep phase must leave the window proper 47 minutes before end-by (03:55): at 03:15 nothing is started; at 02:30 each unit is clipped to what is left."""
    w, host, cfg = make(tmp_path, start=at(3, 15))
    nw.run_presleep(cfg, host, host.log)
    assert started(host) == []                                              # 03:15 is past 03:08
    w2, host2, cfg2 = make(tmp_path / "early", start=at(2, 30))
    seen = []
    orig = host2.run
    host2.run = lambda argv, timeout=60.0, mutating=True, env=None: (seen.append(timeout) if "start" in argv and "--wait" in argv else None) or orig(argv, timeout, mutating, env)
    nw.run_presleep(cfg2, host2, host2.log)
    assert len(seen) == 2 and all(t <= cfg2.presleep_timeout_s for t in seen) and all(t <= (cfg2.end_by - cfg2.presleep_leave_min - 150) * 60 for t in seen)


def test_the_unit_start_timeout_covers_the_pre_sleep_phase_plus_the_whole_window():
    body = "\n".join(ln for ln in (SYSTEMD / "zoe-night-window.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    t = int(re.search(r"^TimeoutStartSec=(\d+)", body, re.M).group(1))
    cfg = nw.NightCfg()
    assert t >= (cfg.end_by - (2 * 60) + 15) * 60                 # from the 02:00 start to end-by (the pre-sleep phase + the window + its restore) plus 15 minutes of slack
    assert t >= (nw.NightCfg().flow_end - (2 * 60) + 15) * 60     # ... and, since the post-restore stages are part of the same unit, to the flow's 05:50 end


def test_the_boot_catchup_runs_only_when_no_backup_succeeded_in_the_last_day(tmp_path):
    w, host, cfg = make(tmp_path, start=at(9, 0))
    assert nw.presleep_is_stale(cfg, host) is True                           # nothing recorded
    nw.run_presleep(cfg, host, host.log, catchup=True)
    assert len(started(host)) == 2 and nw.presleep_is_stale(cfg, host) is False        # catch-up ran (any hour) and is now fresh
    host.t += 30 * 3600
    assert nw.presleep_is_stale(cfg, host) is True                           # 30 h later it is stale again


def test_the_catchup_starts_nothing_while_the_window_is_running(tmp_path):
    """The boot catch-up (boot just before 02:30 + no backup in 26 h) must not run the backup / export inside a running night window."""
    w, host, cfg = make(tmp_path, start=at(2, 40), active={nw.WINDOW_UNIT: True})
    assert nw.presleep_is_stale(cfg, host) is True                                 # the catch-up would otherwise go
    st = nw.run_presleep(cfg, host, host.log, catchup=True)
    assert started(host) == [] and st == {}


def test_the_catchup_defers_to_a_live_marker_owner_even_when_the_unit_reads_inactive(tmp_path):
    w, host, cfg = make(tmp_path, start=at(2, 40))
    host.files[str(cfg.marker)] = json.dumps({"pid": 424242, "run_id": "r", "mode": "night"})
    host.present.add("/proc/424242")
    host.files["/proc/424242/cmdline"] = "python3\0scripts/night/night_window.py\0"
    nw.run_presleep(cfg, host, host.log, catchup=True)
    assert started(host) == []


def test_control_the_catchup_proceeds_when_the_window_is_not_running(tmp_path):
    w, host, cfg = make(tmp_path, start=at(2, 40))
    nw.run_presleep(cfg, host, host.log, catchup=True)
    assert len(started(host)) == 2
    w2, host2, cfg2 = make(tmp_path / "stale", start=at(2, 40))                      # a marker whose writer is gone (a crashed window) is not a running window
    host2.files[str(cfg2.marker)] = json.dumps({"pid": 424242, "run_id": "r", "mode": "night"})
    nw.run_presleep(cfg2, host2, host2.log, catchup=True)
    assert len(started(host2)) == 2
    w3, host3, cfg3 = make(tmp_path / "reused", start=at(2, 40))                      # the pid now belongs to another pre-sleep process, not the window
    host3.files[str(cfg3.marker)] = json.dumps({"pid": 424242, "run_id": "r", "mode": "night"})
    host3.present.add("/proc/424242")
    host3.files["/proc/424242/cmdline"] = "python3\0night_window.py\0--presleep\0--catchup\0"
    nw.run_presleep(cfg3, host3, host3.log, catchup=True)
    assert len(started(host3)) == 2


def test_the_windows_own_presleep_is_not_blocked_by_its_own_unit(tmp_path):
    """Only the catch-up defers: the window's ExecStartPre --presleep runs while its unit is 'activating', and must still take the backup."""
    w, host, cfg = make(tmp_path, start=at(2, 40), active={nw.WINDOW_UNIT: True})
    nw.run_presleep(cfg, host, host.log)
    assert len(started(host)) == 2


def test_the_catchup_units_exist_and_are_installed_with_the_window():
    svc = (SYSTEMD / "zoe-night-presleep-catchup.service").read_text()
    tim = (SYSTEMD / "zoe-night-presleep-catchup.timer").read_text()
    assert "night_window.sh --presleep --catchup" in svc and "OnBootSec=" in tim and "Persistent" not in "\n".join(l for l in tim.splitlines() if not l.startswith("#"))
    assert "zoe-night-presleep-catchup.timer" in (REPO / "scripts/night/install_night_window.sh").read_text()


def _fake_systemctl(tmp_path, fail=""):
    d = tmp_path / "off"
    d.mkdir()
    log = tmp_path / "ctl.log"
    sc = tmp_path / "fakectl"
    sc.write_text(f"""#!/bin/bash
echo "$@" >> {log}
case "$*" in
  *"{fail or "NEVER-MATCHES"}"*) exit 1 ;;
  *is-enabled*) u="${{@: -1}}"; if [ -e {d}/$u ]; then echo disabled; exit 1; fi; echo enabled ;;
  *"disable --now"*) touch {d}/"${{@: -1}}" ;;
  *"enable --now"*) rm -f {d}/"${{@: -1}}" ;;
esac
exit 0
""")
    sc.chmod(0o755)
    return sc, log, d


def test_the_installer_switches_the_two_timers_off_survives_a_reinstall_and_uninstall_turns_them_back_on(tmp_path):
    sc, log, off = _fake_systemctl(tmp_path)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NIGHT_DIR": str(tmp_path / "n"), "NIGHT_UNIT_DIR": str(tmp_path / "u"), "NIGHT_SYSTEMCTL": str(sc)}
    run = lambda *a: subprocess.run(["bash", str(REPO / "scripts/night/install_night_window.sh"), *a], capture_output=True, text=True, timeout=60, env=env)
    r1 = run()
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (off / "zoe-backup.timer").exists() and (off / "zoe-memory-export.timer").exists()      # both switched off
    r2 = run()                                                                                      # a reinstall sees them already disabled: the ORIGINAL state must survive
    assert r2.returncode == 0, r2.stdout + r2.stderr
    state = (tmp_path / "n" / "INSTALLED").read_text()
    assert "zoe-backup.timer_was=enabled" in state and "zoe-memory-export.timer_was=enabled" in state
    r3 = run("--uninstall")
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert not (off / "zoe-backup.timer").exists() and not (off / "zoe-memory-export.timer").exists()   # re-enabled
    assert "enable --now zoe-backup.timer" in log.read_text()


def test_a_timed_out_unit_is_stopped_before_the_next_one_starts(tmp_path):
    w, host, cfg = make(tmp_path)
    real = host.run

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv[-1] == "zoe-backup.service" and "start" in argv:
            host.cmds.append((list(argv), mutating))
            return nw.bk.Result(124, "timed out")                    # what the real host returns: `start --wait` ends the CLIENT only; the unit keeps running
        return real(argv, timeout=timeout, mutating=mutating, env=env)
    host.run = run
    nw.run_presleep(cfg, host, host.log)
    j = host.joined()
    stop = next(i for i, c in enumerate(j) if c.endswith("stop zoe-backup.service"))
    export = next(i for i, c in enumerate(j) if "start --wait zoe-memory-export.service" in c)
    assert stop < export, "the export must not start while the backup unit may still be running"


def test_a_refused_window_still_reports_a_failed_presleep(tmp_path):
    w, host, cfg = make(tmp_path, fail_run=("zoe-backup.service",))
    nw.run_presleep(cfg, host, host.log)

    def refuse():
        raise nw.Refused("test refusal")
    w.preflight = refuse
    w.run()
    assert any(n.startswith("presleep zoe-backup.service: FAILED") for n in w.rec["notes"])


def test_presleep_is_serialised_by_a_lock_file_released_after_the_run(tmp_path):
    import fcntl
    import os
    w, host, cfg = make(tmp_path)
    nw.run_presleep(cfg, host, host.log)
    lock = cfg.night_dir / "presleep.lock"
    assert lock.exists()
    fd = os.open(str(lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)               # free again once the run finished
    finally:
        os.close(fd)


def test_a_failed_install_puts_the_backup_and_export_timers_back(tmp_path):
    sc, log, off = _fake_systemctl(tmp_path, fail="enable --now zoe-night-window.timer")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NIGHT_DIR": str(tmp_path / "n"), "NIGHT_UNIT_DIR": str(tmp_path / "u"), "NIGHT_SYSTEMCTL": str(sc)}
    r = subprocess.run(["bash", str(REPO / "scripts/night/install_night_window.sh")], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode != 0, r.stdout + r.stderr                                    # the window timer would not enable: the install fails ...
    assert "disable --now zoe-backup.timer" in log.read_text()                       # control: it did switch them off first
    assert not (off / "zoe-backup.timer").exists() and not (off / "zoe-memory-export.timer").exists(), "... and must leave the nightly backup schedule running"


def test_an_install_that_cannot_switch_a_legacy_timer_off_fails_and_restores_the_other(tmp_path):
    sc, log, off = _fake_systemctl(tmp_path, fail="disable --now zoe-memory-export.timer")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NIGHT_DIR": str(tmp_path / "n"), "NIGHT_UNIT_DIR": str(tmp_path / "u"), "NIGHT_SYSTEMCTL": str(sc)}
    r = subprocess.run(["bash", str(REPO / "scripts/night/install_night_window.sh")], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode != 0, "a legacy timer left enabled would run the backup / export twice beside the window: that must not report success"
    assert "enable --now zoe-backup.timer" in log.read_text() and not (off / "zoe-backup.timer").exists()      # the one it had switched off is back
    assert "enable --now zoe-night-window.timer" not in log.read_text()


def test_the_sequence_stops_when_a_timed_out_unit_cannot_be_stopped(tmp_path):
    w, host, cfg = make(tmp_path)
    real = host.run

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv[-1] == "zoe-backup.service" and "start" in argv:
            host.cmds.append((list(argv), mutating))
            return nw.bk.Result(124, "timed out")
        if argv[-1] == "zoe-backup.service" and "stop" in argv:
            host.cmds.append((list(argv), mutating))
            return nw.bk.Result(1, "stop failed")                    # the backup may still be running
        return real(argv, timeout=timeout, mutating=mutating, env=env)
    host.run = run
    nw.run_presleep(cfg, host, host.log)
    assert not [c for c in host.joined() if "start --wait zoe-memory-export.service" in c], "the export must not overlap a backup that could not be stopped"


def test_the_sequence_stops_when_a_result_cannot_be_checkpointed(tmp_path, monkeypatch):
    w, host, cfg = make(tmp_path)
    monkeypatch.setattr(nw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only filesystem")))
    nw.run_presleep(cfg, host, host.log)
    assert [c.split()[-1] for c in started(host)] == ["zoe-backup.service"], "an unrecorded backup must not be followed by more work (the next slot would repeat it)"


# ── installer snapshot / rollback contract (outside reliability audit, 2026-12-06) ─────────────────────────────────────────────────────────────────
# (a) every replaced timer's state is snapshotted BEFORE any disable, atomically, and an existing snapshot is never overwritten; (b) a failed install or a failed
# uninstall restore keeps the snapshot and exits non-zero "INCOMPLETE", and a retry completes; uninstall restores each timer to its OWN recorded state.

INSTALLER = str(REPO / "scripts/night/install_night_window.sh")
REPLACED = ("zoe-backup.timer", "zoe-memory-export.timer", "zoe-dreaming.timer", "zoe-voice-regression.timer", "zoe-serena-pregate-restart.timer",
            "zoe-offbox-backup.timer", "zoe-backup-verify.timer")
ORIGINALLY_DISABLED = "zoe-backup-verify.timer"


class Box:
    """A systemctl double with per-timer enabled / active state files, a next run for every enabled+active timer, injectable failures (one pattern per line in
    `fail`), and an order probe: a `disable --now` of a timer whose state the snapshot does not hold yet is logged as DISABLED-BEFORE-SNAPSHOT."""

    def __init__(self, tmp_path):
        self.d, self.log, self.failf = tmp_path / "state", tmp_path / "ctl.log", tmp_path / "fail"
        self.d.mkdir(parents=True)
        self.unit_dir, self.night = tmp_path / "u", tmp_path / "n"
        self.snap = self.night / "INSTALLED"
        for t in REPLACED:
            if t != ORIGINALLY_DISABLED:
                (self.d / f"{t}.enabled").touch()
                (self.d / f"{t}.active").touch()
        sc = tmp_path / "fakectl"
        sc.write_text(f"""#!/bin/bash
echo "$@" >> {self.log}
D={self.d}
u="${{@: -1}}"
if [ -e {self.failf} ]; then while IFS= read -r f; do [ -n "$f" ] && case "$*" in *"$f"*) exit 1 ;; esac; done < {self.failf}; fi
case "$*" in
  *is-enabled*) if [ -e "$D/$u.enabled" ]; then echo enabled; else echo disabled; exit 1; fi ;;
  *is-active*) if [ -e "$D/$u.active" ]; then echo active; else echo inactive; exit 3; fi ;;
  *NextElapseUSecRealtime*) if [ -e "$D/$u.enabled" ] && [ -e "$D/$u.active" ]; then echo "Mon 2026-12-07 02:00:00 AWST"; fi ;;
  *"disable --now"*) grep -q "^${{u}}_was=" {self.snap} 2>/dev/null || echo "DISABLED-BEFORE-SNAPSHOT $u" >> {self.log}; rm -f "$D/$u.enabled" "$D/$u.active" ;;
  *"enable --now"*) touch "$D/$u.enabled" "$D/$u.active" ;;
  *" disable "*) rm -f "$D/$u.enabled" ;;
  *" enable "*) touch "$D/$u.enabled" ;;
  *" stop "*) rm -f "$D/$u.active" ;;
  *" start "*) touch "$D/$u.active" ;;
esac
exit 0
""")
        sc.chmod(0o755)
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "NIGHT_DIR": str(self.night), "NIGHT_UNIT_DIR": str(self.unit_dir), "NIGHT_SYSTEMCTL": str(sc)}

    def run(self, *a):
        return subprocess.run(["bash", INSTALLER, *a], capture_output=True, text=True, timeout=60, env=self.env)

    def fail(self, *patterns):
        self.failf.write_text("\n".join(patterns) + "\n") if patterns else self.failf.unlink(missing_ok=True)

    def state(self, t):
        return ("enabled" if (self.d / f"{t}.enabled").exists() else "disabled", "active" if (self.d / f"{t}.active").exists() else "inactive")


def _assert_original(box):
    for t in REPLACED:
        assert box.state(t) == (("disabled", "inactive") if t == ORIGINALLY_DISABLED else ("enabled", "active")), t


def test_the_snapshot_holds_every_replaced_timer_and_is_taken_before_the_first_disable(tmp_path):
    """Control run while writing: `snapshot` moved after the disable loop, with the loop reading the live state -> DISABLED-BEFORE-SNAPSHOT is logged and the first
    assertion fails. (With the loop keyed on the snapshot, as it is, a misplaced snapshot disables nothing - the second assertion catches that.)"""
    box = Box(tmp_path)
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    log = box.log.read_text()
    assert "DISABLED-BEFORE-SNAPSHOT" not in log, "a timer was disabled before the snapshot recorded it"
    assert log.index("disable --now zoe-backup.timer") > 0 and "disable --now zoe-offbox-backup.timer" in log, "control: the replaced timers WERE disabled"
    snap = box.snap.read_text()
    for t in REPLACED:
        want = ("disabled", "inactive") if t == ORIGINALLY_DISABLED else ("enabled", "active")
        assert f"{t}_was={want[0]}" in snap and f"{t}_active={want[1]}" in snap, t
    assert "disable --now zoe-backup-verify.timer" not in log, "an originally-disabled timer is not touched"
    assert not list(box.night.glob("INSTALLED.tmp.*")), "written through a temp file and renamed"


@pytest.mark.parametrize("step", ["unitdir", "daemon-reload", "disable --now zoe-backup.timer", "disable --now zoe-dreaming.timer", "disable --now zoe-offbox-backup.timer",
                                  "enable --now zoe-night-presleep-catchup.timer", "enable --now zoe-night-window-restore-retry.timer", "enable --now zoe-night-window.timer"])
def test_a_failure_at_any_install_step_keeps_the_snapshot_exits_non_zero_and_a_re_run_completes(tmp_path, step):
    """Control run while writing: fail_install made to delete the snapshot -> `box.snap.exists()` fails for every step."""
    box = Box(tmp_path)
    if step == "unitdir":
        box.unit_dir.mkdir()
        box.unit_dir.chmod(0o555)                                                   # the copy step fails
    else:
        box.fail(step)
    r = box.run()
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout, r.stdout + r.stderr
    assert box.snap.exists(), "a failed install keeps the snapshot"
    first = box.snap.read_text()
    _assert_original(box)                                                           # what this run switched off was put back
    box.unit_dir.chmod(0o755) if box.unit_dir.exists() else None
    box.fail()
    r2 = box.run()
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert box.snap.read_text() == first, "the re-run kept the first snapshot"
    r3 = box.run("--uninstall")
    assert r3.returncode == 0 and not box.snap.exists(), r3.stdout
    _assert_original(box)


def test_uninstall_with_a_timer_that_will_not_re_enable_keeps_the_snapshot_then_a_retry_restores_and_removes_it(tmp_path):
    """Control run while writing: the `[ -z "$bad" ] || incomplete` line made a no-op -> the uninstall exits 0 and deletes the snapshot; the first assertion fails."""
    box = Box(tmp_path)
    assert box.run().returncode == 0
    box.fail("enable --now zoe-memory-export.timer")
    r = box.run("--uninstall")
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout and "NOT restored: zoe-memory-export.timer" in r.stdout, r.stdout
    assert box.snap.exists(), "the rollback information is kept"
    assert box.state("zoe-backup.timer") == ("enabled", "active"), "the others were still restored"
    box.fail()
    r2 = box.run("--uninstall")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert not box.snap.exists(), "removed only once every timer is verified back"
    _assert_original(box)


def test_an_originally_disabled_timer_is_still_disabled_after_uninstall(tmp_path):
    """Control run while writing: restore_timer made to enable every recorded timer -> zoe-backup-verify.timer ends enabled and this fails."""
    box = Box(tmp_path)
    assert box.run().returncode == 0
    assert box.run("--uninstall").returncode == 0
    assert box.state(ORIGINALLY_DISABLED) == ("disabled", "inactive")
    assert f"enable --now {ORIGINALLY_DISABLED}" not in box.log.read_text() and f"enable {ORIGINALLY_DISABLED}" not in box.log.read_text()


LEGACY_SNAPSHOT = ("installed=2026-11-11T00:00:00+08:00\ndreaming_timer_was=enabled\ndreaming_timer_left_enabled=0\n"
                   "zoe-backup.timer_was=enabled\nzoe-memory-export.timer_was=enabled\n")   # the older installer's record format, as found on a box


def _legacy_box(tmp_path):
    box = Box(tmp_path)
    box.night.mkdir(parents=True)
    box.snap.write_text(LEGACY_SNAPSHOT)
    for t in ("zoe-dreaming.timer", "zoe-backup.timer", "zoe-memory-export.timer"):     # the older installer stopped them
        (box.d / f"{t}.enabled").unlink()
        (box.d / f"{t}.active").unlink()
    return box


@pytest.mark.parametrize("reinstall_first", [False, True])
def test_uninstall_restores_dreaming_from_an_older_installers_record(tmp_path, reinstall_first):
    """An older installer recorded the dreaming timer as dreaming_timer_was. Control run while writing: uninstall/restore_timer reading only
    zoe-dreaming.timer_was -> the dreaming timer stays disabled and this fails (both paths)."""
    box = _legacy_box(tmp_path)
    if reinstall_first:
        r = box.run()
        assert r.returncode == 0, r.stdout + r.stderr
        assert "zoe-dreaming.timer_was=enabled" in box.snap.read_text(), "the reinstall kept the original record, not the stopped state"
    r = box.run("--uninstall")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.state("zoe-dreaming.timer")[0] == "enabled", r.stdout
    assert box.state("zoe-backup.timer")[0] == "enabled" and box.state("zoe-memory-export.timer")[0] == "enabled"
    assert not box.snap.exists()


def test_a_second_install_never_overwrites_an_existing_snapshot(tmp_path):
    """The first snapshot is the truth. Control run while writing: snapshot() made to re-read every timer -> the reinstall records the timers it had disabled itself
    as disabled and this fails."""
    box = Box(tmp_path)
    assert box.run().returncode == 0
    first = box.snap.read_text()
    assert box.state("zoe-backup.timer") == ("disabled", "inactive")                 # the live box now reads disabled ...
    assert box.run().returncode == 0
    assert box.snap.read_text() == first, "... and the reinstall did not record that"
    # an older, partial snapshot is completed (appended), never rewritten
    box2 = Box(tmp_path / "b")
    box2.night.mkdir()
    box2.snap.write_text("installed=then\nzoe-backup.timer_was=disabled\nzoe-backup.timer_active=inactive\n")
    assert box2.run().returncode == 0
    snap2 = box2.snap.read_text()
    assert snap2.startswith("installed=then\nzoe-backup.timer_was=disabled\n") and "zoe-dreaming.timer_was=enabled" in snap2
    assert "disable --now zoe-backup.timer" not in box2.log.read_text(), "the recorded (first) state decides, not the live one"


# ---- a failed install never leaves the NEW timers on (review on #2778, 2026-12-07) ---------------------------------
NEW_TIMERS = ("zoe-night-presleep-catchup.timer", "zoe-night-window-restore-retry.timer", "zoe-night-window.timer")


def _half_enabling(box):
    """Make the double behave like systemd can: a FAILING `enable --now` has already enabled the timer (the symlink is made) before the start fails."""
    sc = Path(box.env["NIGHT_SYSTEMCTL"])
    body = sc.read_text()
    probe = f'if [ -e {box.failf} ]; then'
    assert body.count(probe) == 1
    half = f'case "$*" in *"enable --now"*) if [ -e {box.failf} ] && grep -qF -- "enable --now $u" {box.failf}; then touch "$D/$u.enabled"; fi ;; esac\n'
    sc.write_text(body.replace(probe, half + probe))


@pytest.mark.parametrize("half", [False, True])
@pytest.mark.parametrize("step", range(3))
def test_a_failure_at_each_enable_step_leaves_no_new_timer_on_and_the_old_ones_back(tmp_path, step, half):
    """Control run 2026-12-07: `rollback_enabled` removed from fail_install -> red at step 1 and 2 (the catch-up timer, then the restore-retry timer too, stay on)
    and, with the half-enabling double, at every step."""
    box = Box(tmp_path)
    if half:
        _half_enabling(box)
    box.fail(f"enable --now {NEW_TIMERS[step]}")
    r = box.run()
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout, r.stdout + r.stderr
    for t in NEW_TIMERS:
        assert box.state(t) == ("disabled", "inactive"), (t, box.state(t))           # none of the new timers is left on
    _assert_original(box)                                                           # and the old nightly schedule is back
    log = box.log.read_text()
    for t in NEW_TIMERS[:step]:                                                     # every one that had been switched on was switched off again, before the old came back
        assert log.rindex(f"disable --now {t}") < log.rindex("enable --now zoe-backup.timer"), t
    box.fail()
    assert box.run().returncode == 0                                                # a re-run completes
    for t in NEW_TIMERS:
        assert box.state(t) == ("enabled", "active"), t


def test_a_failed_re_install_changes_nothing_a_working_install_had(tmp_path):
    """Over a working install: the new timers were already on and the old ones already off. A re-install that fails must leave exactly that - not switch the working
    night timers off, and not switch the old timers back on beside them."""
    box = Box(tmp_path)
    assert box.run().returncode == 0
    before = {t: box.state(t) for t in (*NEW_TIMERS, *REPLACED)}
    assert all(before[t] == ("enabled", "active") for t in NEW_TIMERS) and before["zoe-backup.timer"] == ("disabled", "inactive")
    box.fail("enable --now zoe-night-window.timer")
    r = box.run()
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout
    assert {t: box.state(t) for t in before} == before


# ---- a replaced timer that is RUNNING without being enabled (review on #2778, 2026-12-07) ----------------------------
RUNNING_NOT_ENABLED = "zoe-offbox-backup.timer"


def _running_not_enabled(tmp_path):
    box = Box(tmp_path)
    (box.d / f"{RUNNING_NOT_ENABLED}.enabled").unlink()                              # started by hand: active, not enabled
    assert box.state(RUNNING_NOT_ENABLED) == ("disabled", "active")
    return box


def test_a_replaced_timer_running_without_being_enabled_is_stopped_and_uninstall_starts_it_again(tmp_path):
    """Control run 2026-12-07: the stop branch removed from the install loop -> the timer is still active after the install (it would fire beside the night flow)."""
    box = _running_not_enabled(tmp_path)
    r = box.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.state(RUNNING_NOT_ENABLED) == ("disabled", "inactive"), "it would still run beside the night flow"
    snap = box.snap.read_text()
    assert f"{RUNNING_NOT_ENABLED}_was=disabled" in snap and f"{RUNNING_NOT_ENABLED}_active=active" in snap
    assert box.state(ORIGINALLY_DISABLED) == ("disabled", "inactive") and f"stop {ORIGINALLY_DISABLED}" not in box.log.read_text(), "a timer that was simply off is not touched"
    r = box.run("--uninstall")
    assert r.returncode == 0 and not box.snap.exists(), r.stdout + r.stderr
    assert box.state(RUNNING_NOT_ENABLED) == ("disabled", "active"), "back exactly as it was: running, not enabled"


def test_a_failed_install_starts_the_running_not_enabled_timer_again(tmp_path):
    box = _running_not_enabled(tmp_path)
    box.fail("enable --now zoe-night-window.timer")
    r = box.run()
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout
    assert box.state(RUNNING_NOT_ENABLED) == ("disabled", "active")
    for t in NEW_TIMERS:
        assert box.state(t) == ("disabled", "inactive"), t


def test_an_install_that_cannot_stop_the_running_not_enabled_timer_fails_and_puts_everything_back(tmp_path):
    box = _running_not_enabled(tmp_path)
    box.fail(f"stop {RUNNING_NOT_ENABLED}")
    r = box.run()
    assert r.returncode != 0 and "INCOMPLETE" in r.stdout and "could not stop" in r.stdout
    assert box.state("zoe-backup.timer") == ("enabled", "active") and box.state(RUNNING_NOT_ENABLED)[1] == "active"
