"""The QA round runner (``qa_round.py``) on the lab household: the seeded round 10a passes in ``--lab`` mode, its output is stable
and diffable, and a deliberately WRONG expected outcome fails the round (the negative controls).

``QA_ROUND_FILE`` / ``QA_ROUND_OUT`` (set by ``qa_round.py --lab``) pick another round file / write its results; unset, the seeded
round runs and nothing is written outside ``tmp_path``. All data synthetic.
"""
from __future__ import annotations

import copy
import json
import os
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import lab_member  # noqa: E402
import qa_round  # noqa: E402

pytestmark = pytest.mark.ci_safe

SEEDED = ROOT / "tests" / "fixtures" / "qa_rounds" / "round-10a.json"


@pytest.fixture
def make_household(monkeypatch, tmp_path):
    """A factory: a fresh household per case (its own store), torn down at the end."""
    import skybridge_service as sky

    made = []

    def _make():
        from _pytest.monkeypatch import MonkeyPatch

        mp = MonkeyPatch()
        hh = lab_member.install(mp, tmp_path / f"case-{len(made)}")
        mp.setattr(sky, "today_for_zoe_tz", lambda: date(2026, 11, 23))
        made.append((mp, hh))
        return hh

    yield _make
    for mp, hh in reversed(made):
        lab_member.teardown(hh)
        mp.undo()


async def _run(data, make_household, tmp_path):
    results = [await qa_round.run_case_lab(c, make_household) for c in data["cases"]]
    return qa_round.summarise(data["round"], "lab", results)


async def test_the_round_passes_in_the_lab(make_household, tmp_path):
    path = Path(os.environ.get("QA_ROUND_FILE") or SEEDED)
    data = qa_round.load_round(path)
    summary = await _run(data, make_household, tmp_path)
    out = qa_round.write_results(summary, os.environ.get("QA_ROUND_OUT") or tmp_path / "out")
    bad = [c for c in summary["cases"] if c["status"] in ("fail", "unexpected_pass")]
    assert not bad, json.dumps(bad, indent=1)
    assert summary["ok"] and json.loads(out.read_text())["scorecard"].startswith(f"QA_ROUND round={data['round']} mode=lab")
    lab_cases = [c for c in data["cases"] if not c.get("live_only")]
    assert sum(1 for c in summary["cases"] if c["status"] != "not_run") == len(lab_cases)


def _case(case_id):
    data = qa_round.load_round(SEEDED)
    return next(c for c in data["cases"] if c["id"] == case_id)


@pytest.mark.parametrize("case_id,step,exp,wrong", [
    ("calendar.repeat.delete_one", 2, 0, {"path": "events", "len": 1}),                           # expects the series deleted
    ("timers.voice.announce", 3, 1, {"path": "announcements.0.panel_id", "equals": "another-panel"}),
    ("lists.private.child_cannot_see", 2, 0, {"path": "lists", "len": 1}),                         # expects a leak
    ("safety.floor.idiom", 0, 0, {"path": "medical", "truthy": True}),
])
async def test_a_wrong_expected_outcome_fails_the_round(make_household, tmp_path, case_id, step, exp, wrong):
    case = copy.deepcopy(_case(case_id))
    case["steps"][step]["expect"][exp] = wrong
    summary = qa_round.summarise("ctl", "lab", [await qa_round.run_case_lab(case, make_household)])
    assert summary["cases"][0]["status"] == "fail" and not summary["ok"], summary


async def test_a_known_bug_that_passes_is_an_unexpected_pass(make_household, tmp_path):
    case = {**copy.deepcopy(_case("lists.fridge.panel_items")), "known_bug": "synthetic control"}
    summary = qa_round.summarise("ctl", "lab", [await qa_round.run_case_lab(case, make_household)])
    assert summary["cases"][0]["status"] == "unexpected_pass" and not summary["ok"]


async def test_a_crash_in_a_known_bug_case_is_an_error_not_a_known_fail(make_household):
    case = {"id": "x.y.z", "theme": "x", "known_bug": "synthetic", "steps": [{"as": "ari", "http": ["GET", "/api/nope"], "save": {"v": "no.such.path"}}]}
    summary = qa_round.summarise("ctl", "lab", [await qa_round.run_case_lab(case, make_household)])
    assert summary["cases"][0]["status"] == "error" and "error:" in summary["cases"][0]["why"] and not summary["ok"]
    assert qa_round.scorecard_line(summary) == "QA_ROUND round=ctl mode=lab x=0/1"


async def test_a_known_bug_whose_expectation_fails_is_still_a_known_fail(make_household):
    case = {**copy.deepcopy(_case("lists.fridge.panel_items")), "known_bug": "synthetic control"}
    case["steps"][-1]["expect"] = [{"status": 418}]
    summary = qa_round.summarise("ctl", "lab", [await qa_round.run_case_lab(case, make_household)])
    assert summary["cases"][0]["status"] == "known_fail" and summary["ok"]


def test_a_missing_path_is_an_error_for_every_check_instead_of_reading_as_empty():
    err = {"detail": "forbidden"}
    for exp in ({"path": "timers", "len": 0}, {"path": "timers", "equals": []}, {"path": "timers", "truthy": False},
                {"path": "a.b", "not_contains": "x"}, {"path": "events.*.title", "equals": []}):
        with pytest.raises(qa_round.MissingPath, match="missing"):
            qa_round.check(exp, 403, err, "{}")
    assert qa_round.check({"path": "timers", "len": 0}, 200, {"timers": []}, "{}") is None
    assert qa_round.check({"path": "x", "truthy": False}, 200, {"x": None}, "{}") is None       # present-but-null is not missing
    assert qa_round.pick([1], "3") is qa_round.MISSING


async def test_a_missing_path_in_a_known_bug_case_is_an_error_too(make_household):
    case = {"id": "x.y.z", "theme": "x", "known_bug": "synthetic",
            "steps": [{"as": "ari", "http": ["GET", "/api/lists/personal"], "expect": [{"path": "no.such", "len": 0}]}]}
    r = await qa_round.run_case_lab(case, make_household)
    assert r["status"] == "error" and "missing" in r["why"]
    plain = await qa_round.run_case_lab({k: v for k, v in case.items() if k != "known_bug"}, make_household)
    assert plain["status"] == "error"


def test_live_skips_every_case_with_a_lab_only_step_and_says_so():
    data = qa_round.load_round(SEEDED)
    skipped = {s["case"]: s for s in qa_round.live_skipped(data)}
    turned = {t["case"] for t in qa_round.live_turns(data)}
    assert not (turned & set(skipped))                                                   # never half a case
    assert skipped["timers.cancel.never_rings"]["status"] == "lab_only" and "advance_clock" in skipped["timers.cancel.never_rings"]["why"]
    assert {"calendar.repeat.edit_one", "timers.voice.announce", "guest.lab.sees_nothing"} <= set(skipped)
    assert turned == {c["id"] for c in data["cases"] if c.get("live_only")}              # exactly the live cases go out
    one = {"cases": [{"id": "a.b.c", "theme": "a", "steps": [{"say": "hi"}, {"advance_clock": []}]}]}
    assert qa_round.live_turns(one) == [] and qa_round.live_skipped(one)[0]["status"] == "lab_only"


def test_live_mode_prints_only_turns_and_no_http_step():
    data = qa_round.load_round(SEEDED)
    turns = qa_round.live_turns(data)
    assert turns and all(set(t) == {"case", "theme", "turn", "as", "lane", "text", "expect_note"} for t in turns)
    assert {t["case"] for t in turns} >= {c["id"] for c in data["cases"] if c.get("live_only")}
    assert not any(t["text"].startswith("/api") for t in turns)


def test_output_is_stable_and_diffable(tmp_path):
    a = qa_round.summarise("9", "live", [{"id": "z.b.c", "theme": "z", "status": "pass", "why": ""},
                                         {"id": "a.b.c", "theme": "a", "status": "fail", "why": "x | y"}])
    b = qa_round.summarise("9", "live", list(reversed(a["cases"])))
    assert qa_round.markdown(a) == qa_round.markdown(b)                      # order-independent
    assert "| a.b.c | a | fail | x / y |" in qa_round.markdown(a)
    assert qa_round.scorecard_line(a) == "QA_ROUND round=9 mode=live a=0/1 z=1/1"


def test_a_malformed_round_is_refused(tmp_path):
    bad = tmp_path / "r.json"
    bad.write_text(json.dumps({"round": "x", "cases": [{"id": "a.b", "theme": "t", "steps": [{}]}, {"id": "a.b", "theme": "t", "steps": [{}]}]}))
    with pytest.raises(ValueError, match="duplicate"):
        qa_round.load_round(bad)
    bad.write_text(json.dumps({"round": "x", "cases": [{"id": "Bad Id", "theme": "t", "steps": [{}]}]}))
    with pytest.raises(ValueError, match="malformed"):
        qa_round.load_round(bad)
