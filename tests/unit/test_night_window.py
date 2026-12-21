"""The 12B night window (``scripts/night/night_window.py``): the arithmetic, the lever choice, the preflight refusals, the sleep / wake order, the loud failure, the dry run.

Nothing here starts a service, a model or a network connection. Every external command goes through ``Host`` (the bake-off's seam); ``FakeHost`` answers them and the tests run the
REAL step logic, red-before-green on the promises that matter:

    arithmetic = the bake-off's constants       lever choice = the best set that fits       nothing fits -> REFUSE and put everything back
    lock / hour / busy unit / fragmentation -> refuse before anything is stopped
    stop order zoe-data > router > kokoro > brain; wake order brain > kokoro > router > zoe-data, each polled on its OWN /health
    a unit that stays down -> retry, then LOUD (exit 4, an ALARM file); any exception -> the restore still runs
    a job that fails on the 12B runs again on the 4B; the dry run changes nothing.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "perf"))
sys.path.insert(0, str(REPO / "scripts" / "night"))

import night_window as nw  # noqa: E402
from zmb import bakeoff as bk  # noqa: E402

HOME = nw.HOME                    # the code derives every path from this HOME (the runner's is /home/runner); never a literal
PARKED = textwrap.dedent("""\
    [Unit]
    Description=Gemma 4 12B-QAT deep-brain (PARKED)
    OnFailure=llama-server-e2b-fallback.service

    [Service]
    Type=simple
    LimitMEMLOCK=infinity
    Environment=LD_LIBRARY_PATH=/home/zoe/llama.cpp/build-jetson-new/bin
    ExecStart=/home/zoe/llama.cpp/build-jetson-new/bin/llama-server \\
      --model /home/zoe/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf \\
      --mmproj /home/zoe/models/gemma4-12b-qat/mmproj-gemma-4-12b-it-qat-q4_0.gguf \\
      --host 0.0.0.0 \\
      --port 11434 \\
      --ctx-size 4096 \\
      --n-gpu-layers 99 \\
      --parallel 1 \\
      --batch-size 512 \\
      --ubatch-size 128 \\
      --cont-batching \\
      --cache-type-k q8_0 \\
      --cache-type-v q8_0 \\
      --flash-attn on \\
      --no-mmproj-offload \\
      --temp 0.7 \\
      --top-k 64 \\
      --top-p 0.95 \\
      --jinja \\
      --chat-template-kwargs '{"enable_thinking":false}' \\
      --mlock \\
      --metrics
    ExecStartPost=/bin/bash -c 'curl -sf http://127.0.0.1:11434/health'
    Restart=on-failure
    """)
LIVE_UNIT = textwrap.dedent("""\
    [Service]
    LimitMEMLOCK=infinity
    MemorySwapMax=0
    MemoryLow=6G
    Environment=LD_LIBRARY_PATH=%h/llama.cpp-b11194/build-jetson/bin
    ExecStart=%h/llama.cpp-b11194/build-jetson/bin/llama-server \\
      --model %h/models/gemma4-e4b-qat/gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf \\
      --spec-type draft-mtp \\
      --host 127.0.0.1 \\
      --port 11434 \\
      --ctx-size 8192 \\
      --parallel 1 \\
      --metrics
    """)
QAT = 6_975_877_728
Q4KM = 7_381_382_048
HEALTHY_BUDDY = "Node 0, zone   Normal  60000  30000  15000   7000   3000   1000    300    100     30    320     37    400    600\n"
FRAGMENTED_BUDDY = "Node 0, zone   Normal  60000  30000  15000   7000   3000   1000    300    100     30      0      0      0      0\n"
HELD = {nw.ZOE_DATA: 1400.0, nw.ROUTER: 270.0, nw.KOKORO: 2300.0, nw.BRAIN: 6000.0}
HEALTH_URL = {"11434": nw.BRAIN, "10201": nw.KOKORO, "11436": nw.ROUTER, "8000": nw.ZOE_DATA}


def at(h: int, m: int = 0, day: int = 9) -> float:
    return time.mktime((2026, 10, day, h, m, 0, 0, 0, -1))


class FakeHost(nw.NightHost):
    """Answers every command the window issues. State: which units are active, which are healthy, whether the 12B / the clone is up, the memory arithmetic."""

    def __init__(self, tmp: Path, *, start=None, base=1200.0, freed=1.0, sudo=True, active=None, unhealthy=(), job_rc=None, job_s=600.0, fail_run=(), models=None, busy=(),
                 panel_busy=False, llm_cost=7500.0, free_gap=0.0, gap_heal=0.0, llm_dies=False, boot_id="boot-1", nvmap_mib=12000.0, trial_no_output=False, probe_hang_drop=0.0, llm_dies_first=0, start_refused_from=0):
        self.t = start if start is not None else at(2, 50)
        self.cmds: "list[tuple[list[str], bool]]" = []
        self.tmp = tmp
        self.active = {u: True for u in nw.STOP_ORDER} if active is None else dict(active)
        self.busy = set(busy)
        self.unhealthy = set(unhealthy)
        self.base, self.freed, self.sudo, self.llm_cost = base, freed, sudo, llm_cost
        self.llm_up = self.clone_up = self.shim_up = False
        self.job_rc = dict(job_rc or {})
        self.job_s = job_s
        self.fail_run = tuple(fail_run)
        self.files: "dict[str, str]" = {}
        self.sizes = {f"{HOME}/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf": QAT, f"{HOME}/models/gemma4-12b/gemma-4-12B-it-Q4_K_M.gguf": Q4KM} if models is None else models
        self.present: "set[str]" = {"/home/zoe/llama.cpp/build-jetson-new/bin/llama-server", nw.WINNER_BINARY}
        self.jobs_run: "list[dict]" = []
        self.watched_timeouts: "list[float]" = []
        self.job_mem_drop = 0.0
        self.tokens = 0
        self.buddy = HEALTHY_BUDDY
        self.panel_busy = panel_busy
        self.log = lambda _m: None
        self.dry = False
        self.llm_dies, self.boot_id, self.nvmap_mib = llm_dies, boot_id, nvmap_mib
        self.llm_dies_first, self.llm_starts = llm_dies_first, 0     # the first N starts of the 12B die loading (cudaMalloc / NvMap); later ones load
        self.start_refused_from = start_refused_from                 # N >= 1: the Nth and later `systemd-run` of the 12B are refused outright (rc 1), not a load failure
        self.trial_no_output, self.probe_hang_drop = trial_no_output, probe_hang_drop
        self.free_gap, self.gap_heal = free_gap, gap_heal          # MemFree = MemAvailable - gap (page cache that is 'available' but not FREE); each compaction heals gap_heal of it
        self.invocations: "dict[str, str]" = {}                    # a unit's systemd InvocationID (show -p InvocationID); a new one per start
        self.inactive_exit: "dict[str, int]" = {}                  # InactiveExitTimestampMonotonic (us) per unit
        self.stage_running: "set[str]" = set()                     # post-stage units whose `start --wait` is running (or was cut off by a timeout and is still running)
        self._inv_n = 0

    def start_stage_unit(self, unit):
        """What `systemctl --user start` does to a post-stage unit: a NEW InvocationID, and the unit runs."""
        if unit in self.stage_running:
            return                                                  # `start` on a running unit is a no-op: same invocation, same timestamps
        self._inv_n += 1
        self.invocations[unit] = f"inv-{unit.split('.')[0]}-{self._inv_n}"
        self.inactive_exit[unit] = int(self.t * 1_000_000)        # InactiveExitTimestampMonotonic: the fake's monotonic clock (mono() == t) in microseconds
        self.stage_running.add(unit)

    def mem_field_mb(self, path, name):
        return self.mem_available_mb(path) - (self.free_gap if name == "MemFree" else 0.0)

    # time
    def now(self): return self.t
    def mono(self): return self.t
    def sleep(self, s): self.t += s

    # files
    def read(self, path):
        if path in self.files:
            return self.files[path]
        if path.endswith("/memory.current"):
            unit = path.split("/cg/")[1].split("/")[0]
            return str(int(HELD.get(unit, 0) * nw.MIB))
        if path.endswith("buddyinfo"):
            return self.buddy
        if path.endswith("boot_id"):
            return self.boot_id + "\n"
        try:
            return Path(path).read_text()                       # files the double's own run_watched wrote (job logs, the trial driver's JSON)
        except OSError:
            return ""

    def exists(self, path): return path in self.present or path in self.files or path in self.sizes
    def file_size(self, path): return self.sizes.get(path)

    def stopped_held(self) -> float:
        return sum(HELD[u] * self.freed for u in nw.STOP_ORDER if not self.active.get(u, False))

    def mem_available_mb(self, path):
        m = self.base + self.stopped_held()
        if self.llm_up or self.clone_up:
            m -= self.llm_cost
        return m - (self.job_mem_drop if self.job_mem_drop and getattr(self, "in_job", False) else 0.0)

    def joined(self): return [" ".join(a) for a, _m in self.cmds]
    def mutating(self): return [" ".join(a) for a, m in self.cmds if m]
    def idx(self, needle, start=0):
        j = self.joined()
        return next(i for i in range(start, len(j)) if needle in j[i])
    def count(self, needle): return sum(1 for c in self.joined() if needle in c)

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        self.cmds.append((list(argv), mutating))
        line = " ".join(argv)
        if self.dry and mutating:                                  # the DryHost: prints, never executes
            return bk.Result(0, "")
        if any(f in line for f in self.fail_run):
            return bk.Result(1, "injected failure")
        prog = argv[0]
        if str(prog).endswith("night_busy.sh"):                   # the exploratory gate (trial / sweep / rehearsal): rc 1 = may run, rc 0 = pause (set busy_gate)
            return bk.Result(0 if getattr(self, "busy_gate", False) else 1, "")
        if prog == "sudo":
            if argv[1:] == ["-n", "true"]:
                return bk.Result(0 if self.sudo else 1, "")
            if argv[1:3] == ["-n", "cat"] and argv[3].endswith("iovmm/free_size"):
                return bk.Result(0, f"Max allocatable IOVMM memory: {int(self.nvmap_mib * nw.MIB)} bytes\n")
            if "compact_memory" in line:
                self.buddy = HEALTHY_BUDDY
                self.free_gap = max(0.0, self.free_gap - self.gap_heal)
            return bk.Result(0 if self.sudo else 1, "")
        if prog == "systemctl":
            sub, unit = argv[2], (argv[-1] if len(argv) > 3 else "")
            if sub == "is-active":
                if unit in self.stage_running:
                    return bk.Result(0, "activating\n")
                if unit in self.busy:
                    return bk.Result(0, "active\n")
                if unit == nw.NIGHT_UNITS["llm"]:
                    return bk.Result(0, "active\n" if self.llm_up else "failed\n")
                return bk.Result(0, "active\n" if self.active.get(unit, False) else "inactive\n")
            if sub == "show":
                if "InactiveExitTimestampMonotonic" in line:
                    return bk.Result(0, f"{self.inactive_exit.get(unit, 0)}\n")
                if "InvocationID" in line:
                    return bk.Result(0, self.invocations.get(unit, "") + "\n")
                return bk.Result(0, f"/cg/{unit}\n" if "ControlGroup" in line else "MainPID=0\n")
            if sub == "cat":
                return bk.Result(0, LIVE_UNIT)
            if sub in ("start", "restart") and unit in nw.HEALTH:
                self.active[unit] = True
            if sub == "stop":
                self.stage_running.discard(unit)
                if unit in nw.HEALTH:
                    self.active[unit] = False
                if unit == nw.NIGHT_UNITS["llm"]:
                    self.llm_up = False
                if unit == nw.NIGHT_UNITS["clone4"]:
                    self.clone_up = False
                if unit == nw.NIGHT_UNITS["shim"]:
                    self.shim_up = False
            return bk.Result(0, "")
        if prog == "systemd-run":
            if "--unit=zoe-night-12b" in line:
                self.llm_starts += 1
                if self.start_refused_from and self.llm_starts >= self.start_refused_from:
                    return bk.Result(1, "injected: systemd-run refused")
                self.llm_up = not (self.llm_dies or self.llm_starts <= self.llm_dies_first)
            if "--unit=zoe-night-4b32k" in line:
                self.clone_up = True
            if "--unit=zoe-night-embed" in line:
                self.shim_up = True
            return bk.Result(0, "")
        if prog == "curl":
            url = argv[-1]
            m = re.search(r":(\d+)(/.*)$", url)
            port, path = (m.group(1), m.group(2)) if m else ("", "")
            if path == "/health" and port in HEALTH_URL:
                unit = HEALTH_URL[port]
                if not self.active.get(unit) or unit in self.unhealthy:
                    return bk.Result(7, "")
                return bk.Result(0, {nw.KOKORO: '{"status":"ok","voice":"af_sky","device":"cuda","pipeline_loaded":true}'}.get(unit, '{"status":"ok"}'))
            if path == "/health" and port == "11500":
                return bk.Result(0, '{"status":"ok"}') if (self.llm_up or self.clone_up) else bk.Result(7, "")
            if path == "/health" and port == "11501":
                return bk.Result(0, '{"status":"ok","model":"all-MiniLM-L6-v2"}') if self.shim_up else bk.Result(7, "")
            if path == "/props":
                return bk.Result(0, json.dumps({"default_generation_settings": {"n_ctx": int(self.served_ctx())}}))
            if path == "/metrics":
                return bk.Result(0, f"llamacpp:prompt_tokens_total {self.tokens * 3}\nllamacpp:tokens_predicted_total {self.tokens}\n")
            if path == "/v1/chat/completions":
                return bk.Result(0, json.dumps({"usage": {"prompt_tokens": 1500, "completion_tokens": 96}, "timings": {"prompt_per_second": 120.5, "predicted_per_second": 4.2}}))
            return bk.Result(7, "")
        if prog == "ssh":
            return bk.Result(0, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.t - (30 if self.panel_busy else 99999))) + "\n")
        if prog == "journalctl":
            return bk.Result(0, "NvMapMemAllocInternalTagged: 1075072515 error 12\n0.12.9 E ggml_backend_cuda_buffer_type_alloc_buffer: allocating 6637.69 MiB on device 0: cudaMalloc failed: out of memory\n"
                                "0.13.3 E llama_model_load: error loading model: unable to allocate CUDA0 buffer\nsome prompt text that must not be copied\n")
        if prog == "pgrep":
            return bk.Result(1, "")
        if prog == "ps":
            return bk.Result(0, "6000 llama-server\n1400 python\n")
        return bk.Result(0, "")

    def served_ctx(self):
        for a, _m in reversed(self.cmds):
            if a[0] == "systemd-run" and "--ctx-size" in a:
                return a[a.index("--ctx-size") + 1]
        return 32768

    def run_watched(self, argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if argv[0] == "curl":                                       # the speed probe: a watched curl whose reply lands in the log file
            self.cmds.append((list(argv), False))
            self.watched_timeouts.append(timeout)
            if self.probe_hang_drop:
                self.base -= self.probe_hang_drop                   # a stuck / RAM-hungry first request: memory falls while it blocks
            tick()
            res = self.run(argv, mutating=False)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(res.out)
            return bk.Result(res.rc, "")
        name = os.path.basename(argv[1]) if len(argv) > 1 else argv[0]
        self.cmds.append((list(argv), True))
        stage_unit = argv[-1] if "night-flow-stage" in argv else ""
        if stage_unit:
            self.start_stage_unit(stage_unit)
        self.in_job = True
        try:
            tick()
        finally:
            self.in_job = False
        self.jobs_run.append({"name": name, "argv": list(argv), "env": dict(env or {}), "t": self.t, "timeout": timeout})
        self.t += self.job_s
        self.tokens += 1000
        rc = self.job_rc.get(name, self.job_rc.get("*", 0))
        if isinstance(rc, list):                                    # successive answers (the 12B run, then the 4B fallback); the last repeats
            rc = rc.pop(0) if len(rc) > 1 else rc[0]
        if stage_unit and rc != 124:
            self.stage_running.discard(stage_unit)                  # `start --wait` returned: the unit finished (a timeout leaves it running, as systemd would)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"NIGHT_JOB {name} ok\nsecret household text that must stay out of the report\n")
        if "--out" in argv and not self.trial_no_output:            # the trial driver
            label = argv[argv.index("--model-name") + 1]
            Path(argv[argv.index("--out") + 1]).write_text(json.dumps({"reflect": {"k_cells": [
                {"id": "K1.a", "verdict": "PASS", "evidence": {"items": [4, 4]}}, {"id": "K2.a", "verdict": "FAIL" if label == "4B@32k" else "PASS", "evidence": {"items": [2, 4]}}],
                "wall_s": 100.0, "model_calls": 30, "prompt_tokens_max": 3900}}))
        return bk.Result(rc, "")


def make(tmp_path, *, cfg_kw=None, argv=(), host_cls=None, **host_kw):
    argv = list(argv)
    if not any(a.startswith("--router-selftrain") for a in argv):
        # what the unit does: systemd expands ZOE_ROUTER_SELFTRAIN from its env file into --router-selftrain=... (the window itself never reads the variable).
        # The autouse fixture below sets it on (as before); a test of the OFF path sets it off itself.
        argv.append(f"--router-selftrain={os.environ.get('ZOE_ROUTER_SELFTRAIN', 'off')}")
    args = nw.build_parser().parse_args(argv)
    cfg_kw = {"night_mind_script": tmp_path / "absent" / "zoe-night-mind.py", "omi_day_review_script": tmp_path / "absent" / "zoe-omi-day-review.py",
              "struggle_proposals_script": tmp_path / "absent" / "zoe-struggle-proposals.py",
              "self_review_script": tmp_path / "absent" / "zoe-self-review.py",
              "omi_cleanread_script": tmp_path / "absent" / "zoe-omi-cleanread.py",
              "night_extract_script": tmp_path / "absent" / "zoe-night-extract.py",
              **(cfg_kw or {})}      # the optional entry points are absent unless a test brings its own (a plain skip, never a failed night)      # the real entry point lives on another branch: tests never depend on whether it is merged
    cfg = nw.NightCfg(lock_path=str(tmp_path / "brain.lock"), night_dir=tmp_path / "night", report_dir=tmp_path / "reports", buddyinfo=str(tmp_path / "buddyinfo"), meminfo=str(tmp_path / "meminfo"),
                      blackouts=((250, 292),), contig_min_blocks=64, health_wait_s=20.0, quiet_wait_max_min=2.0, quiet_poll_s=10.0, busy_wait_max_min=2.0, busy_poll_s=10.0,
                      test_lane_path=str(tmp_path / "test-lane.lock"), test_lane_wait_min=1.0, bakeoff_dir=tmp_path / "bakeoff", **cfg_kw)
    cfg = nw.configure(args, cfg)
    cfg.bakeoff_dir = tmp_path / "bakeoff"
    host = (host_cls or FakeHost)(tmp_path, **host_kw)
    host.files[cfg.deep_unit] = PARKED
    host.files[str(tmp_path / "meminfo")] = "MemTotal: 16000000 kB\n"
    if cfg.trial:
        for p in (cfg.hs_python, REPO / "scripts/perf/zmb/mpa_window.py", cfg.bakeoff_dir / "mempalace-venv" / "bin" / "mempalace-mcp"):
            host.present.add(str(p))
    host.dry = args.dry_run
    w = nw.NightWindow(cfg, host, host.log, dry=args.dry_run, run_id="t1", mode="trial" if cfg.trial else "night")
    return w, host, cfg


@pytest.fixture(autouse=True)
def _private_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(bk.Window, "HARNESS_LOCK", str(tmp_path / "harness.lock"))
    # make() hands ZOE_ROUTER_SELFTRAIN to the window as --router-selftrain (as the unit does): armed by default here, as before; a test of the OFF path sets it off
    # itself. Never the box's own value.
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "on")


_FOUR = ("llama-server.service", "kokoro-tts.service", "functiongemma-router.service", "zoe-data.service")


def wake_order(host):
    """The units STARTED, in the order the commands were RECORDED (first start of each). Derived from the command sequence, not from ``nw.RESTORE_ORDER``: a helper that iterates the
    constant it is compared with can never see a reversed order (control: swap two units in RESTORE_ORDER and the wake-order assertions fail)."""
    out = []
    for c in host.joined():
        m = re.search(r"--user start (\S+)", c)
        if m and m.group(1) in _FOUR and m.group(1) not in out:
            out.append(m.group(1))
    return out


# ── the arithmetic ───────────────────────────────────────────────────────────

def test_the_constants_are_the_bakeoffs_so_the_two_tools_cannot_disagree():
    from zmb import bakeoff_measure as m
    assert nw.KV_GLOBAL_ELEMS_PER_TOKEN == m.REFLECT_12B_KV_GLOBAL_ELEMS_PER_TOKEN and nw.KV_SWA_ELEMS == m.REFLECT_12B_KV_SWA_ELEMS
    assert nw.KV_BYTES_PER_ELEM["q8_0"] == m.REFLECT_KV_BYTES_PER_ELEM and nw.COMPUTE_MIB == m.REFLECT_COMPUTE_MB
    assert nw.kv_mib(32768, "q8_0") * nw.MIB / 1e6 == pytest.approx(m.kv_est_mb(32768), rel=1e-9)        # 486 MB decimal = 464 MiB


def test_need_is_model_plus_kv_plus_compute_plus_floor_in_mib_not_the_bakeoffs_mixed_units():
    n = nw.need_mib(QAT, nw.Levers("qat", 32768, "q8_0"), 1200.0, 0.0)
    assert n["model"] == pytest.approx(6652.8, abs=0.1) and n["kv"] == pytest.approx(463.6, abs=0.1)
    assert n["need_load"] == pytest.approx(8916.4, abs=0.2)
    assert n["need_load"] < 9262 - 300            # run 2 divided the file by 1e6 but compared it with MemAvailable in MiB: its -1,259 was really about -936
    assert nw.need_mib(QAT, nw.Levers("qat", 32768, "q8_0"), 1200.0, 700.0)["need_jobs"] == pytest.approx(n["need_load"] + 700)
    assert nw.kv_mib(16384, "q8_0") < nw.kv_mib(32768, "q8_0") and nw.kv_mib(32768, "q4_0") < nw.kv_mib(32768, "q8_0")
    assert nw.CTX_OPTIONS == (32768, 16384, 8192) and nw.kv_mib(8192, "q8_0") < nw.kv_mib(16384, "q8_0") and nw.kv_mib(8192, "q4_0") == pytest.approx(137.4, abs=0.1)
    assert nw.need_mib(QAT, nw.Levers("qat", 8192, "q4_0"), 1200.0, 700.0)["need_jobs"] == pytest.approx(9290.1, abs=0.2)     # 8192 is a lever the table and the budget accept


@pytest.mark.parametrize("avail,want", [
    (12000, "qat ctx 32768 KV q8_0"),            # everything fits: the biggest context at the better cache type (needs 9,616 with the jobs beside it)
    (9550, "qat ctx 16384 KV q8_0"),             # 9,480: the context is given up before the cache type is
    (9450, "qat ctx 8192 KV q8_0"),              # 9,412: 8k at the better cache type beats 32k at the worse one (the proven 8k trial set)
    (9400, "qat ctx 32768 KV q4_0"),             # 9,398
    (9350, "qat ctx 16384 KV q4_0"),             # 9,326
    (9300, "qat ctx 8192 KV q4_0"),              # 9,290: the smallest set
    (9250, None),                                # nothing
])
def test_the_best_lever_set_that_fits_is_chosen(avail, want):
    pick = nw.choose_levers(nw.evaluate({"qat": QAT, "q4km": Q4KM}, avail, 1200.0, 700.0))
    assert (pick["levers"].label() if pick else None) == want


def test_nothing_fits_returns_none_and_pins_are_never_substituted():
    sizes = {"qat": QAT, "q4km": Q4KM}
    assert nw.choose_levers(nw.evaluate(sizes, 8000, 1200.0, 700.0)) is None
    rows = nw.evaluate(sizes, 9500, 1200.0, 700.0)
    assert nw.choose_levers(rows, ctx=32768, kv="q8_0") is None            # 32k at q8_0 needs 9,616: the pin is not quietly relaxed
    assert nw.choose_levers(rows, kv="q4_0")["levers"].ctx == 32768
    assert nw.choose_levers(nw.evaluate(sizes, 20000, 1200.0, 700.0), model="q4km")["levers"].model == "q4km"


def test_the_qat_file_is_preferred_and_q4km_only_when_it_is_the_only_file():
    big = nw.choose_levers(nw.evaluate({"qat": QAT, "q4km": Q4KM}, 30000, 1200.0, 700.0))
    assert big["levers"].model == "qat"                                      # a bigger file never helps a box that is short of RAM
    only = nw.choose_levers(nw.evaluate({"q4km": Q4KM}, 30000, 1200.0, 700.0))
    assert only["levers"].model == "q4km"


def test_prediction_and_timeout_scale():
    assert nw.predict_avail(1000, {"a": 1000.0, "b": 500.0}, ("a",), 0.8) == pytest.approx(1800)
    assert nw.predict_avail(1000, {"a": 1000.0}, ("zz",)) == 1000
    assert nw.digest_timeout_scale(None) == 8 and nw.digest_timeout_scale(11.4) == 2 and nw.digest_timeout_scale(4.2) == 5 and nw.digest_timeout_scale(0.1) == 20
    assert nw.parse_metrics("llamacpp:prompt_tokens_total 12\nllamacpp:tokens_predicted_total 3.5\n") == {"prompt_tokens_total": 12.0, "tokens_predicted_total": 3.5}


# ── the 12B command is generated from the parked unit, never hand-written ────

def test_the_12b_command_is_the_parked_execstart_with_only_the_listed_changes(tmp_path):
    cfg = nw.NightCfg(binary=None, ngl=None, fit_off=False, mlock=True)        # the PARKED shape (b9733, -ngl 99, no --fit): the measured defaults are tested below
    spec = nw.llm_spec(PARKED, cfg, nw.Levers("qat", 32768, "q8_0"))
    a = spec["argv"]
    assert a[0] == "/home/zoe/llama.cpp/build-jetson-new/bin/llama-server"                          # the parked binary, verbatim
    val = lambda f: a[a.index(f) + 1]  # noqa: E731
    assert val("--model") == f"{HOME}/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf" and val("--host") == "127.0.0.1" and val("--port") == "11500"
    assert val("--ctx-size") == "32768" and val("--parallel") == "1" and val("--cache-ram") == "512" and "--fit" not in a
    assert val("--cache-type-k") == "q8_0" == val("--cache-type-v")
    assert "--mmproj" not in a and "--no-mmproj-offload" not in a and "--mlock" in a and "--metrics" in a and "--jinja" in a
    assert spec["props"]["MemorySwapMax"] == "0" and spec["props"]["LimitMEMLOCK"] == "infinity"
    assert any("--host 0.0.0.0 -> 127.0.0.1" in d for d in spec["diff"]) and any(d.startswith("+ --cache-ram") for d in spec["diff"])
    assert nw.llm_spec(PARKED, nw.NightCfg(binary=None, fit_off=True), nw.Levers("qat", 32768, "q8_0"))["argv"].count("--fit") == 1
    kv4 = nw.llm_spec(PARKED, cfg, nw.Levers("q4km", 16384, "q4_0"))["argv"]
    assert kv4[kv4.index("--model") + 1].endswith("gemma-4-12B-it-Q4_K_M.gguf") and kv4[kv4.index("--cache-type-v") + 1] == "q4_0" and kv4[kv4.index("--ctx-size") + 1] == "16384"


def test_another_build_gets_its_renamed_flags_and_the_parked_text_is_never_written(tmp_path):
    cfg = nw.NightCfg(binary="/home/zoe/llama.cpp-b11194/build-jetson/bin/llama-server", mlock=True)
    a = nw.llm_spec(PARKED, cfg, nw.Levers("qat", 32768, "q8_0"))["argv"]
    assert a[0].endswith("b11194/build-jetson/bin/llama-server") and "--mlock" not in a and "--chat-template-kwargs" not in a
    assert a[a.index("--load-mode") + 1] == "mmap+mlock" and a[a.index("--reasoning") + 1] == "off"
    parked = tmp_path / "parked.service.disabled"
    parked.write_text(PARKED)
    before = parked.stat().st_mtime_ns
    nw.llm_spec(parked.read_text(), nw.NightCfg(), nw.Levers("qat", 32768, "q8_0"))
    assert parked.read_text() == PARKED and parked.stat().st_mtime_ns == before
    with pytest.raises(bk.Refused, match="--model"):
        nw.llm_spec("[Service]\nExecStart=/bin/sleep 5\n", nw.NightCfg(), nw.Levers("qat", 32768, "q8_0"))


# ── the preflight refuses before anything is stopped ─────────────────────────

def stopped_nothing(host):
    return not any(" stop " in f" {c} " and "systemctl" in c for c in host.mutating()) and not any(c.startswith("systemd-run") for c in host.joined())


def test_the_brain_window_lock_held_refuses_and_stops_nothing(tmp_path):
    w, host, cfg = make(tmp_path)
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert w.run() == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    assert stopped_nothing(host) and "is held" in w.outcome and not cfg.marker.exists()


def test_a_manual_run_in_daylight_is_refused_and_does_not_start_the_nights_jobs(tmp_path):
    w, host, _ = make(tmp_path, start=at(14, 0))
    assert w.run() == nw.EXIT_REFUSED and "--anytime" in w.outcome
    assert stopped_nothing(host) and host.jobs_run == []                    # no fallback either: the hour was the refusal
    w2, host2, _ = make(tmp_path, argv=["--anytime", "--dry-run"], start=at(14, 0))
    assert w2.run() == nw.EXIT_OK


def test_a_late_start_is_refused_when_too_little_time_remains_before_the_end(tmp_path):
    w, host, cfg = make(tmp_path, start=at(3, 30))
    assert w.run() == nw.EXIT_REFUSED and "min remain before 03:55" in w.outcome and stopped_nothing(host)
    w2, _, _ = make(tmp_path, start=at(2, 50))
    assert w2.compute_cap() == 65.0 and make(tmp_path, start=at(3, 0))[0].compute_cap() == 55.0


def _waits_then_clears(host, after_min):
    """The box is busy (a timer job) until ``after_min`` minutes have been waited out, then goes quiet."""
    real_sleep, waited = host.sleep, {"s": 0.0}

    def sleep(sec):
        waited["s"] += sec
        if waited["s"] >= after_min * 60:
            host.busy.clear()
        real_sleep(sec)
    host.sleep = sleep


def test_a_wait_that_runs_past_end_by_refuses_before_anything_stops_instead_of_getting_a_fresh_cap(tmp_path):
    """Greptile on #1982 (P1): --anytime --end-by 03:00 --cap-min 35 from 02:20, a quiet box only at 03:05: the clock restart recomputed "next 03:00" (tomorrow's) and gave a fresh
    35-minute cap, stopping Zoe after the requested restore time. The deadline is absolute now: the window is refused, with nothing stopped."""
    w, host, cfg = make(tmp_path, argv=["--anytime", "--end-by", "03:00", "--cap-min", "35"], start=at(2, 20), busy=("zoe-backup.service",))
    cfg.busy_wait_max_min = 60.0
    _waits_then_clears(host, 45)
    assert w.run() == nw.EXIT_REFUSED and "03:00 end-by deadline" in w.outcome and "Nothing was stopped" in w.outcome
    assert stopped_nothing(host) and host.t <= at(3, 0) - 35 * 60 + 1 and not cfg.marker.exists()      # refused as soon as no window fits (waits are capped by end-by), not after waiting past it


def test_a_short_wait_that_still_leaves_room_gets_a_cap_that_ends_at_or_before_the_original_deadline(tmp_path):
    """Waiting is free (the cap length restarts when cleared to stop) but the END never moves: 02:00, end-by 03:00, cap 60, a 10-minute wait -> a 50-minute cap, not a fresh 60."""
    w, host, cfg = make(tmp_path, argv=["--anytime", "--end-by", "03:00", "--cap-min", "60"], start=at(2, 0), busy=("zoe-backup.service",))
    cfg.busy_wait_max_min = 60.0
    _waits_then_clears(host, 10)
    w.preflight()
    assert 49.0 <= w.cap_min <= 50.0 and w.rec["waited_before_open_min"] >= 10.0
    assert w.t0_epoch + w.cap_min * 60.0 <= at(3, 0) + 1e-6                      # the window's last second is the original deadline, or earlier
    assert w.end_by_epoch == at(3, 0)


def test_the_cap_with_no_wait_is_unchanged_and_the_deadline_is_the_next_end_by_across_midnight(tmp_path):
    w, _, _ = make(tmp_path, start=at(2, 50))
    assert w.compute_cap() == 65.0 and w.end_by_deadline() == at(3, 55)
    late, _, _ = make(tmp_path, argv=["--anytime", "--end-by", "03:00"], start=at(23, 30))
    assert late.end_by_deadline() == at(3, 0, day=10) and late.compute_cap() == 95.0     # tomorrow's 03:00 is right when it has not passed yet


def test_the_end_cannot_be_configured_into_the_voice_gate():
    with pytest.raises(bk.Refused, match="voice gate"):
        nw.configure(nw.build_parser().parse_args(["--end-by", "04:20"]))
    with pytest.raises(bk.Refused, match="unknown job"):
        nw.configure(nw.build_parser().parse_args(["--jobs", "digest,nope"]))


def test_a_running_nightly_timer_job_refuses_after_waiting_and_so_does_a_training_lock(tmp_path):
    w, host, _ = make(tmp_path, busy=("zoe-backup.service",))
    assert w.run() == nw.EXIT_REFUSED and "zoe-backup.service is running" in w.outcome and stopped_nothing(host)
    assert sum(host.t - at(2, 50) for _ in [0]) >= 120                      # it WAITED (busy_wait_max_min=2) before refusing
    w2, host2, cfg = make(tmp_path)
    host2.files[cfg.training_lock] = str(os.getpid())
    host2.present.add(f"/proc/{os.getpid()}")
    assert w2.run() == nw.EXIT_REFUSED and "training" in w2.outcome and stopped_nothing(host2)


def test_a_busy_panel_is_waited_out_then_refused(tmp_path):
    w, host, _ = make(tmp_path, panel_busy=True)
    assert w.run() == nw.EXIT_REFUSED and "voice turn" in w.outcome and stopped_nothing(host)


class ConversationHost(FakeHost):
    """The household's last voice turn ended ``ended_ago`` s before the window started (it then ages with the fake clock). ``via="data"``: zoe-data's
    /health reports it; ``via="ssh"``: zoe-data's stamp is null and the panel log answers, with the known-hosts warning zoe-pi's ssh really prints.
    ``quiet_at_stop`` = how long the panel had been quiet when zoe-data was stopped."""

    def __init__(self, tmp, *, ended_ago: float, via: str = "data", **kw):
        super().__init__(tmp, **kw)
        self.last_turn, self.via, self.quiet_at_stop = self.t - ended_ago, via, None

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if argv[0] == "curl" and argv[-1] == "http://127.0.0.1:8000/health" and self.active.get(nw.ZOE_DATA):
            self.cmds.append((list(argv), mutating))
            age = round(self.t - self.last_turn, 1) if self.via == "data" else None
            return bk.Result(0, json.dumps({"status": "ok", "last_voice_turn_age_s": age}))
        if argv[0] == "ssh":
            self.cmds.append((list(argv), mutating))
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.last_turn))
            return bk.Result(0, stamp + "\nWarning: Permanently added 'zoe-pi' (ED25519) to the list of known hosts.\n")
        if argv[:4] == ["systemctl", "--user", "stop", nw.ZOE_DATA] and self.quiet_at_stop is None:
            self.quiet_at_stop = self.t - self.last_turn
        return super().run(argv, timeout, mutating, env)


@pytest.mark.parametrize("via", ["data", "ssh"])
def test_a_real_conversation_near_0250_makes_the_window_wait_until_600s_quiet_then_run(tmp_path, via):
    """OWNER PIN 2026-11-08: the conversation ended 283 s before the 02:51 window and it did not wait (the guard was blind: ssh's warning was the
    last line). The window now waits, bounded, until the panel has been quiet for the 600 s bar, and only then stops anything."""
    w, host, cfg = make(tmp_path, host_cls=ConversationHost, ended_ago=283.0, via=via, start=at(2, 51))
    cfg.quiet_wait_max_min = 30.0
    assert cfg.quiet_s == 600.0
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.quiet_at_stop is not None and host.quiet_at_stop >= 600.0, host.quiet_at_stop
    assert host.quiet_at_stop <= 600.0 + cfg.quiet_poll_s + 1                               # it waited for the bar, not longer
    # negative control: a conversation that ended long ago does not delay the window at all
    (tmp_path / "quiet").mkdir()
    w2, host2, cfg2 = make(tmp_path / "quiet", host_cls=ConversationHost, ended_ago=5000.0, via=via, start=at(2, 51))
    assert w2.run() == nw.EXIT_OK, w2.outcome
    assert host2.quiet_at_stop is not None and host2.quiet_at_stop < 5000.0 + cfg2.quiet_poll_s


def test_a_conversation_that_never_ends_is_waited_for_bounded_then_refused_with_nothing_stopped(tmp_path):
    class Chatting(ConversationHost):
        def sleep(self, s):
            super().sleep(s)
            self.last_turn = self.t - 30.0                                                  # still talking at every poll

    w, host, _ = make(tmp_path, host_cls=Chatting, ended_ago=30.0, start=at(2, 51))
    assert w.run() == nw.EXIT_REFUSED and "voice turn" in w.outcome and stopped_nothing(host)


def test_fragmented_ram_without_sudo_is_refused_before_anything_stops_and_with_sudo_is_compacted(tmp_path):
    w, host, cfg = make(tmp_path, sudo=False)
    host.buddy = FRAGMENTED_BUDDY
    assert w.run() == nw.EXIT_REFUSED and "compact_memory" in w.outcome and stopped_nothing(host)
    w2, host2, cfg2 = make(tmp_path, sudo=True)
    host2.buddy = FRAGMENTED_BUDDY
    assert w2.run() == nw.EXIT_OK
    assert host2.idx("compact_memory") < host2.idx("systemd-run")           # compacted before the 12B started


def test_a_12b_needs_free_pages_not_just_available_ones_so_compaction_is_retried_then_refused(tmp_path):
    w, host, _ = make(tmp_path, free_gap=5000.0, gap_heal=1000.0)          # 'available' fits but only 6.2 GB is FREE; each compaction frees another GB
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.count("compact_memory") == 4 and w.rec["arith"]["free_measured_mib"] >= 7426 and any("compacting again" in e["msg"] for e in w.rec["events"])
    w2, host2, _ = make(tmp_path, free_gap=6000.0, gap_heal=0.0)           # compaction cannot make them free: the June 2026 failure (9.2 GB free, cudaMalloc failed)
    assert w2.run() == nw.EXIT_REFUSED and "MemFree" in w2.outcome
    assert not any(c.startswith("systemd-run") for c in host2.joined()) and wake_order(host2) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    rows = nw.evaluate({"qat": QAT}, 20000, 1200.0, 700.0, free_mib=7000.0)
    assert not any(r["fits"] for r in rows) and all(r["fits_load_only"] is False for r in rows) and nw.evaluate({"qat": QAT}, 20000, 1200.0, 700.0)[0]["fits"]


def test_the_12b_also_needs_big_free_blocks_so_compaction_is_repeated_and_the_numbers_are_recorded(tmp_path):
    """2026-10-09: three loads died on cudaMalloc with 12.7 GB MemFree but 6.1 GB in free blocks of 2 MB and up. The window repeats the compaction (sync, drop caches, compact) until the big-block
    total holds the smallest 12B, logs the figure each time and records it in the report; it still tries the load afterwards (the threshold is a hypothesis the first success calibrates)."""
    w, host, _ = make(tmp_path, sudo=True)
    host.compaction_heals_buddy = [FRAGMENTED_BUDDY, FRAGMENTED_BUDDY, HEALTHY_BUDDY]
    real = host.run

    def run(argv, timeout=60.0, mutating=True, env=None):
        r = real(argv, timeout, mutating, env)
        if argv[:1] == ["sudo"] and "compact_memory" in " ".join(argv) and host.compaction_heals_buddy:
            host.buddy = host.compaction_heals_buddy.pop(0)
        return r
    host.run = run
    assert w.run() == nw.EXIT_OK, w.outcome
    assert w.rec["frag_mib"][0] < 7426 <= w.rec["frag_mib"][-1] and sum("compact_memory" in c for c in host.joined()[:host.idx("systemd-run")]) == 3
    assert nw.high_order_mib(nw.bk.parse_buddyinfo(HEALTHY_BUDDY)) == pytest.approx((320 * 2 + 37 * 4 + 400 * 8 + 600 * 16) * 1.0)
    assert nw.high_order_mib({8: 10_000, 9: 1}) == 2.0 and nw.high_order_mib({}) == 0.0


def test_missing_files_inactive_brain_and_an_impossible_fit_are_refused_before_anything_stops(tmp_path):
    w, host, _ = make(tmp_path, models={})
    assert w.run() == nw.EXIT_REFUSED and "no 12B model file" in w.outcome and stopped_nothing(host)
    w, host, _ = make(tmp_path, active={nw.BRAIN: False, nw.KOKORO: True, nw.ROUTER: True, nw.ZOE_DATA: True})
    assert w.run() == nw.EXIT_REFUSED and "no live brain" in w.outcome and stopped_nothing(host)
    w, host, _ = make(tmp_path, base=-5000.0)                               # even every stopped unit freeing ALL it holds cannot fit the smallest set
    assert w.run() == nw.EXIT_REFUSED and "freed ALL" in w.outcome and stopped_nothing(host)
    w, host, _ = make(tmp_path)
    host.present.clear()                                                    # the llama-server binary is gone
    assert w.run() == nw.EXIT_REFUSED and "binary" in w.outcome and stopped_nothing(host)


# ── the window: sleep, load, jobs, wake ──────────────────────────────────────

def test_a_full_night_sleeps_in_order_runs_the_jobs_on_the_12b_and_wakes_in_the_owners_order(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--ctx", "32768"])
    assert w.run() == nw.EXIT_OK, w.outcome
    stops = [u for u in nw.STOP_ORDER if any(f"--user stop {u}" in c for c in host.joined())]
    assert stops == [nw.ZOE_DATA, nw.ROUTER, nw.KOKORO, nw.BRAIN]
    order = [host.idx(f"--user stop {u}") for u in stops]
    assert order == sorted(order)
    run12 = host.idx("systemd-run")
    assert order[-1] < host.idx("compact_memory", order[-1]) < run12        # the brain is gone and RAM is compacted BEFORE the 12B starts
    cmd = next(c for c in host.joined() if c.startswith("systemd-run"))
    assert "--unit=zoe-night-12b" in cmd and "--port 11500" in cmd and "--ctx-size 32768" in cmd and "--parallel 1" in cmd and "--cache-type-k q8_0" in cmd and "--host 127.0.0.1" in cmd
    assert "gemma-4-12b-it-qat-q4_0.gguf" in cmd and "--mmproj" not in cmd and "--property=MemorySwapMax=0" in cmd
    # the jobs: digest, dreaming, (night_mind skipped: not wired), in that order, each pointed at the 12B
    names = [j["name"] for j in host.jobs_run]
    assert names == ["night_digest.py", "zoe-nightly-dreaming.py", "zoe-nightly-dreaming.py"]        # the last is the compaction trigger, after the wake
    for j in host.jobs_run[:2]:
        assert j["env"]["GEMMA_SERVER_URL"] == "http://127.0.0.1:11500/v1" and j["env"]["ZOE_DIGEST_LLM_TIMEOUT_SCALE"] == "5"          # 1.5 x 11.4 / 4.2 tok/s
        assert j["env"]["MEMORY_DIGEST_MODEL"].endswith("q4_0.gguf")
    assert "--skip-compaction" in host.jobs_run[1]["argv"]
    # the 12B is unloaded, then the wake order is brain, kokoro, router, zoe-data
    assert host.idx("--user stop zoe-night-12b") < host.idx(f"--user start {nw.BRAIN}")
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    starts = [host.idx(f"--user start {u}") for u in nw.RESTORE_ORDER]
    assert starts == sorted(starts)
    # after zoe-data is back: the weekly compaction trigger (it needs zoe-data) runs, and nothing else
    assert host.jobs_run[-1]["argv"][-1] == "--only-compaction" and host.jobs_run[-1]["t"] > host.t - 1000 and host.idx(f"--user start {nw.ZOE_DATA}") < host.idx("--only-compaction")
    assert not cfg.marker.exists() and not (cfg.report_dir / "ALARM").exists() and w.lock_fd is None


def test_the_report_is_written_private_with_counts_and_no_job_output(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--ctx", "32768"])
    assert w.run() == nw.EXIT_OK
    md = next(cfg.report_dir.glob("*.md"))
    js = json.loads(md.with_suffix(".json").read_text())
    text = md.read_text()
    assert "secret household text" not in text and "secret household text" not in md.with_suffix(".json").read_text()
    assert "NIGHT_JOB night_digest.py ok" in md.with_suffix(".json").read_text()          # the counts line IS carried
    assert js["outcome"] == "ok" and js["exit"] == 0 and js["arith"]["chosen"] == "qat ctx 32768 KV q8_0" and js["speed"]["12B"]["decode_tps"] == 4.2
    assert {r["name"] for r in js["jobs"]} >= {"digest", "dreaming", "night_mind"} and any(r["status"] == "skipped" for r in js["jobs"] if r["name"] == "night_mind")
    assert all(r["tokens_predicted"] == 1000 for r in js["jobs"] if r["status"] == "ok" and r["backend"] == "12B")
    assert oct(md.stat().st_mode & 0o777) == "0o600" and oct(cfg.report_dir.stat().st_mode & 0o777) == "0o700"
    assert "Night window 2026-10-09" in text and "qat ctx 32768 KV q8_0" in text and "| digest | 12B | ran | ok |" in text


def test_only_the_units_that_were_active_before_are_stopped_and_woken(tmp_path):
    w, host, _ = make(tmp_path, active={nw.BRAIN: True, nw.KOKORO: True, nw.ROUTER: False, nw.ZOE_DATA: True})
    assert w.run() == nw.EXIT_OK
    assert not any(nw.ROUTER in c and (" stop " in c or " start " in c) for c in host.joined())
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ZOE_DATA]


def test_keep_zoe_data_leaves_it_up_and_is_refused_across_its_03_00_loop(tmp_path):
    w, host, _ = make(tmp_path, argv=["--keep-zoe-data"], start=at(2, 10))
    assert w.run() == nw.EXIT_REFUSED and "maintenance loop" in w.outcome and stopped_nothing(host)
    w, host, _ = make(tmp_path, argv=["--keep-zoe-data", "--cap-min", "40"], start=at(2, 10))
    assert w.run() == nw.EXIT_OK and not any(nw.ZOE_DATA in c and " stop " in c for c in host.joined())


def test_nothing_fits_after_the_stops_refuses_and_puts_everything_back_without_starting_the_12b(tmp_path):
    w, host, cfg = make(tmp_path, freed=0.5)                                # the units hold twice what they give back: the prediction passes, the measurement does not
    assert w.run() == nw.EXIT_REFUSED and "no lever set fits" in w.outcome
    assert not any(c.startswith("systemd-run") for c in host.joined())
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA] and not cfg.marker.exists()


def test_a_refused_window_still_runs_the_dreaming_on_the_4b_because_the_timer_it_replaced_is_disabled(tmp_path):
    w, host, _ = make(tmp_path, freed=0.5)
    assert w.run() == nw.EXIT_REFUSED
    ran = {j["name"]: j for j in host.jobs_run}
    assert "zoe-nightly-dreaming.py" in ran and ran["zoe-nightly-dreaming.py"]["env"]["GEMMA_SERVER_URL"] == "http://127.0.0.1:11434/v1"
    assert "--skip-compaction" not in ran["zoe-nightly-dreaming.py"]["argv"]                # zoe-data is up: the full script, compaction trigger included
    assert "night_digest.py" not in ran or ran["night_digest.py"]["env"]["GEMMA_SERVER_URL"].endswith(":11434/v1")


def test_a_job_that_fails_on_the_12b_runs_again_on_the_4b_and_the_digest_only_when_the_03_00_loop_was_missed(tmp_path):
    w, host, _ = make(tmp_path, start=at(2, 50), job_rc={"night_digest.py": [1, 0]}, job_s=1500.0)           # down across 03:00: zoe-data's own loop will not run tonight
    rc = w.run()
    runs = [(j["name"], j["env"]["GEMMA_SERVER_URL"]) for j in host.jobs_run]
    assert ("night_digest.py", "http://127.0.0.1:11500/v1") in runs and ("night_digest.py", "http://127.0.0.1:11434/v1") in runs
    assert rc == nw.EXIT_OK                                                                              # covered by the 4B fallback: the night is not a failure
    w2, host2, _ = make(tmp_path, start=at(2, 5), job_rc={"night_digest.py": 1}, job_s=60.0, argv=["--anytime"])
    w2.run()
    assert [j["env"]["GEMMA_SERVER_URL"] for j in host2.jobs_run if j["name"] == "night_digest.py"] == ["http://127.0.0.1:11500/v1"]
    assert any("will run it" in n for n in w2.rec["notes"])                                              # restored before 03:00: zoe-data's loop still fires tonight


def test_a_job_that_fails_everywhere_makes_the_exit_code_5_but_the_box_is_back(tmp_path):
    w, host, _ = make(tmp_path, job_rc={"zoe-nightly-dreaming.py": 1})
    assert w.run() == nw.EXIT_JOBS_FAILED
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_no_fallback_flag_and_the_night_mind_command_are_honoured(tmp_path):
    w, host, _ = make(tmp_path, argv=["--no-fallback", "--night-mind-cmd", "python /x/night_mind.py --model-url {model_url_v1} --user demo"], job_rc={"night_digest.py": 1})
    assert w.run() == nw.EXIT_JOBS_FAILED
    nm = next(j for j in host.jobs_run if j["name"] == "night_mind.py")
    assert nm["argv"][1:] == ["/x/night_mind.py", "--model-url", "http://127.0.0.1:11500/v1", "--user", "demo"]
    assert [j["env"]["GEMMA_SERVER_URL"] for j in host.jobs_run if j["name"] == "night_digest.py"] == ["http://127.0.0.1:11500/v1"]


def test_memory_below_the_floor_after_the_12b_loads_aborts_and_restores(tmp_path):
    w, host, _ = make(tmp_path, llm_cost=10500.0)                           # leaves 670 MiB: under the 1,200 floor
    assert w.run() == nw.EXIT_ABORTED and "floor" in w.outcome
    assert not host.jobs_run or host.jobs_run[0]["name"] != "night_digest.py"
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_job_that_pushes_memory_under_the_floor_is_killed_aborts_and_restores(tmp_path):
    w, host, _ = make(tmp_path)
    host.job_mem_drop = 9000.0
    assert w.run() == nw.EXIT_ABORTED and "floor" in w.outcome
    assert any(j["status"] == "killed" for j in w.jobs)
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def _dip_in_jobs(host, *, to_mib, until_s=None):
    """While a job runs, MemAvailable reads ``to_mib`` (until ``until_s`` seconds after the job's first sample, or for good)."""
    real, st = host.mem_available_mb, {"t0": None}

    def mem(path):
        m = real(path)
        if getattr(host, "in_job", False):
            st["t0"] = host.t if st["t0"] is None else st["t0"]
            if until_s is None or host.t - st["t0"] < until_s:
                return to_mib
        return m
    host.mem_available_mb = mem


def test_a_transient_dip_under_the_floor_is_waited_out_not_aborted(tmp_path):
    """2026-10-29 / 10-30: omi_day_review was killed at 1,156 and 1,193 MiB against a 1,200 floor and the night ended. A dip that recovers inside the grace carries on."""
    w, host, _ = make(tmp_path)
    _dip_in_jobs(host, to_mib=1000.0, until_s=30.0)
    assert w.run() == nw.EXIT_OK, w.outcome
    msgs = [e["msg"] for e in w.rec["events"]]
    assert any("floor: largest resident programs" in m and "waiting up to" in m for m in msgs) and any("back to" in m and "carrying on" in m for m in msgs)
    assert not any(j["status"] == "killed" for j in w.jobs)


def test_a_dip_that_does_not_recover_inside_the_grace_still_aborts_and_restores(tmp_path):
    w, host, _ = make(tmp_path)
    _dip_in_jobs(host, to_mib=1000.0)                                          # negative control: the same dip, never recovering
    assert w.run() == nw.EXIT_ABORTED and "still under it" in w.outcome
    assert any(j["status"] == "killed" for j in w.jobs)
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_fall_under_the_hard_floor_aborts_at_once_without_waiting(tmp_path):
    w, host, _ = make(tmp_path)
    _dip_in_jobs(host, to_mib=nw.FLOOR_HARD_FRACTION * 1200.0 - 50.0)
    assert w.run() == nw.EXIT_ABORTED and "hard floor" in w.outcome
    assert not any("waiting up to" in e["msg"] for e in w.rec["events"] if "floor" in e["msg"] and "carrying" not in e["msg"])


def _lane_probe(host, lane_path, seen):
    """Record, at every job start, whether a second process could take the test lane (False = the window holds it)."""
    real = host.run_watched

    def run_watched(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        fd = os.open(lane_path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen.append(True)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            seen.append(False)
        finally:
            os.close(fd)
        return real(argv, timeout, env, tick, log_path, interval)
    host.run_watched = run_watched


def test_the_window_holds_the_test_lane_while_the_jobs_run_and_frees_it_at_the_end(tmp_path):
    """Agents run tests under `flock -x /tmp/zoe-test-lane.lock`; nothing made the window hold it, so tests ran beside the 12B."""
    w, host, cfg = make(tmp_path)
    seen: "list[bool]" = []
    _lane_probe(host, cfg.test_lane_path, seen)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert seen and not any(seen)                                              # no one else could take the lane during any job
    fd = os.open(cfg.test_lane_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)                         # and it is free again after the run
    finally:
        os.close(fd)


def test_without_the_hold_the_lane_would_be_free_during_the_jobs_negative_control(tmp_path):
    w, host, cfg = make(tmp_path)
    seen: "list[bool]" = []
    _lane_probe(host, str(tmp_path / "other.lock"), seen)                      # probing a lane the window does not hold: the probe itself can see "free"
    assert w.run() == nw.EXIT_OK and seen and all(seen)


def test_a_running_test_is_waited_for_then_the_window_goes_on_without_the_lane(tmp_path):
    w, host, cfg = make(tmp_path)
    held = os.open(cfg.test_lane_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert w.run() == nw.EXIT_OK, w.outcome                                # a held lane never loses the night
    finally:
        os.close(held)
    msgs = [e["msg"] for e in w.rec["events"]]
    assert any("waiting up to" in m and "test lane" in m for m in msgs) and any("going on without the lane" in m for m in msgs)
    # and it is released the moment the test leaves
    w2, host2, cfg2 = make(tmp_path)
    held2 = os.open(cfg2.test_lane_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(held2, fcntl.LOCK_EX)
    real_sleep, n = host2.sleep, {"n": 0}

    def sleep(sec):
        n["n"] += 1
        if n["n"] >= 2:
            fcntl.flock(held2, fcntl.LOCK_UN)
        real_sleep(sec)
    host2.sleep = sleep
    try:
        assert w2.run() == nw.EXIT_OK, w2.outcome
    finally:
        os.close(held2)
    assert any("test lane held" in e["msg"] for e in w2.rec["events"])


def test_a_lane_teardown_error_never_skips_the_brain_locks_release(tmp_path, monkeypatch):
    """Cross-review (#2244): release_lock freed the test lane first; an error there skipped the brain lock's release."""
    w, host, cfg = make(tmp_path)
    w.take_lock()
    w.hold_test_lane()
    assert w.lock_fd is not None and w.test_lane_fd is not None
    real, lane = nw.fcntl.flock, w.test_lane_fd

    def flaky(fd, op):
        if op == nw.fcntl.LOCK_UN and fd == lane:
            raise OSError(5, "I/O error")
        return real(fd, op)
    monkeypatch.setattr(nw.fcntl, "flock", flaky)
    w.release_lock()                                                             # must not raise
    assert w.test_lane_fd is None and w.lock_fd is None                          # the brain lock went too


def test_a_lane_that_cannot_be_locked_never_costs_the_night(tmp_path, monkeypatch):
    w, host, cfg = make(tmp_path)

    def enolck(fd, op):
        raise OSError(37, "No locks available")
    monkeypatch.setattr(nw.fcntl, "flock", enolck)
    w.hold_test_lane()                                                           # an OSError other than BlockingIOError: logged, not raised
    assert w.test_lane_fd is None and any("cannot be locked" in e["msg"] for e in w.rec["events"])


def test_the_floor_grace_never_runs_past_the_restore_reserve(tmp_path):
    w, host, _ = make(tmp_path)
    w.cap_min = w.cfg.reserve_min + 0.05                                         # 3 s of usable time left
    w.t0 = host.mono()
    host.mem_available_mb = lambda _p: 1000.0
    before = host.t
    with pytest.raises(nw.Aborted):
        w.floor_dip(1000.0)
    assert host.t - before < 10.0                                               # not the full 120 s grace


def test_a_retry_whose_room_is_spent_by_the_stop_and_compaction_is_not_started(tmp_path):
    w, host, cfg = make(tmp_path, llm_dies_first=1)
    real_sleep = host.sleep

    def sleep(sec):
        real_sleep(sec + (3000.0 if sec == 3.0 else 0.0))                          # the settle after the compaction eats the room
    host.sleep = sleep
    assert w.run() == nw.EXIT_ABORTED
    assert len(twelve_b_starts(host)) == 1 and any("no room left for attempt 2" in e["msg"] for e in w.rec["events"])
    assert json.loads(w.failures_path.read_text())["count"] == 1
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_the_hard_cap_keeps_a_late_job_from_starting_and_the_wake_still_happens(tmp_path):
    w, host, _ = make(tmp_path, job_s=52 * 60.0)
    w.run()
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    on12 = [j for j in w.jobs if j["backend"] == "12B" and j["status"] != "skipped"]      # (the absent optional scripts are plain skips)
    assert on12[0]["status"] == "ok" and on12[1]["status"] == "no time" and "no time left" in on12[1]["notes"][0]          # 52 min used: dreaming could not start inside the cap
    for j in host.jobs_run:                                                                                            # and every 4B fallback is bounded by the voice gate
        if j["env"]["GEMMA_SERVER_URL"].endswith(":11434/v1"):
            assert j["timeout"] <= (250 - (time.localtime(j["t"]).tm_hour * 60 + time.localtime(j["t"]).tm_min)) * 60 + 60


def test_a_requested_job_that_never_ran_for_lack_of_time_is_not_a_success(tmp_path):
    """Greptile 1929: 'no time left' shared the status of the intentionally absent night-mind script, and the final check accepted both: --no-fallback + a slow digest exited 0 with dreaming unrun."""
    w, host, _ = make(tmp_path, argv=["--no-fallback"], job_s=52 * 60.0)
    assert w.run() == nw.EXIT_JOBS_FAILED
    assert [j["status"] for j in w.jobs if j["backend"] == "12B" and j["status"] != "skipped"][:2] == ["ok", "no time"]
    w2, _, _ = make(tmp_path, job_s=60.0)
    assert w2.run() == nw.EXIT_OK and any(j["name"] == "night_mind" and j["status"] == "skipped" for j in w2.jobs)        # the absent optional script stays a plain skip


def test_a_refused_window_runs_no_fallback_job_without_the_lock_or_while_the_box_is_busy(tmp_path):
    """Greptile 1929: a refusal (lock held, nightly job / training running) still set restore_ok and ran dreaming on the live 4B WITHOUT owning the lock or idle checks."""
    w, host, cfg = make(tmp_path, start=at(3, 16))                       # the last slot: the fallback question is asked now (with a retry ahead it is deferred, below)
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert w.run() == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    assert host.jobs_run == [] and stopped_nothing(host) and any("lock is held" in n for n in w.rec["notes"])
    (tmp_path / "b").mkdir()
    w2, host2, cfg2 = make(tmp_path / "b", start=at(3, 16))
    host2.files[cfg2.training_lock] = str(os.getpid())                                      # LoRA training holds its lock (this pid is alive)
    host2.present.add(f"/proc/{os.getpid()}")
    assert w2.run() == nw.EXIT_REFUSED and host2.jobs_run == [] and w2.lock_fd is None
    (tmp_path / "c").mkdir()
    w3, host3, _ = make(tmp_path / "c", panel_busy=True, start=at(3, 16))
    w3.cfg.max_load_failures = 0                                                            # the load-failure breaker refuses; the panel is mid-conversation: no fallback either
    assert w3.run() == nw.EXIT_REFUSED and host3.jobs_run == []
    (tmp_path / "d").mkdir()
    w4, host4, _ = make(tmp_path / "d", start=at(3, 16))                                     # the LAST slot (no retry ahead)
    w4.cfg.max_load_failures = 0                                                            # same refusal, idle box, lock free: the 4B fallback is still wanted, and it runs under the lock
    assert w4.run() == nw.EXIT_REFUSED and {j["name"] for j in host4.jobs_run} >= {"zoe-nightly-dreaming.py"} and w4.lock_fd is None
    # ... but with a retry slot still ahead the same refusal runs NOTHING: fallbacks (and the stages behind them) would keep the unit active across the slot and the
    # retry would be lost (review on #2778, 2026-12-07). Control: the w4 run above, identical but for the hour, does run them.
    (tmp_path / "e").mkdir()
    w5, host5, _ = make(tmp_path / "e", start=at(2, 0))
    w5.cfg.max_load_failures = 0
    assert w5.run() == nw.EXIT_REFUSED and host5.jobs_run == [] and w5.restore_ok is None
    assert any("deferred to the next retry slot" in n for n in w5.rec["notes"])


def test_the_speed_probe_is_watched_so_a_stuck_first_request_cannot_keep_the_brain_down(tmp_path):
    """Greptile 1929: probe_speed blocked in Host.run for up to 900 s with no memory-floor or cap check."""
    w, host, _ = make(tmp_path, probe_hang_drop=9000.0)
    assert w.run() == nw.EXIT_ABORTED and "floor" in w.outcome
    assert host.watched_timeouts and wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA] and not any(j["env"]["GEMMA_SERVER_URL"].endswith(":11500/v1") for j in host.jobs_run)
    (tmp_path / "b").mkdir()
    w2, host2, _ = make(tmp_path / "b")
    w2.cap_min = 40.0
    host2.t += (40 - w2.cfg.reserve_min) * 60.0 - 600.0                                      # 600 s left before the restore reserve
    assert w2.probe_speed("12B")["decode_tps"] == 4.2
    curl = next(a for a, _m in host2.cmds if a[0] == "curl" and a[-1].endswith("/v1/chat/completions"))
    assert int(curl[curl.index("-m") + 1]) == 600 and host2.watched_timeouts[0] == pytest.approx(610.0)        # bounded by the time left, not a flat 900 s
    (tmp_path / "c").mkdir()
    w3, host3, _ = make(tmp_path / "c")
    w3.cap_min = 40.0
    host3.t += 40 * 60.0 - 30                                                                # nothing left before the restore reserve: no probe at all
    assert w3.probe_speed("12B") == {} and not host3.watched_timeouts


def test_any_exception_still_restores_everything(tmp_path):
    w, host, cfg = make(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("the job runner exploded")
    host.run_watched = boom
    assert w.run() == nw.EXIT_ABORTED and "exploded" in w.outcome
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA] and not cfg.marker.exists()
    assert host.idx("--user stop zoe-night-12b") < host.idx(f"--user start {nw.BRAIN}")


def test_the_12b_failing_to_start_aborts_and_restores(tmp_path):
    w, host, _ = make(tmp_path, fail_run=("systemd-run",))
    assert w.run() == nw.EXIT_ABORTED and "could not start" in w.outcome
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_the_wake_runs_the_cold_start_helper_before_the_brain_start_when_the_unit_lacks_the_drop_in(tmp_path):
    """No cold-start drop-in installed (the fake's LIVE_UNIT has none): the wake runs brain_cold_start.sh itself, BEFORE ``systemctl start llama-server``."""
    w, host, _ = make(tmp_path)
    assert w.run() == nw.EXIT_OK
    helper = [c for c in host.joined() if c.startswith("bash ") and c.endswith("brain_cold_start.sh")]
    assert helper and helper[0] == f"bash {nw.COLD_START_HELPER}"
    assert host.idx("brain_cold_start.sh") < host.idx(f"--user start {nw.BRAIN}") < host.idx(f"--user start {nw.KOKORO}")


def test_the_wake_leaves_the_cold_start_to_the_unit_when_the_drop_in_is_installed(tmp_path):
    """Negative control for the test above: with the helper wired as the unit's ExecStartPre the window must NOT run it a second time."""
    w, host, _ = make(tmp_path)
    real = host.run

    def with_drop_in(argv, timeout=60.0, mutating=True, env=None):
        if argv[:5] == ["systemctl", "--user", "show", "-p", "ExecStartPre"] and argv[-1] == nw.BRAIN:
            return bk.Result(0, LOADED_PRE)
        return real(argv, timeout, mutating, env)
    host.run = with_drop_in
    assert w.run() == nw.EXIT_OK
    assert not any("brain_cold_start.sh" in c for c in host.joined() if c.startswith("bash "))
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


LOADED_PRE = ("ExecStartPre={ path=/bin/bash ; argv[]=/bin/bash /home/zoe/assistant/scripts/maintenance/brain_cold_start.sh ; ignore_errors=yes ; "
              "start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }\n")


@pytest.mark.parametrize("cat_out,show", [
    (LIVE_UNIT + "# ExecStartPre=-/bin/bash %h/assistant/scripts/maintenance/brain_cold_start.sh\n", bk.Result(0, "ExecStartPre=\n")),                   # only a COMMENT mentions it
    (LIVE_UNIT + "ExecStartPre=-/bin/bash %h/assistant/scripts/maintenance/brain_cold_start.sh\n", bk.Result(0, "ExecStartPre=\n")),                    # on disk but not loaded (no daemon-reload), or reset by a later drop-in
    (LIVE_UNIT + "ExecStartPre=-/bin/bash %h/assistant/scripts/maintenance/brain_cold_start.sh\n", bk.Result(1, "Failed to connect to bus")),         # the loaded state cannot be read
], ids=["comment-only", "on-disk-not-loaded", "show-fails"])
def test_the_wake_trusts_the_loaded_unit_not_the_files_on_disk(tmp_path, cat_out, show):
    """Review: `systemctl cat` prints comments and drop-ins that are not loaded yet; only `show -p ExecStartPre` says what the next start will run. In all three cases
    the unit will NOT run the helper, so the window must (negative control for the 'drop-in installed' test above, which answers `show` with the loaded line)."""
    w, host, _ = make(tmp_path)
    real = host.run

    def answer(argv, timeout=60.0, mutating=True, env=None):
        if argv[:5] == ["systemctl", "--user", "show", "-p", "ExecStartPre"]:
            return show
        if argv[:3] == ["systemctl", "--user", "cat"] and argv[-1] == nw.BRAIN:
            return bk.Result(0, cat_out)
        return real(argv, timeout, mutating, env)
    host.run = answer
    assert w.run() == nw.EXIT_OK
    assert f"bash {nw.COLD_START_HELPER}" in host.joined()
    assert host.idx("brain_cold_start.sh") < host.idx(f"--user start {nw.BRAIN}")


def test_a_cold_start_helper_that_errors_never_stops_the_brain_from_being_started(tmp_path):
    w, host, _ = make(tmp_path, fail_run=("brain_cold_start.sh",))
    assert w.run() == nw.EXIT_OK
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_the_marker_lists_each_unit_before_it_is_stopped(tmp_path):
    w, host, cfg = make(tmp_path)
    seen = []
    real = host.run

    def spy(argv, timeout=60.0, mutating=True, env=None):
        if argv[:3] == ["systemctl", "--user", "stop"] and argv[-1] in nw.HEALTH:
            seen.append((argv[-1], json.loads(cfg.marker.read_text())["stopped"]))
        return real(argv, timeout, mutating, env)
    host.run = spy
    w.run()
    assert [(u, u in lst) for u, lst in seen[:len(nw.STOP_ORDER)]] == [(u, True) for u in nw.STOP_ORDER]
    assert [(u, u in lst) for u, lst in seen[len(nw.STOP_ORDER):]] == [(nw.KOKORO, True)], "the only later stop is the restore's explicit speech stop (2026-12-01), still listed in the marker"


# ── the 12B that will not load ───────────────────────────────────────────────

def test_a_12b_that_dies_loading_is_diagnosed_restored_and_the_jobs_fall_back_to_the_4b(tmp_path):
    w, host, cfg = make(tmp_path, llm_dies=True)
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome and "cuda_alloc" in w.outcome
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA] and "NIGHT LOST" in (cfg.report_dir / "ALARM").read_text()     # the restore was clean; the night was not
    diag = w.rec["load_diagnosis"]
    assert any("cudaMalloc failed" in ln for ln in diag["lines"]) and "free blocks of 2 MB" in diag["ram"] and "prompt text" not in json.dumps(w.rec)
    ran = [(j["name"], j["env"]["GEMMA_SERVER_URL"][-9:]) for j in host.jobs_run]
    assert ("zoe-nightly-dreaming.py", ":11434/v1") in ran                                  # the night's dreaming still happens, on the 4B, after the wake
    assert json.loads(w.failures_path.read_text())["count"] == 1


def twelve_b_starts(host):
    return [i for i, c in enumerate(host.joined()) if c.startswith("systemd-run") and "--unit=zoe-night-12b" in c]


def ran_on_the_12b(host):
    return [j["name"] for j in host.jobs_run if j["env"].get("GEMMA_SERVER_URL", "").endswith(":11500/v1")]


def test_a_failed_12b_start_gets_one_compact_and_restart_inside_the_cap_and_the_night_runs(tmp_path):
    """Open problem 2026-10-11 'Night window load': a cudaMalloc / NvMap OOM at the start ended the window and the night ran nothing. The first start dies, the failed server is
    stopped, memory is compacted, the second start loads, the jobs run on the 12B and the night counts as a LOADED window (the failure count is not bumped by the first attempt)."""
    w, host, cfg = make(tmp_path, llm_dies_first=1)
    assert w.run() == nw.EXIT_OK, w.outcome
    first, second = twelve_b_starts(host)
    stop = host.idx("--user stop zoe-night-12b", first)
    assert first < stop < host.idx("compact_memory", stop) < second                        # stop the failed server, THEN compact, THEN start again
    assert len(twelve_b_starts(host)) == 2 and host.count("compact_memory") >= 1
    assert "zoe-nightly-dreaming.py" in ran_on_the_12b(host)                               # the jobs ran on the 12B
    assert json.loads(w.failures_path.read_text())["count"] == 0                           # record_load(True): the night loaded
    assert w.rec["load_retry"]["loaded"] and "cuda_alloc" in w.rec["load_retry"]["first_failure"]
    assert not (cfg.report_dir / "ALARM").exists() and not w.night_lost
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_two_failed_12b_starts_restore_run_no_12b_job_write_the_alarm_and_log_night_lost(tmp_path):
    logged = []
    w, host, cfg = make(tmp_path, llm_dies_first=3)
    w.log = logged.append
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome
    assert len(twelve_b_starts(host)) == nw.LOAD_MAX_ATTEMPTS == 3                          # two retries, never a fourth start
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA] and not cfg.marker.exists()
    assert ran_on_the_12b(host) == []                                                       # nothing ran on the 12B (the 4B fallbacks after the wake are the old behaviour)
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "NIGHT LOST" in alarm and "run t1" in alarm and "cuda_alloc" in alarm and "night-window.md" in alarm
    assert any(m.startswith("NIGHT LOST:") for m in logged) and w.rec["night_lost"]
    assert json.loads(w.failures_path.read_text())["count"] == 1                            # ONE failed window, not one per attempt
    assert host.idx("--user stop zoe-night-12b") < host.idx(f"--user start {nw.BRAIN}")


def test_2026_11_02_a_second_failed_start_no_longer_loses_the_night_the_third_loads_with_fewer_gpu_layers(tmp_path):
    """11-02: attempts 1 and 2 both died on cudaMalloc / NvMap error 12 and the night was lost (dreaming ran on the 4B). Attempt 3 now runs, with the GPU layer count dropped."""
    w, host, cfg = make(tmp_path, llm_dies_first=2)
    assert w.run() == nw.EXIT_OK, w.outcome
    starts = [host.joined()[i] for i in twelve_b_starts(host)]
    assert len(starts) == 3
    ngl = [re.search(r"--n-gpu-layers (\d+)", c).group(1) for c in starts]
    assert ngl == ["34", "34", str(34 - nw.LOAD_LAST_RESORT_NGL_DROP)]                      # only the last resort sheds layers
    assert host.count("compact_memory") >= 2 and w.load_ok and not w.night_lost and not (cfg.report_dir / "ALARM").exists()
    assert w.rec["load_retry"]["loaded"] and w.rec["load_retry"]["attempts"] == 3 and w.rec["arith"]["ngl_used"] == 28
    assert "zoe-nightly-dreaming.py" in ran_on_the_12b(host)
    assert json.loads(w.failures_path.read_text())["count"] == 0
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_12b_that_loads_first_time_runs_no_extra_compaction_and_no_second_start(tmp_path):
    w, host, cfg = make(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    (start,) = twelve_b_starts(host)
    assert not any("compact_memory" in c for c in host.joined()[start:host.idx("--user stop zoe-night-12b", start)])      # none between the start and the end-of-night unload
    assert "load_retry" not in w.rec and not w.night_lost and not (cfg.report_dir / "ALARM").exists()


def test_no_second_attempt_when_the_cap_has_no_room_for_it_but_the_night_is_still_reported_lost(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--cap-min", "15"], llm_dies_first=1)                # 15 min cap - 12 min restore reserve = 3 min: under the retry's 5.5 min
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome
    assert len(twelve_b_starts(host)) == 1 and any("no room for attempt 2" in e["msg"] for e in w.rec["events"])
    assert "NIGHT LOST" in (cfg.report_dir / "ALARM").read_text() and json.loads(w.failures_path.read_text())["count"] == 1
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


@pytest.mark.parametrize("kw", [
    {"llm_dies_first": 1, "start_refused_from": 2},      # attempt 1 dies loading, the retry's systemd-run is refused (an Aborted, not a LoadFailed)
    {"start_refused_from": 1},                           # attempt 1's own systemd-run is refused: no retry, still no 12B all night
])
def test_a_night_with_no_load_leaves_the_alarm_whatever_shape_the_failure_takes(tmp_path, kw):
    """Review (Codex P2, Greptile P1) on #1992: only a final LoadFailed set night_lost, so a refused start left no morning ALARM (and the clean restore had deleted any older one)."""
    w, host, cfg = make(tmp_path, **kw)
    assert w.run() == nw.EXIT_ABORTED and "could not start" in w.outcome
    assert ran_on_the_12b(host) == []
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "NIGHT LOST" in alarm and "could not start" in alarm and "run t1" in alarm
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    assert json.loads(w.failures_path.read_text())["count"] == 1                           # a failed window for the breaker, recorded exactly once


def test_nights_that_never_start_the_12b_trip_the_load_failure_breaker(tmp_path):
    """Review (Codex P2, round 3) on #1992: a refused first systemd-run raised before any record_load, so repeated nights that never started the 12B left the breaker untouched."""
    for _ in (1, 2):
        w, host, cfg = make(tmp_path, start_refused_from=1)
        assert w.run() == nw.EXIT_ABORTED
    w3, host3, _ = make(tmp_path)
    assert w3.run() == nw.EXIT_REFUSED and "failed to load on the last 2 windows" in w3.outcome and stopped_nothing(host3)


def test_a_lost_alarm_is_not_raised_when_the_12b_loaded_and_a_job_then_failed(tmp_path):
    w, host, cfg = make(tmp_path, job_rc={"*": 1})
    w.run()
    assert w.load_ok and not w.night_lost and not (cfg.report_dir / "ALARM").exists()


def test_the_night_lost_alarm_is_appended_to_a_failed_restores_alarm_not_replacing_it(tmp_path):
    w, host, cfg = make(tmp_path, llm_dies=True, unhealthy=(nw.KOKORO,))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "RESTORE FAILED" in alarm and nw.KOKORO in alarm and "NIGHT LOST" in alarm


def test_after_two_failed_loads_on_a_boot_a_timer_run_refuses_before_stopping_anything_until_retry_or_reboot(tmp_path):
    for night in (1, 2):
        w, host, cfg = make(tmp_path, llm_dies=True)
        assert w.run() == nw.EXIT_ABORTED, night
    w3, host3, _ = make(tmp_path, start=at(3, 16))                                           # the last slot: no retry ahead, so the fallback runs now
    assert w3.run() == nw.EXIT_REFUSED and "failed to load on the last 2 windows" in w3.outcome and stopped_nothing(host3)
    assert any(j["name"] == "zoe-nightly-dreaming.py" for j in host3.jobs_run)               # refused, but the dreaming it replaced still runs on the 4B
    w4, host4, _ = make(tmp_path, argv=["--retry-load"])
    assert w4.run() == nw.EXIT_OK and json.loads(w4.failures_path.read_text())["count"] == 0   # a success resets the count
    for _ in (1, 2):
        make(tmp_path, llm_dies=True)[0].run()
    w5, host5, _ = make(tmp_path, boot_id="boot-2")
    assert w5.run() == nw.EXIT_OK                                                             # a reboot resets it too


def test_the_trial_still_measures_the_4b_when_the_12b_will_not_load_and_says_so(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--trial"], start=at(3, 5), llm_dies=True)
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome
    t = w.rec["trial"]
    assert t["12B"]["load_failed"] and t["4B@32k"]["pass"] == 1 and any("zoe-night-4b32k" in c for c in host.joined() if c.startswith("systemd-run"))
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    assert "did not load" in next(cfg.report_dir.glob("*-trial*.md")).read_text()


def test_nvmaps_own_largest_block_is_read_logged_and_recorded_without_blocking_the_attempt(tmp_path):
    assert nw.parse_nvmap_free_mib("Max allocatable IOVMM memory: 2339717120 bytes\n") == pytest.approx(2231.3, abs=0.1) and nw.parse_nvmap_free_mib("") is None
    w, host, _ = make(tmp_path, nvmap_mib=6100.0)                           # 2026-10-09 hypothesis: a buffer larger than NvMap's largest block cannot be allocated
    assert w.run() == nw.EXIT_OK                                            # still tried (it is a hypothesis, not a gate) and the figure is in the report
    assert w.rec["nvmap_max_alloc_mib"] == 6100 and any("LESS than the model buffer" in e["msg"] for e in w.rec["events"])
    w2, host2, _ = make(tmp_path, nvmap_mib=12000.0, sudo=False)
    assert w2.run() == nw.EXIT_OK and w2.rec["nvmap_max_alloc_mib"] is None
    w3, _, _ = make(tmp_path, llm_dies=True)
    w3.run()
    assert "NvMap largest allocatable block 12000 MiB" in w3.rec["load_diagnosis"]["ram"]


def test_unified_memory_is_an_env_lever_on_the_12b_only_default_on_for_a_jetson(tmp_path, monkeypatch):
    """2026-10-09: the 12B's one 6,637 MiB weight buffer is refused by cudaMalloc with 4-5 GB spare; GGML_CUDA_ENABLE_UNIFIED_MEMORY=1 makes ggml use cudaMallocManaged."""
    lv = nw.Levers("qat", 16384, "q8_0")
    on = nw.llm_spec(PARKED, nw.NightCfg(unified=True), lv)
    off = nw.llm_spec(PARKED, nw.NightCfg(unified=False), lv)
    assert on["env"]["GGML_CUDA_ENABLE_UNIFIED_MEMORY"] == "1" and "GGML_CUDA_ENABLE_UNIFIED_MEMORY" not in off["env"]
    assert on["env"]["LD_LIBRARY_PATH"] == off["env"]["LD_LIBRARY_PATH"]                       # nothing else about the environment changes
    assert "--batch-size" in on["argv"] and on["argv"][on["argv"].index("--ubatch-size") + 1] == "128"       # June's small compute buffer stays
    assert "GGML_CUDA_ENABLE_UNIFIED_MEMORY" not in nw.clone4_spec(LIVE_UNIT, nw.NightCfg(unified=True))["env"]   # the 4B at 32k is exactly the live brain's setup
    assert nw.configure(nw.build_parser().parse_args(["--no-unified"]), nw.NightCfg(unified=True)).unified is False
    assert nw.configure(nw.build_parser().parse_args([]), nw.NightCfg(unified=True)).unified is True
    w, host, _ = make(tmp_path, cfg_kw={"unified": True})
    assert w.run() == nw.EXIT_OK
    assert "--setenv=GGML_CUDA_ENABLE_UNIFIED_MEMORY=1" in next(c for c in host.joined() if "zoe-night-12b" in c and c.startswith("systemd-run"))
    assert w.rec["arith"]["unified_memory"] is True and w.rec["arith"]["load_s"] >= 0 and any("UNIFIED_MEMORY=1 (set" in e["msg"] for e in w.rec["events"])
    w2, host2, _ = make(tmp_path, argv=["--no-unified"], cfg_kw={"unified": True})
    w2.run()
    assert "UNIFIED_MEMORY" not in next(c for c in host2.joined() if "zoe-night-12b" in c and c.startswith("systemd-run")) and w2.rec["arith"]["unified_memory"] is False


def test_ngl_nomlock_and_fit_are_levers_that_change_only_their_flag():
    base = nw.llm_spec(PARKED, nw.NightCfg(binary=None, ngl=None, mlock=True), nw.Levers("qat", 32768, "q8_0"))["argv"]
    ngl = nw.llm_spec(PARKED, nw.NightCfg(binary=None, ngl=28), nw.Levers("qat", 32768, "q8_0"))["argv"]
    assert ngl[ngl.index("--n-gpu-layers") + 1] == "28" and base[base.index("--n-gpu-layers") + 1] == "99"
    assert "--mlock" not in nw.llm_spec(PARKED, nw.NightCfg(binary=None, mlock=False), nw.Levers("qat", 32768, "q8_0"))["argv"] and "--mlock" in base
    nolock = nw.llm_spec(PARKED, nw.NightCfg(mlock=False), nw.Levers("qat", 32768, "q8_0"))["argv"]          # the default b11194 build: no lock flag at all
    assert "--load-mode" not in nolock and "--mlock" not in nolock
    args = nw.build_parser().parse_args(["--ngl", "30", "--no-mlock", "--fit-off", "--retry-load"])
    cfg = nw.configure(args, nw.NightCfg())
    assert (cfg.ngl, cfg.mlock, cfg.fit_off, cfg.retry_load) == (30, False, True, True)
    assert nw.configure(nw.build_parser().parse_args(["--fit-default"]), nw.NightCfg()).fit_off is False


def test_the_12b_runs_without_mlock_by_default_and_mlock_is_opt_in(monkeypatch):
    """2026-10-11: mmap+mlock + ngl 34 OOMed 3 of 5 loads (even right after drop_caches); without the lock it loaded first try and decoded faster (6.96 / 201 tok/s)."""
    monkeypatch.delenv("NIGHT_MLOCK", raising=False)
    assert nw.NightCfg().mlock is False
    plain = nw.configure(nw.build_parser().parse_args([]), nw.NightCfg())
    assert plain.mlock is False
    a = nw.llm_spec(PARKED, plain, nw.Levers("qat", 8192, "q8_0"))["argv"]
    assert "--mlock" not in a and "--load-mode" not in a                       # the default window command carries no lock flag at all
    opted = nw.configure(nw.build_parser().parse_args(["--mlock"]), nw.NightCfg())
    assert opted.mlock is True and "--load-mode" in nw.llm_spec(PARKED, opted, nw.Levers("qat", 8192, "q8_0"))["argv"]
    assert nw.configure(nw.build_parser().parse_args(["--mlock", "--no-mlock"]), nw.NightCfg()).mlock is False      # --no-mlock still wins


def test_the_night_mind_entry_point_is_used_as_soon_as_it_exists_with_the_served_context_and_speed(tmp_path):
    script = tmp_path / "zoe-night-mind.py"
    script.write_text("# stand-in")
    w, host, _ = make(tmp_path, argv=["--ctx", "32768"], cfg_kw={"night_mind_script": script})
    assert w.run() == nw.EXIT_OK, w.outcome
    nm = next(j for j in host.jobs_run if j["name"] == "zoe-night-mind.py")
    assert nm["argv"][2:] == ["--model-url", "http://127.0.0.1:11500/v1", "--ctx-tokens", "32768", "--all-members", "--mode", "enforce", "--decode-tok-s", "4.20", "--prefill-tok-s", "120.5"]     # --mode is explicit (the CLI default is not the night's contract); both measured rates
    assert [j["name"] for j in host.jobs_run][:3] == ["night_digest.py", "zoe-nightly-dreaming.py", "zoe-night-mind.py"]
    assert not any(r["name"] == "night_mind" and r["backend"] == "4B" for r in w.jobs)                  # no 4B fallback for the new pass
    custom = nw.build_jobs(nw.NightCfg(night_mind_cmd="python /x/nm.py --u {model_url} --c {ctx_tokens} --t {decode_tps} --p {prefill_tps}", night_mind_script=tmp_path / "no.py"), 16384, 11.5, 136.0)
    custom = [j for j in custom if j.name == "night_mind"]
    assert custom[-1].argv == ["python", "/x/nm.py", "--u", "http://127.0.0.1:11500", "--c", "16384", "--t", "11.50", "--p", "136.0"]
    script2 = tmp_path / "nm2.py"
    script2.write_text("# stand-in")
    only_decode = next(j for j in nw.build_jobs(nw.NightCfg(night_mind_script=script2), 16384, 3.62) if j.name == "night_mind").argv
    assert "--decode-tok-s" in only_decode and "--prefill-tok-s" not in only_decode                 # no probe result for prefill: the pass keeps its own default
    assert next(j for j in nw.build_jobs(nw.NightCfg(night_mind_script=tmp_path / "no.py")) if j.name == "night_mind").skip_reason.startswith("no.py not found")
    odr = next(j for j in nw.build_jobs(nw.NightCfg(), 8192, 6.2, 150.0) if j.name == "omi_day_review")      # the day review runs LAST, on the 12B, at the measured speed
    assert nw.build_jobs(nw.NightCfg())[-1].name == "omi_day_review" and not odr.fallback_4b and odr.best_effort and not odr.skip_reason
    assert odr.argv[1].endswith("zoe-omi-day-review.py") and odr.argv[2:] == ["--model-url", "http://127.0.0.1:11500/v1", "--ctx-tokens", "8192", "--all-members", "--decode-tok-s", "6.20", "--prefill-tok-s", "150.0"]


def test_the_day_review_runs_last_on_the_12b_and_running_out_of_time_never_fails_the_night(tmp_path):
    script = tmp_path / "zoe-omi-day-review.py"
    script.write_text("# stand-in")
    w, host, _ = make(tmp_path, cfg_kw={"omi_day_review_script": script})
    assert w.run() == nw.EXIT_OK, w.outcome
    names = [j["name"] for j in host.jobs_run]
    assert names.index("zoe-omi-day-review.py") > names.index("zoe-nightly-dreaming.py")
    odr = next(j for j in host.jobs_run if j["name"] == "zoe-omi-day-review.py")
    assert odr["env"]["GEMMA_SERVER_URL"] == "http://127.0.0.1:11500/v1" and "--all-members" in odr["argv"]
    w2, host2, _ = make(tmp_path, cfg_kw={"omi_day_review_script": script}, job_rc={"zoe-omi-day-review.py": 124})
    assert w2.run() == nw.EXIT_OK and any(j["name"] == "omi_day_review" and j["status"] == "timeout" for j in w2.jobs)      # best-effort
    w3, host3, _ = make(tmp_path, cfg_kw={"omi_day_review_script": script}, job_rc={"zoe-omi-day-review.py": 1})
    assert w3.run() == nw.EXIT_JOBS_FAILED                                                    # a real failure is still loud


def test_the_day_review_is_handed_the_time_the_window_leaves_it_as_its_budget(tmp_path):
    """Owner decision 2026-10-18 (the 12B overnight): the day review plans inside its own kill time. exec_job appends --budget-s = the clipped
    timeout less BUDGET_MARGIN_S, so a day that would not finish is not started (the CLI's ``no_time``) instead of being killed half way."""
    script = tmp_path / "zoe-omi-day-review.py"
    script.write_text("# stand-in")
    spec = next(j for j in nw.build_jobs(nw.NightCfg(), 8192, 6.2, 150.0) if j.name == "omi_day_review")
    assert spec.budget_flag == "--budget-s" and "--budget-s" not in spec.argv and spec.timeout_s == 2400.0
    w, host, _ = make(tmp_path, cfg_kw={"omi_day_review_script": script})
    assert w.run() == nw.EXIT_OK, w.outcome
    odr = next(j for j in host.jobs_run if j["name"] == "zoe-omi-day-review.py")
    budget = float(odr["argv"][odr["argv"].index("--budget-s") + 1])
    assert budget == pytest.approx(max(30.0, odr["timeout"] - nw.BUDGET_MARGIN_S), abs=1.0) and budget < odr["timeout"]
    others = [j for j in host.jobs_run if j["name"] != "zoe-omi-day-review.py"]
    assert others and not any("--budget-s" in j["argv"] for j in others)                     # control: only the budgeted job gets one


def test_the_self_review_runs_before_the_day_review_with_its_own_budget_and_no_4b_fallback(tmp_path):
    """The self-review (services/zoe-data/self_review.py) is bounded (600 s), budgeted like the day review, and never re-run on the live 4B."""
    spec = next(j for j in nw.build_jobs(nw.NightCfg(), 8192, 6.2, 150.0) if j.name == "self_review")
    assert spec.best_effort and not spec.fallback_4b and spec.budget_flag == "--budget-s" and spec.timeout_s == 600.0
    assert spec.argv[2:] == ["--model-url", "http://127.0.0.1:11500/v1", "--ctx-tokens", "8192", "--decode-tok-s", "6.20", "--prefill-tok-s", "150.0"]
    script, odr = tmp_path / "zoe-self-review.py", tmp_path / "zoe-omi-day-review.py"
    script.write_text("# stand-in")
    odr.write_text("# stand-in")
    w, host, _ = make(tmp_path, cfg_kw={"self_review_script": script, "omi_day_review_script": odr})
    assert w.run() == nw.EXIT_OK, w.outcome
    ran = [j["name"] for j in host.jobs_run]
    assert ran.index("zoe-self-review.py") < ran.index("zoe-omi-day-review.py")
    sr = [j for j in host.jobs_run if j["name"] == "zoe-self-review.py"]
    assert len(sr) == 1 and "--budget-s" in sr[0]["argv"] and sr[0]["env"]["GEMMA_SERVER_URL"].endswith(":11500/v1")


def test_the_extract_prepass_runs_right_after_the_digest_best_effort_with_a_budget_and_no_4b_fallback(tmp_path):
    """The shadow GLiNEREL pre-pass (services/zoe-data/night_extract.py): after the digest it is compared with, CPU only (no model-server flags), bounded at 420 s, never
    re-run on the live 4B, and a missing script is a plain skip."""
    spec = next(j for j in nw.build_jobs(nw.NightCfg(), 8192, 6.2, 150.0) if j.name == "extract_prepass")
    assert spec.best_effort and not spec.fallback_4b and not spec.skip_reason and spec.timeout_s == 420.0 and spec.budget_flag == "--budget-s"
    assert spec.argv[1].endswith("zoe-night-extract.py") and len(spec.argv) == 2
    names = [j.name for j in nw.build_jobs(nw.NightCfg())]
    assert names[:3] == ["digest", "extract_prepass", "dreaming"]
    assert next(j for j in nw.build_jobs(nw.NightCfg(night_extract_script=tmp_path / "no.py")) if j.name == "extract_prepass").skip_reason.startswith("no.py not found")
    script = tmp_path / "zoe-night-extract.py"
    script.write_text("# stand-in")
    w, host, _ = make(tmp_path, cfg_kw={"night_extract_script": script})
    assert w.run() == nw.EXIT_OK, w.outcome
    ran = [j["name"] for j in host.jobs_run]
    assert ran.index("night_digest.py") < ran.index("zoe-night-extract.py") < ran.index("zoe-nightly-dreaming.py")
    ex = [j for j in host.jobs_run if j["name"] == "zoe-night-extract.py"]
    assert len(ex) == 1 and "--budget-s" in ex[0]["argv"]
    w2, host2, _ = make(tmp_path, cfg_kw={"night_extract_script": script}, job_rc={"zoe-night-extract.py": 124})
    assert w2.run() == nw.EXIT_OK and any(j["name"] == "extract_prepass" and j["status"] == "timeout" for j in w2.jobs)      # best-effort


def test_the_struggle_proposals_job_runs_after_the_night_mind_before_the_day_review_and_never_fails_the_night_for_time(tmp_path):
    spec = next(j for j in nw.build_jobs(nw.NightCfg(), 8192, 6.2, 150.0) if j.name == "struggle_proposals")
    assert spec.best_effort and not spec.fallback_4b and not spec.skip_reason and spec.timeout_s == 480.0
    assert spec.argv[1].endswith("zoe-struggle-proposals.py")
    assert spec.argv[2:] == ["--model-url", "http://127.0.0.1:11500/v1", "--ctx-tokens", "8192", "--decode-tok-s", "6.20", "--prefill-tok-s", "150.0"]
    names = [j.name for j in nw.build_jobs(nw.NightCfg())]
    assert names.index("night_mind") < names.index("struggle_proposals") < names.index("omi_day_review")
    assert next(j for j in nw.build_jobs(nw.NightCfg(struggle_proposals_script=tmp_path / "no.py")) if j.name == "struggle_proposals").skip_reason.startswith("no.py not found")
    script = tmp_path / "zoe-struggle-proposals.py"
    script.write_text("# stand-in")
    w, host, _ = make(tmp_path, cfg_kw={"struggle_proposals_script": script})
    assert w.run() == nw.EXIT_OK, w.outcome
    ran = [j["name"] for j in host.jobs_run]
    assert ran.index("zoe-struggle-proposals.py") > ran.index("zoe-nightly-dreaming.py")
    sp = next(j for j in host.jobs_run if j["name"] == "zoe-struggle-proposals.py")
    assert sp["env"]["GEMMA_SERVER_URL"] == "http://127.0.0.1:11500/v1" and "--all-members" not in sp["argv"]
    w2, _, _ = make(tmp_path, cfg_kw={"struggle_proposals_script": script}, job_rc={"zoe-struggle-proposals.py": 124})
    assert w2.run() == nw.EXIT_OK and any(j["name"] == "struggle_proposals" and j["status"] == "timeout" for j in w2.jobs)      # best-effort: tomorrow recomputes it
    w3, _, _ = make(tmp_path, cfg_kw={"struggle_proposals_script": script}, job_rc={"zoe-struggle-proposals.py": 1})
    assert w3.run() == nw.EXIT_JOBS_FAILED                                                    # a real failure is still loud


def test_the_trial_also_scores_the_night_mind_cells_when_the_entry_point_exists(tmp_path):
    _trial_cells(tmp_path, pretty=True)


def test_the_cells_object_is_read_from_the_compact_one_line_stdout_too(tmp_path):
    _trial_cells(tmp_path, pretty=False)


def _trial_cells(tmp_path, *, pretty):
    script = tmp_path / "zoe-night-mind.py"
    script.write_text("# stand-in")
    w, host, cfg = make(tmp_path, argv=["--trial", "--cap-min", "50"], start=at(3, 5), cfg_kw={"night_mind_script": script})      # the re-priced cells need more than the 4B@32k phase had left of 40 min
    real = host.run_watched
    cells_argv: list = []

    def rw(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "--cells" in argv:
            cells_argv.append(list(argv))
            host.cmds.append((list(argv), True))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            obj = {"status": "ok", "model": "12B", "members": [], "totals": {"calls": 9}, "cells": {"K1": "PASS", "K6": "FAIL", "pass": 1, "fail": 1, "k1": {"judged": 4}}}
            # the real log: stderr lines (some with braces) around the CLI's stdout object - indented over many lines (the old CLI) or one compact line (the new one)
            log_path.write_text("NIGHT_MIND user=- status={ok}\nloading {model}\n" + (json.dumps(obj, indent=2, sort_keys=True) if pretty else json.dumps(obj)) + "\ndone {}\n")
            return bk.Result(0, "")
        return real(argv, timeout, env, tick, log_path, interval)
    host.run_watched = rw
    assert w.run() == nw.EXIT_OK, w.outcome
    assert w.rec["trial"]["12B"]["night_mind_cells"]["K6"] == "FAIL"
    twelve = cells_argv[0]                                                                       # the 12B phase: the cells get the measured rates (they used the 4B's, 2026-10-09)
    assert twelve[twelve.index("--decode-tok-s") + 1] == "4.20" and twelve[twelve.index("--prefill-tok-s") + 1] == "120.5" and twelve[twelve.index("--model-name") + 1] == "12B"
    four = w.rec["speed"]["4B@32k"]                                                              # the 4B@32k phase is sized by ITS OWN probe, never the 12B's
    for a in cells_argv[1:]:
        assert a[a.index("--decode-tok-s") + 1] == f"{four['decode_tps']:.2f}" and a[a.index("--prefill-tok-s") + 1] == f"{four['prefill_tps']:.1f}"
    assert "| K6 | FAIL | FAIL |" in next(cfg.report_dir.glob("*-trial*.md")).read_text()


# ── --cells-only, the cells' budget, the 12B's -ngl default (2026-10-09 evening: a fixed 420 s watchdog killed the cells after two members; ngl 38 was refused twice) ──

#: the 12B's last real probe (run 20261009-182701, ngl 34)
D12, P12 = 6.24, 158.7


def test_the_cells_budget_is_the_measured_speed_through_the_member_pass_formula():
    from zmb import cells_budget as cb
    sys.path.insert(0, str(REPO / "services" / "zoe-data"))
    import night_mind as nm
    # one MOMENTS call (700 prompt tokens, cap 640) at today's 12B: 700/158.7 + 0.6 x 640/6.24 = 65.9 s; the worst case is night_mind.timeout_for itself
    assert cb.call_expected_s(700, 640, D12, P12) == pytest.approx(700 / P12 + 0.6 * 640 / D12)
    assert cb.cell_worst_s("K12", D12, P12) == pytest.approx(nm.timeout_for(700, 640, D12, P12))
    assert cb.cell_expected_s("K1", D12, P12) == pytest.approx(3 * cb.call_expected_s(700, 640, D12, P12) + cb.call_expected_s(600, 450, D12, P12))      # 3 MOMENTS chunks + 1 THREADS: measured on the 4B
    assert all(cb.cell_expected_s(k, D12, P12) == 0 for k in ("K2", "K3", "K4", "K5", "K6"))           # they read the pass K1 played: no calls of their own
    total = sum(cb.cell_expected_s(k, D12, P12) for k in cb.CELL_ORDER)
    assert 1500 < total < 1700                                                                          # the 13 cell runs (K1-K12, K9 twice) need ~1,450 s at 6.24 tok/s (was 1,055 on the guessed K9 / K10 prices)
    fast = sum(cb.cell_expected_s(k, 2 * D12, P12) for k in cb.CELL_ORDER)                             # twice the decode speed: about half the decode time
    assert fast < 0.6 * total
    assert sum(cb.cell_worst_s(k, D12, P12) for k in cb.CELL_ORDER) > total                           # the ceiling is above the expectation
    assert 0 < cb.cell_expected_s("K1", 1e9, 1e9) < 1                                                 # a model that costs nothing costs nothing (no hidden constant per cell)


def test_the_plan_fits_all_cells_with_room_and_a_prefix_when_the_cap_leaves_less():
    from zmb import cells_budget as cb
    assert not cb.plan(D12, P12, 1640.0)["fits_all"]                                                     # the re-priced set (K7 5 calls, K10 4) no longer fits the old 40-minute cap
    full = cb.plan(D12, P12, 2400.0)
    assert full["fits_all"] and full["selected"] == list(cb.CELL_ORDER) and full["expected_s"] == pytest.approx(1582, abs=15)
    assert full["cell_budget_s"] <= 2400 - cb.GRACE_S and full["watchdog_s"] <= 2400                     # never past what the cap leaves
    assert full["watchdog_s"] > 420                                                                      # the fixed 420 s that killed the 2026-10-09 run is gone
    part = cb.plan(D12, P12, 700.0)
    assert 0 < len(part["selected"]) < len(cb.CELL_ORDER) and part["dropped"] == list(cb.CELL_ORDER[len(part["selected"]):]) and not part["fits_all"]
    assert part["selected"][:6] == ["K1", "K2", "K3", "K4", "K5", "K6"] and part["needed_s"] <= 700 - cb.GRACE_S and part["watchdog_s"] <= 700
    assert cb.plan(D12, P12, 200.0)["selected"] == [] and cb.plan(D12, P12, 200.0)["watchdog_s"] == 0       # nothing fits: no run, no watchdog
    assert len(cb.plan(D12 / 2, P12, 2400.0)["selected"]) < len(full["selected"])                          # a slower model fits fewer
    huge = cb.plan(D12, P12, 50000.0)
    assert huge["cell_budget_s"] == pytest.approx(cb.STARTUP_S + huge["worst_s"], abs=1) and huge["watchdog_s"] == pytest.approx(huge["cell_budget_s"] + cb.GRACE_S, abs=1)


def test_the_cli_go_no_go_before_a_cell_is_time_spent_plus_the_cells_expected_time():
    from zmb import cells_budget as cb
    k7 = cb.cell_expected_s("K7", D12, P12)
    assert cb.fits_next(0, 1000, "K7", D12, P12)
    assert not cb.fits_next(1000 - cb.SLACK * k7 + 1, 1000, "K7", D12, P12) and cb.fits_next(1000 - cb.SLACK * k7 - 1, 1000, "K7", D12, P12)
    assert cb.fits_next(10 ** 6, 0, "K7", D12, P12) and cb.fits_next(10 ** 6, None, "K7", D12, P12)        # no budget given = the old behaviour


def _cells_host(tmp_path, *, kill=False, verdicts=None, argv=("--cells-only",), start=None, log_lines=None, **kw):
    """A cells-only window on the fake host. The night-mind CLI stand-in writes the one-JSON-object log (or, ``kill``, only per-cell progress lines and returns rc 124 at the watchdog)."""
    script = tmp_path / "zoe-night-mind.py"
    script.write_text("# stand-in")
    w, host, cfg = make(tmp_path, argv=list(argv), start=start or at(3, 5), cfg_kw={"night_mind_script": script, **kw})
    real = host.run_watched
    calls: list = []
    verdicts = verdicts or {"K1": "PASS", "K2": "PASS", "K6": "FAIL", "K7": "ERROR"}

    def rw(argv_, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "--cells" in argv_:
            calls.append({"argv": list(argv_), "timeout": timeout})
            host.cmds.append((list(argv_), True))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            n = {v: sum(1 for x in verdicts.values() if x == v) for v in ("PASS", "FAIL", "SKIP", "ERROR")}
            progress = log_lines if log_lines is not None else "".join(f"NIGHT_CELL id={k} verdict={v} wall_s=12.0\n" for k, v in verdicts.items())
            if kill:
                log_path.write_text(progress + "NIGHT_MIND user=- status=running\n")
                host.t += timeout
                return bk.Result(124, "")
            obj = {"status": "ok", "model": "12B", "members": [], "totals": {"calls": 9},
                   "cells": {**verdicts, "pass": n["PASS"], "fail": n["FAIL"], "skip": n["SKIP"], "error": n["ERROR"], "k1": {"judged": 4}, "reasons": {"K7": "llm_timeout budget_s=148.0"},
                             "skipped_budget": [], "model_totals": {"calls": 18, "prompt_tokens": 9000, "completion_tokens": 4000}}}
            log_path.write_text(progress + json.dumps(obj) + "\ndone {}\n")
            host.t += 300
            return bk.Result(0, "")
        if "mpa_window.py" in " ".join(argv_):
            calls.append({"zma": list(argv_)})
        return real(argv_, timeout, env, tick, log_path, interval)
    host.run_watched = rw
    return w, host, cfg, calls


def test_cells_only_loads_probes_scores_the_night_mind_cells_and_restores_without_the_zma_arm_or_the_4b(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert cfg.trial and cfg.cells_only and cfg.skip_4b and cfg.jobs == () and not cfg.fallback_4b and cfg.cap_min == 40.0
    cells = [c for c in calls if "argv" in c]
    assert len(cells) == 1 and not [c for c in calls if "zma" in c]                                      # the ZMA-arm pass was never started
    systemd = [c for c in host.joined() if c.startswith("systemd-run")]
    assert any("zoe-night-12b" in c for c in systemd) and not any("zoe-night-embed" in c or "zoe-night-4b32k" in c for c in systemd)     # no shim, no 4B clone
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]                            # restored, brain first
    assert w.rec["trial"]["12B"]["night_mind_cells"]["K6"] == "FAIL" and list(w.rec["trial"]) == ["12B"]
    argv = cells[0]["argv"]
    assert argv[argv.index("--model-name") + 1] == "12B" and argv[argv.index("--decode-tok-s") + 1] == "4.20" and argv[argv.index("--prefill-tok-s") + 1] == "120.5"
    js = json.loads(next(cfg.report_dir.glob("*-cells*.json")).read_text())
    assert js["trial_mode"] == "cells-only" and js["mode"] == "trial" and js["trial"]["12B"]["night_mind_cells"]["K1"] == "PASS" and js["cells_plan"]["12B"]["selected"]


def test_the_watchdog_around_the_cells_is_computed_from_the_measured_speed_and_the_cap_never_a_constant(tmp_path):
    from zmb import cells_budget as cb
    w, host, cfg, calls = _cells_host(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    c = next(c for c in calls if "argv" in c)
    plan = w.rec["cells_plan"]["12B"]
    # the planned room is the cap minus the restore reserve minus what elapsed before the cells started; the fake's 12B measured 4.20 / 120.5
    assert plan["decode_tok_s"] == 4.2 and plan["prefill_tok_s"] == 120.5 and c["timeout"] == plan["watchdog_s"] != 420.0
    assert plan["watchdog_s"] <= plan["room_s"] <= (cfg.cap_min - cfg.reserve_min) * 60 and plan["cell_budget_s"] == pytest.approx(plan["watchdog_s"] - cb.GRACE_S, abs=1) or plan["fits_all"]
    assert c["argv"][c["argv"].index("--cell-budget") + 1] == f"{plan['cell_budget_s']:.0f}"
    assert any("night-mind cells budget:" in e["msg"] and "watchdog" in e["msg"] for e in w.rec["events"])      # the computed budget is logged
    assert w.cells_room_s("12B") == w.time_left_s()                                                     # cells-only: no later phase keeps a reserve
    (tmp_path / "full").mkdir()
    wf, _h, cf = make(tmp_path / "full", argv=["--trial"], start=at(3, 5))
    assert wf.cells_room_s("12B") == wf.time_left_s() - 300.0 and wf.cells_room_s("4B@32k") == wf.time_left_s()      # a full trial leaves the 4B@32k phase its 300 s


def test_a_cap_that_cannot_hold_all_cells_runs_a_prefix_says_so_and_tells_the_cli_its_budget(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cap-min", "26"))
    assert w.run() == nw.EXIT_OK, w.outcome
    plan = w.rec["cells_plan"]["12B"]
    assert plan["selected"] and plan["dropped"] and not plan["fits_all"]
    c = next(c for c in calls if "argv" in c)
    assert c["timeout"] == plan["watchdog_s"] <= plan["room_s"] and c["argv"][c["argv"].index("--cell-budget") + 1] == f"{plan['cell_budget_s']:.0f}"
    assert any("DROPPED (cannot fit)" in e["msg"] and plan["dropped"][0] in e["msg"] for e in w.rec["events"])
    md = next(cfg.report_dir.glob("*-cells*.md")).read_text()
    assert "DROPPED (cannot fit)" in md


def test_no_cell_fitting_the_cap_is_an_error_row_not_a_silent_empty_run(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cap-min", "14"))
    rc = w.run()
    assert rc == nw.EXIT_ABORTED and not [c for c in calls if "argv" in c]                              # the CLI was never started with a budget of zero
    assert "no night-mind cell fits" in w.outcome
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_cells_runs_and_pick_reach_the_cli_and_the_budget_is_priced_per_run(tmp_path):
    """``--cells-runs N`` is the CLI's ``--runs N`` (a verdict is the MAJORITY of N samples) and ``--cells-pick`` its ``--only``; the plan is N times the one-run price, so the watchdog
    covers all N runs; the votes the CLI reports reach the record (and so the report)."""
    from zmb import cells_budget as cb
    d, p = 4.2, 120.5
    one, three = cb.plan(d, p, 50000.0, keys=["K9", "K9f", "K10"]), cb.plan(d, p, 50000.0, keys=["K9", "K9f", "K10"], runs=3)
    assert three["expected_s"] == pytest.approx(3 * one["expected_s"], abs=0.2) and three["worst_s"] == pytest.approx(3 * one["worst_s"], abs=0.2) and three["runs"] == 3 and one["runs"] == 1
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cap-min", "50", "--cells-runs", "3", "--cells-pick", "K9,K9f,K10"), verdicts={"K9": "PASS", "K9f": "PASS", "K10": "FAIL"})
    assert w.run() == nw.EXIT_OK, w.outcome
    argv = next(c for c in calls if "argv" in c)["argv"]
    sel = w.rec["cells_plan"]["12B"]["selected"]
    assert argv[argv.index("--runs") + 1] == "3" and argv[argv.index("--only") + 1] == ",".join(sel) and sel[:1] == ["K9"] and set(sel) <= {"K9", "K9f", "K10"}
    assert w.rec["cells_plan"]["12B"]["runs"] == 3
    (tmp_path / "plain").mkdir()
    w1, _h, _cf, calls1 = _cells_host(tmp_path / "plain")
    assert w1.run() == nw.EXIT_OK
    argv1 = next(c for c in calls1 if "argv" in c)["argv"]
    p1 = w1.rec["cells_plan"]["12B"]
    assert argv1[argv1.index("--runs") + 1] == "1" and (("--only" in argv1) == (not p1["fits_all"]))      # one run of everything that fits; the set is named only when the plan dropped cells


def test_a_watchdog_kill_keeps_the_verdicts_the_cli_logged_cell_by_cell(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path, kill=True, verdicts={"K1": "PASS", "K2": "PASS", "K3": "FAIL"})
    assert w.run() == nw.EXIT_ABORTED                                                                    # incomplete measurement: loud exit, box restored
    nmc = w.rec["trial"]["12B"]["night_mind_cells"]
    assert nmc["K1"] == "PASS" and nmc["K3"] == "FAIL" and nmc["partial"] and nmc["pass"] == 2 and nmc["fail"] == 1 and "killed by the" in nmc["why"] and "rc 124" in nmc["why"]
    md = next(cfg.report_dir.glob("*-cells*.md")).read_text()
    assert "| K1 | PASS |" in md and "| K3 | FAIL |" in md and "killed by the" in md
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_the_report_and_the_json_carry_every_cell_verdict_the_reason_and_the_mode(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    md = next(cfg.report_dir.glob("*-cells*.md")).read_text()
    assert "(trial, cells-only)" in md.splitlines()[0] and "## Trial (cells-only)" in md and "no ZMA-arm pass, no 4B phase" in md
    assert "| K1 | PASS | - |" in md and "| K6 | FAIL | - |" in md and "| K7 | ERROR | - | llm_timeout budget_s=148.0 |" in md           # verdicts and the reason of an ERROR
    assert "PASS 2 / FAIL 1 / SKIP 0 / ERROR 1" in md and "model calls 18" in md and "cells budget (12B)" in md
    assert "no cells object" not in md                                                                   # the bug this PR fixes: an error row INSTEAD of the verdicts
    js = json.loads(next(cfg.report_dir.glob("*-cells*.json")).read_text())
    assert js["trial"]["12B"]["night_mind_cells"]["K7"] == "ERROR" and js["trial"]["12B"]["night_mind_cells"]["reasons"]["K7"].startswith("llm_timeout")


def test_the_dry_run_table_shows_the_mode_and_what_does_not_run(tmp_path):
    out: list = []
    w, host, cfg = make(tmp_path, argv=["--dry-run", "--cells-only"], start=at(3, 5))
    w.log = lambda m: out.append(m)
    host.log = w.log
    w.run()
    text = "\n".join(out)
    assert "MODE cells-only" in text and "NOT run: the ZMA-arm reflection pass" in text and "cells budget" in text and "watchdog" in text
    (tmp_path / "x").mkdir()
    w2, host2, cfg2 = make(tmp_path / "x", argv=["--dry-run", "--trial"], start=at(3, 5))
    out2: list = []
    w2.log = lambda m: out2.append(m)
    host2.log = w2.log
    w2.run()
    assert "MODE cells-only" not in "\n".join(out2) and "trial (full)" in "\n".join(out2)


def test_trial_keeps_its_behaviour_and_cells_only_is_a_trial_that_cannot_be_combined_with_the_sweep():
    assert nw.configure(nw.build_parser().parse_args(["--trial"])).cells_only is False
    c = nw.configure(nw.build_parser().parse_args(["--cells-only"]))
    assert c.trial and c.cells_only and c.skip_4b and c.trial_mode == "cells-only" and c.night_only is False and c.jobs == ()
    assert nw.configure(nw.build_parser().parse_args(["--trial"])).trial_mode == "full"
    with pytest.raises(nw.Refused):
        nw.configure(nw.build_parser().parse_args(["--cells-only", "--speed-sweep"]))


def test_a_trial_or_sweep_is_gated_like_a_landing_and_stops_nothing_when_night_busy_says_pause(tmp_path):
    for argv in (["--trial"], ["--speed-sweep"]):
        w, host, cfg = make(tmp_path, argv=argv, start=at(11, 0))
        host.busy_gate = True
        assert w.run() == nw.EXIT_REFUSED and "night_busy.sh voice" in w.outcome
        assert not any(c[1] and c[0][:2] == ["systemctl", "--user"] and "stop" in c[0] for c in host.cmds), "nothing may be stopped"
        w, host, cfg = make(tmp_path, argv=argv, start=at(11, 0))          # negative control: the gate open, it gets past preflight
        assert "night_busy.sh voice" not in (w.run() and w.outcome or "")


def test_the_12b_default_is_ngl_34_because_38_was_refused_twice_and_38_stays_selectable(tmp_path):
    assert nw.NightCfg().ngl == 34
    for argv in ([], ["--trial"], ["--cells-only"]):
        assert nw.configure(nw.build_parser().parse_args(argv)).ngl == 34
    cfg38 = nw.configure(nw.build_parser().parse_args(["--cells-only", "--ngl", "38"]))
    assert cfg38.ngl == 38
    assert nw.llm_spec(PARKED, nw.NightCfg(), nw.Levers("qat", 8192, "q8_0"))["argv"].count("34") >= 1
    argv38 = nw.llm_spec(PARKED, cfg38, nw.Levers("qat", 8192, "q8_0"))["argv"]
    assert argv38[argv38.index("--n-gpu-layers") + 1] == "38"
    w, host, cfg, calls = _cells_host(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    start = next(c for c in host.joined() if c.startswith("systemd-run") and "zoe-night-12b" in c)
    assert "--n-gpu-layers 34" in start


# ── loud failure ─────────────────────────────────────────────────────────────

def test_a_unit_that_stays_down_is_retried_then_reported_loudly_and_the_others_are_still_woken(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.KOKORO,))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert host.count(f"--user restart {nw.KOKORO}") == 1                     # one retry, with a restart
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]  # router and zoe-data were still woken after Kokoro failed
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "RESTORE FAILED" in alarm and nw.KOKORO in alarm and "--restore-only" in alarm
    assert nw.BRAIN not in alarm.split("still down or unhealthy:")[1].splitlines()[0]
    assert cfg.marker.exists() and json.loads(cfg.marker.read_text())["stopped"] == [nw.KOKORO]          # kept, so --restore-only retries exactly that unit
    assert "NOT HEALTHY" in w.restore_status and w.rec["restore"][nw.KOKORO]["ok"] is False and w.rec["restore"][nw.ROUTER]["ok"] is True


def test_a_cpu_kokoro_is_not_healthy_and_a_brain_that_never_answers_is_reported(tmp_path):
    assert nw.HEALTH[nw.KOKORO].ok('{"status":"ok","device":"cpu","pipeline_loaded":true}') is False
    assert nw.HEALTH[nw.KOKORO].ok('{"status":"ok","device":"cuda","pipeline_loaded":false}') is False
    assert nw.HEALTH[nw.KOKORO].ok('{"status":"ok","device":"cuda","pipeline_loaded":true}') is True
    assert nw.HEALTH[nw.ZOE_DATA].ok('{"status":"degraded"}') is False and nw.HEALTH[nw.BRAIN].ok("not json") is False
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    assert w.run() == nw.EXIT_RESTORE_FAILED and nw.BRAIN in (cfg.report_dir / "ALARM").read_text()
    assert host.count(f"--user restart {nw.BRAIN}") == 1 and w.jobs and all(j["backend"] != "4B" or j["status"] != "ok" for j in w.jobs)        # no 4B fallback against a dead brain


def test_restore_only_wakes_exactly_what_the_marker_lists_in_the_owners_order(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--restore-only"], active={u: False for u in nw.STOP_ORDER})
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    host.files[str(cfg.marker)] = json.dumps({"pid": 1, "run_id": "x", "stopped": [nw.ZOE_DATA, nw.KOKORO, nw.BRAIN]})
    assert w.load_marker() and w.restore() is True
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ZOE_DATA]            # the router was not in the marker: not started
    w2, host2, _ = make(tmp_path, argv=["--restore-only"])
    assert not w2.load_marker() and w2.restore() is True and wake_order(host2) == []


def test_a_restore_only_takes_the_brain_lock_first_so_two_recoveries_never_overlap(tmp_path):
    """Greptile 1929: --restore-only read the marker and restored without the lock; two recoveries (or a recovery and a new window) could overlap."""
    w, host, cfg = make(tmp_path, argv=["--restore-only"], active={u: False for u in nw.STOP_ORDER})
    host.files[str(cfg.marker)] = json.dumps({"pid": 1, "run_id": "x", "stopped": [nw.BRAIN]})
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)                                           # another recovery / a window is running
    try:
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    assert wake_order(host) == []                                                           # it woke nothing
    assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_OK and wake_order(host) == [nw.BRAIN]
    assert w.probe_lock()                                                                   # and it released the lock afterwards


def test_a_retry_refused_by_a_live_windows_lock_is_not_a_failure_but_a_dead_owners_is(tmp_path):
    """2026-12-07: the 10-minute retry timer fired during three daytime trials, was refused by the trial's own lock and left the retry unit FAILED (health check red), though
    nothing was stuck. A live window that owns the marker = exit 0, wake nothing. A marker whose owner is dead while something else holds the lock = still a refusal."""
    w, host, cfg = make(tmp_path, argv=["--restore-only"], active={u: False for u in nw.STOP_ORDER})
    host.files[str(cfg.marker)] = json.dumps({"pid": 4242, "run_id": "x", "stopped": [nw.BRAIN]})
    host.present.add("/proc/4242")
    live = {"pid": 4242, "starttime": 777001, "boot_id": "boot-a", "state": "open", "run_id": "x", "stopped": [nw.BRAIN]}
    host.files[str(cfg.marker)] = json.dumps(live)
    host.files[nw.BOOT_ID_PATH] = "boot-a\n"
    host.files["/proc/4242/cmdline"] = "python\0/x/night_window.py\0--cells-only"
    stat = "4242 (python3 (night) x) S 1 4242 4242 0 -1 4194304 100 0 0 0 5 1 0 0 20 0 3 0 {} 1000 200 18446744073709551615"
    host.files["/proc/4242/stat"] = stat.format(777001)
    assert nw.proc_starttime(stat.format(777001)) == 777001 and nw.proc_starttime("garbage") is None      # field 22, counted after the LAST ')'
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)                                           # the live window holds the brain
    try:
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_OK
        assert wake_order(host) == []                                                       # and it woke nothing
        host.files["/proc/4242/stat"] = stat.format(990555)                                  # the SAME pid and command line, but another process: the owner died and its pid was reused
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED
        host.files["/proc/4242/stat"] = stat.format(777001)
        host.files[str(cfg.marker)] = json.dumps({"pid": 4242, "run_id": "x", "stopped": [nw.BRAIN]})      # a marker from an older build (no start time) is never proven
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED
        for state in ("restore_failed", "released", None):                                  # the owner is alive (writing its report) but its restore gave up: it owes nothing more
            host.files[str(cfg.marker)] = json.dumps({**live, "state": state})
            assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED, state
        host.files[str(cfg.marker)] = json.dumps(live)
        host.files[nw.BOOT_ID_PATH] = "boot-b\n"                                            # after a reboot the same pid and start time can be another process
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED
        host.files[nw.BOOT_ID_PATH] = "boot-a\n"
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_OK
        host.files["/proc/4242/cmdline"] = "some other program"                              # the owner is gone; a landing holds the lock: the restore is really waiting
        assert nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg) == nw.EXIT_REFUSED
        assert wake_order(host) == []
    finally:
        os.close(fd)


def test_a_window_whose_restore_failed_says_so_in_its_marker(tmp_path):
    """Review rounds 2 and 3 on the retry fix: after a failed restore the owner lives on for a moment (the report) with the lock released; its marker must no longer read
    "open". Driven through BOTH failure paths: restore_all's own verdict (a unit that never comes back) and restore()'s safety net (the restore's own code blows up)."""
    def state(cfg):
        return json.loads(cfg.marker.read_text())["state"]

    def watch_alarm(win, c, seen):
        """The marker's state AT THE MOMENT the alarm runs: the owner is alive and busy writing the alarm, so a retry refused by the lock right then must not find "open"."""
        real = win.alarm

        def alarm(failed):
            seen.append(state(c))
            return real(failed)
        win.alarm = alarm

    w, host, cfg = make(tmp_path / "a", unhealthy=(nw.BRAIN,))                 # path 1: the brain never answers /health
    w.stopped, w.opened = [nw.BRAIN, nw.KOKORO], True
    w.write_marker()
    assert state(cfg) == "open"
    seen = []
    watch_alarm(w, cfg, seen)
    assert w.restore() is False and w.restore_status.startswith("NOT HEALTHY")
    assert state(cfg) == "restore_failed" and seen == ["restore_failed"]      # marked BEFORE the alarm, not after it

    w2, host2, cfg2 = make(tmp_path / "b")                                    # path 2: the safety net
    w2.stopped, w2.opened = [nw.BRAIN], True
    w2.write_marker()
    assert state(cfg2) == "open"

    def boom():
        raise RuntimeError("injected: a bug in the restore's own code")
    w2.restore_all = boom
    seen2 = []
    watch_alarm(w2, cfg2, seen2)
    assert w2.restore() is False and w2.restore_status.startswith("NOT HEALTHY")
    assert state(cfg2) == "restore_failed" and seen2 == ["restore_failed"]


def test_a_marker_rewrite_that_fails_half_way_leaves_the_old_marker_whole(tmp_path, monkeypatch):
    """Review on the retry fix: the marker was rewritten with write_text, which truncates first; a kill or a failed write then left it empty, and an empty marker reads as
    "no marker" - the list of units still to wake, lost right after a restore had failed. The rewrite is now temp file + fsync + os.replace."""
    w, host, cfg = make(tmp_path)
    w.stopped, w.opened = [nw.BRAIN, nw.KOKORO], True
    w.write_marker()
    before = cfg.marker.read_text()
    assert json.loads(before)["stopped"] == [nw.BRAIN, nw.KOKORO] and json.loads(before)["state"] == "open"
    real_fsync = os.fsync

    def dies(fd):                                    # the text is written, the flush is done, and the process "dies" before the replace
        raise OSError("injected: the disk went away mid-write")
    monkeypatch.setattr(nw.os, "fsync", dies)
    with pytest.raises(OSError):
        w.mark_restore_failed()
    assert cfg.marker.read_text() == before                                  # the old marker, byte for byte
    assert [p.name for p in cfg.night_dir.iterdir() if p.name.endswith(".tmp")] == []      # and no half-written file left behind
    monkeypatch.setattr(nw.os, "fsync", real_fsync)
    w.mark_restore_failed()
    after = json.loads(cfg.marker.read_text())
    assert after["state"] == "restore_failed" and after["stopped"] == [nw.BRAIN, nw.KOKORO]


def test_a_restore_only_never_races_a_window_that_is_still_running(tmp_path):
    """2026-10-09: a second start was refused (the lock was held), its shell trap ran --restore-only on the FIRST window's marker, and the two restores raced into a false ALARM."""
    w, host, cfg = make(tmp_path, argv=["--restore-only"], active={u: False for u in nw.STOP_ORDER})
    host.files[str(cfg.marker)] = json.dumps({"pid": 4242, "run_id": "x", "stopped": [nw.BRAIN]})
    host.present.add("/proc/4242")
    host.files["/proc/4242/cmdline"] = "python\0/x/night_window.py\0--trial"
    assert w.load_marker() and w.marker_owner_alive
    rc = nw.main(["--restore-only", "--night-dir", str(cfg.night_dir)], host_factory=lambda lg: host, cfg=cfg)
    assert rc == nw.EXIT_OK and wake_order(host) == []                          # it did nothing
    host.files["/proc/4242/cmdline"] = "some other program"                      # a recycled pid after a reboot is not the window
    w2, _, _ = make(tmp_path, argv=["--restore-only"])
    w2.host = host
    assert w2.load_marker() and not w2.marker_owner_alive and w2.restore() and wake_order(host) == [nw.BRAIN]


# ── the dry run ──────────────────────────────────────────────────────────────

def test_the_dry_run_prints_the_table_says_what_fits_and_changes_nothing(tmp_path):
    lines = []
    w, host, cfg = make(tmp_path, argv=["--dry-run", "--ctx", "32768"], base=3000.0)
    w.log = lines.append
    assert w.run() == nw.EXIT_OK
    out = "\n".join(lines)
    assert [c for c in host.mutating() if not c.startswith(("sudo -n true",))] == [] or all(m is False for _a, m in host.cmds if _a[0] in ("systemd-run", "docker"))
    assert w.lock_fd is None and not cfg.marker.exists() and not cfg.report_dir.exists()
    for lv in ("qat ctx 32768 KV q8_0", "qat ctx 16384 KV q4_0", "q4km ctx 32768 KV q8_0"):
        assert lv in out
    assert "stop set: stop all (default)" in out and "stop set: keep zoe-data" in out and "keep zoe-data + router" in out
    assert "FITS TODAY (predicted, default stop set): qat ctx 32768 KV q8_0" in out and "the 12B command, generated from the parked unit" in out
    assert "wake llama-server.service" in out and "job digest" in out and "DRY-RUN: nothing was changed" in out


def test_the_dry_run_says_when_it_does_not_fit_and_why_a_real_run_would_be_refused(tmp_path):
    lines = []
    w, host, _ = make(tmp_path, argv=["--dry-run"], base=-1500.0, start=at(14, 0))
    w.log = lines.append
    w.run()
    out = "\n".join(lines)
    assert "DOES NOT FIT TODAY" in out and "would be REFUSED" in out and "--anytime" in out
    assert [c for c in host.cmds if c[1] and c[0][0] in ("systemd-run", "docker")] == []


def test_the_real_dry_run_command_line_changes_nothing_and_prints_the_table():
    """The real CLI against the real box (read-only commands only): exits 0 and prints the arithmetic. Skipped where the operator's files do not exist (CI)."""
    if not Path(HOME, ".config/systemd/user/llama-server-12b-deepbrain.service.disabled").exists():
        pytest.skip("not the Zoe host")
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
    r = subprocess.run([sys.executable, str(REPO / "scripts/night/night_window.py"), "--dry-run", "--anytime"], capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode in (0, 2), r.stderr[-500:]
    assert "THE ARITHMETIC" in r.stdout and "qat ctx 32768 KV q8_0" in r.stdout


# ── the trial ────────────────────────────────────────────────────────────────

def test_the_trial_scores_the_12b_then_the_4b_at_32k_and_restores(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--trial"], start=at(3, 5))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert cfg.jobs == () and not cfg.fallback_4b
    systemd = [c for c in host.joined() if c.startswith("systemd-run")]
    assert any("zoe-night-embed" in c and "--model minilm" in c for c in systemd)              # ZMA refuses any embedder but MiniLM
    assert any("zoe-night-12b" in c for c in systemd)
    clone = next(c for c in systemd if "zoe-night-4b32k" in c)
    assert "--ctx-size 32768" in clone and "--port 11500" in clone and "gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf" in clone and "--parallel 1" in clone
    assert host.idx("--user stop zoe-night-12b") < host.idx("zoe-night-4b32k")                 # one model at a time on :11500
    t = w.rec["trial"]
    assert t["12B"]["pass"] == 2 and t["4B@32k"]["pass"] == 1 and t["12B"]["items"] == [6, 8] and t["12B"]["tokens_predicted"] == 1000
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    md = next(cfg.report_dir.glob("*-trial*.md")).read_text()
    assert "| K2.a | PASS | FAIL |" in md and "Trial (full): K cells, 12B vs the 4B at 32k" in md


def test_a_trial_phase_without_a_result_is_not_an_ok_outcome_and_the_12b_timeout_follows_its_speed(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--trial"], start=at(3, 5))
    real = host.run_watched

    def rw(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        if "--out" in argv and argv[argv.index("--model-name") + 1] == "12B":
            host.cmds.append((list(argv), True))
            host.t += 720
            return bk.Result(124, "")                                              # the driver timed out and wrote nothing
        return real(argv, timeout, env, tick, log_path, interval)
    host.run_watched = rw
    assert w.run() == nw.EXIT_ABORTED and "without a result" in w.outcome and "12B" in w.outcome
    assert w.rec["trial"]["4B@32k"]["pass"] == 1 and wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    w2, _, _ = make(tmp_path, argv=["--trial"], start=at(3, 5))
    w2.cap_min = 65.0
    w2.speed = {"decode_tps": 5.42}
    assert w2.trial_timeout_12b() == pytest.approx(720 * 11 / 5.42, rel=1e-6)
    w2.speed = {"decode_tps": 40.0}
    assert w2.trial_timeout_12b() == 720.0
    w2.speed = {"decode_tps": 1.0}
    assert w2.trial_timeout_12b() <= (w2.cap_min - w2.cfg.reserve_min) * 60 - 300


def test_skip_4b_ends_an_exploratory_trial_after_the_12b_phase_and_still_restores(tmp_path):
    w, host, _ = make(tmp_path, argv=["--trial", "--skip-4b"], start=at(3, 5), llm_dies=True)
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome
    assert not any("zoe-night-4b32k" in c for c in host.joined() if c.startswith("systemd-run")) and wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    w2, host2, _ = make(tmp_path, argv=["--trial", "--skip-4b"], start=at(3, 5))
    assert w2.run() == nw.EXIT_OK and "4B@32k" not in w2.rec["trial"] and w2.rec["trial"]["12B"]["pass"] == 2
    (tmp_path / "e").mkdir()
    w3, host3, _ = make(tmp_path / "e", argv=["--trial", "--skip-4b"], start=at(3, 5), trial_no_output=True)        # Greptile 1929: the driver wrote nothing; the early return reported ok
    assert w3.run() == nw.EXIT_ABORTED and "without a result" in w3.outcome and wake_order(host3) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_trial_is_refused_across_03_00_because_it_has_no_digest_job_to_cover_the_skipped_loop(tmp_path):
    w, host, _ = make(tmp_path, argv=["--trial"], start=at(2, 50))
    assert w.run() == nw.EXIT_REFUSED and "maintenance loop" in w.outcome and stopped_nothing(host)


def test_the_reflect_summary_reads_the_zma_drivers_json():
    s = nw.reflect_summary({"reflect": {"k_cells": [{"id": "K1", "verdict": "PASS", "evidence": {"items": [3, 4]}}, {"id": "K2", "verdict": "SKIP"}], "wall_s": 9.5}})
    assert s["pass"] == 1 and s["graded"] == 1 and s["items"] == [3, 4] and s["wall_s"] == 9.5
    assert nw.reflect_summary({"error": "boom"})["error"] == "boom"


# ── the shipped files ────────────────────────────────────────────────────────

SYSTEMD = REPO / "scripts" / "night" / "systemd"


def test_the_service_template_survives_a_long_night_and_always_restores():
    text = (SYSTEMD / "zoe-night-window.service").read_text()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "Type=oneshot" in body and re.search(r"TimeoutStartSec=(\d+)", body) and int(re.search(r"TimeoutStartSec=(\d+)", body).group(1)) >= 95 * 60 + 600
    assert "ExecStopPost=%h/assistant/scripts/night/night_window.sh --restore-only" in body and re.search(r"^ExecStart=%h/assistant/scripts/night/night_window\.sh( .*)?$", body, re.M)
    assert "EnvironmentFile=%h/assistant/services/zoe-data/.env" in body and "[Install]" not in body              # never enabled by itself: the timer is the entry
    assert not re.search(r"^(After|Requires|Wants|BindsTo)=.*(zoe-data|llama-server)", body, re.M)               # it STOPS those units: it must not depend on them


def test_the_timer_template_never_fires_in_the_daytime_and_starts_after_the_other_nightly_jobs():
    text = (SYSTEMD / "zoe-night-window.timer").read_text()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "OnCalendar=*-*-* 02:00:00" in body and "Persistent=false" in body and "Persistent=true" not in body
    h, m = re.search(r"OnCalendar=\*-\*-\* (\d+):(\d+)", body).groups()
    assert (int(h) * 60 + int(m)) >= 2 * 60                               # the window starts at 02:00 (02:30 before the router-train stage): it runs the backup and the memory export itself (--presleep), no longer after their timers
    latest = int(h) * 60 + int(m) + 2                                      # RandomizedDelaySec=120
    assert nw.NightCfg().end_by - latest >= 35 + nw.NightCfg().reserve_min   # even the latest start leaves a usable window before 03:55 (the cap shrinks to fit)


def _unit_body(name: str) -> str:
    return "\n".join(ln for ln in (SYSTEMD / name).read_text().splitlines() if not ln.lstrip().startswith("#"))


def _exec_start_args() -> "list[str]":
    import shlex
    line = next(ln for ln in _unit_body("zoe-night-window.service").splitlines() if ln.startswith("ExecStart="))
    argv = shlex.split(line.removeprefix("ExecStart="))
    assert argv[0] == "%h/assistant/scripts/night/night_window.sh"
    return argv[1:]


def _documented_slot() -> "tuple[str, int, str]":
    """The slot as night-window.md states it (one machine-readable line in section 14): (OnCalendar, RandomizedDelaySec, END_BY)."""
    m = re.search(r"^TIMER_SLOT OnCalendar=(\S+ \S+) RandomizedDelaySec=(\d+) END_BY (\d\d:\d\d)$", (REPO / "docs/knowledge/night-window.md").read_text(), re.M)
    assert m, "docs/knowledge/night-window.md section 14 must carry the TIMER_SLOT line"
    return m.group(1), int(m.group(2)), m.group(3)


def test_the_real_night_command_in_the_unit_carries_every_lever_and_equals_the_codes_defaults():
    args = _exec_start_args()
    parsed = nw.build_parser().parse_args(args)                                   # every flag in the unit is a flag the script accepts
    cfg = nw.configure(parsed)
    assert args[args.index("--jobs") + 1] == "digest,extract_prepass,dreaming,night_mind,struggle_proposals,self_review,omi_cleanread,omi_day_review" and cfg.jobs == ("digest", "extract_prepass", "dreaming", "night_mind", "struggle_proposals", "self_review", "omi_cleanread", "omi_day_review")
    assert (cfg.ngl, cfg.ctx_choice, cfg.kv_choice) == (34, 8192, "q8_0") and "--ngl" in args and "--ctx" in args and "--kv" in args
    assert args[args.index("--end-by") + 1] == "03:55" and cfg.end_by == 3 * 60 + 55
    defaults = nw.configure(nw.build_parser().parse_args([]))                     # written-out levers == the code's defaults: a changed default cannot silently change the night
    assert (defaults.ngl, defaults.ctx_choice, defaults.kv_choice, defaults.end_by, defaults.jobs) == (cfg.ngl, cfg.ctx_choice, cfg.kv_choice, cfg.end_by, cfg.jobs)
    for forbidden in ("--trial", "--cells-only", "--speed-sweep", "--anytime", "--keep-zoe-data", "--no-fallback", "--dry-run", "--restore-only"):
        assert forbidden not in args                                              # a real, unattended night: nothing exploratory, no daylight override
    assert cfg.end_by <= cfg.blackouts[0][0] - 10                                 # voice is back at least 10 minutes before the 04:10 voice-gate blackout
    assert cfg.stop_zoe_data and cfg.fallback_4b and not cfg.exploratory


def test_the_timer_slot_is_the_documented_slot_and_the_window_fits_inside_it():
    on_calendar, delay, end_by = _documented_slot()
    timer = _unit_body("zoe-night-window.timer")
    assert f"OnCalendar={on_calendar}" in timer and f"RandomizedDelaySec={delay}" in timer and "Persistent=false" in timer
    assert end_by == _exec_start_args()[_exec_start_args().index("--end-by") + 1]
    h, m = (int(x) for x in on_calendar.split()[1].split(":")[:2])
    start, latest = h * 60 + m, h * 60 + m + delay // 60
    assert start >= 2 * 60                                                         # the window's own clock now: --presleep runs the backup, then the export (a copy before the digest), BEFORE it sleeps Zoe
    cfg = nw.NightCfg()
    assert cfg.night_hours[0] <= start <= cfg.night_hours[1]                       # inside the hours the script itself accepts without --anytime
    assert cfg.end_by - latest >= 35 + cfg.reserve_min                              # even the latest start leaves a usable window
    presleep_allowance = 20                                                        # backup (measured up to ~10 min) + export (~5) + margin, before the window proper starts
    assert cfg.end_by - (start + presleep_allowance) >= cfg.cap_min                # the window proper (ExecStart) still gets the whole default 95-minute cap (12B jobs + the router-train stage): nothing shrinks it


def test_the_service_guards_memory_restores_on_every_exit_and_writes_one_journal_line():
    body = _unit_body("zoe-night-window.service")
    assert "MemorySwapMax=0" in body and "MemoryMax" not in body                    # the voice stack's rule: never swapped; no hard ceiling that turns a spike into a kill
    stops = [ln for ln in body.splitlines() if ln.startswith("ExecStopPost=")]
    assert stops[0] == "ExecStopPost=%h/assistant/scripts/night/night_window.sh --restore-only"          # the restore first, always
    assert "night_window.sh --summary" in stops[1] and "systemd-cat -t zoe-night-window" in stops[1] and stops[1].startswith("ExecStopPost=-")      # then ONE journal line, whose failure never fails the unit
    assert "SERVICE_RESULT" in stops[1]                                              # priority err when the unit failed
    assert "Type=oneshot" in body and int(re.search(r"TimeoutStartSec=(\d+)", body).group(1)) >= 95 * 60 + 600


def test_the_shell_wrapper_needs_no_restore_net_for_a_summary():
    sh = (REPO / "scripts/night/night_window.sh").read_text()
    assert '*" --summary "*' in sh.split("case")[1].split("esac")[0].split(";;")[0]


def test_the_installer_adds_two_units_absorbs_dreaming_and_the_uninstaller_undoes_it(tmp_path):
    shim = tmp_path / "systemctl"
    shim.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "systemctl $*" >> {tmp_path}/calls
        case "$*" in *"is-enabled zoe-dreaming.timer"*) echo enabled;; *"is-enabled"*) echo disabled; exit 1;; esac
        exit 0
        """))
    shim.chmod(0o755)
    env = {**os.environ, "NIGHT_SYSTEMCTL": str(shim), "NIGHT_UNIT_DIR": str(tmp_path / "units"), "NIGHT_DIR": str(tmp_path / "nd"), "HOME": str(tmp_path)}
    script = str(REPO / "scripts/night/install_night_window.sh")
    dry = subprocess.run(["bash", script, "--dry-run"], capture_output=True, text=True, env=env, timeout=60)
    assert dry.returncode == 0 and "DRY-RUN: systemctl --user disable --now zoe-dreaming.timer" in dry.stdout and not (tmp_path / "units").exists() and not (tmp_path / "nd" / "INSTALLED").exists()
    inst = subprocess.run(["bash", script], capture_output=True, text=True, env=env, timeout=60)
    assert inst.returncode == 0, inst.stderr
    assert sorted(p.name for p in (tmp_path / "units").iterdir()) == ["zoe-night-presleep-catchup.service", "zoe-night-presleep-catchup.timer", "zoe-night-window-restore-retry.service", "zoe-night-window-restore-retry.timer", "zoe-night-window.service", "zoe-night-window.timer"]
    calls = (tmp_path / "calls").read_text()
    assert "disable --now zoe-dreaming.timer" in calls and "enable --now zoe-night-window.timer" in calls and calls.index("daemon-reload") < calls.index("enable --now zoe-night-window")
    assert "dreaming_timer_was=enabled" in (tmp_path / "nd" / "INSTALLED").read_text()
    un = subprocess.run(["bash", script, "--uninstall"], capture_output=True, text=True, env=env, timeout=60)
    assert un.returncode == 0 and list((tmp_path / "units").iterdir()) == [] and not (tmp_path / "nd" / "INSTALLED").exists()
    assert "enable --now zoe-dreaming.timer" in (tmp_path / "calls").read_text().split("disable --now zoe-night-window.timer")[1]


def test_the_router_stop_net_is_installed_only_at_the_self_training_switch_on(tmp_path):
    """The plain install leaves the router drop-in ABSENT; --with-router-recover --dry-run prints it and changes nothing; --with-router-recover installs exactly
    that drop-in (and daemon-reloads); a later plain reinstall (or a flag-off, which runs nothing here) does not remove it; --uninstall removes it with its unit.
    Control run: the copy line taken out of router_recover() -> the drop-in is missing after --with-router-recover."""
    shim = tmp_path / "systemctl"
    shim.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "systemctl $*" >> {tmp_path}/calls
        case "$*" in *"is-enabled"*) echo disabled; exit 1;; esac
        exit 0
        """))
    shim.chmod(0o755)
    env = {**os.environ, "NIGHT_SYSTEMCTL": str(shim), "NIGHT_UNIT_DIR": str(tmp_path / "units"), "NIGHT_DIR": str(tmp_path / "nd"), "HOME": str(tmp_path)}
    script = str(REPO / "scripts/night/install_night_window.sh")
    run = lambda *a: subprocess.run(["bash", script, *a], capture_output=True, text=True, env=env, timeout=60)
    dropin = tmp_path / "units" / "zoe-night-window.service.d" / "50-router-recover.conf"
    refused = run("--with-router-recover")                                                  # the night unit is not installed yet: refused, nothing written
    assert refused.returncode != 0 and not dropin.exists()
    assert run().returncode == 0
    assert not dropin.exists() and not dropin.parent.exists()                                # a plain install: no router net
    dry = run("--with-router-recover", "--dry-run")
    assert dry.returncode == 0 and f"DRY-RUN: cp {REPO}/scripts/night/systemd/zoe-night-window.service.d/50-router-recover.conf {dropin}" in dry.stdout and not dropin.exists()
    (tmp_path / "calls").write_text("")
    on = run("--with-router-recover")
    assert on.returncode == 0, on.stderr
    assert dropin.read_text() == (REPO / "scripts/night/systemd/zoe-night-window.service.d/50-router-recover.conf").read_text()
    assert "daemon-reload" in (tmp_path / "calls").read_text()
    assert run().returncode == 0 and dropin.exists()                                        # a reinstall keeps it
    assert "installed  zoe-night-window.service.d/50-router-recover.conf" in run("--check").stdout
    un = run("--uninstall")
    assert un.returncode == 0 and not dropin.exists() and list((tmp_path / "units").iterdir()) == []


def _stateful_systemctl(tmp_path, fail_enable_window=False):
    """A systemctl double that remembers zoe-dreaming.timer's state in a file (enable/disable change it), so a sequence of installs can be played."""
    state = tmp_path / "dreaming.state"
    state.write_text("enabled\n")
    shim = tmp_path / "systemctl"
    shim.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        echo "systemctl $*" >> {tmp_path}/calls
        case "$*" in
          *"is-enabled zoe-dreaming.timer"*) cat {state};;
          *"disable --now zoe-dreaming.timer"*) echo disabled > {state};;
          *"enable --now zoe-dreaming.timer"*) echo enabled > {state};;
          *"enable --now zoe-night-window.timer"*) {"exit 1" if fail_enable_window else "exit 0"};;
          *"is-enabled"*) echo disabled; exit 1;;
        esac
        exit 0
        """))
    shim.chmod(0o755)
    env = {**os.environ, "NIGHT_SYSTEMCTL": str(shim), "NIGHT_UNIT_DIR": str(tmp_path / "units"), "NIGHT_DIR": str(tmp_path / "nd"), "HOME": str(tmp_path)}
    return env, state


def test_reinstalling_keeps_the_original_dreaming_state_so_uninstall_still_restores_it(tmp_path):
    """Greptile 1929: the second install saw the timer already disabled and recorded dreaming_timer_was=disabled; uninstall then left neither nightly schedule running."""
    env, state = _stateful_systemctl(tmp_path)
    script = str(REPO / "scripts/night/install_night_window.sh")
    for _ in range(2):
        assert subprocess.run(["bash", script], capture_output=True, text=True, env=env, timeout=60).returncode == 0
    assert state.read_text().strip() == "disabled" and "dreaming_timer_was=enabled" in (tmp_path / "nd" / "INSTALLED").read_text()
    assert subprocess.run(["bash", script, "--uninstall"], capture_output=True, text=True, env=env, timeout=60).returncode == 0
    assert state.read_text().strip() == "enabled"                                              # the dreaming timer is back


def test_a_failed_install_rolls_dreaming_back_and_leaves_a_record_for_uninstall(tmp_path):
    """Greptile 1929: disable-dreaming ran before the record was saved; a failing enable of the window timer then lost the night schedule with no way to restore it."""
    env, state = _stateful_systemctl(tmp_path, fail_enable_window=True)
    script = str(REPO / "scripts/night/install_night_window.sh")
    r = subprocess.run(["bash", script], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode != 0 and state.read_text().strip() == "enabled"                        # rolled back: dreaming still runs tonight
    assert "dreaming_timer_was=enabled" in (tmp_path / "nd" / "INSTALLED").read_text()         # and the record was saved before anything was flipped


def test_the_wrapper_is_shell_clean_and_has_the_restore_net():
    for f in ("night_window.sh", "install_night_window.sh"):
        assert subprocess.run(["bash", "-n", str(REPO / "scripts/night" / f)]).returncode == 0
    sh = (REPO / "scripts/night/night_window.sh").read_text()
    assert "trap restore EXIT" in sh and "--restore-only" in sh and "WINDOW_OPEN" in sh and os.access(REPO / "scripts/night/night_window.sh", os.X_OK)


# ── the pieces it relies on elsewhere ────────────────────────────────────────

def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_dreaming_script_can_skip_or_only_run_the_compaction_trigger(monkeypatch, capsys):
    import asyncio
    import types
    m = _load(REPO / "scripts/maintenance/zoe-nightly-dreaming.py", "zoe_nightly_dreaming_night")
    assert m.parse_args([]).skip_compaction is False and m.parse_args(["--skip-compaction"]).skip_compaction and m.parse_args(["--only-compaction"]).only_compaction
    with pytest.raises(SystemExit):
        m.parse_args(["--skip-compaction", "--only-compaction"])
    calls = []
    monkeypatch.setattr(m, "weekly_index_compaction", lambda *a, **k: calls.append("compaction") or 0)
    assert asyncio.run(m.main(only_compaction=True)) == 0 and calls == ["compaction"]
    assert "compaction trigger complete" in capsys.readouterr().out

    class Ctx:
        async def __aenter__(self): return object()
        async def __aexit__(self, *a): return False

    async def noop(*a, **k): return None

    async def dream(db): return [{"user_id": "demo"}]
    fake = types.SimpleNamespace(init_pool=noop, close_pool=noop, get_db_ctx=lambda: Ctx())
    monkeypatch.setitem(sys.modules, "db_pool", fake)
    monkeypatch.setattr(m, "memory_quality_snapshot", lambda: {"ok": 1})
    monkeypatch.setattr(m, "run_dreaming", dream)
    monkeypatch.setattr(m, "run_music_digest", dream)
    calls.clear()
    assert asyncio.run(m.main(skip_compaction=True)) == 0 and calls == []                    # zoe-data is down: the trigger would silently return 0 ("index health unavailable")
    assert "skipped (--skip-compaction" in capsys.readouterr().out
    assert asyncio.run(m.main()) == 0 and calls == ["compaction"]                             # the default is unchanged: the trigger runs


def test_the_digest_runner_copies_the_loops_body_and_reports_counts_only():
    import asyncio
    d = _load(REPO / "scripts/night/jobs/night_digest.py", "night_digest_job")
    order = []

    async def run_pass():
        order.append("pass")
        return {"results": [{"user_id": "demo"}], "input_seen": True}

    def record(results, input_seen=None):
        order.append("record")
        return {"users": 1, "effect_count": 4, "verdict": "productive", "attempted": 1, "skipped": 0, "errors": 0}

    async def evo():
        order.append("notice")
        return {"count": 2, "text": "a household sentence", "ok": True}

    async def measure():
        order.append("measure")
        raise RuntimeError("non-fatal, like the loop")
    rc, out = asyncio.run(d.run_digest_body(run_pass=run_pass, record=record, evolution=evo, measure=measure))
    assert rc == 0 and order == ["pass", "record", "notice", "measure"]
    assert out["evolution_notice"] == {"count": 2, "ok": True} and out["evolution_measure"] == {"error": "RuntimeError"} and "household" not in json.dumps(out)
    rc2, _ = asyncio.run(d.run_digest_body(run_pass=run_pass, record=lambda r, input_seen=None: {"verdict": "extractor_errors"}, evolution=evo, measure=evo))
    assert rc2 == 3                                                                               # the 12B could not serve the pass: the window runs it again on the 4B
    assert d.scalars({"a": 1, "b": "text", "c": None, "d": True}) == {"a": 1, "c": None, "d": True}


# ── the decode-variance finding: a steady probe, the box's clocks, the one-line summary ─────────

def _sysfs(**over) -> "dict[str, str]":
    f = {f"{nw.SYS_THERMAL}/thermal_zone0/type": "cpu-thermal", f"{nw.SYS_THERMAL}/thermal_zone0/temp": "46375",
         f"{nw.SYS_THERMAL}/thermal_zone1/type": "tj-thermal", f"{nw.SYS_THERMAL}/thermal_zone1/temp": "46531",
         f"{nw.SYS_GPU}/cur_freq": "1173000000", f"{nw.SYS_GPU}/max_freq": "1173000000", f"{nw.SYS_GPU}/min_freq": "1173000000",
         f"{nw.SYS_GPU}/available_frequencies": "306000000 612000000 1173000000",
         f"{nw.SYS_CPU0}/scaling_cur_freq": "1984000", f"{nw.SYS_CPU0}/scaling_max_freq": "1984000", f"{nw.SYS_CPU0}/scaling_min_freq": "1984000",
         f"{nw.SYS_CPU0}/cpuinfo_max_freq": "1984000", f"{nw.SYS_CPU0}/scaling_governor": "schedutil", "/proc/loadavg": "0.50 0.40 0.30 1/900 123\n",
         "/proc/stat": "cpu  100 0 100 800 0 0 0 0 0 0\n"}
    f.update(over)
    return f


def _fake_sysfs(host, files, nvpmodel="NV Power Mode: MAXN_SUPER\n0\n"):
    """Pin every sysfs / procfs read and the nvpmodel query to a fixed answer: the double must never read the machine the tests happen to run on."""
    host.files.update(files)
    host.fixed_reads = set(files)
    real_read, real_run = host.read, host.run

    def read(path):
        if path.startswith(("/sys/", "/proc/loadavg", "/proc/stat")):
            return files.get(path, "")
        return real_read(path)

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv and argv[0] == "nvpmodel":
            host.cmds.append((list(argv), mutating))
            return bk.Result(0, nvpmodel)
        return real_run(argv, timeout, mutating, env)
    host.read, host.run = read, run


def _script_completions(host, replies):
    """The chat-completions curl answers successive replies (completion_tokens, predicted_per_second), the last one repeating."""
    real_run, seq = host.run, list(replies)

    def run(argv, timeout=60.0, mutating=True, env=None):
        if argv and argv[0] == "curl" and argv[-1].endswith("/v1/chat/completions"):
            host.cmds.append((list(argv), mutating))
            n, tps = seq.pop(0) if len(seq) > 1 else seq[0]
            host.sent.append(json.loads(argv[argv.index("-d") + 1]))
            return bk.Result(0, json.dumps({"usage": {"prompt_tokens": 1630, "completion_tokens": n}, "timings": {"prompt_per_second": 158.7, "predicted_per_second": tps}}))
        return real_run(argv, timeout, mutating, env)
    host.run, host.sent = run, []


def test_a_short_first_probe_is_followed_by_a_steady_one_and_the_steady_figure_is_used(tmp_path):
    """The 2026-10-09 finding: 16 tokens generated -> 3.9 tok/s, while the same server sustains 6.6. The window must budget from the steady figure."""
    w, host, _ = make(tmp_path)
    _fake_sysfs(host, _sysfs())
    _script_completions(host, [(16, 3.9), (96, 6.6)])
    out = w.probe_speed("12B")
    assert out["decode_tps"] == 6.6 and out["decode_tps_first"] == 3.9 and out["decode_basis"] == "steady" and out["steady_tokens"] == 96
    assert out["prefill_tps"] == 158.7 and out["completion_tokens"] == 16                                  # prefill and the first request's counts stay the 1.6k request's
    assert len(host.sent) == 2 and nw.STEADY_PROMPT in host.sent[1]["messages"][0]["content"] and host.sent[1]["max_tokens"] == 96
    assert nw.digest_timeout_scale(out["decode_tps"]) == 3 and nw.digest_timeout_scale(3.9) == 5              # the budgets that follow it are 3x, not 5x
    assert any("steady decode 6.6" in e for e in w.rec["events"]) or any("steady decode 6.6" in str(e) for e in w.rec["events"])
    # control: the OLD behaviour (one request, take its figure) is what a 96-token first sample must not trigger a second request for
    (tmp_path / "b").mkdir()
    w2, host2, _ = make(tmp_path / "b")
    _fake_sysfs(host2, _sysfs())
    _script_completions(host2, [(96, 6.4), (96, 1.0)])
    long = w2.probe_speed("12B")
    assert long["decode_tps"] == 6.4 and long["decode_basis"] == "first-request" and len(host2.sent) == 1 and "decode_tps_first" not in long


def test_a_steady_probe_that_also_comes_back_short_keeps_the_first_figure_and_says_it_is_a_lower_bound(tmp_path):
    w, host, _ = make(tmp_path)
    _fake_sysfs(host, _sysfs())
    _script_completions(host, [(16, 3.9), (20, 5.0)])
    out = w.probe_speed("12B")
    assert out["decode_tps"] == 3.9 and out["decode_basis"] == "first-request-short" and "decode_tps_first" not in out
    w.rec["speed"] = {"12B": out}
    assert any("LOWER BOUND" in ln for ln in w.report_lines(0))


def test_box_clock_warnings_name_each_cause_and_a_healthy_box_has_none():
    ok = {"temp_max_c": 46.5, "temp_zone": "tj-thermal", "gpu_cur_hz": 1.173e9, "gpu_max_hz": 1.173e9, "gpu_min_hz": 1.173e9, "gpu_avail_max_hz": 1.173e9,
          "cpu_cur_khz": 1984000, "cpu_max_khz": 1984000, "cpu_min_khz": 1984000, "cpu_hw_max_khz": 1984000, "governor": "schedutil", "power_mode": "MAXN_SUPER", "loadavg1": 0.5, "cpu_busy_pct": 3.0}
    assert nw.clock_warnings(ok, "pre-load") == [] and nw.clock_warnings(ok, "probe") == []
    hot = nw.clock_warnings({**ok, "temp_max_c": 88.0}, "probe")
    assert len(hot) == 1 and "88 C" in hot[0] and "throttles from 95" in hot[0]
    assert any("power mode is 15W" in w for w in nw.clock_warnings({**ok, "power_mode": "15W"}, "pre-load"))
    capped = nw.clock_warnings({**ok, "gpu_max_hz": 612e6, "gpu_cur_hz": 612e6, "gpu_min_hz": 306e6}, "probe")
    assert any("GPU max clock is capped at 52 %" in w for w in capped)
    dipped = nw.clock_warnings({**ok, "cpu_cur_khz": 1_200_000}, "probe")
    assert any("CPU is running at 60 % of its pinned clock" in w for w in dipped)
    idle_ok = nw.clock_warnings({**ok, "gpu_cur_hz": 306e6, "gpu_min_hz": 306e6}, "probe")               # min != max: an idle governor, not a throttle
    assert idle_ok == []
    busy = nw.clock_warnings({**ok, "cpu_busy_pct": 55.0, "loadavg1": 6.2}, "pre-load")
    assert any("55 % busy" in w for w in busy) and any("load average 6.2" in w for w in busy)
    assert nw.clock_warnings({**ok, "cpu_busy_pct": 55.0, "loadavg1": 6.2}, "probe") == []                # the 12B's own load is not a finding at the probe
    assert nw.parse_cpu_busy("cpu  100 0 100 800 0 0 0 0\n", "cpu  200 0 200 900 0 0 0 0\n") == 66.7
    assert nw.parse_cpu_busy("", "cpu  1 0 1 1 0 0 0 0\n") is None


def test_a_hot_throttled_busy_box_warns_but_the_night_still_runs(tmp_path):
    """A warning is not a refusal: Zoe is not put to sleep and woken for nothing, and a slow night is still a night."""
    w, host, _ = make(tmp_path)
    _fake_sysfs(host, _sysfs(**{f"{nw.SYS_THERMAL}/thermal_zone1/temp": "91000", f"{nw.SYS_GPU}/max_freq": "612000000", f"{nw.SYS_GPU}/cur_freq": "612000000"}),
                nvpmodel="NV Power Mode: 15W\n1\n")
    assert w.run() == nw.EXIT_OK, w.outcome
    ev = "\n".join(str(e) for e in w.rec["events"])
    assert "box clocks (pre-load):" in ev and "box clocks (probe):" in ev and "WARNING (probe): the SoC is at 91 C" in ev and "WARNING (pre-load): power mode is 15W" in ev
    assert set(w.rec["clocks"]) == {"pre-load", "probe"} and w.rec["clocks"]["probe"]["warnings"] and any(n.startswith("box (probe):") for n in w.rec["notes"])
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    report = "\n".join(w.report_lines(0))
    assert "box at probe:" in report and "WARNINGS:" in report
    # control: a healthy box logs the same two lines and no WARNING
    (tmp_path / "b").mkdir()
    w2, host2, _ = make(tmp_path / "b")
    _fake_sysfs(host2, _sysfs())
    assert w2.run() == nw.EXIT_OK and not any("WARNING (" in str(e) for e in w2.rec["events"]) and not w2.rec["clocks"]["probe"]["warnings"]


def test_an_unreadable_instrument_never_ends_a_night(tmp_path):
    w, host, _ = make(tmp_path)

    def boom(*a, **k):
        raise OSError("sysfs gone")
    host.read = boom
    assert w.check_box("probe") == {}                                                   # logged, swallowed
    (tmp_path / "b").mkdir()
    w2, host2, _ = make(tmp_path / "b")
    _fake_sysfs(host2, {})                                                              # every file absent: an empty reading, no crash, no warning
    assert w2.check_box("probe") == {"power_mode": "MAXN_SUPER"} and w2.rec["clocks"]["probe"]["warnings"] == []


def test_the_summary_line_is_one_line_of_counts_and_the_newest_real_night_wins(tmp_path):
    rec = {"run_id": "t1", "mode": "night", "outcome": "ok", "exit": 0, "elapsed_min": 58.2, "cap_min": 65.0, "restore_status": "everything back and healthy",
           "arith": {"chosen": "qat ctx 8192 KV q8_0"}, "speed": {"12B": {"decode_tps": 6.6}},
           "jobs": [{"name": "digest", "backend": "12B", "status": "ok"}, {"name": "dreaming", "backend": "12B", "status": "timeout"}, {"name": "night_mind", "backend": "12B", "status": "ok"}]}
    line = nw.summary_line(rec)
    assert "\n" not in line and line.startswith("NIGHT_WINDOW_SUMMARY run=t1 ") and "exit=0" in line and "min=58.2/65.0" in line and "decode_tps=6.6" in line
    assert "jobs=digest:ok@12B,dreaming:timeout@12B,night_mind:ok@12B" in line and "restore='everything back and healthy'" in line
    d = tmp_path / "reports"
    d.mkdir()
    (d / "2026-10-10.json").write_text(json.dumps(rec))
    os.utime(d / "2026-10-10.json", (1000, 1000))
    (d / "2026-10-10-trial.json").write_text(json.dumps({**rec, "mode": "trial", "run_id": "trial"}))        # newer, but a trial: never reported as the night
    (d / "broken.json").write_text("{not json")
    assert "run=t1" in nw.latest_night_summary(d) and "trial" not in nw.latest_night_summary(d)
    assert nw.latest_night_summary(tmp_path / "none").startswith("NIGHT_WINDOW_SUMMARY none:")
    # the CLI path: --summary prints it and exits 0 without taking any lock or touching a unit
    out = subprocess.run([sys.executable, str(REPO / "scripts/night/night_window.py"), "--summary", "--report-dir", str(d)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip() == line


def test_a_real_run_logs_the_summary_line_and_a_dry_run_does_not(tmp_path):
    w, host, cfg = make(tmp_path)
    logged: "list[str]" = []
    w.log = logged.append
    assert w.run() == nw.EXIT_OK
    assert sum(1 for m in logged if str(m).startswith("NIGHT_WINDOW_SUMMARY ")) == 1


def test_the_cells_price_table_covers_the_call_counts_measured_on_the_live_4b():
    """``CELL_CALLS`` was a guess (K9 / K9f / K10 at one MOMENTS call); the CLI now prints every run's real count per cell (``cells.cell_calls``). These are the largest of 6 runs of the
    live 4B on 2026-10-10 (3 runs twice, two prompt versions); a price below them under-plans the window and its watchdog kills the run (the 2026-10-09 failure)."""
    from zmb import cells_budget as cb
    measured = {"K1": (3, 1), "K7": (4, 1), "K8": (3, 1), "K9": (2, 1), "K9f": (2, 1), "K10": (3, 1), "K11": (1, 1), "K12": (1, 0), "K2": (0, 0), "K3": (0, 0), "K4": (0, 0), "K5": (0, 0), "K6": (0, 0)}
    for k, (m, t) in measured.items():
        assert cb.CELL_CALLS[k][0] >= m and cb.CELL_CALLS[k][1] >= t, k
    assert set(cb.CELL_ORDER) == set(cb.CELL_CALLS) == set(measured)


def test_waiting_for_a_quiet_box_does_not_spend_the_windows_cap_or_the_cells_budget(tmp_path):
    """2026-10-10 09:40: the preflight waited 20 min for the voice harness; the 50-minute cap's clock had started at process start, so the cells got 932 s and K9f-K12 were skipped for budget.
    The clock now starts when the window is cleared to stop the stack; the pre-stop wait has its own timeout."""
    from zmb import cells_budget as cb
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cap-min", "50", "--cells-seed", "77"), start=at(12, 0))
    cfg.busy_wait_max_min = 30.0
    host.busy.add("zoe-backup.service")
    real_sleep = host.sleep
    waited = {"s": 0.0}

    def sleep(sec):
        waited["s"] += sec
        if waited["s"] >= 20 * 60:
            host.busy.clear()                                    # the box goes quiet after 20 minutes
        real_sleep(sec)
    host.sleep = sleep
    assert w.run() == nw.EXIT_OK, w.outcome
    assert waited["s"] >= 20 * 60 and w.rec["waited_before_open_min"] >= 19.9
    plan = w.rec["cells_plan"]["12B"]
    assert plan["room_s"] > (50 - cfg.reserve_min) * 60 - 400                     # the 20 waited minutes are not in the room (it was 992 s of 50 min in the real window)
    argv = next(c for c in calls if "argv" in c)["argv"]
    assert argv[argv.index("--cell-seed") + 1] == "77"


def test_cells_picked_without_k1_pay_for_the_pass_k1_would_have_played():
    """Greptile P1: a lone K2 priced at zero calls got a 45 s budget, but it plays the shared pass itself (K1's calls). Charged once per run, only when K1 is not in the set."""
    from zmb import cells_budget as cb
    d, p = 4.7, 153.4
    lone = cb.plan(d, p, 50000.0, keys=["K2"])
    assert lone["expected_s"] == pytest.approx(cb.cell_expected_s("K1", d, p), abs=0.2) and lone["worst_s"] == pytest.approx(cb.cell_worst_s("K1", d, p), abs=0.2)
    two = cb.plan(d, p, 50000.0, keys=["K2", "K3"], runs=2)
    assert two["expected_s"] == pytest.approx(2 * cb.cell_expected_s("K1", d, p), abs=0.2)           # once per run, not once per cell
    with_k1 = cb.plan(d, p, 50000.0, keys=["K1", "K2"])
    assert with_k1["expected_s"] == pytest.approx(cb.cell_expected_s("K1", d, p), abs=0.2)             # K1 is in: nothing extra
    assert lone["watchdog_s"] > 150


def test_repeated_runs_run_exactly_the_cells_the_plan_budgeted(tmp_path):
    """Greptile P1: with --cells-runs 3 and no pick the plan budgets runs of the SELECTED set, but the CLI was not told which: it spent the shared budget on dropped cells."""
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cap-min", "40", "--cells-runs", "3"))
    assert w.run() == nw.EXIT_OK, w.outcome
    argv = next(c for c in calls if "argv" in c)["argv"]
    sel = w.rec["cells_plan"]["12B"]["selected"]
    assert argv[argv.index("--only") + 1] == ",".join(sel) and len(sel) < 13


# ── an interrupted --cells-runs 3 window keeps each cell's MAJORITY (Greptile round 2 on #1982) ───────────────────────────────────────

INTERRUPTED_3_RUNS = (
    "NIGHT_CELL id=K1 verdict=PASS wall_s=10.0 run=0\nNIGHT_CELL id=K2 verdict=FAIL wall_s=10.0 run=0\nNIGHT_CELL id=K3 verdict=PASS wall_s=10.0 run=0\n"
    "NIGHT_CELL id=K1 verdict=FAIL wall_s=10.0 run=1\nNIGHT_CELL id=K2 verdict=FAIL wall_s=10.0 run=1\nNIGHT_CELL id=K3 verdict=FAIL wall_s=10.0 run=1\n"
    "NIGHT_CELL id=K1 verdict=PASS wall_s=10.0 run=2\n")           # killed in run 2, after K1


def test_rebuild_cell_votes_takes_the_majority_over_every_run_and_calls_an_undecided_cell_incomplete():
    verdicts, votes = nw.rebuild_cell_votes(INTERRUPTED_3_RUNS, 3)
    assert votes["K1"] == ["PASS", "FAIL", "PASS"] and verdicts["K1"] == "PASS"                 # the old last-line-wins read FAIL-then-PASS as whatever came last
    assert votes["K2"] == ["FAIL", "FAIL", "MISSING"] and verdicts["K2"] == "FAIL"             # decided against: one more run cannot make 2 of 3
    assert votes["K3"] == ["PASS", "FAIL", "MISSING"] and verdicts["K3"] == "INCOMPLETE"       # the missing run decides it: neither PASS nor FAIL may be claimed
    # a log from before the run tag: the cell's n-th line is run n
    v2, vt2 = nw.rebuild_cell_votes("NIGHT_CELL id=K1 verdict=FAIL wall_s=1.0\nNIGHT_CELL id=K1 verdict=PASS wall_s=1.0\nNIGHT_CELL id=K1 verdict=PASS wall_s=1.0\n", 3)
    assert vt2["K1"] == ["FAIL", "PASS", "PASS"] and v2["K1"] == "PASS"
    # SKIP is not a vote; a single run reads as it always did
    assert nw.rebuild_cell_votes("NIGHT_CELL id=K9 verdict=SKIP wall_s=0 run=0 reason=cell_budget\n", 1)[0] == {"K9": "SKIP"}
    assert nw.rebuild_cell_votes("NIGHT_CELL id=K7 verdict=ERROR wall_s=3.0 run=0\n", 1)[0] == {"K7": "ERROR"}


def test_a_killed_three_run_window_reports_the_majority_and_marks_the_undecided_cells_incomplete(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path, kill=True, argv=("--cells-only", "--cap-min", "50", "--cells-runs", "3", "--cells-pick", "K1,K2,K3"), log_lines=INTERRUPTED_3_RUNS)
    assert w.run() == nw.EXIT_ABORTED
    nmc = w.rec["trial"]["12B"]["night_mind_cells"]
    assert nmc["K1"] == "PASS" and nmc["K2"] == "FAIL" and nmc["K3"] == "INCOMPLETE" and nmc["partial"] and nmc["incomplete"] == 1
    assert nmc["pass"] == 1 and nmc["fail"] == 1 and nmc["votes"]["K3"] == ["PASS", "FAIL", "MISSING"]


# ── --cells-corpus / --cells-trace reach the CLI ──────────────────────────────────────────────────────────────────────────────────────

def test_cells_corpus_and_trace_are_passed_to_the_cli(tmp_path):
    w, host, cfg, calls = _cells_host(tmp_path, argv=("--cells-only", "--cells-pick", "K9f", "--cells-corpus", "zmb-nightheldout-20261010", "--cells-trace", "on"))
    assert w.run() == nw.EXIT_OK, w.outcome
    argv = next(c for c in calls if "argv" in c)["argv"]
    assert argv[argv.index("--seed") + 1] == "zmb-nightheldout-20261010"
    trace = argv[argv.index("--trace") + 1]
    assert trace.endswith("-cells-trace.jsonl") and "/logs/" in trace and w.rec["cells_trace"] == trace
    (tmp_path / "plain").mkdir()
    w1, _h, _cf, calls1 = _cells_host(tmp_path / "plain")
    assert w1.run() == nw.EXIT_OK
    argv1 = next(c for c in calls1 if "argv" in c)["argv"]
    assert "--seed" not in argv1 and "--trace" not in argv1                                       # off by default: nothing is recorded unless asked


def test_cells_corpus_and_trace_are_refused_outside_cells_only(tmp_path):
    ap = nw.build_parser()
    for flag in (["--cells-trace", "on"], ["--cells-corpus", "zmb-x"]):
        with pytest.raises(nw.Refused):
            nw.configure(ap.parse_args(["--trial", *flag]))


# ── every night runs the 12B (owner 2026-10-18: no quiet-night skip); --mode is explicit; a slow night raises the morning alarm ───────

LAST_NIGHT = "2026-10-08T02:50:00"          # the naive local stamp the reports carry in ``started``


def seed_report(cfg, name, *, started=LAST_NIGHT, outcome="ok", exit=0, mode="night", decode=None, run_id=None):
    """A night report as ``write_report`` leaves it (only the fields the decode alert reads)."""
    cfg.report_dir.mkdir(parents=True, exist_ok=True)
    rec = {"run_id": run_id or name, "mode": mode, "outcome": outcome, "exit": exit, "started": started, "jobs": []}
    if decode is not None:
        rec["speed"] = {"12B": {"decode_tps": decode}}
    (cfg.report_dir / f"{name}.json").write_text(json.dumps(rec))


def test_a_night_with_nothing_new_still_loads_the_12b_and_runs_every_job(tmp_path):
    """Owner decision 2026-10-18: the 12B runs EVERY night. The quiet-night skip (#2107) is retired, not defaulted off: no precheck is asked, nothing
    can turn a real night into a noop, and an earlier night's report changes nothing about tonight."""
    w, host, cfg = make(tmp_path)
    seed_report(cfg, "2026-10-08")                                          # what the old watermark read: a night that did its work
    assert w.run() == nw.EXIT_OK and w.outcome == "ok"
    assert any(c.startswith("systemd-run") for c in host.joined())           # the 12B loaded
    assert any(j["name"] == "night_digest.py" for j in host.jobs_run) and any(j["name"] == "zoe-nightly-dreaming.py" for j in host.jobs_run)
    assert not any("night_precheck" in c for c in host.joined()) and "noop" not in w.rec and "precheck" not in w.rec


def test_the_quiet_skip_is_removed_not_hidden(tmp_path):
    """Retire by removing: the opt-out flag, the config field and the precheck script are gone, so no unit or operator can bring the skip back by accident."""
    with pytest.raises(SystemExit):
        nw.build_parser().parse_args(["--no-quiet-skip"])
    assert not hasattr(nw.NightCfg(), "skip_when_quiet") and not hasattr(nw, "Noop")
    assert not (REPO / "scripts" / "night" / "jobs" / "night_precheck.py").exists()


def test_a_refused_night_still_gives_up_on_a_busy_box_at_once(tmp_path):
    """A refused night (already a degraded night) keeps its immediate answer: the 4B fallback runs only on a clear box."""
    w, host, cfg = make(tmp_path)
    w.cfg.max_load_failures = 0
    host.busy.add("zoe-backup.service")
    polls = {"n": 0}
    real_sleep = host.sleep
    host.sleep = lambda s: (polls.__setitem__("n", polls["n"] + 1), real_sleep(s))[1]
    assert w.run() == nw.EXIT_REFUSED and w.jobs == [] and polls["n"] == 0


def test_the_night_mind_mode_is_passed_explicitly_and_defaults_to_what_the_night_has_always_run(tmp_path):
    script = tmp_path / "zoe-night-mind.py"
    script.write_text("# stand-in")
    argv = next(j for j in nw.build_jobs(nw.NightCfg(night_mind_script=script), 8192) if j.name == "night_mind").argv
    assert argv[argv.index("--mode") + 1] == "enforce"
    cfg = nw.configure(nw.build_parser().parse_args(["--night-mind-mode", "shadow"]), nw.NightCfg(night_mind_script=script))
    argv = next(j for j in nw.build_jobs(cfg, 8192) if j.name == "night_mind").argv
    assert argv[argv.index("--mode") + 1] == "shadow"
    assert nw.configure(nw.build_parser().parse_args([]), nw.NightCfg()).night_mind_mode == "enforce"


def test_the_windows_explicit_mode_equals_the_night_mind_clis_own_default():
    """The window pins enforce; the CLI's fallback is enforce too. A change to either must be a decision, so the two are pinned together (docs/knowledge/night-mind.md)."""
    cli = (REPO / "scripts/maintenance/zoe-night-mind.py").read_text()
    assert 'mode = args.mode or ("shadow" if args.dry_run else "enforce")' in cli
    assert nw.NightCfg().night_mind_mode == "enforce"


def slow_night(tmp_path, history, *, argv=()):
    w, host, cfg = make(tmp_path, argv=argv)
    for i, v in enumerate(history):
        seed_report(cfg, f"2026-10-0{i + 1}", started=f"2026-10-0{i + 1}T02:50:00", decode=v)
    return w, host, cfg


def test_a_steady_decode_under_half_the_trailing_median_raises_the_morning_alarm(tmp_path):
    w, host, cfg = slow_night(tmp_path, [9.0, 10.0, 11.0, 10.0])       # median 10; tonight's probe says 4.2 (< 5.0)
    assert w.run() == nw.EXIT_OK
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "DECODE SLOW" in alarm and "4.2 tok/s" in alarm and "median of 10.00" in alarm
    assert "decode_alert" in w.rec
    assert "DECODE_SLOW" in nw.summary_line({**w.rec, "outcome": "ok", "exit": 0})        # the journal line carries it too
    assert not any("/tts" in c or "speak" in c for c in host.joined())                   # a file and a log line, never a voice


@pytest.mark.parametrize("history,why", [([6.0, 8.0, 9.0, 7.0], "median 7.5: 4.2 is not under half of it (3.75)"), ([4.0, 5.0, 6.0], "median 5: 4.2 is not under half of it"),
                                          ([20.0, 20.0], "fewer than three earlier nights: no baseline to judge by"), ([], "no history at all")])
def test_a_normal_or_unmeasurable_night_raises_no_alarm(tmp_path, history, why):
    w, host, cfg = slow_night(tmp_path, history)
    assert w.run() == nw.EXIT_OK
    assert not (cfg.report_dir / "ALARM").exists(), why
    assert "decode_alert" not in w.rec


def test_the_decode_baseline_ignores_trials_and_a_failing_alert_never_fails_the_night(tmp_path):
    w, host, cfg = slow_night(tmp_path, [9.0, 10.0, 11.0])
    seed_report(cfg, "2026-10-05-trial", started="2026-10-05T09:00:00", mode="trial", decode=0.5)      # a trial's number is not the night's baseline
    assert w.decode_history() == [9.0, 10.0, 11.0]
    def boom():
        raise OSError("disk gone")
    w.decode_history = boom                                         # a failing alert logs the failure; the night still reports its own outcome
    assert w.run() == nw.EXIT_OK and w.outcome == "ok" and not (cfg.report_dir / "ALARM").exists()


# ── 2026-10-27: the refused night (a lander), the silent no-op, the retry slots ──────────────────

def _hold_lock(cfg):
    fd = os.open(cfg.lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_brain_lock_held_for_a_minute_is_waited_out_not_refused(tmp_path):
    """2026-10-26: a lander held the box at 02:51 and the window refused with nothing stopped - the whole night lost. Nothing is stopped yet, so waiting is free."""
    w, host, cfg = make(tmp_path)
    box = {"fd": _hold_lock(cfg)}
    real_sleep = host.sleep

    def sleep(sec):
        real_sleep(sec)
        if box["fd"] is not None and host.t - at(2, 50) >= 60:
            os.close(box["fd"])
            box["fd"] = None                                  # the lander finishes and drops the lock a minute in
    host.sleep = sleep
    assert w.run() == nw.EXIT_OK, w.outcome
    assert any("is held" in e["msg"] and e["msg"].startswith("waiting") for e in w.rec["events"])
    assert host.idx("systemd-run") >= 0 and w.rec["waited_before_open_min"] >= 1.0       # the 12B ran, and the wait did not eat the window's own cap


def test_a_lock_held_past_the_busy_wait_still_refuses_and_stops_nothing(tmp_path):
    w, host, cfg = make(tmp_path)
    fd = _hold_lock(cfg)
    try:
        assert w.run() == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    assert "is held" in w.outcome and stopped_nothing(host) and host.t - at(2, 50) >= 120      # it waited busy_wait_max_min (2 min in tests) first


def test_a_lander_that_starts_in_the_gap_before_the_lock_is_waited_out_not_fatal(tmp_path):
    """The exact 2026-10-26 shape: the quiet check passed, then the queue spawned land_voice_pr.sh, and the re-check AFTER taking the lock refused the whole night."""
    w, host, cfg = make(tmp_path)
    real, calls = w.busy_reason, {"n": 0}

    def busy_reason():
        calls["n"] += 1
        return "a voice-PR landing is running" if calls["n"] == 2 else real()          # call 1: the quiet wait; call 2: the re-check under the lock
    w.busy_reason = busy_reason
    assert w.run() == nw.EXIT_OK, w.outcome
    assert any("lock handed back, waiting again (cycle 1)" in e["msg"] for e in w.rec["events"])
    assert host.idx("systemd-run") >= 0 and w.lock_fd is None


def test_a_lander_that_never_goes_away_is_waited_on_until_the_end_by_cutoff_then_refused_with_the_lock_released(tmp_path):
    w, host, cfg = make(tmp_path)
    w.busy_reason = lambda: "a voice-PR landing is running" if w.lock_fd is not None else ""      # only ever visible under the lock
    assert w.run() == nw.EXIT_REFUSED
    assert "Nothing was stopped" in w.outcome and stopped_nothing(host) and w.lock_fd is None
    assert host.t >= at(3, 55) - 35 * 60 - 60, "it must keep waiting until a window no longer fits (no fixed attempt count ends the night early)"
    assert host.t <= at(3, 55) - 35 * 60 + 1
    assert sum(1 for e in w.rec["events"] if "lock handed back" in e["msg"]) > 6


# the silent no-op: exit 0, zero generated tokens, no sign the job had nothing to do ----------------

DIGEST_IDLE = 'NIGHT_JOB digest {"attempted": 0, "effect_count": 0, "errors": 0, "input_seen": false, "skipped": 0, "users": 0, "verdict": "idle"} model=127.0.0.1:11500\n'
DIGEST_SKIPPED = 'NIGHT_JOB digest {"attempted": 0, "errors": 0, "input_seen": true, "skipped": 1, "users": 1, "verdict": "all_skipped_insufficient_activity"} model=127.0.0.1:11500\n'
DIGEST_BROKEN = 'NIGHT_JOB digest {"attempted": 1, "errors": 0, "input_seen": true, "skipped": 0, "users": 1, "verdict": "attempted_no_facts"} model=127.0.0.1:11500\n'
MIND_QUIET = ("night_mind: users kept=2 skipped_synthetic=12\n" + json.dumps({"status": "ok", "members": [
    {"user_id": "a", "status": "skipped", "skipped_reason": "quiet_day", "calls": 0}, {"user_id": "b", "status": "skipped", "skipped_reason": "quiet_day", "calls": 0}]}) + "\n")
MIND_QUIET_BUT_ERROR = json.dumps({"status": "error", "members": [{"user_id": "a", "status": "skipped", "skipped_reason": "quiet_day"}]}) + "\n"     # members look quiet, the run itself failed
MIND_LOAD_ERROR = json.dumps({"status": "load_error", "members": [{"user_id": "a", "status": "load_error"}, {"user_id": "b", "status": "skipped", "skipped_reason": "quiet_day"}]}) + "\n"
OMI_FLAG_OFF = 'NIGHT_JOB omi_day_review status=flag_off days=0 calls=0 stored=0 no_time=0\n'          # ZOE_OMI_DAY_REVIEW off: the default
OMI_LANE_DAY = 'NIGHT_JOB omi_day_review status=lane_day_only days=0 calls=0 stored=0 no_time=0\n'
OMI_NO_TIME = 'NIGHT_JOB omi_day_review status=ok days=2 calls=0 stored=0 no_time=2\n'              # every pending day exceeded the budget: planned deferral
OMI_NO_TIME_BUT_CALLS = 'NIGHT_JOB omi_day_review status=ok days=2 calls=3 stored=1 no_time=1\n'    # real work happened: not an idle verdict
OMI_FILTERED = 'NIGHT_JOB omi_day_review status=ok days=2 calls=0 stored=0 no_time=0 skipped=2\n'                  # input entirely filtered out: no model call was due
OMI_MIXED_DEFERRED_FILTERED = 'NIGHT_JOB omi_day_review status=ok days=3 calls=0 stored=0 no_time=1 skipped=2\n'
OMI_ERROR_DAY = 'NIGHT_JOB omi_day_review status=ok days=2 calls=0 stored=0 no_time=0 skipped=1\n'                  # one day is neither deferred nor skipped (it errored): not idle
DREAM_NO_USERS = "=== Dreaming memory cycle ===\nDREAMING_USERS lookup=ok users=0\nDreaming cycle complete: 0 users processed\n"
DREAM_LOOKUP_SWALLOWED = "=== Dreaming memory cycle ===\nDreaming cycle complete: 0 users processed\n"      # what the service function's swallowed lookup failure printed: NO lookup=ok line
DREAM_NO_USERS_BUT_FAILED = "Dreaming cycle failed: boom\nDreaming cycle complete: 0 users processed\n"
MIND_OFF = json.dumps({"status": "ok", "members": [{"user_id": "a", "status": "off", "mode": "off"}]}) + "\n"
OMI_NONE = 'INFO user_filters: omi_day_review: users kept=0\nNIGHT_JOB omi_day_review status=nothing_to_do days=0 calls=0 stored=0 no_time=0\n'
DREAM_QUIET = "OPEN_LOOPS user=a extracted=0 status=no_messages\nOPEN_LOOPS user=b extracted=0 status=no_messages\nDreaming cycle complete: 2 users processed\n"
DREAM_FAILED_QUIETLY = "OPEN_LOOPS user=a extracted=0 status=llm_failed\nDreaming cycle complete: 1 users processed\n"


@pytest.mark.parametrize("name,text,expect", [
    ("digest", DIGEST_IDLE, True), ("digest", DIGEST_SKIPPED, True), ("digest", DIGEST_BROKEN, False), ("digest", "", False),
    ("night_mind", MIND_QUIET, True), ("night_mind", MIND_LOAD_ERROR, False), ("night_mind", MIND_QUIET_BUT_ERROR, False), ("night_mind", "night_mind: users kept=2\n", False),
    ("omi_day_review", OMI_NONE, True), ("omi_day_review", "INFO nothing here\n", False),
    ("omi_day_review", OMI_FLAG_OFF, True), ("omi_day_review", OMI_LANE_DAY, True), ("omi_day_review", "NIGHT_JOB omi_day_review status=llm_unreachable days=1\n", False),
    ("night_mind", MIND_OFF, True), ("omi_day_review", OMI_FILTERED, True), ("omi_day_review", OMI_MIXED_DEFERRED_FILTERED, True), ("omi_day_review", OMI_ERROR_DAY, False),
    ("dreaming", DREAM_NO_USERS, True), ("dreaming", DREAM_NO_USERS_BUT_FAILED, False), ("dreaming", DREAM_LOOKUP_SWALLOWED, False), ("dreaming", DREAM_QUIET + "Dreaming cycle failed: boom\n", False), ("dreaming", "Dreaming cycle complete: 3 users processed\n", False), ("omi_day_review", OMI_NO_TIME, True), ("omi_day_review", OMI_NO_TIME_BUT_CALLS, False),
    ("dreaming", DREAM_QUIET, True), ("dreaming", DREAM_FAILED_QUIETLY, False), ("dreaming", "Dreaming cycle complete: 1 users processed\n", False),
    ("struggle_proposals", DIGEST_IDLE, False)])
def test_job_idle_evidence_needs_the_jobs_own_word_that_it_had_nothing_to_do(name, text, expect):
    assert bool(nw.job_idle_evidence(name, text)) is expect


def _zero_token_night(tmp_path, logs):
    """A night whose jobs exit 0 and generate NOTHING (the 12B's token counter does not move), writing the given log per job script."""
    script = tmp_path / "zoe-night-mind.py"
    script.write_text("# stand-in")
    omi = tmp_path / "zoe-omi-day-review.py"
    omi.write_text("# stand-in")
    w, host, cfg = make(tmp_path, cfg_kw={"night_mind_script": script, "omi_day_review_script": omi}, argv=["--jobs", "digest,dreaming,night_mind,omi_day_review"])
    real = host.run_watched

    def rw(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        res = real(argv, timeout, env, tick, log_path, interval)
        name = os.path.basename(argv[1]) if len(argv) > 1 else ""
        if name in logs:
            log_path.write_text(logs[name])
            host.tokens -= 1000                                           # the double adds 1000 tokens per job; take them back: the model generated nothing
        return res
    host.run_watched = rw
    return w, host


def test_jobs_that_report_no_input_are_idle_and_the_night_is_ok(tmp_path):
    w, _ = _zero_token_night(tmp_path, {"night_digest.py": DIGEST_IDLE, "zoe-nightly-dreaming.py": DREAM_QUIET, "zoe-night-mind.py": MIND_QUIET, "zoe-omi-day-review.py": OMI_NONE})
    assert w.run() == nw.EXIT_OK, w.outcome
    twelve = {j["name"]: j["status"] for j in w.jobs if j["backend"] == "12B"}
    assert twelve == {"digest": "idle", "dreaming": "idle", "night_mind": "idle", "omi_day_review": "idle"}
    assert any("no input:" in n for j in w.jobs for n in j["notes"]) and "digest:idle@12B" in nw.summary_line({**w.rec, "outcome": "ok", "exit": 0, "jobs": w.jobs})


def test_a_zero_token_job_that_does_not_say_it_was_idle_is_degraded_and_fails_the_night(tmp_path):
    """The instrument that was missing: 'ok, 5 s, 0 tokens' for a job that did nothing must not read as ok."""
    w, _ = _zero_token_night(tmp_path, {"night_digest.py": DIGEST_IDLE, "zoe-nightly-dreaming.py": "all done\n", "zoe-night-mind.py": MIND_QUIET, "zoe-omi-day-review.py": OMI_NONE})
    assert w.run() == nw.EXIT_JOBS_FAILED, w.outcome
    dream = next(j for j in w.jobs if j["name"] == "dreaming" and j["backend"] == "12B")
    assert dream["status"] == "degraded" and any("SILENT NO-OP" in n for n in dream["notes"])
    assert {j["name"] for j in w.jobs if j["status"] == "idle"} >= {"digest", "night_mind", "omi_day_review"}      # the honest idle ones stay idle


def test_a_job_that_generated_tokens_stays_ok_whatever_its_log_says(tmp_path):
    w, host, cfg = make(tmp_path)
    assert w.run() == nw.EXIT_OK
    twelve = {j["name"]: j["status"] for j in w.jobs if j["backend"] == "12B"}
    assert {"digest", "dreaming"} <= set(twelve) and set(twelve.values()) <= {"ok", "skipped"}
    assert nw.night_ran_today(cfg.report_dir, "2026-10-09") == "2026-10-09.json"        # the REAL report name write_report produces is what --skip-if-done searches


# the retry slots ---------------------------------------------------------------------------------

def _report(d, name, **kw):
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps({"mode": "night", "exit": 0, "outcome": "ok", "jobs": [{"backend": "12B"}], **kw}))


def test_a_retry_only_makes_up_for_a_refused_night(tmp_path):
    import datetime as _dt
    d = tmp_path / "r"
    first, retry = _dt.datetime(2026, 10, 27, 2, 50), _dt.datetime(2026, 10, 27, 3, 5)
    assert nw.retry_decision(d, first)[0] is True                                          # the 02:50 slot ALWAYS starts (no report exists yet)
    assert nw.retry_decision(d, retry)[0] is False                                         # a retry slot with no report at all: no positive refusal evidence, so no second window
    d.mkdir()
    (d / "2026-10-27.json").write_text("{not json")
    assert nw.retry_decision(d, retry)[0] is False                                         # an unreadable report is not evidence either
    _report(d, "2026-10-27", exit=nw.EXIT_REFUSED, outcome="refused: a voice-PR landing is running", jobs=[], stack_stopped=False)
    assert nw.retry_decision(d, retry)[0] is True                                          # the 2026-10-26 case: refused, nothing stopped -> retry
    _report(d, "2026-10-27-0305", exit=nw.EXIT_OK)
    assert nw.night_ran_today(d, "2026-10-27") == "2026-10-27-0305.json" and nw.retry_decision(d, _dt.datetime(2026, 10, 27, 3, 15))[0] is False     # a real night ran
    assert nw.night_ran_today(d, "2026-10-28") == ""                                       # another day's report never counts
    for code in (nw.EXIT_JOBS_FAILED, nw.EXIT_ABORTED, nw.EXIT_RESTORE_FAILED):
        _report(d, f"2026-11-0{code}", exit=code, outcome="x")
        assert nw.night_ran_today(d, f"2026-11-0{code}"), f"exit {code}: the window ran, a blind second sleep would not fix it"
    _report(d, "2026-10-29-trial", mode="trial")
    assert nw.night_ran_today(d, "2026-10-29") == "" and nw.retry_decision(d, _dt.datetime(2026, 10, 29, 3, 5))[0] is False      # a trial is not the night


def test_skip_if_done_exits_ok_before_touching_the_box(tmp_path, monkeypatch):
    cfg = nw.NightCfg(report_dir=tmp_path / "reports", night_dir=tmp_path / "night")

    def no_host(_log):
        raise AssertionError("the host was built")
    monkeypatch.setattr(nw, "retry_decision", lambda d, now: (False, "already ran"))
    assert nw.main(["--skip-if-done"], host_factory=no_host, cfg=cfg) == nw.EXIT_OK        # skipped before anything is read or started
    monkeypatch.setattr(nw, "retry_decision", lambda d, now: (True, "first slot"))
    with pytest.raises(AssertionError):                                                    # a go decision proceeds to build the host
        nw.main(["--skip-if-done"], host_factory=no_host, cfg=cfg)


def delay_of(body):
    return int(re.search(r"RandomizedDelaySec=(\d+)", body).group(1)) / 60.0


def test_the_timer_retries_after_the_first_attempt_inside_the_window_that_can_still_fit():
    body = _unit_body("zoe-night-window.timer")
    slots = sorted(int(h) * 60 + int(m) for h, m in re.findall(r"OnCalendar=\*-\*-\* (\d+):(\d+)", body))
    assert slots == [2 * 60, 3 * 60 + 5, 3 * 60 + 15], "02:00 plus the 03:05 and 03:15 retries"
    assert slots[0] == 2 * 60 and len(slots) >= 3, "the 02:00 start plus at least two retries"
    cfg, delay = nw.NightCfg(), delay_of(body)
    assert cfg.end_by - (slots[0] + delay) >= 35 + cfg.reserve_min, "the first start keeps the full usable window (35 min + the restore reserve)"
    for slot in slots:
        assert cfg.end_by - (slot + delay) >= 35, f"{slot // 60:02d}:{slot % 60:02d} + jitter leaves under the 35 min a window needs before end-by (the preflight would refuse it)"
        assert cfg.night_hours[0] <= slot <= cfg.night_hours[1]
    assert slots[-1] > 3 * 60                                                              # a retry actually lands after the old 03:00 horizon
    assert "--skip-if-done" in _exec_start_args(), "every timer slot runs the service: only --skip-if-done keeps a retry off a night that already ran"


def test_repeated_rewaits_are_capped_by_the_absolute_end_by_and_refuse_before_it(tmp_path):
    """Every re-wait used to get its own full timeout, so repeated re-waits could run past end-by. Now each is capped at the time left minus the 35 min a window needs."""
    w, host, cfg = make(tmp_path, start=at(3, 12))                  # 43 min before 03:55: 8 min of room
    state = {"released": None, "n": 0}
    real_release = w.release_lock

    def release():
        if w.lock_fd is not None:
            state["released"], state["n"] = host.t, state["n"] + 1
        real_release()
    w.release_lock = release

    def busy_reason():                                               # a lander under the lock, and for 15 more minutes after each hand-back (longer than the 8 min of room)
        if w.lock_fd is not None or (state["released"] is not None and host.t - state["released"] < 900):
            return "a voice-PR landing is running"
        return ""
    w.busy_reason = busy_reason
    cfg.quiet_wait_max_min = cfg.busy_wait_max_min = 20.0            # the production per-wait bound: far more than the room
    assert w.run() == nw.EXIT_REFUSED
    assert stopped_nothing(host) and w.lock_fd is None
    assert host.t <= at(3, 55) - 35 * 60 + 1, "the process must give up while a 35 min window still fit before end-by, not after cycling past it"
    assert state["n"] >= 1


def test_a_covered_silent_no_op_is_still_reported_as_degraded(tmp_path):
    """A 4B fallback that finishes the job keeps the unit green (like every covered failure) but the silent no-op stays visible in jobs, log and report notes."""
    w, host, cfg = make(tmp_path, argv=["--jobs", "dreaming"])
    real = host.run_watched

    def rw(argv, timeout, env, tick, log_path, interval=5.0, grace_s=15.0):
        res = real(argv, timeout, env, tick, log_path, interval)
        if "11500" in (env or {}).get("GEMMA_SERVER_URL", "") and os.path.basename(argv[1]) == "zoe-nightly-dreaming.py":
            log_path.write_text("all done\n")
            host.tokens -= 1000                                        # the 12B generated nothing and said nothing; the 4B fallback below does real work
        return res
    host.run_watched = rw
    assert w.run() == nw.EXIT_OK, w.outcome
    twelve = next(j for j in w.jobs if j["name"] == "dreaming" and j["backend"] == "12B")
    assert twelve["status"] == "degraded" and any("SILENT NO-OP" in n for n in twelve["notes"])
    assert next(j for j in w.jobs if j["name"] == "dreaming" and j["backend"] == "4B")["status"] == "ok"
    assert any("covered by the 4B fallback" in n for n in w.rec["notes"]) and any("still reported degraded" in e["msg"] for e in w.rec["events"])
    assert "dreaming:degraded@12B" in nw.summary_line({**w.rec, "outcome": "ok", "exit": 0, "jobs": w.jobs})


def test_a_lander_that_grabs_the_lock_between_the_lock_wait_and_taking_it_is_waited_for_too(tmp_path):
    """The window's own take_lock used to raise at once if another process won the lock in the gap after wait_for_lock saw it free."""
    w, host, cfg = make(tmp_path)
    box = {"fd": None, "n": 0}
    real_take, real_sleep = w.take_lock, host.sleep

    def take():
        box["n"] += 1
        if box["n"] == 1:
            box["fd"] = _hold_lock(cfg)                    # the lander wins the race
        real_take()
    w.take_lock = take

    def sleep(sec):
        real_sleep(sec)
        if box["fd"] is not None and host.t - at(2, 50) >= 60:
            os.close(box["fd"])
            box["fd"] = None
    host.sleep = sleep
    assert w.run() == nw.EXIT_OK, w.outcome
    assert any("was taken by another process" in e["msg"] for e in w.rec["events"]) and host.idx("systemd-run") >= 0


def test_a_late_lander_is_waited_on_past_the_per_wait_bound_when_the_end_by_leaves_room(tmp_path):
    """Re-waits are bounded ONLY by end-by minus the window: 25 min of lander with 30 min of room must not be cut at the first waits' bound (2 min in these tests, 20/30 in production)."""
    w, host, cfg = make(tmp_path)
    state = {"released": None}
    real_release = w.release_lock

    def release():
        if w.lock_fd is not None and state["released"] is None:
            state["released"] = host.t
        real_release()
    w.release_lock = release
    w.busy_reason = lambda: "a voice-PR landing is running" if (w.lock_fd is not None and state["released"] is None) or (state["released"] is not None and host.t - state["released"] < 25 * 60) else ""
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.t - state["released"] >= 25 * 60 and host.idx("systemd-run") >= 0


def test_a_refusal_after_the_household_stack_was_stopped_is_not_retry_eligible(tmp_path):
    """choose() refuses AFTER the stops when the 12B cannot fit: exit 2, but Zoe was already put to sleep once - the 03:05 / 03:15 slots must not do it again."""
    import datetime as _dt
    w, host, cfg = make(tmp_path, freed=0.5)
    assert w.run() == nw.EXIT_REFUSED and "no lever set fits" in w.outcome
    rep = json.loads(next(cfg.report_dir.glob("*.json")).read_text())
    assert rep["stack_stopped"] is True and "fallback_4b_ran" in rep
    assert nw.retry_decision(cfg.report_dir, _dt.datetime(2026, 10, 9, 3, 5))[0] is False
    assert nw.retry_decision(cfg.report_dir, _dt.datetime(2026, 10, 9, 3, 5))[1].startswith("tonight's window already ran")
    w2, host2, cfg2 = make(tmp_path / "b")                                                      # control: a refusal with nothing stopped IS eligible
    (tmp_path / "b").mkdir(exist_ok=True)
    fd = _hold_lock(cfg2)
    try:
        assert w2.run() == nw.EXIT_REFUSED
    finally:
        os.close(fd)
    rep2 = json.loads(next(cfg2.report_dir.glob("*.json")).read_text())
    assert rep2["stack_stopped"] is False
    assert nw.retry_decision(cfg2.report_dir, _dt.datetime(2026, 10, 9, 3, 5))[0] is True
    _report(cfg2.report_dir, "2026-10-09-old", exit=nw.EXIT_REFUSED, jobs=[])                    # an old-format refusal (no stack_stopped key) cannot say: treated as ran
    assert nw.night_report_state(cfg2.report_dir, "2026-10-09")[0] == "ran"


def test_the_dreaming_runner_makes_an_empty_user_set_a_positive_signal_and_a_failed_lookup_loud(monkeypatch, capsys):
    import asyncio
    import types
    m = _load(REPO / "scripts/maintenance/zoe-nightly-dreaming.py", "zoe_nightly_dreaming_lookup")
    ran = []

    async def cycle(uid, db=None, run_agent_sync_phase=False):
        ran.append((uid, run_agent_sync_phase))
        return {"user_id": uid}
    state = {"ids": [], "boom": False}

    async def list_ids(sql, params=(), *, db=None):
        if state["boom"]:
            raise RuntimeError("db gone")
        return list(state["ids"])
    fake = types.SimpleNamespace(_list_user_ids=list_ids, _message_owner_users_sql=lambda **k: "SELECT 1", drop_synthetic_users=lambda ids, **k: [i for i in ids if not i.startswith("demo-")],
                                 logger=None, run_dreaming_cycle=cycle)
    monkeypatch.setitem(sys.modules, "memory_digest", fake)
    assert asyncio.run(m.run_dreaming(object())) == []                                    # a REAL empty set: positive line, idle-eligible
    out = capsys.readouterr().out
    assert "DREAMING_USERS lookup=ok users=0" in out and nw.job_idle_evidence("dreaming", out + "Dreaming cycle complete: 0 users processed\n")
    state["boom"] = True
    with pytest.raises(RuntimeError):                                                     # a FAILED lookup raises (main prints "Dreaming cycle failed", exit 1) - never an empty list
        asyncio.run(m.run_dreaming(object()))
    state.update(boom=False, ids=["a", "demo-x", "b"])
    assert len(asyncio.run(m.run_dreaming(object()))) == 2 and ran == [("a", True), ("b", False)]
    assert "users=2" in capsys.readouterr().out


def test_clearance_is_rechecked_after_waiting_for_the_test_lane(tmp_path):
    """Review (#2244): the lane wait runs after the clearance checks; something that started during it must send the window back through its waits."""
    w, host, cfg = make(tmp_path)
    held = os.open(cfg.test_lane_path, os.O_CREAT | os.O_RDWR, 0o666)
    fcntl.flock(held, fcntl.LOCK_EX)
    real_sleep, real_busy, st = host.sleep, w.busy_reason, {"n": 0, "released": False, "fired": False}

    def sleep(sec):
        st["n"] += 1
        if st["n"] >= 2 and not st["released"]:
            fcntl.flock(held, fcntl.LOCK_UN)
            st["released"] = True
        real_sleep(sec)
    host.sleep = sleep

    def busy_reason():
        if st["released"] and w.test_lane_fd is not None and not st["fired"]:
            st["fired"] = True                                     # a backup starts during the lane wait
            return "zoe-backup.service is running"
        return real_busy()
    w.busy_reason = busy_reason
    try:
        assert w.run() == nw.EXIT_OK, w.outcome
    finally:
        os.close(held)
    msgs = [e["msg"] for e in w.rec["events"]]
    assert st["fired"] and any("while waiting for the test lane" in m for m in msgs)
    assert msgs.index(next(m for m in msgs if "while waiting for the test lane" in m)) < msgs.index(next(m for m in msgs if m.startswith("preflight ok")))


def test_last_resort_ngl_never_exceeds_the_configured_count(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--ngl", "8"])
    w.parked_text = PARKED
    try:
        w.load_12b({"levers": {}}, ngl_drop=nw.LOAD_LAST_RESORT_NGL_DROP)
    except Exception:
        pass
    assert w.rec["arith"]["ngl_used"] == 8


# ── 2026-11-06: the router (CPU-only, but it still asks CUDA for memory info) died on NvMap error 12 in every restore try ──

class RouterNvmapHost(FakeHost):
    """The router answers /health only once ``heal_after`` compactions have run before its start (a fragmented NvMap that only a compaction cures)."""
    def __init__(self, *a, heal_after=1, **kw):
        super().__init__(*a, **kw)
        self.heal_after, self.compactions = heal_after, 0

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if argv[:1] == ["sudo"] and "compact_memory" in " ".join(argv):
            self.compactions += 1
        if argv[:3] in (["systemctl", "--user", "start"], ["systemctl", "--user", "restart"]) and argv[-1] == nw.ROUTER:
            if self.compactions >= self.heal_after:
                self.unhealthy.discard(nw.ROUTER)
            else:
                self.unhealthy.add(nw.ROUTER)
        return super().run(argv, timeout, mutating, env)


def _router_make(tmp_path, heal_after):
    w, _host, cfg = make(tmp_path)
    host = RouterNvmapHost(tmp_path, heal_after=heal_after)
    host.files = _host.files
    host.dry = False
    host.log = w.log
    w.host = host
    return w, host, cfg


def test_the_router_gets_a_compaction_before_every_try_and_comes_up_on_a_later_one(tmp_path):
    w, host, cfg = _router_make(tmp_path, heal_after=5)
    assert w.run() == nw.EXIT_OK, w.outcome
    info = w.rec["restore"][nw.ROUTER]
    assert info["ok"] is True and info["attempts"] >= 2                           # the old 2-try limit would have reported it dead
    assert host.count(f"--user reset-failed {nw.ROUTER}") == info["attempts"] - 1  # a start-limit-hit must not block the next try
    assert not cfg.marker.exists()


def test_a_router_that_never_recovers_is_still_reported_after_the_bounded_tries_negative_control(tmp_path):
    w, host, cfg = _router_make(tmp_path, heal_after=10 ** 6)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    spec = nw.HEALTH[nw.ROUTER]
    assert 2 <= w.rec["restore"][nw.ROUTER]["attempts"] <= spec.attempts == 4
    assert host.count(f"--user restart {nw.ROUTER}") == w.rec["restore"][nw.ROUTER]["attempts"] - 1
    assert cfg.marker.exists() and wake_order(host)[-1] == nw.ZOE_DATA            # zoe-data was still woken; the marker keeps the router for --restore-only
    assert spec.budget_s + spec.wait_s < 12 * 60                                  # the budget (plus one last wait) sits inside the 12 min restore reserve


def test_the_router_budget_is_enforced_on_the_clock_not_just_in_the_config(tmp_path):
    """Review (pi, #2318): the tries must stop when the budget is spent, measured on the host clock (every health poll advances it)."""
    w, host, cfg = _router_make(tmp_path, heal_after=10 ** 6)
    spec = nw.HEALTH[nw.ROUTER]
    t0 = host.mono()
    info = w.bring_back(nw.ROUTER)
    spent = host.mono() - t0
    assert info["ok"] is False and spent <= spec.budget_s + 5
    nw.HEALTH[nw.ROUTER] = tight = nw.dataclasses.replace(spec, budget_s=100.0)          # negative control: a tighter budget stops sooner, with fewer tries
    try:
        w2, host2, _ = _router_make(tmp_path / "b", heal_after=10 ** 6) if (tmp_path / "b").mkdir() is None else (None, None, None)
        t1 = host2.mono()
        info2 = w2.bring_back(nw.ROUTER)
        assert host2.mono() - t1 <= tight.budget_s + 5 and info2["attempts"] < info["attempts"]
    finally:
        nw.HEALTH[nw.ROUTER] = spec


def test_only_the_router_gets_the_longer_retry_the_others_keep_one_retry():
    assert nw.HEALTH[nw.ROUTER].compact and nw.HEALTH[nw.ROUTER].attempts > 2
    assert all(nw.HEALTH[u].attempts == 2 and not nw.HEALTH[u].compact for u in (nw.BRAIN, nw.KOKORO, nw.ZOE_DATA))


def test_the_restore_retry_timer_is_tracked_and_installed_and_runs_only_for_a_stuck_marker():
    d = REPO / "scripts/night/systemd"
    svc = (d / "zoe-night-window-restore-retry.service").read_text()
    assert "ConditionPathExists=%h/.zoe/night-window/WINDOW_OPEN" in svc and "night_window.sh --restore-only" in svc and "ExecCondition=" in svc
    assert "OnUnitInactiveSec=" in (d / "zoe-night-window-restore-retry.timer").read_text()
    inst = (REPO / "scripts/night/install_night_window.sh").read_text()
    assert "zoe-night-window-restore-retry.timer" in inst and "zoe-night-window-restore-retry.service" in inst


# ── the restore order, literal, stops included (2026-12-01): speech stopped, compact, the brain with retries until healthy, ONLY THEN speech, router, zoe-data ──

class BrainSecondTryHost(FakeHost):
    """The brain answers /health only after a RESTART (its first start fails, as a fragmented NvMap does)."""
    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if argv[:3] == ["systemctl", "--user", "start"] and argv[-1] == nw.BRAIN:
            self.unhealthy.add(nw.BRAIN)
        if argv[:3] == ["systemctl", "--user", "restart"] and argv[-1] == nw.BRAIN:
            self.unhealthy.discard(nw.BRAIN)
        return super().run(argv, timeout, mutating, env)


def restore_trace(host, after_idx):
    """The restore's events after ``after_idx`` as short literal tokens: compaction, unit verbs (stops included) and the /health probes, repeated polls collapsed."""
    out = []
    for c in host.joined()[after_idx:]:
        if "compact_memory" in c:
            out.append("compact")
        elif m := re.search(r"--user (stop|start|restart|reset-failed) (llama-server|kokoro-tts|functiongemma-router|zoe-data)\.service", c):
            out.append(f"{m.group(1)} {m.group(2)}")
        elif c.startswith("curl") and re.search(r":(11434|10201|11436|8000)/health", c):
            out.append("health " + re.search(r":(\d+)/health", c).group(1))
    return [t for i, t in enumerate(out) if not (i and t == out[i - 1] and t.startswith("health"))]


def _restore_start(host):
    """Index of the 12B's stop: the restore's first act (everything before it is the sleep)."""
    return max(i for i, c in enumerate(host.joined()) if "--user stop zoe-night-12b" in c)


def test_the_restore_stops_speech_compacts_retries_the_brain_checks_health_then_speech_router_zoe_data(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=BrainSecondTryHost)
    assert w.run() == nw.EXIT_OK, w.outcome
    trace = restore_trace(host, _restore_start(host))
    assert trace[:15] == ["stop kokoro-tts", "compact", "start llama-server", "health 11434", "reset-failed llama-server", "compact", "restart llama-server", "health 11434",
                          "start kokoro-tts", "health 10201", "compact", "start functiongemma-router", "health 11436", "start zoe-data", "health 8000"], trace
    assert w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.BRAIN]["attempts"] == 2 and not cfg.marker.exists()


def test_a_brain_that_never_gets_healthy_takes_the_loud_failure_path_with_speech_not_started(tmp_path):
    """Deliberate: speech is NEVER started on top of a brain that did not come back; the router sidecar and zoe-data still are (zoe-data serves lists and the panel without the brain);
    everything is listed in the alarm, no 'restored' claim is made and the marker stays for --restore-only."""
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    after = host.joined()[_restore_start(host):]
    assert any("--user stop kokoro-tts" in c for c in after) and not any("--user start kokoro-tts" in c for c in after), "speech stopped, never started on a dead brain"
    assert sum("--user restart llama-server" in c for c in after) == 1, "the brain had its retry"
    assert any("--user start functiongemma-router" in c for c in after) and any("--user start zoe-data" in c for c in after)
    alarm = (cfg.report_dir / "ALARM").read_text()
    assert "llama-server.service" in alarm and "kokoro-tts.service" in alarm and "RESTORE FAILED" in alarm
    assert w.restore_status.startswith("NOT HEALTHY") and w.restore_ok is False and "everything back and healthy" not in w.restore_status
    assert w.outcome.startswith("failed: the restore did not complete")
    assert cfg.marker.exists(), "the marker stays so --restore-only can finish the job"
    assert not w.rec["restore"][nw.KOKORO]["ok"] and "brain" in w.rec["restore"][nw.KOKORO]["skipped"]


# ── the restore's FAILURE paths: every unit's step is isolated, the status is always set, speech never starts beside a brain that is down (2026-12-01 review of #2782) ──

class FaultyRestoreHost(FakeHost):
    """Injects faults into the RESTORE's own commands only (the sleep's stops stay normal): ``faults`` maps (verb, unit) to "rc" (non-zero result) or "raise"."""
    def __init__(self, *a, faults=None, **kw):
        super().__init__(*a, **kw)
        self.faults, self.restoring = dict(faults or {}), False

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if "--user" in argv and "stop" in argv and argv[-1] == nw.NIGHT_UNITS["llm"]:
            self.restoring = True
        if self.restoring and argv[:2] == ["systemctl", "--user"] and len(argv) == 4:
            how = self.faults.get((argv[2], argv[3]))
            if how == "raise":
                raise OSError(f"injected: {argv[2]} {argv[3]}")
            if how == "rc":
                self.cmds.append((list(argv), mutating))
                return nw.bk.Result(1, "injected")
        return super().run(argv, timeout, mutating, env)


def _started(host, unit):
    return any(f"--user start {unit}" in c or f"--user restart {unit}" in c for c in host.joined())


def _assert_failed_restore_is_honest(w, host, cfg, *, named):
    assert w.restore_ok is False and w.restore_status.startswith("NOT HEALTHY"), w.restore_status
    assert all(u in w.restore_status for u in named), (named, w.restore_status)
    assert "everything back and healthy" not in w.restore_status
    assert not any("--user start kokoro-tts" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):]), "speech never started beside a brain that is down"
    assert _started(host, nw.ROUTER) and _started(host, nw.ZOE_DATA), "the router sidecar and zoe-data are still woken"
    assert cfg.marker.exists() and (cfg.report_dir / "ALARM").exists()


def test_a_partial_sleep_abort_speech_stopped_brain_never_stopped_brain_down_does_not_start_speech(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    w.stopped, w.opened = [nw.KOKORO, nw.ROUTER, nw.ZOE_DATA], True            # the abort came after the speech stop and before the brain stop: the brain is NOT in the list
    w.write_marker()
    assert w.restore() is False
    assert _started(host, nw.BRAIN), "the brain was restored first, whatever the list says"
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


def test_a_restore_only_with_marker_drift_speech_listed_brain_down_does_not_start_speech(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--restore-only"], unhealthy=(nw.BRAIN,))
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    host.files[str(cfg.marker)] = json.dumps({"pid": 1, "run_id": "x", "stopped": [nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]})
    assert w.load_marker() and w.restore() is False
    assert _started(host, nw.BRAIN)
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


def test_marker_drift_with_a_healthy_brain_starts_speech_without_touching_the_brain(tmp_path):
    w, host, cfg = make(tmp_path, argv=["--restore-only"], active={u: u == nw.BRAIN for u in nw.STOP_ORDER})
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    host.files[str(cfg.marker)] = json.dumps({"pid": 1, "run_id": "x", "stopped": [nw.KOKORO, nw.ZOE_DATA]})
    assert w.load_marker() and w.restore() is True
    assert not _started(host, nw.BRAIN) and _started(host, nw.KOKORO) and w.restore_status == "everything back and healthy"


@pytest.mark.parametrize("how", ["rc", "raise"])
def test_a_speech_stop_that_fails_twice_or_raises_is_retried_recorded_and_the_brain_is_still_tried(tmp_path, how):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, faults={("stop", nw.KOKORO): how}, unhealthy=(nw.BRAIN,))
    w.run()
    stops = [c for c in host.joined()[host.idx("--user stop zoe-night-12b"):] if "--user stop kokoro-tts" in c]
    if how == "rc":
        assert len(stops) == 2, "one retry after a non-zero stop"
    else:
        assert sum("raised OSError" in e["msg"] for e in w.rec["events"]) == 2, "a stop that raises is a failed try, retried once"
    assert _started(host, nw.BRAIN), "the brain is tried even though speech could not be stopped"
    assert w.rec["restore"]["speech_stop"]["ok"] is False
    assert "could not be stopped" in w.restore_status
    assert "FAILED" in w.rec["restore"][nw.KOKORO]["skipped"]
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


def test_a_speech_stop_that_fails_while_the_brain_comes_back_is_recorded_but_not_fatal(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, faults={("stop", nw.KOKORO): "rc"})
    assert w.run() == nw.EXIT_OK
    assert w.rec["restore"]["speech_stop"]["ok"] is False and _started(host, nw.KOKORO)


def test_a_brain_start_that_raises_does_not_abandon_the_restore(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, faults={("start", nw.BRAIN): "raise", ("restart", nw.BRAIN): "raise"})
    assert w.run() == nw.EXIT_RESTORE_FAILED
    errs = w.rec["restore"][nw.BRAIN]["errors"]
    assert any("try 1 start" in e for e in errs) and any("try 2 restart" in e for e in errs), "start raised, the restart was still attempted (and raised too) and both are recorded"
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


def test_a_unit_step_that_raises_never_skips_the_later_units_and_the_status_is_always_set(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, faults={("start", nw.ROUTER): "raise", ("restart", nw.ROUTER): "raise"})
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert _started(host, nw.ZOE_DATA) and nw.ROUTER in w.restore_status and w.restore_status.startswith("NOT HEALTHY")
    assert w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.KOKORO]["ok"]


def test_a_transient_stop_that_raises_does_not_abandon_the_restore(tmp_path):
    w, host, cfg = make(tmp_path)
    real, hit = w.stop_transient, []
    w.stop_transient = lambda key: (hit.append(key), (_ for _ in ()).throw(OSError("injected")))[1] if key == "clone4" else real(key)
    assert w.run() == nw.EXIT_OK
    assert hit == ["clone4"], "the injected failure was actually hit"
    assert any("clone4 transient raised" in e["msg"] for e in w.rec["events"])
    assert w.restore_status == "everything back and healthy" and _started(host, nw.ZOE_DATA)


def test_restore_status_is_set_even_when_the_failure_report_itself_raises(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    calls = []
    w.alarm = lambda failed: (calls.append(list(failed)), (_ for _ in ()).throw(OSError("injected")))[1]
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert len(calls) == 1, "the alarm was attempted (and its failure was absorbed by the wrapper, recorded)"
    assert any("the restore alarm raised OSError" in e for e in w.attempt_errors)
    assert w.restore_status.startswith("NOT HEALTHY") and w.restore_ok is False


def test_restore_status_is_set_when_the_restore_loop_itself_blows_up(tmp_path):
    w, host, cfg = make(tmp_path)
    real, n = w.event, [0]

    def flaky(msg, *a, **k):
        n[0] += 1
        if n[0] == 1:
            raise RuntimeError("injected: the very first event of the restore")
        return real(msg, *a, **k)
    w.event = flaky
    assert w.restore() is False
    assert n[0] >= 2, "the injected failure was actually hit (and later events still ran)"
    assert w.restore_status.startswith("NOT HEALTHY") and w.restore_ok is False


# ── the marker is bookkeeping: a failed write never decides whether a service starts (2026-12-01 review of #2782) ──
# Wording: the status stays "everything back and healthy" for the units and gains "; the marker could not be updated (...)"; the report gets the same note.

def _marker_that_fails(w, host, *, from_call=0):
    n = [0]
    real = w.write_marker

    def flaky():
        if getattr(host, "restoring", False):
            n[0] += 1
            if n[0] > from_call:
                raise OSError("injected: the marker is on a full disk")
        return real()
    w.write_marker = flaky
    return n


def test_a_marker_write_that_raises_right_after_a_healthy_brain_still_starts_speech_router_and_zoe_data(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost)
    n = _marker_that_fails(w, host)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert n[0] >= 1 and w.rec["restore"][nw.BRAIN]["ok"]
    assert _started(host, nw.KOKORO) and _started(host, nw.ROUTER) and _started(host, nw.ZOE_DATA)
    assert w.restore_ok is True and w.restore_status.startswith("everything back and healthy") and "the marker could not be updated" in w.restore_status
    assert any("the marker could not be updated" in note for note in w.rec["notes"])


def test_a_marker_write_that_raises_on_every_call_still_starts_every_unit_in_order(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost)
    n = _marker_that_fails(w, host)
    w.run()
    assert n[0] >= 4, "the injected marker failure was hit on every unit"
    assert "the marker could not be updated" in w.restore_status
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    assert all(w.rec["restore"][u]["ok"] for u in nw.RESTORE_ORDER) and w.restore_ok is True


def test_a_marker_write_that_raises_beside_a_dead_brain_still_ends_not_healthy_with_the_note(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, unhealthy=(nw.BRAIN,))
    n = _marker_that_fails(w, host)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert n[0] >= 1, "the injected marker failure was actually hit (router / zoe-data came up and wrote it)"
    assert "the marker could not be updated" in w.restore_status and any("the marker could not be updated" in note for note in w.rec["notes"])
    assert w.restore_status.startswith("NOT HEALTHY") and not any("--user start kokoro-tts" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):])
    assert _started(host, nw.ZOE_DATA)


# ── events are bookkeeping too: a log write that raises never decides a unit's fate (2026-12-01 review of #2782) ──
# Wording: the status stays "everything back and healthy" (or NOT HEALTHY) and gains "; N event(s) could not be written (stderr has them)".

def _log_that_fails(w, host, when):
    real, n = w.log, [0]

    def flaky(msg, *a, **k):
        if getattr(host, "restoring", False) and when(msg):
            n[0] += 1
            raise OSError("injected: the log is unwritable")
        return real(msg, *a, **k)
    w.log = w.safe_log(flaky)          # the same never-raises wrapper the constructor puts around the real writer
    return n


def test_an_event_that_raises_right_after_a_healthy_brain_still_confirms_it_and_starts_the_rest(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost)
    n = _log_that_fails(w, host, lambda m: f"{nw.BRAIN} HEALTHY" in m)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert n[0] >= 1 and w.rec["restore"][nw.BRAIN]["ok"]
    assert _started(host, nw.KOKORO) and _started(host, nw.ROUTER) and _started(host, nw.ZOE_DATA)
    assert w.restore_ok is True and w.restore_status.startswith("everything back and healthy") and "event(s) could not be written" in w.restore_status


def test_an_event_that_raises_on_every_call_still_starts_every_unit_in_order_and_sets_the_status(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost)
    n = _log_that_fails(w, host, lambda m: True)
    w.run()
    assert n[0] > 4
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
    assert w.restore_ok is True and w.restore_status.startswith("everything back and healthy")


def test_an_event_that_raises_on_every_call_beside_a_dead_brain_is_still_not_healthy(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, unhealthy=(nw.BRAIN,))
    n = _log_that_fails(w, host, lambda m: True)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert n[0] > 4 and "event(s) could not be written" in w.restore_status, "the injected log failure was actually hit and reported"
    assert w.restore_status.startswith("NOT HEALTHY") and not any("--user start kokoro-tts" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):])
    assert _started(host, nw.ZOE_DATA)


# ── an exception in a unit's step is followed by a health probe of that unit: the verdict comes from the probe ──

def _raise_after_the_brain_is_up(w):
    """Any exception thrown AFTER the brain came up (here: its bookkeeping) - the brain really is healthy."""
    real, hit = w.book_woken, []

    def boom(unit, info, failed):
        if unit == nw.BRAIN and not hit:
            hit.append(info)
            raise RuntimeError("injected: something after the brain came up")
        return real(unit, info, failed)
    w.book_woken = boom
    return hit


def test_an_exception_after_the_brain_is_healthy_leaves_it_confirmed_and_speech_starts(tmp_path):
    w, host, cfg = make(tmp_path)
    hit = _raise_after_the_brain_is_up(w)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert hit and hit[0]["ok"], "the injection was hit with a healthy brain"
    assert w.rec["restore"][nw.BRAIN]["ok"] and "RuntimeError" in w.rec["restore"][nw.BRAIN]["error"], "the exception is still recorded"
    assert _started(host, nw.KOKORO) and _started(host, nw.ROUTER) and _started(host, nw.ZOE_DATA) and w.restore_ok is True


def test_an_exception_with_the_brain_really_down_fails_it_and_speech_is_not_started(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    hit = _raise_after_the_brain_is_up(w)                    # the exception arrives, but the brain is NOT healthy
    # (book_woken is only reached when bring_back returned; with the brain unhealthy it returns ok False and the injected raise is still the first BRAIN call)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert hit and not hit[0]["ok"]
    assert w.rec["restore"][nw.BRAIN]["ok"] is False and nw.BRAIN in w.restore_status
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


# ── bring_back's retry loop: a RAISED command is a failed command, the retries always run to their limit (2026-12-01 review of #2782) ──
# Control run while writing: the per-command catch removed (a raising start leaves the loop) -> the first two tests fail; restored.

class RaisingStartHost(FaultyRestoreHost):
    """The brain's start/restart commands raise for the first ``n`` calls (``n`` None = always); everything else is normal. A call that does not raise really starts the unit."""
    def __init__(self, *a, raises=1, **kw):
        super().__init__(*a, **kw)
        self.raises, self.raised = raises, 0

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if self.restoring and argv[:2] == ["systemctl", "--user"] and argv[2:3] and argv[2] in ("start", "restart") and argv[-1] == nw.BRAIN:
            if self.raises is None or self.raised < self.raises:
                self.raised += 1
                self.cmds.append((list(argv), mutating))
                raise OSError("injected: systemctl start blew up")
        return super().run(argv, timeout, mutating, env)


def test_a_brain_start_that_raises_once_is_retried_with_a_restart_and_the_brain_comes_back(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=RaisingStartHost, raises=1)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.raised == 1, "the injected raise was actually hit"
    after = host.joined()[host.idx("--user stop zoe-night-12b"):]
    assert any("--user start llama-server" in c for c in after) and any("--user restart llama-server" in c for c in after), "start raised, the restart was still attempted"
    assert w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.BRAIN]["attempts"] >= 2 and w.rec["restore"][nw.BRAIN]["errors"]
    assert _started(host, nw.KOKORO) and w.restore_ok is True


def test_a_brain_start_that_raises_on_every_try_gets_every_retry_then_the_failure_path(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=RaisingStartHost, raises=None)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    limit = nw.HEALTH[nw.BRAIN].attempts
    assert host.raised == limit, f"every one of the {limit} tries ran and raised"
    assert w.rec["restore"][nw.BRAIN]["attempts"] == limit and len(w.rec["restore"][nw.BRAIN]["errors"]) >= limit
    _assert_failed_restore_is_honest(w, host, cfg, named=[nw.BRAIN, nw.KOKORO])


def test_a_raising_reset_failed_or_compaction_does_not_end_the_brain_retries(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=FaultyRestoreHost, faults={("reset-failed", nw.BRAIN): "raise"}, unhealthy=(nw.BRAIN,))
    w.compact_before_brain = lambda: (_ for _ in ()).throw(OSError("injected: compaction blew up"))
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert w.rec["restore"][nw.BRAIN]["attempts"] == nw.HEALTH[nw.BRAIN].attempts
    kinds = " ".join(w.rec["restore"][nw.BRAIN]["errors"])
    assert "reset-failed" in kinds and "compaction" in kinds, "both injected raises were hit and recorded"
    assert any("compaction before the brain raised" in e["msg"] for e in w.rec["events"]), "the restore_brain compaction raise was hit too"


# ── STRUCTURAL: the restore path makes every external call through the one wrapper (2026-12-01) ──────────────────────────────────────────────────────────
# The scan FOLLOWS CALLS from ``NightWindow.restore`` over the OWNED functions (it does not trust a hand-kept list for what is reachable), then checks every owned function:
# no try/except, no direct subprocess / urlopen / open / os.* / Path file call, no direct ``self.host.*`` call (clock reads ``mono`` / ``now`` excepted: no I/O), and no direct call
# of a BOUNDARY method (a primitive that does the I/O: it may only be handed to ``self.attempt(...)`` as a callable). A second check pins the classification: every method an
# owned function references must be OWNED, BOUNDARY or a SINK (``attempt`` / ``event`` / ``safe_log`` - the wrapper family, the only places that catch), so a new helper cannot
# slip in unclassified.

import ast as _ast

_NW_SRC = (REPO / "scripts" / "night" / "night_window.py").read_text()
_OWNED = {"restore", "restore_all", "restore_unit", "settle_after_error", "handle_unit", "start_speech", "restore_brain", "bring_back", "stop_speech", "compact_before_brain", "book_woken", "mark_marker",
          "unit_healthy", "event_note", "alarm_name"}
_BOUNDARY = {"alarm", "cold_start_guard", "poll_health", "stop_transient", "write_marker", "mark_restore_failed", "remove_file", "record_restore", "log_frag", "sudo_ok", "wait_pid_gone", "compact_memory", "contiguous_ok", "probe_once"}
_SINKS = {"attempt", "event", "safe_log"}
_FORBIDDEN_NAMES = {"open", "urlopen"}
_FORBIDDEN_ATTRS = {"write_text", "read_text", "write_bytes", "unlink", "mkdir", "touch", "rename", "replace", "open", "rmtree", "urlopen", "run", "check_output", "Popen", "system"}
_FORBIDDEN_ROOTS = {"subprocess", "os", "urllib", "shutil", "socket", "requests"}
_CLOCK_OK = {"mono", "now"}


def _nightwindow_methods(src=_NW_SRC):
    tree = _ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, _ast.ClassDef) and n.name == "NightWindow")
    return {f.name: f for f in cls.body if isinstance(f, _ast.FunctionDef)}


def _self_refs(fn):
    return {n.attr for n in _ast.walk(fn) if isinstance(n, _ast.Attribute) and isinstance(n.value, _ast.Name) and n.value.id == "self"}


def _chain(node):
    out = []
    while isinstance(node, _ast.Attribute):
        out.append(node.attr)
        node = node.value
    if isinstance(node, _ast.Name):
        out.append(node.id)
    return list(reversed(out))


def _scan(src=_NW_SRC):
    """-> (reachable owned set, list of violations)."""
    methods = _nightwindow_methods(src)
    classified = _OWNED | _BOUNDARY | _SINKS
    reach, todo, bad = set(), ["restore"], []
    while todo:
        name = todo.pop()
        if name in reach:
            continue
        reach.add(name)
        fn = methods[name]
        for ref in _self_refs(fn):
            if ref in methods and ref not in classified:
                bad.append(f"{name}: references the unclassified method self.{ref}")
            if ref in _OWNED and ref not in reach:
                todo.append(ref)
    for name in sorted(reach):
        fn = methods[name]
        for node in _ast.walk(fn):
            if isinstance(node, (_ast.Try, _ast.ExceptHandler)):
                bad.append(f"{name}: try/except at line {node.lineno}")
            if not isinstance(node, _ast.Call):
                continue
            ch = _chain(node.func)
            tail = ch[-1] if ch else ""
            if isinstance(node.func, _ast.Name) and node.func.id in _FORBIDDEN_NAMES:
                bad.append(f"{name}: direct {node.func.id}() at line {node.lineno}")
            if ch[:1] and ch[0] in _FORBIDDEN_ROOTS:
                bad.append(f"{name}: direct {'.'.join(ch)}() at line {node.lineno}")
            if isinstance(node.func, _ast.Attribute) and tail in _FORBIDDEN_ATTRS and ch[:2] != ["self", "attempt"]:
                bad.append(f"{name}: direct .{tail}() at line {node.lineno}")
            if ch[:2] == ["self", "host"] and len(ch) >= 3 and ch[2] not in _CLOCK_OK:
                bad.append(f"{name}: direct self.host.{ch[2]}() at line {node.lineno}")
            if ch[:1] == ["self"] and len(ch) == 2 and ch[1] in _BOUNDARY:
                bad.append(f"{name}: direct call of the boundary method self.{ch[1]}() at line {node.lineno} (hand it to self.attempt)")
    bad += _speech_violations(methods, reach)
    return reach, bad


def _bring_back_args(fn):
    """The argument nodes passed to ``self.bring_back`` in ``fn``, called directly or handed to ``self.attempt(label, self.bring_back, ARG, ...)``."""
    out = []
    for node in _ast.walk(fn):
        if not isinstance(node, _ast.Call):
            continue
        if _chain(node.func) == ["self", "bring_back"] and node.args:
            out.append(node.args[0])
        for i, a in enumerate(node.args):
            if isinstance(a, _ast.Attribute) and _chain(a) == ["self", "bring_back"] and i + 1 < len(node.args):
                out.append(node.args[i + 1])
    return out


def _speech_violations(methods, reach):
    """Speech starts in ONE place. ``start_speech`` asks the brain's health itself and is the only caller of ``bring_back`` that can receive the speech unit: every other caller passes
    the literal BRAIN, or a variable ONLY in a function that dispatches the speech unit to ``start_speech`` first. No list literal anywhere starts / restarts kokoro-tts."""
    bad = []
    ss = methods["start_speech"]
    if not any(_chain(n.func) == ["self", "unit_healthy"] and n.args and isinstance(n.args[0], _ast.Name) and n.args[0].id == "BRAIN" for n in _ast.walk(ss) if isinstance(n, _ast.Call)):
        bad.append("start_speech does not ask unit_healthy(BRAIN) itself")
    if not any(isinstance(a, _ast.Name) and a.id == "KOKORO" for a in _bring_back_args(ss)):
        bad.append("start_speech does not bring_back(KOKORO)")
    for name in sorted(reach - {"start_speech", "bring_back"}):
        fn = methods[name]
        for a in _bring_back_args(fn):
            if isinstance(a, _ast.Name) and a.id == "KOKORO":
                bad.append(f"{name}: bring_back(KOKORO) outside start_speech")
            elif isinstance(a, _ast.Name) and a.id != "BRAIN":                      # a variable that can BE the speech unit: needs the dispatch in the same function
                refs = _self_refs(fn)
                guarded = any(isinstance(n, _ast.Compare) and any(isinstance(x, _ast.Name) and x.id == "KOKORO" for x in _ast.walk(n)) for n in _ast.walk(fn))
                if "start_speech" not in refs or not guarded:
                    bad.append(f"{name}: bring_back({a.id}) can receive the speech unit but the function does not dispatch KOKORO to start_speech first")
            elif not isinstance(a, _ast.Name):
                bad.append(f"{name}: bring_back called with an unreadable argument at line {a.lineno}")
        for node in _ast.walk(fn):
            if isinstance(node, _ast.List) and any(isinstance(e, _ast.Constant) and e.value in ("start", "restart") for e in node.elts) \
                    and any((isinstance(e, _ast.Name) and e.id == "KOKORO") or (isinstance(e, _ast.Constant) and e.value == "kokoro-tts.service") for e in node.elts):
                bad.append(f"{name}: a direct start/restart of the speech unit at line {node.lineno}")
    for name in ("restore_unit", "settle_after_error"):
        if "start_speech" not in _self_refs(methods[name]):
            bad.append(f"{name}: does not dispatch the speech unit to start_speech")
    bad += _loop_and_probe_violations(methods, reach)
    return bad


def _loop_and_probe_violations(methods, reach):
    """(1) The per-unit loop body of ``restore_all`` is the skip test plus ONE ``self.attempt(..., self.handle_unit, ...)`` call: nothing inside a unit's handling can break the loop.
    (2) No single-probe verdict: an ``if`` that tests ``unit_healthy`` may ENTER a full path or return, never record a failure itself (no ``failed.append`` in its body)."""
    bad = []
    loop = next((n for n in _ast.walk(methods["restore_all"]) if isinstance(n, _ast.For) and _chain(n.iter) == ["RESTORE_ORDER"]), None)
    if loop is None:
        bad.append("restore_all: the loop over RESTORE_ORDER is missing")
    else:
        body = loop.body
        okshape = (len(body) == 2 and isinstance(body[0], _ast.If) and any(isinstance(x, _ast.Continue) for x in body[0].body)
                   and isinstance(body[1], _ast.Expr) and isinstance(body[1].value, _ast.Call) and _chain(body[1].value.func) == ["self", "attempt"]
                   and any(isinstance(a, _ast.Attribute) and _chain(a) == ["self", "handle_unit"] for a in body[1].value.args))
        if not okshape:
            bad.append("restore_all: the per-unit loop body is not [skip test, one self.attempt(..., self.handle_unit, ...)]")
    for name in sorted(reach):
        for node in _ast.walk(methods[name]):
            if isinstance(node, _ast.If) and any(isinstance(n, _ast.Attribute) and n.attr == "unit_healthy" for n in _ast.walk(node.test)):
                for sub in (n for st in node.body for n in _ast.walk(st)):
                    if isinstance(sub, _ast.Call) and _chain(sub.func) == ["failed", "append"]:
                        bad.append(f"{name}: a single unit_healthy probe records a failure directly at line {sub.lineno} (it may only enter a full path)")
    return bad


def test_the_restore_path_makes_every_external_call_through_the_one_wrapper():
    reach, bad = _scan()
    assert not bad, bad
    assert reach == _OWNED, f"the functions the scan reached from restore() are not exactly the owned set: {sorted(reach ^ _OWNED)}"
    meths = _nightwindow_methods()
    assert (_OWNED | _SINKS) <= set(meths) and {"alarm", "cold_start_guard", "poll_health", "stop_transient", "write_marker", "remove_file"} <= set(meths)


def test_the_scan_catches_a_direct_call_a_try_and_an_unclassified_helper_negative_controls():
    src = _NW_SRC
    for old, new, needle in [
        ('        for n in (1, 2):\n            r = self.attempt(f"stopping {KOKORO} (try {n}/2)", self.host.run, ["systemctl", "--user", "stop", KOKORO], timeout=90)',
         '        for n in (1, 2):\n            r = self.host.run(["systemctl", "--user", "stop", KOKORO], timeout=90)', "direct self.host.run"),
        ('        self.attempt("compaction before the brain", self.compact_before_brain)\n        info = self.bring_back(BRAIN)',
         '        try:\n            self.compact_before_brain()\n        except Exception:\n            pass\n        info = self.bring_back(BRAIN)', "try/except"),
        ('        r = self.attempt("the marker write", self.write_marker)', '        r = self.write_marker()', "boundary method self.write_marker()"),
        ('    def remove_file(self, path: Path) -> None:', '    def sneaky_helper(self) -> None:\n        pass\n\n    def remove_file(self, path: Path) -> None:', "unchanged"),
    ]:
        assert old in src, old
        mutated = src.replace(old, new, 1)
        if needle == "unchanged":      # an unclassified helper referenced from an owned function
            mutated = mutated.replace("        self.attempt(f\"the {unit} report entry\", self.record_restore, unit, info)\n        if info[\"ok\"]:\n            self.mark_marker()", "        self.attempt(f\"the {unit} report entry\", self.record_restore, unit, info)\n        self.sneaky_helper()\n        if info[\"ok\"]:\n            self.mark_marker()", 1)
            needle = "unclassified method self.sneaky_helper"
        _, bad = _scan(mutated)
        assert any(needle in b for b in bad), (needle, bad)
    for old, new, needle in [
        ('        elif unit == KOKORO:\n            r = self.attempt("the speech start", self.start_speech, failed)       # the brain gate lives in start_speech: never bring_back(KOKORO) from here\n', "", "does not dispatch KOKORO to start_speech first"),
        ('        self.book_woken(KOKORO, self.bring_back(KOKORO), failed)\n        return True', '        self.book_woken(KOKORO, self.bring_back(KOKORO), failed)\n        self.book_woken(KOKORO, self.bring_back(KOKORO), failed)\n        return True', None),
        (None, None, "does not ask unit_healthy(BRAIN) itself"),
        ('        if unit == KOKORO:\n            self.start_speech(failed)\n            return\n', '        if unit == KOKORO:\n            self.book_woken(KOKORO, self.bring_back(KOKORO), failed)\n            return\n', "bring_back(KOKORO) outside start_speech"),
        ('    def remove_file(self, path: Path) -> None:', '    def sneaky_speech(self) -> None:\n        self.host_start = ["systemctl", "--user", "start", KOKORO]\n\n    def remove_file(self, path: Path) -> None:', None),
    ]:
        if old is None:      # the speech gate removed entirely: from the late-probe branch to the end of the full-path branch
            tail = '            brain_ok = self.unit_healthy(BRAIN) or bool(self.restore_brain(failed)["ok"])\n'
            i = src.index("        if BRAIN in failed:\n            # the brain's full path already ran")
            old, new = src[i:src.index(tail) + len(tail)], "        brain_ok = True\n"
        assert old in src, old
        mutated = src.replace(old, new, 1)
        if needle is None and "sneaky_speech" in new:
            mutated = mutated.replace("        self.attempt(f\"the {unit} report entry\", self.record_restore, unit, info)\n        if info[\"ok\"]:\n            self.mark_marker()", "        self.attempt(f\"the {unit} report entry\", self.record_restore, unit, info)\n        x = [\"systemctl\", \"--user\", \"restart\", KOKORO]\n        if info[\"ok\"]:\n            self.mark_marker()", 1)
            needle = "a direct start/restart of the speech unit"
        if needle is None:
            continue                                                           # (a duplicate call inside start_speech itself is allowed: it IS the one place)
        _, bad = _scan(mutated)
        assert any(needle in b for b in bad), (needle, bad)
    for old, new, needle in [
        ('            self.attempt(f"the {unit} handling", self.handle_unit, unit, failed)\n', '            self.event("x")\n            self.attempt(f"the {unit} handling", self.handle_unit, unit, failed)\n', "per-unit loop body is not"),
        ('            self.attempt(f"the {unit} handling", self.handle_unit, unit, failed)\n', '            self.handle_unit(unit, failed)\n', "per-unit loop body is not"),
        ('            if BRAIN not in self.stopped and self.unit_healthy(BRAIN):\n                return', '            if not self.unit_healthy(BRAIN):\n                failed.append(BRAIN)\n                return', "a single unit_healthy probe records a failure directly"),
    ]:
        assert old in src, old
        _, bad = _scan(src.replace(old, new, 1))
        assert any(needle in b for b in bad), (needle, bad)
    helper = src.replace("    def event_note(self) -> str:", "    def event_note(self) -> str:\n        open('/tmp/x').read()", 1)
    assert any("direct open()" in b for b in _scan(helper)[1]), "a direct open() inside an owned helper is flagged"


# ── a PARTIAL restore (speech listed, brain not) whose initial brain probe RAISES: False always means restore_brain with its full retries ──
# Controls run while writing: the probe's raise treated as "healthy" (the brain is never restored) -> the first test fails; the probe's raise treated as a dead brain that skips the
# retries (restore_brain not called) -> both fail.

class ProbeRaisesHost(FaultyRestoreHost):
    """The first ``raises`` brain /health probes made by the restore RAISE; ``heal_on_restart``: the brain only answers after a restart."""
    def __init__(self, *a, raises=1, heal_on_restart=False, **kw):
        super().__init__(*a, **kw)
        self.raises, self.raised, self.heal_on_restart = raises, 0, heal_on_restart

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if self.restoring and argv[:1] == ["curl"] and argv[-1].endswith(":11434/health") and self.raised < self.raises:
            self.raised += 1
            raise OSError("injected: the brain's health probe blew up")
        if self.heal_on_restart and argv[:3] == ["systemctl", "--user", "start"] and argv[-1] == nw.BRAIN:
            self.unhealthy.add(nw.BRAIN)
        if self.heal_on_restart and argv[:3] == ["systemctl", "--user", "restart"] and argv[-1] == nw.BRAIN:
            self.unhealthy.discard(nw.BRAIN)
        return super().run(argv, timeout, mutating, env)


def _partial_restore(tmp_path, **kw):
    w, host, cfg = make(tmp_path, host_cls=ProbeRaisesHost, **kw)
    w.stopped, w.opened = [nw.KOKORO, nw.ROUTER, nw.ZOE_DATA], True          # the marker lists speech (and the rest) but NOT the brain
    w.write_marker()
    host.restoring = True                                                   # the faults apply from here (no sleep ran in this test)
    return w, host, cfg


def test_a_partial_restore_whose_brain_probe_raises_and_the_brain_is_down_runs_the_full_retries(tmp_path):
    w, host, cfg = _partial_restore(tmp_path, unhealthy=(nw.BRAIN,), raises=1)
    assert w.restore() is False
    assert host.raised == 1, "the injected probe raise was actually hit"
    info = w.rec["restore"][nw.BRAIN]
    assert info["attempts"] == nw.HEALTH[nw.BRAIN].attempts and not info["ok"], "restore_brain ran with every retry"
    assert any("--user restart llama-server" in c for c in host.joined())
    assert any("health probe raised OSError" in e for e in w.attempt_errors)
    assert not any("--user start kokoro-tts" in c for c in host.joined()) and w.restore_status.startswith("NOT HEALTHY")
    assert _started(host, nw.ROUTER) and _started(host, nw.ZOE_DATA)


def test_a_partial_restore_whose_brain_probe_raises_and_the_brain_comes_back_on_the_retry_starts_speech(tmp_path):
    w, host, cfg = _partial_restore(tmp_path, unhealthy=(nw.BRAIN,), raises=1, heal_on_restart=True)
    assert w.restore() is True
    assert host.raised == 1 and w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.BRAIN]["attempts"] == 2
    assert _started(host, nw.KOKORO) and w.restore_ok is True


def test_a_partial_restore_whose_brain_probe_raises_once_but_the_brain_is_healthy_needs_no_restart(tmp_path):
    w, host, cfg = _partial_restore(tmp_path, raises=1)             # the brain is in fact up
    assert w.restore() is True
    assert host.raised == 1
    assert w.rec["restore"][nw.BRAIN]["ok"] and w.rec["restore"][nw.BRAIN]["attempts"] == 0 and "re-probe" in w.rec["restore"][nw.BRAIN]["note"], "the full path re-probes first"
    assert not any("--user restart llama-server" in c or "--user start llama-server" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):]), "a brain that answers is never restarted"
    assert _started(host, nw.KOKORO) and _started(host, nw.ZOE_DATA)


# ── the wake order, derived from the RECORDED COMMAND SEQUENCE (the constant it is compared with is not consulted) ──
# Control run while writing: two units swapped in RESTORE_ORDER -> this test fails (``wake_order`` above cannot see it: it iterates the same constant).

def recorded_wake_order(host):
    out = []
    for c in host.joined()[host.idx("--user stop zoe-night-12b"):]:
        m = re.search(r"--user start (llama-server|kokoro-tts|functiongemma-router|zoe-data)\.service", c)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def test_the_restore_wakes_brain_speech_router_zoe_data_in_that_literal_order_from_the_recorded_commands(tmp_path):
    w, host, cfg = make(tmp_path)
    assert w.run() == nw.EXIT_OK
    assert recorded_wake_order(host) == ["llama-server", "kokoro-tts", "functiongemma-router", "zoe-data"]


# ── speech starts in ONE place, which asks the brain itself (2026-12-01) ──
# Control run while writing: settle_after_error routed straight to bring_back for the speech unit -> the dead-brain test fails (and the scan does).

def test_a_speech_step_that_raises_beside_a_dead_brain_never_starts_speech_in_the_error_settlement(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    real, hit = w.start_speech, []

    def flaky(failed):
        if not hit:
            hit.append(1)
            raise RuntimeError("injected: the speech step blew up before it decided anything")     # past every attempt: only settle_after_error can answer
        return real(failed)
    w.start_speech = flaky
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert hit, "the injected raise was actually hit"
    assert any("the kokoro-tts.service step raised RuntimeError" in e for e in w.attempt_errors)
    assert not any("--user start kokoro-tts" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):]), "speech never started beside a dead brain"
    assert w.restore_status.startswith("NOT HEALTHY") and nw.KOKORO in w.restore_status and _started(host, nw.ZOE_DATA)


def test_a_failing_report_entry_for_the_speech_skip_is_absorbed_and_speech_stays_down(tmp_path):
    w, host, cfg = make(tmp_path, unhealthy=(nw.BRAIN,))
    real, hits = w.record_restore, []
    w.record_restore = lambda unit, info: (hits.append(unit), (_ for _ in ()).throw(OSError("injected: the report entry cannot be written")))[1] if unit == nw.KOKORO else real(unit, info)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert nw.KOKORO in hits, "the injected raise was actually hit"
    assert not any("--user start kokoro-tts" in c for c in host.joined()[host.idx("--user stop zoe-night-12b"):])
    assert w.restore_status.startswith("NOT HEALTHY") and nw.KOKORO in w.restore_status


def test_a_speech_step_that_raises_with_a_healthy_brain_and_speech_down_is_started_by_start_speech(tmp_path):
    w, host, cfg = make(tmp_path)
    real, hit = w.start_speech, []

    def flaky(failed):
        if not hit:
            hit.append(1)
            raise RuntimeError("injected: the speech step blew up before it started anything")
        return real(failed)
    w.start_speech = flaky
    assert w.run() == nw.EXIT_OK, w.outcome
    assert hit and _started(host, nw.KOKORO) and w.rec["restore"][nw.KOKORO]["ok"]
    assert w.restore_ok is True and any("the speech start" in e or "the kokoro-tts.service step raised" in e for e in w.attempt_errors)


# ── the speech gate is the brain's FULL path, never a single probe; and nothing inside one unit's handling can stop a later unit (2026-12-01) ──
# Controls run while writing: the gate made a single probe (a failed probe skips speech) -> the first gate test fails; restore_brain without its re-probe (a healthy brain is restarted)
# -> the no-restart test fails; the per-unit loop calling handle_unit directly (an exception ends the loop) -> the settle tests fail.

class GateProbeHost(FaultyRestoreHost):
    """From the moment ``armed`` (speech is about to start): the first brain probe RAISES; ``kill_brain``: the brain then really goes down (``heal_on_restart``: it answers again after a restart)."""
    def __init__(self, *a, kill_brain=False, heal_on_restart=False, **kw):
        super().__init__(*a, **kw)
        self.armed, self.raised, self.kill_brain, self.heal_on_restart = False, 0, kill_brain, heal_on_restart

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if self.armed and argv[:1] == ["curl"] and argv[-1].endswith(":11434/health") and self.raised < 1:
            self.raised += 1
            if self.kill_brain:
                self.unhealthy.add(nw.BRAIN)
            raise OSError("injected: the gate's first brain probe failed")
        if self.heal_on_restart and argv[:3] == ["systemctl", "--user", "restart"] and argv[-1] == nw.BRAIN:
            self.unhealthy.discard(nw.BRAIN)
        return super().run(argv, timeout, mutating, env)


def _arm_at_the_speech_gate(w, host):
    real = w.start_speech
    w.start_speech = lambda failed: (setattr(host, "armed", True), real(failed))[1]


def test_a_transient_failure_of_the_speech_gate_probe_with_a_healthy_brain_starts_speech_without_a_brain_restart(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=GateProbeHost)
    _arm_at_the_speech_gate(w, host)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.raised == 1, "the injected gate-probe failure was actually hit"
    after = host.joined()[host.idx("--user stop zoe-night-12b"):]
    assert sum("--user start llama-server" in c for c in after) == 1 and not any("--user restart llama-server" in c for c in after), "a brain that answers is never restarted"
    assert _started(host, nw.KOKORO) and w.restore_ok is True


def test_the_speech_gate_probe_failing_with_the_brain_really_down_runs_the_full_retries_then_starts_speech_only_if_healthy(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=GateProbeHost, kill_brain=True, heal_on_restart=True)
    _arm_at_the_speech_gate(w, host)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.raised == 1
    info = w.rec["restore"][nw.BRAIN]
    assert info["ok"] and info["attempts"] == nw.HEALTH[nw.BRAIN].attempts, "the gate entered restore_brain, whose retries ran (start, then restart)"
    after = host.joined()
    assert after.index(next(c for c in after if "--user restart llama-server" in c)) < host.idx("--user start kokoro-tts", host.idx("--user stop zoe-night-12b")), "speech only after the brain was healthy"
    assert _started(host, nw.KOKORO)


def test_the_speech_gate_with_a_brain_that_stays_down_runs_the_retries_and_never_starts_speech(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=GateProbeHost, kill_brain=True)
    _arm_at_the_speech_gate(w, host)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert host.raised == 1
    after = host.joined()[host.idx("--user stop zoe-night-12b"):]
    assert sum("--user restart llama-server" in c for c in after) == 1, "the full path's retry ran once"
    assert not any("--user start kokoro-tts" in c for c in after) and w.restore_status.startswith("NOT HEALTHY") and _started(host, nw.ZOE_DATA)


@pytest.mark.parametrize("unit", [nw.BRAIN, nw.KOKORO, nw.ROUTER])
def test_a_unit_whose_step_and_error_settlement_both_raise_never_stops_a_later_unit_and_the_status_is_not_healthy(tmp_path, unit):
    w, host, cfg = make(tmp_path)
    hit = []
    real_step, real_settle, real_brain = w.restore_unit, w.settle_after_error, w.restore_brain

    def step(u, failed):
        if u == unit:
            hit.append("step")
            raise RuntimeError("injected: the unit's step")
        return real_step(u, failed)

    def settle(u, failed, err):
        if u == unit:
            hit.append("settle")
            raise RuntimeError("injected: the unit's settlement")
        return real_settle(u, failed, err)

    def brain(failed):
        if unit == nw.BRAIN:
            hit.append("brain")
            raise RuntimeError("injected: the brain's full path")
        return real_brain(failed)
    w.restore_unit, w.settle_after_error, w.restore_brain = step, settle, brain
    w.run()
    assert "step" in hit and "settle" in hit, "both injected raises were actually hit"
    later = [u for u in nw.RESTORE_ORDER if nw.RESTORE_ORDER.index(u) > nw.RESTORE_ORDER.index(unit)]
    assert all(_started(host, u) for u in later if u != nw.KOKORO or unit != nw.BRAIN), "every later unit is still woken"
    assert w.restore_status and w.restore_status.startswith("NOT HEALTHY") and unit in w.restore_status and w.restore_ok is False


# ── follow-up (2026-12-01): no duplicate method names; the speech stop is logged; the late brain probe ──

def test_no_class_or_module_defines_a_function_name_twice():
    """A second ``def`` of the same name silently replaces the first (the dead early ``compact_before_brain`` did). Scans EVERY class and the module of night_window.py."""
    def dups(tree):
        out = []
        scopes = [tree] + [n for n in _ast.walk(tree) if isinstance(n, _ast.ClassDef)]
        for sc in scopes:
            names = [f.name for f in sc.body if isinstance(f, (_ast.FunctionDef, _ast.AsyncFunctionDef))]
            out += [(getattr(sc, "name", "<module>"), n) for n in set(names) if names.count(n) > 1]
        return out
    assert dups(_ast.parse(_NW_SRC)) == []
    mutated = _NW_SRC.replace("    def event_note(self) -> str:", "    def attempt(self, *a, **k):\n        pass\n\n    def event_note(self) -> str:", 1)
    assert ("NightWindow", "attempt") in dups(_ast.parse(mutated)), "control: a duplicated method is found"


def test_the_explicit_speech_stop_is_logged_with_its_result(tmp_path):
    w, host, cfg = make(tmp_path)
    assert w.run() == nw.EXIT_OK
    assert any(e["msg"] == "RESTORE: kokoro-tts.service stopped before the brain (1 try)" for e in w.rec["events"])
    (tmp_path / "rc").mkdir()
    w2, host2, cfg2 = make(tmp_path / "rc", host_cls=FaultyRestoreHost, faults={("stop", nw.KOKORO): "rc"})
    w2.run()
    msgs = [e["msg"] for e in w2.rec["events"]]
    assert "RESTORE: stopping kokoro-tts.service failed (try 1/2)" in msgs and "RESTORE: stopping kokoro-tts.service failed (try 2/2)" in msgs
    assert not any("stopped before the brain" in m for m in msgs)


class LateBrainHost(FakeHost):
    """The brain never answers during its retries; from the moment ``armed`` (the speech gate's late probe) it does - unless ``stay_down``."""
    def __init__(self, *a, stay_down=False, **kw):
        super().__init__(*a, **kw)
        self.armed, self.stay_down = False, stay_down
        self.counting, self.brain_health_requests, self.sleeps = False, 0, []      # scoped to the speech gate's late check (inside start_speech)

    def sleep(self, s):
        if self.counting:
            self.sleeps.append(s)
        super().sleep(s)

    def run(self, argv, timeout=60.0, mutating=True, env=None):
        if self.counting and argv[:1] == ["curl"] and argv[-1].endswith(":11434/health"):
            self.brain_health_requests += 1
        if self.armed and not self.stay_down and argv[:1] == ["curl"] and argv[-1].endswith(":11434/health"):
            self.unhealthy.discard(nw.BRAIN)
        return super().run(argv, timeout, mutating, env)


def _arm_at_the_late_probe(w, host):
    real = w.start_speech

    def gated(failed):
        host.armed = host.counting = True            # counting is scoped to start_speech: the late check is the only brain /health request there
        try:
            return real(failed)
        finally:
            host.counting = False
    w.start_speech = gated


def test_a_brain_that_answers_the_late_probe_after_its_retries_failed_gets_speech_and_a_corrected_verdict(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=LateBrainHost, unhealthy=(nw.BRAIN,))
    _arm_at_the_late_probe(w, host)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert w.restore_status == "everything back and healthy" and w.restore_ok is True      # wording: the brain's failed verdict is replaced, the status is the normal healthy one
    info = w.rec["restore"][nw.BRAIN]
    assert info["ok"] and "late probe" in info["note"], "the report entry is corrected"
    after = host.joined()[host.idx("--user stop zoe-night-12b"):]
    assert sum("--user restart llama-server" in c for c in after) == 1, "the late probe is a probe only: no new retries"
    assert _started(host, nw.KOKORO) and not cfg.marker.exists()
    assert host.brain_health_requests == 1, "the late check is ONE health request, not a poll"


def test_a_brain_still_down_at_the_late_probe_gets_no_speech_and_the_status_stays_not_healthy(tmp_path):
    w, host, cfg = make(tmp_path, host_cls=LateBrainHost, unhealthy=(nw.BRAIN,), stay_down=True)
    _arm_at_the_late_probe(w, host)
    assert w.run() == nw.EXIT_RESTORE_FAILED
    assert host.armed and w.restore_status.startswith("NOT HEALTHY") and nw.BRAIN in w.restore_status and nw.KOKORO in w.restore_status
    after = host.joined()[host.idx("--user stop zoe-night-12b"):]
    assert not any("--user start kokoro-tts" in c for c in after) and sum("--user restart llama-server" in c for c in after) == 1
    assert host.brain_health_requests == 1 and host.sleeps == [], "ONE health request and no ~20 s poll (no sleeps) while the brain stays down"


# ---- --refuse-start: the deploy's start lock was never free (review on #2778, 2026-12-07) ----------------------------

@pytest.mark.parametrize("start", [at(2, 15), at(3, 16)])
def test_a_start_refused_for_the_deploy_lock_starts_nothing_and_leaves_a_refused_report_the_retry_slots_see(tmp_path, start):
    """The launcher could not get the start lock: the driver is run only to write the refusal down. Nothing is asked of the box, stopped, started or run - not even the 4B
    fallbacks or the sleep-independent stages, at any hour - and the report is an ordinary refused one, so ``retry_decision`` runs the next slot.
    Control run 2026-12-07: the `refuse_start` guards removed from the finally block and after_restore -> at 03:16 the fallbacks run and `host.jobs_run == []` fails."""
    w, host, cfg = make(tmp_path, start=start, argv=["--after-stages", ",".join(nw.POST_STAGE_NAMES)])
    w.refuse_start = "the start lock was not free after 900s"
    assert w.run() == nw.EXIT_REFUSED and w.outcome.startswith("refused: the start lock")
    assert host.jobs_run == [] and stopped_nothing(host) and not [c for c in host.joined() if "--user start" in c or "night-flow-stage" in c]
    assert w.lock_fd is None and not w.opened
    rep = json.loads(next(cfg.report_dir.glob("*.json")).read_text())
    assert rep["mode"] == "night" and rep["exit"] == nw.EXIT_REFUSED and rep["stack_stopped"] is False
    day = nw.dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d")
    assert nw.night_report_state(cfg.report_dir, day)[0] == "refused"
    go, why = nw.retry_decision(cfg.report_dir, nw.dt.datetime.fromtimestamp(start).replace(hour=3, minute=5))
    assert go and "refused" in why


def test_the_refuse_start_argument_reaches_the_window_and_the_presleep_refuses_with_it(tmp_path, capsys):
    args = nw.build_parser().parse_args(["--presleep", "--refuse-start", "the start lock was not free"])
    assert args.refuse_start == "the start lock was not free"
    assert nw.main(["--presleep", "--refuse-start", "the start lock was not free"], host_factory=lambda lg: pytest.fail("the pre-sleep must not even build a host")) == nw.EXIT_START_LOCKED
    assert "nothing started" in capsys.readouterr().err
