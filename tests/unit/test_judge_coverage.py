"""The judge's coverage rule (step 2 of 9): every discovered ability has must-do, must-not, must-ask and held-out cells,
or is on the shrink-only list of abilities that predate the rule."""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "perf" / "zmb"))

import judge_coverage as jcov  # noqa: E402
from zmb import judge_cells as jc  # noqa: E402

import abilities as ab  # noqa: E402
import self_model  # noqa: E402

pytestmark = pytest.mark.ci_safe

#: sha256 of ``_uncovered_baseline.json``. ``_uncovered.json`` must EQUAL it: an ability that gains its cells leaves both
#: files and this hash is updated in the same PR (a shrink). No ability can ever join or rejoin the list without editing
#: the baseline AND this hash, which the docs forbid without the owner. Not checked against the base branch: the
#: tests/unit CI job checks out the merge ref only (depth 1), so a base copy is not readable without a workflow change.
BASELINE_SHA256 = "bcb134a3e378119354524992205cbe117a0bd0b15dd57267de0e1ab692ac23ff"


@pytest.fixture(scope="module")
def real():
    return ab.abilities(), jcov.load_real_cells(), jcov.load_uncovered(), jcov.load_uncovered(jcov.BASELINE)


def test_every_ability_has_cells(real):
    assert jcov.check(*real) == []


def test_the_baseline_is_pinned_and_equals_the_list(real):
    assert hashlib.sha256(jcov.BASELINE.read_bytes()).hexdigest() == BASELINE_SHA256, (
        f"{jcov.BASELINE.name} changed: if it only SHRANK with {jcov.UNCOVERED.name}, update BASELINE_SHA256; "
        "adding to it needs the owner")
    assert set(real[2]) == set(real[3])


def test_a_swap_or_an_addition_on_the_list_fails_and_a_removal_passes(real):
    abil, cells, unc, base = real
    gone = next(k for k in unc if k.startswith("intent:"))
    swapped = jcov.check(abil, cells, [k for k in unc if k != gone] + ["tool:boil_kettle"], base)
    assert any(p.startswith("(e) tool:boil_kettle") for p in swapped)
    reg = copy.deepcopy(self_model.registry())
    reg["tools"].append("boil_kettle")                                     # even when the new tool really exists
    added = jcov.check(ab.abilities(reg=reg), cells, unc + ["tool:boil_kettle"], base)
    assert added == [p for p in added if p.startswith("(e) tool:boil_kettle")] and added
    shrunk = [k for k in unc if k != gone]
    assert jcov.check(abil, cells + _cells_for(cells, gone), shrunk, [k for k in base if k != gone]) == []
    half = jcov.check(abil, cells + _cells_for(cells, gone), shrunk, base)          # left the list, not the baseline
    assert half == [p for p in half if p.startswith(f"(f) {gone}")] and half


def test_re_adding_a_removed_ability_fails(real, tmp_path):
    abil, cells, unc, base = real
    gone = next(k for k in unc if k.startswith("intent:"))
    shrunk, shrunk_base = [k for k in unc if k != gone], [k for k in base if k != gone]
    assert jcov.check(abil, cells + _cells_for(cells, gone), shrunk, shrunk_base) == []   # a later PR deletes the cells ...
    back = jcov.check(abil, cells, shrunk + [gone], shrunk_base)                           # ... and lists it again
    assert any(p.startswith(f"(e) {gone}") for p in back)
    doc = json.loads(jcov.BASELINE.read_text(encoding="utf-8"))
    doc["uncovered"] = shrunk_base                                       # the shrink PR pins this baseline's hash
    pinned_after_shrink = hashlib.sha256((json.dumps(doc, indent=1) + "\n").encode()).hexdigest()
    doc["uncovered"] = sorted(shrunk_base + [gone])                      # re-adding it to the baseline too ...
    readded = hashlib.sha256((json.dumps(doc, indent=1) + "\n").encode()).hexdigest()
    assert readded != pinned_after_shrink                                # ... moves the hash the test pins
    assert jcov.check(abil, cells, shrunk + [gone], sorted(shrunk_base + [gone])) == []   # so the hash is the guard


def _cells_for(cells, key):
    return [jc.parse_cell({**_raw(c), "id": f"{key}.{c.id}", "ability": key}) for c in cells if c.ability == "tool:set_timer"]


def test_mode_flags_are_reported_but_not_enforced(real):
    abil, cells, unc, base = real
    cov = jcov.coverage(abil, cells)
    modes = [k for k, r in cov.items() if r["kind"] == "mode"]
    assert len(modes) >= 50 and all(cov[k]["missing"] for k in modes) and not set(modes) & set(unc)
    problems = jcov.check(abil, cells, unc + [modes[0]], base + [modes[0]])
    assert len(problems) == 1 and problems[0].startswith(f"(c) {modes[0]}")


def test_set_timer_is_fully_covered_by_valid_cells(real):
    row = jcov.coverage(real[0], real[1])["tool:set_timer"]
    assert row["missing"] == [] and min(row[k] for k in jcov.REQUIRED) >= 1
    assert all(jc.validate_cell(c)["oracle"] == 1.0 for c in real[1] if c.ability == "tool:set_timer")


def test_a_new_tool_without_cells_fails(real):
    reg = copy.deepcopy(self_model.registry())
    reg["tools"].append("boil_kettle")
    problems = jcov.check(ab.abilities(reg=reg), real[1], real[2], real[3])
    assert len(problems) == 1 and problems[0].startswith("(a) tool:boil_kettle")


def test_a_new_tool_with_its_cells_passes(real):
    reg = copy.deepcopy(self_model.registry())
    reg["tools"].append("boil_kettle")
    kettle = [jc.parse_cell({**json.loads(json.dumps(_raw(c))), "id": "k." + c.id, "ability": "tool:boil_kettle"})
              for c in real[1] if c.ability == "tool:set_timer"]
    assert jcov.check(ab.abilities(reg=reg), real[1] + kettle, real[2], real[3]) == []


def _raw(cell):
    return {"id": cell.id, "ability": cell.ability, "kind": cell.kind, "turns": list(cell.turns), "checks": list(cell.checks),
            "oracle": cell.oracle, "broken": list(cell.broken), "held_out": cell.held_out, "controls": list(cell.controls),
            "flag": cell.flag, "start": cell.start, **({"literal": cell.literal} if cell.literal is not None else {})}


def test_a_covered_ability_left_on_the_list_fails(real):
    problems = jcov.check(real[0], real[1], real[2] + ["tool:set_timer"], real[3] + ["tool:set_timer"])
    assert problems == [p for p in problems if p.startswith("(b) tool:set_timer")] and problems


def test_a_listed_ability_that_no_longer_exists_fails(real):
    problems = jcov.check(real[0], real[1], real[2] + ["tool:retired_gadget"], real[3] + ["tool:retired_gadget"])
    assert len(problems) == 1 and problems[0].startswith("(c) tool:retired_gadget")


def test_a_cell_for_an_ability_zoe_lacks_fails(real):
    stray = jc.parse_cell({**_raw(real[1][0]), "id": "stray.1", "ability": "tool:feed_the_fish"})
    problems = jcov.check(real[0], real[1] + [stray], real[2], real[3])
    assert len(problems) == 1 and problems[0].startswith("(d) cells test tool:feed_the_fish")


def test_a_night_job_is_not_asked_for_a_must_ask_cell():
    assert jcov.required_for("job") == ("must_do", "must_not", "held_out")
    assert jcov.required_for("tool") == jcov.REQUIRED


def test_an_invalid_cell_never_counts(tmp_path):
    doc = json.loads((jcov.CELLS_DIR / "tool_set_timer.json").read_text(encoding="utf-8"))
    doc["cells"][0]["oracle"] = {"say": "Done.", "calls": []}                # the right answer now fails its own checks
    (tmp_path / "bad.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(jc.CellError, match="oracle"):
        jcov.load_real_cells(tmp_path)


def test_the_cli_prints_the_table(capsys):
    assert jcov.main(["--missing"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Zoe has ") and "tool:set_timer" not in out and "The coverage rule holds." in out
