"""Named night profiles in ``scripts/night/night_window.py``: the 12b default is byte-identical to the night before profiles existed; 26b-tuned loads its fixed
bundle behind the night LLM proxy; a 26B that cannot load hands the night to the 12b the SAME night; the load-failure breaker counts per profile.

Nothing here starts a model, a server or a network connection: ``FakeHost`` (tests/unit/test_night_window.py) answers every command, and the proxy is a double.
"""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_night_window as T  # noqa: E402
from test_night_window import _private_locks  # noqa: E402,F401 - the autouse fixture: private lock paths, the router flag

nw, make, stopped_nothing, wake_order = T.nw, T.make, T.stopped_nothing, T.wake_order
REPO = T.REPO
P26 = nw.NIGHT_PROFILES["26b-tuned"]
F26 = f"{nw.HOME}/{P26.model_file}"
RESIDENT = 6_500_000_000

# The 12B command and the jobs' model wiring as origin/main built them BEFORE profiles existed: origin/main's night_window.py run through THIS harness, from the
# committed fixture unit ``test_night_window.PARKED`` (make() serves it as the parked deep-brain unit; nothing reads the box's units), with every host-derived
# NightCfg default pinned (``PIN``) and a clean environment (env -i, empty HOME). <HOME> = nw.HOME, <REPO> = the checkout, <PY> = the interpreter.
#: the NightCfg fields whose class defaults come from the host (/etc/nv_tegra_release, NIGHT_* env vars, HOME): pinned to the Jetson defaults so the box, CI and an
#: offline run build the same command. ``unified`` is the one that differed (a CI runner has no /etc/nv_tegra_release).
PIN = dict(binary=f"{nw.HOME}/llama.cpp-b11194/build-jetson/bin/llama-server", unified=True, fit_off=True, mlock=False, ngl=34, batch=512, ubatch=128,
           cache_ram_mib=512, port=11500, ctx_choice=8192, kv_choice="q8_0", margin_mib=0.0, job_reserve_mib=700.0, night_mind_cmd="")
GOLDEN_12B = ["systemd-run", "--user", "--unit=zoe-night-12b", "--collect", "--quiet", "--property=LimitMEMLOCK=infinity", "--property=MemorySwapMax=0", "--setenv=LD_LIBRARY_PATH=<HOME>/llama.cpp-b11194/build-jetson/bin", "--setenv=GGML_CUDA_ENABLE_UNIFIED_MEMORY=1", "--", "<HOME>/llama.cpp-b11194/build-jetson/bin/llama-server", "--model", "<HOME>/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf", "--host", "127.0.0.1", "--port", "11500", "--ctx-size", "8192", "--n-gpu-layers", "34", "--parallel", "1", "--batch-size", "512", "--ubatch-size", "128", "--cont-batching", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "--flash-attn", "on", "--temp", "0.7", "--top-k", "64", "--top-p", "0.95", "--jinja", "--reasoning", "off", "--metrics", "--cache-ram", "512", "--fit", "off"]
#: (argv, model env) of every job of that run, in order: two on the 12B, the index compaction on the 4B after the wake (<REPO> = the checkout, <PY> = the interpreter)
GOLDEN_JOBS = [
    {"argv": ["<PY>", "<REPO>/scripts/night/jobs/night_digest.py"], "env": {"GEMMA_SERVER_URL": "http://127.0.0.1:11500/v1", "ZOE_DIGEST_LLM_TIMEOUT_SCALE": "5", "MEMORY_DIGEST_MODEL": "gemma-4-12b-it-qat-q4_0.gguf", "MALLOC_ARENA_MAX": "2", "PYTHONDONTWRITEBYTECODE": "1"}},
    {"argv": ["<PY>", "<REPO>/scripts/maintenance/zoe-nightly-dreaming.py", "--skip-compaction"], "env": {"GEMMA_SERVER_URL": "http://127.0.0.1:11500/v1", "ZOE_DIGEST_LLM_TIMEOUT_SCALE": "5", "MEMORY_DIGEST_MODEL": "gemma-4-12b-it-qat-q4_0.gguf", "MALLOC_ARENA_MAX": "2", "PYTHONDONTWRITEBYTECODE": "1"}},
    {"argv": ["<PY>", "<REPO>/scripts/maintenance/zoe-nightly-dreaming.py", "--only-compaction"], "env": {"GEMMA_SERVER_URL": "http://127.0.0.1:11434/v1", "ZOE_DIGEST_LLM_TIMEOUT_SCALE": "1", "MEMORY_DIGEST_MODEL": None, "MALLOC_ARENA_MAX": "2", "PYTHONDONTWRITEBYTECODE": "1"}},
]


class FakeProxy:
    made: "list[FakeProxy]" = []

    def __init__(self, upstream, profile, stats, speed_scale=None):
        self.upstream, self.profile, self.stats_path, self.speed_scale = upstream, profile, stats, speed_scale
        self.port, self.timeout_scale, self.started, self.stopped = 41777, 2.4, False, False
        FakeProxy.made.append(self)

    def start(self):
        self.started = True
        return self

    def stop(self):
        self.stopped = True

    def stats(self):
        return {"profile": self.profile, "timeout_scale": self.timeout_scale, "calls": 3, "calls_ok": 3, "retries": 1, "leaked": 1}


@pytest.fixture(autouse=True)
def _fresh_proxies():
    FakeProxy.made = []


def night(tmp_path, profile=None, *, with_26b=True, **kw):
    argv = list(kw.pop("argv", ())) + ([f"--night-profile={profile}"] if profile is not None else [])
    kw["cfg_kw"] = {**PIN, **kw.get("cfg_kw", {})}                 # host-independent: the same command on the box, in CI and offline
    w, host, cfg = make(tmp_path, argv=argv, **kw)
    if with_26b:
        host.sizes[F26] = 15_000_000_000
    w.proxy_factory = FakeProxy
    w.resident_split = lambda path, n: {"total": 15_000_000_000, "experts_cpu": 15_000_000_000 - RESIDENT, "resident": RESIDENT}
    w.llama_build = lambda binary: nw.REQUIRED_BUILD          # the build check runs a real binary; tests that exercise it replace this with the real method
    return w, host, cfg


def llm_starts(host):
    return [a for a, _m in host.cmds if a[0] == "systemd-run" and "--unit=zoe-night-12b" in a]


def model_of(argv):
    return argv[argv.index("--model") + 1]


# ── the default path is unchanged ──

def test_the_12b_default_builds_exactly_the_command_and_job_env_of_the_code_before_profiles(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    runs = []
    for i, profile in enumerate((None, "12b", "")):           # no argument, the unit's default value, an empty env-file value
        (tmp_path / str(i)).mkdir()
        w, host, cfg = night(tmp_path / str(i), profile)
        assert w.run() == nw.EXIT_OK, w.outcome
        (llm,) = llm_starts(host)
        assert [a.replace(nw.HOME, "<HOME>") for a in llm] == GOLDEN_12B
        keys = tuple(GOLDEN_JOBS[0]["env"])
        got = [{"argv": [a.replace(str(REPO), "<REPO>").replace(sys.executable, "<PY>") for a in j["argv"]], "env": {k: j["env"].get(k) for k in keys}} for j in host.jobs_run]
        assert got == GOLDEN_JOBS
        assert FakeProxy.made == [] and "profile" not in w.rec and "proxy" not in w.rec           # zero new moving parts, no new report section
        assert not any("MemoryHigh" in " ".join(a) for a, _m in host.cmds)
        runs.append(([" ".join(a).replace(str(tmp_path / str(i)), "<T>") for a, _m in host.cmds], [j["argv"] for j in host.jobs_run]))
    assert runs[0][0] == runs[1][0] == runs[2][0]                                             # the whole command sequence is the same with or without the argument
    assert not (tmp_path / "0" / "night" / "load_failures-26b-tuned.json").exists()


def test_llm_spec_without_a_profile_and_with_the_12b_profile_are_identical():
    cfg, lv = nw.NightCfg(**PIN), nw.Levers("qat", 8192, "q8_0")
    assert nw.llm_spec(T.PARKED, cfg, lv) == nw.llm_spec(T.PARKED, cfg, lv, nw.NIGHT_PROFILES["12b"])


# ── the 26b-tuned bundle ──

def test_the_26b_tuned_command_carries_the_lab_measured_setup():
    cfg = nw.NightCfg(**{**PIN, "ngl": P26.ngl})
    spec = nw.llm_spec(T.PARKED, cfg, nw.Levers("26b-tuned", P26.ctx, P26.kv), P26)
    a, flags = spec["argv"], nw.argv_flags(spec["argv"])
    assert model_of(a) == F26 and spec["model"] == "gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf"
    assert (flags["--n-gpu-layers"], flags["--ctx-size"], flags["--n-cpu-moe"], flags["--load-mode"]) == ("99", "8192", "25", "mmap")
    assert (flags["--reasoning"], flags["--reasoning-budget"]) == ("on", "768") and a.count("--reasoning") == 1
    assert (flags["--cache-type-k"], flags["--cache-type-v"]) == ("q8_0", "q8_0") and "--chat-template-kwargs" not in a and "--cpu-moe" not in a
    assert spec["props"]["MemoryHigh"] == "5G" and spec["props"]["MemorySwapMax"] == "0"
    assert int(flags["--reasoning-budget"]) == __import__("night_llm_proxy").PROFILES[P26.proxy]["think_budget"]     # the server default and the per-request budget agree


PROXY_URL = "http://127.0.0.1:41777/v1"
#: every model job's real entry point, so each one is built with its --model-url (the absent ones would be skipped and prove nothing)
ALL_JOBS = {k: REPO / "scripts" / "maintenance" / f for k, f in (("self_review_script", "zoe-self-review.py"), ("night_mind_script", "zoe-night-mind.py"),
            ("struggle_proposals_script", "zoe-struggle-proposals.py"), ("omi_cleanread_script", "zoe-omi-cleanread.py"), ("omi_day_review_script", "zoe-omi-day-review.py"))}


def full_night(tmp_path):
    return night(tmp_path, "26b-tuned", cfg_kw=dict(ALL_JOBS), job_s=60.0)


def assert_every_model_job_uses_the_proxy(w, host, cfg):
    """EVERY job the window ran on the night model (its own job table, ``w.jobs``, backend 12B), not a hand list: each one's GEMMA_SERVER_URL and every URL in its argv is the proxy."""
    ran = [r for r in w.jobs if r["status"] not in ("skipped", "no time")]
    assert len(ran) == len(host.jobs_run)                                       # the table and the commands line up one to one, in order
    on_model = [(r["name"], j) for r, j in zip(ran, host.jobs_run) if r["backend"] == "12B"]
    assert {n for n, _ in on_model} == {jb.name for jb in nw.build_jobs(cfg) if jb.argv}           # every model job the window builds tonight ran
    for name, j in on_model:
        assert j["env"].get("GEMMA_SERVER_URL") == PROXY_URL, name
        assert [x for x in j["argv"] if x.startswith("http://")] in ([], [PROXY_URL]), name
    assert sum(PROXY_URL in j["argv"] for _, j in on_model) >= 5                 # the URL-bearing jobs (night mind, struggle, self review, clean read, day review)
    return [j for _, j in on_model]


def test_a_26b_tuned_night_runs_its_jobs_through_the_proxy_and_stops_it(tmp_path):
    w, host, cfg = full_night(tmp_path)
    assert w.run() == nw.EXIT_OK, w.outcome
    (llm,) = llm_starts(host)
    assert model_of(llm) == F26 and "--property=MemoryHigh=5G" in llm
    assert any("set-property --runtime zoe-night-12b.service MemoryHigh=infinity" in c for c in host.joined())     # lifted once healthy
    (px,) = FakeProxy.made
    assert px.started and px.stopped and px.profile == "26b-tuned" and px.upstream == f"http://127.0.0.1:{cfg.port}"
    on_model = assert_every_model_job_uses_the_proxy(w, host, cfg)
    scale = nw.digest_timeout_scale(w.speed.get("decode_tps"))
    assert px.speed_scale == scale > 1                     # the measured-speed factor the jobs' waits carry reaches the proxy's upstream deadlines too
    assert {j["env"]["ZOE_DIGEST_LLM_TIMEOUT_SCALE"] for j in on_model} == {str(math.ceil(scale * 2.4 * 10) / 10)}
    assert {k: v for k, v in w.rec["profile"].items() if k != "jobs"} == {"asked": "26b-tuned", "chosen": "26b-tuned", "ran": "26b-tuned"} and w.rec["proxy"]["retries"] == 1
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 0
    md = next((cfg.report_dir).glob("*.md")).read_text()
    assert "## Night model profile" in md and "**ran: 26b-tuned**" in md and "night proxy (26b-tuned)" in md


@pytest.mark.parametrize("bypass", ["env", "argv"])
def test_red_control_one_job_that_bypasses_the_proxy_fails_the_check(tmp_path, monkeypatch, bypass):
    w, host, cfg = full_night(tmp_path)
    if bypass == "env":                    # the digest talks to the model directly (its GEMMA_SERVER_URL past the proxy)
        orig_exec = w.exec_job
        w.exec_job = lambda job, backend, port, *a, **k: orig_exec(job, backend, cfg.port if job.name == "digest" else port, *a, **k)
    else:                                  # the self review's --model-url points past the proxy
        orig_build = nw.build_jobs

        def build(*a, **k):
            return [nw.dataclasses.replace(j, argv=[f"http://127.0.0.1:{cfg.port}/v1" if x == PROXY_URL and j.name == "self_review" else x for x in j.argv]) for j in orig_build(*a, **k)]
        monkeypatch.setattr(nw, "build_jobs", build)
    assert w.run() == nw.EXIT_OK, w.outcome
    with pytest.raises(AssertionError):
        assert_every_model_job_uses_the_proxy(w, host, cfg)


class StartFails(FakeProxy):
    def start(self):
        self.started = True                # the serving thread is up ...
        raise OSError("injected: the stats file could not be written")      # ... then the stats write fails


def test_a_proxy_whose_start_raises_after_its_thread_is_up_is_still_stopped(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned")
    w.proxy_factory = StartFails
    assert w.run() == nw.EXIT_ABORTED and "injected" in w.outcome
    (px,) = FakeProxy.made
    assert px.started and px.stopped and not any(j["env"].get("GEMMA_SERVER_URL") == PROXY_URL for j in host.jobs_run)
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_the_real_proxy_is_shut_down_when_its_first_stats_write_fails(tmp_path):
    import night_llm_proxy as nlp
    made = []

    def factory(upstream, profile, _stats, speed):
        made.append(nlp.NightLLMProxy(upstream, profile, str(tmp_path / "no-such-dir" / "stats.json"), speed_scale=speed))     # start() binds and serves, then the write raises
        return made[-1]
    w, host, cfg = night(tmp_path, "26b-tuned")
    w.proxy_factory = factory
    assert w.run() == nw.EXIT_ABORTED
    (px,) = made
    assert px.port and px._srv is None                                          # stop() ran: the server is shut down and its socket closed


def test_the_report_says_none_loaded_when_the_night_is_refused_after_the_profile_was_chosen(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned", base=-1500.0)                   # neither the 26B nor the 12B fits after the stops
    assert w.run() == nw.EXIT_REFUSED, w.outcome
    p = w.rec["profile"]
    assert p["asked"] == "26b-tuned" and p["chosen"] in ("26b-tuned", "12b") and p["ran"] is None and w.load_ok is False
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "**ran: none loaded**" in md and "ran: 26b-tuned" not in md and "ran: 12b" not in md


def test_the_report_says_none_loaded_when_the_26b_fails_with_no_time_for_the_fallback(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned", argv=["--cap-min", "15"], llm_dies=True)
    assert w.run() == nw.EXIT_ABORTED and "did not load" in w.outcome
    assert [model_of(a) for a in llm_starts(host)] == [F26]                     # no room for a retry or the 12b
    assert w.rec["profile"] == {"asked": "26b-tuned", "chosen": "26b-tuned", "ran": None}
    assert "**ran: none loaded**" in next(cfg.report_dir.glob("*.md")).read_text()


def test_the_proxy_is_stopped_when_the_night_aborts_mid_job(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned")
    host.job_mem_drop = 50_000.0                          # far under the floor while a job runs: the guard aborts the window
    assert w.run() == nw.EXIT_ABORTED, w.outcome
    (px,) = FakeProxy.made
    assert px.started and px.stopped and "proxy" in w.rec
    assert wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


# ── the same-night fallback and the per-profile breaker ──

def test_a_26b_that_does_not_load_hands_the_night_to_the_12b_and_the_jobs_get_what_loaded(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned", llm_dies_first=nw.LOAD_MAX_ATTEMPTS)
    assert w.run() == nw.EXIT_OK, w.outcome
    starts = llm_starts(host)
    assert [model_of(a) for a in starts] == [F26] * nw.LOAD_MAX_ATTEMPTS + [cfg.model_path("qat")]
    assert nw.argv_flags(starts[-1]).get("--reasoning") == "off" and "--n-cpu-moe" not in starts[-1]   # the 12b's own command, thinking off as before
    assert FakeProxy.made == []                                                                # the 12b has no proxy
    assert any(j["env"].get("GEMMA_SERVER_URL") == f"http://127.0.0.1:{cfg.port}/v1" for j in host.jobs_run)
    assert {j["env"].get("ZOE_DIGEST_LLM_TIMEOUT_SCALE") for j in host.jobs_run if j["env"].get("GEMMA_SERVER_URL", "").endswith(f":{cfg.port}/v1")} <= {str(n) for n in range(1, 21)}
    p = w.rec["profile"]
    assert p["asked"] == "26b-tuned" and p["chosen"] == p["ran"] == "12b" and "did not load" in p["fallback"] and p["failed_load"]
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1               # the 26B's breaker
    assert json.loads(w.failures_path_for("12b").read_text())["count"] == 0                     # never the 12B's
    assert not w.night_lost and not (cfg.report_dir / "ALARM").exists()
    assert "FELL BACK to 12b" in next(cfg.report_dir.glob("*.md")).read_text()


def test_a_missing_26b_file_falls_back_before_anything_is_stopped(tmp_path):
    w, host, cfg = night(tmp_path, "26b-tuned", with_26b=False)
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "not on disk" in w.rec["profile"]["fallback"]
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and FakeProxy.made == []


@pytest.mark.parametrize("how", ["raises", "permission"])
def test_a_26b_size_probe_that_raises_falls_back_before_anything_is_stopped(tmp_path, how):
    """The size probe sat outside the guarded path: a ``file_size`` that RAISES (a host double, a path the stat refuses) crashed preflight instead of falling back.
    Failing before (run once on origin/main 60d4e941a): the exception escaped ``run()``."""
    w, host, cfg = night(tmp_path, "26b-tuned")
    orig_size = host.file_size

    def size(path):
        if path == F26:
            raise (ValueError("household words") if how == "raises" else PermissionError(13, "denied"))
        return orig_size(path)
    host.file_size = size
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "could not be checked" in w.rec["profile"]["fallback"] and "household" not in json.dumps(w.rec)
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and FakeProxy.made == []


def test_an_empty_26b_file_is_malformed_not_missing_and_counts_for_its_breaker(tmp_path):
    """An EMPTY GGUF is on disk but has no tensor table: the fallback names the tensor table and the 26B's breaker counts it (a missing file does not).
    Failing before (run once on origin/main 60d4e941a): the fallback said 'not on disk' and the breaker file was never written."""
    w, host, cfg = night(tmp_path, "26b-tuned")
    host.sizes[F26] = 0
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "tensor table" in w.rec["profile"]["fallback"] and "not on disk" not in w.rec["profile"]["fallback"]
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and FakeProxy.made == []
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1
    assert json.loads(w.failures_path_for("12b").read_text())["count"] == 0


def test_repeated_26b_failures_trip_only_its_own_breaker_then_the_window_starts_on_12b_directly(tmp_path):
    for _ in range(2):
        w, host, cfg = night(tmp_path, "26b-tuned", llm_dies_first=nw.LOAD_MAX_ATTEMPTS)
        assert w.run() == nw.EXIT_OK, w.outcome
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 2
    w3, host3, cfg3 = night(tmp_path, "26b-tuned")
    assert w3.run() == nw.EXIT_OK, w3.outcome
    assert [model_of(a) for a in llm_starts(host3)] == [cfg3.model_path("qat")]                  # no 26B start at all
    assert w3.rec["profile"]["fallback"].startswith("BREAKER") and any("FELL BACK to 12b:** BREAKER" in md.read_text() for md in cfg3.report_dir.glob("*.md"))
    assert json.loads(w3.failures_path_for("12b").read_text())["count"] == 0
    w4, host4, _ = night(tmp_path, "26b-tuned", argv=["--retry-load"])                           # --retry-load tries the 26B again
    assert w4.run() == nw.EXIT_OK and model_of(llm_starts(host4)[0]) == F26


def test_a_12b_breaker_still_refuses_a_12b_night_and_is_not_moved_by_26b_failures(tmp_path):
    for _ in range(2):
        w, host, cfg = night(tmp_path, None, llm_dies=True)
        assert w.run() == nw.EXIT_ABORTED
    w3, host3, _ = night(tmp_path, None)
    assert w3.run() == nw.EXIT_REFUSED and "failed to load on the last 2 windows" in w3.outcome and stopped_nothing(host3)


def test_an_unknown_profile_refuses_the_night_before_anything_is_stopped(tmp_path):
    w, host, cfg = night(tmp_path, "27b-dreamy")
    assert w.run() == nw.EXIT_REFUSED and "is not a night profile" in w.outcome and "ZOE_NIGHT_MODEL_PROFILE" in w.outcome
    assert stopped_nothing(host) and FakeProxy.made == []


# ── the unit and the registry ──

def test_the_unit_passes_the_profile_from_its_env_file_with_a_12b_default():
    body = T._unit_body("zoe-night-window.service")
    assert "Environment=ZOE_NIGHT_MODEL_PROFILE=12b" in body
    args = T._exec_start_args()
    assert "--night-profile=${ZOE_NIGHT_MODEL_PROFILE}" in args
    assert nw.build_parser().parse_args([]).night_profile == nw.DEFAULT_NIGHT_PROFILE == "12b"
    assert nw.configure(nw.build_parser().parse_args(["--night-profile="])).night_profile == "12b"


def test_the_flag_registry_lists_exactly_the_profiles():
    sys.path.insert(0, str(REPO / "services" / "zoe-data"))
    import flag_registry as fr
    spec = fr.FLAGS["ZOE_NIGHT_MODEL_PROFILE"]
    assert tuple(spec.allowed) == tuple(nw.NIGHT_PROFILES) and spec.default == nw.DEFAULT_NIGHT_PROFILE


def make_gguf(align=None, *, n_tensors=None, last_off=None, names=None, payload=192, offsets=None, shapes=None, types=None) -> bytes:
    """A tiny GGUF v3: three tensors 64 bytes apart (two experts, one attention; each F32 [4] = 16 bytes unless ``shapes`` / ``types`` say otherwise), optionally a
    general.alignment KV, a lying tensor count or a bad last offset."""
    import struct

    def s(x):
        b = x.encode()
        return struct.pack("<Q", len(b)) + b
    names = ["blk.0.ffn_up_exps.weight", "blk.30.ffn_up_exps.weight", "blk.0.attn_q.weight"] if names is None else names
    kv = (s("general.alignment") + struct.pack("<I", 4) + struct.pack("<I", align)) if align is not None else b""
    head = b"GGUF" + struct.pack("<I", 3) + struct.pack("<QQ", len(names) if n_tensors is None else n_tensors, 1 if kv else 0) + kv
    table = b""
    for i, n in enumerate(names):
        off = offsets[i] if offsets else i * 64 if (last_off is None or i < len(names) - 1) else last_off
        shape = shapes[i] if shapes else [4]
        table += s(n) + struct.pack("<I", len(shape)) + b"".join(struct.pack("<Q", d) for d in shape) + struct.pack("<I", types[i] if types else 0) + struct.pack("<Q", off)
    raw = head + table
    return raw + b"\0" * (-len(raw) % (align or 32)) + b"\1" * payload


def test_gguf_resident_split_counts_cpu_experts_below_n_and_everything_else_resident(tmp_path):
    path = tmp_path / "m.gguf"
    path.write_bytes(make_gguf())
    assert nw.gguf_resident_split(str(path), 25) == {"total": path.stat().st_size, "experts_cpu": 64, "resident": 128}
    path.write_bytes(make_gguf(align=32))
    assert nw.gguf_resident_split(str(path), 25)["resident"] == 128


@pytest.mark.parametrize("raw", [
    b"nope",
    make_gguf(align=0),                              # general.alignment = 0 (was a ZeroDivisionError)
    make_gguf(align=3),                              # not a power of two
    make_gguf()[:60],                                # truncated inside the tensor table
    make_gguf(n_tensors=10**15),                     # an absurd tensor count
    make_gguf(last_off=10**12),                      # an offset past the end of the file
    make_gguf(names=[], payload=4096),               # a padded header with ZERO tensors (was resident 0, "usable")
    make_gguf(offsets=[0, 0, 0], payload=0),         # tensors whose sizes sum to 0
    make_gguf(payload=100),                          # the table claims 192 bytes of tensor data, the file holds 100
], ids=["not-gguf", "align-0", "align-3", "truncated", "absurd-count", "offset-past-end", "zero-tensors", "zero-size", "claims-more-than-file"])
def test_a_malformed_gguf_is_a_clean_value_error(tmp_path, raw):
    path = tmp_path / "bad.gguf"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        nw.gguf_resident_split(str(path), 25)


@pytest.mark.parametrize("probe", ["align-0", "truncated", "zero-tensors", "arbitrary"])
def test_an_unreadable_26b_tensor_table_falls_back_to_12b_before_any_stop_and_counts_for_its_breaker(tmp_path, probe):
    bad = tmp_path / "bad.gguf"
    bad.write_bytes({"align-0": make_gguf(align=0), "zero-tensors": make_gguf(names=[], payload=4096)}.get(probe, make_gguf()[:60]))
    w, host, cfg = night(tmp_path, "26b-tuned")

    def boom(path, n):
        raise RuntimeError("household words must not reach the report")
    w.resident_split = boom if probe == "arbitrary" else (lambda path, n: nw.gguf_resident_split(str(bad), n))
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "tensor table" in w.rec["profile"]["fallback"] and "household" not in json.dumps(w.rec)
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and w.rec["profile"]["ran"] == "12b"
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1               # a 26B failure for its breaker
    assert json.loads(w.failures_path_for("12b").read_text())["count"] == 0


# ── the tensor table is checked against each tensor's own dims x type (review on #2919) ──
#: three tensors, dims x type sized, each bad in one way a gap-only probe accepted (every one of these has a nonempty payload covering 3/4 of the file and more)
BAD_TABLES = {
    "duplicate-offsets": dict(offsets=[0, 0, 64]),                               # two F32 [4] tensors at offset 0: the first one's gap is 0, not 16
    "overlap": dict(offsets=[0, 8, 64]),                                         # 16 bytes at 0 and 16 bytes at 8 overlap
    "dims-need-more-than-gap": dict(shapes=[[4], [32], [4]]),                     # F32 [32] = 128 bytes in a 64-byte gap
    "unknown-type": dict(types=[0, 99, 0]),                                      # GGML type 99 does not exist
    "zero-dim-duplicate": dict(offsets=[0, 0, 64], shapes=[[0], [4], [4]]),      # a 0-byte tensor sharing offset 0: passes a size-only check (gap 0 >= 0 bytes)
    "no-dims": dict(shapes=[[4], [], [4]]),                                      # n_dims 0: an empty shape reads as 1 element and skips the row check
    "five-dims": dict(shapes=[[4], [4, 1, 1, 1, 1], [4]]),                        # GGML_MAX_DIMS (4) + 1
    "duplicate-name": dict(names=["blk.0.ffn_up_exps.weight", "blk.0.ffn_up_exps.weight", "blk.0.attn_q.weight"]),
    "huge-name": dict(names=["blk.0.ffn_up_exps.weight", "blk.30." + "x" * 70_000, "blk.0.attn_q.weight"], payload=400_000),   # over the 64 KiB name cap
}


def test_a_good_quantised_gguf_passes_with_the_gap_split(tmp_path):
    """Q4_K [256] = 144 bytes, Q8_0 [64] = 68 bytes, BF16 [8] = 16 bytes (gguf-py GGML_QUANT_SIZES), each in a 160-byte gap: the probe accepts it and splits by gap.
    Negative control (run once): GGML_TYPE_SIZES[12] set to (256, 400) makes the Q4_K tensor need 400 bytes in its 160-byte gap and this test raises ValueError."""
    path = tmp_path / "good.gguf"
    path.write_bytes(make_gguf(offsets=[0, 160, 320], shapes=[[256], [64], [8]], types=[12, 8, 30], payload=480))
    assert nw.gguf_resident_split(str(path), 25) == {"total": path.stat().st_size, "experts_cpu": 160, "resident": 320}


@pytest.mark.parametrize("bad", list(BAD_TABLES))
def test_a_tensor_table_that_does_not_fit_its_dims_and_types_falls_back_before_any_stop_and_counts_for_the_breaker(tmp_path, bad):
    """Each table the gap-only probe passed is refused (ValueError), the 26B night falls back to the 12b BEFORE anything is stopped, and the 26B's breaker counts it.
    Negative controls (each run once): with the ``size < nbytes`` check removed, duplicate-offsets / overlap / dims-need-more-than-gap fail here (DID NOT RAISE
    ValueError); with an unknown type read as (1, 1) instead of refused, unknown-type does too; with BOTH the zero-dimension refusal and the strictly-increasing
    offsets check removed, zero-dim-duplicate fails (DID NOT RAISE); with the 1..GGML_MAX_DIMS bound, the duplicate-name refusal or the name cap removed, no-dims and
    five-dims / duplicate-name / huge-name fail in turn."""
    path = tmp_path / "bad.gguf"
    path.write_bytes(make_gguf(**BAD_TABLES[bad]))
    with pytest.raises(ValueError):
        nw.gguf_resident_split(str(path), 25)
    w, host, cfg = night(tmp_path, "26b-tuned")
    w.resident_split = lambda _p, n: nw.gguf_resident_split(str(path), n)
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "tensor table" in w.rec["profile"]["fallback"]
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and FakeProxy.made == []
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1
    assert json.loads(w.failures_path_for("12b").read_text())["count"] == 0


# ── the 26B's llama.cpp build is confirmed from the binary itself (``--version``) before anything stops ──
REAL_VERSION = "version: 0.5.0-dev (build 11194, commit 0123abcde)"          # the shape the box's b11194 llama-server prints to stderr


def fake_binary(tmp_path, body: str) -> str:
    """A stand-in llama-server: a shell script under tmp_path (it never starts anything)."""
    b = tmp_path / "bin" / "llama-server"
    b.parent.mkdir(exist_ok=True)
    b.write_text("#!/bin/sh\n" + body + "\n")
    b.chmod(0o755)
    return str(b)


BAD_BUILDS = {
    "other-build": "echo 'version: 0.5.0-dev (build 9733, commit 0123abcde)' >&2",
    "hangs": "exec sleep 30",
    "fails": "echo '" + REAL_VERSION + "' >&2; exit 1",
    "no-version-line": "echo 'llama_server: initializing ...' >&2",
}


@pytest.mark.parametrize("bad", list(BAD_BUILDS) + ["missing"])
def test_an_unconfirmed_llama_build_falls_back_before_any_stop_and_counts_for_the_breaker(tmp_path, monkeypatch, bad):
    """A binary that reports another build, hangs past the check's timeout, exits non-zero, prints no version line, or does not exist: the 26B night falls back to
    the 12b BEFORE anything is stopped and its breaker counts it. Negative control (run once): with the ``build != REQUIRED_BUILD`` refusal removed, all five
    cases fail."""
    monkeypatch.setattr(nw, "BUILD_CHECK_TIMEOUT_S", 0.5)
    binary = str(tmp_path / "bin" / "absent") if bad == "missing" else fake_binary(tmp_path, BAD_BUILDS[bad])
    w, host, cfg = night(tmp_path, "26b-tuned", cfg_kw={"binary": binary})
    host.present.add(binary)                     # the host's own existence check passes ("missing" = gone or unexecutable by the time --version runs)
    w.llama_build = nw.NightWindow.llama_build.__get__(w)
    at_fallback = []
    orig = w.fall_back_profile
    w.fall_back_profile = lambda why: (at_fallback.append(stopped_nothing(host)), orig(why))
    assert w.run() == nw.EXIT_OK, w.outcome
    assert at_fallback == [True] and "could not be confirmed as b11194" in w.rec["profile"]["fallback"]
    assert [model_of(a) for a in llm_starts(host)] == [cfg.model_path("qat")] and FakeProxy.made == []
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1
    assert json.loads(w.failures_path_for("12b").read_text())["count"] == 0


def test_the_right_llama_build_is_confirmed_and_the_26b_starts(tmp_path, monkeypatch):
    """The b11194 line on stderr confirms the build: no fallback, the 26B is the first start. Negative control (run once): REQUIRED_BUILD set to 11195 makes this
    fail."""
    monkeypatch.setattr(nw, "BUILD_CHECK_TIMEOUT_S", 0.5)
    binary = fake_binary(tmp_path, "echo 'srv  llama_server: initializing ...' >&2; echo '" + REAL_VERSION + "' >&2")
    w, host, cfg = night(tmp_path, "26b-tuned", cfg_kw={"binary": binary})
    host.present.add(binary)
    w.llama_build = nw.NightWindow.llama_build.__get__(w)
    assert w.llama_build(binary) == 11194
    assert w.run() == nw.EXIT_OK, w.outcome
    assert "fallback" not in w.rec["profile"] and model_of(llm_starts(host)[0]) == F26


def test_the_12b_default_never_runs_the_build_check(tmp_path):
    """The default profile's preflight is unchanged: the build check is never called (the golden above pins its command). Negative control (run once): calling
    llama_build unconditionally in preflight makes this fail."""
    w, host, cfg = night(tmp_path, None)
    calls = []
    w.llama_build = lambda binary: calls.append(binary) or nw.REQUIRED_BUILD
    assert w.run() == nw.EXIT_OK, w.outcome
    assert calls == []
