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
HELPERS = ("scaled_timeout(", "night_timeout(", "_llm_timeout(", "_pass_timeout(", ".timeout_for(", "call_timeout_s(")
#: where a model client's headers may come from (they carry X-Zoe-Timeout-S when the scale is on)
HEADER_HELPERS = ("timeout_headers(", "night_timeout(")
#: (file, enclosing function): HTTP calls that are not a model completion, with why
NOT_A_MODEL_CALL = {
    (ZD + "night_mind.py", "probe_model"): "an 8 s liveness probe before the pass",
    (ZD + "omi_day_review.py", "_brain_slots_busy"): "a 2 s /slots probe on the daytime lane",
    (ZD + "agent_sync.py", "_brain_registers_web_search"): "a 2 s brain capability probe",
    (MS + "zoe-nightly-dreaming.py", "_api"): "the zoe-data maintenance API (index compaction), not a model",
    # NOT completions, so deliberately NOT scaled: a stalled tokenizer must hand over to the chars/2 fallback in 5 s, not 5 s x scale
    (ZD + "user_portrait.py", "_tokenize_count"): "a 5 s /tokenize count before the portrait call (its fallback is a conservative bound)",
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

    def ok(expr, fn, depth=0, helpers=HELPERS) -> bool:
        if depth > 4 or expr is None:
            return False
        seg = ast.get_source_segment(src, expr) or ""
        if any(h in seg for h in helpers):
            return True
        if isinstance(expr, ast.Call) and name_of(expr) == "Timeout" and expr.args:
            return ok(expr.args[0], fn, depth + 1, helpers)
        if isinstance(expr, ast.Name) and fn is not None:
            def binds(t) -> bool:
                return getattr(t, "id", "") == expr.id or (isinstance(t, ast.Tuple) and any(getattr(e, "id", "") == expr.id for e in t.elts))
            assigned = [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign) and any(binds(t) for t in n.targets)]
            if assigned:
                return all(ok(v, fn, depth + 1, helpers) for v in assigned)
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
                return bool(args) and all(ok(a, enclosing(a), depth + 1, helpers) for a in args)
            return ok(expr, enclosing(fn), depth + 1, helpers)          # a free variable of a closure: the enclosing function's binding
        return False

    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        n = name_of(node)
        tmo = next((k.value for k in node.keywords if k.arg == "timeout"), None)
        on_httpx = isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", "") == "httpx"
        client = n in ("AsyncClient", "Client")
        module_request = (on_httpx and n in ("get", "post", "put", "patch", "delete", "request", "stream")) or n == "urlopen"
        instance_request = not on_httpx and n in ("get", "post", "put", "patch", "delete", "request", "stream") and tmo is not None
        if client or module_request or instance_request:
            needs_headers = n != "urlopen"            # a client's headers, or a request's own when it sets its own timeout
        elif n == "Timeout" and node.args and not isinstance(parents.get(node), ast.keyword):
            tmo, needs_headers = node.args[0], False
        else:
            continue
        fn = enclosing(node)
        if (rel, getattr(fn, "name", "")) in NOT_A_MODEL_CALL:
            continue
        hdr = next((k.value for k in node.keywords if k.arg == "headers"), None)
        # no timeout at all (the library default) is red, as is one not from the helper, or the helper's timeout without its headers
        if tmo is None or not ok(tmo, fn) or (needs_headers and not ok(hdr, fn, helpers=HEADER_HELPERS)):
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
    assert unscaled_timeouts("import httpx, digest_pack\nasync def f():\n    async with httpx.AsyncClient(timeout=digest_pack.scaled_timeout(45.0)) as c:\n        pass\n"), \
        "a scaled client without the X-Zoe-Timeout-S headers is red"
    assert unscaled_timeouts("import httpx\nasync def f():\n    async with httpx.AsyncClient() as c:\n        pass\n"), \
        "a client with NO timeout (the library default) is red"
    assert unscaled_timeouts("import httpx\nasync def f():\n    return httpx.post('http://x/v1/chat/completions', json={})\n"), \
        "a module-level request with no timeout is red"
    assert unscaled_timeouts("import httpx, digest_pack\nasync def f(c):\n    await c.post('u', json={}, timeout=digest_pack.scaled_timeout(9.0))\n"), \
        "a per-request scaled timeout without the per-request headers is red"
    assert not unscaled_timeouts("import httpx, digest_pack\nasync def f(c):\n    t, h = digest_pack.night_timeout(9.0)\n"
                                 "    await c.post('u', json={}, timeout=t, headers=h)\n")
    assert not unscaled_timeouts("import httpx, digest_pack\nasync def f():\n    t, h = digest_pack.night_timeout(45.0)\n"
                                 "    async with httpx.AsyncClient(timeout=t, headers=h) as c:\n        pass\n")
    assert not unscaled_timeouts("import httpx\nasync def g(t):\n    async with httpx.AsyncClient(timeout=t, headers=digest_pack.timeout_headers(t)) as c:\n"
                                 "        pass\nasync def h():\n    await g(_llm_timeout(9.0))\n")


def test_every_wrapper_routes_to_the_one_helper():
    import inspect

    cli = _load("zoe_self_review_cli_scan", "scripts/maintenance/zoe-self-review.py")
    for fn in (md._llm_timeout, nm.Config.timeout_for, odr.Config.timeout_for, cli.call_timeout_s):
        assert "digest_pack.scaled_timeout(" in inspect.getsource(fn), fn
    assert "_llm_timeout(" in inspect.getsource(md._pass_timeout)


# ── X-Zoe-Timeout-S: every night caller tells the proxy its own base ──────────────────────────────────────────────────

def test_helper_returns_the_wait_and_the_header(monkeypatch):
    assert digest_pack.night_timeout(90.0) == (90.0, {})
    assert digest_pack.timeout_headers(90.0) == {}
    monkeypatch.setenv(ENV, "2.4")
    wait, hdr = digest_pack.night_timeout(90.0)
    assert math.isclose(wait, 216.0) and hdr == {"X-Zoe-Timeout-S": "90"}
    assert digest_pack.timeout_headers(digest_pack.scaled_timeout(221.7, ndigits=1)) == {"X-Zoe-Timeout-S": "221.7"}


class _Hdrs(_Capture):
    """Records (timeout, headers) per client."""

    def __init__(self, *a, timeout=None, headers=None, **k):
        _Capture.seen.append((timeout, dict(headers or {})))


def _callers():
    """Drive each night caller once (the job's real client code; the reply is fixed). Returns [(name, wait, headers)]."""
    import conversation_notes

    _Capture.seen = []
    out = []
    names = []

    async def drive():
        cfg = nm.Config(url="http://127.0.0.1:9", decode_tok_s=3.6, prefill_tok_s=136.0)
        dcfg = odr.Config(url="http://127.0.0.1:9", decode_tok_s=3.6, prefill_tok_s=136.0)
        msgs = [{"role": "user", "content": "x"}]
        struggle = _load("zoe_struggle_cli_hdr", "scripts/maintenance/zoe-struggle-proposals.py")
        review = _load("zoe_self_review_cli_hdr", "scripts/maintenance/zoe-self-review.py")
        steps = [
            ("contradiction", lambda: md._is_contradiction("User likes tea.", "User dislikes tea.")),
            ("concept_tags", lambda: md._extract_concept_tags("User likes tea.")),
            ("facts", lambda: md._facts_call("synthetic day", md._llm_timeout(45.0))),
            ("emotional", lambda: md._emotional_call("synthetic day", md._llm_timeout(30.0))),
            ("notes", lambda: conversation_notes._complete(msgs)),
            ("portrait", lambda: user_portrait._call_llm_for_portrait("synthetic prompt")),
            ("clean_read", lambda: orc.llm_from_url("http://127.0.0.1:9/v1")("we went to the shops")),
            ("struggle", lambda: struggle.make_llm("http://127.0.0.1:9/v1", "m", 6.5, 180.0)(msgs, 160)),
            ("self_review", lambda: review.make_llm("http://127.0.0.1:9/v1", "m", 6.5, 180.0)(msgs, 160)),
            ("night_mind", lambda: nm._complete(msgs, 64, cfg, {})),
            ("day_review", lambda: odr._complete(msgs, dcfg, {})),
        ]
        for name, call in steps:
            names.append(name)
            try:
                await call()
            except Exception:  # noqa: BLE001 - the fixed reply fits no parser; only the client each caller built matters here
                pass
    asyncio.run(drive())
    return names


def _drive_with(monkeypatch, cls):
    monkeypatch.setattr(httpx, "AsyncClient", cls)
    for mod in (md, user_portrait):
        monkeypatch.setattr(mod.httpx, "AsyncClient", cls)
    return _callers()


def test_header_absent_at_default_and_present_with_the_base_when_scaled(monkeypatch):
    _drive_with(monkeypatch, _Hdrs)
    assert _Capture.seen and all(h == {} for _t, h in _Capture.seen), _Capture.seen
    plain = [_seconds(t) for t, _h in _Capture.seen]
    monkeypatch.setenv(ENV, "2.4")
    _drive_with(monkeypatch, _Hdrs)
    scaled = _Capture.seen
    assert len(scaled) == len(plain) >= 11
    for base, (t, h) in zip(plain, scaled):
        assert h == {"X-Zoe-Timeout-S": f"{base:.3f}".rstrip("0").rstrip(".")}, (base, h)
        assert math.isclose(_seconds(t), base * 2.4, abs_tol=0.051)


# ── a REAL caller through the REAL proxy against a slow upstream ───────────────────────────────────────────────────────
#
# Through ``night_llm_proxy`` (26b-tuned) ONE job call is a thinking call and, on a bad reply, one thinking-off retry. The caller waits
# W = B x s. The guarantee wanted: the proxy ANSWERS (a reply or its own error) before W, for the caller's OWN base B. With the header
# (``X-Zoe-Timeout-S``, #2919 ``call_timeouts``) the proxy holds the thinking call to B x (s - 1) - min(5, 0.02 B) and the retry to B;
# without it (main today) it assumes a 600 s base: a short caller then gives up while the proxy is still waiting on the model.
# Shrunk time: B = 1 s (the condition is scale-free in B).

B_TEST = 1.0


def _proxy():
    return _load("night_llm_proxy_for_scale", "scripts/night/night_llm_proxy.py")


def _header_aware(px) -> bool:
    return hasattr(px, "call_timeouts") and hasattr(px, "CALLER_TIMEOUT_HEADER")


def _emulated_call_timeouts(scale: float, base: float) -> "tuple[float, float]":
    """#2919's ``call_timeouts`` with a caller base (copied from feature/night-profiles 7c7d8ec94; used until it is on main)."""
    return base * (scale - 1) - min(5.0, 0.02 * base), base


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


def _through_proxy(monkeypatch, think_s: float, retry_s: float) -> str:
    """The clean read's real client -> the real proxy (26b-tuned) -> a fake llama-server that answers the thinking call after
    ``think_s`` with an empty reply (a retry trigger) and the thinking-off retry after ``retry_s``. 'ok', 'proxy_error' or 'gave_up'."""
    import http.server
    import json as _json
    import threading
    import time as _time

    class Up(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):  # noqa: N802
            body = _json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            thinking = (body.get("chat_template_kwargs") or {}).get("enable_thinking") is True
            _time.sleep(think_s if thinking else retry_s)
            msg = {"content": "", "reasoning_content": "hmm"} if thinking else {"content": "ok"}
            out = _json.dumps({"choices": [{"message": msg, "finish_reason": "stop"}]}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            except OSError:
                pass

    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Up)
    up.daemon_threads = True
    threading.Thread(target=up.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    px_mod = _proxy()
    monkeypatch.setenv(ENV, str(px_mod.timeout_scale(px_mod.PROFILES["26b-tuned"])))
    try:
        with px_mod.NightLLMProxy(f"http://127.0.0.1:{up.server_address[1]}", "26b-tuned") as px:
            try:
                return asyncio.run(orc.llm_from_url(px.url, timeout_s=B_TEST)("we went to the shops")) or "empty"
            except httpx.TimeoutException:
                return "gave_up"
            except httpx.HTTPStatusError:
                return "proxy_error"
    finally:
        up.shutdown()


def test_unscaled_caller_gives_up_at_its_base(loopback, monkeypatch):
    px = _proxy()
    monkeypatch.setattr(px, "timeout_scale", lambda _p: 1.0)

    async def call():
        import http.server
        import threading
        import time as _time

        class Slow(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):  # noqa: N802
                _time.sleep(B_TEST * 3)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            await orc.llm_from_url(f"http://127.0.0.1:{srv.server_address[1]}/v1", timeout_s=B_TEST)("x")
            return "ok"
        except httpx.TimeoutException:
            return "gave_up"
        finally:
            srv.shutdown()
    assert asyncio.run(call()) == "gave_up"


def test_first_attempt_plus_retry_inside_the_callers_wait(loopback, monkeypatch):
    """The worst case the header lets the proxy spend: a bad thinking reply just inside the thinking cap, then the retry near the base."""
    px = _proxy()
    first, _retry = _emulated_call_timeouts(px.timeout_scale(px.PROFILES["26b-tuned"]), B_TEST)
    assert _through_proxy(monkeypatch, think_s=0.9 * first, retry_s=0.8 * B_TEST) == "ok"


def test_a_slow_thinking_call_is_cut_before_the_caller_gives_up(loopback, monkeypatch):
    """A thinking call that would run far past the caller's wait: a header-aware proxy answers (its own error) inside W; main's proxy,
    which assumes a 600 s base, keeps waiting and the caller gives up. xfail (strict) until the header semantics are on main."""
    if not _header_aware(_proxy()):
        pytest.xfail("night_llm_proxy on this tree has no X-Zoe-Timeout-S semantics (#2919): it assumes a 600 s caller base")
    assert _through_proxy(monkeypatch, think_s=6 * B_TEST, retry_s=0.1) in ("ok", "proxy_error")


@pytest.mark.parametrize("base", [10.0, 15.0, 20.0, 45.0, 90.0, 220.0, 600.0])
def test_the_header_arithmetic_covers_every_night_base(base):
    """With the header, first + retry <= W for every night caller's base (emulated from #2919 until it is on main); without it, the
    published scale covers only bases >= 510 s."""
    px = _proxy()
    prof = px.PROFILES["26b-tuned"]
    s = px.timeout_scale(prof)
    calc = px.call_timeouts if _header_aware(px) else (lambda _p, b: _emulated_call_timeouts(s, b))
    first, retry = calc(prof, base)
    assert first > 0 and first + retry < base * s
    think = px.think_room(prof) / float(prof["decode_tps_floor"])
    assert (base * s >= 2 * base + think) == (base >= think / (s - 2))       # the header-less cover: B >= 510 s
