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
import types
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


@pytest.mark.parametrize("raw,digest_mult,new_mult", [("0.5", 0.5, 1.0), ("0", 1.0, 1.0), ("-2", 1.0, 1.0), ("x", 1.0, 1.0), ("3", 3.0, 3.0)])
def test_below_one_only_the_digests_own_callers_shrink(monkeypatch, raw, digest_mult, new_mult):
    """main's digest honoured 0 < scale < 1 (``_llm_timeout`` / ``_pass_timeout``): kept, byte for byte. Every NEWLY scaled caller is
    clamped to >= 1 (longer, never shorter), and sends no header when its effective scale is 1."""
    monkeypatch.setenv(ENV, raw)
    assert md._llm_timeout(40.0) == 40.0 * digest_mult
    cfg = nm.Config(decode_tok_s=3.6, prefill_tok_s=136.0)
    base = nm.timeout_for(2400, 640, 3.6, 136.0)
    assert cfg.timeout_for(2400, 640) == round(base * new_mult, 1)
    assert odr.Config(decode_tok_s=3.6, prefill_tok_s=136.0).timeout_for(2400, 640) == round(base * new_mult, 1)
    cli = _load("zoe_self_review_cli_clamp", "scripts/maintenance/zoe-self-review.py")
    assert cli.call_timeout_s(3000, 160, 6.5, 180.0) == pytest.approx((20.0 + 160 / 6.5 * 1.5 + 3000 / 180.0) * new_mult)
    kw = digest_pack.client_kwargs(digest_pack.scaled_timeout(90.0))
    wait, hdr = kw["timeout"], kw.get("headers", {})
    sent = raw in ("0.5", "3")                       # every caller sends its own base whenever the (valid) scale is not 1.0
    assert wait == 90.0 * new_mult and hdr == ({"X-Zoe-Timeout-S": "90"} if sent else {})
    assert digest_pack.timeout_headers(md._llm_timeout(40.0)) == ({"X-Zoe-Timeout-S": "40"} if sent else {})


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


def test_day_review_daytime_lane_is_mains_even_with_the_scale_set(monkeypatch):
    """The day review's DAYTIME lane (zoe-data, ``config_from_env(lane_name="day")``) is never scaled and sends no header."""
    monkeypatch.setenv(ENV, "3")
    day = odr.Config(decode_tok_s=3.6, prefill_tok_s=136.0, lane="day")
    assert [day.timeout_for(p, m) for p, m in GRID] == [nm.timeout_for(p, m, 3.6, 136.0) for p, m in GRID]
    _Capture.seen = []
    monkeypatch.setattr(httpx, "AsyncClient", _Hdrs)
    for lane in ("day", "night"):
        cfg = odr.Config(url="http://127.0.0.1:9", decode_tok_s=3.6, prefill_tok_s=136.0, lane=lane)
        try:
            asyncio.run(odr._complete([{"role": "user", "content": "x"}], cfg, {}))
        except Exception:  # noqa: BLE001 - only the client matters
            pass
    (_td, day_h), (_tn, night_h) = _Capture.seen
    assert day_h == {} and night_h.get("X-Zoe-Timeout-S")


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
#: (file, enclosing function): HTTP calls that are not a model completion, with why
NOT_A_MODEL_CALL = {
    (ZD + "night_mind.py", "probe_model"): "an 8 s liveness probe before the pass",
    (ZD + "omi_day_review.py", "_brain_slots_busy"): "a 2 s /slots probe on the daytime lane",
    (ZD + "agent_sync.py", "_brain_registers_web_search"): "a 2 s brain capability probe",
    (MS + "zoe-nightly-dreaming.py", "_api"): "the zoe-data maintenance API (index compaction), not a model",
    (ZD + "digest_pack.py", "client_kwargs"): "the factory itself: the one place an httpx.Timeout is built for a night model client",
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


#: the calls a timeout may BE, by the OWNER the scanned module's own imports and defs resolve them to (each wrapper pinned to
#: digest_pack.scaled_timeout by test_every_wrapper_routes_to_the_one_helper); a look-alike on any other owner (``fake.scaled_timeout``) or on an owner
#: the scan cannot resolve is red. ``timeout_for`` counts only as a METHOD (``cfg.timeout_for``, an owner that is not an import or a def): the
#: module-level ``night_mind.timeout_for`` / ``digest_pack.timeout_for`` are unscaled.
TIMEOUT_CALLS = {"digest_pack.scaled_timeout", "memory_digest._llm_timeout", "memory_digest._pass_timeout", "zoe-self-review.call_timeout_s"}
#: the ONE client factory, by resolved owner
FACTORY = "digest_pack.client_kwargs"
#: a module attribute that IS another module (``memory_digest`` does ``import digest_pack``; pinned by test_every_wrapper_routes_to_the_one_helper)
REEXPORTS = {"memory_digest.digest_pack": "digest_pack"}


def unscaled_timeouts(src: str, rel: str = "<src>") -> list:
    """``[(function, line)]`` of every HTTP client / request in ``src`` that is not built the ONE way: ``httpx.AsyncClient(**digest_pack.
    client_kwargs(<timeout>, ...))``, where ``<timeout>`` is a helper call (through a local - every binding of it, a parameter whose every
    in-file caller passes one, a closure's free variable, a two-branch conditional, a walrus) and nothing else passes ``timeout=`` or
    ``headers=``: not the client, not a request on it, not ``httpx.<verb>``. The wait and the X-Zoe-Timeout-S header come from the same
    object inside ``client_kwargs``, so they cannot disagree; ``httpx.Timeout`` / ``urlopen`` outside a named exception are red."""
    import ast

    tree = ast.parse(src)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    # The module's own names, per scope: what each import alias / top-level def resolves to. A Name is looked up in its nearest enclosing
    # function that binds it, then outward to the module (Python's own rule, without class scopes). A name bound in that scope to more than
    # one origin (two different imports, an import and an assignment, a parameter or a loop target of the same name, a nested def) is
    # ambiguous: it resolves to nothing.
    me = Path(rel).stem
    scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

    def scope_of(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, scope_types):
                return node
        return tree

    origin = {}                                                # (scope, name) -> [origin or None]

    def bind(scope, name, what):
        origin.setdefault((scope, name), []).append(what)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                bind(scope_of(node), a.asname or a.name.split(".")[0], a.name if a.asname else a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                bind(scope_of(node), a.asname or a.name, f"{'.' * node.level}{node.module or ''}.{a.name}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(scope_of(node), node.name, f"{me}.{node.name}" if parents.get(node) is tree else None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bind(scope_of(node), node.id, None)
        elif isinstance(node, ast.arg):
            bind(scope_of(node), node.arg, None)

    def origins(e: "ast.Name") -> set:
        scope = scope_of(e)
        while True:
            if (scope, e.id) in origin:
                return set(origin[(scope, e.id)])          # the same import twice in one scope is one origin
            if scope is tree:
                return set()
            scope = scope_of(scope)

    def owner(e):
        """The dotted origin of ``e`` (``digest_pack``, ``digest_pack.client_kwargs``, ``memory_digest._llm_timeout``), or None when unresolvable."""
        if isinstance(e, ast.Name):
            found = origins(e)
            return found.pop() if len(found) == 1 else None
        if isinstance(e, ast.Attribute):
            base = owner(e.value)
            return None if base is None else REEXPORTS.get(base, base) + "." + e.attr
        return None

    def enclosing(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None

    def name_of(call) -> str:
        f = call.func
        return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")

    def helper_call(e) -> bool:
        if not isinstance(e, ast.Call):
            return False
        if owner(e.func) in TIMEOUT_CALLS:
            return True
        return (name_of(e) == "timeout_for" and isinstance(e.func, ast.Attribute) and isinstance(e.func.value, ast.Name)
                and origins(e.func.value) == {None})           # a method on a bound local / parameter, never on an import, a def or an unbound name

    def bindings(name: str, fn) -> list:
        """EVERY binding of ``name`` in the nearest enclosing scope that binds it: ``("assign", value)`` / ``("pair", assign_node, index)``
        / ``("other",)`` (augmented, annotated, loop or with target: never a helper) / ``("param", fn, index_or_None)``."""
        while fn is not None:
            found = []
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign):
                    for t in n.targets:
                        if getattr(t, "id", "") == name:
                            found.append(("assign", n.value))
                        elif isinstance(t, ast.Tuple):
                            found += [("pair", n, i) for i, el in enumerate(t.elts) if getattr(el, "id", "") == name]
                elif isinstance(n, ast.NamedExpr) and n.target.id == name:
                    found.append(("assign", n.value))
                elif isinstance(n, (ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor, ast.withitem)):
                    tgt = getattr(n, "target", None) or getattr(n, "optional_vars", None)
                    if any(getattr(x, "id", "") == name for x in ast.walk(tgt) if tgt is not None):
                        found.append(("other",))
            args = [a.arg for a in fn.args.args]
            if name in args or name in [a.arg for a in fn.args.kwonlyargs]:
                found.append(("param", fn, args.index(name) if name in args else None))
            if found:
                return found
            fn = enclosing(fn)
        return []

    def binding(name: str, fn):
        """The ONE binding of ``name`` (None when it has none, or more than one: a reassigned name is judged by ``timeout_ok`` on all)."""
        found = bindings(name, fn)
        return found[0] if len(found) == 1 else None

    def timeout_ok(e, fn, depth=0) -> bool:
        if depth > 5 or e is None:
            return False
        if isinstance(e, ast.NamedExpr):
            return timeout_ok(e.value, fn, depth + 1)
        if helper_call(e):
            return True
        if isinstance(e, ast.IfExp):
            return timeout_ok(e.body, fn, depth + 1) and timeout_ok(e.orelse, fn, depth + 1)
        if isinstance(e, ast.Name):
            found = bindings(e.id, fn)
            if len(found) > 1:                                # reassigned: EVERY binding must be a helper timeout (if/else branches)
                return all(f[0] == "assign" and timeout_ok(f[1], fn, depth + 1) for f in found)
            b = found[0] if found else None
            if b is None or b[0] == "other":
                return False
            if b[0] == "assign":
                return timeout_ok(b[1], fn, depth + 1)
            if b[0] == "pair":
                return False                                  # unpacked from a tuple: no helper returns a pair (the wait and its header travel together in client_kwargs)
            pfn, idx = b[1], b[2]
            if parents.get(pfn) is not None and enclosing(pfn) is not None:
                return False                                  # a closure's own parameter: comes from a factory call, not checked
            calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and name_of(c) == pfn.name]
            args = []
            for c in calls:
                kw = [k.value for k in c.keywords if k.arg == e.id]
                args += kw or ([c.args[idx]] if idx is not None and idx < len(c.args) else [])
            return bool(args) and all(timeout_ok(x, enclosing(x), depth + 1) for x in args)
        return False

    def factory_ok(e, fn) -> bool:
        if isinstance(e, ast.Call) and owner(e.func) == FACTORY and e.args:
            return timeout_ok(e.args[0], fn)
        if isinstance(e, ast.Name):
            b = binding(e.id, fn)
            return bool(b and b[0] == "assign" and factory_ok(b[1], fn))
        return False

    verbs = ("get", "post", "put", "patch", "delete", "request", "stream", "send")
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        n = name_of(node)
        on_httpx = isinstance(node.func, ast.Attribute) and getattr(node.func.value, "id", "") == "httpx"
        own = [k.arg for k in node.keywords if k.arg in ("timeout", "headers")]
        spread = [k.value for k in node.keywords if k.arg is None]
        if n in ("AsyncClient", "Client") or (on_httpx and n in verbs):
            wrong = bool(own) or len(spread) != 1 or not factory_ok(spread[0], enclosing(node))
        elif n in verbs:
            wrong = bool(own) or bool(spread)                  # a request on a client: the client's timeout and header, untouched (no ** either)
        elif n == "urlopen" or (on_httpx and n == "Timeout"):
            wrong = True                                       # only inside a named exception (or inside client_kwargs itself)
        else:
            continue
        fn = enclosing(node)
        if wrong and (rel, getattr(fn, "name", "")) not in NOT_A_MODEL_CALL:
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


F = "import httpx, digest_pack\nfrom memory_digest import _llm_timeout, _pass_timeout\nasync def f(c, x):\n"
GOOD = [
    F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(digest_pack.scaled_timeout(45.0), connect=8.0)) as c:\n        pass\n",
    F + "    t = _llm_timeout(9.0)\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(t)) as c:\n        await c.post('u', json={})\n",
    F + "    if x:\n        t = digest_pack.scaled_timeout(45)\n    else:\n        t = digest_pack.scaled_timeout(9)\n"
        "    kw = digest_pack.client_kwargs(t)\n    async with httpx.AsyncClient(**kw) as c:\n        pass\n",
    "import httpx, digest_pack\nfrom memory_digest import _pass_timeout\nasync def g(t):\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(t)) as c:\n"
    "        pass\nasync def h():\n    await g(_pass_timeout(45.0, '', '', 64))\n",
    # aliases the scan follows: an import alias, from-imports, and a module attribute that is digest_pack (conversation_notes' shape)
    "import httpx\nimport digest_pack as dp\nasync def f():\n    async with httpx.AsyncClient(**dp.client_kwargs(dp.scaled_timeout(90.0), connect=8.0)) as c:\n"
    "        await c.post('u', json={})\n",
    "import httpx\nfrom digest_pack import client_kwargs as ck, scaled_timeout\nasync def f():\n    async with httpx.AsyncClient(**ck(scaled_timeout(9.0))) as c:\n"
    "        pass\n",
    "import httpx\nimport memory_digest as md\nasync def f(text):\n    timeout = md._pass_timeout(45.0, '', text, 64)\n"
    "    async with httpx.AsyncClient(**md.digest_pack.client_kwargs(timeout)) as c:\n        pass\n",
]
RED = {
    "a bare number": F + "    async with httpx.AsyncClient(timeout=45.0) as c:\n        pass\n",
    "no timeout at all (the library default)": F + "    async with httpx.AsyncClient() as c:\n        pass\n",
    "a module-level request with no timeout": F + "    return httpx.post('http://x/v1/chat/completions', json={})\n",
    "own timeout= beside the factory": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0)), timeout=45) as c:\n        pass\n",
    "own headers= beside the factory": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0)), headers={}) as c:\n        pass\n",
    "the factory on a number": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(45.0)) as c:\n        pass\n",
    "an expression that only contains the helper": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(digest_pack.scaled_timeout(45) * 0 + 45)) as c:\n        pass\n",
    "a reassigned timeout": F + "    t = digest_pack.scaled_timeout(45)\n    t = 45\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(t)) as c:\n        pass\n",
    "a reassigned factory result": F + "    kw = digest_pack.client_kwargs(_llm_timeout(9.0))\n    kw = {}\n    async with httpx.AsyncClient(**kw) as c:\n        pass\n",
    "a closure's own parameter": "import httpx, digest_pack\ndef mk(s):\n    async def call():\n"
                                 "        async with httpx.AsyncClient(**digest_pack.client_kwargs(s)) as c:\n            pass\n    return call\n",
    "a per-request forged header": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0))) as c:\n"
                                   "        await c.post('u', headers={'X-Zoe-Timeout-S': '1'})\n",
    "the reviewer's example: a request header for another base":
        F + "    t = digest_pack.scaled_timeout(90)\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(t)) as c:\n"
            "        u = digest_pack.scaled_timeout(9)\n        await c.post('u', headers=digest_pack.timeout_headers(u))\n",
    "a per-request timeout": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0))) as c:\n"
                             "        await c.post('u', timeout=digest_pack.scaled_timeout(9.0))\n",
    "a hand-built httpx.Timeout": F + "    t = httpx.Timeout(_llm_timeout(9.0), connect=8.0)\n",
    # a timeout unpacked from a tuple: this branch referenced a PAIR_CALL constant the factory refactor removed, so it raised NameError instead of saying red
    # (control run 2026-12-13: with the old branch restored, this case errors with NameError: name 'PAIR_CALL' is not defined)
    "a timeout unpacked from a tuple": F + "    t, h = digest_pack.scaled_timeout(45.0), {}\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(t)) as c:\n        pass\n",
    "two spreads": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0)), **x) as c:\n        pass\n",
    # Controls run 2026-12-13: with the old final-name match restored, the six (i) look-alikes below (all but "timeout_for on a module", which the
    # old rule already caught) and GOOD[5] fail; with requests allowed a ** spread again, the two (ii) entries fail.
    # (i) a helper matched by its final name only: the owner must resolve, through the module's own imports, to digest_pack / the pinned wrappers
    "a look-alike factory owner": F + "    async with httpx.AsyncClient(**fake.client_kwargs(digest_pack.scaled_timeout(45.0))) as c:\n        pass\n",
    "an imported look-alike factory": "import httpx, digest_pack\nimport fake\nasync def f():\n"
                                      "    async with httpx.AsyncClient(**fake.client_kwargs(digest_pack.scaled_timeout(45.0))) as c:\n        pass\n",
    "a look-alike timeout owner": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(fake.scaled_timeout(45.0))) as c:\n        pass\n",
    "a from-import of a look-alike": "import httpx, digest_pack\nfrom fake import scaled_timeout\nasync def f():\n"
                                     "    async with httpx.AsyncClient(**digest_pack.client_kwargs(scaled_timeout(45.0))) as c:\n        pass\n",
    "a wrapper name with no owner": "import httpx, digest_pack\nasync def f():\n"
                                    "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0))) as c:\n        pass\n",
    "a shadowed digest_pack": F + "    digest_pack = x\n    async with httpx.AsyncClient(**digest_pack.client_kwargs(digest_pack.scaled_timeout(45.0))) as c:\n"
                              "        pass\n",
    "timeout_for on a module": "import httpx, digest_pack\nimport night_mind as nm\nasync def f():\n"
                               "    async with httpx.AsyncClient(**digest_pack.client_kwargs(nm.timeout_for(100, 64, 3.6))) as c:\n        pass\n",
    # (ii) a ** spread on a request: it can carry its own timeout / headers past the client's
    "a ** spread on a request": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0))) as c:\n"
                                "        await c.post('u', **x)\n",
    "the factory spread on a request": F + "    async with httpx.AsyncClient(**digest_pack.client_kwargs(_llm_timeout(9.0))) as c:\n"
                                       "        await c.post('u', **digest_pack.client_kwargs(_llm_timeout(5.0)))\n",
}


@pytest.mark.parametrize("why", sorted(RED))
def test_the_scan_says_red(why):
    assert unscaled_timeouts(RED[why]), why


@pytest.mark.parametrize("i", range(len(GOOD)))
def test_the_scan_passes_the_one_way(i):
    assert not unscaled_timeouts(GOOD[i]), GOOD[i]


def test_every_wrapper_routes_to_the_one_helper():
    import inspect

    cli = _load("zoe_self_review_cli_scan", "scripts/maintenance/zoe-self-review.py")
    for fn in (md._llm_timeout, nm.Config.timeout_for, odr.Config.timeout_for, cli.call_timeout_s):
        assert "digest_pack.scaled_timeout(" in inspect.getsource(fn), fn
    assert "_llm_timeout(" in inspect.getsource(md._pass_timeout)
    assert md.digest_pack is digest_pack                                   # REEXPORTS: the scan reads ``md.digest_pack.client_kwargs`` as the factory


# ── X-Zoe-Timeout-S: every night caller tells the proxy its own base ──────────────────────────────────────────────────

def test_helper_returns_the_wait_and_the_header(monkeypatch):
    assert digest_pack.client_kwargs(digest_pack.scaled_timeout(90.0)) == {"timeout": 90.0}
    assert digest_pack.timeout_headers(90.0) == {}
    monkeypatch.setenv(ENV, "2.4")
    kw = digest_pack.client_kwargs(digest_pack.scaled_timeout(90.0), connect=8.0)
    assert math.isclose(kw["timeout"].read, 216.0) and kw["timeout"].connect == 8.0 and kw["headers"] == {"X-Zoe-Timeout-S": "90"}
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
            _Capture.step = name
            try:
                await call()
            except Exception:  # noqa: BLE001 - the fixed reply fits no parser; only the client each caller built matters here
                pass
    asyncio.run(drive())
    return names


class _Ctor(_Capture):
    """Records (caller, positional args, EVERY keyword) per client."""

    def __init__(self, *a, **k):
        _Capture.seen.append((getattr(_Capture, "step", None), a, dict(k)))


#: at scale 1, each of the eleven night clients: (its base wait in seconds, its connect timeout or None). The base is main's (pinned against the old
#: formulas above); a client with a connect timeout gets ``httpx.Timeout(base, connect=8.0)``, one without the bare number, as before.
SCALE_ONE_CLIENTS = {
    "contradiction": (15.0, None), "concept_tags": (10.0, None), "facts": (45.0, None), "emotional": (30.0, None), "notes": (45.0, None),
    "portrait": (90.0, None), "clean_read": (90.0, 8.0),
    # rate-derived (the fixed inputs _callers drives: 160 max tokens at 6.5 tok/s, a 16-token prompt at 180 tok/s; night mind / day review at 3.6 / 136)
    "struggle": (20.0 + 160 / 6.5 * 1.5 + 16 / 180.0, 8.0), "self_review": (20.0 + 160 / 6.5 * 1.5 + 16 / 180.0, 8.0), "night_mind": (37.8, 8.0),
    "day_review": (270.0, 8.0),
}


def test_at_scale_one_every_client_is_built_with_exactly_mains_arguments(monkeypatch):
    """Scale 1 (the default): each of the eleven clients is built ONCE with no positional argument and ONE keyword, ``timeout`` (no headers, nothing
    else); its connect timeout is 8 s exactly where main set one (and read = write = pool = the base wait), and its wait is main's base."""
    names = _drive_with(monkeypatch, _Ctor)
    seen = _Capture.seen
    assert names == list(SCALE_ONE_CLIENTS) and [step for step, _a, _k in seen] == names, seen
    for step, args, kw in seen:
        base, connect = SCALE_ONE_CLIENTS[step]
        assert args == () and set(kw) == {"timeout"}, (step, args, kw)
        t = kw["timeout"]
        if connect is None:
            assert type(t) is float and t == base, (step, t)
        else:
            assert isinstance(t, httpx.Timeout) and t.connect == connect, (step, t)
            assert t.read == t.write == t.pool and type(t.read) is float and math.isclose(t.read, base, rel_tol=1e-12), (step, t)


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


def test_header_check_says_red_when_a_caller_drops_the_header(monkeypatch):
    """Red control on a REAL caller: the clean read's client with its ``headers=`` removed (a source copy) sends no header when scaled."""
    src = Path(orc.__file__).read_text(encoding="utf-8")
    shape = "**digest_pack.client_kwargs(digest_pack.scaled_timeout(timeout_s), connect=8.0)"
    assert src.count(shape) == 1
    broken = types.ModuleType("omi_repass_clean_no_header")
    import sys
    monkeypatch.setitem(sys.modules, broken.__name__, broken)        # its dataclasses look their module up by name
    exec(compile(src.replace(shape, "timeout=httpx.Timeout(digest_pack.scaled_timeout(timeout_s), connect=8.0)"), "omi_repass_clean_no_header", "exec"), broken.__dict__)
    monkeypatch.setenv(ENV, "2.4")
    monkeypatch.setattr(httpx, "AsyncClient", _Hdrs)
    _Capture.seen = []
    asyncio.run(orc.llm_from_url("http://127.0.0.1:9/v1")("we went to the shops"))
    asyncio.run(broken.llm_from_url("http://127.0.0.1:9/v1")("we went to the shops"))
    (_t1, real), (_t2, dropped) = _Capture.seen
    assert real == {"X-Zoe-Timeout-S": "90"} and dropped == {}, "the per-caller assertion above would fail on the copy"


# ── where each newly scaled caller runs: the night window only, or also by day (then the night path alone is scaled) ───────

#: caller -> (where it runs, what keeps its DAYTIME path main's). The scale variable is set ONLY in the night window's job environment
#: (``night_window.job_env``; pinned below), so a daytime process (zoe-data, a shell) never sees it; the day review also checks its lane.
REACHABILITY = {
    "memory_digest._llm_timeout / _pass_timeout": ("shared: nightly digest + dreaming (window) and zoe-data's own digest loop / turn-time passes",
                                                   "scaled before this PR; the variable is window-only"),
    "night_mind.Config.timeout_for": ("shared: the window's night-mind job, and the digest hook inside zoe-data", "variable is window-only"),
    "omi_day_review.Config.timeout_for": ("shared: the window's day-review job, and the DAYTIME lane in zoe-data", "lane == 'night' only"),
    "user_portrait._call_llm_for_portrait": ("shared: Sunday dreaming, and the portrait_refresh intent / regenerate route in zoe-data",
                                             "variable is window-only"),
    "conversation_notes._complete": ("dreaming (window or the dreaming timer)", "uses _pass_timeout: scaled before this PR"),
    "omi_repass_clean.llm_from_url": ("CLI: the window's clean-read job, or by hand in a shell", "variable is window-only"),
    "zoe-self-review.py call_timeout_s": ("CLI: the window's self-review job, or by hand", "variable is window-only"),
    "zoe-struggle-proposals.py make_llm": ("CLI: the window's struggle job, or by hand", "variable is window-only"),
}

_SETTER = r"(?:[\"']ZOE_DIGEST_LLM_TIMEOUT_SCALE[\"']\s*[\]:,)]\s*=?|^\s*(?:export\s+|Environment=)?ZOE_DIGEST_LLM_TIMEOUT_SCALE=)"


def _sets_the_scale(text: str) -> bool:
    import re

    for m in re.finditer(_SETTER, text, re.M):
        line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.end())]
        if re.search(r"\.(?:get|getenv)\(|env_float\(|env_str\(|delenv|\bin\s+os\.environ|\b_f\(", line):
            continue                                       # a READ (or the flag registry's declaration), not a set
        return True
    return False


def test_only_the_night_window_sets_the_scale():
    """Every daytime path above stays main's because no process but the night window's jobs ever has the variable."""
    import subprocess

    files = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    setters = []
    for rel in files:
        if "/tests/" in rel or rel.startswith(("tests/", "docs/", "labs/")) or not rel.endswith((".py", ".sh", ".service", ".env",
                                                                                                  ".conf", ".yml", ".yaml", ".example")):
            continue
        p = REPO / rel
        if p.is_file() and "ZOE_DIGEST_LLM_TIMEOUT_SCALE" in p.read_text(encoding="utf-8", errors="replace") \
                and _sets_the_scale(p.read_text(encoding="utf-8", errors="replace")):
            setters.append(rel)
    assert setters == ["scripts/night/night_window.py"], setters
    assert set(REACHABILITY) and all(len(v) == 2 for v in REACHABILITY.values())


def test_the_setter_scan_says_red():
    assert _sets_the_scale('env.update({"ZOE_DIGEST_LLM_TIMEOUT_SCALE": str(s)})')
    assert _sets_the_scale('os.environ["ZOE_DIGEST_LLM_TIMEOUT_SCALE"] = "3"')
    assert _sets_the_scale("Environment=ZOE_DIGEST_LLM_TIMEOUT_SCALE=3")
    assert _sets_the_scale("export ZOE_DIGEST_LLM_TIMEOUT_SCALE=3")
    assert not _sets_the_scale('x = os.environ.get("ZOE_DIGEST_LLM_TIMEOUT_SCALE", "1")')
    assert not _sets_the_scale("    _f('ZOE_DIGEST_LLM_TIMEOUT_SCALE', 'float', 1.0, doc='x'),")

