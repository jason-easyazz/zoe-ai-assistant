"""The 26b-tuned night profile's jobs (``scripts/night/night_window.py`` + ``night_llm_proxy.py``): thinking per job, the job order, a load retry that moves
experts to the CPU, and the mid-night switch to the 12b when the 26B stops answering. The 12b profile's jobs, order, arguments and retries stay main's (pinned to a capture).

Nothing here starts a model, a server or a network connection beyond loopback: ``FakeHost`` (tests/unit/test_night_window.py) answers every command, the window's
proxy is a double, and the proxy's own test uses the loopback fake llama-server of tests/unit/test_night_llm_proxy.py.
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_night_llm_proxy as TP  # noqa: E402
import test_night_profiles as P  # noqa: E402
from test_night_profiles import _fresh_proxies  # noqa: E402,F401 - autouse: a fresh FakeProxy list
from test_night_window import _private_locks  # noqa: E402,F401 - autouse: private lock paths

nw, nlp, T = P.nw, TP.nlp, P.T
P26, F26, QAT_PORT = P.P26, P.F26, "http://127.0.0.1:11500/v1"
MAIN_12B = json.loads((Path(__file__).resolve().parent / "fixtures" / "night_12b_main.json").read_text())


def _norm(argv, tmp):
    return [x.replace(str(tmp), "<T>").replace(str(P.REPO), "<REPO>").replace(sys.executable, "<PY>").replace(nw.HOME, "<HOME>") for x in argv]


# ── the 12b profile is main's ──

@pytest.mark.parametrize("label,kw", [("night", {}), ("retries", {"llm_dies_first": 2})])
def test_the_12b_profile_runs_mains_jobs_in_mains_order_with_mains_args_and_retries(tmp_path, monkeypatch, label, kw):
    """``fixtures/night_12b_main.json`` was captured from origin/main (ac6f292a7) through this same harness: every job's argv, timeout and model env, in order, and
    every 12B start (a night whose first two starts fail = the three-attempt ladder with its GPU-layer drop)."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    w, host, cfg = P.night(tmp_path, "12b", cfg_kw=dict(P.ALL_JOBS), job_s=60.0, **kw)
    rc = w.run()
    got = {"rc": rc, "llm": [_norm(a, tmp_path) for a in P.llm_starts(host)],
           "jobs": [{"argv": _norm(j["argv"], tmp_path), "timeout": j["timeout"],
                     "env": {k: j["env"].get(k) for k in ("GEMMA_SERVER_URL", "ZOE_DIGEST_LLM_TIMEOUT_SCALE", "MEMORY_DIGEST_MODEL")}} for j in host.jobs_run],
           "status": [[r["name"], r["backend"], r["status"]] for r in w.jobs]}
    assert got == MAIN_12B[label]
    assert "profile" not in w.rec and P.FakeProxy.made == []


def test_the_12b_profile_has_no_thinking_order_or_moe_retry_of_its_own():
    p12 = nw.NIGHT_PROFILES["12b"]
    jobs = nw.build_jobs(nw.NightCfg(**P.PIN))
    assert p12.ordered(jobs) is jobs and (p12.job_thinking, p12.job_order, p12.retry_cpu_moe_step) == ((), (), 0)


# ── 1. thinking per job ──

SUN_UTC = dt.datetime(2026, 12, 13, 18, 0, tzinfo=dt.timezone.utc).timestamp()     # a Sunday in UTC: dreaming's weekly phases run
MON_UTC = SUN_UTC + 86400.0


def test_the_26b_thinks_only_in_the_jobs_the_bench_shows_a_gain_and_dreaming_only_on_its_weekly_night():
    for t in (SUN_UTC, MON_UTC):
        assert P26.thinks("night_mind", t) and P26.thinks("self_review", t) and not P26.thinks("digest", t)
        assert P26.thinks("struggle_proposals", t) and P26.thinks("omi_day_review", t)           # unlisted: the proxy's default, as on main
    assert P26.thinks("dreaming", SUN_UTC) and not P26.thinks("dreaming", MON_UTC)
    assert nlp.PROFILES[P26.proxy]["think_budget"] == 768 and dict(P26.server_args)["--reasoning-budget"] == "768"        # the ceiling: never raised


def _post(px, body):
    conn = http.client.HTTPConnection("127.0.0.1", px.port, timeout=10)
    conn.request("POST", "/v1/chat/completions", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    out = (resp.status, resp.read())
    conn.close()
    return out


@pytest.mark.parametrize("own_off", [False, True])
def test_a_job_with_thinking_off_is_sent_without_thinking_stripped_and_never_retried(tmp_path, own_off):
    up = TP.FakeUpstream([(200, TP.reply("The user wants a list.", reasoning="r" * 9)), (200, TP.reply("never"))])
    px = nlp.NightLLMProxy(up.url, "26b-tuned", stats_path=str(tmp_path / "s.json")).start()
    try:
        px.job_thinking = False
        body = {**TP.JOB, **({"chat_template_kwargs": {"enable_thinking": False}} if own_off else {})}
        status, data = _post(px, body)
        sent = up.sent(0)
        assert len(up.seen) == 1 and status == 200                                               # a bad-looking reply is returned: no thinking-off retry of a thinking-off call
        assert sent["chat_template_kwargs"] == {"enable_thinking": False} and sent["max_tokens"] == TP.JOB["max_tokens"] and "thinking_budget_tokens" not in sent
        assert "reasoning_content" not in json.loads(data)["choices"][0]["message"]
        st = px.stats()
        assert (st["think_added"], st["retries"], st["think_job_off"], st["think_kept_off"]) == (0, 0, 0 if own_off else 1, 1 if own_off else 0)
        px.job_thinking = True                                                                    # the next job thinks again
        _post(px, TP.JOB)
        assert up.sent(1)["chat_template_kwargs"] == {"enable_thinking": True} and px.stats()["think_added"] == 1
    finally:
        px.stop()
        up.close()


def _thinking_per_job(w):
    seen = []
    orig = w.exec_job

    def spy(job, backend, port, *a, **k):
        px = P.FakeProxy.made[-1] if P.FakeProxy.made and not P.FakeProxy.made[-1].stopped else None
        seen.append((job.name, getattr(px, "job_thinking", None)))
        return orig(job, backend, port, *a, **k)
    w.exec_job = spy
    return seen


def test_a_26b_night_sets_thinking_per_job_and_the_report_says_which_model_thought(tmp_path):
    w, host, cfg = P.full_night(tmp_path)
    seen = _thinking_per_job(w)
    assert w.run() == nw.EXIT_OK, w.outcome
    on_model = {n: t for n, t in seen if t is not None and n != "extract_prepass"}          # extract_prepass: its script is absent here, so skipped (not noted)
    weekly = dt.datetime.fromtimestamp(host.jobs_run[0]["t"], dt.timezone.utc).weekday() == 6
    assert on_model == {"digest": False, "night_mind": True, "self_review": True, "struggle_proposals": True, "dreaming": weekly, "omi_cleanread": True, "omi_day_review": True}
    jobs = w.rec["profile"]["jobs"]
    assert {j["job"]: (j["model"], j["thinking"]) for j in jobs} == {n: ("26b-tuned", t) for n, t in on_model.items()}
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "digest = 26b-tuned (thinking off)" in md and "night_mind = 26b-tuned (thinking on)" in md


# ── 2. the order ──

def test_the_26b_runs_the_jobs_with_no_fallback_before_dreaming_and_the_12b_keeps_the_units_order(tmp_path):
    for d in ("26", "12"):
        (tmp_path / d).mkdir()
    w, host, cfg = P.full_night(tmp_path / "26")
    assert w.run() == nw.EXIT_OK, w.outcome
    ran = [r["name"] for r in w.jobs if r["backend"] == "12B" and r["status"] != "skipped"]
    assert ran == ["digest", "night_mind", "self_review", "struggle_proposals", "dreaming", "omi_cleanread", "omi_day_review"]
    w2, host2, _ = P.night(tmp_path / "12", "12b", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    assert w2.run() == nw.EXIT_OK, w2.outcome
    assert [r["name"] for r in w2.jobs if r["backend"] == "12B" and r["status"] != "skipped"] == [j for j in nw.NightCfg.jobs if j != "extract_prepass"]


# ── 3a. the load retry moves experts to the CPU ──

def test_the_26bs_last_load_attempt_raises_n_cpu_moe_instead_of_dropping_gpu_layers(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", llm_dies_first=nw.LOAD_MAX_ATTEMPTS - 1)
    assert w.run() == nw.EXIT_OK, w.outcome
    starts = P.llm_starts(host)
    assert [P.model_of(a) for a in starts] == [F26] * nw.LOAD_MAX_ATTEMPTS
    flags = [nw.argv_flags(a) for a in starts]
    assert [f["--n-cpu-moe"] for f in flags] == ["25", "25", str(25 + P26.retry_cpu_moe_step)] and P26.retry_cpu_moe_step == 5
    assert {f["--n-gpu-layers"] for f in flags} == {"99"}                                         # not 99 -> 93, which changes nothing on a 30-layer model
    assert w.rec["arith"]["n_cpu_moe_used"] == 30 and w.rec["profile"]["ran"] == "26b-tuned"


# ── 3b. the mid-night switch ──

def _model_dies_after(host, job_names):
    """The night model process dies at the end of the first job whose argv names any of ``job_names`` (each name once)."""
    left = list(job_names)
    orig = host.run_watched

    def rw(argv, *a, **k):
        res = orig(argv, *a, **k)
        hit = next((n for n in left if any(n in x for x in argv)), None)
        if hit:
            left.remove(hit)
            host.llm_up = False
        return res
    host.run_watched = rw


def test_a_26b_that_dies_mid_night_hands_the_rest_to_the_12b_once_and_the_report_says_why(tmp_path):
    w, host, cfg = P.full_night(tmp_path)
    _model_dies_after(host, ["zoe-night-mind.py", "zoe-self-review.py"])       # the 26B dies after night mind; the 12b then dies after the self-review
    assert w.run() == nw.EXIT_OK, w.outcome
    assert [P.model_of(a) for a in P.llm_starts(host)] == [F26, cfg.model_path("qat")]       # ONE switch: the 12b's death starts nothing else
    (px,) = P.FakeProxy.made
    assert px.stopped
    url: "dict[str, str]" = {}
    for j in host.jobs_run:                                                    # each script's FIRST run (the 4B index compaction after the wake reuses dreaming's script)
        url.setdefault(Path(j["argv"][1]).name, j["env"]["GEMMA_SERVER_URL"])
    assert url["night_digest.py"] == url["zoe-night-mind.py"] == P.PROXY_URL
    assert url["zoe-self-review.py"] == url["zoe-nightly-dreaming.py"] == url["zoe-omi-day-review.py"] == QAT_PORT       # the rest on the 12b, directly
    p = w.rec["profile"]
    assert p["asked"] == "26b-tuned" and p["ran"] == "12b" and "stopped answering /health before job self_review" in p["fallback"]
    assert p["mid_night"] == ["self_review", "struggle_proposals", "dreaming", "omi_cleanread", "omi_day_review"]
    assert [(j["job"], j["model"]) for j in p["jobs"]][:3] == [("digest", "26b-tuned"), ("night_mind", "26b-tuned"), ("self_review", "12b")]
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1 and json.loads(w.failures_path_for("12b").read_text())["count"] == 0
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "FELL BACK to 12b:** the 26b-tuned model stopped answering" in md and "mid-night switch to 12b** for: self_review" in md
    assert T.wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_26b_that_dies_mid_night_with_the_12b_unusable_runs_nothing_more_says_so_and_still_restores(tmp_path):
    w, host, cfg = P.full_night(tmp_path)
    cfg.night_dir.mkdir(parents=True, exist_ok=True)
    w.failures_path_for("12b").write_text(json.dumps({"count": cfg.max_load_failures, "boot_id": host.boot_id}))      # the 12b's own breaker is tripped
    _model_dies_after(host, ["night_digest.py"])
    assert w.run() == nw.EXIT_JOBS_FAILED, w.outcome                                             # night mind never ran: a failed night, not a quiet one
    assert [P.model_of(a) for a in P.llm_starts(host)] == [F26]
    down = [r for r in w.jobs if r["status"] == "model down"]
    assert [r["name"] for r in down] == ["night_mind", "self_review", "struggle_proposals", "dreaming", "omi_cleanread", "omi_day_review"]
    assert all("12b's own breaker is tripped" in r["notes"][0] for r in down)
    assert any(r["name"] == "dreaming" and r["backend"] == "4B" for r in w.jobs)                # dreaming keeps its 4B fallback after the restore
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "night model down mid-night:** the 26b-tuned model stopped answering /health before job extract_prepass" in md          # the next job in the order
    assert T.wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]
