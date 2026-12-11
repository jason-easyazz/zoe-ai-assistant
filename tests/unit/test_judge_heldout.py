"""The judge's held-out cells (step 3 of 9) are pinned: they live in their own files and cannot be edited silently.

Held-out cells are the part of the judge a proposer (a model writing a fix) must never see. If one could be edited in the
same PR as the fix it is meant to catch, it would stop being held out. So their bytes are pinned here: any edit to one, or
a new one, changes ``HELDOUT_SHA256`` and needs a deliberate update of this test (docs/knowledge/judge-cells.md).
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CELLS_DIR = REPO / "services" / "zoe-data" / "tests" / "cells"

pytestmark = pytest.mark.ci_safe

#: sha256 over every held-out cell, sorted by id (``digest``). Change it only when a held-out cell is deliberately added
#: or edited, never in the same PR as a fix the cell is meant to judge.
HELDOUT_SHA256 = "14f48b2e3e1d2455255445a83365d882f048759ceec133c7fda33461348ed165"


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


def test_every_tool_with_cells_has_a_held_out_cell_that_is_not_a_copy():
    held = _held()
    open_cells = [c for c in (c for p in _files() for c in _cells(p)) if not c.get("held_out")]
    tools = {c["ability"] for c in open_cells if c["ability"].startswith("tool:")}
    assert tools <= {c["ability"] for c in held}
    open_texts = {t["text"].casefold() for c in open_cells for t in c["turns"]}
    copies = [c["id"] for c in held if any(t["text"].casefold() in open_texts for t in c["turns"] if t["who"] != "zoe")]
    assert not copies, f"held-out cells repeat an open cell's words: {copies}"
