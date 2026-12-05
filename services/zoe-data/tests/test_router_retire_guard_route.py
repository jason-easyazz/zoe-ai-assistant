"""The retire guard end to end: semantic_router.route() → fast_tiers.resolve() → expert_dispatch.

The route dispatches by AREA: a memory-area decision enters expert_dispatch.dispatch("memory"), whose expert re-reads the
words and can STORE them or run forget_last (expert_dispatch.py store_fact), whichever memory tool stage 2 picked. So a
retire-ish turn on which stage 2 picks recall_memory with memory_retire inside AGREE_RETIRE_MARGIN must reach the brain
without the memory expert ever being entered. The control (margin ignored) shows the expert IS entered.

ZOE_ROUTER_HEAD=active, ZOE_ROUTER_POLICY=agree; the stage-1 head, the embedder and both sidecar calls are stubbed;
telegram channel (voice already defers the memory domain to the brain). Invented text only.
"""
from __future__ import annotations

import json
import time

import pytest

np = pytest.importorskip("numpy")
semantic_router = pytest.importorskip("semantic_router")
router_two_stage = pytest.importorskip("router_two_stage")
fast_tiers = pytest.importorskip("fast_tiers")
expert_dispatch = pytest.importorskip("expert_dispatch")

pytestmark = pytest.mark.ci_safe

rts = router_two_stage
TEXT = "that old thing about the blue bicycle is not true any more"
CLASSES = ["alarms", "calendar", "chat", "journal", "lists", "lookups", "memory", "messages", "music", "notes",
           "people", "reminders", "routines", "smart_home", "time", "timers", "weather"]


class _Head:
    classes_ = np.asarray(CLASSES)

    def predict_proba(self, X):
        p = np.full(len(CLASSES), 1e-6)
        p[CLASSES.index("memory")] = 0.95
        return (p / p.sum()).reshape(1, -1)


def _first(name, gap):
    cid = rts.AGREE_TOOL_INDEX[name] + rts.AGREE_TOKEN_ID_BASE
    rid = rts.AGREE_TOOL_INDEX["memory_retire"] + rts.AGREE_TOKEN_ID_BASE
    return {"id": cid, "logprob": -0.1, "top_logprobs": [{"id": cid, "logprob": -0.1},
                                                         {"id": rid, "logprob": -0.1 - gap}]}


@pytest.fixture
def house(monkeypatch, tmp_path):
    class _Model:
        def embed(self, texts):
            for _ in texts:
                yield np.ones(4, dtype=np.float32)

    labels = np.asarray(["calendar", "lists", "chat", "chat"])
    monkeypatch.setattr(semantic_router, "ROUTES", {"calendar": [], "lists": [], "chat": []})
    monkeypatch.setattr(semantic_router, "_MODEL", _Model())
    monkeypatch.setattr(semantic_router, "_MATRIX", np.eye(4, dtype=np.float32))
    monkeypatch.setattr(semantic_router, "_LABELS", labels)
    monkeypatch.setattr(semantic_router, "_DOM_IDX", {d: np.where(labels == d)[0] for d in ("calendar", "lists", "chat")})
    monkeypatch.setattr(semantic_router, "_EMBED_CACHE", None)
    monkeypatch.setattr(semantic_router, "_HEAD_LOG_PATH", str(tmp_path / "log.jsonl"))
    monkeypatch.setenv("ZOE_ROUTER_HEAD", "active")
    monkeypatch.setenv("ZOE_ROUTER_POLICY", "agree")
    monkeypatch.delenv("ZOE_ROUTER_SHADOW_TEXT", raising=False)
    cal = {"classes": CLASSES, "temperature": 1.0, "floors": {c: 0.9 for c in CLASSES if c != "chat"}, "margin": 0.0}
    monkeypatch.setattr(rts, "_AGREE", (_Head(), cal))
    monkeypatch.setattr(rts, "_AGREE_FAILED", False)
    monkeypatch.setattr(rts, "_post_sidecar",
                        lambda text, grammar, timeout=None: "<unused1><start_function_call>call:recall_memory{}<end_function_call>")
    monkeypatch.setattr(rts, "_first_token_logprobs", lambda text, timeout: _first("recall_memory", 1.0))

    entered: list = []

    async def dispatch(domain, text, ctx, *, write_ok=True):
        entered.append(domain)
        return expert_dispatch.DispatchResult(domain=domain, reply="(the memory expert answered)", intent="memory_expert")

    async def no(*a, **k):
        return None

    async def no_hop(*a, **k):
        return False

    monkeypatch.setattr(expert_dispatch, "dispatch", dispatch)
    monkeypatch.setattr(fast_tiers, "_tier0", no)
    monkeypatch.setattr(fast_tiers, "_hop_owns_turn", no_hop)
    import self_model

    monkeypatch.setattr(self_model, "tier", no)
    import reply_ledger

    monkeypatch.setattr(reply_ledger, "schedule", lambda *a, **k: False)    # no store is touched by this test
    return entered, tmp_path / "log.jsonl"


async def _turn():
    rr = semantic_router.route(TEXT)
    res = await fast_tiers.resolve(TEXT, "demo_user", "s", channel="telegram", router_decision=rr, phase="domain")
    return rr, res


async def test_recall_pick_near_retire_reaches_the_brain(house):
    entered, _ = house
    rr, res = await _turn()
    assert rr["two_stage"]["reason"] == "retire_near" and rr["two_stage"]["candidate_tool"] == "recall_memory"
    assert rr["routed"] == "chat" and res is None and entered == []      # brain; memory expert never entered


async def test_control_margin_ignored_enters_the_memory_expert(house, monkeypatch):
    entered, _ = house
    monkeypatch.setattr(rts, "AGREE_RETIRE_MARGIN", float("-inf"))
    rr, res = await _turn()
    assert rr["two_stage"]["tool"] == "recall_memory" and rr["routed"] == "memory"
    assert entered == ["memory"] and res is not None


async def test_far_retire_acts_and_enters_the_memory_expert(house, monkeypatch):
    entered, _ = house
    monkeypatch.setattr(rts, "_first_token_logprobs", lambda text, timeout: _first("recall_memory", 9.0))
    rr, _ = await _turn()
    assert rr["two_stage"]["retire_gap"] == pytest.approx(9.0) and entered == ["memory"]


def _records(path):
    deadline = time.time() + 2.5
    while time.time() < deadline:
        if path.exists() and path.read_text().strip():
            return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        time.sleep(0.02)
    return []


async def test_shadow_record_carries_candidate_and_gap_never_text(house):
    _, log = house
    await _turn()
    rec = _records(log)[-1]
    assert rec["candidate_tool"] == "recall_memory" and rec["retire_gap"] == pytest.approx(1.0)
    blob = json.dumps(rec)
    assert "bicycle" not in blob and TEXT not in blob and "utt_text" not in rec


def test_legacy_record_has_no_new_keys(monkeypatch, tmp_path):
    d = {"tool": "show_list", "domain": "lists", "args": {}, "shortlist": ["lists"], "head_top": "lists",
         "head_conf": 0.9, "gated": False, "ms": 1.0}
    rec = semantic_router._two_stage_rec("invented words", d, "active", "lists")
    assert "candidate_tool" not in rec and "retire_gap" not in rec
