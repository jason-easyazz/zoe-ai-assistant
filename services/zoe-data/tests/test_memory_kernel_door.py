"""``ZOE_OS_MEMORY=kernel``: a MEMBER's change to a memory row goes to the Zoe OS kernel, inside the one writer
(``memory_service.MemoryService``; ``memory_door.py``). Default off.

  * flag off (any value but ``kernel``) = ``main`` exactly: every scenario of ``tests/memory_scenarios.py`` gives the record of
    main, and the kernel is never reached;
  * door on and the kernel allowing = the same record (the door changes nothing the store is made to do);
  * remember / correct / approve ask FIRST; a refusal is final (nothing written, ``MemoryRefused``); a kernel that is down, old
    or slow = the change proceeds, ``not_checked``;
  * a forget (reject, archive, erase) is MADE FIRST and told afterwards whatever the kernel does; a refusal is only the record
    saying objected, and the erase stands;
  * an AUTOMATIC writer is neither asked nor told;
  * only ids and closed codes cross: never the fact, its excerpt, a tag or a reason;
  * the acting member is who asked (a curator on a member's row is the curator); nobody identified asks as the panel and is
    refused; a member inside an open voice-verified panel session is that member.

Each test names the control that was run against it. Invented people and words only.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import shutil
import tempfile
import time
from pathlib import Path

import pytest

import kernel_door
import memory_actor
import memory_door
import memory_scenarios as scenarios
import os_shadow
import user_erase_gate
from memory_scenarios import ANN, BEN, NEW, OLD, OTHER
from test_kernel_door import AreaKernel

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]
ON_MAIN = scenarios.unpack(json.loads((Path(__file__).parent / "fixtures" / "memory_as_on_main.json").read_text("utf-8")))
OTHER_FLAGS = ("ZOE_OS_LISTS", "ZOE_OS_REMINDERS", "ZOE_OS_ALARMS", "ZOE_OS_CALENDAR", "ZOE_OS_NOTES", "ZOE_OS_JOURNAL", "ZOE_OS_PEOPLE",
               "ZOE_OS_MUSIC", "ZOE_OS_HOME")
WORDS = ("Teddy", "Rex", "dog", "quiet", "mornings", "bins", "Tuesday")


@pytest.fixture
def door(monkeypatch):
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ANN, BEN]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")
    for other in OTHER_FLAGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    os_shadow._reset_for_tests()
    os_shadow.start_doors()                 # as main's lifespan does at start-up: a told change never starts the worker
    user_erase_gate.reset()
    k.state = state
    scope = kernel_door.request_scope()          # the test plays the request: ONE snapshot, as the middleware takes it (strict scope)
    scope.__enter__()
    yield k
    scope.__exit__(None, None, None)
    scenarios._restore()
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    k.close()
    shutil.rmtree(state, ignore_errors=True)


def _asks(door, verb=None) -> list:
    return [a for a in door.ops("door_ask") if verb is None or a["verb"] == verb]


def _wait(door, n, verb=None, timeout=3.0) -> list:
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(_asks(door, verb)) < n:
        time.sleep(0.01)
    return _asks(door, verb)


def _reports(door, n, timeout=3.0) -> list:
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(door.ops("door_report")) < n:
        time.sleep(0.01)
    return door.ops("door_report")


def _lines(caplog) -> list:
    return [r.getMessage() for r in caplog.records if "ZOE_OS_ACT" in r.getMessage() and "area=memory" in r.getMessage()]


async def _settled(caplog, n, timeout=3.0, verb=None):
    """Wait for ``n`` memory lines (of ``verb`` only, when given: then only those are returned). A wait for one verb must
    count that verb: lines of another verb captured earlier (a remember logged while the os_shadow logger already let INFO
    through, as it does once any test has raised the root level) would otherwise end the wait before the told lines arrive."""
    def mine():
        return [l for l in _lines(caplog) if verb is None or f"verb={verb} " in l]

    end = time.monotonic() + timeout
    while time.monotonic() < end and len(mine()) < n:
        await asyncio.sleep(0.02)
    return mine()


def _rows(w) -> dict:
    return {i: (doc, meta.get("status")) for i, (doc, meta) in w.col.rows.items()}


# ---- flag off; door on and allowing ----------------------------------------------------------------------------------------------
#: does the stored record of main keep the rows at the end? (``memory_scenarios.pack`` keeps them from the round-3 pin on; an
#: older fixture holds the writes only, and then the final rows are compared with this branch's own flag-off run instead)
MAIN_HAS_ROWS = any(e[0] == "row" for rec in ON_MAIN.values() for e in rec)


def _as_main(here: dict) -> dict:
    """Every scenario's WHOLE record (writes, audits, returns AND the rows at the end) in the shape main's fixture is stored in."""
    return here if MAIN_HAS_ROWS else {name: scenarios.writes_only(rec) for name, rec in here.items()}


def _off(monkeypatch) -> dict:
    """Every scenario with the flag off (the kernel never reached), whole records."""
    monkeypatch.setenv("ZOE_OS_MEMORY", "off")
    try:
        return scenarios.run_all()
    finally:
        monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")


@pytest.mark.parametrize("value", [None, "off", "shadow", "1"])
def test_any_other_flag_value_makes_the_store_do_exactly_what_main_did(door, monkeypatch, value):
    """The WHOLE record of every scenario, the final rows included, is main's. Control runs: with the flag check dropped from
    ``memory_door.on`` the ``never`` stub raises and the records differ; round 3, once main's record keeps its rows (the
    round-3 pin), a final row changed with no write (``World.record`` adding a key to every row) fails this - it passed while
    ``writes_only`` dropped the rows."""
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    if value is None:
        monkeypatch.delenv("ZOE_OS_MEMORY")
    else:
        monkeypatch.setenv("ZOE_OS_MEMORY", value)
    monkeypatch.setattr(os_shadow, "ask_door", never)
    monkeypatch.setattr(os_shadow, "record_door", never)
    here = scenarios.run_all()
    assert _as_main(here) == ON_MAIN
    if not MAIN_HAS_ROWS:                                   # (an older fixture: the rows against the plain flag-off run)
        assert here == _off(monkeypatch)
    assert door.ops("door_ask") == [] and door.ops("door_report") == []


@pytest.mark.parametrize("kernel", ["allow", "gone"])
def test_with_the_door_on_and_allowing_the_store_is_made_to_do_exactly_what_main_did(door, monkeypatch, kernel):
    """The door adds no write and changes no result or row when the kernel allows, and none when the kernel is DOWN either
    (every ask is ``not_checked`` and the change proceeds): the whole record of every scenario, the final rows included, is the
    flag-off record and main's. Control runs: with the door writing the row twice when allowed (a second ``_write_row`` in
    ``ingest``) every remember scenario gains a write; round 3, a final row's metadata changed with no write when the door is
    on (``World.record`` adding a key to every row under ``ZOE_OS_MEMORY=kernel``) fails this (it passed while ``writes_only``
    dropped the rows), and with
    ``not_checked`` read as a refusal in ``memory_door.ask`` the ``gone`` case fails."""
    if kernel == "gone":
        # DOWN FOR BOTH RECORDS: a kernel that is gone also cannot confirm a forget's own erase (main's behaviour, with or without
        # this door: the forget says it could not finish), so the flag-off record is taken with the kernel down too. What is
        # compared is the door alone. (The stand-in's ``close`` used to leave open connections served, so the flag-off run's
        # connection kept answering forgets after "gone"; it now closes them, as a dead kernel does.)
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 0.2)
        door.close()
    off = _off(monkeypatch)
    here = scenarios.run_all()
    assert here == off
    if kernel == "allow":
        assert _as_main(here) == ON_MAIN
    else:
        # main's record was captured with its kernel up. With the kernel down the only scenarios that may differ from it are
        # the forgets (a forget whose erase the kernel cannot confirm says it could not finish - with the flag off too, which
        # is what ``here == off`` above pins). Everything else is main's, to the row.
        as_main = _as_main(here)
        differs = sorted(k for k in set(ON_MAIN) | set(as_main) if as_main.get(k) != ON_MAIN.get(k))
        assert differs and all("forget" in k or "unwrite" in k for k in differs), differs
    if kernel == "allow":
        verbs = {a["verb"] for a in door.ops("door_ask")}
        assert verbs == set(os_shadow.AREAS["memory"].verbs)
        assert all(a["area"] == "memory" for a in door.ops("door_ask"))


# ---- asked first: remember, correct, approve ---------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_member_remembering_correcting_and_approving_each_ask_first_and_report_how_it_ended(door):
    """Control run: with the ask moved after the write in ``ingest`` the "asked before anything was written" check fails."""
    w = scenarios.World()
    seen: list = []
    real = w.col.upsert
    w.col.upsert = lambda *a, **k: (seen.append(len(_asks(door))), real(*a, **k))[1]
    row = await w.said(OLD)
    assert seen and seen[0] == 1                                                        # asked before anything was written
    held = await w.call("ingest", OTHER, user_id=ANN, source="digest", confidence=0.6, status="pending")
    await w.call("review", held.id, member=ANN, decision="approve", actor=ANN)
    await w.call("review", row.id, member=ANN, decision="edit", edits=NEW, actor=ANN, source_excerpt="no, my dog is named Rex")
    asks = _asks(door)
    assert [a["verb"] for a in asks] == ["memory.remember", "memory.approve", "memory.correct"]
    assert asks[0]["person"] == ANN and asks[0]["owner"] == ANN and "target" not in asks[0]      # no row yet: no row id
    assert asks[1]["target"] == held.id and asks[2]["target"] == row.id
    assert [r["outcome"] for r in _reports(door, 3)] == ["done", "done", "done"]


@pytest.mark.parametrize("reason", ["not_owner", "adults_only", "unknown_person"])
@pytest.mark.asyncio
async def test_a_refused_change_is_not_made_and_the_caller_is_told_why(door, reason):
    """A kernel "no" is final for every asked verb. Control run: with the refusal not raised in ``memory_door.ask`` the
    refused remember is stored."""
    w = scenarios.World()
    row = await w.said(OLD)
    held = await w.call("ingest", OTHER, user_id=ANN, source="digest", confidence=0.6, status="pending")
    before, writes, reports = _rows(w), len(w.log), len(_reports(door, 1))
    door.door = f"refuse:{reason}"
    acting = memory_actor.member(ANN)
    for call in (lambda: w.svc.ingest(NEW, user_id=ANN, source="voice_fact", acting=acting),
                 lambda: w.svc.review(row.id, decision="edit", edits=NEW, actor=ANN, acting=acting),
                 lambda: w.svc.review(held.id, decision="approve", actor=ANN, acting=acting),
                 lambda: w.svc.supersede_by(ANN, row.id, held.id, actor="voice_fact", acting=acting),
                 lambda: w.svc.flag_challenged(held.id, user_id=ANN, utterance="that is not true", acting=acting),
                 lambda: w.svc.set_curated_standing(ANN, [row.id], protect=True, actor=ANN, acting=acting)):
        with pytest.raises(memory_door.MemoryRefused) as exc:
            await call()
        assert exc.value.reason == reason and exc.value.line() and isinstance(exc.value, kernel_door.Refused)
    assert _rows(w) == before and len(w.log) == writes                                  # nothing written, nothing audited
    assert len(door.ops("door_report")) == reports


@pytest.mark.asyncio
async def test_the_callers_that_would_hide_a_refusal_say_it_instead(door, monkeypatch):
    """The spoken remember (``intent_router.execute_intent``, the brain's ``memory_store``) and the brain's memory tools
    (``mcp_server.handle_tool``: ``memory_add``, ``memory_review``, ``memory_forget``) catch every error as an outage; each
    change the kernel refuses now answers with the refusal's sentence and writes nothing. Run for real, with the kernel
    refusing: only the database handle and the role lookup of the tool entry are fakes. ``memory_forget`` is a forget: never
    asked, so the kernel's "no" does not stop it (the row is hidden, as with the door off). Controls run (``controls.py``;
    each fails this test): the spoken remember answering "Saved." on a refusal; ``memory_add`` returning ``{"status":
    "added"}`` on a refusal; ``memory_review`` swallowing the refusal (``pass``: the tool then reports an error that is not
    the sentence)."""
    import contextlib

    import intent_router
    import mcp_server

    @contextlib.asynccontextmanager
    async def no_db():
        yield None

    async def role(_db, _uid, _hint, _source):
        return "member"

    monkeypatch.setattr(mcp_server, "_pg_get_db", no_db)
    monkeypatch.setattr(mcp_server, "_lookup_actor_role", role)
    w = scenarios.World()
    row = await w.said(OLD)
    held = await w.call("ingest", OTHER, user_id=ANN, source="digest", confidence=0.6, status="pending")
    before, writes = _rows(w), len(w.log)
    door.door = "refuse:not_owner"
    sentence = memory_door.MemoryRefused("not_owner").line()
    assert sentence

    said = await intent_router.execute_intent(intent_router.Intent("memory_store", {"text": NEW}), ANN)
    assert said == sentence

    async def tool(name, **args):
        return json.loads(await mcp_server.handle_tool(name, {"_user_id": ANN, **args}))

    assert await tool("memory_add", content=NEW) == {"error": sentence, "status": "refused"}
    assert await tool("memory_review", memory_id=row.id, decision="edit", edits=NEW) == {"error": sentence, "status": "refused"}
    assert await tool("memory_review", memory_id=held.id, decision="approve") == {"error": sentence, "status": "refused"}
    assert _rows(w) == before and len(w.log) == writes                       # nothing written, nothing audited
    assert [a["verb"] for a in _asks(door)][-4:] == ["memory.remember", "memory.remember", "memory.correct", "memory.approve"]

    gone = await tool("memory_forget", memory_id=held.id)                   # a forget is made whatever the kernel says
    assert gone.get("status") == "rejected" and w.col.rows[held.id][1]["status"] == "rejected", gone


@pytest.mark.parametrize("how, reason", [("slow", "timeout"), ("gone", "unreachable"), ("old_kernel", "old_kernel")])
@pytest.mark.asyncio
async def test_a_change_proceeds_not_checked_when_the_kernel_cannot_answer(door, caplog, monkeypatch, how, reason):
    """Control run: with ``not_checked`` treated as a refusal in ``memory_door.ask`` nothing is stored."""
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 0.2)
    if how == "slow":
        door.delay = 0.8
    elif how == "gone":
        door.close()
    else:
        door.door = "old_kernel"
    w = scenarios.World()
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        row = await w.said(OLD)
        lines = await _settled(caplog, 1)
    assert row is not None and row.id in w.col.rows
    assert lines and "decision=not_checked" in lines[0] and "verb=memory.remember" in lines[0], (lines, reason)


# ---- forget: made first, told afterwards, never asked ------------------------------------------------------------------------------
@pytest.mark.parametrize("kernel", ["allow", "refuse:unknown_person", "refuse:not_owner", "slow", "gone"])
@pytest.mark.asyncio
async def test_a_forget_happens_exactly_as_with_the_door_off_whatever_the_kernel_does_and_is_told_afterwards(door, caplog, monkeypatch, kernel):
    """The door puts NOTHING in front of a forget: under each kernel condition a reject and an erase end exactly as they do
    with the flag off (the existing fail-closed forget step is main's and is untouched: it alone decides what a kernel that
    is down means for an erase), nothing is asked before the row changes, and the call does not wait for the kernel. A kernel
    "no" (someone off the roster, say) only makes the record say objected: the erase stands. Control run: with the forget
    asked first (``tell_after`` asking and raising) the refusing kernel keeps the row."""
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 1.0)

    async def forget(flag):
        monkeypatch.setenv("ZOE_OS_MEMORY", flag)
        door.door, door.delay = "allow", 0
        os_shadow._reset_for_tests()
        w = scenarios.World()
        row = await w.said(OLD)
        keep = await w.said(OTHER)
        told_before = len(_asks(door, "memory.forget"))
        at_write: list = []
        for name in ("update", "delete"):
            real = getattr(w.col, name)
            setattr(w.col, name, lambda *a, _real=real, **k: (at_write.append(len(_asks(door, "memory.forget")) - told_before), _real(*a, **k))[1])
        if kernel == "slow":
            door.delay = 0.8
        elif kernel == "gone":
            door.close()
        else:
            door.door = kernel
        acting, ended, started = memory_actor.member(ANN), [], time.monotonic()
        for step in (lambda: w.svc.review(row.id, decision="reject", actor=ANN, acting=acting),
                     lambda: w.svc.erase_rows(ANN, [row.id], actor=ANN, acting=acting)):
            try:
                await step()
                ended.append("made")
            except Exception as exc:  # noqa: BLE001 - main's own fail-closed step, compared with the flag off below
                ended.append(type(exc).__name__)
        took = time.monotonic() - started
        scenarios._restore()
        return row, ended, sorted((i, st) for i, (_d, st) in _rows(w).items()), at_write, took, told_before, keep

    with caplog.at_level(logging.INFO, logger="os_shadow"):
        row, ended, rows, at_write, took, told_before, keep = await forget("kernel")
        # a reject and an erase in ONE request are one forget: told once (``memory_door._first_told``); waited for as two
        told = _wait(door, told_before + 2, "memory.forget", timeout=1.0)[told_before:] if kernel != "gone" else []
        lines = await _settled(caplog, len(told), verb="memory.forget")
    _row, ended_off, rows_off, _w, took_off, _t, _k = await forget("off")
    assert ended == ended_off and [st for _i, st in rows] == [st for _i, st in rows_off]      # exactly as with the door off
    assert ended[0] == "made" and (keep.id, "approved") in rows                         # the reject always happens
    assert at_write and at_write[0] == 0                                                # nothing was asked before the row changed
    assert took < took_off + 0.5, (took, took_off)                                      # and the kernel was not waited for
    if kernel in ("allow", "refuse:unknown_person", "refuse:not_owner"):
        assert ended == ["made", "made"] and not any(i == row.id for i, _st in rows)
        assert [(a["person"], a.get("target"), a["owner"]) for a in told] == [(ANN, None, ANN)]    # never the row (a hash of it)
        want = "recorded" if kernel == "allow" else "objected"
        assert len(lines) == 1 and all(f"decision={want}" in l for l in lines), lines


@pytest.mark.asyncio
async def test_a_forget_that_did_not_happen_is_not_told(door):
    """The store failing under a reject: the call raises and the kernel hears nothing. Control run: with ``_close`` telling
    whatever the outcome, the failed reject is told."""
    w = scenarios.World()
    row = await w.said(OLD)

    def broken(*a, **k):
        raise RuntimeError("store down")

    w.col.update = w.col.upsert = broken
    with pytest.raises(Exception):
        await w.svc.review(row.id, decision="reject", actor=ANN, acting=memory_actor.member(ANN))
    await asyncio.sleep(0.3)
    assert _asks(door, "memory.forget") == [] and w.col.rows[row.id][1]["status"] == "approved"


@pytest.mark.asyncio
@pytest.mark.parametrize("ids_of", ["none of the member's", "empty"])
async def test_a_forget_that_removed_no_row_is_not_told(door, ids_of):
    """``erase_rows`` answers ``{"rows_removed": 0}`` for an empty request and for ids none of which are the member's: no
    forget happened, so the kernel is told nothing. Control run: with ``memory_door._made`` back to "anything but None /
    False" (the old success check), both calls are told as forgets."""
    w = scenarios.World()
    other = await w.said(OTHER, user=BEN)                                           # another member's row
    ids = [other.id] if ids_of != "empty" else []
    out = await w.svc.erase_rows(ANN, ids, actor=ANN, acting=memory_actor.member(ANN))
    assert out == {"rows_removed": 0} or out.get("rows_removed") == 0
    await asyncio.sleep(0.3)
    assert _asks(door, "memory.forget") == [] and other.id in w.col.rows
    # and a forget that DID remove a row is told (the same call, the member's own row)
    mine = await w.said(OLD)
    await w.svc.erase_rows(ANN, [mine.id], actor=ANN, acting=memory_actor.member(ANN))
    assert len(_wait(door, 1, "memory.forget")) == 1


def _orders_against_a_forget(door) -> None:
    """Make the fake kernel keep the REAL kernel's order (``labs/zoe-os/zoe_os/door.py``): a whole-member forget leaves that
    member's erase mark, an AREA forget their mark for that area, and an ask naming them whose stamp is not strictly newer than
    a mark that holds it is answered ``erased``, nothing written. An area mark does not hold a told forget (``Area.forgets``)."""
    real, marks, area_marks = door._answer, {}, {}

    def answer(conn, skill, req):
        args = req["args"]
        if req["op"] == "forget" and "stamp" in args:
            (area_marks if "area" in args else marks)[args["subject"]] = list(args["stamp"])
        held = {**marks, **({} if args.get("verb") == "memory.forget" else
                            {m: max(st, marks.get(m, st)) for m, st in area_marks.items()})}
        if req["op"] == "door_ask" and any(m in held and list(st) <= held[m] for m, st in (args.get("stamps") or {}).items()):
            return door._refuse(conn, req, "erased")
        return real(conn, skill, req)

    door._answer = answer


@pytest.mark.asyncio
async def test_a_members_row_forget_is_recorded_once_after_its_memory_area_forget(door, caplog):
    """What is LOGGED for a member's forget of a row, against a kernel that keeps the real order. Owner decision 2026-12-01
    (the switch-on rehearsal: a single-turn forget wiped the member's record in EVERY area, and its own report was refused
    ``erased``): a row forget now forgets only the member's MEMORY-area records in the kernel (``area="memory"``), and that
    area's mark does not hold back the told forget, so each told forget is ``decision=recorded`` and names no row. The same
    for someone else's forget of that member's row (a curator). The kernel's half: ``labs/zoe-os/tests/test_area_forget.py``.
    Control run: with ``forget_for_erase`` back to the whole member (``"memory"`` dropped from its ``_forget`` call) the
    forget carries no ``area`` and this fails.
    The two remembers before it are CAPTURED on purpose (the os_shadow logger lets INFO through from the start, as it does in
    a CI shard once another test has raised the root level). Control run: with the wait counting memory lines of any verb
    (the old ``_settled(caplog, 2)`` then filtering) the two remember lines end the wait at once and only the first told
    forget has arrived: ``len(lines) == 2`` fails on every run, as it did on GitHub."""
    caplog.set_level(logging.INFO, logger="os_shadow")
    _orders_against_a_forget(door)
    w = scenarios.World()
    mine, theirs = await w.said(OLD), await w.said(OTHER)
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        curator = memory_actor.member(BEN)                       # built at the entry point, before the member is forgotten
        await os_shadow.forget_for_erase(ANN)
        assert door.ops("forget")[-1]["area"] == "memory"
        assert await w.svc.review(theirs.id, decision="reject", actor=BEN, origin="curator", acting=curator) is not None
        await w.svc.erase_rows(ANN, [mine.id], actor=ANN, acting=memory_actor.member(ANN))
        lines = await _settled(caplog, 2, verb="memory.forget")
    told = _wait(door, 2, "memory.forget")
    assert [(a["person"], a["owner"], a.get("target")) for a in told] == [(BEN, ANN, None), (ANN, ANN, None)]
    assert len(lines) == 2 and all("decision=recorded" in l for l in lines), lines
    assert mine.id not in w.col.rows                              # the forget itself happened


@pytest.mark.asyncio
async def test_an_admins_whole_member_forget_names_whose_memory_was_erased(door):
    """An administrator erasing ANOTHER member (``delete_user``, as the route lets an admin) is told with that member as the
    owner, as the member's own erase is (the kernel's erase-stamp order then records nothing naming them). Controls run: with
    ``delete_user`` telling ``owner=None`` for another member's erase (the old code) the admin's told forget has no owner and
    this fails; with the door's report back INSIDE the erase span (the old decorator order) both told forgets are dropped
    unsent (``os_shadow.record_door``: ``erasing``) and this fails."""
    w = scenarios.World()
    await w.said(OLD)
    keep = await w.said(OTHER, user=BEN)
    assert await w.svc.delete_user(ANN, actor=BEN, reason="right to be forgotten", acting=memory_actor.member(BEN)) == 1
    mine = await w.said("User's cat is named Womble.", user=BEN)
    assert await w.svc.delete_user(BEN, actor=BEN, acting=memory_actor.member(BEN)) == 2
    told = _wait(door, 2, "memory.forget")
    assert [(a["person"], a.get("owner")) for a in told] == [(BEN, ANN), (BEN, BEN)]
    assert keep.id not in w.col.rows and mine.id not in w.col.rows


@pytest.mark.asyncio
async def test_a_whole_member_forget_that_removed_no_row_is_not_told(door):
    """``delete_user`` answers the number of rows removed: an admin's erase of a member with no rows answers 0, a forget that
    did not happen, and the kernel is told nothing (the erase of a member WITH rows, right after, is told). Control run: with
    ``memory_door._made`` back to the identity check (``out is False``: an int 0 counts as made) the empty erase is told."""
    w = scenarios.World()
    keep = await w.said(OTHER, user=BEN)
    assert await w.svc.delete_user(ANN, actor=BEN, acting=memory_actor.member(BEN)) == 0
    await asyncio.sleep(0.3)
    assert _asks(door, "memory.forget") == [] and keep.id in w.col.rows
    assert await w.svc.delete_user(BEN, actor=BEN, acting=memory_actor.member(BEN)) == 1
    assert [a.get("owner") for a in _wait(door, 1, "memory.forget")] == [BEN]


def test_every_answer_a_doored_method_gives_is_read_as_made_or_not():
    """The return shapes of the seven doored methods (``ingest`` / ``review``: a row or None; ``supersede_by`` /
    ``flag_challenged``: a bool; ``delete_user`` / ``set_curated_standing``: a count; ``erase_rows``: ``{"rows_removed": n}``):
    no real change reads as not made, and no empty one as made. Control run: ``_made`` without its bool / int lines fails on
    ``0``."""
    import memory_service

    row = memory_service.MemoryRef(id="m1", text="x", metadata={})
    made = [row, True, 1, 3, {"rows_removed": 2, "audit_removed": 0}]
    not_made = [None, False, 0, {"rows_removed": 0}, {"rows_removed": None}, {"rows_removed": "x"}]
    assert [memory_door._made(v) for v in made] == [True] * len(made)
    assert [memory_door._made(v) for v in not_made] == [False] * len(not_made)


@pytest.mark.parametrize("flag,who", [("off", "member"), ("kernel", "automatic"), ("off", "automatic")])
def test_erase_rows_reads_its_ids_exactly_as_main_does_off_the_door(door, monkeypatch, flag, who):
    """With the door off, or for an automatic writer, ``erase_rows`` does not copy ``ids`` up front: an iterator is consumed
    only where main consumes it (after the user check), so a call that fails that check leaves it untouched. Control run: with
    the up-front ``ids = list(ids)`` back outside ``memory_door.on`` this fails (the iterator is drained before the refusal)."""
    import memory_service

    monkeypatch.setenv("ZOE_OS_MEMORY", flag)
    os_shadow._reset_for_tests()
    w = scenarios.World()
    pulled: list = []

    def ids():
        for i in ("a1", "a2"):
            pulled.append(i)
            yield i

    acting = memory_actor.member(ANN) if who == "member" else memory_actor.AUTOMATIC
    with pytest.raises(memory_service.MemoryServiceError):
        asyncio.run(w.svc.erase_rows("", ids(), actor="x", acting=acting))
    scenarios._restore()
    assert pulled == []


# ---- automatic writers -----------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_automatic_writer_is_neither_asked_nor_told(door):
    """Control run: with ``memory_door.on`` true for AUTOMATIC the extractor's ingest raises (no member id to send)."""
    w = scenarios.World()
    row = await w.said(OLD)                                                              # the member: one ask
    new = await w.call("ingest", NEW, user_id=ANN, source="chat_regex", confidence=0.8)
    await w.call("review", row.id, decision="edit", edits=NEW, actor="chat_regex")
    other = await w.call("ingest", OTHER, user_id=ANN, source="digest", confidence=0.5)
    await w.call("review", other.id, decision="reject", actor="operator")
    await w.call("erase_rows", ANN, [other.id], actor="synthesis_undo")
    await w.call("sweep_soft_archive", user_id=ANN, actor="decay_sweep", min_age_days=0, score_threshold=1.0)
    assert new is not None
    await asyncio.sleep(0.2)
    assert [a["verb"] for a in _asks(door)] == ["memory.remember"]
    for kind in ("member", "automatic"):
        assert kind in {who for who, _n in __import__("memory_writers").SITES.values()}


# ---- what crosses ------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_kernel_is_told_the_scope_the_row_is_stored_with_wherever_it_was_stated(door):
    """PRIVACY (#2708 round 5): with no ``scope`` argument the store takes ``metadata["scope"]`` as the row's scope, but the
    door read the argument alone and told the kernel ``private`` for a row then stored for the whole house. Both read one
    field (``memory_service._event_scope``); the argument still wins when both are given.
    Control run: with the door's ``_event_scope(scope, metadata)`` put back to ``scope`` the first ask says ``private``."""
    w = scenarios.World()
    by_meta = await w.call("ingest", "The bins go out on Tuesday.", member=ANN, user_id=ANN, source="voice_fact", confidence=0.9,
                           metadata={"scope": "shared"}, source_excerpt="the bins go out on Tuesday")
    both = await w.call("ingest", "User's dog is named Womble.", member=ANN, user_id=ANN, source="voice_fact", confidence=0.9,
                        scope="personal", metadata={"scope": "shared"}, source_excerpt="my dog is named Womble")
    asks = _wait(door, 2)
    assert [a.get("visibility") for a in asks] == ["household", "private"]
    stored = [w.col.rows[r.id][1].get("visibility") for r in (by_meta, both)]
    assert stored == ["family", "personal"]                       # what the kernel was told IS what was stored


@pytest.mark.asyncio
async def test_an_ask_carries_ids_and_closed_codes_only_never_the_memory(door, caplog):
    """Control run: with the row's text sent as the target (``_ids`` not filtering to an id) the words assertion fails."""
    w = scenarios.World()
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        row = await w.said(OLD, tags=["dog"], metadata={"note": "Teddy"})
        house = await w.call("ingest", "The bins go out on Tuesday.", member=ANN, user_id=ANN, source="voice_fact", confidence=0.9,
                             scope="shared", source_excerpt="the bins go out on Tuesday")
        await w.call("review", row.id, member=ANN, decision="edit", edits=NEW, actor=ANN, note="Rex is the dog",
                     source_excerpt="no, my dog is named Rex")
        await w.call("review", house.id, member=ANN, decision="archive", actor=ANN)
        lines = await _settled(caplog, 4)
    asks = _wait(door, 4)
    allowed = {"area", "verb", "person", "target", "owner", "visibility", "stamps", "via", "turn"}
    assert all(set(a) <= allowed for a in asks), [sorted(a) for a in asks]
    assert [a.get("visibility") for a in asks] == ["private", "household", "private", "household"]
    sent = json.dumps(door.calls, default=str) + " ".join(lines)
    assert not [word for word in WORDS if word.lower() in sent.lower()]
    assert all(ANN in json.dumps(a) for a in asks) and len(lines) == 4


@pytest.mark.asyncio
async def test_the_acting_member_is_who_asked_not_whose_row_it_is(door):
    """A curator, an admin, a guardian: the ask names THEM as the person and the row's owner as the owner. Control run: with
    the owner sent as the person the assertion fails."""
    w = scenarios.World()
    row = await w.said(OLD)
    await w.call("review", row.id, member=BEN, decision="edit", edits=NEW, actor="curator", origin="curator")
    await w.call("review", row.id, member=BEN, decision="reject", actor=BEN, origin="admin")
    asks = _wait(door, 3)
    assert [(a["verb"], a["person"], a["owner"]) for a in asks[1:]] == [("memory.correct", BEN, ANN), ("memory.forget", BEN, ANN)]


# ---- the panel -------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_nobody_identified_asks_as_the_panel_and_a_member_asks_as_themself(door):
    """At the door: a member's id asks as the member; ``guest`` (the turn's user with no voice session open, see the next
    test for the turn path that decides it) asks as the panel and is refused (the store then drops a guest's fact exactly as
    it always did). Control run: with ``_ids`` sending ``guest`` as a person the panel assertion fails."""
    w = scenarios.World()
    assert await w.said(OLD, user=ANN) is not None
    door.door = "refuse:not_owner"
    assert await w.svc.ingest(NEW, user_id="guest", source="voice_fact", acting=memory_actor.member("guest")) is None
    asks = _asks(door)
    assert asks[0]["person"] == ANN and "via" not in asks[0]
    assert asks[1].get("via") == "panel" and asks[1]["person"] == "panel" and "owner" not in asks[1]       # the word, never an id
    assert len(w.col.rows) == 1


@pytest.mark.asyncio
async def test_a_panel_voice_turn_reaches_the_memory_door_as_the_member_only_while_their_voice_session_is_open(door, monkeypatch):
    """Round 4: the REAL turn path, end to end. ``routers.voice_tts.voice_command`` (its real identity block: the speaker
    claim, its threshold and consent gate, ``voice_session``) -> the real conversation tiers (``fast_tiers.resolve``) -> the
    real spoken "remember that ..." (``ask_to_remember``) -> the real ``MemoryService.ingest`` and its door -> the kernel (a
    fake socket). Faked only at the edges: the panel-session table, the chat save, TTS, Skybridge, the brain lanes (the
    ``test_voice_identity_freshness`` wiring) and the store's collection (``memory_scenarios.World``).

    Ann's verified voice opens the panel's voice session: her "remember that ..." reaches the door asking as HER. The session
    then lapses (its TTL passes); the next "remember that ..." on the same panel is a guest's: nothing reaches the door as
    her and nothing is stored as hers. Controls run (``controls.py``; each fails this test): ``voice_command`` handing the
    turn's user on without the accepted claim (``effective_user`` from ``None`` instead of ``identified_user_id``: a verified
    session's turn is a guest's); ``voice_command`` taking the member of the panel's voice session as it stood before this
    turn, lapsed or not (a closed session attributed to the member)."""
    import sys

    import fast_tiers
    import intent_router
    import test_voice_identity_freshness as vf

    seen = vf._wire(monkeypatch, vf._PanelStore(), skybridge_handles=False)
    monkeypatch.setitem(sys.modules, "fast_tiers", fast_tiers)              # the real tiers and router: only the edges are fakes
    monkeypatch.setitem(sys.modules, "intent_router", intent_router)

    async def consented(_uid, *_model):
        return True

    monkeypatch.setattr(vf.voice_tts, "_voice_claim_consented", consented)
    vs = vf._voice_session_on(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(vs, "_clock", lambda: clock[0])
    w = scenarios.World()

    await vf._turn(seen, "remember that the bins go out on Tuesday", **vf._voice_claim(ANN))
    assert vs.active_member(vf.PANEL) == ANN
    asks = _wait(door, 1, "memory.remember")
    assert [(a["person"], a.get("owner")) for a in asks] == [(ANN, ANN)] and "via" not in asks[0]
    assert [meta.get("user_id") for _doc, meta in w.col.rows.values()] == [ANN]

    clock[0] += vs.ttl_s() + 1                                               # the session lapses with nobody speaking
    await vf._turn(seen, "remember that my dog is called Teddy")
    assert vs.active_member(vf.PANEL) is None
    time.sleep(0.3)                                                           # an ask, had there been one, has landed
    assert [a["person"] for a in _asks(door)] == [ANN]                        # nothing more asked: not as her, not at all
    assert [meta.get("user_id") for _doc, meta in w.col.rows.values()] == [ANN]
    assert not any("Teddy" in doc for doc, _meta in w.col.rows.values())


@pytest.mark.asyncio
async def test_a_voice_turn_asks_with_the_stamp_from_when_its_request_began(door, monkeypatch):
    """The request scope on the REAL voice route: ``routers.voice_tts.voice_command`` (the same wiring as the test above), run
    inside the real ``middleware.request_scope.RequestScopeMiddleware`` over ASGI. Ann's forget is confirmed while the route
    awaits its identity check (the voice claim's consent): the "remember that ..." it then asks about carries the stamp from when
    the request BEGAN, not one taken after that wait. Control run (``test_request_scope.py``): ``kernel_door.stamps_now`` ignoring
    the scope -> the ask carries the post-forget stamp and this fails."""
    import sys

    import fast_tiers
    import intent_router
    import test_voice_identity_freshness as vf
    from middleware.request_scope import RequestScopeMiddleware

    seen = vf._wire(monkeypatch, vf._PanelStore(), skybridge_handles=False)
    monkeypatch.setitem(sys.modules, "fast_tiers", fast_tiers)
    monkeypatch.setitem(sys.modules, "intent_router", intent_router)

    async def consented(_uid, *_model):
        os_shadow._forget_marks[ANN] += 1               # her forget is confirmed while the route awaits this check
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(vf.voice_tts, "_voice_claim_consented", consented)
    vf._voice_session_on(monkeypatch)
    scenarios.World()
    at_entry = os_shadow.erase_stamp(ANN)

    async def route(scope, receive, send):
        await vf._turn(seen, "remember that the bins go out on Tuesday", **vf._voice_claim(ANN))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    await RequestScopeMiddleware(route)({"type": "http", "method": "POST", "path": "/api/voice/command"}, receive, send)
    asks = _wait(door, 1, "memory.remember")
    assert os_shadow.erase_stamp(ANN) != at_entry                              # the forget landed during the request
    assert asks[0]["person"] == ANN and asks[0]["stamps"][ANN] == at_entry


# ---- reports -----------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_change_the_store_did_not_make_is_reported_failed(door):
    """An allowed ask whose write was dropped or raised is closed ``failed``. Control run: with ``_close`` always saying
    ``done`` both of these say ``done``."""
    w = scenarios.World()
    acting = memory_actor.member(ANN)
    assert await w.svc.ingest("My card number is 4111 1111 1111 1111.", user_id=ANN, source="voice_fact", acting=acting) is None
    with pytest.raises(Exception):
        await w.svc.ingest(OLD, user_id=ANN, source="voice_fact", scope="no-such-scope", acting=acting)
    assert [r["outcome"] for r in _reports(door, 2)] == ["failed", "failed"]


# ---- structure ---------------------------------------------------------------------------------------------------------------------
def test_every_method_a_member_reaches_has_the_door_and_the_rest_have_only_automatic_callers():
    """Control run: with ``@_memory_door.reporting`` dropped from ``review`` this fails; a member site added on a method that
    has no door (``relink_entity``) fails it too."""
    import memory_writers

    tree = ast.parse((SVC / "memory_service.py").read_text("utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MemoryService")
    doored = set()
    for fn in cls.body:
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in memory_writers.MUTATING:
            decorated = any(ast.unparse(d) == "_memory_door.reporting" for d in fn.decorator_list)
            calls = {n.func.attr for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                     and ast.unparse(n.func.value) == "_memory_door"}
            assert decorated == bool(calls & {"ask", "tell_after"}), fn.name
            if decorated:
                doored.add(fn.name)
    assert doored == {"ingest", "review", "supersede_by", "set_curated_standing", "flag_challenged", "erase_rows", "delete_user"}
    reached = {method for (_mod, _fn, method), (who, _n) in memory_writers.SITES.items() if who in ("member", "passes_on")}
    assert reached <= doored, reached - doored
    assert tuple(os_shadow.AREAS["memory"].verbs) == (memory_door.REMEMBER, memory_door.CORRECT, memory_door.APPROVE, memory_door.FORGET)
    src = (SVC / "memory_door.py").read_text("utf-8")
    assert "labs" not in src.replace("docs/knowledge", "") and "forget_for_erase(" not in src.replace("``os_shadow.forget_for_erase``", "")


# ---- round 5 (#2700, fixed here where the call knows who is acting) ---------------------------------------------------------------
from typing import Optional  # noqa: E402


class _PeopleDb:
    """The address book's one read the edge-dispute ask makes: ``{contact id: (owner, visibility)}``, answered as the table does
    (``people.user_id`` / ``visibility``; ``deleted = 0``)."""

    def __init__(self, contacts: dict, edges: Optional[dict] = None):
        self.contacts, self.reads = contacts, []
        self.edges = edges or {}             # {edge id: the edge's CURRENT first contact} (a merge rewrites it)

    async def execute(self, sql, params=()):
        if "FROM person_relationships" in sql:                    # which contact the change will be made to
            now = self.edges.get(params[0])
            row = None if now is None else {"person_a_id": now}
        else:
            assert "FROM people" in sql and "deleted = 0" in sql
            self.reads.append(params)
            found = self.contacts.get(params[0])
            row = None if found is None else {"user_id": found[0], "visibility": found[1]}

        class _Cursor:
            @staticmethod
            async def fetchone():
                return row

        return _Cursor()


@pytest.mark.asyncio
async def test_a_second_member_approving_a_dispute_about_a_household_contact_is_asked_as_household_and_applied(door):
    """Round 10 (#2708): the ask carried ``visibility=None`` (private to the kernel), so BEN approving a candidate about a
    HOUSEHOLD contact in ANN's book was refused ``not_owner`` while main applies it. The ask now carries the contact's stored
    owner and visibility. A PRIVATE contact approved by BEN is still refused and nothing is applied; a contact that is gone is
    not asked (as main) and the edge change is applied.
    Control run: put ``visibility=None`` back in the ask in ``MemoryService._apply_edge_dispute`` and the household case is
    refused (the kernel sees a private contact), so this fails."""
    import contextlib

    import db_pool
    import people_service
    import person_extractor

    applied: list = []
    book = _PeopleDb({"p-demo-0001": (ANN, "family"), "p-demo-0003": (ANN, "private")})

    async def apply(db, user_id, edge_id, **kw):
        applied.append((edge_id, kw.get("person_a_id")))
        return "edge-demo-new"

    @contextlib.asynccontextmanager
    async def handle():
        yield book

    scenarios._setenv("ZOE_OS_PEOPLE", "kernel")
    scenarios._set(person_extractor, "apply_edge_dispute", apply)
    scenarios._set(db_pool, "get_db_ctx", handle)
    w = scenarios.World()
    stamps_at = people_service.stamps_now()
    ben = memory_actor.member(BEN)

    def meta(a):
        return {"edge_new_rel": "sibling", "edge_person_a_id": a, "edge_person_b_id": "p-demo-0002"}

    # a household contact: asked as household, as its stored owner, and allowed
    assert await w.svc._apply_edge_dispute(ANN, meta("p-demo-0001"), "edge:e-demo-0001", acting=ben, stamps_at=stamps_at) == "edge-demo-new"
    (ask,) = _wait(door, 1, "contact.edit")
    assert (ask["area"], ask["person"], ask["owner"], ask["target"], ask["visibility"]) == ("people", BEN, ANN, "p-demo-0001", "household")
    assert applied == [("e-demo-0001", "p-demo-0001")]

    # a PRIVATE contact of ANN's: the kernel refuses a second member, nothing is applied, the candidate stays disputed
    door.door = "refuse:not_owner"
    assert await w.svc._apply_edge_dispute(ANN, meta("p-demo-0003"), "edge:e-demo-0002", acting=ben, stamps_at=stamps_at) is None
    assert [a["visibility"] for a in _asks(door, "contact.edit")][-1] == "private" and len(applied) == 1
    door.door = "allow"

    # no such contact (and no edge naming a live one): nothing to ask about, so nothing is changed unasked
    before = len(_asks(door, "contact.edit"))
    assert await w.svc._apply_edge_dispute(ANN, meta("p-demo-gone"), "edge:e-demo-0003", acting=ben, stamps_at=stamps_at) is None
    assert len(_asks(door, "contact.edit")) == before and len(applied) == 1

    # Review round 12 (#2708): the candidate's first contact was MERGED away (soft-deleted) and the edge now ends at the
    # SURVIVING contact, which is ANN's private one. The ask is about the contact the change will really be made to, so BEN is
    # refused and nothing is applied. Control run: read only the candidate's old id (drop the person_relationships read) and
    # this is "no such contact" -> with the old not-asked-then-applied path the surviving private contact was changed unasked.
    book.edges["e-demo-0004"] = "p-demo-0003"
    door.door = "refuse:not_owner"
    assert await w.svc._apply_edge_dispute(ANN, meta("p-demo-merged-away"), "edge:e-demo-0004", acting=ben, stamps_at=stamps_at) is None
    last = _asks(door, "contact.edit")[-1]
    assert (last["target"], last["visibility"]) == ("p-demo-0003", "private") and len(applied) == 1
    door.door = "allow"
    book.edges["e-demo-0005"] = "p-demo-0001"                        # merged into a HOUSEHOLD contact: asked as household, applied
    assert await w.svc._apply_edge_dispute(ANN, meta("p-demo-merged-away"), "edge:e-demo-0005", acting=ben, stamps_at=stamps_at) == "edge-demo-new"
    assert _asks(door, "contact.edit")[-1]["visibility"] == "household" and len(applied) == 2


@pytest.mark.asyncio
async def test_a_failed_read_of_the_contact_does_not_let_the_dispute_change_through_unasked(door):
    """A fault reading the contact's owner and visibility leaves the candidate disputed and applies nothing.
    Control run: swallow the fault in the read (``stored = None`` on error) and the edge is applied unasked."""
    import contextlib

    import db_pool
    import people_service
    import person_extractor

    applied: list = []

    async def apply(db, user_id, edge_id, **kw):
        applied.append(edge_id)
        return "edge-demo-new"

    class Broken:
        async def execute(self, *a, **kw):
            raise RuntimeError("people read failed")

    @contextlib.asynccontextmanager
    async def handle():
        yield Broken()

    scenarios._setenv("ZOE_OS_PEOPLE", "kernel")
    scenarios._set(person_extractor, "apply_edge_dispute", apply)
    scenarios._set(db_pool, "get_db_ctx", handle)
    w = scenarios.World()
    meta = {"edge_new_rel": "sibling", "edge_person_a_id": "p-demo-0001", "edge_person_b_id": "p-demo-0002"}
    out = await w.svc._apply_edge_dispute(ANN, meta, "edge:e-demo-0001", acting=memory_actor.member(BEN), stamps_at=people_service.stamps_now())
    assert out is None and applied == [] and _asks(door, "contact.edit") == []


@pytest.mark.asyncio
async def test_a_reject_or_archive_takes_no_contacts_stamps_and_an_approve_does(door):
    """Round 10 (#2708): ``review`` took the contacts stamps for EVERY decision, so with both doors on a forget imported
    ``people_service`` and took a snapshot ahead of the erase; a fault there would have stopped the forget. Only ``approve``
    can reach a contact now. Both flags on and ``people_service`` made to raise on any use: a reject and an archive still land
    as before (the memory door told afterwards) and the contacts area is never reached; an approve takes the stamps (so it
    reaches the poisoned module and raises here).
    Control run: put the unconditional ``stamps_at = _memory_door.contacts_stamper(acting).stamps_now()`` back (the decision
    left out of the stamper) and the reject reaches the poisoned module, so this fails."""
    import sys

    class Untouchable:
        def __getattr__(self, name):
            raise RuntimeError(f"contacts area reached ({name})")

    scenarios._setenv("ZOE_OS_PEOPLE", "kernel")
    assert memory_door.contacts_too(memory_actor.member(ANN))
    scenarios._PATCH.setitem(sys.modules, "people_service", Untouchable())          # undone by the fixture's restore
    w = scenarios.World()
    acting = memory_actor.member(ANN)
    gone, shelved = await w.said(OLD), await w.said(NEW)
    await w.svc.review(gone.id, decision="reject", actor=ANN, acting=acting)
    await w.svc.review(shelved.id, decision="archive", actor=ANN, acting=acting)
    assert w.col.rows[gone.id][1]["status"] == "rejected" and w.col.rows[shelved.id][1]["status"] == "archived"
    assert len(_wait(door, 2, "memory.forget", timeout=0.6)) == 1        # one request, one member, one owner: told once
    pending = await w.said(OTHER)
    await w.svc.review(pending.id, decision="approve", actor=ANN, acting=acting)   # not an edge dispute: no contact is touched
    assert memory_door.contacts_stamper(acting, "approve").stamps_now() is acting.stamps
    assert memory_door.contacts_stamper(acting, "reject").stamps_now() is None


@pytest.mark.parametrize("path", ["correct_row", "fix"])
@pytest.mark.asyncio
async def test_a_forget_confirmed_during_a_corrections_lookups_does_not_move_the_stamp_its_ask_carries(door, path):
    """Round 8 (#2708), on the STAND-IN kernel (it only records what it is sent; the REAL kernel's own ``erased`` answer and its
    empty record are asserted by ``test_os_shadow_contract.py``'s test of the same name). The correction's entry point takes the
    member's stamps first; a forget is confirmed (``os_shadow._forget_marks`` moves) while it looks up the row's twins; the
    ``memory.correct`` ask that ``correction_apply.apply_row_correction`` then puts carries the ENTRY POINT's stamp, not the
    moved-on one. What reaches ``apply_row_correction`` is also the entry point's own ``acting`` (checked on the object).
    Control run: ``acting = memory_actor.member(user_id)`` back inside ``apply_row_correction`` -> the ask carries the moved-on
    stamp and the ``at_entry`` assertion fails (both parametrisations)."""
    import correction_apply
    import memory_space
    import provenance_answers as pa

    scenarios._setenv("ZOE_CORRECTION_APPLY", "1")
    w = scenarios.World()
    row = await w.said(OLD, excerpt="my dog is named Teddy", user_turn_id="turn0001")
    real_twins, real_apply, handed = pa.twins_of, correction_apply.apply_row_correction, []

    async def forget_meanwhile(*a, **k):
        out = await real_twins(*a, **k)
        scenarios._PATCH.setitem(os_shadow._forget_marks, ANN, os_shadow._forget_marks[ANN] + 1)       # their forget is confirmed
        return out

    async def spy(*a, **k):
        handed.append(k.get("acting"))
        return await real_apply(*a, **k)

    scenarios._set(pa, "twins_of", forget_meanwhile)
    scenarios._set(correction_apply, "apply_row_correction", spy)
    at_entry = os_shadow.erase_stamp(ANN)
    if path == "correct_row":
        assert await memory_space.correct_row(ANN, row.id, NEW, utterance="no, my dog is named Rex", svc=w.svc) == "corrected"
    else:
        exp = pa.mp.Explained(seq=1, row_id=row.id, ts=0.0, text=row.text, session_id="sess0001")
        assert (await pa.fix(ANN, "sess0001", "that's wrong, it's Rex", "Rex", exp, svc=w.svc)).startswith("Fixed")
    assert os_shadow.erase_stamp(ANN) != at_entry                              # the forget landed in between
    (ask,) = _wait(door, 1, "memory.correct")
    assert ask["person"] == ANN and ask["stamps"][ANN] == at_entry             # ... and the ask carries the stamp from the entry point
    assert len(handed) == 1 and isinstance(handed[0], memory_actor.Member) and os_shadow.erase_stamp(ANN, handed[0].stamps) == at_entry


@pytest.mark.asyncio
async def test_a_forget_confirmed_during_hold_the_facts_row_read_does_not_move_the_stamp_its_ask_carries(door):
    """Round 8 (#2708), one of the six formerly "known late" paths. ``hold_the_fact.plan`` read the history and the owner's row,
    and only then did ``_apply_update`` build the member: a forget confirmed during the row read gave the edit a NEWER stamp than
    the turn's. ``plan`` now takes the member first and hands it to ``_apply_update``. The forget lands inside ``_owner_row`` (the
    caller's read); the ``memory.correct`` ask carries the stamp from before the read. Control run: ``acting =
    memory_actor.member(user_id)`` back inside ``_apply_update`` (and its parameter dropped) -> the ask carries the moved-on stamp."""
    import hold_the_fact
    import memory_service

    w = scenarios.World()
    row = await w.said("User has a dentist appointment on Friday for a cracked molar.")

    async def history(_sid):
        return [("assistant", "You have a dentist appointment on Friday for a cracked molar."), ("user", "Which day is my dentist appointment?")]

    async def owner_row(*_a, **_k):
        scenarios._PATCH.setitem(os_shadow._forget_marks, ANN, os_shadow._forget_marks[ANN] + 1)       # their forget is confirmed
        return row

    scenarios._set(hold_the_fact, "_history", history)
    scenarios._set(hold_the_fact, "_owner_row", owner_row)
    scenarios._set(memory_service, "get_memory_service", lambda: w.svc)
    at_entry = os_shadow.erase_stamp(ANN)
    out = await hold_the_fact.plan("I checked the calendar, it moved to Thursday.", ANN, "sess0001", apply=True)
    assert out is not None and out.action == "update"
    assert os_shadow.erase_stamp(ANN) != at_entry                              # the forget landed in between
    (ask,) = _wait(door, 1, "memory.correct")
    assert ask["person"] == ANN and ask["stamps"][ANN] == at_entry             # ... and the ask carries the stamp from the entry point


@pytest.mark.asyncio
async def test_a_forget_confirmed_during_a_date_corrections_first_lookup_does_not_move_the_stamp_its_ask_carries(door):
    """Round 8 (#2708): ``correction_apply.maybe_apply`` awaited the member's opt-out before ``apply_date_correction`` built the
    member, so a forget confirmed during that read gave the date edit a newer stamp. ``maybe_apply`` now takes it first and hands it
    down. Control run: ``acting`` not handed on (``apply_date_correction`` builds its own) -> the ask carries the moved-on stamp."""
    import correction_apply
    import user_prefs

    scenarios._setenv("ZOE_CORRECTION_APPLY", "1")
    w = scenarios.World()
    await w.said("Jordan: 7/8/1991")

    async def opted_out(_user):
        scenarios._PATCH.setitem(os_shadow._forget_marks, ANN, os_shadow._forget_marks[ANN] + 1)       # their forget is confirmed
        return False

    scenarios._set(user_prefs, "is_memory_opted_out", opted_out)
    at_entry = os_shadow.erase_stamp(ANN)
    res = await correction_apply.maybe_apply("That date is wrong, we put the day before the month here", ANN, "sess0001",
                                             recent_messages=["Pat Brown has a colleague called Jordan, his birthday is 7/8/1991"],
                                             svc=w.svc, db=object())
    assert res is not None and res.kind == "date"
    assert os_shadow.erase_stamp(ANN) != at_entry
    (ask,) = _wait(door, 1, "memory.correct")
    assert ask["person"] == ANN and ask["stamps"][ANN] == at_entry


@pytest.mark.asyncio
async def test_an_approvals_contacts_ask_carries_the_stamps_from_when_the_member_asked(door):
    """Round 13 (#2708): ``review`` took a FRESH snapshot for the contacts ask, but the route awaits before it calls ``review``.
    A forget of the approver confirmed in that gap gave the contacts ask a newer stamp than the memory ask, so the kernel
    recorded ``contact.edit`` for a member it had just forgotten. The contacts ask now carries the member's own snapshot.
    Here the approver's forget is confirmed after they asked: the stamps ``review`` takes for the contacts ask are still the
    old ones (the kernel will answer ``erased`` and record nothing).
    Control run: return ``os_shadow.stamp_snapshot()`` from ``memory_door.contacts_stamper`` (a fresh copy) and this fails."""
    import os_shadow

    scenarios._setenv("ZOE_OS_PEOPLE", "kernel")
    acting = memory_actor.member(ANN)                                   # the entry point: the snapshot is taken here
    asked_at = os_shadow.erase_stamp(ANN, acting.stamps)
    scenarios._PATCH.setitem(os_shadow._forget_marks, ANN, os_shadow._forget_marks[ANN] + 1)   # their forget is confirmed
    assert os_shadow.erase_stamp(ANN) != asked_at
    handed = memory_door.contacts_stamper(acting, "approve").stamps_now()
    assert handed is acting.stamps and os_shadow.erase_stamp(ANN, handed) == asked_at


@pytest.mark.asyncio
async def test_an_approval_driven_through_review_hands_the_contacts_ask_the_stamps_from_when_the_member_asked(door):
    """Round 14 (#2708): the test above only calls ``memory_door.contacts_stamper`` and would still pass if ``review`` stopped
    handing that snapshot on. This one drives the real path: ``MemoryService.review(decision="approve")`` on a pending row that
    disputes an ``edge:`` -> ``_apply_edge_dispute`` -> the REAL ``people_service.ask_contact`` (spied, then called). The approver's
    forget is confirmed after they asked, and the stamps that REACH ``ask_contact`` are still the entry point's own snapshot
    (``acting.stamps``), so the erase stamp they carry is the pre-forget one, and so is the one on the ask the kernel saw.
    Control run: pass ``stamps_at=os_shadow.stamp_snapshot()`` to ``_apply_edge_dispute`` in ``MemoryService.review`` (a fresh
    snapshot) and this fails on the ``is acting.stamps`` assertion."""
    import contextlib

    import db_pool
    import people_service
    import person_extractor

    book = _PeopleDb({"p-demo-0001": (ANN, "family")})

    async def apply(db, user_id, edge_id, **kw):
        return "edge-demo-new"

    @contextlib.asynccontextmanager
    async def handle():
        yield book

    seen: list = []
    real_ask = people_service.ask_contact

    async def spy(*args, **kw):
        seen.append(kw.get("stamps_at"))
        return await real_ask(*args, **kw)

    scenarios._setenv("ZOE_OS_PEOPLE", "kernel")
    scenarios._set(person_extractor, "apply_edge_dispute", apply)
    scenarios._set(db_pool, "get_db_ctx", handle)
    scenarios._set(people_service, "ask_contact", spy)
    w = scenarios.World()
    acting = memory_actor.member(ANN)                                   # the entry point: the snapshot is taken here
    asked_at = os_shadow.erase_stamp(ANN, acting.stamps)
    row = await w.said(OLD, user=ANN, source="manual", origin="proposal", status="pending")
    doc, meta = w.col.rows[row.id]
    w.col.rows[row.id] = (doc, {**meta, "contradicts_id": "edge:e-demo-0001", "edge_new_rel": "sibling",
                                "edge_person_a_id": "p-demo-0001", "edge_person_b_id": "p-demo-0002"})
    scenarios._PATCH.setitem(os_shadow._forget_marks, ANN, os_shadow._forget_marks[ANN] + 1)   # their forget is confirmed
    assert os_shadow.erase_stamp(ANN) != asked_at
    out = await w.svc.review(row.id, decision="approve", actor=ANN, acting=acting)
    assert out is not None and out.metadata.get("edge_applied_id") == "edge-demo-new"
    assert len(seen) == 1 and seen[0] is acting.stamps
    assert os_shadow.erase_stamp(ANN, seen[0]) == asked_at
    (ask,) = _wait(door, 1, "contact.edit")
    assert ask["person"] == ANN and ask["stamps"][ANN] == asked_at


@pytest.mark.asyncio
async def test_a_person_approving_a_relationship_dispute_asks_the_contacts_door_as_themselves(door, monkeypatch):
    """Approving an ``edge:`` dispute in review replaces a relationship between two of the owner's contacts
    (``person_extractor.apply_edge_dispute``) and never asked the contacts door: no record, and a reviewer who is not the
    owner could not be refused. With ``ZOE_OS_PEOPLE=kernel`` a member's approval asks ``contact.edit`` as that member and
    reports how it ended; a refusal applies nothing; an automatic approval is not asked.
    Control run: with the ask dropped from ``MemoryService._apply_edge_dispute`` nothing is asked and this fails."""
    import contextlib

    import db_pool
    import person_extractor

    applied: list = []

    async def apply(db, user_id, edge_id, **kw):
        applied.append(edge_id)
        return "edge-demo-new"

    @contextlib.asynccontextmanager
    async def handle():
        yield _PeopleDb({"p-demo-0001": (ANN, "private")})

    monkeypatch.setenv("ZOE_OS_PEOPLE", "kernel")
    monkeypatch.setattr(person_extractor, "apply_edge_dispute", apply)
    monkeypatch.setattr(db_pool, "get_db_ctx", handle)
    w = scenarios.World()
    meta = {"edge_new_rel": "sibling", "edge_person_a_id": "p-demo-0001", "edge_person_b_id": "p-demo-0002"}
    import people_service

    stamps_at = people_service.stamps_now()
    assert await w.svc._apply_edge_dispute(ANN, meta, "edge:e-demo-0001", acting=memory_actor.member(BEN), stamps_at=stamps_at) == "edge-demo-new"
    (ask,) = _wait(door, 1, "contact.edit")
    assert (ask["area"], ask["person"], ask["owner"], ask["target"]) == ("people", BEN, ANN, "p-demo-0001")
    end = time.monotonic() + 2.0
    while time.monotonic() < end and not door.ops("door_report"):
        time.sleep(0.01)
    assert [r["outcome"] for r in door.ops("door_report")] == ["done"]
    assert await w.svc._apply_edge_dispute(ANN, meta, "edge:e-demo-0001", acting=memory_actor.AUTOMATIC, stamps_at=stamps_at) == "edge-demo-new"
    assert len(_asks(door, "contact.edit")) == 1 and len(applied) == 2            # automatic: applied, not asked
    door.door = "refuse:not_owner"
    assert await w.svc._apply_edge_dispute(ANN, meta, "edge:e-demo-0001", acting=memory_actor.member(BEN), stamps_at=stamps_at) is None
    assert len(applied) == 2                                                      # refused: nothing applied
    source = (Path(__file__).resolve().parents[1] / "memory_service.py").read_text("utf-8")
    assert "self._apply_edge_dispute(user_id, current.metadata, disputed, acting=acting," in source


@pytest.mark.asyncio
async def test_edge_dispute_does_not_ask_contacts_door_with_memory_flag_off(door, monkeypatch):
    """With ``ZOE_OS_MEMORY`` off a member's approval of an ``edge:`` dispute behaves as on main: the contacts door is not
    asked (no ask, no latency, no refusal path) even though ``ZOE_OS_PEOPLE=kernel``; the edge is applied.
    Control run: change ``_memory_door.on(acting)`` in ``MemoryService._apply_edge_dispute`` back to an
    ``isinstance(acting, memory_actor.Member)`` test and the refusing door below blocks the edge, so this fails."""
    import contextlib

    import db_pool
    import person_extractor

    async def apply(db, user_id, edge_id, **kw):
        return "edge-demo-new"

    @contextlib.asynccontextmanager
    async def handle():
        yield object()

    monkeypatch.setenv("ZOE_OS_PEOPLE", "kernel")
    monkeypatch.delenv("ZOE_OS_MEMORY", raising=False)
    monkeypatch.setattr(person_extractor, "apply_edge_dispute", apply)
    monkeypatch.setattr(db_pool, "get_db_ctx", handle)
    w = scenarios.World()
    meta = {"edge_new_rel": "sibling", "edge_person_a_id": "p-demo-0001", "edge_person_b_id": "p-demo-0002"}
    door.door = "refuse:not_owner"
    out = await w.svc._apply_edge_dispute(ANN, meta, "edge:e-demo-0001", acting=memory_actor.member(BEN), stamps_at=None)
    assert out == "edge-demo-new"
    assert _asks(door, "contact.edit") == []


@pytest.mark.asyncio
async def test_review_with_the_memory_door_off_neither_imports_nor_calls_the_contacts_door(door, monkeypatch):
    """Round 8 (#2708): ``review`` imported ``people_service`` and called ``stamps_now()`` on every call, whatever
    ``ZOE_OS_MEMORY`` said. With the memory flag off (the contacts flag on or off) it now touches neither: main's path.
    Control run: with the ``if _memory_door.on(acting):`` guard in ``MemoryService.review`` removed (the import and
    ``stamps_now()`` back at the top of the method) the poisoned module is reached and this fails."""
    import sys

    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"people_service reached with the memory door off ({name})")

    for contacts in ("kernel", None):
        if contacts:
            monkeypatch.setenv("ZOE_OS_PEOPLE", contacts)
        else:
            monkeypatch.delenv("ZOE_OS_PEOPLE", raising=False)
        monkeypatch.delenv("ZOE_OS_MEMORY", raising=False)
        w = scenarios.World()
        row = await w.said(OLD)
        monkeypatch.setitem(sys.modules, "people_service", Untouchable())
        await w.svc.review(row.id, decision="reject", actor=ANN, acting=memory_actor.member(ANN))
    assert _asks(door, "memory.forget") == []


async def test_review_with_the_memory_door_on_and_the_contacts_door_off_touches_no_contacts_code(door, monkeypatch):
    """Round 9 (#2708): the contract says with EITHER flag off nothing of the contacts area is imported or called. With
    ``ZOE_OS_MEMORY=kernel`` (the fixture) and ``ZOE_OS_PEOPLE`` off, ``review`` still imported ``people_service`` and
    called ``stamps_now()``. Control run: put ``_memory_door.on(acting)`` back in place of ``contacts_too(acting)`` in
    ``MemoryService.review`` and the poisoned module is reached. In-test control: with the contacts flag on it IS reached."""
    import sys

    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"people_service reached with the contacts door off ({name})")

    monkeypatch.delenv("ZOE_OS_PEOPLE", raising=False)
    w = scenarios.World()
    row = await w.said(OLD)
    monkeypatch.setitem(sys.modules, "people_service", Untouchable())
    await w.svc.review(row.id, decision="reject", actor=ANN, acting=memory_actor.member(ANN))      # must not raise

    monkeypatch.setenv("ZOE_OS_PEOPLE", "kernel")
    assert memory_door.contacts_too(memory_actor.member(ANN))
    monkeypatch.delenv("ZOE_OS_PEOPLE", raising=False)
    assert not memory_door.contacts_too(memory_actor.member(ANN))
