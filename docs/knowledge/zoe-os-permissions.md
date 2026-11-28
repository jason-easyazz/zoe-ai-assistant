---
type: Reference
title: Zoe OS permissions - the record an admin of the house sets, kept and enforced by the kernel
description: Lab only (2026-11-28), nothing in production reads or writes it yet. The kernel-owned permission record - cells per area, allow or refuse, templates and per-profile differences, one "anyone at the panel" entry - its seven invariants, the wire ops, what a missing or damaged record means, and the slices not built yet.
tags: [zoe-os, kernel, permissions, admin, children, guests, lab-only]
timestamp: 2026-11-28T00:00:00Z
---

# Zoe OS permissions

**Status 2026-11-28: slice 1 built in the lab kernel (`labs/zoe-os/zoe_os/policy.py`, `policy_store.py`). Nothing in
zoe-data reads it, writes it or names an admin, so every door answers exactly as before.** The binding rules are in
[labs/zoe-os/AGENTS.md](../../labs/zoe-os/AGENTS.md); this page is the map.

The owner's direction: an admin sets what each person and guests may do, "not a one size fits all", from the panel's
settings, a phone, or an admin's verified voice.

## 1. The model [code]

- A **cell** is `<area>.<class>`: one class of household action, taken from that area's door verbs. 43 cells; 34 can be
  set, 9 are fixed and only shown (stopping and silencing, forgetting, a person's own journal and notes).
- A **value** is `allow` or `refuse`. "Ask an adult first" is a reserved word, refused `not_yet`.
- An **entry** is one roster member (adult, child or named guest), or the one "anyone at the panel" entry: an
  unrecognised voice, a touch on the bare panel and a guest principal are the same thing to the kernel.
- A **template** per role (adult, child, guest). A profile stores only where it differs from its template.
- The lookup is profile, then template, then the built default. No conditions, no time windows, no expressions.
- Nobody identified never has more than a guest is refused: a refusal in the guest template also applies at the panel.
- A named guest's grant has a life: 14 days unless a time or the explicit word `never` is stated. After it, the guest is
  treated as "anyone at the panel".
- A refusal carries a closed code naming what decided it (`off_for_profile`, `off_for_role`, `never_allowed`,
  `settings_damaged`, `guest_expired`; a built default keeps today's `adults_only`). zoe-data still maps an unknown
  code to "other" and needs the table before any cell is set in production.
- A cell speaks only for the household's things. A person's own things, and another person's private things, are
  ownership rules in each door and are never cells.

Cells per area: lists (create, items, manage, share), reminders (change; answer fixed), alarms and timers (set; silence
fixed), calendar (add, change), notes (tidy; write fixed), journal (write fixed), people (add, change), music (play,
library; quiet fixed), memory (remember, correct; forget fixed), lookups (weather, web), messages (panel, members,
outside), routines (create, change, change_given; tick fixed), home (lights, media, switches, climate, scenes, other,
close, covers, locks, setup; off fixed).

Read by a door today: `reminders.change`, `routines.change`, `routines.change_given`. Every other cell is declared with
the built default its door already answers, and waits for its slice.

## 2. The invariants [code]

Refused when a change is made, and applied again when a stored row is read:

1. Nobody identified is never granted what opens the house, sets devices up or sends off the panels. A child's or
   guest's grant of a lock or cover counts only when Zoe has identified them as strongly as an adult must be.
2. Forgetting is no cell's to block. Forgetting a person deletes their cells from every stored version.
3. Stopping and silencing are never refused.
4. Only an admin changes the record: an adult on the roster whom the roster file names an admin, through a trusted
   surface (never a skill, never the brain). The last admin is kept when the file names none.
5. Another person's private things are not grantable.
6. The kernel's own rules are not settings.
7. Not on the roster is nobody: never a key of the record.

## 3. Storage and the wire [code]

- One append-only table in the kernel's own database; each change is a new version (64 kept). No row is the built
  defaults. A row that cannot be read is the strictest policy (every settable cell refused) until an admin restores the
  newest version that reads.
- `policy_get` (one entry's cells, with the version), `policy_set` (a list of changes; `mode: "preview"` answers the
  impact lines and writes nothing; `expect` refuses a confirm against a record that moved), `policy_restore` (an undo,
  or the last good version), `policy_history`. Served to the daemon's `settings` credential only.
- `people.json` gains a top-level `admins` list beside `people`. An older kernel ignores it; a file without it names no
  admin.
- A change also answers `narrowed`: the cells taken from an entry, so the caller can withdraw that person's pending
  work. The history keeps which cells moved for whom and says when it may be incomplete.
- An impact line reads "This lets {who} unlock doors."; the caller fills in the name. Grants that open the house, send
  outside or decide other people's access, and any refusal on an adult, are flagged risky.

## 4. Not built yet

Per-device and per-room home cells and the home area reading its cells; the other areas reading theirs; zoe-data's client,
route, flag and writing `admins`; the settings screens; history and explain views; refusal lines; retiring the old
capability matrix; guardians and child accounts; "ask an adult first"; time windows; the same identity check on every side door (a panel tap, a push action); a second
speaker joining a turn acting with their own cells; routines and queued work run as the original requester with the
cells in force when they run; a rule file of past permission mistakes, one check per fixed bug. The order of work is the
roadmap's, not this page's.
