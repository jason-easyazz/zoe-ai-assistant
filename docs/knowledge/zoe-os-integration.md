---
type: Plan
title: Zoe OS integration - how zoe-data hands each area to the kernel, and what a production kernel still needs
description: The kernel process beside zoe-data, the one-door-one-flag pattern every area follows, which areas are live, and the production items (unit, database, backup, retention, erase reach, consent) with their decided or open state.
tags: [zoe-os, kernel, integration, flag, forget, rollout]
timestamp: 2026-11-30T00:00:00Z
---

# Zoe OS integration: zoe-data and the kernel

**Status 2026-11-30 (as written then; superseded):** lists, notes and journal were decided by the kernel; reminders, alarms and timers,
calendar, people, music and home control were merged with their flags off; memory, lookups, messages and routines were not merged.
As of 2026-12-08 the code has door files in `services/zoe-data/` (`kernel_door.py`, `action_doors.py`, `lookup_door.py`, `memory_door.py`, `message_door.py`, `routine_door.py`, plus the shadow in `os_shadow.py`) and `ZOE_OS_*` switches for lists, notes, journal, reminders, alarms, calendar, people, music, home, memory, lookups, messages and routines, every one defaulting to `off` in `flag_registry.py`; the lab kernel is `labs/zoe-os/` and the unit is `scripts/setup/systemd/zoe-os-shadow-kernel.service`. What is switched on live is not recorded here; see [the cutover plan](../architecture/zoe-os-cutover-plan.md).
 The area table, the order and the switch-on, check and roll-back steps are in
[the cutover plan](../architecture/zoe-os-cutover-plan.md); what the kernel is is in `docs/architecture/zoe-os.md`.

## The pattern every area follows

- **One door per area in zoe-data.** Before a change, the door asks the kernel over its Unix socket; the kernel answers and
  records who and which turn. zoe-data changes its own store and reports the outcome; the data never moves.
- **One fall-back flag per area**, `ZOE_OS_<AREA>=kernel`, default off, in `~/.config/zoe/switch-on.env`. Deleting the line and
  restarting zoe-data returns the area to its old rules.
- **A refusal is final; an unreachable kernel does not block.** If the kernel cannot be reached in time the change proceeds and
  is logged `not_checked`. Devices where a wrong yes does harm are decided separately per area.
- **Every change logs one line** in `~/.zoe-logs/zoe-data.app.log`:
  `ZOE_OS_ACT area=<area> verb=<verb> decision=<allow|refuse|recorded|not_checked> reason=<r> ask_ms=<n>`.
- **The kernel runs as the user unit `zoe-os-shadow-kernel.service`**, state under `~/.zoe/os-shadow/` (the "shadow" name is
  historical; a rename is owed). Its database is its own SQLite file (0600, outside any checkout); its roster
  (`people.json`) is rewritten by zoe-data from the accounts when a door meets a member it does not name.
- There is no side-by-side comparison stage any more: the lists watch-only run ended 2026-11-19
  ([zoe-os-list-shadow.md](zoe-os-list-shadow.md)). `ZOE_OS_LIST_SHADOW` and `ZOE_OS_SHADOW_VERBS` remain in the code as the
  old watch-only switches; nothing new is built on them.

## Production items

| item | state |
|---|---|
| Service unit | The kernel is a user unit beside zoe-data (decided: its own process, so a kernel fault does not take Zoe down). Memory protection for the unit is not verified here. |
| Database location | Its own file under `~/.zoe/os-shadow/kernel/`; only the kernel process opens it. Moving it to a permanent data root is owed with the unit rename. |
| Backup | Decided: in the nightly backup (it holds words such as reminder notes). Whether the backup job names it is not verified here. |
| Erase reach | Member delete calls `os_shadow.forget_user`, fail-closed; entity and topic forget reach the kernel record; `forget_reach.py` lists the store. A whole-member forget carries its stamp while any door is on (see [zoe-os-reminders-door.md](zoe-os-reminders-door.md)). |
| Retention | Decided: the night window runs the sweep after a daytime rehearsal. Not verified here that it is scheduled. |
| Roster | zoe-data pushes members to the kernel; the kernel never reads the member table. A child with no stated role counts as a guest. |
| Consent model | A guardian grants on a child's behalf; until that is built the kernel falls back to today's rule for children. |
| Health | Nothing restarts the kernel on failure; an unavailable kernel shows as `not_checked` lines in the log. Ground truth does not yet name it. |
| Credentials | `creds.json` (0600) is re-issued at every kernel start; zoe-data re-reads it on reconnect. |

## Per-area records

Each door has its own record: [lists](zoe-os-list-shadow.md), [reminders](zoe-os-reminders-door.md),
[alarms](zoe-os-alarms-door.md), [calendar](zoe-os-calendar-door.md), [notes and journal](zoe-os-notes-journal-door.md),
[people](zoe-os-people-door.md), [music and home](zoe-os-music-home-door.md), [memory](zoe-os-memory-door.md).
