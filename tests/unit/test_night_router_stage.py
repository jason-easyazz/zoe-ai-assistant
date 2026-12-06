"""The router self-train as a STAGE of the night window (owner 2026-12-01: one flow, no separate window).

Where it sits: after the last 12B job, with the 12B unloaded and memory compacted, INSIDE the sleep and BEFORE the restore (`--post-jobs router_train` ->
`router_selftrain.py --night-train`); the ratchet half (`--finish-pending`) runs after the restore. Uses the Host-seam doubles of test_night_window.py; the real
window logic runs, nothing real is touched, no clock is read.
"""
from __future__ import annotations

import importlib.util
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
sys.path.insert(0, str(REPO / "scripts" / "maintenance"))

import night_window as nw  # noqa: E402
from test_night_window import FakeHost, _private_locks, at, make, wake_order  # noqa: E402,F401 - the window's own doubles and autouse lock fixture

_spec = importlib.util.spec_from_file_location("router_selftrain_for_stage_test", REPO / "scripts" / "maintenance" / "router_selftrain.py")
rs = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rs
_spec.loader.exec_module(rs)

POST = ["--post-jobs", "router_train"]
STAGE = "router_selftrain.py"


def stage_kw(tmp_path, pending=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / STAGE
    script.write_text("# stand-in")
    p = tmp_path / "pending.json"
    if pending:
        p.write_text("{}")
    return {"selftrain_script": script, "selftrain_pending": p}


def run_night(tmp_path, *, pending=False, job_s=300.0, **kw):
    """A night starting 02:00 (the window proper opens a little later); the 12B jobs are quick unless job_s says otherwise."""
    w, host, cfg = make(tmp_path, argv=POST + ["--after-stages", "router_finish"], cfg_kw=stage_kw(tmp_path, pending), start=at(2, 0), job_s=job_s, **kw)
    seen: dict = {}
    orig = host.run_watched

    def spy(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if argv[0] != "curl" and STAGE in " ".join(argv):
            seen.setdefault(" ".join(a for a in argv[2:] if a.startswith("--") and a != "--budget-s"), {"llm_up": host.llm_up, "cmds_before": len(host.cmds), "t": host.t})
        return orig(argv, timeout, env, tick, log_path, interval)

    host.run_watched = spy
    return w, host, cfg, seen


def stage_runs(host):
    return [j for j in host.jobs_run if j["name"] == STAGE]


def test_the_stage_runs_after_the_last_12b_job_inside_the_sleep_and_before_the_restore(tmp_path):
    w, host, _, seen = run_night(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    names = [j["name"] for j in host.jobs_run]
    assert names.index(STAGE) > names.index("zoe-nightly-dreaming.py")                       # AFTER the last 12B job
    job_at = host.idx("--night-train")                                                       # the stage itself
    assert host.idx("--user stop", 0) < job_at < host.idx(f"--user start {nw.BRAIN}")        # asleep first, the restore only after
    assert seen["--night-train"]["llm_up"] is False                                          # the 12B was unloaded BEFORE the trainer started
    assert host.idx("compact_memory", host.idx("zoe-nightly-dreaming.py")) < job_at          # ... and memory compacted
    rec = next(j for j in w.jobs if j["name"] == "router_train")
    assert rec["backend"] == "post" and rec["status"] == "ok" and rec["best_effort"]
    assert wake_order(host) == list(nw.RESTORE_ORDER)                                        # the window's own restore, in its own order


def test_the_window_stops_and_starts_no_service_around_the_stage(tmp_path):
    """What the WINDOW does around the stage (the stage here is a stand-in, so this says nothing about the stage's own commands - the next test runs the real one): from the
    12B's unload (the stage path's first act) through the stage and up to the restore's explicit speech stop, the window stops, starts or restarts none of speech, router,
    zoe-data or the brain."""
    w, host, _, seen = run_night(tmp_path)
    assert w.run() == nw.EXIT_OK
    cmds = host.joined()
    first = max(i for i, c in enumerate(cmds[:seen["--night-train"]["cmds_before"]]) if "--user stop zoe-night-12b" in c)       # the unload that opens the stage path
    stage_at = seen["--night-train"]["cmds_before"]
    last = host.idx("--user stop kokoro-tts", stage_at)      # the RESTORE's own first act (its explicit speech stop) ends the stage path; the brain start follows it
    assert last < host.idx(f"--user start {nw.BRAIN}", stage_at)
    assert first < seen["--night-train"]["cmds_before"] < last
    between = cmds[first:last]
    units = (nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA)
    assert not [c for c in between if any(f"--user {verb} {u}" in c for verb in ("stop", "start", "restart") for u in units)], between
    assert not [c for c in between if "--user disable" in c or "--user mask" in c], between


def test_the_real_stage_issues_no_stop_start_or_restart_of_any_unit_and_control(tmp_path, monkeypatch):
    """The test above runs the WINDOW around a stand-in script, so it proves what the window does. This one runs the REAL stage body, ``router_selftrain.night_train``.

    EXACTLY what it proves: the stage's OWN code - its guards, its ordering, its bookkeeping, everything between the replaced calls - issues no systemd change and no
    sudo / kill / docker. What it does NOT prove: anything inside the five calls replaced here (``run_trainer``, ``export_gguf``, ``run_eval``, ``check_candidate``,
    ``build_training_set``), which in a real night spawn the trainer, the exporter and a scratch sidecar. Those replacements are made to FAIL the test if they are handed
    a systemctl command or asked to touch a household unit, and the last block checks from the source that none of the real five calls ``systemctl`` at all."""
    import subprocess
    from types import SimpleNamespace
    REPLACED = ("run_trainer", "export_gguf", "run_eval", "check_candidate", "build_training_set")
    real = {name: getattr(rs, name) for name in REPLACED}                    # the REAL functions, taken BEFORE anything is replaced: the source check at the end reads these
    spawned: list = []

    def fake_run(argv, *a, **k):
        spawned.append([str(x) for x in argv])
        return subprocess.CompletedProcess(argv, 3 if "is-active" in argv else 0, "", "")       # is-active: 3 = not running (the window stopped everything)

    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "on")
    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    monkeypatch.setattr(rs.subprocess, "Popen", lambda *a, **k: pytest.fail("the stage must not launch a process outside the watched seam"))
    for name, value in (("PENDING", tmp_path / "pending.json"), ("SELFTRAIN_DIR", tmp_path / "st"), ("RUNS_DIR", tmp_path / "runs")):
        monkeypatch.setattr(rs, name, value)
    served = tmp_path / "served.gguf"
    served.write_bytes(b"GGUF-incumbent")
    monkeypatch.setattr(rs, "SERVED_GGUF", served)
    monkeypatch.setattr(rs, "take_run_lock", lambda *a, **k: -1)
    monkeypatch.setattr(rs, "mem_available_mb", lambda: 9000)
    monkeypatch.setattr(rs, "free_disk_mb", lambda p: 99999)
    monkeypatch.setattr(rs, "cuda_visible", lambda *a, **k: (True, "CUDA visible"))
    monkeypatch.setattr(rs, "check_candidate", lambda args: (tmp_path / "candidate_X.jsonl", [{"text": "a"}, {"text": "b"}], {}))
    monkeypatch.setattr(rs, "require_warm_start", lambda will_train=True: None)
    monkeypatch.setattr(rs, "build_training_set", lambda c, s: tmp_path / "merged.jsonl")
    ran: list = []

    def no_unit_change(what, argv=()):
        words = [str(x) for x in argv]
        assert "systemctl" not in " ".join(words) and not {rs.BRAIN_UNIT, rs.SIDECAR_UNIT} & set(words), f"{what} was handed a service command: {words}"

    def fake_trainer(cmd, timeout_s=None):
        no_unit_change("the trainer", cmd)
        ran.append("train")
        (Path(cmd[cmd.index("--out") + 1]) / "merged").mkdir(parents=True, exist_ok=True)
        return 31.0
    monkeypatch.setattr(rs, "run_trainer", fake_trainer)
    monkeypatch.setattr(rs, "export_gguf", lambda ck, stamp, journal, out=None: ran.append("export") or (tmp_path / "cand.gguf"))
    scores = iter([rs.EvalScore(86.0, 0.0, 400.0, 81, "inc"), rs.EvalScore(90.0, 0.0, 420.0, 81, "cand")])
    monkeypatch.setattr(rs, "run_eval", lambda gguf, port, out, launch, label, corpus=None: ran.append("eval") or next(scores))

    assert rs.night_train(SimpleNamespace(budget_s=3000.0, candidate=None)) == 0
    assert ran == ["train", "export", "eval", "eval"] and rs.PENDING.exists(), "the stage really ran, end to end"
    changing = ("stop", "start", "restart", "kill", "disable", "enable", "mask", "reload", "set-environment", "unset-environment", "daemon-reload", "isolate")
    systemd_calls = [c for c in spawned if c and os.path.basename(c[0]) == "systemctl"]
    assert systemd_calls, "precondition: the stage asked systemd whether the household services are down"
    assert not [c for c in systemd_calls if any(v in c for v in changing)], systemd_calls
    assert not [c for c in spawned if os.path.basename(c[0]) in ("sudo", "pkill", "killall", "docker")], spawned
    # the five replaced calls, read from the source: none of the real ones calls systemctl (or the module's systemctl helper) - so what they were replaced with hides no stop
    import inspect
    for name, fn in real.items():
        assert getattr(rs, name) is not fn, f"precondition: {name} is replaced in this test"
        assert inspect.getsourcefile(fn).endswith("router_selftrain.py") and fn.__name__ == name, f"{name}: not the module's own function"
        src = inspect.getsource(fn)
        assert len(src.splitlines()) > 3 and "systemctl" not in src, f"{name} touches systemd: the claim above no longer holds"
    assert "systemctl" in inspect.getsource(rs.restart_and_verify_sidecar), "control: the same source check DOES see a function that calls systemctl"
    # control: the same watch SEES a stop when one is issued (the module's own helper, the way any code path in it would stop a unit)
    spawned.clear()
    rs.systemctl("stop", rs.BRAIN_UNIT, check=False)
    assert [c for c in spawned if os.path.basename(c[0]) == "systemctl" and "stop" in c]


def test_the_stage_is_budgeted_by_what_is_left_before_the_restore_reserve(tmp_path):
    w, host, cfg, _ = run_night(tmp_path)
    assert w.run() == nw.EXIT_OK
    j = stage_runs(host)[0]
    budget = float(j["argv"][j["argv"].index("--budget-s") + 1])
    assert "--night-train" in j["argv"] and j["timeout"] <= 3300.0
    assert j["timeout"] >= nw.ROUTER_TRAIN_MIN_S                                             # it only started because the minimum was there
    assert budget == pytest.approx(max(30.0, j["timeout"] - nw.BUDGET_MARGIN_S), abs=1.0)
    # what is handed over still leaves the restore reserve and the report margin before the cap
    assert j["t"] + j["timeout"] <= w.t0_epoch + (w.cap_min - cfg.reserve_min) * 60.0 + 1


def test_too_little_time_skips_the_stage_with_a_clear_line_and_never_unloads_early(tmp_path):
    w, host, _, _ = run_night(tmp_path, job_s=1500.0)                                        # two 25-minute jobs: ~28 min are left, the stage needs 49
    assert w.run() == nw.EXIT_OK, w.outcome
    assert stage_runs(host) == []
    rec = next(j for j in w.jobs if j["name"] == "router_train")
    assert rec["status"] == "skipped" and "min left" in rec["notes"][0] and "needs 49" in rec["notes"][0]
    assert any("router_train: skipped - only" in e["msg"] for e in w.rec["events"])
    assert not any("unloading the 12B and compacting for router_train" in e["msg"] for e in w.rec["events"])


_ENV_READERS = {"get", "getenv", "env_bool", "env_str", "env_int", "env_float"}


def raw_flag_reads(src: str, flag: str = "ZOE_ROUTER_SELFTRAIN") -> "list[int]":
    """Line numbers where ``src`` READS ``flag`` from the environment: a call of get / getenv / env_bool / env_str / env_int / env_float with the flag name as an argument,
    or a subscript ``...[flag]``. AST, not a substring: the name in a docstring, comment or help text is not a read."""
    import ast
    hits = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call):
            fn = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id if isinstance(node.func, ast.Name) else ""
            if fn in _ENV_READERS and any(isinstance(a, ast.Constant) and a.value == flag for a in [*node.args, *(k.value for k in node.keywords)]):
                hits.append(node.lineno)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == flag:
            hits.append(node.lineno)
    return hits


def test_the_window_does_not_read_the_flag_the_unit_passes_it_as_an_argument():
    """The whole claim (2026-12-06): night_window.py never reads ZOE_ROUTER_SELFTRAIN from its environment - no os.environ / getenv / env_bool / env_str read of it, found
    by an AST scan - and the ONLY way the value enters is the --router-selftrain argument (the unit expands it from its EnvironmentFile), parsed by parse_router_selftrain into
    cfg.router_selftrain, which router_armed returns. Control run while writing: a raw os.environ.get read added to night_window.py -> the scan finds it."""
    import ast
    src = (REPO / "scripts" / "night" / "night_window.py").read_text()
    assert raw_flag_reads(src) == [], raw_flag_reads(src)
    assert "import router_selftrain_flag" not in src and src.count("typed_env") == 1        # main's own repass_flag import, nothing more
    tree = ast.parse(src)
    sets = [n for n in ast.walk(tree) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Attribute) and t.attr == "router_selftrain" for t in n.targets)]
    assert len(sets) == 1 and ast.unparse(sets[0].value) == "parse_router_selftrain(args.router_selftrain)", [ast.unparse(n) for n in sets]
    arm = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "router_armed")
    assert "self.cfg.router_selftrain" in ast.unparse(arm)
    # in-file negative control: the scanner does see a raw read
    assert len(raw_flag_reads(src + "\nimport os\n_x = os.environ.get('ZOE_ROUTER_SELFTRAIN')\n_y = os.environ['ZOE_ROUTER_SELFTRAIN']\n")) == 2


def test_without_post_jobs_nothing_changes(tmp_path):
    w, host, _ = make(tmp_path, cfg_kw=stage_kw(tmp_path), start=at(2, 0), job_s=300.0)
    assert w.run() == nw.EXIT_OK
    assert stage_runs(host) == [] and not any(j["name"] == "router_train" for j in w.jobs)


def test_a_failed_stage_never_prevents_the_restore(tmp_path):
    w, host, _, _ = run_night(tmp_path, job_rc={STAGE: 1})
    rc = w.run()
    assert rc == nw.EXIT_JOBS_FAILED and rc != nw.EXIT_RESTORE_FAILED                        # visible, but the box is back
    assert wake_order(host) == list(nw.RESTORE_ORDER)


def test_a_stage_that_has_nothing_to_do_is_degraded_not_a_red_night(tmp_path):
    w, host, _, _ = run_night(tmp_path, job_rc={STAGE: 3})
    assert w.run() == nw.EXIT_OK, w.outcome
    assert next(j for j in w.jobs if j["name"] == "router_train")["status"] == "degraded"
    assert wake_order(host) == list(nw.RESTORE_ORDER)


def test_a_stage_that_is_killed_or_raises_still_restores_in_order(tmp_path):
    w, host, _, _ = run_night(tmp_path)
    orig = host.run_watched

    def boom(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if STAGE in " ".join(argv):
            raise nw.Aborted("signal 15")
        return orig(argv, timeout, env, tick, log_path, interval)

    host.run_watched = boom
    rc = w.run()
    assert rc != nw.EXIT_RESTORE_FAILED
    assert wake_order(host) == list(nw.RESTORE_ORDER)
    assert any("post-jobs: FAILED" in e["msg"] for e in w.rec["events"])


def test_the_ratchet_half_runs_after_the_restore_and_only_with_a_candidate_pending(tmp_path):
    w, host, _, _ = run_night(tmp_path, pending=True)
    assert w.run() == nw.EXIT_OK, w.outcome
    runs = stage_runs(host)
    assert ["--night-train" in j["argv"] for j in runs] == [True, False] and "--finish-pending" in runs[1]["argv"]
    finish_at = [i for i, c in enumerate(host.joined()) if STAGE in c and "--finish-pending" in c][0]
    assert finish_at > host.idx(f"--user start {nw.ZOE_DATA}")                               # brain, speech, router sidecar and zoe-data are all back first
    rec = next(j for j in w.jobs if j["name"] == "router_finish")
    assert rec["backend"] == "after" and rec["status"] == "ok"
    w2, host2, _, _ = run_night(tmp_path / "b", pending=False)
    assert w2.run() == nw.EXIT_OK
    assert not any("--finish-pending" in " ".join(j["argv"]) for j in host2.jobs_run)        # nothing pending: nothing to finish


def test_the_dry_run_names_the_post_job(tmp_path):
    w, host, cfg = make(tmp_path, argv=POST + ["--after-stages", "router_finish", "--dry-run"], cfg_kw=stage_kw(tmp_path), start=at(2, 0))
    lines: list = []
    w.log = lines.append
    w.dry_plan()
    assert any("post-job router_train" in ln and "INSIDE the sleep" in ln and "BEFORE the restore" in ln for ln in lines)
    assert any("after-restore stage 7 router_finish" in ln and "needs brain" in ln for ln in lines)


def test_an_unknown_post_job_is_refused_at_configuration(tmp_path):
    with pytest.raises(nw.Refused):
        make(tmp_path, argv=["--post-jobs", "nonsense"])


# ── the numbers that must agree ─────────────────────────────────────────────────────────────────────────────────

def test_the_windows_minimum_equals_the_scripts_own_arithmetic():
    """49 min = the 33 min the trainer needs + the 15 min kept for export and scoring + the 60 s budget margin: the window must not start a stage the script would refuse."""
    assert nw.ROUTER_TRAIN_MIN_S == rs.NIGHT_MIN_TRAIN_S + rs.NIGHT_AFTER_TRAIN_RESERVE_S + nw.BUDGET_MARGIN_S
    assert nw.NightCfg().selftrain_pending == rs.PENDING


def test_the_default_cap_is_what_a_02_00_start_leaves_before_end_by():
    cfg = nw.NightCfg()
    start, presleep = 2 * 60, 20                    # the timer, and the pre-sleep phase (backup ~10 + export ~5 + margin)
    assert cfg.cap_min == 95.0 and cfg.end_by == 3 * 60 + 55
    assert cfg.end_by - (start + presleep) >= cfg.cap_min
    assert cfg.end_by <= cfg.blackouts[0][0] - 10   # voice is back at least 10 min before the 04:10 blackout


def test_the_unit_carries_the_post_job_and_the_script_accepts_it():
    body = "\n".join(ln for ln in (REPO / "scripts/night/systemd/zoe-night-window.service").read_text().splitlines() if not ln.lstrip().startswith("#"))
    line = next(ln for ln in body.splitlines() if ln.startswith("ExecStart="))
    assert "--post-jobs router_train" in line
    parsed = nw.build_parser().parse_args(line.split("night_window.sh", 1)[1].split())
    assert nw.configure(parsed).post_jobs == ("router_train",)


def test_the_router_stage_adds_no_timer_and_no_second_window():
    timers = sorted(p.name for p in (REPO / "scripts/night/systemd").glob("*.timer"))
    assert "zoe-night-window.timer" in timers and not [t for t in timers if "router" in t]
    assert not list((REPO / "scripts/setup/systemd").glob("zoe-router-selftrain*"))
    assert re.findall(r"^OnCalendar=(.*)$", (REPO / "scripts/night/systemd/zoe-night-window.timer").read_text(), re.M) == ["*-*-* 02:00:00", "*-*-* 03:05:00", "*-*-* 03:15:00"]


# ── the restore after the router stage: compaction, the brain's retry, health, then speech - literal orders ──────────

class BrainSecondTryHost(FakeHost):
    """The brain answers /health only after a RESTART (its first start after the GPU stage fails, as a fragmented NvMap does)."""
    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if argv[:3] == ["systemctl", "--user", "start"] and argv[-1] == nw.BRAIN:
            self.unhealthy.add(nw.BRAIN)
        if argv[:3] == ["systemctl", "--user", "restart"] and argv[-1] == nw.BRAIN:
            self.unhealthy.discard(nw.BRAIN)
        return super().run(argv, timeout, mutating, env)


def restore_trace(host, after_idx):
    """The restore's own events after the stage, as short literal tokens: compaction, unit verbs, and the /health probes."""
    out = []
    for c in host.joined()[after_idx:]:
        if "compact_memory" in c:
            out.append("compact")
        elif m := re.search(r"--user (stop|start|restart|reset-failed) (llama-server|kokoro-tts|functiongemma-router|zoe-data)\.service", c):
            out.append(f"{m.group(1)} {m.group(2).replace('.service', '')}")
        elif c.startswith("curl") and "/health" in c and re.search(r":(11434|10201|11436|8000)/health", c):
            out.append("health " + re.search(r":(\d+)/health", c).group(1))
    return [t for i, t in enumerate(out) if not (i and t == out[i - 1] and t.startswith("health"))]


def test_the_restore_after_the_router_stage_compacts_retries_the_brain_checks_health_then_speech(tmp_path):
    w, host, _, seen = run_night(tmp_path, host_cls=BrainSecondTryHost)
    assert w.run() == nw.EXIT_OK, w.outcome
    trace = restore_trace(host, seen["--night-train"]["cmds_before"])
    # literal, collapsed (health polls repeat while a unit loads): the brain compacts, starts, FAILS its health, is reset, compacted again and restarted until its
    # health answers - and only THEN speech, the router (compacted before its try) and zoe-data, each with its own health check
    assert trace[:15] == ["stop kokoro-tts", "compact", "start llama-server", "health 11434", "reset-failed llama-server", "compact", "restart llama-server", "health 11434",
                          "start kokoro-tts", "health 10201", "compact", "start functiongemma-router", "health 11436", "start zoe-data", "health 8000"], trace
    assert w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.BRAIN]["attempts"] == 2


def test_a_brain_that_never_gets_healthy_takes_the_loud_failure_path_with_speech_not_started(tmp_path):
    """Deliberate behaviour (2026-12-01): speech is NEVER started on top of a brain that did not come back (the brain's own retries use that memory); the router sidecar and
    zoe-data are still woken (they do not need the brain's memory) and everything is listed in the alarm; no 'restored' claim is made and the marker stays for --restore-only."""
    w, host, cfg, seen = run_night(tmp_path, unhealthy=(nw.BRAIN,))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    after = host.joined()[seen["--night-train"]["cmds_before"]:]
    assert any("--user stop kokoro-tts" in c for c in after) and not any("--user start kokoro-tts" in c for c in after), "speech stopped, never started on a dead brain"
    assert sum("--user restart llama-server" in c for c in after) == 1, "the brain had its retry"
    assert any("--user start functiongemma-router" in c for c in after) and any("--user start zoe-data" in c for c in after)
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "llama-server.service" in alarm and "kokoro-tts.service" in alarm and "RESTORE FAILED" in alarm
    assert w.restore_status.startswith("NOT HEALTHY") and w.restore_ok is False and "everything back and healthy" not in w.restore_status
    assert w.outcome.startswith("failed: the restore did not complete")
    assert cfg.marker.exists(), "the marker stays so --restore-only can finish the job"
    assert not w.rec["restore"][nw.KOKORO]["ok"] and "brain" in w.rec["restore"][nw.KOKORO]["skipped"]


def test_with_self_training_off_nothing_is_done_for_the_stage(tmp_path, monkeypatch):
    """Review 5 December: with ZOE_ROUTER_SELFTRAIN off the window still unloaded the 12B, checked sudo, compacted and started the
    script, which only then read its flag. The window now asks the script (``--armed``) before ANY of that: off (or unanswerable)
    = a skipped line and nothing touched. Control run: the ``router_armed`` check removed -> the 12B is unloaded for the stage.

    Review 6 December (owner rule: a feature that is off costs ONE flag read): across the WHOLE flow - the post-job inside the sleep AND the
    after-restore router_finish, with a candidate pending - the script is asked ``--armed`` exactly once, and neither the script's path nor
    pending.json is ever looked at (exists / stat / open / read). Control run: the old order put back in run_after_jobs (pending.json checked,
    then a second ``--armed``) -> pending.json is stat'ed and --armed is asked twice.

    Review 6 December (2)-(6): not even an ``--armed`` LAUNCH, and no flag read at all - the unit passes the value as --router-selftrain. Off: ZERO router commands
    (host runs, watched runs, and any real subprocess), nothing looked at, no router record or event, one static line."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    launched: list = []
    import subprocess as _sp
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        real = getattr(_sp, name)
        monkeypatch.setattr(_sp, name, lambda *a, _r=real, **k: (launched.append(a[0] if a else k.get("args")), _r(*a, **k))[1])
    looked: list = []

    def spying(p: Path) -> Path:
        class Spy(type(p)):
            def exists(self, *a, **k):
                looked.append(("exists", self.name)); return super().exists(*a, **k)

            def stat(self, *a, **k):
                looked.append(("stat", self.name)); return super().stat(*a, **k)

            def open(self, *a, **k):
                looked.append(("open", self.name)); return super().open(*a, **k)

            def read_text(self, *a, **k):
                looked.append(("read_text", self.name)); return super().read_text(*a, **k)
        return Spy(p)

    w, host, _, _ = run_night(tmp_path, pending=True)
    assert w.cfg.router_selftrain is False                                             # the unit passed --router-selftrain=off
    w.cfg.selftrain_script, w.cfg.selftrain_pending = spying(w.cfg.selftrain_script), spying(w.cfg.selftrain_pending)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert stage_runs(host) == []
    # Review 6 December (4): off = the stages are NOT BUILT - no router job record, no router event, nothing router-shaped in the per-job list or the counts.
    # Review 7 December: and NOTHING written about the router at all - no report field, no summary token, no markdown line (off = one value read, main's report).
    # Control run 2026-12-07: router_armed() writing rec["router_selftrain"] = "off" again -> the three "nothing written" assertions below fail.
    assert [j["name"] for j in w.jobs if j["name"].startswith("router")] == [], "no router job record while off"
    routerish = re.compile(r"router_train|router_finish|router stage|ZOE_ROUTER_SELFTRAIN|self-train")
    assert not [e["msg"] for e in w.rec["events"] if routerish.search(e["msg"])], [e["msg"] for e in w.rec["events"] if routerish.search(e["msg"])]
    anything_router = re.compile(r"router_train|router_finish|router stage|router_selftrain|ZOE_ROUTER_SELFTRAIN|self-?train", re.I)   # not the router SERVICE's own stop/start lines (main's report has those)
    assert "router_selftrain" not in w.rec
    report_text = next(w.cfg.report_dir.glob("*.json")).read_text()
    report = json.loads(report_text)
    assert "router_selftrain" not in report and not [j for j in report["jobs"] if j["name"].startswith("router")]
    assert not [k for k in report if anything_router.search(k)], [k for k in report if anything_router.search(k)]
    line = nw.summary_line({**w.rec, "outcome": "ok", "exit": 0, "jobs": w.jobs})
    assert not anything_router.search(line), line
    md = next(w.cfg.report_dir.glob("*.md")).read_text()
    assert [ln for ln in md.splitlines() if anything_router.search(ln)] == []
    assert not any("unloading the 12B and compacting for router_train" in e["msg"] for e in w.rec["events"])
    router_cmds = [c for c in host.cmds if STAGE in " ".join(c[0])] + [a for a in launched if STAGE in str(a)]
    assert router_cmds == [], f"router commands launched: {router_cmds}"           # not one: the flag is read in-process
    assert looked == [], looked                                                        # the script's path and pending.json were never looked at
    assert (tmp_path / "pending.json").exists()                                        # the candidate is kept as it was


class _PathSpy(list):
    """sys.path stand-in that records every mutation with the function that made it."""
    def __init__(self, seq, log):
        super().__init__(seq)
        self.log = log

    def _note(self, op):
        who = sys._getframe(2).f_code.co_name
        if who != "load_dream_window":                     # main's configure() reads the household dreaming setting this way; unrelated to the router flag
            self.log.append((op, who))

    def insert(self, *a):
        self._note("insert"); return super().insert(*a)

    def append(self, *a):
        self._note("append"); return super().append(*a)

    def remove(self, *a):
        self._note("remove"); return super().remove(*a)


@pytest.mark.parametrize("path", ["refused_before_repass", "normal"])
def test_with_the_flag_off_nothing_imports_typed_env_or_touches_sys_path_except_mains_repass_read(tmp_path, monkeypatch, path):
    """Review 6 December (6): the window takes the router flag ONLY as the unit's argument, so neither construction nor any path of the run imports typed_env or touches
    sys.path for it. The only typed_env import (and its sys.path insert / remove) is main's own, in repass_flag, on the normal path with the pendant re-pass requested.
    Control run while writing: a typed_env load put back at NightWindow construction -> the spy sees an import from __init__ (both paths fail)."""
    import builtins
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    monkeypatch.setenv("ZOE_OMI_NIGHT_REPASS", "off")
    monkeypatch.delitem(sys.modules, "typed_env", raising=False)
    imports: list = []
    mutations: list = []
    real_import = builtins.__import__

    def spy_import(name, *a, **k):
        if name in ("typed_env", "router_selftrain_flag"):
            imports.append((name, sys._getframe(1).f_code.co_name))
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", spy_import)
    monkeypatch.setattr(sys, "path", _PathSpy(sys.path, mutations))
    extra = ["--pre-jobs", "omi_repass"] if path == "normal" else []
    w, host, cfg = make(tmp_path, argv=POST + ["--after-stages", "router_finish", *extra], cfg_kw=stage_kw(tmp_path, True), start=at(2, 0), job_s=300.0)
    assert imports == [] and mutations == [], ("construction", imports, mutations)
    if path == "refused_before_repass":
        w.preflight = lambda: (_ for _ in ()).throw(nw.Refused("household activity"))     # refused at the FIRST preflight: repass_preflight never runs
        w.fallback_clearance = lambda: ""                                                  # ...the box is clear, so the after-restore path runs in full
        assert w.run() == nw.EXIT_REFUSED
        assert imports == [] and mutations == [], (imports, mutations)
    else:
        w.run()
        assert imports and {c for _n, c in imports} == {"repass_flag"}, imports        # main's own read, exactly there
        assert mutations and {c for _op, c in mutations} == {"repass_flag"}, mutations
    assert not [j for j in w.jobs if j["name"].startswith("router")] and "router_selftrain" not in w.rec
    assert not any(STAGE in " ".join(c[0]) for c in host.cmds)


def test_a_pending_candidate_with_self_training_off_is_never_finished(tmp_path, monkeypatch):
    """Review 5 December (2): a candidate left from an earlier armed night still entered the planner and launched
    ``--finish-pending`` with the flag now off. The window asks ``--armed`` first: off = skipped, nothing planned or launched,
    the candidate kept. Control run: the router_finish ``router_armed`` check removed -> --finish-pending is launched."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    w, host, _, _ = run_night(tmp_path, pending=True)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert not any("--finish-pending" in " ".join(j["argv"]) for j in host.jobs_run)
    assert not any(j["name"] == "router_finish" for j in w.jobs), "not built while off: no record"
    assert (tmp_path / "pending.json").exists()


@pytest.mark.parametrize("value", [None, "off", "on", "1", "yes", "YES", " on ", "", "maybe", "0", "false"])
def test_the_argument_parse_equals_what_armed_returns(monkeypatch, value):
    """Parity: the window's parse of the unit's --router-selftrain value equals ``router_selftrain.py --armed`` with that value in its environment (0 = armed), for the
    flag absent (the unit then expands its Environment= default, "off"), off, on, the other spellings typed_env accepts, padding, empty, unrecognised, 0 and false.
    Control run while writing: the parse made to treat "maybe" as on -> the "maybe" case fails."""
    if value is None:
        monkeypatch.delenv("ZOE_ROUTER_SELFTRAIN", raising=False)
    else:
        monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", value)
    monkeypatch.setattr(sys, "argv", ["router_selftrain.py", "--armed"])
    script_armed = rs.main() == 0
    passed = "off" if value is None else value                                     # what systemd puts into --router-selftrain=${ZOE_ROUTER_SELFTRAIN}
    assert nw.parse_router_selftrain(passed) is script_armed, (value, script_armed)
    assert nw.configure(nw.build_parser().parse_args([f"--router-selftrain={passed}"])).router_selftrain is script_armed
    assert script_armed is (value in ("on", "1", "yes", "YES", " on "))


def test_a_run_without_the_argument_has_the_router_stages_off():
    assert nw.configure(nw.build_parser().parse_args([])).router_selftrain is False
