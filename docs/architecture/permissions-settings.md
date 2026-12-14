---
type: architecture
title: Permissions as settings - technical specification and build plan
date: 2026-12-06
status: approved design (owner, 2026-12-06 "Go forth and build it"); P0 (one identity vocabulary behind ZOE_PERMISSIONS) merged, unset live; P1 onward not built. Build plan P0-P5 below.
flag: ZOE_PERMISSIONS (list, default empty = main exactly)
related: zoe-os.md, zoe-os-cutover-plan.md, zoe-os-implementation-map.md, routines-usable-design.md, memories-space.md, panel-identity-plan.md
---
# Permissions as settings - technical specification and build plan

**What this replaces.** Zoe decides who may do what in about 250 places, as code: fourteen kernel tables
(`labs/zoe-os/zoe_os/*_door.py`), their production mirrors (`services/zoe-data/action_doors.py`, the area services), a per-role
matrix nobody can edit (`guest_policy.py`), eight different definitions of adult / child / admin, 79 `require_admin` routes, and
UI-only gates. This document specifies the one replacement: **rules are data, in one store, compiled to one file, decided by one
function in the kernel, edited in Settings.** It is written so each step can be built without re-deciding anything.

**Binding inputs.** The owner-facing design (the 2026-12-06 permissions deep dive, kept with the working notes; its section 4.0 is
binding and supersedes the "adult" / "child" wording of its 4.1-4.5). The owner's words:

- "permissions should be set in settings with templates for admin, adults, children and visitors, not set in stone ... if we want
  kids to be able to turn on the air con but not change the temperature we can or if we want them to only be able to change their
  rooms devices we can, or we want them full access to everything we can."
- "I think we get caught up on labels of adult and children etc, so why not have a permissions system that's flexible, and label the
  relationship and then just have templates, and that prompts you to set parents or carers etc."
- Standing: a who-may-do-X question never holds up a feature (default + setting). The kernel decides and records; the data stays.
  One door per area. With the flag off the live path equals `main` bar one flag read. Lab-prove before live; rehearse before switch-on.

**Conventions.** `zd/` = `services/zoe-data/`, `ui/` = `services/zoe-ui/dist/`, `k/` = `labs/zoe-os/zoe_os/`. Line numbers are
`origin/main` at `d473dda3a` (2026-12-06). All people in examples are invented. "Today" means `main` plus P0 (section 6), because P0
fixes a fault the seed must not reproduce.

---

## 0. The floors (fixed in code; data can never change them)

| id | floor | how it is enforced |
|---|---|---|
| F1 | Only someone whose permissions include `manage_permissions` may change permissions, templates, person rules, care links or switches, and only from a signed-in phone/desktop session (identity strength `session`). Never by voice, never from the panel. | `manage_permissions` has fixed `min_strength = session` (section 1.4); every write route in section 9 calls `decide(..., "household", "manage_permissions")`. |
| F2 | There is always at least one person who may `manage_permissions`. | The store refuses (in the same transaction) any write after which the compiled rules give `manage_permissions` = yes to nobody on the roster (`permissions_store.write`, error `last_manager`). Checked by recompiling in memory before commit. |
| F3 | Stop, silence, quieter, close and lock work for everyone, the unidentified panel included, on anything within reach: the panel's own room and the house's shared things, the asker's own things, a ringing alarm or timer, a playing speaker. | Checked in `decide` before any rule (reason `floor_stop`). The action classes are `stop`, `quieter`, `close` (section 1.3). Remote silencing of another person's private alarm from a phone is NOT within reach and stays a rule (seed S-ALM-06). |
| F4 | Someone Zoe has not recognised never opens or unlocks the house. Who among recognised people may is a rule. | `open` (and every verb whose reach is unknown, mapped to `open`) has fixed `min_strength = voice`; below it `decide` refuses with `floor_unrecognised` before any rule. A PIN alone is not `voice` (today's rule, `zd/home_opening.py:294-295`; see open point 3). |
| F5 | A person can always forget their own things. | `forget` on `scope = own` is allowed before any rule (reason `floor_own_forget`). What a carer added about someone (`authored_by != subject`, today's curated rows) is NOT "their own" for F5: it is decided by the editable rule S-MEM-09 (default: locked). |
| F6 | Not on the household roster = nobody. A person id that is not on the current roster is treated exactly as nobody identified (strength `none`, no person rules). | `decide` input normalisation. Today's kernel refuses such ids `unknown_person` (`k/door.py:401-412`); the same code is kept as the refusal reason when a named id is off the roster. |

Two fixed engineering rules that are not permissions and stay: a command that could `open` the house is refused while the kernel
cannot be reached (it must be recorded first; today `zd/action_doors.py:375-377`), and a `send_outside` the kernel cannot record is
refused (`k/messages_door.py:24`). Child-safe reply content is not a permission at all (section 1.6).

---

## 1. The model

### 1.1 Definitions

| term | exact meaning |
|---|---|
| **Person** | Anyone the household can name. Key `person_ref` (TEXT): a member's account id (`auth_users.id`, the same id `users.id` mirrors) or `person:<people.id>` for a named guest (the form `carer_grants.carer_ref` already uses, `zd/alembic/versions/0083_carer_grants.py`). Nobody identified is not a person: it is `person = None`. |
| **Template** | A named, editable rule set. Fields: `name`, `looked_after` (bool: drives the "who are their carers?" prompt), `consent` (`self` / `needs_carer` / `none`: who may say yes to a skill's access, the only thing the kernel's consent code still needs), `child_safe_default` (bool: the default of the per-person switch), `builtin` (bool: shipped seed, may be edited but not deleted), `is_nobody` (exactly one template has it: the rules for nobody identified). Built-ins (seed DATA, copyable, editable): **Admin**, **Adult**, **Child**, **Visitor**, **Nobody identified**. A template has no meaning to code beyond these fields. |
| **Rule** | `(subject, action, target, scope) -> yes / no` (and `ask`, reserved: the column accepts it, `decide` treats it as `no` with reason `ask_not_built` until P5). `subject` = a template or a person. `action` = one closed action class of the area (1.3). `target` = `area` (the whole area) / `kind` (a device kind for home: light, heating...; a step kind for routines: medicine, ordinary) / `room` / `item` (one id). `scope` = a closed condition (1.2). |
| **Person rule** | A rule whose subject is one person. Sits on top of that person's template ("changed from Child"). |
| **Relationship label** | Descriptive only: `parent_of`, `carer_of`, `child_of`, `partner_of`, `grandparent_of`, `housemate_of`, `friend_of`, `babysitter_of`, or a free label. Grants nothing. Adding `parent_of` or `carer_of` triggers the care-link prompt (section 9). |
| **Care link** | `A looks after B` with a set of care rights (1.5). The ONE relationship the system acts on: it is what scope `cared_for` reads. Generalises `carer_grants` (0083/0084). |
| **Per-person switch** | Not a permission. Today exactly one: `child_safe_replies` (bool), defaulted from the template's `child_safe_default`, editable per person. Read by reply-content code only. |
| **Room member** | `(room_id, person_ref)`: whose room it is. What scope `own_room` reads. |
| **Identity strength** | How sure Zoe is who is asking: `none` < `claimed` < `pin` < `voice` < `session` (section 2). |

### 1.2 Scopes (closed)

A rule's scope is a condition on the ask. A rule matches only when its scope holds.

| scope | holds when | used by |
|---|---|---|
| `anywhere` | always | home, music, lookups, management |
| `own_room` | the target device's room has the asker as a room member | home |
| `anyone` | always (data areas' name for `anywhere`: anyone's thing, private included) | data areas |
| `household` | the thing is shared with the house (`visibility = household`, production's `family`) | data areas |
| `house` | the thing belongs to the house itself, no person (panel-made: owner is `None`, a household marker or the kiosk guest) | lists, calendar, alarms, timers, reminders |
| `cared_for` | the thing's owner is someone the asker looks after, with the care right the action needs (1.5) | data areas |
| `own` | the thing's owner is the asker | data areas |
| `own_given` | the thing's owner is the asker AND someone else set it up for them (routines `given = 1`; memory rows with `authored_by != subject`) | routines, memory |

### 1.3 The action vocabulary (closed, per area)

Every action class carries a fixed `min_strength` (part of the vocabulary, code, not household data). Below it `decide` refuses
`floor_strength` before rules. Only F1 (`session`) and F4 (`voice`) are floors; the other non-`none` values reproduce today and are
open point 4.

**Home** (area `home`):

| action | means | min_strength | today's source |
|---|---|---|---|
| `on_off` | turn on / off / toggle; a climate or water heater set to mode `off`; a fan off | none | `k/home_door.py` act `on`/`off`; `zd/action_doors.py:131-134` |
| `adjust` | change a level: temperature, brightness, colour, fan speed, volume up/set, humidity, a number | none | act `set` (split in P2) |
| `mode` | change a mode: hvac mode (not off), preset, fan mode, swing, source, sound mode, operation mode, direction, oscillate | none | act `set` (split in P2) |
| `stop` | media pause/stop/off, vacuum or mower pause/stop/dock, stop a cover | none (F3) | `QUIET_FREE` `k/home_door.py:86`; `CLOSING` `zd/home_opening.py:55-56` |
| `quieter` | volume down or mute | none (F3) | `media.quieter` |
| `close` | lock, close a cover/valve, arm an alarm panel | none (F3) | `CLOSE_FREE` `k/home_door.py:91` |
| `open` | unlock, open a cover/valve, disarm; any command whose reach is unknown or unread | voice (F4) | `opens()` `k/home_door.py:131-135`; `unseen.open`, `scene.open` |
| `run_scene` | run a scene, script or automation that production has read and proved safe | none | `scene.<act>`, `scene.lights.<who>` |
| `manage_devices` | say what a device is, which room it is in | pin | `device.set.*` `k/home_door.py:38-39`; `zd/routers/rooms.py:280-304` |

**Data areas** (`lists`, `reminders`, `calendar`, `notes`, `journal`, `people`, `alarms`, `timers`, `routines`, `memory`):

| action | means | min_strength |
|---|---|---|
| `see` | read it (not asked by the kernel today; enforced by production reads; P3 moves the reads) | none |
| `add` | make a new thing (a list, a reminder, an event, a note, a contact, an alarm, a routine; memory: remember) | none |
| `add_to` | add an entry or a step to an existing thing (list item add; routine step or one-off add) | none |
| `edit_entries` | change or remove entries or steps (list item edit/remove; routine step change/remove) | none |
| `tick` | mark an entry done / skip / undo; a reminder done | none (routines: medicine lines keep their own identity check, register R-RTN-14) |
| `snooze` | snooze a reminder or a routine line | none |
| `change` | change the thing itself (rename, edit, correct a memory) | none |
| `delete` | delete the thing | none |
| `share` | change who sees it | none |
| `pause` | pause / resume a routine for days | none |
| `approve` | accept a held memory row; review another's row | none |
| `forget` | forget a memory row (F5 for own) | none |

**Messages** (`messages`): `send_panels` (announce / ring / toast on the house's panels), `drop_in` (open a live drop-in on a panel),
`send_member` (Telegram / push to a member; scope `own` = to themself), `send_outside` (to an address that is not a household
channel). All `none`.

**Music** (`music`): `play` (play, queue, choose), `adjust` (louder), `change` (library: like / save), `stop` (F3), `quieter` (F3).

**Lookups** (`lookups`): `use` (weather, web search, page fetch; told afterwards, never held up).

**Household management** (`household`, the closed set that replaces every `require_admin`; scope `anywhere`):

| action | covers | min_strength |
|---|---|---|
| `manage_permissions` | templates, rules, care links, relationship labels, switches, room members | session (F1) |
| `manage_people` | accounts, custom people fields, another member's memory (export, forget for them) | pin |
| `manage_devices` | panels, device tokens, relay certificates, Bluetooth, Omi pendants, rooms, home device facts | pin |
| `manage_household` | persona, dream window, default location, change-notice preferences | pin by screen; voice by voice (dream window today, `zd/dream_window.py:155-159`) |
| `review_assistant` | evolution proposals and inbox, struggle review, engineering board, intent labels | pin |
| `operate_system` | status pages, costs, LLM stats, software updates, consolidation / digest / agent-sync runs | pin |

**Consent** (`consent`, kernel only): `grant` (say yes to a skill's access for oneself). Replaces the role reads in
`k/capability.py:136-141, 196, 217-225, 238-244` in P3.

### 1.4 Every existing kernel verb mapped

`target kind` is what the verb's target is matched against: `area` always; plus `kind`/`room`/`item` for home, `item` (the
thing's id) for data areas. `scope` is computed from owner / visibility / given (1.2), not part of the verb.

**lists** (`k/lists.py:23-26`)

| verb | action | note |
|---|---|---|
| `list.create` | `add` | |
| `list.rename` | `change` | |
| `list.delete` | `delete` | |
| `list.share` | `share` | |
| `item.add` | `add_to` | |
| `item.remove` | `edit_entries` | |
| `item.tick` | `tick` | |
| `item.edit` | `edit_entries` | |

**reminders** (`k/remind_door.py:33-35`): `reminder.create` -> `add`; `reminder.edit` -> `change`; `reminder.delete` -> `delete`;
`reminder.done` -> `tick`; `reminder.snooze` -> `snooze`.

**calendar** (`k/calendar_door.py:37`): `event.create` -> `add`; `event.edit` -> `change`; `event.delete` -> `delete`.

**notes** (`k/notes_door.py:40`): `note.create` -> `add`; `note.edit` -> `change`; `note.delete` -> `delete`.
**journal** (`k/notes_door.py:41`): `journal.create` -> `add`; `journal.edit` -> `change`; `journal.delete` -> `delete`.

**people** (`k/people_door.py:47`): `contact.create` -> `add`; `contact.edit` -> `change`; `contact.delete` -> `delete`.

**alarms** (`k/alarm_door.py:34`): `alarm.create` -> `add`; `alarm.edit` -> `change`; `alarm.delete` -> `delete`;
`alarm.snooze` -> `stop` (F3); `alarm.stop` -> `stop` (F3).
**timers** (`k/alarm_door.py:35`): `timer.create` -> `add`; `timer.edit` -> `change`; `timer.cancel` -> `delete`;
`timer.stop` -> `stop` (F3).

**memory** (`k/memory_door.py:44-45`): `memory.remember` -> `add`; `memory.correct` -> `change`; `memory.approve` -> `approve`;
`memory.forget` -> `forget` (told afterwards; F5 for own).

**messages** (`k/messages_door.py:32-33`): `send.panel` -> `send_panels`; `send.telegram` -> `send_member`; `send.push` ->
`send_member`; `send.external` -> `send_outside`. New verb `send.drop_in` -> `drop_in` (P3, today production-only,
`zd/intercom.py:221-224`).

**music** (`k/music_door.py:26`): `music.play` -> `play`; `music.queue` -> `play`; `music.louder` -> `adjust`; `music.library` ->
`change`; `music.stop` -> `stop` (F3); `music.quieter` -> `quieter` (F3).

**lookups** (`k/lookups_door.py:23`): `lookup.weather`, `lookup.web_search`, `lookup.web_fetch` -> `use`.

**routines** (`k/routines_door.py:54-63`): `routine.create` -> `add`; `routine.edit` -> `edit_entries`; `routine.delete` ->
`delete`; `routine.edit_given` -> `edit_entries` (scope computes `own_given`); `routine.delete_given` -> `delete` (`own_given`);
`routine.add_given` -> `add_to` (`own_given` when the asker is the subject, else by visibility); `routine.pause` -> `pause`;
`routine.tick` / `routine.skip` / `routine.undo` -> `tick`; `routine.snooze` -> `snooze`. After P3 the `_given` verbs are kept on the
wire for compatibility and resolve to the same action; the scope carries "given".

**home** (`k/home_door.py:61-83`). Today `<kind>.<act>.<who>` for kinds `light fan plug heating media cover lock other`:

| verb today | action (P1, no split) | action (P2, split) | target |
|---|---|---|---|
| `<kind>.on.<who>`, `<kind>.off.<who>` | `on_off` | `on_off` | kind=`<kind>`, item=entity, room=its room |
| `<kind>.set.<who>` | `adjust` (P1 treats all of `set` as `adjust`, exactly today) | `adjust` / `mode` / `on_off` by the HA service (table below) | same |
| `media.off.<who>`, `media.quieter.<who>` | `stop`, `quieter` (F3) | same | same |
| `lock.close.adults`, `cover.close.adults` | `close` (F3) | same | same |
| `<kind>.open.<who>`, `lock.on/off/set.adults`, `cover.on/off/set.adults` | `open` (F4) | same | same |
| `scene.lights.<who>` | `on_off` on kind `light`, with the strictest of the lights' answers | `run_scene` decided per touched light | the lights it touches |
| `scene.on`, `scene.off`, `scene.set`, `scene.close` | `run_scene` | `run_scene` | kind `scene` |
| `scene.open` | `open` (F4) | same | area |
| `unseen.open` | `open` (F4) | same | area |
| `mixed.set` | `adjust` on target `area` (needs the area-level yes) | decided per device; all must say yes | each device |
| `device.set.<kind>.<who>` | `manage_devices` | same (the `<who>` part is deleted in P2: who-may is rules now) | item |

The `<who>` segment of today's verbs disappears in P2: who a device is for is rules (item rules seeded from `home_devices.who`,
section 3.4). Until P2 lands the segment is carried and ignored by the table (the seed reproduces it as item rules).

**P2 HA service -> action** (replaces `zd/action_doors.py:131-135` `_ACT_OF` and the fall-through to `set` at `:288-291`):

| HA services | action |
|---|---|
| `turn_on`, `turn_off`, `toggle`, `media_play`; `climate.set_hvac_mode` / `water_heater.set_operation_mode` / `humidifier.set_mode` **to `off`**; `fan.turn_off` | `on_off` |
| `set_temperature`, `set_humidity`, `light.turn_on` with brightness/colour data, `set_percentage`, `increase_speed`, `decrease_speed`, `volume_up`, `volume_set`, `number.set_value`, `input_number.*`, `counter.*`, `media_seek` | `adjust` |
| `set_hvac_mode` (not off), `set_preset_mode`, `set_fan_mode`, `set_swing_mode`, `set_swing_horizontal_mode`, `set_direction`, `oscillate`, `select_source`, `select_sound_mode`, `set_operation_mode` (not off), `set_away_mode`, `select.*`, `input_select.*`, `shuffle_set`, `repeat_set`, `media_next_track`, `media_previous_track`, `set_fan_speed`, `input_text.set_value`, `input_datetime.set_datetime` | `mode` |
| `media_pause`, `media_stop`, `media_play_pause` while playing, `vacuum.pause/stop/return_to_base`, `lawn_mower.pause/dock`, `stop_cover`, `stop_cover_tilt`, `timer.pause/cancel` | `stop` |
| `volume_down`, `volume_mute` (muting) | `quieter` |
| every service in `zd/home_opening.py:55-56` `CLOSING` | `close` |
| `unlock`, `open`, `open_cover`, `open_cover_tilt`, `open_valve`, `alarm_disarm`; anything `home_opening.reaches_unnamed` / `unlisted` flags (`:135-174`) | `open` |
| scene / script / automation run services | `run_scene` |

A service not in this table is `open` (unknown reach), as today (`zd/action_doors.py:259-260`).

### 1.5 Care rights (closed)

A care link carries these booleans. `scope = cared_for` holds only when the link has the right named for that area and action.

| right | lets the carer, for the person they look after | today |
|---|---|---|
| `see_routines` | see their routines and status | `carer_grants.see_routines` (0084) |
| `see_medicine` | see medicine lines | `carer_grants.see_medicine` |
| `tick_ordinary` | tick ordinary lines | `carer_grants.tick_ordinary` |
| `tick_medicine` | tick medicine lines | `carer_grants.tick_medicine` |
| `manage_routines` | add, change, delete their routines | role rule "an adult manages a child's routine" (`zd/routines_store.py:653-661`) |
| `manage_reminders` | add, change, delete their private reminders | kernel only (`k/remind_door.py:47-50`) |
| `manage_calendar` | add, change, delete their private events | kernel only (`k/calendar_door.py:50-53`) |
| `manage_alarms` | add, change, delete their alarms and timers | kernel only (`k/alarm_door.py:52-54`) |
| `manage_memories` | add memories for them (curation), forget for them, set their sensitive opt-ins | `memory_curation.py:136-177`, `memory_space.guardian_forget` |
| `sign_consent` | sign a skill grant for them | `k/capability.py:138-141` (guardians) |

Mapping action -> needed right: routines `see` -> `see_routines`; routines `tick` -> `tick_ordinary` (medicine target:
`tick_medicine`); routines `add`/`add_to`/`edit_entries`/`delete`/`pause` -> `manage_routines`; reminders, calendar, alarms, timers
`add`/`change`/`delete`/`tick`/`snooze` -> `manage_<area>`; memory `add`/`change`/`approve`/`forget` -> `manage_memories`;
consent `grant` on behalf -> `sign_consent`. A right the table does not name never satisfies `cared_for`.

Relationship-label defaults (the pre-ticked answer of the prompt, editable per link; replaces `ROLE_DEFAULTS`,
`zd/routines_store.py:1382-1386`):

| label | default rights |
|---|---|
| `parent_of`, guardian | every right |
| `carer_of` | `see_routines`, `see_medicine`, `tick_ordinary` (= today's `DEFAULT_CARER_PERMS`, `zd/routines_store.py:1378`) |
| `babysitter_of` | `see_routines`, `tick_ordinary` |
| any other | none (a care link is optional) |

### 1.6 Not permissions (stay where they are)

- **Child-safe replies**: how Zoe talks (manner block eligibility `zd/manner_block.py` `block_for`/`eligible`; `child_safety_floor.py`
  hazard reply; `named_guests.py:263-273` `guest_line`; `member_register.py:79`; `brain_dispatch.py:1144` `_CHILD_FLOOR_GENERIC`).
  These read the per-person switch `child_safe_replies` after P3 instead of a role. They decide wording, never whether an action is
  allowed. They are on the allow-list of the scan test (section 8).
- **Memory category consent**: which categories a person has opted in for curation (`memory_curation_optins`). A person's consent, not
  a permission. Who may *set* a looked-after person's opt-ins is the care right `manage_memories`.
- **Memory authority ranks** (`zd/memory_authority.py:105-112, 516-524`): which writer's fact wins. Not who may ask.
- **Quiet hours** (`zd/intercom.py:203-204`), the "never to your own panel" rule (`:207-215`): delivery policy.
- **Affect gate** (`zd/memory_authority.py:172-190`): a household setting with its own flag; it does not read roles for permission
  after P3 (it reads `consent != none` for "members").

### 1.7 The conflict rule

Given an ask, `decide`:

1. Normalises identity (F6), applies floors F3, F5 (allow) and `min_strength` / F4 / F1 (refuse). A floor decides alone.
2. Collects candidate rules: the person's own rules, then their template's rules (nobody identified: the Nobody-identified template),
   whose `area` and `action` match (an action of `*` matches every action of the area) and whose target and scope hold.
3. Orders candidates by specificity, most specific first, comparing in this order:
   1. **subject**: person rule > template rule;
   2. **target**: `item` > `room` > `kind` > `area`;
   3. **action**: a named action > `*`;
   4. **scope**: `own_given` > `own` > `cared_for` > `house` > `household` > `own_room` > `anyone` / `anywhere`.
4. Takes the most specific level. If every rule at that level says yes: **yes**. If any says no: **no** (No wins). `ask` counts as
   no until P5.
5. No candidate: **no** (`no_rule`). Least access is the default.

The answer carries the deciding rule's id (the No rule when No won a tie).

### 1.8 Worked examples

Household (invented): Robin (Admin), Sam (Adult), Ari and Bo (Child), Kit (Visitor). Rooms: `room_ari` (members: Ari),
`room_lounge` (no members). Devices: `climate.lounge_ac` (kind heating, room lounge), `light.ari_lamp` (light, room_ari).

| # | rules (relevant ones) | ask | candidates, most specific level | answer |
|---|---|---|---|---|
| 1 Owner example 1 | Child: home, `on_off`, kind heating, anywhere -> yes (T1). Child: home, `adjust`, kind heating -> no (T2). | Ari: "turn on the air con" (`on_off`, lounge_ac) | T1 (template, kind) | **yes** (T1) |
| | | Ari: "make it 19 degrees" (`adjust`) | T2 | **no** (T2) |
| 2 Owner example 2 | Child: home, `*`, area, `own_room` -> yes (T3). No other Child home rule. | Ari: lamp on (`on_off`, light.ari_lamp in room_ari) | T3 holds (Ari is a member of room_ari) | **yes** (T3) |
| | | Ari: lounge AC on | T3 does not hold (not a member); no candidate | **no** (`no_rule`) |
| 3 Owner example 3 | Child: home, `*`, area, anywhere -> yes (T4); Child: every data area `*` anyone -> yes; or Ari switched to the Adult template | Bo: "unlock the front door" by verified voice | F4 passes (strength voice); T4 | **yes** (T4) |
| | | Bo, unidentified at the panel | F4: strength none | **no** (`floor_unrecognised`); a person rule cannot change it |
| 4 Person beats template | Child: heating `adjust` -> no (T2). Person Ari: home, `adjust`, area -> yes (P1). | Ari: 19 degrees | person level beats template level, whatever the target | **yes** (P1) |
| 5 Device beats kind; No wins a tie | Visitor: home, `on_off`, kind light -> yes (T5). Visitor: `on_off`, item light.ari_lamp -> no (T6). Two Visitor rules on item light.ari_lamp: `on_off` yes (T7) and `on_off` no (T6). | Kit: Ari's lamp on | item level: T6 and T7 disagree | **no** (T6: No wins) |
| 6 Floor beats data | Visitor: home, `*`, area -> no (T8). | Kit, or nobody identified: "lock the back door" (`close`) | F3 | **yes** (`floor_stop`) |
| 7 Care link | Adult: reminders, `change`, `cared_for` -> yes (T9). Care link Sam -> Ari with `manage_reminders`. | Sam edits Ari's private reminder | T9 holds via the link | **yes** (T9) |
| | | Sam edits Bo's private reminder (no link) | T9 does not hold; no candidate | **no** (`no_rule`) |

---

## 2. Identity input

### 2.1 Today, per channel

| channel | how the person is resolved today | strength (new) |
|---|---|---|
| Panel touch, nobody signed in | device token -> the panel principal `{"user_id":"guest","role":"guest","panel_id":...}` (`zd/routers/panel_auth.py:233-262`, `zd/auth.py:221-226`); kiosk credential / registered IP (`zd/panel_principal.py:214`) | `none` (person None) |
| Panel voice, speaker matched | the panel sends a claim; the server accepts it in `zd/routers/voice_tts.py:3874-3887` (`_accepted_voice_claim` `:7749`, `_accept_panel_voice_claim` `:7673`, consent `:7723`), threshold `speaker_models.claim_threshold` (`zd/speaker_models.py:48`); verdict `_speaker_verdict` `:7641`; `kernel_door.rebind_actor` (`zd/kernel_door.py:101-110`); a voice session (`zd/voice_session.py:464`, TTL 120 s `:69`, flag `ZOE_VOICE_SESSION`) | `voice` |
| Panel PIN | `zd/routers/panel_auth.py:763` `submit_pin`; resolved user persisted `:1007`; trust window 900 s (`zd/routers/voice_tts.py:2330`, `_resolve_fresh_panel_member` `:2250`); the client stores a real session (`ui/touch/home.html:5784`) | `pin` (P0 marks PIN-minted sessions so they are not `session`) |
| Phone / desktop session | `X-Session-ID` validated by zoe-auth (`zd/auth.py:104-118, 183-253`); role from `auth_users.role` | `session` |
| Text chat with the internal token | `X-Zoe-User-Id` + `X-Internal-Token` (`zd/auth.py:485-515`), role forced to `"user"` (`:507-515`) | `claimed` |
| Telegram | bridge resolves `user_preferences.prefs->>'telegram_id'` (`zd/routers/system.py:2548-2568`), then forwards as above | `claimed` |
| Intent dispatch (brain tools) | body-asserted `user_id`, loopback or token (`zd/auth.py:417-426`, `zd/routers/system.py:2364`) | `claimed` (the turn's own strength when the turn carries one, P0) |
| Unidentified voice | turn stays guest; `voice-guest`, `anonymous`, `voice-daemon` (`zd/household_authority.py:56`) | `none` |
| Named guest (voice match to a non-member) | `named_guests.accept` (`zd/named_guests.py:117-139`), bound at `zd/routers/voice_tts.py:3893`; scope stays guest (`zd/home_opening.py:289-290`) | person `person:<id>`, strength `voice`. P0 keeps today's behaviour by giving named guests the Visitor template. |
| Relay client | bound cert + device token -> panel principal (`zd/auth.py:211-212`) | `none` |
| Header-less caller / `ZOE_UNAUTHENTICATED_ROLE` override | guest (`zd/auth.py:241-246`); override `family-admin` as admin (`:240`) | `none` in both cases (next paragraph) |

The development override (`ZOE_UNAUTHENTICATED_ROLE=family-admin`, `zd/auth.py:240`) maps to the household marker, not a person:
P0 resolves it to `person=None, strength=none` for permission purposes (today `zd/home_opening.py:297-298` already treats it as
guest). `family-admin`, `guest`, `voice-guest`, `voice-daemon`, `household` are never person ids (the shared id list is
`zd/panel_principal.py:64-66, 118`).

### 2.2 What the decision receives

```python
@dataclass(frozen=True)
class Who:
    person: str | None      # a person_ref on the current roster, or None (nobody identified)
    strength: str           # "none" | "claimed" | "pin" | "voice" | "session"
    panel_room: str | None  # the room of the panel the ask came through, if any (for F3 "within reach")
```

`Who` is built by ONE resolver, `zd/permissions_identity.py::who(request_or_turn) -> Who`, which wraps (does not duplicate) the
existing resolution above: `auth.get_current_user`, `home_opening.decide`'s voice/PIN logic (`zd/home_opening.py:270-316`, moved
into the resolver in P2 and deleted from `home_opening`), `voice_session`, `named_guests`. Strength rules: a person id with strength
`none` is impossible (normalised to `person=None`); a voice-session turn inside the trust window keeps `voice`; a panel touch inside
an adult's voice session is `voice` for that person (today `zd/home_opening.py:311-313`).

Floors that read strength: F1 (`session`), F4 (`voice`), and every `min_strength` in 1.3. Nothing else reads strength.

### 2.3 One source of truth for "what template is this person on"

**`person_permissions.template_id`** (zoe-data, table in 3.1) is the one source. It is written only by `zd/permissions_store.py`
(settings routes and the migration). Every other reader becomes:

| reader today | file:line | becomes |
|---|---|---|
| zoe-auth `auth_users.role` (strings admin, user, family_member, child, guest, custom) | `services/zoe-auth/models/database.py:18-23`; read by `zd/manner_block.py:121`, `zd/household_authority.py:276`, `zd/routines_store.py:1474`, `zd/os_shadow.py:2332` | a DERIVED mirror written by `permissions_store` on every template change: `admin` if the person's compiled rules give `manage_people`, else `child` if the template is `looked_after`, else `guest` for Visitor-like (`consent = none`), else `user`. zoe-auth keeps using it for its own admin API only. No zoe-data code reads it after P3. |
| zoe-data `users.role` mirror (`admin`/`member` only) | `zd/alembic/versions/0001_initial_schema.py:18-21`; `zd/mcp_server.py:1333-1351` | derived the same way; MCP reads `decide` instead (P3). |
| `guest_policy.FIXED_ROLES` / `_canonical_role` / `role_capability_matrix` | `zd/guest_policy.py:124-130, 211-216, 219` | P0: `_canonical_role` reads the resolver (child -> member matrix, admin names unified). P3: deleted; `require_feature_access` becomes `decide`. |
| `manner_block.ADULT_ROLES` / `CHILD_ROLES` / `MINOR_MODES` / `is_adult` | `zd/manner_block.py:54-57, 110-129` | P3: `is_adult` is deleted for permission callers; manner eligibility reads `child_safe_replies`. |
| `auth._ADMIN_ROLES`, `require_admin` | `zd/auth.py:294-313` | P0: the one admin-name set (`permissions_identity.ADMIN_ACCOUNT_ROLES = {admin, family-admin, super_admin}`), imported by every admin set. P3: `require_admin` becomes `require(action)` per 7.12. |
| `household_authority.ROLES` / `resolve_role` | `zd/household_authority.py:43-47, 258-271` | P3: role column replaced by `decide` (open point 6). |
| `os_shadow._roster_role` -> roster `role` | `zd/os_shadow.py:2339-2353, 2356-2376` | P1: roster `role` derived from the template's `consent` (`self` -> adult, `needs_carer` -> child, `none` -> guest) so the kernel's consent code keeps working; P3 removes the kernel's role reads and the roster carries ids and guardians only. |
| `dream_window.ADULT_ROLES`, `memory_curation.ADMIN_ROLES`, `comm_prefs.OWNER_ROLES`, `panel_auth._REFUSED_TOKEN_ROLES`, `portrait`, `mcp_server._ADMIN_ROLES`, `list_sharing._GUEST_ROLES`, inline `role == "admin"` | see register 7.1 | P0: import the one set; P3: `decide`. |

**The child-folded-into-guest fault** (`zd/guest_policy.py:211-216`: any role not in `admin/user/guest` becomes `guest`, so
`child`, `family_member`, `super_admin`, `owner`, `housemate`, `kid`, `teen` get the guest matrix while the kernel treats a child as a
member, `k/capability.py:23`). P0 fixes it under `ZOE_PERMISSIONS=identity`: `_canonical_role` maps the resolver's template to the
matrix row (`Admin` -> `admin`; `Adult`, `Child` -> `user`; `Visitor`, unknown -> `guest`). Until P0's migration exists the resolver
derives the template from today's facts exactly as `_roster_role` does, plus the admin set: admin set and not minor -> Admin;
`ADULT_ROLES` -> Adult; minor mode or `CHILD_ROLES` -> Child; anything else -> Visitor.

---

## 3. Data model

All tables in zoe-data's database, through alembic, TEXT ids and ISO-8601 TEXT timestamps like 0083-0085, SQLite and Postgres both
(the `test_home_devices_postgres` pattern). Current head: `0085_home_devices.py` (revision `"0085"`).

### 3.1 Tables (migration `0086_permissions_store`, P1)

```sql
CREATE TABLE perm_templates (
  id TEXT PRIMARY KEY,                 -- 'tpl_admin', 'tpl_adult', 'tpl_child', 'tpl_visitor', 'tpl_nobody', or 'tpl_<uuid>'
  name TEXT NOT NULL UNIQUE,
  looked_after INTEGER NOT NULL DEFAULT 0,
  consent TEXT NOT NULL CHECK (consent IN ('self','needs_carer','none')),
  child_safe_default INTEGER NOT NULL DEFAULT 0,
  builtin INTEGER NOT NULL DEFAULT 0,
  is_nobody INTEGER NOT NULL DEFAULT 0,
  copied_from TEXT NULL REFERENCES perm_templates(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT NULL
);
CREATE UNIQUE INDEX ux_perm_templates_nobody ON perm_templates(is_nobody) WHERE is_nobody = 1;

CREATE TABLE perm_rules (                 -- template rules AND person rules (one table, subject_kind says which)
  id TEXT PRIMARY KEY,                 -- seed rows keep their seed id ('S-HOME-03'); new rows 'r_<uuid>'
  subject_kind TEXT NOT NULL CHECK (subject_kind IN ('template','person')),
  subject_id TEXT NOT NULL,            -- perm_templates.id or a person_ref
  area TEXT NOT NULL,                  -- closed list (1.3), checked in code
  action TEXT NOT NULL,                -- closed per area, or '*'
  target_kind TEXT NOT NULL CHECK (target_kind IN ('area','kind','room','item')),
  target_id TEXT NULL,                 -- NULL iff target_kind='area'
  scope TEXT NOT NULL CHECK (scope IN ('anywhere','own_room','anyone','household','house','cared_for','own','own_given')),
  answer TEXT NOT NULL CHECK (answer IN ('yes','no','ask')),
  legacy_reason TEXT NULL CHECK (legacy_reason IN ('adults_only','not_owner')),   -- the wire refusal code a seed No keeps
  note TEXT NULL,                      -- seed rows: the disagreement or source it came from (shown in Settings)
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT NULL,
  CHECK ((target_kind = 'area') = (target_id IS NULL))
);
CREATE UNIQUE INDEX ux_perm_rules_key ON perm_rules(subject_kind, subject_id, area, action, target_kind,
                                                    COALESCE(target_id,''), scope, answer);
CREATE INDEX ix_perm_rules_subject ON perm_rules(subject_kind, subject_id);

CREATE TABLE person_permissions (
  person_ref TEXT PRIMARY KEY,         -- account id or 'person:<people.id>'
  template_id TEXT NOT NULL REFERENCES perm_templates(id),
  updated_at TEXT NOT NULL, updated_by TEXT NULL
);
CREATE INDEX ix_person_permissions_template ON person_permissions(template_id);

CREATE TABLE person_switches (
  person_ref TEXT PRIMARY KEY,
  child_safe_replies INTEGER NULL,     -- NULL = the template's default
  updated_at TEXT NOT NULL, updated_by TEXT NULL
);

CREATE TABLE care_links (
  id TEXT PRIMARY KEY,
  carer_ref TEXT NOT NULL,             -- person_ref of the one who looks after
  cared_ref TEXT NOT NULL,             -- person_ref of the one looked after
  see_routines INTEGER NOT NULL DEFAULT 0, see_medicine INTEGER NOT NULL DEFAULT 0,
  tick_ordinary INTEGER NOT NULL DEFAULT 0, tick_medicine INTEGER NOT NULL DEFAULT 0,
  manage_routines INTEGER NOT NULL DEFAULT 0, manage_reminders INTEGER NOT NULL DEFAULT 0,
  manage_calendar INTEGER NOT NULL DEFAULT 0, manage_alarms INTEGER NOT NULL DEFAULT 0,
  manage_memories INTEGER NOT NULL DEFAULT 0, sign_consent INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL CHECK (origin IN ('grant','seed_role')),  -- 'seed_role' = made by 0087 to reproduce "any adult, any child"
  granted_by TEXT NULL, created_at TEXT NOT NULL, expires_at TEXT NULL,
  CHECK (carer_ref <> cared_ref)
);
CREATE UNIQUE INDEX ux_care_links_pair ON care_links(carer_ref, cared_ref);
CREATE INDEX ix_care_links_cared ON care_links(cared_ref);

CREATE TABLE relationship_labels (
  id TEXT PRIMARY KEY,
  from_ref TEXT NOT NULL, to_ref TEXT NOT NULL,
  label TEXT NOT NULL,                 -- closed list (1.1) or free text, max 40 chars
  created_at TEXT NOT NULL, created_by TEXT NULL,
  CHECK (from_ref <> to_ref)
);
CREATE UNIQUE INDEX ux_relationship_labels ON relationship_labels(from_ref, to_ref, label);

CREATE TABLE room_members (
  room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
  person_ref TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (room_id, person_ref)
);
CREATE INDEX ix_room_members_person ON room_members(person_ref);

CREATE TABLE perm_changes (               -- audit: every write, who, before/after (ids and codes only)
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- Postgres: GENERATED BY DEFAULT AS IDENTITY
  at TEXT NOT NULL, by_ref TEXT NOT NULL, kind TEXT NOT NULL, object_id TEXT NOT NULL,
  before_json TEXT NULL, after_json TEXT NULL
);

CREATE TABLE perm_refusals (              -- recent refusals for "allow this from now on"; kept 30 days
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL, person_ref TEXT NULL, area TEXT NOT NULL, action TEXT NOT NULL,
  target_kind TEXT NOT NULL, target_id TEXT NULL, scope TEXT NOT NULL, rule_id TEXT NOT NULL, reason TEXT NOT NULL,
  dismissed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_perm_refusals_at ON perm_refusals(at);
```

`perm_refusals` holds ids and codes only (no words of a request), is a household record about a person, and is erased by that
person's forget (the forget cascade gains a step `perm_refusals`; `perm_changes.by_ref` is kept as an audit of who changed
permissions, owner policy point 10.B).

### 3.2 Seed migration `0087_permissions_seed` (P1)

Inserts, from the checked-in generated file `zd/permissions_seed.json` (section 5):

1. The five built-in templates: Admin (`consent=self`), Adult (`self`), Child (`needs_carer`, `looked_after=1`,
   `child_safe_default=1`), Visitor (`none`), Nobody identified (`none`, `is_nobody=1`).
2. Every seed rule (section 5.3), ids `S-<AREA>-<nn>`, with `legacy_reason` and `note`.
3. `person_permissions` for every account, by the P0 resolver's rule (2.3) read from `auth_users`, `member_modes`; every named guest
   (`people` rows with a learned voice) -> Visitor.
4. `person_switches.child_safe_replies` left NULL (the template default), except an account whose today's facts disagree with its
   template default (e.g. a Child-template person whose `member_modes` is not minor): written explicitly so nothing changes.
5. `care_links`: every `carer_grants` row (rights copied; `role` -> a `relationship_labels` row `parent_of`/`carer_of`/guardian ->
   `parent_of`; `origin='grant'`), plus one `origin='seed_role'` link from every Admin/Adult person to every Child person with
   `manage_routines=1` (reproduces `zd/routines_store.py:653-661, 710-725`) and every other right 0 except where a grant row exists.
   `sign_consent` = 1 where the kernel roster lists the carer as a guardian (today none outside demo data,
   `zd/os_shadow.py:2356-2376` writes no guardians).
6. `perm_rules` item rules from `home_devices` (3.4).

Down-migration drops the rows it inserted (ids are deterministic).

### 3.3 Retirement migration `0088_permissions_retire` (end of P3)

- `carer_grants` -> dropped; the routines store reads `care_links` from P3 (routines step). Kept as a read-only VIEW `carer_grants`
  over `care_links` for the one release between the routines P3 PR and 0088 (so a rollback of that PR still reads it).
- `home_devices.who` -> dropped. `home_devices(entity_id, kind, updated_at)` stays: what a device IS is a fact, not a permission.
- `role_capability_matrix` -> dropped (its routes are deleted in P3 management).
- `routine_steps.by_adult` -> renamed `by_carer` semantics: kept as a column (it records who authored a step, a fact), read by the
  `own_given` scope for steps; no code asks "adult".

### 3.4 `home_devices.who` -> item rules

For each `home_devices` row (`entity_id, kind, who`, `zd/alembic/versions/0085_home_devices.py:34-39`), compared with the kind's
default (`zd/home_devices.py:46`: `light` -> everyone, every other kind -> adults):

| stored `who` | kind default | rules written |
|---|---|---|
| equals default | - | none (the template kind rules already give it) |
| `everyone` | adults | Child, Visitor, Nobody: `home`, each of `on_off`,`adjust`,`mode`, item=`entity_id`, anywhere -> yes |
| `household` | adults | Child: same three -> yes |
| `household` | everyone (a light) | Visitor, Nobody: same three on the item -> no |
| `adults` | everyone (a light) | Child, Visitor, Nobody: same three on the item -> no |

Between P1 and 0088, the device page writes through `permissions_store.set_device_audience(entity_id, who)`, which writes these item
rules AND `home_devices.who` in one transaction, so flag-off main still reads `who`.

### 3.5 The compiled form

`zd/permissions_store.compile() -> dict`, written atomically (unique temp file, fsync, rename, mode 0600; the same helper as
`zd/os_shadow.py:2304-2318` `_roster_put`) to **`permissions.json` beside `people.json`** in the kernel state dir
(`zd/os_shadow.py:222-229`). Not extending `people.json`: the kernel's one roster reader treats any unknown key as least access
(`k/capability.py:54-56`), so new keys there would silently drop every person to guest on a kernel that predates them.

```json
{
  "format": 1,
  "version": "sha256 of the canonical body",
  "compiled_at": "2026-12-06T10:00:00Z",
  "vocabulary": 1,
  "people": {
    "<person_ref>": {
      "template": "tpl_child",
      "consent": "needs_carer",
      "rules": [["S-HOME-07", "home", "on_off", "kind", "heating", "anywhere", "yes", null], ...],
      "person_rules": [["r_9f..", "home", "adjust", "area", null, "anywhere", "yes", null]],
      "rooms": ["room_ari"],
      "cares_for": {"<cared_ref>": ["manage_routines", "tick_ordinary"]}
    }
  },
  "nobody": {"template": "tpl_nobody", "rules": [...]},
  "devices": {"climate.lounge_ac": {"kind": "heating", "room": "room_lounge"}},
  "managers": 2
}
```

Rule tuple: `[id, area, action, target_kind, target_id, scope, answer, legacy_reason]`. `decide` builds, once per file version, a
dict `(person, area, action) -> candidates sorted by specificity` (plus the `*` bucket). Size: a household of 8 people, 5 templates,
about 400 seed rows and 50 devices compiles to about 60 KB.

**Refresh.** Every store write ends with `compile()` + atomic write, inside the request (budget 50 ms). The kernel reads the file the
way it reads the roster: one `stat` per ask under the lock, re-reading only when `(inode, size, mtime_ns)` changed (the
`roster_identity` / `sync_roster` pattern, `labs/zoe-os/shadow_daemon.py:224-240, 340-346`). So a change applies on the **next ask**
(well under a second). A file that is missing or unreadable keeps the last good rules (`kept`), exactly as the roster does; a kernel
that has never read one refuses every ask an area routes to the table (`rules_unavailable`, wire code `not_owner`) - fail closed.
The service also rewrites the file at start-up and from the existing roster rewrite path (`zd/os_shadow.py:2456` `_roster_wanted`) so
the roster and the rules are never from different moments for longer than one rewrite.

---

## 4. The one decision function

### 4.1 Where and what

`labs/zoe-os/zoe_os/permissions.py` - one stdlib-only module with **no imports from the rest of the kernel** (so production can load
the identical file). Contents: the vocabulary (1.3, 1.4, 1.5 as data), the floors, `load(path) -> Compiled`, `decide`, and
`verb_ask(area, verb, ...) -> Ask` (the verb table of 1.4).

```python
@dataclass(frozen=True)
class Ask:
    area: str                    # closed list
    action: str                  # closed per area
    target: str | None = None    # the thing's id (item); for home the entity id
    kind: str | None = None      # home: the device kind (from DOMAIN_KIND / home_devices); routines tick: "medicine" | "ordinary"
    room: str | None = None      # home: the device's room (from compiled devices if not given)
    owner: str | None = None     # data areas: whose thing; None = the house's
    visibility: str = "private"  # "household" | "private"
    given: bool = False          # set up for the owner by someone else

@dataclass(frozen=True)
class Verdict:
    allowed: bool
    rule: str                    # the deciding rule id: "S-HOME-07", "r_9f..", "floor:F3", "floor:strength", "default:no_rule"
    reason: str                  # closed: "allowed" | "rule_no" | "no_rule" | "floor_stop" | "floor_own_forget"
                                 #  | "floor_unrecognised" | "floor_strength" | "unknown_person" | "rules_unavailable" | "ask_not_built"
    wire: str | None             # the refusal code on the wire: legacy_reason of the rule, else "not_owner" / "unknown_person"

def decide(rules: Compiled, who: Who, ask: Ask) -> Verdict: ...
```

### 4.2 Production when the kernel cannot be reached

`zd/permissions_local.py` loads `labs/zoe-os/zoe_os/permissions.py` by path (`importlib.util.spec_from_file_location`, path resolved
from the repository root the deploy installs) and reads the **same `permissions.json`**, re-stat per call. No hand-written mirror:
`RESTRICTED_MAY`, `QUIET_FREE`, `CLOSE_FREE`, `open_to`, `restricted_may`, `fits`, `DOMAIN_KIND` in `zd/action_doors.py:131-202` are
deleted in P2 (`DOMAIN_KIND`/`fits` move into `permissions.py` as vocabulary: what an entity domain IS). A contract test asserts
`permissions_local` loaded that exact file (module `__file__` equality) and that no zoe-data module defines any of the deleted
names. Floors apply identically because they are in the same function. The one difference kept: an `open` with the kernel
unreachable is refused (section 0, a recording guarantee).

### 4.3 Performance

Budget: the live ask is 150 ms end to end (`zd/os_shadow.py:1246` `ASK_DEADLINE_S`); today's median round trip is 2-4 ms (lists
rehearsal p50 5.9 ms, p95 11.0 ms). `decide` itself: dict lookup + at most a few dozen candidates -> target **p99 < 0.2 ms** in
`labs/zoe-os/bench_kernel.py` (new case `permissions_decide`, 10 000 asks over the seed). File reload: only on change, < 5 ms. Store
write + compile: < 50 ms. A bench result over budget fails the P1 PR.

### 4.4 How a door calls it

The kernel's `Area.decide` stays the door's single call; each area's table function is replaced by one generic adapter.

**Home, before** (`k/home_door.py:147-158`):

```python
def decide(people, verb, actor, *, via=None, owner=None, visibility=PRIVATE, target=None):
    panel = via == PANEL
    who = None if panel else people.get(actor)
    if not panel and who is None:
        return Decision(False, UNKNOWN_PERSON)
    if who is not None and who.role == ADULT:
        return Decision(True)
    level = HOUSEHOLD if who is not None and who.role == CHILD else GUEST_LEVEL
    return Decision(True) if restricted_may(verb, None if panel else actor, target, level) else Decision(False, ADULTS_ONLY)
```

**Home, after:**

```python
def decide(people, verb, actor, *, via=None, owner=None, visibility=PRIVATE, target=None, strength="none"):
    who = permissions.who_of(people, actor, via, strength)          # F6: off the roster -> unknown_person verdict
    ask = permissions.verb_ask("home", verb, target=target)         # verb -> action, kind via fits/DOMAIN_KIND, room
    v = permissions.decide(RULES(), who, ask)                       # RULES(): the door's loaded permissions.json
    return Decision(v.allowed, v.wire, rule=v.rule)
```

**Reminders, before** (`k/remind_door.py:38-56`): owner / visibility branches on `who.role == ADULT` and `whom.role == CHILD`.

**Reminders, after:**

```python
def decide(people, verb, actor, *, via=None, owner=None, visibility=PRIVATE, strength="none"):
    who = permissions.who_of(people, actor, via, strength)
    ask = permissions.verb_ask("reminders", verb, owner=owner, visibility=visibility)
    v = permissions.decide(RULES(), who, ask)
    return Decision(v.allowed, v.wire, rule=v.rule)
```

Every area's `decide` becomes this one function (`permissions.area_decide(area_name)`), so P3 deletes each `*_door.py` table body
and keeps only the `Area(...)` declaration (name, verbs, target key, flags). `Decision` gains an optional `rule` field; the refusal
event payload gains `rule` (a closed id, no text). Wire change: `door_ask` gains two optional fields, `strength` (closed values, default `none`
= today's panel / roster behaviour) and `table` (true only when the area is listed in `ZOE_PERMISSIONS`; absent = the legacy table
decides, so the kernel needs no flag of its own); `k/wire.py` and `zd/kernel_door.py` send them. `zd/kernel_door.py` passes the resolver's
strength (2.2).

Production call sites outside the kernel (REST reads, the matrix, require_admin) call
`permissions_local.require(who, area, action, **ask)` which raises the area's existing HTTP error with the refusal wording of 9.4.

---

## 5. Seed templates = today

### 5.1 Method (mechanical)

1. **Enumerate the cases.** `tools/permissions/truth_table.py` (new, P1) builds every case from the code's own constants, not by
   hand: for each kernel area, every verb in `Area.verbs`; for every person kind (Admin, Adult, Child, Visitor on the roster, named
   guest, nobody identified at the panel, an id off the roster); for each owner relation (own, own given, a looked-after person's
   with and without a care link, another member's, the house's); each visibility (household, private); for home, every kind x
   every entity domain in `DOMAIN_KIND` plus `switch.*` x every stored `who` x room membership (member / not); every strength.
   About 41 000 cases.
2. **Today's answer for each case** is computed by running BOTH of today's deciders and taking the conjunction: the kernel table
   (`k/<area>.decide` with a roster built from the person kind) AND the production check that guards the same act (the functions
   cited in 5.2). The conjunction is exactly what the household gets once that area's kernel flag is on (production checks first,
   then asks the kernel); where an area's kernel flag is off live, the conjunction is "the stricter" of the two, as the owner asked.
3. **Fit seed rules** to the answers: one template rule per (template, area, action, scope, kind) cell, written explicitly as yes or no
   (a No keeps today's wire code in `legacy_reason`), plus item rules for home devices (3.4). Cells where the conjunction differs from
   EITHER side today are written with a `note` naming the disagreement id (5.2), so Settings shows "this was stricter in one place
   than the other; chose the stricter".
4. **Verify**: `decide(seed, case)` must equal step 2's answer for every case. Any mismatch fails generation. The generator writes
   `zd/permissions_seed.json` (checked in, deterministic order) and `zd/tests/fixtures/permissions_truth_table.json.gz` (checked in,
   the expected answers).

### 5.2 Kernel / production disagreements today

"Stricter" = the side that refuses more. The seed takes the conjunction (the stricter answer) in every row.

| id | case | kernel | production | stricter |
|---|---|---|---|---|
| D1 | A child renames / deletes / shares a list the house owns (panel-made) | refuses `adults_only` (`k/lists.py:40-42`) | any signed-in member (`zd/routers/lists.py:105-111`, `panel_principal.SHARED_OWNER_IDS`) | kernel |
| D2 | An adult renames / deletes another member's household list | allows any adult (`k/lists.py:40`) | owner only unless a shared-owner list (`zd/routers/lists.py:111`) | production |
| D3 | A signed-in guest-role account writes items or owns a list | allows a roster guest (`k/lists.py:36-39`) | guest owns nothing, no item writes (`zd/routers/lists.py:41-44, 98-102`; matrix `zd/guest_policy.py:163-166`) | production |
| D4 | A child edits / deletes another member's household reminder | `adults_only` (`k/remind_door.py:52-56`) | anyone who sees it (`zd/reminder_service.py:436, 452`; `zd/routers/reminders.py:139`) | kernel |
| D5 | Someone not the owner marks a household reminder done or snoozes it | allows anyone and the panel (`k/remind_door.py:54-55`) | owner only (`zd/reminder_service.py:439, 455-456`) | production |
| D6 | An adult changes a child's private reminder | allows (`k/remind_door.py:47-50`) | not visible: 404 (`zd/reminder_service.py:445`) | production |
| D7 | A child edits / deletes another member's household event | `adults_only` (`k/calendar_door.py:57-61`) | any member, family or own (`zd/routers/calendar.py:346, 171-187`) | kernel |
| D8 | An adult changes a child's private event | allows (`k/calendar_door.py:50-53`) | not visible (`zd/routers/calendar.py:55`) | production |
| D9 | An adult edits / deletes another member's household note | allows (`k/notes_door.py:58-59`, documented as a ceiling `:28-29`) | author only (`zd/routers/notes.py:192, 254`) | production |
| D10 | An adult edits a child's alarm | allows (`k/alarm_door.py:52-54`) | owner only (`zd/alarms.py:224-227`) | production |
| D11 | A member silences another member's personal alarm from their own phone | allows (`k/alarm_door.py:46-47`) | owner or the panel only (`zd/alarms.py:230-232`) | production |
| D12 | A household alarm changed by a guest id that is not on the roster | `unknown_person` (`k/alarm_door.py:44-45`) | any truthy user id (`zd/alarms.py:225-226`) | kernel |
| D13 | A child corrects or forgets their own memory | allows (`k/memory_door.py:58-59`) | refused "That's one for a grown-up to change." (`zd/memories_voice.py:589, 593-626`; screen `zd/routers/memories.py:352`) | production (forget: superseded by F5) |
| D14 | The subject changes or forgets a curated row (added by a carer) | allows (`k/memory_door.py:58`) | locked (`zd/memory_space.py:478-500, 527, 659`; `zd/memory_authority.py:522-524`) | production |
| D15 | A plain adult changes another member's private memory | allows any adult (`k/memory_door.py:63-64`) | `role == "admin"` only (`zd/routers/memories.py:251-253`) or an adult admin curator (`zd/memory_curation.py:136-137`) | production |
| D16 | A child changes a household-shared memory row | allows (`k/memory_door.py:67`) | refused (`zd/memories_voice.py:614-616`) | production |
| D17 | Who is an admin, inside production | - | `"admin"` only (`zd/routers/memories.py:251`, `zd/mcp_server.py:1273`, `zd/routers/system.py:642-700`, `zd/routers/proactive.py:48, 97`, `ui/settings.html:615`, `ui/touch/home.html:2200`); `admin`+`family-admin` (`zd/auth.py:294`, `zd/memory_curation.py:68`, `zd/comm_prefs.py:41`); `admin`+`owner` (`zd/dream_window.py:39`); zoe-auth privileged `admin`+`super_admin` (`services/zoe-auth/api/admin.py:39`) | P0 unifies (2.3); seed uses the union for Admin |
| D18 | A child changes / deletes a household routine | `adults_only` (`k/routines_door.py:88-89`) | management path agrees (`zd/routines_store.py:676-680`) but legacy `can_edit` lets any member (`zd/routines_store.py:444-449`) | kernel |
| D19 | A child creates a household routine | allows (`k/routines_door.py:88`) | `adults_only` (`zd/routines_store.py:755-757`) | production |
| D20 | A given routine changed by its subject whose kind is unknown | refuses only `role == child` (`k/routines_door.py:84`) | refuses unless positively adult (`zd/routines_store.py:674-675`) | production |
| D21 | A carer or member ticks a medicine line | allows a guardian and anyone recognised (`k/routines_door.py:92-95`) | only with `tick_medicine` (default off) or the verified subject (`zd/routines_store.py:1341-1360, 452-457`) | production |
| D22 | A named-guest carer with a grant ticks an ordinary line | objects (guest, `k/routines_door.py:94`) | allows by grant (`zd/routines_store.py:1355-1358`) | kernel, but RESOLVED by the care link: an explicit care right is person-level data and beats the template default (S-RTN-11). No behaviour change. |
| D23 | A private routine edited by its creator who is not an adult setting up a child's | refuses (`k/routines_door.py:96-98`) | creator may edit (`zd/routines_store.py:449`) | kernel |
| D24 | A visitor or the bare panel announces / rings on the panels | allows (`k/messages_door.py:43-44`) | refuses an unidentified caller (`zd/intercom.py:58, 201-202`) | production |
| D25 | A child starts a drop-in | no rule | becomes a ring (`zd/intercom.py:221-224`) | production (new verb `send.drop_in`) |
| D26 | Home, kernel unreachable, child, device for `household` | (n/a) | held to guest level (`zd/action_doors.py:378-379` with default level `:194`) vs the kernel's household level (`k/home_door.py:157`) | production. RESOLVED BY DESIGN: the fallback reads the same rules (4.2), so the child gets the same answer up or down. Listed in the ON diff (5.5). |
| D27 | Home, kernel unreachable, full adult, a secure verb | (n/a) | refused `unavailable` (`zd/action_doors.py:375-377`; `zd/home_devices.py:224-229`) | production; kept as a recording guarantee (section 0), not a permission |
| D28 | Who is "full" for home | roster role adult (`k/home_door.py:155`) | `manner_block.is_adult` + session / verified voice / PIN not for secure (`zd/home_opening.py:270-316`) | production; RESOLVED by strength (F4, 2.2) |
| D29 | Home, kernel unreachable, an id off the roster | `unknown_person` (`k/home_door.py:153-154`) | treated as guest level (`zd/action_doors.py:378`) | kernel |
| D30 | Quiet commands for an id off the roster | `unknown_person` (`k/home_door.py:153-154`) | made first, told after (`zd/action_doors.py:208, 370-371`) | production looser; RESOLVED by F3 (stop works for everyone) |
| D31 | Home with `ZOE_OS_HOME` off (the default; switched on live 2026-12-06) | n/a | only `home_opening.refused`; plugs, heating, adults-only lights open to children, visitors, the panel (`zd/home_control.py:104-110`) | kernel table |
| D32 | Room create / edit / delete / devices | adult (flag on) | any member when `ZOE_OS_HOME` is off (`zd/routers/rooms.py:290-304`) | kernel-on rule (adult) |
| D33 | A signed-in child against the role matrix | a household member (`k/capability.py:23`) | folded to guest (`zd/guest_policy.py:211-216`) | P0 FIXES (the owner-approved step 0), not seeded |
| D34 | Telegram / internal-token callers | n/a | role forced to `"user"` whoever the person is (`zd/auth.py:507-515`): a child on Telegram gets the member matrix | P0 resolves the real person (strength `claimed`) |
| D35 | Dream window, `family-admin` | n/a | route lets `family-admin` in (`zd/routers/stubs.py:131`) but `may_change` refuses it (`zd/dream_window.py:39, 155-159`; `stubs.py:126` reports `can_change=False`) | P0 unifies |
| D36 | MCP tools acting for another user | n/a | admin = `{"admin"}` read from the `users` mirror, which says `member` for everyone (`zd/mcp_server.py:1273, 1333-1351, 1398-1415`) | P0 unifies; P3 `decide` |
| D37 | Contacts | `k/people_door.py:53-71` | production's per-row rule was not compared in this audit (28 `require_feature_access` sites in `zd/routers/people.py`) | open point 7: the P1 generator computes it; until then the seed uses the kernel table |

### 5.3 The seed rows

Each row expands to one `perm_rules` row per template column with id `<row id>/<template>` (e.g. `S-REM-04/child`). `Y` = yes,
`N` = no (explicit, wire code in brackets: `ao` = `adults_only`, `no` = `not_owner`), `-` = no rule written (falls to `no_rule`, or
the row does not apply). Target is `area` unless stated. "Nobody" = the Nobody-identified template. All home rows are scope
`anywhere`; P2 adds `own_room` only through Settings.

**Home** (`k/home_door.py`, `zd/home_devices.py:46`; the `who` of each stored device becomes item rules per 3.4, ids `S-HOME-D-<n>`)

| id | action | target | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-HOME-01 | `*` | area | Y | Y | N (ao) | N (ao) | N (ao) | full adult `k/home_door.py:155-156`; everyone else restricted `:157-158`; D28, D31 |
| S-HOME-02 | `on_off` | kind light | - | - | Y | Y | Y | default `everyone` for lights `zd/home_devices.py:46` |
| S-HOME-03 | `adjust` | kind light | - | - | Y | Y | Y | same (brightness is `set` today) |
| S-HOME-04 | `run_scene` | kind light (a lights-only scene) | - | - | Y | Y | Y | `scene.lights.<who>` decided per touched light (`zd/action_doors.py:264-284`) |

Stop, quieter, close: F3. Open: F4 then S-HOME-01. `manage_devices` (home device facts, rooms): S-HOME-01 (Admin, Adult) - D32.
`fits` / `DOMAIN_KIND` / `ASSIGNABLE_DOMAINS` (`k/home_door.py:101-105, 138-144`) become vocabulary: an entity's kind comes from its
domain or, for `switch.*` / `input_boolean.*`, from `home_devices.kind`; an id whose domain is in neither is kind `unknown`, which
no seed rule names, so only `*` rules (S-HOME-01) reach it.

**Lists** (`k/lists.py:29-42`; `zd/routers/lists.py:41-111`; matrix `zd/guest_policy.py:163-166`)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-LIST-01 | `*` | own | Y | Y | Y | N (no) | - | D3 |
| S-LIST-02 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | private: owner only `k/lists.py:36-37` |
| S-LIST-03 | `see` | household | Y | Y | Y | Y | Y | guest sees family lists `zd/routers/lists.py:41-44` |
| S-LIST-04 | `see` | house | Y | Y | Y | Y | Y | same |
| S-LIST-05 | `add` | house | Y | Y | Y | N (no) | Y | panel creates for the house; D3 |
| S-LIST-06 | `add_to`, `edit_entries`, `tick` | household | Y | Y | Y | N (no) | Y | `k/lists.py:38-39`; `zd/routers/lists.py:98-102`; D3 |
| S-LIST-07 | `add_to`, `edit_entries`, `tick` | house | Y | Y | Y | N (no) | Y | same |
| S-LIST-08 | `change`, `delete`, `share` | household | N (no) | N (no) | N (ao) | N (ao) | N (ao) | D2 |
| S-LIST-09 | `change`, `delete`, `share` | house | Y | Y | N (ao) | N (ao) | N (ao) | D1 |

**Reminders** (`k/remind_door.py:38-56`; `zd/reminder_service.py:435-456`; matrix `zd/guest_policy.py:167-170`)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-REM-01 | `*` | own | Y | Y | Y | N (no) | - | matrix: guest cannot create |
| S-REM-02 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/remind_door.py:47-51` |
| S-REM-03 | `see` | household | Y | Y | Y | Y | Y | `zd/reminder_service.py:445` |
| S-REM-04 | `change`, `delete` | household | Y | Y | N (ao) | N (ao) | N (ao) | D4 |
| S-REM-05 | `tick`, `snooze` | household | N (no) | N (no) | N (no) | N (no) | N (no) | D5 |
| S-REM-06 | `*` | house | Y | Y | N (ao) | N (ao) | N (ao) | kernel `:52-56`; panel cannot create (matrix) |
| S-REM-07 | `add`, `change`, `delete`, `tick`, `snooze` | cared_for | Y | Y | - | - | - | D6: inert today because no seed care link carries `manage_reminders`; ticking that right on a link turns it on |

**Calendar** (`k/calendar_door.py:41-61`; `zd/routers/calendar.py:55, 171-187, 346, 450`; matrix `:161`)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-CAL-01 | `*` | own | Y | Y | Y | N (no) | - | matrix: guest cannot create |
| S-CAL-02 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/calendar_door.py:50-54` |
| S-CAL-03 | `see` | household | Y | Y | Y | Y | Y | `zd/routers/calendar.py:55` (busy shows as busy: a read shape, stays in production) |
| S-CAL-04 | `see`, `add` | house | Y | Y | Y | N (no) / see Y | Y | `k/calendar_door.py:55-56`; panel writes household events `zd/routers/calendar.py:183-185` |
| S-CAL-05 | `change`, `delete` | household | Y | Y | N (ao) | N (ao) | N (ao) | D7 |
| S-CAL-06 | `change`, `delete` | house | Y | Y | N (ao) | N (ao) | Y | `k/calendar_door.py:59-60` |
| S-CAL-07 | `add`, `change`, `delete` | cared_for | Y | Y | - | - | - | D8: inert (no seed link has `manage_calendar`) |

(S-CAL-04 is written as two rows: `see` Y for every column; `add` Y for Admin, Adult, Child, Nobody and N (no) for Visitor.)

**Notes** (`k/notes_door.py:44-60`; `zd/routers/notes.py:192, 254`; matrix `:173`) and **Journal** (`k/notes_door.py:63-70`; matrix `:175`)

| id | area | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|---|
| S-NOTE-01 | notes | `*` | own | Y | Y | Y | N (no) | - | matrix |
| S-NOTE-02 | notes | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/notes_door.py:54-57` |
| S-NOTE-03 | notes | `see` | household | Y | Y | Y | N (no) | N (no) | matrix pages `notes: False` for guest |
| S-NOTE-04 | notes | `change`, `delete` | household | N (no) | N (no) | N (ao) | N (ao) | N (no) | D9 |
| S-JRN-01 | journal | `*` | own | Y | Y | Y | N (no) | - | `k/notes_door.py:70`; matrix |
| S-JRN-02 | journal | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | journal is never the house's `k/notes_door.py:63-65` |

**People / contacts** (`k/people_door.py:53-71`; matrix `:172`; D37)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-PPL-01 | `*` | own | Y | Y | Y | N (no) | - | matrix |
| S-PPL-02 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `:63-64` |
| S-PPL-03 | `see`, `add` | household | Y | Y | Y | N (no) | Y (`add`) / N (no) (`see`) | `:65-66`; pages `people: False` for guest |
| S-PPL-04 | `change`, `delete` | household | Y | Y | Y | N (no) | N (no) | `:67-71` (`HOUSEHOLD_CHANGE_ADULTS_ONLY = False`) |

**Alarms** and **timers** (`k/alarm_door.py:39-55`; `zd/alarms.py:214-232`). Each row is written for area `alarms` and `timers`.

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-ALM-01 | `*` | own | Y | Y | Y | Y | - | both sides |
| S-ALM-02 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/alarm_door.py:55` |
| S-ALM-03 | `*` | house | Y | Y | Y | Y | Y | the house's clock; D12 (F6 removes off-roster ids) |
| S-ALM-04 | `*` | household | Y | Y | Y | Y | Y | same |
| S-ALM-05 | `see` | anyone | N (no) | N (no) | N (no) | N (no) | Y | the panel sees all, personal ones masked (`zd/alarms.py:220-221, 254-255`; masking stays) |
| S-ALM-06 | `stop` | anyone | N (no) | N (no) | N (no) | N (no) | - | D11: silencing another's personal alarm from elsewhere. F3 covers the panel and the owner |
| S-ALM-07 | `add`, `change`, `delete` | cared_for | Y | Y | - | - | - | D10: inert (no seed link has `manage_alarms`) |

**Memory** (`k/memory_door.py:51-67`; `zd/routers/memories.py:251-262, 335, 352`; `zd/memories_voice.py:589-626`;
`zd/memory_space.py:78-83, 478-603`; `zd/memory_curation.py:120-177`; matrix `:177` guest all false)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-MEM-01 | `see`, `add` | own | Y | Y | Y | N (no) | N (no) | P0 lets a child read their own (D33); guests never get memory |
| S-MEM-02 | `change`, `approve` | own | Y | Y | N (ao) | N (no) | N (no) | D13 |
| S-MEM-03 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/memory_door.py:63-64` narrowed by D15 |
| S-MEM-04 | `add`, `change`, `approve`, `forget` | anyone | Y | - | - | - | - | admin review / guardian forget `zd/routers/memories.py:251-262`; curation `zd/memory_curation.py:136-137, 163-177` (the target's category opt-ins stay a consent check in `memory_curation`) |
| S-MEM-05 | `change`, `approve` | household | Y | Y | N (ao) | N (no) | N (no) | D16 |
| S-MEM-06 | `add`, `change`, `approve`, `forget` | cared_for | Y | Y | - | - | - | inert (no seed link has `manage_memories`); the carer path of the 4.0 prompt |
| S-MEM-07 | `change`, `forget` | own_given | Y | Y | N (no) | N (no) | - | D14. Adults: the curated lock is decided by their own category opt-in (`zd/memory_curation.py:589-620`), a consent check that stays; children: locked. Refusal wording stays "A grown-up added this one ..." (409) |

Own forget: F5 (a deliberate change from today for a child, owner floor 5; listed in 5.5).

**Messages** (`k/messages_door.py:36-51`; `zd/intercom.py:58, 201-224`)

| id | action | scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-MSG-01 | `send_panels` | anywhere | Y | Y | Y | N (no) | N (no) | D24 |
| S-MSG-02 | `drop_in` | anywhere | Y | Y | N (ao) | N (no) | N (no) | D25 (production turns a refused drop-in into a ring, unchanged) |
| S-MSG-03 | `send_member` | own | Y | Y | Y | Y | N (no) | `k/messages_door.py:49-50` |
| S-MSG-04 | `send_member` | anyone | Y | Y | N (ao) | N (ao) | N (no) | `:47-51` |
| S-MSG-05 | `send_outside` | anywhere | Y | Y | N (ao) | N (ao) | N (no) | `:47-51`; never sent unrecorded (section 0) |

**Music, lookups** (`k/music_door.py:28-34`; `k/lookups_door.py:27-32`)

| id | area | action | Admin | Adult | Child | Visitor | Nobody |
|---|---|---|---|---|---|---|---|
| S-MUS-01 | music | `*` | Y | Y | Y | Y | Y |
| S-LKP-01 | lookups | `use` | Y | Y | Y | Y | Y |

**Routines** (`k/routines_door.py:71-98`; `zd/routines_store.py:437-460, 653-787, 917-922, 1341-1360`)

| id | action | target / scope | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|---|
| S-RTN-01 | `*` | own | Y | Y | Y | N (no) | - | guest owns nothing `zd/routines_store.py:472-473` |
| S-RTN-02 | `edit_entries`, `delete` | own_given | Y | Y | N (ao) | N (no) | - | `k/routines_door.py:84-85`; D20 |
| S-RTN-03 | `add_to` | own_given | Y | Y | Y | N (no) | - | owner decision 2026-11-30, `k/routines_door.py:56-58` |
| S-RTN-04 | `*` | anyone | N (no) | N (no) | N (no) | N (no) | N (no) | `k/routines_door.py:98`; D23 |
| S-RTN-05 | `see` | household | Y | Y | Y | Y | Y | `zd/routines_store.py:437-441` |
| S-RTN-06 | `add` | household | Y | Y | N (ao) | N (no) | N (no) | D19 |
| S-RTN-07 | `edit_entries`, `delete` | household | Y | Y | N (ao) | N (no) | N (no) | D18 |
| S-RTN-08 | `add_to` | household | Y | Y | Y | N (no) | N (no) | `k/routines_door.py:88`; `zd/routines_store.py:776-787` |
| S-RTN-09 | `tick`, `snooze` | household | Y | Y | Y | Y | Y | the fridge rule `k/routines_door.py:80`; `zd/routines_store.py:458-459` |
| S-RTN-10 | `tick`, `snooze` | anyone | Y | Y | Y | N (no) | N (no) | anyone recognised `k/routines_door.py:94-95`; `zd/routines_store.py:1358-1360` |
| S-RTN-11 | `see`, `tick` | cared_for | Y | Y | Y | Y | - | care rights `see_routines`, `tick_ordinary` (D22) |
| S-RTN-12 | `add`, `add_to`, `edit_entries`, `delete`, `pause` | cared_for | Y | Y | - | - | - | `manage_routines` (seed_role links: "an adult manages a child's routine" `zd/routines_store.py:653-661`) |
| S-RTN-13 | `pause` | anyone | Y | Y | Y | N (no) | N (no) | `k/routines_door.py:81-82`; `zd/routines_store.py:917-922` |
| S-RTN-14 | `tick` | kind medicine, anyone | N (no) | N (no) | N (no) | N (no) | N (no) | D21 |
| S-RTN-15 | `tick` | kind medicine, own | Y | Y | Y | - | - | the subject; production keeps its verified-subject check (register R-RTN-14) |
| S-RTN-16 | `tick` | kind medicine, cared_for | Y | Y | Y | Y | - | care right `tick_medicine` (default off) |

**Household management** (section 1.3; register 7.12)

| id | action | Admin | Adult | Child | Visitor | Nobody | source |
|---|---|---|---|---|---|---|---|
| S-HH-01 | `manage_permissions` | Y | - | - | - | - | new (F1, F2) |
| S-HH-02 | `manage_people` | Y | - | - | - | - | `require_admin` (`zd/auth.py:310-313`) |
| S-HH-03 | `manage_devices` | Y | - | - | - | - | same |
| S-HH-04 | `manage_household` | Y | - | - | - | - | same; dream window `zd/dream_window.py:155-159` |
| S-HH-05 | `review_assistant` | Y | - | - | - | - | same |
| S-HH-06 | `operate_system` | Y | - | - | - | - | same |

**Consent** is not a rule: the template's `consent` field (Admin, Adult `self`; Child `needs_carer`; Visitor, Nobody `none`) reproduces
`k/capability.py:136-141`; `sign_consent` on a care link replaces "one of their guardians, a stated adult".

### 5.4 Acceptance of the seed

1. **Generated truth table** (P1): `decide(seed, case) == conjunction(kernel, production)` for every case (5.1 step 4). Part of the
   `validate` gate (`ci_safe`, offline, no database: the production checks are called as pure functions or with the store stubbed).
2. **Flag OFF**: the nine recorded same-as-main fixture sets pass unchanged (`zd/tests/fixtures/{actions,alarms_timers,calendar,
   lists_entry_points,memory,notes_journal,people,reminders,routines}_as_on_main.json`: 113, 57, 59, 25, 32, 44, 37 and 49
   cases, and the memory set's 853 entries and 219 scenarios), and `test_os_shadow_contract.py` passes. No test file is edited in P1.
3. **Flag ON** (per area as it joins the flag): the same fixtures run with the area in `ZOE_PERMISSIONS`; every case whose answer
   changes must appear in the reviewed diff table below, and nothing else. The diff is generated
   (`tools/permissions/truth_table.py --diff-vs-main`) and pasted into the area's PR.

### 5.5 Expected ON diff (versus live `main`, where most kernel flags are off)

Each is a known, intended change. Every one is visible as a seed row and editable.

| change | why | seed row / floor |
|---|---|---|
| A child can no longer rename / delete a house list (already true live: lists are on the kernel) | D1 | S-LIST-09 |
| A child can no longer change another member's household reminder / event | D4, D7 (kernel flags off live) | S-REM-04, S-CAL-05 |
| A child can no longer edit a household routine through the legacy entry points | D18 | S-RTN-07 |
| A routine's non-adult creator can no longer edit a private routine set up for someone else | D23 | S-RTN-04 |
| Plugs, heating, media and adults-only lights refuse children, visitors and the panel unless the device or a rule allows | D31 (only where `ZOE_OS_HOME` is off; on live since 2026-12-06, so already true there) | S-HOME-01 + item rules |
| Room edits need an adult | D32 | S-HOME-01 |
| A household alarm cannot be changed by an id off the roster | D12 | F6 |
| A child CAN forget their own memories | owner floor 5 | F5 |
| With the kernel unreachable, a child gets the same home answer as with it up | D26 | 4.2 |
| Unlocking by Telegram or the text chat is refused | strength `claimed` < `voice` | F4 (open point 3) |

---

## 6. Flag and rollout

### 6.1 The flag

`ZOE_PERMISSIONS` - registered in `zd/flag_registry.py` as
`_f("ZOE_PERMISSIONS", "list", "", allowed=PERMISSION_AREAS, doc="docs/architecture/permissions-settings.md", note="areas decided by
the permissions table; empty = main")`, read only through `typed_env.flag`, synced with `python3 tools/audit/flag_inventory.py
--sync-registry`. Elements (closed): `identity` (P0's one resolver), `compare` (log-only: decide by the table beside the legacy code
for every area NOT listed, log `PERMISSIONS_COMPARE area action legacy=.. table=.. rule=..` with codes only, act on legacy), and the
areas `home`, `lists`, `reminders`, `calendar`, `notes`, `journal`, `people`, `alarms`, `timers`, `memory`, `messages`, `music`,
`lookups`, `routines`, `household`.

- **Empty (default) = `main` exactly**: one `typed_env.flag` read per decision point, nothing else runs (no file read, no import of
  `permissions_local`). Pinned by `zd/tests/test_permissions_flag_off.py` (monkeypatched loader that raises if touched).
- The table works whether or not the area's kernel flag (`ZOE_OS_<AREA>`) is on: with the kernel area off, production decides from
  the compiled file locally; with it on, the kernel decides from the same file and production's local check is the fallback. The
  kernel areas' own flags keep meaning "who records".
- The kernel side needs no flag: a door is handed `strength` and the compiled file only when production asks with the area listed;
  without it the kernel uses its legacy table (kept until that area's P3 PR deletes it).

### 6.2 Pull requests

Every PR: a draft on its own workstream branch from fresh `origin/main` (`feature/permissions-<step>`), cross-vendor review
(`scripts/maintenance/cross_review.sh`) before ready, deterministic gate green, every thread resolved. Size: the hard limit is 30 files
/ 1 000 lines, warn at 10 / 400; `oversized-ok` only for a single-area PR that cannot split. Any PR touching the voice path
(`zd/routers/voice_tts.py`, `zd/kernel_door.py`, `zd/action_doors.py`, `zd/home_opening.py`, any zoe-data module) is replay-gated
against the real-voice corpus under the harness lock before merge and deploy. Rehearsals run by day, never inside the night window
(`scripts/landing/night_busy.sh voice|deploy|test`).

**P0 - one vocabulary; child-as-guest; admin-name misses** (small, first)

- Files: new `zd/permissions_identity.py` (resolver `who()`, `ADMIN_ACCOUNT_ROLES`, `template_of(account facts)` per 2.3);
  `zd/guest_policy.py` (`_canonical_role` via the resolver when `identity` is listed), `zd/auth.py` (`_ADMIN_ROLES` imports the one set;
  PIN-minted sessions carry `origin=pin`; the internal-token override resolves the real account role, D34), `zd/dream_window.py`,
  `zd/memory_curation.py`, `zd/comm_prefs.py`, `zd/routers/portrait.py`, `zd/routers/panel_auth.py:123`, `zd/mcp_server.py:1273`,
  `zd/routers/memories.py:251`, `zd/routers/system.py:642-700, 965`, `zd/routers/proactive.py:48, 97`, `zd/main.py:2790`,
  `zd/manner_block.py` (ADULT_ROLES gains `super_admin`, `owner` only via the resolver), `zd/flag_registry.py`; UI
  `ui/settings.html:615`, `ui/touch/home.html:2200` read `GET /api/permissions/me` `manages` instead of `role === 'admin'` (falls back
  to today's check when the endpoint answers 404, i.e. flag off).
- Every changed admin check reads `permissions_identity.is_admin_account(role)` only when `identity` is listed; otherwise the old
  literal (one flag read).
- Tests: `zd/tests/test_permissions_identity.py` (each vocabulary of 7.1 maps as 2.3 says; a `child` account gets the `user` matrix; a
  `super_admin` passes `require_admin`; `family-admin` passes `dream_window.may_change`); flag-off test asserting the old literals.
- Rehearsal: on the live box with the demo people (`demo-roles.json`), run the P0 checklist (child signs in on a phone: lists,
  reminders, calendar, own memories readable; an admin-named `super_admin` demo account reaches Settings > Admin). Switch-on: add
  `identity` to `ZOE_PERMISSIONS` in `zd/.env`, restart zoe-data, re-run the checklist on real accounts. Rollback: remove the element.

**P1a - the decision function, vocabulary, compiled format, generator (labs only, nothing wired)**

- Files: `k/permissions.py`; `labs/zoe-os/tests/test_permissions_decide.py`, `test_permissions_floors.py`,
  `test_permissions_specificity.py`; `labs/zoe-os/bench_kernel.py` (+ case); `tools/permissions/truth_table.py`,
  `tools/permissions/__init__.py`; `labs/zoe-os/AGENTS.md` (DOX: the permissions module's contract).
- Tests: every worked example of 1.8 as a fixture; floors; the conflict rule exhaustively over a small synthetic rule set; bench
  under budget. Rehearsal: none (lab). Rollback: revert.

**P1b - store, migrations, compile, seed (nothing wired live)**

- Files: `zd/alembic/versions/0086_permissions_store.py`, `0087_permissions_seed.py`; `zd/permissions_store.py` (CRUD with F2 check,
  `compile()`, atomic write, `set_device_audience`, derived role mirrors), `zd/permissions_local.py` (loader of `k/permissions.py`),
  `zd/permissions_seed.json` (generated), `zd/tests/fixtures/permissions_truth_table.json.gz` (generated), `zd/os_shadow.py`
  (write `permissions.json` beside `people.json` on start-up and on `_roster_wanted`; the roster `role` derived from `consent`),
  `labs/zoe-os/shadow_daemon.py` (load and `sync_rules` beside `sync_roster`), `zd/tests/test_permissions_store.py`,
  `test_permissions_seed_truth_table.py`, `test_permissions_compiled_file.py`, `test_permissions_flag_off.py`.
- Likely over 400 lines: split the generated JSON into its own commit; the two generated files are excluded from size by
  `pr-hygiene` if listed as generated (add them to its generated list in the same PR).
- Rehearsal: run the migration on a copy of the box's database (`backups/` restore into a scratch Postgres), compile, diff the truth
  table against the live roster's people kinds. Switch-on: none (nothing reads the file yet except the kernel's loader). Rollback:
  alembic downgrade to 0085.

**P2 - home on the table, room members, the owner's three examples, the Home settings page**

- P2a (decision): `k/home_door.py` body -> `permissions.area_decide("home")`; `zd/action_doors.py` delete `RESTRICTED_MAY`,
  `QUIET_FREE`, `CLOSE_FREE`, `open_to`, `restricted_may`, `home_quiet`, `fits`, `DOMAIN_KIND`, `ASSIGNABLE_DOMAINS` (`:131-215`) in
  favour of the vocabulary (kept behind the flag until the area is listed: the legacy functions stay callable when `home` is not in
  the flag; deleted in the P2 clean-up commit after switch-on); `_home_command` (`:226-291`) emits the P2 action split (1.4 table);
  `zd/home_opening.py:270-316` `decide` moves into `permissions_identity.who()`; `zd/home_devices.py` `who` writes go through
  `permissions_store.set_device_audience`; `zd/routers/rooms.py` gains room members (`GET/PUT /api/rooms/{id}/members`);
  `zd/kernel_door.py` sends `strength`. Tests: generated home truth table; the three owner examples as end-to-end tests
  (`zd/tests/test_permissions_home_examples.py`: child turns the AC on, is refused 19 degrees; own-room only; full access); the
  `test_home_*.py` files pass unchanged with the flag off.
- P2b (page): `ui/js/household-permissions.js` gains the Home editor (9.2), `ui/touch/home.html` read-only view; routes 9.5 for
  rules, room members.
- Rehearsal: demo household on the live box (owner rule: demo people, never household data), with `home` listed in a test process
  only; the replay harness for the voice path; run the 1.8 examples spoken at the panel. Switch-on: add `home`; check five spoken
  commands per template live; watch `PERMISSIONS_COMPARE` for a day first by listing `compare`. Rollback: remove `home` (one flag read
  returns to the legacy tables, which stay until the clean-up commit lands a week after switch-on).

**P3 - every other area onto the table, hard-coded branches deleted** (one PR per area, in this order; each area's rows of the
register are its checklist). Order: lists (already on the kernel, smallest) -> notes + journal -> reminders -> calendar -> people
-> alarms + timers -> music + lookups -> messages -> routines -> memory -> household management (79 `require_admin` +
127 `require_feature_access` + the capability matrix) -> kernel consent (`k/capability.py`) -> retirement (`0088`, UI role checks,
the scan tests switched from warn to fail).

Per area PR: (1) the kernel table body replaced by `area_decide`; (2) the production checks listed in the register replaced by
`permissions_local.require(...)`; (3) the area's `*_kernel_door.py` test rewritten to the generated form (8.3); (4) the legacy
branches deleted once the area has been listed in the flag live for a week (a follow-up commit in the next area's PR, so a rollback
in that week only needs the flag). Rehearsal per area: the same-as-main fixtures with the area listed; the generated diff reviewed; a
daytime run on the live box with demo people; replay for voice-path files. Switch-on: list the area. Rollback: unlist it.

**P4 - settings pages** (9): templates, people, relationships, care links with the 4.0 prompts; "what can <person> do?"; refusal
wording; recent refusals with one-tap allow. Files: `zd/routers/permissions.py` (9.5), `ui/js/permissions-*.js`,
`ui/settings.html` section, `ui/touch/home.html` read-only panel view. Tests: route tests per 9.5 (F1 refusals from a PIN session
and a voice turn; F2 `last_manager`), UI smoke in the existing Playwright review instrument. Switch-on: the routes answer only when
`household` is listed. Rollback: unlist.

**P5 - later, not specified here**: ask-a-carer with a time-boxed yes (`answer = ask` starts working), schedules, visitor passes
("until when", "which rooms" become rule expiry and room scope).

---

## 7. Hard-coded clean-up register

The checklist for "clean up all the hard coded areas". Every row is a place code decides who may do what today. **PR** is the step
that removes it; **becomes** is a seed row id (5.3), a floor (section 0), the vocabulary (1.3-1.5, code that says what a thing IS,
not who may), or "stays" (not a permission, 1.6). A P3 area PR is done when every one of its rows is gone and the scan tests (8.4)
find nothing new. Rows are grouped by area; counts at the end.

### 7.1 Role vocabularies and identity (P0, finished in P3)

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-ID-01 | `k/capability.py:23-25` | three roles adult / child / guest, unknown = guest | P3 consent | template `consent` + F6 |
| R-ID-02 | `k/capability.py:39-41, 54-57` | an unknown role or key -> least access | P3 consent | roster carries ids + guardians; F6 |
| R-ID-03 | `zd/guest_policy.py:124-130` | `FIXED_ROLES` admin/user/guest; aliases | P0 (via resolver), P3 delete | `person_permissions` |
| R-ID-04 | `zd/guest_policy.py:211-216` | anything else -> guest (child, family_member, super_admin, owner folded) | P0 | resolver (D33) |
| R-ID-05 | `zd/guest_policy.py:260-274` | `is_guest_user`, `role_from_user` (missing role = user) | P3 household | `Who` |
| R-ID-06 | `zd/manner_block.py:54-57` | `CHILD_ROLES`, `ADULT_ROLES`, `MINOR_MODES` | P3 household | stays for reply content only, reading `child_safe_replies` |
| R-ID-07 | `zd/manner_block.py:110-129` | `_account_is_adult` / `is_adult` (callers use it for permission) | P3 per caller | `decide` (permission callers); switch (reply callers) |
| R-ID-08 | `zd/auth.py:294-297` | `_ADMIN_ROLES = {admin, family-admin}`; misses `super_admin` | P0 | `ADMIN_ACCOUNT_ROLES`, then P3 `require(action)` |
| R-ID-09 | `zd/auth.py:316-330` | `require_signed_in`: role guest or None -> 403 | P3 household | `Who.person is not None` (identity, not a permission) - stays as a resolver check |
| R-ID-10 | `zd/auth.py:507-515` | internal-token / Telegram override forces role `"user"` | P0 | resolver: real account, strength `claimed` (D34) |
| R-ID-11 | `zd/auth.py:240` | `ZOE_UNAUTHENTICATED_ROLE=family-admin` -> admin | P0 | `person=None` for permissions (2.1) |
| R-ID-12 | `zd/household_authority.py:43-56, 258-271` | owner / adult / child / guest / unrecognised_voice; `resolve_role` | P3 household | `Who` + `decide` (open point 6) |
| R-ID-13 | `zd/os_shadow.py:2273, 2339-2353` | `ROSTER_ROLES`; `_roster_role` from manner_block sets | P1b derive, P3 delete | roster role from `consent`, then ids only |
| R-ID-14 | `zd/os_shadow.py:2356-2376` | roster entries: role only, no guardians | P1b | compiled `cares_for`; `sign_consent` -> guardians |
| R-ID-15 | `zd/dream_window.py:39` | `ADULT_ROLES = ("admin","owner")` | P0 | S-HH-04 |
| R-ID-16 | `zd/memory_curation.py:68` | `ADMIN_ROLES = {admin, family-admin}` | P0 | S-MEM-04 |
| R-ID-17 | `zd/comm_prefs.py:41` | `OWNER_ROLES = {admin, family-admin}` | P0 | S-HH-04 |
| R-ID-18 | `zd/routers/panel_auth.py:123` | `_REFUSED_TOKEN_ROLES = {admin, family-admin}` (no device token for an admin session) | P0 | `ADMIN_ACCOUNT_ROLES`; stays as a credential-safety rule (not a permission) |
| R-ID-19 | `zd/routers/portrait.py:24` | `("admin","family-admin")` | P0, P3 | S-HH-02 |
| R-ID-20 | `zd/list_sharing.py:35` | `_GUEST_ROLES = {guest, kiosk}` | P3 lists | `Who` |
| R-ID-21 | `zd/mcp_server.py:1273` | `_ADMIN_ROLES = {"admin"}` | P0 | `ADMIN_ACCOUNT_ROLES` |
| R-ID-22 | `zd/mcp_server.py:1333-1351, 1377-1388` | actor role from env / legacy `family-admin` / `users` mirror; no user -> admin fallback | P3 household | `Who`; no-user fallback -> `person=None` |
| R-ID-23 | `zd/panel_principal.py:64-66, 118, 359-367` | household owner / shared owner ids; `is_member` | P3 household | `Who` (these ids are never persons) - id list stays as vocabulary |
| R-ID-24 | `zd/voice_session.py:58` | sentinel ids incl. `family-admin` | P3 household | vocabulary (same id list, imported) |
| R-ID-25 | 16 copies of guest-id sets: `zd/user_filters.py:17`, `voice_session_bridge.py:62`, `distress_handoff.py:43`, `provenance_answers.py:65`, `memory_provenance.py:202`, `self_model.py:67`, `conversation_feedback.py:39`, `struggle_detector.py:60`, `conversation_notes.py:90`, `session_continuity.py:50`, `identity_facts.py:73`, `routers/voice_tts.py:248`, `music_history.py:45`, `hold_the_fact.py:56`, `person_recall_floor.py:48`, `ask_when_ambiguous.py:52` | "this id is not a person" | P3 household (one commit) | one list, `panel_principal.NOT_A_PERSON`, imported; identity vocabulary, not a permission |
| R-ID-26 | `zd/routers/voice_tts.py:556, 5477, 5534` | family-admin / guest / voice-daemon treated as no member | P3 household | `NOT_A_PERSON` |
| R-ID-27 | `zd/routers/voice_tts.py:992, 1089`; `zd/routers/voice_livekit.py:1659` | role not in (None, guest) = a session identity | P3 household | `Who` |
| R-ID-28 | `zd/plan_loop.py:298-300` | speaker role child / (owner, adult) | P3 household | `decide` or switch (per use) |
| R-ID-29 | `services/zoe-auth/api/admin.py:39`; `sso/matrix.py:43` | zoe-auth privileged `{admin, super_admin}` | stays | zoe-auth's own account admin; `auth_users.role` is a derived mirror (2.3) |

### 7.2 Home

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-HOME-01 | `k/home_door.py:155-156` | an adult on the roster: everything | P2 | S-HOME-01 |
| R-HOME-02 | `k/home_door.py:157-158` | child = household level, guest/panel = guest level, else `adults_only` | P2 | S-HOME-01..04 + item rules |
| R-HOME-03 | `k/home_door.py:61-66, 70-83` | kinds, acts, `<who>` in the verb; secure kinds always `.adults` | P2 | vocabulary (kinds, acts); `<who>` deleted (item rules) |
| R-HOME-04 | `k/home_door.py:86` | `QUIET_FREE` media off / quieter | P2 | F3 |
| R-HOME-05 | `k/home_door.py:91` | `CLOSE_FREE` lock / cover close | P2 | F3 |
| R-HOME-06 | `k/home_door.py:97-98` | `RESTRICTED_MAY`: the only acts a non-adult may do | P2 | S-HOME-01..04 |
| R-HOME-07 | `k/home_door.py:110-118` | `open_to`: who=everyone both levels, household child only | P2 | item rules (3.4) |
| R-HOME-08 | `k/home_door.py:121-128` | `restricted_may` | P2 | `decide` |
| R-HOME-09 | `k/home_door.py:131-135` | `opens`: open, or any secure act but close | P2 | vocabulary `open` + F4 |
| R-HOME-10 | `k/home_door.py:138-144` | `fits`: target must be able to BE the kind | P2 | vocabulary (kind from domain) |
| R-HOME-11 | `zd/action_doors.py:136-155` | production mirror of SECURE_KINDS, QUIET_FREE, CLOSE_FREE, RESTRICTED_MAY, WHOS, levels | P2 | deleted (4.2) |
| R-HOME-12 | `zd/action_doors.py:162-164` | `open_to` mirror | P2 | deleted |
| R-HOME-13 | `zd/action_doors.py:169-185` | `DOMAIN_KIND`, `ASSIGNABLE_DOMAINS`, `fits` mirror | P2 | moved to `k/permissions.py` vocabulary |
| R-HOME-14 | `zd/action_doors.py:200-202` | `restricted_may` mirror | P2 | deleted |
| R-HOME-15 | `zd/action_doors.py:208` | `home_quiet`: off on light/media allowed at guest level -> told, not asked | P2 | F3 (`stop`, `quieter`); lights off stays "told after" when `decide` says yes |
| R-HOME-16 | `zd/action_doors.py:211-215` | `home_secure` | P2 | vocabulary `open` |
| R-HOME-17 | `zd/action_doors.py:252-258` | any lock or cover -> verb always `.adults` | P2 | F4 + S-HOME-01 |
| R-HOME-18 | `zd/action_doors.py:265-266` | an adult's scene is not read -> `scene.open` | P2 | stays as reach rule (an unread scene is `open`); who-may by S-HOME-01 |
| R-HOME-19 | `zd/action_doors.py:278-282` | unlistable scene member or no light settings -> `adults` | P2 | `run_scene` decided per light; unknown -> `open` |
| R-HOME-20 | `zd/action_doors.py:288-291` | every unlisted service = `set` (mode off is `set`) | P2 | the P2 action split (1.4) |
| R-HOME-21 | `zd/action_doors.py:360-365` | voice turn asker; panel inside an adult's voice session -> that adult | P2 | `permissions_identity.who()` |
| R-HOME-22 | `zd/action_doors.py:375-377` | kernel down + secure -> refused for everyone | stays | section 0 recording guarantee |
| R-HOME-23 | `zd/action_doors.py:378-380` | kernel down: not full -> guest-level table; full -> proceeds | P2 | `permissions_local` (D26, D29) |
| R-HOME-24 | `zd/home_opening.py:195-201` | `_adult` = `manner_block.is_adult` | P2 | `decide` |
| R-HOME-25 | `zd/home_opening.py:270-316` | `decide`: session member full if adult; voice speaker full if adult; adult PIN not for secure; named guest none; override = guest; panel in voice session full | P2 | `who()` (strength) + F4 + S-HOME-01 |
| R-HOME-26 | `zd/home_opening.py:350-362` | `refused`: opens / reaches_unnamed / unlisted need `may_open` | P2 | vocabulary `open` + F4 + S-HOME-01 |
| R-HOME-27 | `zd/home_opening.py:52-100` | SECURE_DOMAINS, CLOSING, RUNNABLE_DOMAINS, OWN_STATE_SERVICES, PAYLOAD_KEYS ... | stays | vocabulary (what a service does), read by the action split |
| R-HOME-28 | `zd/home_devices.py:46, 94-104, 113-118` | default who by kind; secure kinds adults; settle / who_choices | P2 | seed kind rules + item rules; who_choices deleted |
| R-HOME-29 | `zd/home_devices.py:151-153` | a failed read -> every device adults | P2 | fail-closed file load (3.5) |
| R-HOME-30 | `zd/home_devices.py:160-176` | `wanted` rejects always_adults, adults_only_device | P2 | deleted (who is rules) |
| R-HOME-31 | `zd/home_devices.py:224-229` | `set_facts` asks `device.set.*`, fails closed | P2 | `home.manage_devices` |
| R-HOME-32 | `zd/routers/rooms.py:264-287` | `acting_adult`, `require_adult` 403 NEEDS_ADULT | P2 | `require("home","manage_devices")` |
| R-HOME-33 | `zd/routers/rooms.py:290-304` | `require_room_editor`: flag off any member, on adult | P2 | `home.manage_devices` (D32) |
| R-HOME-34 | `zd/routers/rooms.py:334, 340, 426, 458, 499, 518, 568` | per-route gates | P2 | `require(...)` |
| R-HOME-35 | `zd/routers/rooms.py:329` | `can_edit` sent to the page | P2 | `GET /api/permissions/me` `can` map |
| R-HOME-36 | `zd/home_control.py:104-118` | `refused` always; flag off main send; on `before_home` | P2 | `decide` (flag-gated as 6.1) |
| R-HOME-37 | `zd/flag_registry.py:721` | stale note: "home-levels.json" | P2 | doc fix |

### 7.3 Lists

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-LIST-01 | `k/lists.py:36-37` | private: owner only | P3 lists | S-LIST-01, S-LIST-02 |
| R-LIST-02 | `k/lists.py:38-39` | household items / create: any member and the panel | P3 lists | S-LIST-05..07 |
| R-LIST-03 | `k/lists.py:40-42` | rename / delete / share: owner or adult | P3 lists | S-LIST-08, S-LIST-09 |
| R-LIST-04 | `zd/routers/lists.py:41-44` | guest owns no list, sees family lists | P3 lists | S-LIST-01, -03, -04 |
| R-LIST-05 | `zd/routers/lists.py:61-66` | item writes through the role matrix; panel skips it | P3 lists | `decide` |
| R-LIST-06 | `zd/routers/lists.py:98-102` | item write: owner, or family list when not guest or via panel | P3 lists | S-LIST-06, -07 |
| R-LIST-07 | `zd/routers/lists.py:105-111, 281, 344` | `_can_manage_list`: owner or shared-owner list | P3 lists | S-LIST-08, -09 |
| R-LIST-08 | `zd/routers/lists.py:66, 150, 180, 218, 264, 327, 417` | 7 `require_feature_access(lists, ...)` | P3 lists | `require("lists", action)` |

### 7.4 Reminders

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-REM-01 | `k/remind_door.py:45-46` | own: everything | P3 reminders | S-REM-01 |
| R-REM-02 | `k/remind_door.py:47-51` | private: adult for a child, else not_owner | P3 reminders | S-REM-02, S-REM-07 |
| R-REM-03 | `k/remind_door.py:52-56` | household: adult everything, anyone answers, else adults_only | P3 reminders | S-REM-04, -05, -06 |
| R-REM-04 | `zd/reminder_service.py:435-456` | see own + family; edit/cancel anyone who sees it; snooze/done owner only | P3 reminders | S-REM-03..05 |
| R-REM-05 | `zd/reminder_service.py:533-536` | only the owner changes visibility | P3 reminders | `share` on own (S-REM-01) |
| R-REM-06 | `zd/reminder_service.py:437-438, 452-453` | `own_only` entry points (MCP edit/delete, spoken cancel) 404 another's family row | P3 reminders | stays as entry-point scoping (a narrower query), decided rows via `decide` |
| R-REM-07 | `zd/routers/reminders.py:59, 89, 180, 210` | 4 `require_feature_access(reminders, ...)` | P3 reminders | `require` |
| R-REM-08 | `zd/routers/user_profile.py:181-187` | phone reminder delivery only when audience is adult | P3 reminders | `messages.send_member` own (S-MSG-03) |

### 7.5 Calendar

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-CAL-01 | `k/calendar_door.py:48-49` | own: everything | P3 calendar | S-CAL-01 |
| R-CAL-02 | `k/calendar_door.py:50-54` | private: adult for a child | P3 calendar | S-CAL-02, S-CAL-07 |
| R-CAL-03 | `k/calendar_door.py:55-61` | household add anyone + panel; change adult; panel its own | P3 calendar | S-CAL-04..06 |
| R-CAL-04 | `zd/routers/calendar.py:55` | read filter family / busy / own | P3 calendar | S-CAL-03 (filter shape stays) |
| R-CAL-05 | `zd/routers/calendar.py:171-187` | `_calendar_writer`: member via matrix; else registered panel for household only | P3 calendar | S-CAL-04, -06 |
| R-CAL-06 | `zd/routers/calendar.py:184` | no header -> guest | P3 calendar | `Who` |
| R-CAL-07 | `zd/routers/calendar.py:291` | private event needs sign-in | P3 calendar | S-CAL-01 (nobody owns nothing) |
| R-CAL-08 | `zd/routers/calendar.py:346, 450` | update / delete: member family or own; panel family | P3 calendar | S-CAL-05, -06 |
| R-CAL-09 | `zd/routers/calendar.py:180, 192` | `require_feature_access(calendar, ...)` | P3 calendar | `require` |

### 7.6 Notes and journal

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-NOTE-01 | `k/notes_door.py:47-48` | the panel writes no notes | P3 notes | S-NOTE-01 (Nobody: none) |
| R-NOTE-02 | `k/notes_door.py:52-60` | own; private nobody; no create in another's name; household adult | P3 notes | S-NOTE-01, -02, -04 |
| R-NOTE-03 | `k/notes_door.py:66-70` | journal: writer only | P3 notes | S-JRN-01, -02 |
| R-NOTE-04 | `zd/routers/notes.py:192-193, 254-255` | edit / delete: author only | P3 notes | S-NOTE-04 |
| R-NOTE-05 | `zd/routers/notes.py:94, 129, 181, 245` | `require_feature_access(notes, ...)` | P3 notes | `require` |
| R-NOTE-06 | `zd/routers/journal.py:136, 172, 223, 245, 305, 325, 337, 358, 406` | `require_feature_access(journal, ...)` | P3 notes | `require` |
| R-NOTE-07 | `zd/routers/journal.py:195`; `zd/routers/notes.py:150` | content storage skipped for guests | P3 notes | S-NOTE-01 / S-JRN-01 (Visitor N) |

### 7.7 People / contacts

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-PPL-01 | `k/people_door.py:61-71` | own; private nobody; household add anyone + panel; change anyone, panel no | P3 people | S-PPL-01..04 |
| R-PPL-02 | `k/people_door.py:50, 69-70` | `HOUSEHOLD_CHANGE_ADULTS_ONLY` switch | P3 people | S-PPL-04 (editable) |
| R-PPL-03 | `zd/routers/people.py:206-1295` (27 sites listed in 7.12) | `require_feature_access(people, ...)` incl. `manage_fields` | P3 people | `require("people", ...)`; `manage_fields` -> `household.manage_people` |
| R-PPL-04 | `zd/routers/people.py:1084` | "no permission to link to that person" | P3 people | `decide` (S-PPL-02) |
| R-PPL-05 | `zd/routers/people.py:349, 386, 412, 443` | `require_admin` custom fields schema | P3 household | S-HH-02 |
| R-PPL-06 | `zd/routers/contacts.py:57, 66, 75, 86, 96, 114, 122` | `require_feature_access(contacts?, ...)` | P3 people | `require("people", ...)` |

### 7.8 Alarms and timers

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-ALM-01 | `k/alarm_door.py:46-47` | silence: anyone on the roster and the panel | P3 alarms | F3 + S-ALM-06 |
| R-ALM-02 | `k/alarm_door.py:48-49` | household: anyone + panel | P3 alarms | S-ALM-03, -04 |
| R-ALM-03 | `k/alarm_door.py:50-55` | own; adult for a child | P3 alarms | S-ALM-01, -02, -07 |
| R-ALM-04 | `zd/alarms.py:214-217` | panel-made alarm is owned by HOUSEHOLD | stays | ownership fact (scope `house`) |
| R-ALM-05 | `zd/alarms.py:220-221, 254-255` | see: household, own, panel sees all (masked) | P3 alarms | S-ALM-05 (masking stays) |
| R-ALM-06 | `zd/alarms.py:224-227` | edit: household any user or panel; personal owner only, not via panel | P3 alarms | S-ALM-01..04 |
| R-ALM-07 | `zd/alarms.py:230-232` | silence: panel or can_edit | P3 alarms | F3 + S-ALM-06 |

### 7.9 Memory

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-MEM-01 | `k/memory_door.py:58-67` | own everything; panel nothing; private another adult; household anyone | P3 memory | S-MEM-01..06 |
| R-MEM-02 | `k/memory_door.py:48, 62-66` | `STRICT` switch | P3 memory | rules (editable) |
| R-MEM-03 | `zd/memory_space.py:72-83` | no session / guest -> 401/403 "Sign in to see what Zoe knows about you." | P3 memory | `Who` + S-MEM-01 (Visitor, Nobody N) |
| R-MEM-04 | `zd/memory_space.py:478-500` | `curated_locked`: curated rows locked unless positively adult | P3 memory | S-MEM-07 |
| R-MEM-05 | `zd/memory_space.py:527, 659` | forget / correction return "protected" | P3 memory | S-MEM-07 (wording kept) |
| R-MEM-06 | `zd/memory_space.py:568-603` | `guardian_forget` by an admin | P3 memory | S-MEM-04, S-MEM-06 |
| R-MEM-07 | `zd/routers/memories.py:251-253, 256-262, 279` | review / forget another's row: `role == "admin"` only | P0 (names), P3 memory | S-MEM-04 |
| R-MEM-08 | `zd/routers/memories.py:335, 352, 384-392` | `/mine` read and forget through the matrix (child refused) | P0 + P3 memory | S-MEM-01, F5 |
| R-MEM-09 | `zd/routers/memories.py:142, 172, 216, 241, 301, 359, 387, 389, 414, 1497, 1687, 1720, 1740` | other `require_feature_access(memories, ...)` | P3 memory | `require("memory", ...)` |
| R-MEM-10 | `zd/routers/memories.py:1539, 1553` | `require_admin` export, forget for another user | P3 memory | `household.manage_people` / S-MEM-04 |
| R-MEM-11 | `zd/memories_voice.py:593-626, 557, 706, 745` | `review_verdict`: child -> "That's one for a grown-up to change." | P3 memory | S-MEM-02, S-MEM-05; F5 for forget |
| R-MEM-12 | `zd/memories_voice.py:637-638` | protected -> curated reply | P3 memory | S-MEM-07 (wording kept) |
| R-MEM-13 | `zd/routers/memories_card.py:76` | card writes need verdict ok | P3 memory | `decide` |
| R-MEM-14 | `zd/memory_curation.py:120-129` | account kind adult / child from role | P3 memory | template + care links |
| R-MEM-15 | `zd/memory_curation.py:136-137, 163-164` | `require_curator`: admin role and adult | P3 memory | S-MEM-04 / S-MEM-06 |
| R-MEM-16 | `zd/memory_curation.py:165-169` | not yourself; target must be adult or child | stays (165-166) / P3 (168-169) | a fact (self-curation is meaningless); target = any person |
| R-MEM-17 | `zd/memory_curation.py:171-177, 236-239` | child target: all ordinary + sensitive a curator enabled; adult target: only own opt-ins | stays | consent (1.6); who may set a child's opt-ins = `manage_memories` |
| R-MEM-18 | `zd/memory_curation.py:566-567, 579-582, 595-596` | sensitive opt-ins: child's by curator, adult's only by themself | P3 memory | care right `manage_memories`; adults' own consent stays |
| R-MEM-19 | `zd/memory_curation.py:714, 727-728` | voice curation needs an adult admin | P3 memory | S-MEM-04 / S-MEM-06 |
| R-MEM-20 | `zd/memory_authority.py:105-112, 516-524, 291-294` | authority ranks; curated overrides | stays | not a permission (1.6) |
| R-MEM-21 | `zd/memory_authority.py:172-190` | affect gate: household / members (adults) / optin | P3 memory | "members" reads `consent = self` |
| R-MEM-22 | `k/capability.py:238-244` | `may_forget`: self or a guardian adult | P3 consent | F5 + care right `manage_memories` |

### 7.10 Messages

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-MSG-01 | `k/messages_door.py:43-51` | panel send anyone; others adult; child/guest to themself | P3 messages | S-MSG-01, -03..05 |
| R-MSG-02 | `zd/intercom.py:58, 201-202` | `GUESTS_MAY_USE_INTERCOM = False`; no member -> refused | P3 messages | S-MSG-01 |
| R-MSG-03 | `zd/intercom.py:221-224, 342-347, 382` | drop-in adults only (else ring) | P3 messages | S-MSG-02 |
| R-MSG-04 | `zd/intercom.py:203-215` | quiet hours; not own panel | stays | delivery policy (1.6) |
| R-MSG-05 | `zd/routers/notifications.py:34, 61, 87, 111, 130, 160` | `require_feature_access(notifications, ...)` | P3 messages | `require("messages", ...)` (own notifications = own) |
| R-MSG-06 | `zd/routers/push.py:85, 94, 121` | `require_feature_access(push, ...)` | P3 messages | `send_member` own |
| R-MSG-07 | `zd/proactive/recipients.py:84` | admin recipients | P3 household | S-HH-06 recipients = people who may `operate_system` |

### 7.11 Music, lookups

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-MUS-01 | `k/music_door.py:32-34` | anyone on the roster and the panel | P3 music | S-MUS-01 |
| R-MUS-02 | `k/music_door.py:27`; `zd/music_service.py:134-136` | stop / quieter told after | P3 music | F3 |
| R-LKP-01 | `k/lookups_door.py:30-32` | anyone and the panel; told after | P3 music | S-LKP-01 |

### 7.12 Routines

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-RTN-01 | `k/routines_door.py:79-80` | panel: household ticks only | P3 routines | S-RTN-09 |
| R-RTN-02 | `k/routines_door.py:81-82` | pause: anyone but a guest | P3 routines | S-RTN-13 |
| R-RTN-03 | `k/routines_door.py:83-86` | own; child cannot change a given routine | P3 routines | S-RTN-01..03 |
| R-RTN-04 | `k/routines_door.py:87-90` | household: strict change adults only | P3 routines | S-RTN-06..08 |
| R-RTN-05 | `k/routines_door.py:92-98` | carer ticks; anyone recognised ticks; adult for a child | P3 routines | S-RTN-10..12 |
| R-RTN-06 | `k/routines_door.py:65, 68` | `CHILD_MAY_CHANGE_GIVEN`, `HOUSEHOLD_CHANGE_STRICT` switches | P3 routines | rules (editable) |
| R-RTN-07 | `zd/routines_store.py:408, 620-641` | `_guest`, `_role_lookup`, `member_role` | P3 routines | `Who` / `decide` |
| R-RTN-08 | `zd/routines_store.py:437-449` | `can_see`, `can_edit` (any member for family) | P3 routines | S-RTN-05, -07 (D18) |
| R-RTN-09 | `zd/routines_store.py:452-460` | `can_tick`: medicine subject verified; family anyone; private subject | P3 routines | S-RTN-09, -14, -15 |
| R-RTN-10 | `zd/routines_store.py:653-680` | `can_manage`, `_managed`, given / family adults_only | P3 routines | S-RTN-02, -06, -07, -12 |
| R-RTN-11 | `zd/routines_store.py:710-725, 751-759` | `people_for`, `create_for`: adult for self or children; child self | P3 routines | S-RTN-01, -06, -12 |
| R-RTN-12 | `zd/routines_store.py:776-787` | a child's write that changes an adult's step positions rolls back | P3 routines | `own_given` on steps (`by_adult`, 3.3) |
| R-RTN-13 | `zd/routines_store.py:917-922` | `_pausable` | P3 routines | S-RTN-13 |
| R-RTN-14 | `zd/routines_store.py:1250-1266` | carer path only when verified; recognised_only + unverified | stays | identity check on medicine lines (not who-may; open point 4) |
| R-RTN-15 | `zd/routines_store.py:1333-1360` | `_household_member`, `may_tick_for` by grant or membership | P3 routines | care rights + S-RTN-10, -11, -16 |
| R-RTN-16 | `zd/routines_store.py:1377-1406` | CARER_PERMS, DEFAULT_CARER_PERMS, ROLE_DEFAULTS, `carer_permissions` | P3 routines | care links + label defaults (1.5) |
| R-RTN-17 | `zd/routines_store.py:1467-1478` (used 1430, 1443, 1491, 1518, 1542) | `_require_admin` for carer grants | P3 routines | `household.manage_permissions` (care links) |
| R-RTN-18 | `zd/routines_store.py:1492-1496, 1553-1566` | grant validity; carer still known | P3 routines | care-link store validation (fact checks stay) |
| R-RTN-19 | `zd/routines_store.py:1601-1627` | `_carer_sees`, `may_read_status`: grant, or adult about a child, or family | P3 routines | S-RTN-05, -11 |
| R-RTN-20 | `zd/routers/routines.py:212, 226` | no header -> guest | P3 routines | `Who` |
| R-RTN-21 | `zd/routers/routines.py:298-303` | `_manager`: own signed-in session only | P3 routines | `Who` strength >= pin for manage writes (open point 4) |
| R-RTN-22 | `zd/routers/routines.py:484, 492, 510, 519` | `require_admin` carers endpoints | P3 routines | S-HH-01 (care links are permissions, F1) |
| R-RTN-23 | `zd/routines_dialogue.py:387` | role child branch | P3 routines | `decide` |

### 7.13 Household management (`require_admin`, the capability matrix, other management gates)

The 79 admin-gated routes collapse into the six management actions of 1.3.

| id | file:lines | administers | PR | becomes |
|---|---|---|---|---|
| R-HH-01 | `zd/routers/system.py:229, 588, 610` | memory router / loops / reconcile status | P3 household | S-HH-06 `operate_system` |
| R-HH-02 | `zd/routers/system.py:237, 246, 254, 262, 269, 284, 331, 361` | pi-intent status, labels, queue | P3 household | S-HH-05 `review_assistant` |
| R-HH-03 | `zd/routers/system.py:986, 1010, 1045, 1056, 1067` | engineering tasks and guard | P3 household | S-HH-05 |
| R-HH-04 | `zd/routers/system.py:1102, 1143` | costs, LLM stats | P3 household | S-HH-06 |
| R-HH-05 | `zd/routers/system.py:1254, 1488` | board approve, evolution proposal action | P3 household | S-HH-05 |
| R-HH-06 | `zd/routers/system.py:1801, 1812, 1834, 1848` | evolution queue (`_require_queue_reader`) | P3 household | S-HH-05 |
| R-HH-07 | `zd/routers/system.py:1897` | software updates install | P3 household | S-HH-06 |
| R-HH-08 | `zd/routers/system.py:642, 647, 662, 664, 674, 700` | inline `role != "admin"`: consolidate, digest, agent-sync (miss family-admin) | P0, P3 | S-HH-06 |
| R-HH-09 | `zd/routers/system.py:965`; `zd/main.py:2790` | `("admin","agent")` | P0, P3 | S-HH-06; `agent` stays a service identity (not a person) |
| R-HH-10 | `zd/routers/panel_auth.py:332, 366, 418, 447, 477, 503, 564, 666` | panels, bindings, device tokens | P3 household | S-HH-03 `manage_devices` |
| R-HH-11 | `zd/routers/panel_relay.py:49, 61, 87` | relay client certificates | P3 household | S-HH-03 |
| R-HH-12 | `zd/routers/bluetooth.py:36` (6 routes) | panel Bluetooth | P3 household | S-HH-03 |
| R-HH-13 | `zd/routers/omi_recordings.py:95` (4 routes) | Omi pendant assignment | P3 household | S-HH-03 |
| R-HH-14 | `zd/routers/capability_matrix.py:40, 52, 88, 113` | the role matrix: GET /me, GET, PUT /{role}, reset | P3 household | deleted; `GET /api/permissions/me` |
| R-HH-15 | `zd/routers/evolution_inbox.py:22, 25` (3 routes) | evolution inbox | P3 household | S-HH-05 |
| R-HH-16 | `zd/routers/struggles.py:39` (8 routes) | struggle review | P3 household | S-HH-05 |
| R-HH-17 | `zd/routers/change_notices.py:23` (4 routes) | change-notice prefs, kill switch | P3 household | S-HH-04 |
| R-HH-18 | `zd/routers/persona.py:87, 98` | household persona | P3 household | S-HH-04 |
| R-HH-19 | `zd/routers/weather.py:646, 651` | default location | P3 household | S-HH-04 |
| R-HH-20 | `zd/routers/stubs.py:126, 131` | dream window | P0, P3 | S-HH-04 |
| R-HH-21 | `zd/routers/pi_intent_lab.py:29, 35` | internal token or admin | P3 household | S-HH-05; internal token stays a service identity |
| R-HH-22 | `zd/routers/proactive.py:48, 97` | inline `role == "admin"` | P0, P3 | S-HH-06 |
| R-HH-23 | `zd/routers/proactive.py:46, 69, 89, 123, 176, 190, 208` | `require_feature_access(proactive, ...)` | P3 household | `require("messages", ...)` own / S-HH-06 for household triggers |
| R-HH-24 | `zd/proposal_board_bridge.py:48` | same check as require_admin | P3 household | S-HH-05 |
| R-HH-25 | `zd/guest_policy.py:141-208` | the default matrix (pages, features, voice intents, ui action classes) | P3 household | seed rows (`see` rows for pages; area rows for features) |
| R-HH-26 | `zd/guest_policy.py:300-334` | `require_feature_access` (127 call sites, 14 files) | P3 per area | `permissions_local.require(area, action)` via a fixed feature->area map: calendar, lists, reminders, notes, journal, people, contacts->people, memories->memory, notifications/push->messages, proactive->messages, transactions->new area `money` (open point 8), user_profile->own `see`, ui_actions->see 7.15 |
| R-HH-27 | `zd/guest_policy.py` `can_use_voice_intent`; `zd/routers/voice_tts.py:5402, 5451-5456, 5601-5606` | voice intents allowed per role (public vs user-scoped) | P3 household | intent -> (area, action) map in `k/permissions.py` vocabulary; `decide` |
| R-HH-28 | `zd/routers/transactions.py:78, 130, 162, 220, 241, 304, 334` | `require_feature_access(transactions, ...)` | P3 household | open point 8 |
| R-HH-29 | `zd/routers/user_profile.py:30, 55, 121, 145, 198, 210, 228` | `require_feature_access(user_profile, ...)` | P3 household | own `see` (a person's own profile; Visitor, Nobody N) |
| R-HH-30 | `zd/mcp_server.py:1398-1415` (used 1754, 1765, 1780, 3114, 3138) | only an admin acts for another user; others silently re-targeted | P3 household | `decide(..., scope=anyone)`: refusal instead of silent re-target (owner policy 10.C) |
| R-HH-31 | `zd/named_guest_enrol.py:298-326` | learning / erasing a guest voice needs an adult with a verified voice | P3 household | `household.manage_people` + strength voice |
| R-HH-32 | `zd/routers/panel_auth.py:210, 701` | a guest cannot answer or create a PIN challenge | stays | identity (nobody has no PIN) |
| R-HH-33 | `k/capability.py:136-141` | guest cannot grant; child needs a guardian adult | P3 consent | template `consent` + `sign_consent` |
| R-HH-34 | `k/capability.py:196-197, 217-225` | household events: an adult's grant | P3 consent | `consent = self` |

### 7.14 UI-only gates

| id | file:line | gate today | PR | becomes |
|---|---|---|---|---|
| R-UI-01 | `ui/settings.html:597, 615` | Admin nav group only when `role === 'admin'` | P0 (names), P4 | `/api/permissions/me` `can.household.*` |
| R-UI-02 | `ui/settings.html:1101-1105` | pendant probe non-guest; Bluetooth probe admin | P4 | `can.household.manage_devices` |
| R-UI-03 | `ui/settings.html:453-458, 480-485, 1712, 1730-1732, 1744` | role pickers (user, family_member, child, admin, guest); child confirm | P4 | template picker (9.2) with the 4.0 prompts |
| R-UI-04 | `ui/touch/home.html:2195-2200` | `sessionMember`, `sessionAdmin` (`role === 'admin'`) | P0, P4 | `/me` |
| R-UI-05 | `ui/touch/home.html:4605, 4675-4692, 4112` | guest sees only 'This panel', 'System', 'Sign in'; Permissions section admin only; room read-only for guest | P4 | `/me` `can` map |
| R-UI-06 | `ui/js/setup-home.js:87, 122, 151, 176, 179, 192` | controls disabled when `!state.can_edit` | P2 | `/me` `can.home.manage_devices` |
| R-UI-07 | `ui/js/household-permissions.js:72` | 403 -> "Only an admin can set permissions." | P4 | 9.4 wording |
| R-UI-08 | `ui/js/auth.js:108-110, 187-199` | guest detection role / id | P4 | `/me.person === null` |
| R-UI-09 | `ui/js/auth.js:246-267, 449-472` | capability matrix `/me` cached; touch page gate for guests (skybridge exempt) | P3 household | `/me` `can.<area>.see` |
| R-UI-10 | `zd/routers/skybridge.py:39-47`; `zd/routers/system.py:223` | role shown for display | stays | display only |

### 7.15 Other

| id | file:line | rule today | PR | becomes |
|---|---|---|---|---|
| R-OTH-01 | `zd/routers/ui_actions.py:171, 213, 252, 341, 437, 472, 497, 527, 580`; `:270` | `require_feature_access(ui_actions, ...)`; guest forced to panel user | P3 household | `safe_ui` = everyone; `sensitive_ui` = the action's own area check; requeue = S-HH-06 |
| R-OTH-02 | `zd/named_guests.py:61, 184-198, 280-282` | guest marked child; guest brain block only when unidentified | stays | child-safe switch for named guests (`person_switches` keyed `person:<id>`) |
| R-OTH-03 | `zd/child_safety_floor.py:42-44`; `zd/brain_dispatch.py:1144`; `zd/member_register.py:79`; `zd/named_guests.py:263-273` | child-safe reply content | stays | not a permission (1.6) |
| R-OTH-04 | `zd/chat.py:1196` | content storage skipped for guests | P3 memory | S-MEM-01 (Visitor, Nobody N) |
| R-OTH-05 | `zd/voice_clips.py:31-32`; `zd/member_identities.py:22` | source labels member/guest/unknown | stays | provenance labels, not permissions |

**Counts** (rows): identity 29, home 37, lists 8, reminders 8, calendar 9, notes and journal 7, people 6, alarms and timers 7,
memory 22, messages 7, music and lookups 3, routines 23, household management 34, UI 10, other 5. **Total 215 rows**, covering the
79 admin-gated routes (R-HH-01..22, R-MEM-10, R-PPL-05, R-RTN-22) and the 127 `require_feature_access` sites (R-HH-26 and the area
rows). Of the 215: 14 rows stay (marked `stays` in the PR column: not permissions, or recording, identity and vocabulary facts); a further
seven keep a narrowed fact-check or identity check beside the new call (R-ID-09, R-ID-18, R-REM-06, R-HOME-18, R-RTN-18, R-HH-09,
R-HH-21); the other 194 are removed by the PR named.

---

## 8. Tests

### 8.1 Generated from the table

- `tools/permissions/truth_table.py` (5.1) generates `zd/tests/fixtures/permissions_truth_table.json.gz`.
- `zd/tests/test_permissions_seed_truth_table.py` (`ci_safe`): loads the seed, runs `decide` for every case, compares. This one file
  replaces the per-area hand-pinned allow / refuse assertions.
- `labs/zoe-os/tests/test_permissions_areas.py`: for each area, every verb, every template, the kernel door end to end on a temp
  kernel (ask -> receipt or refusal with the rule id) over a sample of 200 generated cases per area (seeded random, reproducible).
- When a default changes (a seed row edited in `permissions_seed.json`), the generator is re-run and the fixture diff is the review.

### 8.2 Tests data cannot change

- `labs/zoe-os/tests/test_permissions_floors.py`: for each floor F1-F6, the strongest possible contrary rule set (every rule yes for
  Nobody, every rule no for Admin) cannot change the floor's answer. F2 at the store level: `zd/tests/test_permissions_store.py`
  (removing the last manager, demoting them, deleting their template, changing the template's `manage_permissions` row: all refused
  `last_manager`).
- `zd/tests/test_permissions_routes.py`: F1 from a PIN session, a voice turn, the panel token, the internal token: 403.

### 8.3 Scan tests (`tests/unit/`, `ci_safe`, offline)

- `test_permissions_single_decider.py`: AST scan of `k/*_door.py` and `k/lists.py`: every `Area(...)` declaration's `decide` is
  `permissions.area_decide(...)` (after that area's P3 PR; a ratchet list of not-yet-moved areas shrinks per PR and must be empty after
  P3). Also: no zoe-data module defines `RESTRICTED_MAY`, `QUIET_FREE`, `CLOSE_FREE`, `open_to`, `restricted_may` (after P2).
- `test_permissions_no_role_reads.py`: AST scan of `services/zoe-data/**/*.py` and `labs/zoe-os/zoe_os/*.py` (tests excluded) for
  comparisons against role literals (`"adult"`, `"child"`, `"admin"`, `"family-admin"`, `"guest"`, `"owner"`, `"kid"`, `"teen"`,
  `"super_admin"`) or calls to `is_adult` / `_account_is_adult` / `member_role` / `is_admin_role`. Allow-list (reply content and
  identity vocabulary only): `manner_block.py` (`block_for`, `eligible`), `child_safety_floor.py`, `brain_dispatch.py`
  (`_CHILD_FLOOR_GENERIC`), `member_register.py`, `named_guests.py` (`guest_line`), `persona_layer.py`, `panel_principal.py`
  (`NOT_A_PERSON`), `permissions_identity.py`, `permissions_store.py` (derived mirrors). Runs in WARN mode (prints, passes) from P1 and
  in FAIL mode from the retirement PR; between them a ratchet file `tests/unit/permissions_role_reads.json` lists remaining hits and
  may only shrink (the `flag-ratchet.json` pattern).
- `test_permissions_flag_off.py` (zd): flag empty -> `permissions_local` never imported, no file read.

### 8.4 The 96 existing files that pin outcomes

13 kernel files (`labs/zoe-os/tests/`), 83 service files. Plan per group:

| group | files | plan |
|---|---|---|
| Kernel area tables | `test_alarms_door`, `test_calendar_door`, `test_lists_door`, `test_lookups_messages_door`, `test_memory_door`, `test_music_home_door`, `test_notes_door`, `test_people_door`, `test_reminders_door`, `test_routines_door`, `test_door_areas` | P3 per area: the allow / refuse matrices are DELETED (replaced by 8.1); what stays is mechanism (ids only, records, forget order, malformed asks), unchanged |
| Kernel roster / erase | `test_lists_erase_order`, `test_roster_sync` | stay (mechanism); `test_roster_sync` gains the rules-file sync cases (P1b) |
| Service kernel-door | `test_{actions,alarms,calendar,lists,lookups_messages,memory,notes_journal,people,reminders,routines}_kernel_door.py`, `test_kernel_door.py` | P3 per area: role-outcome cases become generated (the truth table with the area listed); wiring cases (ask sent, report closed, kernel down, flag off) stay |
| Same as main | `test_*_same_as_main.py` (9) + fixtures | stay UNCHANGED as the flag-off guarantee; gain a flag-on run per area that must match `fixtures/permissions_on_diff_<area>.json` (the reviewed diff, 5.4) |
| Contract | `test_os_shadow_contract.py` | P2: the home table equalities (`:766-788`) are deleted with the mirror; replaced by "production loads `k/permissions.py`" (4.2); wire-shape checks stay |
| Home | `test_home_climate`, `test_home_closing`, `test_home_devices`, `test_home_devices_postgres`, `test_home_opening`, `test_home_runnables`, `test_home_temperature` | P2: reach / service-mapping tests stay (vocabulary); who-may assertions become generated; `test_home_closing` becomes an F3 floor test |
| Role matrix / identity | `test_guest_policy`, `test_household_authority`, `test_ws_roles`, `test_auth_unauthenticated`, `test_panel_kiosk_credential`, `test_voice_path_identity`, `test_relay_voice_identity`, `test_os_roster_sync`, `test_os_shadow_account_roster` | P0: `test_guest_policy` child cases flip (D33) - the one intended edit; P3: matrix tests deleted with the matrix; identity tests stay and gain strength assertions |
| Child safety (content) | `test_child_safety_floor`, `test_child_floor_doc_agrees`, `test_child_safety_followup_gaps`, `test_manner_block` | stay (not permissions); P3 switch-reading change keeps them green |
| Routines | `test_routines_manage`, `test_routines_manage_api`, `test_routines_card_api`, `test_routines_dialogue` | P3 routines: who-may cases generated; flows stay |
| Memory | `test_memory_authority_gates`, `test_memories_voice`, `test_memory_curation`, `test_qa8_memory_corrections`, `test_restore_memories_from_export` | P3 memory: the child-forget refusal cases are DELETED with their branch (F5); curated-lock cases stay as S-MEM-07 cases; authority-rank tests stay |
| Others | `test_voice_list_share`, `test_intercom`, `test_calendar_bare_day_title`, `test_proactive_recipients`, and the remaining files that assert `adults_only` / `not_owner` (the P1 generator lists them by grep into `tools/permissions/pinned_files.txt`) | P3 per area as above: outcome asserts move to the generated table, flow asserts stay |

---

## 9. Settings UI

Voice never changes permissions (F1). The panel shows permissions read-only with "Change this on your phone or computer"; all edits
are on the phone / desktop Settings page, by someone who may `manage_permissions`.

### 9.1 Pages

| page | where | who sees it |
|---|---|---|
| People and permissions (list) | `settings.html#permissions` | anyone who may `manage_permissions` (edit); on the panel, read-only to the same people after a PIN |
| Template editor | `#permissions/template/<id>` | managers |
| Person editor | `#permissions/person/<ref>` | managers |
| Home rules | `#permissions/home` (rooms, kinds, devices) | managers |
| What can <person> do? | `#permissions/preview` | managers; each person sees their own ("What can I do?") |
| Recent refusals | `#permissions/refusals` | managers |
| Relationships and carers | `#permissions/people/<ref>/care` | managers |

### 9.2 Fields

- **People list**: name, template ("Child"), "changed from Child" badge when person rules exist, carers (names), switch state
  ("Child-safe replies on"). Buttons: Add person, Templates.
- **Template editor**: name; "Looked after" (toggle); "Who can say yes to a skill for them" (Themself / A carer / Nobody = `consent`);
  "Child-safe replies by default" (toggle); a row per area with Yes / No / Custom; Custom opens the area's actions (1.3) as
  tick boxes with a scope picker (data areas: Their own / Shared with the house / The house's / People they look after / Anyone's;
  home: Anywhere / Own room only). "Copy template", "Delete" (not for built-ins, and not while any person uses it). Saving shows
  "This changes what N people can do: <names>. Save?".
- **Person editor**: template picker; per-area overrides shown on top of the template; "Reset to template" per area and for all;
  relationship labels; care links; room membership ("Whose room is this?" is also on each room); the child-safe switch.
- **Home rules**: rooms -> kinds -> devices, each with the five home actions (on/off, adjust, mode, close, open) as tick boxes per
  template, plus "own room only". Close is shown ticked and locked ("Locking and closing always work for everyone."). Open shows
  "Only people Zoe recognises can open or unlock, whatever is ticked." Device lists come from `home_devices`.
- **What can <person> do?**: pick person, area, action, optional target -> Yes / No and "Decided by: <rule in words>" (e.g.
  "Child template: Home, air conditioner, adjust: No"), or the floor's sentence. Also a full grid per area.
- **Recent refusals**: when, who, what (area, action, target name), the deciding rule in words; buttons "Allow this from now on"
  (creates the narrowest person rule that flips it: same person, action, target, scope; shows it before saving) and "Dismiss".
- **Care links**: carer, cared-for, the ten rights as tick boxes pre-ticked from the label defaults (1.5), expiry (optional).

### 9.3 Prompts (section 4.0 of the owner design, exact)

| trigger | prompt | answers |
|---|---|---|
| A person gets a template with `looked_after` | "Who are their parents or carers?" | pick people (each becomes a `parent_of` / `carer_of` label + care link with default rights); "Skip for now" (then the people list shows "Nobody looks after <name> yet") |
| A `parent_of` or `carer_of` label is added | "Let <carer> manage <name>'s routines, reminders and memories?" | the rights list, pre-ticked per 1.5, editable per item |
| A Visitor-template person is added | "Until when?" and "Which rooms?" | stored now as notes on the person (P5 turns them into expiry and room scope); "No end" / "All rooms" |
| The last carer is removed from a looked-after person | "Nobody looks after <name> now. Is that right?" | "Yes" / "Choose someone" |
| A save would leave nobody able to manage permissions | (refused) "Someone has to be able to change permissions. Give another person that first." | - |

### 9.4 Refusal sentences (Zoe, by voice and on screen)

Zoe says what is needed once per person per area per day, not every time (counter in `perm_refusals`).

| reason | sentence |
|---|---|
| `rule_no`, `no_rule` (person known) | "You can't do that here yet. Someone who manages permissions can change it in Settings." |
| `rule_no` when a carer link exists | "That needs <carer's name>. They can allow it in Settings." |
| `floor_unrecognised` | "I need to know who you are before I open anything. Try again so I can hear you, or use your phone." |
| `floor_strength` (management by PIN or voice) | "Changes like that are made on your phone or computer." |
| nobody identified, data areas | "I'm not sure who's asking. Tell me your name, or sign in, and I'll do it." |
| F1 route refusal (screen) | "Only someone who manages permissions can change this." |
| memory own_given (S-MEM-07) | "<Carer's name> added this one, so only they can change it." (today: "A grown-up added this one, so only they can change it.") |
| `rules_unavailable` | "I can't check that right now. Try again in a moment." |

### 9.5 API (`zd/routers/permissions.py`, prefix `/api/permissions`; answers 404 unless `household` is in `ZOE_PERMISSIONS`)

| method | path | body | who may call |
|---|---|---|---|
| GET | `/me` | - | anyone (nobody identified gets the Nobody template's `can` map); returns `{person, template, strength, manages: bool, can: {area: {action: bool}}}` |
| GET | `/templates` | - | `manage_permissions` (any strength >= pin for reading on the panel) |
| POST | `/templates` | `{name, copy_from?, looked_after, consent, child_safe_default}` | `manage_permissions`, strength session |
| PUT | `/templates/{id}` | same fields | same |
| DELETE | `/templates/{id}` | - | same; refused if builtin or in use |
| GET | `/rules?subject_kind=&subject_id=` | - | `manage_permissions` (pin to read) |
| PUT | `/rules` | `{upserts: [rule], deletes: [rule_id], preview: bool}` (one transaction; `preview` returns affected people and diffs without saving) | `manage_permissions`, session |
| GET | `/people` | - | `manage_permissions` (pin to read) |
| PUT | `/people/{ref}` | `{template_id?, child_safe_replies?}` | `manage_permissions`, session |
| POST | `/people/{ref}/reset` | `{area?}` | same |
| GET/POST/DELETE | `/care-links`, `/care-links/{id}` | `{carer_ref, cared_ref, rights{}, expires_at?}` | same (GET: pin) |
| GET/POST/DELETE | `/relationships`, `/relationships/{id}` | `{from_ref, to_ref, label}` | same |
| GET/PUT | `/rooms/{room_id}/members` | `{people: [ref]}` | same |
| POST | `/preview` | `{person_ref, area, action, target?, kind?, room?, owner?, visibility?}` | `manage_permissions` for anyone; any person for themself |
| GET | `/refusals?since=` | - | `manage_permissions` |
| POST | `/refusals/{id}/allow` | `{confirm: bool}` | `manage_permissions`, session |
| POST | `/refusals/{id}/dismiss` | - | `manage_permissions` |

Every write: F1 check, F2 check (in-memory recompile), `perm_changes` row, `compile()` + atomic write of `permissions.json`, response
includes the new `version`.

---

## 10. Risks and open points

**Decided 2026-12-06 (build coordinator):** the recommendation in each point below is adopted and is what gets built. Points
marked (owner) ship as editable defaults and are named in the switch-on message; none of them holds a PR.

Engineering points are for the session lead; points marked **(owner)** are household policy.

1. **People (contacts) production rule not compared** (D37). Recommendation: the P1a generator calls the production people
   checks as pure functions; if they cannot be called without a database, P1b compares against the `people_as_on_main` fixture and
   records any new disagreement here before seeding.
2. **Loading the kernel module from production by path** (4.2) is new in this repository (zoe-data imports `zoe_os` only in tests).
   Recommendation: do it by path with a contract test; if deploy layout makes that brittle, make `labs/zoe-os` an installable package
   in the zoe-data venv instead. Do not copy the file.
3. **(owner) Does a PIN count as "recognised" for opening the house?** Today no (`zd/home_opening.py:294-295`), and Telegram / text
   chat cannot open either under F4. Recommendation: keep both as today (PIN and Telegram cannot unlock); revisit with the panel
   identity work.
4. **Fixed `min_strength` values that are not floors** (pin for management, voice for medicine ticks and dream window by voice).
   Recommendation: keep them as code vocabulary in this build (they reproduce today), and expose them in Settings only if the owner
   asks; they are not on the floors list, so they are allowed to become data later without a design change.
5. **Seed care links "every adult looks after every child"** (3.2 step 5) reproduce today exactly but are many rows in a large house.
   Recommendation: keep them (marked `origin = seed_role`, shown as "added automatically, from the old rule"), and let the first-run
   prompt ask the owner to confirm or prune them.
6. **`household_authority.py` / `authority_table.json`** (log-only today, `ZOE_PROBLEM_LOOP`) is a second, role-keyed table of
   allow / ask_first / never. Recommendation: in the P3 household PR, replace its role axis with `decide` (never = a table No) and
   keep only its risk-based "ask first" (irreversible actions) as a confirmation policy, not a permission.
7. **Memory household-shared rows** (S-MEM-05): production has no explicit rule; the seed takes the child refusal from
   `memories_voice`. Recommendation: accept; the generator will show if any production path allowed it.
8. **Transactions** (`zd/routers/transactions.py`, 7 matrix sites) have no kernel area. Recommendation: map to a new data area
   `money` with the data actions and seed it from the matrix (admin / user yes, guest no); not a household management action.
9. **(owner) A child can now forget their own memories** (F5, the owner's floor). Confirmed by the owner's words; listed so the switch-on
   message to the household says so.
10. **(owner) Policy points carried as seeds, editable, worth one look at switch-on**: (A) reminders addressed to the house can only be
    marked done by their owner (D5) - many households would want anyone to; (B) the permissions audit (`perm_changes`) keeps who
    changed what even after that person is forgotten - recommendation: keep it as an audit like backups, or erase on forget if the
    owner prefers; (C) an MCP tool that asks to act for another person is refused instead of silently acting for the asker
    (R-HH-30) - recommendation: refuse.
11. **Kernel consent (`k/capability.py`)** is the last role reader and the riskiest to change (grants, reads of household events).
    Recommendation: its own PR after every area, with the existing capability tests unchanged and a generated consent truth table.
12. **Generated fixture size** (41 000 cases). Recommendation: gzip, deterministic order; if `validate` time grows by more than 20 s,
    sample 10 % in CI and run the full table in the nightly lane.
