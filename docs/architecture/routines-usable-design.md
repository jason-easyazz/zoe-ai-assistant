---
type: Plan
title: Routines a household can use - design (slices A to E)
description: How an adult makes and changes a routine by voice and on the panel, the child's one-step card, skip and pause, an adult ticking for a child, and where the missed-step alert and rewards would attach. Flag-dark behind ZOE_ROUTINES; every write through routine_door.
tags: [routines, zoe-os, panel, voice, children, flag-dark]
timestamp: 2026-11-30T00:00:00Z
---

# Routines a household can use

**Status 2026-11-30: slices A to D built on a local branch, flag-dark, not run live; E designed only.** The voice replay has
not been run (`routines_tier.py` and the new `routines_dialogue.py` / `routines_card.py` are zoe-data, so they are replay-gated).

Today a routine can be ticked and given a one-off line, but nothing outside tests creates one. This note covers what makes routines
usable. Everything sits behind `ZOE_ROUTINES` (off by default: with it off, no new route matches and the tier does nothing new).
Every write goes through `routines_store.py`, the one writer, and asks the kernel through `routine_door` exactly as today's
writes do. **No new flag and no schema change.** A pause is stored as closed day rows, which the tables already hold.

## Who is who

| Word | How the code knows it |
|---|---|
| adult | `manner_block.is_adult` (an adult account role, no kid / minor mode; a failed lookup = not an adult). The one answer home control and the intercom already use. |
| child | positively a child: a kid / minor member mode, or a child account role (`manner_block.CHILD_ROLES`). Unknown = not a child. |
| recognised | a member's own signed-in session (a PIN on the panel or a phone/laptop session), or a verified voice. |
| guest / unknown voice / bare panel | none of the above. |

New store entry points take the actor's role from this lookup; the kernel takes it from its roster. They agree by design and the
tests pin both tables.

## A. An adult creates and changes a routine

**Voice (closed shapes, one question at a time, nothing saved before "yes"):**

| Say | Zoe asks or does |
|---|---|
| "make a new routine", "set up a routine for <member>" | Who is it for? (household members by name, "me", or "the house") |
| (a name) | Which part of the day: waking, breakfast, leaving, lunch, dinner or bedtime? |
| (a moment) | Which days: every day, school days or weekends? |
| (days) | What's the first step? |
| (the step's words, kept exactly) | Is that a tick, something to take, or a medicine? |
| (a kind) | Next step, or say "that's all". |
| "that's all" | Reads it all back: "A morning routine for Sam, school days: shoes, bag. Shall I save it?" |
| "yes" / "no" | Saves through `create_routine`, or "OK, I haven't saved it." |
| "add <x> to <member's / my> <name> routine every day" | "Add <x> to the morning routine every day?" then yes = `add_step` |
| "take <x> off <...> <name> routine" | the one step whose words match; confirm; `remove_step` |
| "move <x> to the start / end of <whose> <name> routine" | `move_step`, read back |
| "rename <...> <name> routine to <new>" | confirm; `rename_routine` |
| "delete <...> <name> routine" | confirm; `delete_routine` |

The dialogue is held per session for two minutes, by ids only, and any other turn ends it. "Cancel" / "stop" ends it with nothing
saved. The small brain is not involved: every answer is one of the closed choices, and only a step's own words are free.

**Panel:** a Routines screen in the estate (`js/touch-routines-space.js`), behind a PIN sign-in (an adult's own session). Chips
pick who, moment and days and Create makes the routine with no steps; a step is then added with "Say it" (the estate's listen path
with the exact words to say; the voice dialogue confirms before saving; no keyboard); each step has up / down / remove; rename is
"Say it"; remove and delete ask first; Pause today / Back on. The launcher tile is hidden until the server answers (flag off =
the launcher as before). The same routes as below.

**Store and kernel:**

| Action | Store entry point | Kernel verb |
|---|---|---|
| create | `create_routine` (exists) | `routine.create` |
| add a permanent step | `add_step` (exists) | `routine.edit`, or `routine.add_given` on a given routine |
| remove a step, reorder, rename | `remove_step`, `move_step`, `rename_routine` (new) | `routine.edit` / `routine.edit_given` (`routine_door.change`) |
| delete | `delete_routine` (new) | `routine.delete` / `routine.delete_given` |

**Card API (new routes, own session only):** `GET /api/routines/manage`, `POST /api/routines`, `PATCH /api/routines/{id}`,
`DELETE /api/routines/{id}`, `POST /api/routines/{id}/steps`, `DELETE /api/routines/{id}/steps/{step}`,
`POST /api/routines/{id}/steps/{step}/move`.

**Who may (store and kernel agree):**

| | adult | child | guest / unknown / bare panel |
|---|---|---|---|
| create for self | yes | yes (owner 2026-11-30; theirs, not given, so they may change it) | no |
| create for a child | yes | no | no |
| create for another adult | no | no | no |
| create a household routine | yes | no | no |
| change own routine | yes | yes, unless an adult set it up (then add only); never a step an adult added to it (`routine_steps.by_adult`), and not delete it while it holds one | no |
| change a household routine | yes | add only | no |
| change a child's routine | yes | - | no |
| delete | as "change", never a child on a given routine | | no |

A child may add to a routine an adult made, but removing or changing an adult's steps is adults-only, whichever routine it is
(owner rule, applied generally on the landing review of 93f4e77e). The existing entry points keep main's looser behaviour byte for byte (`test_routines_same_as_main.py`); the new ones apply the
table above in the store too, so they are safe with the door off.

**Said back:** every change is read back before it is saved and confirmed after ("Saved. Sam's morning routine has 2 steps.").
A refusal is a plain sentence ("That one needs a grown-up, so I've left it as it is.").

**Stored and erased:** routine rows and step rows as today. A rename and every new step pass the forgotten-words shield. Delete and
remove are HARD deletes (the text goes at once, not a `deleted=1` mark). The member erase and the entity erase already reach every
row these write.

## B. The child's card on the panel

When the tier NAMES a step on a voice turn at a panel (a walk: "start my morning routine", "what's next?", after "done"), it also
pushes one `voice_card` of kind `routine` to THAT panel's own channel: the routine's name, ONE current step in large type, a large
**Done** and a **Not now**, and nothing about scores or streaks. When nothing is left the card says **All done** and fades.
The card appears only because Zoe is speaking about the routine (owner decision 3): no timer raises it.

A tap is exactly a spoken "done" / "later": the card token holds (panel, member, session, the named day line) and the route
calls the same walk entry point (`act_said`), so it can only act on the step Zoe just named, within the same two minutes, and every
store and kernel rule applies. A card is pushed only after a turn whose speaker Zoe recognised; an unverified voice gets the spoken answer and no card. The answer carries the next step, which the card
then shows, and that step is named for the walk exactly as the spoken reply names it. Drawn by a new `js/touch-routine-card.js`
inside the card `touch-voice-session.js` already owns (removed when the session closes; text only, nothing stored).

## C. Skip today and pause

* **Skip a step today:** "skip it" / "not today" in a walk, or the card's Not now then skip - the existing `skip` action.
* **Pause a routine:** "pause <member's / my> <name> routine for today / until <weekday> / for the holidays (up to 31 days)",
  "<name>'s off sick today", and on the panel a Pause chip (Today / Until … day chips). "Start <...> routine again" resumes.
* **Who:** anyone RECOGNISED as a household member (an adult or a child: an own signed-in session or a verified voice), for
  ANY routine (owner decision 2026-11-30, "I think we allowed it for anyone recognised with the future step of permissions in settings"; `_pausable`); a guest, a named guest, an unknown voice or the bare panel
  cannot. Wide by the owner's choice; FOLLOW-UP: a per-person pause setting
  in the permissions record (#2739) so an admin can narrow it (own routines only, own and their children's, any). New kernel verb `routine.pause` (asked first), allowed for anyone on the roster.
* **Stored:** each paused day is a `routine_days` row closed with `close_reason='paused'` and no lines copied. A closed day is
  settled, so nothing on it is ticked and nothing on it is ever counted `missed` (`missed` is logged only for open days). Resume
  deletes the empty paused rows and reopens a paused day that already held lines. Erased with the routine and the member.
* **Shown:** the card and the voice say "Paused today" / "That's paused until Monday"; never "missed" or a count.

## D. Ticking for someone else: carers, and anyone recognised

Owner decisions 2026-11-30: "a parent or carer can tick for the person they care for, and this would just be setup in settings";
a named guest may be a carer when Zoe knows and recognises them and an admin has given them that authority. And, confirmed by
the owner the same day: "I think we allowed it for anyone recognised with the future step of permissions in settings": any recognised household member ticks an ordinary line of anyone's routine. Medicine lines
are NOT covered by that answer: the owner confirmed on 2026-11-30 (relayed by the landing review of a9c99b31) that medicine is
UNDECIDED, so it stays exactly as on main (only its subject, verified), for a carer too: an open question for the owner. The
bare panel with nobody identified sees the household's routines and ticks nothing.

* **The carer link** is a grant: `carer_grants` (alembic `0083`, written only by `routines_store`): the person cared for, the
  carer (a member's id, or `person:<people id>` for a NAMED GUEST, the identity `named_guests` already matches by voice: no second
  identity scheme), who granted it (an admin), and an optional `expires_at`. Not limited to children: an adult may care for
  another adult. Only a signed-in admin sets or removes one (`/api/routines/carers`; the store checks `auth.is_admin_role`).
* **Who may tick another person's line** (`routines_store.may_tick_for`, checked only when the caller is RECOGNISED: an own
  signed-in session, a verified voice, or a voice-matched named guest):

  | | ordinary line | medicine line |
  |---|---|---|
  | the subject | yes | yes, verified |
  | their carer (an active grant) | yes | no (open question; as on main) |
  | any other recognised household member (adult or child) | yes | no (open question; as on main) |
  | a guest, an unknown voice, the bare panel with nobody identified | no | no |

* **How:** a tap from an own session (`/api/routines/today?for=<routine>` for a child's routine the adult manages; a carer's tap
  by line id), or by voice: "tick <step> for <name>", "<name> has done <step>", "they've done <step>". A medicine word ("their tablets", "it")
  never ticks some other line. A pronoun names the one
  person the speaker cares for; caring for several, Zoe asks "Who for: ...?"; several matching lines, "Which one: ...?", and
  nothing is ticked. The line's `actor_user_id` is the carer and the routine's subject is the person cared for.
* **The kernel:** its routines table records a tick by the subject's `guardians` (the roster's existing relation, reused) for any
  subject. Production does not yet write carers into the roster; until it does, a carer's tick for an ADULT is recorded there as
  objected (told verbs never block). A named guest is not on the roster yet either.
* **Forget:** deleting a person never rewrites routine history (owner, 2026-12-01: "it doesnt delete ticks off a routine that would be silly, its not like little timmy went back in time and didnt brush his teeth"). The member erase is main's `forget_user`,
  unchanged; the named-guest erase is main's, unchanged; neither writes `carer_grants` nor the ticks they made. A deleted
  carer's leftover grant is INERT ON READ: `is_carer` / `cared_for_by` honour only a carer still known (`_carer_still_known`: a
  member still on the roster, a named guest whose person is still kept).
* **A named guest as a carer:** Owner, 2026-12-01: a NAMED GUEST Zoe recognises by voice, set up in settings as someone's carer, may tick that person's ordinary steps (never medicine); an unknown voice still cannot.
* **A routine someone set up for another person SURVIVES the setter's erase**, with its name and its steps: it is the subject's.
  Only the creator id is swapped for the subject's (main's `forget_user`); `given` stays (owner, 2026-12-01: "think of something like a divorce and then one of the parents accounts being deleted and loosing all the routines that they set up for the kids"). This is
  deliberate, not a forget leak.
* **Depends on the permissions work (#2739):** the settings screen for carers and the kernel door for setting one belong there;
  this branch has the data, the rule and a minimal admin route. **Deferred:** the spoken, time-limited hand-over ("the sitter is
  in charge for the next few hours"): `expires_at` is already honoured, so it needs a phrase and a default length, not a redesign.
* A tap on the CHILD's panel card acts as the child (it is the child's walk), whoever taps it.

## E. Designed, not built

* **Missed-step alert (owner decision 2):** a per-adult notification setting "Tell me when <child>'s routine has a missed step",
  default off, on the existing notifications settings. It would read the `missed` event already logged in `_settle_before`,
  send ONE notice per routine per day, late (after the window closes), with no step words on a lock screen ("Sam's morning routine
  wasn't finished"). Never for a paused or skipped day. Stored as a notification preference row; erased with the adult.
* **Rewards (owner decision 4):** none now, no streaks. A later reward would attach to the day copy being `all_done`, granted by a
  parent, never loss-based, never shown as a count of misses.

## Tests

Each slice has store tests (rules and their negative controls), route tests on the real app, tier tests (the closed dialogue,
nothing saved before "yes", any other turn ends it), kernel table tests for the changed rows, forget tests (rename / step text
shielded; pause rows erased) and a node harness for the card. The 49 main scenarios must still give main's record.

## True when done (owner words)

1. "I can tell Zoe to set up a morning routine for my kid, and she asks me who, when, which days and each step, reads it back,
   and saves it only when I say yes."
2. "I can do the same on the panel with taps and my voice, no keyboard."
3. "I can add, remove, move a step, rename or delete a routine, and Zoe checks with me first."
4. "My child can add a step to the routine I made, but can't take mine away or change them."
5. "When my kid says 'start my morning routine' the panel shows one big step with Done and Not now, and 'All done' at the end. No
   stars, no streaks."
6. "Anyone Zoe recognises at home can pause a routine for a sick day or a holiday, and a paused day never shows as missed."
7. "Anyone Zoe recognises at home can tick someone's ordinary step for them; a visitor or a voice she doesn't know can't. Whoever is set as someone's carer, a guest I trust included, can
   tick their ordinary steps too, and Zoe asks who I mean if it's not clear." Medicine is undecided: until the owner decides, only
   the person themself (recognised) ticks a medicine step, as before.
8. "When someone's data is deleted, nothing of their routines is left."

## Owner answers (2026-11-30)

1. A child may create a routine for themself: yes (built).
2. A parent or carer ticks for the person they care for, set in settings: built as carer grants (slice D), for ordinary steps.
   Medicine: undecided (owner, confirmed 2026-11-30 to the landing review); stays as on main.
3. A named guest may be a carer when Zoe recognises them and an admin allowed it: built (`person:<people id>` grants).
