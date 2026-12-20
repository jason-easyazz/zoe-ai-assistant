"""The DAYTIME REHEARSAL of the whole night (``night_window.sh --rehearse-night``): the night's own path (preflight, stops, the night model's load with its fallbacks,
the speed probe, every job, the restore) with every job in its practice mode, a report that is never mistaken for a night, and the landing-style gate. Owner rule
2026-11-09: no night job runs for the first time at night. Fakes only (tests/unit/test_night_window.py's FakeHost, the profile tests' FakeProxy).
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_night_profiles as P  # noqa: E402
from test_night_profiles import _fresh_proxies  # noqa: E402,F401 - autouse: a fresh FakeProxy list
from test_night_window import _private_locks, at, make, stopped_nothing, wake_order  # noqa: E402,F401

nw = P.nw
ARGV = ["--rehearse-night"]
#: every job name ``configure`` accepts (its own unknown-job list)
ALL_NAMES = ("digest", "extract_prepass", "dreaming", "night_mind", "struggle_proposals", "self_review", "omi_cleanread", "omi_day_review")


def kw(tmp_path, **extra):
    return {**P.ALL_JOBS, "night_extract_script": P.REPO / "scripts" / "maintenance" / "zoe-night-extract.py", "unit_env_file": tmp_path / "absent.env", **extra}


def gate(host, busy=()):
    """The double answers night_busy.sh per kind: rc 0 = that kind of work must pause."""
    orig = host.run

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv and str(argv[0]).endswith("night_busy.sh"):
            host.cmds.append((list(argv), mutating))
            return nw.bk.Result(0 if argv[1] in busy else 1, "")
        return orig(argv, timeout, mutating, env)
    host.run = run


def rehearsal(tmp_path, profile="26b-tuned", *, start=None, busy=(), argv=(), busy_units=(), **hkw):
    if busy_units:
        hkw["busy"] = busy_units
    w, host, cfg = P.night(tmp_path, profile, argv=list(ARGV) + list(argv), cfg_kw=kw(tmp_path), job_s=60.0, start=start or at(11, 0), **hkw)
    w.mode = w.rec["mode"] = nw.run_mode(cfg)                        # what main() hands the window
    gate(host, busy)
    return w, host, cfg


def job_argvs(host):
    return [j["argv"] for j in host.jobs_run if j["argv"][0] != "curl"]


def test_the_switch_configures_the_nights_jobs_with_no_fallback_post_job_or_after_stage(tmp_path):
    w, host, cfg = rehearsal(tmp_path, argv=["--post-jobs", "router_train", "--after-stages", "voice_regression"])
    assert cfg.rehearse_night and not cfg.rehearse and not cfg.exploratory and not cfg.night_only
    assert cfg.jobs == nw.NightCfg().jobs and not cfg.fallback_4b and cfg.post_jobs == () and cfg.after_stages == ()
    assert w.mode == "rehearse-night" and nw.run_mode(nw.NightCfg()) == "night"
    assert set(nw.REHEARSAL_ARGS) == set(ALL_NAMES)                                         # every job the window can run has a practice mode


@pytest.mark.parametrize("other", [["--rehearse-repass"], ["--repass-only"], ["--trial"], ["--night-mind-cmd", "echo {model_url}"]])
def test_the_rehearsal_refuses_to_combine_with_another_run_or_an_unprovable_night_mind(tmp_path, other):
    args = nw.build_parser().parse_args(ARGV + other + ["--router-selftrain=off"])
    with pytest.raises(nw.Refused):
        nw.configure(args, nw.NightCfg(unit_env_file=tmp_path / "absent.env"))


@pytest.mark.parametrize("profile", ["26b-tuned", "12b"])
def test_a_rehearsal_runs_the_whole_night_with_every_job_in_its_practice_mode_and_restores(tmp_path, profile):
    w, host, cfg = rehearsal(tmp_path, profile)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.idx("--user stop") < host.idx("systemd-run")                                 # asleep first, then the night model
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    argvs = job_argvs(host)
    assert {Path(a[1]).name for a in argvs} == {Path(j.argv[1]).name for j in nw.build_jobs(cfg) if j.argv} and len(argvs) == len(ALL_NAMES)
    for a in argvs:
        assert a.count("--dry-run") == 1, a                                                  # EVERY job in its no-write mode
    nm = next(a for a in argvs if a[1].endswith("zoe-night-mind.py"))
    assert nm[nm.index("--mode") + 1] == "shadow" and "enforce" not in nm                    # the explicit mode would otherwise win over --dry-run
    assert not any(j["backend"] in ("4B", "post", "after") for j in w.jobs)                 # no fallback, router stage or awake stage
    assert all(j["backend"] == "12B" for j in w.jobs)


def test_the_rehearsal_report_is_marked_and_never_counts_as_tonights_window(tmp_path):
    w, host, cfg = rehearsal(tmp_path)
    (cfg.report_dir).mkdir(parents=True, exist_ok=True)
    (cfg.report_dir / "ALARM").write_text("last night's alarm\n")
    assert w.run() == nw.EXIT_OK, w.outcome
    (md,) = cfg.report_dir.glob("*-rehearse-night.md")
    js = json.loads(md.with_suffix(".json").read_text())
    assert js["mode"] == "rehearse-night"
    text = md.read_text()
    assert "(rehearse-night)" in text.splitlines()[0] and "REHEARSAL, NOT A NIGHT" in text
    today = md.name[:10]
    assert nw.night_report_state(cfg.report_dir, today) == ("none", "")                     # tonight's window still runs
    assert (cfg.report_dir / "ALARM").read_text() == "last night's alarm\n"                  # a real night's ALARM is never cleared by a rehearsal
    assert not list(cfg.night_dir.glob("load_failures*.json"))                               # tonight's breaker is never moved
    assert w.rec["rehearsal_load"][-1]["ok"] is True


def test_red_control_the_same_run_as_a_night_counts_and_writes_the_breaker(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=kw(tmp_path), job_s=60.0)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert nw.night_report_state(cfg.report_dir, next(cfg.report_dir.glob("*.md")).name[:10])[0] == "ran"
    assert list(cfg.night_dir.glob("load_failures*.json"))
    assert not any("--dry-run" in a for a in job_argvs(host))


def test_a_failed_job_fails_the_rehearsal_loudly_and_still_restores(tmp_path):
    w, host, cfg = rehearsal(tmp_path, job_rc={"zoe-night-mind.py": 1})
    assert w.run() == nw.EXIT_JOBS_FAILED
    assert wake_order(host) == list(nw.RESTORE_ORDER) and w.restore_ok
    assert not any(j["backend"] == "4B" for j in w.jobs)
    assert next(cfg.report_dir.glob("*-rehearse-night.md"))


def test_a_load_failure_takes_the_same_fallbacks_restores_and_leaves_the_breaker_and_alarm_alone(tmp_path):
    w, host, cfg = rehearsal(tmp_path, llm_dies=True)
    rc = w.run()
    assert rc != nw.EXIT_OK and w.restore_ok
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    models = [P.model_of(a) for a in P.llm_starts(host)]
    assert P.F26 in models and any(m != P.F26 for m in models)                               # the 26B's attempts, then the same-night 12b fallback (which also dies here)
    assert not (cfg.report_dir / "ALARM").exists() and not list(cfg.night_dir.glob("load_failures*.json"))
    assert host.jobs_run == [] or all("--dry-run" in a for a in job_argvs(host))
    assert any(not r["ok"] for r in w.rec["rehearsal_load"])


def test_a_rehearsal_whose_restore_fails_is_loud_in_its_own_alarm_and_leaves_the_nights_alarm_byte_for_byte(tmp_path):
    w, host, cfg = rehearsal(tmp_path, unhealthy=(nw.KOKORO,))
    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    real = b"*** NIGHT WINDOW RESTORE FAILED ***\nrun night-0001: still down or unhealthy: example-unit\n"
    (cfg.report_dir / "ALARM").write_bytes(real)
    assert w.run() == nw.EXIT_RESTORE_FAILED and not w.restore_ok                            # the same exit as a night's failed restore
    assert (cfg.report_dir / "ALARM").read_bytes() == real                                   # the real night's evidence survives untouched
    own = (cfg.report_dir / "ALARM-rehearsal").read_text()
    assert own.startswith("*** NIGHT WINDOW RESTORE FAILED ***") and nw.KOKORO in own and w.run_id in own


def test_red_control_a_real_nights_failed_restore_still_writes_the_alarm(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=kw(tmp_path), job_s=60.0, unhealthy=(nw.KOKORO,))
    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    (cfg.report_dir / "ALARM").write_text("an older alarm\n")
    assert w.run() == nw.EXIT_RESTORE_FAILED
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert alarm.startswith("*** NIGHT WINDOW RESTORE FAILED ***") and nw.KOKORO in alarm and w.run_id in alarm
    assert not (cfg.report_dir / "ALARM-rehearsal").exists()


REAL_ALARM = b"*** NIGHT WINDOW RESTORE FAILED ***\nrun night-0001: still down or unhealthy: example-unit\n"


def trap_recovery(tmp_path, host):
    """What the wrapper's EXIT trap (and the retry timer) runs: ``--restore-only`` with NO ``--rehearse-night``, a fresh process with the default config, on the same dirs."""
    _w, _h, rcfg = make(tmp_path, argv=["--restore-only"])
    assert not rcfg.rehearse_night
    return nw.main(["--restore-only", "--night-dir", str(rcfg.night_dir)], host_factory=lambda lg: host, cfg=rcfg), rcfg


def left_behind(tmp_path, w, host, cfg):
    """A rehearsal (or a night) whose restore failed: the marker stays for the trap, and a real night's ALARM with known bytes is already there."""
    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    (cfg.report_dir / "ALARM").write_bytes(REAL_ALARM)
    assert w.run() == nw.EXIT_RESTORE_FAILED and cfg.marker.exists()
    (cfg.report_dir / "ALARM-rehearsal").unlink(missing_ok=True)
    host.cmds.clear()


@pytest.mark.parametrize("recovers", [True, False])
def test_the_traps_restore_only_after_a_rehearsal_touches_only_the_rehearsal_alarm(tmp_path, recovers):
    """Codex P1 on #3084: the trap's --restore-only defaulted to a real night and overwrote (failed) or deleted (succeeded) the real night's ALARM."""
    w, host, cfg = rehearsal(tmp_path, unhealthy=(nw.KOKORO,))
    left_behind(tmp_path, w, host, cfg)
    assert json.loads(cfg.marker.read_text())["mode"] == "rehearse-night"
    if recovers:
        (cfg.report_dir / "ALARM-rehearsal").write_text("an earlier rehearsal alarm\n")
        host.unhealthy.discard(nw.KOKORO)
    rc, rcfg = trap_recovery(tmp_path, host)
    assert wake_order(host) == [nw.KOKORO]                                                   # the recovery really ran the restore
    assert (cfg.report_dir / "ALARM").read_bytes() == REAL_ALARM                              # the real night's evidence, byte for byte
    if recovers:
        assert rc == nw.EXIT_OK and not cfg.marker.exists() and not (cfg.report_dir / "ALARM-rehearsal").exists()
    else:
        assert rc == nw.EXIT_RESTORE_FAILED and nw.KOKORO in (cfg.report_dir / "ALARM-rehearsal").read_text()
        assert json.loads(cfg.marker.read_text())["mode"] == "rehearse-night"                 # the rewritten marker keeps the run's identity for the NEXT recovery
        (cfg.report_dir / "ALARM-rehearsal").unlink()
        host.unhealthy.discard(nw.KOKORO)
        rc2, _ = trap_recovery(tmp_path, host)
        assert rc2 == nw.EXIT_OK and (cfg.report_dir / "ALARM").read_bytes() == REAL_ALARM


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("recovers", [True, False])
def test_red_control_the_traps_restore_only_after_a_night_or_a_marker_without_a_mode_still_owns_the_real_alarm(tmp_path, recovers, legacy):
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=kw(tmp_path), job_s=60.0, unhealthy=(nw.KOKORO,))
    left_behind(tmp_path, w, host, cfg)
    if legacy:                                                                               # written by the older build: no "mode" field = a real night, as before
        data = json.loads(cfg.marker.read_text())
        del data["mode"]
        cfg.marker.write_text(json.dumps(data))
    if recovers:
        host.unhealthy.discard(nw.KOKORO)
    rc, _ = trap_recovery(tmp_path, host)
    assert wake_order(host) == [nw.KOKORO]
    if recovers:
        assert rc == nw.EXIT_OK and not (cfg.report_dir / "ALARM").exists() and not cfg.marker.exists()
    else:
        alarm = (cfg.report_dir / "ALARM").read_bytes()
        assert rc == nw.EXIT_RESTORE_FAILED and alarm != REAL_ALARM and nw.KOKORO.encode() in alarm
    assert not (cfg.report_dir / "ALARM-rehearsal").exists()


@pytest.mark.parametrize("hh,mm", [(1, 50), (2, 30), (4, 30), (6, 59), (1, 0), (0, 20)])
def test_the_rehearsal_refuses_the_night_and_the_voice_test_hours_before_anything_is_stopped(tmp_path, hh, mm):
    w, host, cfg = rehearsal(tmp_path, start=at(hh, mm))                                       # 01:00 and 00:20: its 95-min cap would still run at 01:50
    assert w.run() == nw.EXIT_REFUSED and host.jobs_run == [] and stopped_nothing(host), (hh, mm)
    assert not list(cfg.report_dir.glob("*.json")) or json.loads(next(cfg.report_dir.glob("*.json")).read_text())["mode"] != "night"


@pytest.mark.parametrize("kind", ["voice", "test"])
def test_the_rehearsal_refuses_while_night_busy_says_pause(tmp_path, kind):
    w, host, cfg = rehearsal(tmp_path, busy=(kind,))
    assert w.run() == nw.EXIT_REFUSED and host.jobs_run == [] and stopped_nothing(host)
    assert any(f"night_busy.sh {kind}" in e["msg"] for e in w.rec["events"])


def test_the_rehearsal_holds_the_brain_window_lock_and_refuses_when_a_lander_holds_it(tmp_path):
    w, host, cfg = rehearsal(tmp_path)
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert w.run() == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    assert host.jobs_run == [] and stopped_nothing(host)
    (tmp_path / "b").mkdir()
    w2, host2, cfg2 = rehearsal(tmp_path / "b")
    seen = []
    orig = host2.run_watched

    def watched(argv, *a, **k):
        if argv[0] != "curl":                                       # while a job runs, the lock is the rehearsal's: a lander's non-blocking take fails
            fd2 = os.open(cfg2.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            try:
                fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except OSError:
                seen.append("held")
            finally:
                os.close(fd2)
        return orig(argv, *a, **k)
    host2.run_watched = watched
    assert w2.run() == nw.EXIT_OK, w2.outcome
    assert seen and set(seen) == {"held"}


def test_an_afternoon_rehearsal_is_allowed_control(tmp_path):
    w, host, cfg = rehearsal(tmp_path, start=at(14, 0))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert any(a[0].endswith("night_busy.sh") and a[1] == k for a, _m in host.cmds for k in ("voice", "test"))


# ── ONE fixed end for a rehearsal, through the preflight's waits (Codex P1 on #3084) ──

from test_night_window import _waits_then_clears  # noqa: E402


def test_a_rehearsal_that_waits_into_the_01_50_bound_is_refused_after_the_wait_before_anything_stops(tmp_path):
    """00:10 passes the gate (100 min to 01:50 >= the 95-min cap); a 15-min quiet-box wait then leaves 85: refused at 00:25, nothing stopped, a refused rehearsal report."""
    w, host, cfg = rehearsal(tmp_path, start=at(0, 10), busy_units=("zoe-backup.service",))
    cfg.busy_wait_max_min = 60.0
    _waits_then_clears(host, 15)
    assert w.run() == nw.EXIT_REFUSED and "01:50" in w.outcome and "Nothing was stopped" in w.outcome
    assert stopped_nothing(host) and host.jobs_run == [] and host.t < at(1, 50)
    js = json.loads(next(cfg.report_dir.glob("*-rehearse-night.json")).read_text())
    assert js["mode"] == "rehearse-night" and js["outcome"].startswith("refused")


def test_a_wait_that_would_cross_into_the_quiet_span_refuses_before_anything_stops(tmp_path):
    w, host, cfg = rehearsal(tmp_path, start=at(0, 10), argv=["--cap-min", "40"], busy_units=("zoe-backup.service",))
    cfg.busy_wait_max_min = 300.0
    _waits_then_clears(host, 110)                                   # quiet only at 02:00, inside the span
    assert w.run() == nw.EXIT_REFUSED
    assert stopped_nothing(host) and host.jobs_run == [] and host.t < at(1, 50)


def test_a_rehearsals_end_is_the_next_01_50_and_the_nights_is_untouched(tmp_path):
    w, host, cfg = rehearsal(tmp_path, start=at(0, 30), argv=["--cap-min", "60"], busy_units=("zoe-backup.service",))
    cfg.busy_wait_max_min = 60.0
    _waits_then_clears(host, 5)
    w.preflight()
    assert w.end_by_epoch == at(1, 50) and w.t0_epoch + w.cap_min * 60.0 <= at(1, 50) + 1e-6
    (tmp_path / "n").mkdir()
    w2, host2, cfg2 = P.night(tmp_path / "n", "26b-tuned", argv=["--anytime", "--cap-min", "60"], cfg_kw=kw(tmp_path / "n"), start=at(0, 30))
    w2.preflight()
    assert w2.end_by_epoch == at(3, 55)                             # the real night keeps its own 03:55 bound


def test_a_daytime_rehearsal_that_waits_keeps_its_full_cap(tmp_path):
    w, host, cfg = rehearsal(tmp_path, start=at(11, 0), busy_units=("zoe-backup.service",))
    cfg.busy_wait_max_min = 60.0
    _waits_then_clears(host, 15)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert w.cap_min == cfg.cap_min == 95.0
