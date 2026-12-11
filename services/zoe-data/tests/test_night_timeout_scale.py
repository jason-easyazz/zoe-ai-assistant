"""ONE timeout scale for every night job, and a thinking model's room in the chunk / time sizing.

The night window sets ``ZOE_DIGEST_LLM_TIMEOUT_SCALE`` for ITS processes (a slower model; a thinking model's extra decode). Every night
job's per-call model timeout multiplies by it, read through ONE reader (``digest_pack.llm_timeout_scale``). Unset, every touched function
returns exactly what it returned before (each default is pinned here against the pre-change formula, copied verbatim). ``think_tokens``
(default 0) is the thinking room the chunk sizing and the time estimates now take; 0 is the old sizing.
"""
from __future__ import annotations

import asyncio
import importlib.util
import math
from pathlib import Path

import httpx
import pytest

import digest_pack
import memory_digest as md
import night_mind as nm
import omi_day_review as odr
import omi_repass_clean as orc
import self_review as sr
import user_portrait

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[3]
ENV = "ZOE_DIGEST_LLM_TIMEOUT_SCALE"
GRID = [(0, 0), (120, 64), (2400, 640), (3000, 900), (7000, 160)]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _unset(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)


class _Capture:
    """``httpx.AsyncClient`` that records every timeout it is built with and answers one fixed reply."""

    seen: list = []

    def __init__(self, *a, timeout=None, **k):
        _Capture.seen.append(timeout)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, *a, **k):
        return httpx.Response(200, json={"choices": [{"message": {"content": "{\"contradicts\": false}"}}]},
                              request=httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions"))


def _seconds(t) -> float:
    return t.read if isinstance(t, httpx.Timeout) else float(t)


# ── the one reader ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_default_scale_is_one_and_scaled_timeout_is_the_identity():
    assert digest_pack.llm_timeout_scale() == 1.0
    for x in (10.0, 15.0, 90.0, 221.7):
        assert digest_pack.scaled_timeout(x) is x


@pytest.mark.parametrize("raw,want", [("2.4", 2.4), ("5", 5.0), ("", 1.0), ("x", 1.0), ("0", 1.0), ("-2", 1.0)])
def test_scale_values(monkeypatch, raw, want):
    monkeypatch.setenv(ENV, raw)
    assert digest_pack.llm_timeout_scale() == want
    assert md._llm_timeout(10.0) == 10.0 * want


def test_one_variable_one_reader():
    """No night job reads the variable itself: the reader is digest_pack's (so a second, drifting scale cannot appear)."""
    import re

    read = re.compile(r"(?:env_\w+|getenv|environ\.get|environ\[)\(?\s*[\"']" + ENV)
    roots = [REPO / "services" / "zoe-data", REPO / "scripts" / "maintenance"]
    readers = [p.name for root in roots for p in root.glob("*.py") if read.search(p.read_text(encoding="utf-8"))]
    assert readers == [], readers
    assert read.search('env_float("' + ENV + '", 1.0)'), "negative control: the pattern sees a direct read"


# ── memory_digest: the contradiction judge is base x scale (it was already; pinned) ───────────────────────────────────

@pytest.mark.parametrize("raw,want", [(None, 15.0), ("3", 45.0)])
def test_contradiction_timeout_is_base_times_scale(monkeypatch, raw, want):
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    _Capture.seen = []
    monkeypatch.setattr(md.httpx, "AsyncClient", _Capture)
    asyncio.run(md._is_contradiction("User likes tea.", "User dislikes tea."))
    assert [_seconds(t) for t in _Capture.seen] == [want]


# ── night_mind ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_night_mind_timeout_default_is_the_module_formula():
    cfg = nm.Config(decode_tok_s=3.6, prefill_tok_s=136.0)
    for p, m in GRID:
        assert cfg.timeout_for(p, m) == nm.timeout_for(p, m, 3.6, 136.0)


def test_night_mind_timeout_scales(monkeypatch):
    monkeypatch.setenv(ENV, "2.4")
    cfg = nm.Config(decode_tok_s=3.6, prefill_tok_s=136.0)
    for p, m in GRID:
        assert cfg.timeout_for(p, m) == round(nm.timeout_for(p, m, 3.6, 136.0) * 2.4, 1)


def test_night_mind_chunk_budget_default_is_unchanged_and_think_room_comes_off():
    for ctx in (4096, 8192, 16384):
        cfg = nm.Config(ctx_tokens=ctx, chunk_tokens=nm.default_chunk_tokens(ctx))
        old = max(120, min(cfg.chunk_tokens, ctx - nm.fixed_prompt_tokens() - nm.MOMENT_MAX_TOKENS - 300))
        assert cfg.chunk_budget == old
    tight = nm.Config(ctx_tokens=4096, chunk_tokens=4000)
    assert nm.Config(ctx_tokens=4096, chunk_tokens=4000, think_tokens=768).chunk_budget == max(120, tight.chunk_budget - 768)
    assert nm.config_from_env(ctx_tokens=8192).think_tokens == 0
    assert nm.config_from_env(ctx_tokens=8192, think_tokens=512).think_tokens == 512


# ── omi_day_review ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_day_review_timeout_default_and_scaled(monkeypatch):
    cfg = odr.Config(decode_tok_s=3.6, prefill_tok_s=136.0)
    assert [cfg.timeout_for(p, m) for p, m in GRID] == [nm.timeout_for(p, m, 3.6, 136.0) for p, m in GRID]
    monkeypatch.setenv(ENV, "4")
    assert [cfg.timeout_for(p, m) for p, m in GRID] == [round(nm.timeout_for(p, m, 3.6, 136.0) * 4, 1) for p, m in GRID]


def test_day_review_chunk_and_cost_default_unchanged_and_take_think_room():
    for ctx in (4096, 8192, 32768):
        old_room = ctx - odr.est_tokens(odr.SYSTEM + odr.USER) - odr.ITEM_MAX_TOKENS - 300
        old = max(400, min(nm.default_chunk_tokens(ctx), old_room))
        assert odr.config_from_env(ctx_tokens=ctx).chunk_tokens == old
        assert odr.config_from_env(ctx_tokens=ctx, think_tokens=768).chunk_tokens == max(400, min(nm.default_chunk_tokens(ctx), old_room - 768))
    chunk = [odr.Line(id="r1.1", recording_id="r1", at="10:00", text="we planned the picnic for saturday at the park", speaker="you")]
    cfg = odr.Config(decode_tok_s=4.0, prefill_tok_s=136.0)
    prompt = sum(odr.est_tokens(m["content"]) for m in odr.messages_for(chunk))
    old = prompt / max(1.0, cfg.prefill_tok_s) + odr.PLAN_OUT_FRACTION * odr.ITEM_MAX_TOKENS / max(0.1, cfg.decode_tok_s)
    assert odr.call_cost_s(chunk, cfg) == old
    thinking = odr.Config(decode_tok_s=4.0, prefill_tok_s=136.0, think_tokens=400)
    assert math.isclose(odr.call_cost_s(chunk, thinking) - old, 400 / 4.0)


# ── self_review ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_self_review_estimate_default_unchanged_and_takes_think_room():
    b = sr.Budget(decode_tok_s=6.5, prefill_tok_s=180.0)
    for chars, out in ((0, 0), (1200, 160), (9000, 60)):
        assert b.estimate_s(chars, out) == 5.0 + (chars / 3.5) / max(10.0, 180.0) + out / max(0.5, 6.5)
    t = sr.Budget(decode_tok_s=6.5, prefill_tok_s=180.0, think_tokens=650)
    assert math.isclose(t.estimate_s(1200, 160) - b.estimate_s(1200, 160), 100.0)


def test_self_review_cli_call_timeout(monkeypatch):
    cli = _load("zoe_self_review_cli_scale", "scripts/maintenance/zoe-self-review.py")
    for p, m in GRID:
        old = 20.0 + m / max(0.5, 6.5) * 1.5 + p / max(20.0, 180.0)
        assert cli.call_timeout_s(p, m, 6.5, 180.0) == old
    monkeypatch.setenv(ENV, "3")
    assert cli.call_timeout_s(3000, 160, 6.5, 180.0) == (20.0 + 160 / 6.5 * 1.5 + 3000 / 180.0) * 3


# ── the fixed-second callers: struggle proposals, the clean read, the portrait ─────────────────────────────────────────

@pytest.mark.parametrize("raw,mult", [(None, 1.0), ("2.5", 2.5)])
def test_struggle_clean_read_and_portrait_timeouts(monkeypatch, raw, mult):
    if raw is not None:
        monkeypatch.setenv(ENV, raw)
    _Capture.seen = []
    monkeypatch.setattr(httpx, "AsyncClient", _Capture)
    cli = _load("zoe_struggle_cli_scale", "scripts/maintenance/zoe-struggle-proposals.py")
    msgs = [{"role": "user", "content": "x" * 300}]
    asyncio.run(cli.make_llm("http://127.0.0.1:9/v1", "m", 6.5, 180.0)(msgs, 160))
    asyncio.run(orc.llm_from_url("http://127.0.0.1:9/v1")("we went to the shops"))
    monkeypatch.setattr(user_portrait.httpx, "AsyncClient", _Capture)
    asyncio.run(user_portrait._call_llm_for_portrait("synthetic prompt"))
    struggle = 20.0 + 160 / 6.5 * 1.5 + (300 // 3 + 16) / 180.0
    assert [_seconds(t) for t in _Capture.seen] == [struggle * mult, 90.0 * mult, 90.0 * mult]


# ── every night job's HTTP timeout goes through the ONE helper (static scan of the window's job table) ─────────────────

ZD = "services/zoe-data/"
MS = "scripts/maintenance/"
#: the client code of each job in the night window's job table (``scripts/night/night_window.py`` ``Config.jobs``): the job's script and
#: every zoe-data module on its path that talks to a model. A job added to the table without an entry here turns the scan red.
JOB_CLIENTS = {
    "digest": ["scripts/night/jobs/night_digest.py", ZD + "memory_digest.py", ZD + "night_mind.py", ZD + "digest_pack.py"],
    "dreaming": [MS + "zoe-nightly-dreaming.py", ZD + "memory_digest.py", ZD + "user_portrait.py", ZD + "conversation_notes.py",
                 ZD + "agent_sync.py", ZD + "user_model_card.py", ZD + "now_card.py", ZD + "anticipation.py", ZD + "memory_lint.py",
                 ZD + "proactive/selector.py"],
    "extract_prepass": [MS + "zoe-night-extract.py", ZD + "night_extract.py"],      # a subprocess worker (GLiNER), no HTTP model call
    "night_mind": [MS + "zoe-night-mind.py", ZD + "night_mind.py"],
    "struggle_proposals": [MS + "zoe-struggle-proposals.py", ZD + "struggle_proposals.py"],
    "self_review": [MS + "zoe-self-review.py", ZD + "self_review.py"],
    "omi_cleanread": [MS + "zoe-omi-cleanread.py", ZD + "omi_repass_clean.py"],
    "omi_day_review": [MS + "zoe-omi-day-review.py", ZD + "omi_day_review.py"],
}
#: the wrappers a timeout may come from; each is itself pinned to ``digest_pack.scaled_timeout`` below
HELPERS = ("scaled_timeout(", "_llm_timeout(", "_pass_timeout(", ".timeout_for(", "call_timeout_s(")
#: (file, enclosing function): HTTP calls that are not a model completion, with why
NOT_A_MODEL_CALL = {
    (ZD + "night_mind.py", "probe_model"): "an 8 s liveness probe before the pass",
    (ZD + "omi_day_review.py", "_brain_slots_busy"): "a 2 s /slots probe on the daytime lane",
    (ZD + "agent_sync.py", "_brain_registers_web_search"): "a 2 s brain capability probe",
    (MS + "zoe-nightly-dreaming.py", "_api"): "the zoe-data maintenance API (index compaction), not a model",
}


def _window_jobs() -> set:
    import ast

    tree = ast.parse((REPO / "scripts" / "night" / "night_window.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "jobs" and isinstance(node.value, ast.Tuple):
            return {e.value for e in node.value.elts}
    raise AssertionError("the night window's job table (Config.jobs) was not found")


def unscaled_timeouts(src: str, rel: str = "<src>") -> list:
    """``[(function, line)]`` of every HTTP timeout in ``src`` that does not come from a HELPER: the expression itself, the local it
    was assigned from, or (for a parameter) every call of that function in the same file."""
    import ast

    tree = ast.parse(src)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def enclosing(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    def name_of(call) -> str:
        f = call.func
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")

    def ok(expr, fn, depth=0) -> bool:
        if depth > 4 or expr is None:
            return False
        seg = ast.get_source_segment(src, expr) or ""
        if any(h in seg for h in HELPERS):
            return True
        if isinstance(expr, ast.Call) and name_of(expr) == "Timeout" and expr.args:
            return ok(expr.args[0], fn, depth + 1)
        if isinstance(expr, ast.Name) and fn is not None:
            assigned = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == expr.id for t in n.targets)]
            if assigned:
                return all(ok(v, fn, depth + 1) for v in assigned)
            params = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
            if expr.id in params:
                idx = fn.args.args.index(next(a for a in fn.args.args if a.arg == expr.id)) if expr.id in [a.arg for a in fn.args.args] else None
                calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and name_of(c) == fn.name]
                outer = parents.get(fn)
                while outer is not None and not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    outer = parents.get(outer)
                if outer is not None:                       # a closure: its parameter comes in through the enclosing factory's call
                    return False
                args = []
                for c in calls:
                    kw = [k.value for k in c.keywords if k.arg == expr.id]
                    args += kw or ([c.args[idx]] if idx is not None and idx < len(c.args) else [])
                return bool(args) and all(ok(a, enclosing(a), depth + 1) for a in args)
            return ok(expr, enclosing(fn), depth + 1)          # a free variable of a closure: the enclosing function's binding
        return False

    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        n = name_of(node)
        tmo = next((k.value for k in node.keywords if k.arg == "timeout"), None)
        if n in ("AsyncClient", "Client") or (n in ("post", "get", "request", "urlopen") and tmo is not None):
            if tmo is None:
                continue
        elif n == "Timeout" and node.args and not isinstance(parents.get(node), ast.keyword):
            tmo = node.args[0]
        else:
            continue
        fn = enclosing(node)
        if ok(tmo, fn) or (rel, getattr(fn, "name", "")) in NOT_A_MODEL_CALL:
            continue
        bad.append((getattr(fn, "name", "<module>"), node.lineno))
    return bad


def test_the_job_table_is_covered():
    assert _window_jobs() == set(JOB_CLIENTS), "a night job was added or removed: list its client code in JOB_CLIENTS"


def test_every_night_job_timeout_goes_through_the_helper():
    bad = {}
    for job, files in JOB_CLIENTS.items():
        for rel in files:
            found = unscaled_timeouts((REPO / rel).read_text(encoding="utf-8"), rel)
            if found:
                bad[f"{job}:{rel}"] = found
    assert bad == {}, bad


def test_the_scan_says_red():
    """Red controls: a bare number, a local from a bare number, and a closure parameter all count; a helper does not."""
    assert unscaled_timeouts("import httpx\nasync def f():\n    async with httpx.AsyncClient(timeout=45.0) as c:\n        pass\n")
    assert unscaled_timeouts("import httpx\ndef f(m):\n    t = 20.0 + m / 6.5\n    return httpx.Timeout(t, connect=8.0)\n")
    assert unscaled_timeouts("import httpx\ndef mk(s):\n    async def call():\n        async with httpx.AsyncClient(timeout=httpx.Timeout(s)) as c:\n            pass\n    return call\n")
    assert not unscaled_timeouts("import httpx, digest_pack\nasync def f():\n    async with httpx.AsyncClient(timeout=digest_pack.scaled_timeout(45.0)) as c:\n        pass\n")
    assert not unscaled_timeouts("import httpx\nasync def g(t):\n    async with httpx.AsyncClient(timeout=t) as c:\n        pass\nasync def h():\n    await g(_llm_timeout(9.0))\n")


def test_every_wrapper_routes_to_the_one_helper():
    import inspect

    cli = _load("zoe_self_review_cli_scan", "scripts/maintenance/zoe-self-review.py")
    for fn in (md._llm_timeout, nm.Config.timeout_for, odr.Config.timeout_for, cli.call_timeout_s):
        assert "digest_pack.scaled_timeout(" in inspect.getsource(fn), fn
    assert "_llm_timeout(" in inspect.getsource(md._pass_timeout)


# ── a REAL caller against a slow upstream: what the 26b proxy's published scale does and does not cover ─────────────────
#
# The proxy (scripts/night/night_llm_proxy.py) turns ONE job call into a thinking call (its own work plus ``think_room`` tokens at the
# profile's decode floor) and, when that fails, ONE thinking-off retry (the job's own work again). A caller whose own base timeout B
# was sized for its own work must therefore wait up to 2 B + think_room / floor. Its timeout is B x scale. The published scale assumes a
# 600 s base: (upstream timeout + 600) / 600, so it covers a caller only when B x scale >= 2 B + room / floor, i.e. B >= room / floor /
# (scale - 2). With 26b-tuned (816 tokens at 4 tok/s = 204 s, scale 2.4) that is B >= 510 s: no night caller qualifies (the largest is
# the night mind's measured-rate budget, ~220 s; the clean read is 90 s; the digest's calls are 10-45 s).
# The test runs the clean read's real client (``omi_repass_clean.llm_from_url``) against a loopback server that answers after
# 0.8 B + think + 0.8 B, with B and the think time shrunk by the same factor (the condition is scale-free).

def _proxy():
    return _load("night_llm_proxy_for_scale", "scripts/night/night_llm_proxy.py")


def _think_s(px) -> float:
    prof = px.PROFILES["26b-tuned"]
    return px.think_room(prof) / float(prof["decode_tps_floor"])


@pytest.fixture
def loopback():
    import os
    import socket

    if not os.environ.get("CI"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
        except OSError as exc:
            pytest.skip(f"loopback unavailable ({exc}): no-network sandbox")


BASE_REAL_S = 90.0          # the clean read's own base timeout (llm_from_url's default)
BASE_TEST_S = 0.5           # the same base, shrunk for the test


def _run_slow(delay_s: float, timeout_s: float) -> str:
    async def main() -> str:
        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(delay_s)
            body = b'{"choices":[{"message":{"content":"ok"}}]}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
            try:
                await writer.drain()
                writer.close()
            except Exception:  # noqa: BLE001 - the caller already gave up
                pass
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await orc.llm_from_url(f"http://127.0.0.1:{port}/v1", timeout_s=timeout_s)("we went to the shops")
        except httpx.TimeoutException:
            return "gave_up"
        finally:
            server.close()
    return asyncio.run(main())


def _slow_delay(px) -> float:
    think = _think_s(px) * BASE_TEST_S / BASE_REAL_S
    return 0.8 * BASE_TEST_S + think + 0.8 * BASE_TEST_S


def test_unscaled_caller_gives_up_at_its_base(loopback):
    assert _run_slow(_slow_delay(_proxy()), BASE_TEST_S) == "gave_up"


def test_a_scale_covering_this_base_outlasts_first_attempt_and_retry(loopback, monkeypatch):
    px = _proxy()
    need = math.ceil((2.0 + _think_s(px) / BASE_REAL_S) * 10) / 10      # what the window must hand a caller with this base
    monkeypatch.setenv(ENV, str(need))
    assert _run_slow(_slow_delay(px), BASE_TEST_S) == "ok"


@pytest.mark.xfail(strict=True, reason="night_llm_proxy.timeout_scale assumes a 600 s job base; a 90 s caller needs ~4.3, it publishes 2.4 "
                                       "(docs/knowledge/night-window.md section 23). Strict: goes red once the proxy publishes a covering scale.")
def test_the_proxy_published_scale_covers_a_real_caller(loopback, monkeypatch):
    px = _proxy()
    monkeypatch.setenv(ENV, str(px.timeout_scale(px.PROFILES["26b-tuned"])))
    assert _run_slow(_slow_delay(px), BASE_TEST_S) == "ok"


def test_the_published_scale_arithmetic():
    """The gap, stated as numbers: the smallest base the published scale covers, against the night callers' bases."""
    px = _proxy()
    scale = px.timeout_scale(px.PROFILES["26b-tuned"])
    covered_from = _think_s(px) / (scale - 2.0)
    assert scale == 2.4 and math.isclose(_think_s(px), 204.0) and math.isclose(covered_from, 510.0)
