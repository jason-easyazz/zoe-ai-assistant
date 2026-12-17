"""scripts/landing - the voice loop's per-cycle decisions (stacked on test_landing_lander_rules.py)."""
import json
import signal
import os
import shutil
import subprocess
import time

import pytest

from tests.unit.landing_fakes import LANDING, NEEDS_TOOLS, REPO, Rig, epoch

pytestmark = [pytest.mark.ci_safe, NEEDS_TOOLS]

DAY = "2026-10-29"
NOON = str(epoch(DAY, "12:00"))
HEAD = "b" * 40
SPEED_ONLY = dict(status="fail", reason="SPEED e2e_ms: 3900ms vs baseline 3000ms (+30%)", said_vs_did_regressions=[],
                  vad={"status": "pass"}, speed_comparison="compared")


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


def prs(rig, **pr):
    st = json.loads(rig.state_file.read_text())
    st["prs"]["7"] = {"headRefOid": HEAD, **pr}
    rig.set_state(st)
    return st


def snapshot(rig, pr="7", head=HEAD, **d):
    d.setdefault("revision", {"commit": head[:8]})
    (rig.home / "probe-artifacts").mkdir(exist_ok=True)
    (rig.home / "probe-artifacts" / f"{pr}.json").write_text(json.dumps(d))


def decide(rig, pr="7", rc="4"):
    script = f'. "{LANDING}/landing_lib.sh"; landing_requeue_decision {pr} {rc}'
    return subprocess.run(["bash", "-c", script], env=rig.env(), capture_output=True, text=True).stdout.strip()


def test_each_pr_is_judged_on_its_own_artifact_not_the_shared_slot(rig):
    # PR 7: speed-only fail; PR 8: a said-vs-did regression. The shared slot holds whichever probe ran LAST.
    st = prs(rig)
    st["prs"]["8"] = {"headRefOid": "d" * 40}
    rig.set_state(st)
    snapshot(rig, "7", **SPEED_ONLY)
    snapshot(rig, "8", head="d" * 40, status="fail", said_vs_did_regressions=["turn on the lights"],
             vad={"status": "pass"}, speed_comparison="compared")
    shared = rig.tmp / "shared.json"
    shared.write_text(json.dumps(dict(SPEED_ONLY, revision={"commit": "d" * 8})))   # as if the speed-only probe ran last
    script = f'. "{LANDING}/landing_lib.sh"; landing_requeue_decision 8 4'
    r = subprocess.run(["bash", "-c", script], env=rig.env(ZOE_VOICE_ARTIFACT=str(shared)), capture_output=True, text=True)
    assert r.stdout.strip() == "park-probe-failed"
    assert decide(rig, "7") == "retry-once"


def test_vad_failure_error_or_unproven_speed_is_not_a_speed_only_fail(rig):
    prs(rig)
    for variant in (dict(SPEED_ONLY, vad={"status": "fail"}), dict(SPEED_ONLY, status="error"),
                    dict(SPEED_ONLY, speed_comparison="refused: no baseline")):
        snapshot(rig, **variant)
        assert decide(rig) == "park-probe-failed", variant
    bare = {k: v for k, v in SPEED_ONLY.items() if k != "speed_comparison"}     # field absent: fail closed
    snapshot(rig, **bare)
    assert decide(rig) == "park-probe-failed"


def test_other_exit_codes_keep_the_old_requeue_behaviour(rig):
    prs(rig)
    for rc in ("5", "7", "9", ""):
        assert decide(rig, rc=rc) == "requeue"
    assert decide(rig, rc="6") == "drop-waiting"        # draft / open threads: dropped, re-queued once answered
    assert decide(rig, rc="10") == "drop-held"          # held: dropped, never re-queued (see the cycle test below)


def test_voice_loop_cycle_requeues_parks_and_retries(tmp_path):
    """after_voice_more.sh for real (one cycle, stub lander): requeue / park / retry-once / conflict-park."""
    rig = Rig(tmp_path)
    (rig.home / "voice-day-ok").write_text(DAY + "\n")
    shutil.copytree(LANDING, tmp_path / "landing-copy")
    (tmp_path / "landing-copy" / "land_voice_pr.sh").write_text(
        'case "$1" in 7) exit 4;; 8) exit 6;; 9) exit 5;; 10) exit 4;; esac; exit 0\n')
    heads = {"7": "7" * 40, "8": "8" * 40, "9": "9" * 40, "10": "a" * 40}
    rig.set_state({"prs": {"7": {"headRefOid": heads["7"]}, "8": {"headRefOid": heads["8"]},
                           "9": {"headRefOid": heads["9"], "mergeable": "CONFLICTING"},
                           "10": {"headRefOid": heads["10"]}}, "threads": {"8": {"total": 1, "unresolved": [0]}}})
    (rig.home / "voice-pending.txt").write_text("7 /w/7 b7 pr7\n8 /w/8 b8 pr8\n9 /w/9 b9 pr9\n10 /w/10 b10 pr10\n")
    snapshot(rig, "7", head=heads["7"], **SPEED_ONLY)                                              # speed-only
    snapshot(rig, "10", head=heads["10"], **dict(SPEED_ONLY, said_vs_did_regressions=["x"]))      # real regression
    env = rig.env(ZOE_LANDING_ONCE="1", ZOE_LANDING_LOOP_SLEEP="0", ZOE_LANDING_NO_BUSY_WAIT="1", ZOE_LANDING_NOW_EPOCH=NOON,
                  LANDING_WAITING_EVERY_S="0")
    cycle = lambda: subprocess.run(["bash", str(tmp_path / "landing-copy" / "after_voice_more.sh")], env=env, cwd=rig.repo,
                                   capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    queued = lambda: [ln.split()[0] for ln in (rig.home / "voice-pending.txt").read_text().splitlines()]
    r = cycle()
    assert r.returncode == 0, r.stdout + r.stderr
    assert queued() == ["7"], "7 retried once, 8 dropped (rc 6, threads open); 9 parked (conflict); 10 parked (said-vs-did)"
    assert (rig.home / "needs-hand-merge.txt").read_text().split()[0] == "9"
    assert [ln.split()[0] for ln in (rig.home / "probe-failed.txt").read_text().splitlines()] == ["10"]
    r = cycle()                                       # second cycle: 7's retry is spent -> parked too
    assert r.returncode == 0, r.stdout + r.stderr
    assert queued() == []
    log = (rig.home / "logs" / "land_queue.log").read_text()
    assert log.count("voice-loop #8 draft or unresolved review thread(s) - dropped") == 1
    assert [ln.split()[0] for ln in (rig.home / "probe-failed.txt").read_text().splitlines()] == ["10", "7"]
    assert (rig.home / "voice-waiting.txt").read_text().split()[0] == "8", "8 waits (threads still open), not lost"
    (rig.home / "voice-pending.txt").write_text("8 /w/8 b8 pr8\n")   # an explicit re-queue (relpr) while it waits: it runs now
    r = cycle()
    assert (rig.home / "queue-voice-batch.txt").read_text().split()[0] == "8", "an explicit re-queue is not held back"
    assert (rig.home / "voice-waiting.txt").read_text().split()[0] == "8", "threads still open: rc 6 puts it back in waiting"
    assert (rig.home / "voice-pending.txt").read_text() == "", "and it does not stay in voice-pending"
    st = json.loads(rig.state_file.read_text()); st["threads"]["8"] = {"total": 1, "unresolved": []}; rig.set_state(st)
    r = cycle()                                       # third cycle: 8's threads answered -> re-queued (in line under ZOE_LANDING_ONCE)
    assert r.returncode == 0, r.stdout + r.stderr
    log = (rig.home / "logs" / "land_queue.log").read_text()
    assert log.count("voice-loop #8 review threads answered - re-queued") == 1, log
    assert (rig.home / "queue-voice-batch.txt").read_text().split()[0] == "8", "answered: 8 is back in this cycle's batch"


def test_an_rc6_pr_whose_waiting_lock_times_out_goes_back_in_the_queue(tmp_path):
    """review round 9: if voice-waiting.txt's lock cannot be had, the rc 6 PR must still get a next place (pending), not vanish."""
    rig = Rig(tmp_path)
    (rig.home / "voice-day-ok").write_text(DAY + "\n")
    shutil.copytree(LANDING, tmp_path / "landing-copy")
    # the stub lander grabs the waiting lock in the background (after the batch build) and exits 6
    (tmp_path / "landing-copy" / "land_voice_pr.sh").write_text(
        '( flock "$ZOE_LANDING_HOME/voice-waiting.txt.lock" sleep 4 >/dev/null 2>&1 & ); sleep 0.5; exit 6\n')
    rig.set_state({"prs": {"8": {"headRefOid": "8" * 40}}, "threads": {"8": {"total": 1, "unresolved": [0]}}})
    (rig.home / "voice-pending.txt").write_text("8 /w/8 b8 pr8\n")
    env = rig.env(ZOE_LANDING_ONCE="1", ZOE_LANDING_LOOP_SLEEP="0", ZOE_LANDING_NO_BUSY_WAIT="1", ZOE_LANDING_NOW_EPOCH=NOON,
                  LANDING_WAITING_EVERY_S="999999", LANDING_WAITING_LOCK_S="1")
    r = subprocess.run(["bash", str(tmp_path / "landing-copy" / "after_voice_more.sh")], env=env, cwd=rig.repo,
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rig.home / "voice-pending.txt").read_text().split()[0] == "8", "lock timed out: back in the queue, not lost"
    assert not (rig.home / "voice-waiting.txt").exists() or "8 " not in (rig.home / "voice-waiting.txt").read_text()
    assert "rc 6 but voice-waiting.txt was locked - re-queued instead" in (rig.home / "logs" / "land_queue.log").read_text()


def test_the_scan_budget_bounds_the_whole_scan_even_when_a_call_hangs(rig):
    """review round 9: each GitHub call gets only the budget time left, so a hanging call cannot stretch the scan past it."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n8 /w/8 b8 pr8\n")
    shim = rig.tmp / "slow-bin"; shim.mkdir()
    # ignores SIGTERM (kill grace used) and leaves a child outside the kill that holds stdout open (as threads.sh's gh can)
    (shim / "gh").write_text("#!/bin/bash\ntrap '' TERM\nsetsid sleep 20 &\nsleep 20\n"); (shim / "gh").chmod(0o755)
    env = rig.env(LANDING_WAITING_EVERY_S="0", LANDING_WAITING_BUDGET_S="5", LANDING_WAITING_CALL_S="2")
    env["PATH"] = f"{shim}:{env['PATH']}"
    t0 = time.monotonic()
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=env, capture_output=True, text=True, timeout=60)
    assert time.monotonic() - t0 < 5.5, "the scan ends inside the 5 s budget, kill grace included (a call starts only with call + 2 s left)"
    assert wf.read_text().split()[0] in ("7", "8") and (not pf.exists() or pf.read_text() == ""), "nothing promoted, nothing lost"
    assert subprocess.run(["flock", "-n", f"{wf}.scan", "true"]).returncode == 0, \
        "review round 15: the leftover child does not hold the scan lock, so the next scan is not stalled"


def test_a_pr_whose_thread_check_the_budget_cut_short_keeps_its_place(rig):
    """review round 10: a PR moves behind unreached ones only once BOTH checks ran; if too little budget is left to START its
    thread check (a call only starts with its full allowance), it stays FIRST, so its threads are read next time."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n8 /w/8 b8 pr8\n")
    shim = rig.tmp / "slow-state-bin"; shim.mkdir()
    (shim / "gh").write_text(f'#!/bin/bash\ncase " $* " in *" pr view "*) sleep 2;; esac\nexec "{rig.bin}/gh" "$@"\n')
    (shim / "gh").chmod(0o755)
    env = rig.env(LANDING_WAITING_EVERY_S="0", LANDING_WAITING_BUDGET_S="5", LANDING_WAITING_CALL_S="3")
    env["PATH"] = f"{shim}:{env['PATH']}"
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=env, capture_output=True, text=True, timeout=60)
    assert [ln.split()[0] for ln in wf.read_text().splitlines()] == ["7", "8"], "7's threads were never read: it stays first"


def test_one_slow_pr_cannot_stall_the_others(rig):
    """review round 11: a PR whose check times out on its own allowance goes to the END and the scan goes on, so an answered PR
    behind it is still checked and promoted."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n8 /w/8 b8 pr8\n")
    shim = rig.tmp / "slow-seven-bin"; shim.mkdir()
    (shim / "gh").write_text(f'#!/bin/bash\ncase " $* " in *" view 7 "*) sleep 20;; esac\nexec "{rig.bin}/gh" "$@"\n')
    (shim / "gh").chmod(0o755)
    env = rig.env(LANDING_WAITING_EVERY_S="0", LANDING_WAITING_BUDGET_S="20", LANDING_WAITING_CALL_S="2")
    env["PATH"] = f"{shim}:{env['PATH']}"
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=env, capture_output=True, text=True, timeout=60)
    assert pf.read_text().startswith("8 "), "8 (answered) is promoted despite 7 hanging"
    assert wf.read_text().split()[0] == "7", "7 stays waiting (its ordering is pinned by the next test)"


def test_a_front_requeue_left_over_is_read_first_by_the_next_batch(tmp_path):
    """review rounds 12-13: when the front rewrite cannot get voice-pending's lock (held elsewhere, times out) it leaves
    queue-voice-front.txt in place - no unlocked write to pending - and the next batch build reads that file FIRST."""
    rig = Rig(tmp_path)
    (rig.home / "voice-day-ok").write_text(DAY + "\n")
    shutil.copytree(LANDING, tmp_path / "landing-copy")
    # PR 5: probe passed but not merged (rc 12 -> front); the stub also holds voice-pending's lock for 4 s from the background,
    # so the loop's front rewrite (1 s lock wait) times out
    (tmp_path / "landing-copy" / "land_voice_pr.sh").write_text(
        'case "$1" in 5) ( flock "$ZOE_LANDING_HOME/voice-pending.txt.lock" sleep 4 >/dev/null 2>&1 & ); sleep 0.5; exit 12;; esac; exit 0\n')
    rig.set_state({"prs": {"5": {"headRefOid": "5" * 40}, "6": {"headRefOid": "6" * 40}}})
    (rig.home / "voice-pending.txt").write_text("5 /w/5 b5 pr5\n")
    env = rig.env(ZOE_LANDING_ONCE="1", ZOE_LANDING_LOOP_SLEEP="0", ZOE_LANDING_NO_BUSY_WAIT="1", ZOE_LANDING_NOW_EPOCH=NOON,
                  LANDING_WAITING_EVERY_S="999999", LANDING_PENDING_LOCK_S="1")
    cycle = lambda: subprocess.run(["bash", str(tmp_path / "landing-copy" / "after_voice_more.sh")], env=env, cwd=rig.repo,
                                   capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    r = cycle()
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rig.home / "queue-voice-front.txt").read_text().split()[0] == "5", "rewrite timed out: the front file is kept"
    assert "5 " not in (rig.home / "voice-pending.txt").read_text(), "and nothing was written to pending without the lock"
    time.sleep(4)                                                     # the other holder lets go
    (rig.home / "voice-pending.txt").write_text("6 /w/6 b6 pr6\n")
    (tmp_path / "landing-copy" / "land_voice_pr.sh").write_text("exit 0\n")
    r = cycle()
    assert r.returncode == 0, r.stdout + r.stderr
    assert [ln.split()[0] for ln in (rig.home / "queue-voice-batch.txt").read_text().splitlines()] == ["5", "6"], "front first"
    assert (rig.home / "queue-voice-front.txt").read_text() == ""


def test_a_held_pr_is_dropped_from_the_batch_not_requeued_forever(tmp_path):
    """after_voice_more.sh for real (one cycle, the REAL land_queue.sh): a PR on the hold list is skipped by the queue
    (rc 10) and must leave voice-pending.txt EMPTY with one log line - re-queueing it looped every cycle and a
    non-empty voice-pending.txt keeps the test lane shut. Control: an un-held PR in the same batch is still requeued."""
    rig = Rig(tmp_path)
    (rig.home / "voice-day-ok").write_text(DAY + "\n")
    shutil.copytree(LANDING, tmp_path / "landing-copy")
    (tmp_path / "landing-copy" / "land_voice_pr.sh").write_text("exit 5\n")       # the un-held PR: plain requeue
    rig.set_state({"prs": {"7": {"headRefOid": "7" * 40}, "8": {"headRefOid": "8" * 40}}, "threads": {}})
    (rig.home / "coord").mkdir(exist_ok=True)
    (rig.home / "coord" / "hold.txt").write_text("7\n")
    (rig.home / "voice-pending.txt").write_text("7 /w/7 b7 pr7\n8 /w/8 b8 pr8\n")
    env = rig.env(ZOE_LANDING_ONCE="1", ZOE_LANDING_LOOP_SLEEP="0", ZOE_LANDING_NO_BUSY_WAIT="1", ZOE_LANDING_NOW_EPOCH=NOON)
    cycle = lambda: subprocess.run(["bash", str(tmp_path / "landing-copy" / "after_voice_more.sh")], env=env, cwd=rig.repo,
                                   capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    queued = lambda: [ln.split()[0] for ln in (rig.home / "voice-pending.txt").read_text().splitlines()]
    for _ in range(2):                                   # stays dropped on the next cycle too
        r = cycle()
        assert r.returncode == 0, r.stdout + r.stderr
        assert queued() == ["8"], "7 (held) dropped; 8 (rc 5) requeued"
    log = (rig.home / "logs" / "land_queue.log").read_text()
    assert log.count("voice-loop #7 on a hold list - dropped") == 1


# ---- Kokoro is never stopped before the test lane is held --------------------------------------------------------
# 2026-10-29: the lander stopped Kokoro and THEN waited an hour for the (non-FIFO) lane = Zoe mute in the daytime.

def window(rig, wait_s="1"):
    log, lane, probe_log = rig.tmp / "systemctl.log", rig.tmp / "lane.lock", rig.tmp / "probe.log"
    script = (f'. "{LANDING}/landing_lib.sh"; probe(){{ echo PROBE >> "{probe_log}"; }}; '
              f'landing_probe_window {wait_s} 7 {HEAD} probe; echo rc=$?')
    env = rig.env(FAKE_SYSTEMCTL_LOG=str(log), ZOE_TEST_LANE_LOCK=str(lane), ZOE_LANDING_SETTLE_S="0")
    lane.touch()
    return script, env, log, lane, probe_log


def test_kokoro_is_stopped_only_while_the_lane_is_held_and_always_restarted(rig):
    prs(rig)
    script, env, log, _, probe_log = window(rig)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert "rc=0" in r.stdout, r.stdout + r.stderr
    assert log.read_text().split("\n")[:2] == ["stop kokoro-tts.service lane_held=yes", "start kokoro-tts.service lane_held=yes"]
    assert probe_log.read_text().strip() == "PROBE"


def test_a_lane_we_cannot_get_leaves_kokoro_untouched(rig):
    prs(rig)
    script, env, log, lane, probe_log = window(rig, wait_s="1")
    holder = subprocess.Popen(["flock", "-x", str(lane), "sleep", "20"])
    try:
        time.sleep(0.5)
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    finally:
        holder.kill()
    assert "rc=9" in r.stdout, r.stdout + r.stderr
    assert not log.exists() or log.read_text() == "", "Kokoro was touched without the lane"
    assert not probe_log.exists()


def test_the_lander_has_no_direct_kokoro_stop_only_the_lane_first_helper():
    code = "\n".join(ln for ln in (LANDING / "land_voice_pr.sh").read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert "stop kokoro" not in code and "landing_probe_window" in code and "/tmp/zoe-test-lane.lock" not in code


# ---- review-thread fixes (2026-10-29) ----------------------------------------------------------------------------

def test_pre_stop_failure_after_the_lane_wait_leaves_kokoro_untouched_and_frees_the_lane(rig):
    prs(rig)
    script, env, log, lane, probe_log = window(rig)
    script = script.replace("landing_probe_window", "landing_pre_stop(){ return 1; }; landing_probe_window", 1)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=9" in r.stdout and not probe_log.exists() and (not log.exists() or log.read_text() == "")
    assert subprocess.run(["flock", "-n", str(lane), "true"]).returncode == 0, "the lane stayed locked"


# ---- a probe never silences Zoe while the household is talking to her (2026-11-02) -------------------------------
# Daytime landings muted speech for hours (214 min on 10-29) because nothing asked whether anyone was using her.

@pytest.mark.parametrize("age,raw", [(60, None), (19 * 60, None), (None, "not json"), (None, '{"status": "ok"}'), ("x", None)])
def test_a_recent_turn_or_an_unreadable_signal_leaves_kokoro_untouched(rig, age, raw):
    prs(rig)
    rig.set_health(age, raw=raw)
    script, env, log, lane, probe_log = window(rig)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=9" in r.stdout, r.stdout + r.stderr
    assert not probe_log.exists() and (not log.exists() or log.read_text() == ""), "Kokoro was stopped while not quiet"
    assert subprocess.run(["flock", "-n", str(lane), "true"]).returncode == 0, "the lane stayed locked"


def test_an_unreachable_health_endpoint_is_not_quiet(rig):
    prs(rig)
    script, env, log, _, probe_log = window(rig)
    env["ZOE_LANDING_HEALTH_URL"] = f"file://{rig.tmp}/no-such-health.json"
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=9" in r.stdout and not probe_log.exists() and (not log.exists() or log.read_text() == "")


@pytest.mark.parametrize("age", [None, 20 * 60, 3 * 3600, 1500.7])
def test_a_quiet_household_lets_the_probe_run(rig, age):
    prs(rig)
    rig.set_health(age)
    script, env, log, _, probe_log = window(rig)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=0" in r.stdout, r.stdout + r.stderr
    assert probe_log.read_text().strip() == "PROBE"


def test_the_quiet_window_is_configurable(rig):
    prs(rig)
    rig.set_health(6 * 60)
    script, env, _, _, probe_log = window(rig)
    env["ZOE_LANDING_QUIET_MIN"] = "5"
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=0" in r.stdout and probe_log.exists()


def test_an_artifact_older_than_this_attempt_is_not_fresh(rig):
    art = rig.tmp / "a.json"
    art.write_text("{}")
    t = int(art.stat().st_mtime)
    ok = lambda t0: subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_artifact_fresh "{art}" {t0}']).returncode == 0
    assert ok(t - 5) and not ok(t + 5)


def test_a_parked_head_is_not_refilled_by_autoland_until_a_push(rig):
    prs(rig)
    snapshot(rig, **dict(SPEED_ONLY, said_vs_did_regressions=["x"]))
    assert decide(rig) == "park-probe-failed"
    parked = lambda: subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_head_parked 7'], env=rig.env()).returncode == 0
    assert parked()
    prs(rig, headRefOid="c" * 40)
    assert not parked()


def run_once(rig, script, cwd, **extra):
    return subprocess.run(["bash", str(LANDING / script)], env=rig.env(ZOE_LANDING_ONCE="1", ZOE_WATCHD_ONCE="1",
                          ZOE_LANDING_NOW_EPOCH=NOON, FAKE_GH_CWD_LOG=str(rig.tmp / "cwd.log"), **extra),
                          cwd=cwd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("script", ["autoland.sh", "watchd.sh"])
def test_gh_loops_select_the_configured_checkout_whatever_the_launch_dir(rig, script, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    run_once(rig, script, elsewhere)
    assert {ln for ln in (rig.tmp / "cwd.log").read_text().split()} == {str(rig.repo)}


def test_autoland_queues_a_voice_pr_but_not_a_head_the_loop_parked(rig):
    prs(rig, files=["services/zoe-data/routers/voice_tts.py"])
    pending = rig.home / "voice-pending.txt"
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert pending.read_text().startswith("7 "), "positive control: an unparked voice PR is queued"
    pending.write_text("")
    (rig.home / "probe-failed-heads.txt").write_text(f"7:{HEAD[:12]}\n")
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert pending.read_text() == "", "a parked head must not be refilled"


def test_autoland_leaves_a_waiting_voice_pr_to_the_voice_loop(rig):
    """rc 6 moves the PR to voice-waiting.txt; autoland must not put it straight back (the 12-15 spin). A voice PR that is not
    waiting is queued exactly as on main, open threads or not (the lander's own rc 6 then parks it in voice-waiting.txt)."""
    prs(rig, files=["services/zoe-data/routers/voice_tts.py"])
    st = json.loads(rig.state_file.read_text())
    st["threads"]["7"] = {"total": 2, "unresolved": [1]}
    rig.set_state(st)
    pending = rig.home / "voice-pending.txt"
    (rig.home / "voice-waiting.txt").write_text("7 /w/7 b7 pr7\n")
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert not pending.exists() or pending.read_text() == "", "waiting: left to the voice loop"
    (rig.home / "voice-waiting.txt").write_text("")
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert pending.read_text().startswith("7 "), "control: not waiting -> queued as on main"


def test_autoland_skips_a_pr_of_a_running_voice_batch(rig):
    """between the pending truncate and the PR's rc 6 move to waiting, autoland must not re-append it (review round 8):
    while the voice loop holds the batch lock, a batch PR is skipped; once released, it is queued as on main."""
    prs(rig, files=["services/zoe-data/routers/voice_tts.py"])
    pending = rig.home / "voice-pending.txt"
    (rig.home / "queue-voice-batch.txt").write_text("7 /w/7 b7 pr7\n")
    live = rig.home / "queue-voice-batch.live"
    holder = subprocess.Popen(["flock", str(rig.home / "voice-batch.lock"), "sleep", "30"], start_new_session=True)
    try:
        import time
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(rig.home / "voice-batch.lock"), "true"]).returncode: break
            time.sleep(0.1)
        run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
        assert pending.read_text().startswith("7 "), "review round 15: lock held but no live marker = a build in progress; the file is the OLD batch"
        pending.write_text("")
        live.write_text("")
        run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
        assert pending.read_text() == "", "batch running: autoland leaves it to the voice loop"
        (rig.home / "queue-voice-batch.txt").write_text("99 /w/99 b99 pr99\n")   # a batch of OTHER PRs (review round 10)
        run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
        assert pending.read_text().startswith("7 "), "not in the running batch: queued as on main, not delayed"
        pending.write_text("")
        (rig.home / "queue-voice-batch.txt").write_text("7 /w/7 b7 pr7\n")
    finally:
        os.killpg(holder.pid, signal.SIGKILL); holder.wait()   # the sleep child holds the lock too
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert pending.read_text().startswith("7 "), "control: batch lock free -> queued as on main"


def test_autoland_appends_only_under_the_pending_lock(rig):
    """review round 11: autoland's append holds voice-pending's lock (which the loop takes to read+empty and to rewrite pending),
    so while that lock is held elsewhere autoland appends nothing (left for its next pass) instead of racing the rewrite."""
    prs(rig, files=["services/zoe-data/routers/voice_tts.py"])
    pending = rig.home / "voice-pending.txt"
    holder = subprocess.Popen(["flock", str(rig.home / "voice-pending.txt.lock"), "sleep", "30"], start_new_session=True)
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(rig.home / "voice-pending.txt.lock"), "true"]).returncode: break
            time.sleep(0.1)
        run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
        assert not pending.exists() or pending.read_text() == "", "pending lock held: no unlocked append"
    finally:
        os.killpg(holder.pid, signal.SIGKILL); holder.wait()
    run_once(rig, "autoland.sh", rig.repo, ZOE_LANDING_REPO=str(REPO))
    assert pending.read_text().startswith("7 "), "control: lock free -> queued"


def test_a_pr_whose_call_timed_out_goes_behind_unreached_ones(rig):
    """review round 14: a PR whose own call timed out is rotated BEHIND the PRs the budget did not reach (so it cannot stay first
    and stall them every scan). 7 hangs (ignores SIGTERM: 2 s + 1 s kill grace); with a 6 s budget, 9 is never reached."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n9 /w/9 b9 pr9\n")
    shim = rig.tmp / "hung-seven-bin"; shim.mkdir()
    (shim / "gh").write_text(f'#!/bin/bash\ncase " $* " in *" view 7 "*) trap "" TERM; setsid sleep 20 & sleep 20;; esac\nexec "{rig.bin}/gh" "$@"\n')
    (shim / "gh").chmod(0o755)
    env = rig.env(LANDING_WAITING_EVERY_S="0", LANDING_WAITING_BUDGET_S="6", LANDING_WAITING_CALL_S="2")
    env["PATH"] = f"{shim}:{env['PATH']}"
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=env, capture_output=True, text=True, timeout=60)
    assert [ln.split()[0] for ln in wf.read_text().splitlines()] == ["9", "7"], "9 (unreached) first, 7 (timed out) behind"


def test_a_scan_that_raced_a_waiting_change_is_thrown_away(rig):
    """the promoter decides outside the lock; if the waiting file changed meanwhile (an explicit re-queue ran the PR and put a
    FRESH rc 6 entry back), its stale result must not be applied, and the next cycle scans again (review round 8)."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n")
    # a gh wrapper first on PATH bumps the generation during the scan, as a concurrent landing_waiting_add would
    shim = rig.tmp / "racing-bin"; shim.mkdir()
    (shim / "gh").write_text(f'#!/bin/bash\n. "{LANDING}/landing_lib.sh"; landing_waiting_bump "{wf}"\nexec "{rig.bin}/gh" "$@"\n')
    (shim / "gh").chmod(0o755)
    env = rig.env(LANDING_WAITING_EVERY_S="300"); env["PATH"] = f"{shim}:{env['PATH']}"
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=env, capture_output=True, text=True, timeout=60)
    assert wf.read_text().startswith("7 ") and (not pf.exists() or pf.read_text() == ""), "stale scan: nothing promoted"
    assert (wf.parent / "voice-waiting.txt.checked").read_text().strip() == "0", "the stamp is reset so the next cycle re-scans"
    subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                   env=rig.env(LANDING_WAITING_EVERY_S="300"), capture_output=True, text=True, timeout=60)
    assert pf.read_text().startswith("7 ") and wf.read_text() == "", "control: an undisturbed scan promotes"


def test_waiting_checks_are_rate_limited(rig):
    """the per-cycle waiting re-check must not add GitHub calls to every voice batch: once per LANDING_WAITING_EVERY_S."""
    prs(rig)
    wf, pf = rig.home / "voice-waiting.txt", rig.home / "voice-promoted.txt"
    wf.write_text("7 /w/7 b7 pr7\n")
    call = lambda: subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                                  env=rig.env(LANDING_WAITING_EVERY_S="300"), capture_output=True, text=True, timeout=60)
    call()
    assert pf.read_text().startswith("7 ") and wf.read_text() == "", "first call checks (threads clear) and moves it to promoted"
    pf.write_text(""); wf.write_text("7 /w/7 b7 pr7\n")
    n = len(rig.gh_calls()); call()
    assert len(rig.gh_calls()) == n and pf.read_text() == "", "second call inside the window makes no GitHub call"
    over = lambda: subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_promote_waiting "{wf}" "{pf}"'],
                                  env=rig.env(LANDING_WAITING_EVERY_S="0", LANDING_WAITING_BUDGET_S="0"),
                                  capture_output=True, text=True, timeout=60)
    n = len(rig.gh_calls()); over()
    assert len(rig.gh_calls()) == n and wf.read_text().startswith("7 "), "budget spent: the scan stops, entries stay waiting"


# ---- second review round (2026-10-29) ----------------------------------------------------------------------------

def test_a_push_after_the_failed_probe_requeues_the_new_head_and_does_not_park_it(rig):
    prs(rig, headRefOid="c" * 40)
    snapshot(rig, head=HEAD, **dict(SPEED_ONLY, said_vs_did_regressions=["x"]))      # the artifact is for the OLD head
    assert decide(rig) == "requeue"
    assert not (rig.home / "probe-failed-heads.txt").exists()


def test_queue_never_spawns_a_lander_for_a_parked_head_and_the_loop_drops_it(rig):
    prs(rig)
    (rig.home / "probe-failed-heads.txt").write_text(f"7:{HEAD[:12]}\n")
    q = rig.tmp / "q.txt"
    q.write_text("7 /wt feature/x pr7\n")
    r = rig.run("land_queue.sh", str(q), ZOE_LANDING_NOW_EPOCH=NOON)
    assert "parked" in r.stdout and (rig.home / "last-results.txt").read_text().split() == ["7", "11"]
    assert not any(c.startswith("pr merge") for c in rig.gh_calls())
    assert decide(rig, rc="11") == "drop"


def test_the_probe_is_capped_by_the_time_left_before_the_night_deadline(rig):
    cap = lambda n: subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; landing_probe_timeout {n}'], capture_output=True, text=True).stdout.strip()
    assert (cap(1500), cap(901), cap(180), cap(10), cap(-5)) == ("1380", "781", "60", "60", "60")
    code = "\n".join(ln for ln in (LANDING / "land_voice_pr.sh").read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert 'timeout -k 20 "$(landing_probe_timeout' in code, "run_probe must run under the cap"


def test_a_push_during_the_lock_waits_leaves_kokoro_untouched(rig):
    prs(rig, headRefOid="f" * 40)                      # window() is told the probed head is HEAD
    script, env, log, lane, probe_log = window(rig)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert "rc=9" in r.stdout and not probe_log.exists() and (not log.exists() or log.read_text() == "")
    assert subprocess.run(["flock", "-n", str(lane), "true"]).returncode == 0


def test_only_positive_speed_evidence_earns_a_retry(rig):
    prs(rig)
    cases = {
        "cold-cache only": dict(SPEED_ONLY, reason="COLD FAIL: first turn 6.1s over the floor", cold_first_turn={"status": "fail"}),
        "speed + cold": dict(SPEED_ONLY, reason="SPEED e2e_ms: 3900ms vs baseline 3000ms; COLD FAIL: x", cold_first_turn={"status": "fail"}),
        "cleanup failed": dict(SPEED_ONLY, reason="replay-artifact cleanup FAILED (calendar/lists may be dirty)"),
        "speed + cleanup": dict(SPEED_ONLY, reason="SPEED e2e_ms: 3900ms vs baseline 3000ms; replay-artifact cleanup FAILED (x)"),
        "cold field failed (reason silent)": dict(SPEED_ONLY, cold_first_turn={"status": "fail"}),
        "no reason": {k: v for k, v in SPEED_ONLY.items() if k != "reason"},
    }
    for name, art in cases.items():
        (rig.home / "voice-probe-retried.txt").write_text("")
        snapshot(rig, **art)
        assert decide(rig) == "park-probe-failed", name
    snapshot(rig, **dict(SPEED_ONLY, cold_first_turn={"status": "pass"}))
    (rig.home / "voice-probe-retried.txt").write_text("")
    assert decide(rig) == "retry-once"


# ---- armed merges never outlive the lander (2026-10-29) ------------------------------------------------------------

def run_lib(rig, body, **extra):
    return subprocess.run(["bash", "-c", f'. "{LANDING}/landing_lib.sh"; {body}'], env=rig.env(ZOE_LANDING_WAIT_STEP_S="0", **extra),
                          capture_output=True, text=True, timeout=30)


def disarms(rig):
    return [c for c in rig.gh_calls() if c.startswith("pr merge 7 --disable-auto")]


def test_a_head_change_after_arming_disarms_at_once(rig):
    prs(rig, headRefOid="f" * 40, armed=True)           # armed on HEAD, then a writer pushed
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 5; echo rc=$?")
    assert "rc=5" in r.stdout and len(disarms(rig)) == 1


def test_not_merged_in_the_wait_disarms_even_when_the_head_is_unchanged(rig):
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required=GREEN_REQ)
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1


def test_a_merged_pr_is_left_alone(rig):
    prs(rig, state="MERGED", headRefOid=HEAD)
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3; echo rc=$?; landing_disarm_unless_merged 7")
    assert "rc=0" in r.stdout and disarms(rig) == []


def test_the_exit_trap_disarms_an_unmerged_pr_and_the_lander_installs_it(rig):
    prs(rig, armed=True)
    run_lib(rig, 'trap \'landing_disarm_unless_merged 7\' EXIT; exit 9')
    assert len(disarms(rig)) == 1
    code = "\n".join(ln for ln in (LANDING / "land_voice_pr.sh").read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert "landing_disarm_unless_merged" in code and "landing_wait_merged" in code and "arm kept" not in code


# ---- a probed head whose required check is still running keeps waiting (2026-11-04) --------------------------------------
# Every not-merged wait reads the state ONE more time before it disarms (2026-11-10), hence the "+ 1" in the pr-view counts below.
GREEN_REQ = {"validate": "pass", "secret-scan": "pass"}

def pr_views(rig):
    return [c for c in rig.gh_calls() if c.startswith("pr view 7")]


def test_a_pending_required_check_on_the_same_head_waits_past_the_base_wait(rig):
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required={"validate": "pending", "secret-scan": "pass"})
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 12 + 1                  # extended from 3 to the hard cap of 12, then disarmed


def test_the_base_wait_alone_gives_up_when_nothing_is_pending(rig):
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required=GREEN_REQ)
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 3 + 1
    assert "wait ended: base wait spent: required checks ok, mergeState=BLOCKED" in r.stdout


def test_a_pending_check_that_finishes_and_merges_lands(rig):
    # the fake serves a fixed state, so `sleep` is shadowed by a function that flips the PR to MERGED on its 5th call
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required={"validate": "pending"})
    flip = rig.tmp / "flip.py"
    flip.write_text(f'import json\nf="{rig.state_file}"\nd=json.load(open(f))\nd["prs"]["7"]["state"]="MERGED"\njson.dump(d,open(f,"w"))\n')
    body = f'n=0; sleep(){{ n=$((n+1)); [ $n -eq 5 ] && python3 "{flip}"; return 0; }}; landing_wait_merged 7 {HEAD} 3 12; echo rc=$?'
    r = run_lib(rig, body)
    assert "rc=0" in r.stdout and disarms(rig) == []
    assert len(pr_views(rig)) == 6                       # well past the 3-step base wait


def test_a_failed_required_check_disarms_at_once(rig):
    prs(rig, headRefOid=HEAD, armed=True, required={"validate": "fail", "secret-scan": "pending"})
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 1 + 1


def test_a_head_change_while_checks_are_pending_disarms_at_once(rig):
    prs(rig, headRefOid="f" * 40, armed=True, required={"validate": "pending"})
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=5" in r.stdout and len(disarms(rig)) == 1


@pytest.mark.parametrize("ms", ["DIRTY", "BEHIND"])
def test_a_dirty_or_behind_pr_disarms_at_once_even_with_a_pending_check(rig, ms):
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus=ms, required={"validate": "pending"})
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 1 + 1


def test_the_night_deadline_stops_the_extended_wait(rig):
    prs(rig, headRefOid=HEAD, armed=True, required={"validate": "pending"})
    r = run_lib(rig, f"left(){{ echo 100; }}; landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 1 + 1


def test_the_extension_stops_when_nothing_is_pending_any_more(rig):
    # pending through the base wait, then all-pass but unmerged: must not ride on to the cap
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required={"validate": "pending"})
    flip = rig.tmp / "pass.py"
    flip.write_text(f'import json\nf="{rig.state_file}"\nd=json.load(open(f))\nd["prs"]["7"]["required"]={{"validate":"pass","secret-scan":"pass"}}\njson.dump(d,open(f,"w"))\n')
    body = f'n=0; sleep(){{ n=$((n+1)); [ $n -eq 4 ] && python3 "{flip}"; return 0; }}; landing_wait_merged 7 {HEAD} 3 12; echo rc=$?'
    r = run_lib(rig, body)
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 5 + 1                   # 3 base + 1 extended (pending) + 1 poll that saw pass (+ the re-check)


def test_an_unreadable_head_never_earns_the_extension(rig):
    st = prs(rig, headRefOid=HEAD, armed=True, required={"validate": "pending"})
    st["pr_view_fails"] = True
    rig.set_state(st)
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 3 12; echo rc=$?")
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 3 + 1


def test_a_cap_below_the_base_wait_bounds_the_base_wait_too(rig):
    prs(rig, headRefOid=HEAD, armed=True, mergeStateStatus="BLOCKED", required={"validate": "pending"})
    r = run_lib(rig, f"landing_wait_merged 7 {HEAD} 10 4; echo rc=$?")
    assert "rc=1" in r.stdout and len(pr_views(rig)) == 4 + 1


def test_the_night_deadline_arriving_mid_extension_stops_it(rig):
    prs(rig, headRefOid=HEAD, armed=True, required={"validate": "pending"})
    body = f'n=0; sleep(){{ n=$((n+1)); return 0; }}; left(){{ [ $n -ge 5 ] && echo 100 || echo 9999; }}; landing_wait_merged 7 {HEAD} 3 12; echo rc=$?'
    r = run_lib(rig, body)
    assert "rc=1" in r.stdout and len(disarms(rig)) == 1
    assert len(pr_views(rig)) == 6 + 1                   # stopped at the first poll after 5 sleeps, well short of the 12 cap
