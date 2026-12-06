# labs/zoe-os — the Zoe OS kernel

## Purpose

One small process that owns the household's hard rules so that no feature carries its own copy: who may do what (consent), what
was done (receipts), why, undo, and forget. Features propose; the kernel decides and records. Design record:
`docs/architecture/zoe-os.md`; the brain's side: `docs/architecture/zoe-os-brain-bridge.md`; the programme, phases and owner
decisions: `docs/architecture/zoe-os-cutover-plan.md`.

It lives under `labs/` while production moves onto it one action at a time. It is not throwaway: treat every change here as a
change to something production will depend on.

## Ownership

The owner decides what the kernel may decide (the cut-over plan records each decision). Builders change the kernel through
reviewed pull requests. The landing session and the owner are the only ones who install its unit, set its flags or restart it.

## Local Contracts

These are the rules the kernel exists to guarantee. A change that weakens one is not a refactor; it needs an owner decision
recorded in the cut-over plan.

1. **The brain proposes, the kernel disposes.** Nothing outside the kernel process writes its record. Callers hold a socket and
   a credential, never the database.
2. **The wire is the only seam.** `services/` never imports this package. Wire changes are additive: an existing client keeps
   working unchanged.
3. **No claim without a receipt.** An action is recorded with a verified receipt or it did not happen. One receipt backs one
   claim, and a spent receipt stays spent across forget, retention and restart.
4. **Durable or not acknowledged, and honest about which kind.** An acknowledged write survives the kernel being killed at any
   point; an unacknowledged one is absent or marked uncertain, never half there. Surviving a POWER CUT is a stronger promise
   that depends on how the write is synced: it is given only for the writes that are declared to need it (permissions, forgets,
   receipts for consequential actions), and the record says which. Speed is never bought by quietly weakening either.
5. **Forgotten means forever.** A forget reaches every copy: events, derived text, undo snapshots, intents, grant and refusal
   records, subscriber and skill stores, and anything a later action or undo would write back. The shield is scoped to the
   person who forgot. The kernel orders a skill's store purge before the permission that would allow it is erased. When the
   kernel cannot tell what to erase, it refuses; it does not confirm.
6. **One member's data never reaches another** except through a grant the kernel holds.
7. **Authorised display is not a diagnostic.** What the kernel returns to a reader it has authorised may contain that reader's
   content. Anything a tool prints, logs or writes, and any endpoint without the token, carries codes, ids and counts only.
8. **An erased permission authorises nothing.** Consent is read from the live record every time it matters.
9. **Cost does not grow with history.** Everyday actions, undo and forget do bounded work; the step-budget tests pin it.
10. **It works alone.** No network, no cloud, no code-hosting site is needed to run or test it. Pinned in tests: `conftest.py`'s autouse `works_alone` fixture refuses (and fails the test on) any non-loopback socket connect/sendto in this process; `tests/test_works_alone.py` is its negative control.

## What the kernel owns in production

Nothing yet. This table is the single place that says which actions production must write through the kernel; a row is added
in the same change that makes the kernel the authority for that action, and never before.

| Action | State | Flag | Since |
|---|---|---|---|
| list changes (`list.create` / `rename` / `delete` / `share`, `item.add` / `remove` / `tick` / `edit`): the kernel DECIDES and records ids; the rows stay in production | built, default off (not live) | `ZOE_OS_LISTS=kernel` | built 2026-11-19 |
| everything else | lab only | n/a | n/a |

## How a feature moves onto the kernel

Owner direction 2026-11-15; phases, proofs and decisions are in `docs/architecture/zoe-os-cutover-plan.md`.

- **New features** that write a household action reuse the existing permission, visibility, quiet-hours and receipt code (one
  thing to move later) until the kernel owns that action; then they write through the kernel. A feature that is still dark
  and has no behaviour to preserve may be designed against the kernel's model from the start, in the lab.
- **Existing actions** move one at a time, in this order: shadow (the kernel is shown each real action and its verdict is
  compared; it controls nothing), the pass mark for that action, authority behind its own default-off flag with the old path as
  the fallback, then the duplicate rule code is removed.
- A kernel fault (down, slow, unsure) never fails or stalls a turn: the old path runs and the fallback is counted. A real
  refusal by the kernel is honoured and is FINAL: "no permission" and every forget-class refusal (the text or name was
  forgotten, or the request derives from something forgotten) are never treated as "kernel unavailable" and never fall back,
  because the old path would write the forgotten thing straight back. Every client of the kernel has a test that plants
  exactly that case.
- Forget and member delete reach the kernel before the kernel holds anything of a person.
- Flags, units and restarts are the owner's and the landing session's.

## Forbidden

- Importing this package from `services/`, or reaching its database from anywhere but the kernel process.
- Shipping a behaviour without a test that fails when the behaviour is removed (a negative control). A control that cannot fail
  is not a control.
- Marking a test's expectation "updated" to make it pass without saying which owner decision or which stronger guarantee
  justifies it.
- Loosening a refusal to make a test pass before establishing whether the refusal was right.
- Printing, logging or writing event text, arguments or reasons from a tool, harness or report.
- Real names, places, utterances, device ids or addresses in code, tests, fixtures or word lists. Invented content only.
- Process-environment names that start with the product's flag prefix; lab settings use their own prefix.
- Installing or enabling a unit, setting a flag, restarting a service, or sending traffic to the running assistant from here.
- Raising a step budget, a size bound or a timeout to make a change fit, without the measurement and the reason in the PR.

## Work Guidance

- Failing test first, then the fix, then the old-code control. Fix the class, not the instance: when a fault is found in one
  place that stores or echoes content, sweep every other place that does.
- Keep changes surgical; other branches are usually stacked on this one.
- Measure with `bench_kernel.py` before and after any change to a hot path, and put the numbers in the PR.
- The whole suite starts processes: it is a heavy run. On the box it runs in a memory window, one run at a time.
- A finding on the lab is fixed in place when it lets text or a credential leave the kernel process, breaks rule 5, or breaks
  rule 6; otherwise it may be deferred to a named follow-up that lists it.

## Verification

- `python3 -m pytest -p no:cacheprovider -q labs/zoe-os` (the second-OS-user tests need root and are skipped without it).
- `python3 labs/zoe-os/bench_kernel.py --mode all --seed 7 --out <file>` for latency, concurrency, soak, kill-and-restart and
  cold start (arrives with the load-harness change).

## Child DOX Index

None.

- `zoe_os/shadow_state.py` is the kernel side of the shadow state directory's SETTLE rule (a new directory is made empty, marked, and waits before it holds data; data with no trustworthy marker is refused). Its block between `# >>> settle` and `# <<< settle` is the SAME TEXT as the one in `services/zoe-data/os_shadow.py`: change both together (`services/zoe-data/tests/test_os_shadow_settle.py` fails otherwise). `shadow_daemon.py` must call `shadow_state.require_settled(state)` before it reads or writes anything in the state directory.

- `shadow_daemon.py`: a roster member whose whole record was forgotten gets their record-only grant back at their NEXT act (`ShadowServer.record_again`), never at the forget itself (nothing may name them in between) and never for someone off the roster. Pinned by `tests/test_shadow_daemon.py` and, from the client side, `services/zoe-data/tests/test_os_shadow_contract.py`.

- `shadow_daemon.py`: **the roster follows `people.json` with no restart** (`ShadowServer.sync_roster`, under the kernel lock, before each `list_ask` / `door_ask` and their reports (the watch-only `publish` and `act` keep the roster as loaded); one `stat`, and the file is opened only when its inode, size or modification time moved). `apply_roster` makes the kernel's people exactly what `build` would make them from the same file, so a restart and a re-read never disagree: a new member is known with the role STATED and gets the record-only grant; a changed role takes effect; `person_from_entry` is the only reader (an entry that does not fully say otherwise is least access); a member taken off the file has their grant revoked and is least access, known and forgettable while the kernel holds a record for them and nobody once it holds none; a member whose whole record was forgotten is not granted by a re-read (only by their next act, `record_again`); the spine's member index (`Spine._members`, `_backfill_nested`) takes in a new member, older rows included. A file that is missing or unreadable changes nothing. A new wire op that decides or records by person calls `sync_roster` first. Pinned by `tests/test_roster_sync.py`.

- `zoe_os/door.py` is THE door: one mechanism for every area (what is recorded, ids only, the order against a forget, the unknown-owner rule, ask and report in one transaction each). An area is an `Area` (name, verbs, its `decide` table, the record keys for the thing and its parts) handed to `Door` in `Kernel.__init__`; a verb belongs to exactly one area. On the wire: `door_ask` (`area`, `verb`, `person`, `target`, `parts`, `owner`, `visibility`, `turn`, `stamps`) and `door_report`; `list_ask` / `list_report` are the lists area's older spelling of the same two and stay served (same record). A new area adds a table module and a test per row, never a second door. Pinned by `tests/test_door_areas.py`.
- **Who ACTS at the door is the CURRENT roster, per kernel (`Door.roster`, `Door._acting`, `door.Area.former`).** The daemon keeps a member taken off `people.json` in the kernel's people while a record names them (so they can be forgotten); every area is handed only the current roster to decide from, so such a member is `unknown_person` as an actor in every area, by construction, and no area table can forget it. `Door.roster` belongs to the kernel it serves (`build` installs `lambda: srv.roster`), never a module global: two kernels in one process do not read each other's. The ONE exception is stated on the area, not in a table: `lists.AREA` has `former=True` (main's pinned rule: a former member still acts there with least access; `tests/test_roster_sync.py`). Changing that is a household decision. Tests: `test_a_member_taken_off_the_roster_but_kept_for_forgetting_changes_nobodys_reminder`, `test_each_kernel_decides_from_its_own_roster_when_two_are_built_in_one_process`.

- `zoe_os/remind_door.py` is the reminders AREA of the door (`door_ask` / `door_report` with `area="reminders"`): the permission table is in its module docstring and each row has a test in `tests/test_reminders_door.py`. A reminder belongs to the person it is for; `household` = addressed to the house. It stores ids only: never a title, a day or a time (the wire has no field for one). A new reminder verb goes in `remind_door.VERBS`, the table and a test together; the daemon's brain manifest names every door verb (`shadow_daemon.SHADOW_BRAIN`).

- `zoe_os/alarm_door.py` is the alarms AND timers areas of the door (two `Area`s, one table; `door_ask` with `area="alarms"` / `"timers"`): the permission table is in its module docstring and each row has a test in `tests/test_alarms_door.py`. An alarm or timer belongs to the person it is for; the house's own has no owner and is told `household`. The silence verbs (`alarm.snooze`, `alarm.stop`, `timer.stop`) are allowed to everyone on the roster and to the shared panel: production silences first and tells the kernel afterwards, so the table records them, it never holds them up. Ids only: the wire has no field for a label, a time or a sound.
- `zoe_os/calendar_door.py` is the calendar area of the door (`door_ask` with `area="calendar"`; verbs `event.create` / `event.edit` / `event.delete`): the permission table is in its module docstring and each row has a test in `tests/test_calendar_door.py`. An event belongs to the person whose calendar it is on; production holds no separate maker, so that person is its maker. Anyone on the roster and the shared panel may ADD a household event; only its maker or an adult may change or delete one; the panel may change only the house's own (told with no owner). Reading has no verb. Ids only: the wire has no field for a title, a day, a time, a place or a guest.
- `zoe_os/notes_door.py` is the notes AND journal areas of the door (two `Area`s, a table each; `door_ask` with `area="notes"` / `"journal"`): the tables are in its module docstring and each row has a test in `tests/test_notes_door.py`. A note belongs to its author and a journal entry to its writer. A private note and every journal entry are their writer's alone, from adults too; a household note may be changed or deleted by its author or an adult; nobody makes a note in another person's name; the shared panel writes neither. Ids only: the wire has no field for a title, a text, a mood or a tag.
- `zoe_os/people_door.py` is the contacts area of the door (`door_ask` with `area="people"`; verbs `contact.create` / `contact.edit` / `contact.delete`): the table is in its module docstring and each row has a test in `tests/test_people_door.py`. It is TODAY'S rule: a member does everything in their own book; a private contact is its owner's alone, from adults too; anyone on the roster may add, change or delete a household contact; the shared panel may add one and nothing else. `HOUSEHOLD_CHANGE_ADULTS_ONLY` (off) is the one line the owner can switch. A merge is asked as an edit of the contact kept and a delete of the one folded in. Ids only: the wire has no field for a name, a number or a note.
- `zoe_os/music_door.py` and `zoe_os/home_door.py` are the two ACTION areas (nothing is stored for either; `door_ask` with `area="music"` / `"home"`): tables in the module docstrings, one test per row in `tests/test_music_home_door.py`. Music: anyone on the roster and the panel. Home: a device verb is `<kind>.<act>.<who>`, all closed codes (kind and who are what the HOUSEHOLD says of the device, held by production; the kernel never knows a device), beside `scene.*` (a lights-only scene is `scene.lights.<who>`, the STRICTEST setting of the lights it turns on, decided by the same `open_to` as a lamp), `unseen.open`, `mixed.set` and `device.set.<kind>.<who>` (an adult says what a device is). WHO MAY USE A DEVICE IS A SETTING (owner's standing rule 2026-12-01): `who` is `everyone` | `household` | `adults`, chosen per device by an admin. An adult on the roster may do everything; a child what `home_door.restricted_may` allows at level `household` (`RESTRICTED_MAY`, the ONE table of `<kind>.<act>`, every everyday act of a kind that cannot open the house, AND the device is set `household` or `everyone`); a guest member and the panel the same at level `guest` (set `everyone` only); a speaker's quiet stops (`QUIET_FREE`) and closing a lock or a cover (`CLOSE_FREE`: `lock.close`, `cover.close`; securing the house is open to everyone who may control it, as main with the door off) whoever it is for. Unlocking, opening and disarming are an adult's only. `<cover|lock>.*.<everyone|household>` is not a verb (what opens the house needs a verified adult, whatever is set). Production keeps the same lines in `services/zoe-data/action_doors.py`, compared verb by verb in `test_os_shadow_contract.py`. There is no per-child level. Production, not the kernel, keeps the two timing rules (quiet verbs told afterwards; opening never done unchecked).
- `zoe_os/memory_door.py` is the memory area (`door_ask` with `area="memory"`): the table in its docstring, one test per row in `tests/test_memory_door.py`. It holds NO memory: the target is a row id, and there is no field for text, an excerpt, a tag, a name or a reason. `memory.remember` / `memory.correct` / `memory.approve` are asked first; `memory.forget` is TOLD AFTERWARDS (production has already erased: a "no" there only means the record says objected). Today's rule: a member's own memory, everything; another member's private row, an adult only (production still decides which adult: a curator, an admin); a household row, anyone on the roster; the bare panel and anyone off the roster, nothing. `STRICT` (off) is the owner's one switch: private = owner only, household correct / approve = its author or an adult; it never touches forget. Automatic writers are never asked and never recorded.
- `zoe_os/lookups_door.py` and `zoe_os/messages_door.py` (`area="lookups"` / `"messages"`): tables in the module docstrings, one test per row in `tests/test_lookups_messages_door.py`. Lookups are TOLD afterwards (who and the class of lookup; no target, no query, no URL): anyone on the roster and the panel are recorded, off the roster is an objection; there is no child rule because production has none. Messages are asked first: the verb is the channel class (`send.panel`, `send.telegram`, `send.push`, `send.external`), `owner` is the recipient when it is a known member; an adult anything, a child or guest the panels and their own phone, the bare panel the panels only. No field carries the words of a message or an address: neither area has a target (`Area(target=None)`), lookups have no owner and neither has a turn id, and an ask that supplies one is rejected as malformed before anything is read or written (`door.Area`), so no id-shaped field can carry a query or an address. The other areas' fields are unchanged.
- `zoe_os/routines_door.py` is the routines area (`area="routines"`): the table in its docstring, one test per row in `tests/test_routines_door.py`. Create / edit / delete are asked first; tick / skip / snooze / undo are TOLD afterwards (a "no" there is only an objection in the record). A member does everything to their own routine; an adult (or the child's carer on the roster) sets up, changes and ticks a child's routine (owner decision 2026-11-30; production keeps a medicine line its subject's); anyone on the roster but a guest pauses any routine (`routine.pause`, asked first); anyone in the house ticks and adds to a household routine, and only an adult changes or deletes one; the bare panel ticks a household routine and nothing else. Two switches: `CHILD_MAY_CHANGE_GIVEN` (False as shipped: a child does not change, remove or delete a routine someone else set up for them, `routine.edit_given` / `routine.delete_given`, but MAY ADD to it, `routine.add_given`: owner decision 2026-11-30; this follows the owner's acceptance words in docs/knowledge/routines.md line 10, not production's looser code) and `HOUSEHOLD_CHANGE_STRICT` (True as shipped: only an adult edits or deletes a household routine, a child may still add, `routine.add_given`: the owner's rule applied generally on the landing review of 93f4e77e). No field carries a routine's name or a step's words.

- `zoe_os/lists.py` is the lists AREA of the door (`list_ask` / `list_report` on the wire): the permission table is in its module docstring and each row has a test in `tests/test_lists_door.py`. It stores ids only: never an item's text, a list's name, a snapshot, or a row per existing item (the growth test pins rows per act and zero `snapshot_dependencies` rows). Its rules are household rules by role, not a skill's consent; a new list verb goes in `lists.VERBS`, the table and a test together.

- **A caller's late write never lands after a person's forget (`tests/test_lists_erase_order.py`).** An ask naming a list OWNER who is not on the roster is refused `unknown_person` and the owner's id is never written (only a known person can be forgotten or carry an erase mark). A caller whose writes and forgets travel on different connections sends an erase stamp `[boot, generation]` (`spine.erase_stamp`; compared as a pair) with each: `forget(stamp=)` on a WHOLE-person forget keeps the newest one as that person's erase mark (`erase_stamps`, keyed by the person's keyed hash `Spine._owner` like the forget ledger, written in the forget's own transaction, so it survives a restart and names nobody); `list_ask(stamps=)` / `list_report(stamps=)` give one per member named. Under the kernel lock, an ask whose stamp for the acting person or the list's owner is not STRICTLY newer than their mark (equal counts as before the forget: the caller moves its count on only once the forget is confirmed) writes nothing that names anyone: an allowed one is refused `erased` (a bare refusal event), a refused one keeps its reason, unnamed. Equal or newer is recorded (a forgotten member who acts again is recorded afresh). No stamp for a person who HAS a mark counts as older; a forget without a stamp sets no mark (an older caller behaves exactly as before). Scoped forgets (entity, topic, seqs) set no mark: these writes hold ids only. An AREA forget (`forget(area=)`, wire arg `area`: the person's records of ONE door area, `Door.records`, every receipt and refusal of its verbs and their open asks, but a told forget's own record naming no thing, `Area.forgets`) keeps its stamp as their mark for that area only (`area_marks`, `Spine.area_erased_after`): an ask of that area stamped not strictly newer writes nothing naming anyone; other areas and the area's TARGETLESS `forgets` records are not held back (one naming a thing is refused like any ask). A person the kernel holds anything of beyond door records, refusals, grant records and forget notices (a watch-only shadow's events) is forgotten WHOLE by an area forget (`Spine._beyond_doors`: decided by what is held, never a caller's flag), and the wire reply of an area forget adds `scope` (`area` / `person`). The daemon's whole-person cleanup (`ShadowServer.forgot`) follows the reply's `scope`, never the request's arguments: an area forget is cleaned up only when escalated. Forget-notice consumers read `scope="area"` by its `seqs` (`spine.SELECTED`); a scope they do not know (`spine.SCOPES`) reaches, in `provenance.erased`, everything of the member the notice NAMES plus what it lists, and is REFUSED (not acknowledged, retried) when it names nobody the consumer can resolve: never everything (that wipes other members' state), never nothing. Pinned by `tests/test_area_forget.py` and `services/zoe-data/tests/test_kernel_forget_scope.py`. A report after a forget has nothing to close (the forget removes every open ask naming the person, as actor or as owner) and a stale stamp on it is refused the same way. Any NEW wire op that records something naming a person, sent on a connection other than the one forgets use, takes `stamps` and checks `Spine.erased_after` under the lock before it writes.
