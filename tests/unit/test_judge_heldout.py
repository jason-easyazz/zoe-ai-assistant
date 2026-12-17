"""The judge's held-out cells (step 3 of 9) are pinned: they live in their own files and cannot be edited silently.

Held-out cells are the part of the judge a proposer (a model writing a fix) must never see. If one could be edited in the
same PR as the fix it is meant to catch, it would stop being held out. So their bytes are pinned here: any edit to one, or
a new one, changes ``HELDOUT_SHA256`` and needs a deliberate update of this test (docs/knowledge/judge-cells.md).
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "perf"))
from zmb import judge_cells as jc  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
CELLS_DIR = REPO / "services" / "zoe-data" / "tests" / "cells"

pytestmark = pytest.mark.ci_safe

#: sha256 over every held-out cell, sorted by id (``digest``). Change it only when a held-out cell is deliberately added
#: or edited, never in the same PR as a fix the cell is meant to judge.
HELDOUT_SHA256 = "6e312a8534b8406cca783072a880d2791995cd712dda8ff4e632264625718f12"


def _files():
    return [p for p in sorted(CELLS_DIR.glob("*.json")) if not p.name.startswith("_")]


def _cells(path: Path) -> list:
    return json.loads(path.read_text(encoding="utf-8"))["cells"]


def digest(cells: list) -> str:
    canon = json.dumps(sorted(cells, key=lambda c: c["id"]), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _held() -> list:
    return [c for p in _files() for c in _cells(p) if c.get("held_out")]


def test_held_out_cells_live_only_in_their_own_files():
    for p in _files():
        flags = {bool(c.get("held_out")) for c in _cells(p)}
        if p.name.startswith("heldout_"):
            assert flags == {True}, f"{p.name}: every cell in a held-out file is marked held_out"
        else:
            assert flags <= {False}, f"{p.name}: a held-out cell belongs in a heldout_*.json file"


def test_the_held_out_cells_are_pinned():
    assert digest(_held()) == HELDOUT_SHA256, (
        "a held-out judge cell was added or edited: if that was deliberate (and not in the same PR as a fix it judges), "
        "update HELDOUT_SHA256")


def test_an_edit_to_one_held_out_cell_moves_the_digest():
    held = _held()
    edited = copy.deepcopy(held)
    edited[0]["turns"][-1]["text"] += "!"
    assert digest(edited) != digest(held) and digest(list(reversed(held))) == digest(held)


#: a held-out cell's household words may share at most this Jaccard fraction of word types with any open cell of its
#: ability (measured 2026-12-13: the highest real pair is 0.32; a light paraphrase of an open cell is 0.6-0.9).
MAX_WORD_OVERLAP = 0.4


def signature(cell: dict) -> tuple:
    """Kind plus the check set with its exact argument values; free text (``says`` phrases, ``contains`` phrases) is
    reduced to which slots are checked, so rewording an open cell keeps its signature."""
    out = []
    for chk in cell["checks"]:
        d = {k: v for k, v in chk.items() if k not in ("veto", "any", "contains")}
        if "contains" in chk:
            d["contains"] = sorted(chk["contains"])
        out.append(json.dumps(d, sort_keys=True))
    return cell["kind"], tuple(sorted(out))


def overlap(a: dict, b: dict) -> float:
    words = [{w for t in c["turns"] if t["who"] != "zoe" for w in jc.norm(t["text"]).split()} for c in (a, b)]
    return len(words[0] & words[1]) / max(1, len(words[0] | words[1]))


def copies(held: list, open_cells: list) -> list:
    """Held-out cells that repeat an open cell of their ability: the same kind and slots, or too many of its words."""
    bad = []
    for h in held:
        for o in (o for o in open_cells if o["ability"] == h["ability"]):
            if signature(h) == signature(o) or overlap(h, o) > MAX_WORD_OVERLAP:
                bad.append((h["id"], o["id"]))
    return bad


def _open() -> list:
    return [c for p in _files() for c in _cells(p) if not c.get("held_out")]


def test_every_tool_with_cells_has_a_held_out_cell_from_a_different_angle():
    held, open_cells = _held(), _open()
    assert {c["ability"] for c in open_cells if c["ability"].startswith("tool:")} <= {c["ability"] for c in held}
    assert copies(held, open_cells) == []


def test_a_paraphrase_of_an_open_cell_is_caught():
    open_cells = _open()
    base = next(c for c in open_cells if c["id"] == "set_timer.do.1")
    reworded = {**copy.deepcopy(base), "id": "x.1", "held_out": True,
                "turns": [{"who": "adult", "text": "Could you time twenty minutes, it's for a pie"}]}
    assert overlap(reworded, base) <= MAX_WORD_OVERLAP and copies([reworded], open_cells) == [("x.1", "set_timer.do.1")]
    same_words = {**copy.deepcopy(base), "id": "x.2", "held_out": True, "kind": "near_miss",
                  "checks": [{"type": "calls_nothing"}],
                  "turns": [{"who": "adult", "text": "Put a timer on for twenty minutes for the lasagne please"}]}
    assert signature(same_words) != signature(base) and ("x.2", "set_timer.do.1") in copies([same_words], open_cells)
    other_angle = {**copy.deepcopy(base), "id": "x.3", "held_out": True,
                   "checks": [{"type": "calls", "tool": "set_timer", "args": {"minutes": 3}}, {"type": "calls", "tool": "set_timer"}],
                   "turns": [{"who": "child", "text": "Three minutes on the toothbrush clock and another for the rinse"}]}
    assert copies([other_angle], open_cells) == []
