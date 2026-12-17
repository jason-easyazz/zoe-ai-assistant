"""Contacts go to the Zoe OS kernel (``ZOE_OS_PEOPLE=kernel``; docs/knowledge/zoe-os-people-door.md).

* any other flag value: NO kernel call, no socket, no thread, no extra statement: every one of the 38 entry-point scenarios
  gives the record captured from ``main`` before the door existed;
* adding, changing and deleting a contact, and changing its relationships, asks first: allowed = made and reported; refused =
  ``ContactRefused``, nothing written, each caller says so in its own way; kernel down or slow = made, ``not_checked``;
* a merge changes two contacts: both are asked first and neither is touched if either is refused;
* only ids, stamps and closed codes cross the socket and reach the log: never a name, a number, a birthday or a note;
* the automatic makers and the erasers are not asked; a member's action that reaches the shared mechanics is;
* structure: every caller of the door either says the statement is part of a change already asked, or says who is acting and
  hands over stamps taken before anything it awaits.

A fake kernel on a real Unix socket (``test_kernel_door.AreaKernel``); the two tables on a SQLite file (``people_scenarios``).
Each test names the control that was run against it. Invented ids and words only.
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
import os_shadow
import people_scenarios as scenarios
import people_service
import user_erase_gate
from people_scenarios import ANN, BOB, WORD
from test_kernel_door import AreaKernel
from test_os_roster_sync import _door_names, _takes_first
from test_os_shadow import SVC

pytestmark = pytest.mark.ci_safe

ON_MAIN = json.loads((Path(__file__).parent / "fixtures" / "people_as_on_main.json").read_text("utf-8"))
OTHER_FLAGS = ("ZOE_OS_LISTS", "ZOE_OS_REMINDERS", "ZOE_OS_ALARMS", "ZOE_OS_CALENDAR", "ZOE_OS_NOTES", "ZOE_OS_JOURNAL")
#: the door's own read of whose a stored contact is (flag on only; ``people_service.ask_about``)
LOOKUP = "SELECT user_id, visibility FROM people WHERE id = ? AND deleted = 0 AND (visibility = 'family' OR user_id = ?)"


@pytest.fixture
def door(monkeypatch):
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ANN, BOB]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_PEOPLE", "kernel")
    for other in OTHER_FLAGS:
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    scope = kernel_door.request_scope()          # the test plays the request: ONE snapshot, as the middleware takes it (strict scope)
    scope.__enter__()
    yield k
    scope.__exit__(None, None, None)
    scenarios._restore()
    os_shadow._reset_for_tests()
    user_erase_gate.reset()
    k.close()
    shutil.rmtree(state, ignore_errors=True)


def _wait(door, op, n, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(door.ops(op)) < n:
        time.sleep(0.01)
    return door.ops(op)


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if "ZOE_OS_ACT" in r.getMessage()]


def _run(w, name):
    return scenarios.scenarios()[name](w)


def _people(w) -> dict:
    return {r["id"]: r for r in w.rows()["people"]}


# ---- flag off: main's behaviour, exactly ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [None, "off", "on", "KERNELS"])
def test_any_other_flag_value_is_main_exactly_for_every_entry_point(door, monkeypatch, value):
    """All 38 scenarios equal the record captured from main, with every way into the kernel wired to fail the test. Control
    run: with the flag check removed from ``people_service.ask_about`` (always look up) the screen's delete gains a statement
    and the record differs."""
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    monkeypatch.delenv("ZOE_OS_PEOPLE") if value is None else monkeypatch.setenv("ZOE_OS_PEOPLE", value)
    for name in ("ask_door", "record_door", "report_door", "door_unchecked", "stamp_snapshot"):
        monkeypatch.setattr(os_shadow, name, never)
    assert scenarios.run_all() == ON_MAIN
    # no ask, no report, no door thread (the one thing the kernel still hears is a FORGET, which is relayed whatever any
    # area's flag says: the day review's undo scenario erases a memory row)
    assert door.ops("door_ask") == [] and door.ops("door_report") == [] and os_shadow._door_worker is None
    assert {op for _, op, _ in door.calls} <= {"forget"}


def test_with_the_door_on_and_allowing_only_the_doors_own_lookup_is_added(door):
    """With the door on and the kernel allowing, every entry point issues main's statements and gives main's results. The one
    addition is the door's own read of whose a stored contact is, on the screen's routes that hold only an id (flag on only).
    Control run: with ``write_contact`` issuing a second read of its own, the filtered record differs."""
    here = scenarios.run_all()
    seen = 0
    for name, log in here.items():
        kept = [e for e in log if not (e[0] == "sql" and e[1] == LOOKUP)]
        seen += len(log) - len(kept)
        assert kept == ON_MAIN[name], name
    assert seen >= 6                                           # update, delete, the relationship route: asked about by id
    asks = door.ops("door_ask")
    assert {a["verb"] for a in asks} == set(os_shadow.PEOPLE_DOOR_VERBS) and {a["area"] for a in asks} == {"people"}


# ---- asked first -------------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_change_asks_with_ids_only_and_is_reported_after_the_write(door, caplog):
    """Control run: with ``ask_about`` dropped from the screen's delete wrapper there is no ``contact.delete`` ask and this fails."""
    w = scenarios.World([])
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        made = await _run(w, "screen_create")
        await _run(w, "screen_update_own")
        await _run(w, "screen_delete_own")
    asks = _wait(door, "door_ask", 3)
    assert [x["verb"] for x in asks] == ["contact.create", "contact.edit", "contact.delete"]
    for x in asks:
        assert set(x) == {"area", "verb", "person", "target", "owner", "visibility", "stamps"}
        assert (x["area"], x["person"], x["owner"], x["stamps"]) == ("people", ANN, ANN, {ANN: os_shadow.erase_stamp(ANN)})
    assert [(x["target"], x["visibility"]) for x in asks] == [(made["id"], "household"), ("p-ann-private", "private"),
                                                               ("p-ann-private", "household")]     # (the update shared it)
    assert [r["outcome"] for r in _wait(door, "door_report", 3)] == ["done"] * 3
    # The boot stamp is a nanosecond clock reading and the new contact's id is generated: both are random digits that can contain
    # "1990" by chance (a rare red CI run), so they are taken out before the scan. Everything else the kernel was sent is still scanned.
    sent = json.dumps(door.calls).replace(str(os_shadow._BOOT), "").replace(made["id"], "")
    assert all(word not in sent for word in (WORD, "wombles", "1990", "friend", "Quango"))        # never a name, a note or a birthday
    lines = _lines(caplog)
    assert len(lines) == 3 and all("area=people" in line and "decision=allow reason=-" in line for line in lines)
    assert all(word not in "".join(lines) for word in (WORD, ANN, "p-ann-private"))


@pytest.mark.asyncio
async def test_another_members_household_contact_names_its_owner_and_a_private_one_is_never_asked_about(door, caplog):
    """The ask is about the contact AS STORED: a household contact in ANN's book changed by BOB says owner ANN. A contact the
    caller cannot see is not asked about: the route answers "not found" as it always did, and the kernel hears nothing.
    Control run: with the visibility scope dropped from the door's lookup, BOB's try at ANN's private contact is asked."""
    w = scenarios.World([])
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        await _run(w, "screen_update_a_household_contact_by_another_member")
        with pytest.raises(Exception) as exc:
            await _run(w, "screen_update_a_private_contact_by_another_member")
    assert getattr(exc.value, "status_code", None) == 404
    (ask,) = _wait(door, "door_ask", 1)
    assert (ask["person"], ask["owner"], ask["visibility"], ask["target"], set(ask["stamps"])) == (BOB, ANN, "household", "p-ann-family", {ANN, BOB})
    assert "area=people verb=contact.edit decision=not_checked reason=no_row" in _lines(caplog)[-1]


@pytest.mark.parametrize("reason", ["not_owner", "adults_only", "unknown_person"])
@pytest.mark.asyncio
async def test_a_kernel_refusal_is_final_nothing_is_written_and_each_caller_says_so(door, reason):
    """The screen answers 403 through the one app handler; the brain's tools return an error result; a spoken turn says the
    sentence; the panel's introduce files nothing; an accepted offer, a correction and the day review raise (their callers keep
    the thing pending or say it failed). Control run: with the refusal not raised in ``kernel_door.gate`` the contact is
    created and this fails; with Skybridge's flag-on path put back to the old order (the fact saved, then the edit asked at its
    write) this fails on ``memory_fact``."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auth import get_current_user
    from database import get_db

    w = scenarios.World([])
    before = w.rows()
    door.door = f"refuse:{reason}"
    line = people_service.ContactRefused(reason).line()
    assert all(word not in line for word in (WORD, ANN))
    for name in ("screen_create", "screen_update_own", "screen_delete_own", "screen_update_a_household_contact_by_another_member",
                 "screen_relation_with_a_new_stub", "said_rename", "spoken_fact_about_a_new_person", "spoken_fact_about_their_own_contact",
                 "offer_accepted", "offer_accepted_for_a_stub", "offer_accepted_for_a_stub_with_a_relation", "corrected_to_a_pet",
                 "reviewed_relation"):
        with pytest.raises(people_service.ContactRefused) as exc:
            await _run(w, name)
        assert exc.value.reason == reason and isinstance(exc.value, kernel_door.Refused), name
    assert await _run(w, "tool_create") == {"error": line + " Nothing was saved.", "status": "refused"}
    assert await _run(w, "tool_update") == {"error": line + " Nothing was changed.", "status": "refused"}
    assert await _run(w, "tool_delete") == {"error": line + " Nothing was deleted.", "status": "refused"}
    assert await _run(w, "said_add") == line
    assert await _run(w, "introduced_a_new_person") == ""                    # no contact filed, no card to open
    assert await _run(w, "corrected_name") == "failed"                       # the correction says the contact did not change
    intent = w.sky.SkybridgeIntent("people", "remember_fact", person_name="Quango Zorb", fact_text="likes wombles")
    out = await w.sky._resolve_with_db(intent, ANN, w.pg)
    assert out["spoken_summary"] == line and out["actions"] == [] and out["intent"]["status"] == "refused"
    assert w.rows() == before and door.ops("door_report") == []
    # (the screen's memory mirror is recorded as ``memory``, Skybridge's spoken fact as ``memory_fact``: review of #2700, the
    # spoken fact was saved before the edit was asked and this list did not name it)
    assert not [e for e in w.log if e[0] in ("broadcast", "notify_ui", "notify_ui_channel", "memory", "memory_fact", "mirror",
                                             "health", "archive")]

    from middleware.request_scope import RequestScopeMiddleware

    app = FastAPI()
    app.add_middleware(RequestScopeMiddleware)                      # as main.app: the request's one snapshot
    app.include_router(w.people.router)
    app.add_exception_handler(kernel_door.Refused, kernel_door.refused_response)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": ANN, "role": "user"}
    app.dependency_overrides[get_db] = lambda: w.db
    with TestClient(app) as client:
        out = client.post("/api/people/", json={"name": WORD})
        assert (out.status_code, out.json()) == (403, {"detail": line})
        out = client.delete("/api/people/p-ann-private")
        assert (out.status_code, out.json()) == (403, {"detail": line})
    assert w.rows() == before


@pytest.mark.parametrize("how,reason", [("close", "unavailable"), ("old_kernel", "protocol"), ("slow", "timeout")])
@pytest.mark.asyncio
async def test_a_kernel_that_cannot_answer_lets_a_change_proceed_not_checked(door, caplog, how, reason):
    """Control run: with ``not_checked`` treated as a refusal in ``kernel_door.gate`` all three raise."""
    if how == "slow":
        door.delay = 0.5
    else:
        door.door = how
    w = scenarios.World([])
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        await _run(w, "screen_delete_own")
        await _run(w, "tool_create")
    rows = _people(w)
    assert rows["p-ann-private"]["deleted"] == 1 and len(rows) == 6
    assert f"area=people verb=contact.delete decision=not_checked reason={reason}" in _lines(caplog)[0]


# ---- a merge is a change to BOTH contacts ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("refused", [None, "contact.edit", "contact.delete"])
@pytest.mark.asyncio
async def test_a_merge_asks_about_both_contacts_and_touches_neither_if_either_is_refused(door, monkeypatch, refused):
    """Kept contact = ``contact.edit``; folded contact = ``contact.delete``. Both are asked BEFORE the merge runs. With the
    second refused, the first (already allowed) is closed ``failed`` and the merge never starts. Control run: with the merge
    started before the second ask, ``ran`` is not empty when the delete is refused."""
    w, ran = scenarios.World([]), []
    real = people_service.ask_contact

    async def ask(verb, **kw):
        if verb == refused:
            raise people_service.ContactRefused("not_owner")
        return await real(verb, **kw)

    async def merge(source_id, target_id, user, db):
        ran.append((source_id, target_id))
        return {"ok": True}

    monkeypatch.setattr(people_service, "ask_contact", ask)
    monkeypatch.setattr(w.people, "_merge_person_endpoint", merge)
    monkeypatch.setenv("ZOE_PERSON_MERGE_ENABLED", "1")          # merge disabled is a 404 before any ask (the next test)
    call = w.people.merge_person_endpoint("p-ann-stub", "p-ann-private", user={"user_id": ANN, "role": "user"}, db=w.db)
    if refused:
        with pytest.raises(people_service.ContactRefused):
            await call
        assert ran == []
        want = [] if refused == "contact.edit" else ["failed"]
        assert [r["outcome"] for r in _wait(door, "door_report", len(want), timeout=1.0)] == want
    else:
        assert await call == {"ok": True} and ran == [("p-ann-stub", "p-ann-private")]
        asks = _wait(door, "door_ask", 2)
        assert [(a["verb"], a["target"]) for a in asks] == [("contact.edit", "p-ann-private"), ("contact.delete", "p-ann-stub")]
        assert [r["outcome"] for r in _wait(door, "door_report", 2)] == ["done", "done"]


@pytest.mark.parametrize("people_flag", ["kernel", None])
@pytest.mark.asyncio
async def test_a_merge_while_merge_is_disabled_is_404_and_asks_nothing(door, monkeypatch, people_flag):
    """``ZOE_PERSON_MERGE_ENABLED`` off: the 404 it always was, flag on or off, even with a kernel that refuses everything; the
    kernel is never asked (review of #2700: the wrapper asked first, so a refusal turned the disabled merge into a 403). Control
    run: with the merge check removed from the wrapper ``merge_person_endpoint`` (so the inner one runs after the two asks) the
    flag-on case raises ``ContactRefused`` and this fails."""
    from fastapi import HTTPException

    monkeypatch.delenv("ZOE_PERSON_MERGE_ENABLED", raising=False)
    if people_flag is None:
        monkeypatch.delenv("ZOE_OS_PEOPLE", raising=False)
    door.door = "refuse:not_owner"
    w = scenarios.World([])
    with pytest.raises(HTTPException) as exc:
        await w.people.merge_person_endpoint("p-ann-stub", "p-ann-private", user={"user_id": ANN, "role": "user"}, db=w.db)
    assert (exc.value.status_code, exc.value.detail) == (404, "Person merge is disabled")
    assert door.ops("door_ask") == [] and not [e for e in w.log if e[0] == "sql"]


# ---- a spoken fact: every ask before anything is written ---------------------------------------------------------------------------
@pytest.mark.parametrize("refused", [None, "contact.create", "contact.edit"])
@pytest.mark.parametrize("scenario", ["spoken_fact_about_a_new_person", "spoken_fact_about_their_own_contact"])
@pytest.mark.asyncio
async def test_a_spoken_fact_asks_create_and_edit_before_it_saves_anything(door, monkeypatch, scenario, refused):
    """Skybridge's "remember that <name> ...": a new contact is a create AND an edit; both are asked before the contact is made,
    the fact is saved to memory or the card is changed. A refusal of either leaves nothing behind: no row, no memory fact, and
    an already-allowed create is closed ``failed`` (review of #2700: the fact was saved, and a new contact committed, before the
    edit was asked). Control run: with the up-front edit ask dropped (the edit asked at its own write, as before the review) the
    new-person edit-refused case fails: the contact was made and the fact saved."""
    w = scenarios.World([])
    before = w.rows()
    real = people_service.ask_contact

    async def ask(verb, **kw):
        if verb == refused:
            raise people_service.ContactRefused("not_owner")
        return await real(verb, **kw)

    monkeypatch.setattr(people_service, "ask_contact", ask)
    new = scenario == "spoken_fact_about_a_new_person"
    if refused == "contact.create" and not new:
        refused = None                                             # an existing contact is not created: nothing to refuse
    if refused:
        with pytest.raises(people_service.ContactRefused):
            await _run(w, scenario)
        assert w.rows() == before and not [e for e in w.log if e[0] in ("memory_fact", "show_people")]
        assert not [e for e in w.log if e[0] == "pg" and not e[1].startswith("SELECT")]
        want = ["failed"] if refused == "contact.edit" and new else []
        assert [r["outcome"] for r in _wait(door, "door_report", len(want), timeout=1.0)] == want
        return
    await _run(w, scenario)
    asks = _wait(door, "door_ask", 2 if new else 1)
    assert [a["verb"] for a in asks] == (["contact.create", "contact.edit"] if new else ["contact.edit"])
    assert len({a["target"] for a in asks}) == 1
    assert [r["outcome"] for r in _wait(door, "door_report", len(asks))] == ["done"] * len(asks)
    assert [e[0] for e in w.log if e[0] in ("memory_fact", "show_people")] == ["memory_fact", "show_people"]


# ---- who is not asked ----------------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_shared_mechanics_ask_for_a_members_action_and_never_for_automatic_work_or_an_eraser(door, caplog):
    """``contacts_store`` serves a member's action (the day review's approval, a voice tag, a settled review: ``actor`` named,
    asked first) and automatic work (a card import, voice learning: nobody named, never asked, and nothing logged). The undo of
    an approved relationship is a forget's work: not asked. Control run: with ``actor=actor`` dropped from ``ensure_person``'s
    call of ``_create_person`` the member's create is not asked and this fails."""
    import contacts_store

    w = scenarios.World([])
    with caplog.at_level(logging.INFO, logger="os_shadow"):
        auto, _ = await contacts_store.ensure_person(w.db, ANN, "Tansy Wren", relationship="neighbour")           # automatic
        await _run(w, "reviewed_relation_undo")                                                                   # the eraser
        assert door.ops("door_ask") == [] and _lines(caplog) == []
        stamps_at = people_service.stamps_now()
        mine, created = await contacts_store.ensure_person(w.db, ANN, "Yarrow Finch", relationship="friend", actor=ANN, stamps_at=stamps_at)
        await contacts_store.ensure_person(w.db, ANN, "Plover", relationship="cousin", actor=ANN, stamps_at=stamps_at)
    asks = _wait(door, "door_ask", 2)
    assert created and [(a["verb"], a["target"], a["owner"], a["visibility"]) for a in asks] == [
        ("contact.create", mine, ANN, "private"), ("contact.edit", "p-ann-stub", ANN, "private")]
    assert "Yarrow" not in json.dumps(door.calls) and auto in _people(w)
    door.door = "refuse:unknown_person"
    before = _people(w)
    with pytest.raises(people_service.ContactRefused):
        await contacts_store.ensure_person(w.db, ANN, "Sorrel Pike", actor=ANN, stamps_at=people_service.stamps_now())
    assert _people(w) == before


@pytest.mark.asyncio
async def test_a_spoken_fact_whose_new_contact_cannot_be_made_closes_both_asks_as_failed(door, monkeypatch):
    """A spoken fact about someone new asks for the contact (create) AND for the fact (edit) before it writes anything. When
    the contact's insert then raises, the edit will never run: BOTH asks are closed ``failed``, each exactly once, so the kernel
    is not left with an allowed ask that nothing answers. (Review of #2700.) Control run: with the ``except`` that closes the
    remaining asks dropped from ``skybridge_service``, only one ``failed`` is reported."""
    w = scenarios.World([])
    real = people_service.write_contact

    async def write_contact(db, entry, *a, **k):
        if entry == "spoken_create":
            raise RuntimeError("insert failed")
        return await real(db, entry, *a, **k)

    monkeypatch.setattr(people_service, "write_contact", write_contact)
    intent = w.sky.SkybridgeIntent("people", "remember_fact", person_name="Quillon Marrowby", fact_text="likes wombles")
    try:
        with pytest.raises(RuntimeError):
            await w.sky._resolve_with_db(intent, ANN, w.pg)
    finally:
        scenarios._restore()
    asks = _wait(door, "door_ask", 2)
    assert [a["verb"] for a in asks] == ["contact.create", "contact.edit"]
    time.sleep(0.3)                                               # nothing further arrives: each ask is closed once
    assert _reports(door, 2) == ["failed", "failed"]
    assert "Quillon Marrowby" not in [p.get("name") for p in _people(w).values()]


@pytest.mark.asyncio
async def test_a_spoken_fact_cancelled_while_its_fact_is_being_saved_closes_its_ask_as_failed(door, monkeypatch):
    """The edit is asked before the fact is saved. A turn CANCELLED during that save (``CancelledError`` is not an
    ``Exception``) must still close the ask ``failed``, once. (Follow-up from the review of #2700.) Control run: with the
    ``except BaseException`` around the save and the edit dropped from ``skybridge_service``, no report is sent."""
    w = scenarios.World([])

    async def cancelled(*a, **k):
        raise asyncio.CancelledError()

    scenarios._set(w.sky, "_store_skybridge_memory_fact", cancelled)      # the world's own patch stack: it replaced this name too
    intent = w.sky.SkybridgeIntent("people", "remember_fact", person_name="Quango Zorb", fact_text="likes wombles")
    try:
        with pytest.raises(asyncio.CancelledError):
            await w.sky._resolve_with_db(intent, ANN, w.pg)
    finally:
        scenarios._restore()
    assert [a["verb"] for a in _wait(door, "door_ask", 1)] == ["contact.edit"]
    time.sleep(0.3)
    assert _reports(door, 1) == ["failed"]


# ---- the spoken and typed entry points that can meet a refusal --------------------------------------------------------------------
SAME_PERSON = {"confirm": True, "stub_id": "p-ann-stub", "stub_name": "Plover", "name": "Plover Tansy", "relationship": "neighbour"}


class _NoNotes:
    """The memory store a pet correction reads: nothing stored about the name (only the contact is changed)."""

    async def list_by_status(self, **_):
        return []


@pytest.mark.parametrize("reason", ["not_owner", "unknown_person"])
@pytest.mark.asyncio
async def test_a_refused_same_person_reply_is_said_on_the_turn_not_raised(door, reason):
    """Review of #2700: "yes, that's the same person" renames the stub through ``_rename_person_row``; a kernel refusal there
    raised ``ContactRefused`` out of ``execute_intent`` and the voice turn crashed. Driven through ``execute_intent`` (the real
    entry point): the refusal's sentence is the reply, nothing is written, nothing is reported or mirrored. Allowed, the rename
    is made and said as before.

    Control run: the ``except people_service.ContactRefused`` in ``_execute_same_person_reply`` removed -> this fails (the
    refusal is raised out of ``execute_intent``)."""
    w = scenarios.World([])
    before = w.rows()
    door.door = f"refuse:{reason}"
    out = await w.router.execute_intent(w.router.Intent("people_same_person_reply", dict(SAME_PERSON)), ANN)
    assert out == people_service.ContactRefused(reason).line()
    assert w.rows() == before and door.ops("door_report") == []
    assert not [e for e in w.log if e[0] in ("notify_ui_channel", "mirror")]
    door.door = "allow"
    out = await w.router.execute_intent(w.router.Intent("people_same_person_reply", dict(SAME_PERSON)), ANN)
    assert out.startswith("Done — I've updated Plover to Plover Tansy") and _people(w)["p-ann-stub"]["name"] == "Plover Tansy"


@pytest.mark.parametrize("value", [None, "off"])
@pytest.mark.asyncio
async def test_with_the_flag_off_the_same_person_reply_is_mains(door, monkeypatch, value):
    """Flag off: the reply renames and says so exactly as on main, with no kernel call (every way in wired to fail)."""
    def never(*a, **k):
        raise AssertionError("the kernel was reached with the flag off")

    monkeypatch.delenv("ZOE_OS_PEOPLE") if value is None else monkeypatch.setenv("ZOE_OS_PEOPLE", value)
    for name in ("ask_door", "record_door", "report_door", "door_unchecked", "stamp_snapshot"):
        monkeypatch.setattr(os_shadow, name, never)
    w = scenarios.World([])
    out = await w.router.execute_intent(w.router.Intent("people_same_person_reply", dict(SAME_PERSON)), ANN)
    assert out == "Done — I've updated Plover to Plover Tansy, your neighbour."      # main's words
    (update,) = [e for e in w.log if e[0] == "sql" and e[1].startswith("UPDATE")]
    assert update[1] == " ".join(people_service.SQL["said_rename"].split())
    assert update[2][:2] + update[2][3:] == ["Plover Tansy", "neighbour", "p-ann-stub", ANN] and update[2][2]      # (the stamp: the wall clock)
    assert door.calls == []


@pytest.mark.parametrize("reason", ["not_owner", "unknown_person"])
@pytest.mark.asyncio
async def test_a_refused_pet_correction_is_said_by_the_correction_not_left_to_the_brain(door, monkeypatch, reason):
    """Found in review round 3 (the sweep of every spoken/typed entry point that can meet ``ContactRefused``): a spoken pet
    correction's refusal was swallowed by ``maybe_apply`` ("a correction never breaks the turn") and the turn fell through to
    the brain, which could claim the change. Through ``correction_apply.maybe_apply`` (what the turn calls): the correction
    answers with the refusal's sentence, kind ``refused``, nothing written. Control run: the ``except
    people_service.ContactRefused`` in ``apply_pet_correction`` removed -> ``maybe_apply`` answers None and this fails."""
    import correction_apply

    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "1")
    w = scenarios.World([])
    before = w.rows()
    door.door = f"refuse:{reason}"
    res = await correction_apply.maybe_apply("Plover is their dog", ANN, "sess-1", svc=_NoNotes(), db=w.db)
    assert res is not None and (res.kind, res.reply, res.changed) == ("refused", people_service.ContactRefused(reason).line(), [])
    assert w.rows() == before and door.ops("door_report") == []
    door.door = "allow"
    res = await correction_apply.maybe_apply("Plover is their dog", ANN, "sess-1", svc=_NoNotes(), db=w.db)
    assert res is not None and res.kind == "pet" and _people(w)["p-ann-stub"]["relationship"] == "pet dog"


@pytest.mark.asyncio
async def test_the_spoken_rename_and_the_pet_correction_carry_the_stamps_taken_before_they_read_the_contact(door, monkeypatch):
    """Review of #2700 (non-blocking): the spoken add's in-place rename (``_merge_into_same_person`` -> ``_rename_person_row``)
    and the pet correction (``apply_pet_correction`` -> ``_make_pet``) took their erase stamps AFTER their callers had read the
    contacts, so a forget of the member confirmed in between was ordered before an ask made from what was read before it.
    Each caller now stamps first and hands the stamps on. Here a whole-member forget of ANN is confirmed right after each read:
    the ask still carries the stamp from before it.

    Controls run: ``_rename_person_row`` taking its own ``stamps_now()`` again (in place of its caller's) -> the rename's ask
    carries the moved-on stamp and this fails; the same in ``_make_pet`` -> the correction's ask fails the same way."""
    import contacts_conversation
    import correction_apply

    w = scenarios.World([])
    w.con.execute("UPDATE people SET relationship = 'neighbour' WHERE id = 'p-ann-stub'")
    w.con.commit()
    before = os_shadow.erase_stamp(ANN)

    async def no_links(user_id, ids, timeout=1.5):            # runs right AFTER the same-person read of the contacts ...
        os_shadow._forget_marks[ANN] += 1                     # ... and the kernel confirms a whole-member forget of ANN
        return set()

    monkeypatch.setattr(contacts_conversation, "linked_memory_ids", no_links)
    monkeypatch.setenv("ZOE_CONTACTS_CONVERSATIONAL", "1")
    with kernel_door.fresh_scope():                           # the spoken request: its own snapshot, taken as it begins
        before = os_shadow.erase_stamp(ANN)
        await w.router._execute_people_create_direct(w.router.Intent("people_create", {"name": "Plover Tansy", "relationship": "neighbour"}), ANN)
    (rename,) = _wait(door, "door_ask", 1)
    assert (rename["verb"], rename["target"]) == ("contact.edit", "p-ann-stub") and _people(w)["p-ann-stub"]["name"] == "Plover Tansy"
    assert rename["stamps"][ANN] == before and os_shadow.erase_stamp(ANN) > before

    w = scenarios.World([])
    real = correction_apply._people_rows
    before = os_shadow.erase_stamp(ANN)

    async def read_then_forget(db, user_id, name):
        rows = await real(db, user_id, name)
        os_shadow._forget_marks[ANN] += 1
        return rows

    monkeypatch.setattr(correction_apply, "_people_rows", read_then_forget)
    with kernel_door.fresh_scope():                           # the correction request: its own snapshot, taken as it begins
        before = os_shadow.erase_stamp(ANN)
        res = await correction_apply.apply_pet_correction("Plover is their dog", ANN, svc=_NoNotes(), db=w.db)
    asks = _wait(door, "door_ask", 2)
    assert res is not None and res.kind == "pet" and len(asks) == 2
    assert (asks[1]["verb"], asks[1]["target"]) == ("contact.edit", "p-ann-stub") and asks[1]["stamps"][ANN] == before


@pytest.mark.asyncio
async def test_a_forget_confirmed_during_the_speculative_barrier_does_not_move_the_stamps_the_spoken_asks_carry(door):
    """Round 8 (#2708): the Skybridge spoken path (``resolve_skybridge_request``) can await the speculative-turn barrier before it
    dispatches, and the people-memory resolver took its snapshots after that. The entry point now takes ONE snapshot as its first
    statement and hands it to the resolver, so a forget of the member confirmed DURING the barrier is ordered before this turn's
    ask (the contact edit) carries the stamp from before the barrier. Control run: the snapshot moved back below the
    barrier in ``resolve_skybridge_request`` -> the ask carries the moved-on stamp (and the structure scan in
    ``test_memory_one_writer.py`` fails the move too)."""
    import voice_speculation

    w = scenarios.World([])
    intent = w.sky.SkybridgeIntent("people", "remember_fact", person_name="Quango Zorb", fact_text="likes wombles")

    async def commit(_what):
        os_shadow._forget_marks[ANN] += 1                     # the kernel confirms a whole-member forget of ANN while the turn waits

    scenarios._set(w.sky, "classify_skybridge_intent", lambda *_a, **_k: intent)
    scenarios._set(voice_speculation, "bound_gate", lambda: object())
    scenarios._set(voice_speculation, "skybridge_intent_is_speculation_safe", lambda *_a: False)
    scenarios._set(voice_speculation, "await_commit", commit)
    before = os_shadow.erase_stamp(ANN)
    out = await w.sky.resolve_skybridge_request("remember that Quango Zorb likes wombles", ANN, db=w.pg)
    assert out["handled"] is True and os_shadow.erase_stamp(ANN) > before     # the forget landed during the barrier
    asks = _wait(door, "door_ask", 1)
    assert [a["verb"] for a in asks] == ["contact.edit"]               # the contact is already there: the one ask is the edit
    assert all(a["stamps"][ANN] == before for a in asks)


# ---- ordered against a forget ---------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_ask_carries_the_stamps_its_caller_took_before_it_read_the_contact(door):
    """Control run: with ``kernel_door.gate`` taking a fresh snapshot instead of the caller's, the ask carries the moved-on stamp."""
    w = scenarios.World([])
    stamps_at = people_service.stamps_now()                    # taken BEFORE ...
    before = os_shadow.erase_stamp(BOB)
    os_shadow._forget_marks[BOB] += 1                          # ... the kernel confirms a whole-member forget of BOB
    await people_service.ask_about(w.db, "contact.edit", actor=ANN, person_id="p-bob-family", stamps_at=stamps_at)
    (edit,) = _wait(door, "door_ask", 1)
    assert edit["owner"] == BOB and edit["stamps"][BOB] == before and os_shadow.erase_stamp(BOB) > before


@pytest.mark.asyncio
async def test_a_fault_in_the_doors_own_lookup_raises_and_nothing_is_changed(door):
    """Control run: with the lookup's failure swallowed (the change proceeding unasked) the contact is deleted."""
    w = scenarios.World([])
    real = w.db.execute

    def execute(sql, params=()):
        if " ".join(sql.split()) == LOOKUP:
            raise RuntimeError("store down")
        return real(sql, params)

    w.db.execute = execute
    with pytest.raises(RuntimeError):
        await _run(w, "screen_delete_own")
    assert _people(w)["p-ann-private"]["deleted"] == 0 and door.ops("door_ask") == []


# ---- structure --------------------------------------------------------------------------------------------------------------------
DOOR_FNS = ("write_contact", "ask_contact", "ask_about")
#: the shared mechanics a member's action can reach, and the callers that are automatic (no ``actor``): by (path, function)
MECHANICS = ("_create_person", "ensure_person")
AUTOMATIC: set = set()      # none left: a card import is the member's upload, and a member naming a voice is that member's act
#: functions that hand on the ``actor`` and ``stamps_at`` THEY were given (their caller took the stamps first)
HANDS_ON = {("contacts_store.py", "ensure_person"), ("contacts_store.py", "import_card")}


def _modules() -> dict:
    skip = {"tests", "alembic", "node_modules", "__pycache__"}
    return {p.relative_to(SVC).as_posix(): p for p in sorted(SVC.rglob("*.py")) if not skip.intersection(p.relative_to(SVC).parts)}


def _passes_on(fn) -> bool:
    """A helper that takes its CALLER's stamps: ``stamps_at`` is a parameter with NO default (a caller cannot leave it out and
    get a late stamp taken for it) and is never rebound in the body."""
    args = fn.args
    params = args.posonlyargs + args.args
    defaulted = {a.arg for a in params[len(params) - len(args.defaults):]} if args.defaults else set()
    defaulted |= {a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None}
    named = {a.arg for a in params + args.kwonlyargs}
    rebound = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == "stamps_at" and isinstance(n.ctx, ast.Store)]
    return "stamps_at" in named and "stamps_at" not in defaulted and not rebound


def door_calls_that_say_too_little(src: str, fns=DOOR_FNS) -> list:
    """``(function, door function, what is wrong)`` for every call of a door function (by any alias, followed to a fixed
    point): it must say ``under=True``, or name the actor AND pass ``stamps_at=stamps_at`` taken first in that function.

    A helper that takes its caller's stamps (``_passes_on``) may hand them on, and then ITS callers are held to the same rule,
    to a fixed point: every call of it passes ``stamps_at=stamps_at`` from a function that took them first (or hands them on
    itself). Review of #2700: the spoken rename and the pet correction took their own stamps after their callers had read the
    contact, and a rule that looked only at the function holding the door call could not see that."""
    tree = ast.parse(src)
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    by_name = {name: fn for fn in fns for name in _door_names(tree, fn)}
    helpers: set = set()
    out = []
    while True:                       # the helpers that hand a door call's stamps on, and the helpers that call those, ...
        found = {fn.name for fn in functions if _passes_on(fn) and any(
            getattr(c.func, "id", getattr(c.func, "attr", "")) in set(by_name) | helpers
            for c in ast.walk(fn) if isinstance(c, ast.Call))} - helpers
        if not found:
            break
        helpers |= found
    for fn in functions:
        for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
            called = getattr(call.func, "id", getattr(call.func, "attr", ""))
            door_fn = by_name.get(called) or (called if called in helpers else None)
            if door_fn is None:
                continue
            kw = {k.arg: k.value for k in call.keywords}
            if isinstance(kw.get("under"), ast.Constant) and kw["under"].value is True:
                continue
            if door_fn in fns and "actor" not in kw:
                out.append((fn.name, door_fn, "no actor"))
            if getattr(kw.get("stamps_at"), "id", "") != "stamps_at":
                out.append((fn.name, door_fn, "no stamps"))
            elif not (_takes_first(fn) or fn.name in helpers):
                out.append((fn.name, door_fn, "stamps not taken first"))
    return sorted(set(out))


def test_every_caller_of_the_door_says_enough():
    """Over EVERY module of the service. Controls (planted below): a caller with no actor, one with no stamps, one that stamps
    after an await, one behind an alias; a helper handing stamps on whose caller stamps after its read, or passes none, and a
    helper whose ``stamps_at`` has a default. Control run on the real tree: with ``stamps_at=stamps_at`` dropped from the spoken
    rename this fails naming ``intent_router.py``; with ``under=True`` dropped from the screen's delete it fails naming
    ``routers/people.py``; with ``apply_pet_correction``'s stamp moved below its read of the contacts it fails naming
    ``correction_apply.py`` (review of #2700)."""
    modules = _modules()
    assert len(modules) > 100
    seen = 0
    for rel, path in modules.items():
        if rel in ("people_service.py", "contacts_store.py"):      # the door; and the shared mechanics, which pass their caller's
            continue                                               # actor and stamps on (their callers: the next test)
        src = path.read_text("utf-8")
        if not any(fn in src for fn in DOOR_FNS):
            continue
        assert door_calls_that_say_too_little(src) == [], rel
        seen += sum(src.count(fn + "(") for fn in DOOR_FNS)
    assert seen >= 25
    planted = ("import people_service\nfrom people_service import write_contact as put\nsend = put\n"
               "async def bare(db):\n    stamps_at = stamps_now()\n    await people_service.write_contact(db, 'tool_create', (), stamps_at=stamps_at)\n"
               "async def blind(db):\n    await people_service.write_contact(db, 'tool_create', (), actor='u')\n"
               "async def late(db):\n    await db.fetch('x')\n    stamps_at = stamps_now()\n"
               "    await send(db, 'tool_create', (), actor='u', stamps_at=stamps_at)\n"
               "async def part(db):\n    await people_service.write_contact(db, 'screen_delete', (), under=True)\n"
               "async def good(db):\n    stamps_at = stamps_now()\n    await db.fetch('x')\n"
               "    await people_service.ask_about(db, 'contact.edit', actor='u', person_id='p', stamps_at=stamps_at)\n"
               # a helper handing its caller's stamps on: its callers are held to the rule (review of #2700)
               "async def rename(db, *, stamps_at):\n    await people_service.write_contact(db, 'said_rename', (), actor='u', stamps_at=stamps_at)\n"
               "async def merge(db, *, stamps_at):\n    await db.fetch('x')\n    await rename(db, stamps_at=stamps_at)\n"
               "async def said(db):\n    stamps_at = stamps_now()\n    await db.fetch('x')\n    await merge(db, stamps_at=stamps_at)\n"
               "async def read_then_stamp(db):\n    await db.fetch('x')\n    stamps_at = stamps_now()\n    await rename(db, stamps_at=stamps_at)\n"
               "async def forgot(db):\n    await rename(db, stamps_at=None)\n"
               "async def defaulted(db, stamps_at=None):\n    await people_service.write_contact(db, 'said_rename', (), actor='u', stamps_at=stamps_at)\n")
    assert door_calls_that_say_too_little(planted) == [
        ("bare", "write_contact", "no actor"), ("blind", "write_contact", "no stamps"),
        ("defaulted", "write_contact", "stamps not taken first"), ("forgot", "rename", "no stamps"),
        ("late", "write_contact", "stamps not taken first"), ("read_then_stamp", "rename", "stamps not taken first")]


def test_the_shared_mechanics_are_reached_with_an_actor_or_from_a_named_automatic_caller():
    """Every call of ``contacts_store._create_person`` / ``ensure_person`` either names the acting member (and hands over
    stamps), or sits in a function listed here as automatic. Control run: with ``actor=user_id`` dropped from the day review's
    ``write_person`` this fails naming ``omi_review_apply.py``."""
    offenders, automatic = [], set()
    for rel, path in _modules().items():
        src = path.read_text("utf-8")
        if not any(fn in src for fn in MECHANICS):
            continue
        tree = ast.parse(src)
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                         and getattr(n.func, "id", getattr(n.func, "attr", "")) in MECHANICS]:
                kw = {k.arg: k.value for k in call.keywords}
                if {"actor", "stamps_at"} <= set(kw):
                    passes_on = (rel, fn.name) in HANDS_ON                  # ensure_person, import_card -> _create_person
                    if getattr(kw["stamps_at"], "id", "") != "stamps_at" or not (passes_on or _takes_first(fn)):
                        offenders.append((rel, fn.name, "stamps not taken first"))
                    continue
                if (rel, fn.name) in AUTOMATIC:
                    automatic.add((rel, fn.name))
                else:
                    offenders.append((rel, fn.name))
    assert not offenders, offenders
    assert automatic == AUTOMATIC                              # each named exception is still there (none is stale)


def test_the_door_asks_before_it_writes():
    """In ``people_service.write_contact`` the ask comes before the statement is issued, and ``under`` is the only way past it.
    Control run: with the ask moved after ``kernel_door.write`` this fails."""
    src = (SVC / "people_service.py").read_text("utf-8")
    fn = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.AsyncFunctionDef) and n.name == "write_contact")
    calls = [(n.lineno, getattr(n.func, "id", getattr(n.func, "attr", ""))) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    asks = [ln for ln, name in calls if name == "ask_contact"]
    writes = [ln for ln, name in calls if name == "write" ]
    assert len(asks) == 1 and len(writes) == 1 and asks[0] < writes[0]
    assert set(people_service.SQL) | set(people_service._BUILT) >= people_service._CREATES | people_service._DELETES
    assert {people_service.verb_of(e) for e in (*people_service.SQL, *people_service._BUILT)} == set(os_shadow.PEOPLE_DOOR_VERBS)


# ---- round 5 (#2700) -------------------------------------------------------------------------------------------------------------------
def _reports(door, n):
    end = time.monotonic() + 3.0
    while time.monotonic() < end and len(door.ops("door_report")) < n:
        time.sleep(0.01)
    return [r["outcome"] for r in door.ops("door_report")]


@pytest.mark.parametrize("how, want", [("commits", "done"), ("commit_fails", "failed"), ("no_row", "failed")])
@pytest.mark.asyncio
async def test_the_day_reviews_relationship_is_done_only_once_it_has_committed(door, monkeypatch, how, want):
    """The day review writes a relationship and THEN commits. The kernel hears ``done`` only after that commit; a commit that
    raises (the update is rolled back) is ``failed``, and so is a guarded update that changed no row (the relationship was set
    meanwhile). Driven through ``omi_review_apply.write_person_relation`` itself. (Review of #2700.) Control run: with
    ``kernel_door.reports_after()`` dropped from that function the ``commit_fails`` case reports ``done``."""
    import contextlib

    import db_compat
    import omi_review_apply

    w = scenarios.World([])
    w.con.execute("UPDATE people SET relationship = ?, visibility = 'personal' WHERE id = 'p-ann-stub'",
                  ("cousin" if how == "no_row" else None,))
    w.con.commit()

    class Db:
        async def execute(self, sql, params=()):
            if "omi_day_candidates" in sql:               # the review's own table is not part of this world
                return None
            return await w.db.execute(sql, params)

        async def commit(self):
            if how == "commit_fails":
                w.con.rollback()
                raise RuntimeError("commit failed")
            await w.db.commit()

    @contextlib.asynccontextmanager
    async def handle():
        yield Db()

    async def person(user_id, pid):                       # as the review read it: no relationship yet
        return {"id": "p-ann-stub", "name": "Plover", "birthday": None, "relationship": None, "visibility": "personal"}

    # through the WORLD's own patch stack, not ``monkeypatch``: the world already replaced this name, and a second stack undone
    # after the world's would put the world's stand-in back for every later test
    scenarios._set(db_compat, "get_compat_db", handle)
    monkeypatch.setattr(omi_review_apply, "_own_person", person)
    candidate = {"id": "cand-0001", "payload": {"person_id": "p-ann-stub", "relation": "neighbour"}}
    if how == "commits":
        assert await omi_review_apply.write_person_relation(ANN, candidate, "panel") == "people:p-ann-stub#relationship"
    else:
        with pytest.raises((RuntimeError, omi_review_apply.ApplyError)):
            await omi_review_apply.write_person_relation(ANN, candidate, "panel")
    assert _reports(door, 1) == [want]
    assert _people(w)["p-ann-stub"].get("relationship") == {"commits": "neighbour", "commit_fails": None, "no_row": "cousin"}[how]


@pytest.mark.parametrize("which", ["new_contact", "existing_contact"])
@pytest.mark.parametrize("how, want", [("commits", "done"), ("commit_fails", "failed")])
@pytest.mark.asyncio
async def test_a_person_the_day_review_writes_is_done_only_once_it_has_committed(door, monkeypatch, which, how, want):
    """``write_person`` (a new contact's insert, or an existing contact's empty relationship filled) writes and THEN commits,
    as every day-review writer does. Through ``omi_review_apply._write``, the one place ``approve`` calls a writer from, the
    kernel hears ``done`` only after the commit, and ``failed`` when the commit raises. (Review of #2700.) Control run: with
    ``kernel_door.reports_after()`` dropped from ``_write`` both ``commit_fails`` cases report ``done``."""
    import contextlib

    import db_compat
    import omi_review_apply

    w = scenarios.World([])
    w.con.execute("UPDATE people SET relationship = NULL, visibility = 'personal' WHERE id = 'p-ann-stub'")
    w.con.commit()
    name = _people(w)["p-ann-stub"]["name"] if which == "existing_contact" else "Quillon Marrowby"
    before = len(_people(w))

    class Db:
        async def execute(self, sql, params=()):
            return await w.db.execute(sql, params)

        async def commit(self):
            if how == "commit_fails":
                w.con.rollback()
                raise RuntimeError("commit failed")
            await w.db.commit()

    @contextlib.asynccontextmanager
    async def handle():
        yield Db()

    scenarios._set(db_compat, "get_compat_db", handle)          # the world's own patch stack (see the test above)
    candidate = {"id": "cand-0002", "kind": "person", "payload": {"name": name, "relation": "neighbour"}}
    if how == "commits":
        assert (await omi_review_apply._write(ANN, candidate, "panel")).startswith("people:")
    else:
        with pytest.raises(RuntimeError):
            await omi_review_apply._write(ANN, candidate, "panel")
    assert _reports(door, 1) == [want]
    people = _people(w)
    if which == "new_contact":
        assert len(people) == before + (how == "commits")
    else:
        assert people["p-ann-stub"].get("relationship") == ("neighbour" if how == "commits" else None)


def test_every_day_review_writer_is_called_from_the_one_held_place():
    """``approve`` reaches a writer only through ``_write`` (which holds the door reports), and nothing else in the module
    looks a writer up. Control (planted below): a second lookup of ``WRITERS`` is seen."""
    src = (SVC / "omi_review_apply.py").read_text("utf-8")

    def lookups(text: str) -> list:
        tree = ast.parse(text)
        return sorted(fn.name for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                      for n in ast.walk(fn) if isinstance(n, ast.Subscript) and getattr(n.value, "id", "") == "WRITERS")

    assert lookups(src) == ["_write"]
    held = ast.get_source_segment(src, next(n for n in ast.walk(ast.parse(src))
                                            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_write"))
    assert "kernel_door.reports_after()" in held and "await _write(user_id, c, via)" in src
    assert lookups("WRITERS = {}\nasync def other(c):\n    return WRITERS[c['kind']]\n") == ["other"]


@pytest.mark.asyncio
async def test_an_edit_that_changed_no_row_is_reported_failed_never_done(door):
    """``ensure_person`` fills an EMPTY relationship only and the day review's relation write is guarded the same way; both
    told the kernel ``done`` when the statement returned, row changed or not. Control run: with ``"done" if filled else
    "failed"`` made ``"done"`` in ``contacts_store.ensure_person`` the second report says ``done``."""
    import contacts_store

    w = scenarios.World([])
    w.con.execute("UPDATE people SET relationship = NULL WHERE id = 'p-ann-stub'")
    w.con.commit()
    name = _people(w)["p-ann-stub"]["name"]
    for rel in ("cousin", "neighbour"):
        await contacts_store.ensure_person(w.db, ANN, name, relationship=rel, actor=ANN, stamps_at=people_service.stamps_now())
    assert _reports(door, 2) == ["done", "failed"] and _people(w)["p-ann-stub"]["relationship"] == "cousin"
    assert people_service.changed_a_row("UPDATE 1") and not people_service.changed_a_row("UPDATE 0") and not people_service.changed_a_row(0)
    assert "guarded=True" in (SVC / "omi_review_apply.py").read_text("utf-8")
