"""Routines a household can use, the store half (``docs/architecture/routines-usable-design.md``): an adult creates a routine for
themself, a child or the house; rename, delete, remove and move a step; pause and resume; anyone recognised ticks an ordinary line for
someone else. Every new entry point goes through the one write gate and asks the kernel (``routine_door``) after the store's own checks.

Synthetic members only: ``m-alex`` / ``m-sam`` adults, ``m-riley`` a child (``member_role`` is stubbed per test). Each rule names
the control that was run against it.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

import memory_forgotten
import routines_store as rs
from routines_support import ALEX, RILEY, SAM, run, store  # noqa: F401 - store is a fixture

pytestmark = pytest.mark.ci_safe

ROLES = {ALEX: "adult", SAM: "adult", RILEY: "child"}
TODAY = date(2026, 11, 12)          # routines_support.THU


@pytest.fixture
def roles(monkeypatch):
    """Each test gets its OWN copy of the role table (review thread: a test's change must not survive its teardown)."""
    table = dict(ROLES)

    async def role(uid):
        return table.get(uid)

    monkeypatch.setattr(rs, "member_role", role)
    return table


def _kids(actor=ALEX, subject=RILEY, **kw):
    return run(rs.create_for(actor, subject, "Morning", "waking", steps=[("teeth", "check"), ("bag", "take_with")], **kw))


# -- who may create ----------------------------------------------------------------------------------------------------------------
def test_an_adult_creates_for_themself_a_child_and_the_house_and_the_given_flag_is_stored(store, roles, monkeypatch):
    """A child sets up only their own routine. Control run (review of 6fad7bea, finding 3): with the child clause of the role
    check in ``create_for`` dropped, the child's creation for ANOTHER child below succeeds (the subject is a child, so nothing
    else refuses it) and this test fails."""
    monkeypatch.setitem(roles, "m-kit", "child")
    with pytest.raises(rs.StoreError) as exc:
        run(rs.create_for(RILEY, "m-kit", "Morning", "waking"))
    assert exc.value.code == "adults_only"
    assert store.q("SELECT COUNT(*) FROM routines") == [(0,)]
    own = run(rs.create_for(RILEY, RILEY, "Bedtime", "bed"))
    assert (own["user_id"], own["created_by"], own["given"]) == (RILEY, RILEY, False)
    mine = run(rs.create_for(ALEX, ALEX, "Mine", "bed"))
    kids = _kids()
    house = run(rs.create_for(SAM, SAM, "Bins", "dinner", household=True, days="weekends"))
    assert (mine["given"], kids["given"], house["given"]) == (False, True, False)
    assert kids["user_id"] == RILEY and kids["created_by"] == ALEX and [s["text"] for s in kids["steps"]] == ["teeth", "bag"]
    assert house["visibility"] == "family" and house["days_rule"] == rs.DAY_CHOICES["weekends"]


@pytest.mark.parametrize("actor, subject, household, code", [
    (RILEY, SAM, False, "adults_only"),         # a child sets up their own routine only (owner 2026-11-30)
    (ALEX, SAM, False, "not_allowed"),          # an adult does not set up another adult's routine
    ("guest", RILEY, False, "not_allowed"),
    (RILEY, RILEY, True, "adults_only"),
])
def test_nobody_else_creates(store, roles, actor, subject, household, code):
    """Control run: with the another-adult check dropped the second row creates a routine for SAM."""
    with pytest.raises(rs.StoreError) as exc:
        run(rs.create_for(actor, subject, "Morning", "waking", household=household))
    assert exc.value.code == code
    assert store.q("SELECT COUNT(*) FROM routines")[0][0] == 0


def test_a_child_sets_up_their_own_routine_and_may_change_it(store, roles):
    """Owner answer 2026-11-30 ("yes"): it is theirs, not given. Control run: with the child clause in ``create_for`` refusing
    every child, this is ``adults_only``."""
    own = run(rs.create_for(RILEY, RILEY, "Mine", "bed", steps=["read"]))
    assert own["given"] is False and own["created_by"] == RILEY
    assert run(rs.rename_routine(RILEY, own["id"], "Bedtime"))["name"] == "Bedtime"


def test_an_unknown_role_is_neither_adult_nor_child(store, roles, monkeypatch):
    """A lookup that fails says None: the adult cannot set up a routine for a member of unknown role. Control run: treating
    None as a child creates it."""
    roles.pop(RILEY)                                     # this test's own copy (the ``roles`` fixture)
    with pytest.raises(rs.StoreError) as exc:
        _kids()
    assert exc.value.code == "not_allowed"


# -- changes ----------------------------------------------------------------------------------------------------------------------
def test_an_adult_renames_moves_removes_and_deletes_a_childs_routine(store, roles):
    """Control runs: with ``can_manage``'s adult-for-a-child clause dropped every call is ``not_found``; with ``remove_step``
    marking ``deleted = 1`` instead of deleting, the row count assertion fails (the text would outlive it)."""
    r = _kids()
    t, b = [s["id"] for s in r["steps"]]
    assert run(rs.rename_routine(ALEX, r["id"], "School morning"))["name"] == "School morning"
    assert [s["text"] for s in run(rs.move_step(ALEX, r["id"], b, "first"))] == ["bag", "teeth"]
    assert [s["text"] for s in run(rs.move_step(ALEX, r["id"], b, "down"))] == ["teeth", "bag"]
    assert [s["position"] for s in run(rs.move_step(ALEX, r["id"], t, "last"))] == [1, 2]
    run(rs.day_copy(RILEY, r["id"]))                                     # today's copy holds both lines
    run(rs.remove_step(ALEX, r["id"], t))
    assert store.q("SELECT COUNT(*) FROM routine_steps WHERE id = ?", (t,))[0][0] == 0
    assert [s["text"] for s in run(rs.day_copy(RILEY, r["id"]))["steps"]] == ["bag"]     # the pending copy went too
    run(rs.delete_routine(ALEX, r["id"]))
    assert [store.q(f"SELECT COUNT(*) FROM {t}")[0][0] for t in ("routines", "routine_steps", "routine_days", "routine_day_steps")] \
        == [0, 0, 0, 0]


def test_a_done_line_stays_when_its_step_is_removed(store, roles):
    """The record of what was done is kept. Control run: dropping the state filter deletes the done line."""
    r = _kids()
    t = r["steps"][0]["id"]
    line = run(rs.day_copy(RILEY, r["id"]))["steps"][0]["id"]
    run(rs.act_tapped(RILEY, line, "done", verified=True))
    run(rs.remove_step(ALEX, r["id"], t))
    assert store.q("SELECT state FROM routine_day_steps WHERE id = ?", (line,)) == [("done",)]


def test_a_child_does_not_change_a_routine_set_up_for_them_but_may_add_and_does_change_their_own(store, roles):
    """Owner decision 2026-11-30, held by the STORE too (door off). Control run: with the ``given`` check in ``_managed``
    dropped the child renames the routine."""
    r = _kids()
    for call in (lambda: rs.rename_routine(RILEY, r["id"], "Mine now"), lambda: rs.delete_routine(RILEY, r["id"]),
                 lambda: rs.remove_step(RILEY, r["id"], r["steps"][0]["id"]),
                 lambda: rs.move_step(RILEY, r["id"], r["steps"][0]["id"], "last")):
        with pytest.raises(rs.StoreError) as exc:
            run(call())
        assert exc.value.code == "adults_only"
    assert run(rs.add_step(RILEY, r["id"], "feed the fish"))["text"] == "feed the fish"           # adding is allowed
    own = run(rs.create_routine(RILEY, "Mine", "bed", steps=["read"]))
    assert run(rs.rename_routine(RILEY, own["id"], "Bedtime"))["name"] == "Bedtime"


@pytest.mark.parametrize("actor", [SAM, "guest", None])
def test_another_adult_routine_and_a_guest_are_never_reached(store, roles, actor):
    """``not_found`` (never a 403 oracle) for another adult's routine; guests are refused. Control run: with ``can_manage``
    answering True for any member SAM renames ALEX's routine."""
    mine = run(rs.create_for(ALEX, ALEX, "Mine", "bed"))
    with pytest.raises(rs.StoreError) as exc:
        run(rs.rename_routine(actor, mine["id"], "Ours"))
    assert exc.value.code in ("not_found", "not_allowed")
    assert run(rs.manageable_routines(actor)) == []


def test_the_manage_list_is_what_the_actor_may_manage(store, roles):
    """Control run: with the adult-for-a-child clause dropped the child's routine is missing from the adult's list."""
    kids, mine = _kids(), run(rs.create_for(ALEX, ALEX, "Mine", "bed"))
    house = run(rs.create_for(SAM, SAM, "Bins", "dinner", household=True))
    assert {r["id"] for r in run(rs.manageable_routines(ALEX))} == {kids["id"], mine["id"], house["id"]}
    assert {r["id"] for r in run(rs.manageable_routines(SAM))} == {kids["id"], house["id"]}
    assert {r["id"] for r in run(rs.manageable_routines(RILEY))} == {kids["id"], house["id"]}


def test_a_rename_naming_a_forgotten_entity_is_refused_and_the_list_withholds_it(store, roles):
    """The forgotten-words shield on the new writes. Control run: with ``texts=(name,)`` dropped from the rename the
    forgotten name is written."""
    r = _kids()
    assert run(memory_forgotten.add(ALEX, "Quinn"))
    with pytest.raises(rs.StoreError) as exc:
        run(rs.rename_routine(ALEX, r["id"], "Quinn's morning"))
    assert exc.value.code == "names_forgotten"
    assert store.q("SELECT name FROM routines") == [("Morning",)]


# -- pause --------------------------------------------------------------------------------------------------------------------------
def test_anyone_in_the_house_pauses_and_a_paused_day_is_never_missed(store, roles, caplog):
    """A sick day: nothing is copied, nothing can be ticked, and opening the next day logs no ``missed``. Control run: with
    the pause rows written OPEN (no ``closed_at``) the next day's copy logs ``missed`` for them."""
    r = _kids()
    assert run(rs.pause_routine(RILEY, r["id"], TODAY))["paused"] == [TODAY.isoformat()]      # the child may pause (decision 5)
    assert run(rs.paused_on(RILEY, r["id"])) is True and run(rs.paused_on(ALEX, r["id"])) is True
    assert run(rs.paused_on(SAM, r["id"])) is True and run(rs.paused_on("guest", r["id"])) is False
    assert run(rs.day_copy(RILEY, r["id"]))["steps"] == []
    caplog.set_level("INFO", logger="routines_store")
    run(rs.day_copy(RILEY, r["id"], TODAY + timedelta(days=1), now=rs._now_utc() + timedelta(days=1)))
    assert "event=missed" not in caplog.text


def test_a_pause_on_a_day_already_copied_keeps_its_lines_and_resume_opens_it_again(store, roles):
    """Control run: with resume deleting every paused day the copied lines are lost."""
    r = _kids()
    line = run(rs.day_copy(RILEY, r["id"]))["steps"][0]["id"]
    run(rs.pause_routine(SAM, r["id"], TODAY, TODAY + timedelta(days=2)))
    with pytest.raises(rs.StoreError) as exc:
        run(rs.act_tapped(RILEY, line, "done", verified=True))
    assert exc.value.code == "day_closed"
    assert run(rs.resume_routine(ALEX, r["id"]))["resumed"] == 3
    assert run(rs.paused_on(RILEY, r["id"])) is False
    assert store.q("SELECT COUNT(*) FROM routine_days")[0][0] == 1                # the two empty future days went
    assert run(rs.act_tapped(RILEY, line, "done", verified=True))["state"] == "done"


@pytest.mark.parametrize("start, end, code", [(TODAY - timedelta(days=1), None, "past_day"),
                                              (TODAY, TODAY + timedelta(days=rs.MAX_PAUSE_DAYS), "too_long"),
                                              (TODAY + timedelta(days=2), TODAY, "past_day")])
def test_a_pause_is_today_or_later_and_bounded(store, roles, start, end, code):
    r = _kids()
    with pytest.raises(rs.StoreError) as exc:
        run(rs.pause_routine(ALEX, r["id"], start, end))
    assert exc.value.code == code


def test_a_pause_only_closes_days_the_routine_runs_and_a_guest_never_pauses(store, roles):
    r = _kids(days="school_days")
    sat = TODAY + timedelta(days=2)                     # Thursday + 2 = Saturday
    assert run(rs.pause_routine(ALEX, r["id"], TODAY, sat + timedelta(days=2)))["paused"] == [
        TODAY.isoformat(), (TODAY + timedelta(days=1)).isoformat(), (sat + timedelta(days=2)).isoformat()]
    with pytest.raises(rs.StoreError):
        run(rs.pause_routine("guest", r["id"], TODAY))


def test_the_member_erase_reaches_the_pause_rows(store, roles):
    """Control run: none needed beyond ``forget_user``'s own routine_days delete, which is what this exercises."""
    r = _kids()
    run(rs.pause_routine(ALEX, r["id"], TODAY, TODAY + timedelta(days=5)))
    run(rs.forget_user(RILEY))
    assert store.q("SELECT COUNT(*) FROM routine_days")[0][0] == 0


# -- anyone recognised ticks for someone else (owner 2026-11-30: "anyone recognised", per-person settings later) --------------
@pytest.mark.parametrize("actor, subject, kid", [(SAM, RILEY, True), ("m-kit", RILEY, True), (RILEY, SAM, False),
                                                 (SAM, ALEX, False)])
def test_anyone_recognised_ticks_an_ordinary_line_for_someone_else_and_never_a_medicine_line(store, roles, monkeypatch, actor,
                                                                                              subject, kid):
    """Owner decision 2026-11-30, "I think we allowed it for anyone recognised with the future step of permissions in
    settings": an adult for a child, a child for another child, a child for an adult, an adult for another adult. The record
    names the one who ticked. Medicine is left as strict as before (an open question). Control runs: with ``may_tick_for``'s
    member clause back to adult-for-child only, every case but the first is ``not_found``; with the medicine exclusion dropped
    the medicine tick below succeeds."""
    monkeypatch.setitem(roles, "m-kit", "child")
    r = run(rs.create_for(ALEX, subject, "Morning", "waking", steps=[("teeth", "check"), ("tablets", "medicine")])) if kid \
        else run(rs.create_routine(subject, "Morning", "waking", steps=[("teeth", "check"), ("tablets", "medicine")]))
    teeth, med = [s["id"] for s in run(rs.day_copy(subject, r["id"]))["steps"]]
    out = run(rs.act_tapped(actor, teeth, "done", verified=True, carer=True))
    assert out["state"] == "done" and store.q("SELECT actor_user_id FROM routine_day_steps WHERE id = ?", (teeth,)) == [(actor,)]
    with pytest.raises(rs.StoreError) as exc:
        run(rs.act_tapped(actor, med, "done", verified=True, carer=True))
    assert exc.value.code == "not_found"


@pytest.mark.parametrize("actor, verified, carer", [(SAM, True, False), (SAM, False, True), ("guest", True, True),
                                                    (None, False, True), ("m-nobody", True, True)])
def test_nobody_unrecognised_ticks_for_someone_else(store, roles, actor, verified, carer):
    """The other side: main's rule for every existing caller (``carer`` off), an unrecognised voice, a guest, the bare panel and
    an id the household does not know. Control run: with ``_household_member`` answering True for anyone the last case ticks."""
    r = _kids()
    line = run(rs.day_copy(RILEY, r["id"]))["steps"][0]["id"]
    with pytest.raises(rs.StoreError) as exc:
        run(rs.act_tapped(actor, line, "done", verified=verified, carer=carer))
    assert exc.value.code == "not_found"


def test_every_new_writer_goes_through_the_one_gate():
    """The structural scan (``test_routines_store``) covers them; here, that they exist and are not exempt."""
    import ast
    from pathlib import Path

    from test_routines_store import _ungated_writers

    src = Path(rs.__file__).read_text()
    fns = {n.name for n in ast.parse(src).body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert {"rename_routine", "delete_routine", "remove_step", "move_step", "pause_routine", "resume_routine"} <= fns
    assert _ungated_writers(src) == []


# -- the kernel door (ZOE_OS_ROUTINES=kernel) ------------------------------------------------------------------------------------
@pytest.fixture
def door(monkeypatch):
    from test_routines_kernel_door import _serve
    from test_kernel_door import AreaKernel

    yield from _serve(monkeypatch, AreaKernel())


def _asked(door, n):
    from test_routines_kernel_door import _asks

    return [(a["verb"], a["person"], a.get("owner")) for a in _asks(door, n)]


def test_every_change_asks_its_verb_first_with_ids_only(store, roles, door):
    """An adult changing a child's routine asks the ``_given`` verbs; a pause asks ``routine.pause``; no name or words cross.
    Control run: with ``_asked_change`` passing ``verb`` unchanged the rename asks ``routine.edit``."""
    r = _kids()
    s = r["steps"][0]["id"]
    run(rs.rename_routine(ALEX, r["id"], "School"))
    run(rs.move_step(ALEX, r["id"], s, "last"))
    run(rs.pause_routine(RILEY, r["id"], TODAY))
    run(rs.resume_routine(SAM, r["id"]))
    run(rs.remove_step(ALEX, r["id"], s))
    run(rs.delete_routine(ALEX, r["id"]))
    got = _asked(door, 7)
    assert got == [("routine.create", ALEX, RILEY), ("routine.edit_given", ALEX, RILEY), ("routine.edit_given", ALEX, RILEY),
                   ("routine.pause", RILEY, RILEY), ("routine.pause", SAM, RILEY), ("routine.edit_given", ALEX, RILEY),
                   ("routine.delete_given", ALEX, RILEY)]
    assert not any(w in str(door.ops("door_ask")) for w in ("Morning", "School", "teeth", "bag"))


def test_a_kernel_no_is_final_and_nothing_is_written(store, roles, door):
    """Control run: with the ask moved after the UPDATE the name changes."""
    r = _kids()
    door.door = "refuse:not_owner"
    for call in (lambda: rs.rename_routine(ALEX, r["id"], "School"), lambda: rs.pause_routine(ALEX, r["id"], TODAY),
                 lambda: rs.delete_routine(ALEX, r["id"])):
        with pytest.raises(rs.routine_door.RoutineRefused):
            run(call())
    assert store.q("SELECT name FROM routines") == [("Morning",)] and store.q("SELECT COUNT(*) FROM routine_days")[0][0] == 0


def test_the_store_refuses_before_the_kernel_hears(store, roles, door):
    """A child changing a given routine is refused by the store; the kernel is never asked."""
    r = _kids()
    n = len(_asked(door, 1))
    with pytest.raises(rs.StoreError):
        run(rs.rename_routine(RILEY, r["id"], "Mine"))
    assert len(door.ops("door_ask")) == n


def test_an_adult_reads_a_childs_day_and_another_adult_routine_stays_hidden(store, roles):
    """``day_for``: the managed routine's copy, read as its subject sees it. Control run: with ``can_manage`` dropped from it
    SAM reads ALEX's own routine."""
    kids, mine = _kids(), run(rs.create_for(ALEX, ALEX, "Mine", "bed", steps=["read"]))
    assert [s["text"] for s in run(rs.day_for(SAM, kids["id"]))["steps"]] == ["teeth", "bag"]
    assert run(rs.day_for(SAM, mine["id"])) is None and run(rs.day_for("guest", kids["id"])) is None


def test_add_step_managed_lets_an_adult_add_to_a_childs_routine_and_keeps_the_step_cap(store, roles, monkeypatch):
    """Control run: with the ``count_first`` cap dropped the 4th step is added past a cap of 3."""
    r = _kids()
    assert run(rs.add_step_managed(SAM, r["id"], "shoes"))["text"] == "shoes"
    monkeypatch.setattr(rs, "MAX_STEPS", 3)
    with pytest.raises(rs.StoreError) as exc:
        run(rs.add_step_managed(ALEX, r["id"], "coat"))
    assert exc.value.code == "too_many_steps"



# -- carers (owner decisions 2026-11-30) ------------------------------------------------------------------------------------------
@pytest.fixture
def admin(store):
    store.conn.execute("CREATE TABLE IF NOT EXISTS auth_users (user_id TEXT PRIMARY KEY, role TEXT)")
    store.conn.executemany("INSERT INTO auth_users VALUES (?, ?)", [(ALEX, "admin"), (SAM, "user"), (RILEY, "user")])
    store.conn.commit()
    return ALEX


def _med(subject=SAM, by=SAM):
    r = run(rs.create_routine(subject, "Morning", "waking", created_by=by, steps=[("tablets", "medicine"), ("walk", "check")]))
    return r, [s["id"] for s in run(rs.day_copy(subject, r["id"]))["steps"]]


def test_only_an_admin_sets_a_carer_and_the_grant_is_ids_only(store, roles, admin):
    """Control run: with ``_require_admin`` passing any member SAM grants himself a carer."""
    with pytest.raises(rs.StoreError) as exc:
        run(rs.grant_carer(SAM, ALEX, SAM))
    assert exc.value.code == "admins_only"
    g = run(rs.grant_carer(ALEX, SAM, RILEY))
    assert g["carer_kind"] == "member" and g["expires_at"] is None
    assert [x["id"] for x in run(rs.carer_grants(ALEX))] == [g["id"]]
    with pytest.raises(rs.StoreError):
        run(rs.carer_grants(SAM))
    assert run(rs.revoke_carer(ALEX, g["id"]))["revoked"] is True and run(rs.is_carer(RILEY, SAM)) is False


def test_a_recognised_carer_ticks_an_ordinary_line_and_never_the_medicine(store, roles, admin):
    """Medicine stays exactly as on main while the owner's question is open (review of a9c99b31, finding 2). Control runs: with
    ``kind == "medicine"`` dropped from ``may_tick_for`` the carer's medicine tick is ``done``; with the ``verified`` check
    dropped from ``_apply`` the unrecognised carer ticks the walk."""
    run(rs.grant_carer(ALEX, SAM, RILEY))
    _, (med, walk) = _med()
    for verified in (False, True):
        with pytest.raises(rs.StoreError):
            run(rs.act_tapped(RILEY, med, "done", verified=verified, carer=True))
        with pytest.raises(rs.StoreError):
            run(rs.act_for(RILEY, med, verified=verified))
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(RILEY, walk, "done", verified=False, carer=True))
    assert run(rs.act_tapped(RILEY, walk, "done", verified=True, carer=True))["state"] == "done"
    assert store.q("SELECT actor_user_id FROM routine_day_steps WHERE id = ?", (walk,)) == [(RILEY,)]    # who ticked for whom
    assert store.q("SELECT state FROM routine_day_steps WHERE id = ?", (med,)) == [("pending",)]
    assert run(rs.act_tapped(SAM, med, "done", verified=True))["state"] == "done"                      # the subject: as on main


def test_a_member_who_is_not_the_carer_never_ticks_a_medicine_line(store, roles, admin):
    """Medicine is left as strict as on main (an open question); an ordinary line is anyone recognised's."""
    _, (med, walk) = _med()
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(ALEX, med, "done", verified=True, carer=True))      # another adult's medicine
    assert run(rs.act_tapped(ALEX, walk, "done", verified=True, carer=True))["state"] == "done"
    _, (kmed, kwalk) = _med(subject=RILEY, by=ALEX)
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(SAM, kmed, "done", verified=True, carer=True))        # a child's medicine
    assert run(rs.act_tapped(SAM, kwalk, "done", verified=True, carer=True))["state"] == "done"
    run(rs.grant_carer(ALEX, RILEY, SAM))
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(SAM, kmed, "done", verified=True, carer=True))        # a carer grant does not change that


def test_an_expired_grant_is_void_by_itself(store, roles, admin):
    """The deferred hand-over: the column works now. Control run: with the expiry ignored in ``is_carer`` this is True."""
    from datetime import timedelta as _td

    run(rs.grant_carer(ALEX, SAM, RILEY, expires_at=rs._now_utc() + _td(hours=3)))
    assert run(rs.is_carer(RILEY, SAM)) is True
    assert run(rs.is_carer(RILEY, SAM, now=rs._now_utc() + _td(hours=4))) is False
    assert run(rs.cared_for_by(RILEY, now=rs._now_utc() + _td(hours=4))) == []


def _people(store, *ids, deleted=0):
    store.conn.execute("CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, deleted INTEGER)")
    store.conn.executemany("INSERT OR REPLACE INTO people VALUES (?, ?)", [(i, deleted) for i in ids])
    store.conn.commit()


def test_a_named_guest_carer_ticks_an_ordinary_line_and_their_deletion_leaves_the_tick_and_voids_the_grant(store, roles, admin):
    """Owner, 2026-12-01: a NAMED GUEST Zoe recognises by voice, set up in settings as someone's carer, ticks their ordinary
    steps (never medicine). And "it doesnt delete ticks off a routine that would be silly": deleting the guest leaves the tick
    (history), and their leftover grant is inert on read. Control runs: with ``_carer_still_known`` answering True the deleted
    guest still ticks the second line."""
    ref = rs.guest_ref("p-guest-1")
    _people(store, "p-guest-1")
    run(rs.grant_carer(ALEX, SAM, ref))
    r = run(rs.create_routine(SAM, "Morning", "waking", steps=[("tablets", "medicine"), ("walk", "check"), ("stretch", "check")]))
    med, walk, stretch = [x["id"] for x in run(rs.day_copy(SAM, r["id"]))["steps"]]
    assert [x["id"] for x in run(rs.open_lines_for(ref, SAM))] == [walk, stretch]                   # never the medicine line
    assert run(rs.act_for(ref, walk, verified=True))["state"] == "done"
    _people(store, "p-guest-1", deleted=1)                                                          # the guest is deleted
    assert run(rs.is_carer(ref, SAM)) is False and run(rs.cared_for_by(ref)) == [] and run(rs.open_lines_for(ref, SAM)) == []
    with pytest.raises(rs.StoreError):
        run(rs.act_for(ref, stretch, verified=True))
    assert store.q("SELECT state, actor_user_id FROM routine_day_steps WHERE id = ?", (walk,)) == [("done", ref)]   # history stays
    assert store.q("SELECT COUNT(*) FROM carer_grants") == [(1,)]                                   # the row is there, and inert


def test_a_deleted_members_leftover_grant_grants_nothing_and_their_ticks_stay(store, roles, admin, monkeypatch):
    """Deleting someone never writes the grants table (main's member erase, unchanged); a deleted carer is no longer on the roster,
    so their grant is inert on read. The ticks they made stay done (history; main's erase blanks only who). Control run: with the
    ``_carer_still_known`` check dropped from ``is_carer`` the deleted carer still ticks "stretch"; with ``forget_user`` deleting
    the lines the member ticked, "walk" is gone."""
    run(rs.grant_carer(ALEX, RILEY, SAM))
    r = run(rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=[("walk", "check"), ("stretch", "check")]))
    walk, stretch = [x["id"] for x in run(rs.day_copy(RILEY, r["id"]))["steps"]]
    assert run(rs.act_tapped(SAM, walk, "done", verified=True, carer=True))["state"] == "done"
    run(rs.forget_user(SAM))
    monkeypatch.delitem(roles, SAM)                                                                 # off the roster
    assert store.q("SELECT COUNT(*) FROM carer_grants") == [(1,)]                                   # untouched by the erase
    assert run(rs.is_carer(SAM, RILEY)) is False
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(SAM, stretch, "done", verified=True, carer=True))
    assert store.q("SELECT state FROM routine_day_steps WHERE id = ?", (walk,)) == [("done",)]       # the tick is history


# -- routines an adult set up for someone else SURVIVE the adult's erase ----------------------------------------------------------
def test_a_routine_an_adult_set_up_for_a_child_stays_with_the_child_when_the_adult_is_erased(store, roles):
    """Owner, 2026-12-01: "think of something like a divorce and then one of the parents accounts being deleted and loosing all
    the routines that they set up for the kids". The routine, its name and its steps are the child's: only the creator id is
    swapped (main's ``forget_user``); the given flag stays. Control run: with ``forget_user`` deleting every routine the member
    CREATED, the child's routine is gone and this fails."""
    given = _kids()
    run(rs.add_step_managed(ALEX, given["id"], "shoes"))
    run(rs.rename_routine(ALEX, given["id"], "School morning"))
    run(rs.day_copy(RILEY, given["id"]))
    run(rs.forget_user(ALEX))
    assert store.q("SELECT name, user_id, created_by, given FROM routines") == [("School morning", RILEY, RILEY, 1)]
    assert sorted(x[0] for x in store.q("SELECT text FROM routine_steps")) == ["bag", "shoes", "teeth"]
    assert store.q("SELECT COUNT(*) FROM routine_day_steps")[0][0] == 3


# -- a child adds, but never takes away or changes an adult's step, on any routine ------------------------------------------------
def test_a_child_adds_to_a_household_routine_and_changes_nothing_on_it(store, roles):
    """Owner rule, applied generally (landing review of 93f4e77e): a child may add to a routine an adult made, but removing or
    changing an adult's steps is adults-only, whichever routine it is. Control run: with the household check in ``_managed``
    dropped the child's removal of "bins out" goes through."""
    house = run(rs.create_for(ALEX, ALEX, "Bins", "dinner", household=True, steps=[("bins out", "check")]))
    run(rs.add_step_managed(RILEY, house["id"], "recycling"))                     # adding is allowed
    steps = {s["text"]: s["id"] for s in run(rs.get_routine(ALEX, house["id"]))["steps"]}
    for call in (lambda: rs.remove_step(RILEY, house["id"], steps["bins out"]),
                 lambda: rs.move_step(RILEY, house["id"], steps["bins out"], "last"),
                 lambda: rs.rename_routine(RILEY, house["id"], "Rubbish"),
                 lambda: rs.delete_routine(RILEY, house["id"])):
        with pytest.raises(rs.StoreError) as exc:
            run(call())
        assert exc.value.code == "adults_only"
    assert [s["text"] for s in run(rs.get_routine(ALEX, house["id"]))["steps"]] == ["bins out", "recycling"]
    run(rs.remove_step(SAM, house["id"], steps["recycling"]))                    # an adult still changes it


def test_on_a_childs_own_routine_a_parents_step_is_the_parents(store, roles):
    """The same rule on the child's OWN routine, where a parent added a step (``routine_steps.by_adult``): every child write goes
    through ONE check (``_asked_change``, after the write, inside its transaction): an adult's step keeps its place, order and
    existence (landing reviews of a4761cf7 and 0b05ff79). Control runs: with that check dropped the child removes "brush hair",
    moves "read" to the end and removes "read" (each renumbering the parent's step); with ``by_adult`` stored 0 the delete
    below goes through. Each refusal leaves the steps exactly as they were (the write is rolled back)."""
    own = run(rs.create_for(RILEY, RILEY, "Bedtime", "bed", steps=[("read", "check")]))
    run(rs.add_step_managed(ALEX, own["id"], "brush hair"))
    steps = {s["text"]: s["id"] for s in run(rs.get_routine(RILEY, own["id"]))["steps"]}
    assert store.q("SELECT text, by_adult FROM routine_steps ORDER BY position") == [("read", 0), ("brush hair", 1)]
    for call in (lambda: rs.remove_step(RILEY, own["id"], steps["brush hair"]),
                 lambda: rs.move_step(RILEY, own["id"], steps["brush hair"], "first"),
                 lambda: rs.delete_routine(RILEY, own["id"])):
        with pytest.raises(rs.StoreError) as exc:
            run(call())
        assert exc.value.code == "adults_only"
    with pytest.raises(rs.StoreError) as exc:
        run(rs.move_step(RILEY, own["id"], steps["read"], "last"))                # their own step, but it would shift the parent's
    assert exc.value.code == "adults_only"
    run(rs.rename_routine(RILEY, own["id"], "Night"))                             # the routine's name is theirs
    for text in ("lights off", "teddy"):
        run(rs.add_step_managed(RILEY, own["id"], text))
    assert store.q("SELECT by_adult FROM routine_steps WHERE text = 'lights off'") == [(0,)]
    ids = {s["text"]: s["id"] for s in run(rs.get_routine(RILEY, own["id"]))["steps"]}
    run(rs.move_step(RILEY, own["id"], ids["teddy"], "up"))                       # their own steps, behind the parent's: theirs
    assert [x[0] for x in store.q("SELECT text FROM routine_steps ORDER BY position")] == ["read", "brush hair", "teddy", "lights off"]
    with pytest.raises(rs.StoreError):
        run(rs.move_step(RILEY, own["id"], ids["teddy"], "first"))                # crossing the parent's step: no
    with pytest.raises(rs.StoreError) as exc:
        run(rs.remove_step(RILEY, own["id"], steps["read"]))                      # their own step, but the parent's would move up
    assert exc.value.code == "adults_only"
    run(rs.remove_step(RILEY, own["id"], ids["lights off"]))                      # behind the parent's: nothing of theirs moves
    assert [x[0] for x in store.q("SELECT text FROM routine_steps ORDER BY position")] == ["read", "brush hair", "teddy"]
    run(rs.remove_step(ALEX, own["id"], steps["brush hair"]))                     # the parent may take theirs away
    assert run(rs.delete_routine(RILEY, own["id"]))["deleted"] is True             # then it is all the child's again


# -- forget order, as a class (landing review of 0b05ff79) --------------------------------------------------------------------------
def _entry_violations():
    """Every public function of the store that can reach ``_guarded_write``, and every public function of the voice / card turns
    that can reach one of those, must be an ``entry`` (the erase-gate snapshot taken before its first statement)."""
    import ast
    from pathlib import Path

    here = Path(rs.__file__).parent

    def scan(path, writers, attr):
        tree = ast.parse((here / path).read_text("utf-8"))
        funcs = {n.name: n for n in tree.body if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))}

        def calls(n):
            out = set()
            for c in ast.walk(n):
                if isinstance(c, ast.Call):
                    f = c.func
                    if isinstance(f, ast.Name):
                        out.add(f.id)
                    elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("rs", "rt"):
                        out.add(f"{f.value.id}.{f.attr}")
            return out
        reach = {k for k, n in funcs.items() if calls(n) & writers}
        changed = True
        while changed:
            changed = False
            for k, n in funcs.items():
                if k not in reach and calls(n) & reach:
                    reach.add(k)
                    changed = True
        bad = []
        for k in sorted(reach):
            n = funcs[k]
            if k.startswith("_") or not isinstance(n, ast.AsyncFunctionDef):
                continue
            decos = {ast.unparse(d) for d in n.decorator_list}
            if attr not in decos:
                bad.append(f"{path}:{k}")
        return reach, bad
    store_reach, bad = scan("routines_store.py", {"_guarded_write"}, "entry")
    public = {f"rs.{k}" for k in store_reach if not k.startswith("_")}
    for mod in ("routines_dialogue.py", "routines_card.py", "routines_tier.py"):
        bad += scan(mod, public, "rs.entry")[1]
    return public, bad


def test_every_writer_entry_takes_the_erase_snapshot_first():
    """Control run: with ``@entry`` removed from ``create_for`` (or ``@rs.entry`` from ``routines_dialogue.answer``) this lists it."""
    public, bad = _entry_violations()
    assert len(public) >= 15 and "rs.create_for" in public and "rs.act_tapped" in public
    assert bad == []


def test_a_forget_during_create_fors_lookups_refuses_the_write(store, monkeypatch):
    """The snapshot is taken BEFORE ``create_for`` awaits its role lookups, so a forget of the subject that completes during them
    makes the write stale (``erased``) instead of being outrun. Control run: with ``@entry`` removed from ``create_for`` the
    routine below is created for the forgotten child."""
    calls = []

    async def role(uid):
        if not calls:
            calls.append(uid)
            await rs.forget_user(RILEY)                  # the child is forgotten while the first lookup is in flight
        return ROLES.get(uid)

    monkeypatch.setattr(rs, "member_role", role)
    with pytest.raises(rs.StoreError) as exc:
        run(rs.create_for(ALEX, RILEY, "Morning", "waking", steps=[("teeth", "check")]))
    assert exc.value.code == "erased"
    assert store.q("SELECT COUNT(*) FROM routines") == [(0,)]


# -- review threads (round 8) -------------------------------------------------------------------------------------------------------
def test_a_move_reply_is_shielded_and_a_missing_step_is_refused_before_the_kernel_is_asked(store, roles, monkeypatch):
    """Control runs: with the shield dropped from ``move_step``'s reply "visit Quinn" is in it; with the step checks back inside
    ``_asked_change`` the kernel is asked about a step that does not exist."""
    r = run(rs.create_routine(ALEX, "Morning", "waking", steps=["visit Quinn", "bag"]))
    ids = {s["text"]: s["id"] for s in run(rs.get_routine(ALEX, r["id"]))["steps"]}
    assert run(memory_forgotten.add(ALEX, "Quinn"))
    out = run(rs.move_step(ALEX, r["id"], ids["bag"], "first"))
    assert [s["text"] for s in out] == ["bag"]                                    # the forgotten words never come back
    asked = []

    async def ask(verb, *a, **k):
        asked.append(verb)
        return None

    monkeypatch.setattr(rs.routine_door, "ask", ask)
    for call in (lambda: rs.remove_step(ALEX, r["id"], "no-such-step"), lambda: rs.move_step(ALEX, r["id"], "no-such-step", "up")):
        with pytest.raises(rs.StoreError) as exc:
            run(call())
        assert exc.value.code == "not_found"
    assert asked == []


def test_a_removed_step_does_not_come_back_when_a_paused_day_resumes(store, roles):
    """Control run: with the paused days left out of ``remove_step``'s day-line delete, "bag" is back after the resume."""
    r = run(rs.create_routine(ALEX, "Morning", "waking", steps=["teeth", "bag"]))
    run(rs.day_copy(ALEX, r["id"]))                                                # today's copy made first
    run(rs.pause_routine(ALEX, r["id"], TODAY))
    bag = {s["text"]: s["id"] for s in run(rs.get_routine(ALEX, r["id"]))["steps"]}["bag"]
    run(rs.remove_step(ALEX, r["id"], bag))
    run(rs.resume_routine(ALEX, r["id"]))
    assert [s["text"] for s in run(rs.day_copy(ALEX, r["id"]))["steps"]] == ["teeth"]


def test_set_days_changes_the_rule_and_leaves_a_day_already_copied_as_it_is(store, roles):
    """Landing review of f15fc096. Control run: with ``set_days`` writing ``days_rule`` NULL whatever the choice, the rule is
    not the weekend rule."""
    r = _kids()
    run(rs.day_copy(RILEY, r["id"]))                                                   # today's copy exists
    lines = "SELECT text, state FROM routine_day_steps ORDER BY text"
    before = store.q(lines)
    assert run(rs.set_days(ALEX, r["id"], "weekends")) == {"id": r["id"], "days": "weekends"}
    assert store.q("SELECT days_rule FROM routines WHERE id = ?", (r["id"],))[0][0] == rs.DAY_CHOICES["weekends"]
    assert before and store.q(lines) == before                                         # what was copied stays (history)
    with pytest.raises(rs.StoreError) as exc:
        run(rs.set_days(ALEX, r["id"], "fortnightly"))
    assert exc.value.code == "bad_days_rule"
    with pytest.raises(rs.StoreError) as exc:
        run(rs.set_days(RILEY, r["id"], "every_day"))                                 # a child does not change an adult's
    assert exc.value.code == "adults_only"


def test_status_for_reads_what_the_speaker_may_see_and_ticks_nothing(store, roles):
    """The read behind "has dad taken his medication?" (owner 2026-12-01), as the store answers it. An adult who manages a
    child's routine sees today's status, medicine included; reading never ticks; nobody reads their own status this way.
    Control run: with ``status_for``'s ``own`` check dropped (a grant only), the adult manager reads nothing."""
    r = run(rs.create_for(ALEX, RILEY, "Morning", "waking", steps=[("teeth", "check"), ("tablets", "medicine")]))
    got = run(rs.status_for(ALEX, RILEY))
    assert [(x["name"], x["medicine_visible"], [(s["text"], s["state"]) for s in x["steps"]]) for x in got] == \
        [("Morning", True, [("teeth", "pending"), ("tablets", "pending")])]
    assert store.q("SELECT COUNT(*) FROM routine_day_steps WHERE state != 'pending'")[0][0] == 0
    assert run(rs.status_for(RILEY, RILEY)) == [] and run(rs.status_for(None, RILEY)) == []
    assert r["id"]


def test_a_days_change_keeps_a_day_already_copied_in_view(store, roles):
    """Landing review of #2785 (follow-up): what was copied, and ticked, is history; the day stays in view after the schedule
    leaves it out. A day never copied is not made. Control run: with ``day_copy`` back to the schedule check alone, today's
    copy disappears after the change."""
    r = _kids()
    before = [(s["text"], s["state"]) for s in run(rs.day_copy(RILEY, r["id"]))["steps"]]
    off = "school_days" if rs.household_today().weekday() >= 5 else "weekends"   # a choice that leaves today out
    run(rs.set_days(ALEX, r["id"], off))
    assert not rs.runs_on(run(rs.manageable_routines(ALEX))[0], rs.household_today())
    after = run(rs.day_copy(RILEY, r["id"]))
    assert after is not None and [(s["text"], s["state"]) for s in after["steps"]] == before
    tomorrow = rs.household_today() + __import__("datetime").timedelta(days=1)
    if not rs.runs_on(run(rs.manageable_routines(ALEX))[0], tomorrow):
        assert run(rs.day_copy(RILEY, r["id"], tomorrow)) is None            # never copied: not made now
