"""An AREA forget (``spine.forget(area=...)``, ``door.Door.records``): a member's row or turn forget erases their records of ONE
door area and nothing else.

Production's "forget that" / topic forget / a memory row forget used to forget the member WHOLE in the kernel, wiping their
receipts in every other area. The memory area's receipts cannot be told apart by row (a remember receipt carries no row id), so
the forget takes every memory record of the member (the safe side of that gap), never another area's, and never the told
forget's own record. Its stamp is the member's mark for that area: a memory ask stamped before it, arriving after, writes
nothing that names anyone; asks of other areas, and the told forget, are not held back.

Each test names the control that was run against it (the code broken, the test seen to fail, the code restored). Invented
people and ids only.
"""
from __future__ import annotations

import sqlite3

import pytest

from zoe_os import door, memory_door, remind_door, wire
from zoe_os.capability import ADULT, Person
from zoe_os.kernel import Kernel
from zoe_os.spine import Refused

OWNER, ADULT2 = "member-ova", "member-adu"
OLD, AT, NEW = [7, 2], [7, 3], [7, 4]
ROW = "zoe_member-ova_0123456789abcdef01234567"          # a row id: production mints it from the row's text


def kernel(tmp_path):
    k = Kernel(str(tmp_path / "k.db"), [Person(OWNER, ADULT), Person(ADULT2, ADULT)])
    k.grants.install({"skill": "door", "acts": [*memory_door.VERBS, *remind_door.VERBS]})
    return k


def ask(k, verb, *, area="memory", target=None, person=OWNER, stamps=None):
    return k.door.ask("door", area, verb, person, target=target, owner=OWNER, visibility="private", stamps=stamps)


def done(k, verb, **kw):
    out = ask(k, verb, **kw)
    k.door.report("door", out["ask"], "done")
    return out["seq"]


def live(k, seq) -> bool:
    return k.spine._db.execute("SELECT payload IS NOT NULL FROM events WHERE seq = ?", (seq,)).fetchone()[0] == 1


def holds(tmp_path, text) -> list:
    """Every table of the closed database whose rows hold ``text`` in clear."""
    con = sqlite3.connect(str(tmp_path / "k.db"))
    try:
        return sorted(t for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
                      if any(text in (c.decode("utf-8", "replace") if isinstance(c, bytes) else str(c))
                             for row in con.execute(f"SELECT * FROM {t}") for c in row))
    finally:
        con.close()


def test_an_area_forget_erases_that_areas_records_of_the_member_and_nothing_else(tmp_path):
    """The member has a reminder (another area), remembers, corrects a row, has a row-named forget record from an older client,
    and a told forget naming no row; another member corrects one of theirs. The memory forget leaves the reminder, the other
    member's record and the told forget, and nothing anywhere names the forgotten row. Controls run: with ``Door.records``
    returning every record it is given the reminder is erased and this fails; with ``Area.forgets`` emptied the told forget
    is erased and this fails."""
    k = kernel(tmp_path)
    reminder = done(k, "reminder.create", area="reminders", target="rem-0001")
    remembered = done(k, memory_door.REMEMBER)
    corrected = done(k, memory_door.CORRECT, target=ROW)
    named_forget = done(k, memory_door.FORGET, target=ROW)            # how an older client told it: the row's id on the record
    told = done(k, memory_door.FORGET)                                # the told forget as it is sent now: no row
    out = k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    assert out.count >= 6                                             # three roots and their three ``done`` reports
    assert live(k, reminder) and live(k, reminder + 1)                # another area: kept, report too
    assert live(k, told) and live(k, told + 1)                        # the told forget's own record: kept
    assert not any(live(k, s) for s in (remembered, remembered + 1, corrected, corrected + 1, named_forget, named_forget + 1))
    notice = k.spine._get(k.spine.last_seq).payload
    assert notice["scope"] == "area"
    k.close()
    assert holds(tmp_path, ROW) == []


def test_a_forget_by_another_adult_of_the_members_row_is_an_area_record_naming_them(tmp_path):
    """Another adult corrected the member's private row (the receipt is the adult's, naming the member as owner): the member's
    memory forget reaches it; the adult's reminder stays. Control run: with the nested-people seed left to whole forgets only
    the adult's correction stays and this fails."""
    k = kernel(tmp_path)
    reminder = k.door.ask("door", "reminders", "reminder.create", ADULT2, target="rem-0002", owner=ADULT2, visibility="private")["seq"]
    corrected = done(k, memory_door.CORRECT, person=ADULT2, target=ROW)
    k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    assert not live(k, corrected) and live(k, reminder)
    k.close()
    assert holds(tmp_path, ROW) == []


def test_an_ask_of_the_area_stamped_before_its_forget_writes_nothing_and_other_areas_and_the_told_forget_are_recorded(tmp_path):
    """The member's mark for the memory area: a memory ask stamped at or before it is refused ``erased`` (a bare refusal); one
    stamped after is recorded afresh; a reminder ask with the old stamp is recorded (another area); the told forget with the old
    stamp is recorded (it is that forget's own report). Controls run: with the area check dropped from ``Door.ask`` the late
    correction is recorded and this fails; with ``Area.forgets`` emptied the told forget is refused ``erased`` and this fails."""
    k = kernel(tmp_path)
    k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    for stamp in (OLD, AT):
        with pytest.raises(Refused) as exc:
            ask(k, memory_door.CORRECT, target=ROW, stamps={OWNER: stamp})
        assert exc.value.wire == door.ERASED
        late = k.spine._get(k.spine.last_seq)
        assert late.subject is None and "memory" not in late.payload
    assert k.spine._get(ask(k, memory_door.REMEMBER, stamps={OWNER: NEW})["seq"]).subject == OWNER
    assert ask(k, "reminder.create", area="reminders", target="rem-0004", stamps={OWNER: OLD})["ask"]
    assert ask(k, memory_door.FORGET, stamps={OWNER: OLD})["ask"]
    k.close()
    assert holds(tmp_path, ROW) == []


def test_an_ask_open_when_its_area_is_forgotten_is_closed_with_nothing(tmp_path):
    """An allowed memory ask not yet reported: its report after the forget writes nothing, and a restart gives it no
    ``uncertain`` receipt. Control run: with ``Door.records`` returning nothing the ask stays open and its report is recorded."""
    k = kernel(tmp_path)
    opened = ask(k, memory_door.CORRECT, target=ROW, stamps={OWNER: OLD})
    k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    with pytest.raises(ValueError):
        k.door.report("door", opened["ask"], "done", stamps={OWNER: OLD})
    k.close()
    k = kernel(tmp_path)
    assert k.recovered == []
    k.close()
    assert holds(tmp_path, ROW) == []


@pytest.mark.parametrize("extra", [{"area": "garden"}, {"area": "memory", "entity": "Zorblat"}, {"area": "memory", "seqs": [1]}])
def test_an_area_the_door_has_not_got_or_two_scopes_at_once_are_refused(tmp_path, extra):
    """A scope that cannot be honoured is refused, never widened. Controls run: with the area check removed from ``forget`` the
    unknown area is not a refusal (it fails on the door's None); with the one-scope check back to entity + topic only, the
    area with an entity is not refused."""
    k = kernel(tmp_path)
    done(k, memory_door.REMEMBER)
    with pytest.raises(Refused):
        k.spine.forget(OWNER, actor=OWNER, stamp=AT, **extra)
    k.close()


def test_the_wire_takes_an_area_and_an_area_mark_survives_a_restart(tmp_path):
    """Control run: with ``area`` left out of ``wire.OPS["forget"]`` the check answers ``unknown argument``."""
    assert wire.check_args("forget", {"subject": OWNER, "actor": OWNER, "area": "memory", "stamp": AT}) == ""
    k = kernel(tmp_path)
    k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    k.close()
    k = kernel(tmp_path)
    with pytest.raises(Refused):
        ask(k, memory_door.REMEMBER, stamps={OWNER: AT})
    k.close()


def test_a_told_forget_that_names_a_row_is_held_back_by_the_area_mark_like_any_other_ask(tmp_path):
    """An older client's told forget carries the row's id (a hash of what was forgotten). Stamped before the area forget and
    arriving after it, it must not put that id back: ``erased``, a bare refusal. The targetless one is still recorded. Control
    run: with the exemption back to the verb alone (``target is not None`` dropped from ``Door.ask``) the targeted forget is
    recorded and its row id is in the database."""
    k = kernel(tmp_path)
    k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT)
    with pytest.raises(Refused) as exc:
        ask(k, memory_door.FORGET, target=ROW, stamps={OWNER: OLD})
    assert exc.value.wire == door.ERASED and k.spine._get(k.spine.last_seq).subject is None
    assert ask(k, memory_door.FORGET, stamps={OWNER: OLD})["ask"]
    k.close()
    assert holds(tmp_path, ROW) == []


def test_an_area_forget_of_a_person_with_records_beyond_the_door_forgets_them_whole(tmp_path):
    """What the kernel HOLDS decides: a person with an event that is not a door record (a watch-only shadow's, words and all)
    is forgotten whole, every area, and the result says ``person``; a person with door records only gets the area scope.
    Control run: with ``_beyond_doors`` answering False the words are still in the database and this fails."""
    from zoe_os.events import Event, Kind, Visibility

    k = kernel(tmp_path)
    reminder = done(k, "reminder.create", area="reminders", target="rem-0005")
    k.spine._kernel_append(Event(Kind.UTTERANCE, "shadow", subject=OWNER, visibility=Visibility.PRIVATE,
                                 payload={"text": "add zqvortle-plum to the list"}))
    theirs = k.door.ask("door", "reminders", "reminder.create", ADULT2, target="rem-0006", owner=ADULT2, visibility="private")["seq"]
    k.door.ask("door", "memory", memory_door.REMEMBER, ADULT2, owner=ADULT2, visibility="private")
    assert k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT).scope == "person"
    assert not live(k, reminder)                                       # every area: the whole person
    assert k.spine.forget(ADULT2, actor=ADULT2, area="memory", stamp=AT).scope == "area"
    assert live(k, theirs)                                             # door records only: the area scope
    k.close()
    assert holds(tmp_path, "zqvortle") == []


def _stores():
    from zoe_os.brain.drivers import Alarms, Lists, Reminders

    lists, reminders, alarms = Lists(), Reminders(lambda: 0), Alarms()
    lists.rows = {OWNER: [{"list": "shopping", "item": "x", "asked": 90001}], ADULT2: [{"list": "shopping", "item": "y", "asked": 90002}]}
    reminders.rows = {OWNER: [{"note": "n", "due": 0, "asked": 90001}], ADULT2: [{"note": "m", "due": 0, "asked": 90002}]}
    alarms.at = {OWNER: {"time": "07:00", "asked": 90001}, ADULT2: {"time": "08:00", "asked": 90002}}
    return lists, reminders, alarms


def test_the_keeper_reads_an_area_notice_by_its_seqs_and_wipes_no_one_elses_rows(tmp_path):
    """A real Keeper pass over the area forget's notice: the shadow driver rows (lists, reminders, alarms) of the other member AND
    of the forgotten one stay, because an area notice affects only what its ``seqs`` list. Control run: with ``area`` left out
    of ``spine.SELECTED`` the notice falls through ``forget_affects`` to "everything" and every member's rows are wiped."""
    from zoe_os.brain.drivers import Keeper

    k = kernel(tmp_path)
    lists, reminders, alarms = _stores()
    k.install(Keeper(lists, reminders, alarms))
    done(k, memory_door.REMEMBER)
    done(k, "reminder.create", area="reminders", target="rem-0007")
    assert k.spine.forget(OWNER, actor=OWNER, area="memory", stamp=AT).scope == "area"
    k.pump()
    assert set(lists.rows) == set(reminders.rows) == set(alarms.at) == {OWNER, ADULT2}
    k.close()


def test_a_forget_notice_of_a_scope_the_keeper_does_not_know_never_reaches_another_members_rows():
    """Safe for the Keeper is NEITHER "everything" (it would wipe other members' rows) NOR "nothing" (the forgotten member's would
    stay): every row of the member the notice NAMES goes, the other member's stay; a notice naming nobody it can resolve is
    refused (not acknowledged, retried; the kernel's registered store purge ran before the notice existed). Control run: with
    the scope check removed from ``provenance.erased`` the unknown scope falls through to "everything": the other member's rows
    are wiped and this fails."""
    from zoe_os.brain.drivers import Keeper
    from zoe_os.events import Event, Kind

    lists, reminders, alarms = _stores()
    notice = Event(Kind.FORGET, "kernel", visibility="kernel", payload={"subject": OWNER, "scope": "galaxy", "seqs": [], "upto": 9})
    Keeper(lists, reminders, alarms).on_event(notice, None)
    assert set(lists.rows) == set(reminders.rows) == set(alarms.at) == {ADULT2}
    lists, reminders, alarms = _stores()
    nameless = Event(Kind.FORGET, "kernel", visibility="kernel", payload={"scope": "galaxy", "seqs": [], "upto": 9})
    with pytest.raises(Refused):
        Keeper(lists, reminders, alarms).on_event(nameless, None)
    assert set(lists.rows) == set(reminders.rows) == set(alarms.at) == {OWNER, ADULT2}
