"""The single night flow's STAGE TABLE (docs/knowledge/night-flow-plan-2026-12-01.md): order, needs, budgets, skip priority, failure isolation, and the backup-before-digest guarantee.

Uses the Host-seam doubles of test_night_window.py / test_night_presleep.py; nothing real is touched and no clock is read.
"""
from __future__ import annotations

import json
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


def test_the_off_box_copy_of_the_store_happens_before_the_digest_mutates_it(tmp_path):
    """The REAL order, run: the unit's pre-sleep phase, then the whole night, on one fake host. Backup, then the memory export, both before anything is stopped and before the
    first 12B job (the digest, which mutates the store); the off-box upload only after the restore."""
    w, host, cfg = run_flow(tmp_path)
    nw.run_presleep(cfg, host, host.log)                               # ExecStartPre
    assert w.run() in (nw.EXIT_OK, nw.EXIT_JOBS_FAILED), w.outcome     # ExecStart
    cmds = host.joined()
    backup, export = (next(i for i, c in enumerate(cmds) if c.endswith(f"start --wait {u}")) for u in cfg.presleep_units)
    first_stop = next(i for i, c in enumerate(cmds) if "--user stop " in c)
    jobs = [j["name"] for j in host.jobs_run]
    assert jobs and "digest" in jobs[0], jobs                          # the digest is the first job of the night
    digest = next(i for i, c in enumerate(cmds) if jobs[0] in c)
    restore = host.idx(f"--user start {nw.ZOE_DATA}")
    offbox = next(i for i, c in enumerate(cmds) if "night-flow-stage" in c and c.endswith(nw.POST_STAGE_UNITS["offbox_backup"]))
    assert backup < export < first_stop < digest < restore < offbox, (backup, export, first_stop, digest, restore, offbox)
    assert cfg.presleep_units == ("zoe-backup.service", "zoe-memory-export.service")
    # the table says the same thing the run did
    order = {s.name: s.order for s in nw.FLOW_STAGES}
    assert order["backup"] < order["memory_export"] < order["twelve_b_jobs"] < order["restore"] < order["offbox_backup"]


def test_the_presleep_runs_backup_then_export_before_any_stop(tmp_path):
    w, host, cfg = make(tmp_path)
    nw.run_presleep(cfg, host, host.log)
    assert [c.split()[-1] for c in started(host)] == ["zoe-backup.service", "zoe-memory-export.service"]
    assert not [c for c in host.joined() if "--user stop" in c], "nothing is stopped by the pre-sleep phase"


# ── no ghost units: every unit the flow names exists as a template in the repo ─────────────────────────────────────
# 2026-12-06: the flow's first stage started zoe-training.service, a unit that had been removed from the box weeks earlier and never had a template here - it would have
# been a failed start every night. Control run while writing: the old training_prep stage re-added -> the first assertion fails naming zoe-training.service.

TEMPLATE_DIRS = (SETUP_SYSTEMD, SYSTEMD)
UNIT_NAME = re.compile(r"[\w@.-]+\.service")


def flow_units(stages=None, unit_text=None) -> "set[str]":
    """Every systemd unit the night flow starts: each stage's body, the pre-sleep units, the post-stage units, and every unit named on the night unit's Exec lines."""
    stages = nw.FLOW_STAGES if stages is None else stages
    names = set(nw.NightCfg().presleep_units) | set(nw.POST_STAGE_UNITS.values())
    for s in stages:
        names |= set(UNIT_NAME.findall(s.body))
    text = (SYSTEMD / "zoe-night-window.service").read_text() if unit_text is None else unit_text
    for ln in text.splitlines():
        if ln.startswith("Exec"):
            names |= set(UNIT_NAME.findall(ln))
    return names


def missing_templates(units) -> "list[str]":
    return sorted(u for u in units if not any((d / u).exists() for d in TEMPLATE_DIRS))


def test_every_unit_a_flow_stage_names_has_a_template_in_the_repo():
    units = flow_units()
    assert {"zoe-backup.service", "zoe-memory-export.service", "zoe-offbox-backup.service", "zoe-backup-verify.service"} <= units
    assert missing_templates(units) == [], "a flow stage names a unit with no template in scripts/setup/systemd or scripts/night/systemd (a ghost stage)"


def test_the_night_still_waits_for_a_running_training_job_as_main_did(tmp_path):
    """Main's protection, kept (review on #2778): the flow no longer STARTS zoe-training.service, but a job running under that name must still hold the sleep back -
    the unit orders itself after it and the driver's busy check names it. Control in-test: the same night with the unit idle is not held."""
    unit = (SYSTEMD / "zoe-night-window.service").read_text()
    after = next(ln for ln in unit.splitlines() if ln.startswith("After="))
    assert "zoe-training.service" in after.split("=", 1)[1].split()
    assert "zoe-training.service" in nw.NightCfg().busy_units
    w, host, cfg = make(tmp_path)
    assert "zoe-training.service" in cfg.busy_units
    assert w.busy_now() == ""                                               # control: nothing running, the night is not held
    real = w.unit_state
    w.unit_state = lambda u: "active" if u == "zoe-training.service" else real(u)
    assert w.busy_now() == "zoe-training.service is running"


def test_the_ghost_check_catches_a_re_added_ghost_unit_negative_control():
    ghost = nw.FlowStage("ghost_prep", "pre", 0, ("nothing",), 60.0, 60.0, False, 0, "zoe-ghost-prep.service (presleep)")
    assert missing_templates(flow_units(stages=(ghost, *nw.FLOW_STAGES))) == ["zoe-ghost-prep.service"]
    unit = (SYSTEMD / "zoe-night-window.service").read_text().replace("--presleep\n", "--presleep --presleep-extra zoe-training.service\n")
    assert missing_templates(flow_units(unit_text=unit)) == ["zoe-training.service"]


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
    unit_stages = [n for n in nw.POST_STAGE_NAMES if n in nw.POST_STAGE_UNITS]
    # every unit stage was STARTED (its wrapper ran, in flow order) and is recorded as failed with the wrapper's exit code - not skipped, not "not run", not ok
    assert [r.split()[-1] for r in after_runs(host)] == [nw.POST_STAGE_UNITS[n] for n in unit_stages]
    assert {n: statuses[n] for n in unit_stages} == {n: "failed(rc 1)" for n in unit_stages}, statuses
    assert {j["name"]: j["rc"] for j in w.jobs if j["backend"] == "after" and j["name"] in unit_stages} == {n: 1 for n in unit_stages}
    assert set(statuses) == set(nw.POST_STAGE_NAMES)
    # control: the same night with nothing failing records those stages ok (so "failed" above is the failure's doing)
    w2, host2, _ = run_flow(tmp_path / "ok")
    w2.run()
    assert {j["name"]: j["status"] for j in w2.jobs if j["backend"] == "after" and j["name"] in unit_stages} == {n: "ok" for n in unit_stages}


def _stage_wrapper(tmp_path, state, start_rc=0):
    """Run the REAL stage wrapper (FLOW_STAGE_SCRIPT) under bash with a recording `systemctl` on PATH that answers ``is-active`` with ``state``."""
    import subprocess
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "systemctl.log"
    log.write_text("")
    shim = bindir / "systemctl"
    shim.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\ncase "$*" in *is-active*) echo {state};; *"start --wait"*) exit {start_rc};; esac\nexit 0\n')
    shim.chmod(0o755)
    r = subprocess.run(["bash", "-c", nw.FLOW_STAGE_SCRIPT, "night-flow-stage", "zoe-offbox-backup.service"], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}, timeout=30)
    return r.returncode, log.read_text().splitlines()


@pytest.mark.parametrize("state", nw.UNIT_RUNNING_STATES)
def test_the_stage_wrapper_never_starts_a_unit_it_finds_running_at_its_last_look(tmp_path, state):
    """A start someone else made after the driver's check: the wrapper's own look, its last act before the start, sees it - no start, no wait, the variable unset, exit 75."""
    rc, calls = _stage_wrapper(tmp_path, state)
    assert rc == nw.FLOW_STAGE_FOREIGN_RC
    assert not [c for c in calls if " start " in f" {c} "], calls
    assert calls[-1] == "--user unset-environment NIGHT_FLOW_STAGE"


@pytest.mark.parametrize("state, start_rc", [("inactive", 0), ("failed", 0), ("inactive", 3)])
def test_the_stage_wrapper_starts_an_idle_unit_and_hands_back_its_exit_and_control(tmp_path, state, start_rc):
    rc, calls = _stage_wrapper(tmp_path, state, start_rc)
    assert rc == start_rc
    look, start = calls.index("--user is-active zoe-offbox-backup.service"), calls.index("--user start --wait zoe-offbox-backup.service")
    assert calls.index("--user set-environment NIGHT_FLOW_STAGE=1") < look < start and start == look + 1, "the look is the last thing before the start"
    assert calls[-1] == "--user unset-environment NIGHT_FLOW_STAGE"


def test_a_unit_started_by_someone_else_just_before_the_stage_is_skipped_never_claimed_never_stopped(tmp_path):
    w, host, cfg = run_flow(tmp_path, job_rc={"-c": nw.FLOW_STAGE_FOREIGN_RC})     # every wrapper's last look finds its unit running
    w.run()
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    recs = {j["name"]: j for j in w.jobs if j["backend"] == "after" and j["name"] in nw.POST_STAGE_UNITS}
    assert recs and all(r["status"] == "skipped" and "started outside the flow" in r["notes"][0] for r in recs.values()), recs
    for unit in nw.POST_STAGE_UNITS.values():
        assert host.count(f"--user stop {unit}") == 0, unit                    # their run is never stopped by the flow
    assert not list(cfg.night_dir.glob(nw.OWN_STAGES_PREFIX + "*.json")), "no claim is left for the exit net"


def test_a_post_stage_that_raises_is_isolated(tmp_path):
    w, host, _ = run_flow(tmp_path)
    orig = host.run_watched

    def boom(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "zoe-voice-regression.service" in argv:
            host.start_stage_unit("zoe-voice-regression.service")                       # our start ran and the driver's poll saw it, then the stage was aborted
            tick()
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


def test_the_unit_carries_every_post_stage_in_flow_order_and_a_plain_presleep():
    body = "\n".join(ln for ln in (REPO / "scripts/night/systemd/zoe-night-window.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    line = next(ln for ln in body.splitlines() if ln.startswith("ExecStart="))
    stages = re.search(r"--after-stages (\S+)", line).group(1).split(",")
    assert stages == list(nw.POST_STAGE_NAMES)
    assert re.search(r"^ExecStartPre=-\S+ --presleep$", body, re.M) and "presleep-extra" not in body
    assert not [ln for ln in body.splitlines() if ln.startswith("Exec") and "zoe-training" in ln], "the flow never STARTS the old training unit"
    with pytest.raises(SystemExit):
        nw.build_parser().parse_args(["--presleep-extra", "x.service"])          # retired by removal: the mechanism had no other user
    parsed = nw.configure(nw.build_parser().parse_args(line.split("night_window.sh", 1)[1].split()))
    assert parsed.after_stages == tuple(nw.POST_STAGE_NAMES) and parsed.flow_end == 5 * 60 + 50


def test_the_flow_ends_before_the_household_wakes_and_voice_is_back_at_the_existing_end_by():
    cfg = nw.NightCfg()
    assert cfg.end_by == 3 * 60 + 55, "voice is back by the existing end-by"
    assert cfg.end_by < cfg.flow_end <= 6 * 60
    assert cfg.flow_end - cfg.end_by >= sum(s.budget_s for s in nw.FLOW_STAGES if s.phase == "post") / 60 * 0.5, "the post stages have room"
    assert next(s for s in nw.FLOW_STAGES if s.name == "restore").order > next(s for s in nw.FLOW_STAGES if s.name == "twelve_b_jobs").order


# ── the planned sleep is not an outage ───────────────────────────────────────────────────────────────────────────

def _watchdog(tmp_path, *, marker: bool, healthy: bool):
    """Run the watchdog unit's REAL ExecStart line (systemd's %h expanded to a throwaway home) with a recording `systemctl` and a `curl` that is healthy or not."""
    import shlex
    import subprocess
    body = "\n".join(ln for ln in (SETUP_SYSTEMD / "flue-zoe-telegram-watchdog.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    exec_line = next(ln for ln in body.splitlines() if ln.startswith("ExecStart="))
    home = tmp_path / "home"
    (home / ".zoe" / "night-window").mkdir(parents=True, exist_ok=True)
    marker_path = home / ".zoe" / "night-window" / "WINDOW_OPEN"
    marker_path.touch() if marker else marker_path.unlink(missing_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.write_text("")
    for name, body_ in (("systemctl", f'echo "systemctl $*" >> "{log}"\nexit 0'), ("curl", f'echo "curl" >> "{log}"\nexit {0 if healthy else 22}')):
        (bindir / name).write_text("#!/bin/bash\n" + body_ + "\n")
        (bindir / name).chmod(0o755)
    argv = shlex.split(exec_line[len("ExecStart="):].replace("%h", str(home)))
    assert argv[:2] == ["/bin/bash", "-c"]
    r = subprocess.run(argv, capture_output=True, text=True, env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(home)}, timeout=30)
    return r, log.read_text().splitlines()


def test_the_telegram_watchdog_stands_down_while_the_window_marker_exists(tmp_path):
    """The real line, run: with the marker present it asks nothing and restarts nothing, even though the service is down (the planned sleep)."""
    r, calls = _watchdog(tmp_path, marker=True, healthy=False)
    assert r.returncode == 0 and calls == [] and "planned sleep" in r.stdout
    # control: the same unhealthy service WITHOUT the marker is restarted (so the silence above is the marker's doing) ...
    r, calls = _watchdog(tmp_path, marker=False, healthy=False)
    assert calls == ["curl", "systemctl --user restart flue-zoe-telegram.service"], calls
    # ... and a healthy one without the marker is left alone
    r, calls = _watchdog(tmp_path, marker=False, healthy=True)
    assert r.returncode == 0 and calls == ["curl"]


def test_the_health_check_already_skips_the_spine_while_the_marker_exists(tmp_path, monkeypatch):
    """The real ``zoe_health.probe``, run: with the marker present no spine port is asked and no spine check is reported (the services are stopped on purpose);
    without it every spine port is asked and a dead one is reported (the control)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("zoe_health_for_night_test", REPO / "scripts/maintenance/zoe_health.py")
    zh = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = zh
    spec.loader.exec_module(zh)
    marker = tmp_path / "WINDOW_OPEN"
    monkeypatch.setattr(zh, "NIGHT_MARKER", marker)
    asked: list = []

    def http(port):
        asked.append(port)
        return False, "connection refused"                              # the spine is down, as it is during the sleep

    def run(argv, timeout=5.0):
        return 0, ""
    spine_names = {f"{name} :{port}" for name, port in zh.SPINE.items()}
    assert spine_names, "precondition: the health check has a spine"
    marker.touch()
    checks = zh.probe(http=http, run=run)                               # night_open not passed: the marker file decides
    assert asked == [] and not spine_names & {c.name for c in checks}
    assert {"postgres", "containers", "failed units"} <= {c.name for c in checks}, "everything that is not the spine is still checked"
    marker.unlink()
    checks = zh.probe(http=http, run=run)
    assert sorted(asked) == sorted(zh.SPINE.values())
    assert {c.name for c in checks if not c.ok} >= spine_names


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
    """A killed or stopped night unit ends the `start --wait` CLIENT, not the post stage's own unit, and the wrapper's unset never runs. The exit net must stop what THIS
    invocation started - and only that (2026-12-06: the old net stopped all four post-stage units whoever started them, also after a retry slot that skipped at once, killing a
    hand-run backup, drill or replay). (5) The unit calls the driver's --stop-own-stages and names no unit inline. Control run while writing: stop_own_stages made to stop every
    POST_STAGE_UNITS unit again -> the skipped-retry and killed-run tests below fail."""
    body = (REPO / "scripts" / "night" / "systemd" / "zoe-night-window.service").read_text()
    stops = [ln for ln in body.splitlines() if ln.startswith("ExecStopPost=")]
    assert stops[0].endswith("night_window.sh --restore-only")                          # the restore stays first
    nets = [ln for ln in stops[1:] if ln.startswith("ExecStopPost=-") and ln.endswith("night_window.sh --stop-own-stages")]
    assert len(nets) == 1, "the exit net is one plain call of the driver's --stop-own-stages"
    assert not [ln for ln in stops if any(u in ln for u in nw.POST_STAGE_UNITS.values()) or "unset-environment" in ln], "no unit or variable is named inline any more"
    assert "router" not in nets[0]


def _net(tmp_path, inv="inv-night"):
    w, host, cfg = make(tmp_path)
    return w, host, cfg, (lambda: nw.stop_own_stages(cfg, inv, host, log=lambda _m: None))


def _stops(host):
    return [c for c in host.joined() if c.startswith("systemctl --user stop ") or c.startswith("systemctl --user unset-environment")]


def test_a_retry_slot_that_skipped_leaves_a_separately_running_backup_alone(tmp_path, monkeypatch):
    w, host, cfg, net = _net(tmp_path, "inv-0305")
    host.busy.add("zoe-offbox-backup.service")                                           # started by hand / a landing / a rehearsal, not by this invocation
    monkeypatch.setattr(nw, "retry_decision", lambda report_dir, now: (False, "tonight's window already ran (x.json)"))
    monkeypatch.setenv("INVOCATION_ID", "inv-0305")
    assert nw.main(["--skip-if-done", "--report-dir", str(cfg.report_dir), "--night-dir", str(cfg.night_dir)]) == nw.EXIT_OK
    assert net() == nw.EXIT_OK
    assert _stops(host) == [], "zero stop calls and no unset after a skipped retry"


def test_a_killed_run_stops_exactly_the_units_it_started_and_no_others(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path)
    orig = host.run_watched

    def die_in_offbox(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "zoe-offbox-backup.service" in argv:
            host.start_stage_unit("zoe-offbox-backup.service")                            # our start ran: a new InvocationID, the unit is running ...
            tick()                                                                        # ... and the driver's poll saw it (the ownership proof)
            raise SystemExit(143)                                                         # the driver is killed while the off-box stage runs (BaseException: nothing in it catches)
        return orig(argv, timeout, env, tick, log_path, interval)
    host.run_watched = die_in_offbox
    w.cfg.after_stages = ("voice_regression", "offbox_backup")
    w.restore_ok = True
    # (a) killed in the 2nd unit: the 1st was seen finishing, only the 2nd is left
    with pytest.raises(SystemExit):
        w.run_after_jobs()
    assert list(nw.read_own_stages(nw.own_stages_path(cfg, "inv-night"))) == ["zoe-offbox-backup.service"]
    assert nw.read_own_stages(nw.own_stages_path(cfg, "inv-night"))["zoe-offbox-backup.service"]["id"] == host.invocations["zoe-offbox-backup.service"]
    nw.stop_own_stages(cfg, "inv-night", host, log=lambda _m: None)
    stops = [c for c in host.joined() if c.startswith("systemctl --user stop ")]
    assert stops == ["systemctl --user stop zoe-offbox-backup.service"], "(3) the replay the driver saw finish is not stopped again; nothing else is"
    assert host.joined()[-1] == "systemctl --user unset-environment NIGHT_FLOW_STAGE"
    assert not nw.own_stages_path(cfg, "inv-night").exists(), "the net removes its file"
    # (b) two started, killed with both open (a hard kill leaves both records): exactly those two
    for u in ("zoe-voice-regression.service", "zoe-backup-verify.service"):
        host.start_stage_unit(u)
    nw.own_stages_path(cfg, "inv-night").write_text(json.dumps({"stages": {u: {"pre": "", "id": host.invocations[u]} for u in ("zoe-voice-regression.service", "zoe-backup-verify.service")}}))
    n0 = len(host.joined())
    nw.stop_own_stages(cfg, "inv-night", host, log=lambda _m: None)
    assert sorted(c for c in host.joined()[n0:] if c.startswith("systemctl --user stop ")) == ["systemctl --user stop zoe-backup-verify.service", "systemctl --user stop zoe-voice-regression.service"]


def test_a_unit_the_driver_saw_finish_is_not_stopped_again(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path)
    w.run()                                                                               # every stage runs to its end
    assert not nw.own_stages_path(cfg, "inv-night").exists(), "nothing left open, no file"
    n0 = len(host.joined())
    nw.stop_own_stages(cfg, "inv-night", host, log=lambda _m: None)
    assert [c for c in host.joined()[n0:] if c.startswith("systemctl --user")] == []


def test_a_state_file_from_another_invocation_is_ignored_and_old_ones_are_cleaned(tmp_path):
    w, host, cfg, net = _net(tmp_path, "inv-now")
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    other = nw.own_stages_path(cfg, "inv-yesterday")
    other.write_text(json.dumps({"units": list(nw.POST_STAGE_UNITS.values())}))
    fresh_other = nw.own_stages_path(cfg, "inv-other-running")
    fresh_other.write_text(json.dumps({"units": ["zoe-backup-verify.service"]}))
    old = __import__("time").time() - (nw.OWN_STAGES_STALE_H + 1) * 3600
    os.utime(other, (old, old))
    net()
    assert _stops(host) == [], "another invocation's file never causes a stop"
    assert not other.exists() and fresh_other.exists(), "a stale file is deleted unread; a fresh one (another live run) is left"
    host.start_stage_unit("zoe-offbox-backup.service")
    host.start_stage_unit("zoe-backup.service")
    nw.own_stages_path(cfg, "inv-now").write_text(json.dumps({"stages": {u: {"pre": "", "id": host.invocations.get(u, "x")} for u in ("zoe-backup.service", "../etc", "zoe-offbox-backup.service")}}))
    net()
    assert [c for c in _stops(host) if " stop " in c] == ["systemctl --user stop zoe-offbox-backup.service"], "only post-stage unit names are ever acted on"


def _own(cfg, recs, inv="inv-night"):
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    nw.own_stages_path(cfg, inv).write_text(json.dumps({"stages": recs}))


def test_the_exit_net_stops_a_unit_only_while_it_runs_under_the_invocation_this_run_confirmed(tmp_path):
    """Review of e1db08387: the record was written before `systemctl start`, so a kill in between - or a start that no-oped on a unit someone else was running - left a record
    for a unit this run never started, and the net stopped it. Ownership is now PROVEN: the net stops only a unit running under the InvocationID the driver confirmed after its
    own start. Control run while writing: owned_now made to return True for any recorded unit -> the foreign-restart and unconfirmed cases below are stopped and this fails."""
    w, host, cfg, net = _net(tmp_path)
    off, ver, voice = "zoe-offbox-backup.service", "zoe-backup-verify.service", "zoe-voice-regression.service"
    host.start_stage_unit(off)
    ours = host.invocations[off]
    host.start_stage_unit(ver)
    mine_then = host.invocations[ver]
    host.stage_running.discard(ver)                                                      # ours ended ...
    host.start_stage_unit(ver)                                                           # ... and someone else restarted the drill: a NEW invocation
    host.start_stage_unit(voice)                                                         # running, but our start was never confirmed (killed between start and the poll)
    _own(cfg, {off: {"pre": "", "id": ours}, ver: {"pre": "", "id": mine_then}, voice: {"pre": "old", "id": ""}})
    assert net() == nw.EXIT_OK
    assert [c for c in _stops(host) if " stop " in c] == [f"systemctl --user stop {off}"], "only the proven-ours unit is stopped"
    assert _stops(host)[-1] == "systemctl --user unset-environment NIGHT_FLOW_STAGE", "the flow variable is still cleared"
    assert ver in host.stage_running and voice in host.stage_running


def test_a_unit_started_elsewhere_between_the_check_and_our_start_is_not_stopped_by_the_timeout(tmp_path, monkeypatch):
    """The driver's own timeout stop holds the same proof: if the InvocationID it confirmed is not the one running now, it does not stop the unit."""
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path)
    w.cfg.after_stages = ("offbox_backup",)
    w.restore_ok = True
    orig = host.run_watched

    def started_then_replaced(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        res = orig(argv, timeout, env, tick, log_path, interval)                         # ours ran and was confirmed, then timed out (still running) ...
        host.stage_running.discard("zoe-offbox-backup.service")                           # ... and an operator stopped it ...
        host.start_stage_unit("zoe-offbox-backup.service")                                # ... and restarted it: a new invocation
        return res
    host.job_rc["-c"] = 124
    host.run_watched = started_then_replaced
    w.run_after_jobs()
    assert "systemctl --user stop zoe-offbox-backup.service" not in host.joined()
    assert "zoe-offbox-backup.service" in host.stage_running
    host2_w, host2, _ = run_flow(tmp_path / "b")
    host2_w.cfg.after_stages = ("offbox_backup",)
    host2_w.restore_ok = True
    host2.job_rc["-c"] = 124
    host2_w.run_after_jobs()
    assert "systemctl --user stop zoe-offbox-backup.service" in host2.joined(), "control: our own timed-out run IS stopped"


def _foreign_start_before_ours(host, unit):
    """A separate `systemctl start` lands after the driver's last "not running" read but BEFORE its t0: the unit is running, with a new InvocationID, and it left
    "inactive" 1 us before t0. The driver's own start is then a no-op. Scope: this proves only the before-t0 case. A foreign start landing AFTER t0 and
    before our own start leaves "inactive" at or after t0 and IS claimed - the documented residual race (the post-stage look-to-start instant), accepted by
    the owner 2026-12-07 as a logged follow-up; test_a_foreign_start_after_t0_is_the_documented_residual pins that it is still open, so a fix must update it."""
    orig = host.run_watched

    def run_watched(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if unit in argv:
            host.start_stage_unit(unit)
            host.inactive_exit[unit] = int(host.t * 1_000_000) - 1
        return orig(argv, timeout, env, tick, log_path, interval)                         # our start no-ops on the running unit; the poll sees it running under a new id
    host.run_watched = run_watched


def test_a_foreign_start_before_our_t0_is_never_claimed_stopped_by_the_timeout_or_by_the_exit_net(tmp_path, monkeypatch):
    """Review of e4c2377bd: our start no-oped on a unit someone else had just started, the poll saw a new InvocationID and claimed it, and the timeout / exit net could
    stop a foreign unit. A unit is ours only if it left "inactive" at or after the driver's t0. Control run while writing: the timestamp comparison dropped -> fails."""
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    off = "zoe-offbox-backup.service"
    # (a) the stage times out: the driver does not stop it
    w, host, cfg = run_flow(tmp_path / "a")
    w.cfg.after_stages, w.restore_ok = ("offbox_backup",), True
    host.job_rc["-c"] = 124
    _foreign_start_before_ours(host, off)
    seen: list = []
    real = w.own_stage
    w.own_stage = lambda unit, started, **kw: (seen.append(kw.get("confirmed", "")), real(unit, started=started, **kw))[1]
    w.run_after_jobs()
    assert [c for c in seen if c] == [], "the foreign unit is never recorded as ours"
    assert f"systemctl --user stop {off}" not in host.joined(), "the stage timeout does not stop a unit it cannot prove it started"
    assert off in host.stage_running
    # (b) the driver is killed while waiting: the exit net leaves the unit alone
    w2, host2, cfg2 = run_flow(tmp_path / "b")
    w2.cfg.after_stages, w2.restore_ok = ("offbox_backup",), True
    _foreign_start_before_ours(host2, off)
    inner = host2.run_watched

    def killed(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        host2.run_watched = inner
        inner(argv, timeout, env, tick, log_path, interval)
        host2.stage_running.add(off)                                                       # still running (foreign) when the driver dies
        raise SystemExit(143)
    host2.run_watched = killed
    with pytest.raises(SystemExit):
        w2.run_after_jobs()
    assert nw.read_own_stages(nw.own_stages_path(cfg2, "inv-night"))[off]["id"] == "", "only ever 'starting', never confirmed"
    nw.stop_own_stages(cfg2, "inv-night", host2, log=lambda _m: None)
    assert f"systemctl --user stop {off}" not in host2.joined(), "--stop-own-stages leaves the foreign unit alone"
    assert host2.joined()[-1] == "systemctl --user unset-environment NIGHT_FLOW_STAGE"
    # (c) positive control: our OWN start (InactiveExit >= t0) that times out IS stopped
    w3, host3, _ = run_flow(tmp_path / "c")
    w3.cfg.after_stages, w3.restore_ok = ("offbox_backup",), True
    host3.job_rc["-c"] = 124
    w3.run_after_jobs()
    assert f"systemctl --user stop {off}" in host3.joined()


def test_a_foreign_start_after_t0_is_the_documented_residual(tmp_path, monkeypatch):
    """The residual race, pinned so it stays visible: a foreign start that leaves "inactive" AFTER the driver's t0 (but before its own start) is
    indistinguishable from ours and IS stopped on timeout. Owner 2026-12-07 accepted it as a logged follow-up (the window is not active until installed).
    A fix that closes it must flip this assertion."""
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    off = "zoe-offbox-backup.service"
    w, host, _ = run_flow(tmp_path)
    w.cfg.after_stages, w.restore_ok = ("offbox_backup",), True
    host.job_rc["-c"] = 124
    orig = host.run_watched

    def run_watched(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if off in argv:
            host.start_stage_unit(off)
            host.inactive_exit[off] = int(host.t * 1_000_000) + 1                          # left "inactive" just after t0
        return orig(argv, timeout, env, tick, log_path, interval)
    host.run_watched = run_watched
    w.run_after_jobs()
    assert f"systemctl --user stop {off}" in host.joined(), "residual still open: an after-t0 foreign start is claimed"


def test_an_unreadable_start_timestamp_is_never_proof_of_ownership(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path)
    w.cfg.after_stages, w.restore_ok = ("offbox_backup",), True
    host.job_rc["-c"] = 124
    orig = host.run
    host.run = lambda argv, timeout=60.0, mutating=True, env=None: (nw.bk.Result(0, "n/a\n") if "InactiveExitTimestampMonotonic" in argv else orig(argv, timeout, mutating, env))
    w.run_after_jobs()
    assert "systemctl --user stop zoe-offbox-backup.service" not in host.joined(), "fail closed: never stop"


def test_a_stage_that_runs_to_its_deadline_is_stopped_and_cleaned_up_before_the_flow_end(tmp_path, monkeypatch):
    """Review of e1db08387: a post stage could run to one minute before the flow end, then the kill grace, `systemctl stop` and the unset pushed past it. Each stage's kill time
    now keeps its own stop + cleanup (stage_cleanup_s). Fake clock, worst case of every bound. Control run while writing: the reserve set to 0 -> the clock ends past the flow end."""
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path, start=at(5, 0))
    w.cfg.after_stages = ("offbox_backup",)
    w.restore_ok = True
    orig_run = host.run

    def to_the_deadline(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        host.start_stage_unit(argv[-1])
        tick()
        host.t += timeout + grace_s                                                       # killed at its kill time, the whole SIGTERM grace used
        return nw.bk.Result(124, "timeout")

    def slow_cleanup(argv, timeout=60.0, mutating=True, env=None):
        r = orig_run(argv, timeout, mutating, env)
        if argv[:3] in (["systemctl", "--user", "stop"], ["systemctl", "--user", "unset-environment"]):
            host.t += timeout                                                             # each cleanup step takes its whole bound
        return r
    host.run_watched, host.run = to_the_deadline, slow_cleanup
    w.run_after_jobs()
    rec = next(j for j in w.jobs if j["name"] == "offbox_backup")
    assert rec["status"] == "timeout"
    assert "systemctl --user stop zoe-offbox-backup.service" in host.joined()
    assert host.t <= at(cfg.flow_end // 60, cfg.flow_end % 60), "stopped and cleaned up before the flow end"


def test_a_stage_that_cannot_fit_its_minimum_plus_the_cleanup_reserve_is_skipped_with_a_plain_line(tmp_path):
    """serena_restart (plan 60 s, minimum 60 s) at 05:47: the plan keeps it (2 min left after the report margin), but its minimum plus the 165 s stop/cleanup reserve does not fit.
    Control run while writing: the reserve set to 0 -> the stage runs."""
    w, host, cfg = run_flow(tmp_path, start=at(5, 47))
    w.cfg.after_stages = ("serena_restart",)
    w.restore_ok = True
    w.run_after_jobs()
    rec = next(j for j in w.jobs if j["name"] == "serena_restart")
    assert rec["status"] == "skipped" and "kept for stopping and cleaning up the stage" in rec["notes"][0], rec
    assert not after_runs(host)


def test_the_voice_regression_cap_covers_the_documented_quiet_wait_plus_the_replay():
    conf = (REPO / "scripts" / "setup" / "systemd" / "zoe-voice-regression.service.d" / "20-wait-quiet-box.conf").read_text()
    unit_timeout = float(re.search(r"^TimeoutStartSec=(\d+)", conf, re.M).group(1))
    max_wait = float(re.search(r"--max-wait-s (\d+)", conf).group(1))
    cap = nw.flow_stage("voice_regression").cap_s
    assert cap >= unit_timeout, "the flow must not stop the unit before the unit's own timeout"
    assert cap >= max_wait + 300.0 + 1800.0, "wait + the 300 s postgres wait + a 30 min replay"
    assert nw.VOICE_REGRESSION_CAP_S == cap


def test_a_sleep_refused_before_any_stop_still_runs_the_independent_backup_stages(tmp_path):
    w, host, cfg = run_flow(tmp_path, start=at(3, 16))                                   # the last retry slot: no slot is left to defer to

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


@pytest.mark.parametrize("start, slot", [((2, 20), "03:05"), ((3, 10), "03:15")])
def test_a_refusal_with_a_retry_slot_ahead_defers_the_independent_stages_so_the_slot_is_not_lost(tmp_path, start, slot):
    """Codex on #2778: the independent stages run synchronously, so a refusal at 02:20 followed by two long backup stages kept the unit active across 03:05 and 03:15, and
    systemd leaves a running unit alone - the night's 12B retry was lost. With a slot ahead they now wait for it (the slot runs them after its own restore, or on its own
    refusal). Control run while writing: the deferral removed -> both backup units start here and this test fails."""
    w, host, cfg = run_flow(tmp_path, start=at(*start))

    def refuse():
        raise nw.Refused("household activity")
    w.preflight = refuse
    w.fallback_clearance = lambda: "the panel is busy"
    assert w.run() == nw.EXIT_REFUSED
    assert after_runs(host) == [], "nothing runs that could hold the unit across the retry slot"
    assert any(slot in e["msg"] and "retry slot" in e["msg"] for e in w.rec["events"]), "the event names the slot it waits for"
    assert any("deferred to the next retry slot" in n for n in w.rec["notes"])
    assert nw.retry_decision(cfg.report_dir, __import__("datetime").datetime.fromtimestamp(at(int(slot[:2]), int(slot[3:]) + 1)))[0], "the slot really runs (the report reads refused)"


def test_the_retry_slots_the_deferral_counts_on_are_the_timers_own():
    timer = (SYSTEMD / "zoe-night-window.timer").read_text()
    slots = [int(h) * 60 + int(m) for h, m in re.findall(r"^OnCalendar=\*-\*-\* (\d\d):(\d\d):00$", timer, re.M)]
    assert tuple(slots[1:]) == nw.RETRY_SLOTS_MIN and all(m >= nw.RETRY_FROM_MIN for m in nw.RETRY_SLOTS_MIN)


def test_a_post_stage_unit_someone_else_already_started_is_skipped_never_claimed_or_stopped(tmp_path, monkeypatch):
    """Codex on #2778: a backup an operator started by hand while the flow reached its stage was recorded as the flow's own, waited on with `start --wait`, and then
    stopped by the stage timeout or the exit net. Control run while writing: the is-active check removed -> the unit is recorded in the own-stages file and started."""
    monkeypatch.setenv("INVOCATION_ID", "inv-night")
    w, host, cfg = run_flow(tmp_path)
    host.busy.add("zoe-offbox-backup.service")
    w.cfg.after_stages = ("offbox_backup", "backup_verify")
    w.restore_ok = True
    recorded: list = []
    real = w.own_stage
    w.own_stage = lambda unit, started, **kw: (recorded.append((unit, started)), real(unit, started=started, **kw))[1]
    w.run_after_jobs()
    assert [c.split()[-1] for c in after_runs(host)] == ["zoe-backup-verify.service"], "the stage after it still runs"
    assert ("zoe-offbox-backup.service", True) not in recorded
    assert not any(c == "systemctl --user stop zoe-offbox-backup.service" for c in host.joined())
    rec = next(j for j in w.jobs if j["name"] == "offbox_backup")
    assert rec["status"] == "skipped" and "already active" in rec["notes"][0]


def test_the_independent_set_is_exactly_the_stages_that_need_no_sleep_brain_or_quiet():
    assert set(nw.INDEPENDENT_AFTER_STAGES) == {"offbox_backup", "backup_verify"}
    for s in nw.FLOW_STAGES:
        if s.name in nw.INDEPENDENT_AFTER_STAGES:
            assert set(s.needs) <= {"nothing", "network"}


def test_a_failed_restore_keeps_the_rule_that_no_awake_stage_runs_even_the_independent_ones(tmp_path):
    w, host, cfg = run_flow(tmp_path, unhealthy=(nw.BRAIN,))
    w.run()
    assert not after_runs(host), "a failed restore keeps the existing rule: no awake stage"


# ── off-box backup not configured = SKIPPED, not a failed unit (2026-12-06) ─────────────────────────────────────────────
# zoe_offbox.py exits 2 when it is not configured and its unit only accepts 3, so on a box without off-box backup the stage was a failed unit every night. The flow now asks
# `zoe_offbox.py configured` (read-only) first. Control run while writing: the precheck branch removed from run_after_jobs -> the not-configured test fails (the unit is started).

def _offbox_answers(host, rc):
    orig = host.run

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv[-1] == "configured" and str(argv[-2]).endswith("zoe_offbox.py"):
            host.cmds.append((list(argv), mutating))
            if isinstance(rc, BaseException):
                raise rc
            return nw.bk.Result(rc, "not configured: offbox.env missing" if rc == nw.OFFBOX_NOT_CONFIGURED_RC else "configured")
        return orig(argv, timeout, mutating, env)
    host.run = run


def test_offbox_not_configured_is_a_skipped_stage_with_a_plain_reason_and_no_unit_start(tmp_path):
    w, host, _ = run_flow(tmp_path)
    _offbox_answers(host, nw.OFFBOX_NOT_CONFIGURED_RC)
    assert w.run() == nw.EXIT_OK, w.outcome
    by = {j["name"]: j for j in w.jobs if j["backend"] == "after"}
    assert by["offbox_backup"]["status"] == "skipped" and by["offbox_backup"]["notes"] == ["off-box backup is not configured on this box"]
    assert nw.job_outcome(by["offbox_backup"]) == ("skipped", "off-box backup is not configured on this box")
    ran = [c.split()[-1] for c in after_runs(host)]
    assert "zoe-offbox-backup.service" not in ran, "the unit is never started, so it can never be a failed unit"
    assert ran == ["zoe-voice-regression.service", "zoe-serena-pregate-restart.service", "zoe-backup-verify.service"], "the other stages are unaffected"
    assert w.outcome == "ok", w.outcome                                          # a skipped optional stage does not degrade the night
    precheck = next(a for a, m in host.cmds if a[-1] == "configured")
    assert precheck[-2].endswith("scripts/maintenance/zoe_offbox.py") and not [m for a, m in host.cmds if a[-1] == "configured" and m], "the question is read-only"


def test_offbox_configured_but_failing_is_still_a_loud_failure(tmp_path):
    w, host, _ = run_flow(tmp_path)
    _offbox_answers(host, 0)
    orig = host.run_watched

    def fail_offbox(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        res = orig(argv, timeout, env, tick, log_path, interval)
        return nw.bk.Result(1, "") if "zoe-offbox-backup.service" in argv else res
    host.run_watched = fail_offbox
    w.run()
    rec = next(j for j in w.jobs if j["name"] == "offbox_backup")
    assert rec["status"] == "failed(rc 1)" and nw.job_outcome(rec)[0] == "failed"
    assert "zoe-offbox-backup.service" in [c.split()[-1] for c in after_runs(host)]
    assert w.outcome.startswith("degraded:") and "offbox_backup@after" in w.outcome, w.outcome


def test_a_precheck_that_cannot_be_answered_starts_the_unit(tmp_path):
    w, host, _ = run_flow(tmp_path)
    _offbox_answers(host, OSError("no python"))
    w.run()
    assert "zoe-offbox-backup.service" in [c.split()[-1] for c in after_runs(host)], "an unanswerable question never skips the stage: the unit decides"


def test_the_flow_and_the_tool_agree_on_the_not_configured_exit_code():
    import importlib.util
    ob = sys.modules.get("zoe_offbox")
    if ob is None:
        spec = importlib.util.spec_from_file_location("zoe_offbox", REPO / "scripts/maintenance/zoe_offbox.py")
        ob = importlib.util.module_from_spec(spec)
        sys.modules["zoe_offbox"] = ob                                       # a dataclass module must be registered before it executes
        spec.loader.exec_module(ob)
    assert ob.EXIT_NOT_CONFIGURED == nw.OFFBOX_NOT_CONFIGURED_RC
    assert ob.EXIT_NOT_CONFIGURED not in (0, 1, 2, 3), "distinct from ok, failure, argparse's bad invocation and the refusal the unit accepts"
    script, args, rc, _why = nw.POST_STAGE_PRECHECKS["offbox_backup"]
    assert script.exists() and args == ("configured",) and rc == ob.EXIT_NOT_CONFIGURED


# ── a switched-off or input-less job never reads as work done (2026-12-06) ───────────────────────────────────────────
# Control run while writing: the `off` branch of job_outcome removed -> the flag-off rows read `ran` / `idle` and the table and the counts fail.

OUTCOME_TABLE = [
    ({"name": "omi_cleanread", "status": "ok", "notes": ["NIGHT_JOB omi_cleanread status=flag_off turns=0 llm=0"]}, "off", "ZOE_OMI_CLEAN_READ"),
    ({"name": "extract_prepass", "status": "ok", "notes": ["NIGHT_JOB extract_prepass status=flag_off members=0 turns=0 facts=0"]}, "off", "ZOE_NIGHT_EXTRACT"),
    ({"name": "struggle_proposals", "status": "ok", "notes": ["NIGHT_JOB struggle_proposals rc=0 status=off mode=off events=0"]}, "off", "ZOE_STRUGGLE_PROPOSALS"),
    ({"name": "omi_day_review", "status": "idle", "notes": ["NIGHT_JOB omi_day_review status=flag_off days=0 calls=0", "no input: flag_off: the day review is switched off"]}, "off", "ZOE_OMI_DAY_REVIEW"),
    ({"name": "self_review", "status": "idle", "notes": ["NIGHT_JOB self_review status=flag_off household=0", "no input: flag_off: the self-review is switched off"]}, "off", "ZOE_SELF_REVIEW"),
    ({"name": "omi_repass", "status": "ok", "notes": ["NIGHT_JOB omi_repass status=flag_off mode=off"]}, "off", "ZOE_OMI_NIGHT_REPASS"),
    ({"name": "omi_cleanread", "status": "ok", "notes": ["NIGHT_JOB omi_cleanread status=nothing_to_do turns=0"]}, "idle", "nothing_to_do"),
    ({"name": "digest", "status": "idle", "notes": ['NIGHT_JOB digest {"verdict": "idle"}', "no input: digest verdict idle"]}, "idle", "digest verdict idle"),
    ({"name": "omi_day_review", "status": "idle", "notes": ["no input: lane_day_only: the review runs on the day lane"]}, "idle", "day lane"),
    ({"name": "router_finish", "status": "idle", "notes": ["no candidate is pending (a candidate exists only if ...)"]}, "idle", "no candidate"),
    ({"name": "digest", "status": "ok", "notes": ['NIGHT_JOB digest {"verdict": "ok", "stored": 4}']}, "ran", ""),
    ({"name": "voice_regression", "status": "ok", "notes": []}, "ran", ""),
    ({"name": "offbox_backup", "status": "skipped", "notes": ["off-box backup is not configured on this box"]}, "skipped", "not configured"),
    ({"name": "backup_verify", "status": "skipped", "notes": ["dropped for time (priority 5): 10 min left"]}, "skipped", "dropped for time"),
    ({"name": "omi_day_review", "status": "no time", "notes": ["no time left (90s before the restore reserve)"]}, "skipped", "no time"),
    ({"name": "dreaming", "status": "degraded", "notes": ["SILENT NO-OP: exit 0 but zero generated tokens"]}, "failed", "degraded"),
    ({"name": "voice_regression", "status": "timeout", "notes": []}, "failed", "timeout"),
    ({"name": "offbox_backup", "status": "failed(rc 1)", "notes": []}, "failed", "failed(rc 1)"),
    ({"name": "self_review", "status": "degraded", "notes": ["NIGHT_JOB self_review status=flag_off"]}, "failed", "degraded"),     # a non-clean exit is never folded into "off"
]


def _rec(r):
    r = dict(r)
    return r


@pytest.mark.parametrize("rec,want,why_has", OUTCOME_TABLE)
def test_each_job_record_reads_as_exactly_one_outcome(rec, want, why_has):
    out, why = nw.job_outcome(_rec(rec))
    assert out == want and out in nw.JOB_OUTCOMES, (rec, out, why)
    assert why_has in why, (rec, why)


def test_the_summary_line_counts_by_outcome_and_never_calls_an_off_job_ok():
    jobs = [{**_rec(r), "backend": "12B"} for r, _w, _y in OUTCOME_TABLE]
    want = {k: sum(1 for _r, w, _y in OUTCOME_TABLE if w == k) for k in nw.JOB_OUTCOMES}
    line = nw.summary_line({"run_id": "t1", "outcome": "ok", "exit": 0, "jobs": jobs})
    assert f"ran={want['ran']} idle={want['idle']} off={want['off']} skipped={want['skipped']} failed={want['failed']}" in line, line
    assert "omi_cleanread:off@12B" in line and "extract_prepass:off@12B" in line and "omi_cleanread:ok@12B" not in line
    assert "digest:ok@12B" in line and "voice_regression:timeout@12B" in line                     # a job that did work, or failed, keeps its own status word


def test_the_json_and_markdown_reports_carry_the_same_outcomes(tmp_path):
    w, host, cfg = make(tmp_path)
    w.jobs = [{**_rec(r), "backend": "12B", "wall_s": 1.0, "tokens_prompt": 0, "tokens_predicted": 0, "mem_low_mib": 0, "rc": 0} for r, _w, _y in OUTCOME_TABLE]
    w.outcome = "ok"
    w.write_report(0)
    js = json.loads(next(cfg.report_dir.glob("*.json")).read_text())
    assert [j["outcome"] for j in js["jobs"]] == [w_ for _r, w_, _y in OUTCOME_TABLE]
    assert js["outcome_counts"] == nw.outcome_counts(w.jobs) and sum(js["outcome_counts"].values()) == len(OUTCOME_TABLE)
    assert [j["status"] for j in js["jobs"]] == [r["status"] for r, _w, _y in OUTCOME_TABLE], "the window's own status is untouched"
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "| omi_cleanread | 12B | off: its flag ZOE_OMI_CLEAN_READ is off | ok |" in md
    assert "Outcome counts: ran 2, idle 4, off 6, skipped 3, failed 4" in md


# ── one summary line per night: a retry slot that skipped says so, distinctly (2026-12-06) ────────────────────────────
# Control run while writing: the note_retry_skip call removed from main -> the retry slots print the night's NIGHT_WINDOW_SUMMARY again and the count is 3.

def test_a_retry_slot_that_skipped_prints_a_distinct_line_never_a_second_copy_of_the_summary(tmp_path, monkeypatch, capsys):
    rd, nd = tmp_path / "reports", tmp_path / "night"
    rd.mkdir()
    (rd / "2026-12-06.json").write_text(json.dumps({"mode": "night", "run_id": "r1", "outcome": "ok", "exit": 0, "jobs": []}))
    monkeypatch.setattr(nw, "retry_decision", lambda report_dir, now: (False, "tonight's window already ran (2026-12-06.json)"))
    dirs = ["--report-dir", str(rd), "--night-dir", str(nd)]
    lines = []
    for inv, ran_window in (("inv-0200", True), ("inv-0305", False), ("inv-0315", False)):       # the timer's three slots; the first is the night itself
        monkeypatch.setenv("INVOCATION_ID", inv)
        if not ran_window:
            assert nw.main(["--skip-if-done", *dirs]) == nw.EXIT_OK
        capsys.readouterr()
        assert nw.main(["--summary", *dirs]) == nw.EXIT_OK                                    # the unit's ExecStopPost, same invocation
        lines.append(capsys.readouterr().out.strip())
    assert sum(1 for ln in lines if ln.startswith("NIGHT_WINDOW_SUMMARY ")) == 1, lines
    assert lines[0].startswith("NIGHT_WINDOW_SUMMARY run=r1 ")
    assert all(ln.startswith("NIGHT_WINDOW_RETRY_SKIPPED reason=already-ran ") for ln in lines[1:]), lines
    monkeypatch.delenv("INVOCATION_ID")
    nw.main(["--summary", *dirs])                                                               # by hand (no systemd invocation): always the newest night's summary
    assert capsys.readouterr().out.startswith("NIGHT_WINDOW_SUMMARY run=r1 ")


# ── the catch-up between the restore and the post stages (2026-12-06) ─────────────────────────────────────────────────
# The 4B fallbacks and the weekly index compaction run after the restore and BEFORE plan_after. They are not stages of their own: each is a backend-"4B" job clipped to the start of the
# voice gate, and plan_after measures the clock after them. Control run while writing: blackouts moved to 05:30 -> the worst-case test drops backup_verify.

def test_a_4b_catch_up_job_is_clipped_to_the_voice_gate_start(tmp_path):
    w, host, cfg = run_flow(tmp_path)
    host.t = at(4, 0)                                                                           # ten minutes before the 04:10 gate
    w.exec_job(nw.JobSpec("dreaming", [cfg.py, "/x/zoe-nightly-dreaming.py"], 1200.0), "4B", cfg.live_health_port, "", 1)
    assert host.jobs_run[-1]["timeout"] <= 10 * 60.0


def test_the_worst_case_catch_up_still_leaves_every_post_stage_its_plan():
    cfg = nw.NightCfg()
    latest_start = cfg.blackouts[0][0]                                                          # the catch-up cannot run past the voice gate's start
    left_s = (cfg.flow_end - latest_start) * 60.0 - 60.0                                       # what run_after_jobs computes then
    jobs = nw.build_after_jobs(nw.NightCfg(after_stages=nw.POST_STAGE_NAMES))
    kept, dropped = nw.plan_after(jobs, left_s)
    assert dropped == [] and left_s >= sum(j.plan_s for j in jobs), (left_s, sum(j.plan_s for j in jobs))


# ── the router flag reaches the driver ONLY as the unit's argument (2026-12-06) ───────────────────────────────────────

def test_the_unit_passes_the_router_flag_as_one_argument_with_an_overridable_default():
    """(c) The unit carries Environment=ZOE_ROUTER_SELFTRAIN=off BEFORE its EnvironmentFile lines, at least one EnvironmentFile, and exactly one
    --router-selftrain=${ZOE_ROUTER_SELFTRAIN} on the main ExecStart (no other Exec line). systemd.exec: settings from EnvironmentFile= override Environment=
    whatever the order, so the env file's value is what reaches the argument; the default only avoids an unset-variable warning. The runbook's switch-on file
    (services/zoe-data/.env) must be one the unit loads. Pure: parses the template, no systemd needed."""
    lines = [ln for ln in (SYSTEMD / "zoe-night-window.service").read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    env_default = [i for i, ln in enumerate(lines) if ln == "Environment=ZOE_ROUTER_SELFTRAIN=off"]
    env_files = [i for i, ln in enumerate(lines) if ln.startswith("EnvironmentFile=")]
    assert len(env_default) == 1 and env_files and env_default[0] < min(env_files)
    assert any(lines[i].endswith("/services/zoe-data/.env") for i in env_files), "the file the runbook tells the owner to set the flag in is loaded by the night unit"
    execs = [ln for ln in lines if ln.startswith("Exec")]
    carrying = [ln for ln in execs if "ZOE_ROUTER_SELFTRAIN" in ln]
    assert len(carrying) == 1 and carrying[0].startswith("ExecStart=") and carrying[0].count("--router-selftrain=${ZOE_ROUTER_SELFTRAIN}") == 1, carrying
    doc = (REPO / "docs/knowledge/night-flow-plan-2026-12-01.md").read_text()
    assert "override Environment= settings regardless of line order" in doc and "services/zoe-data/.env" in doc
