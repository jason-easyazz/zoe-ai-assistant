"""A row or turn forget reaches only the member's MEMORY-area records in the Zoe OS kernel, and its own report is recorded.

The switch-on rehearsal (2026-12-01, every door on): "forget that" sent three WHOLE-member kernel forgets (one per eraser:
the rows, the words, the transcript) and wiped the member's receipts in every area; the memory door's told ``memory.forget``
then arrived after them and was refused ``erased``, so the kernel held no record of the forget. Now ``forget_for_erase`` sends
an AREA forget (``area="memory"``, stamped) while a door is on and the watch-only shadow is off, and the told forget names no
row and is told once per request.

What the kernel holds after one "forget that" (the real daemon, ``labs/zoe-os/shadow_daemon.py``): the other areas' receipts,
unchanged; NO memory receipt of the member but the one told forget (a remember receipt carries no row id, so the kernel cannot
tell one fact's from another's: every memory record of the member goes, never another area's); no word of the fact and no row
id anywhere in its files. A whole-member forget is unchanged. Every door off: the forget the kernel is sent is main's, byte for
byte. Each test names the control that was run against it. Invented people and words only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import closing

import pytest

from test_os_shadow_contract import DAEMON, _request, holds, kernel_db, start, state, stop  # noqa: F401 - state: the fixture

import kernel_door
import os_shadow

pytestmark = [pytest.mark.ci_safe, pytest.mark.skipif(not DAEMON.is_file(), reason="the lab Zoe OS kernel is not in this tree")]

MEMBER, OTHER = "member-qv7f", "member-qv7g"
SAID = "remember that my test word is zqvortle"
FACT = "User's test word is zqvortle."
KEPT_SAID = "remember that my other word is plimbrask"
KEPT = "User's other word is plimbrask."
WORDS = ("zqvortle", "plimbrask")


def _receipts(state) -> list:
    """The payload of every action receipt still holding one (not erased) in the kernel's record (test inspection only)."""
    with closing(kernel_db(state)) as db:
        return [json.loads(p) for (p,) in db.execute("SELECT payload FROM events WHERE kind = 'action_receipt' AND payload IS NOT NULL")]


def _live(state, *verbs) -> list:
    return [p for p in _receipts(state) if p.get("action") in verbs]


def _settle(state, check, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not check():
        time.sleep(0.05)
    return check()


@pytest.fixture
def doors(state, monkeypatch):
    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"}], monkeypatch)
    import exact_words
    import memory_scenarios as scenarios
    import turn_forget

    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    for flag in ("ZOE_OS_MEMORY", "ZOE_OS_LISTS", "ZOE_OS_REMINDERS"):
        monkeypatch.setenv(flag, "kernel")
    monkeypatch.setenv("ZOE_OS_LISTS_ASK_MS", "2000")
    monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)
    os_shadow.start_doors()
    exact_words.set_backend(exact_words.MemoryBackend())
    turn_forget.reset()
    scenarios._fresh()
    try:
        yield state
    finally:
        scenarios._restore()
        scenarios._fresh(done=True)
        turn_forget.reset()
        exact_words.set_backend(None)
        stop(proc)


async def _the_member_acts(w) -> tuple:
    """A list add and a reminder (two other areas), then two facts the member asked Zoe to remember, each in its own turn."""
    import memory_actor
    import turn_forget

    for ask, report in ((os_shadow.ask_list("item.add", MEMBER, list_id="list-zq1", item_ids=("item-zq1",), owner=MEMBER), "lists"),
                        (os_shadow.ask_door("reminders", "reminder.create", MEMBER, target="rem-zq1", owner=MEMBER), "reminders")):
        decision, _r, ask_id, stamps = await ask
        assert decision == "allow"
        os_shadow.report_door(report, ask_id, "done", stamps)
    rows = []
    for said, fact in ((KEPT_SAID, KEPT), (SAID, FACT)):
        turn_forget.note_user_turn(MEMBER, said, now=time.time() - 1)
        rows.append(await w.svc.ingest(fact, user_id=MEMBER, source="voice_fact", confidence=0.9, source_excerpt=said,
                                       acting=memory_actor.member(MEMBER)))
    await asyncio.sleep(0.5)                 # every ask and report is over before the forget
    return rows


def _check_one_forget(state, caplog, forgotten_row, kept_row):
    assert _settle(state, lambda: len(_live(state, "memory.forget")) == 2)        # the told forget's ask and its ``done``
    told = _live(state, "memory.forget")
    assert all("memory" not in p for p in told)                                    # it names no row
    assert len(_live(state, "item.add")) == 2 and len(_live(state, "reminder.create")) == 2     # other areas: untouched
    assert _live(state, "memory.remember", "memory.correct", "memory.approve") == []   # every other memory record: gone
    lines = [r.getMessage() for r in caplog.records if "verb=memory.forget" in r.getMessage()]
    assert len(lines) == 1 and "decision=recorded" in lines[0], lines
    for text in (*WORDS, forgotten_row.id, kept_row.id):
        assert holds(state, text, kernel=True) == [], text
    assert not any(w in r.getMessage() for r in caplog.records for w in WORDS)


def test_forget_that_erases_only_the_members_memory_records_and_is_recorded_once(doors, caplog):
    """"forget that" through the intent router. Controls run: with ``forget_for_erase`` back to the whole member (``"memory"``
    dropped from its ``_forget`` call) the kernel's forgets are ``person`` scope and this fails; with ``memory_door._first_told``
    answering True every time more than one told forget is recorded and this fails at the told count; with the told forget
    naming its row again (``tell_after`` passing ``row``) the area forget erases it as a record naming a forgotten row and
    this fails at the told count."""
    import intent_router
    import memory_scenarios as scenarios
    import turn_forget

    caplog.set_level(logging.INFO, logger="os_shadow")

    async def run():
        w = scenarios.World()
        kept, gone = await _the_member_acts(w)
        turn_forget.note_user_turn(MEMBER, "forget that")
        reply = await intent_router.execute_intent(intent_router.Intent("memory_forget_last", {}), MEMBER)
        await asyncio.sleep(0.5)
        return reply, kept, gone, w

    reply, kept, gone, w = asyncio.run(_request(run()))
    assert reply.startswith("Done") and gone.id not in w.col.rows and kept.id in w.col.rows
    with closing(kernel_db(doors)) as db:
        scopes = [json.loads(p)["scope"] for (p,) in db.execute("SELECT payload FROM events WHERE kind = 'forget'")]
    assert scopes and set(scopes) == {"area"}                    # no whole-member forget
    _check_one_forget(doors, caplog, gone, kept)


def test_a_topic_forget_erases_only_the_members_memory_records_and_is_recorded_once(doors, caplog):
    """"forget what I told you about zqvortle" (``forget_topic``). Control run: with ``forget_for_erase`` back to the whole
    member the told forget is refused ``erased`` and never recorded, and this fails."""
    import forget_topic
    import memory_actor
    import memory_scenarios as scenarios

    caplog.set_level(logging.INFO, logger="os_shadow")

    async def run():
        w = scenarios.World()
        kept, gone = await _the_member_acts(w)
        reply = await forget_topic.execute(MEMBER, "zqvortle", acting=memory_actor.member(MEMBER))
        await asyncio.sleep(0.5)
        return reply, kept, gone, w

    reply, kept, gone, w = asyncio.run(_request(run()))
    assert gone.id not in w.col.rows and kept.id in w.col.rows, reply
    _check_one_forget(doors, caplog, gone, kept)


def test_a_whole_member_forget_still_erases_everything(doors):
    """``delete_user`` is the whole member, as before: every area. Control run: with ``forget_user`` sending ``"memory"`` too,
    the list and reminder receipts stay and this fails."""
    import memory_actor
    import memory_scenarios as scenarios

    async def run():
        w = scenarios.World()
        await _the_member_acts(w)
        assert await w.svc.delete_user(MEMBER, actor=MEMBER, acting=memory_actor.member(MEMBER)) == 2
        await asyncio.sleep(0.5)

    asyncio.run(_request(run()))
    assert _receipts(doors) == []                                                # every area, the told forget included
    assert holds(doors, MEMBER, kernel=True) == []


def test_an_ask_about_the_forgotten_row_stamped_before_the_forget_is_not_recorded_after_it(doors):
    """A correction of the row asked (stamped) before the row forget, reaching the kernel after it: ``erased``, nothing
    recorded. A list ask with the same old stamp is recorded (another area). Control run: with the area check dropped from the
    kernel's ``Door.ask`` the late correction is allowed and its row id is in the kernel's files."""
    row = "zoe_" + MEMBER + "_0123456789abcdef01234567"
    stamps = {MEMBER: os_shadow.erase_stamp(MEMBER)}

    def late(verb, area, args):
        return os_shadow._door_call(os_shadow._Kernel(), verb, MEMBER, {"area": area, "owner": MEMBER, "visibility": "private",
                                    "stamps": stamps, **args}, time.monotonic() + 2, "door_ask")

    assert asyncio.run(os_shadow.forget_for_erase(MEMBER)) >= 0
    assert late("memory.correct", "memory", {"target": row}) == ("not_checked", "erased", None)
    assert late("reminder.create", "reminders", {"target": "rem-zq2"})[0] == "allow"
    assert holds(doors, row, kernel=True) == []


def test_an_older_kernel_without_the_area_scope_gets_the_whole_member_and_nothing_is_left(doors, monkeypatch):
    """A kernel that answers ``bad_request`` to ``area`` (one from before it): the forget is the whole member, stamped: the
    safe side. Played on the real daemon by refusing ``area`` in the client the way an older kernel's wire would. Control run:
    with the area fallback removed from ``_forget_call`` the forget is sent without a stamp (the pre-stamp fallback) and the
    member's mark is missing, so the late list ask below is recorded and this fails."""
    import memory_scenarios as scenarios

    real = os_shadow._Kernel.call

    def older(self, skill, op, until=None, **args):
        if op == "forget" and "area" in args:
            raise os_shadow.KernelProtocol("bad_request")
        return real(self, skill, op, until, **args)

    async def run():
        await _the_member_acts(scenarios.World())

    asyncio.run(_request(run()))
    stamps = {MEMBER: os_shadow.erase_stamp(MEMBER)}
    monkeypatch.setattr(os_shadow._Kernel, "call", older)
    assert asyncio.run(os_shadow.forget_for_erase(MEMBER)) >= 1
    assert _receipts(doors) == []                                                # every area: the whole member
    late = os_shadow._door_call(os_shadow._Kernel(), "item.add", MEMBER, {"list": "list-zq1", "owner": MEMBER,
                                "visibility": "private", "stamps": stamps}, time.monotonic() + 2)
    assert late == ("not_checked", "erased", None)
    assert holds(doors, MEMBER, kernel=True) == []


# ---- the call the kernel is sent (a recording fake kernel) ----------------------------------------------------------------------------
@pytest.mark.parametrize("doors_on, shadow, want", [
    ((), "off", {"subject", "actor"}),                                       # every door off: main's call, byte for byte
    (("ZOE_OS_LISTS",), "shadow", {"subject", "actor", "stamp"}),            # the shadow on: the whole member, as before
    (("ZOE_OS_LISTS",), "off", {"subject", "actor", "stamp", "area"}),       # memory off, another door on: the memory area
    (("ZOE_OS_MEMORY",), "off", {"subject", "actor", "stamp", "area"}),
])
@pytest.mark.asyncio
async def test_the_forget_a_row_forget_sends(monkeypatch, doors_on, shadow, want):
    """Controls run: with ``area`` sent whatever the doors say the first case fails; with the shadow check dropped from
    ``_forget_call`` the second fails; with ``forget_for_erase`` back to the whole member the last two fail."""
    import tempfile
    from pathlib import Path

    from test_lists_kernel_door import DoorKernel

    k = DoorKernel()
    state = Path(tempfile.mkdtemp(prefix="osf"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [MEMBER]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", shadow)
    for area in os_shadow.AREAS.values():
        monkeypatch.delenv(area.flag, raising=False)
    for flag in doors_on:
        monkeypatch.setenv(flag, "kernel")
    os_shadow._reset_for_tests()
    try:
        with kernel_door.request_scope():
            assert await os_shadow.forget_for_erase(MEMBER) == 3
        (sent,) = k.ops("forget")
        assert set(sent) == want and sent.get("area", "memory") == "memory"
    finally:
        os_shadow._reset_for_tests()
        k.close()


def test_what_the_kernel_holds_decides_a_member_the_shadow_recorded_is_forgotten_whole_after_the_shadow_is_off(doors, monkeypatch, caplog):
    """The shadow recorded a list add (its words in the kernel's record) while it was on; then it was switched off. The flag
    says nothing about what is HELD, so the member's row forget must still erase those words: the kernel escalates the area
    forget to the whole member and says ``scope: person``. A member with door records only gets the area scope (their
    reminder stays). Control run: with ``Spine._beyond_doors`` answering False (the decision left to the caller's current
    flag) the words are still in the kernel's files and this fails."""
    from test_os_shadow_contract import settle

    words = "zqvortle-quince-item"
    monkeypatch.setenv("ZOE_OS_LISTS", "off")                         # the list add hook is the shadow's while the lists door is off
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "shadow")
    os_shadow.revive()
    os_shadow.note_add(MEMBER, source="spoken", list_type="shopping", list_name="list-zq9", item=words)
    settle(1)
    assert holds(doors, words, kernel=True)                            # the scan finds what is there
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    monkeypatch.setenv("ZOE_OS_LISTS", "kernel")

    async def other_acts():
        decision, _r, ask_id, stamps = await os_shadow.ask_door("reminders", "reminder.create", OTHER, target="rem-zq7", owner=OTHER)
        assert decision == "allow"
        os_shadow.report_door("reminders", ask_id, "done", stamps)
        await asyncio.sleep(0.5)

    asyncio.run(_request(other_acts()))
    caplog.set_level(logging.INFO, logger="os_shadow")
    erased = asyncio.run(os_shadow.forget_for_erase(MEMBER))
    asyncio.run(os_shadow.forget_for_erase(OTHER))
    assert holds(doors, words) == []                                   # the old shadow payload: in no file
    assert erased >= 1
    assert any("escalated scope=person" in r.getMessage() for r in caplog.records)
    with closing(kernel_db(doors)) as db:
        scopes = [json.loads(p)["scope"] for (p,) in db.execute("SELECT payload FROM events WHERE kind = 'forget'")]
    assert "person" in scopes and "area" in scopes
    assert len(_live(doors, "reminder.create")) == 2                   # the door-only member's other area: kept


@pytest.mark.asyncio
async def test_an_area_forget_answered_without_its_scope_is_followed_by_the_whole_member(monkeypatch):
    """A kernel that took ``area`` but answers without ``scope`` did not check what it holds of the member beyond door records,
    so the narrow answer is not trusted: the whole member is forgotten next, stamped. Control run: without that follow-up in
    ``_forget_call`` only the area forget is sent and this fails."""
    import tempfile
    from pathlib import Path

    from test_lists_kernel_door import DoorKernel

    class Unscoped(DoorKernel):
        def _answer(self, conn, skill, req):
            if req["op"] == "forget":                       # (the fake records every call itself)
                return self._ok(conn, req, {"count": 3, "upto": 0})
            return super()._answer(conn, skill, req)

    k = Unscoped()
    state = Path(tempfile.mkdtemp(prefix="osf"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [MEMBER]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
    monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")
    os_shadow._reset_for_tests()
    try:
        with kernel_door.request_scope():
            assert await os_shadow.forget_for_erase(MEMBER) == 3
        assert [sorted(a) for a in k.ops("forget")] == [["actor", "area", "stamp", "subject"], ["actor", "stamp", "subject"]]
    finally:
        os_shadow._reset_for_tests()
        k.close()


def test_an_area_forget_of_a_former_member_keeps_them_forgettable_and_the_whole_forget_then_cleans_up(state, monkeypatch):
    """The daemon's whole-person cleanup (``ShadowServer.forgot``: drop a former member from the kernel's people) follows what the
    forget DID, not what was asked. A memory-area forget of a member taken off the roster, who has a record in another area,
    keeps them known; their whole-member forget then succeeds and removes them. Control run: with ``_op_forget`` back to the
    request's arguments (an area forget counted as whole) the area forget drops them from the kernel's people (and the whole
    forget would then answer "never knew them" with their reminder record left): this fails at the first ``known`` check."""
    from test_os_shadow_contract import known

    def doors_on():
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        for flag in ("ZOE_OS_MEMORY", "ZOE_OS_REMINDERS"):
            monkeypatch.setenv(flag, "kernel")
        monkeypatch.setattr(os_shadow, "ASK_DEADLINE_S", 2.0)

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"}], monkeypatch)
    try:
        doors_on()
        os_shadow.start_doors()

        async def acts():
            decision, _r, ask_id, stamps = await os_shadow.ask_door("reminders", "reminder.create", OTHER, target="rem-zq8", owner=OTHER)
            assert decision == "allow"
            os_shadow.report_door("reminders", ask_id, "done", stamps)
            await asyncio.sleep(0.5)

        asyncio.run(_request(acts()))
    finally:
        stop(proc)
    proc = start(state, [{"id": MEMBER, "role": "adult"}], monkeypatch)            # OTHER is a former member now
    try:
        doors_on()
        assert OTHER in known(state)
        asyncio.run(os_shadow.forget_for_erase(OTHER))
        assert OTHER in known(state)                                                 # an area forget is not a whole one
        assert len(_live(state, "reminder.create")) == 2
        assert asyncio.run(os_shadow.forget_user(OTHER)) >= 1
        assert OTHER not in known(state) and _live(state, "reminder.create") == []
        assert holds(state, OTHER, kernel=True) == []
    finally:
        stop(proc)


def test_an_escalated_area_forget_of_a_former_member_does_the_whole_person_cleanup(state, monkeypatch):
    """A former member the shadow recorded: their area forget is escalated by the kernel (``scope: person``), so the daemon
    drops them as for any whole forget. Control run: with ``_op_forget`` never cleaning up after an area request (the reply's
    scope ignored) they stay known and this fails."""
    from test_os_shadow_contract import known, settle

    proc = start(state, [{"id": MEMBER, "role": "adult"}, {"id": OTHER, "role": "adult"}], monkeypatch)
    try:
        os_shadow.note_add(OTHER, source="spoken", list_type="shopping", list_name="list-zq3", item="zqvortle-fig-item")
        settle(1)
    finally:
        stop(proc)
    proc = start(state, [{"id": MEMBER, "role": "adult"}], monkeypatch)
    try:
        monkeypatch.setenv("ZOE_OS_LIST_SHADOW", "off")
        monkeypatch.setenv("ZOE_OS_MEMORY", "kernel")
        assert OTHER in known(state)
        assert asyncio.run(os_shadow.forget_for_erase(OTHER)) >= 1
        assert OTHER not in known(state) and holds(state, "zqvortle-fig-item") == []
    finally:
        stop(proc)
