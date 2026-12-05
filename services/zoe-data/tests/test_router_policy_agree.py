"""ZOE_ROUTER_POLICY (2026-12 router promotion, docs/knowledge/router-promotion-2026-12.md).

legacy (default)  decide()/head_verdict() are byte-for-byte main: pinned by a digest computed on origin/main's
                  router_two_stage over the committed parity-fixture vectors + seeded random vectors.
agree             the 17-area calibrated head, a 0.4 gate, the per-area floor shortcut (restricted choice,
                  mandatory routing token, no chat), else the unrestricted choice over 25 tools + chat, acted on
                  only when its area agrees with stage 1's top non-chat area. Tools with no executor on this
                  route hand back to the brain.

The sidecar is always faked; invented text only; no network, no fastembed. The joblib parity check skips cleanly
without scikit-learn.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import shutil
import socket
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
router_two_stage = pytest.importorskip("router_two_stage")
router_heads_numpy = pytest.importorskip("router_heads_numpy")
typed_env = pytest.importorskip("typed_env")
_REAL_POST = router_two_stage._post_sidecar
_REAL_FIRST = router_two_stage._first_token_logprobs

pytestmark = pytest.mark.ci_safe

rts = router_two_stage
SVC = Path(__file__).resolve().parents[1]
REPO = SVC.parents[1]
MODELS = SVC / "models"
PARITY = SVC / "tests" / "fixtures" / "router_heads_parity.npz"

# sha256 of the legacy outputs below, computed on origin/main (315ab84fc) router_two_stage.py.
LEGACY_DIGEST = "4239ef047804dbdcb42e2744d974cf4b54125e8787df1403a9ec3e8582e2f777"
LEGACY_GRAMMAR = "\n".join([
    "root ::= chat | call",
    'chat ::= "<unused20>"',
    "prefix ::= " + " | ".join(f'"<unused{i}>"' for i in range(21)),
    'call ::= prefix? "<start_function_call>call:" name "{" inner "}" "<end_function_call>"',
    'name ::= "get_time" | "home"',
    "inner ::= [^{}]*",
])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("ZOE_ROUTER_POLICY", "ZOE_ROUTER_HEAD_MIN_CONF", "ZOE_ROUTER_TWO_STAGE_GATE",
              "ZOE_ROUTER_HEAD_MLP_PATH", "ZOE_ROUTER_HEADS_BACKEND"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(typed_env, "_warned", set())


def _legacy_digest(mod, monkeypatch) -> tuple[str, list]:
    z = np.load(PARITY)
    rng = np.random.default_rng(20261201)
    vecs = list(z["vectors"].astype(np.float32))
    for _ in range(10):
        v = rng.standard_normal(384).astype(np.float32)
        vecs.append(v / np.linalg.norm(v))
    recs = []
    for i, v in enumerate(vecs):
        seen: dict = {}

        def post(text, grammar, _s=seen, _i=i):
            _s["g"] = hashlib.sha256(grammar.encode()).hexdigest()[:16]
            first = [x for x in grammar.splitlines() if x.startswith("name ::=")][0].split('"')[1]
            return "" if _i % 4 == 0 else f"call:{first}{{query:<escape>x<escape>,junk:1}}"

        monkeypatch.setattr(mod, "_post_sidecar", post)
        d = mod.decide("invented text", v)
        d = {k: val for k, val in (d or {}).items() if k != "ms"}
        d["grammar"] = seen.get("g")
        recs.append([d, mod.head_verdict(v)])
    return hashlib.sha256(json.dumps(recs, sort_keys=True).encode()).hexdigest(), recs


# ── legacy: unchanged ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("value", [None, "legacy", " LEGACY ", ""])
def test_legacy_outputs_pinned_to_main(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("ZOE_ROUTER_POLICY", value)
    digest, recs = _legacy_digest(rts, monkeypatch)
    assert digest == LEGACY_DIGEST
    # the pin is not vacuous: tools, chat escapes and every gate reason are in it
    reasons = {r[0].get("reason") for r in recs}
    assert {"chat_top", "below_gate", "low_conf"} <= reasons
    assert any(r[0].get("tool") for r in recs) and any(r[0].get("grammar") for r in recs)
    assert all("policy" not in r[0] for r in recs)          # legacy output shape unchanged


def test_legacy_pin_control_agree_changes_outputs(monkeypatch):
    """Negative control of the pin: the same harness under agree must NOT match it."""
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    monkeypatch.setattr(rts, "_first_token_logprobs", lambda text, timeout: None)   # never the network
    digest, recs = _legacy_digest(rts, monkeypatch)
    assert digest != LEGACY_DIGEST
    assert any(r[0].get("policy") == "agree" for r in recs)


def test_legacy_grammar_string_pinned():
    assert rts.build_grammar(["get_time", "home"]) == LEGACY_GRAMMAR


def test_unknown_policy_warns_once_and_runs_legacy(monkeypatch, caplog):
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agreee")
    with caplog.at_level(logging.WARNING):
        assert rts.policy() == "legacy"
        assert rts.policy() == "legacy"
    warns = [r for r in caplog.records if "ZOE_ROUTER_POLICY" in r.getMessage()]
    assert len(warns) == 1 and "agreee" in warns[0].getMessage()
    monkeypatch.setenv("ZOE_ROUTER_POLICY", " Agree ")       # case/space-insensitive, like every mode flag
    assert rts.policy() == "agree"
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agreee")
    digest, _ = _legacy_digest(rts, monkeypatch)
    assert digest == LEGACY_DIGEST


# ── agree: fixtures ───────────────────────────────────────────────────────────
CLASSES = ["alarms", "calendar", "chat", "journal", "lists", "lookups", "memory", "messages", "music", "notes",
           "people", "reminders", "routines", "smart_home", "time", "timers", "weather"]
FLOORS = {c: 0.9 for c in CLASSES if c != "chat"}
VEC = np.ones(384, dtype=np.float32) / np.sqrt(384)


class _Head:
    """Fake stage-1 head returning fixed probabilities (T=1 calibration leaves them unchanged)."""

    def __init__(self, probs: dict):
        self.classes_ = np.asarray(CLASSES)
        p = np.full(len(CLASSES), 1e-6)
        for k, v in probs.items():
            p[CLASSES.index(k)] = v
        self._p = p / p.sum()

    def predict_proba(self, X):
        return self._p.reshape(1, -1)


def _first(name, retire_gap=20.0, first_id=None, with_retire=True, extra=()):
    """The first-token logprob entry llama-server returns (ids only; special-token text is not rendered)."""
    if name not in rts.AGREE_TOOL_INDEX:
        return None
    cid = rts.AGREE_TOOL_INDEX[name] + rts.AGREE_TOKEN_ID_BASE
    rid = rts.AGREE_TOOL_INDEX["memory_retire"] + rts.AGREE_TOKEN_ID_BASE
    top = [{"id": cid, "token": "", "logprob": -0.01}]
    if with_retire and name != "memory_retire":
        top.append({"id": rid, "token": "", "logprob": -0.01 - retire_gap})
    top += [{"id": 900000 + i, "token": "x", "logprob": lp} for i, lp in enumerate(extra)]
    return {"id": cid if first_id is None else first_id, "token": "", "logprob": -0.01, "top_logprobs": top}


def _agree(monkeypatch, probs: dict, raw="", raises=None, first="auto", second_raises=None):
    """Stub both sidecar calls: the decode (`_post_sidecar`, the legacy body) and the retire guard's
    one-token logprobs call (`_first_token_logprobs`). Returns the decode grammars; `.second` the guard calls."""
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    cal = {"classes": list(CLASSES), "temperature": 1.0, "floors": dict(FLOORS), "margin": 0.0}
    monkeypatch.setattr(rts, "_AGREE", (_Head(probs), cal))
    monkeypatch.setattr(rts, "_AGREE_FAILED", False)
    calls = _Calls()

    def post(text, grammar, timeout=None):
        calls.append(grammar)
        calls.decode_timeouts.append(timeout)
        if raises:
            raise raises
        return raw

    def second(text, timeout):
        calls.second.append(timeout)
        if second_raises:
            raise second_raises
        return _first(rts.parse_call(raw)[0]) if first == "auto" else first

    monkeypatch.setattr(rts, "_post_sidecar", post)
    monkeypatch.setattr(rts, "_first_token_logprobs", second)
    return calls


class _Calls(list):
    def __init__(self):
        super().__init__()
        self.second: list = []
        self.decode_timeouts: list = []


def _call(name, k=None, inner=""):
    tok = f"<unused{rts.AGREE_TOOL_INDEX[name] if k is None else k}>"
    return f"{tok}<start_function_call>call:{name}{{{inner}}}<end_function_call>"


# ── agree: decisions ──────────────────────────────────────────────────────────
def test_shortcut_restricted_choice_acts(monkeypatch):
    calls = _agree(monkeypatch, {"lists": 0.95, "chat": 0.03}, raw=_call("add_to_list", inner="item:<escape>x<escape>"))
    d = rts.decide("invented", VEC)
    assert d["tool"] == "add_to_list" and d["domain"] == "lists" and d["path"] == "shortcut"
    assert d["args"] == {"item": "x"} and d["policy"] == "agree" and d["gated"] is False
    assert calls == [rts.build_agree_grammar(rts.AGREE_AREA_TOOLS["lists"], chat=False)]
    assert "chat" not in calls[0] and "<unused20>" not in calls[0]


def test_shortcut_accepts_unrendered_routing_token(monkeypatch):
    # llama-server may not render special tokens into content: the grammar already forced the token
    _agree(monkeypatch, {"lists": 0.95}, raw="call:show_list{list_type:<escape>shopping<escape>}")
    d = rts.decide("invented", VEC)
    assert d["tool"] == "show_list" and d["path"] == "shortcut"


def test_agreement_path_acts(monkeypatch):
    calls = _agree(monkeypatch, {"calendar": 0.6, "reminders": 0.3}, raw=_call("show_calendar"))
    d = rts.decide("invented", VEC)
    assert d["tool"] == "show_calendar" and d["domain"] == "calendar" and d["path"] == "agree"
    assert calls == [rts.build_agree_grammar(list(rts.AGREE_TOOL_INDEX), chat=True)]


def test_disagreement_hands_back(monkeypatch):
    _agree(monkeypatch, {"calendar": 0.6, "reminders": 0.3}, raw=_call("add_reminder"))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["domain"] == "chat" and d["path"] == "handback"
    assert d["reason"] == "disagree" and d["candidate_tool"] == "add_reminder" and d["gated"] is False


def test_no_executor_wins_over_disagree(monkeypatch):
    # a new tool chosen OUTSIDE stage 1's top area reports no_executor (where an executor would help)
    _agree(monkeypatch, {"calendar": 0.6, "chat": 0.35}, raw=_call("web_search", inner="query:<escape>q<escape>"))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "no_executor" and d["candidate_tool"] == "web_search"


@pytest.mark.parametrize("raw", ["", "<unused20>", "  "])
def test_chat_choice_hands_back(monkeypatch, raw):
    _agree(monkeypatch, {"calendar": 0.6, "chat": 0.3}, raw=raw)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "s2_chat" and d["path"] == "handback"


def test_below_conf_hands_back_without_decode(monkeypatch):
    calls = _agree(monkeypatch, {"calendar": 0.35, "chat": 0.30, "reminders": 0.30}, raw=_call("show_calendar"))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "below_gate" and d["gated"] is True and d["tool"] is None and calls == []


def test_conf_at_gate_is_not_below_it(monkeypatch):
    # EXACTLY the 0.4 gate: calibrated probabilities pinned so a `<` → `<=` change is caught
    _agree(monkeypatch, {"calendar": 0.4}, raw=_call("show_calendar"))
    P = np.zeros(len(CLASSES))
    P[CLASSES.index("calendar")], P[CLASSES.index("chat")], P[CLASSES.index("reminders")] = 0.4, 0.3, 0.3
    monkeypatch.setattr(rts, "agree_proba", lambda head, cal, vec: P.copy())
    d = rts.decide("invented", VEC)
    assert d["head_conf"] == 0.4 and d["tool"] == "show_calendar"


def test_chat_top_hands_back_without_decode(monkeypatch):
    calls = _agree(monkeypatch, {"chat": 0.7, "calendar": 0.3}, raw=_call("show_calendar"))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "chat_top" and d["gated"] is True and d["tool"] is None and calls == []


def test_routing_token_name_mismatch_hands_back(monkeypatch):
    _agree(monkeypatch, {"calendar": 0.6, "chat": 0.35}, raw=_call("show_calendar", k=3))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "token_mismatch"


@pytest.mark.parametrize("probs,raw,cand,decoded", [
    ({"alarms": 0.95}, "", "alarm", False),                                        # shortcut, single no-exec tool
    ({"lookups": 0.6, "chat": 0.3}, _call("web_search", inner="query:<escape>q<escape>"), "web_search", True),
    ({"memory": 0.95}, _call("memory_retire"), "memory_retire", True),            # shortcut in an executable area
    ({"messages": 0.6, "chat": 0.35}, _call("send_message"), "send_message", True),
    ({"routines": 0.95}, "", "routine", False),
])
def test_tool_without_executor_hands_back(monkeypatch, probs, raw, cand, decoded):
    calls = _agree(monkeypatch, probs, raw=raw)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["domain"] == "chat" and d["path"] == "handback"
    assert d["reason"] == "no_executor" and d["candidate_tool"] == cand
    assert bool(calls) is decoded


def test_memory_shortcut_executable_tool_acts(monkeypatch):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("recall_memory", inner="query:<escape>q<escape>"))
    d = rts.decide("invented", VEC)
    assert d["tool"] == "recall_memory" and d["domain"] == "memory" and d["args"] == {"query": "q"}


@pytest.mark.parametrize("exc", [socket.timeout("timed out"), OSError("connection refused"), KeyError("choices")])
def test_sidecar_failure_returns_none(monkeypatch, exc):
    _agree(monkeypatch, {"calendar": 0.6}, raises=exc)
    assert rts.decide("invented", VEC) is None


@pytest.mark.parametrize("probs,raw", [
    ({"calendar": 0.6, "chat": 0.35}, "call:show_calendar{"),             # unterminated
    ({"calendar": 0.6, "chat": 0.35}, "nonsense output"),
    ({"calendar": 0.6, "chat": 0.35}, "call:not_a_tool{}"),
    ({"lists": 0.95}, ""),                                  # shortcut grammar has no chat: empty = malformed
    ({"lists": 0.95}, _call("show_calendar")),              # outside the restricted area
])
def test_malformed_output_hands_back(monkeypatch, probs, raw):
    _agree(monkeypatch, probs, raw=raw)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["path"] == "handback" and d["reason"] == "malformed"


def test_agree_head_load_failure_returns_none(monkeypatch):
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    monkeypatch.setattr(rts, "_AGREE", None)
    monkeypatch.setattr(rts, "_AGREE_FAILED", True)
    assert rts.decide("invented", VEC) is None


def test_head_verdict_is_policy_independent(monkeypatch):
    z = np.load(PARITY)
    v = z["vectors"][1].astype(np.float32)
    want = rts.head_verdict(v)
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    assert rts.head_verdict(v) == want and want["domain"] in rts.DOMAIN_TOOLS


# ── agree: grammar ────────────────────────────────────────────────────────────
SHORTCUT_MEMORY = "\n".join([
    "root ::= t1 | t18 | t19 | t22",
    't1 ::= "<unused1>" "<start_function_call>call:recall_memory" "{" inner "}" "<end_function_call>"',
    't18 ::= "<unused18>" "<start_function_call>call:remember_fact" "{" inner "}" "<end_function_call>"',
    't19 ::= "<unused19>" "<start_function_call>call:remember_emotional_moment" "{" inner "}" "<end_function_call>"',
    't22 ::= "<unused22>" "<start_function_call>call:memory_retire" "{" inner "}" "<end_function_call>"',
    "inner ::= [^{}]*",
])


def test_agree_grammars_pinned():
    assert rts.build_agree_grammar(rts.AGREE_AREA_TOOLS["memory"], chat=False) == SHORTCUT_MEMORY
    full = rts.build_agree_grammar(list(rts.AGREE_TOOL_INDEX), chat=True)
    lines = full.splitlines()
    assert lines[0] == "root ::= chat | " + " | ".join(f"t{k}" for k in sorted(rts.AGREE_TOOL_INDEX.values()))
    assert lines[1] == 'chat ::= "<unused20>"' and lines[-1] == "inner ::= [^{}]*"
    assert len(lines) == 2 + 25 + 1
    for name, k in rts.AGREE_TOOL_INDEX.items():   # token and name forced together, token first, mandatory
        assert f't{k} ::= "<unused{k}>" "<start_function_call>call:{name}" "{{" inner "}}" "<end_function_call>"' \
            in lines
    assert "prefix" not in full and "?" not in full
    assert hashlib.sha256(full.encode()).hexdigest()[:16] == "93dcc0cc85da4aab"


def test_agree_grammar_keeps_inner_brace_free():
    for chat, tools in ((True, list(rts.AGREE_TOOL_INDEX)), (False, rts.AGREE_AREA_TOOLS["lists"])):
        inner = [x for x in rts.build_agree_grammar(tools, chat=chat).splitlines() if x.startswith("inner ::=")]
        assert inner == ["inner ::= [^{}]*"]
    # the coupled regex: a brace-free payload parses whole
    assert rts.parse_call(_call("set_timer", inner="minutes:5,label:<escape>tea<escape>")) == \
        ("set_timer", {"minutes": 5, "label": "tea"})


def test_tool_maps_consistent():
    assert sorted(rts.AGREE_TOOL_INDEX.values()) == [k for k in range(26) if k != rts.AGREE_CHAT_INDEX]
    for t, d in rts.TOOL_DOMAIN.items():               # legacy tools: same index range, same area
        assert rts.AGREE_TOOL_INDEX[t] < 20 and rts.AGREE_TOOL_AREA[t] == d
    assert set(rts.AGREE_NO_EXECUTOR) == set(rts.AGREE_TOOL_INDEX) - set(rts.TOOL_ARGS)
    # every area an agree decision can ACT in is a domain the callers already know
    acting = {rts.AGREE_TOOL_AREA[t] for t in rts.AGREE_TOOL_INDEX if t not in rts.AGREE_NO_EXECUTOR}
    assert acting <= set(rts.DOMAIN_TOOLS)


# ── agree: the committed head ─────────────────────────────────────────────────
def test_committed_agree_head_loads_and_matches_lab_formula(monkeypatch):
    monkeypatch.setattr(rts, "_AGREE", None)
    monkeypatch.setattr(rts, "_AGREE_FAILED", False)
    head, cal = rts._ensure_agree()
    assert cal["classes"] == CLASSES and cal["temperature"] > 0 and set(cal["floors"]) == set(FLOORS)
    rng = np.random.default_rng(7)
    for _ in range(20):
        v = rng.standard_normal(384).astype(np.float32)
        v /= np.linalg.norm(v)
        p = head.predict_proba(v.reshape(1, -1)).astype(np.float64)       # e2e_sweep2.stage1_probs, inline
        z = np.log(np.clip(p, 1e-12, 1)) / cal["temperature"]
        z -= z.max(1, keepdims=True)
        want = np.exp(z) / np.exp(z).sum(1, keepdims=True)
        assert np.max(np.abs(rts.agree_proba(head, cal, v) - want[0])) < 1e-12


def test_agree_numpy_export_matches_joblib():
    pytest.importorskip("sklearn")
    joblib = pytest.importorskip("joblib")
    est = joblib.load(MODELS / "router_head_agree.joblib")
    head = router_heads_numpy.load_npz(str(MODELS / "router_head_agree.joblib"))
    rng = np.random.default_rng(11)
    X = rng.standard_normal((500, 384)).astype(np.float32)
    X /= np.linalg.norm(X, axis=1, keepdims=True)
    assert list(head.classes_) == [str(c) for c in est.classes_]
    assert np.max(np.abs(head.predict_proba(X) - est.predict_proba(X))) <= 1e-5


# ── manifest ──────────────────────────────────────────────────────────────────
def _verifier():
    spec = importlib.util.spec_from_file_location(
        "verify_router_manifest_t", REPO / "scripts" / "maintenance" / "verify_router_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_manifest_matches_committed_head_files():
    assert _verifier().check() == []


def test_manifest_flipped_byte_fails(tmp_path):
    vm = _verifier()
    man = MODELS / "router_manifest.json"
    shutil.copy(man, tmp_path / man.name)
    for f in MODELS.glob("router_head_agree.*"):
        shutil.copy(f, tmp_path / f.name)
    assert vm.check(tmp_path / man.name) == []
    npz = tmp_path / "router_head_agree.npz"
    b = bytearray(npz.read_bytes())
    b[len(b) // 2] ^= 0x01
    npz.write_bytes(bytes(b))
    problems = vm.check(tmp_path / man.name)
    assert len(problems) == 1 and "router_head_agree.npz sha256" in problems[0]


def test_manifest_gguf_check(tmp_path):
    vm = _verifier()
    man = json.loads((MODELS / "router_manifest.json").read_text())
    fake = tmp_path / man["gguf"]["file"]
    fake.write_bytes(b"\0" * 16)
    problems = vm.check(gguf=str(fake))
    assert problems and "bytes" in problems[-1]
    other = tmp_path / "functiongemma-other-Q8_0.gguf"
    other.write_bytes(b"\0")
    assert "name" in vm.check(gguf=str(other))[-1]
    assert vm.main(["--gguf", str(other)]) == 1


# ── agree: retire guard (a maybe-forget never becomes a memory act) ─────────
def test_retire_guard_fires_on_shortcut_path(monkeypatch):
    calls = _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact", inner="fact:<escape>x<escape>"),
                   first=_first("remember_fact", retire_gap=1.0))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["path"] == "handback" and d["reason"] == "retire_near"
    assert d["candidate_tool"] == "remember_fact" and d["retire_gap"] == pytest.approx(1.0)
    assert len(calls) == 1 and len(calls.second) == 1


def test_retire_guard_fires_on_agreement_path(monkeypatch):
    calls = _agree(monkeypatch, {"memory": 0.6, "chat": 0.35}, raw=_call("remember_emotional_moment"),
                   first=_first("remember_emotional_moment", retire_gap=2.0))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "retire_near" and d["candidate_tool"] == "remember_emotional_moment"
    assert "chat ::=" in calls[0]                       # it was the agreement (unrestricted) grammar


def test_retire_guard_covers_recall_memory(monkeypatch):
    # recall_memory dispatches to the same memory expert, which can store or forget: guarded too
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("recall_memory"), first=_first("recall_memory", retire_gap=0.1))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "retire_near" and d["candidate_tool"] == "recall_memory"


@pytest.mark.parametrize("path_probs", [{"memory": 0.95}, {"memory": 0.6, "chat": 0.35}])
def test_retire_guard_quiet_when_retire_far_below(monkeypatch, path_probs):
    _agree(monkeypatch, path_probs, raw=_call("remember_fact", inner="fact:<escape>x<escape>"),
           first=_first("remember_fact", retire_gap=rts.AGREE_RETIRE_MARGIN + 0.5))
    d = rts.decide("invented", VEC)
    assert d["tool"] == "remember_fact" and d["args"] == {"fact": "x"}
    assert d["retire_gap"] == pytest.approx(rts.AGREE_RETIRE_MARGIN + 0.5)   # logged for re-tuning


def test_retire_guard_absent_from_a_complete_list(monkeypatch):
    # memory_retire not among a COMPLETE top-20: the lowest listed one bounds the gap
    n = rts.AGREE_TOP_LOGPROBS - 1
    far = _first("remember_fact", with_retire=False, extra=(-12.0,) * n)
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=far)
    assert rts.decide("invented", VEC)["tool"] == "remember_fact"
    near = _first("remember_fact", with_retire=False, extra=(-1.0,) * n)
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=near)
    assert rts.decide("invented", VEC)["reason"] == "retire_near"


@pytest.mark.parametrize("listed", [2, rts.AGREE_TOP_LOGPROBS - 1])
def test_short_list_without_retire_hands_back(monkeypatch, listed):
    """Fewer entries than requested and retire absent: its real score is unknown, never a far bound."""
    first = _first("remember_fact", with_retire=False, extra=(-30.0,) * (listed - 1))
    assert len(first["top_logprobs"]) == listed
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=first)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "retire_unknown" and d["retire_problem"] == "short_logprobs"


@pytest.mark.parametrize("gap,acts", [(1.0, False), (9.0, True)])
def test_short_list_with_retire_uses_its_real_score(monkeypatch, gap, acts):
    first = _first("remember_fact", retire_gap=gap)          # two entries: winner + retire
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=first)
    d = rts.decide("invented", VEC)
    assert (d["tool"] == "remember_fact") is acts and (acts or d["reason"] == "retire_near")


def test_non_memory_winner_makes_exactly_one_call(monkeypatch):
    calls = _agree(monkeypatch, {"lists": 0.95}, raw=_call("add_to_list", inner="item:<escape>x<escape>"))
    assert rts.decide("invented", VEC)["tool"] == "add_to_list"
    assert len(calls) == 1 and calls.second == []
    assert "retire_gap" not in rts.decide("invented", VEC)


@pytest.mark.parametrize("first", [None, {"id": 1, "top_logprobs": []},
                                   {"id": 24, "top_logprobs": [{"id": 9, "logprob": -0.1}]}])
def test_retire_guard_unusable_answer_hands_back(monkeypatch, first):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=first)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "retire_unknown" and d["retire_problem"] == "no_logprobs"


@pytest.mark.parametrize("exc", [socket.timeout("timed out"), OSError("connection refused"), KeyError("choices")])
def test_retire_guard_second_call_failure_hands_back(monkeypatch, exc):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), second_raises=exc)
    d = rts.decide("invented", VEC)
    assert d is not None and d["tool"] is None and d["reason"] == "retire_unknown"
    assert d["retire_problem"] == type(exc).__name__ and d["candidate_tool"] == "remember_fact"


class _Clock:
    """A controlled perf_counter: the stubs advance it to spend the budget."""

    def __init__(self):
        self.now = 1000.0

    def perf_counter(self):
        return self.now


def _clocked(monkeypatch, probs, raw, head_s=0.0, decode_s=0.0, budget="1.5"):
    calls = _agree(monkeypatch, probs, raw=raw)
    clock = _Clock()
    monkeypatch.setattr(rts, "time", types.SimpleNamespace(perf_counter=clock.perf_counter))
    monkeypatch.setenv("ZOE_ROUTER_TWO_STAGE_TIMEOUT_S", budget)
    loaded = rts._AGREE

    def load():                       # the head load (or a wait on its lock) spends the clock
        clock.now += head_s
        return loaded

    monkeypatch.setattr(rts, "_ensure_agree", load)
    decode = rts._post_sidecar

    def slow_decode(text, grammar, timeout=None):
        out = decode(text, grammar, timeout=timeout)
        clock.now += decode_s
        return out

    monkeypatch.setattr(rts, "_post_sidecar", slow_decode)
    return calls


def test_budget_head_load_leaves_the_decode_the_remainder(monkeypatch):
    calls = _clocked(monkeypatch, {"lists": 0.95}, _call("add_to_list"), head_s=1.3)
    assert rts.decide("invented", VEC)["tool"] == "add_to_list"
    assert calls.decode_timeouts == [pytest.approx(0.2)]


def test_budget_decode_spends_the_rest_memory_winner_hands_back_without_second_call(monkeypatch):
    calls = _clocked(monkeypatch, {"memory": 0.95}, _call("remember_fact"), head_s=0.1, decode_s=1.39)
    d = rts.decide("invented", VEC)
    assert d["reason"] == "retire_unknown" and d["retire_problem"] == "no_time" and calls.second == []
    assert calls.decode_timeouts == [pytest.approx(1.4)]


def test_budget_second_call_gets_what_is_left_after_the_decode(monkeypatch):
    calls = _clocked(monkeypatch, {"memory": 0.95}, _call("remember_fact"), head_s=0.2, decode_s=0.5)
    assert rts.decide("invented", VEC)["tool"] == "remember_fact"
    assert calls.second == [pytest.approx(0.8)]


def test_budget_spent_by_the_head_load_returns_none_without_a_call(monkeypatch):
    calls = _clocked(monkeypatch, {"lists": 0.95}, _call("add_to_list"), head_s=1.5)
    assert rts.decide("invented", VEC) is None and list(calls) == [] and calls.second == []


@pytest.mark.parametrize("budget", ["nan", "inf", "-1", "0"])
def test_unusable_budget_returns_none(monkeypatch, budget):
    calls = _clocked(monkeypatch, {"lists": 0.95}, _call("add_to_list"), budget=budget)
    assert rts.decide("invented", VEC) is None and list(calls) == []


# ── non-finite / malformed logprobs never act ─────────────────────────────────
_NONFINITE = [float("nan"), float("inf"), float("-inf")]
_WIN = rts.AGREE_TOOL_INDEX["remember_fact"] + rts.AGREE_TOKEN_ID_BASE
_RET = rts.AGREE_TOOL_INDEX["memory_retire"] + rts.AGREE_TOKEN_ID_BASE


def _entry(win_lp, ret_lp, extra=()):
    return {"id": _WIN, "logprob": -0.1,
            "top_logprobs": [{"id": _WIN, "logprob": win_lp}, {"id": _RET, "logprob": ret_lp}, *extra]}


@pytest.mark.parametrize("win_lp,ret_lp", [(x, -9.0) for x in _NONFINITE] + [(-0.1, x) for x in _NONFINITE]
                         + [(x, y) for x in _NONFINITE for y in _NONFINITE])
def test_non_finite_logprobs_hand_back(monkeypatch, win_lp, ret_lp):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=_entry(win_lp, ret_lp))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "retire_unknown" and d["retire_problem"] == "bad_logprobs"


@pytest.mark.parametrize("bad", ["not a dict", {"id": "24", "logprob": -1.0}, {"id": True, "logprob": -1.0},
                                 {"id": 99, "logprob": "-1.0"}, {"id": 99}, {"logprob": -1.0}])
def test_malformed_entry_hands_back(monkeypatch, bad):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=_entry(-0.1, -9.0, extra=(bad,)))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "retire_unknown" and d["retire_problem"] == "bad_logprobs"


def test_repeated_token_ids_hand_back(monkeypatch):
    """Twenty copies of the winner (retire missing) would pass the completeness check: a repeated id is unusable."""
    first = {"id": _WIN, "logprob": -0.1,
             "top_logprobs": [{"id": _WIN, "logprob": -0.1}] * rts.AGREE_TOP_LOGPROBS}
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=first)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "retire_unknown" and d["retire_problem"] == "bad_logprobs"


def test_budget_decode_answering_late_hands_back(monkeypatch):
    calls = _clocked(monkeypatch, {"lists": 0.95}, _call("add_to_list"), head_s=0.1, decode_s=2.0)
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["path"] == "handback" and d["reason"] == "no_time" and calls.second == []


def test_budget_guard_call_answering_late_hands_back(monkeypatch):
    calls = _clocked(monkeypatch, {"memory": 0.95}, _call("remember_fact"), head_s=0.1, decode_s=0.4)
    clock_fn = rts.time.perf_counter
    t_end = {"v": None}

    def late_second(text, timeout):
        calls.second.append(timeout)
        t_end["v"] = clock_fn() + 5.0
        return _first("remember_fact", retire_gap=20.0)          # far: it would act if the deadline were ignored

    monkeypatch.setattr(rts, "_first_token_logprobs", late_second)
    monkeypatch.setattr(rts, "time", types.SimpleNamespace(
        perf_counter=lambda: t_end["v"] if t_end["v"] is not None else clock_fn()))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "retire_unknown" and d["retire_problem"] == "no_time"
    assert len(calls.second) == 1


def test_top_list_not_a_list_hands_back(monkeypatch):
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"),
           first={"id": _WIN, "logprob": -0.1, "top_logprobs": {"id": _WIN, "logprob": -0.1}})
    assert rts.decide("invented", VEC)["retire_problem"] == "no_logprobs"


def test_margin_edge_hands_back_at_exactly_the_margin(monkeypatch):
    m = rts.AGREE_RETIRE_MARGIN
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=_entry(-0.5, -0.5 - m))
    d = rts.decide("invented", VEC)
    assert d["reason"] == "retire_near" and d["retire_gap"] == m
    _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"), first=_entry(-0.5, -0.5 - m - 0.001))
    assert rts.decide("invented", VEC)["tool"] == "remember_fact"


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_stage1_probabilities_hand_back(monkeypatch, bad):
    calls = _agree(monkeypatch, {"memory": 0.95}, raw=_call("remember_fact"))
    head, cal = rts._AGREE

    class _BadHead:
        classes_ = head.classes_

        def predict_proba(self, X):
            p = head.predict_proba(X).copy()
            p[0, 0] = bad
            return p

    monkeypatch.setattr(rts, "_AGREE", (_BadHead(), cal))
    d = rts.decide("invented", VEC)
    assert d["tool"] is None and d["reason"] == "bad_scores" and d["gated"] is True and list(calls) == []


def test_non_finite_calibration_refused_at_load(monkeypatch, tmp_path):
    for k in ("router_head_agree.npz", "router_head_agree.json", "router_head_agree.joblib"):
        shutil.copy(MODELS / k, tmp_path / k)
    meta = json.loads((tmp_path / "router_head_agree.json").read_text())
    meta["calibration"]["temperature"] = float("nan")
    (tmp_path / "router_head_agree.json").write_text(json.dumps(meta))
    monkeypatch.setattr(rts, "_agree_head_path", lambda: str(tmp_path / "router_head_agree.joblib"))
    monkeypatch.setattr(rts, "_AGREE", None)
    monkeypatch.setattr(rts, "_AGREE_FAILED", False)
    assert rts._ensure_agree() is None and rts._AGREE_FAILED is True


def test_retire_guard_constants():
    assert rts.AGREE_RETIRE_GUARDED == frozenset({"recall_memory", "remember_fact", "remember_emotional_moment"})
    assert rts.AGREE_RETIRE_GUARDED == {t for t in rts.AGREE_AREA_TOOLS["memory"] if t not in rts.AGREE_NO_EXECUTOR}
    assert rts.AGREE_RETIRE_MARGIN == 4.0 and rts.AGREE_TOP_LOGPROBS == 20 and rts.AGREE_TOKEN_ID_BASE == 6
    man = json.loads((MODELS / "router_manifest.json").read_text())
    assert man["tool_map"]["token_id_base"] == rts.AGREE_TOKEN_ID_BASE


# ── the request on the wire ───────────────────────────────────────────────────
class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _wire(monkeypatch, body):
    sent = []

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode()))
        return _Resp(body)

    monkeypatch.setattr(rts.urllib.request, "urlopen", urlopen)
    return sent


LEGACY_KEYS = ["grammar", "max_tokens", "messages", "model", "stop", "temperature"]


def test_legacy_payload_unchanged(monkeypatch):
    sent = _wire(monkeypatch, {"choices": [{"message": {"content": "call:get_time{}"}}]})
    assert rts._post_sidecar("invented", "root ::= chat") == "call:get_time{}"
    assert sorted(sent[0]) == LEGACY_KEYS
    assert sent[0] == {"model": "functiongemma", "temperature": 0, "max_tokens": 64,
                       "stop": ["<end_function_call>"], "grammar": "root ::= chat",
                       "messages": [{"role": "system", "content": rts.SYSTEM_PROMPT},
                                    {"role": "user", "content": "invented"}]}


def test_legacy_decide_sends_legacy_payload(monkeypatch):
    sent = _wire(monkeypatch, {"choices": [{"message": {"content": ""}}]})
    z = np.load(PARITY)
    for v in z["vectors"][:20]:
        rts.decide("invented", v.astype(np.float32))
    assert sent and all(sorted(p) == LEGACY_KEYS for p in sent)


def test_agree_decode_sends_the_legacy_body(monkeypatch):
    """The agree decode is the legacy request (no logprobs); only a memory winner adds the short call."""
    sent = _wire(monkeypatch, {"choices": [{"message": {"content": "call:add_to_list{}"}}]})
    _agree(monkeypatch, {"lists": 0.95})
    monkeypatch.setattr(rts, "_post_sidecar", _REAL_POST)
    monkeypatch.setattr(rts, "_first_token_logprobs", _REAL_FIRST)
    assert rts.decide("invented", VEC)["tool"] == "add_to_list"
    assert len(sent) == 1 and sorted(sent[0]) == LEGACY_KEYS


def test_memory_winner_second_request_shape(monkeypatch):
    entry = {"id": 24, "token": "", "logprob": -0.1,
             "top_logprobs": [{"id": 24, "token": "", "logprob": -0.1}, {"id": 28, "token": "", "logprob": -9.0}]}
    bodies = [{"choices": [{"message": {"content": "call:remember_fact{}"}}]},
              {"choices": [{"message": {"content": ""}, "logprobs": {"content": [entry]}}]}]
    sent, timeouts = [], []

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data.decode()))
        timeouts.append(timeout)
        return _Resp(bodies[len(sent) - 1])

    monkeypatch.setattr(rts.urllib.request, "urlopen", urlopen)
    _agree(monkeypatch, {"memory": 0.95})
    monkeypatch.setattr(rts, "_post_sidecar", _REAL_POST)
    monkeypatch.setattr(rts, "_first_token_logprobs", _REAL_FIRST)
    d = rts.decide("invented", VEC)
    assert d["tool"] == "remember_fact" and d["retire_gap"] == pytest.approx(8.9)
    assert len(sent) == 2 and sorted(sent[0]) == LEGACY_KEYS
    assert sent[1] == {"model": "functiongemma", "temperature": 0, "max_tokens": 1,
                       "messages": sent[0]["messages"], "logprobs": True, "top_logprobs": 20}
    assert timeouts[1] < timeouts[0]                    # the rest of the one budget
