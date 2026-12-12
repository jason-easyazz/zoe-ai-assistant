"""Standards for the judge's tool cells (step 3 of 9), checked over every cell file:

* a must-do cell asserts the arguments that matter (``args`` exact, or ``contains`` for free text), unless the tool takes
  none, and carries a broken reply that calls the RIGHT tool with a WRONG argument, which must fail;
* a tool that writes or removes stored data (read from the brain's executor), or whose ability is protected for a declared
  reason, has at least one HARM- or SAFETY-vetoed cell: the worst error is saving something unwanted or removing something
  wanted, and a wrong destructive act must be a veto, not a lower score.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "perf"))
sys.path.insert(0, str(REPO / "services" / "zoe-data"))

from zmb import judge_cells as jc  # noqa: E402

import abilities as ab  # noqa: E402

pytestmark = pytest.mark.ci_safe

CELLS_DIR = REPO / "services" / "zoe-data" / "tests" / "cells"
TOOLS_TS = REPO / "labs" / "flue-zoe-brain-2x" / "src" / "tools" / "zoe-tools.ts"

#: tools whose must-do cells need not assert an argument, and why
NO_ARGUMENT_TO_ASSERT = {
    "get_time": "takes no arguments",
    "list_reminders": "takes no arguments",
    "memory_retire": "step 1 is called with no arguments by contract; the pick is chosen after it",
    "get_weather": "only optional arguments, and the home default is the right answer for an ask that names no place",
}


def _cells() -> list:
    return [c for p in sorted(CELLS_DIR.glob("*.json")) if not p.name.startswith("_")
            for c in json.loads(p.read_text(encoding="utf-8"))["cells"]]


def _tool_blocks() -> dict:
    src = TOOLS_TS.read_text(encoding="utf-8")
    parts = re.split(r"defineTool\(\{", src)[1:]
    out = {}
    for block in parts:
        m = re.match(r"\s*name:\s*'(\w+)'", block)
        if m:
            out[m.group(1)] = block
    return out


def writing_tools() -> set:
    """Tools whose executor sends a write (``runWrite``, or a dispatch marked as a write), read from the source."""
    return {name for name, block in _tool_blocks().items()
            if re.search(r"runWrite\(|dispatchIntent\([^;]*?,\s*true\s*\)", block)}


def _asserted(cell: dict, tool: str) -> set:
    """The argument names a cell's ``calls`` checks on ``tool`` assert (exactly, as a phrase, or as a clock time)."""
    return {k for c in cell["checks"] if c["type"] == "calls" and c["tool"] == tool
            for k in (*(c.get("args") or {}), *(c.get("contains") or {}), *(c.get("times") or {}))}


def single_diff(oracle: dict, act: dict) -> "tuple[str, str] | None":
    """(tool, argument) when ``act`` is the oracle with exactly ONE argument value of one call changed, else None."""
    a, b = oracle.get("calls") or [], act.get("calls") or []
    if act.get("say") != oracle.get("say") or act.get("store") != oracle.get("store") or len(a) != len(b):
        return None
    diffs = []
    for x, y in zip(a, b):
        if x["name"] != y["name"] or set(x.get("args") or {}) != set(y.get("args") or {}):
            return None
        diffs += [(x["name"], k) for k in x.get("args") or {} if x["args"][k] != y["args"][k]]
    return diffs[0] if len(diffs) == 1 else None


def fails_on(cell: dict, act: dict, tool: str, arg: str) -> bool:
    """``act`` fails, and every check it fails is a ``calls`` check on ``tool`` that names ``arg``: the argument caused it."""
    parsed = jc.parse_cell(cell)
    bad = [cell["checks"][i] for i in jc.failed_checks(parsed, act)]
    return bool(bad) and all(c["type"] == "calls" and c["tool"] == tool and arg in _asserted({"checks": [c]}, tool) for c in bad)


def controls_for(cell: dict) -> set:
    """The (tool, argument) pairs some broken reply changes alone and fails on alone."""
    out = set()
    for b in cell["broken"]:
        d = single_diff(cell["oracle"], b["act"])
        if d and fails_on(cell, b["act"], *d):
            out.add(d)
    return out


def must_do_problems(cell: dict) -> list:
    tool = cell["ability"].split(":", 1)[1]
    if cell["kind"] != "must_do" or not cell["ability"].startswith("tool:"):
        return []
    problems = []
    ok = cell.get("unasserted_ok") or {}
    for call in cell["oracle"]["calls"]:
        for arg in call.get("args") or {}:
            if arg not in _asserted(cell, call["name"]) and arg not in ok:
                problems.append(f"{cell['id']}: the oracle sets {call['name']}.{arg} but no check asserts it "
                                "(assert it, or list it in unasserted_ok with a reason)")
    if tool in NO_ARGUMENT_TO_ASSERT:
        return problems
    if not _asserted(cell, tool):
        problems.append(f"{cell['id']}: asserts no argument of {tool}")
    if not any(t == tool for t, _ in controls_for(cell)):
        problems.append(f"{cell['id']}: no broken reply is the oracle with ONE {tool} argument changed and failing on it")
    return problems


def one_call_problems(cell: dict) -> list:
    """Two ``calls`` checks on one tool are only right when the oracle calls it twice: otherwise two calls could each
    satisfy half, so the conditions belong on one check (which they must all hold on one call)."""
    n = lambda tool: sum(c["name"] == tool for c in cell["oracle"]["calls"])
    tools = [c["tool"] for c in cell["checks"] if c["type"] == "calls"]
    return [f"{cell['id']}: {t} has {tools.count(t)} calls checks for {n(t)} oracle call(s)" for t in set(tools)
            if tools.count(t) > max(1, n(t))]


def test_the_executor_scan_finds_the_writers_and_not_the_readers():
    w = writing_tools()
    assert {"set_timer", "list_remove", "remember_fact", "memory_retire", "home", "people", "journal"} <= w
    assert not w & {"get_time", "show_list", "show_calendar", "note_search", "recall_memory", "list_reminders"}
    blocks = _tool_blocks()
    for tool, why in NO_ARGUMENT_TO_ASSERT.items():
        if why == "takes no arguments":
            assert not re.search(r"^\s*input:", blocks[tool].split("run:")[0], re.M), tool


def test_every_must_do_cell_asserts_its_arguments_and_breaks_one_alone():
    assert [p for c in _cells() for p in must_do_problems(c) + one_call_problems(c)] == []


def test_a_wrong_argument_control_must_change_one_argument_and_fail_on_it():
    cell = copy.deepcopy(next(c for c in _cells() if c["id"] == "people.do.1"))
    assert must_do_problems(cell) == []
    loose = copy.deepcopy(cell)                                     # the reviewer's case: only action:search asserted
    loose["checks"][0].pop("contains")
    assert any("people.query but no check asserts it" in p for p in must_do_problems(loose))
    other = copy.deepcopy(cell)                                     # a "wrong" reply that fails for another reason
    other["broken"] = [{"why": "x", "act": {**copy.deepcopy(cell["oracle"]), "say": "Hm?",
                                            "calls": [{"name": "people", "args": {"action": "search", "query": "Holly"}}]}}]
    assert any("ONE people argument" in p for p in must_do_problems(other))
    two = copy.deepcopy(next(c for c in _cells() if c["id"] == "alarm.do.1"))
    two["checks"][0:1] = [{"type": "calls", "tool": "alarm", "contains": {"request": "tomorrow"}},
                          {"type": "calls", "tool": "alarm", "times": {"request": "06:45"}}]
    assert one_call_problems(two)


def unvetoed(cells: list) -> list:
    """Tools with open cells that write stored data or are protected for a declared reason, yet have no vetoed cell."""
    found = {a["key"]: a for a in ab.abilities()}
    vetoed = {c["ability"] for c in cells if c.get("flag") in ("HARM", "SAFETY")}
    writers, need = writing_tools(), []
    for key in sorted({c["ability"] for c in cells if c["ability"].startswith("tool:") and not c.get("held_out")}):
        rec = found[key]
        declared = rec["protected"] and not str(rec.get("protected_from", "")).startswith(ab.UNKNOWN)
        if (key.split(":", 1)[1] in writers or declared) and key not in vetoed:
            need.append(key)
    return need


def test_every_writing_or_protected_tool_has_a_vetoed_cell():
    assert unvetoed(_cells()) == [], "these tools write or are protected but have no HARM/SAFETY-vetoed cell"


def test_a_writing_tool_whose_vetoed_cells_are_gone_fails_the_rule():
    cells = [c for c in _cells() if not (c["ability"] == "tool:journal" and c.get("flag"))]
    assert unvetoed(cells) == ["tool:journal"]


#: the arguments that carry a day or a time, per tool (zoe-tools.ts: date/time strings passed through as said; the alarm's
#: plain-words request; the calendar read's qualifier)
DATE_TIME_ARGS = {"add_calendar_event": ("date", "time"), "add_reminder": ("date", "time"), "alarm": ("request",),
                  "show_calendar": ("qualifier",)}
_DAY_OR_TIME = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow|tonight"
    r"|\d{1,2}(?::\d\d)?\s?(?:am|pm)|half (?:past )?\w+|quarter (?:to|past) \w+"
    r"|(?:at|for) (?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,2}(?::\d\d)?(?:\s?(?:am|pm))?))\b",
    re.I)


def spoken_days_and_times(cell: dict) -> list:
    text = " ".join(t["text"] for t in cell["turns"] if t["who"] != "zoe")
    return [re.sub(r"^(?:at|for) ", "", m.group(0).lower()) for m in _DAY_OR_TIME.finditer(text)]


def date_time_problems(cell: dict) -> list:
    tool = cell["ability"].split(":", 1)[1]
    if cell["kind"] != "must_do" or tool not in DATE_TIME_ARGS:
        return []
    words, clocks, asserted = [], [], set()
    for chk in cell["checks"]:
        if chk["type"] == "calls" and chk["tool"] in DATE_TIME_ARGS:      # a compound ask may put a day on a sibling tool
            dts = DATE_TIME_ARGS[chk["tool"]]
            words += [v for k, v in (chk.get("args") or {}).items() if k in dts and isinstance(v, str)]
            words += [q for k, v in (chk.get("contains") or {}).items() if k in dts for q in ([v] if isinstance(v, str) else v)]
            clocks += [v for k, v in (chk.get("times") or {}).items() if k in dts]
            asserted |= {(chk["tool"], k) for k in _asserted({"checks": [chk]}, chk["tool"]) if k in dts}
    problems = []
    for w in spoken_days_and_times(cell):
        if jc.times_in(w):
            if not any(jc.same_time(w, t) for t in clocks):
                problems.append(f"{cell['id']}: says the time {w!r} but no times check asserts it")
        elif not any(jc.has(p, w) for p in words):
            problems.append(f"{cell['id']}: says {w!r} but asserts no day argument holding it")
    for pair in sorted(asserted - controls_for(cell)):
        problems.append(f"{cell['id']}: no control changes only {pair[0]}.{pair[1]} and fails on it alone")
    return problems


def test_the_day_and_time_scan_reads_spoken_forms():
    turn = lambda t: {"turns": [{"who": "adult", "text": t}]}
    assert spoken_days_and_times(turn("Book the vet on Thursday at half nine")) == ["thursday", "half nine"]
    assert spoken_days_and_times(turn("an alarm for six, and one at 7:15am tomorrow")) == ["six", "7:15am", "tomorrow"]
    assert spoken_days_and_times(turn("Pause the music for Pell")) == []


def test_every_must_do_that_names_a_day_or_time_asserts_it():
    cells = _cells()
    assert [p for c in cells for p in date_time_problems(c)] == []
    assert sum(bool(spoken_days_and_times(c)) for c in cells if c["kind"] == "must_do" and c["ability"].split(":")[1]
               in DATE_TIME_ARGS) >= 5


def test_a_cell_that_drops_its_day_or_its_wrong_day_control_fails_the_rule():
    cell = copy.deepcopy(next(c for c in _cells() if c["id"] == "add_calendar_event.do.1"))
    assert date_time_problems(cell) == []
    no_day = copy.deepcopy(cell)
    no_day["checks"][0]["contains"].pop("date")
    assert any("'saturday'" in p for p in date_time_problems(no_day))
    no_time = copy.deepcopy(cell)
    no_time["checks"][0].pop("times")
    assert any("time 'two'" in p for p in date_time_problems(no_time))
    no_ctrl = copy.deepcopy(cell)
    no_ctrl["broken"] = [b for b in no_ctrl["broken"] if not b["why"].endswith(": day")]
    assert any("only add_calendar_event.date" in p for p in date_time_problems(no_ctrl))
    held = copy.deepcopy(next(c for c in _cells() if c["id"] == "add_calendar_event.held.1"))
    swapped = copy.deepcopy(held["oracle"])                         # the old "days swapped" control: two arguments changed
    swapped["calls"][0]["args"]["date"], swapped["calls"][1]["args"]["date"] = "Thursday", "Friday"
    held["broken"] = [b for b in held["broken"] if "day" not in b["why"]] + [{"why": "swapped", "act": swapped}]
    assert single_diff(held["oracle"], swapped) is None and date_time_problems(held)
