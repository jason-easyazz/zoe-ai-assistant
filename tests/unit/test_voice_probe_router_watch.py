"""Router-promotion watch in the voice probe (docs/knowledge/router-promotion-2026-12.md).

Two numbers the landing session reads on a router replay, derived per pinned clip from the route labels the replay
records, against the owner label or else the baseline profile:
  * recall_memory_handed_back - expected router tool recall_memory, now no router tool
  * chat_now_tool             - expected plain chat (no tool, chat/absent router domain), now a router tool
Informational: they never change the probe's status, and they carry counts + clip ids only, never text.
Invented clip ids and labels; no corpus, no replay.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


vcc = _load("voice_clip_checks_rw", "scripts/maintenance/voice_clip_checks.py")
vrp = _load("voice_regression_probe_rw", "scripts/maintenance/voice_regression_probe.py")


def _lab(tool=None, domain=None, lane="brain"):
    return {"lane": lane, "tier": None, "domain": None, "intent": None, "router_domain": domain,
            "router_tool": tool, "tier0": None}


def _base(profile: dict) -> dict:
    return {"summary": {"clip_profile": {cid: {"verdict": v, "labels": lab} for cid, (v, lab) in profile.items()}}}


def _row(cid, tool=None, domain=None):
    return {"cid": cid, "verdict": "OK", "route": _lab(tool, domain)}


BASELINE = _base({
    "c-recall-1": ("OK", _lab("recall_memory", "memory", "fast")),
    "c-recall-2": ("OK", _lab("recall_memory", "memory", "fast")),
    "c-recall-3": ("OK", _lab("recall_memory", "memory", "fast")),
    "c-chat-1": ("OK", _lab(None, "chat")),
    "c-chat-2": ("OK", _lab(None, None)),
    "c-time": ("OK", _lab("get_time", "time", "fast")),
    "c-failed": ("CANT_DO", _lab("recall_memory", "memory")),      # not OK in baseline: no expectation
})
ROWS = [
    _row("c-recall-1"),                                   # handed back
    _row("c-recall-2", "recall_memory", "memory"),        # kept
    _row("c-recall-3", "remember_fact", "memory"),        # other tool
    _row("c-chat-1", "show_list", "lists"),               # chat now acting
    _row("c-chat-2"),                                     # chat stayed chat
    _row("c-time", "get_time", "time"),
    _row("c-failed"),
]


def _watch(rows=ROWS, baseline=BASELINE, owner=None, ids=None):
    return vcc.router_watch(rows, baseline, owner or {}, ids, lambda r: r["cid"])


def test_counts_from_baseline_labels():
    w = _watch()
    assert (w["recall_memory_expected"], w["recall_memory_handed_back"], w["recall_memory_other_tool"]) == (3, 1, 1)
    assert (w["chat_expected"], w["chat_now_tool"]) == (2, 1)
    assert w["handed_back_clips"] == ["c-recall-1"] and w["chat_now_tool_clips"] == ["c-chat-1"]
    assert w["unjudged"] == 1                              # the baseline CANT_DO clip
    assert set(w["meaning"]) == {"recall_memory_handed_back", "chat_now_tool", "basis"}


def test_control_unchanged_replay_counts_zero():
    """Negative control: replaying exactly the baseline's labels gives zero on both numbers."""
    same = [{"cid": cid, "verdict": "OK", "route": e["labels"]}
            for cid, e in BASELINE["summary"]["clip_profile"].items()]
    w = _watch(same)
    assert w["recall_memory_handed_back"] == 0 and w["chat_now_tool"] == 0 and w["recall_memory_expected"] == 3


def test_owner_label_overrides_baseline():
    owner = {"c-time": {"router_tool": "recall_memory", "lane": "fast"},
             "c-recall-1": {"router_tool": None, "router_domain": "chat"}}
    rows = [_row("c-time"), _row("c-recall-1", "people", "people")]
    w = _watch(rows, owner=owner, ids=["c-time", "c-recall-1"])
    assert w["recall_memory_handed_back"] == 1 and w["handed_back_clips"] == ["c-time"]
    assert w["chat_now_tool"] == 1 and w["chat_now_tool_clips"] == ["c-recall-1"]


def test_partial_owner_label_merges_per_field_with_the_baseline():
    """A label naming only router_domain keeps the baseline's router_tool (and vice versa), like check_clip."""
    owner = {"c-recall-2": {"router_domain": "memory"},          # tool omitted: still expected recall_memory
             "c-time": {"router_domain": None}}                  # tool omitted: still get_time, NOT chat
    rows = [_row("c-recall-2"), _row("c-time", "get_time", "time")]
    w = _watch(rows, owner=owner, ids=["c-recall-2", "c-time"])
    assert (w["recall_memory_expected"], w["recall_memory_handed_back"]) == (1, 1)
    assert w["handed_back_clips"] == ["c-recall-2"]
    assert (w["chat_expected"], w["chat_now_tool"]) == (0, 0)


def test_unlabelled_rows_and_missing_clips_are_unjudged():
    rows = [{"cid": "c-recall-1", "verdict": "OK"}]       # a legacy replay with no route labels
    w = _watch(rows, ids=["c-recall-1", "c-chat-1"])
    assert w["unjudged"] == 2 and w["recall_memory_expected"] == 0


def test_block_is_content_free():
    assert set(_watch()) == {"recall_memory_expected", "recall_memory_handed_back", "recall_memory_other_tool",
                             "chat_expected", "chat_now_tool", "unjudged", "handed_back_clips",
                             "chat_now_tool_clips", "meaning"}


def _corpus(tmp_path, names_bytes):
    """Invented clip files on disk -> {name: clip id} as the probe derives it (basename + size)."""
    ids = {}
    for name, n in names_bytes.items():
        (tmp_path / name).write_bytes(b"\0" * n)
        ids[name] = vrp.clip_id(name, n)
    return ids


def test_probe_block_derives_clip_ids_from_the_corpus(tmp_path):
    ids = _corpus(tmp_path, {"a.wav": 10, "b.wav": 20, "c.wav": 30, "d.wav": 40})
    base = _base({ids["a.wav"]: ("OK", _lab("recall_memory", "memory", "fast")),
                  ids["b.wav"]: ("OK", _lab(None, "chat")),
                  ids["c.wav"]: ("OK", _lab("get_time", "time", "fast")),
                  ids["d.wav"]: ("OK", _lab(None, "chat"))})
    base["summary"]["clip_ids"] = list(ids.values())
    rows = [{"file": "a.wav", "verdict": "OK", "route": _lab()},                       # recall handed back
            {"file": "b.wav", "verdict": "OK", "route": _lab("show_list", "lists")},   # chat now acting
            {"file": "c.wav", "verdict": "OK", "route": _lab("get_time", "time")},
            {"file": "gone.wav", "verdict": "OK", "route": _lab()}]                    # d.wav never replayed
    w = vrp.router_watch_block({"rows": rows}, base, {}, str(tmp_path))
    assert (w["recall_memory_expected"], w["recall_memory_handed_back"]) == (1, 1)
    assert (w["chat_expected"], w["chat_now_tool"]) == (1, 1)
    assert w["unjudged"] == 1 and w["handed_back_clips"] == [ids["a.wav"]]
    assert "recall_memory handed back 1/1" in vrp.router_watch_line(w)


def test_probe_block_line_and_empty_run():
    assert "recall_memory handed back 1/3" in vrp.router_watch_line(_watch())
    assert "n/a" in vrp.router_watch_line(None)
    assert vrp.router_watch_block({"rows": None}, None, {}, "/nonexistent")["unjudged"] == 0


def test_baseline_label_without_router_fields_is_unknown():
    """A baseline label that names no router field says nothing about the router: unjudged, never 'chat'."""
    lab = {"lane": "brain", "tier": None, "domain": None, "intent": None, "tier0": None}
    base = _base({"c-old": ("OK", lab)})
    w = _watch([_row("c-old", "show_list", "lists")], base, ids=["c-old"])
    assert w["unjudged"] == 1 and w["chat_expected"] == 0 and w["chat_now_tool"] == 0


@pytest.mark.parametrize("status", ["pass", "fail"])
def test_emit_result_carries_block_without_touching_status(tmp_path, status):
    args = SimpleNamespace(baseline=tmp_path / "b.json", results=tmp_path / "last.json",
                           trend=tmp_path / "t.jsonl", alert_after_non_pass=3)
    w = _watch()
    out = vrp.emit_result(args, status=status, summary=dict(vrp.EMPTY_SUMMARY), said_vs_did=[],
                          speed_deltas={}, baseline={}, reason="t", router_watch=w)
    assert out["status"] == status and out["router_watch"] == w
    assert json.loads((tmp_path / "last.json").read_text())["router_watch"]["chat_now_tool"] == 1
    out2 = vrp.emit_result(args, status=status, summary=dict(vrp.EMPTY_SUMMARY), said_vs_did=[],
                           speed_deltas={}, baseline={}, reason="t")
    assert out2["router_watch"] is None and out2["status"] == status


def test_replay_row_without_router_fields_is_unjudged():
    """A replay route dict that names no router field says nothing about the router: unjudged, never 'handed back'."""
    row = {"cid": "c-recall-1", "verdict": "OK", "route": {"lane": "brain", "tier": None, "domain": None,
                                                            "intent": None, "tier0": None}}
    w = _watch([row], ids=["c-recall-1"])
    assert w["unjudged"] == 1 and w["recall_memory_expected"] == 0 and w["recall_memory_handed_back"] == 0
