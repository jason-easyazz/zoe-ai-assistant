---
type: design
title: One night flow - the stage table, the live-box migration and the daytime rehearsal
description: The single unified night flow, built (2026-12-01, owner - "move everything to the one window"). The stage table with order, needs, budgets and skip priority; what stayed separate and why (one line each); the numbered runbook that moves the LIVE box from today's timers to the flow, with checks and a rollback; and the daytime rehearsal recipe the owner requires before any night job runs unattended.
tags: [night, night-window, design, runbook, timers, scheduler, migration, rehearsal, owner-decision]
timestamp: 2026-12-01T00:00:00Z
---

# One night flow (built 2026-12-01)

Owner: "create a unified night window with a flow from one thing to the next without separate windows", then "move everything to the one window". The flow owns the whole night, not only the sleep: **one unit** (`zoe-night-window.service`, timer 02:00; retries 03:05/03:15 only after a REFUSED start) runs every stage below, with **one stop and one restore**. Code: `scripts/night/night_window.py` (`FLOW_STAGES`, `build_after_jobs`, `plan_after`); unit `scripts/night/systemd/zoe-night-window.service`; tests `tests/unit/test_night_flow_stages.py`. Background: `docs/knowledge/night-window.md` sections 14, 20, 21.

## The stage table (the order of the night)

| # | Stage | Phase | Needs | Budget (cap) | Skippable / priority | Body |
|---|---|---|---|---|---|---|
| 1 | training_prep | pre (awake) | nothing | 2 min (25) | no | `zoe-training.service` via `--presleep-extra` (LoRA off: ~20 s) |
| 2 | backup | pre | nothing | 10 min (25) | no | `zoe-backup.service` |
| 3 | memory_export | pre | nothing | 5 min (25) | no | `zoe-memory-export.service` - **the copy BEFORE the digest mutates the store** |
| - | sleep | | | | | stops zoe-data, router sidecar, Kokoro, the 4B; compacts |
| 4 | omi_repass | listen | GPU | 20 min (40) | yes (best effort) | pre-job `zoe-omi-repass.py` |
| 5 | twelve_b_jobs | think | the 12B | the cap | **no - keeps priority** | digest, extract_prepass, dreaming, night_mind, struggle_proposals, self_review, omi_cleanread, omi_day_review |
| 6 | router_train | learn | GPU (12B unloaded, compacted) | 49 min needed (55) | yes: skipped under 49 min left | `router_selftrain.py --night-train` |
| 7 | restore | wake | - | 12 min reserve | no | the window's one restore, brain first (end-by 03:55) |
| 8 | router_finish | post (awake) | the brain | 10 min (25) | yes, priority 4 | `router_selftrain.py --finish-pending` (only with a candidate pending) |
| 9 | voice_regression | post | brain + zoe-data + quiet box | 15 min (30) | yes, priority 2 | `zoe-voice-regression.service` (its quiet-box drop-in stays) |
| 10 | serena_restart | post | nothing | 1 min (10) | yes, priority 3 | `zoe-serena-pregate-restart.service` - **always after the probe** (the ~85 min .gitignore walk skews STT timing) |
| 11 | offbox_backup | post | nothing + network | 15 min (60) | yes, **priority 1 - kept longest** | `zoe-offbox-backup.service` |
| 12 | backup_verify | post | nothing + network, RAM floor | 15 min (45) | yes, priority 5 - dropped first | `zoe-backup-verify.service` (self-gates to ~weekly) |

Rules, all in code and pinned by tests:

- **The 12B's jobs keep priority in the sleep**: the learn stage only gets what they leave (net of the 12-minute restore reserve and 2 minutes), and is skipped with a report line under 49 minutes.
- **Voice is back by the existing end-by (03:55)**; the post stages run awake until `flow_end` 05:50 (`NIGHT_FLOW_END`). The plan (`plan_after`) drops the highest priority number first when the time left cannot hold every stage's budget, one report line per dropped stage.
- **Failure isolation**: every stage is wrapped; whatever one does (fail, time out, raise) the next one runs and the restore is untouched (post stages run after it anyway). A unit stage that times out is stopped (`start --wait` only ends the client). A stage that needs the brain is skipped, not run blind, if it does not answer.
- **Stages that need the brain run before the sleep or after the restore, never inside it.** The post unit stages run with `NIGHT_FLOW_STAGE=1` (set in the user manager for the stage, unset after, also after a timeout) so the off-box backup and the restore drill stand down their "the night window owns the box" guards (clock band, night unit active) - an OPEN sleep (the `WINDOW_OPEN` marker) still refuses them. If the restore itself fails, no post stage runs (the box needs a human first).
- **A router_finish that times out or fails runs `router_selftrain.py --recover`** (it may have been cut off mid-deploy, leaving the sidecar on an unverified model). The recovery's kill time is the smaller of 900 s and the time left before `flow_end`, never under 120 s, so the unit (and the lander/deploy pause that follows it) ends at the flow end; a recovery cut off by that bound leaves the deploy marker for the next `--recover` or the next night's finish, and a failed recovery is loud (event, report note, `ALARM-router-recovery`).
- **Gates unchanged**: the router's held-out guard, ratchet and replay gate are exactly as before; only where they run moved.
- **No new `ZOE_*` read**: the router stage reuses `ZOE_ROUTER_SELFTRAIN` inside the script (the window never reads it); the new env names are `NIGHT_*`.
- **The planned sleep is not an outage**: `zoe_health.py` already skips the spine probes while `WINDOW_OPEN` exists; the Telegram watchdog (`flue-zoe-telegram-watchdog.service`) now does nothing while it exists (it used to restart the bot every minute of the sleep).

## Left separate (not a stage), and why

| Job | Why it stays out |
|---|---|
| `zoe-router-retrain` (struggle-fed retrain, **now Sat 06:10**) | Its train step is a CPU run of hours that stops the brain and refuses while the night unit runs; it must first be split like the self-train (label while awake, train on the GPU in the sleep, adopt after the restore) - a follow-up. Moved out of the flow's 02:00-05:50. |
| `zoe-self-improver` (template, not installed) | Its own fail-closed gates refuse while the night unit runs and outside 03:30-04:25, and it needs a capped paid key; folding it in needs those gates to learn the flow. Do not install it until then. |
| weekly memory consolidation loop (Sun 04:00, in zoe-data) | Runs inside zoe-data's own pool and LLM client; the flow's restore (03:55) is what lets it run at all. A future Sunday THINK stage on the 12B. |
| `music_discovery_weekly` (Sun 03:00, flag off) | Needs zoe-data up, network and a container; its 03:00 slot falls inside the sleep (set `ZOE_MUSIC_DISCOVERY_HOUR` to a daytime hour when it is enabled). |
| digest loop (03:00, in zoe-data) | Already the `digest` stage inside the sleep; the loop stays only as the fallback when zoe-data is up across 03:00. |
| the frequent timers: `zoe-health` (5 min), `zoe-crash-loop-watch` (2 min), `zoe-agents-sampler`, `zoe-ma-idle-reap`, `zoe-merge-queue`, `zoe-log-rotate`, the Serena / Omnigent reapers, `flue-zoe-telegram-watchdog` (60 s), `zoe-night-window-restore-retry` | Monitors and janitors with no ordering against the night; the restore-retry is the safety net behind the restore and must not depend on the flow. The health check and the watchdog are window-aware (above). |
| `zoe-opensrc-refresh`, `zoe-samantha-weekly` (Sun 05:30) | Weekly, network / heavy harness; not nightly; they refuse inside the flow's hours. |
| idle consolidation, omi review digest / retention / health sweep, voice-clips retention, proactive engine, ytmusic / panel-token / presence intervals, Multica autopilots | Always-on in-process intervals or event-driven; no night schedule to fold. `omi_day_review`'s day lane starts 05:00 by design. |

**Removed instead of staged:** `zoe-voice-regression.timer`, `zoe-serena-pregate-restart.timer`, `zoe-offbox-backup.timer`, `zoe-backup-verify.timer` (the `.service` files stay as the stage bodies), the weekly in-process `router_selftrain_weekly` job and its three flags in `services/zoe-data` (`ZOE_ROUTER_SELFTRAIN_DOW/_HOUR/_TIMEOUT_S`), and on the live box `zoe-training.timer` / `zoe-backup.timer` / `zoe-memory-export.timer` / `zoe-dreaming.timer` (the runbook).

## Migration runbook for the LIVE box (do not run from an agent; the owner or the landing session does)

Preconditions: the PR is merged and deployed (the repo's `zoe-night-window.{service,timer}` templates are the new ones); no night window is running (`systemctl --user is-active zoe-night-window.service` prints `inactive`); do it in the daytime. `ZOE_ROUTER_SELFTRAIN` stays off through step 8.

1. **Snapshot today's state for the rollback.** `mkdir -p ~/.zoe/night-migration && systemctl --user list-timers --all > ~/.zoe/night-migration/timers-before.txt && for u in zoe-training zoe-voice-regression zoe-serena-pregate-restart zoe-offbox-backup zoe-backup-verify zoe-night-window; do systemctl --user is-enabled $u.timer >> ~/.zoe/night-migration/enabled-before.txt 2>&1; cp -a ~/.config/systemd/user/$u.* ~/.zoe/night-migration/ 2>/dev/null; done`. Check: the two text files and the copied unit files exist.
2. **Stop and disable the timers the flow replaces** (their services stay): `systemctl --user disable --now zoe-voice-regression.timer zoe-serena-pregate-restart.timer zoe-offbox-backup.timer zoe-backup-verify.timer zoe-training.timer`. If `zoe-backup.timer`, `zoe-memory-export.timer` or `zoe-dreaming.timer` are still enabled (the installer normally disabled them), disable them too. Check: `systemctl --user list-timers | grep -E 'voice-reg|serena-pregate|offbox|backup-verify|training|zoe-backup|memory-export|dreaming'` prints nothing.
3. **Remove the installed copies of the deleted timer templates** (the files, not the services): `rm ~/.config/systemd/user/{zoe-voice-regression,zoe-serena-pregate-restart,zoe-offbox-backup,zoe-backup-verify}.timer`, and `~/.config/systemd/user/zoe-training.timer` if it exists (its service stays: the flow starts it). `systemctl --user daemon-reload`. Check: `scripts/maintenance/unit_inventory.py --summary` reports no UNTRACKED.
4. **Install the new unit and timer** (copies of the repo templates): `scripts/night/install_night_window.sh --dry-run`, then without `--dry-run`. It carries `--presleep-extra`, `--post-jobs`, `--after-stages`, `TimeoutStartSec=14700`, and the timer at 02:00. Check: `systemctl --user cat zoe-night-window.service | grep -E 'after-stages|presleep-extra|TimeoutStartSec'` shows all three; `systemctl --user list-timers zoe-night-window.timer` shows the next 02:00.
5. **Re-copy the watchdog service**: `cp scripts/setup/systemd/flue-zoe-telegram-watchdog.service ~/.config/systemd/user/ && systemctl --user daemon-reload`. Check: `systemctl --user cat flue-zoe-telegram-watchdog.service | grep WINDOW_OPEN`.
6. **Dry-run the whole flow**: `scripts/night/night_window.sh --dry-run --after-stages router_finish,voice_regression,serena_restart,offbox_backup,backup_verify --presleep-extra zoe-training.service`. Check: it prints the pre-sleep order (training, backup, export), the plan, and one `after-restore stage N` line per stage with needs, plan, cap and priority.
7. **Run the daytime rehearsal (next section) and fix anything it shows.** No night job runs unattended before a daytime rehearsal.
8. **First unattended night with the router flag OFF.** Next morning: `scripts/night/night_window.sh --summary` and `~/.zoe/night-reports/<date>.md`: the pre-sleep, the 12B jobs, `router_train` showing the flag-off line, then the five post stages with a status each, one restore, outcome ok. Check the off-box snapshot is tonight's (`zoe_offbox.py check`) and `~/.zoe-logs/voice-regression.log` has tonight's run.
9. **Only then** set `ZOE_ROUTER_SELFTRAIN=on` in `services/zoe-data/.env` (nothing to restart: the stage reads it each night) - and only after the router stage's own daytime `--rehearse`.

**How to check at any point**: `systemctl --user list-timers`; `journalctl --user -t zoe-night-window --since yesterday`; the night report; `scripts/maintenance/zoe_ground_truth.sh`.

**Roll back to today's timers** (any step; the services were never changed): (a) `scripts/night/install_night_window.sh --uninstall` (re-enables `zoe-dreaming.timer` if the installer disabled it) or re-copy `~/.zoe/night-migration/zoe-night-window.*` and `daemon-reload`; (b) restore the timer files: `cp ~/.zoe/night-migration/*.timer ~/.config/systemd/user/ && systemctl --user daemon-reload`; (c) re-enable exactly those listed as `enabled` in `enabled-before.txt`: `systemctl --user enable --now zoe-voice-regression.timer zoe-serena-pregate-restart.timer zoe-offbox-backup.timer zoe-backup-verify.timer zoe-training.timer`; (d) `git revert` the PR for the repo side. The only data the flow writes beyond today's jobs is `data/router_selftrain/pending.json` (inert while the flag is off).

## Daytime rehearsal recipe (before any night job runs unattended)

Run by day with `voice-day-ok` set for today (the landing gate allows voice work), the household not mid-conversation, one thing at a time:

1. `scripts/night/night_window.sh --dry-run` with the flags of runbook step 6: read the plan; nothing changes.
2. **Pre-sleep, for real, by hand**: `scripts/night/night_window.sh --presleep --anytime --presleep-extra zoe-training.service` - training prep, backup, export in order; check `~/.zoe/night-window/presleep-<date>.json` has `rc 0` for all three, backup before export.
3. **The sleep and restore, with the real pre-job** on one recording: `scripts/night/night_window.sh --rehearse-repass` (real stops, compaction, restore order; no 12B). Check every unit is back healthy and the `WINDOW_OPEN` marker is gone.
4. **The router stage's own path**: `python3 scripts/maintenance/router_selftrain.py --rehearse` (guards, stop, compact, 8 GPU steps, restore; promotes nothing).
5. **Each post stage, in flow order, the way the flow starts it** (so the stage guards are exercised): for each of `zoe-voice-regression.service zoe-serena-pregate-restart.service zoe-offbox-backup.service zoe-backup-verify.service`: `systemctl --user set-environment NIGHT_FLOW_STAGE=1; systemctl --user start --wait <unit>; echo rc=$?; systemctl --user unset-environment NIGHT_FLOW_STAGE`. Expected: probe `0` (or the documented skip), Serena `0`, off-box `0` or `3`, verify `0` or `5` (not due). Run the probe only on a quiet box, never beside a landing.
6. **Failure isolation**: stop one unit mid-run (`systemctl --user stop zoe-offbox-backup.service` while it runs) and repeat step 5 in order - the next stage still starts; the unit tests `tests/unit/test_night_flow_stages.py` pin the same.
7. Write the outcome in the morning-report folder or this note; only then take step 8 of the runbook.

## What this change did not do

The self-improver, the struggle retrain's split, the weekly consolidation and music discovery are not stages (table above). The household's dream window (`dream_window`) still does not choose the start; the timer is fixed at 02:00. Nothing in the runbook or the rehearsal was run.
