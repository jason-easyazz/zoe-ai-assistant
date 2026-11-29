"""``ZOE_OS_ROUTINES=kernel``: routines go to the Zoe OS kernel, inside their one writer (``routines_store.py``;
``routine_door.py``). Default off.

  * flag off (any value but ``kernel``) = ``main`` exactly: every scenario of ``tests/routines_scenarios.py`` gives the record
    of main and the kernel is never reached;
  * door on and the kernel allowing = the same record;
  * creating a routine, adding a step and adding a one-off ask BEFORE they write and AFTER every check of the store's own
    (so the kernel never hears a change the store would refuse); a refusal is final (nothing written); a kernel that is
    down, old or slow = the change proceeds, ``not_checked``;
  * a tick, skip, snooze or undo is MADE FIRST and told afterwards whatever the kernel does; the store's own rules (a
    medicine line needs its verified subject) still refuse before anything is told;
  * a routine someone else set up for its subject is asked about with the ``_given`` verb;
  * only ids and closed codes cross: never a routine's name or a step's words.

Each test names the control that was run against it. Invented people and words only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import pytest

import kernel_door
import os_shadow
import routine_door
import routines_scenarios as scenarios
import user_erase_gate
from routines_scenarios import ALEX, RILEY, SAM
from test_kernel_door import AreaKernel

pytestmark = pytest.mark.ci_safe
SVC = Path(__file__).resolve().parents[1]
ON_MAIN = json.loads((Path(__file__).parent / "fixtures" / "routines_as_on_main.json").read_text("utf-8"))
WORDS = ("Morning", "brush", "teeth", "pack", "bag", "drill", "cat")


@pytest.fixture
def door(monkeypatch):
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ALEX, SAM, RILEY]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_ROUTINES", "kernel")
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 0.3)
    os_shadow._reset_for_tests()
    os_shadow.start_doors()                 # as main's lifespan does at start-up: a told change never starts the worker
    user_erase_gate.reset()
    yield k
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    k.close()
    shutil.rmtree(state, ignore_errors=True)


@pytest.fixture
def world(tmp_path):
    w = scenarios.World(str(tmp_path))
    yield w
    w.close()


def _asks(door, n=0, timeout=2.0) -> list:
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(door.ops("door_ask")) < n:
        time.sleep(0.01)
    return door.ops("door_ask")


def _never(*a, **k):
    raise AssertionError("the kernel was reached")


def _tables(w) -> list:
    return [w.db.q(f"SELECT COUNT(*) FROM {t}")[0][0] for t in scenarios.TABLES]


# ---- flag off; door on and allowing ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "off", "shadow"])
def test_any_other_flag_value_does_exactly_what_main_did(door, monkeypatch, value):
    """Control run: with the flag check dropped from ``routine_door.told`` the stub raises on the first tick."""
    monkeypatch.delenv("ZOE_OS_ROUTINES") if value is None else monkeypatch.setenv("ZOE_OS_ROUTINES", value)
    monkeypatch.setattr(os_shadow, "ask_door", _never)
    monkeypatch.setattr(os_shadow, "record_door", _never)
    assert scenarios.run_all() == ON_MAIN
    assert door.ops("door_ask") == []


def test_with_the_door_on_and_allowing_every_entry_point_does_exactly_what_main_did(door):
    """Every scenario's record with the door on IS main's, entry for entry and IN ORDER: the replies, the rows after every
    call, the logs, every commit and transaction boundary, every SQL statement with its parameters. Round 5 (#2713): this
    compared runs of statements SORTED, and required seven ``add_one_off`` records to differ, because with the door on the day
    copy (``_ensure_day``) was made after the checks and the ask instead of before them. Main's order is restored and nothing
    is sorted. Controls run: with the door-on ``_ensure_day`` moved back below the ask this fails naming the one-off
    scenarios; with ``add_step`` writing its row twice when asked, the add-step scenarios gain a row."""
    here = scenarios.run_all()
    assert set(here) == set(ON_MAIN)
    assert [n for n in sorted(here) if here[n] != ON_MAIN[n]] == []
    assert {a["verb"] for a in door.ops("door_ask")} == {"routine.create", "routine.edit", "routine.edit_given", "routine.tick",
                                                        "routine.skip", "routine.snooze", "routine.undo"}


def test_nothing_is_awaited_between_a_one_offs_ask_and_the_block_that_reports_it():
    """Round 5 (#2713): _ensure_day ran AFTER an allowed ask and outside kernel_door.reported; had it raised, the ask
    was never closed. Nothing is awaited between the ask and the reporting block now. Control run: with
    did = await _ensure_day(w, r, day, today) put back after the ask in add_one_off this fails."""
    import inspect

    import routines_store

    src = inspect.getsource(routines_store.add_one_off)
    between = src[src.index("asked = await routine_door.ask("):src.index("async with kernel_door.reported(asked):")]
    assert between.count("await ") == 1, between


# ---- asked first -----------------------------------------------------------------------------------------------------------------
async def test_creating_and_changing_a_routine_ask_first_with_ids_only_and_report_done(door, world, caplog):
    """Control run: with the ask dropped from ``create_routine`` no create is asked; with the routine's name sent as the
    target the words assertion fails."""
    rs = world.rs
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        mine = await rs.create_routine(ALEX, "Morning", "waking", steps=("brush teeth",))
        kids = await rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, visibility="personal", steps=("pack the bag",))
        house = await rs.create_routine(ALEX, "Morning", "waking", visibility="family")
        await rs.add_step(ALEX, mine["id"], "feed the cat")
        await rs.add_one_off(RILEY, kids["id"], world.today + timedelta(days=1), "take the drill")
        await rs.add_step(SAM, house["id"], "feed the cat")
    asks = _asks(door, 6)
    assert [(a["verb"], a["person"], a["owner"], a["target"], a.get("visibility")) for a in asks] == [
        ("routine.create", ALEX, ALEX, mine["id"], "private"), ("routine.create", ALEX, RILEY, kids["id"], "private"),
        ("routine.create", ALEX, ALEX, house["id"], "household"), ("routine.edit", ALEX, ALEX, mine["id"], "private"),
        ("routine.edit_given", RILEY, RILEY, kids["id"], "private"), ("routine.edit", SAM, ALEX, house["id"], "household")]
    assert all(set(a) <= {"area", "verb", "person", "target", "owner", "visibility", "stamps"} for a in asks)
    sent = json.dumps(door.calls, default=str) + " ".join(r.getMessage() for r in caplog.records if "ZOE_OS_ACT" in r.getMessage())
    assert not [word for word in WORDS if word.lower() in sent.lower()]
    end = time.monotonic() + 2
    while time.monotonic() < end and len(door.ops("door_report")) < 6:
        await asyncio.sleep(0.02)
    assert [r["outcome"] for r in door.ops("door_report")] == ["done"] * 6


def _open_yesterday(world, routine_id, subject):
    """An earlier open day with one pending line: today's day copy settles it (``missed``)."""
    day = (world.today - timedelta(days=1)).isoformat()
    did = f"{routine_id}:{day}"
    world.db.conn.execute("INSERT INTO routine_days (id, routine_id, user_id, day, snapshot_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                          (did, routine_id, subject, day, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    world.db.conn.execute("INSERT INTO routine_day_steps (id, day_id, step_id, origin, text, kind, position, state, prompts, created_at, "
                          "updated_at) VALUES (?, ?, NULL, 'one_off', 'old line', 'check', 1, 'pending', 0, ?, ?)",
                          (f"{did}:1", did, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
    world.db.conn.commit()


async def test_a_refused_one_off_leaves_no_missed_log_lines_for_days_it_rolled_back(door, world, caplog):
    """#2713 round 7: for a one-off today, _ensure_day settles earlier open days and logs ``missed`` BEFORE the kernel is asked;
    a refusal rolls those days back, so the lines must go with them. Control (in this test): the same one-off allowed logs the
    line, and so does the door off (main's behaviour). Run against the old code (``_log`` not held): the refused leg fails."""
    rs = world.rs
    mine = await rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=("brush teeth",))
    _open_yesterday(world, mine["id"], RILEY)

    def missed():
        return [r for r in caplog.records if "event=missed" in r.getMessage()]

    door.door = "refuse:not_owner"
    with caplog.at_level(logging.INFO):
        with pytest.raises(routine_door.RoutineRefused):
            await rs.add_one_off(RILEY, mine["id"], world.today, "take the drill")
        assert missed() == []                                          # refused: rolled back, and nothing says it was settled
        assert world.db.q("SELECT closed_at FROM routine_days WHERE id = ?", (f"{mine['id']}:{(world.today - timedelta(days=1)).isoformat()}",))[0][0] is None
        door.door = "allow"
        await rs.add_one_off(RILEY, mine["id"], world.today, "take the drill")
        assert len(missed()) == 1                                      # control: allowed, the same settle IS logged


async def test_with_the_door_off_the_missed_lines_are_logged_as_on_main(door, world, caplog, monkeypatch):
    """Flag off = main, TIMING included (round 8): the ``missed`` line is logged the moment the day copy settles the earlier
    day, mid-write, not buffered to the end of the write. A spy on the store's next read counts the lines already logged.
    Control (in this test): the door on holds them, so the spy sees none. Negative control: make ``_held_logs`` return
    ``_hold()`` whatever ``stamps_at`` says and the door-off leg sees no line mid-write and fails."""
    rs = world.rs
    mine = await rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=("brush teeth",))
    seen_mid_write: list = []
    real_rows = rs._rows

    async def spy(db, sql, params=()):
        seen_mid_write.append(len([r for r in caplog.records if "event=missed" in r.getMessage()]))
        return await real_rows(db, sql, params)

    monkeypatch.setattr(rs, "_rows", spy)
    for flag in ("off", "kernel"):
        monkeypatch.setenv("ZOE_OS_ROUTINES", flag)
        caplog.clear()
        seen_mid_write.clear()
        _open_yesterday(world, mine["id"], RILEY)
        with caplog.at_level(logging.INFO):
            await rs.add_one_off(RILEY, mine["id"], world.today, "take the drill")
        assert len([r for r in caplog.records if "event=missed" in r.getMessage()]) == 1         # logged either way
        if flag == "off":
            assert 1 in seen_mid_write                                                           # main: logged mid-write
        else:
            assert set(seen_mid_write) == {0}                                                    # door on: held to the end
        for table, col in (("routine_day_steps", "day_id"), ("routine_days", "routine_id")):
            marker = f"{mine['id']}:%" if col == "day_id" else mine["id"]
            world.db.conn.execute(f"DELETE FROM {table} WHERE {col} {'LIKE' if col == 'day_id' else '='} ?", (marker,))
        world.db.conn.commit()


@pytest.mark.parametrize("reason", ["adults_only", "not_owner", "unknown_person"])
async def test_a_refused_change_writes_nothing_and_the_spoken_one_off_says_why(door, world, reason):
    """A kernel "no" is final. Control run: with the refusal not raised (``kernel_door.gate`` returning on refuse) the refused
    routine is created."""
    rs = world.rs
    mine = await rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=("brush teeth",))
    before = _tables(world)
    door.door = f"refuse:{reason}"
    for change in (lambda: rs.create_routine(ALEX, "Morning", "waking"), lambda: rs.add_step(RILEY, mine["id"], "feed the cat"),
                   lambda: rs.add_one_off(RILEY, mine["id"], world.today + timedelta(days=1), "take the drill")):
        with pytest.raises(routine_door.RoutineRefused) as exc:
            await change()
        assert exc.value.reason == reason and isinstance(exc.value, kernel_door.Refused)
    assert _tables(world) == before
    await world.say("remind me to take the drill to work tomorrow", RILEY)
    assert [e for e in world.log if e[0] == "say"][-1][2] == routine_door.RoutineRefused(reason).line() and _tables(world) == before


async def test_a_change_the_store_itself_refuses_is_never_asked_and_the_stores_own_refusal_comes_back(door, world, monkeypatch):
    """The kernel is asked only AFTER every check of the store's own: a step past ``MAX_STEPS``, a one-off past ``MAX_STEPS``,
    a one-off on a closed day, a routine or step naming a forgotten entity (the write gate's shield). Each comes back as the
    store's ``StoreError`` with its own code, the kernel is never asked (a kernel that WOULD refuse everything stands in), and
    nothing is written. On the old code (the ask before the guarded write) every one of these was asked and came back as the
    kernel's ``RoutineRefused`` (run against that code: fails). Controls run: the ``add_step`` ask moved above its
    ``MAX_STEPS`` check; the ``add_one_off`` ask moved above its closed-day check; the ``create_routine`` ask moved above its
    guarded write (the forgotten-words shield) - each fails this."""
    import memory_forgotten

    rs = world.rs
    full = await rs.create_routine(ALEX, "Morning", "waking", steps=[f"step {i}" for i in range(rs.MAX_STEPS)])
    open_ = await rs.create_routine(ALEX, "Evening", "bed", steps=("brush teeth",))
    tomorrow = world.today + timedelta(days=1)
    for i in range(rs.MAX_STEPS):
        await rs.add_one_off(ALEX, open_["id"], tomorrow, f"line {i}")
    await rs.day_copy(ALEX, open_["id"])
    world.db.conn.execute("UPDATE routine_days SET closed_at = ?, close_reason = 'window_end' WHERE day = ?",
                          (world.today.isoformat(), world.today.isoformat()))
    world.db.conn.commit()
    assert await memory_forgotten.add(ALEX, "Quinn")
    asked: list = []

    async def would_refuse(area, verb, *a, **k):
        asked.append(verb)
        return "refuse", "not_owner", None, None

    monkeypatch.setattr(os_shadow, "ask_door", would_refuse)
    before = _tables(world)
    for change, code in ((lambda: rs.add_step(ALEX, full["id"], "feed the cat"), "too_many_steps"),
                         (lambda: rs.add_one_off(ALEX, open_["id"], tomorrow, "take the drill"), "too_many_steps"),
                         (lambda: rs.add_one_off(ALEX, open_["id"], world.today, "take the drill"), "day_closed"),
                         (lambda: rs.add_step(ALEX, open_["id"], "call Quinn"), "names_forgotten"),
                         (lambda: rs.create_routine(ALEX, "Quinn visit", "window"), "names_forgotten")):
        with pytest.raises(rs.StoreError) as exc:
            await change()
        assert exc.value.code == code and asked == [], (code, asked)
    assert _tables(world) == before
    with pytest.raises(routine_door.RoutineRefused):               # control: a change the store allows IS asked (and refused)
        await rs.add_step(ALEX, open_["id"], "feed the cat")
    assert asked == ["routine.edit"] and _tables(world) == before


@pytest.mark.parametrize("how", ["slow", "gone", "old_kernel"])
async def test_a_change_proceeds_not_checked_when_the_kernel_cannot_answer(door, world, caplog, how):
    """Control run: with ``not_checked`` treated as a refusal in ``kernel_door.gate`` nothing is created."""
    if how == "slow":
        door.delay = 0.8
    elif how == "gone":
        door.close()
    else:
        door.door = "old_kernel"
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        made = await world.rs.create_routine(ALEX, "Morning", "waking", steps=("brush teeth",))
        await asyncio.sleep(0.2)
    assert made is not None and _tables(world)[:2] == [1, 1]
    lines = [r.getMessage() for r in caplog.records if "ZOE_OS_ACT" in r.getMessage()]
    assert lines and "area=routines" in lines[0] and "verb=routine.create" in lines[0] and "decision=not_checked" in lines[0]


# ---- told afterwards -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kernel", ["allow", "refuse:not_owner", "slow", "gone"])
async def test_a_tick_is_made_at_once_whatever_the_kernel_does_and_told_afterwards(door, world, caplog, kernel):
    """Tick, skip, snooze and undo never wait and are never stopped: a kernel "no" only makes the record say objected.
    Control run: with the tell dropped from ``_apply`` nothing is told and this fails."""
    rs = world.rs
    r = await rs.create_routine(ALEX, "Morning", "waking", steps=("brush teeth", "pack the bag", "feed the cat"))
    d = await rs.day_copy(ALEX, r["id"])
    before = len(_asks(door, 1))
    if kernel == "slow":
        door.delay = 0.8
    elif kernel == "gone":
        door.close()
    else:
        door.door = kernel
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        started = time.monotonic()
        out = [(await rs.act_tapped(ALEX, d["steps"][i]["id"], action, verified=False))["state"]
               for i, action in ((0, "done"), (1, "skip"), (2, "snooze"), (0, "undo"))]
        assert time.monotonic() - started < 0.5 and out == ["done", "skipped", "snoozed", "pending"]
        if kernel in ("allow", "refuse:not_owner"):
            told = _asks(door, before + 4)[before:]
            assert [(a["verb"], a["person"], a["owner"], a["target"]) for a in told] == [
                (v, ALEX, ALEX, r["id"]) for v in ("routine.tick", "routine.skip", "routine.snooze", "routine.undo")]
            await asyncio.sleep(0.3)
            want = "recorded" if kernel == "allow" else "objected"
            lines = [x.getMessage() for x in caplog.records if "ZOE_OS_ACT" in x.getMessage() and "verb=routine.tick" in x.getMessage()]
            assert lines and f"decision={want}" in lines[0], lines


async def test_the_stores_own_rules_refuse_before_anything_is_told_and_the_panel_ticks_as_the_panel(door, world):
    """A medicine line unverified, someone else's personal line: refused by the store exactly as on main, and the kernel hears
    nothing. The bare panel's tick of a family line is told as the panel. Control run: with ``told`` called before the
    store's ``can_tick`` check the refused tick is told."""
    rs = world.rs
    med = await rs.create_routine(ALEX, "Morning", "waking", steps=(("take the tablets", "medicine"),))
    house = await rs.create_routine(ALEX, "Morning", "waking", visibility="family", steps=("feed the cat",))
    d, h = await rs.day_copy(ALEX, med["id"]), await rs.day_copy(None, house["id"])
    before = len(_asks(door, 2))
    for actor in (ALEX, SAM):
        with pytest.raises(rs.StoreError):
            await rs.act_tapped(actor, d["steps"][0]["id"], "done", verified=False)
    await asyncio.sleep(0.2)
    assert len(door.ops("door_ask")) == before
    assert (await rs.act_tapped(None, h["steps"][0]["id"], "done", verified=False))["state"] == "done"
    told = _asks(door, before + 1)[-1]
    assert told["verb"] == "routine.tick" and told.get("via") == "panel" and told["person"] == "panel" and told["owner"] == ALEX


def test_the_door_sits_in_the_one_writer_and_every_entry_point_takes_its_stamps_first():
    """Control run: with ``stamps_at = routine_door.stamps_now()`` moved after ``_load`` in ``add_step`` this fails."""
    import ast

    src = (SVC / "routines_store.py").read_text("utf-8")
    tree = ast.parse(src)
    for name in ("create_routine", "add_step", "add_one_off", "_apply"):
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
        body = fn.body[1:] if isinstance(fn.body[0], ast.Expr) and isinstance(getattr(fn.body[0], "value", None), ast.Constant) else fn.body
        assert ast.unparse(body[0]) == "stamps_at = routine_door.stamps_now()", name
        text = ast.unparse(fn)
        assert ("routine_door.ask(" in text) != (name == "_apply") and ("routine_door.told(" in text) == (name == "_apply"), name
    for rel in ("routines_tier.py", "fast_tiers.py"):
        assert "routine_door" not in (SVC / rel).read_text("utf-8"), rel
    assert tuple(os_shadow.AREAS["routines"].verbs)[:3] == (routine_door.CREATE, routine_door.EDIT, routine_door.DELETE)
    assert set(routine_door.TOLD.values()) <= set(os_shadow.AREAS["routines"].verbs)
