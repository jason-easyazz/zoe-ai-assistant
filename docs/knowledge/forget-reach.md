---
type: Reference
title: Forget reach - where per-member data lives and what forgetting does about each store
description: The inventory behind "forgotten means forever" (architecture deep dive A6, 2026-10-18) - every Postgres table, file log, palace store and backup that can hold a member's words, voice or face, whether the member erase and the entity forget reach it, the known gaps, the 35-day backup rule, and the retention of the local utterance-text logs.
tags: [privacy, forget, retention, backups, inventory, router-shadow-log]
timestamp: 2026-10-18T11:30:00+08:00
---

# Forget reach

The owner rule (2026-10-05/06): **forgotten means forever**. Before 2026-10-18 it was true for the palace and Postgres and false for
the box: the router shadow log kept ~10.8k raw utterances beside its hashes, a retired training job kept a copy of conversations,
backups kept everything. This page is the inventory and the policy. The inventory is **code** - `services/zoe-data/forget_reach.py` -
and `services/zoe-data/tests/test_forget_reach_inventory.py` (`ci_safe`) fails when it drifts:

- a new Postgres table with a `user_id` column (or one that references such a table) has no entry;
- a new `*.jsonl` / `*.sqlite` / `*.db` sink or Chroma collection is covered by no entry's markers;
- a "reached" store names an eraser that does not exist or that the forget path never calls;
- a known gap is missing from [open-problems.md](open-problems.md) (`forget-reach gaps:`), or the ledger lists one that has been closed;
- the backup scripts no longer match the retention below, or this page is stale (`python3 services/zoe-data/forget_reach.py --write docs/knowledge/forget-reach.md`).

## The two forget paths

| path | trigger | entry point | reaches |
|---|---|---|---|
| **member** | admin `POST /api/users/{id}/forget` (right to be forgotten) | `MemoryService.delete_user` | the palace + audit trail (physically erased), exact words, night mind, struggle rows, restraint, reply sources, commitments, pendant recordings/voices/devices, day reviews, the contact model and learned voiceprints, connected accounts with their secrets and sync runs, the member's own email addresses / phone numbers, their calendars and synced events (feed plumbing Stage 0, 2026-11-13; calendar-less local events are an owner decision), and (since A6) the text layer of the local utterance logs |
| **entity** | "forget Dana" | `intent_router.memory_forget_entity` -> `memory_forget_cascade.cascade_forget` (+ `forget_redact.on_forget`) | the same stores by name, plus the derived rows (portrait, card, loops, candidates, people + edges, attendees), the verbatim transcript (redacted in place), the contact model, and the local text logs (cascade step `text_logs`) |

A store can be reached by one path and not the other; that asymmetry is what `status: gap` records.

A **nameless** forget (a turn, a topic, a row: `memory_forget_cascade.forget_derived`) writes no ledger entry. A derived step it could
not clear leaves a wordless `derived_<step>` marker; `retry_pending` (nightly pre-read, next forget) then clears that store for the
member whole, the safe over-forget, since the forgotten words were never stored. The obligation is written FIRST: before the
forget removes its first source (a turn's words, a row) `owe_derived` marks every `derived_<step>` pending, and `forget_derived`
clears only the markers that forget set, once their stores are clear. A crash or an early return in between leaves the markers, so
the retry finishes the erase although nothing identifies the copies any more. A `derived_database` marker stays until both of its
substeps (open loops, proactive candidates) succeed.

## Local utterance-text logs (A6)

`services/zoe-data/local_text_logs.py` owns the JSONL logs that keep words:

| log | file | what expiry does | forget |
|---|---|---|---|
| router shadow log | `services/zoe-data/data/router_head_shadow.jsonl` (+ `.N` segments) | **strips** `utt_text`; the hash and routing features stay | entity: the record naming the entity is dropped whole; member: the text layer of every record is cleared |
| intent-miss log | `~/training/data/intent-misses.jsonl` | **drops** the record | same |
| voice STT log (flag-dark) | `$ZOE_VOICE_STT_LOG` (`~/.zoe-voice/voice_stt.jsonl` + `.1`) | **drops** the record (ISO `ts`) | same; only while `ZOE_FORGET_REACH_EXTRA=on` (default off), which also reaches the opt-in Telegram STT capture dir (`erase_capture`: a pair naming the entity, every pair on a member erase) |

STT rotation and append share the eraser's thread lock and file lock, covering the whole segment pass.
The capture writer and eraser share one resolver: `ZOE_TELEGRAM_STT_CAPTURE_DIR` must expand to an absolute, non-root path without
parent traversal (relative settings are refused). Capture operations open directory components without following symlinks and
use the resulting directory descriptor for file operations, including deletes; a renamed directory cannot redirect the sweep.

- **Retention:** `ZOE_TEXT_LOG_RETENTION_DAYS`, default **30** (`keep` = no limit, `0` = keep none). The hourly `zoe-log-rotate` job applies it
  (`scripts/maintenance/rotate_service_logs.py`); `scripts/maintenance/redact_router_shadow.py` does the same once, with a backup and
  `--dry-run`, and `--all` for the whole corpus. The sweep takes `ZOE_TEXT_LOG_RETENTION_DAYS` / `ZOE_ROUTER_HEAD_LOG` from the zoe-data env
  files (`<repo>/.env`, `services/zoe-data/.env`; parsed by the script, and loaded by the unit's `EnvironmentFile=-`), so a `keep` set there
  is honoured. `--drop-backup` exits non-zero and says the backup is still present when it cannot delete it.
- **Why text is kept at all (router self-training):** the miner (`labs/router-selftrain`) reads `utt_text` directly, but it can also recover
  the words by re-hashing `chat_messages.content` and joining on the 12-hex hash (BOOTSTRAP). Stripping an old record therefore only loses
  the turns that never reached `chat_messages` (~40% in the first measured run). The loop is weekly and dark, so a 30-day window covers it; mine the
  backlog before the first sweep if you want the old text (`ZOE_TEXT_LOG_RETENTION_DAYS=keep` pauses the sweep).
- **Owner tags (`ZOE_TEXT_LOG_OWNER_TAG`, default `off`):** with it off the lines carry no user id, so a member erase clears the text
  layer household-wide (hash-only rows hold no words and stay). The owner overruled that design on 2026-12-16 ("tag everything"): with it
  `on`, every NEW line of the three logs carries an `owner` field added after the existing ones - the speaker's member id,
  `@named-guest` (a named guest the server matched by voice), `@guest` (a generic guest principal: nobody named) or `@unknown` (nobody
  identified). The tag is the identity the turn's own writes are attributed to (a voice-identified member, or a fresh-PIN member at the
  panel). A voice turn writes lines before its speaker is known (the STT line when the clip is transcribed, the router lines before
  `voice_command` resolves a fresh PIN member, a binding or a named guest), so every line it writes while the speaker is pending is HELD
  unchanged (same `ts`, fields and erase epoch; `local_text_logs.open_turn` / `submit_line`) and written once the turn resolves its
  speaker, tagged with them, on one writer thread off the event loop (in order). A turn that never gets that far writes them when its
  request ends, tagged with the latest speaker known: a named guest (`@named-guest`) or member the voice matched before routing, else
  the request's authenticated principal (a member's own transcription request is theirs), `@unknown` only when there is none. A member erase (`erase_all_text(user_id)`) then:
  - **theirs goes:** every line tagged with that member is dropped whole (hash and features too);
  - **cannot-tell goes too:** every line that cannot say whose it is (untagged, `@unknown`, a generic `@guest`) gets main's household-wide
    rule - dropped from the intent-miss and STT logs, text stripped from the router log - because it may be that member's words;
  - **another member's lines and a named guest's lines stay.**

  It reaches the rotated segments exactly as before, under the same lock. A second erase finds nothing to change. The recall-gate trace
  and the Telegram capture corpus stay household-wide.
- `~/training/data/production-feedback.jsonl` (message + reply verbatim, no retention) is **no longer written** unless
  `ZOE_TRAINING_FEEDBACK_LOG=1`.

## Backup policy (decided 2026-10-18)

Forget cannot rewrite a tarball or a Postgres dump, so the rule is: **backups age out, and nothing is restored without re-applying the forget.**

- Automated backups are bounded at **35 days**: Postgres 7 daily + 4 weekly (`postgres-nightly-backup.sh`; a test pins `daily + 7*weekly <= 35`),
  MemPalace tarball 7 daily. Biometric table data (`learned_voiceprints`, `omi_segment_embeddings`, `omi_voice_clusters`, segments) is excluded from
  dumps; the enrolled `speaker_profiles` / `face_profiles` embeddings are in them for up to 35 days ([biometric policy](biometric-retention-policy.md)).
- The plaintext JSON exports are redacted by the forget ledger, nightly and on demand (`scripts/maintenance/redact_backups.py`, `forget_redact.py`).
- A one-off backup an owner script makes (`~/.zoe/backups/router-shadow-<ts>/` holds raw text, `migrate-hermes-env-<ts>/` holds secrets, `dead-units-<ts>/` holds retired unit files; mode 0700) is **deleted
  within 14 days, enforced**: the hourly `zoe-log-rotate` job runs `local_text_logs.prune_adhoc_backups`, and the job exits 1 if it cannot (fail closed). Each
  script also prints the path and the `rm -r` line. Hand-made dumps in `~/.zoe-backups` older than that are a ledgered cleanup, not a policy.
- After a restore from a backup older than a forget, **re-issue the forget**: the ledger table (`memory_forgotten`) is restored with the data it protects, but a
  restore from before the forget has neither.
- Off-box backups do not exist yet (deep dive finding 5); when they do, they inherit this rule and the 35-day bound.

## Stores outside the per-member inventory

The inventory below covers every table with a `user_id` column or a reference to one (`forget_reach.discover_user_tables`); a
`STORES` entry for any other table fails `test_no_inventory_entry_names_a_table_that_no_migration_creates`. Household tables with no
member column are therefore recorded here instead, each with why neither forget path applies and what bounds it:

- `presence_observations` (alembic `0064`, `presence/ha_presence.py`, flag `ZOE_HA_PRESENCE`, default off): one row per debounced
  home / away / unknown change of an HA `person` / `device_tracker` entity - `sha256(entity_id)`, the state, the time, `ttl_s` 180.
  No words, no member id, no GPS or attributes (the poller keeps only `state`). Not reachable by the ENTITY forget (no text to match
  a name against) or the MEMBER erase (no mapping from an HA entity to a Zoe member is stored). The hash is unsalted, so a key is a
  pseudonym a reader could reverse from the HA entity name, not anonymous: the bound is retention - while the flag is `shadow` / `on`
  the poller deletes rows older than 14 days (`RETENTION_S`). With the flag `off` nothing runs, prune included: retiring the reader
  means `DELETE FROM presence_observations` (or the `0064` downgrade). Revisit (an inventory entry, or a salted key) the day a member
  id or an inferred-presence table joins it.

## Adding a store

Add a `Store` to `forget_reach.py` (`TABLES` for a Postgres table, `OTHER` for anything else): `reached` with the eraser(s), `out_of_scope` with a one-line
reason, or `gap` with the reason AND the key in the `forget-reach gaps:` line of [open-problems.md](open-problems.md). A table that holds **words** cannot be
`out_of_scope`. Then regenerate the table below. A store of words also needs its row (and its writer's `WRITE_SITES` line) in the [household-text inventory](household-text-inventory.md), whose test fails otherwise.

## Forget completeness (what a layer SERVES after a forget, 2026-11-05)

The inventory says which store the forget path erases; `services/zoe-data/tests/test_forget_completeness_probe.py` (`ci_safe`) says what each
DERIVED layer still serves. Every layer in its `LAYERS` table is driven through its real serve function over in-process fakes in three arms:
**forgotten** (ledger + the layer's own erase: the name is never served, a control name still is), **erase_missed** (ledger only - a failed or
pending cascade step, a row derived later: a `serve_wall` layer still withholds it, an erase-only layer serves it, and the test asserts the recorded
answer both ways), and **control** (the layer's hooks off: the name IS served, so the instrument is not blind).

- Serve-walled (a strict ledger check at read time, fail closed on an outage): exact words, night mind (cold and cached), the digest transcript
  loader, the what-do-you-know / Memories wall reads (`provenance_answers.gather`, also behind `memories_voice`), the recall-every-turn packet,
  person profiles, the user-model card, contact offers (`pending_suggestions`), day-review candidates.
- Erase-only (the cascade or the forget handler's sweep is the only wall): the palace reads, the portrait, the relationship graph, open loops,
  proactive candidates. Ledgered in [open-problems.md](open-problems.md) (`forget-completeness erase-only layers`), as are the layers the probe
  cannot reach in-process (the Flue sidecar's card cache and transcript store, the llama prefix/KV cache, the unmerged now card).
- Adding a derived layer: a `Layer` row + a `Probe` class (seed / erase / served / disable). A new layer that is erase-only goes in the open-problems
  line; one the probe cannot drive goes in `UNPROBED` and that line.

## Forget commands are never mined (QA round 10a, 2026-11-14)

What happened, by shape: a member taught a fact about a relative ("my brother <name> lives in <place>"), then said "forget that I
told you about my brother". That is a TOPIC forget (`forget_topic.py`): it erases the rows, words, notes and offers holding the
topic, but writes no `memory_forgotten` entry. The command's own saved turn was on the record, so idle consolidation (and the
nightly digest, inside its lookback) re-read it, the extractor paraphrased it ("the user told Zoe about their brother"), and in a
fresh session the household recall block served that row: "I do have a record of a past conversation about him". The fix is at the
source: `turn_forget.is_forget_instruction` (the union of the existing detectors: `forget_topic.parse`, `turn_forget.is_forget_turn`,
the entity-forget pattern) makes `routers/chat._save_chat_message` save a forget command `off_record` (every off-record-honouring
reader leaves it out: idle consolidation, the digest loaders, the fast-path context, exact words, the pronoun lookback) and
`memory_digest._skip_forgotten_turns` skip one saved before the fix (`services/zoe-data/tests/test_qa10_forget_command_leak.py`).
Rows already minted that way are found by `scripts/maintenance/forget_command_rows_audit.py` (read-only, counts per member index
and writer, row ids only to a 0600 file; a row is cleaned only when its own provenance - `source_excerpt` or `user_turn_id` - links
it to an ACTUAL forget-command turn of that member (turn id, or the excerpt equal to that turn as saved) AND every source turn in the member's full on-the-record transcript is a forget command (a re-teach keeps it;
an unreadable transcript makes it `unclear`; a row the member's own word or an operator stands behind is an `owner decision`; both are
reported, never erased); unlinked idle / digest rows in the same session are reported as unproven "window" rows, never erased; turns are read over the whole history):
`python3 scripts/maintenance/forget_command_rows_audit.py --ids-out ~/.zoe/forget-command-rows.json`, then, with zoe-data stopped,
`~/.zoe/venvs/zoe-data-py312/bin/python scripts/maintenance/forget_command_rows_audit.py --erase-from ~/.zoe/forget-command-rows.json`
(dry run) and the same with `--confirm --i-stopped-zoe-data`, which re-verifies every planned row from the palace and the turns (the plan file is a hint: an unlinked id is refused and left alone) and forgets the verified ones through the owner-forget path
(`MemoryService.review(archive)` then `erase_rows`). Still open: a topic forget reaches less than an entity forget
([open-problems.md](open-problems.md)).

## A person's thing, and "nothing saved" (2026-12-21, #3115)

What happened, by shape (invented wording): a fact stored in Zoe's words ("Marlo is saving up for a kayak"); "forget everything
about Marlo's savings" was routed as an ENTITY forget of the name "Marlo's savings", the strict whole-name match found no row, and
the reply was "I don't have anything saved about Marlo's savings" while recall kept serving the row. Now an entity forget of a
possessive phrase that finds no row runs the TOPIC forget on the same words (`forget_topic.forget_reworded`), and "nothing saved"
is said only when the word match AND recall (the packet's own semantic search, the member's own rows within the recall gate's near
bar) find nothing. When recall serves something near under other words, Zoe says one fixed sentence ("I do have something close to it",
say it again with the words you used; no pointer to the Memories page, which not everyone can use for that fact) and erases nothing; the read-back never quotes a memory, because a
forget may be spoken in a shared room. A row naming something already forgotten (the ledger and the tombstone, the same serve wall
as every "what do you know" read) never triggers it. For possessive phrases only: when the strict match DID find rows, a topic
word-match sweep also removes their reworded siblings (with their history and source turns). A recall search that fails is never
read as "nothing served" (the forget path searches with `strict=True`). A true name keeps the strict entity forget; when it
matches nothing its reply is checked against recall the same way, and so is the voice "forget that I ..." (`memories_voice`). Pinned by `services/zoe-data/tests/test_forget_reworded_entity.py`.

## The truth floor under "nothing saved" (2026-12-23, #3156)

What happened, by shape (invented wording): "my neighbour Orlith is secretly saving for a wooden boat" was stored in Zoe's words;
"forget what I said about Orlith saving up" routed as an ENTITY forget of the whole phrase, which no row holds, and recall ranked the
row past its near bar (squared L2 about 0.93), so the reply was "I don't have anything saved about Orlith saving up" while the row
stayed served. Now the two "nothing saved" sentences have ONE producer, `forget_topic.nothing_saved_reply`, which first asks
`nothing_saved_floor`: a not-forgotten row of the member's own in any status a forget reaches (approved, pending, disputed,
superseded), or a recent turn of theirs, naming the leading part of the words gets one fixed sentence (could not tell which memory,
nothing removed, say it with the words you used), never "nothing saved"; a read that fails says it could not check. That read has the owner in the query (`user_id` equality, no wing branch): another member's row in the member's wing is never read. An older row whose owner is still blank is invisible to it, so until the one-time owner backfill is known to have completed (this process saw it, `memory_service.owner_backfill_done()`, or its done-marker on disk is current, `zoe_agent.owner_backfill_marker_current()`; running, failed, stale or unknown is not done) the reply is "could not check". A request that already erased a row (the entity sweep of pending or older rows holding its words) answers with the removed sentence, never "nothing removed". Nothing is removed on that
alone: the reach is unchanged, a reworded description is still not forgotten by those words (the one-row forget follows in its own
pull request). Pinned by `tests/test_forget_nothing_saved_floor.py`.

**Asking about what it found (#3163, `ZOE_FORGET_ALIAS_SWEEP=offer`, off by default).** With that value the same candidates become a question
to their owner: "I found this: ... Shall I forget it?" (or "which one"), and a clear yes in the next turn forgets that row through the
Memories page's own forget (`memory_space.forget_row`). The reach of a forget's words is unchanged. Rules: `services/zoe-data/forget_offer.py`.

A topic forget retracts only turns that said the fact, never a forget request (chat notes the request before the forget runs), and
when only turns match while a row written from one of them is stored in words the topic lacks, nothing is changed and the same
"couldn't tell" sentence is the reply: "it won't be kept" is said only when no such row is left. A row with no link to its turn (no
turn id, no excerpt) cannot be told apart. With no stored rows at all the check answers at once and
the forget ledger is not read: nothing is stored, so nothing is kept. The ledger is read only when rows exist, and one that cannot be
read means nothing is changed. The turns are walled (`turn_forget.held_walls`) before those rows are read and until the forget ends,
and a write already past the wall is waited for, so a capture in flight cannot land in between. Such a wall refuses late writes and
does nothing else, and it is down again however the forget ends; when nothing is changed, pending corrections stay too. Pinned by `tests/test_forget_false_done.py`.

## Calendar events (2026-12-13)

- **Member erase** (`calendar_forget.forget_user`): the member's events that are theirs alone are deleted with their attendees and
  alarms: in their calendars, synced, and calendar-less local ones that are not shared. A calendar-less local event they shared
  with the household is kept (owner rule 2026-12-13: shared is no longer just theirs). Another member's event in one of their calendars is
  detached and kept.
- **Entity forget** ("forget about X", cascade step `calendar_events` -> `calendar_forget.redact_entity`): the name is REDACTED in
  place, with the cascade's own matcher, from every event of the forgetting member (soft-deleted and synced copies too): title,
  location, description, url, conference_url and the string values of `metadata`. Each span becomes `[forgotten]` (the chat-title
  marker); a title with nothing else left becomes "Event". Date, time, owner, visibility, attendees and alarms stay. A failed step is
  left pending and finished by `retry_pending` from the ledger alone.
- **Known limits.** Scope is the forgetting member's OWN events, like the attendee step (the forget ledger is per member): another
  member's event naming X is not redacted by this member's forget. A synced (read-only feed) event is redacted locally only: when the
  provider's copy CHANGES, the next sync rewrites the row from the provider's text and the name can come back (nothing is written to
  the provider). Provider ids (`external_uid`, `external_id`, `etag`) are kept as-is.

## The inventory

Generated from `forget_reach.py`; do not edit by hand.

<!-- BEGIN GENERATED: forget_reach.py -->

147 stores: 82 reached, 32 out of scope, 33 known gaps (`GAPS` in `services/zoe-data/forget_reach.py`).

| store | kind | holds | status | erased by | note |
|---|---|---|---|---|---|
| `exact_turns` | pg_table | words | reached | member: `exact_words.delete_user` / entity: `exact_words.erase_entity` / turn/topic/row: `exact_words.erase_text` | - |
| `night_observations` | pg_table | words | reached | member: `night_mind.delete_user` / entity: `night_mind.erase_entity` / turn/topic/row: `night_mind.erase_words` | - |
| `night_threads` | pg_table | words | reached | member: `night_mind.delete_user` / entity: `night_mind.erase_entity` / turn/topic/row: `night_mind.erase_words` | - |
| `night_runs` | pg_table | metadata | reached | member: `night_mind.delete_user` | - |
| `now_cards` | pg_table | derived | reached | member: `now_card.forget_user` / entity: `now_card.erase_entity` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `struggle_events` | pg_table | derived | reached | member: `struggle_detector.delete_user` / entity: `struggle_detector.erase_entity` | - |
| `struggle_proposal_events` | pg_table | derived | reached | member: `struggle_detector.delete_user` / entity: `struggle_detector.erase_entity` | - |
| `turn_outcomes` | pg_table | derived | reached | member: `struggle_detector.delete_user` / entity: `struggle_detector.erase_entity` | - |
| `restraint_mutes` | pg_table | derived | reached | member: `restraint.erase_user` / entity: `restraint.erase_entity` | - |
| `restraint_classes` | pg_table | derived | reached | member: `restraint.erase_user` / entity: `restraint.erase_entity` | - |
| `reply_sources` | pg_table | derived | reached | member: `reply_ledger.forget_user` | - |
| `commitments` | pg_table | words | reached | member: `commitments.forget_user` / entity: `commitments.erase_entity` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `omi_recordings` | pg_table | words | reached | member: `omi_recordings.forget_user` / entity: `omi_recordings.erase_entity` | - |
| `omi_segments` | pg_table | words | reached | member: `omi_recordings.forget_user` / entity: `omi_recordings.erase_entity` | - |
| `omi_segment_embeddings` | pg_table | biometric | reached | member: `omi_recordings.forget_user` | - |
| `omi_voice_clusters` | pg_table | biometric | reached | member: `omi_recordings.forget_user` | - |
| `omi_voice_settings` | pg_table | config | reached | member: `omi_recordings.forget_user` | - |
| `omi_check_items` | pg_table | words | reached | member: `omi_recordings.forget_user` / entity: `omi_recordings.erase_entity` | - |
| `omi_check_asks` | pg_table | metadata | reached | member: `omi_recordings.forget_user` | - |
| `omi_channel_means` | pg_table | biometric | reached | member: `omi_recordings.forget_user` | - |
| `omi_wearer_samples` | pg_table | biometric | reached | member: `omi_recordings.forget_user` | - |
| `omi_devices` | pg_table | metadata | reached | member: `omi_recordings.forget_user` | - |
| `omi_device_health` | pg_table | metadata | reached | member: `omi_recordings.forget_user` | - |
| `omi_day_reviews` | pg_table | words | reached | member: `omi_day_review.forget_user` / entity: `omi_day_review.erase_entity` | - |
| `omi_day_candidates` | pg_table | words | reached | member: `omi_day_review.forget_user` / entity: `omi_day_review.erase_entity` | - |
| `conversation_notes` | pg_table | words | reached | member: `conversation_notes.forget_user` / entity: `conversation_notes.erase_entity` / turn/topic/row: `conversation_notes.erase_for_text` | - |
| `routines` | pg_table | words | reached | member: `routines_store.forget_user` / entity: `routines_store.erase_entity` | - |
| `routine_steps` | pg_table | words | reached | member: `routines_store.forget_user` / entity: `routines_store.erase_entity` | - |
| `routine_days` | pg_table | metadata | reached | member: `routines_store.forget_user` | - |
| `routine_day_steps` | pg_table | words | reached | member: `routines_store.forget_user` / entity: `routines_store.erase_entity` | - |
| `carer_grants` | pg_table | metadata | out_of_scope | - | ids and times only, no words; a deleted person's grant is inert on read (routines_store._carer_still_known) and no erase writes here, as main's member erase is unchanged |
| `memory_value_registry` | pg_table | words | reached | member: `memory_value_registry.forget_user` / entity: `memory_value_registry.erase_entity` / turn/topic/row: `memory_value_registry.erase_for_turn` | - |
| `contact_fields` | pg_table | words | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_entity` | - |
| `contact_sources` | pg_table | metadata | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_entity` | - |
| `source_contacts` | pg_table | words | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_entity` | - |
| `contact_merge_reviews` | pg_table | derived | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_entity` | - |
| `person_contact_links` | pg_table | metadata | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_entity` | - |
| `learned_voiceprints` | pg_table | biometric | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_voiceprints` | - |
| `learned_voiceprint_segments` | pg_table | biometric | reached | member: `omi_recordings.forget_user` / entity: `contacts_store.forget_voiceprints` | - |
| `named_guest_turns` | pg_table | words | reached | member: `contacts_store.forget_user` / entity: `contacts_store.forget_voiceprints` | - |
| `panel_voice_clusters` | pg_table | biometric | reached | member: `contacts_store.forget_user` | Passive named guests (0073): unknown panel voices held for the household owner. Erased with that member (named_guest_learning.forget_user), by expiry (14 days, hourly sweep), by naming (the voice becomes a guest's print) and by the owner's DELETE /api/voice/unknown-voices. They hold no name an entity forget could match. Never in the dumps (BIOMETRIC_TABLES). |
| `panel_voice_samples` | pg_table | biometric | reached | member: `contacts_store.forget_user` | The embeddings behind panel_voice_clusters (never audio), erased with their voice. Never in the dumps (BIOMETRIC_TABLES). |
| `learned_voiceprints_0071` | pg_table | metadata | out_of_scope | - | Not a store: the SQLite-only (lab / unit test) rebuild table of migration 0071, renamed to learned_voiceprints inside the same migration; it never exists on the Postgres box the dumps read. |
| `user_portraits` | pg_table | derived | reached | member: `member_derived_forget.forget_user` / entity: `memory_forget_cascade._run` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `user_model_cards` | pg_table | derived | reached | member: `member_derived_forget.forget_user` / entity: `memory_forget_cascade._run` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `open_loops` | pg_table | words | reached | member: `member_derived_forget.forget_user` / entity: `memory_forget_cascade._run` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `proactive_candidates` | pg_table | derived | reached | member: `member_derived_forget.forget_user` / entity: `memory_forget_cascade._run` / turn/topic/row: `memory_forget_cascade.forget_derived` | - |
| `people` | pg_table | words | gap | entity: `memory_forget_cascade._run` | Entity forget soft-deletes the person row (kept with deleted=1); delete_user does not touch people. |
| `person_relationships` | pg_table | derived | gap | entity: `memory_forget_cascade._run` | Entity forget closes the edges (valid_to); delete_user does not. |
| `event_attendees` | pg_table | words | reached | member: `calendar_forget.forget_user` / entity: `memory_forget_cascade._run` | delete_user removes the attendees of each event of the member it deletes (calendar_forget.forget_user; owner rule 2026-12-13: an event shared with the household is kept, attendees included); the entity forget anonymises an attendee row naming the entity. |
| `events` | pg_table | words | reached | member: `calendar_forget.forget_user` / entity: `calendar_forget.redact_entity` | delete_user removes the member's events that are theirs alone, with their attendees and alarms (calendar_forget.forget_user, owner rule 2026-12-13: a calendar-less local event shared with the household is kept). The entity forget (cascade step calendar_events) redacts the name in place from every text column of the member's own events (title, location, description, url, conference_url, metadata string values), soft-deleted and synced copies included; the appointment stays. Not words: provider ids (external_uid / external_id / etag) are kept as-is. Known limit: a provider re-sync of a changed synced event can bring the provider's own text back. |
| `memory_forgotten` | pg_table | metadata | out_of_scope | - | The forget LEDGER itself: salted hashes, no names, plus one erase WATERMARK per erased member (erase_watermark: an id and a time). It must survive a forget to keep the forget enforced. |
| `chat_sessions` | pg_table | words | gap | entity: `forget_redact.on_forget` | Entity forget redacts titles in place (forget_redact.on_forget); delete_user does not delete sessions. A title is made from the person's own words and a turn / topic / row forget does not reach it. |
| `chat_messages` | pg_table | words | gap | entity: `forget_redact.on_forget` / turn/topic/row: `exact_words.forget_transcript` | Entity forget redacts the span in place (forget_redact.on_forget); delete_user does not delete messages (owner decision pending), but every background transcript miner skips the member's turns at or before their erase watermark (erase_watermark.keep_after). |
| `chat_feedback` | pg_table | words | gap | - | Holds a corrected_response (words); neither path reaches it. |
| `background_tasks` | pg_table | words | gap | - | Holds the task text and its result; neither path reaches it. |
| `pending_suggestions` | pg_table | words | reached | member: `member_derived_forget.forget_user` / entity: `memory_forget_cascade._run` / turn/topic/row: `forget_topic._withdraw_offers` | - |
| `notes` | pg_table | words | gap | entity: `forget_topic.execute` | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. Holds free text. A topic forget that NAMES a note ("forget the note about X") deletes and erases (title, body, tags blanked, category reset; only the exact revision matched; its memory mirror forgotten by entity_id) the member's own matching notes through the note_delete tool (forget_topic._forget_notes) and never says forgotten while one is left; both forgets also blank the member's own notes deleted EARLIER (the soft delete kept their words); a general topic forget deletes no live note but says how many still mention it (forget_topic._notes_still_saying). Another member's note is never touched. |
| `journal_entries` | pg_table | words | gap | - | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. Holds free text. |
| `lists` | pg_table | words | gap | - | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. List items name people and places. |
| `list_items` | pg_table | words | gap | - | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. The items themselves; the household shopping list etc. |
| `people_field_values` | pg_table | words | gap | - | Per-person custom field values (routers/people.py); the entity cascade soft-deletes the person row only. |
| `chat_ag_ui_runs` | pg_table | words | gap | - | Persisted AG-UI event streams of a chat run: the person's REQUEST words and the reply text; no forget path reaches them. |
| `reminders` | pg_table | words | gap | - | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. |
| `transactions` | pg_table | words | gap | - | Member-owned product data; the member edits and deletes it in the app. Not erased by delete_user. Descriptions can name people. |
| `person_activities` | pg_table | words | gap | turn/topic/row: `person_extractor.erase_for_rows` | Per-person activity text; not reached by the entity cascade (only the people row is). A row forget takes the lines written beside the forgotten row. |
| `person_bucket_list` | pg_table | words | gap | turn/topic/row: `person_extractor.erase_for_rows` | Per-person text; not reached by the entity cascade. |
| `person_gift_ideas` | pg_table | words | gap | turn/topic/row: `person_extractor.erase_for_rows` | Per-person text; not reached by the entity cascade. |
| `person_important_dates` | pg_table | metadata | gap | turn/topic/row: `person_extractor.erase_for_rows` | Dates and labels for a person; not reached by the entity cascade. |
| `calendars` | pg_table | words | reached | member: `calendar_forget.forget_user` | - |
| `connected_accounts` | pg_table | metadata | reached | member: `connected_accounts.forget_user` | - |
| `sync_runs` | pg_table | metadata | reached | member: `connected_accounts.forget_user` | - |
| `member_identities` | pg_table | metadata | reached | member: `member_identities.forget_user` | - |
| `event_alarms` | pg_table | metadata | out_of_scope | - | No words and no biometrics: ids, flags, times or counters only. |
| `ambient_memory` | pg_table | words | reached | member: `ambient_forget.forget_user` / entity: `ambient_forget.erase_entity` | Room speech filed under its own speaker, read by the brain's ambient_search. delete_user removes every row of the member; the entity forget (cascade step ambient_memory) and the topic forget (forget_topic) delete the member's rows naming it. Its keyword index (search_vector) is a generated column of the row, so it goes with the row. "Forget that" and a memory-card delete do not reach it: no column links a row to a turn or a memory. Ownerless rows (before alembic 0017) are not touched and are never searched. |
| `notifications` | pg_table | words | reached | member: `notifications_store.forget_user` / entity: `notifications_store.erase_entity` | - |
| `music_listening_events` | pg_table | metadata | out_of_scope | - | Listening history: titles/artists, no household words; the music journal has its own controls. |
| `proactive_deliveries` | pg_table | derived | reached | member: `member_derived_forget.forget_user` | - |
| `proactive_outcome_edges` | pg_table | derived | reached | member: `outcome_edges.erase_user` | - |
| `proactive_ledger_lines` | pg_table | words | reached | member: `member_derived_forget.forget_user` | - |
| `proactive_pending` | pg_table | words | gap | - | Holds the message text of a queued send (reminders the member set); owner decision with reminders. |
| `proactive_scheduled` | pg_table | words | gap | - | Holds the message text of a scheduled send (reminders the member set); owner decision with reminders. |
| `proactive_responses` | pg_table | metadata | out_of_scope | - | No words and no biometrics: ids, flags, times or counters only. |
| `voice_announcements` | pg_table | words | gap | - | Holds the announcement message; short-lived (expires_at) but not erased on forget. |
| `speaker_profiles` | pg_table | biometric | out_of_scope | - | Governed by docs/knowledge/biometric-retention-policy.md: embeddings only, kept until the member un-enrols (their own delete); MemoryService.delete_user does not remove it. Present in Postgres dumps (age out in <= 35 days). |
| `face_profiles` | pg_table | biometric | out_of_scope | - | Governed by docs/knowledge/biometric-retention-policy.md: embeddings only, kept until the member un-enrols (their own delete); MemoryService.delete_user does not remove it. Present in Postgres dumps (age out in <= 35 days). |
| `enrollment_offers` | pg_table | metadata | out_of_scope | - | No words and no biometrics: ids, flags, times or counters only. |
| `member_register` | pg_table | words | reached | member: `member_register.forget_user` | - |
| `alarms` | pg_table | words | reached | member: `alarms.forget_user` | - |
| `phone_devices` | pg_table | metadata | out_of_scope | - | A paired phone (phone_app.py): member id, a display name, the platform, a credential hash and public key - no household words. The member or an admin revokes it (phone_app.revoke_device), which deletes its push tokens. |
| `user_preferences` | pg_table | config | out_of_scope | - | Preference flags; no household words. |
| `weather_preferences` | pg_table | config | out_of_scope | - | A city and units. |
| `dashboard_layouts` | pg_table | config | out_of_scope | - | UI layout JSON. |
| `ui_layouts` | pg_table | config | out_of_scope | - | UI layout trees. |
| `member_modes` | pg_table | config | out_of_scope | - | A mode flag per member. |
| `memory_consolidation_state` | pg_table | metadata | out_of_scope | - | A session id and a timestamp. |
| `panel_user_bindings` | pg_table | metadata | out_of_scope | - | No words and no biometrics: ids, flags, times or counters only. |
| `panel_auth_challenges` | pg_table | metadata | out_of_scope | - | Short-lived PIN hashes. |
| `ui_panel_sessions` | pg_table | metadata | out_of_scope | - | Which page a panel is on; ui_context can carry transient state, expires with the session. |
| `push_subscriptions` | pg_table | metadata | out_of_scope | - | A browser push endpoint and keys. |
| `auth_handoffs` | pg_table | metadata | out_of_scope | - | Short-lived hand-off tokens. |
| `trust_audit` | pg_table | metadata | out_of_scope | - | Never-built trust-gate audit log; never written, dropped by alembic 0065. |
| `agent_cost_events` | pg_table | metadata | out_of_scope | - | Token counts and cost per call. |
| `llm_call_log` | pg_table | metadata | out_of_scope | - | Latency and token counts per call. |
| `ui_actions` | pg_table | words | gap | - | Action payloads (e.g. a typed list item) are kept; neither path reaches them. |
| `ui_action_ledger` | pg_table | metadata | out_of_scope | - | Event ledger for UI actions: type and ids. |
| `engineering_tasks` | pg_table | metadata | out_of_scope | - | The household's engineering pipeline (tickets about the code, owner-authored), not member memory. |
| `openclaw_approvals` | pg_table | words | gap | - | Dead since OpenClaw was retired but may hold old request text; goes with the table drop in the OpenClaw removal PR. |
| `openclaw_run_state` | pg_table | words | gap | - | Old chat request/reply text: chat wrote it every turn until 2026-11-29 and nothing writes or reads it now; alembic 0088 drops the table and its rows, and until that is applied neither forget path reaches them. |
| `palace_sqlite` | palace | words | reached | member: `memory_service.delete_user` / entity: `memory_residue.scrub_sqlite` | MemoryService.delete_user hard-deletes the rows, purges the audit trail and runs the physical erase (free pages, FTS5, WAL, orphan HNSW dirs); entity forget sweeps + memory_residue.scrub_sqlite. |
| `chroma_collections` | chroma | words | reached | member: `memory_service._delete_ids` / entity: `memory_residue.scrub_sqlite` | The palace's Chroma collections (drawers/audit) are the same store: rows deleted by id, then physically erased and verified. |
| `router_shadow_log` | file | words | reached | member: `local_text_logs.erase_all_text` / entity: `local_text_logs.erase_entity` | Utterance text ages out after ZOE_TEXT_LOG_RETENTION_DAYS (default 30), a record naming a forgotten entity is dropped (cascade step text_logs), a member erase clears the text layer (with ZOE_TEXT_LOG_OWNER_TAG=on: drops that member's tagged lines and clears every line that cannot tell whose it is - untagged, @unknown, generic @guest; another member's and a named guest's lines stay). Hash-only untagged rows hold no words. |
| `intent_miss_log` | file | words | reached | member: `local_text_logs.erase_all_text` / entity: `local_text_logs.erase_entity` | Same module and rules as the router shadow log (records are dropped, not stripped). |
| `recall_gate_trace` | file | words | reached | member: `local_text_logs.erase_all_text` / entity: `local_text_logs.erase_entity` | ~/.zoe/recall-gate-trace/: the owner's opt-in trace (ZOE_RECALL_GATE_TRACE, default off) - the owner's words + row text per gate decision, 0600, 7-day retention, never off-box. A member erase clears it household-wide (via local_text_logs.erase_all_text), an entity forget drops every line naming the entity (via local_text_logs.erase_entity, cascade step text_logs); both inside that module's erase barrier, which the trace's appends honour. |
| `production_feedback_log` | file | words | out_of_scope | - | Stopped at the source: no longer written unless ZOE_TRAINING_FEEDBACK_LOG=1 (default off): it held the message and Zoe's reply verbatim with no retention. Nothing reads it; an opt-in copy would be outside the cascade, so do not opt in. |
| `voice_stt_log` | file | words | gap | - | ZOE_VOICE_STT_LOG (~/.zoe-voice/voice_stt.jsonl): the Moonshine transcript of each utterance, no user id unless ZOE_TEXT_LOG_OWNER_TAG=on (then an owner tag), outside the cascade by default; rotated by size. With ZOE_FORGET_REACH_EXTRA=on (default off) local_text_logs takes it into retention, the entity forget (step text_logs) and the member erase: a gap until the owner turns that on. |
| `flue_session_log` | file | words | gap | - | The Flue brain sidecar's append-only event log (labs/flue-zoe-brain-2x/data/zoe-brain.db): its own session history, which keeps the words (off the record included). Zoe only READS it (mode=ro) for the guest-notes backfill, and the notes made from it are erased by the forget cascade (conversation_notes.erase_entity); the log itself is outside the cascade. |
| `voice_sample_corpus` | corpus | biometric | gap | - | ~/.zoe-voice-samples: the owner's permanent regression corpus (real WAVs of whoever spoke at the panel, ZOE_VOICE_SAVE_AUDIO). Owner-designated and never erased by forget; a member's clips cannot be located by member. A named guest's clips go with the guest, and guest / unknown clips expire after 30 days (voice_clips.py). |
| `flue_session_store` | db | words | out_of_scope | - | labs/flue-zoe-brain-2x/data/zoe-brain.db: the Flue brain's own session store (Zoe's replies and the panel turns' STT text). The pendant panel-anchor step (omi_panel_anchor.py) only READS it, read-only, and returns text to the caller in memory: nothing is copied out of it. Its retention and erasure are the brain's own. |
| `omi_repass_work` | file | words | reached | member: `omi_recordings.forget_user` | The pendant night re-pass's per-run work files (~/.zoe/omi-repass/work/<id>.manifest.json + <id>.out.jsonl, 0600) hold the audio PATHS and the recognised WORDS of the recordings in one night run; the run deletes them in a finally block as soon as the results are applied (minutes). A member erase, an entity erase or a recording delete deletes EVERY work file whatever its age (they name no member, so none can be proven clean; a run that loses one retries), and a mid-run erase is caught at the write (user_erase_gate.writing) and the recording tombstoned. state.json (measured speeds, Zoe's own voice reference) and shadow.jsonl (counts only: no word, no name) hold nothing of a member. |
| `omi_repass_hyps` | file | words | reached | member: `omi_recordings.forget_user` / entity: `omi_recordings.erase_entity` | The night re-pass's per-chunk hypotheses (~/.zoe/omi-repass/hyps/hyps-<night>.jsonl, 0600): every engine's text for each chunk, the ROVER pick and the vote counts, kept 7 days (the audio's own retention; pruned each run) for the contender ledger, the morning transcript check and owner-correction scoring. A member erase rewrites the files without that member's lines; an entity forget replaces the name with [forgotten] in every hypothesis (omi_repass_eval.forget_user / erase_entity, called from omi_recordings.forget_user / erase_entity). The contender ledger (ledger.jsonl) holds counts only. |
| `router_retrain_texts` | file | words | reached | member: `struggle_detector.delete_user` / entity: `struggle_detector.erase_entity` | The struggle-fed router retrain run's work dir (~/.zoe/router_retrain/work/<stamp>/*.texts.jsonl) holds the failed turns' words for one run; forget tombstones the examples and deletes any leftover text files (router_retrain_ledger.forget, via struggle_proposals.forget_user / forget_events). The ledger itself holds hashes only. |
| `self_review_records` | file | words | reached | member: `struggle_detector.delete_user` / entity: `self_review.erase_entity` | ~/.zoe/self-review/: the nightly self-review (self_review.py, ZOE_SELF_REVIEW). <night>.self-review.jsonl + <night>.md hold the OWNER's flagged turns verbatim (0600, never off-box; other members are ids and classes only); the summary is counts, ids and utterance hashes. An entity forget drops the member's records naming it (cascade step self_review); a member erase drops all of the member's records and summary events; load_reviews re-checks the ledger. |
| `night_extract_facts` | file | words | reached | member: `struggle_detector.delete_user` / entity: `night_extract.erase_entity` | ~/.zoe/night-extract/: the SHADOW night pre-pass (night_extract.py, ZOE_NIGHT_EXTRACT). <night>.night-extract.jsonl holds the facts the GLiNEREL extractor PROPOSED from the member's day (person names, ages, places, pet and kin words; 0600, never off-box, never a turn's text) and <night>.night-extract-summary.json counts only. An entity forget drops the member's facts naming it (cascade step night_extract); a member erase (struggle_detector.delete_user calls night_extract.delete_user) drops all of the member's facts and summary line; load_facts re-checks the ledger. |
| `zoe_os_shadow_kernel` | db | words | reached | member: `os_shadow.forget_user` / entity: `os_shadow.erase_entity` | ~/.zoe/os-shadow/ (ZOE_OS_SHADOW_DIR; ZOE_OS_LIST_SHADOW, default off): the Zoe OS kernel's spine (kernel/zoe-os.db: an event and a receipt per shadowed write, holding the list item, the reminder note or the alarm time; ZOE_OS_SHADOW_VERBS names the verbs), its in-memory list driver and a roster / credential / pending-forget file set (ids only). os_shadow.forget_user forgets the whole member in the kernel (fail-closed while the flag is shadow; with the flag off a kernel that was once installed is still tried and a miss is parked in pending-forgets.json, locked and durable, and replayed; a park that cannot be made durable fails the erase; a forget is sent by id whatever the roster says; what a row or words eraser was about to erase when the kernel did not confirm is parked beside it in pending-erases.json by the eraser itself (MemoryService.erase_rows, exact_words; ids only: memory rows, index turns, transcript rows), and the same replay has turn_forget.finish_parked erase the words and the still-hidden rows once the kernel confirms; MemoryService.delete_user drops the member's entry); the entity forget runs the os_shadow cascade step (os_shadow.erase_entity; its retry is a whole-member forget) and the topic forget os_shadow.erase_topic. With no kernel installed nothing is recorded and no socket is touched. |
| `self_improver_candidates` | file | derived | reached | entity: `self_review.erase_entity` | ~/.zoe/self-improver/candidate-cells.jsonl: synthetic asks the 12B invented in the SHAPE of a manner failure; a guard refuses any that shares a content word with the household's turn, a deny term, a name-like word, a number or an address, and no record names its turn or member. The entity forget sweeps it too (any ask naming the entity is dropped, self_review.erase_entity); with no member on a line, a member erase has nothing to locate. |
| `pending_correction_markers` | memory | metadata | reached | member: `correction_marker.forget_user` / entity: `correction_marker.forget_user` | correction_marker.py (ZOE_CORRECTION_PENDING_MARKER): in process only, member id + chat turn id + time + hashed subject keys, NO words (the packet fetches the turn's text from chat_messages by id). TTL 2 h, lost on restart; every forget path drops the member's markers (turn, topic, entity, delete_user). |
| `reminder_just_set` | memory | metadata | reached | member: `forget_redact.clear_turn_caches` / entity: `forget_redact.clear_turn_caches` | intent_router._JUST_SET_REMINDER: in process only, member id -> {a keyed digest of the conversation a create happened in (its chat session or panel; of the title it was asked with when no conversation is named; HMAC under a random per-process key) -> the id of the reminder it made + a monotonic time}, NO words ("cancel that" reads the title from the row when it cancels). 2 minutes, pruned on every access, lost on restart; delete_user and the entity forget drop the member's whole map. |
| `calendar_read_memo` | memory | metadata | reached | member: `forget_redact.clear_turn_caches` / entity: `forget_redact.clear_turn_caches` | fast_tiers._CALENDAR_READS: in process only, member id -> {chat session id -> the date range and label of the calendar read just answered + the member's erase generation + a monotonic time}, NO words and no event titles (typed chat's "No, Friday" re-reads the calendar for the day named). 90 seconds, every expired entry swept on every write and read, used for one turn, lost on restart; delete_user and the entity forget drop the member's whole map, and an erase during an in-flight read stops the memo being installed. |
| `warm_speaker_memo` | file | metadata | reached | member: `warm_speaker.forget_user` | ~/.zoe/warm-speaker.json: panel id -> member id + time, the wake KV warm's likely speaker (a cache-shaping guess, never an identity, no words). Capped at 12 h; delete_user and voice-profile delete / consent revoke remove the member. |
| `warm_memo` | file | metadata | reached | member: `warm_memo.forget_user` | ~/.zoe/warm-memo.json (ZOE_PREFIX_PREWARM_MEMBERS only): member id -> the system-prompt size of their last real turn, zoe-data's card version and a digest of two envelope lines, so a restarted zoe-data need not repeat the wake warm (no words). Entries older than 7 days are dropped; delete_user removes the member whatever the flag says (on its existing worker-thread hop; the file goes once no member is left in it). Nothing else touches the file while the flag is off. |
| `brain_host_prompt_cache` | memory | derived | out_of_scope | - | KNOWN LIMIT, owner-accepted 2026-12-06: llama-server's --cache-ram host prompt cache (ZOE_PREFIX_PREWARM_MEMBERS only) holds KV tensors, not text, in the brain's RAM, and b13004 cannot evict one entry. A forget or member delete drops the member from the roster and erases slot 0 (brain_prefix_keeper.request_purge); the residual entry leaves when superseded, evicted or on a brain restart. Same as main for normal turns. |
| `presence_fusion_memory` | memory | metadata | reached | member: `presence_fusion.forget_user` | presence_fusion.py's in-process store (ZOE_PRESENCE_FUSION, default off): per member, the newest observation of each presence signal (kind, time, room), the room and the decided events (left/arrived/woke/room change). No words, no biometrics, nothing on disk; delete_user erases the member, and a member who turns tracking off is erased the same way. |
| `account_secrets` | vault | config | reached | member: `connected_accounts.forget_user` | Connected-account credentials (account_secrets.py seam). No backend is configured yet, so nothing is stored; whatever backend the owner picks erases the member's secrets through connected_accounts.forget_user. |
| `reminder_phone_ledger` | db | metadata | reached | member: `reminder_delivery.forget_user` | app_settings rows reminder_phone:<member>:<hash>:<channel> = an outcome class: the at-most-once claim of a reminder's phone send (reminder_delivery.py). Ids only, no words; delete_user removes the member's rows. |
| `home_levels` | file | metadata | reached | member: `home_devices.forget_retired_levels` | home-levels.json beside the roster: the RETIRED per-child home-control levels (member ids and a level name, no words). Nothing reads or writes it since who may use a device became a per-device setting (home_devices); delete_user removes the whole file, and every orphaned temp copy of it (.home-levels-*, the old writer's mkstemp prefix in the same directory), if an older install left them. |
| `omi_audio_files` | file | biometric | reached | member: `omi_recordings.forget_user` / entity: `omi_recordings.erase_entity` | Pendant audio on disk goes with the recording (omi_recordings.forget_user removes rows and files). |
| `device_audit_logs` | file | metadata | out_of_scope | - | Audit trails of device/bluetooth/model-profile changes: ids and actions, no household words. |
| `pi_intent_evidence` | file | words | gap | - | ~/.zoe/data/pi-*.jsonl: intent-miss evidence and shadow labels (text with names/emails masked). Flag-gated (ZOE_PI_INTENT_*), outside the cascade, no retention. |
| `engineering_pipeline_runs` | file | metadata | out_of_scope | - | Engineering pipeline run records (tickets/PRs), not member memory. |
| `sqlite_dev_db` | file | metadata | out_of_scope | - | database.py's zoe.db is the legacy SQLite fallback for dev; production is Postgres. |
| `app_logs` | file | words | gap | - | ~/.zoe-logs/zoe-data.*: the service log. Utterances are logged as len + hash only since 2026-11-03 (intent_miss: len=N utt=<hash>); lines written before then hold text until the size rotation drops them; rotated by size (50 MB x4), not by age, outside the cascade. |
| `backup_postgres` | backup | words | gap | - | Nightly dumps: 7 daily + 4 weekly, so a row is gone from every dump within BACKUP_MAX_AGE_DAYS (35) - WHILE the nightly job succeeds: it prunes by count after a new dump, so a job that keeps failing keeps its old dumps (an age alarm is the fix; a time prune must never delete the last good copy). Forget cannot rewrite a dump; biometric table data is excluded from them. Restore => re-issue the forget. |
| `backup_palace_tar` | backup | words | gap | - | Nightly MemPalace tarball, 7 kept (<= 7 days WHILE the nightly job succeeds: it prunes by count after a new tarball, so a failing job keeps its old ones). Not rewritten; the JSON exports beside it are redacted by the ledger (redact_backups.py). |
| `backup_json_exports` | backup | words | reached | entity: `forget_redact.redact_export` | Palace JSON exports and compaction backups are redacted by the forget ledger (forget_redact.redact_export, scripts/maintenance/redact_backups.py). |
| `backup_legacy_db` | backup | words | gap | - | Neither forget path reaches the legacy SQLite snapshots a setup or migration script leaves beside the old databases (data/*.backup.<stamp>.db, <db>.pre-panel-migration.<stamp>.db): whole copies, never rewritten and never aged out. Listed by household_text.py as a kept copy; removing them is an owner cleanup. |
| `backup_adhoc` | backup | words | gap | - | Neither forget path reaches one-off backups an owner script makes (~/.zoe/backups/<tool>-<ts>/, mode 0700; the router-shadow one holds raw text, the env one holds secrets): ENFORCED deletion after ADHOC_BACKUP_MAX_AGE_DAYS (14) by the hourly sweep (local_text_logs.prune_adhoc_backups, fails the job if it cannot). Older hand-made dumps in ~/.zoe-backups are a ledgered cleanup. |

<!-- END GENERATED -->
