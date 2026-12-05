---
type: Reference
title: Zoe OS routines door - a routine's changes ask the kernel, its ticks are told afterwards
description: ZOE_OS_ROUTINES=kernel (default off; needs ZOE_ROUTINES=on to matter). Where routines live and their one writer, what asks first (create, add a step, a one-off), what is made first and told afterwards (tick, skip, snooze, undo), the table with its two switches (a child does not change a routine set up for them, as the owner's acceptance words say), what crosses the socket, the card API, and the switch-on steps.
tags: [zoe-os, kernel, routines, door, children, flag-dark]
timestamp: 2026-11-30T00:00:00Z
---

# Zoe OS routines door

**Status 2026-11-22: built, flag-dark.** Routines themselves are flag-dark too (`ZOE_ROUTINES`, `ZOE_ROUTINE_VOICE`, both
off: [routines.md](routines.md)). Nothing on this page is live.

## 1. Where routines live, and their one writer [code]

Four tables (`routines`, `routine_steps`, `routine_days`, `routine_day_steps`), written only by `routines_store.py`
(`tests/test_routines_same_as_main.py` scans every module). A routine belongs to the member it is FOR (`user_id`, the
subject); `created_by` is who set it up; `visibility` is `personal` or `family`. `given` (alembic `0082`) is the stored yes/no
"someone else set this up for its subject", written at create (`created_by` is not the subject) and read by `routine_door.change`
(change or remove: `routine.edit_given` / `routine.delete_given`) and `routine_door.add` (`routine.add_given`). It is a flag, never the creator's id, so it survives the member erase, which replaces an erased
creator's id on other members' routines with the subject's (a `created_by`-based decision would have let a child change a given
routine once the adult was erased). The routine itself, its name and its steps STAY with the subject: they are the subject's,
not the erased creator's, so their surviving words are not a forget leak (owner, 2026-12-01: "think of something like a divorce and then one of the parents accounts being deleted and loosing all the routines that they set up for the kids"). Routines whose creator was erased BEFORE `0082` ran read `given = 0`: that information was
erased on purpose and cannot be recovered. Its entry points and the conversation tier are pinned against main by 49 scenarios
(`tests/fixtures/routines_as_on_main.json`; the scenarios leave out only the one column `given`, which main did not have).

## 2. What the door does [code; `routine_door.py`, called from `routines_store.py`]

| A member | Store entry point | Kernel |
|---|---|---|
| creates a routine | `create_routine` | asked first (`routine.create`) |
| adds a template step, adds a one-off line | `add_step`, `add_one_off` | asked first (`routine.edit` on a routine its subject made, `routine.add_given` when someone else set it up for its subject; `routine_door.add`) |
| ticks, skips, snoozes, unticks a step (said or tapped) | `_apply` (behind `act_said`, `undo_said`, `act_tapped`) | **made first, told afterwards** (`routine.tick` / `skip` / `snooze` / `undo`) |
| sets up a routine for themself, a child or the house (guided) | `create_for` -> `create_routine` | asked first (`routine.create`) |
| adds a permanent step through the management routes / voice | `add_step_managed` | asked first (`routine.edit` / `routine.add_given`) |
| removes or moves a step, renames | `remove_step`, `move_step`, `rename_routine` | asked first (`routine_door.change(EDIT)`: `routine.edit` / `routine.edit_given`) |
| deletes a routine (hard delete) | `delete_routine` | asked first (`routine.delete` / `routine.delete_given`) |
| pauses or resumes a routine (a sick day, a holiday) | `pause_routine`, `resume_routine` | asked first (`routine.pause`) |

* Asked first, meaning before anything is written and AFTER every check of the store's own (who may edit, `MAX_STEPS`, a
  closed day, the write gate's erase and forgotten-words checks): a change the store itself refuses is never asked and comes
  back with the store's own refusal. A "no" is final (`RoutineRefused`: nothing is written; the card API answers 403 with a plain sentence, the
  spoken one-off says it). Kernel down, old or slow: the change proceeds, `not_checked`. The kernel then hears `done` or
  `failed`.
* Told afterwards: never asked, never delayed. The store's own rules run first and are not the kernel's: a medicine line
  needs its verified subject, a closed day is settled, a said tick acts only on the step Zoe just named, a personal line is
  its subject's alone. A change the store refused is never told. A kernel "no" only makes the record say objected.
* The management entry points (2026-11-30, [routines-usable-design.md](../architecture/routines-usable-design.md)) check
  `can_manage` first (the subject; any member for a household routine; a positively-adult member for a positively-child
  subject) and refuse a CHILD changing or removing what someone else set up for them IN THE STORE (`adults_only`), so that rule
  holds with the door off too. A step's text, a new name: the forgotten-words shield. Delete and remove are hard deletes.
* A PAUSE is `routine_days` rows closed with `close_reason='paused'` (no lines copied into a day not yet made): a closed day is
  settled, nothing on it is ticked, and `missed` is logged only for open days, so a paused day never reads as a failure. On a
  day already copied when the pause comes, every line still to do becomes `paused` (ticked lines are history and stay), so the
  voice answers "... is paused today." from the lines it already reads, with no new read on main's start path. Resume deletes
  the empty paused days from today and reopens one that held lines, its `paused` lines to do again; a step removed during the
  pause does not come back. Which days a routine runs can be changed afterwards (`set_days`; `PATCH /api/routines/{id}`
  `{"days"}`; the Routines screen's Days button): a day already copied stays as it is and in view, as history. Who: anyone RECOGNISED as a household member
  (an adult or a child; by voice, a verified voice), for ANY routine (`_pausable`, the kernel's `routine.pause` row); a guest, a named guest, an unknown role: no. Owner decision 2026-11-30:
  "I think we allowed it for anyone recognised with the future step of permissions in settings"; the follow-up is a per-person pause setting in the permissions record
  ([open-problems.md](open-problems.md), "Routines: who may pause or tick whose routine").
* Ticking for someone else goes through `_apply(..., carer=True)` (`act_tapped` from a recognised own session, `act_for` by
  voice) and `may_tick_for`: the subject's CARER (an active `carer_grants` row, alembic `0083`: a member or a recognised named
  guest Zoe recognises by voice, set by an admin, optional expiry, and still known: `_carer_still_known`) and any other
  recognised household member (adult or child) tick an ORDINARY line of anyone's routine (owner 2026-11-30, "I think we allowed
  it for anyone recognised with the future step of permissions in settings"; the named-guest carer: owner 2026-12-01). A
  carer ticks as their grant's PERMISSIONS say (below). A MEDICINE line is ticked for someone else only by a carer whose grant
  has `tick_medicine` (default off); for everyone else it stays its verified subject's, as on main. A guest, an unknown voice
  and the bare panel tick nothing for someone else. Every existing caller passes nothing, so their path is main's.
* **Carer, parent and guardian roles and their permissions (owner decisions, 2026-12-01).** "If someone is setup as a carer,
  they should be able to see all routines, imagine me being to ask zoe, has dad taken his medication or is dad up yet etc etc as
  a carer this is valuable"; then "It should just be based off permissions in settings"; then "I think it just needs to be a
  permissions section with the ability to set a carer, parent or guardian", on the desktop and on the panel. Carers are not only
  for children: an adult can care for a parent.
  * A grant is (person, role, cared-for, permissions): `carer_grants` with `role` = carer | parent | guardian and four
    permissions (alembic `0084`; `routines_store.CARER_PERMS`): `see_routines` (all of the person's routines and today's status,
    read only), `see_medicine` (medicine lines and their status too), `tick_ordinary`, `tick_medicine`.
  * Each role starts from a template (`ROLE_DEFAULTS`): a parent or guardian, all four; a carer, all but `tick_medicine`.
    An admin adjusts each pair afterwards.
  * Every check reads the grant (`carer_permissions`), never the role name: `may_tick_for`, `open_lines_for`'s `seen`, and the
    status answers (`status_for`; by voice "has dad taken his medication?", "is dad up yet?", "has Sam done his walk?",
    recognised voices only; a family word resolves only among the people the speaker has a grant for). Every candidate is first
    filtered by what the speaker may be told (`may_read_status`: `see_routines`, plus `see_medicine` for medicine), so a person
    they may not see is never chosen, listed or named; with none left the answer is "I can't check that.".
  * How parent and guardian map onto the existing rules: the household rule that any adult manages (sees, changes, ticks
    ordinary lines on) a child's routine (`can_manage`) and the `given` rule stay exactly as they are; they are the baseline for
    everyone. A role grant only ADDS to it, never takes away: for a parent or guardian of a child it adds the medicine tick and
    the status answers; for someone cared for who is an adult (a parent cared for by their grown child) it is the only thing
    that lets anyone else see or tick their private routines. Changing a routine stays the household rule's.
  * Set by an admin in ONE "Permissions" section, `js/household-permissions.js`: today in the panel's Settings (an admin signed
    in with their PIN), pick-lists and switches only, nothing typed. The DESKTOP entry the owner asked for is not built yet and
    must land before `ZOE_ROUTINES` is switched on ([open-problems.md](open-problems.md), routines switch-on prerequisites).
    Routes: `GET/POST /api/routines/carers` (`role`, `permissions`), `PATCH /api/routines/carers/{id}`, `DELETE ...`. The
    permissions work (#2739) can extend the same section to other areas.
* The erasers (`forget_user`, `erase_entity`) are automatic: not asked, not told.

**Flag off is main exactly:** each entry point reads one flag; all 36 scenarios give main's record. Door on and the kernel
allowing: the same record.

## 3. The table [code; `labs/zoe-os/zoe_os/routines_door.py`]

| Routine | Who | Create / edit / delete | Tick / skip / snooze / undo |
|---|---|---|---|
| any | its subject | allow, except a CHILD changing or removing a step of, or deleting, a routine someone else set up for them: refuse (adding a step or a one-off line, `routine.add_given`, is allowed) | recorded |
| private | an adult, for a child's routine | allow | recorded (owner decision 2026-11-30; production keeps every medicine line for its verified subject, as on main) |
| private | the subject's carer (a roster `guardians` entry), any subject | refuse (unless the row above) | recorded |
| private | any other adult or child on the roster | refuse | recorded (owner decision 2026-11-30, "anyone recognised"; production keeps a medicine line for its verified subject, as on main) |
| private | a guest on the roster (not a carer) | refuse | objected |

Owner, 2026-12-01: a NAMED GUEST Zoe recognises by voice, set up in settings as someone's carer, may tick that person's ordinary steps (medicine only if their grant has `tick_medicine`); an unknown voice still cannot. Production decides this (`routines_store.may_tick_for` with an active grant and `_carer_still_known`) before anything is
told; the kernel records it as objected until carers are written into the roster's `guardians`. Deleting someone never rewrites
routine history (owner, 2026-12-01: "it doesnt delete ticks off a routine that would be silly, its not like little timmy went back in time and didnt brush his teeth"): the ticks they made stay, and their leftover grant is inert on read.

| Routine | Who | Create / edit / delete | Tick / skip / snooze / undo |
|---|---|---|---|
| household | an adult on the roster | allow | recorded |
| household | a child on the roster | add (`routine.add_given`) and create only; edit / delete refused `adults_only` (owner rule, applied generally on the landing review of 93f4e77e: a child may ADD to a routine an adult made, but removing or changing an adult's steps is adults-only, whichever routine it is) | recorded |
| household | the shared panel | refuse | recorded (main's fridge rule; production's card route no longer sends a tap with nobody identified: owner 2026-11-30, ticking is for anyone recognised) |
| any | not on the roster | refuse | objected |

`routine.pause` (asked first): anyone on the roster but a guest, for any routine, a child's given routine included (owner
decision 2026-11-30, "I think we allowed it for anyone recognised with the future step of permissions in settings"); the shared panel and anyone not on the roster are refused.

**A child and a routine an adult set up for them.** The kernel rule is ON as shipped: the child ticks, skips and snoozes it
and does not change, remove or delete it, but MAY ADD a step or a one-off line to it (**owner decision 2026-11-30, "add only"**: the
split is the verb `routine.add_given`, allowed, against `routine.edit_given` / `routine.delete_given`, refused `adults_only`; the
add still holds after the adult who made the routine is erased, because `given` is stored). This follows the owner's acceptance words ([routines.md](routines.md), acceptance line 10:
"Riley's routine can be ticked by Riley. Only a parent (admin) can change who is told or what the how-to says"), NOT the
store's looser code, which lets the subject edit their own routine whoever made it. One line restores the looser rule
(`CHILD_MAY_CHANGE_GIVEN = True`). A second switch, ON as shipped, is the strict household rule (`HOUSEHOLD_CHANGE_STRICT`: only an adult edits or deletes a
household routine; anyone still creates one or adds to it, and production sends an add to a household routine as
`routine.add_given`). Production applies the same rule in the store, and on a child's own routine per step
(`routine_steps.by_adult`, alembic `0083`).

## 4. What crosses the socket and reaches the log [code]

The verb, the acting member's id (or `via=panel`), the routine's id, its subject's id, `household` or `private`, the erase
stamps. Never a routine's name, a step's words or a how-to. One log line: `ZOE_OS_ACT area=routines verb=... decision=...`.

## 5. The card API [code; `routers/routines.py`]

Behind `ZOE_ROUTINES=on` (404 otherwise): `GET /api/routines/today` (the caller's routines for today with their lines; a
signed-out panel sees household ones, and ticks nothing: owner 2026-11-30, ticking is for anyone recognised) and `POST /api/routines/steps/act` (`done` / `skip` / `snooze` / `undo` on one line).
A tap is a tick: it goes through `routines_store.act_tapped`, so every store rule and the door apply. A medicine line is
ticked from the card only in its subject's own signed-in session. Every day carries `paused`; `?for=<routine id>` reads one
routine the caller MANAGES (an adult's view of a child's routine), and any member's own session may tick an ordinary line of someone else's routine (a
medicine line only as its verified subject, or as a carer whose grant has `tick_medicine`).

The management routes (own signed-in session only, a PIN sign-in at the panel included; the bare panel, a device and a guest
get 403): `GET /api/routines/manage`, `POST /api/routines`, `PATCH` / `DELETE /api/routines/{id}`, `POST /api/routines/{id}/steps`,
`DELETE /api/routines/{id}/steps/{step}`, `POST /api/routines/{id}/steps/{step}/move`, `POST` / `DELETE /api/routines/{id}/pause`.
The panel's card: `POST /api/routines/card` (`routines_card.py`; the token a voice turn pushed, in `X-Panel-Card`; the panel or
the card's member's own session), which acts only on the step Zoe just named. Panel UI: the Routines screen
(`js/touch-routines-space.js`) and the routine card (`js/touch-routine-card.js`).

Who is asking: a member's own session, or the panel with nobody identified, PROVED by the request (`_at_the_panel`: the strict
`registered` test of `panel_principal.is_panel_guest`; a device token never over the Cloudflare tunnel). A device token bound
to a member is judged as the device, never as that member, and being a member's does not make it the panel. An auth outage is
nobody's evidence: authentication's fail-closed 503 is the route's answer and a degraded principal is 403; only "no valid
session" (401) reads as nobody identified. Pinned on the real path by
`test_a_device_token_bound_to_a_member_is_never_the_member_and_is_the_panel_only_where_a_device_token_is` and
`test_an_auth_outage_is_nobodys_evidence_even_at_a_registered_panel_address`.

## 6. Switch-on (owner steps)

1. This change deployed and the kernel unit restarted on it.
2. The roster current, with children stated as children.
3. `ZOE_ROUTINES=on` (and `ZOE_ROUTINE_VOICE` as wanted), then `ZOE_OS_ROUTINES=kernel`; restart zoe-data.
4. Live check with a demo adult and child: the adult creates a routine for the child (allowed); the child ticks a step
   (done, recorded) and adds a step (allowed: `routine.add_given`, the owner's add-only rule), then tries to change or remove
   one of the adult's steps (refused, "needs a grown-up"); with the kernel stopped a tick still happens at once.

## 7. Not done, not proven

* Not run live; the voice replay has not been run.
* With the door OFF the store still lets a child subject add steps to a routine an adult set up, and still hides a child's
  personal routine from the adult who created it (so the adult cannot edit it): both are main's behaviour, listed as faults.
* The routines feature programme beyond this (carer links and consent, the missed-step alert, readings, the how-to check,
  the scorecard) is not part of this change. The missed-step alert and rewards are DESIGNED only
  ([routines-usable-design.md](../architecture/routines-usable-design.md), slice E).
* Production does not yet write carers into the kernel roster's `guardians`, and named guests are not on the roster: until it
  does, the kernel records a carer's tick for an adult (and any named guest's) as objected. A kernel door for setting roles and
  their permissions belongs to the permissions work (#2739).
