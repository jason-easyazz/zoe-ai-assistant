"""The routines area of the door: the permission table for a change to a routine (a member's morning, a child's routine an
adult set up, a household routine) and for ticking its steps. The mechanism (what is recorded, ids only, the order against a
forget, ask and report) is ``door.py``. Nothing here holds a routine: no name, no step text, no how-to reaches this process.

A routine belongs to the member it is FOR (``owner``: production's ``routines.user_id``, the subject). ``visibility``
``household`` means the house shares it (production's ``family``). Production also says, in the VERB, whether someone else set
the routine up for its subject: ``routine.edit_given`` / ``routine.delete_given`` are an edit / a delete of a routine whose
creator is not its subject (the kernel never learns who the creator is).

ASKED FIRST: ``routine.create``, ``routine.edit`` (changing a step), ``routine.delete``, the two ``_given`` forms and
``routine.add_given`` (adding a template step or a one-off line to a routine set up for its subject; adding to one's own routine
is ``routine.edit``). TOLD AFTERWARDS: ``routine.tick``, ``routine.skip``, ``routine.snooze``, ``routine.undo``: the person
has already done the thing and a spoken walk has nowhere to wait, so production makes the change (after its own rules: a
medicine line needs its verified subject; a closed day is settled) and tells the kernel; "refuse" below then only means the
record says OBJECTED.

    routine     who                                    create / edit / delete                  tick / skip / snooze / undo
    any         its subject                            allow (1)                               recorded
    private     an adult, for a CHILD's routine        allow                                   recorded (2)
    private     the subject's CARER (roster guardian)  refuse not_owner (unless (2) applies)   recorded (2)
    private     any other adult or child on the roster refuse not_owner                        recorded (2)
    private     a guest on the roster                  refuse not_owner                        objected not_owner
    household   an adult on the roster                 allow                                   recorded
    household   a child on the roster                  create / add only, else adults_only (3) recorded
    household   the shared panel                       refuse not_owner                        recorded (the fridge rule)
    private     the shared panel                       refuse not_owner                        objected not_owner
    any         not on the roster                      refuse unknown_person                   objected unknown_person

(1) EXCEPT a CHILD changing or removing a step of, or deleting, a routine someone else set up for them (``routine.edit_given`` /
    ``routine.delete_given``): ``adults_only``. A child MAY ADD a step or a one-off line to it (``routine.add_given``: owner
    decision 2026-11-30, "add only"). This follows the owner's acceptance words (docs/knowledge/routines.md line 10: the child
    ticks their routine; only a parent changes it), not production's looser code. ONE LINE restores the looser rule:
    ``CHILD_MAY_CHANGE_GIVEN = True``.
(2) Owner decisions 2026-11-30: a carer ticks ANY line for the person they care for (a child or an adult; the roster's
    ``guardians`` of the subject). "I think we allowed it for anyone recognised with the future step of permissions in
    settings": anyone recognised in the household (an adult or a child on the roster, not a guest) ticks a line of anyone's
    routine; per-person control is the follow-up. Production decides which lines (a medicine line only for its verified
    subject or a recognised carer, ``routines_store.may_tick_for``) before anything is told; the kernel never sees a step's
    kind. A named guest who is a carer is a guest on the roster: recorded only once production writes carers into
    ``guardians`` (a follow-up), objected until then.
PAUSE (``routine.pause``, asked first: pausing or resuming a routine over some days, a sick day or a holiday): owner decision
2026-11-30, anyone in the household: an adult or a child on the roster, for any routine, a child's own given routine too. A
guest on the roster is refused ``not_owner``, as are the shared panel and (``unknown_person``) anyone not on the roster.
(3) ``HOUSEHOLD_CHANGE_STRICT = True`` (owner rule, applied generally on 2026-12-01: a child may add to a routine an adult made,
    but taking an adult's steps away or changing them is adults-only, whichever routine it is): only an adult edits or deletes a
    household routine; anyone still creates one or adds to it (``routine.add_given``). False is the old, looser rule.
"""
from __future__ import annotations

from .capability import ADULT, CHILD, GUEST
from .door import ADULTS_ONLY, HOUSEHOLD, NOT_OWNER, PANEL, PRIVATE, UNKNOWN_PERSON, Area
from .spine import Decision

CREATE, EDIT, DELETE, EDIT_GIVEN, DELETE_GIVEN = ("routine.create", "routine.edit", "routine.delete", "routine.edit_given",
                                                  "routine.delete_given")
#: Owner decision 2026-11-30: a child MAY ADD a step or a one-off line to a routine set up for them. ``routine.add_given`` is that
#: add; it is NOT in ``GIVEN``, so the child's own-routine rule allows it. Changing or removing a step stays ``edit_given``.
ADD_GIVEN = "routine.add_given"
#: Owner decision 2026-11-30: anyone in the household may pause (or resume) a routine for a sick day or a holiday.
PAUSE = "routine.pause"
TOLD_VERBS = ("routine.tick", "routine.skip", "routine.snooze", "routine.undo")
GIVEN = (EDIT_GIVEN, DELETE_GIVEN)
VERBS = (CREATE, EDIT, DELETE, EDIT_GIVEN, DELETE_GIVEN, ADD_GIVEN, PAUSE, *TOLD_VERBS)
#: False = the owner's acceptance words (a child does not change a routine set up for them). True = production's looser rule.
CHILD_MAY_CHANGE_GIVEN = False
#: True (owner rule, applied generally 2026-12-01): only an adult changes or deletes a household routine; a child may still ADD to it
#: (``routine.add_given``). False = the old rule (anyone in the house changes a household routine).
HOUSEHOLD_CHANGE_STRICT = True


def decide(people: dict, verb: str, actor: str, *, via: str | None = None, owner: str | None = None,
           visibility: str = PRIVATE) -> Decision:
    """The whole permission table (module docstring), one rule per line. ``people`` is the kernel's roster."""
    panel = via == PANEL
    who = None if panel else people.get(actor)
    told = verb in TOLD_VERBS
    if not panel and who is None:
        return Decision(False, UNKNOWN_PERSON)
    if panel:                                                     # nobody identified: ticks a household routine, nothing else
        return Decision(True) if told and visibility == HOUSEHOLD else Decision(False, NOT_OWNER)
    if verb == PAUSE:                                             # a sick day or a holiday: anyone in the house
        return Decision(False, NOT_OWNER) if who.role == GUEST else Decision(True)
    if owner == actor:                                            # their own routine
        if verb in GIVEN and who.role == CHILD and not CHILD_MAY_CHANGE_GIVEN:
            return Decision(False, ADULTS_ONLY)                   # ... set up for a child by someone else: the child ticks, a parent changes
        return Decision(True)
    if visibility == HOUSEHOLD:                                   # the house's routine: anyone in the house
        if HOUSEHOLD_CHANGE_STRICT and not told and verb not in (CREATE, ADD_GIVEN) and who.role != ADULT:
            return Decision(False, ADULTS_ONLY)
        return Decision(True)
    subject = people.get(owner) if owner else None
    if told and subject is not None and actor in subject.guardians:
        return Decision(True)                                     # the subject's CARER (a guardian on the roster) ticks for them
    if told and who.role != GUEST:
        return Decision(True)                                     # anyone recognised in the household ticks (2)
    if subject is not None and subject.role == CHILD and who.role == ADULT:
        return Decision(True)                                     # an adult sets up, changes and ticks a child's routine
    return Decision(False, NOT_OWNER)


AREA = Area("routines", VERBS, decide, target="routine")
