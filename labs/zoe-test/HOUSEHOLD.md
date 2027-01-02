# Write cases and the fake device hub: design

Status: the runner side of write cases is built and CLOSED in code (`live.HOUSEHOLD_WRITES_OPEN = False`). It cannot
run live until follow-ups 1 and 3 are on the box. The fake hub is design only. Read from the service code on 2027-01-02.

## 1. The test household is the made-up user itself

No new account or marker. A `demo_ztest_<hex>` user already owns what it writes, IF the write is a private one:

| said | where zoe-data files it | usable |
|---|---|---|
| "... to my personal list" | the speaker's own list (`list_service.PERSONAL_LIST_TYPES`), created private | yes |
| "remind me to ..." | `reminders.user_id` = the speaker, private (`models.ReminderCreate`) | yes |
| "... to the shopping list" | THE family list, whoever speaks | never |
| a calendar event | the speaker's row, but family-visible unless it is a health event (`conversational_visibility`) | no |
| a note | the speaker's own, private | later (same shape) |

**Before.** A case holds only an item, one to five plain words. The sentence is a fixed template in `household.py`, so no
case text can name a shared list, a person, a time or a device. A reply may claim only that one write; a claim of any
other, or a write-shaped action field, still halts.

**What is counted** (`statecount`, unchanged: row counts by time, no content, no ids; any user, all ten tables):
1. after each turn, rows of the one expected table since that turn began: exactly 1, else the check fails;
2. after the made-up user is erased, rows of ALL ten tables since the case began: 0.

The second count carries the proof. The erase removes only the made-up user's rows, so a row still there is its own left
behind, or someone else's that was created or changed. Both halt the run.

**What stops the run:** a row left (`household_rows_left`, exit 4); a users row still referenced, which also covers
tables that are not counted, such as scheduled sends (`household_write_by_state`, exit 4); a claim of another write
(exit 4); a count that cannot be read (`household_unproved`, exit 5). Without the count credential, or when the
service did not report the erase in the preflight, the case is `not_run` and nothing is sent for it.

**Limits.** A household member using Zoe during a case halts the run: the safe direction, but choose a quiet time. Not
seen: a deleted real row, and the changes that set no `updated_at` (README, "What the count cannot see"). The counts
prove that one row was written, not its words: nothing here reads content.

## 2. The fake device hub

Today a made-up user's "turn on the lamp" reaches the REAL bridge: `panel_principal.may_control_home` treats it as a
member. Only the runner's refusal of `requires_hub_fake` prevents it. The bridge address is one environment variable
for the whole process (`ZOE_HA_BRIDGE_URL`), copied at import in `zoe_agent` and `routers/ha_control`. There is no
per-user or per-request override.

**Routing by user inside the live service is not recommended.** Commands share one sender (`home_control.send`), but
reads do not (`smart_home_service._ha_get`, `home_runnables`, `mcp_server`, `panel_config`, and more), so the choice
would sit in every reader, in the path of every real command, and one missed place either moves a real device or
answers a real person from the fake.

**Recommended: a separate lab process, where the real bridge is not configured at all.** zoe-data's own code, started by
hand with `ZOE_HA_BRIDGE_URL` at a stub on loopback, a scratch PostgreSQL database and its own data directory. No real
person can reach it and it has no route to the real house, so nothing decides by user.
- The stub serves `GET /entities` (with `?domain=`), `/lights`, `/switches`, `/sensors`, `/scenes` and `POST
  /devices/control`, `/scenes/activate`, for a few invented entities held in memory. The verdict is the stub's own state.
- **The trap:** the brain sidecar calls its tools at ITS `ZOE_DATA_URL`, the live service. A lab process that used the
  live sidecar would act on the real house through it. The lab needs its own sidecar pointed at the lab process, or must
  refuse to start with the `flue` backend. Until then it can prove only commands answered without the brain.
- It must refuse to start if the bridge address is not its stub, or the database is not the scratch one.

The same process would also hold shared-list and family-calendar cases, which section 1 never can.

## 3. What each needs from the service

| piece | touches | needed for |
|---|---|---|
| templates, claims, counts, the proof, three public cases | `labs/zoe-test` (built) | write cases |
| follow-up 1: the forget erases the made-up user's household rows | `services/zoe-data` | the first live write case |
| follow-up 2: a made-up user can never command the real house | `services/zoe-data` | safety, independent of this lab |
| follow-up 3: a made-up user's list change is not broadcast | `services/zoe-data` | the first live write case |
| the lab process and its stub | lab only | home-control cases |

**Follow-up 1.** `POST /api/memories/users/{id}/forget-synthetic`, after `delete_user` and before the users-row step,
behind that route's existing id gate and nowhere else, under the member's erase gate and in one transaction: hard-delete
the rows whose owner IS that id from `list_items` (by the owner of the list), `lists`, `reminders`, `notes`,
`journal_entries`, `events` (with alarms and attendees; family-visible ones too), `people`, `open_loops`,
`proactive_pending` and `proactive_scheduled`, soft-deleted rows included, and cancel their scheduled jobs. Never touch
a row by its words or its time: an item the made-up user put on someone else's list has no author column, so it stays
and the count halts the run. Answer `"household_rows": {"removed": n, "left": m}`, `left` counted after the commit. Any
failure leaves the field out. Add the field to `test_zoe_test_reply_contract.py`, and test on scratch PostgreSQL that
another member's rows are byte-identical afterwards. Today nothing erases these rows (`forget_reach.py` lists lists,
items, notes and reminders as gaps).

**Follow-up 2.** `home_control.send` raises its refusal when the acting id is harness-shaped
(`user_filters.FORGET_SYNTHETIC_RE`, which no allowlist can switch off), before the adults-only check, for every sender, whatever any flag says.

**Follow-up 3.** `intent_router._notify_lists_ui` broadcasts a list change, with the item's words, to every socket on the
`lists` channel, with no user scope. Skip it for a harness-shaped id, or scope it to the list's owner.

**Opening.** Once follow-ups 1 and 3 are deployed, a one-line PR sets `HOUSEHOLD_WRITES_OPEN = True`. The sealed kinds
(`list_add`, `reminder_add`, ...) stay refused; scored write cases need a re-pinned set with these kinds.
