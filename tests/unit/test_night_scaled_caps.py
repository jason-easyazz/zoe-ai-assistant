"""A slower night model's job wall caps (``scripts/night/night_window.py``: ``cap_speed_factor`` / ``scale_jobs``): the 26B's caps, struggle proposals' model bounds and
the thinking room follow its MEASURED speed; the 12b's caps are exactly ``NightCfg.job_timeout_s``, whatever it measures. Fakes only (tests/unit/test_night_window.py's
FakeHost, the profile tests' FakeProxy): no model, no server, no network.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "zoe-data"))
import test_night_profiles as P  # noqa: E402
from test_night_profiles import _fresh_proxies  # noqa: E402,F401 - autouse: a fresh FakeProxy list
from test_night_window import _private_locks  # noqa: E402,F401 - autouse: private lock paths

nw = P.nw
P12, P26 = nw.NIGHT_PROFILES["12b"], nw.NIGHT_PROFILES["26b-tuned"]
#: today's caps, written out by hand: the 12b must keep exactly these
TODAY = {"digest": 1500.0, "dreaming": 1200.0, "night_mind": 1500.0, "struggle_proposals": 480.0, "self_review": 600.0, "omi_cleanread": 600.0,
         "omi_day_review": 2400.0, "omi_repass": 2400.0, "extract_prepass": 420.0, "compaction": 900.0}
NOW = 1_800_000_000.0
SPEEDS = (None, 0.0, 0.8, 2.0, 3.4, 4.2, 5.7, nw.CAP_REF_DECODE_TPS, 6.9, 12.0, 60.0)


def all_jobs(tmp_path, **kw):
    cfg = nw.NightCfg(**{**P.PIN, **P.ALL_JOBS, "night_extract_script": P.REPO / "scripts" / "maintenance" / "zoe-night-extract.py", **kw})
    return cfg, nw.build_jobs(cfg, 8192, 4.2, 49.0)


def test_the_reference_speed_is_the_12b_measurement_the_caps_were_sized_on():
    assert nw.CAP_REF_DECODE_TPS == nw.PLAN_DECODE_TPS and nw.digest_timeout_scale(nw.CAP_REF_DECODE_TPS) == 3
    assert nw.NightCfg().job_timeout_s == TODAY


@pytest.mark.parametrize("decode", SPEEDS)
def test_the_12b_keeps_todays_caps_and_arguments_byte_for_byte_at_any_measured_speed(tmp_path, decode):
    cfg, jobs = all_jobs(tmp_path)
    before = [(j.name, list(j.argv), j.timeout_s) for j in jobs]
    out = nw.scale_jobs(jobs, P12, decode, NOW)
    assert out is jobs and [(j.name, list(j.argv), j.timeout_s) for j in out] == before
    assert {j.name: j.timeout_s for j in out} == {n: TODAY[n] for n in (j.name for j in out)}
    assert not P12.scale_caps


def test_the_factor_is_the_proxys_speed_scale_relative_to_the_12b_and_never_shrinks():
    for d in (nw.CAP_REF_DECODE_TPS, 5.8, 6.9, 12.0, 60.0):          # a model at least as fast as the 12B the caps were sized on: the caps as written
        assert nw.cap_speed_factor(d) == 1.0
    assert nw.cap_speed_factor(4.2) == pytest.approx(5 / 3)          # ceil(1.5 x 11.4 / 4.2) = 5 against the 12B's 3
    assert nw.cap_speed_factor(None) == pytest.approx(8 / 3)         # unmeasured: the same conservative 8 the proxy gets
    fs = [nw.cap_speed_factor(d) for d in (12.0, 6.24, 5.0, 4.0, 3.0, 2.0, 1.0, 0.5)]
    assert fs == sorted(fs) and min(fs) == 1.0 and max(fs) == pytest.approx(20 / 3)        # slower = longer, bounded by the speed scale's own 20
    for d in (0.5, 1.0, 2.0, 4.2, 5.0, 6.24):
        assert nw.cap_speed_factor(d) == pytest.approx(nw.digest_timeout_scale(d) / 3)


@pytest.mark.parametrize("decode", (4.2, 2.0, nw.CAP_REF_DECODE_TPS))
def test_the_26b_caps_scale_proportionally_and_its_thinking_jobs_get_the_proxys_room(tmp_path, decode):
    cfg, jobs = all_jobs(tmp_path)
    f = nw.cap_speed_factor(decode)
    out = {j.name: j for j in nw.scale_jobs(jobs, P26, decode, NOW)}
    room = nw.nlp.think_room(nw.nlp.PROFILES[P26.proxy])
    assert room == 816
    for name, j in out.items():
        assert j.timeout_s == pytest.approx(TODAY[name] * f), name
        thinks = P26.thinks(name, NOW) and name in nw.THINK_TOKEN_JOBS
        assert (["--think-tokens", str(room)] == j.argv[j.argv.index("--think-tokens"):j.argv.index("--think-tokens") + 2]) if thinks else "--think-tokens" not in j.argv, name
    assert "--think-tokens" in out["night_mind"].argv and "--think-tokens" not in out["digest"].argv          # the digest never thinks on the 26B
    sp = out["struggle_proposals"].argv
    assert float(sp[sp.index("--per-call-s") + 1]) == pytest.approx(90 * f + room / decode, abs=0.5)        # the one call's bound also covers its thinking at the measured rate
    assert float(sp[sp.index("--budget-s") + 1]) == pytest.approx(240 * f, abs=0.5)
    # the thinking call fits inside the scaled wall: a call starting at the budget's end still ends before the job is killed
    assert 240 * f + 90 * f + room / decode <= TODAY["struggle_proposals"] * f + 1


def test_red_control_without_scale_caps_the_26b_would_keep_the_12b_caps(tmp_path):
    cfg, jobs = all_jobs(tmp_path)
    plain = nw.dataclasses.replace(P26, scale_caps=False)
    assert nw.scale_jobs(jobs, plain, 4.2, NOW) is jobs
    assert {j.name: j.timeout_s for j in nw.scale_jobs(jobs, P26, 4.2, NOW)} != {j.name: j.timeout_s for j in jobs}


def test_a_26b_night_hands_each_job_its_scaled_cap_and_the_measured_rates_clipped_to_the_window(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    assert w.run() == nw.EXIT_OK, w.outcome
    d, p = w.speed["decode_tps"], w.speed["prefill_tps"]
    f = nw.cap_speed_factor(d)
    assert f > 1.0                                                                       # the fake model is slower than the 12B the caps were sized on
    ran = {j["argv"][1].rsplit("/", 1)[-1]: j for j in host.jobs_run}
    nm = ran["zoe-night-mind.py"]
    assert nm["timeout"] == pytest.approx(TODAY["night_mind"] * f) and "--think-tokens" in nm["argv"]
    on_model = [j for j, r in zip(host.jobs_run, [r for r in w.jobs if r["status"] not in ("skipped", "no time")]) if r["backend"] == "12B"]
    after = [j for j in host.jobs_run if j not in on_model]
    assert len(on_model) == 7 and [Path(j["argv"][-1]).name for j in after] == ["--only-compaction"]      # the 4B's index compaction after the restore
    for j in on_model:
        assert j["env"]["ZOE_DIGEST_DECODE_TOK_S"] == f"{d:.2f}" and j["env"]["ZOE_DIGEST_PREFILL_TOK_S"] == f"{p:.1f}"
        assert j["timeout"] <= cfg.cap_min * 60.0                                       # never past the window's own cap
    for j in after:                                                                      # the 4B after the restore: main's job env
        assert "ZOE_DIGEST_DECODE_TOK_S" not in j["env"]
    dr = ran["zoe-omi-day-review.py"]
    assert dr["timeout"] < TODAY["omi_day_review"] * f                                   # the last job got only what the window had left
    assert any("job wall caps x" in e["msg"] for e in w.rec["events"])


def test_a_short_window_clips_the_scaled_caps_to_the_time_it_has_left(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", argv=["--cap-min", "40"], cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    w.run()
    assert host.jobs_run
    for j in host.jobs_run:                                                              # each job got at most what the cap had left at its start, net of the restore reserve
        assert j["timeout"] <= 40 * 60.0 - cfg.reserve_min * 60.0
    assert max(j["timeout"] for j in host.jobs_run) < TODAY["omi_day_review"] * nw.cap_speed_factor(w.speed["decode_tps"])


def test_the_12b_night_exports_no_rates_and_runs_todays_caps(tmp_path):
    w, host, cfg = P.night(tmp_path, "12b", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    assert w.run() == nw.EXIT_OK, w.outcome
    assert host.jobs_run
    for j in host.jobs_run:
        assert "ZOE_DIGEST_DECODE_TOK_S" not in j["env"] and "ZOE_DIGEST_PREFILL_TOK_S" not in j["env"]
        assert "--think-tokens" not in j["argv"] and "--per-call-s" not in j["argv"]
    nm = next(j for j in host.jobs_run if j["argv"][1].endswith("zoe-night-mind.py"))
    assert nm["timeout"] == TODAY["night_mind"]
    assert w.job_extra_env == {}


def test_after_the_26b_jobs_the_extra_env_is_cleared_for_the_12b_and_the_4b(tmp_path):
    w, host, cfg = P.night(tmp_path, "26b-tuned", cfg_kw=dict(P.ALL_JOBS), job_s=60.0)
    w.run()
    assert w.job_extra_env == {} and "ZOE_DIGEST_DECODE_TOK_S" not in w.job_env(cfg.live_health_port, "", 1)


def _cli(name):
    spec = importlib.util.spec_from_file_location("cli_" + name.replace("-", "_"), P.REPO / "scripts" / "maintenance" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _noop(*_a, **_k):
    return None


def _no_db(monkeypatch):
    """The pool is the far edge of the CLIs below: replaced by a no-op (nothing connects)."""
    import db_pool

    monkeypatch.setattr(db_pool, "init_pool", _noop)
    monkeypatch.setattr(db_pool, "close_pool", _noop)


THINK = 777        # not the default (0), not the window's 816: only a real pass-through can deliver it


def test_night_mind_hands_think_tokens_to_its_planner(monkeypatch):
    import night_mind as nm

    seen = []

    async def probe(cfg):                      # the far edge: the planner's own Config, as the model probe receives it
        seen.append(cfg)
        return False, "stop here"
    monkeypatch.setattr(nm, "probe_model", probe)
    cli = _cli("zoe-night-mind")
    base = ["--model-url", "http://127.0.0.1:9", "--user", "demo_member", "--ctx-tokens", "3000"]      # a small slot, so the room is what binds the chunk
    for extra in ([], ["--think-tokens", str(THINK)]):
        code, summary = asyncio.run(cli.amain(base + extra))
        assert code == 2 and summary["status"] == "llm_unreachable"
    plain, thinking = seen
    assert plain.think_tokens == 0 and thinking.think_tokens == THINK
    assert thinking.chunk_budget < plain.chunk_budget        # the room comes off each chunk's share, so a thinking night plans smaller chunks


def test_self_review_hands_think_tokens_to_its_budget(monkeypatch):
    import self_review as sr

    _no_db(monkeypatch)
    seen = []

    async def run_night(inp, *, llm, budget, **_kw):
        seen.append(budget)
        return {"status": "ok", "turns_household": 1}

    async def rows(*_a, **_k):
        return []
    monkeypatch.setattr(sr, "run_night", run_night)
    monkeypatch.setattr(sr, "load_chat_rows", rows)
    monkeypatch.setattr(sr, "load_struggles", rows)
    monkeypatch.setattr(sr, "flue_replies", lambda *_a, **_k: [])
    monkeypatch.setattr(sr, "read_log_segments", lambda *_a, **_k: [])
    cli = _cli("zoe-self-review")
    for extra in ([], ["--think-tokens", str(THINK)]):
        code, _s = asyncio.run(cli.amain(["--no-model", "--dry-run"] + extra))
        assert code == 0
    plain, thinking = seen
    assert plain.think_tokens == 0 and thinking.think_tokens == THINK
    assert thinking.estimate_s(0, 100) > plain.estimate_s(0, 100)     # and each call's time estimate carries it


def test_day_review_hands_think_tokens_to_its_planner(monkeypatch):
    import omi_day_review as dr

    _no_db(monkeypatch)
    seen = []

    async def review_member(uid, cfg, **_kw):
        seen.append(cfg)
        return []
    monkeypatch.setattr(dr, "review_member", review_member)
    cli = _cli("zoe-omi-day-review")
    for extra in ([], ["--think-tokens", str(THINK)]):
        code, _s = asyncio.run(cli.amain(["--model-url", "http://127.0.0.1:9", "--user", "demo_member", "--dry-run", "--ctx-tokens", "3000"] + extra))
        assert code == 0
    plain, thinking = seen
    assert plain.think_tokens == 0 and thinking.think_tokens == THINK
    assert thinking.chunk_tokens < plain.chunk_tokens                  # the room comes off each chunk's share of the slot


def test_struggle_proposals_hands_its_per_call_and_total_bounds_to_the_pass(monkeypatch):
    import struggle_proposals as sp

    _no_db(monkeypatch)
    seen = []

    async def run_pass(**kw):
        seen.append(kw)
        return {"status": "ok"}
    monkeypatch.setattr(sp, "run_pass", run_pass)
    cli = _cli("zoe-struggle-proposals")
    base = ["--no-model", "--model-url", "http://127.0.0.1:9"]
    for extra in ([], ["--per-call-s", "333", "--budget-s", "444"]):
        assert asyncio.run(cli.amain(base + extra))[0] == 0
    plain, scaled = seen
    assert plain["budget_s"] == 240.0 and plain.get("per_call_s", 90.0) == 90.0           # main's bounds, untouched without the window's arguments
    assert scaled["budget_s"] == 444.0 and scaled["per_call_s"] == 333.0
