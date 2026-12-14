"""labs/router-90-campaign/measure_served.py --per-case writes no eval wording.

Tool argument VALUES can quote the utterance (a note's content, a memory query), so a per-case record keeps the decision's
structural fields and only the argument KEYS. Invented text only; nothing is measured or sent.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("numpy")
pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("measure_served_t", REPO / "labs" / "router-90-campaign" / "measure_served.py")
ms = importlib.util.module_from_spec(_SPEC)
sys.modules["measure_served_t"] = ms
_SPEC.loader.exec_module(ms)

WORDS = "remember that the purple kettle lives on the top shelf"


def _case(decision):
    return {"id": "v3-0001", "set": "v3", "tool": "create_note", "text": WORDS, "decision": decision}


def test_argument_values_never_reach_the_record():
    d = {"tool": "create_note", "domain": "notes", "path": "agree", "policy": "agree", "head_top": "notes",
         "head_conf": 0.91, "head_margin": 0.5, "gated": False, "ms": 321.0, "shortlist": ["notes"],
         "args": {"content": WORDS, "title": "purple kettle"}, "retire_gap": 7.25}
    rec = ms.per_case_record(_case(d))
    blob = json.dumps(rec)
    assert "purple" not in blob and "kettle" not in blob and "shelf" not in blob
    assert rec["decision"]["arg_keys"] == ["content", "title"] and rec["decision"]["n_args"] == 2
    assert "args" not in rec["decision"]
    assert {k: rec["decision"][k] for k in ("tool", "path", "head_conf", "retire_gap", "shortlist")} == \
        {"tool": "create_note", "path": "agree", "head_conf": 0.91, "retire_gap": 7.25, "shortlist": ["notes"]}


def test_unknown_decision_fields_are_dropped_and_a_failed_decision_stays_none():
    rec = ms.per_case_record(_case({"tool": None, "reason": "s2_chat", "raw": WORDS, "args": {}}))
    assert "raw" not in rec["decision"] and rec["decision"]["n_args"] == 0 and WORDS not in json.dumps(rec)
    assert ms.per_case_record(_case(None))["decision"] is None
