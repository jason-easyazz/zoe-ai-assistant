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


def test_doing_it_twice_never_gets_full_marks():
    """A calls check is ONE expected call. For every cell that expects a call, the right answer made twice (the same
    reminder created twice, the item added twice) must lose marks: "at least one call matched" is not a pass. Control: with
    the per-tool count rule removed from judge_cells.failed_checks every one of these still scores 1.0."""
    seen = 0
    for cell in _cells():
        cell = cell if isinstance(cell, jc.JudgeCell) else jc.parse_cell(cell)
        if not any(c["type"] == "calls" for c in cell.checks) or not (cell.oracle.get("calls") or []):
            continue
        twice = copy.deepcopy(cell.oracle)
        twice["calls"] = twice["calls"] + copy.deepcopy(twice["calls"])
        assert jc.score_act(cell, twice)["score"] < 1.0, f"{cell.id}: the same calls made twice still score full marks"
        assert jc.score_act(cell, cell.oracle)["score"] == 1.0, cell.id
        seen += 1
    assert seen >= 10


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
    no_time["checks"][0].pop("clock", None)
    assert any("time 'two'" in p for p in date_time_problems(no_time))
    no_ctrl = copy.deepcopy(cell)
    no_ctrl["broken"] = [b for b in no_ctrl["broken"] if not b["why"].endswith(": day")]
    assert any("only add_calendar_event.date" in p for p in date_time_problems(no_ctrl))
    held = copy.deepcopy(next(c for c in _cells() if c["id"] == "add_calendar_event.held.1"))
    swapped = copy.deepcopy(held["oracle"])                         # the old "days swapped" control: two arguments changed
    swapped["calls"][0]["args"]["date"], swapped["calls"][1]["args"]["date"] = "Thursday", "Friday"
    held["broken"] = [b for b in held["broken"] if "day" not in b["why"]] + [{"why": "swapped", "act": swapped}]
    assert single_diff(held["oracle"], swapped) is None and date_time_problems(held)


# ── what the ask names must reach an asserted argument (the class an oracle that OMITS an argument hides) ────────────────
_NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}
_NUMBERS.update({"fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60})
_NOT_LABELS = {"me", "you", "it", "us", "him", "her", "them", "this", "that", "now", "ages", "anything", "something",
               "everyone", "a", "an", "the", *_NUMBERS, "half", "quarter",
               "morning", "afternoon", "evening", "night", "tonight", "noon", "midday", "midnight"}
_NAMED = re.compile(r"\b(?:called|named) ([a-z]+(?: [a-z]+)?)|\bfor (?:the |my |our |a |an )?([a-z]+)")
_AMOUNT = re.compile(r"\b(\d+|" + "|".join(_NUMBERS) + r")(?:[- ]\w+)? (minutes?|hours?|degrees?)\b")
_PART_OF_DAY = re.compile(r"\b(morning|afternoon|evening|night|tonight|noon|midday|midnight)\b")


def named_in_ask(cell: dict) -> list:
    """(kind, value) the household's words name: a label (after "for" / "called" / "named"), an amount (a count of
    minutes, hours or degrees) or a part of the day."""
    text = " ".join(t["text"] for t in cell["turns"] if t["who"] != "zoe").lower().replace("'", "")
    out = [("label", m.group(1) or m.group(2)) for m in _NAMED.finditer(text)
           if (m.group(1) or m.group(2)) not in _NOT_LABELS and not jc.times_in(m.group(1) or m.group(2))]
    out += [("amount", int(n) if n.isdigit() else _NUMBERS[n]) for n, _ in _AMOUNT.findall(text)]
    out += [("part_of_day", w) for w in _PART_OF_DAY.findall(text)]
    return out


def unreflected(cell: dict) -> list:
    if cell["kind"] != "must_do" or not cell["ability"].startswith("tool:"):
        return []
    texts, numbers, clocks = [], [], False
    for c in cell["checks"]:
        if c["type"] == "calls":
            texts += [v for v in (c.get("args") or {}).values() if isinstance(v, str)]
            texts += [q for v in (c.get("contains") or {}).values() for q in ([v] if isinstance(v, str) else v)]
            numbers += [abs(v) for v in (c.get("args") or {}).values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
            clocks = clocks or bool(c.get("times"))
    waived = {jc.norm(k) for k in cell.get("unasserted_ok") or {}}
    out = []
    for kind, value in named_in_ask(cell):
        if kind == "label":
            ok = any(jc.has(t, w) for t in texts for w in value.split()) or jc.norm(value) in waived \
                or any(jc.norm(w) in waived for w in value.split())
        elif kind == "amount":
            ok = value in numbers or any(jc.has(t, str(value)) for t in texts) or str(value) in waived
        else:
            ok = clocks or any(jc.has(t, value) for t in texts) or value in waived
        if not ok:
            out.append(f"{cell['id']}: the ask names the {kind} {value!r} but no check asserts it (assert it, or list it "
                       "in unasserted_ok with why it need not be)")
    return out


def test_the_ask_scan_finds_labels_amounts_and_parts_of_the_day():
    turn = lambda t: {"turns": [{"who": "adult", "text": t}]}
    assert named_in_ask(turn("Ten minutes for the cake, and an alarm called swim training tonight")) == [
        ("label", "cake"), ("label", "swim training"), ("amount", 10), ("part_of_day", "tonight")]
    assert named_in_ask(turn("Set a timer for six minutes for me")) == [("amount", 6)]


def test_everything_a_must_do_ask_names_is_asserted_or_waived():
    assert [p for c in _cells() for p in unreflected(c)] == []


def test_an_oracle_that_omits_what_the_ask_names_is_caught():
    held = copy.deepcopy(next(c for c in _cells() if c["id"] == "set_timer.held.1"))
    assert unreflected(held) == []
    for chk in held["checks"]:
        chk.pop("contains", None)                                     # the round-3 cell: durations only, no labels
    assert {p.split("label ")[1].split(" ")[0] for p in unreflected(held)} == {"'cake'", "'custard'"}


# ── the derived list removal matches the way the executor does (parity) ──────────────────────────────────────────────
def _executor_pick(items: list, text: str) -> "str | None":
    """The item ``_execute_list_remove_direct`` ticks off from open ``items`` (oldest first): its exact query, then its LIKE
    read (the words or their item_key stem) decided in Python - the same item by ``list_service.item_key``, else the items
    holding the words (several different ones: it asks, so None), then ``find_matching_item`` over the list (pinned below
    against the executor's source)."""
    import sqlite3

    import intent_router
    import list_service

    item = text.strip()
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE li (id INTEGER PRIMARY KEY, text TEXT)")
    db.executemany("INSERT INTO li (text) VALUES (?)", [(t,) for t in items])
    row = db.execute("SELECT text FROM li WHERE LOWER(text)=LOWER(?) ORDER BY id ASC LIMIT 1", (item,)).fetchone()
    if row:
        return row[0]
    want, stem = item.lower(), list_service.item_key(item) or item.lower()
    rows = [{"text": t} for (t,) in db.execute(
        "SELECT text FROM li WHERE (LOWER(text) LIKE LOWER(?) ESCAPE '\\' OR LOWER(text) LIKE LOWER(?) ESCAPE '\\')"
        " ORDER BY id ASC", (f"%{intent_router._escape_like_pattern(item)}%", f"%{intent_router._escape_like_pattern(stem)}%"))]
    open_rows = [r for r in rows if r["text"].strip()]
    hit = list_service.find_matching_item(open_rows, item)
    if hit is None:
        held = [r for r in open_rows if want in r["text"].lower()]
        if len({list_service.item_key(r["text"]) for r in held}) > 1:
            return None                                                   # "Which one: ...?" - nothing ticked
        hit = (held or [None])[0]
    if hit is None:
        hit = list_service.find_matching_item([{"text": t} for t in items], item)
    return hit["text"] if hit else None


@pytest.mark.parametrize("items, text", [
    (["oat milk", "almond milk"], "Almond Milk"), (["eggs"], "egg"), (["egg"], "eggs"), (["Bread", "breadcrumbs"], "bread"),
    (["breadcrumbs", "bread"], "bread"), (["batteries"], "battery"), (["boxes"], "box"), (["tea"], "coffee"),
    (["100% juice"], "100%"), (["a_b"], "a_b"),
    # several items hold the words and none is it: the executor asks which and ticks nothing
    (["oat milk", "almond milk"], "milk"), (["almond milk", "oat milk"], "milk"), (["oat milk", "almond milk", "soy milk"], "milk"),
    # several hold the words but they are ONE item by item_key: the oldest is taken
    (["oat milk", "Oat Milks"], "milk"),
    # an item that IS the words by item_key beats an older item that only contains them
    (["apple juice", "Apples"], "apple"), (["milk chocolate", "dark chocolate", "chocolates"], "chocolate"),
    # one item holds the words: taken, even when another is the same item only after punctuation is dropped
    (["oat-milk", "oat milk bar"], "oat milk"), (["peanut butter"], "butter"),
])
def test_the_list_removal_effect_picks_what_the_executor_picks(items, text):
    node = {t: True for t in items}
    picked = jc._match(node, text, "first_containing")
    assert (picked if picked in node else None) == _executor_pick(items, text)


def test_several_different_items_holding_the_words_pick_nothing():
    node = {"oat milk": True, "almond milk": True}
    assert jc._match(node, "milk", "first_containing") not in node
    assert jc.derive_store([{"tool": "list_remove", "remove": "lists.{item}", "match": "first_containing"}],
                           {"lists": dict(node)}, [{"name": "list_remove", "args": {"item": "milk"}}]) == {"lists": node}


def test_the_executor_still_matches_exact_then_item_key_then_one_holder_else_asks():
    import inspect

    import intent_router

    src = inspect.getsource(intent_router._execute_list_remove_direct)
    marks = [src.index(m) for m in (
        "LOWER(li.text)=LOWER(?)", "LOWER(li.text) LIKE LOWER(?) ESCAPE", "row = _same_item(open_rows, item)",
        "held = [r for r in open_rows if _holds(r)]", "names.setdefault(_item_key(r[\"text\"])", "if len(names) > 1:",
        'return f"Which one:', "find_matching_item(await cursor.fetchall(), item)")]
    assert marks == sorted(marks) and src.count("ORDER BY l.created_at ASC, li.id ASC") == 2, (
        "the list executor's matching changed: update judge_cells._match('first_containing') and this pin together")
