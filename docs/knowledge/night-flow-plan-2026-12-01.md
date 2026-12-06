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
| 1 | backup | pre (awake) | nothing | 10 min (25) | no | `zoe-backup.service` |
| 2 | memory_export | pre | nothing | 5 min (25) | no | `zoe-memory-export.service` - **the copy BEFORE the digest mutates the store** |
| - | sleep | | | | | stops zoe-data, router sidecar, Kokoro, the 4B; compacts |
| 3 | omi_repass | listen | GPU | 20 min (40) | yes (best effort) | pre-job `zoe-omi-repass.py` |
| 4 | twelve_b_jobs | think | the 12B | the cap | **no - keeps priority** | digest, extract_prepass, dreaming, night_mind, struggle_proposals, self_review, omi_cleanread, omi_day_review |
| 5 | router_train | learn | GPU (12B unloaded, compacted) | 49 min needed (55) | yes: skipped under 49 min left; **not built at all while `ZOE_ROUTER_SELFTRAIN` is off** | `router_selftrain.py --night-train` |
| 6 | restore | wake | - | 12 min reserve | no | the window's one restore, brain first (end-by 03:55) |
| - | fallback_4b | catch-up (awake) | the 4B brain | each job's own timeout (digest 25, dreaming 20), **clipped to 04:10** | only when a job did not finish on the 12B | that job again on the live 4B (`after_restore`; the digest only when zoe-data's 03:00 loop was missed) |
| - | index_compaction | catch-up | zoe-data | up to 15, **clipped to 04:10** | only when dreaming finished on the 12B | `zoe-nightly-dreaming.py --only-compaction` (the weekly index-compaction trigger; it needs zoe-data, so it waits for the restore) |
| 7 | router_finish | post (awake) | the brain | 10 min (25) | yes, priority 4; **not built at all while `ZOE_ROUTER_SELFTRAIN` is off** | `router_selftrain.py --finish-pending` (only with a candidate pending) |
| 8 | voice_regression | post | brain + zoe-data + quiet box | 15 min (90: `VOICE_REGRESSION_CAP_S` = the unit's `TimeoutStartSec` with the quiet-box drop-in: 45 min wait + 5 min Postgres + 30 min replay + slack) | yes, priority 2 | `zoe-voice-regression.service` (its quiet-box drop-in stays) |
| 9 | serena_restart | post | nothing | 1 min (10) | yes, priority 3 | `zoe-serena-pregate-restart.service` - **always after the probe** (the ~85 min .gitignore walk skews STT timing) |
| 10 | offbox_backup | post | nothing + network | 15 min (60) | yes, **priority 1 - kept longest** | `zoe-offbox-backup.service`; **skipped** ("off-box backup is not configured on this box", unit not started) when `zoe_offbox.py configured` exits 6 (no `offbox.env`) |
| 11 | backup_verify | post | nothing + network, RAM floor | 15 min (45) | yes, priority 5 - dropped first | `zoe-backup-verify.service` (self-gates to ~weekly; its off-box half already reports `offbox=skipped` without `offbox.env`) |

The two catch-up rows are not `FLOW_STAGES` entries: they are the window's own `after_restore` step. Both are backend-"4B" jobs whose kill time is clipped to the start of the voice gate (`blackouts[0][0]`, 04:10), and `plan_after` reads the clock when it runs, after them, so their real time is always counted. Worst case: the catch-up ends at 04:10, leaving (05:50 - 04:10) - 1 = 99 min for the post stages, against 56 min of plans with the router armed (46 with it off): no stage is dropped by the catch-up alone (pinned by `test_the_worst_case_catch_up_still_leaves_every_post_stage_its_plan`).

Rules, all in code and pinned by tests:

- **The 12B's jobs keep priority in the sleep**: the learn stage only gets what they leave (net of the 12-minute restore reserve and 2 minutes), and is skipped with a report line under 49 minutes.
- **Voice is back by the existing end-by (03:55)**; the post stages run awake until `flow_end` 05:50 (`NIGHT_FLOW_END`). The plan (`plan_after`) drops the highest priority number first when the time left cannot hold every stage's budget, one report line per dropped stage. Each kept stage's kill time leaves the budget of every later kept stage with a higher priority (a lower number), so an overrunning early stage cannot eat the off-box backup's share.
- **Failure isolation**: every stage is wrapped; whatever one does (fail, time out, raise) the next one runs and the restore is untouched (post stages run after it anyway). A unit stage that times out is stopped (`start --wait` only ends the client). A stage that needs the brain is skipped, not run blind, if it does not answer.
- **Stages that need the brain run before the sleep or after the restore, never inside it.** The post unit stages run with `NIGHT_FLOW_STAGE=1` (set in the user manager for the stage, unset after, also after a timeout) so the off-box backup and the restore drill stand down their "the night window owns the box" guards (clock band, night unit active) - an OPEN sleep (the `WINDOW_OPEN` marker) still refuses them. If the restore itself fails, no post stage runs (the box needs a human first).
- **A router_finish that times out or fails runs `router_selftrain.py --recover`** (it may have been cut off mid-deploy, leaving the sidecar on an unverified model). The recovery's kill time is the smaller of 900 s and the time left before `flow_end`, never under 120 s, so the unit (and the lander/deploy pause that follows it) ends at the flow end; a recovery cut off by that bound leaves the deploy marker for the next `--recover` or the next night's finish, and a failed recovery is loud (event, report note, `ALARM-router-recovery`).
- **Gates unchanged**: the router's held-out guard, ratchet and replay gate are exactly as before; only where they run moved.
- **No `ZOE_*` read in the window at all**: the unit hands the router flag in as an ARGUMENT, `--router-selftrain=${ZOE_ROUTER_SELFTRAIN}`, expanded by systemd from the unit's EnvironmentFile (`services/zoe-data/.env`; the unit's `Environment=ZOE_ROUTER_SELFTRAIN=off` is only the unset default). systemd's rule (systemd.exec, `EnvironmentFile=`): settings from EnvironmentFile= override Environment= settings regardless of line order, so setting the flag in the env file the unit loads is what reaches `--router-selftrain`. `night_window.py` parses that value with typed_env's bool rule (`parse_router_selftrain`: 1/true/yes/on = on; empty or anything else = off) and never reads the flag from its environment (an argv value is not an env read; a test scans the source). `router_selftrain.py` keeps its own guard through `scripts/lib/router_selftrain_flag.py` (it inherits the same env file). Without the argument (a hand run) the router stages are off. New env names are `NIGHT_*`.
- **What the report says per job**: exactly one of `ran` (did work), `idle` (nothing to do, with the job's reason), `off` (its flag is off, the flag named), `skipped` (not started: no time, a precondition, dropped for time) or `failed` (anything else) - `job_outcome` in the code. The JSON report carries `outcome` / `outcome_why` per job and `outcome_counts`; the markdown has an outcome column and the counts; the journal line carries `ran=N idle=N off=N skipped=N failed=N`. The window's own `status` (which drives the exit code) is unchanged: a job that exits clean while its flag is off still keeps the night green, it just no longer reads as work done.
- **One summary line per night**: a retry slot (03:05 / 03:15) that skips because tonight already ran leaves a note for its own systemd invocation, and that invocation's `--summary` prints `NIGHT_WINDOW_RETRY_SKIPPED reason=already-ran` instead of a second copy of `NIGHT_WINDOW_SUMMARY`. By hand (`--summary` with no `INVOCATION_ID`) it is always the newest night's summary.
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

**Not a stage, on purpose:** the old 02:00 `zoe-training` job. Its timer and unit files were removed from the live box on 2026-10-18 (the generation-0 training cycle) and no template was ever in the repo, so a stage that started it would have been a failed start every night; the stage, its `--presleep-extra` mechanism (it had no other user) and its busy-unit entry were removed on 2026-12-06. `test_every_unit_a_flow_stage_names_has_a_template_in_the_repo` now fails if any stage or the night unit's Exec lines name a unit with no template.

**Removed instead of staged:** `zoe-voice-regression.timer`, `zoe-serena-pregate-restart.timer`, `zoe-offbox-backup.timer`, `zoe-backup-verify.timer` (the `.service` files stay as the stage bodies), the weekly in-process `router_selftrain_weekly` job and its three flags in `services/zoe-data` (`ZOE_ROUTER_SELFTRAIN_DOW/_HOUR/_TIMEOUT_S`), and on the live box `zoe-backup.timer` / `zoe-memory-export.timer` / `zoe-dreaming.timer` (the installer).

## Migration runbook for the LIVE box (do not run from an agent; the owner or the landing session does)

Preconditions: the PR is merged and deployed (the repo's `zoe-night-window.{service,timer}` templates are the new ones); no night window is running (`systemctl --user is-active zoe-night-window.service` prints `inactive`); do it in the daytime. `ZOE_ROUTER_SELFTRAIN` stays off through step 8.

1. **Snapshot today's state for the rollback.** `mkdir -p ~/.zoe/night-migration && systemctl --user list-timers --all > ~/.zoe/night-migration/timers-before.txt && for u in zoe-voice-regression zoe-serena-pregate-restart zoe-offbox-backup zoe-backup-verify zoe-night-window; do systemctl --user is-enabled $u.timer >> ~/.zoe/night-migration/enabled-before.txt 2>&1; cp -a ~/.config/systemd/user/$u.* ~/.zoe/night-migration/ 2>/dev/null; done`. Check: the two text files and the copied unit files exist.
2. **Stop and disable the timers the flow replaces** (their services stay): `systemctl --user disable --now zoe-voice-regression.timer zoe-serena-pregate-restart.timer zoe-offbox-backup.timer zoe-backup-verify.timer`. If `zoe-backup.timer`, `zoe-memory-export.timer` or `zoe-dreaming.timer` are still enabled (the installer normally disabled them), disable them too. Check: `systemctl --user list-timers | grep -E 'voice-reg|serena-pregate|offbox|backup-verify|zoe-backup|memory-export|dreaming'` prints nothing.
3. **Remove the installed copies of the deleted timer templates** (the files, not the services): `rm ~/.config/systemd/user/{zoe-voice-regression,zoe-serena-pregate-restart,zoe-offbox-backup,zoe-backup-verify}.timer`. `systemctl --user daemon-reload`. Check: `scripts/maintenance/unit_inventory.py --summary` reports no UNTRACKED.
4. **Install the new unit and timer** (copies of the repo templates): `scripts/night/install_night_window.sh --dry-run`, then without `--dry-run`. It carries `--presleep`, `--post-jobs`, `--after-stages`, `TimeoutStartSec=14700`, and the timer at 02:00. Check: `systemctl --user cat zoe-night-window.service | grep -E 'after-stages|--presleep|TimeoutStartSec'` shows all three; `systemctl --user list-timers zoe-night-window.timer` shows the next 02:00.
5. **Re-copy the watchdog service**: `cp scripts/setup/systemd/flue-zoe-telegram-watchdog.service ~/.config/systemd/user/ && systemctl --user daemon-reload`. Check: `systemctl --user cat flue-zoe-telegram-watchdog.service | grep WINDOW_OPEN`.
6. **Dry-run the whole flow**: `scripts/night/night_window.sh --dry-run --after-stages router_finish,voice_regression,serena_restart,offbox_backup,backup_verify`. Check: it prints the plan, and one `after-restore stage N` line per stage with needs, plan, cap and priority.
7. **Run the daytime rehearsal (next section) and fix anything it shows.** No night job runs unattended before a daytime rehearsal.
8. **First unattended night with the router flag OFF.** Next morning: `scripts/night/night_window.sh --summary` and `~/.zoe/night-reports/<date>.md`: the pre-sleep, the 12B jobs, no `router_train` / `router_finish` rows at all and the single line `Router self-training: off` (`router_selftrain=off` in the journal line), then the four other post stages with an outcome each (`offbox_backup` reads `skipped` on a box without off-box backup), one restore, outcome ok; the journal has ONE `NIGHT_WINDOW_SUMMARY` line for the night. Check the off-box snapshot is tonight's (`zoe_offbox.py check`) and `~/.zoe-logs/voice-regression.log` has tonight's run.
9. **Only then** switch router self-training on, and only after the router stage's own daytime `--rehearse`: (a) add the router stop net to the night unit, `scripts/night/install_night_window.sh --with-router-recover --dry-run`, then without `--dry-run` (it copies the drop-in `zoe-night-window.service.d/50-router-recover.conf` and daemon-reloads; check with `systemctl --user cat zoe-night-window.service | grep recover-if-marked`); (b) make sure the installed night unit is this template (it carries `--router-selftrain=${ZOE_ROUTER_SELFTRAIN}`: `systemctl --user cat zoe-night-window.service | grep router-selftrain`; if not, re-run `install_night_window.sh`), then set `ZOE_ROUTER_SELFTRAIN=on` in `services/zoe-data/.env` - the env file the night unit loads, whose value overrides the unit's `Environment=` default whatever the line order (nothing to restart: systemd expands it into the argument at each start, and `router_selftrain.py`'s own guard reads the same file). A hand run through `night_window.sh` must pass `--router-selftrain=on` itself AND have the flag in its environment for the script's own guard (`ZOE_ROUTER_SELFTRAIN=on scripts/night/night_window.sh ... --router-selftrain=on`). Switching the flag off later is the `.env` edit alone: the stop net is deliberately left installed, because after a bad night an interrupted swap must still heal; only `--uninstall` of the whole night window removes it.

**How to check at any point**: `systemctl --user list-timers`; `journalctl --user -t zoe-night-window --since yesterday`; the night report; `scripts/maintenance/zoe_ground_truth.sh`.

**Roll back to today's timers** (any step; the services were never changed): (a) `scripts/night/install_night_window.sh --uninstall` (re-enables `zoe-dreaming.timer` if the installer disabled it) or re-copy `~/.zoe/night-migration/zoe-night-window.*` and `daemon-reload`; (b) restore the timer files: `cp ~/.zoe/night-migration/*.timer ~/.config/systemd/user/ && systemctl --user daemon-reload`; (c) re-enable exactly those listed as `enabled` in `enabled-before.txt`: `systemctl --user enable --now zoe-voice-regression.timer zoe-serena-pregate-restart.timer zoe-offbox-backup.timer zoe-backup-verify.timer`; (d) `git revert` the PR for the repo side. The only data the flow writes beyond today's jobs is `data/router_selftrain/pending.json` (inert while the flag is off).

## Daytime rehearsal recipe (before any night job runs unattended)

Run by day with `voice-day-ok` set for today (the landing gate allows voice work), the household not mid-conversation, one thing at a time:

1. `scripts/night/night_window.sh --dry-run` with the flags of runbook step 6: read the plan; nothing changes. It prints `--router-selftrain=off` (no argument = off); add `--router-selftrain=on` to see what an armed night plans for the router stages.
2. **Pre-sleep, for real, by hand**: `scripts/night/night_window.sh --presleep --anytime` - backup, then export; check `~/.zoe/night-window/presleep-<date>.json` has `rc 0` for both, backup before export.
3. **The sleep and restore, with the real pre-job** on one recording: `scripts/night/night_window.sh --rehearse-repass` (real stops, compaction, restore order; no 12B). Check every unit is back healthy and the `WINDOW_OPEN` marker is gone.
4. **The router stage's own path**: `python3 scripts/maintenance/router_selftrain.py --rehearse` (guards, stop, compact, 8 GPU steps, restore; promotes nothing).
5. **Each post stage, in flow order, the way the flow starts it** (so the stage guards are exercised): for each of `zoe-voice-regression.service zoe-serena-pregate-restart.service zoe-offbox-backup.service zoe-backup-verify.service`: `systemctl --user set-environment NIGHT_FLOW_STAGE=1; systemctl --user start --wait <unit>; echo rc=$?; systemctl --user unset-environment NIGHT_FLOW_STAGE`. Expected: probe `0` (or the documented skip), Serena `0`, off-box `0` or `3` (on a box without off-box backup, skip it: `python3 scripts/maintenance/zoe_offbox.py configured` exits `6` and the flow never starts that unit), verify `0` or `5` (not due). Run the probe only on a quiet box, never beside a landing.
6. **Failure isolation**: stop one unit mid-run (`systemctl --user stop zoe-offbox-backup.service` while it runs) and repeat step 5 in order - the next stage still starts; the unit tests `tests/unit/test_night_flow_stages.py` pin the same.
7. Write the outcome in the morning-report folder or this note; only then take step 8 of the runbook.

## Rehearsal runbook: downtime, preconditions, aborts, and running it from the worktree

Everything below is read from the code (named in each line); nothing here was run. It fills in the recipe above for a daytime slot (10:00 to 12:00). Steps 1 and 5 to 7 of the recipe never take voice down; steps 2 to 4 are covered here.

### Can it run before the PR has landed, without installing anything?

Yes, for steps 1 to 4. The scripts derive `REPO` from their own file location (`night_window.py`, `router_selftrain.py`, `gpu_train_window.py` all use `Path(__file__).resolve().parents[2]`), so run them by absolute path from the worktree; no timer, unit or flag needs to change. The backup and export services in step 2 are existing installed units the PR does not change.

| Runbook step | What it changes on the box | Needed for the rehearsal? | Undo |
|---|---|---|---|
| 1 snapshot | writes `~/.zoe/night-migration/` | no | `rm -r` that folder |
| 2 disable replaced timers | stops 4 timers | no (they do not fire at 10:00 to 12:00 except as scheduled) | `systemctl --user enable --now <timer>` per `enabled-before.txt` |
| 3 remove old timer files | deletes 4 timer files | no | re-copy from the snapshot |
| 4 install the new unit | `install_night_window.sh` copies the unit and timer templates, disables `zoe-dreaming.timer`, `zoe-backup.timer`, `zoe-memory-export.timer` | no: steps 2 to 4 of the recipe call the scripts directly; only the post-stage services in recipe step 5 are installed units | `install_night_window.sh --uninstall` |
| 5 watchdog copy | replaces one service file | no | re-copy the old file |
| 6 dry run | nothing | yes (recipe step 1) | n/a |

Worktree caveats found in the code:
- `NightCfg.unit_env_file` is `REPO/services/zoe-data/.env`. The worktree has no such file, so `load_unit_env` loads nothing and `repass_preflight` refuses the rehearsal ("POSTGRES_URL is not set", exit 2, nothing stopped). To run recipe step 3 from the worktree, put the unit's environment in the process (for example `set -a; . /home/zoe/assistant/services/zoe-data/.env; set +a`, never print it) or run the live checkout's identical `night_window.sh` once the PR has landed.
- `router_selftrain.py` keeps `pending.json` and `gpu_window_open.json` under `REPO/data/router_selftrain` of the worktree, so a worktree rehearsal cannot disturb the live candidate; its candidate dataset and base model must still be reachable from there (unverified).
- Recipe step 5 runs the installed `.service` files. Run it only if `diff -q` shows each installed copy equals the repo's (`scripts/setup/systemd/`); otherwise re-copy that one service first.

### Preconditions (all must hold; each is a command)

| Check | Command | Expected |
|---|---|---|
| No harness or replay is running | `flock -n /tmp/zoe-voice-harness.lock true; echo $?` | `0` (the lock is `HARNESS_LOCK` in `gpu_train_window.py`) |
| Night gate says voice work may run | `bash scripts/landing/night_busy.sh voice; echo $?` and the same with `deploy` | both print `1` (exit 0 means "pause", `rehearse` refuses on it in `NightWindow.preflight`) |
| Today is cleared for daytime voice work | `cat ~/.zoe/agent-tools/voice-day-ok` | today's date or `always` (else `date +%F > ~/.zoe/agent-tools/voice-day-ok`, delete it afterwards) |
| No lander queued | `wc -c < ~/.zoe/agent-tools/voice-pending.txt` | `0` |
| No voice landing or harness process | `pgrep -af 'land_voice_pr.sh\|voice_regression_probe.py\|measure_voice.py\|measure_tts.py'` | no output (these four patterns are checked by `check_guards`) |
| Night window and rivals idle, no marker | `systemctl --user is-active zoe-night-window.service zoe-router-retrain.service zoe-voice-regression.service zoe-backup.service; ls ~/.zoe/night-window/WINDOW_OPEN` | four `inactive`; `ls` says no such file (`RIVAL_UNITS`, `NIGHT_MARKER`) |
| Clock outside the night band | `date +%H:%M` | not 01:50 to 04:55 (`night_window.py` refuses a rehearsal there; `FORBIDDEN_BANDS = ((1, 50, 5, 0),)` in `gpu_train_window.py`) |
| Nobody mid-conversation | `curl -sf -m 3 http://127.0.0.1:8000/health` | `last_voice_turn_age_s` of 600 or more (`QUIET_MINUTES = 10`) or absent |
| Memory | `awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo` | informational only: the code measures after the stops. `NightCfg.min_avail_mb` is 1200 (`NIGHT_MIN_AVAIL_MB`, the night window's floor, with a hard abort under `FLOOR_HARD_FRACTION` of it); the trainer refuses below `MIN_TRAIN_MEM_MB = 2048` MemAvailable with brain and speech stopped (and `MIN_FREE_DISK_MB = 4096` free disk) and restores |
| Everything healthy | `for u in 11434 10201 11436 8000; do curl -sf -m 3 http://127.0.0.1:$u/health >/dev/null; echo $u rc=$?; done` | four `rc=0` (`HEALTH` in `night_window.py`: brain 11434, speech 10201, router 11436, zoe-data 8000; the trainer's guard refuses when the brain is not healthy) |
| Compaction privilege (GPU run) | `sudo -n -l /usr/local/libexec/zoe-priv/zoe-mem-compact 3; echo $?` once the owner has installed the helper, else `sudo -n true; echo $?` | `0` (`gpu_train_window.can_compact` asks `zoe_priv.can_run`, so it stays true after the broad grant is removed); without it the GPU run is refused before anything stops |

### Worst-case voice downtime

Voice means the brain plus speech. Numbers are bounds from the constants, not measurements.

| Step | What stops | Bound | From |
|---|---|---|---|
| 2 pre-sleep | nothing (the household stays served; load only) | 0 min | `--presleep` runs `presleep_units` with `presleep_timeout_s` = 1500 s per unit; no stop is issued |
| 3 `--rehearse-repass` | zoe-data (when `stop_zoe_data`), router, speech, brain, in `STOP_ORDER` | stop + compaction under 8 min worst (4 stops x 90 s command timeout; up to 6 compaction retries of 3 s plus the compaction); then the pre-job, bounded by `cfg.cap_min` forced to 25 min for a rehearsal (the `omi_repass` job timeout is 2400 s, the cap wins); then the restore: brain at most `attempts` 2 x (`wait_s` 240 s + 60 s start timeout) about 10 min with compaction, speech the same again, so voice is back no later than about 23 min after the restore starts | `sleep_units`, `cfg.cap_min`, `HEALTH`, `bring_back`, `restore_all` |
| 4 `router_selftrain.py --rehearse` | brain and speech (zoe-data and router stay) | voice back at or before 40 min after the start: `REHEARSE_PLANNED_MIN = 45` minus `REHEARSE_VOICE_MARGIN_MIN = 5` sets `voice_back_by`; the trainer is killed `RESTORE_BUDGET_S` (12 min) before that (`RunClock.train_budget_s`), and `check_guards` refuses to start with under 20 min of training budget; the restore is `BRAIN_TRIES = 4` x `BRAIN_HEALTH_TIMEOUT_S` = 180 s plus `KOKORO_HEALTH_TIMEOUT_S` = 150 s, inside that 12 | `gpu_train_window.py`, `plan_clock`, `GpuWindow.restore` |

Whole rehearsal: steps 2 to 4 never overlap, so the worst case is the two stops added together, about 50 min (step 3) plus 40 min (step 4) of voice downtime, in two separate stretches, never more than one at a time; typical, with the box healthy, is a few minutes each way for the stops and restores plus a short job. Run step 3 and step 4 as separate slots, confirm voice is back between them.

### Abort and recover (each step)

First, always: confirm what is down with the health loop above. Then:

| Step | Stop it | Restore voice | Confirm |
|---|---|---|---|
| 2 pre-sleep | `systemctl --user stop zoe-backup.service zoe-memory-export.service` (a stopped unit leaves nothing down; this step stops no household service) | nothing to restore | `systemctl --user is-active` on the two prints `inactive`; `~/.zoe/night-window/presleep-<date>.json` shows what ran |
| 3 `--rehearse-repass` | Ctrl-C the foreground command (SIGINT/SIGTERM: `night_window.sh` traps them, exits 130/143 and its EXIT trap runs `--restore-only` if `WINDOW_OPEN` is present); the job is bounded by the cap anyway | `bash /home/zoe/.worktrees/router-nightly/scripts/night/night_window.sh --restore-only` (the same command from the live checkout after landing). It takes the brain lock, reads `WINDOW_OPEN`, stops speech, compacts, starts the brain, then speech, router and zoe-data in `RESTORE_ORDER`, removes the marker only when all are healthy, is idempotent, and with NO marker file logs "no marker file, so this tool has stopped nothing" and only stops leftover night units (it starts nothing); if a live window owns the marker it does nothing | the four-port health loop all `rc=0`; `ls ~/.zoe/night-window/WINDOW_OPEN` says no such file; the last `restore-*.log` in `~/.zoe/night-window/` ends `everything back and healthy` |
| 4 router `--rehearse` | Ctrl-C the command (its handler turns SIGINT into a `SystemExit` that unwinds `GpuWindow.__exit__`, which restores); the trainer is killed by its own deadline anyway | `python3 /home/zoe/.worktrees/router-nightly/scripts/maintenance/router_selftrain.py --recover` heals both a stale `gpu_window_open.json` (`recover_from_marker`: stop speech, compact, brain up to 4 tries, speech) and an interrupted deploy marker; with no marker it does nothing. A re-run of `--rehearse` also recovers a stale marker first | the health loop all `rc=0`; `ls data/router_selftrain/gpu_window_open.json` says no such file |

If the brain does not come back after either restore, the log prints the operator command: `sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'` then `systemctl --user start llama-server.service kokoro-tts.service`.

### What proves success

Step 3: exit 0 (or the documented degraded 3) from `night_window.sh --rehearse-repass`, `WINDOW_OPEN` gone, the report file named `<date>-rehearse*` in `cfg.report_dir` with the restore line `everything back and healthy`. Step 4: exit 0 from `router_selftrain.py --rehearse`, journal under `data/router_selftrain/runs/`, nothing promoted, `gpu_window_open.json` gone.

## Why router self-training is off

The learn stage (`router_train`) and its finish step run only when `ZOE_ROUTER_SELFTRAIN` is on, and it stays off for now because there is nothing fresh to learn from: the candidate miner that would feed it is not scheduled, so the newest candidate set is months old and tiny, and the evaluation set it would be judged on is only 81 cases - too few to tell a real gain from noise. Switching it on needs three things first: (a) a scheduled miner whose output is checked for near-duplicates against the test set, with a fixed slice the router must never regress on; (b) a larger test set; (c) a silent side-by-side trial on real turns (the candidate answers in the shadow, nothing it says is used) before any promotion. The cost is voice: with self-training on, the measured nightly voice-down time would rise from single-digit minutes to roughly 70-80 minutes (the stop, the GPU training round, the scoring and the restore), so it has to earn that.

## What this change did not do

The self-improver, the struggle retrain's split, the weekly consolidation and music discovery are not stages (table above). The household's dream window (`dream_window`) still does not choose the start; the timer is fixed at 02:00. Nothing in the runbook or the rehearsal was run.

## Review-triage changes that moved numbers (2026-12-03)

- `router_finish` gets `ROUTER_FINISH_GRACE_S` = 150 s between SIGTERM and SIGKILL (the rollback waits up to 120 s for the sidecar, plus 30 s); every other job keeps 15 s. After a timed-out, killed or failed finish the flow always runs `router_selftrain.py --recover`; the unit also runs it as a third `ExecStopPost`.
- `voice_regression` cap: 5400 s (was 1800 s): see the table row 8.
- A sleep refused before anything was stopped still runs `offbox_backup` and `backup_verify` (`INDEPENDENT_AFTER_STAGES`); `serena_restart`, `router_finish` and `voice_regression` do not.
- The deploy workflow's "Wait for a quiet household" step passes `ZOE_DEPLOY_NIGHT_WAIT_MAX_MIN=250` (the script's own default stays 90) and its step timeout is 360 minutes.
- A manual GPU run that falls back to CPU is refused unless the ten-hour CPU round fits before the clock's voice-back time; the night flow never falls back.
- `run_eval` removes its output file first and fails on a non-zero exit, so a re-measured incumbent can never be a stale file.
- `--night-train` holds the same `MIN_FREE_DISK_MB` floor as the manual preflight, measured where the checkpoints and the export are written, before any large write (exit 3, degraded).
- With `ZOE_ROUTER_SELFTRAIN` off the night costs no flag read at all: the value arrives as the unit's `--router-selftrain` argument, and with it off neither `router_train` nor `router_finish` is built - no job record, no event, nothing in the per-job lists or the `off=` count, neither the script's path nor `pending.json` looked at, nothing imported. The night's only router trace is ONE line from that argument: the report field `"router_selftrain": "off"`, the summary token `router_selftrain=off` and the markdown line `Router self-training: off (ZOE_ROUTER_SELFTRAIN as the unit passed it; ...)`. The base night unit carries nothing router-related: the `--recover-if-marked` stop net is the drop-in `zoe-night-window.service.d/50-router-recover.conf`, installed only at the self-training switch-on (`install_night_window.sh --with-router-recover`, runbook step 9) and deliberately not removed by a flag-off. It looks only for a marker file (two stats in its own ExecStopPost process, no flag read) and heals an interrupted swap whatever the flag says: a marker means a swap really was in flight. A box that never switched self-training on has no net and makes no marker stats.
- The unit's last `ExecStopPost` is `night_window.sh --stop-own-stages`: it stops ONLY the post-stage units this invocation started and did not see finish, so a stage started with `start --wait` cannot outlive a killed or stopped night unit, while a backup, restore drill or replay started separately (by hand, a landing, a rehearsal) is never touched and a retry slot that skipped stops nothing. The driver records each stage unit in `~/.zoe/night-window/own-stages-<INVOCATION_ID>.json` BEFORE starting it and drops it once `start --wait` returns or the driver itself stopped it after a timeout. `NIGHT_FLOW_STAGE` is set only by this run's stage wrapper and unset by it on every return, so the net unsets it only when its own file still lists an open unit. Another invocation's file is never acted on; files older than 48 h (`OWN_STAGES_STALE_H`) are deleted unread by the next net. Without `INVOCATION_ID` (a hand run) the net identifies nothing and stops nothing.
