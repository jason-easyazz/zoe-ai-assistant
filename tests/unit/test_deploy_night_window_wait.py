"""deploy.yml waits out an open 12B night window instead of deploying beside it.

Open problem 2026-10-11 'Deploy x night window': while the nightly window is open it
has STOPPED zoe-data, the 4B, Kokoro and the router (it writes
~/.zoe/night-window/WINDOW_OPEN). A deploy landing then either false-failed the Health
check or restarted zoe-data next to the loaded 12B (RAM). The first step now polls the
marker every 30 s for up to 250 min (the night unit runs to 05:50 and its TimeoutStartSec is 245 min) while the marker exists OR the night unit is active and FAILS LOUDLY after that.

Two kinds of test, as in test_deploy_docs_only_skip.py:
  * structural: the step exists, is FIRST, and so sits before every pull / reset /
    restart; it names WINDOW_OPEN; its own timeout covers the bound it loops for;
  * behavioural: the real step script is EXECUTED against a throwaway HOME with a
    `sleep` shim (no real waiting), so the bound, the log and the failure are measured.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
DEPLOY_YML = REPO / ".github" / "workflows" / "deploy.yml"
STEP_NAME = "Wait out an open night window (do not deploy beside the 12B)"


def _job() -> dict:
    return yaml.safe_load(DEPLOY_YML.read_text())["jobs"]["deploy"]


def _steps() -> list[dict]:
    return _job()["steps"]


def _index(pred) -> int:
    return next(i for i, s in enumerate(_steps()) if pred(s))


def test_the_wait_step_exists_names_the_marker_and_comes_first():
    steps = _steps()
    i = _index(lambda s: s.get("name") == STEP_NAME)
    assert "WINDOW_OPEN" in steps[i]["run"] and ".zoe/night-window" in steps[i]["run"]
    assert i == 0, "nothing may run (not even the memory gate) before the night-window wait"


def test_it_precedes_every_pull_reset_and_restart_step():
    steps = _steps()
    wait = _index(lambda s: s.get("name") == STEP_NAME)
    mutating = [i for i, s in enumerate(steps)
                if re.search(r"git (fetch|reset|pull)|systemctl[^\n]*(restart|start)|docker compose|alembic", s.get("run", ""))]
    assert mutating, "precondition: deploy.yml still has steps that pull / restart"
    assert all(wait < i for i in mutating), (wait, mutating)
    pull = _index(lambda s: s.get("name") == "Pull latest main")
    restart = _index(lambda s: s.get("name") == "Restart zoe-data (user service)")
    assert wait < pull < restart


def test_its_timeout_covers_the_window_cap_and_the_loop_bound():
    step = next(s for s in _steps() if s.get("name") == STEP_NAME)
    # the unit runs 02:00 to 05:50 (TimeoutStartSec 245 min); the loop waits 250 min; the step must not be killed first
    assert step["timeout-minutes"] >= 250
    # the JOB has no timeout of its own that could undercut it (default 360 min)
    assert _job().get("timeout-minutes", 360) >= step["timeout-minutes"] + 60


@pytest.fixture
def world(tmp_path: Path):
    home = tmp_path / "home"
    (home / ".zoe" / "night-window").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "sleep.log"
    # `sleep` shim: record the argument, never wait; if CLOSE_AFTER is set, the 'window' ends
    # (the marker is removed) after that many sleeps.
    shim = bindir / "sleep"
    shim.write_text(
        "#!/bin/sh\n"
        f'echo "$1" >> {log}\n'
        f"n=$(wc -l < {log})\n"
        '[ -n "$CLOSE_AFTER" ] && [ "$n" -ge "$CLOSE_AFTER" ] && { rm -f "$HOME/.zoe/night-window/WINDOW_OPEN"; echo inactive > "$HOME/unit-state"; }\n'
        "exit 0\n")
    shim.chmod(0o755)
    unit = home / "unit-state"
    unit.write_text("inactive\n")                      # what `systemctl --user is-active zoe-night-window.service` prints
    _write_systemctl(bindir, None)
    return {"home": home, "bin": bindir, "log": log, "marker": home / ".zoe" / "night-window" / "WINDOW_OPEN", "unit": unit}


def _write_systemctl(bindir: Path, call_log: Path | None) -> None:
    """A systemctl shim: `is-active` answers from $HOME/unit-state (a missing file = an unreadable state: no output, rc 1);
    anything else is recorded and succeeds (`show` prints 0)."""
    rec = f'echo "$@" >> {call_log}\n' if call_log else ""
    shim = bindir / "systemctl"
    shim.write_text(f'#!/bin/sh\n{rec}'
                    '[ "$2" = is-active ] && { cat "$HOME/unit-state" 2>/dev/null; exit $?; }\n'
                    '[ "$2" = show ] && echo 0\nexit 0\n')
    shim.chmod(0o755)


def _run(world, **env_extra) -> subprocess.CompletedProcess:
    script = next(s for s in _steps() if s.get("name") == STEP_NAME)["run"]
    base = {k: v for k, v in os.environ.items() if k != "CLOSE_AFTER"}
    env = {**base, "HOME": str(world["home"]), "PATH": f"{world['bin']}:{os.environ['PATH']}", **env_extra}
    world["log"].write_text("")
    return subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, env=env)


def _sleeps(world) -> list[str]:
    return [ln for ln in world["log"].read_text().splitlines() if ln]


def test_no_window_open_deploys_immediately_without_sleeping(world):
    r = _run(world)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _sleeps(world) == [] and "No night window open" in r.stdout


def test_an_open_window_is_waited_out_polling_every_30s_and_logging_why(world):
    world["marker"].write_text('{"pid": 1, "run_id": "20261011-020000", "mode": "night"}')
    r = _run(world, CLOSE_AFTER="3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _sleeps(world) == ["30", "30", "30"]
    assert "Night window is OPEN" in r.stdout and "20261011-020000" in r.stdout and "deploying" in r.stdout.splitlines()[-1]
    assert "(3/500)" in r.stdout                                  # 250 min / 30 s


def test_a_window_that_never_closes_fails_loudly_after_250_minutes_having_touched_nothing(world):
    world["marker"].write_text('{"pid": 1, "run_id": "stuck"}')
    r = _run(world)
    assert r.returncode == 1
    assert len(_sleeps(world)) == 500 and set(_sleeps(world)) == {"30"}          # 500 x 30 s = 250 min
    assert "::error::night window still open after 250 min: nothing deployed" in r.stdout
    assert "--restore-only" in r.stdout


def test_a_window_that_closes_on_the_last_poll_still_deploys(world):
    world["marker"].write_text("{}")
    r = _run(world, CLOSE_AFTER="500")
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(_sleeps(world)) == 500 and "nothing deployed" not in r.stdout


# --- the re-check right before the zoe-data restart (review on #1992) --------------------
# The first step only sees the marker when the job STARTS. A window that opens during the
# memory gate / pip / alembic / docker steps would otherwise be restarted beside.
def _run_restart(world, tmp_path: Path, **env_extra) -> tuple[subprocess.CompletedProcess, bool]:
    script = next(s for s in _steps() if s.get("name") == "Restart zoe-data (user service)")["run"]
    live = tmp_path / "live"
    live.mkdir(exist_ok=True)
    log = tmp_path / "systemctl.log"
    log.write_text("")
    _write_systemctl(world["bin"], log)
    base = {k: v for k, v in os.environ.items() if k not in ("CLOSE_AFTER", "DEPLOY_BASE_SHA")}
    env = {**base, "HOME": str(world["home"]), "PATH": f"{world['bin']}:{os.environ['PATH']}", "ZOE_CHECKOUT": str(live), **env_extra}
    world["log"].write_text("")
    r = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, env=env)
    return r, "restart zoe-data.service" in log.read_text()


def test_restart_proceeds_when_no_window_is_open(world, tmp_path):
    r, restarted = _run_restart(world, tmp_path)
    assert r.returncode == 0 and restarted and _sleeps(world) == [], r.stdout + r.stderr


def test_a_window_that_opened_mid_deploy_holds_the_restart_until_it_closes(world, tmp_path):
    world["marker"].write_text('{"run_id": "opened-mid-deploy"}')
    r, restarted = _run_restart(world, tmp_path, CLOSE_AFTER="2")
    assert r.returncode == 0 and restarted, r.stdout + r.stderr
    assert _sleeps(world) == ["30", "30"] and "Night window opened or its unit is running during this deploy" in r.stdout


def test_a_window_that_stays_open_never_gets_a_restart_beside_the_12b(world, tmp_path):
    world["marker"].write_text("{}")
    r, restarted = _run_restart(world, tmp_path)
    assert r.returncode == 1 and not restarted
    assert len(_sleeps(world)) == 500 and "zoe-data was NOT restarted" in r.stdout


def test_the_recheck_sits_immediately_before_the_restart_command():
    run = next(s for s in _steps() if s.get("name") == "Restart zoe-data (user service)")["run"]
    assert run.index("WINDOW_OPEN") < run.index("systemctl --user restart zoe-data.service")


# --- the night UNIT, not only the marker (2026-12-01: awake stages run inside the unit after the restore) ------------
# Negative controls run while writing these (each failed, then the code was restored): the is-active poll removed from
# the first step (the unit-active tests fail); removed from the re-check (the restart tests fail); the unreadable state
# treated as idle (the unreadable-state tests fail).

def test_an_active_unit_without_the_marker_is_waited_out_then_deploys(world):
    world["unit"].write_text("active\n")                    # an awake stage: the marker is long gone
    r = _run(world, CLOSE_AFTER="4")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _sleeps(world) == ["30"] * 4 and "unit is running" in r.stdout


def test_an_active_unit_that_never_ends_fails_loudly_touching_nothing(world):
    world["unit"].write_text("active\n")
    r = _run(world)
    assert r.returncode == 1 and len(_sleeps(world)) == 500
    assert "zoe-night-window.service is still active" in r.stdout and "nothing deployed" in r.stdout


@pytest.mark.parametrize("state", ["activating\n", "deactivating\n", "reloading\n", "weird\n", "\n"])
def test_any_state_but_inactive_or_failed_counts_as_running(world, state):
    world["unit"].write_text(state)
    r = _run(world, CLOSE_AFTER="1")
    assert r.returncode == 0 and _sleeps(world) == ["30"], r.stdout + r.stderr
    assert "unit is running" in r.stdout


def test_an_unreadable_unit_state_is_treated_as_running_never_as_idle(world):
    world["unit"].unlink()                                    # systemctl prints nothing and fails
    r = _run(world)
    assert r.returncode == 1 and len(_sleeps(world)) == 500, "fail safe: wait, then fail loudly - never deploy blind"


def test_a_failed_unit_is_not_running(world):
    world["unit"].write_text("failed\n")
    r = _run(world)
    assert r.returncode == 0 and _sleeps(world) == []


def test_the_restart_recheck_also_waits_for_an_active_unit(world, tmp_path):
    world["unit"].write_text("active\n")
    r, restarted = _run_restart(world, tmp_path, CLOSE_AFTER="3")
    assert r.returncode == 0 and restarted and _sleeps(world) == ["30"] * 3, r.stdout + r.stderr


def test_the_restart_recheck_never_restarts_beside_an_active_or_unreadable_unit(world, tmp_path):
    world["unit"].write_text("active\n")
    r, restarted = _run_restart(world, tmp_path)
    assert r.returncode == 1 and not restarted and len(_sleeps(world)) == 500
    world["unit"].unlink()
    r, restarted = _run_restart(world, tmp_path)
    assert r.returncode == 1 and not restarted


# --- every bounded wait is outlasted by its step timeout (2026-12-01 review) ---------------------------------------
# Control run while writing: the restart step's timeout shrunk to 200 -> the test fails; restored.

def _loop_minutes(run: str) -> list[float]:
    return [int(n) * 30 / 60 for n in re.findall(r"seq 1 (\d+)\)", run)] + [float(n) for n in re.findall(r"MAX_MIN=(\d+)", run)]


@pytest.mark.parametrize("name", [STEP_NAME, "Restart zoe-data (user service)"])
def test_a_step_that_waits_on_the_night_unit_has_a_timeout_that_outlasts_its_loop(name):
    step = next(s for s in _steps() if s.get("name") == name)
    waits = _loop_minutes(step["run"])
    assert waits and max(waits) >= 250, "the loop is the 250-minute unit wait"
    assert step.get("timeout-minutes") is not None, "an explicit step timeout, never the job default"
    assert step["timeout-minutes"] >= max(waits) + 5, "the runner must not kill the step before its own fail-loud path"


def test_the_household_wait_step_timeout_outlasts_the_sum_of_its_scripts_waits():
    step = next(s for s in _steps() if s.get("name", "").startswith("Wait for a quiet household"))
    text = (REPO / "scripts" / "maintenance" / "wait_household_quiet.sh").read_text()
    defaults = [int(m) for m in re.findall(r'num \d+ "\$\{ZOE_DEPLOY_(?:QUIET_MAX_WAIT_MIN|NIGHT_WAIT_MAX_MIN|PROBE_WAIT_MAX_MIN):-(\d+)\}"', text)]
    assert len(defaults) == 3
    assert step["timeout-minutes"] >= sum(defaults) + 10


# --- the household wait outlasts the WHOLE night flow (2026-12-03 review, #2778) -----------------------------------
# Control run while writing: the env line removed (the script's 90-minute default applies) -> this test fails; restored.

def test_the_household_wait_step_passes_the_whole_flow_as_its_night_bound_and_leaves_the_script_default_alone():
    step = next(s for s in _steps() if s.get("name", "").startswith("Wait for a quiet household"))
    night = int(step["env"]["ZOE_DEPLOY_NIGHT_WAIT_MAX_MIN"])
    assert night >= 250, "the flow runs 02:00 to 05:50"
    text = (REPO / "scripts" / "maintenance" / "wait_household_quiet.sh").read_text()
    assert 'num 90 "${ZOE_DEPLOY_NIGHT_WAIT_MAX_MIN:-90}"' in text, "the script's own default stays 90: a doc helper once changed it and was reverted"
    others = [int(m) for m in re.findall(r'num \d+ "\$\{ZOE_DEPLOY_(?:QUIET_MAX_WAIT_MIN|PROBE_WAIT_MAX_MIN):-(\d+)\}"', text)]
    assert step["timeout-minutes"] >= night + sum(others), "the runner must not kill the step before the script's own fail-loud path"


# --- ONE lock across "is the night idle?" and the restart (review on #2778) -------------------------------------------
# Without it the night timer could fire in the instant between the deploy's check and its restart. The deploy holds the lock for
# the check + the restart; the night launcher takes it for an instant before it does anything. Negative controls run 2026-12-07,
# each red here and then restored: the launcher's flock replaced by `true` (the launcher test: the driver started while the lock was
# held); the deploy's `flock -w 60 8` replaced by `true` (the deploy test: the restart happened while the lock was held).
import sys  # noqa: E402
import time  # noqa: E402

NIGHT_SH = REPO / "scripts" / "night" / "night_window.sh"
LOCK_REL = ".zoe/night-window/start.lock"


def _hold(lock: Path, seconds: float, released: Path) -> subprocess.Popen:
    """Another process holding the lock for `seconds`, writing the time it let go."""
    code = ("import fcntl,sys,time\nf=open(sys.argv[1],'w'); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[3],'w').write('held')\n"
            "time.sleep(float(sys.argv[2])); open(sys.argv[3],'w').write(repr(time.time())); fcntl.flock(f, fcntl.LOCK_UN)\n")
    p = subprocess.Popen([sys.executable, "-c", code, str(lock), str(seconds), str(released)])
    for _ in range(200):
        if released.exists():
            return p
        time.sleep(0.02)
    p.kill()
    raise AssertionError("the lock holder never started")


def test_the_deploy_and_the_night_launcher_name_the_same_lock_file():
    run = next(s for s in _steps() if s.get("name") == "Restart zoe-data (user service)")["run"]
    assert f'NIGHT_START_LOCK="$HOME/{LOCK_REL}"' in run
    sh = NIGHT_SH.read_text()
    assert 'NIGHT=${NIGHT_DIR:-$HOME/.zoe/night-window}' in sh and 'START_LOCK="$NIGHT/start.lock"' in sh
    # in the deploy the look at the night and the restart both sit between taking the lock and letting it go
    take, look, restart, free = (run.index(x) for x in ("flock -w 60 8", "! night_unit_running; then", "systemctl --user restart zoe-data.service", "flock -u 8"))
    assert take < look < restart < free


def test_the_deploy_restart_waits_for_a_held_start_lock(world, tmp_path):
    lock = world["home"] / LOCK_REL
    released = tmp_path / "released"
    holder = _hold(lock, 1.5, released)
    r, restarted = _run_restart(world, tmp_path)
    done = time.time()
    holder.wait(timeout=10)
    assert r.returncode == 0 and restarted, r.stdout + r.stderr
    assert done >= float(released.read_text()), "zoe-data was restarted while someone else held the start lock"


def _launch(tmp_path: Path, *args: str, wait_s: str = "30") -> tuple[subprocess.CompletedProcess, Path]:
    night = tmp_path / "night"
    stamp = tmp_path / "driver-started"
    py = tmp_path / "fake-python"
    py.write_text(f'#!/bin/bash\ndate +%s.%N > "{stamp}"\nprintf "%s\\n" "$@" > "{stamp}.args"\nexit 0\n')
    py.chmod(0o755)
    env = {**os.environ, "NIGHT_DIR": str(night), "NIGHT_PY": str(py), "NIGHT_START_LOCK_WAIT_S": wait_s}
    return subprocess.run(["bash", str(NIGHT_SH), *args], capture_output=True, text=True, env=env, timeout=60), stamp


@pytest.mark.parametrize("args", [("--presleep",), ("--after-stages", "offbox_backup")])
def test_a_night_that_starts_during_the_deploys_restart_waits_for_it(tmp_path, args):
    (tmp_path / "night").mkdir()
    released = tmp_path / "released"
    holder = _hold(tmp_path / "night" / "start.lock", 1.5, released)
    r, stamp = _launch(tmp_path, *args)
    holder.wait(timeout=10)
    assert r.returncode == 0, r.stderr
    assert float(stamp.read_text()) >= float(released.read_text()), "the night driver started while the deploy still held the start lock"


@pytest.mark.parametrize("flag", ["--restore-only", "--summary", "--stop-own-stages", "--dry-run"])
def test_the_restore_the_summary_and_the_stop_net_never_wait_on_the_start_lock(tmp_path, flag):
    (tmp_path / "night").mkdir()
    released = tmp_path / "released"
    holder = _hold(tmp_path / "night" / "start.lock", 3.0, released)
    r, stamp = _launch(tmp_path, flag)
    assert r.returncode == 0 and released.read_text() == "held", "it ran while the lock was still held: it did not wait"
    assert stamp.exists()
    holder.kill()
    holder.wait(timeout=10)


@pytest.mark.parametrize("args", [("--presleep",), ("--after-stages", "offbox_backup")])
def test_a_start_lock_that_never_frees_refuses_the_night_and_only_writes_the_refusal_down(tmp_path, args):
    """Fail closed: night work never starts while a deploy holds the lock. The driver is called ONLY with --refuse-start (it starts nothing and writes the refused
    report the retry slots read - tests/unit/test_night_window.py); it is never called the ordinary way. Control: with the lock free the driver gets no --refuse-start."""
    (tmp_path / "night").mkdir()
    released = tmp_path / "released"
    holder = _hold(tmp_path / "night" / "start.lock", 6.0, released)
    r, stamp = _launch(tmp_path, *args, wait_s="1")
    assert released.read_text() == "held"
    assert r.returncode == 75 and "REFUSED" in r.stderr and "nothing was started" in r.stderr
    got = Path(str(stamp) + ".args").read_text().splitlines()
    assert got[-2] == "--refuse-start" and "start lock" in got[-1] and got[1:len(args) + 1] == list(args), got
    holder.kill()
    holder.wait(timeout=10)
    r, stamp = _launch(tmp_path, *args, wait_s="5")                       # control: the lock is free now
    assert r.returncode == 0 and "--refuse-start" not in Path(str(stamp) + ".args").read_text()


def test_a_refused_start_hands_back_the_drivers_own_refusal_code(tmp_path):
    """The night's refusal is the driver's exit (2 = refused, with its report); only a driver that says 0 is turned into 75 so a refusal never reads as success."""
    (tmp_path / "night").mkdir()
    released = tmp_path / "released"
    holder = _hold(tmp_path / "night" / "start.lock", 6.0, released)
    py = tmp_path / "py2"
    py.write_text("#!/bin/bash\nexit 2\n")
    py.chmod(0o755)
    env = {**os.environ, "NIGHT_DIR": str(tmp_path / "night"), "NIGHT_PY": str(py), "NIGHT_START_LOCK_WAIT_S": "1"}
    r = subprocess.run(["bash", str(NIGHT_SH), "--after-stages", "offbox_backup"], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 2
    holder.kill()
    holder.wait(timeout=10)


def test_the_start_lock_wait_is_long_enough_for_a_restart_and_shorter_than_the_first_retry_slot():
    sh = NIGHT_SH.read_text()
    assert sh.count("${NIGHT_START_LOCK_WAIT_S:-900}") == 2          # the wait and the line that reports it
    assert 180 < 900 < 65 * 60                                       # longer than a zoe-data restart, well inside the hour before the 03:05 retry slot
