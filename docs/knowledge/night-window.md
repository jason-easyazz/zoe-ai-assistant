---
type: Runbook
title: The 12B night window (owner's page)
description: A nightly window in which Zoe sleeps (voice, the app, Telegram brain replies and the live 4B are down for about an hour), the 12B runs the night jobs (the nightly digest, zoe-nightly-dreaming, the night-mind pass) at a bigger context, and everything is woken again, brain first, each unit's own /health polled. What sleeps and when, the RAM arithmetic and the levers, the safety properties, how to dry-run, trial, install, abort and read the night report, the first real attempts (2026-10-09: the 12B did not load; why that is not a RAM-arithmetic problem), the ordered next experiments, the decode-variance finding (6.24 vs 3.9 tok/s was a 16-token measurement artefact), what the first real night will do, and the operator pack (install the timer, first-night checklist, morning report, rollback).
tags: [night, 12b, dreaming, brain-window, runbook, owner, memory, night-mind]
timestamp: 2026-10-09T21:30:00+08:00
---

# The 12B night window

Owner priority, 2026-10-09 01:30: "using the 12B for dreaming and improving Zoe during the night needs to be a priority." Research: `docs/research/night-mind-2026-10-09.md` (section 8.3), `docs/research/memory-bakeoff-decision-2026-10-08.md` (the 12B preflight arithmetic). Built on the bake-off runner's pieces (`scripts/perf/zmb/bakeoff.py`: the `Host` seam, the brain-window lock, `compact_memory` / buddyinfo, `clone_command` / `deep_clone_command`), not beside them.

**Status (2026-10-09 evening): the window runs.** The 12B loads at `--ngl 34` (the sweep winner, section 11), the cells-only trial scored the night mind's cells on it (section 12: 9/13 against the 4B's 7/13, before the K9-K12 code fixes), the units are ready to install (section 14), and **the timer is not installed: that is the owner's step** (section 15 has the commands and the first-night checklist). Section 13 explains why "6.24 tok/s at 18:27, 3.9 at 19:38" was one 16-token measurement, not a slower machine. Nothing has run end to end on the 12B yet: no digest, no dreaming, no real-household night-mind pass (section 14 says exactly what the first one does).

## 1. The commands

```bash
scripts/night/night_window.sh --dry-run          # FIRST. Reads the box, prints the arithmetic for every lever combination, which fits TODAY, the generated 12B command, the plan. Changes nothing.
scripts/night/night_window.sh --trial            # manual, any hour, about 25 min: 12B alone, K1-K5 on it and on the 4B at 32k, restore
scripts/night/night_window.sh                    # the window itself (the timer runs it at 02:50 with every lever written out, section 14; a manual run outside 01:30-03:40 needs --anytime)
scripts/night/night_window.sh --summary          # ONE line about the newest real night (outcome, exit, minutes, jobs, restore); read-only; the unit pipes it to the journal
scripts/night/night_window.sh --restore-only     # put everything back (idempotent; a window that is still running is left alone)
scripts/night/night_window.sh --speed-sweep      # manual, any hour, hard cap 45 min: one 12B per config of the speed grid, one restore at the end (section 11)
scripts/night/night_window.sh --cells-only       # manual, any hour, cap 40 min: load the 12B, one speed probe, ONLY the night mind's own cells (K1-K12), restore (section 12)
scripts/night/install_night_window.sh --dry-run  # then without --dry-run: the OPERATOR installs the two units (section 6)
```

Levers and pins (defaults are the 2026-10-09 sweep's winner, section 11): `--model auto|qat|q4km`, `--ctx 8192|16384|32768` (default 8192), `--kv q8_0|q4_0` (default q8_0), `--ngl N` (default 34; 38 is the sweep's faster winner but was refused twice the same evening, section 11 'Why -ngl 34'), `--batch-size N` / `--ubatch-size N` (512 / 128), `--mlock` (opt-in; the default is NO mlock since 2026-10-11, section 11), `--cells-corpus SEED` / `--cells-trace` (with `--cells-only`; the trace is the lab household only), `--fit-off` / `--fit-default`, `--binary PATH` (default: the b11194 build), `--speed-sweep`, `--cells-only`, `--sweep-stages`, `--sweep-fresh`, `--keep-zoe-data`, `--cap-min`, `--end-by HH:MM`, `--jobs digest,extract_prepass,dreaming,night_mind,struggle_proposals,self_review,omi_cleanread,omi_day_review`, `--night-mind-cmd "..."`, `--no-fallback`, `--retry-load`, `--job-reserve-mib`, `--margin-mib`. Every external command goes through the bake-off `Host` seam, so `tests/unit/test_night_window.py` (see the test file) runs the real step logic with a double.

## 2. What sleeps, when, and what is unavailable

| Step | Unit | Stopped | Woken (in this order) | Healthy means |
|---|---|---|---|---|
| 1 | `zoe-data.service` | first | **fourth** | `:8000/health` `status: ok` |
| 2 | `functiongemma-router.service` | second | **third** | `:11436/health` `status: ok` |
| 3 | `kokoro-tts.service` | third | **second** | `:10201/health` `pipeline_loaded` AND `device: cuda` (a CPU Kokoro "works" and chops every reply) |
| 4 | `llama-server.service` (the 4B) | last | **first** | `:11434/health` `status: ok` |

Only units that were **active before** are stopped, and only those are woken. Measured down-times (2026-10-09, five real stop / restore cycles): the brain 31-34 s, Kokoro 48-52 s, the router 51-55 s, zoe-data 55-67 s (from the moment each was stopped).

**The restore order (2026-12-01).** Stop speech (`kokoro-tts`) explicitly, even if it should already be stopped; compact RAM; start the brain with retries (a fresh compaction between tries) until its `/health` answers; ONLY THEN start speech, then the router sidecar, then zoe-data, each with its own health check. If the brain never becomes healthy, speech is NOT started (recorded as `skipped: the brain is not healthy`, still in the marker and the alarm), the router sidecar and zoe-data ARE still woken (zoe-data serves lists and the panel without the brain), and the existing loud path runs: the `EXIT_RESTORE_FAILED` exit code, the ALARM file, `NOT HEALTHY`, the marker kept for `--restore-only`; the report never says restored. Speech is also never started on a brain whose ACTUAL health was not confirmed in this restore: when the marker lists speech but not the brain (a partial sleep abort, marker drift in `--restore-only`), the brain is probed first and restored (speech stopped, compact, retries) if it does not answer. Every unit's step is isolated (an exception or a failed step is recorded and the next unit is still woken), the explicit speech stop is checked and retried once (a stop that still fails is recorded as FAILED and named in the status), and `restore_status` is always set. Tests: `tests/unit/test_night_window.py` (`test_the_restore_stops_speech_compacts_retries_...`, `test_a_brain_that_never_gets_healthy_...`).

**Unavailable while Zoe sleeps (about an hour a night):** the panel's voice (wake word, STT, replies, TTS), the web app and every API behind zoe-data (chat, lists, calendar, music, home control), Telegram brain replies (the Flue sidecar's brain is the 4B on `:11434`), the hourly health probes' zoe-data checks (they report red; `zoe-health` only reports), and anything else that calls zoe-data. Nothing is lost: Telegram messages queue at Telegram, and the recurring jobs that need zoe-data (the 03:00 digest, below) are run by the window itself.

**Why zoe-data is stopped by default** (the research listed it as optional): (1) RAM: it holds 1.0-1.4 GB (cgroup `memory.current`), and the 12B needs about 1.3 GB more than the box has with only the 4B and Kokoro stopped (run 2: 8,003 MB available against 9,262 MB needed); (2) **the nightly digest is not a timer job, it is a loop inside zoe-data** (`routers/system.py` `_memory_digest_loop`: sleep until 03:00, `run_nightly_digest_pass`, then the evolution NOTICE and MEASURE phases). With zoe-data running and the brain down at 03:00 that loop would hit a dead model and log `extractor_errors` (a ZERO-EFFECT ALERT). Stopped, the loop is simply not alive, so the window runs the same body itself, standalone (`scripts/night/jobs/night_digest.py`) on the 12B; (3) the jobs are standalone processes and need nothing from it except the weekly index-compaction trigger, which asks zoe-data over HTTP: dreaming runs with `--skip-compaction` and `zoe-nightly-dreaming.py --only-compaction` runs after zoe-data is back (without that, a Sunday's compaction would be silently lost: "index health unavailable" returns 0). `--keep-zoe-data` exists; it is refused when the window would cross 03:00 (its digest loop) or the Sunday 04:00 consolidation.

After a restart zoe-data's digest loop sleeps until the NEXT 03:00 and its in-process "last run" gauges read never-ran, so `GET /api/system/memory-loops/status` shows the digest `stale` until tomorrow 03:00 even though the window ran it. The night report is the truth. If zoe-data was down across 03:00 and the 12B digest did not finish, the window runs the digest again on the 4B after the wake; if zoe-data was back before 03:00, its own loop still fires and the window does not duplicate it.

## 3. The night, reconciled with the timers that already exist

| Time (local) | What | Notes |
|---|---|---|
| 02:00 | (no `zoe-training`) | the old 02:00 generation-0 training job's timer and unit were removed from the box on 2026-10-18; nothing runs it, and the night flow does not stage it (the ghost stage was removed 2026-12-06); the night still WAITS for a job running under that name, as before: `After=` on the unit and `busy_units` in the driver) |
| 02:00 (+0-2 min; 02:30 until 2026-12-01) | **`zoe-night-window --presleep`** (`ExecStartPre=-`) | **one clock since 2026-11-09**: starts `zoe-backup.service` (Postgres first, then the palace tarball), waits for it, then `zoe-memory-export.service`; the installer switches `zoe-backup.timer` / `zoe-memory-export.timer` OFF. Section 19 |
| 02:32 | `zoe-dreaming` | **absorbed**: the installer disables `zoe-dreaming.timer`; the window runs `zoe-nightly-dreaming.py` itself (12B first, then the 4B if the 12B could not). Two runs would double the work and race for the model |
| 02:40-02:45 | (the memory export, inside the pre-sleep phase) | its own header wants "a copy BEFORE the digest mutates the store"; the pre-sleep phase runs it before ANY stop, so the export is still a copy before EVERYTHING mutates |
| **~02:20 (after the pre-sleep phase; ~02:50 until 2026-12-01)** | **`zoe-night-window` (the window proper)** | waits (up to 20 min) for training / backup / export / dreaming to be inactive, up to 30 min for the panel to be quiet (10 min since the last household voice turn: zoe-data's `/health` `last_voice_turn_age_s` first, the panel log over ssh when that is null; neither readable = busy for up to 10 min, then it proceeds and logs it). The unit runs `night_window.sh --post-jobs router_train --jobs digest,dreaming,night_mind,struggle_proposals,self_review,omi_cleanread,omi_day_review --ngl 34 --ctx 8192 --kv q8_0 --end-by 03:55` (section 14). After the last 12B job, **the router self-train stage** (section 21) |
| 03:00 | (zoe-data's digest loop) | not alive: stopped (the window runs the body) |
| ~03:40 | the post-restore router step (`--finish-pending`) | only when the sleep left a candidate pending; ends before the 04:10 blackout (section 21) |
| **03:55** | **the window must be over** | hard cap 95 min (65 until 2026-12-01), shrunk to fit; zoe-data must be back before the Sunday 04:00 consolidation loop and the voice gate |
| 04:10-04:52 | voice gate (gate 04:30, then the Serena restart 04:50) | a blackout: the window never overlaps it, and a 4B fallback job is cut at 04:10 |

The timer is `Persistent=false` on purpose: a missed 02:00 must not fire at the next boot in the middle of the day. The script also refuses to start outside 01:30-03:40 without `--anytime`, and a refusal for the hour does not start any fallback job.

## 4. The RAM arithmetic and the levers

All figures in MiB (the bake-off divided the file by 1e6 and compared it with MemAvailable in MiB, which overstated every need by about 320 MiB: its -1,259 was really about -936). `need = model file + KV + compute 600 + floor 1,200`, plus 700 for the job processes that run beside the 12B (`NIGHT_JOB_RESERVE_MIB`), measured on MemAvailable after the stops and the compaction. KV = (8,192 x ctx + 189,000,000) x bytes/element (f16 2, q8_0 1.0625, q4_0 0.5625); the constants equal the bake-off's (a test pins that).

The window **chooses by the first row that fits, in this order**: the QAT q4_0 file (6,653 MiB; trained for q4_0 and the smaller file) before Q4_K_M (7,039 MiB; only on `--model q4km`, or if the QAT file is missing); then KV q8_0 before q4_0 (a q4_0 cache costs long-context accuracy; the jobs' prompts are 3-8k tokens, so 16k at q8_0 beats 32k at q4_0); then the larger context. A pin that does not fit is never relaxed. `--parallel 1` always (llama.cpp #28286: draft-MTP with more slots leaks between requests; the 12B has no draft, but one slot is also what the jobs want).

Today's dry run (2026-10-09 02:09, the box as it was, default stop set; "predicted" = MemAvailable now + 0.8 x what the four units hold):

| Levers | model | KV | compute | floor | NEED (load) | + jobs | avail | margin | fits |
|---|---|---|---|---|---|---|---|---|---|
| qat ctx 32768 KV q8_0 | 6653 | 464 | 600 | 1200 | 8916 | 9616 | 10833 | +1217 | **chosen** |
| qat ctx 16384 KV q8_0 | 6653 | 328 | 600 | 1200 | 8780 | 9480 | 10833 | +1353 | fits |
| qat ctx 32768 KV q4_0 | 6653 | 245 | 600 | 1200 | 8698 | 9398 | 10833 | +1435 | fits |
| qat ctx 16384 KV q4_0 | 6653 | 173 | 600 | 1200 | 8626 | 9326 | 10833 | +1507 | fits |
| q4km ctx 32768 KV q8_0 | 7039 | 464 | 600 | 1200 | 9303 | 10003 | 10833 | +830 | fits |

With zoe-data kept the same box predicts 10,006 (QAT at 32k q8_0 +390). It varies by the hour: at 01:49 the box had only 5.6 GB of predicted headroom because 4.6 GB was held by agents, tests and pinned pages ("everything ELSE holds ..." in the dry run names it).

**Calibration of the prediction.** Five real stop cycles measured MemAvailable after the stops at 12,220-12,383 MiB against predictions of 10,493-12,959: within about +-3 % for most; the 0.8 factor is conservative to accurate. The real run does not rely on it: it measures after the stops and chooses on that. The prediction only (a) prints the table and (b) refuses BEFORE anything is stopped when even "every stopped unit frees all it holds" cannot fit the smallest set.

**Memory the arithmetic cannot see (the finding of section 8).** The 12B's weights are ONE CUDA buffer. The window therefore also requires MemFree (not just MemAvailable) >= the buffers and, as a hypothesis the first success will calibrate, MiB in free blocks of 2 MB and up (`/proc/buddyinfo` order >= 9); it repeats `sync; drop_caches; compact_memory` up to six times to get there, logs each figure, and records NvMap's own answer (`sudo -n cat /sys/kernel/debug/nvmap/iovmm/free_size`, read-only). None of these is a gate: the load is still attempted.

## 5. The jobs, the model URL and the accounting

Order: **digest, dreaming, night-mind** (dreaming's phase 1 is documented as "after fact extraction"; the night-mind reads what they stored).

| Job | Command | 12B timeout | If it fails on the 12B |
|---|---|---|---|
| `digest` | `scripts/night/jobs/night_digest.py` (the body of `_memory_digest_loop`: `run_nightly_digest_pass`, `record_digest_run`, then the evolution NOTICE and MEASURE phases; prints COUNTS ONLY) | 25 min | runs again on the 4B after the wake, but only if zoe-data was down across 03:00 |
| `dreaming` | `scripts/maintenance/zoe-nightly-dreaming.py --skip-compaction` | 20 min | runs again on the 4B (the full script, compaction trigger included) |
| `night_mind` | `scripts/maintenance/zoe-night-mind.py --model-url http://127.0.0.1:11500/v1 --ctx-tokens <served ctx> --all-members --mode enforce --decode-tok-s <measured>` once that file exists (`--mode` is passed explicitly, `--night-mind-mode shadow|enforce` on the window changes it; the CLI's own fallback is also enforce, a test pins the two together); `--night-mind-cmd` / `NIGHT_MIND_CMD` overrides (`{model_url}`, `{model_url_v1}`, `{ctx_tokens}`, `{decode_tps}`) | 25 min | none (new; 12B only; exit 2 = model unreachable, nothing written) |

Every job gets `GEMMA_SERVER_URL=http://127.0.0.1:11500/v1` (memory_digest's `_GEMMA_URL` reads it; `{model_url}` is the same without `/v1`), `MEMORY_DIGEST_MODEL`, `MALLOC_ARENA_MAX=2`, and **`ZOE_DIGEST_LLM_TIMEOUT_SCALE`**: the digest's model calls were sized for the 4B (45 s for a 512-token extraction already needs about 11 tok/s). The scale is `ceil(1.5 x 11.4 / measured decode tok/s)` from one fixed 1.5k-token speed probe the window runs when the 12B is healthy, in the job processes only; the live service never sets it (its timeouts are unchanged byte for byte, a test pins that every call goes through `_llm_timeout`). The night-mind entry point and its contract (flags, one JSON object on stdout, exit codes) are on `feat/night-mind-v1-reflection-pass` (not merged at the time of writing; read from the other agent's worktree, never edited): until `scripts/maintenance/zoe-night-mind.py` exists, or `--night-mind-cmd` is set, the job is reported `skipped`, never faked. Open question for when it lands: that contract says the nightly digest already calls `night_mind.run_for_user` in line (at the digest's own context), so a window that also runs the standalone pass at 16k/32k would reflect twice; decide which one a window night keeps. The trial additionally scores the pass's own cells (`zoe-night-mind.py --cells`, K1-K12) on each model when the file exists.

Per job the report records wall time, prompt and generated tokens (the 12B's `/metrics` counters, before and after), the MemAvailable low (sampled every 5 s), the status (`ok`, `timeout`, `degraded` rc 3, `failed(rc)`, `killed`, `skipped` = the optional script is absent, `no time` = a requested job never ran for lack of time: exit 5 unless the 4B covered it) and the `NIGHT_JOB ...` lines the job printed (counts, never text; the full output is in `~/.zoe/night-window/logs/`, mode 0600, and is not copied anywhere).

### Every night runs the 12B, the day review runs on it last, and a slow night raises an alarm (2026-10-18)

- **Every night (owner decision 2026-10-18).** The quiet-night skip that #2107 added (a night with no new member turns was a `noop` that loaded nothing) is **removed**, not defaulted off: no precheck, no `noop` outcome, no `--no-quiet-skip`. The owner wants the 12B every night; on a night with nothing new the window costs about 3 minutes of a sleeping household's voice (2026-10-17 and 10-18: 2.6 and 3.2 min). `scripts/night/jobs/night_precheck.py` and `struggle_proposals.pending_maintenance` (its only consumer) are deleted. Older reports that say `noop` stay readable.
- **The pendant day review runs on the 12B, LAST (owner decision 2026-10-18: the 12B overnight, not the 4B evening).** `ZOE_OMI_DAY_REVIEW_LANE` defaults to `night` now (it was `both`), so zoe-data's 4B daytime loop no longer starts unless the owner opts in (`day` or `both`). The window hands the job the time it has left as `--budget-s` (its clipped timeout less `BUDGET_MARGIN_S` = 60 s; the job timeout is 2,400 s, so the end-by deadline is what binds). Before it claims a day the CLI estimates the day's cost (`omi_day_review.day_cost_s`: each packed prompt at the measured prefill rate plus 0.6 of the 900-token reply cap at the measured decode rate) and does not start a day that does not fit: `status no_time`, a counts-only `OMI_DAY_REVIEW ... status=no_time calls_planned= need_s= left_s=` line, `no_time=N` on the `NIGHT_JOB` line, no claim, nothing written. A smaller later day is still tried, and the next night retries the skipped one, oldest first. The window's kill is still the hard stop.
- **The measured numbers behind that (2026-10-18).** *Night jobs* (`~/.zoe/night-reports/2026-10-12..18.json`): the whole window took 2.6-12.7 min of a 58-65 min cap; the jobs took 25-615 s together (worst, 2026-10-13: digest 140 s, dreaming 145 s, night mind 330 s). *12B speed:* prefill 195-205 tok/s, steady decode 5.26-7.02 tok/s (median 5.86), one bad night at 1.86 (10-18). *Free 12B time before the restore reserve:* at least ~34 min on the worst night, ~45 min on a typical one. *A real day's cost* (the four pendant days in the store, packed offline with the real code, counts only, no model): a quiet day is 1 call of 771-2,317 prompt tokens; the busiest day (95 recordings, 3,873 lines) is 8 calls (14 chunks, 6 dropped by the cap) of ~2,900 prompt tokens each = 23,226, and on the 4B it proposed 48 items = 6 per call (the cap), so ~500 reply tokens per call. On the 12B: a quiet day is ~0.5-1.5 min; the busiest day is ~116 s of prefill + ~4,000 reply tokens / 5.86 = **~13-14 min at the median speed (fits)**, and **~38-40 min at 1.86 tok/s (does not fit after the other jobs: the planner skips it and the next night retries)**.
- **Decode-speed alert.** After the restore, a steady 12B decode under half the median of the last seven real nights (at least three earlier nights needed) appends a `*** DECODE SLOW ***` block to `~/.zoe/night-reports/ALARM`, sets `decode_alert` in the report and adds `DECODE_SLOW` to the journal summary line. 2026-10-18 decoded 1.86 tok/s against a median near 5.9 and still reported `ok`. It never speaks.
- **The night mind runs in enforce.** The window passes `--mode enforce` to `zoe-night-mind.py` explicitly. That is the mode the night has always run (the CLI defaults to it when `--dry-run` is absent), so it WRITES observations on any night with new turns. Owner decision 2026-10-18: keep enforce and make Zoe use it. zoe-data reads it with `ZOE_NIGHT_MIND=serve` (an owner step: `docs/knowledge/night-mind.md` "Serving the 12B's night"); the window's own digest job inherits that `serve` from the same `.env` and so never runs a second pass inside the digest.

## 6. Install, abort, uninstall

```bash
scripts/night/install_night_window.sh --dry-run   # prints every step
scripts/night/install_night_window.sh             # FIRST snapshots every replaced timer (enabled + active) to ~/.zoe/night-window/INSTALLED (atomic, never
                                                  # overwritten), then copies the units, daemon-reloads, disables the replaced timers, enables the window timers;
                                                  # any failure: INCOMPLETE, exit 1, snapshot kept, safe to re-run
scripts/night/install_night_window.sh --check     # read-only status
scripts/night/install_night_window.sh --uninstall # removes the units, restores each replaced timer to ITS snapshot state and verifies it; the snapshot
                                                  # is deleted only when all are verified, else INCOMPLETE, exit 1, snapshot kept, retry
```

The installer adds two new files and flips one timer; it edits no existing unit and no drop-in. It warns when the parked 12B unit, the model file, the py312 venv or passwordless sudo is missing. The service is `Type=oneshot`, `TimeoutStartSec=6000`, and `ExecStopPost=night_window.sh --restore-only` runs on every way out (success, failure, timeout, kill).

**Abort a running window:** `systemctl --user stop zoe-night-window.service` (or Ctrl-C a manual run): the script's own restore path runs; the stop's `ExecStopPost` runs `--restore-only` behind it, which does nothing if the window's process is still alive and wakes exactly the marker's units if it is not. Hard kill / reboot: `scripts/night/night_window.sh --restore-only` (the marker `~/.zoe/night-window/WINDOW_OPEN` lists each unit BEFORE it is stopped).

## 7. Safety properties (each has a test that goes red when it is removed)

Refuses before stopping anything: the brain-window lock (`/tmp/zoe-brain-window.lock`, shared with landings, the samantha bar and the bake-off) is still held after waiting 20 min (section 16); the hour (01:30-03:40, `--anytime` overrides); fewer than 35 minutes before 03:55; a nightly timer job or LoRA training is running (waits 20 min first); the panel had a voice turn in the last 10 minutes (waits 30 min); fragmented RAM and no passwordless sudo; a missing parked unit / binary / model file / inactive brain; even "every stopped unit frees ALL it holds" cannot fit the smallest lever set; **the 12B failed to load on the last two windows on this boot** (`~/.zoe/night-window/load_failures.json`; `--retry-load`, `--trial` or a reboot resets it) so Zoe is not put to sleep every night for a load that fails.

During: the MemAvailable floor (1,200 MiB) is checked every 5 s once the 12B is loaded; a dip between 720 MiB (0.6 x floor) and the floor is polled for up to 120 s for a recovery (the holders are logged first), anything lower, or a dip that does not recover, kills the running job and ends the window; the hard cap; every exception, signal and refusal after the first stop runs the restore. Wake: each unit's own `/health` (not `systemctl is-active`), one retry with a restart (the router gets 4 tries with 10/20/40 s backoff, `reset-failed` and a RAM compaction before EVERY try: 2026-11-06 it is CPU-only yet still calls `cudaMemGetInfo`, which dies `NvMap error 12` on fragmented RAM, and two tries failed identically for 40 min) (a fresh compaction before the brain; and, for the brain, the cold-start page-cache drop loop `scripts/maintenance/brain_cold_start.sh` while the 4B loads: the unit runs it itself as `ExecStartPre` when the `50-cold-start.conf` drop-in is installed, otherwise the window runs it just before `systemctl start`, never both; see `brain-cold-start.md`), then **loud**: `*** RESTORE FAILED ***` lines, `~/.zoe/night-reports/ALARM` naming the units and the exact commands, the marker kept so `--restore-only` retries exactly those, exit 4 (a failed unit in `systemctl --user`). The bake-off's restore never checked anything but the brain. A unit that is down never stops the others from being woken.

### A deploy never restarts zoe-data inside a night that has just started (2026-12-07)

`deploy.yml`'s "Restart zoe-data" step holds `~/.zoe/night-window/start.lock` across its last look at the night (the marker, the unit) and the restart itself. `night_window.sh` takes the same lock for an instant before it starts any night work, so a night whose timer fires in that gap waits for the restart to finish (seconds), and a night that started first is seen by the deploy's look. The restore, the summary, a dry run and the stage stop net never wait on it; It fails closed: night work never starts while the lock is held. The launcher waits up to 15 minutes (the deploy holds it for one check and one restart, and a dead holder frees it), then refuses and starts nothing. For the pre-sleep phase that is a skipped backup slot (exit 75). For the night itself the launcher calls the driver with `--refuse-start`, which only writes an ordinary refused night report (exit 2, nothing stopped, no fallback, no stage), so the 03:05 / 03:15 retry slots see a refused night and try again.

A sleep refused before any stop while a retry slot is still ahead runs nothing at all that night-slot: the 4B fallbacks and the stages behind them wait for the slot, because a unit still running at 03:05 or 03:15 is left alone by systemd and the retry would be lost. The last slot, with none ahead, runs the fallbacks. Tests: `tests/unit/test_deploy_night_window_wait.py`.

### A post stage never claims a unit someone else started (2026-12-07)

The stage wrapper (`FLOW_STAGE_SCRIPT`) asks `is-active` as its last act before `start --wait`. A unit found running there was started outside the flow after the driver's own check: the wrapper starts nothing, waits on nothing and exits 75; the driver records the stage as skipped, drops its claim and never stops that unit. What remains is the instant between that look and the start: a unit name shared with hand runs cannot close it from outside systemd, because a second start merges into the first one's job. A start landing there could be stopped by the flow only if the stage then also overran its timeout. Closing it fully needs the stage and a per-run claim unit queued in one systemd transaction; that is a follow-up, not built.

### Landings must stay out of the night (measured pause, 2026-10-19)

The window shares the brain with every landing and harness. The binding rule is the MEASURED pause in
[scripts/AGENTS.md](../../scripts/AGENTS.md) "Brain-window quiet hours": it replaced the fixed 01:50-04:55
blackout of 2026-10-13 (the window was measured finishing 02:52-03:10, not ~1 h), and the operator-local gate
`night_busy.sh voice|deploy|test` is what every lander and harness consults before it starts. The rationale and the
incident are in [merge-and-deploy.md](merge-and-deploy.md). Since 2026-10-27 the window WAITS (bounded by
`busy_wait_max_min` = 20 min, then refuses; `wait_for_lock()`) when `/tmp/zoe-brain-window.lock` is held, and the same bound applies
to a live lander, a samantha bar, a voice probe or a held voice-harness lock; and waits (`NIGHT_QUIET_WAIT_MIN`, default 30 min) for a recent voice turn.
Some lab/perf scripts still hard-code the old 01:50-04:55 span as a conservative refusal (`labs/relay`, `labs/p0-deroot`,
`scripts/perf/measure_wake.py`, `scripts/perf/omi_voice_calibrate.py`); that is safe, only stricter than the pause.

### No daytime 4B outside a person's turn (owner decision 2026-11-03)

By day (07:00-22:00 household hours) the 4B is spent only inside a turn a person started: no idle-time, background or harness 4B calls on the household slot (one llama slot; a background call holds it ~8 s and evicts the panel prefix, a ~3.6 s penalty on the next turn, measured round 3). Code, bge-small and the FunctionGemma router may run any time off the reply path. The night window (4B always, 12B when it loads) owns consolidation, reflection, clustering and the self-evolution improver. Every escalation logs its reason and cost. Basis: `docs/research/samantha-initiative-2026-11-03.md` section 4 and `docs/research/samantha-initiative-2026-11-03/lane-D-cognitive-architecture.md` section 3.3; the harness half is the binding quiet-hours rule in `scripts/AGENTS.md`.

## 8. The first real attempts (2026-10-09 01:57-02:06) and why the 12B did not load

Five `--trial` runs, each: preflight ok, four units stopped, RAM compacted, **12,220-12,383 MiB available, 12,647-12,757 MiB free**, the 12B started from the parked unit's command, healthy never reached, aborted, everything restored healthy in 55-67 s. Every one died the same way, about 13 s after the process started:

```
NvMapMemAllocInternalTagged: 1075072515 error 12      (twice)
ggml_backend_cuda_buffer_type_alloc_buffer: allocating 6637.69 MiB on device 0: cudaMalloc failed: out of memory
alloc_tensor_range: failed to allocate CUDA0 buffer of size 6960120064
```

`CUDA0: Orin (15655 MiB, 12229 MiB free)` was printed one line earlier. The same signature is in `~/zoe_12b_postboot_server.log` (2026-06-20 09:21, clean boot, 9,257 MB free); the same afternoon `~/zoe_12b_up.sh` did load it (free 11,960 MB after repeated drop_caches / compaction, `--ctx-size 4096`, `--mmproj`, started from an interactive shell) and measured about 11-13 tok/s decode and 116-139 tok/s prefill. Tried tonight, all with the same result: the parked binary (b9733, fit on), `--fit off` added, `--no-mlock`, the b11194 binary (flags translated: `--load-mode mmap+mlock`, `--reasoning off`), a second compaction round that raised the free blocks of 2 MB and up from 6.4 GB to 8.2 GB. So the failure is not the RAM arithmetic (MemAvailable and MemFree both clear the need by 4-5 GB) and not a flag; the largest single CUDA allocation this kernel's NvMap will grant looks capped somewhere between the 4B's 3.2 GB buffer (which loads) and the 12B's 6.6 GB one. `/sys/kernel/debug/nvmap/iovmm/free_size` ("Max allocatable IOVMM memory") tracks MemAvailable when read live (1.9-2.3 GB with the 4B running) and is now recorded by every window at the moment of the load, which will say whether NvMap itself reports a smaller block than the model buffer.

An ad-hoc experiment script that stopped the services outside this tool was refused by the permission system, correctly. Two more `--trial` runs through the tool were then authorised by the coordinator (owner asked for it tonight):

| 03:02 | `--ctx 16384 --kv q8_0`, `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` (the new lever, default ON on a Jetson), full offload (`--ngl` 99) | **did not load**: the same `cudaMalloc failed: allocating 6637.69 MiB` at 12.4 s. NvMap's own figure beforehand: largest allocatable IOVMM block 10,593 MiB, so NvMap did not predict the failure |
|---|---|---|
| 03:06 | the same plus **`--ngl 24`** | **loaded**: healthy 14.1 s after the start; MemAvailable 12,649 MiB before, 3,964 MiB after; served ctx 16384 |

Measured at 03:06 (one fixed 1,630-token probe): **12B prefill 125.4 tok/s, decode 5.42 tok/s** (24 layers on the GPU); the 4B at 32k, same probe: prefill 680 tok/s, decode 35.8-36.9 tok/s. The 12B's ZMA reflection pass **timed out at 720 s with no result** (the trial's budget was sized for a faster model; the trial now scales it by the measured decode speed and reports a phase without a result as an aborted outcome, exit 3), so there are **no K1-K5 numbers for the 12B**. MemAvailable low during that pass: 1,251 MiB (floor 1,200: the jobs beside a 12B at this offload are tight). The 4B at 32k scored K cells 2/5 (K2 thread recall PASS, K3 useful answers PASS; K1 observations-are-true, K4 invalidated-fact-not-restated, K5 user-stated-never-restated FAIL), identical on both runs, 24 model calls, about 6,070 prompt / 2,700-2,930 generated tokens in 120-130 s; run 2's ZMA@32k record has the same shape. Restore after the 15.6-minute run: brain 905 s down (the whole window; 12 s to healthy once started), Kokoro +16 s, router +3 s, zoe-data +9 s.

**Not isolated:** whether it was unified memory or the partial offload that made it load (the 03:02 run had unified memory and failed; `--ngl 24` without unified memory was never tried). Next: `--ngl 24 --no-unified`, then raise `--ngl` in steps of 4 with unified memory on to find how much of the 12B can sit on the GPU (decode speed rises with it).

### When the 12B will not load: the next experiments, in order

**A failed start now gets ONE retry inside the cap (2026-10-12).** The up-to-6 compactions in `sleep_units` run only before the first start; a cudaMalloc / NvMap OOM at the start used to end the window with nothing run. `load_12b_with_retry` (real nights only; a `--trial` / `--cells-only` run keeps the single attempt) now stops the failed server, runs `compact_memory` again (sudo when available) and starts once more, provided `time_left_s()` (net of the 12 min restore reserve and bounded by `--end-by`) is at least `LOAD_RETRY_MIN_LEFT_S` (330 s: the load plus the jobs' 120 s minimum); the second health wait is shortened to what the cap leaves. The two attempts count as ONE failed window in `load_failures.json`. If no load succeeds on the night (a second dead load, a refused `systemd-run` on either attempt, no room to retry, the cap ending the wait), the window restores as before, logs `NIGHT LOST: <reason>` and, after the restore, writes `~/.zoe/night-reports/ALARM` with a `*** NIGHT LOST ***` block naming the run and the reason (appended to a failed-restore alarm if there is one). The 4B fallbacks for the digest and dreaming still run after the wake. Tests: `test_night_window.py` (`test_a_failed_12b_start_gets_one_compact...`, `test_two_failed_12b_starts_restore...`, `test_a_12b_that_loads_first_time_runs_no_extra_compaction...`, `test_no_second_attempt_when_the_cap_has_no_room...`).

Each is one `--trial` (about a minute of silence when it fails, 25 minutes when it works), run by the owner or an agent the owner has authorised for a brain stop:

1. **Partial offload** (WORKS with unified memory, section 8 above): `scripts/night/night_window.sh --trial --ngl 24` (roughly half the weights on the GPU, the rest in ordinary RAM, so the single CUDA buffer falls to about half of 6.6 GB, near the 4B's 3.2 GB buffer that loads; the layer count was not read, so raise `--ngl` in steps of 4 until it fails). Decode will be slower; the window's job timeouts scale from the measured speed.
2. **Launch like June did**: from an interactive shell, outside the user manager's `app.slice` (the 2026-06-20 success was `nohup llama-server ...` in an ssh session; every attempt tonight was a `systemd-run --user` unit in `app.slice`). A one-off: stop the four units with the tool's `--trial`, or by hand, then run the parked ExecStart (ctx 4096, with the mmproj) by hand and compare.
3. **Read NvMap before and after**: `sudo cat /sys/kernel/debug/nvmap/iovmm/free_size` and `.../iovmm/clients` with everything stopped, and `/sys/module/nvmap/parameters/{enable_page_pools,pool_size}` (page pools: 500,975 pages configured); try `echo 1 | sudo tee /sys/module/nvmap/parameters/shrink_page_pools` before the load.
4. **Cold boot with the window's stops done before anything else** (`systemctl --user stop` the four units at the top of a fresh boot, then the load): the June clean-boot attempt failed too, at 9.2 GB free, so this is a last resort.
5. Upstream: the parked unit's mmproj / audio path is not needed for the night jobs and is already dropped; a 12B at IQ4 or Q3_K (a smaller buffer) is a rocks-rule question for the owner.

## 9. Reading the night report

`~/.zoe/night-reports/<date>.md` (and `.json` with every event; `<date>-trial.md` for a trial; a second run the same day gets `-HHMM`), mode 0600 in a 0700 directory. One page: the outcome line (`ok`, `refused: ...`, `aborted: ...`) with the exit code (0 ok, 2 refused, 3 aborted, 4 restore failed, 5 a job did not finish anywhere), the levers and the measured MemAvailable / MemFree before and after the load, the speed probe, the jobs table (section 5), the wake table (healthy, attempts, seconds down), notes (which fallback ran and why), and the last 30 timeline events. `~/.zoe/night-reports/ALARM` exists only while a restore is incomplete or after a night in which the 12B never loaded. The bare log of each run is `~/.zoe/night-window/run-<stamp>.log`.

## 10. What is unverified

Listed in `docs/knowledge/open-problems.md` (the 2026-10-09 night-window lines): the 12B load; every job on the 12B (the digest runner's `--check` passed against the real database; no job has run end to end on a loaded 12B); the timeouts and the 12B's speed on this build (June's 11-13 tok/s is for 4-9 token replies); the night-mind entry point; the first timer-started run; `FREED_FACTOR`; the big-block threshold.

## 11. 12B speed sweep 2026-10-09

Owner question (11:45): the live 4B was squeezed with a measured flag research (build b11194, `--load-mode mmap+mlock`, q8_0 KV, ...); the 12B had only ever run with the parked unit's flags (5.4 tok/s). `scripts/night/night_window.sh --speed-sweep` (manual, any hour, hard cap 45 min, the same brain-window lock and the same single stop / single restore as the trial; `scripts/night/speed_sweep.py` holds the grid, the probes and this table's renderer) loads one transient 12B per config, runs two fixed probes (a 1.6k-token prompt for 96 tokens, and the **night shape**: a 2,800-token prompt for 320 tokens, the night-mind pass's real size) and records what loaded. The rows below are `~/.zoe/night-window/sweep-state.json`, merged over two invocations (stages 0-4, then 5-8; the 15:12 report holds stages 5-8), printed by `python3 scripts/night/speed_sweep.py ~/.zoe/night-window/sweep-state.json`. Columns: prefill and decode are llama-server's own `timings` in tok/s; "nvmap MiB" is NvMap's size for the 12B's process; "MemAvail low" is the lowest MemAvailable seen from the start of that config (for a config that did not load it is the box before the failure, not a use).

### The table (26 rows: 24 run, 2 skipped by the family rules)

| id | config | loaded | load s | 1.6k prefill | 1.6k decode | night prefill | night decode | nvmap MiB | MemAvail low MiB | result |
|---|---|---|---|---|---|---|---|---|---|---|
| C0 | parked qat ngl 30 ctx 8192 kv q8_0 b512/ub128 mlock uma | yes | 14.2 | 129.7 | 2.06 | 141.2 | 5.46 | 4643 | 3192 | ok |
| 1a | b11194 qat ngl 99 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | 12509 | cudaMalloc of 6638 MiB failed (out of memory) |
| 1b | b11194 qat ngl auto ctx 8192 kv q8_0 b512/ub128 mlock fit on uma | NO | - | - | - | - | - | - | 12530 | cudaMalloc of 6638 MiB failed (out of memory) |
| 1c | b11194 qat ngl 99 ctx 8192 kv q8_0 b512/ub128 mlock fit off no-uma | NO | - | - | - | - | - | - | 12424 | cudaMalloc of 6638 MiB failed (out of memory) |
| 1d | b11194 qat ngl 99 ctx 8192 kv q8_0 b512/ub128 mmap (no lock) fit off uma | NO | - | - | - | - | - | - | 12364 | cudaMalloc of 6638 MiB failed (out of memory) |
| 1e | b11194 qat ngl 30 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 12.2 | 143.6 | 6.23 | 149.5 | 5.70 | 4641 | 3765 | ok |
| 1f | b11194 qat ngl 30 ctx 8192 kv q8_0 b512/ub128 mlock fit off no-uma | yes | 12.2 | 148.2 | 6.14 | 153.4 | 5.67 | 4641 | 3871 | ok |
| 2a | b11194 q4km ngl 30 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 14.2 | 134.6 | 5.69 | 137.0 | 5.28 | 4882 | 3417 | ok |
| 2b | b11194 q4km ngl 28 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | - | not run: the config before it loaded |
| 3a | b11194 q3km ngl 30 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 10.2 | 135.9 | 4.66 | 139.4 | 4.48 | 4122 | 4509 | ok |
| 3b | b11194 q3km ngl 34 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 10.2 | 147.7 | 4.80 | 152.7 | 4.86 | 4565 | 4631 | ok |
| 3c | b11194 q3km ngl 38 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 10.2 | 161.7 | 5.20 | 166.8 | 5.15 | 5006 | 4668 | ok |
| 3d | b11194 iq4xs ngl 32 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 10.3 | 157.3 | 6.82 | 164.1 | 6.35 | 4702 | 4071 | ok |
| 4-32 | b11194 qat ngl 32 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 14.2 | 151.8 | 6.32 | 155.9 | 5.99 | 4906 | 3821 | ok |
| 4-34 | b11194 qat ngl 34 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 12.2 | 159.6 | 6.40 | 164.5 | 6.13 | 5157 | 3947 | ok |
| 4-38 | b11194 qat ngl 38 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | yes | 14.3 | 175.4 | 6.84 | 182.4 | 6.89 | 5671 | 3978 | ok |
| 4-42 | b11194 qat ngl 42 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | 10513 | cudaMalloc of 181 MiB failed (out of memory) |
| 4-48 | b11194 qat ngl 48 ctx 8192 kv q8_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | - | not run: an earlier config of the ngl family ended it |
| 5a | b11194 qat ngl 38 ctx 8192 kv q4_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | 10349 | cudaMalloc of 57 MiB failed (out of memory) |
| 5b | b11194 qat ngl 40 ctx 8192 kv q4_0 b512/ub128 mlock fit off uma | NO | - | - | - | - | - | - | 10404 | cudaMalloc of 57 MiB failed (out of memory) |
| 6a | b11194 qat ngl 38 ctx 8192 kv q8_0 b2048/ub512 mlock fit off uma | yes | 14.3 | 220.2 | 4.57 | 236.9 | 6.65 | 5763 | 3635 | ok |
| 6b | b11194 qat ngl 38 ctx 8192 kv q8_0 b512/ub256 mlock fit off uma | yes | 14.3 | 206.1 | 6.86 | 216.2 | 6.03 | 5715 | 3753 | ok |
| 6c | b11194 qat ngl 38 ctx 8192 kv q8_0 b256/ub64 mlock fit off uma | yes | 14.5 | 113.9 | 6.54 | 122.3 | 5.71 | 5668 | 3821 | ok |
| 7a | b11194 qat ngl 38 ctx 8192 kv q8_0 b512/ub128 mlock fit off -t 6 uma | NO | - | - | - | - | - | - | 10453 | cudaMalloc of 159 MiB failed (out of memory) |
| 7b | b11194 qat ngl 38 ctx 8192 kv q8_0 b512/ub128 mlock fit off -t 4 uma | yes | 14.7 | 157.1 | 3.28 | 177.8 | 5.59 | 5671 | 3707 | ok |
| 7c | b11194 qat ngl 38 ctx 8192 kv q8_0 b512/ub128 mlock fit off no-kv-offload uma | yes | 14.3 | 161.9 | 5.35 | 168.5 | 4.55 | 5458 | 3747 | ok |

Stage 8 (a 12B draft / MTP head) had nothing to test: no draft GGUF exists under `~/models/gemma4-12b*`.

### The winner (the window's default, except `-ngl`: see 'Why -ngl 34')

**4-38: llama.cpp build b11194, QAT q4_0 GGUF, `-ngl 38`, ctx 8192, KV q8_0, `-b 512 -ub 128`, mlock (`--load-mode mmap+mlock` on this build), `--fit off`, unified memory on.** Night-shape decode **6.89 tok/s**, prefill **182.4 tok/s** (1.6k probe: 6.84 / 175.4); loaded in 14.3 s, MemAvailable 4,469 MiB after the load (the floor is 1,200), served ctx 8192. The parked unit's own flags (control C0: b9733, `-ngl 30`) measured **5.46 / 141.2** in the same run, so the default is +26 % decode and +29 % prefill. These values are `NightCfg`'s defaults and the `--trial` defaults, and `llm_spec` writes every one of them into the generated command explicitly (`--n-gpu-layers`, `--batch-size`, `--ubatch-size`, `--fit off`, the b11194 binary with its renamed flags, `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` on a Jetson) on top of the parked unit's ExecStart (`llama-server-12b-deepbrain.service.disabled`, read by preflight and never edited), so a change to that file cannot change what the window runs. Each is overridable: `--ngl` / `NIGHT_NGL`, `--ctx` / `NIGHT_CTX`, `--kv` / `NIGHT_KV`, `--batch-size` / `NIGHT_BATCH`, `--ubatch-size` / `NIGHT_UBATCH`, `--binary` / `NIGHT_LLAMA_BINARY` (`parked` = the parked unit's b9733), `--fit-default` / `NIGHT_FIT_OFF=0`, `--mlock` / `NIGHT_MLOCK=1` (mlock is OFF by default since 2026-10-11: see 'The 12B runs WITHOUT mlock by default'), `--no-unified` / `NIGHT_NO_UNIFIED=1`. Because ctx and KV are now pins of the lever choice (8192, q8_0), the window no longer "chooses the biggest set that fits" (section 4's order applies only when both are unpinned, which needs explicit overrides); the night jobs' prompts are 3-8k tokens.

### The 12B runs WITHOUT mlock by default (2026-10-11)

**The nightly 12B window now starts the model with no `--mlock` / `--load-mode mmap+mlock`; `--mlock` (or `NIGHT_MLOCK=1`) opts back in, `--no-mlock` still wins over it.** Evidence from one morning's K9f/night-mind-cells windows, same box, same levers otherwise (b11194, QAT q4_0, `-ngl 34`, ctx 8192, KV q8_0, `--fit off`, unified memory): with mlock the load died on `cudaMalloc` / `NvMapMemAllocInternalTagged error 12` on **3 of 5 attempts, including two made straight after a `drop_caches` + `compact_memory`** (RAM when it failed: MemFree ~3.8-4.0 GB, only ~2.1-2.4 GB left in free blocks of 2 MB and up, although NvMap reported a 12 GB largest block before the load; the mlocked file plus the CUDA copy needs about 2x the file at once). The one mlock window that loaded (07:27) did so right after a fresh drop. Without mlock the first attempt loaded, and the speed probe measured **6.96 tok/s decode, 201 tok/s prefill** (the mlock windows: 5.97 / 158.9). The cost is that the file is paged rather than pinned, which showed no slowdown on the probe. A night that does not start measures nothing, so the default is the setting that loads.

### Why `-ngl 34` is the default (2026-10-09 evening) and 38 is only selectable

The sweep chose 38 on speed alone (night-shape decode 6.89 tok/s against 6.13 at `-ngl 34`, row 4-34). The same evening, with the 38 default, two real trials did not start:

| run | `-ngl` | what the window measured before the start | result |
|---|---|---|---|
| 20261009-182205 | 38 | MemFree 12,991 MiB, but only 6,006 MiB in free blocks of 2 MB and up after six compactions (the smallest 12B wants 7,390 of each) | `cudaMalloc` of 159 MiB failed; RAM when it failed: 2,312 MiB in free 2 MB+ blocks |
| 20261009-182549 | 38 | MemFree 12,961 MiB, 7,068 MiB in 2 MB+ blocks at the last reading before the start (after two compactions; the smallest 12B wants 7,390) | `load_model: failed to load model`; MemFree 5,574 MiB, 2,070 MiB in 2 MB+ blocks when it failed |
| 20261009-182701 | **34** | MemFree 13,071 MiB, one compaction (order 9+ free blocks 1,059 -> 2,124) | **loaded first time**, healthy in 15 s, MemAvailable 4,190 MiB after the load, prefill 158.7 / decode 6.24 tok/s |

Two out of two refusals at 38 and one clean load at 34 on the same box in the same ten minutes: the layers on the GPU set the size of the CUDA allocations that must be found in 2 MB+ blocks (sweep rows 4-42 and 5a/5b/7a died on the same small `cudaMalloc` family at more layers), and 38 sits on the edge of what a fragmented Tegra can serve. A night that does not start measures nothing and puts Zoe to sleep for the attempt. 34 costs **11 %** of decode (6.89 to 6.13 in the sweep; 6.24 measured in the real run) and about 10 % of prefill (182 to 164.5). The default is therefore the layer count that loads (`NightCfg.ngl`, `NIGHT_NGL`, `--ngl`); `--ngl 38` (or `NIGHT_NGL=38`) selects the faster setting when the box has just been rebooted or is known to be unfragmented. The load-failure guard (section 8) still counts a failed 38.

### The ceiling: full offload is impossible on JetPack 6.2.1

Four variants of full offload (`-ngl 99` / auto) all died on the same single allocation: **1a** (b11194, fit off), **1b** (fit on, no `-ngl`), **1c** (without unified memory), **1d** (mmap without the lock) each: `cudaMalloc of 6638 MiB failed (out of memory)` (the 12B's one weight buffer, 6,637.69 MiB in section 8), with 12.4-12.5 GB of MemAvailable on the box. Newer build, load mode, fit and unified memory do not lift it. The most layers that load is between 38 and 42: `-ngl 42` died on a 181 MiB cudaMalloc (row 4-42), so 4-48 was not tried. The speed therefore tops out where the CPU-side layers dominate; **the lever is JetPack 7.2** (not tested here: nothing in this sweep touches the JetPack).

### What was rejected, with the numbers

- **Full offload** (1a-1d): does not load, above.
- **KV q4_0** (5a at `-ngl 38`, 5b at `-ngl 40`): both die on `cudaMalloc of 57 MiB`; q4_0 KV is not a way to buy layers here. q8_0 stays.
- **More layers, `-ngl 42`**: does not load (181 MiB cudaMalloc). Up the ladder: ngl 30 5.70 (1e, b11194), 32 5.99, 34 6.13, 38 **6.89** night-shape decode.
- **Bigger batches** (`-b 2048 -ub 512`, 6a): night prefill 236.9 tok/s but night decode 6.65 (1.6k decode 4.57); the night jobs are decode-bound, so the default stays at 512 / 128. `-ub 256` (6b): 216.2 / 6.03. `-b 256 -ub 64` (6c): 122.3 / 5.71. If a future job is prefill-dominated, `--batch-size 2048 --ubatch-size 512` is the documented lever.
- **Threads and KV placement**: `-t 6` (7a) does not load (159 MiB cudaMalloc); `-t 4` (7b) 5.59 night decode (1.6k decode 3.28); `--no-kv-offload` (7c) 4.55.
- **Q4_K_M file** (2a, `-ngl 30`): 5.28 night decode against 5.70 for the QAT file at the same layers (1e); 2b was skipped because 2a loaded.
- **IQ4_XS** (3d, `-ngl 32`, re-quantised offline from the QAT file): night decode 6.35, prefill 164.1, below the winner (6.89 / 182.4), and **not default-eligible** (owner quality call: never requantise below the QAT). **Q3_K_M** (3a/3b/3c at ngl 30/34/38): 4.48 / 4.86 / 5.15 night decode, same exclusion. Both were speed probes only.
- **Unified memory**: not a speed lever at ngl 30 (1e uma 5.70 vs 1f no-uma 5.67); it stays on because it is what made the 12B loadable on 2026-10-09 (section 8).
- **A newer build alone** (C0 5.46 -> 1e 5.70 at the same `-ngl 30`) is worth about +4 %; the rest of the gain is the layers (38 instead of 30).

Nothing here changes the K1-K5 situation (section 8): the speed is known, a 12B reflection pass at it has still to be scored by a `--trial`.

## 12. `--cells-only` and the night-mind cells' budget (2026-10-09)

**What it is.** `--trial` runs three measurements in order: the ZMA-arm reflection pass with its K cells (about 18 minutes on the 12B; a memory arm the bake-off rejected), then the night mind's own cells (`zoe-night-mind.py --cells`, K1-K12 on lab stores: the measurement that matters for the night), then optionally the 4B at 32k. `--cells-only` is a trial that loads the 12B, takes the one speed probe, runs ONLY the night mind's cells, and restores: no ZMA-arm pass, no embeddings shim, no 4B phase. The dry-run table and the report show the mode (`MODE cells-only`; report title `(trial, cells-only)`, file `<date>-cells[-HHMM].md/.json`, JSON key `trial_mode`).

```bash
scripts/night/night_window.sh --dry-run --cells-only     # reads the box, prints the mode, the command, the cells budget at the last measured speed; changes nothing
scripts/night/night_window.sh --cells-only               # the run (any hour; stops Zoe's voice, zoe-data and the 4B for about 25 minutes, then restores)
scripts/night/night_window.sh --cells-only --ngl 38      # the sweep's faster -ngl, if the box was just rebooted
```

**Why the watchdog was wrong.** The first full trial of the evening (run 20261009-182701) loaded the 12B at `-ngl 34` (prefill 158.7, decode 6.24 tok/s), spent 1,055 s on the ZMA pass, then ran the night-mind CLI under a FIXED 420 s watchdog. One member's pass is three model calls, about 150-200 s on the 12B, so the CLI was killed (rc 124, `no cells object in the output`) after two passes and the report showed only that error row. PR #1946 had scaled the CLI's per-call timeouts from the measured rates; the window's own kill was left a constant. The class: every budget in the window derives from the measured rate and the time the cap leaves.

**The formula** (`scripts/perf/zmb/cells_budget.py`, used by the window AND the CLI; same family as `night_mind.timeout_for`):

- a call costs `prompt_tokens / prefill_tok_s + output_tokens / decode_tok_s`; EXPECTED output is `0.6 x max_tokens` (measured: a 3-call pass took 150-200 s at 6.24 tok/s), WORST case is `night_mind.timeout_for` itself (output at the cap, +20 s);
- which calls a cell makes is measured on the lab household: MOMENTS calls (prompt about 700 tokens, cap 640) and THREADS calls (about 600, cap 450); K1, K7, K8: 2+1; K9, K9f, K10, K11: 1+1; K12: 1+0; K2-K6 read K1's pass and make none;
- **expected** = sum over the cells; **needed** = 45 s startup + 1.25 x expected; **worst** = sum of the worst cases;
- **room** = `cap_min - reserve_min - elapsed` (minus 300 s in a full `--trial` for the 4B phase that still follows the 12B's cells);
- **selected** = the longest prefix of K1..K12 whose *needed* fits `room - 60 s`; **CLI budget** (`--cell-budget`) = `min(room - 60, 45 + worst)`; **watchdog** = `min(room, CLI budget + 60)`. Nothing fits -> no CLI run, an error row that says why.

**At the 12B's last measured speed (6.24 decode / 158.7 prefill):** one MOMENTS call 65.9 s, one THREADS call 47.1 s, K1/K7/K8 178.9 s each, K9/K9f/K10/K11 113.0 s each, K12 65.9 s: **1,055 s expected for the 13 cell runs**, 1,364 s needed with the slack and startup, 2,068 s worst case. A 40-minute cap with the 12-minute restore reserve leaves about 1,640 s after a ~40 s load: everything fits, CLI budget 1,580 s, watchdog 1,640 s. At a slower speed the plan drops the tail (K8..K12 first) and says so in the log, the report and `cells_plan` of the JSON; give it `--cap-min 55` for the full set. A full `--trial` after an 18-minute ZMA pass has under 100 s left, which is why the cells-only mode exists.

**What the CLI does with the budget.** Before each cell it asks `fits_next(elapsed, budget, cell)`; a cell that would overrun is not started (it and the rest are `SKIP`, reason `cell_budget`, listed in `cells.skipped_budget`) and the one JSON line is still printed. Each finished cell logs `NIGHT_CELL id=K1 verdict=PASS wall_s=..` on stderr, so even a run the watchdog kills leaves its verdicts: the window recovers them from the log (`partial`, with the reason). The report's "Night-mind cells" table lists every verdict, the reason of every ERROR/SKIP, PASS/FAIL/SKIP/ERROR counts, the model calls and tokens, and the budget line; the JSON carries the same under `trial.12B.night_mind_cells`.

**Still fixed (not cells):** the 4B@32k phase's own ZMA pass keeps its 420 s timeout and a full `--trial`'s ZMA pass keeps `trial_timeout_12b()`; neither was part of this change.

## 13. The decode variance of 2026-10-09 (6.24 vs 3.9 tok/s): one 16-token sample, not a slower machine

**Question.** At identical levers (`-ngl 34`, ctx 8192, KV q8_0, b512/ub128, UMA, mlock) the window's speed probe read **6.24 tok/s at 18:27** (run 20261009-182701) and **3.9 tok/s at 19:38** (run 20261009-193743). Earlier probes read 3.62 (the night-mind docs) and 2.06 (sweep row C0's 1.6k decode column).

**Answer: there was no variance in the machine.** The probe prompt ends "In one sentence: ...", so the model answers in **16 tokens**, and a rate over 16 tokens is one stall wide. The server's own journal (`journalctl --user`, the `llama-server[pid]` lines of each transient `zoe-night-12b` unit) has every request of both loads:

| run | the probe: tokens, decode time, rate | prefill (the 1.6k prompt) | every later call of 64+ tokens on the SAME server |
|---|---|---|---|
| 18:27 (`...182701`) | 16 tokens, 2,402 ms, **6.24** | 158.7 tok/s | 54 calls, median **6.89**, token-weighted **6.63** (min 5.99, max 7.05) |
| 19:38 (`...193743`) | 16 tokens, 3,845 ms, **3.90** | 156.5 tok/s | 18 calls, median **6.56**, token-weighted **6.56** (min 6.40, max 7.02) |

The 19:38 server decoded 6.71 tok/s over its next request's first 100 tokens, 14 s after the "3.9" probe. The two loads differ by **1 % in sustained decode** and **1.4 % in prefill**; the probe differs by 37 %. About 1.4 s extra landed in the first 16 tokens of a fresh load (the first generation builds the decode graphs and first-touches the CPU-side layers' pages in unified memory; the exact stall is not isolated and does not need to be). The sweep shows the same disease: its 1.6k probe (96 tokens) read 30-60 % under the 320-token "night shape" figure in 3 of 16 loaded configs (C0 2.06 against 5.46, 6a 4.57 against 6.65, 7b 3.28 against 5.59), which is why the sweep's winner was chosen on the night-shape column and stands.

**What was ruled out, and with what.**

| Suspect | Evidence | Verdict |
|---|---|---|
| Thermal throttling | prefill is GPU-bound and was equal to 1.4 %; sustained decode equal to 1 % in the SAME load. Read-only queries now: `nvpmodel -q` MAXN_SUPER, `jetson_clocks --show` GPU 1173 MHz and CPUs 1984 MHz with min == max (pinned), tj 46-49 C idle, lowest throttle trip 95 C. **No thermal log exists for 18:27 or 19:38** (tegrastats was not recording): the case against throttling is the equal prefill and sustained decode, not a reading | no |
| CPU governor / power mode | MAXN_SUPER, `schedutil` with min == max (jetson_clocks): cannot vary | no |
| Layer placement / fragmentation | same generated command (`--n-gpu-layers 34`); order-9+ free blocks after compaction 2,124 (18:27) against 2,123-2,133 (19:37); both loaded first time | no |
| UMA page migration | would slow EVERY token of that load; the later calls were normal. It can explain the one-off first-generation stall, which is a one-time cost | at most the 1.4 s |
| A concurrent load (pytest, an agent) | the jobs' rates were equal; a load in the first 4 seconds cannot be excluded (nothing recorded the CPU) | possible for the first 16 tokens only; now logged |

**Why it matters (it already cost something).** Every budget the window derives is `f(decode tok/s)`: the digest's timeout scale (`ceil(1.5 x 11.4 / tps)`: 5 at 3.9, 3 at 6.6), the night mind's `--decode-tok-s`, the cells budget. At the false 3.9 the cells plan said `DROPPED (cannot fit): K10,K11,K12`; at the true 6.56 the same plan fits all 13 (`cells_budget.plan(6.56, 156.5, 1644)`). The 19:56 report's plan line and its "decode 3.9" were wrong by this.

**The cheapest fix, built (this PR).** Not a refusal (a measurement should not stop a night): make the probe stop lying and make a genuinely slow night name its cause.

1. `probe_speed`: a first sample under 48 generated tokens is followed by a **steady probe** (a short prompt, 96 tokens). `decode_tps` becomes the steady figure; `decode_tps_first` keeps the first. If the steady probe also fails the first figure is kept and the report says LOWER BOUND. Prefill still comes from the 1.6k request.
2. `check_box`: before the 12B starts (with Zoe's services stopped, CPU busy % over one second) and again at the probe, the log and the report carry `box clocks (phase): tj .. C; GPU cur/max MHz; CPU0 cur/max MHz governor; power mode; load; CPU busy %`, from read-only sysfs files and `nvpmodel -q` (no sudo).
3. **WARNINGS, never a refusal**, in the log, the report's notes and `rec["clocks"]`: the SoC within 10 C of the lowest throttle trip (85 C); a power mode that is not MAXN; a GPU / CPU max clock below 95 % of the hardware maximum; a pinned clock running under 90 %; CPUs 30 % or more busy before the load (something else is on the box); 1-minute load 4 or more on 8 cores. `night_window.sh --dry-run` prints the box line too.

Tests: `test_a_short_first_probe_is_followed_by_a_steady_one_and_the_steady_figure_is_used`, `..._a_long_first_probe_needs_no_second_request`, `test_box_clock_warnings_*`, `test_a_hot_throttled_busy_box_warns_but_the_night_still_runs`. To confirm the explanation on the next real load: the run log's `speed 12B:` lines now show both figures, and `~/.zoe/night-reports/<date>.md` lists the box at pre-load and at the probe.

## 14. What the first real night will do

**The command** (`scripts/night/systemd/zoe-night-window.service`, a test parses it and checks it against the code's defaults):

```
TIMER_SLOT OnCalendar=*-*-* 02:00:00 RandomizedDelaySec=120 END_BY 03:55
ExecStart=%h/assistant/scripts/night/night_window.sh --pre-jobs omi_repass --post-jobs router_train --jobs digest,extract_prepass,dreaming,night_mind,struggle_proposals,self_review,omi_cleanread,omi_day_review --ngl 34 --ctx 8192 --kv q8_0 --end-by 03:55
ExecStopPost=%h/assistant/scripts/night/night_window.sh --restore-only          # every way out
ExecStopPost=-... night_window.sh --summary | systemd-cat -t zoe-night-window    # ONE journal line
MemorySwapMax=0   TimeoutStartSec=7800
```

**The slot (moved 30 minutes earlier on 2026-12-01 for the router-train stage).** The unit starts at 02:00; its pre-sleep phase (backup ~10 min, memory export ~5 min, which keeps the export's "copy BEFORE the digest mutates the store" guarantee) puts Zoe to sleep at about 02:20, until at most 03:55: a 95-minute hard cap (65 before), 12 minutes of it reserved for the restore, so the jobs and the router stage have about 83 minutes. (It was 02:30 / ~02:50 / 65 min / `TimeoutStartSec=6000`; the 12B jobs measured 2.6-12.7 min a night, so the old 52 usable minutes left ~30 after them, under the ~49 the router stage needs.) The owner's record is "asleep about 02:00-04:10"; the end is 03:55 because zoe-data must be back before the Sunday 04:00 consolidation loop (a zoe-data that restarts at 04:05 on a Sunday waits a week for it) and the 04:10 voice-gate blackout (`--end-by` past 04:10 is refused). `Persistent=false`: a missed 02:50 never fires at the next boot in daylight, and the script refuses outside 01:30-03:40 without `--anytime`. The end-by is an ABSOLUTE deadline fixed at the start of the preflight: the cap's clock restarts when the window is cleared to stop the stack, but it is always bounded by that original deadline, and a wait that leaves less than a window's minimum before it is a refusal with nothing stopped (never a fresh cap against the next day's end-by).

**The dry run of that exact command** (`night_window.sh --dry-run --anytime --jobs digest,dreaming,night_mind --ngl 34 --ctx 8192 --kv q8_0 --end-by 03:55`, 2026-10-09 20:54, on a BUSY evening box with 1.3 GB MemAvailable; `--anytime` only because it is daytime; process names and the long table trimmed; changes nothing):

```
DRY-RUN night window (night): cap 65 min, end by 03:55, jobs digest,dreaming,night_mind, zoe-data stopped
preflight ok: lock free (dry-run: not taken), MemAvailable 1309 MB, cap 65 min, will stop zoe-data.service, functiongemma-router.service, kokoro-tts.service, llama-server.service
  held by the units a window stops (cgroup memory.current): zoe-data 1734, functiongemma-router 543, kokoro-tts 2537, llama-server 6286
  stop set: stop all (default) -> zoe-data, functiongemma-router, kokoro-tts, llama-server; predicted MemAvailable 10177
    qat ctx 8192 KV q8_0   model 6653  KV 260  compute 600  floor 1200  NEED 8712  +jobs 9412  avail 10177  margin +765  CHOSEN
  (keep zoe-data: predicted 8790, margin -664 .. -1255: NO / load only;  keep zoe-data + router: predicted 8356: NO)
FITS TODAY (predicted, default stop set): qat ctx 8192 KV q8_0, margin +765 MiB with the jobs beside it
the 12B command: .../llama.cpp-b11194/build-jetson/bin/llama-server --model .../gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf --host 127.0.0.1 --port 11500
  --ctx-size 8192 --n-gpu-layers 34 --parallel 1 --batch-size 512 --ubatch-size 128 --cont-batching --cache-type-k q8_0 --cache-type-v q8_0 --flash-attn on
  --temp 0.7 --top-k 64 --top-p 0.95 --jinja --reasoning off --load-mode mmap+mlock --metrics --cache-ram 512 --fit off     [GGML_CUDA_ENABLE_UNIFIED_MEMORY=1]
  transient unit properties: LimitMEMLOCK=infinity, MemorySwapMax=0
the box right now: tj 47.2 C (cpu-thermal); GPU 1173/1173 MHz; CPU0 1984/1984 MHz schedutil; power mode MAXN_SUPER; load 5.91
PLAN: cap 65 min, must end by 03:55; sleep zoe-data > router > kokoro > llama-server; wake llama-server > kokoro > router > zoe-data (each polled on its OWN /health, one retry, then ALARM + exit 4)
  job digest:     scripts/night/jobs/night_digest.py                                   [timeout 1500s; 4B fallback yes]
  job dreaming:   scripts/maintenance/zoe-nightly-dreaming.py --skip-compaction        [timeout 1200s; 4B fallback yes]
  job night_mind: scripts/maintenance/zoe-night-mind.py --model-url http://127.0.0.1:11500/v1 --ctx-tokens 8192 --all-members [+ --decode-tok-s/--prefill-tok-s measured]  [timeout 1500s; 4B fallback no]
  every job gets GEMMA_SERVER_URL=http://127.0.0.1:11500/v1, ZOE_DIGEST_LLM_TIMEOUT_SCALE=<from the measured decode speed>, MALLOC_ARENA_MAX=2
DRY-RUN: nothing was changed.
```

At 02:50 the box is quieter than at 20:54 (the real run MEASURES MemAvailable after the stops, not this prediction): the last measured stop cycle gave **12,603 MiB available** after the stops, **4,000-4,190 MiB after the 12B loaded**, a low of 3,287 MiB during 18 model calls, against the 1,200 MiB floor.

### The jobs, in order, on whose data

| # | Job | Whose data | What it writes | Gate |
|---|---|---|---|---|
| 1 | **digest** (`jobs/night_digest.py`: the body of zoe-data's 03:00 loop, then the evolution NOTICE and MEASURE phases; prints counts only) | every chat-turn owner with a **user turn in the last 30 h** (`ZOE_MEMORY_DIGEST_LOOKBACK_HOURS`, default 30, floor 27); the per-turn `metadata.user_id` wins (a kiosk session is guest-owned, each turn names the speaker), guest sentinels resolve to nobody; off-the-record turns and forgotten entities are skipped. **Household members, and also any synthetic id with chat rows in that window**: `run_digest_for_all_active_users` does not call `drop_synthetic_users` (dreaming, consolidation, the music digest and the night-mind CLI do), exactly as the live 03:00 loop behaves today | facts into the memory store (MemPalace drawers + `memory_items`) after the observation gate and the dedup below; the emotional moments (affect ON for the household, never guests); the exact-words index catch-up; reject-ledger lines; evolution rows. The loop's in-process gauges are NOT shared (section 2) | none new: the same code the 4B runs at 03:00 today, on the 12B. The inline night-mind hook (`result["night_mind"]`) fires only if `night_mind.mode() != off` in the job's environment (the unit's `EnvironmentFile`; off live) |
| 1b | **extract_prepass** (`zoe-night-extract.py`, BEST-EFFORT, <= 7 min, `--budget-s`; a no-op while `ZOE_NIGHT_EXTRACT` is off, the default; CPU only, the 12B is idle meanwhile) | every real member's own-words turns of the last 24 h (guests and synthetic ids dropped; forgotten turns skipped by the strict ledger) | a private `~/.zoe/night-extract/<night>.night-extract.jsonl` of PROPOSED facts + a comparison with the digest's rows; NOTHING in memory. Own capped scope (1600M, no swap). Detail: [night-extract.md](night-extract.md) |
| 2 | **dreaming** (`zoe-nightly-dreaming.py --skip-compaction`; the installer disables `zoe-dreaming.timer`) | every chat-turn owner ever, **minus synthetic ids** (`drop_synthetic_users`) | a memory-quality snapshot line in `~/training/data/memory-quality-log.jsonl`; per user: REM reinforce (access counts, `related_ids`, concept tags on existing drawers), open loops extracted from the last 48 h of turns into `open_loops` (deduped against the unresolved ones), flag-dark passes (selector, implicit supersede, person-link resolver) only if their flags are on; the music-taste digest's preference facts. **On a Monday morning (UTC Sunday: `utcnow().weekday() == 6`) it also runs the weekly deep sleep, synthesis, portrait and agent-sync phases**, so that night is the heavy one | the flags it already has |
| 3 | **night_mind** (`zoe-night-mind.py --all-members`) | every chat-turn owner, **synthetic ids dropped**; each member's own rolling 30 h of own-words turns | per member, ONE transaction at the end of that member: `night_observations` (a pointer + an exact quote of one of that member's turns, enums, a validity interval), `night_threads`, one counts-only `night_runs` row. A quiet day (< 3 turns or < 20 words after routine commands) is 0 calls; a member's night is at most 7 calls | see below |
| 3b | **struggle_proposals** (`zoe-struggle-proposals.py`, BEST-EFFORT, <= 8 min; a no-op while `ZOE_STRUGGLE_PROPOSALS` is off; default `shadow`) | the last 7 days of `struggle_events` (every member + guests; synthetic ids dropped), read as COUNTS and text-free shapes only | `struggle_proposals` + `struggle_proposal_events` (recurring problems with a candidate fix class and the evidence event ids; nothing is applied; the 12B rewords the counts as ONE sentence per proposal, validated against the facts, the template stands otherwise). Recomputed from scratch each night, so a skipped night loses nothing | contract: `docs/architecture/struggle-detector.md` -> Phase 2 |
| 3c | **self_review** (`zoe-self-review.py`, BEST-EFFORT, <= 10 min, `--budget-s`; a no-op while `ZOE_SELF_REVIEW` is off, the default) | the household's real turns since the last run (<= 36 h; harness / probe / ci / demo, off-the-record, distress and forgotten turns excluded) | `~/.zoe/self-review/<night>.md` + `.self-review.jsonl` (PRIVATE, 0600) and the counts-only `.self-review-summary.json`; mode `on` also wordless `struggle_events` rows and self-improver candidate cells. Owner-only quotes, kid-safe rubric ([self-review.md](self-review.md)) | `ZOE_SELF_REVIEW`; never the 4B (no fallback, the CLI refuses port 11434) |
| 3d | **omi_cleanread** (`zoe-omi-cleanread.py`, BEST-EFFORT, <= 10 min, `--budget-s`; a no-op while `ZOE_OMI_CLEAN_READ` is off, the default) | pendant turns not yet cleaned (done recordings, oldest first) | `omi_segments.clean_text` / `clean_how`: a DISPLAY twin beside the verbatim, one T=0 request per turn of 6+ words behind a code guard; counts only on its NIGHT_JOB line, which ends `ALERT=` above a 20% guard-violation rate (the morning report prints it at the top) | docs/knowledge/omi-night-repass.md "Clean read" |
| 4 | **omi_day_review** (`zoe-omi-day-review.py --all-members`, BEST-EFFORT; a no-op while `ZOE_OMI_DAY_REVIEW` is off) | every member with pendant recordings not yet analysed, synthetic ids dropped; past household days only | `omi_day_candidates` (PROPOSALS only, nothing is written anywhere else until the owner approves), `omi_day_reviews` (counts), `omi_recordings.day_review_id`. At most 16 calls per member-day (ceiling; skips are logged) | runs LAST with whatever time is left, handed it as `--budget-s`: a day that would not finish is not started (`no_time`); "no time" / "timeout" does NOT fail the night (exit 5 is not raised for it): the next night retries the day (the 4B daytime lane is an owner opt-in since 2026-10-18) |

**What night_mind does when `ZOE_NIGHT_MIND` is off, shadow or enforce.** The flag lives in zoe-data's environment; **the standalone CLI does not read it for its own mode**: `zoe-night-mind.py` calls the pass with `force_mode` = `enforce` unless `--dry-run` / `--mode shadow` is given, and the window passes neither. So:

- **Flag off (live today):** the window's night_mind job still **runs and writes** real rows for the household (mode `enforce` is forced by the CLI). Nothing is *served*: every reader (the "What I've noticed" packet block, the morning brief item, the mood check-in) is gated on `night_mind.enabled()` = the flag being `enforce` in zoe-data, and `snapshot` serves only `state = current` observations. The digest's inline hook does nothing (`mode() == off`). So with the flag off the first nights are a **silent accumulation**: tables fill, the morning looks exactly as it does today.
- **Flag shadow:** zoe-data still serves nothing; the digest job's inline hook runs the pass in shadow (calls and checks, counts only, no writes) **in addition to** the standalone job, which writes. Use it only to read the `NIGHT_MIND ...` log lines.
- **Flag enforce:** the rows from earlier nights become visible to the readers (the voice-path packet block included: the replay gate in `night-mind.md` 'Operator steps' applies before this flip), and the digest job's inline hook also reflects each member at the digest's own context. Both passes use deterministic ids (`_oid(user, turn, quote)`), so the second pass upserts the same observations instead of duplicating them, but the THREADS call runs twice, which is the double-reflection question already in section 5: decide which one a window night keeps before flipping the flag past `off`.
- **A limit found while writing this (not fixed here):** the CLI process has `ZOE_NIGHT_MIND` unset, so `memory_digest._turn_limit()` gives the loader the legacy **200 turns** (`ORDER BY created_at ASC LIMIT 200`: the OLDEST 200 of the 30 h) instead of the 600 the chunked pass is designed for. A very full day loses its newest turns, which is the class of loss K7 and K9 were built to catch. One line in the CLI (`os.environ.setdefault("ZOE_NIGHT_MIND", mode)` before the first import) fixes it; recorded in `open-problems.md`.

**Does the window's digest re-digest the same day? Yes in the data, no in the effect; and on a normal night it is the only one.**

- The digest has **no watermark**. Every run reads the rolling last 30 h (a 24 h cadence on a 30 h window: 6 h of every night's input is read twice even without the window). The dedup is **per fact, at write time**: `dedup_verdict(fact, existing_text)` (`memory_overlap`, token level) compares each extracted fact with the user's 100 newest stored facts; a "duplicate" is skipped and counted (`skipped_duplicates`; `NIGHT_JOB digest` prints it), a fact that holds a new name, number or date is kept, one that extends a stored fact supersedes it at reconcile. Open loops dedupe against the unresolved ones (`SELECT loop_text ... resolved IS NOT TRUE`). Night-mind observations upsert on `(user, turn, quote)`.
- **One digest per night:** zoe-data's `_memory_digest_loop` sleeps until 03:00. The window stops zoe-data at ~02:51, so the loop is not alive at 03:00; after the restart it sleeps to the NEXT 03:00. The window's digest is the night's only one; `digest_loop_missed()` is what lets the 4B fallback run it after the restore (only when zoe-data was down across 03:00 and the 12B did not finish).
- **Two digests in one night happen only if** the window ends before 03:00 (every job done within ~8 minutes of 02:51: a night with almost no chat) so zoe-data is back before its loop fires, or the window refuses before stopping anything (then the loop is the only digest, on the 4B, as today). The second pass is safe by the dedup above and costs only repeated model calls.
- `GET /api/system/memory-loops/status` shows the digest `stale` until the next 03:00 after a window night. That is expected (the gauges are in-process); the night report is the truth.

### What the morning shows

| Reader | What it shows after the first night |
|---|---|
| `~/.zoe/night-reports/2026-10-10.md` (+ `.json`) | outcome line and exit code, levers, MemAvailable before / after the load, the speed probe (steady figure, first figure, box clocks), the jobs table (wall, tokens, status per job), the wake table (each unit's healthy-after and seconds down), notes (any warning, any fallback), the last 30 timeline events |
| `journalctl --user -t zoe-night-window -n 5` | ONE line per night: `NIGHT_WINDOW_SUMMARY run=.. outcome=.. exit=.. min=elapsed/cap levers=.. decode_tps=.. ran=N idle=N off=N skipped=N failed=N jobs=digest:ok@12B,omi_cleanread:off@12B,... restore=..` (priority err when the unit failed; a job whose flag is off reads `off`, one with nothing to do `idle`); a retry slot that skipped because the night already ran prints `NIGHT_WINDOW_RETRY_SKIPPED reason=already-ran` instead |
| `~/.zoe-logs/night-window.log` | the run log, with the same summary line at the end |
| Zoe herself | digest facts and open loops arrive through the readers that exist today (recall, the brief, `ZOE_BRIEF_ON_FIRST_TURN`); **night-mind rows are not visible while the flag is off** |
| `~/.zoe/night-reports/ALARM` | exists only if a unit did not come back healthy (it names the units and the exact commands) or the 12B never loaded that night (`*** NIGHT LOST ***`, with the reason) or the night decoded under half the trailing median (`*** DECODE SLOW ***`; a file and a log line, never spoken) |
| the tables (counts only; an operator step) | `SELECT night_date, status, counts FROM night_runs ORDER BY created_at DESC LIMIT 10;` |

### Rollback

- **A night-mind night, by run id.** The pass stamps `night_observations.run_id` = the night date, opens threads with `opened_run` = the night date and writes one `night_runs` row per member-night. `scripts/maintenance/night_mind_retire_run.py --night-date 2026-10-10` counts them (a dry run, counts only); `--apply` marks them `retracted` (rows are kept for audit; readers serve `current` only, and a thread without a current observation is not served); `--user ID` limits it to one member. For the FIRST night nothing existed before, so this undoes it completely. Later nights can also rewrite earlier rows (a change moment turns older observations into `history`); retiring night N does not undo that (the script's docstring says so).
- **The digest's and dreaming's facts.** There is no per-run switch: they are ordinary memory rows with provenance. The undo is the 02:41 `zoe-memory-export` copy taken just before the window (`~/.zoe/memory-exports/`, 14 kept, plain JSON) plus the tombstone / forget paths for single facts; the Postgres dump from the 02:35 backup covers `open_loops` and `memory_items`.
- **The whole window.** `systemctl --user disable --now zoe-night-window.timer` (or `scripts/night/install_night_window.sh --uninstall`, which restores every replaced timer to its snapshot state, verified); `night_window.sh --restore-only` wakes anything a half-finished run left stopped.

### The RAM and time arithmetic, with today's numbers

| Line | Figure | Source |
|---|---|---|
| 12B weights (QAT q4_0 file) | 6,653 MiB | file size |
| KV at ctx 8192, q8_0 | 260 MiB | `(8192 x ctx + 189e6) x 1.0625` |
| compute buffer / floor / job processes | 600 / 1,200 / 700 MiB | window constants |
| **need** | **9,412 MiB** | sum |
| available after the stops (last measured stop cycle, 19:37) | 12,603 MiB | run log |
| margin | **+3,190 MiB** (the evening dry run, busy box, predicted: +765) | run log / dry run |
| after the 12B loaded / lowest during 18 calls | 4,000-4,190 / 3,287 MiB | runs 182701, 193743 |
| decode, sustained (section 13) | **6.5-6.9 tok/s** (steady), not the 3.9 / 6.24 first-sample figures | journal |
| prefill | 156-159 tok/s | probe |

The load is about 15 s. A member-night of the night mind is 3 calls: a MOMENTS call (about 700 prompt tokens, cap 640 out, expected 0.6 x cap) costs 700/157 + 384/6.6 = 4.5 + 58 = **about 63 s**, the THREADS call (about 600 in, cap 450) **about 45 s**; K1's measured 2 + 1 calls took 179 s. So **3-6 minutes per active member, 15-30 minutes for a household of five**, fewer when a member's day was quiet. The digest is an estimate, not a measurement (it has never run on the 12B): per member one fact extraction (cap 512 out: up to 78 s, usually about 30 s), contradiction checks on the surviving facts, the emotional pass: **2-4 minutes per member, 10-20 for five**. Dreaming: REM concept-tag calls (60 tokens, about 10 s each) and one open-loops call per member: **5-12 minutes**, more on a Monday morning. Total expected **30-60 minutes against about 52 available** (jobs may start at ~02:52 and must end by 03:43): **the first night may not finish all three**. The order is deliberate: digest first (the 4B fallback covers it after the restore if zoe-data was down across 03:00), dreaming second (the 4B fallback runs it in full, compaction included), night_mind last (12B only, no fallback: a night without time for it is exit 5 `no time`). Each job's timeout is capped by the time left, and every job's model-call timeouts scale from the steady decode figure. The first report is the measurement of all of the above.

## 15. Operator pack: install the timer, the first night, the morning

**Install (the OWNER's step; nothing here installs anything):**

```bash
cd /home/zoe/assistant                                # the checkout must be on main with this PR merged and zoe-data/units untouched
scripts/night/night_window.sh --dry-run --anytime     # 1. read-only: does it fit TODAY, what would it run (a "REFUSED ... starts between 01:30 and 03:40" line is the hour, not a fault)
scripts/night/install_night_window.sh --dry-run       # 2. prints every step
scripts/night/install_night_window.sh                 # 3. snapshots the replaced timers, copies the units, daemon-reload, DISABLES the replaced timers (zoe-dreaming among them), enables the window timers
scripts/night/install_night_window.sh --check         # 4. read-only status
systemctl --user list-timers | grep -E 'night|dreaming'    # 5. next elapse should be 02:50 tonight; zoe-dreaming.timer should be gone from the list
```

Undo: `scripts/night/install_night_window.sh --uninstall` (re-enables `zoe-dreaming.timer` only if the install disabled it).

**Before the first night (5 minutes):**

1. Passwordless sudo works for `zoe` (`sudo -n true`): the window compacts RAM with it; without it a fragmented box refuses.
2. The parked 12B unit `~/.config/systemd/user/llama-server-12b-deepbrain.service.disabled`, the QAT file `~/models/gemma4-12b-qat/gemma-4-12b-it-qat-q4_0.gguf` and `~/.zoe/venvs/zoe-data-py312` exist (the installer warns about each).
3. Migration `0040` is applied (`alembic current` in zoe-data shows `0042` or later): without the night tables the night_mind job writes nothing it cannot and reports a nested error; the digest and dreaming are unaffected.
4. `ZOE_NIGHT_MIND` in zoe-data: unset = the job still writes and nothing is served; `serve` = zoe-data serves what the job wrote and never runs a pass itself (owner decision 2026-10-18; the exact step is in `night-mind.md` "Serving the 12B's night"). Do not run a pytest / build / agent session on the box at 02:45-03:50 (an evening dry run saw 1.3 GB available because of exactly that; the window measures after the stops and refuses cleanly, but a quiet box is what makes `-ngl 34` load first time).
5. Known interactions, not blockers: **Sunday 03:38** `zoe-backup-verify.timer` runs inside that night's window (the window's busy list only checks at the start, and the verify needs RAM beside the 12B): the first one is 2026-10-11; the 1,200 MiB floor kills the running job and restores if RAM runs out, so the worst case is a lost job, never a stuck box. **Monday 02:50** is the weekly dreaming night (UTC Sunday: deep sleep, synthesis, portrait, agent sync): the heaviest, expect the dreaming timeout there. Installed tonight, the first window is Saturday 2026-10-10 02:50.

**First-night checklist (while you sleep; look at it at breakfast):**

| Check | Where | Good |
|---|---|---|
| The unit ran and ended | `systemctl --user status zoe-night-window.service` and `journalctl --user -t zoe-night-window -n 5` | `Result: success`; summary line `exit=0` (exit 5 = a job had no time, 4 = a unit did not wake: see ALARM, 3 = aborted, 2 = refused) |
| Everything is awake | `curl -s localhost:8000/health; curl -s localhost:11434/health; curl -s localhost:10201/health; curl -s localhost:11436/health` | four `ok` (Kokoro: `pipeline_loaded` and `device: cuda`) |
| No alarm | `ls ~/.zoe/night-reports/ALARM` | no such file |
| Voice works | say a sentence to the panel | a normal reply, no chopping (a chopped reply = Kokoro on CPU; `curl localhost:10201/health`) |
| The report | `~/.zoe/night-reports/<date>.md` | read the points below |

**What to look at in the morning report:**

1. **Outcome and cap**: `ok`, minutes used of 65, restore "everything back and healthy". `refused: ...` means nothing was stopped (the reason is printed; the 4B fallback jobs still ran if the box was clear).
2. **Levers**: `qat ctx 8192 KV q8_0` chosen, MemAvailable after the stops (about 12 GB expected) and after the load (about 4 GB), and whether it loaded first time (`load_failures.json` counts consecutive failures; two in a row refuse the next timer run until `--retry-load` or a reboot).
3. **Speed**: the steady decode figure (expect 6.5-6.9 tok/s) and prefill (about 157). A steady figure far under 6 with a `WARNING` in "box at pre-load / probe" names the cause (heat, power mode, a busy CPU).
4. **Jobs table**: each of digest / dreaming / night_mind: `ok` on `12B`, wall time, tokens. A job `timeout` or `no time` is the arithmetic (section 14), not a failure of the night; note which one and how far the budget fell short. The digest line carries `users`, `skipped` (duplicates) and `verdict` (counts only).
5. **Wake table**: every unit healthy on attempt 1, seconds down (about 40-100 s each after the 12B stops).
6. **Notes**: any 4B fallback that ran and why; any box warning.
7. The digest `stale` in `/api/system/memory-loops/status` until the next 03:00 is expected.
8. Counts of what the night mind wrote: `night_runs` rows (operator SQL in section 14). If anything about it looks wrong: `scripts/maintenance/night_mind_retire_run.py --night-date <date>` (dry run first).

What to send back: the report path, the summary line, and anything in section 14's "What the first real night will do" that did not happen. The ledger lines for this are in `docs/knowledge/open-problems.md` (2026-10-09, night window).

## 16. The 2026-10-26 refusal, the "5 s, 0 tokens" nights, the 04:30 speed failures (2026-10-27)

**Refused 2026-10-26.** The 02:51 start saw "a voice-PR landing is running" and refused, with nothing stopped; the hand-run retry at 03:40 was refused by the 03:55 end-by ("only 15 min remain"). What the window saw was a `pgrep` hit on `land_voice_pr.sh` (`bakeoff.Window.BUSY_PATTERNS`), found by the re-check AFTER it had taken the lock: the operator queue had spawned a lander a second earlier, the lander lives ~5 s before its own night gate exits 9, and the old gate then counted a REFUSED window as "finished" and released the next lander, which ran a full probe and sat on CI with the lock held until 03:32. Fixes: (1) operator side (`~/.zoe/agent-tools`, not in the repo, binding text in scripts/AGENTS.md): the lander gates first, is deadline-bounded (`night_busy.sh deadline` = next 02:40), holds the lock only for the probe; (2) window side: a held lock is WAITED for (`wait_for_lock`, up to `busy_wait_max_min`), and a lander that appears between the quiet check and the lock makes the window hand the lock back and wait again (`take_lock_when_clear`, bounded only by the absolute end-by cutoff: every wait is capped at the time left minus the 35 min a window needs) - the end-by deadline still bounds the night; (3) the timer also fires at **03:05 and 03:15** (a window needs 35 min before 03:55, so 03:15 + 2 min jitter is the last useful slot) and the service passes `--skip-if-done`: the 02:50 slot always starts; a retry slot (from 03:00) runs only when `night_report_state` finds a REFUSED real-night report today and none that RAN (any exit except a refusal), else exits 0. Install: the owner re-runs `scripts/night/install_night_window.sh` (copies both units, daemon-reload).

**"Every job 5 s, 0 tokens" on 2026-10-25 and 10-27 was real idleness, not breakage, but it read the same as breakage.** Evidence (counts only): the household's owned user turns per local day were 0 on Oct 22, 24, 25 and 26 (the 4 turns a day that exist are the voice regression's own guest/unowned probes), the digest's independent input probe said `input_seen: false`, the night mind logged `skipped_reason: quiet_day` for both members, the omi day review `nothing_to_do` (no pendant recordings reached `done` after Oct 23), and every `OPEN_LOOPS` line said `status=no_messages`. The 12B loaded and answered its speed probe both nights. The gap was the report: the runner called any exit 0 "ok". Now an exit-0 model job (digest, dreaming, night_mind, omi_day_review) that generated zero tokens is `idle` only if its own log says it had nothing to do (`job_idle_evidence`: digest verdict `idle` / `all_skipped_insufficient_activity`, night mind all members `quiet_day`, omi `nothing_to_do`, dreaming every loop `no_messages`), else `degraded` with a `SILENT NO-OP` note, which fails the night (exit 5) and triggers the 4B fallback. `idle` counts as success everywhere `ok` does.

**The 04:30 voice regression failed on speed only** because the 04:15 `zoe-serena-pregate-restart` started a shared Serena that walks every `.gitignore` under the repo (journal `serena-mcp`; ~325 `.claude/worktrees` checkouts, 23 GB, which neither its `ignored_paths` nor the root `.gitignore` stop it entering; on 2026-11-12 one walk was still at ~99% of a core 85 minutes after its start), then initialises its language server. Evidence (2026-10-29..11-12, trend `voice_regression_trend.jsonl`): STT per audio-second median ~168 ms at every hour except 04:xx and 05:xx (~252 ms, 1.5x the 165 baseline, i.e. exactly the threshold); 04:30 red on speed 12 of the last 14 nights, 06:xx back to normal; MemAvailable, swap and the 4B stack's age at 04:30 are the same as at other hours, and no other timer fires there. **Fix (2026-11-12): the restart moved to 04:50, AFTER the replay** (the walk then runs 04:50-06:20, off the measurement); the 1.5x threshold and the baseline are unchanged (a slot-matched baseline would also hide a real regression in that slot). The restart stays nightly (it frees the leak; Serena was 400 MB at 24 h against ~220 MB fresh, far inside the gate's 700 MB remote-mode floor). `scripts/maintenance/wait_for_quiet_box.py` via the drop-in `scripts/setup/systemd/zoe-voice-regression.service.d/20-wait-quiet-box.conf` remains the belt-and-braces wait (its 45 min bound could never outlast an 85 min walk, which is why it alone was not enough). Pinned by `tests/unit/test_voice_gate_instruments.py`. The cheaper long-term fix is fewer worktrees under the live checkout; see open-problems.md.

## 17. The 2026-10-29..11-02 nights: load failures, floor kills, tests beside the window (2026-11-02)

Per night (run logs in `~/.zoe/night-window/`): 10-27, 10-28, 10-31 ok; **10-29 and 10-30**: the first 12B start died on cudaMalloc / NvMap error 12, attempt 2 loaded, then `omi_day_review` was killed at 1,156 / 1,193 MiB against the 1,200 floor and the window aborted (4B ran the rest); **11-01** first start failed, second loaded, ok; **11-02** BOTH starts failed (MemFree ~6 GB, only 3.9-4.2 GB in free blocks of 2 MB and up after compaction) and dreaming ran on the 4B. Every failing night started with the box at 585-889 MiB MemAvailable before the stops (the agent fleet plus swap); the nights that loaded first time started at 1,151-2,040.

Changes: (1) up to **3 start attempts** (`LOAD_MAX_ATTEMPTS`), the last with 6 fewer GPU layers (`LOAD_LAST_RESORT_NGL_DROP`, a smaller device buffer; slower decode beats a lost night), each preceded by a stop + compaction and bounded by the time left; (2) the floor check **waits** (`FLOOR_GRACE_S`) before aborting and logs the largest resident programs and swap when it trips; (3) the window **holds `flock /tmp/zoe-test-lane.lock`** from before the stops to the restore, so no agent test run starts beside the 12B (it waits up to 10 min for a running test; past that it goes on and says so). `night_busy.sh test` only ever gated the labs that call it; agent pytest runs under the lane flock never consulted it.

**A failed restore no longer pauses landings forever (2026-11-06).** The restore failed at 03:23 and `WINDOW_OPEN` stayed until a manual `--restore-only` at 05:33, pausing `docs_merge_chain.sh`/autoland. Two nets now: `systemd/zoe-night-window-restore-retry.{service,timer}` (installed by `install_night_window.sh`) run `--restore-only` every 10 min, only while the marker exists and the window unit is not running; and `landing_lib.sh` `landing_window_open` treats a marker older than `ZOE_NIGHT_MARKER_MAX_S` (5400 s) whose owner pid is not a live `night_window` as STALE: logged loudly, landings proceed. A live owner always keeps it open. The marker mtime is refreshed after each unit wakes.

## 18. Pre-jobs: the pendant night re-pass runs BEFORE the 12B loads (2026-11-09)

`--pre-jobs omi_repass` (the shipped unit passes it; a no-op while `ZOE_OMI_NIGHT_REPASS` is off) runs `zoe-omi-repass.py --budget-s N` after the stops and before the lever choice. Why before: after the stops MemAvailable is ~12.6 GB; the pass needs ~9.1 GB (Qwen3 ~8.7 GB RSS incl. its GPU weights + 0.4 GB speaker windows; 2.0 GB over the floor) (Qwen3-ASR on the GPU + the panel ResNet34 speaker step, own `systemd-run --scope` with `MemoryMax` from the declared backend peak, no swap, `nice 10`; GPU recipe: drop caches + compact immediately before the load) and EXITS; beside the 12B (3.2 GB low, 1.2 GB floor) it is impossible, and the day review needs the clean text anyway. Spec, numbers and the owner acceptance: [omi-night-repass.md](omi-night-repass.md).

- **Budget**: the job's timeout is the time left minus `NIGHT_PRE_KEEP_MIN` (28 min kept for the 12B load, probe, jobs and margin), at most 2400 s, and it plans inside it (`--budget-s`). `NIGHT_PRE_KEEP_MIN` is **measured** (2026-11-09, owner: "go with your recommendation"; the 12B jobs used 7 of 28 reserved minutes on 2026-11-08): the largest 12B-stage wall time over the last 7 night reports + 4 min load/probe, x 1.25, floor 10, ceiling 28 (`night_window.measured_keep_min`); 12 with fewer than 3 nights of history; a number in the env pins it. The pre-job therefore gets ~40 min instead of ~25. The 03:55 end bound and the 04:10 voice-gate slot are untouched. Best effort: `timeout` / `no time` never fail the night; a missing runtime (rc 3 = `degraded`) does (exit 5, loud). The restore runs on every exit path as before.
- **After it**: if the pre-job worked more than 20 s the box is compacted (sudo) and MemAvailable/MemFree are measured AGAIN before the levers are chosen (`resettle`), because the choice is made on what is free now.
- **Report**: the job appears in the jobs table with backend `pre`.
- Tests: `tests/unit/test_night_repass_window.py` (order against the stops and the 12B start, the budget clip, timeout / missing runtime / killed window all restore, the control without `--pre-jobs`).
- **Rehearsal**: `night_window.sh --rehearse-repass` (daytime, owner-approved via `voice-day-ok`) runs the same stops -> compact -> the real job on ONE recording (writes nothing) -> compact -> the night's restore order. Refuses 01:50-04:55 and a busy `night_busy.sh voice`. It loads `services/zoe-data/.env` (the night unit's `EnvironmentFile`; names only, never printed) so a hand run reproduces the night. BEFORE any stop, a preflight runs `setup_omi_repass.sh --check` plus the `POSTGRES_URL` credential and a TCP reach: a rehearsal is refused (exit 2, nothing stopped), a real night skips only the `omi_repass` slot with "re-pass runtime not installed: run scripts/setup/setup_omi_repass.sh" and the other jobs run. The report headline is `failed`/`degraded` (never `ok`) whenever a job fails or the exit is non-zero. Tests: `tests/unit/test_night_repass_rehearsal.py`.
- **Real daytime re-pass**: `night_window.sh --repass-only` (2026-11-12) is the rehearsal's non-dry sibling: the same stops -> compact -> restore order and the REAL `omi_repass` pre-job (no `--rehearse`, so `ZOE_OMI_NIGHT_REPASS=shadow|on` writes what that mode writes; refused while the flag is off), cap ~25 min, and NO 12B load and no 12B job (`load_12b_with_retry` is never reached). Gated like a landing: refuses 01:50-04:55 and while `night_busy.sh voice`, `deploy` or `test` says pause (the same gate now also covers `--trial` / `--speed-sweep` via `night_busy.sh voice`). Test: `tests/unit/test_night_repass_only.py`.

## 19. One orchestrator: the pre-sleep phase, and what stays on its own clock (2026-11-09)

**Folded in.** The timer's first slot is now **02:30** (retries 03:05 / 03:15 unchanged). `ExecStartPre=-night_window.sh --presleep` runs `zoe-backup.service` and then `zoe-memory-export.service` with `systemctl --user start --wait`, BEFORE the window's preflight and before anything is stopped. Properties (tests: `tests/unit/test_night_presleep.py`):

- **Independent of the window.** It is its own invocation and the `-` ignores its exit status, so a window that refuses (a lander held the lock, the panel never went quiet, RAM does not fit) still leaves tonight's backup and export taken - the one thing a fold must never break.
- **Sequenced, idempotent per day.** Backup first, then the export; a unit that already succeeded today (`~/.zoe/night-window/presleep-<date>.json`) is not started again by the 03:05 / 03:15 slots; a FAILED unit is not stamped, so the next slot retries it. A failure never blocks the sleep; it is in the report notes (`presleep <unit>: FAILED rc N`).
- **Timeline**: 02:30 backup (measured up to ~10 min) -> export (~5 min) -> the window's preflight/sleep at about 02:50, exactly where it started before, so the 12B stage and the pendant re-pass keep their time. The window is still over by 03:55.
- `night_busy.sh` follows the clock: `deadline` (landers gone by) 02:40 -> **02:20**, deploys pause from 02:45 -> **02:25**, "finished tonight" is measured from 02:25. Voice landings were already paused from 01:55.
- **Installer** (`install_night_window.sh`): disables `zoe-backup.timer` and `zoe-memory-export.timer` (their services stay), records their ORIGINAL state once (a reinstall keeps it), installs the boot catch-up, `--uninstall` re-enables what it switched off. The two timer templates are removed from the repo and listed in `unit_inventory.RETIRED`.

**What replaced `Persistent=true`.** The two removed timers made up a night the box was down at the next boot; the window timer is `Persistent=false` ON PURPOSE (it must never put Zoe to sleep at boot). So `zoe-night-presleep-catchup.timer` (25 min after each boot) runs `night_window.sh --presleep --catchup`: the backup and export, at any hour, ONLY when no backup succeeded in the last 26 h (read from the pre-sleep records). It defers (starts nothing, logs why) while the night window is running (`zoe-night-window.service` active/activating, or a live night_window pid in `WINDOW_OPEN`); the window's own `--presleep` is never blocked. It stops and starts nothing else. Installing it on a box with no record yet runs one backup straight away (nothing recorded = stale). The weekly `zoe-backup-verify` and the off-box backup are unchanged.

**Bounds.** The pre-sleep phase leaves the window proper 47 minutes before `end-by` (35 a window needs + the 12 min restore reserve): each unit's wait is clipped to that, and nothing is started after ~03:08 (so a 03:05 / 03:15 retry slot never delays the window past 03:55). Each unit is CHECKPOINTED (atomic write) before the next starts, so a kill between them loses nothing. `TimeoutStartSec` is 7200 s because `ExecStartPre` counts against it.

**NOT folded, and why.**

| unit | stays separate because |
|---|---|
| `zoe-voice-regression` 04:30, `zoe-serena-pregate-restart` 04:50 | they are pinned to the clock, not to the window: they must run on the nights the window refused or failed, and the voice gate's artifact slot is the deploy gate's evidence. Folding them would make the window a process that sits alive through 04:55 holding the night (the landing rules forbid anything alive in 01:50-04:55 except the window itself, which is over by 03:55), and a window crash would silently skip the gate. They already run after the wake. |
| `zoe-opensrc-refresh`, `zoe-backup-verify` (Sunday 05:30) | weekly, after the window and the gate, on a different cadence; nothing to sequence. |
| `zoe-offbox-backup` | its own clock and its own failure domain (it exists so the on-box copy is not the only copy). |
| zoe-data's own 03:00 digest loop | the fallback for a window that did not run; unchanged. |


## 20. One dreaming session: the household's window, the planner, and what is NOT built yet (2026-11-09)

Owner: "wouldn't it be smarter to make one night time window, with each tool calling the next, like a dreaming session?" and "not everyone will be the same" and "shouldn't we include the nightly
self-training loop in the dream cycle?". The design below is the target; **this PR ships the household setting, the planner and the report; the chain rework is a follow-up** (it replaces the
timer-driven start, `night_busy.sh` and the POST timers, and must not land half-done).

**Target chain (each stage starts when the previous one finishes; no fixed reserves).** PRE (Zoe awake): backup, then memory export. SLEEP: zoe-data, the router, Kokoro, the 4B, then compact. LISTEN: the
Omi re-pass (Qwen3 on all audio, then Parakeet and the third voter on the important recordings; each GPU model alone with a compact between; ROVER, speaker tagging with panel anchors, the check queue).
THINK (12B loaded once): digest, the VAGO extract, dreaming, night mind, struggle proposals, self-review, conversation notes, the clean read, then the Omi day review LAST (it reads the clean outputs); **LEARN-LABEL**
(mine the router's shadow-log misses, the 12B labels them as the independent oracle, two-source agreement only - `scripts/maintenance/router_selftrain.py`, `docs/knowledge/router-selftrain-loop.md`, flag
`ZOE_ROUTER_SELFTRAIN`). LEARN-TRAIN: after the 12B unloads and a compact, before WAKE - GPU first (the compact is what got torch onto the Jetson GPU), CPU only if the remaining budget allows, else the labelled data
carries; weekly or on >= N new labelled examples, never `runs/<gen>/merged` deleted, warm start from `ZOE_ROUTER_WARM_START`. WAKE: the safe order, health-checked. POST: the voice regression probe, the candidate
router's replay check beside it, then the Serena restart; PROMOTE only through the existing ratchet (no accuracy regression back-to-back on the same rig, chat-FP == 0, p50 < 600 ms, frozen corpus intact AND the voice
replay gate; no override; auto-rollback stays). A failed stage is logged, what depends on it is skipped, the chain continues; **restore always runs**; ONE morning report with failures first, and a LEARN line (mined /
labelled, trained or why not, candidate vs incumbent, promoted or not). `--rehearse` runs the whole chain on a tiny input with dry-run jobs (LEARN included, dry-run promote) and must pass before the timer switches.

**The household picks its own window (built).** `services/zoe-data/dream_window.py`: earliest start (default 00:30), latest start (02:30), awake-by (05:15), quiet minutes before starting (30). Stored in
`system_preferences` key `dream_window` through `GET/PUT /api/settings/dream-window` (read: any signed-in member; write: `require_admin` only - never a guest or child), mirrored to `~/.zoe/dream-window.json`, which the
night session reads EACH run (`night_window.load_dream_window`); the `ZOE_DREAM_*` env is only the fallback default when nothing valid is stored. Validation: times 21:00-08:00; earliest <= latest; awake-by - earliest
>= 90 min; awake-by >= latest + 150 min (the chain); awake-by not inside the 04:10-04:52 voice-check slot; quiet 10-180 min. An invalid stored value falls back to the defaults and the morning report opens with
`**ALERT (dreaming window):`. Spoken: `dream_window.apply_spoken` ("do your dreaming between 1 and 5" sets earliest 01:00 / awake-by 05:00 and trims the latest start to keep the chain; "when do you dream?"
answers) - a change needs an adult admin with a VERIFIED voice and Zoe reads the new window back; anyone may ask. `start_gate` is the pure "may the session start now" rule (too early / too late / wait for quiet / go).

**The planner (built, not yet driving the chain).** `scripts/night/night_plan.py`: from the seconds to awake-by and the rolling median (last 7 nights, x1.25) of each stage, it protects WAKE/POST/PRE/SLEEP and the
essential THINK jobs (digest, self-review, day review), admits optional THINK jobs in priority order only while LISTEN keeps its 10-minute floor, gives LISTEN the rest, and returns what carries (reported).

**Not built in this PR (follow-ups, in this order):** (1) the chain itself - one program, `night_busy.sh` and the voice-landing pause reading the window (today they still use fixed values - 01:50 / 01:55 / 01:55 since the 2026-12-01 move of the start to 02:00; do
NOT point them at the setting until the chain starts the session by quiet, or deploys would pause from 00:25 for no reason), the POST stage (probe + Serena) with the old timers kept as a fallback, and `--rehearse` for the
whole chain; (2) LEARN - **TRAIN is built as a window stage (section 21, 2026-12-01)**; LEARN-LABEL (the 12B as the oracle in THINK) and the LEARN report line are not; (3) the panel chooser (big time chips, read-only display + tap-to-change) and registering the spoken
intent with the voice router (`apply_spoken` is ready and tested); (4) the desktop settings page control.

## 21. The router self-train is a stage of the window (2026-12-01)

Owner: "create a unified night window with a flow from one thing to the next without separate windows." The router's self-training (`docs/knowledge/router-selftrain-loop.md`) is therefore NOT its own timer: it is the **LEARN-TRAIN** stage of section 20's target chain, built now, behind `ZOE_ROUTER_SELFTRAIN` (default off). Updated 2026-12-07: the night unit hands the flag to the window as `--router-selftrain=<value>`; with it off the window builds NEITHER router stage, launches no router script and does not unload the 12B early - the report carries `"router_selftrain": "off"` and one line. The window never reads the flag from its environment.

**What runs where** (the brain-dependent parts cannot run while the brain is stopped):

| Part | When | Needs | Where in the flow |
|---|---|---|---|
| mining the candidate dataset (traffic-mining lane) and the oracle labelling | **before the sleep or on earlier nights** (Zoe awake, brain up) | the brain / zoe-data | not part of the window; the stage uses the newest `candidate_*.jsonl` already on disk |
| `--night-train`: held-out guard, GPU training (~680 steps, ~31 min), GGUF export, offline scoring of the candidate AND the incumbent on one scratch sidecar (:11437), writes `data/router_selftrain/pending.json` | **inside the sleep**, after the last 12B job: the window unloads the 12B, compacts, then runs it | the GPU and RAM only (brain, Kokoro, router sidecar, zoe-data are all stopped) | between the last 12B job and the restore. It stops, starts and restores NOTHING; the window's own restore follows, in its own order |
| `--finish-pending`: live incumbent re-measure, rig-validity check, the **voice replay gate on the candidate**, the unchanged ratchet (`decide_promotion`), deploy + auto-rollback | **after the restore** (brain and router sidecar healthy), before the 04:10 blackout | the brain, the live sidecar | `after_restore()`, last; skipped when under 10 min remain before the blackout (the candidate stays pending, dropped after 48 h or 3 attempts) |

**Time.** The stage gets what is left of the cap net of the 12-minute restore reserve and a 2-minute margin, passes it as `--budget-s`, and is **skipped with a line in the report ("only N min left; this job needs 49") under 49 minutes** (33 for a full fixed-length round + 15 for export and scoring + 1 margin; a killed round yields nothing). The trainer is capped at the budget less the 15 minutes. A stage failure, kill or timeout never stops the restore (`run_post_jobs` swallows it; exit 3 = "nothing to train / no CUDA / a candidate still pending" reads `degraded`, never a red night). With 12B jobs of 3-13 minutes the 95-minute cap leaves ~60 usable minutes, so the stage normally runs; the old 65-minute cap left ~30, which is why the window moved 30 minutes earlier (section 14).

**Hand-off safety.** `pending.json` records the incumbent's sha256 and both scores; `--finish-pending` drops the candidate if the served model changed meanwhile, and a replay that did not run is "did not run" (the candidate stays pending), never a pass. No gate was changed or bypassed: the scoring merely moved into the sleep, where the scratch rig is quietest; candidate and incumbent are still measured back to back on the same rig, and the live-vs-scratch drift check still decides whether the box was too noisy to rule.

**Daytime rehearsal.** `router_selftrain.py --rehearse` (needs `voice-day-ok` by day) runs the same stop -> compact -> a few GPU steps -> restore on its own, via `scripts/maintenance/gpu_train_window.py` - the manual path only; the window never uses it.

**Still true:** the model being trained has 25 tools while main's router and this job know 20 - widening the service grammar and the warm-start lineage is a separate, replay-gated voice change. zoe-data's weekly in-process self-train job (Sat 01:00) was removed with the move to one flow (2026-12-01).

**The rest of the night joined the same unit the same day** (the owner: "move everything to the one window"): after the restore the unit runs the router ratchet, the voice regression probe, the Serena restart, the off-box backup and the restore drill as isolated stages until 05:50, each with a priority for when time is short. Their timers are gone. The full stage table, what stayed separate, the live-box migration runbook and the daytime rehearsal are in [night-flow-plan-2026-12-01.md](night-flow-plan-2026-12-01.md). The 04:00-04:55 voice-gate slot, the 04:30 probe and the 04:50 Serena restart of sections 3 and 16 are therefore no longer clock-driven: they follow the restore in order.

## 22. The night LLM proxy (built 2026-12-11; wired by a night profile, section 24)

`scripts/night/night_llm_proxy.py` is the seam for a thinking night model (the tuned 26B). It sits on 127.0.0.1 (an ephemeral port) between the jobs and llama-server, stdlib only, as a context manager (`with NightLLMProxy(upstream, profile, stats_path) as px:` serves `px.url`) or `python3 scripts/night/night_llm_proxy.py --upstream http://127.0.0.1:PORT --profile NAME [--stats FILE]`. **The window starts it only for a night profile that names it** (`26b-tuned`; section 24): the jobs' `GEMMA_SERVER_URL` and every `--model-url` then point at it; the default `12b` starts no proxy.

| Profile | What it does |
|---|---|
| `12b` | every request byte-for-byte; a reply's body, status and Content-Type byte-for-byte (other headers rebuilt) |
| `26b-tuned` | thinking ON (`chat_template_kwargs.enable_thinking: true`), per-request budget `thinking_budget_tokens: 768`, and 768 + 48 added to every token limit the job set; `reasoning_content` stripped so the job reads `content` only; when the reply is empty after thinking, cut at `finish_reason: length`, or leaked thinking (the lab rehearsal proxy's `leaked_thinking` detector) in ANY choice, ONE retry of the job's original request with thinking off, and that reply is returned whatever it is |

- **A job's own thinking-off wins**: `enable_thinking: false` (the `chat_template_kwargs` form `omi_repass_clean` sends, or top-level) is sent unchanged and never retried; its reply is still stripped of `reasoning_content`.
- **Wire facts** (llama.cpp `tools/server/server-common.cpp`): the per-request budget key is `thinking_budget_tokens`; the bench's `reasoning_budget_tokens` and a per-request `reasoning_budget_message` are overwritten by the server's own settings on the chat path, so the budget message must be the server's `--reasoning-budget-message`.
- **`stream: true` is refused with a 400** in both profiles: no night job streams (`omi_day_review` streams only on its daytime lane).
- **Any caller base**: a caller whose own model-call timeout is B waits B x `timeout_scale`. When it sends B as `X-Zoe-Timeout-S` (the night scale helper's job), the proxy gives the thinking call B x (scale - 1) - min(5 s, 2 % of B) and the retry B, so both fit in B x scale for ANY B. Without the header it assumes the 600 s base below, which only a 600 s caller is guaranteed.
- **Timeouts**: the thinking call's upstream timeout = 600 s + the added room at a 4 tok/s floor; the thinking-off retry (and a job's own thinking-off call) is held to the 600 s base, so `timeout_scale` = (thinking call + base retry) / base, rounded up to 0.1, provably covers both calls. The window multiplies it into `ZOE_DIGEST_LLM_TIMEOUT_SCALE`.
- **Stats file** (rewritten after every request): calls, ok/failed, think added/kept off, retries, retry_bad, leaked, empty_after_thinking, length_cut, stream_refused, tokens and stripped reasoning length. Never prompt or reply text, and nothing is logged: usage values are parsed so they cannot raise, and any handler failure is a plain 502 naming the exception type only (counted as `handler_errors`), never its message or a traceback.
- Tests: `tests/unit/test_night_llm_proxy.py` (fake upstream; no model).

## 23. One timeout scale for every night job, and a thinking model's room (2026-12-11)

`ZOE_DIGEST_LLM_TIMEOUT_SCALE` is the ONE scale (no second variable): the window sets it for its job processes only; the live service never does. One reader, `digest_pack.llm_timeout_scale()` (unset, unparsable or non-positive = 1.0, read per call; a value below 1 shortens only the digest's own timeouts, as it always did, and counts as 1 for every caller scaled since 2026-12-11), and ONE helper every night job's model-call timeout goes through, `digest_pack.scaled_timeout(seconds, ndigits=None)` (unset = the same number, untouched), and ONE way to build a night model client from it: `httpx.AsyncClient(**digest_pack.client_kwargs(<that timeout>, connect=...))`, which carries the wait and the `X-Zoe-Timeout-S` header from the same object (at scale 1, exactly the old `timeout=`). `tests/test_night_timeout_scale.py` reads the window's job table (`Config.jobs`), lists each job's client code, and fails when an HTTP timeout there does not come from the helper or a wrapper pinned to it (`_llm_timeout`, `_pass_timeout`, `Config.timeout_for`, the self-review's `call_timeout_s`), or when a job is added without a list; five non-completion HTTP calls are named exceptions and stay UNSCALED (two liveness probes, the agent-sync capability probe, the compaction API, the portrait's 5 s /tokenize count); a client with no timeout at all, and a per-request timeout without the helper's headers, are red too. The self-review and struggle-proposals CLIs still carry near-identical `make_llm` copies (temperature 0.2 / 0.1); both now time out through the helper.

| Job | Timeout | Scaled since |
|---|---|---|
| digest, dreaming (`memory_digest`), conversation notes | every fixed timeout (`_llm_timeout`: extraction 45 s, contradiction judge 15 s, concept tags 10 s, synthesis 20 s, open loops 45 s ...) and the chunked passes' rate-derived ones | before this section |
| portrait (Sunday dreaming) | 90 s | 2026-12-11 |
| night mind (`night_mind.Config.timeout_for`), day review (`omi_day_review.Config.timeout_for`, NIGHT lane only: its daytime lane in zoe-data is never scaled) | the measured-rate budget, then x scale (rounded to 0.1 s) | 2026-12-11 |
| self-review, struggle proposals (CLIs' `make_llm`), clean read (`omi_repass_clean.llm_from_url`, 90 s) | x scale | 2026-12-11 |

Daytime paths stay main's because only the window's job environment ever sets the variable (`night_window.job_env`; pinned by a setter scan, with each caller's day/night reachability listed in the test's `REACHABILITY`); the day review also checks its lane. Unset, each returns exactly what it returned before (pinned against the old formulas in `services/zoe-data/tests/test_night_timeout_scale.py`). **Today's window sets the scale from the measured decode speed (`digest_timeout_scale`, up to 20) for EVERY job**, so from this change on the rate-derived timeouts (night mind, day review, self-review, struggle proposals) are also multiplied by it: longer bounds, never shorter, but a hung call now holds its job longer before it is abandoned (night mind: one call's ~220 s becomes ~1,100 s at scale 5, inside its 1,500 s job timeout). The 26B wiring should hand those jobs only the proxy's thinking factor (section 22's `timeout_scale`), not the speed factor they already measure.

**Thinking room** (`think_tokens`, default 0 = the old sizing, byte for byte): `digest_pack.chunk_budget(..., think_tokens=)`, `night_mind.Config.think_tokens` / `config_from_env(think_tokens=)` take it off a chunk's share of the slot; `omi_day_review.config_from_env(think_tokens=)` takes it off the chunk and adds it to each call's planning estimate (`call_cost_s`); `self_review.Budget.think_tokens` adds it to each call's time estimate. Planning estimates are EXPECTED durations, so they take the room in tokens, never the worst-case scale (the scale would make the planner refuse work it can finish). No CLI passes a non-zero room yet: that is the window's wiring.

**Every night caller tells the proxy its own base: `X-Zoe-Timeout-S`.** Through `night_llm_proxy` (26b-tuned) ONE job call becomes a thinking call and, on a bad reply, one thinking-off retry; the caller waits W = B x s. Without knowing B the proxy assumes a 600 s base, and its published scale (2.4 = (804 + 600) / 600) then covers only callers with B >= 204 s / 0.4 = 510 s: none of the night callers (night mind ~220 s at measured rates, clean read and portrait 90 s, digest 10-45 s). So a scaled timeout carries its base, and `client_kwargs(t)` turns it into the wait AND the header together; a caller cannot send one without the other or pair a header with another base. Every night model client sends it whenever the scale is not 1.0 (including a scale below 1, where the digest keeps main's shorter wait and every other caller waits its full base); at 1.0 a request is byte-identical to before. With it, the proxy (#2919 `call_timeouts`) holds the thinking call to B x (s - 1) - min(5 s, 0.02 B) and the retry to B, so both end inside W for any B. llama-server ignores the header (its HTTP layer reads only Authorization, X-Api-Key, Origin, Accept-Encoding and If-None-Match: `tools/server/server-http.cpp` in the box's `~/llama.cpp` checkout). Tests (`tests/test_night_timeout_scale.py`): the header is absent at 1.0 and carries each caller's own B when scaled (eleven callers driven through their real client code; a red control removes the header from the clean read's real client and shows the check fail); the job-table scan (ast) allows ONE shape: clients and `httpx.<verb>` calls built only through `**digest_pack.client_kwargs(<a helper timeout>)`, and no `timeout=` / `headers=` of a caller's own anywhere (client or request), nor a `**` spread on a request; each helper call is judged by the owner the scanned module's own imports resolve it to (`digest_pack.client_kwargs`, `digest_pack.scaled_timeout`, the pinned wrappers; `fake.client_kwargs` or an unresolvable owner is red), and at scale 1 each of the eleven clients is pinned to exactly `timeout=` (its base, and connect 8 s where main set one); a hand-built `httpx.Timeout` or `urlopen` is red outside the named exceptions. Red controls cover each bypass the reviews found (bare numbers, no timeout, look-alike expressions, reassigned names, forged or other-base request headers, per-request timeouts). The end-to-end checks through the proxy live in `tests/unit/test_night_llm_proxy.py`, on a slow loopback fake llama-server at a 0.5 s caller base: a slow thinking call plus its thinking-off retry both finish inside the caller's wait, and a thinking call slower than its header-fitted budget is cut off there (a 502 naming the timeout, no retry: a timeout is a transport failure, not a retry trigger) before the caller's own wait ends.

## 24. Night model profiles (2026-12-11): the switch exists, the default is unchanged

`--night-profile NAME` (the unit: `--night-profile=${ZOE_NIGHT_MODEL_PROFILE}`, `Environment=ZOE_NIGHT_MODEL_PROFILE=12b` as the default, the env file overrides it). `NIGHT_PROFILES` in `night_window.py`:

| Profile | Model | Server | Proxy |
|---|---|---|---|
| `12b` (default; also an empty value) | the lever choice over the 12B files, exactly as before profiles | the unit's `--ngl 34 --ctx 8192 --kv q8_0`, thinking off | none: nothing new is started; command and job env are byte-identical to the code before profiles (a test pins them to a capture of that code) |
| `26b-tuned` | `~/models/gemma4-26b-night/gemma-4-26B-A4B-it-qat-UD-Q4_K_XL.gguf` | all layers on the GPU (`--n-gpu-layers 99`), `--n-cpu-moe 25` (`--load-mode mmap`, a load-time `MemoryHigh=5G` lifted once healthy), ctx 8192, KV q8_0, `--reasoning on --reasoning-budget 768` | `26b-tuned` (section 22): the jobs' model URL (`GEMMA_SERVER_URL` and every `--model-url`) points at the proxy; `ZOE_DIGEST_LLM_TIMEOUT_SCALE` = the speed scale x the proxy's scale |

- **The production copy of the 26B** lives at `~/models/gemma4-26b-night/` (beside `gemma4-12b-qat/`). The lab copy (`~/models/gemma4-26b-variants/unsloth-qat-ud-q4kxl/`) is NOT read by the window: COPY it there (never move the lab's file) before switching.
- **The arithmetic** counts the 26B's RESIDENT bytes (its tensor table, read before anything stops: everything but the experts of layers < 25, which are mmap'd page cache); its KV row uses the 12B's formula as an estimate, and the MemAvailable floor guard watches the real thing.
- **Same-night fallback to `12b`**, each a `NIGHT PROFILE FALLBACK` event and a line in the report: BEFORE anything is stopped when the 26B file is missing, the binary is not the b11194 build (confirmed from the binary itself: `llama-server --version`, 5 s cap, must print `version: ... (build 11194, commit ...)`; missing, hung, a non-zero exit or another build counts against the 26B breaker), its tensor table is unreadable (each tensor's bytes = its dims x its GGML type's block size, from gguf-py `GGML_QUANT_SIZES`; an unknown type, a zero dimension, two tensors at one offset (offsets must strictly increase), an overlap or a gap too small for its tensor is unreadable), or its own breaker is tripped; after the stops when it does not fit, or when it does not load on its attempts (the 12b then gets its own attempts; the jobs get the 12b directly, no proxy). Not when the 12B's own breaker is tripped or no time is left for a load: then the night is lost the old way.
- **The breaker counts per profile**: the 12b keeps `load_failures.json`; the 26B counts in `load_failures-26b-tuned.json`. After 2 failed 26B windows on a boot the window starts on `12b` directly (`fallback: BREAKER ...`); `--retry-load` or a reboot tries the 26B again. A 26B failure never moves the 12B's count.
- **An unknown name** refuses the night in preflight, before any wait or stop (exit 2, with a report naming `ZOE_NIGHT_MODEL_PROFILE`).
- **The report** (only for a non-default profile; a `12b` night's report is unchanged) has a `Night model profile` section: asked, chosen, **ran** (set only once that model answered /health; `none loaded` after a refusal or a lost load), the fallback reason, and the proxy's counts (calls, retries, leaked, empty after thinking, length cut; the stats file `<night_dir>/<run>-proxy-stats.json`, counts only). The JSON carries `profile` and `proxy`.
- **The dry run** prints the profile's command after the 12B one.

Switch (in `services/zoe-data/.env`, read by the unit at the next start): `ZOE_NIGHT_MODEL_PROFILE=26b-tuned`.
**Rollback (one line):** `sed -i 's/^ZOE_NIGHT_MODEL_PROFILE=.*/ZOE_NIGHT_MODEL_PROFILE=12b/' ~/assistant/services/zoe-data/.env`

Not yet: the jobs' own WALL timeouts (`job_timeout_s`) do not know the thinking room, and the practice runs (section 25) have not yet run on the 26B. Unverified on the box: no 26B night has run through this code.

## 25. Practice runs: the shared no-write seam, dreaming, the digest and the clean read (2026-12-11; fixed 2026-12-13)

A night job could not be rehearsed in daylight without a non-writing mode. The seam is `services/zoe-data/night_dry_run.py` (contract: `services/zoe-data/AGENTS.md`, "Night jobs' practice mode"); `scripts/maintenance/zoe-nightly-dreaming.py --dry-run`, `scripts/night/jobs/night_digest.py --dry-run` and `scripts/maintenance/zoe-omi-cleanread.py --dry-run` make every read and every model call exactly as a real run does, and NO write.

| Job | What a practice run does not write (counted by kind instead) |
|---|---|
| dreaming | every night write through `erase_watermark.guarded_write` (`night_write.<phase>`: REM, deep sleep, synthesis links, open loops, portrait, card, now card, notes, anticipation, selector), the memory service's writes (synthesis and music ingests: `memory.*`), any Chroma or SQL write that reaches the doors (`store.*`, `db.<verb>.<table>`), agent sync's files, the memory-quality jsonl (`file.memory_quality_log`), and the compaction POST (`api.compact_index`, counted only when the real run would send it: the trigger still reads the index health and decides) |
| digest | memory rows (`digest.ingest`, `digest.held_observation`, `digest.emotional_ingest`), supersedes (`digest.supersede`, `digest.reconcile_supersede`), the exact-words backfill, the transcript forget sweep and cascade retry, the night mind's rows (through the doors), the reject ledger file, the run record (`record_digest_run`: a pure summary is computed instead). The evolution NOTICE and MEASURE phases are SKIPPED, each counted (`digest.evolution_notice`, `digest.evolution_measure`): they make no model call, and their work is proposal rows, the misses file and (NOTICE) the Multica board, which no door covers |
| clean read | the `UPDATE omi_segments` (`db.update.omi_segments`); its `NIGHT_JOB` line ends `dry_run=1 would_write=N` |

Each prints one counts-only line, `NIGHT_DRY_RUN job=<dreaming|digest|cleanread> would_write=N kinds=k:n,...`; dreaming prints **no result rows** (a dreaming row can carry memory text: the lint report's duplicate rows). The flags keep their meaning: `--skip-compaction --dry-run` skips the trigger, `--only-compaction --dry-run` runs the trigger alone. **Two layers**, so a write nobody guarded is still refused: the job's own write sites, and the storage doors (`db_pool`'s connection wrapper and a READ-ONLY pool at the server, the memory-service proxy, the Chroma client). The mode is process-wide and the CLI turns it on before the database pool opens. The weekly phases follow the real weekly-night rule in a practice run too; `run_dreaming_cycle` keeps its `erase_watermark.night_cycle` start in both modes.

**What the rehearsal tool (`scripts/night/night_rehearsal.py` in the lab) must change to use the seam:** run the three jobs with `--dry-run` instead of skipping them; take a job's verdict from its `NIGHT_JOB` line as before (a practice digest stores nothing, so `new` / `superseded` stay 0 and the counts carry them); take the would-write counts from the `NIGHT_DRY_RUN` line; never run a practice job against the household stores while a real night window holds them (the night gate applies as for any job); and pass the timeout scale and, for the 26b, the proxy URL as the window does (section 23). A Sunday's weekly phases are rehearsed on a Sunday night (or in tests, on a pinned clock).

**Limits.** Reads inside a night-write closure (the neighbour rows REM reads to link) are skipped with the write. A read the SQL classifier mistakes for a write (a string-free `SELECT` naming a write verb as a bare word, e.g. `FOR UPDATE`) answers empty in a practice run: fail-closed. A raw asyncpg connection (`bounded_conn`) is not wrapped: its write fails at Postgres (read-only pool), which the job logs as an error.
