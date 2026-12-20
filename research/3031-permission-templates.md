# 3031: What exists today for permission templates and settings

Map #3028 "one door for every decision Zoe makes". Read-only survey of `origin/main` at f238a4c7b (2026-12-20), plus the design notes outside the repo. File:line evidence is from `services/zoe-data/` unless stated. No live service, DB or env was touched.

## Summary

Owner direction: permissions are settings with editable starting templates (admin, adults, children, visitors), per profile x area x action, per room, per device, with only a few fixed floors.

- A complete, owner-approved design already exists: `docs/architecture/permissions-settings.md` (1525 lines, status "approved design ... P0 merged, unset live; P1 onward not built"). It defines floors F1-F6, scopes, a conflict rule, 37 recorded disagreements (D1-D37), seed rows, a store, a settings UI and a build plan P0-P5.
- Only P0 (one identity vocabulary) is built. Everything that makes it a settings model is not. There is no permission-rules table (latest alembic migration is `alembic/versions/0088_drop_openclaw_run_state.py`; the spec's `0086_permissions_store` is unbuilt, and `0086`/`0087` are reminder migrations), no `k/permissions.py` decide function, no `/api/permissions` router, no template editor UI.
- Two real, editable stores exist and are the only things an admin can change today: per-device `who` (`home_devices`, 3 values) and the per-role capability matrix (`role_capability_matrix`, with an admin API but no settings page). A third, carer grants for routines, is editable on the panel.
- The existing pieces disagree on vocabulary (5 role sets), on who may do what (the spec's D1-D37), and on granularity (bool vs 3-state vs 3-level vs closed-code).

## 1. What is built, piece by piece

### 1.1 `permissions_identity.py` (P0, 118 lines, flag `ZOE_PERMISSIONS`)
- `TEMPLATES = ("admin","adult","child","visitor")` at line 44. This is exactly the owner's four templates, but only as a classifier. It is derived from account facts, not stored or editable.
- `ADMIN_ACCOUNT_ROLES` (5 spellings: admin, family-admin, super_admin, owner, administrator, line 33), `ADULT_ACCOUNT_ROLES` (5 + the admin set), `CHILD_ACCOUNT_ROLES` (5), `MINOR_MODES`, `NOT_A_PERSON`.
- `template_of()` (line 62) resolves role + minor flag to a template. `matrix_role()` maps template to the 3-row guest_policy matrix (admin->admin, adult and child->user, visitor->guest, line 45).
- `who()` returns `Who(person, strength, panel_room)`; `STRENGTHS = none|claimed|pin|voice|session` (line 46). `panel_room` is carried but nothing consumes it yet.
- `PERMISSION_ELEMENTS` has 17 names (line 22: `identity`, `compare`, then 15 area names `home` ... `household`). Only `identity` is wired; `ZOE_PERMISSIONS` is read at 12 sites outside tests (`typed_env.flag("ZOE_PERMISSIONS")`), in 12 files (auth, guest_policy, comm_prefs, dream_window, manner_block, memory_curation, mcp_server, routers/panel_auth, routers/portrait, flag_registry, permissions_identity).
- Reuse: this is the template identity layer. A template model keys on `template_of()`; it needs no new role vocabulary.

### 1.2 `guest_policy.py` capability matrix (386 lines)
- Roles `FIXED_ROLES = (admin, user, guest)` (line 125). Admin and user share one matrix (`default_capability_matrix`, lines 142-208: `"admin": user_matrix, "user": user_matrix`). So admin and user are identical today.
- Size of the grid per role: 13 pages (`PAGE_IDS`, line 78), 13 feature domains with 63 actions (`FEATURE_ACTIONS`, line 84), 59 voice intents (20 `PUBLIC_HOUSEHOLD_INTENTS` line 23 + 39 `USER_SCOPED_INTENTS` line 57), 2 UI action classes over 22 UI action types (`UI_ACTION_CLASSES`, line 100). Booleans only (allow/deny), no ask.
- Stored and overridable: `role_capability_matrix(role, matrix_json)`, loaded by `get_matrix_for_role` (line 224, merge over defaults; unknown keys dropped, so it cannot add rules). Seeded at `database.py:95-105`.
- Admin API: `routers/capability_matrix.py` (`GET /me`, `GET ""`, `PUT /{role}`, `POST /reset-defaults`, lines 40-111; `require_admin`). The UI has no page for it: a grep of `services/zoe-ui/dist` finds no consumer (only `js/auth.js`/`sw.js` mention capability).
- Gaps vs the owner direction: a role row, not a per-profile row; no room/device scope; no "ask" state; a child is folded to guest unless `identity` is listed (spec D33; `_canonical_role` lines 212-221); voice intents are a flat bool per intent, not per action.
- Reuse: it is the closest existing "role x area x action" grid, and its page/feature/action vocabulary is a ready-made action list for lists, calendar, notes, etc.

### 1.3 `household_authority.py` + `authority_table.json` (333 + 126 lines)
- Data-driven (`authority_table.json`): 17 classes x 5 roles (owner, adult, child, guest, unrecognised_voice) -> allow / ask_first / never, plus 31 intent->class mappings. Has a risk level per class (low/high/irreversible).
- Floors enforced in code that data cannot loosen (docstring lines 8-19: 7 floors; fail closed with `table_invalid`). This is the only existing place with a settings-style table plus floors-in-code, so it is the pattern to copy.
- Wiring is log-only: `shadow_check` from `POST /api/system/intent-dispatch` when `ZOE_PROBLEM_LOOP` is shadow/on (docstring lines 27-30). It decides nothing today.
- It adds a third state (`ask_first`) that the matrix and the doors do not have, and a fifth role (`unrecognised_voice`) that is the right word for "nobody identified". It maps by intent, not by area x action, and has no room or device scope.
- Reuse: the 3-verdict set, risk floors, fail-closed loader, and the idea of a class per intent. Missing: per-profile rows, editing, scope.

### 1.4 Home control (the only per-device, per-room-adjacent setting)
- `RESTRICTED_MAY` is NOT in `home_control.py`/`smart_home_service`. It is in `action_doors.py:149` (frozenset: `{light,fan,plug,heating,media,other} x {on,off,set}` = 18 verbs, plus `media.quieter`, `scene.lights`, and `CLOSE_FREE` = `lock.close`, `cover.close`; 22 entries). A second copy is in `labs/zoe-os/zoe_os/home_door.py` (its `QUIET_FREE` is at line 86); a contract test `tests/test_os_shadow_contract.py:747-767` fails if they differ, and `tests/test_actions_kernel_door.py:1501-1532` pins a third copy of the set.
- Model: two levels only (full adult vs restricted: `household` child / `guest`), `open_to()` at `action_doors.py:~182` is "THE ONE PLACE" and its docstring says "A per-person grant or denial belongs HERE and nowhere else" (it ignores `actor`). A verb is `<kind>.<act>.<who>`.
- Per-device setting: `home_devices.py` (`who` = everyone | household | adults, line 41; 8 kinds, line 40; defaults line 45: only light is `everyone`; cover/lock forced adults). Table `home_devices` from `alembic/versions/0085_home_devices.py`. Settable by an adult via `routers/rooms.py` `PUT /devices/{entity_id}` (line 340, `require_adult`). UI: `zoe-ui/dist/touch/home.html:4299` draws the three-way `who` chooser; `:4248` shows an "adults" badge.
- Rooms exist (`alembic/versions/0026_zoe_rooms.py`: `rooms`, `room_devices`) but have no link to people, so "own room" has nothing to read (design note section 2, finding 2). `permissions_identity.Who.panel_room` is the placeholder.
- `home_control.send` (132 lines) is the one sender and asks `home_opening.refused` first on every path, flag or no flag (docstring lines 8-14). The kernel door is only consulted with `ZOE_OS_HOME=kernel`.
- Disagreement: with the flag off (the default per the spec; "switched on live 2026-12-06"), only `home_opening` applies and plugs/heating are open to everyone (spec D31, citing `home_control.py:104-110`). With it on, the table above applies. Also D26/D29/D30 (fallback levels differ when the kernel is down).
- Reuse: `home_devices.who` is the seed of "per device"; `kind.act` is the seed of "per action"; `QUIET_FREE`/`CLOSE_FREE` are the seed of the floor "stop, quieter, close always work" (spec F3).

### 1.5 `home_opening.py` (362 lines) - a floor, not a setting
- Unlock/open is adults-only on a positively-adult account or a verified voice session on the panel (docstring lines 1-18); adult-only also covers unnamed-reach commands, unlisted (domain, service) pairs, scenes that open. Runs first in `home_control.send` regardless of any flag.
- This is the template for fixed floors F4 (unrecognised never opens the house) and the "kernel unreachable" rule. It uses `manner_block.is_adult`, not `permissions_identity.template_of`; it is not on the identity resolver.

### 1.6 `panel_principal.py` (514 lines)
- Decides "anyone at the panel" by device token, kiosk credential or registered address (docstring lines 8-32). `may_control_home` (line 370) and `record_turn_home_control` (line 427) carry a stricter second verdict for house control. Constants: `PANEL_ACTOR`, `SHARED_OWNER_IDS` (line 66), `HOUSEHOLD_OWNER_ID`.
- It is the "nobody identified" source (`Who(None, "none", panel_room)`): the model gets its `unrecognised` identity here.
- Three-way: `require_member_or_panel`, `require_member`, `member_or_panel` (lines 477-501) are fixed, code-level gates, not settings.

### 1.7 Routines and alarms `can_*` (ownership code, not roles)
- Alarms: `alarms.py:220-232` `can_see`, `can_edit`, `can_silence` read ownership + `Viewer.panel` only.
- Routines: `routines_store.py:437 can_see`, `:444 can_edit`, `:452 can_tick`, `:653 can_manage`, `:1341 may_tick_for`, `:1606 may_read_status`. Carer grants are the one editable per-pair permission: `/api/routines/carers`, UI `zoe-ui/dist/js/household-permissions.js` mounted at `touch/home.html:4783-4789` ("Permissions" section, admin session only, flag-dark behind `ZOE_ROUTINES`). Each carer role starts from a template (parent/guardian: everything; carer: everything but medicine) and the admin adjusts each pair. That is already "editable starting template" for one area.
- Other `can_/may_` in prod: 7 of the relevant kind (`guest_policy.can_use_voice_intent` :343, `can_use_ui_action` :359, `memory_authority.may_override` :514, `panel_item_card.may_act` :142, `dream_window.may_change` :156, `omi_voices.may_learn` :138, `proposal_board_bridge.may_auto_execute` :43).
- Reuse: ownership structure (mine / someone else's private / household) stays code; only role checks become lookups (design note v2 section 0).

### 1.8 Design notes and the spec
- `docs/architecture/permissions-settings.md`: the build contract. Floors F1-F6 (lines 34-49), scopes (67-81: anywhere, own_room, anyone, household, house, cared_for, own, own_given), conflict rule (271-288: person > template, item > room > kind > area, named action > `*`, No wins a tie, no rule = no), tables/compiled form (376-568), 37 disagreements (691-733), seed rows (735-895), PR plan P0-P5 (945-1034), a clean-up register of ~250 decisions (1035-1342; 14 sections), settings UI + API (1397-1485), open points (1486+). Heading structure is 55 `#` headings.
- `~/.zoe/agent-tools/fleet-2026-11-28/permissions-design.md` (280 lines, v1): two fixed home levels, one setting per area. Superseded.
- `.../permissions-design-v2.md` (309 lines): "a grid an admin sets, enforced by the kernel"; 13 area rows (alarms+timers merged); cell = area x action class per entry; entries = each member, each named guest, one "Nobody identified". The preset is the account role; "same as <profile>" writes cells. Superseded in detail by the repo spec but it holds the clearest one-table view.
- `permissions-deep-dive-2026-12-06.md` (205 lines, in worktree `.claude/worktrees/zoe-conversational-experience-014541/working-notes/reference/`): owner prompt; about 250 hard-coded decisions, 14 kernel rule tables, at least 8 definitions of adult/child/admin, 96 test files pin outcomes (13 kernel + 83 service). Section 4.0 (binding): templates have names, not meanings; "no code asks 'is this an adult?'"; relationship labels describe, care links (parent/carer) are the only relationship the system acts on. It names the two owner examples that cannot be done today: air con on but not temperature (device setting is one value for all actions), and only their own room.
- Kernel (`labs/zoe-os/zoe_os/`): 14 door files hold the rule tables (home_door 170 lines, memory_door 75, notes_door 74, people_door 74, routines_door 101, etc.) and `capability.py` (a roster-level capability rather than a table).

## 2. What a single template model reuses

| Piece | Reuse |
|---|---|
| `permissions_identity.template_of`, `who`, `STRENGTHS` | Identity input and the four templates; already named correctly |
| `guest_policy` action vocabulary (13 features, 63 actions, 59 intents) and `role_capability_matrix` store + admin API | Seed rows for the data areas, an existing PUT endpoint, a merge-over-defaults loader |
| `authority_table.json` verdict set + floors-in-code loader | The allow/ask/never model and the fail-closed floor pattern |
| `home_devices.who` + `kind.act` verbs + `QUIET_FREE`/`CLOSE_FREE` | Per-device and per-action seed; fixed floor F3 |
| `rooms`/`room_devices` tables, `routers/rooms.py` | Per-room scope (needs room membership of people) |
| `household-permissions.js` carer grants | "Template then adjust per pair", UI mounting on the panel and a Permissions section already present |
| `home_opening.py` | Floor F4 (never open for the unrecognised), keep as code |
| `panel_principal` | The "nobody identified" source |

## 3. What is missing

1. A rules store with person, template, area, action, target (item/room/kind/area) and scope columns, and a compiled form (spec section 3, P1; nothing built: no `permissions_store`, no `k/permissions.py`, no `/api/permissions`).
2. One decide function the doors call. 14 kernel door tables and their production mirrors (about 250 decisions) are still separate code.
3. Per-person rules and room membership (rooms have no people link; `open_to` ignores `actor`).
4. A settings page for templates. Neither the matrix API nor the authority table has a UI; only per-device `who` (touch/home.html) and carer grants have.
5. A third state `ask` in the doors and matrix (only `authority_table.json`, log-only, has it).
6. Action classes finer than "one value per device": air-con on/off vs set temperature (spec 1.3 closed vocabulary exists on paper only).
7. Flag wiring for 15 of the 17 `ZOE_PERMISSIONS` elements (only `identity`).
8. Tests generated from the table instead of 96 pinned files (spec section 8).

## 4. Where the pieces disagree

| Topic | Evidence |
|---|---|
| Who is admin: 5+ sets | `permissions_identity.py:33` (5 spellings); `auth._ADMIN_ROLES`, `memory_curation.ADMIN_ROLES`, `comm_prefs.OWNER_ROLES`, `dream_window` (admin+owner), `mcp_server._ADMIN_ROLES`; spec D17 and register 7.1. 14 inline literal admin checks remain in non-test code (`role == "admin"`/`_ADMIN_ROLES` grep), 91 `require_admin` uses |
| Template count | guest_policy has 3 roles with admin == user; authority_table has 5; permissions_identity has 4; home has 2 levels (full / household / guest = 3 `WHOS`) |
| Child | guest_policy folds child into guest (D33, `guest_policy.py:212-221`) unless `identity` is on; kernel treats child as a member |
| Verdict states | matrix: bool; authority table: allow/ask_first/never; home: everyone/household/adults; doors: yes/no with `ask` counting as no until P5 |
| Doors vs services | 37 recorded disagreements (spec section 5.2): kernel stricter in D1, D4, D7, D18, D23, D29, D32; production stricter in D2, D3, D5, D6, D8-D16, D19-D21, D24, D25, D30 and others. Seed takes the stricter of the two |
| Home with the kernel flag off | plugs/heating open to everyone (D31); with it on, `RESTRICTED_MAY` applies. Fallback when the kernel is down is the guest level for a child (D26), unlike the kernel's household level |
| `RESTRICTED_MAY` triplicated | `action_doors.py:149`, kernel `home_door.py`, `tests/test_actions_kernel_door.py:1501`; held equal only by a contract test |
| Unrecognised voice vs panel vs guest | the kernel gets one "via = panel" for all three (design v2 section 0); authority_table separates `guest` and `unrecognised_voice`; `panel_principal` separates the panel from a guest session |
| `is_adult` | `home_opening` uses `manner_block.is_adult`; the kernel uses roster roles; `permissions_identity` a third classifier (D28) |
| Admin in the kernel | does not exist (deep dive section 2); admin checked only in the service |
| Forget | owner rule "forget can never be blocked" vs a child's own forget being refused (D13; spec F5 settles it) |
| Doc status | the spec header says P1 onward not built; `permissions_identity.py` docstring and flag registry agree. The deep dive says "about 130 stored cells nobody can edit" (the matrix: 13+63+59+2 = 137 cells per role) |

## 5. Verdict for the single template model

Build per the existing spec rather than starting again: P0 identity is done; the remaining work is P1 (store plus compiled form plus decide, labs only), then door-by-door wiring, then the settings page. Reuse the vocabulary and stores above as seed data. The things most worth deciding early: (1) fold `RESTRICTED_MAY`/`home_devices.who` into rules as the seed for home, so the triplicate copies go; (2) adopt authority-table's `ask` as the third state everywhere; (3) the "own room" scope needs a room-to-person link before it can mean anything; (4) keep ownership logic (`can_edit` on alarms, routines) in code and replace only the role checks.

Sources are the file paths and lines above; counts were taken with grep/ast on the worktree checkout of `origin/main` f238a4c7b.
