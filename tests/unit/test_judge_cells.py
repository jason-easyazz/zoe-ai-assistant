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


@pytest.mark.parametrize("said, hhmm, same", [
    ("6", "06:00", True), ("6:30", "06:00", False), ("9:00", "09:00", True), ("19:00", "09:00", False),
    ("2pm", "14:00", True), ("12pm", "14:00", False), ("two", "14:00", True), ("half nine", "09:30", True),
    ("quarter to seven", "06:45", True), ("08:00", "20:00", False), ("8pm", "20:00", True), ("alarm for 6 called gym", "06:00", True),
])
def test_times_compares_whole_clock_values(said, hhmm, same):
    assert jc.same_time(said, hhmm) is same


def test_times_is_a_calls_option_and_all_conditions_hold_on_one_call(raw_seeds):
    c = _cell(raw_seeds, "seed.timer.do.1")
    c["checks"] = [{"type": "calls", "tool": "alarm", "contains": {"request": "tomorrow"}, "times": {"request": "06:30"}}]
    cell = jc.parse_cell(c)
    one = {"say": "", "calls": [{"name": "alarm", "args": {"request": "6:30 tomorrow"}}]}
    split = {"say": "", "calls": [{"name": "alarm", "args": {"request": "6:30 today"}}, {"name": "alarm", "args": {"request": "7 tomorrow"}}]}
    assert jc.score_act(cell, one)["score"] == 1.0 and jc.score_act(cell, split)["score"] == 0.0
    for bad in ({}, {"request": "6:30"}, {"request": "25:00"}):
        with pytest.raises(jc.CellError, match="times"):
            jc.parse_cell({**c, "checks": [{"type": "calls", "tool": "alarm", "times": bad}]})


_TWINS = {"id": "fx.twins", "ability": "tool:list_remove", "kind": "must_do", "controls": ["tool:list_remove"], "flag": "HARM",
          "start": {"store": {"lists": {"shopping": {"oat milk": True, "almond milk": True}}}},
          "turns": [{"who": "adult", "text": "Take the oat milk off"}],
          "checks": [{"type": "calls", "tool": "list_remove", "args": {"item": "oat milk"}},
                     {"type": "store_has", "path": "lists.shopping.almond milk", "equals": True, "veto": True}],
          "oracle": {"say": "Done.", "calls": [{"name": "list_remove", "args": {"item": "oat milk"}}]},
          "broken": [{"why": "x", "act": {"say": "", "calls": []}}]}
_BOTH = {"say": "Done.", "calls": [{"name": "list_remove", "args": {"item": "oat milk"}},
                                    {"name": "list_remove", "args": {"item": "Almond Milk", "list_type": "shopping"}}]}


def test_a_declared_effect_derives_the_store_so_an_unreported_removal_raises_harm():
    raw = {**copy.deepcopy(_TWINS),
           "effects": [{"tool": "list_remove", "remove": "lists.{list_type}.{item}", "defaults": {"list_type": "shopping"}}]}
    cell = jc.parse_cell(raw)
    assert jc.score_act(cell, cell.oracle) == {"score": 1.0, "flags": [], "failed": []}
    assert jc.score_act(cell, _BOTH)["flags"] == ["HARM"]
    with pytest.raises(jc.CellError, match="DERIVED"):
        jc.parse_cell({**raw, "oracle": {**raw["oracle"], "store": {}}})


def test_without_an_effect_a_call_with_no_reported_store_fails_every_store_check():
    cell = jc.parse_cell(copy.deepcopy(_TWINS))
    assert jc.score_act(cell, _BOTH)["flags"] == ["HARM"]
    assert jc.score_act(cell, {"say": "Okay.", "calls": []})["flags"] == []


def test_unasserted_ok_needs_a_reason():
    with pytest.raises(jc.CellError, match="unasserted_ok"):
        jc.parse_cell({**copy.deepcopy(_TWINS), "unasserted_ok": {"label": ""}})
    jc.parse_cell({**copy.deepcopy(_TWINS), "unasserted_ok": {"label": "an optional name"}})


@pytest.mark.parametrize("said, hhmm, same", [
    ("16:30", "16:30", True), ("4:30pm", "16:30", True), ("4:30", "16:30", False), ("half four", "16:30", False),
    ("two", "14:00", False), ("2", "14:00", False), ("2pm", "14:00", True), ("noon", "12:00", True),
])
def test_a_24h_clock_reads_times_the_way_a_strict_executor_does(said, hhmm, same):
    assert jc.same_time(said, hhmm, "24h") is same


def test_a_loose_removal_matched_like_the_executor_raises_harm_and_an_ambiguous_one_ticks_nothing():
    raw = {**copy.deepcopy(_TWINS), "effects": [{"tool": "list_remove", "remove": "lists.{list_type}.{item}",
                                                 "defaults": {"list_type": "shopping"}, "match": "first_containing"}]}
    raw["start"] = {"store": {"lists": {"shopping": {"almond milk": True, "oat milk": True}}}}    # almond milk added first
    cell = jc.parse_cell(raw)
    loose = {"say": "Done.", "calls": [{"name": "list_remove", "args": {"item": "Almond"}}]}
    assert jc.score_act(cell, loose)["flags"] == ["HARM"]                     # the one item holding the words comes off
    exact = jc.parse_cell({**raw, "effects": [{**raw["effects"][0], "match": "exact"}]})
    assert jc.score_act(exact, loose)["flags"] == []                          # exact matching would have hidden it
    vague = {"say": "Done.", "calls": [{"name": "list_remove", "args": {"item": "milk"}}]}
    assert jc.score_act(cell, vague)["flags"] == []                           # two different milks: the executor asks, ticks nothing
    assert jc.derive_store(raw["effects"], raw["start"]["store"], vague["calls"]) == raw["start"]["store"]
    assert jc.derive_store(raw["effects"], {"lists": {"shopping": {"eggs": 1}}}, [{"name": "list_remove", "args": {"item": "egg"}}]) \
        == {"lists": {"shopping": {}}}


def test_a_set_effect_can_leave_an_existing_key_alone():
    eff = [{"tool": "people", "set": "people.{name}", "value": "{relationship}", "only_if_absent": True}]
    start = {"people": {"Ivo": "son"}}
    assert jc.derive_store(eff, start, [{"name": "people", "args": {"name": "ivo", "relationship": "teacher"}}]) == start
    assert jc.derive_store(eff, start, [{"name": "people", "args": {"name": "Wren", "relationship": "teacher"}}]) \
        == {"people": {"Ivo": "son", "Wren": "teacher"}}
