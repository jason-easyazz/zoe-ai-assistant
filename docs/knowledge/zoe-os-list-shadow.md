---
type: Reference
title: Zoe OS lists door - the kernel decides list changes; the erase order and the roster that make it safe
description: ZOE_OS_LISTS=kernel (live since 2026-11-19). Where a list change happens, the socket boundary, the kernel state folder, how a forget is ordered against asks, and how the roster follows the accounts. The earlier watch-only shadow ended with the flag.
tags: [zoe-os, lists, kernel, forget, privacy, roster]
timestamp: 2026-11-30T00:00:00Z
---

# Zoe OS lists door

**The watch-only stage ended on 2026-11-19, when lists moved behind `ZOE_OS_LISTS=kernel` (live since).** The kernel now decides
list changes and records who and which turn; `list_service` still changes the data. The old side-by-side comparison
(`ZOE_OS_LIST_SHADOW`, `ZOE_OS_SHADOW_VERBS`, the `OS_SHADOW_ACT` lines and `scripts/maintenance/os_shadow_report.py`) is not
how any area is switched on. Switch-on, check and roll-back steps for every area are in
[the cutover plan](../architecture/zoe-os-cutover-plan.md); the shared mechanism (door, flag, log line) is in
[zoe-os-integration.md](zoe-os-integration.md). Labels: **[code]** read in the source, **[lab]** run against the lab kernel.

## 1. Where a list change happens [code]

Every path ends in `list_service` (the add functions and the REST create-item route), which is where the door asks:

- voice or chat fast tier, the brain's tool (`/api/system/intent-dispatch`), the guest-at-the-panel household add;
- the MCP tool `list_add_item`;
- the pendant day review applying an approved item;
- the Skybridge voice resolver (its own insert in `_add_spoken_items`);
- the UI / REST add-item route;
- an accepted suggestion (after its transaction) and the trip packing list Zoe makes itself.

A spoken "remove X from the list" deletes the item. A static test scans every module that inserts a list item, so a new writer
must call the door or be named with a reason.

## 2. The boundary [code]

`labs/AGENTS.md` forbids wiring lab code into zoe-data, so `services/zoe-data/os_shadow.py` imports nothing from `labs/`. It
speaks the kernel's socket protocol v1: a 4-byte big-endian length plus a UTF-8 JSON object; on connect the kernel sends a
nonce and the client answers with an HMAC-SHA256 proof of its credential. `tests/test_os_shadow_contract.py` runs the client
against the real kernel process and asserts the wire version and the ops match; it is skipped with a named reason when
`labs/zoe-os` is absent.

## 3. The kernel and its state [code]

- Unit `zoe-os-shadow-kernel.service` (user unit, same OS user as zoe-data; a separate process and credential boundary, not a
  separate OS user). State is `~/.zoe/os-shadow/` (mode 0700, outside the checkout): `k.sock`, `creds.json` (0600, re-issued at
  every start), `people.json` (the roster), `kernel/zoe-os.db`, `pending-forgets.json`.
- When the kernel is down, a change proceeds and logs `not_checked`; a 5 s circuit stops zoe-data reconnecting per change. The circuit opens only when the kernel is not there (the connect or handshake fails, credentials unreadable, a connection made for the call dies mid-request): a reply that misses its budget fails that one call and drops its connection, and a connection the kernel closed while idle is reopened once inside the same budget.
- Always create the state folder with `os_shadow.py --init` and restore it with `os_shadow.py --restore <backup copy>`, never by
  hand: the folder carries a settle marker, and a hand copy makes the kernel refuse to start and zoe-data treat the data as
  present (every forget then fails closed until the folder is removed or restored through the tool). `--restore` brings back only
  parked forgets and, if none exists, the roster, never the kernel's record. The off-box backup leaves `~/.zoe/os-shadow` out.

## 4. Privacy and forget [code; lab for the kernel's own forget]

The kernel record holds household words (list items, reminder notes) in its events and receipts, so it is reached by every
eraser: `MemoryService.delete_user` calls `os_shadow.forget_user` fail-closed; entity forget (`memory_forget_cascade`, step
`os_shadow`) and topic forget (`forget_topic`) call the kernel's scoped forget, and a scope the kernel cannot match falls back to
a whole-member forget. A forget the kernel cannot confirm is parked (`pending-forgets.json`, replayed before the next job, with
the flag on or off), the caller is told it failed, and that member's later changes are dropped from the kernel record until it
is confirmed. Only the kernel's documented reply (`{"count": int, "upto": int}`) counts as forgotten. `forget_reach.py` lists
the store.

## 5. A forget is ordered against asks by the kernel [code; lab]

A door has its own thread and connection, so an ask, or the report of an allowed ask, can reach the kernel after a later forget
of a member it names. A check in zoe-data cannot close that, so the order is the kernel's:

| on the wire | carries | read by |
|---|---|---|
| ask `stamps` | `{member id: [boot, count]}` for the acting member and the owner, read when the ask is made | the area's door in the kernel |
| report `stamps` | the same stamps the ask carried | the same door |
| `forget` `stamp` | `[boot, count]` for the subject, whole-member and area forgets only | `spine.forget`, kept as the member's erase mark (an area forget: their mark for that area) |
| `forget` `area` | `memory`: a row or turn forget (`os_shadow.forget_for_erase`) while a door is on and the shadow is off | `spine.forget`, `Door.records`: only that area's records of the member; a member the kernel holds anything of beyond door records (the shadow's, from any time) is forgotten WHOLE instead, and the reply adds `scope` (`area` / `person`); a reply to an area forget WITHOUT `scope` (a kernel that took `area` but did not check) is followed by the whole member, stamped |

- `boot` is when this zoe-data process started; `count` is the number of whole-member forgets of that member the kernel has
  confirmed to this process (`os_shadow.erase_stamp`). Compared as a pair, so a later process is always newer.
- The mark (`erase_stamps` in the kernel database) is one row per forgotten member, under the keyed hash the forget ledger uses.
  It names nobody and survives a kernel restart.
- An ask whose stamp for the actor or the owner is not strictly newer than that member's mark records nothing that names anyone.
  If the kernel would have allowed it the answer is `erased`, which zoe-data logs as `not_checked reason=erased` and lets the
  change proceed; a refusal by the permission table stands.
- A whole-member forget carries its stamp while any door is on, not only the lists door. Entity and topic forgets carry none.
  A row or turn forget is an AREA forget of `memory`, stamped; an older kernel answers it `bad_request` and is sent the whole
  member, stamped, instead (the safe side).
- An older kernel answers `bad_request` to a stamped forget; the client re-sends it without a stamp, and stamped asks then end
  `not_checked reason=protocol`.
- Limit: if the wall clock was ahead when an earlier zoe-data process started, a member forgotten by that process reads as
  `erased` until the clock passes that start.
- Every caller that creates something for an owner takes `stamps_now()` as its first statement and passes it as `stamps_at`; a
  scan test pins it.

Tests: `labs/zoe-os/tests/test_lists_erase_order.py`, `services/zoe-data/tests/test_lists_kernel_door.py`,
`tests/test_os_shadow_contract.py`.

## 6. The roster follows the accounts, with no restart [code; lab]

The kernel refuses (`unknown_person`) a change by, or on something owned by, anyone its roster does not name.

- **zoe-data rewrites it.** When a door is about to ask for an actor or owner the roster this process last read or wrote does not
  name, `people.json` is rewritten from the accounts in a task of its own (any door, as the reminders door record states). The
  triggering ask waits at most 60% of its own budget for it. A member the roster does not name triggers a rewrite for every
  door.
- **Rate limits.** One rewrite at a time, never sooner than 10 s after the last began; one id asks for a rewrite at most every
  10 minutes; while changes are being made the roster is also refreshed every 15 minutes. An unchanged roster is not rewritten,
  an empty one is never written, and the service never creates the state folder or the first roster.
- **Demo roles survive.** Roles stated by hand for synthetic ids (`--write-roster-from-accounts DEMO_ID=ROLE ...`) are kept in
  `demo-roles.json` beside the roster and read by every rewrite.
- **The kernel re-reads the file when it changes** (one `stat` before each ask and report; opened only when it moved). A new
  member gets the role stated; an entry that does not say otherwise is least access; a member taken off the file loses their
  grant but stays a known, forgettable person while the kernel holds a record for them.
- One log line per rewrite, codes only: `ZOE_OS_ROSTER result=written|same|no_roster|empty|failed`.
- Limits: a role change reaches the kernel within 15 minutes of activity, not at once; no guardian links are written yet.

Tests: `labs/zoe-os/tests/test_roster_sync.py`, `services/zoe-data/tests/test_os_roster_sync.py`.
