---
type: Reference
title: Zoe OS memory door - a member's change to a memory row asks the kernel inside the one writer
description: ZOE_OS_MEMORY=kernel (default off). Where memory lives and its one writer, who is acting at every call (memory_actor), what is asked first (remember, correct, approve), what is made first and told afterwards (every forget), what is never asked (automatic writers), the table and its one strict switch, exactly what crosses the socket (never memory text), the readers the forget shield covers (none moved), and the switch-on steps.
tags: [zoe-os, kernel, memory, door, forget, authority, flag-dark]
timestamp: 2026-11-20T00:00:00Z
---

# Zoe OS memory door

**Status 2026-11-20: built, flag-dark (`ZOE_OS_MEMORY` unset = `off`). Nothing on this page is live.** The kernel decides and
records; the memory stays where it is. The kernel never holds a memory: no text, name, excerpt, tag or reason reaches it.

## 1. Where memory lives, and its one writer [code]

The memory rows are one palace (Chroma) collection plus an audit collection, behind `memory_service.MemoryService`. A row
carries its owner (`user_id`), `visibility` (`personal`, or `family` = the whole house sees it), status, authority and
provenance. `MemoryService` is the only writer: `tests/test_memory_one_writer.py` scans every module for a write call on
the collection and allows exactly FOUR bypass writes on main by module, function and count (`memory_digest._upsert_rows`: 1;
`memory_digest._update_existing`: 2; `zoe_agent.migrate_mempalace_legacy_records`: 1; all automatic). A fifth fails.

Thirteen methods change rows. `tests/memory_writers.py` lists every call of them: 46 by a member, 48 automatic, the rest
helpers that hand on what they were told.

## 2. Who is acting [code; `memory_actor.py`]

Every one of the thirteen takes `acting=` with NO default: `memory_actor.member(user_id)` (a household member asked: spoken,
typed, tapped, or a tool the brain called for them; built as the first statement of the entry point, before anything is
awaited) or `memory_actor.AUTOMATIC` (nobody asked for THIS write: a per-turn extractor, a night pass, a mirror of a note /
journal / contact change that area's own door already decided, an eraser finishing an earlier forget, a seeder, an operator
script). `acting` is who asked, not whose row it is: a curator or an admin acting on a member's row is the curator or admin.

**One snapshot per request: built once at the entry point, passed down; a helper never builds its own.** The acting member and
its erase stamps (and, for the other areas' doors, `stamps_at`) are taken as the FIRST statement of the entry point and carried
unchanged to every ask and report of that request: a forget confirmed while a helper looks something up must not give the
helper's ask a newer stamp, or the kernel records a change for a member it has just forgotten. A function reached from an entry
point therefore takes `acting=` / `stamps_at=` (required, or optional and built only `if ... is None` for the callers that are
themselves entry points). `tests/test_memory_one_writer.py::test_a_function_that_takes_its_own_snapshot_is_never_reached_from_one_that_already_holds_the_requests`
builds the cross-module call graph (`tests/actor_reach.py`) and fails on any such pair that is not in its short allowlist;
`test_a_forget_confirmed_during_a_corrections_lookups_leaves_the_real_kernel_nothing_of_the_member` (`test_os_shadow_contract.py`,
the real daemon) and its stand-in twin in `test_memory_kernel_door.py` pin the behaviour.

**"First" means before ANY await, a barrier, a lock or a lookup included.** A snapshot taken after the entry point awaited
(the speculative-turn barrier in `skybridge_service.resolve_skybridge_request`, a connection, an opt-out read, a member lock) is
as late as one a helper takes: the entry point takes it, then waits. A function that takes a snapshot is therefore also never
reached from a caller that awaited before calling it without handing one down.
`tests/test_memory_one_writer.py::test_a_snapshot_is_never_taken_after_the_request_waited` reads both off the same call graph
(`late_snapshot_faults`: an `await` / `async with` / `async for` before the snapshot, in the taker or in a caller on the way to
it) and fails on any pair outside its written-reason allowlist; `LATE_MEMBER_KNOWN` is empty.

**The request scope: the class ended at the root (round 9).** Threading `acting` / `stamps_at` through every call site did not
scale (47 waiting callers were left, the voice route among them), so the snapshot is now taken ONCE per request, as it begins,
and held in a context variable (`kernel_door.request_scope`):

* **HTTP.** `middleware/request_scope.py` (a plain ASGI middleware, not `BaseHTTPMiddleware`, which would run the endpoint in
  another task) is the OUTERMOST middleware (added last in `main.py`: request scope, relay gate, CORS, structured logging, then
  the route). It opens the scope before any other code, auth included. Cost: one small dictionary copy per request while ANY
  door is on; with every door off it reads the flags and goes straight through: nothing copied, nothing set.
* **What reads it.** `kernel_door.stamps_now(*areas)` gives back the scope's snapshot when the named areas are on (still None
  when they are off: callers read None as "door off"); so `memory_actor.member`, `note_actor` and every area's `stamps_now` do,
  and the doors' own fallbacks for a caller that handed none (`kernel_door.held_or_now`).
* **Precedence.** An `acting` / `stamps_at` handed in explicitly always wins; the threading already done is the explicit form.
  Nested scopes keep the outer one's snapshot.
* **Websockets.** Per inbound MESSAGE, never per connection (a panel socket lives for hours). The eight sockets in `main.py`
  (`/ws/push`, `/api/{calendar,lists,people,reminders,notes,journal}/ws/{user_id}`, `/api/lists/ws`) only answer `ping` and
  `catchup:` and never act on what they are sent, so none opens one; a socket that starts acting on messages opens
  `with kernel_door.request_scope():` around each message (the scan below fails it otherwise).
* **Spawned tasks.** A task copies the context, so it inherits the request's snapshot: right for that request's own post-turn
  work (`SPAWN_INHERITS` in the scan, each with why). Work that outlives the request takes its own: `@kernel_door.fresh` per unit
  (a LiveKit turn `_run_pipeline` / `_run_text_pipeline`, the proactive `_commitments_step`) under a `@kernel_door.detached`
  long-lived loop (`_agent_loop`, `_slow_loop`).
* **Non-request entries.** Each unit of work opens its own: an MCP stdio tool call (`with kernel_door.fresh_scope()`), the
  day-review writers (`omi_review_apply.write_*`), `omi_repass.confirm_who`, `calendar_ical.store_parsed`,
  `named_guest_backfill.run` (`@kernel_door.scoped`), `home_level.set_level` (a scope around its snapshot).
* **Unscoped = loud in tests.** Outside any scope production falls back to a fresh snapshot, counted in `kernel_door.UNSCOPED`
  and logged once per function as `ZOE_OS_SCOPE missing=<function>`. The test suite (`tests/conftest.py` sets
  `kernel_door.STRICT_SCOPE`) makes it raise `UnscopedSnapshot` unless a test's own code is on the stack (the test is itself
  the entry point). Statically, `test_memory_one_writer.py::test_every_snapshot_is_taken_inside_a_request_scope`
  (`unscoped_paths`) walks back from every snapshot taker and fails any path that ends at an entry opening no scope, a socket,
  a `detached` loop, or a spawn neither `fresh` nor listed; the late-snapshot rule above now counts a pair only when its waiting
  caller can run outside a scope, so `AWAITED_BEFORE_HANDING_OWED` is empty. Behaviour: `tests/test_request_scope.py` and
  `test_memory_kernel_door.py::test_a_voice_turn_asks_with_the_stamp_from_when_its_request_began` (the real voice route).

**The panel.** A voice-verified panel session is one per panel, in process memory, holding the member's id
(`voice_session.py`). While it is open the turn's user IS that member, so they ask as themself. With it closed, or a voice
that is not verified, the turn's user is `guest`: the door asks as the panel (nobody identified), the kernel refuses, and the
store drops a guest's fact exactly as it always did.

## 3. What the door does [code; `memory_door.py`, inside `MemoryService`]

| A member's | Method | Kernel |
|---|---|---|
| remember | `ingest` | asked first (`memory.remember`) |
| correct | `review(edit)`, `supersede_by`, `flag_challenged`, `set_curated_standing` | asked first (`memory.correct`) |
| approve a held row | `review(approve)` | asked first (`memory.approve`) |
| forget | `review(reject / archive)`, `erase_rows`, `delete_user` | **made first, told afterwards** (`memory.forget`) |

* Asked first: a "no" is final (nothing is written; `MemoryRefused`: the screen gets 403 and a plain sentence, the spoken
  remember says it, the brain's memory tools return it). Kernel down, old or slow: the change proceeds, logged `not_checked`.
  The kernel then hears how it ended (`done`, or `failed` when the store dropped or refused the write).
* Forget: never asked, never delayed, and the door puts nothing in front of an erase. A kernel "no" only makes the record
  say `objected`; the erase has happened and stands (someone off the roster forgetting, say). A forget that did not happen (it
  failed, or removed no row: an empty request, or ids none of which are the member's) is not told. **The existing fail-closed forget step is untouched** (`os_shadow.forget_user` / `forget_for_erase` / the
  parked plan: main's own, and it alone decides what a kernel that is down means for an erase).
* zoe-data still decides what it decided before: a child's own forget is refused there as today; a guardian's forget is an
  admin's, for one row; a curator needs the member's opt-in. The kernel records those, it does not decide them.
* **Automatic writers are neither asked nor recorded.** The owner's rule is unchanged and pinned
  (`tests/test_memory_same_as_main.py`): user-stated > confirmed > inferred; an inference never supersedes.

**Flag off is main exactly:** one flag read; 171 scenarios give the record captured from main (every write with its full
metadata). With the door on and the kernel allowing, the same record.

## 4. The table [code; `labs/zoe-os/zoe_os/memory_door.py`]

| Row | Who asks | Remember / correct / approve | Forget (told afterwards) |
|---|---|---|---|
| any | the member whose memory it is | allow | recorded |
| private | another adult | allow (zoe-data still decides which adult: a curator, an admin) | recorded |
| private | anyone else (a child, a guest) | refuse `not_owner` | objected |
| household | anyone on the roster | allow | recorded |
| any | the panel, nobody identified | refuse `not_owner` | objected |
| any | not on the roster | refuse `unknown_person` | objected |

**What the forget column means on a real box (changed 2026-12-01, owner decision after the switch-on rehearsal).** A row or
turn forget ("forget that", a topic forget, a memories-screen or curator removal: every caller of `os_shadow.forget_for_erase`)
forgets in the kernel only the member's MEMORY-area records (`forget` with `area="memory"`, stamped), never another area's.
The kernel cannot tell one fact's records from another's (a remember receipt carries no row id), so EVERY memory receipt and
refusal of the member goes, theirs or naming them, with their open memory asks: the safe side of that gap. Its stamp is their
mark for the memory area only, which never holds back a told forget, so the told forget is recorded: ONE line
`ZOE_OS_ACT area=memory verb=memory.forget decision=recorded` per request (a reject of a row and its twin, then their erase, are
one forget: `memory_door._first_told`), and one receipt naming no row (the row id is a hash of what was forgotten). A
whole-member erase (`delete_user`) is unchanged: the member's whole record goes and the told forget is `not_checked
reason=erased`. With every door off, or the watch-only shadow on, or a kernel without the area scope, a row forget is the
whole member as before. **What the kernel HOLDS decides, not the flag:** a member it holds anything of beyond door records
(the watch-only shadow's events from any time it was on, which can hold a turn's words) is forgotten WHOLE by the same area
forget, in the same step (`Spine._beyond_doors`; the reply says `scope: person`, logged `OS_SHADOW area forget escalated
scope=person`); their told forget is then `not_checked reason=erased`. Only a member with door records alone gets the area
scope. A told forget that NAMES a row (an older client's) is held back by the area mark like any other ask. An area forget's reply
without `scope` is not trusted: zoe-data follows it with the whole member. The kernel's shadow drivers (the Keeper) read an
area notice by its `seqs` only; a notice scope they do not know reaches only the member it names (refused when it names nobody). Pinned by `test_a_members_row_forget_is_recorded_once_after_its_memory_area_forget` and, against the
real kernel, `tests/test_kernel_forget_scope.py`; the kernel's half is `labs/zoe-os/tests/test_area_forget.py`.

This is TODAY'S behaviour, moved as it is. **One switch, off** (`memory_door.STRICT` in the kernel): private = its owner only;
a household row is remembered by anyone on the roster and corrected or approved only by its author or an adult. It never
touches forget.

## 5. What crosses the socket and reaches the log [code]

`door_ask`: `area=memory`, the verb, the acting member's id (or `via=panel`), the row's id (none for a new fact), the owner's
id, `household` or `private`, the erase stamps of the members named. `door_report`: the ask number, `done` or `failed`, the
same stamps. A told forget is the same ask, made after the erase. One log line: `ZOE_OS_ACT area=memory verb=... decision=...
reason=... ask_ms=...`. **Never:** memory text, a name, an excerpt, a tag, a note or a reason string. The wire has no field
for them (`labs/zoe-os/tests/test_memory_door.py`), and the service-side test searches everything sent for the words.

## 6. No read moved [code]

Recall is never asked and no read path changed. The readers the forget shield covers today (`memory_forgotten`:
`keep_unforgotten`, `matches`, `spans`, `active_hashes`, `ledger_pattern`) are in: `memory_service`, `calendar_feed`,
`commitments`, `contacts_store`, `conversation_notes`, `conversation_notes_backfill`, `correction_marker`, `exact_words`,
`member_register`, `memory_curation`, `memory_digest`, `memory_forget_alias`, `memory_forget_cascade`, `memory_retire`,
`named_guest_memory`, `night_extract`, `night_mind`, `notifications_store`, `now_card`, `own_name`, `person_extractor`,
`person_profile`, `provenance_answers`, `recall_every_turn`, `routines_store`, `self_review`, `struggle_detector`,
`struggle_proposals`, `user_model_card`, `voice_session_bridge`. None of those reads moved; the only change in any of them
is the `acting=` argument on a write call.

## 7. Switch-on (owner steps; nothing here is done by the PR)

1. This change deployed and **the kernel unit restarted on it** (an older kernel has no memory area: every ask would be
   `not_checked`).
2. The roster current, with roles.
3. `ZOE_OS_MEMORY=kernel` in zoe-data's environment, then a zoe-data restart.
4. Live check with a demo adult and a demo child: each remembers a fact (allowed, `done`); the child corrects the adult's
   private fact (refused, unchanged); the adult forgets a fact (gone at once; ONE log line
   `verb=memory.forget decision=recorded`; the adult's receipts in other areas keep their payloads: section 4); stop the kernel unit: a remember
   still works (`not_checked`), and a forget behaves exactly as it does today with the kernel down.

Turn off: remove the flag (or set `off`), restart zoe-data.

## 8. Not done, not proven

* Not run live; the voice replay gate has not been run (the spoken remember, correct and forget paths are touched).
* Callers that catch every error (several correction and forget helpers) say a refusal as their ordinary failure line, not
  the kernel's sentence. The change is still not made.
* A whole-member erase (`delete_user`), the member's own or an admin's of another member, is told once the erase span has
  ended, with the erased member as the owner; a count of 0 rows removed is not told. The kernel has just forgotten that member,
  so its erase-stamp order records nothing that names anyone for it (a bare `erased` refusal event): an admin's erase of
  another member is therefore not attributed to the admin in the kernel either (zoe-data's own content-free `delete_user`
  audit rows still name the actor).
* The four bypass writes of section 1 still write without passing through `MemoryService`.
