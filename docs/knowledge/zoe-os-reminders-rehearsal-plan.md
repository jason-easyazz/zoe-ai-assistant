---
type: Reference
title: Zoe OS reminders daytime rehearsal plan
description: What the reminders switch-on rehearsal runs, what proves ZOE_OS_REMINDERS=kernel on the live box, and the one-flag fall-back. Prep only; nothing here has been switched on. Follows the lists, notes and journal precedent.
tags: [zoe-os, kernel, reminders, switch-on, rehearsal, runbook]
timestamp: 2026-12-01T00:00:00Z
---

# Reminders: daytime rehearsal plan (prep only, nothing flipped)

Reminders is the next area after lists, notes and journal (owner rule: kernel first, rehearse by day before any switch-on, home
control last). The door is built and flag-dark ([zoe-os-reminders-door.md](zoe-os-reminders-door.md)). The generic steps live in
the operator runbook outside the repo (`~/.zoe/agent-tools/switch-on/RUNBOOK.md`, section A shared steps, B1 reminders); this page
is the reminders-specific plan and the gates that must be green first.

## Gates before the rehearsal starts

1. The roster-settle fix is on main and deployed: a member made just after another rewrite must not be refused
   `unknown_person` on an asked-first area (the asked-first areas now settle the roster through `os_shadow._roster_settle`).
   Reminders name TWO members per ask (the actor and the person it is for), so it is the area most exposed to a stale roster.
2. The request-scope hardening is on main and deployed. Reminders fire from scheduled jobs; each job must be its own unit of work
   (`kernel_door.job`, applied by the scheduler's executor) or its erase-stamp snapshot is taken with no scope open.
3. The pre-checks are clear (runbook A2): the voice harness lock is free, no voice landing is running, `night_busy.sh deploy`
   says clear, more than 1000 MB available, `zoe-data.service` and `zoe-os-shadow-kernel.service` active, and
   `scripts/maintenance/zoe_ground_truth.sh` read first (what runs, not what a doc says).
4. The kernel unit restarted on the landed code (runbook A3), because an older kernel answers every reminders ask
   `not_checked reason=protocol`: safe, but nothing is decided.
5. The roster is current with roles (runbook A4). Children must be stated as children or the kernel treats them as guests, which
   changes the household-reminder rows.

## What the rehearsal runs (touches nothing live)

`cd ~/.zoe/agent-tools/switch-on && ZOE_DEMO_TREE=<checkout of landed main> ./run_all.sh reminders`, which goes through the one
test lane and drives a REAL kernel process on a scratch state folder, with invented ids and a fake accounts store.
`demo_reminders.py` checks, with the real kernel's answers: allowed changes (create, edit, snooze, done, delete) are made and
reported `done` with ids only; each refusal row of the permission table (private to another member, household for a child, guest
or the bare panel, a member the roster does not name) leaves the row unchanged and no scheduled job touched; the kernel down or
slow lets every change proceed `not_checked`; a forget ordered against an ask. Last full run 21/21 PASS; it must be re-run on the
landed tree, exit 0 and `reminders: PASS`. Its negative control (`DEMO_CONTROL=child_as_adult`) must still make it FAIL. A FAIL
on landed code is a stop.

## What proves it on the live box (after the flag line and one zoe-data restart)

Read-only, after ONE harmless real action by the owner or coordinator ("remind me to water the plants at 6 pm", then delete it):

* `grep 'ZOE_OS_ACT area=reminders' ~/.zoe-logs/zoe-data.app.log | tail`: `verb=reminder.create decision=allow reason=-` then
  `verb=reminder.delete decision=allow`, `ask_ms` in the low tens at most.
* The kernel's last records (read-only open of its database): `reminder.create` and `reminder.delete`, each `allowed` then `done`.
* The environment holds the flag (a count of one, never the values).
* A fired reminder (a due one, or a one-minute test) still reaches the panel, and the count of `ZOE_OS_SCOPE missing=` lines in the
  log stays zero.
* Regressions, each a reason to fall back: `refuse reason=unknown_person` or `not_owner` on a REAL member (stale roster);
  `not_checked reason=protocol` (kernel older than the code); a run of `not_checked reason=timeout` or `unavailable`; a reminder
  that no longer fires.

Watch real household use for the same sitting that notes and journal had before the next area. One area per sitting.

## The one-flag fall-back

`ZOE_OS_REMINDERS=kernel` is the only line added to `~/.config/zoe/switch-on.env`. Fall back by deleting that line and
restarting zoe-data (only while the voice harness lock is free). Nothing else to undo: reminder rows never leave Postgres and
the kernel unit stays running for the areas already on it.

## Household choices still open (built defaults in brackets)

1. With the flag on only the person a household reminder is for, or an adult, may change or delete it; a child, a guest and the
   bare panel are told it needs an adult. [yes, the new rule]
2. The kernel would allow more than zoe-data does (done and snooze for anyone on a household reminder; an adult on a child's
   private one). [zoe-data stays narrower]

## Not proven by this page

Nothing here has run live. The plan is read from the door doc and the operator runbook; the rehearsal result above is the
2026-11-28 run, to be repeated on the landed tree.
