---
type: runbook
title: Router self-training loop (TRAIN → EVAL → RATCHET → DEPLOY)
description: How Zoe's two-stage router retrains itself on mined real-traffic mistakes and promotes a new model ONLY if it is provably better — the ratchet, the flag, rollback, and where the journal and scoreboard live.
---

# Router self-training loop

Zoe's router improves itself: mistakes from real traffic become training data, the
stage-2 decoder retrains on them, and the new model goes live **only if it is
provably better than the one currently serving**. The promotion ratchet is what
makes this safe instead of drift-prone — an autonomous loop that can promote a
worse model is a loop that will eventually do so.

- **Driver:** `scripts/maintenance/router_selftrain.py`
- **GPU window helper:** `scripts/maintenance/gpu_train_window.py` (guards + stop → compact → restore; the one copy)
- **Flag:** `ZOE_ROUTER_SELFTRAIN` (**default off**) — arms the night window's router stage (`--post-jobs router_train`, [below](#inside-the-night-window-the-nightly-path)) (the old weekly in-process job in zoe-data is gone)
- **Subject:** the FunctionGemma-270M sidecar (`functiongemma-router.service`, :11436),
  stage 2 of the two-stage router. The Gemma 4 brain and Moonshine STT — the
  rocks — are never touched.
- **NOT the subject — stage 1.** The loop never reads, retrains, or promotes the SetFit
  head `services/zoe-data/models/router_head_mlp.joblib`. The driver has **no reference
  to a router/SetFit head, an MLP, or a `.joblib`** (a case-insensitive `head` grep of
  the driver and `gpu_train_window.py` matches exactly one incidental word, "heading",
  and nothing else); the only model **artifact** it promotes in production is the stage-2
  `SERVED_GGUF` (written in `deploy()`) under
  `~/models/functiongemma-router/`. Its other production writes — rollback restores,
  deployment markers, provenance, last-known-good archives — land in that same
  directory, **outside the repo** — so no ratchet verdict ever reaches git. Stage-1 heads are **hand-committed** (`git log -- services/zoe-data/
  models/` is two commits ever, both hand-committed feature PRs), and the thing that
  covers them is the PR/deploy voice gate — `services/zoe-data/models/*` is a directory
  glob in `VOICE_PATH_PATTERNS`. Assuming the ratchet covered stage 1 left that
  checkpoint ungated for two releases.
- **Related:** [Two-stage router rollout](two-stage-router-rollout.md) ·
  [Voice pipeline](voice-pipeline.md) · [Merge & deploy discipline](merge-and-deploy.md) ·
  the struggle-fed retrain that reuses this ratchet / deploy / rollback with a stricter
  per-case gate on REAL failed turns: [struggle detector → Phase 3](../architecture/struggle-detector.md)

## The ratchet (the whole point)

A candidate is promoted **only if every one of these holds**. Any failure ⇒ the
candidate is discarded and the incumbent keeps serving.

| Gate | Rule | Why |
|---|---|---|
| `no_accuracy_regression` | candidate overall ≥ incumbent overall | The loop may only move forward. A tie promotes (equal quality, strictly more training signal). |
| `chat_fp_zero` | chat false positives == 0 | A tool call on a conversational turn hijacks the turn. The 92.6% ungated model was *more accurate* and still unshippable at 12.5% chat-FP — accuracy never buys off a chat-FP. |
| `p50_under_budget` | p50 < 600 ms | The router sits in front of every voice turn. |
| `replay_gate_passed` | `voice_regression_probe.py` **ran** and passed | Said-vs-did on Jason's real-voice corpus must not regress. |
| `corpus_intact` | candidate scored the same case count as the incumbent | 100% of 5 cases must not beat 91.4% of 81. |

Plus a **measurement-validity** pre-condition (below): if the box is too contended
for the numbers to mean anything, the run aborts *inconclusive* rather than ruling
on noise.

**There is no `--force-promote`, and there must never be one.** A candidate that
cannot pass the ratchet is not safe to serve; the fix is the model, not the gate.
The script rejects any `--force*` argument outright, and
`tests/unit/test_router_selftrain_gate.py` has a tripwire test that fails if a
bypass symbol ever appears in the source.

### The rig noise is bigger than the signal — measure like-for-like

**Measured on this box, all three with the *same* GGUF:**

| rig | overall | p50 |
|---|---|---|
| live sidecar (warm) | 86.4 % | 488 ms |
| scratch sidecar, box quiet | 87.7 % | 590 ms |
| scratch sidecar, box **contended** | **71.6 %** | 796 ms |

Frozen-corpus accuracy swings **~16 points with load alone**: under contention the
sidecar's decode crosses the router's 1.5 s timeout, the turn becomes an
`error_fallback`, and a correct tool call is scored as a miss. That noise is far
bigger than any improvement a retrain will plausibly produce.

Two consequences, both baked into the loop:

1. **The candidate and the incumbent are measured on the SAME scratch rig,
   back-to-back**, one sidecar at a time. Comparing a candidate-on-scratch against
   an incumbent-on-live would inject that noise straight into the ratchet — and
   would mostly reject good candidates, so the loop would look like it was working
   while silently never improving anything.
2. **The incumbent is also measured live, and the two are compared.** If they
   disagree by more than 10 points the box is too loaded for the corpus to mean
   anything, and the run **aborts INCONCLUSIVE** — it neither promotes nor rejects
   on noise. The incumbent keeps serving.

This is why the job runs in the night window's sleep (the quietest the box gets), and why
pre-flight refuses to start below ~1.6 GB MemAvailable.

### The replay gate replays the CANDIDATE, into its own artifact

Until 2026-10-19 the gate ran the probe against the live service with nothing
pointing it at the candidate, so the replay exercised the **incumbent** sidecar
and passed any candidate. `replay_gate(journal, candidate_gguf=...)` now serves
the candidate on the scratch port for the length of the probe and sets
`ZOE_ROUTER_SIDECAR_URL` for it (the replay's `.env` loader only `setdefault`s,
and `router_two_stage` reads the URL per call). Results go to
`data/router_selftrain/replay/voice_regression_candidate.json` (or the caller's
path), never the shared voice-gate slot `~/.cache/zoe/voice_regression_last.json`:
that artifact is the deploy gate's evidence for the code being deployed, and its
non-pass streak drives an owner alert - a rejected candidate must touch neither.
A candidate sidecar that cannot start is "did not run".

### The trainer runs on its own interpreter

zoe-data (which schedules this job) moved to the py312 venv, which has no
`peft` / `datasets`; `train_lora.py` under `sys.executable` would die at import.
The trainer now runs on `ZOE_ROUTER_TRAIN_PYTHON` (default `/usr/bin/python3`,
which carries torch + transformers + peft + datasets, measured 2026-10-19).

### A skipped replay gate is NOT a pass

`voice_regression_probe.py` **exits 0 when it skips** (e.g. the box is too tight
to replay safely). Reading that exit code as "passed" would let a model go live
having never been replayed. The loop therefore requires a **fresh results file
with samples in it** — `ran` is tracked separately from `passed`, and only
ran-and-passed clears the gate.

Two traps that make the gate quietly *un-passable* (⇒ nothing would ever be
promoted, which looks identical to "no good candidates yet"):

- The probe must run against the **live** `services/zoe-data` (`ZOE_LIVE_SERVICE_DIR`),
  not a worktree copy. `measure_voice` takes a silent skip path (exit 0, no output)
  when the service dir has no `.env` — and a git worktree never has one.
- The probe's artifact cleanup reads **`POSTGRES_URL` from the environment**; a
  failed sweep is a warning-level non-zero exit. The loop loads it from the live
  `.env` so a clean run really does return 0.

### The frozen eval corpus is never a training input

The 81-case corpus (`labs/needle-benchmark/corpus.jsonl`) is what every number in
this loop is measured against. Training on it would make every downstream figure a
lie. Two independent checks run in pre-flight:

1. the miner must record that its held-out guard ran (`meta.heldout_guard.ran`); **and**
2. the loop **independently recomputes** the overlap between the candidate's texts
   and the frozen corpus. The miner's own say-so is not trusted.

Either check failing aborts the run before a single training step.

## Stages

Every stage is recorded in the run journal.

1. **PRE-FLIGHT** — newest `data/router_selftrain/candidate_<UTCSTAMP>.jsonl` +
   its `.meta.json`; held-out guard (above); disk/memory; and a **live
   re-measurement of the incumbent**. The incumbent's score is never read from a
   stale results file — it is whatever the sidecar is actually serving right now.
2. **TRAIN** — warm-start from the production checkpoint lineage on the existing
   training sets (`labs/functiongemma-finetune/data/train.jsonl`, `train_sibling.jsonl`,
   `train_round2.jsonl`, and the hand-committed real misroutes in `train_misses.jsonl`)
   **plus** the new candidate. `nice`'d, `oom_score_adj=1000` so the live services win any
   memory fight. Device: the graphics processor when usable (see
   [GPU training window](#gpu-training-window)), else CPU (manual runs only; the night stage is
   GPU-only and skips otherwise). The CPU path stops the brain only if memory
   is too tight and **always** restarts it, failing loud if it does not come back.
3. **EXPORT** — merged checkpoint → GGUF. Uses the pristine-tokenizer recipe:
   `transformers`' `save_pretrained` re-serializes the tokenizer in a way that
   breaks `convert_hf_to_gguf` (`assert max id < vocab_size`), so the original
   tokenizer files are copied back over the merged checkpoint before converting.
4. **EVAL** — the frozen corpus through the **real production router**
   (`semantic_router.route_two_stage`), pointed at a **scratch sidecar on :11437**
   via `ZOE_ROUTER_SIDECAR_URL`. The live :11436 sidecar is never disturbed.
5. **RATCHET** — the table above.
6. **DEPLOY** (only on promote) — archive the outgoing GGUF as last-known-good
   (**copied, never moved** — an LKG must always exist), atomically swap the served
   model file, restart the sidecar unit, verify `/health` + `/props` identity
   (sha256, not a basename match), then **re-run the eval against the LIVE
   sidecar** to confirm the promoted numbers in situ. Any post-deploy failure ⇒
   **auto-rollback** to last-known-good, restart, verify, exit non-zero loudly.
7. **REPORT** — append to the scoreboard.

The loop's **only** production mutation is swapping the sidecar's model file and
restarting that one unit. It never edits the live routing code path.

## Prerequisite: the warm-start checkpoint (do this before the first real run)

The loop warm-starts from the **production lineage** — cold-starting from base
would produce an unrelated model wearing the incumbent's name, so the script
**aborts** rather than do it silently.

**The merged HF checkpoint behind the live r2 GGUF was not preserved** — only the
exported GGUF survives, and a Q8_0 GGUF cannot be converted back into a trainable
checkpoint. So before the first real training run, re-establish the lineage once:

```bash
# retrain from base on the committed datasets, and KEEP the merged checkpoint
python3 labs/functiongemma-finetune/train_lora.py --variant functok --cpu \
    --model-dir /home/zoe/models/lab/functiongemma-270m-it-hf \
    --data labs/functiongemma-finetune/data/train.jsonl \
    --out labs/functiongemma-finetune/runs/functok-r2
# then point the loop at it (default path is exactly this)
export ZOE_ROUTER_WARM_START=labs/functiongemma-finetune/runs/functok-r2/merged
```

**Never delete `runs/<gen>/merged` again** — it is the only thing that makes the
next generation a small step rather than a fresh roll of the dice.

## Running it

```bash
# dry run — mine + train + eval, report the ratchet verdict, promote NOTHING
python3 scripts/maintenance/router_selftrain.py --dry-run

# rehearse the GPU stop/compact/short-train/restore path by day: 8 steps, no export, no eval, promotes nothing
python3 scripts/maintenance/router_selftrain.py --rehearse

# evaluate an already-exported GGUF without retraining (debug / pipeline smoke)
python3 scripts/maintenance/router_selftrain.py --dry-run --skip-train <candidate.gguf>

# a real manual round (device auto: GPU when usable, else CPU)
python3 scripts/maintenance/router_selftrain.py
```

`--device auto|gpu|cpu` (env `ROUTER_TRAIN_DEVICE`, default `auto`). `--rehearse` always uses the GPU. Only one run exists
at a time (`/tmp/zoe-router-selftrain.lock`). An UNATTENDED CPU round (no terminal; ~10 h) is refused when it would run into the
01:50-05:00 night band. The night window runs the two halves below itself; they are not for hand use.

## Inside the night window (the nightly path)

The router trains **as a stage of the night window** (`docs/knowledge/night-window.md` section 21), not on its own timer:
`night_window.sh --post-jobs router_train` (already in the shipped unit; a no-op while `ZOE_ROUTER_SELFTRAIN` is off).

| Part | Runs | Needs |
|---|---|---|
| mining the candidate dataset, any labelling with the brain as oracle | **before the sleep / on earlier nights** | the brain (Zoe awake) |
| `--night-train`: held-out guard, GPU training, GGUF export, offline scoring of candidate and incumbent on one scratch rig, writes `data/router_selftrain/pending.json` | **inside the sleep**, after the last 12B job (the window has unloaded the 12B and compacted), before the restore | GPU + RAM only; stops/starts nothing; promotes nothing |
| `--finish-pending`: live incumbent re-measure, rig-validity check, replay gate on the candidate, the unchanged ratchet, deploy with auto-rollback | **after the restore**, before the 04:10 blackout | the brain and the live router sidecar |

The window hands the stage what is left before the restore reserve and skips it under 49 minutes (a full round is a fixed
~680 steps, ~33 min with the load, plus ~15 min of export and scoring); a failure never stops the restore. A candidate that
could not be decided stays pending (dropped after 48 h, 3 attempts, a changed incumbent, or an invalid GGUF); a pending
candidate blocks a new round. **Open issue (not solved here):** the model trained off-main has 25 tools
(`labs/functiongemma-finetune/data/tool_map_gen2.json` on another branch), while main's router and this job know 20 -
widening the service grammar and the warm-start lineage is a separate, replay-gated voice change.

## GPU training window (manual runs and `--rehearse`)

Measured 2026-12-01: GPU training is ~20x the CPU (~2.7 s per optimizer step against ~53 s, batch 8, accumulate 2),
**but only with the brain (`llama-server`) and speech (`kokoro-tts`) stopped and memory compacted first**. The old
"NvMap ENOMEM, GPU impossible" finding was memory fragmentation. The night window already stops everything and compacts, so
the stage above needs none of this; a hand run or a rehearsal opens its own window through
`scripts/maintenance/gpu_train_window.py` (the one copy of the sequence; `train()` calls it):

1. **Guards, before anything is stopped** (any one refuses: non-zero exit, a `GUARD REFUSED` log line, nothing touched;
   an unknown answer counts as a refusal): the night window unit active or its `WINDOW_OPEN` marker present;
   `night_busy.sh voice` and `deploy` (the one policy for "may voice work run now": night window due/active from 01:55,
   the 04:00-04:55 replay slot, household-awake hours without `voice-day-ok`); a `land_voice_pr.sh`, voice-regression
   probe or `measure_*` process; `zoe-router-retrain`, `zoe-voice-regression` or `zoe-backup` running; the run
   overlapping the 01:50-05:00 band; under 20 min of training budget; the brain not healthy to begin with; a household
   voice turn in the last 10 min (or zoe-data not answering). Then non-blocking flocks on
   `/tmp/zoe-voice-harness.lock` and `/tmp/zoe-test-lane.lock`, held for the window only (the replay gate runs
   `flock` on the harness lock as a subprocess, so holding it across the replay would deadlock it).
2. **Stop** speech, then the brain; **compact** (`sudo -n sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'`,
   the bake-off's `COMPACT_DROP`, imported not copied). No passwordless sudo or a failed compaction = nothing is left
   stopped, and `auto` falls back to CPU.
3. **Train** with `--require-gpu --batch 8 --accum 2` (a silent CPU fallback with the brain stopped would be an outage).
   The trainer is killed 12 min before voice must be back (a run's planned length less 20 min); export, eval, replay and
   deploy refuse to start past the planned end.
4. **Restore, always** (`finally`, also on SIGTERM): stop speech, compact, start the brain and wait for `:11434/health`
   (up to 4 tries, re-compact between), **then** start speech and wait for its health, then any held timers. Compaction
   alone with Kokoro still up failed three brain starts in a row; stopping Kokoro frees ~4 GB. The brain unit's own
   `brain_cold_start.sh` ExecStartPre keeps dropping caches while the model loads. If the brain is not healthy at the end the
   run exits non-zero with an `ALARM:` line and the exact manual command.
5. A marker (`data/router_selftrain/gpu_window_open.json`) is written before the stops and removed only on a verified
   restore; `--recover` and the start of every run heal a SIGKILLed window from it.

None of this touches a promotion gate: the ratchet, the held-out guard and the replay gate are exactly as above.

## Enabling it (operator)

Default **off**. Order: manual `--dry-run`, then `--rehearse` by day (needs `voice-day-ok`), then:

```bash
# 1. install the router stop net FIRST (the --recover-if-marked drop-in; a plain install does not carry it)
bash scripts/night/install_night_window.sh --with-router-recover
# 2. then turn the stage on - services/zoe-data/.env
ZOE_ROUTER_SELFTRAIN=on        # handed to the window by the night unit as --router-selftrain; no timer to install
```

Without step 1 an interrupted model swap has no recovery on unit exit; never set the flag before the drop-in is installed.

zoe-data's weekly in-process self-train job was **removed on 2026-12-01** (with `ZOE_ROUTER_SELFTRAIN_DOW/_HOUR/_TIMEOUT_S`): the night window's stage is the only scheduled trigger. An unattended CPU round started any other way (a cron line, a hand-run in the background) is refused inside the 01:50-05:00 night band. `zoe-router-retrain` (the struggle-fed retrain) now sits Saturday 06:10, after the flow's 05:50 end.

| Env | Default | Meaning |
|---|---|---|
| `ZOE_ROUTER_SELFTRAIN` | `off` | master flag (the night window's router stage, read by the script) |
| `ROUTER_TRAIN_DEVICE` | `auto` | `auto` / `gpu` / `cpu` (manual runs; not a `ZOE_*` flag) |
| `ROUTER_SELFTRAIN_LOCK` | `/tmp/zoe-router-selftrain.lock` | one run at a time |
| `NIGHT_TEST_LANE_LOCK` | `/tmp/zoe-test-lane.lock` | the test lane a manual GPU run holds (the window's own variable) |
| `ZOE_ROUTER_WARM_START` | `labs/functiongemma-finetune/runs/functok-r2/merged` | production lineage checkpoint |
| `ZOE_ROUTER_SCRATCH_PORT` | `11437` | candidate-eval sidecar (never :11436) |
| `ZOE_ROUTER_ARCHIVE_KEEP` | `3` | last-known-good GGUFs retained (never 0) |
| `ZOE_ROUTER_TRAIN_PYTHON` | `/usr/bin/python3` | the trainer's interpreter (needs torch + transformers + peft + datasets) |

## Crash recovery (`--recover`)

The scheduler kills a timed-out run with **SIGKILL**, which no in-process handler
can catch. If that lands *after* the served model file was swapped but *before* the
new model passed its live checks, the sidecar is left serving an **unverified
model**, and the dead process can't fix it.

So the intent is recorded **on disk** before the swap
(`data/router_selftrain/deploy_in_progress.json`) and removed only once the new
model is verified live (or rolled back). `--recover` reads it:

```bash
python3 scripts/maintenance/router_selftrain.py --recover
```

It ensures the brain is up and, if a deploy was in flight, restores the
last-known-good GGUF and restarts the sidecar onto it. It is **idempotent** — safe
to run when nothing is broken (it says so and exits 0). The scheduler runs it
automatically after a timeout, and every run self-heals a stale marker on startup.

### Nothing unvalidated ever reaches the served model path

Learned the hard way during development: a stale marker pointing at a stray file
caused a **9-byte file to be copied over the live 292 MB router GGUF**, and the
sidecar went down (it cannot load a truncated model). Recovered from
`/home/zoe/models/lab/…-r2-Q8_0.gguf`, the pristine source the unit was installed
from — worth knowing that copy exists.

Every write to the served path is now guarded: the file must carry the **`GGUF`
magic** and be **≥ 50 MB**, a last-known-good must live **inside the archive dir**
(never an arbitrary path), and a marker naming a *different* served path is
rejected as stale/foreign. The marker is untrusted input — it is read off disk and
may be stale, hand-edited, or written by another checkout.

## Rollback

Automatic on any post-deploy failure. To roll back by hand:

```bash
ls /home/zoe/models/functiongemma-router/archive/          # lkg_<stamp>_*.gguf
cp /home/zoe/models/functiongemma-router/archive/lkg_<stamp>_*.gguf \
   /home/zoe/models/functiongemma-router/functiongemma-270m-zoe-functok-r2-Q8_0.gguf
systemctl --user restart functiongemma-router.service
curl -s localhost:11436/health
python3 labs/router-90-campaign/prod_path_eval.py          # confirm the restored numbers
```

The fastest kill switch is not a rollback at all: `ZOE_ROUTER_HEAD=off` in
`services/zoe-data/.env` + restart zoe-data takes the whole two-stage router out
of the path (see [Two-stage router rollout](two-stage-router-rollout.md)).

## Where the history lives

All under `data/router_selftrain/` — **git-ignored**: the candidate datasets are
mined real traffic (verbatim user utterances) and must never be committed.

| Path | What |
|---|---|
| `candidate_<stamp>.jsonl` + `.meta.json` | the mined training candidate (produced by the traffic-mining lane) |
| `runs/<stamp>.json` | run journal — every stage, both scores, the ratchet checks and reasons |
| `runs/<stamp>-{incumbent,candidate,post-deploy}.json` | the three full eval results |
| `scoreboard.jsonl` | one line per run: promoted/rejected, both scores, deltas, example counts |
| `pending.json` | the candidate the night window's sleep trained and scored, waiting for the post-restore replay gate + ratchet (candidate + scratch-incumbent scores, the incumbent's sha256, attempts) |
| `gpu_window_open.json` | present only while the brain/speech are stopped for a GPU window (what `--recover` restores from) |
| `work/` | merged training sets, checkpoints, exported GGUFs |
| `/home/zoe/models/functiongemma-router/archive/` | last-known-good GGUFs |
| `/home/zoe/models/functiongemma-router/provenance.json` | what is live, its sha256, and the LKG it replaced |

## Baseline to beat

The incumbent at the time of writing (`labs/router-90-campaign/results/prod-path.json`):
**91.4% overall / 0% chat-FP / 386 ms p50** over the 81-case frozen corpus, through
the real production path.
