"""The judge's coverage rule (step 2 of 9): every discovered ability has must-do, must-not, must-ask and held-out cells,
or is on the shrink-only list of abilities that predate the rule."""
from __future__ import annotations

import copy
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

#: the size of ``_uncovered.json``. It only goes DOWN: when cells land, remove the entry and lower this with it. A swap
#: (one out, a new one in) keeps the size, so a reviewer still reads every added line; adding one is never allowed.
UNCOVERED_CEILING = 193


@pytest.fixture(scope="module")
def real():
    return ab.abilities(), jcov.load_real_cells(), jcov.load_uncovered()


def test_every_ability_has_cells(real):
    assert jcov.check(*real) == []


def test_the_list_only_shrinks(real):
    n = len(real[2])
    assert n <= UNCOVERED_CEILING, f"{jcov.UNCOVERED.name} grew to {n}: a new ability ships its own cells instead"
    assert n == UNCOVERED_CEILING, f"{jcov.UNCOVERED.name} shrank to {n}: lower UNCOVERED_CEILING to {n}"


def test_set_timer_is_fully_covered_by_valid_cells(real):
    row = jcov.coverage(real[0], real[1])["tool:set_timer"]
    assert row["missing"] == [] and min(row[k] for k in jcov.REQUIRED) >= 1
    assert all(jc.validate_cell(c)["oracle"] == 1.0 for c in real[1] if c.ability == "tool:set_timer")


def test_a_new_tool_without_cells_fails(real):
    reg = copy.deepcopy(self_model.registry())
    reg["tools"].append("boil_kettle")
    problems = jcov.check(ab.abilities(reg=reg), real[1], real[2])
    assert len(problems) == 1 and problems[0].startswith("(a) tool:boil_kettle")


def test_a_new_tool_with_its_cells_passes(real):
    reg = copy.deepcopy(self_model.registry())
    reg["tools"].append("boil_kettle")
    kettle = [jc.parse_cell({**json.loads(json.dumps(_raw(c))), "id": "k." + c.id, "ability": "tool:boil_kettle"})
              for c in real[1] if c.ability == "tool:set_timer"]
    assert jcov.check(ab.abilities(reg=reg), real[1] + kettle, real[2]) == []


def _raw(cell):
    return {"id": cell.id, "ability": cell.ability, "kind": cell.kind, "turns": list(cell.turns), "checks": list(cell.checks),
            "oracle": cell.oracle, "broken": list(cell.broken), "held_out": cell.held_out, "controls": list(cell.controls),
            **({"literal": cell.literal} if cell.literal is not None else {})}


def test_a_covered_ability_left_on_the_list_fails(real):
    problems = jcov.check(real[0], real[1], real[2] + ["tool:set_timer"])
    assert problems == [p for p in problems if p.startswith("(b) tool:set_timer")] and problems


def test_a_listed_ability_that_no_longer_exists_fails(real):
    problems = jcov.check(real[0], real[1], real[2] + ["tool:retired_gadget"])
    assert len(problems) == 1 and problems[0].startswith("(c) tool:retired_gadget")


def test_a_cell_for_an_ability_zoe_lacks_fails(real):
    stray = jc.parse_cell({**_raw(real[1][0]), "id": "stray.1", "ability": "tool:feed_the_fish"})
    problems = jcov.check(real[0], real[1] + [stray], real[2])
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
