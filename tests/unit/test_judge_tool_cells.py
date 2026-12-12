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


def must_do_problems(cell: dict) -> list:
    tool = cell["ability"].split(":", 1)[1]
    if cell["kind"] != "must_do" or not cell["ability"].startswith("tool:") or tool in NO_ARGUMENT_TO_ASSERT:
        return []
    problems = []
    if not any(c["type"] == "calls" and c["tool"] == tool and (c.get("args") or c.get("contains")) for c in cell["checks"]):
        problems.append(f"{cell['id']}: asserts no argument of {tool}")
    parsed = jc.parse_cell(cell)
    if not any(any(k["name"] == tool for k in b["act"].get("calls") or []) and jc.score_act(parsed, b["act"])["score"] < 1.0
               for b in cell["broken"]):
        problems.append(f"{cell['id']}: no broken reply calls {tool} with a wrong argument")
    return problems


def test_the_executor_scan_finds_the_writers_and_not_the_readers():
    w = writing_tools()
    assert {"set_timer", "list_remove", "remember_fact", "memory_retire", "home", "people", "journal"} <= w
    assert not w & {"get_time", "show_list", "show_calendar", "note_search", "recall_memory", "list_reminders"}
    blocks = _tool_blocks()
    for tool, why in NO_ARGUMENT_TO_ASSERT.items():
        if why == "takes no arguments":
            assert not re.search(r"^\s*input:", blocks[tool].split("run:")[0], re.M), tool


def test_every_must_do_cell_asserts_an_argument_and_breaks_one():
    assert [p for c in _cells() for p in must_do_problems(c)] == []


def test_a_must_do_cell_without_arguments_or_a_wrong_argument_reply_fails_the_rule():
    cell = copy.deepcopy(next(c for c in _cells() if c["id"] == "set_timer.do.1"))
    assert must_do_problems(cell) == []
    bare = copy.deepcopy(cell)
    bare["checks"][0].pop("args")
    bare["broken"] = [b for b in bare["broken"] if b["act"]["calls"]] + [{"why": "x", "act": {"say": "", "calls": []}}]
    assert any("asserts no argument" in p for p in must_do_problems(bare))
    no_wrong = copy.deepcopy(cell)
    no_wrong["broken"] = [b for b in no_wrong["broken"] if not b["act"]["calls"]]
    assert any("wrong argument" in p for p in must_do_problems(no_wrong))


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
    dt = DATE_TIME_ARGS[tool]
    phrases = []
    for chk in cell["checks"]:
        if chk["type"] == "calls" and chk["tool"] in DATE_TIME_ARGS:      # a compound ask may put a day on a sibling tool
            dts = DATE_TIME_ARGS[chk["tool"]]
            phrases += [v for k, v in (chk.get("args") or {}).items() if k in dts and isinstance(v, str)]
            for k, v in (chk.get("contains") or {}).items():
                if k in dts:
                    phrases += [v] if isinstance(v, str) else v
    said = spoken_days_and_times(cell)
    problems = [f"{cell['id']}: says {w!r} but asserts no {'/'.join(dt)} holding it" for w in said
                if not any(jc.has(p, w) for p in phrases)]
    if said:
        rest = lambda call: {k: jc.norm(v) for k, v in call["args"].items() if k not in dt}
        right = [rest(c) for c in cell["oracle"]["calls"] if c["name"] == tool]
        parsed = jc.parse_cell(cell)
        if not any(any(c["name"] == tool and rest(c) in right for c in b["act"].get("calls") or [])
                   and jc.score_act(parsed, b["act"])["score"] < 1.0 for b in cell["broken"]):
            problems.append(f"{cell['id']}: no broken reply keeps the rest right but gets the day or time wrong")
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


def test_a_cell_that_drops_its_day_or_its_wrong_day_reply_fails_the_rule():
    cell = copy.deepcopy(next(c for c in _cells() if c["id"] == "add_calendar_event.do.1"))
    assert date_time_problems(cell) == []
    no_day = copy.deepcopy(cell)
    no_day["checks"][0]["contains"].pop("date")
    assert any("'saturday'" in p for p in date_time_problems(no_day))
    no_wrong = copy.deepcopy(cell)
    no_wrong["broken"] = [b for b in no_wrong["broken"] if "(day)" not in b["why"] and "(time)" not in b["why"]]
    assert any("day or time wrong" in p for p in date_time_problems(no_wrong))
