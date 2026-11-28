"""The routines area of the door (``zoe_os/routines_door.py``): one test per row of the table, both cells of the permission
record both ways (they replaced the module's two switches when the record arrived, ``zoe_os/policy.py``), the
record (ids only, under the ``routine`` key), and the same verbs over the daemon's wire. Each test names the control that was
run against it. Invented people and ids only.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from zoe_os import door, policy
from zoe_os import routines_door as R
from zoe_os.capability import ADULT, CHILD, GUEST, Person
from zoe_os.kernel import Kernel
from zoe_os.spine import Refused

OWNER, ADULT2, KID, KID2, VISITOR, STRANGER = "member-ova", "member-adu", "member-kip", "member-kop", "member-gus", "member-zzz"
PEOPLE = {p.id: p for p in (Person(OWNER, ADULT), Person(ADULT2, ADULT), Person(KID, CHILD, guardians=(OWNER,)),
                            Person(KID2, CHILD, guardians=(OWNER,)), Person(VISITOR, GUEST))}
ALLOW = R.Decision(True)
ASKED = (R.CREATE, R.EDIT, R.DELETE, R.EDIT_GIVEN, R.DELETE_GIVEN)
OWN = (R.CREATE, R.EDIT, R.DELETE)
#: the two cells as built: for an adult, a child, a guest, the panel
SHIPPED = (policy.CELLS[R.CHANGE_GIVEN].built, policy.CELLS[R.HOUSEHOLD_CHANGE].built)


def setting(section: str, of: str, cell: str, value: str) -> policy.Policy:
    """A permission record with ONE cell set, as the door hands it to the table."""
    return policy.parse({"v": 1, section: {of: {cell: value}}})
ROUTINE = "0f0e0d0c-0b0a-4908-8706-050403020100"


def decided(verb, actor, **kw):
    return R.decide(PEOPLE, verb, actor, **kw)


def refused(reason):
    return (False, reason, None)


@pytest.mark.parametrize("verb", OWN + R.TOLD_VERBS)
@pytest.mark.parametrize("who", [OWNER, KID, VISITOR])
@pytest.mark.parametrize("visibility", ["private", "household"])
def test_a_member_does_everything_to_their_own_routine(verb, who, visibility):
    """Control run: with the own-routine rule dropped a child's own private routine is ``not_owner``."""
    assert decided(verb, who, owner=who, visibility=visibility) == ALLOW


def test_a_child_ticks_a_routine_set_up_for_them_and_does_not_change_it_and_the_cell_restores_the_looser_rule():
    """The owner's acceptance words (routines.md line 10), ON as shipped. The switch this test used to flip
    (``CHILD_MAY_CHANGE_GIVEN``) is now the cell ``routines.change_given`` of the permission record (owner, 2026-11-28: an
    admin chooses, per profile); the rule as shipped is the cell's built default and is asserted here unchanged. Control
    run: with the child's built default ``allow``, or the household cell's ``refuse`` for a child, the shipped-values
    assertion fails; with the lookup dropped from ``decide`` (always allowed) the first loop fails, and with the policy
    handed in ignored (``policy = DEFAULT``) the last loop fails."""
    assert SHIPPED == (("allow", "refuse", "allow", "refuse"), ("allow", "allow", "allow", "refuse"))
    for verb in R.GIVEN:
        assert decided(verb, KID, owner=KID) == refused(door.ADULTS_ONLY)
        assert decided(verb, OWNER, owner=OWNER) == ALLOW and decided(verb, VISITOR, owner=VISITOR) == ALLOW      # not a child
    for verb in R.TOLD_VERBS:
        assert decided(verb, KID, owner=KID) == ALLOW
    looser = setting("templates", "child", R.CHANGE_GIVEN, "allow")
    for verb in R.GIVEN:
        assert decided(verb, KID, owner=KID, policy=looser) == ALLOW
        assert decided(verb, KID, owner=KID, policy=setting("profiles", KID2, R.CHANGE_GIVEN, "allow")) == refused(door.ADULTS_ONLY)


@pytest.mark.parametrize("verb", ASKED)
def test_an_adult_sets_up_and_changes_a_childs_routine_and_never_ticks_it(verb):
    """Control run: with the adult-for-a-child rule dropped this is ``not_owner``; with it covering the told verbs an adult
    ticks a child's step."""
    assert decided(verb, ADULT2, owner=KID) == ALLOW
    for told in R.TOLD_VERBS:
        assert decided(told, ADULT2, owner=KID) == refused(door.NOT_OWNER)


@pytest.mark.parametrize("verb", R.VERBS)
@pytest.mark.parametrize("who, owner", [(ADULT2, OWNER), (KID2, KID), (KID, OWNER), (VISITOR, KID), (KID2, None)])
def test_nobody_else_touches_a_private_routine(verb, who, owner):
    """An adult's from another adult, a child's from another child or a guest. Control run: with the last rule answering
    allow a child changes an adult's private routine."""
    assert decided(verb, who, owner=owner) == refused(door.NOT_OWNER)


@pytest.mark.parametrize("verb", R.VERBS)
@pytest.mark.parametrize("who", [ADULT2, KID2, VISITOR])
def test_anyone_in_the_house_changes_and_ticks_a_household_routine(verb, who):
    """Today's rule, kept (that it is the SHIPPED value is asserted with the other cell above). Control run: with the
    household rule answering ``not_owner`` this fails."""
    assert decided(verb, who, owner=OWNER, visibility="household") == ALLOW


def test_the_household_cell_refused_leaves_a_household_routine_to_its_subject_or_an_adult():
    """What ``HOUSEHOLD_CHANGE_STRICT`` did, now the cell ``routines.change`` refused for children and guests (a refusal a
    setting makes names its step: ``off_for_role``). Control run: with the lookup dropped from the household branch of ``decide`` a
    child still edits the house's routine."""
    strict = policy.parse({"v": 1, "templates": {"child": {R.HOUSEHOLD_CHANGE: "refuse"}, "guest": {R.HOUSEHOLD_CHANGE: "refuse"}}})

    def strictly(verb, who, **kw):
        return decided(verb, who, policy=strict, **kw)

    for verb in (R.EDIT, R.DELETE, R.EDIT_GIVEN, R.DELETE_GIVEN):
        assert strictly(verb, KID2, owner=OWNER, visibility="household") == refused(policy.OFF_ROLE)
        assert strictly(verb, VISITOR, owner=OWNER, visibility="household") == refused(policy.OFF_ROLE)
        assert strictly(verb, ADULT2, owner=OWNER, visibility="household") == ALLOW
    assert strictly(R.EDIT, KID, owner=KID, visibility="household") == ALLOW                 # its subject
    assert strictly(R.CREATE, KID2, owner=OWNER, visibility="household") == ALLOW            # anyone still makes one
    for told in R.TOLD_VERBS:
        assert strictly(told, KID2, owner=OWNER, visibility="household") == ALLOW            # and ticks it


def test_the_panel_ticks_a_household_routine_and_nothing_else():
    """The fridge rule. Control run: with the panel rule answering allow the bare panel edits a routine."""
    for told in R.TOLD_VERBS:
        assert decided(told, "kiosk-1", via="panel", owner=OWNER, visibility="household") == ALLOW
        assert decided(told, "kiosk-1", via="panel", owner=OWNER) == refused(door.NOT_OWNER)
    for verb in ASKED:
        for vis in ("private", "household"):
            assert decided(verb, "kiosk-1", via="panel", owner=OWNER, visibility=vis) == refused(door.NOT_OWNER)


@pytest.mark.parametrize("verb", R.VERBS)
def test_someone_not_on_the_roster_is_refused_everything(verb):
    """Control run: with the roster check dropped a stranger ticks the house's routine."""
    assert decided(verb, STRANGER, owner=STRANGER) == refused(door.UNKNOWN_PERSON)
    assert decided(verb, STRANGER, owner=OWNER, visibility="household") == refused(door.UNKNOWN_PERSON)
    assert len(R.VERBS) == 9 and R.TOLD_VERBS == ("routine.tick", "routine.skip", "routine.snooze", "routine.undo")


def test_the_record_holds_ids_only_and_the_daemon_serves_the_area_with_no_field_for_words(tmp_path):
    """Control run: with the area keyed ``target="memory"`` the payload assertion fails; with the routine verbs left out of
    the daemon's manifest every ask is refused."""
    k = Kernel(str(tmp_path / "k.db"), list(PEOPLE.values()))
    k.grants.install({"skill": "door", "acts": list(R.VERBS)})
    a = k.door.ask("door", "routines", R.EDIT, OWNER, target=ROUTINE, owner=KID)
    assert k.spine._get(a["seq"]).payload == {"action": R.EDIT, "skill": "door", "grant_id": None, "proof": None, "verified": False,
                                              "outcome": "allowed", "reversible": False, "vis": "private", "routine": ROUTINE, "owner": KID}
    with pytest.raises(Refused) as exc:
        k.door.ask("door", "routines", R.EDIT_GIVEN, KID, target=ROUTINE, owner=KID)
    assert exc.value.wire == door.ADULTS_ONLY
    with pytest.raises(ValueError):
        k.door.ask("door", "memory", R.EDIT, OWNER, owner=OWNER)
    k.close()
    from test_shadow_daemon import Shadow, settled
    from zoe_os import wire

    state = Path(tempfile.mkdtemp(prefix="zd"))
    state.chmod(0o700)
    settled(state)
    (state / "people.json").write_text(json.dumps({"people": [{"id": OWNER, "role": "adult"}, {"id": KID, "role": "child",
                                                                                                "guardians": [OWNER]}]}))
    d = Shadow(state)
    try:
        def call(verb, person, **kw):
            return d.brain.call("door_ask", area="routines", verb=verb, person=person, **kw)

        assert call(R.CREATE, OWNER, owner=KID)["ask"] and call("routine.tick", KID, target=ROUTINE, owner=KID)["ask"]
        assert call("routine.tick", "kiosk-1", via="panel", target=ROUTINE, owner=OWNER, visibility="household")["ask"]
        for verb, person, kw, reason in ((R.DELETE_GIVEN, KID, {"owner": KID}, door.ADULTS_ONLY),
                                         ("routine.tick", OWNER, {"owner": KID}, door.NOT_OWNER),
                                         (R.CREATE, STRANGER, {"owner": STRANGER}, door.UNKNOWN_PERSON)):
            with pytest.raises(Refused) as exc:
                call(verb, person, **kw)
            assert str(exc.value) == reason
        for words in ({"name": "words"}, {"text": "words"}, {"step": "words"}):
            with pytest.raises(wire.WireError):
                call(R.EDIT, OWNER, owner=OWNER, **words)
    finally:
        d.stop()
