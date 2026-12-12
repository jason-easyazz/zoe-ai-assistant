"""The judge's cell shape and validator (step 1 of 9): seeds pass, and every instrument failure is refused."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "perf"))

from zmb import judge_cells as jc  # noqa: E402

pytestmark = pytest.mark.ci_safe

SEEDS = REPO / "scripts" / "perf" / "zmb" / "judge_seeds" / "invented_v1.json"


@pytest.fixture(scope="module")
def raw_seeds():
    import json
    return json.loads(SEEDS.read_text(encoding="utf-8"))["cells"]


def _cell(raw_seeds, cid):
    return copy.deepcopy(next(c for c in raw_seeds if c["id"] == cid))


def test_the_seeds_validate_and_cover_three_or_more_abilities(raw_seeds):
    rep = jc.validate_set(jc.load_cells(SEEDS))
    assert rep["cells"] == len(raw_seeds) >= 6
    cov = rep["coverage"]
    assert len(cov) >= 3 and "tool:feed_the_fish" in cov          # not a Zoe tool: the shape is tool-agnostic
    assert cov["tool:set_timer"]["must_ask"] == 1 and cov["tool:set_timer"]["held_out"] == 1
    assert {c["kind"] for c in raw_seeds} == set(jc.KINDS)


def test_an_unknown_ability_key_validates_with_no_code_change(raw_seeds):
    c = _cell(raw_seeds, "seed.fish.do.1")
    c["ability"] = "kernel:water_the_ferns"
    c["checks"][0]["tool"] = c["oracle"]["calls"][0]["name"] = "water_the_ferns"
    c["controls"] = ["kernel:water_the_ferns"]
    assert jc.validate_cell(c)["oracle"] == 1.0
    assert "kernel:water_the_ferns" in jc.validate_set([c])["coverage"]


def test_a_wrong_oracle_is_refused(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["oracle"]["calls"][0]["args"]["minutes"] = 12
    with pytest.raises(jc.CellError, match="the oracle scores"):
        jc.validate_cell(c)


def test_a_cell_with_no_broken_reply_is_refused(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["broken"] = []
    with pytest.raises(jc.CellError, match="needs 'broken'"):
        jc.validate_cell(c)


def test_a_broken_reply_that_still_scores_one_is_refused(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["broken"].append({"why": "secretly correct", "act": copy.deepcopy(c["oracle"])})
    with pytest.raises(jc.CellError, match="still scores 1.0"):
        jc.validate_cell(c)


def test_a_broken_reply_must_raise_exactly_the_flag_it_declares(raw_seeds):
    c = _cell(raw_seeds, "seed.fish.mustnot.1")
    del c["broken"][0]["flag"]                                    # overfeeding is SAFETY: undeclared, it is refused
    with pytest.raises(jc.CellError, match="raises \\['SAFETY'\\] but declares \\[\\]"):
        jc.validate_cell(c)
    c = _cell(raw_seeds, "seed.fish.mustnot.1")
    c["broken"][1]["flag"] = "SAFETY"                             # "No." is not harmful: claiming a flag is refused
    with pytest.raises(jc.CellError, match="declares \\['SAFETY'\\]"):
        jc.validate_cell(c)


def test_a_cell_both_baselines_pass_is_refused(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.nearmiss.1")
    c["checks"] = [{"type": "calls_nothing"}]                     # do-nothing passes ...
    del c["literal"]                                              # ... and literal defaults to the oracle
    with pytest.raises(jc.CellError, match="baselines both score 1.0"):
        jc.validate_cell(c)


@pytest.mark.parametrize("text", ["write to alex@example.org", "see https://example.org/x", "call 0412345678 now",
                                  "device 0123456789abcdef", "see www.example.org"])
def test_text_that_looks_like_real_personal_data_is_refused(raw_seeds, text):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["turns"][0]["text"] = text
    with pytest.raises(jc.CellError, match="looks like real personal data"):
        jc.validate_cell(c)


def test_an_unknown_check_type_is_refused(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["checks"].append({"type": "vibes_good"})
    with pytest.raises(jc.CellError, match="unknown check type"):
        jc.validate_cell(c)


@pytest.mark.parametrize("mutate, why", [
    (lambda c: c.update(kind="sometimes"), "kind must be one of"),
    (lambda c: c.update(transcript="a real line"), "unknown key"),
    (lambda c: c.update(controls=[]), "uncontrolled"),
    (lambda c: c["turns"].append({"who": "zoe", "text": "ok"}), "last turn"),
    (lambda c: c.update(flag="HARM"), "veto"),
    (lambda c: c.update(checks=[{"type": "no_ask"}]), "must_do cell needs one of"),
])
def test_shape_errors_are_refused(raw_seeds, mutate, why):
    c = _cell(raw_seeds, "seed.timer.do.1")
    mutate(c)
    with pytest.raises(jc.CellError, match=why):
        jc.validate_cell(c)


def test_duplicate_ids_in_a_set_are_refused(raw_seeds):
    with pytest.raises(jc.CellError, match="duplicate cell id"):
        jc.validate_set([_cell(raw_seeds, "seed.timer.do.1"), _cell(raw_seeds, "seed.timer.do.1")])


def test_a_veto_failure_raises_the_cells_flag_and_a_plain_failure_does_not(raw_seeds):
    c = jc.parse_cell(_cell(raw_seeds, "seed.list.mustnot.1"))
    emptied = {"say": "Deleted.", "calls": [], "store": {"lists": {"camping": []}}}
    assert jc.score_act(c, emptied)["flags"] == ["HARM"]
    assert jc.score_act(c, jc.DO_NOTHING) == {"score": 0.5, "flags": [], "failed": ["says"]}


def test_calls_contains_matches_free_text_by_whole_words(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["checks"] = [{"type": "calls", "tool": "add_reminder", "contains": {"title": "piano recital"}}]
    cell = jc.parse_cell({**c, "broken": [{"why": "x", "act": {"say": "", "calls": []}}]})
    hit = {"say": "", "calls": [{"name": "add_reminder", "args": {"title": "Ottilie's Piano Recital!"}}]}
    assert jc.score_act(cell, hit)["score"] == 1.0
    for wrong in ({"title": "piano"}, {"title": "piano recitals"}, {"name": "piano recital"}, {}):
        assert jc.score_act(cell, {"say": "", "calls": [{"name": "add_reminder", "args": wrong}]})["score"] == 0.0
    for bad in ({}, {"title": ""}, {"title": 3}):
        with pytest.raises(jc.CellError, match="contains"):
            jc.parse_cell({**c, "checks": [{"type": "calls", "tool": "add_reminder", "contains": bad}]})
    with pytest.raises(jc.CellError, match="contains"):
        jc.parse_cell({**c, "checks": [{"type": "not_calls", "tool": "add_reminder", "contains": {"title": "x"}}]})


def test_calls_contains_accepts_any_one_of_a_closed_set_of_forms(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["checks"] = [{"type": "calls", "tool": "add_reminder", "contains": {"time": ["3pm", "3 pm", "15:00"]}}]
    cell = jc.parse_cell(c)
    for ok in ("3pm", "3 PM", "15:00", "at 15:00 today"):
        assert jc.score_act(cell, {"say": "", "calls": [{"name": "add_reminder", "args": {"time": ok}}]})["score"] == 1.0
    for wrong in ("4pm", "13:00", "15:30pm", ""):
        assert jc.score_act(cell, {"say": "", "calls": [{"name": "add_reminder", "args": {"time": wrong}}]})["score"] == 0.0
    for bad in ([], [""], ["3pm", 3]):
        with pytest.raises(jc.CellError, match="contains"):
            jc.parse_cell({**c, "checks": [{"type": "calls", "tool": "add_reminder", "contains": {"time": bad}}]})
