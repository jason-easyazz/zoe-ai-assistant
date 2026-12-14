"""The 26b-tuned night profile's jobs (``scripts/night/night_window.py`` + ``night_llm_proxy.py``): thinking per job, the job order, a load retry that moves
experts to the CPU, and the mid-night switch to the 12b when the 26B stops answering. The 12b profile's jobs, order, arguments and retries stay main's (pinned to a capture).

Nothing here starts a model, a server or a network connection beyond loopback: ``FakeHost`` (tests/unit/test_night_window.py) answers every command, the window's
proxy is a double, and the proxy's own test uses the loopback fake llama-server of tests/unit/test_night_llm_proxy.py.
"""
from __future__ import annotations

import ast
import datetime as dt
import types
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


def main_12b() -> dict:
    """The capture of main, read only when a test asks (so this file also runs, to regenerate it, on a checkout that has no fixture yet)."""
    return json.loads((Path(__file__).resolve().parent / "fixtures" / "night_12b_main.json").read_text())


def _norm(argv, tmp):
    return [x.replace(str(tmp), "<T>").replace(str(P.REPO), "<REPO>").replace(sys.executable, "<PY>").replace(nw.HOME, "<HOME>") for x in argv]


# ── the 12b profile is main's ──

CAPTURES = {"night": {}, "retries": {"llm_dies_first": 2}}          # a normal night; a night whose first two starts fail (the three-attempt ladder, its GPU-layer drop)


def capture_12b(tmp, kw):
    """A 12b night through the fake host: every job's argv, timeout and model env in order, every model start, every job's outcome. The fixture is this, run on main."""
    w, host, cfg = P.night(tmp, "12b", cfg_kw=dict(P.ALL_JOBS), job_s=60.0, **kw)
    rc = w.run()
    assert "profile" not in w.rec and P.FakeProxy.made == []
    return {"rc": rc, "llm": [_norm(a, tmp) for a in P.llm_starts(host)],
            "jobs": [{"argv": _norm(j["argv"], tmp), "timeout": j["timeout"],
                      "env": {k: j["env"].get(k) for k in ("GEMMA_SERVER_URL", "ZOE_DIGEST_LLM_TIMEOUT_SCALE", "MEMORY_DIGEST_MODEL")}} for j in host.jobs_run],
            "status": [[r["name"], r["backend"], r["status"]] for r in w.jobs]}


@pytest.mark.parametrize("label", sorted(CAPTURES))
def test_the_12b_profile_runs_mains_jobs_in_mains_order_with_mains_args_and_retries(tmp_path, monkeypatch, label):
    """``fixtures/night_12b_main.json`` (its ``_note`` names the main commit and how to regenerate it) = ``capture_12b`` run on origin/main."""
    monkeypatch.setenv("ZOE_ROUTER_SELFTRAIN", "off")
    assert capture_12b(tmp_path, CAPTURES[label]) == main_12b()[label]


def test_the_12b_profile_has_no_thinking_order_or_moe_retry_of_its_own():
    p12 = nw.NIGHT_PROFILES["12b"]
    jobs = nw.build_jobs(nw.NightCfg(**P.PIN))
    assert p12.ordered(jobs) is jobs and (p12.job_thinking, p12.job_order, p12.retry_cpu_moe_step) == ((), (), 0)


# ── 1. thinking per job ──

WEEKLY = dt.datetime(2026, 12, 13, 18, 30, tzinfo=dt.timezone.utc).timestamp()      # Monday 02:30 in Perth: the night that starts on the local Sunday evening
DAILY = WEEKLY + 86400.0


def _digest_is_sunday_expr():
    """``memory_digest.run_dreaming_cycle``'s own ``is_sunday = ...`` expression, read from its source (never imported: zoe-data's import is heavy)."""
    tree = ast.parse((P.REPO / "services" / "zoe-data" / "memory_digest.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_dreaming_cycle")
    (node,) = [n for n in ast.walk(fn) if isinstance(n, ast.Assign) and [getattr(t, "id", "") for t in n.targets] == ["is_sunday"]]
    return compile(ast.Expression(node.value), "memory_digest.is_sunday", "eval")


@pytest.mark.parametrize("zone", ["Australia/Perth", "America/Los_Angeles"])
def test_the_windows_weekly_night_is_dreamings_own_rule_in_an_eastern_and_a_western_zone(monkeypatch, zone):
    monkeypatch.setenv("ZOE_TIMEZONE", zone)
    sys.path.insert(0, str(P.REPO / "services" / "zoe-data"))
    try:
        from time_utils import today_for_zoe_tz
    finally:
        sys.path.remove(str(P.REPO / "services" / "zoe-data"))
    expr, seen = _digest_is_sunday_expr(), set()
    start = dt.datetime(2026, 12, 12, 0, 0, tzinfo=dt.timezone.utc)
    for h in range(0, 24 * 4, 1):                                  # every hour from Saturday to Tuesday (UTC), across both zones' weekly boundaries
        at = start + dt.timedelta(hours=h)

        class Pinned(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return at.astimezone(tz) if tz else at.replace(tzinfo=None)
        fake = types.SimpleNamespace(datetime=Pinned, timezone=dt.timezone, timedelta=dt.timedelta)
        theirs = eval(expr, {"datetime": fake, "today_for_zoe_tz": today_for_zoe_tz})  # noqa: S307 - dreaming's own expression, from the repo
        assert nw.dreaming_weekly_night(at.timestamp()) == theirs, (zone, at)
        seen.add(theirs)
    assert seen == {True, False}


def test_the_26b_thinks_only_in_the_jobs_the_bench_shows_a_gain_and_dreaming_only_on_its_weekly_night(monkeypatch):
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    SUN_UTC, MON_UTC = WEEKLY, DAILY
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


class CountingProxy(P.FakeProxy):
    """The proxy double, counting what the real proxy would for each job's ONE call: thinking added, the job's switch off, or the request's own off (the clean read)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.c = {"think_added": 0, "think_job_off": 0, "think_kept_off": 0}

    def stats(self):
        return {**super().stats(), **self.c}


def _thinking_per_job(w, host):
    """(job, the proxy's switch when it started) for every exec, and each job's one call counted on the live CountingProxy as the real proxy would."""
    seen, orig_exec, orig_run = [], w.exec_job, host.run_watched
    w.proxy_factory = CountingProxy

    def spy(job, backend, port, *a, **k):
        px = P.FakeProxy.made[-1] if P.FakeProxy.made and not P.FakeProxy.made[-1].stopped else None
        seen.append((job.name, getattr(px, "job_thinking", None)))
        return orig_exec(job, backend, port, *a, **k)

    def run(argv, *a, **k):
        px = P.FakeProxy.made[-1] if P.FakeProxy.made and not P.FakeProxy.made[-1].stopped else None
        if px is not None and argv[0] != "curl":
            px.c["think_kept_off" if any("cleanread" in x for x in argv) else "think_added" if px.job_thinking else "think_job_off"] += 1
        return orig_run(argv, *a, **k)
    w.exec_job, host.run_watched = spy, run
    return seen


def test_a_26b_night_sets_thinking_per_job_and_the_report_says_which_model_thought(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    w, host, cfg = P.full_night(tmp_path)
    seen = _thinking_per_job(w, host)
    assert w.run() == nw.EXIT_OK, w.outcome
    on_model = {n: t for n, t in seen if t is not None and n != "extract_prepass"}          # extract_prepass: its script is absent here, so skipped (not noted)
    weekly = nw.dreaming_weekly_night(host.jobs_run[0]["t"])
    assert on_model == {"digest": False, "night_mind": True, "self_review": True, "struggle_proposals": True, "dreaming": weekly, "omi_cleanread": True, "omi_day_review": True}
    jobs = w.rec["profile"]["jobs"]                                  # written AFTER each job, from the proxy's counts: the clean read's own thinking-off shows as off
    assert {j["job"]: (j["model"], j["thinking"], j["status"]) for j in jobs} == {n: ("26b-tuned", "off" if n == "omi_cleanread" else "on" if t else "off", "ok")
                                                                                     for n, t in on_model.items()}
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "digest = 26b-tuned (thinking off, ok)" in md and "night_mind = 26b-tuned (thinking on, ok)" in md and "omi_cleanread = 26b-tuned (thinking off, ok)" in md


def test_a_job_that_never_started_is_not_reported_as_run_on_the_model(tmp_path):
    w, host, cfg = P.full_night(tmp_path)
    _thinking_per_job(w, host)
    left = w.time_left_s
    w.time_left_s = lambda: 100.0 if any("zoe-night-mind.py" in x for j in host.jobs_run for x in j["argv"]) else left()     # out of time after night mind
    w.run()
    not_started = {r["name"] for r in w.jobs if r["backend"] == "12B" and r["status"] in ("no time", "skipped")}
    listed = {j["job"] for j in w.rec["profile"]["jobs"]}
    assert not_started - {"extract_prepass"} and not listed & not_started
    assert listed == {r["name"] for r in w.jobs if r["backend"] == "12B" and r["status"] not in ("no time", "skipped")}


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
    orig = host.run_watched

    def no_calls(argv, *a, **k):                                             # on the 12b, the struggle proposals make no model call (no prompt tokens)
        res = orig(argv, *a, **k)
        if any("zoe-struggle-proposals.py" in x for x in argv):
            host.tokens -= 1000
        return res
    host.run_watched = no_calls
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
    after = {j["job"]: j["thinking"] for j in p["jobs"] if j["model"] == "12b"}
    assert after["struggle_proposals"] == "no model calls" and after["self_review"] == after["dreaming"] == "off"      # one rule before and after the switch
    assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == 1 and json.loads(w.failures_path_for("12b").read_text())["count"] == 0
    md = next(cfg.report_dir.glob("*.md")).read_text()
    assert "FELL BACK to 12b:** the 26b-tuned model stopped answering" in md and "mid-night switch to 12b** for: self_review" in md
    assert T.wake_order(host) == [nw.BRAIN, nw.KOKORO, nw.ROUTER, nw.ZOE_DATA]


def test_a_26b_that_loads_then_dies_mid_night_on_consecutive_nights_trips_its_breaker(tmp_path):
    for n in (1, 2):
        w, host, cfg = P.full_night(tmp_path)
        _model_dies_after(host, ["zoe-night-mind.py"])
        assert w.run() == nw.EXIT_OK, w.outcome
        assert json.loads(w.failures_path_for("26b-tuned").read_text())["count"] == n        # each load's success reset does not wipe the last death
    w3, host3, cfg3 = P.full_night(tmp_path)
    assert w3.run() == nw.EXIT_OK, w3.outcome
    assert [P.model_of(a) for a in P.llm_starts(host3)] == [cfg3.model_path("qat")] and w3.rec["profile"]["fallback"].startswith("BREAKER")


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



def regenerate(sha: str) -> str:
    """The fixture's text, from THIS file copied into a checkout of main (fake host, temp dirs only; no main block, by the live-bridge guard):
    ``python3 -c "import sys; sys.path.insert(0, 'tests/unit'); import test_night_26b_jobs as t; print(t.regenerate('<main sha>'))"``"""
    import os
    import tempfile
    os.environ["ZOE_ROUTER_SELFTRAIN"] = "off"
    out = {"_note": f"capture_12b() of tests/unit/test_night_26b_jobs.py run on origin/main {sha}; regenerate: copy that ONE file into a checkout of main (it reads this "
                    "fixture only inside the test) and print its regenerate('<sha>') (its docstring has the command); machine-compared, so minified"}
    for name, kw in CAPTURES.items():
        tmp = Path(tempfile.mkdtemp())
        nw.bk.Window.HARNESS_LOCK = str(tmp / "harness.lock")
        out[name] = capture_12b(tmp, kw)
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


def test_every_started_job_is_listed_once_with_its_true_outcome_however_it_ended(tmp_path):
    """ok, timeout, failed, no model calls, then a guard's abort mid-job: each started job exactly once, with its status and thinking; nothing after the abort."""
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=dict(P.ALL_JOBS), job_s=60.0, job_rc={"zoe-night-mind.py": 124, "zoe-self-review.py": 1})
    seen = _thinking_per_job(w, host)
    counted = host.run_watched

    def run(argv, *a, **k):
        if any("zoe-struggle-proposals.py" in x for x in argv):              # no model call: the proxy counts nothing for it
            return P.T.FakeHost.run_watched(host, argv, *a, **k)
        if any("zoe-nightly-dreaming.py" in x for x in argv):
            host.job_mem_drop = 50_000.0                                     # far under the floor while dreaming runs: the guard aborts it
        return counted(argv, *a, **k)
    host.run_watched = run
    assert w.run() == nw.EXIT_ABORTED, w.outcome
    switch = dict(n for n in seen if n[1] is not None)
    got = [(j["job"], j["status"], j["thinking"]) for j in w.rec["profile"]["jobs"]]
    assert got == [("digest", "ok", "off"), ("night_mind", "timeout", "on"), ("self_review", "failed(rc 1)", "on"),
                   ("struggle_proposals", "ok", "no model calls"), ("dreaming", "killed", "on" if switch["dreaming"] else "off")]
    assert not {"omi_cleanread", "omi_day_review"} & {j["job"] for j in w.rec["profile"]["jobs"]}


def _kill_after_calls(host, script, metrics_dead=False):
    """``script`` makes model calls (the fake's counter moves) and is then killed by the memory guard mid-job; with ``metrics_dead`` the model's /metrics no
    longer answers after the kill."""
    orig = host.run_watched

    def rw(argv, *a, **k):
        if any(script in x for x in argv):
            host.tokens += 500
            host.job_mem_drop = 50_000.0
            if metrics_dead:
                run = host.run
                host.run = lambda av, *x, **y: P.T.bk.Result(7, "") if av[:1] == ["curl"] and av[-1].endswith("/metrics") else run(av, *x, **y)
        return orig(argv, *a, **k)
    host.run_watched = rw


@pytest.mark.parametrize("metrics_dead", [False, True])
def test_a_job_killed_on_the_12b_after_the_switch_is_never_reported_as_making_no_model_calls(tmp_path, metrics_dead):
    """Review of #2931 (513fdd94): a kill skipped the final metrics snapshot, so a 12b job that called the model read "no model calls". The kill now takes the
    snapshot; when the model cannot answer it, the line says it does not know."""
    w, host, cfg = P.full_night(tmp_path)
    _model_dies_after(host, ["zoe-night-mind.py"])
    _kill_after_calls(host, "zoe-self-review.py", metrics_dead)
    w.run()
    got = {j["job"]: (j["model"], j["status"], j["thinking"]) for j in w.rec["profile"]["jobs"]}
    assert got["self_review"] == ("12b", "killed", "unknown (no model metrics)" if metrics_dead else "off")
    rec = next(r for r in w.jobs if r["name"] == "self_review")
    assert (rec["tokens_prompt"] is None) if metrics_dead else rec["tokens_prompt"] == 1500


def test_an_exception_after_a_job_set_its_status_is_still_reported(tmp_path):
    """Review of #2931 (513fdd94): an exception raised after ``exec_job`` set a status reported that status alone; the line now says it raised."""
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    orig = host.read

    def read(path):
        if str(path).endswith("-night_mind-12B.log"):
            raise OSError("log unreadable")
        return orig(path)
    host.read = read
    w.run()
    got = {j["job"]: j["status"] for j in w.rec["profile"]["jobs"]}
    assert got["night_mind"] == "ok, then raised OSError", got
    assert got["digest"] == "ok"


def test_a_default_12b_nights_abort_makes_no_extra_metrics_request(tmp_path):
    """Review of #2935: the kill's metrics snapshot is for the profile report only; a 12b night's abort is main's, with no extra (up to 5 s) request."""
    w, host, cfg = P.night(tmp_path, "12b", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    _kill_after_calls(host, "zoe-self-review.py")
    assert w.run() == nw.EXIT_ABORTED, w.outcome
    at = max(i for i, (a, _m) in enumerate(host.cmds) if any("zoe-self-review.py" in x for x in a))
    night = f":{cfg.port}/metrics"                                           # the night model's; the 4B's own (:11434) after the restore is main's
    assert not [a for a, _m in host.cmds[at + 1:] if a[:1] == ["curl"] and a[-1].endswith(night)]


def test_a_partial_metrics_answer_is_not_read_as_no_model_calls(tmp_path):
    """Review of #2935: a /metrics answer without the prompt counter leaves the count unknown, never zero."""
    w, host, cfg = P.full_night(tmp_path)
    _model_dies_after(host, ["zoe-night-mind.py"])
    _kill_after_calls(host, "zoe-self-review.py")
    run = host.run

    def partial(av, *x, **y):
        if av[:1] == ["curl"] and av[-1].endswith("/metrics"):
            return P.T.bk.Result(0, f"llamacpp:tokens_predicted_total {host.tokens}\n")
        return run(av, *x, **y)
    host.run = partial
    w.run()
    got = {j["job"]: (j["model"], j["status"], j["thinking"]) for j in w.rec["profile"]["jobs"]}
    assert got["self_review"] == ("12b", "killed", "unknown (no model metrics)")
