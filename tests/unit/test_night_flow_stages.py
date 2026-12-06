"""The single night flow's STAGE TABLE (docs/knowledge/night-flow-plan-2026-12-01.md): order, needs, budgets, skip priority, failure isolation, and the backup-before-digest guarantee.

Uses the Host-seam doubles of test_night_window.py / test_night_presleep.py; nothing real is touched and no clock is read.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO / "scripts" / "perf"))
sys.path.insert(0, str(REPO / "scripts" / "night"))

import night_window as nw  # noqa: E402
from test_night_presleep import started  # noqa: E402
from test_night_window import SYSTEMD, _private_locks, at, make, wake_order  # noqa: E402,F401

SETUP_SYSTEMD = REPO / "scripts" / "setup" / "systemd"   # the stage bodies and the watchdog live here, not beside the night unit
PHASE_ORDER = ["pre", "listen", "think", "learn", "wake", "post"]
AFTER = ",".join(nw.POST_STAGE_NAMES)
POST_ARGV = ["--after-stages", AFTER]


def stage_cfg(tmp_path, pending=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "router_selftrain.py"
    script.write_text("# stand-in")
    p = tmp_path / "pending.json"
    if pending:
        p.write_text("{}")
    return {"selftrain_script": script, "selftrain_pending": p}


def run_flow(tmp_path, *, pending=True, extra=(), start=None, **kw):
    w, host, cfg = make(tmp_path, argv=[*POST_ARGV, *extra], cfg_kw=stage_cfg(tmp_path, pending), start=start or at(2, 0), job_s=120.0, **kw)
    return w, host, cfg


def after_runs(host):
    return [c for c in host.joined() if "night-flow-stage" in c]


# ── the table itself ─────────────────────────────────────────────────────────────────────────────────────────────

def test_the_table_is_one_ordered_flow_with_one_stop_and_one_restore():
    orders = [s.order for s in nw.FLOW_STAGES]
    assert orders == sorted(orders) and len(set(orders)) == len(orders) and orders[0] == 1
    phases = [PHASE_ORDER.index(s.phase) for s in nw.FLOW_STAGES]
    assert phases == sorted(phases), "pre, listen, think, learn, wake, post - never interleaved"
    assert [s.name for s in nw.FLOW_STAGES if s.phase == "wake"] == ["restore"], "exactly one restore a night"
    assert nw.FLOW_STAGES[-1].name == "backup_verify"


def test_every_stage_declares_what_it_needs_a_budget_and_a_cap():
    allowed = {"brain", "zoe-data", "12b", "gpu", "quiet", "network", "nothing"}
    for s in nw.FLOW_STAGES:
        assert s.needs and set(s.needs) <= allowed, s.name
        assert s.budget_s > 0 and s.body, s.name
        if s.name != "twelve_b_jobs":
            assert s.cap_s >= s.budget_s, s.name              # the 12B's stage is bounded by the window's cap, not by a number here


def test_what_needs_the_brain_runs_before_the_sleep_or_after_the_restore_never_inside_it():
    inside = [s for s in nw.FLOW_STAGES if s.phase in ("listen", "think", "learn")]
    assert inside and not [s.name for s in inside if {"brain", "zoe-data"} & set(s.needs)]
    for s in nw.FLOW_STAGES:
        if {"brain", "zoe-data"} & set(s.needs):
            assert s.phase == "post", s.name
    restore = next(s.order for s in nw.FLOW_STAGES if s.name == "restore")
    assert all(s.order > restore for s in nw.FLOW_STAGES if s.phase == "post")


def test_the_12b_keeps_priority_inside_the_sleep():
    order = {s.name: s.order for s in nw.FLOW_STAGES}
    assert order["twelve_b_jobs"] < order["router_train"], "the learn stage only gets what the 12B's jobs leave"
    assert not next(s for s in nw.FLOW_STAGES if s.name == "twelve_b_jobs").skippable
    assert next(s for s in nw.FLOW_STAGES if s.name == "router_train").skippable


def test_the_off_box_copy_of_the_store_happens_before_the_digest_mutates_it():
    order = {s.name: s.order for s in nw.FLOW_STAGES}
    assert order["training_prep"] < order["backup"] < order["memory_export"] < order["twelve_b_jobs"] < order["restore"]
    assert next(s for s in nw.FLOW_STAGES if s.name == "memory_export").phase == "pre"
    assert order["backup"] < order["offbox_backup"], "the post-restore off-box upload ships tonight's backup"
    assert "digest" in nw.NightCfg().jobs and nw.NightCfg().presleep_units == ("zoe-backup.service", "zoe-memory-export.service")


def test_the_presleep_runs_training_then_backup_then_export_before_any_stop(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--presleep-extra", "zoe-training.service"])
    nw.run_presleep(cfg, host, host.log)
    assert [c.split()[-1] for c in started(host)] == ["zoe-training.service", "zoe-backup.service", "zoe-memory-export.service"]
    assert not [c for c in host.joined() if "--user stop" in c], "nothing is stopped by the pre-sleep phase"
    (tmp_path / "catchup").mkdir()
    w2, host2, cfg2 = make(tmp_path / "catchup", argv=["--presleep-extra", "zoe-training.service"], start=at(9, 0))
    nw.run_presleep(cfg2, host2, host2.log, catchup=True)
    assert [c.split()[-1] for c in started(host2)] == ["zoe-backup.service", "zoe-memory-export.service"], "the boot catch-up never runs the extras"


def test_a_failed_training_prep_does_not_block_the_backup_or_the_export(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--presleep-extra", "zoe-training.service"], fail_run=("zoe-training.service",))
    st = nw.run_presleep(cfg, host, host.log)
    assert st["zoe-training.service"]["rc"] != 0 and st["zoe-backup.service"]["rc"] == 0 and st["zoe-memory-export.service"]["rc"] == 0


# ── the post-restore stages ──────────────────────────────────────────────────────────────────────────────────────

def test_post_stage_priorities_are_distinct_and_the_offsite_copy_is_kept_longest():
    prios = {s.name: s.priority for s in nw.FLOW_STAGES if s.phase == "post"}
    assert sorted(prios.values()) == [1, 2, 3, 4, 5]
    assert prios["offbox_backup"] == 1 and prios["voice_regression"] == 2
    assert prios["backup_verify"] == max(prios.values())           # the drill is the first thing dropped: it retries tomorrow


def test_plan_after_drops_the_highest_priority_numbers_first_and_keeps_flow_order():
    jobs = nw.build_after_jobs(nw.NightCfg(after_stages=nw.POST_STAGE_NAMES))
    assert [j.name for j in jobs] == list(nw.POST_STAGE_NAMES)
    total = sum(j.plan_s for j in jobs)
    kept, dropped = nw.plan_after(jobs, total)
    assert [j.name for j in kept] == list(nw.POST_STAGE_NAMES) and dropped == []
    kept, dropped = nw.plan_after(jobs, total - 1)
    assert [j.name for j in dropped] == ["backup_verify"]
    kept, dropped = nw.plan_after(jobs, 100.0)                       # almost nothing left: not even the offsite backup's plan (900 s) fits, nothing runs
    assert kept == [] and {j.name for j in dropped} == set(nw.POST_STAGE_NAMES)
    kept, dropped = nw.plan_after(jobs, 1800.0)                      # drops backup_verify (5), router_finish (4), serena_restart (3): voice (900) + offbox (900) fit
    assert [j.name for j in kept] == ["voice_regression", "offbox_backup"]
    assert {j.name for j in dropped} == {"backup_verify", "router_finish", "serena_restart"}
    kept, dropped = nw.plan_after(jobs, 25 * 60.0)                   # 25 min: only the offsite copy (priority 1) survives
    assert [j.name for j in kept] == ["offbox_backup"]


def test_the_voice_regression_runs_before_the_serena_restart_and_the_unit_has_no_timer():
    order = {s.name: s.order for s in nw.FLOW_STAGES}
    assert order["voice_regression"] < order["serena_restart"]
    for unit in nw.POST_STAGE_UNITS.values():
        assert (SETUP_SYSTEMD / unit).exists(), unit                          # the service stays: it is the stage's body
        assert not (SETUP_SYSTEMD / unit.replace(".service", ".timer")).exists(), f"{unit} must not keep its own timer"


def test_the_whole_night_runs_in_flow_order_and_ends_with_one_restore(tmp_path):
    w, host, _ = run_flow(tmp_path)
    assert w.run() in (nw.EXIT_OK, nw.EXIT_JOBS_FAILED), w.outcome
    assert wake_order(host) == list(nw.RESTORE_ORDER) and host.count(f"--user start {nw.BRAIN}") == 1, "one restore"
    ran = [j["name"] for j in w.jobs if j["backend"] == "after"]
    expected = [n for n in nw.POST_STAGE_NAMES]
    assert ran == expected
    runs = after_runs(host)
    assert [r.split()[-1] for r in runs] == [nw.POST_STAGE_UNITS[n] for n in nw.POST_STAGE_NAMES if n in nw.POST_STAGE_UNITS]
    restore_at = host.idx(f"--user start {nw.ZOE_DATA}")
    assert min(i for i, c in enumerate(host.joined()) if "night-flow-stage" in c) > restore_at, "every post stage runs after the restore"


def test_a_failing_post_stage_never_stops_the_next_one_nor_the_restore(tmp_path):
    w, host, _ = run_flow(tmp_path, job_rc={"-c": 1})            # every unit stage's wrapper exits 1 (the job name of `bash -c ...` is its argv[1])
    w.run()
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    statuses = {j["name"]: j["status"] for j in w.jobs if j["backend"] == "after"}
    assert len(statuses) == len(nw.POST_STAGE_NAMES) and "backup_verify" in statuses and statuses["backup_verify"] != "not run"


def test_a_post_stage_that_raises_is_isolated(tmp_path):
    w, host, _ = run_flow(tmp_path)
    orig = host.run_watched

    def boom(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "zoe-voice-regression.service" in argv:
            raise nw.Aborted("signal 15")
        return orig(argv, timeout, env, tick, log_path, interval)
    host.run_watched = boom
    w.run()
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    assert any("zoe-offbox-backup.service" in c for c in host.joined()), "the stage after the failing one still ran"
    assert any("--user stop zoe-voice-regression.service" in c for c in host.joined()), "a killed unit stage is stopped, not left running"


def test_a_timed_out_unit_stage_is_stopped_and_the_stage_env_is_unset(tmp_path):
    w, host, _ = run_flow(tmp_path, job_rc={"-c": 124})
    w.run()
    cmds = host.joined()
    assert any(c.startswith("systemctl --user stop zoe-voice-regression.service") for c in cmds)
    assert any(c.startswith("systemctl --user unset-environment NIGHT_FLOW_STAGE") for c in cmds)        # the wrapper's own unset is part of the job text, this is the cleanup after a timeout
    assert "set-environment NIGHT_FLOW_STAGE=1" in nw.FLOW_STAGE_SCRIPT and "unset-environment NIGHT_FLOW_STAGE" in nw.FLOW_STAGE_SCRIPT


def test_the_router_ratchet_stage_is_idle_without_a_candidate_and_the_rest_still_run(tmp_path):
    w, host, _ = run_flow(tmp_path, pending=False)
    w.run()
    rec = next(j for j in w.jobs if j["name"] == "router_finish")
    assert rec["status"] == "idle" and "no candidate" in rec["notes"][0]
    assert any(j["name"] == "voice_regression" and j["status"] != "idle" for j in w.jobs)


def test_stages_that_need_the_brain_are_skipped_when_it_is_not_answering_and_the_rest_still_run(tmp_path):
    w, host, _ = run_flow(tmp_path, unhealthy=(nw.BRAIN,))
    w.run_after_jobs()                                                      # the restore step is not under test here: the brain simply does not answer
    by = {j["name"]: j for j in w.jobs if j["backend"] == "after"}
    assert by["voice_regression"]["status"] == "skipped" and "brain" in by["voice_regression"]["notes"][0]
    assert by["router_finish"]["status"] == "skipped"
    assert by["offbox_backup"]["status"] != "skipped" and by["serena_restart"]["status"] != "skipped"      # they need nothing


def test_little_time_left_drops_the_low_priority_stages_with_a_line_each(tmp_path):
    w, host, cfg = run_flow(tmp_path)
    w.cfg.flow_end = int(w.minutes_now()) + 25                              # 25 minutes left for ~56 minutes of plans
    w.run_after_jobs()
    by = {j["name"]: j for j in w.jobs if j["backend"] == "after"}
    for name in ("backup_verify", "router_finish", "serena_restart", "voice_regression"):
        assert by[name]["status"] == "skipped" and "dropped for time" in by[name]["notes"][0], name
    assert by["offbox_backup"]["status"] != "skipped"                       # priority 1 survives


def test_an_overrunning_early_stage_leaves_the_later_higher_priority_stages_their_planned_time(tmp_path):
    """Review: plan_after keeps every stage, but each exec_job used to get ALL the time left, so a router_finish and a voice replay that each ran to their kill
    time ate the off-box backup's (priority 1) share and it was skipped. Now an earlier stage's kill time keeps the plan_s of every later kept stage with a
    higher priority. Control run: the reserve removed from run_after_jobs -> offbox_backup is skipped ('only 0 min left ...')."""
    w, host, _ = run_flow(tmp_path)
    w.cfg.flow_end = int(w.minutes_now()) + 115                             # e.g. 03:55 to 05:50, a candidate pending: ~56 min of plans fit
    orig = host.run_watched
    timeouts: dict = {}

    def overrun(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        name = argv[-1] if "night-flow-stage" in argv else os.path.basename(argv[1])
        timeouts[name] = timeout
        res = orig(argv, timeout, env, tick, log_path, interval)
        if name in (os.path.basename(str(w.cfg.selftrain_script)), "zoe-voice-regression.service"):
            host.t += timeout - host.job_s                                   # ran to its kill time
            return type(res)(124, "")
        return res
    host.run_watched = overrun
    w.run_after_jobs()
    by = {j["name"]: j for j in w.jobs if j["backend"] == "after"}
    assert by["offbox_backup"]["status"] not in ("skipped", "no time"), by["offbox_backup"]
    assert timeouts["zoe-offbox-backup.service"] >= nw.flow_stage("offbox_backup").budget_s     # it got at least its planned share
    # the router stage (priority 4) left the voice replay (2), serena (3) and the off-box copy (1) their plans; the replay (2) left the off-box copy its plan
    left0 = 115 * 60.0 - 60.0
    rf = os.path.basename(str(w.cfg.selftrain_script))
    assert timeouts[rf] <= left0 - sum(nw.flow_stage(n).budget_s for n in ("voice_regression", "serena_restart", "offbox_backup")) + 1


def test_unknown_after_stage_is_refused_at_configuration(tmp_path):
    with pytest.raises(nw.Refused):
        make(tmp_path, argv=["--after-stages", "voice_regression,nonsense"])


def test_the_unit_carries_every_post_stage_in_flow_order_and_the_training_prep():
    body = "\n".join(ln for ln in (REPO / "scripts/night/systemd/zoe-night-window.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    line = next(ln for ln in body.splitlines() if ln.startswith("ExecStart="))
    stages = re.search(r"--after-stages (\S+)", line).group(1).split(",")
    assert stages == list(nw.POST_STAGE_NAMES)
    assert "--presleep --presleep-extra zoe-training.service" in body
    parsed = nw.configure(nw.build_parser().parse_args(line.split("night_window.sh", 1)[1].split()))
    assert parsed.after_stages == tuple(nw.POST_STAGE_NAMES) and parsed.flow_end == 5 * 60 + 50


def test_the_flow_ends_before_the_household_wakes_and_voice_is_back_at_the_existing_end_by():
    cfg = nw.NightCfg()
    assert cfg.end_by == 3 * 60 + 55, "voice is back by the existing end-by"
    assert cfg.end_by < cfg.flow_end <= 6 * 60
    assert cfg.flow_end - cfg.end_by >= sum(s.budget_s for s in nw.FLOW_STAGES if s.phase == "post") / 60 * 0.5, "the post stages have room"
    assert next(s for s in nw.FLOW_STAGES if s.name == "restore").order > next(s for s in nw.FLOW_STAGES if s.name == "twelve_b_jobs").order


# ── the planned sleep is not an outage ───────────────────────────────────────────────────────────────────────────

def test_the_telegram_watchdog_stands_down_while_the_window_marker_exists():
    body = "\n".join(ln for ln in (SETUP_SYSTEMD / "flue-zoe-telegram-watchdog.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    exec_line = next(ln for ln in body.splitlines() if ln.startswith("ExecStart="))
    assert exec_line.index("WINDOW_OPEN") < exec_line.index("systemctl --user restart"), "the marker check comes before any restart"
    assert "exit 0" in exec_line


def test_the_health_check_already_skips_the_spine_while_the_marker_exists():
    src = (REPO / "scripts/maintenance/zoe_health.py").read_text()
    assert "NIGHT_MARKER" in src and "night_open" in src and "night window open: spine probes skipped" in src


# ── a failing AWAKE stage degrades the night, never reddens it ──────────────────────────────────────────────────────

def test_a_failing_awake_stage_marks_the_night_degraded_not_failed(tmp_path):
    w, host, _ = run_flow(tmp_path, job_rc={"-c": 1})            # every unit stage's wrapper exits 1
    rc = w.run()
    assert rc == nw.EXIT_OK, (rc, w.outcome)
    after = [j for j in w.jobs if j["backend"] == "after"]
    assert any(str(j["status"]).startswith("failed") for j in after), "the failure is still recorded per stage"
    assert w.outcome.startswith("degraded:") and "voice_regression@after" in w.outcome, w.outcome
    assert wake_order(host) == list(nw.RESTORE_ORDER)


def test_a_failed_restore_still_reddens_the_unit_and_runs_no_awake_stage(tmp_path):
    w, host, cfg = run_flow(tmp_path, unhealthy=(nw.BRAIN,))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert not any("night-flow-stage" in c for c in host.joined())


# ── router_finish: --recover on EVERY timeout / failure path (2026-12-01 review) ─────────────────────────────────────
# Controls run while writing: the recovery call removed (the timeout / failure / raise tests fail); the failure of the recovery made silent (the loud-failure test fails); restored.

def recover_calls(host):
    return [c for c in host.joined() if c.endswith("router_selftrain.py --recover")]


@pytest.mark.parametrize("rc", [124, 1, 2])
def test_router_finish_that_times_out_or_fails_runs_recover(tmp_path, rc):
    w, host, _ = run_flow(tmp_path, job_rc={"router_selftrain.py": rc})
    w.run()
    rec = next(j for j in w.jobs if j["name"] == "router_finish")
    assert rec["status"] != "ok"
    assert len(recover_calls(host)) == 1
    assert host.idx("--finish-pending") < host.idx("--recover"), "recovery follows the stage that may have been cut off"


def test_router_finish_that_is_killed_runs_recover_and_the_next_stage_still_runs(tmp_path):
    w, host, _ = run_flow(tmp_path)
    orig = host.run_watched

    def boom(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "--finish-pending" in argv:
            raise nw.Aborted("signal 15")
        return orig(argv, timeout, env, tick, log_path, interval)
    host.run_watched = boom
    w.run()
    assert len(recover_calls(host)) == 1
    assert any("zoe-voice-regression.service" in c for c in host.joined())


def test_router_finish_that_ends_clean_or_has_nothing_to_do_runs_no_recover(tmp_path):
    w, host, _ = run_flow(tmp_path)                                  # a candidate pending, the stage exits 0
    w.run()
    assert recover_calls(host) == []
    w2, host2, _ = run_flow(tmp_path / "idle", pending=False)
    w2.run()
    assert recover_calls(host2) == []
    w3, host3, _ = run_flow(tmp_path / "deg", job_rc={"router_selftrain.py": 3})      # exit 3 = nothing to do: no deploy was in flight
    w3.run()
    assert recover_calls(host3) == []


def test_a_failed_recovery_is_loud_and_does_not_stop_the_night(tmp_path):
    w, host, cfg = run_flow(tmp_path, job_rc={"router_selftrain.py": 124}, fail_run=("--recover",))
    w.run()
    assert len(recover_calls(host)) == 1
    assert any("ROUTER RECOVERY FAILED" in e["msg"] and "OPERATOR ACTION REQUIRED" in e["msg"] for e in w.rec["events"])
    assert any("ROUTER RECOVERY FAILED" in n for n in w.rec["notes"])
    assert "--recover" in (cfg.report_dir / "ALARM-router-recovery").read_text()
    assert any("zoe-offbox-backup.service" in c for c in host.joined()), "the later stages still ran"
    assert wake_order(host) == list(nw.RESTORE_ORDER)


# ── the router recovery is bounded by the flow end ──────────────────────────────────────────────────────────────────
# Control run while writing: the old fixed 900 s timeout restored -> the near-the-end cases fail.

@pytest.mark.parametrize("mins_before_end,expected", [(60, 900.0), (10, 600.0), (3, 180.0), (0, 120.0), (-20, 120.0)])
def test_the_router_recovery_timeout_is_bounded_by_the_flow_end_with_a_floor(tmp_path, monkeypatch, mins_before_end, expected):
    w, host, cfg = run_flow(tmp_path)
    monkeypatch.setattr(w, "minutes_now", lambda: cfg.flow_end - mins_before_end)
    seen = []
    orig = host.run
    host.run = lambda argv, timeout=60.0, mutating=True, env=None: (seen.append((list(argv), timeout)), orig(argv, timeout, mutating, env))[1]
    w.recover_router(next(j for j in nw.build_after_jobs(cfg) if j.name == "router_finish"), {"status": "timeout"})
    assert [t for a, t in seen if a[-1] == "--recover"] == [expected], seen


# ── 2026-12-03 review triage (PR #2778 threads) ──────────────────────────────────────────────────────────────────────
# Controls (run when the lane opens, each restored after): grace_s left at the default for router_finish; voice_regression cap back to 1800; the independent-stage branch removed
# from after_restore; the unit's third ExecStopPost deleted.

def test_router_finish_gets_a_sigterm_grace_that_covers_the_rollback_and_the_runner_passes_it(tmp_path):
    w, host, cfg = run_flow(tmp_path)
    jobs = {j.name: j for j in nw.build_after_jobs(w.cfg)}
    assert nw.ROUTER_FINISH_GRACE_S >= 120.0 + 30.0, "the rollback waits up to 120 s for the sidecar (router_selftrain.deploy) plus the unit stop/start"
    assert jobs["router_finish"].grace_s == nw.ROUTER_FINISH_GRACE_S
    assert all(j.grace_s == nw.KILL_GRACE_S for n, j in jobs.items() if n != "router_finish")
    seen = {}
    orig = host.run_watched

    def spy(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "--finish-pending" in argv:
            seen["grace"] = grace_s
        return orig(argv, timeout, env, tick, log_path, interval)
    host.run_watched = spy
    w.run()
    assert seen.get("grace") == nw.ROUTER_FINISH_GRACE_S


@pytest.mark.parametrize("grace,graceful", [(8.0, True), (0.3, False)])
def test_a_killed_job_gets_the_grace_to_unwind_before_sigkill(grace, graceful):
    import subprocess
    proc = subprocess.Popen(["bash", "-c", 'trap "sleep 2; exit 0" TERM; sleep 30 & wait'], start_new_session=True)
    import time as _t
    _t.sleep(0.5)                                                       # the trap is installed
    nw.NightHost._kill(proc, grace)
    assert (proc.returncode == 0) is graceful, proc.returncode          # 0 = its own handler finished; -9 = SIGKILLed mid-unwind


ROUTER_DROPIN = REPO / "scripts" / "night" / "systemd" / "zoe-night-window.service.d" / "50-router-recover.conf"


def test_the_base_unit_carries_no_router_command_at_all():
    """Owner decision 6 December: the base night unit carries nothing router-related - a box that never switched self-training on has no router stop net and makes
    no marker stats. No directive line (comments aside) may run the self-train script; the restore stays the first ExecStopPost. Control run: the recover-if-marked
    ExecStopPost put back into the base unit -> the router line is found."""
    body = (REPO / "scripts" / "night" / "systemd" / "zoe-night-window.service").read_text()
    directives = [ln for ln in body.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert not [ln for ln in directives if "router_selftrain" in ln], [ln for ln in directives if "router_selftrain" in ln]
    stops = [ln for ln in directives if ln.startswith("ExecStopPost=")]
    assert stops[0].endswith("night_window.sh --restore-only")


def test_the_router_stop_net_is_a_drop_in_that_survives_a_flag_off():
    """The router stop net lives in its own drop-in, installed only at the self-training switch-on: exactly the recover-if-marked ExecStopPost (marker-first, never
    reads the flag; '-' so it never fails the unit) and nothing else, with a comment saying why it outlives a flag-off and that it runs after the base unit's lines."""
    text = ROUTER_DROPIN.read_text()
    directives = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert directives == ["[Service]", "ExecStopPost=-/usr/bin/python3 %h/assistant/scripts/maintenance/router_selftrain.py --recover-if-marked"], directives
    comments = " ".join(ln for ln in text.splitlines() if ln.lstrip().startswith("#"))
    assert "--with-router-recover" in comments                                          # who installs it
    assert "NOT removed" in comments and "switched off" in comments and "interrupted swap must still heal" in comments   # why it survives a flag-off
    assert "AFTER the base unit" in comments                                            # ordering: the restore first, always


def test_the_unit_stops_every_post_stage_unit_and_unsets_the_flow_variable_on_every_way_out():
    """A killed or stopped night unit ends the `start --wait` CLIENT, not the post stage's own unit, and the wrapper's unset never runs: the unit's exit
    net must stop every POST_STAGE_UNITS unit and unset NIGHT_FLOW_STAGE, or an off-box backup / restore drill keeps running (guards stood down) after
    the unit - and the deploy / test pause that follows it - has ended. Control run: that ExecStopPost line deleted -> no line matches below."""
    body = (REPO / "scripts" / "night" / "systemd" / "zoe-night-window.service").read_text()
    stops = [ln for ln in body.splitlines() if ln.startswith("ExecStopPost=")]
    assert stops[0].endswith("night_window.sh --restore-only")                          # the restore stays first
    nets = [ln for ln in stops[1:] if ln.startswith("ExecStopPost=-") and "unset-environment NIGHT_FLOW_STAGE" in ln]
    assert len(nets) == 1, "no exit net stops the post-stage units / unsets NIGHT_FLOW_STAGE"
    stop_cmd = re.search(r"systemctl --user stop ([^;']+)", nets[0])
    assert stop_cmd, nets[0]
    assert set(stop_cmd.group(1).split()) == set(nw.POST_STAGE_UNITS.values())             # every post-stage unit, and nothing else
    assert "router" not in nets[0]                                                         # never touches the router (self-train off = nothing router-related)


def test_the_voice_regression_cap_covers_the_documented_quiet_wait_plus_the_replay():
    conf = (REPO / "scripts" / "setup" / "systemd" / "zoe-voice-regression.service.d" / "20-wait-quiet-box.conf").read_text()
    unit_timeout = float(re.search(r"^TimeoutStartSec=(\d+)", conf, re.M).group(1))
    max_wait = float(re.search(r"--max-wait-s (\d+)", conf).group(1))
    cap = nw.flow_stage("voice_regression").cap_s
    assert cap >= unit_timeout, "the flow must not stop the unit before the unit's own timeout"
    assert cap >= max_wait + 300.0 + 1800.0, "wait + the 300 s postgres wait + a 30 min replay"
    assert nw.VOICE_REGRESSION_CAP_S == cap


def test_a_sleep_refused_before_any_stop_still_runs_the_independent_backup_stages(tmp_path):
    w, host, cfg = run_flow(tmp_path)

    def refuse():
        raise nw.Refused("household activity through the retry slots")
    w.preflight = refuse
    w.fallback_clearance = lambda: "the panel is busy"
    assert w.run() == nw.EXIT_REFUSED
    ran = [c.split()[-1] for c in after_runs(host)]
    assert ran == ["zoe-offbox-backup.service", "zoe-backup-verify.service"], ran
    assert not any(c.startswith("systemctl --user stop ") for c in host.joined()), "nothing was stopped, nothing is restarted"
    names = {j["name"] for j in w.jobs if j["backend"] == "after"}
    assert names == set(nw.INDEPENDENT_AFTER_STAGES) == {"offbox_backup", "backup_verify"}


def test_the_independent_set_is_exactly_the_stages_that_need_no_sleep_brain_or_quiet():
    assert set(nw.INDEPENDENT_AFTER_STAGES) == {"offbox_backup", "backup_verify"}
    for s in nw.FLOW_STAGES:
        if s.name in nw.INDEPENDENT_AFTER_STAGES:
            assert set(s.needs) <= {"nothing", "network"}


def test_a_failed_restore_keeps_the_rule_that_no_awake_stage_runs_even_the_independent_ones(tmp_path):
    w, host, cfg = run_flow(tmp_path, unhealthy=(nw.BRAIN,))
    w.run()
    assert not after_runs(host), "a failed restore keeps the existing rule: no awake stage"
