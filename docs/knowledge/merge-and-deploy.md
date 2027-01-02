---
type: Reference
title: Merge & Deploy Discipline
description: How code actually ships in Zoe — that a merged PR is not a deploy, the protected-main merge gates, and the Greptile/greploop gotchas (large-PR skip, thread resolution, REST-not-GraphQL verification, strict-mode cascade, GitGuardian history, validate.yml test enumeration, merge-queue prerequisites).
tags: [git, merge, deploy, greptile, ci, workflow]
timestamp: 2026-06-29T00:00:00Z
---

# Merge & Deploy Discipline

The non-obvious rules for getting a change reviewed, merged, and actually live. Binding workflow
prose lives in the root `AGENTS.md` (Greptile PR loop, Branching policy); this records *what is true*
so an agent doesn't relearn it the hard way. Runtime/deploy context: [runtime-topology.md](runtime-topology.md).

## Continuous deployment — merge to `main` AUTO-DEPLOYS

A **self-hosted GitHub Actions runner** on the Jetson runs `.github/workflows/deploy.yml` on **every
push to `main`**. It deploys straight into the live `/home/zoe/assistant` checkout:

    cd /home/zoe/assistant
    git fetch origin main   # 5 retries — the .git is shared, ref-lock races happen
    voice_gate_check.py --diff HEAD..FETCH_HEAD --expect-tree-of "$target"   # BLOCKS a voice-path change
                                                  # with no evidence for THIS tree
    git reset --hard "$target"                    # the gate-checked SHA, not a re-read FETCH_HEAD
    scripts/deploy/migrate.sh
    docker compose up -d --build zoe-auth
    systemctl --user restart zoe-data.service
    # + rebuild/restart flue-zoe-brain & flue-zoe-telegram sidecars IF their source changed

So **merging a PR to `main` ships it** — the runner's `reset --hard` is the intended CD contract (live
tree == main), and the live checkout is pinned to `main`, not a feature branch. Runs are serialized
runner-vs-runner by the `production` concurrency group (`cancel-in-progress: false`). Still run a
focused local check **before** merge — a green PR auto-deploys, so a bad merge is live.

### The voice replay-gate runs at PR time AND on the CD path

**PR time (`voice-gate` — INFORMATIONAL, fail-closed, NOT branch-protected).** The gate used
to run post-merge only, which left a real gap: a voice-path PR could go green, merge, and then
be permanently refused by the deploy gate — a *green main that will not deploy*, found after
the fact with the change already on the trunk. `.github/workflows/voice-gate.yml` now surfaces
the same answer before merge. Its `scope` job classifies the PR's changed-file list (fetched
from the API — never a checkout of the PR) and only a voice-path verdict escalates to the
self-hosted `replay-evidence` job, where the artifact actually lives. The `verdict` job runs
`if: always()` and publishes the `voice-gate` check against the PR head, so it reports a
conclusion on **every** PR: trivially green when no voice-path file changed.

It does **not** block the merge — see *Why `voice-gate` is not a required context* below. Red
is meant to be heeded, and merging past it means accepting that the deploy will be refused
until the probe is run.

Two things make it evidence rather than ceremony, and both cost something:
**the artifact must be BOUND to the PR head** (`--expect-revision`), so the probe has to be run
against a checkout of that commit and re-run after every push to it — unless the push or update
brought in nothing voice-relevant, when the evidence for the probed ancestor is reused
(`--allow-reuse`, *Reusing replay evidence* below); and **the whole workflow runs
trusted code only** (see *The gate's own trust model* below). Unblock a red one with the
`git worktree add <head>` + probe recipe the check's output prints.

**Deploy time (the real block).** CD is how changes actually reach the box, so
the **voice replay-gate also runs on the runner**, not only on the manual `deploy_live.sh`
path. Its pull step runs `scripts/maintenance/voice_gate_check.py --repo
/home/zoe/assistant --diff "${prev}..${target}" --expect-tree-of "${target}"` **after** the fetch
and **before** the `reset --hard`, inside the same `flock /tmp/zoe-deploy.lock`. `deploy_live.sh`
passes the same binding. (Before this, merging a voice-path change auto-deployed it
with the mandatory gate never running — a gate that can silently not-run is not a gate.)

- **What blocks:** an incoming diff that touches the voice runtime path (STT/brain/TTS — see
  `VOICE_PATH_PATTERNS` in `voice_gate_check.py` — since 2026-11-11 **every non-test, non-`*.md`
  `services/zoe-data/**` file** plus the rest of the replay's import closure (see *Scope* below) — incl. `*kokoro*`/`*moonshine*`, the LIVE
  `ZOE_BRAIN_BACKEND=flue` lane, and the whole two-stage router — its model directory
  `services/zoe-data/models/*`, its `functiongemma-router.service` serving unit, and its
  `router_two_stage.py` + `semantic_router.py` decision modules — plus the **LiveKit/WebRTC ingest
  lane**: `livekit_aiortc.py` (the *selected* production backend, `ZOE_LK_USE_AIORTC=1` over a code
  default of `0`), `routers/voice_livekit.py`, and `services/livekit/config.yaml` — plus the VAD /
  end-of-turn modules `voice_vad.py` + `voice_turn.py` and `*silero*` (2026-09-27) — but not the
  unmerged `-2x` port, the offline training copies under `labs/setfit-router/artifacts/`, the
  routers' tests, their offline eval/self-train tooling, or the vendored browser-side
  `livekit-client.umd.min.js`) **without** a fresh
  (<24h), passing, current-baseline artifact at `~/.cache/zoe/voice_regression_last.json` **that is
  evidence for the tree being deployed** (next bullet). Missing, stale, skipped, failed, dirty or
  for-other-code all block — a skip is not a pass. An artifact that claims the probe's
  VAD stage (`vad_stage: true`) also blocks on a missing / `fail` / `error` `vad` block (the Silero
  real-model check — [voice-pipeline.md](voice-pipeline.md) → *The VAD stage*). **Non-voice diffs are a no-op pass**, so
  ordinary deploys are frictionless. The check only *reads* the artifact; it never runs the ~2.3 GB
  Kokoro harness on the runner.
- **Deploy never reads `FETCH_HEAD` (since 2026-10-30).** Incident: deploy run 40924021148 (01:43 AWST)
  ran `git fetch origin main` then `git rev-parse FETCH_HEAD` on the box's shared `.git`; `FETCH_HEAD` is
  ONE file, and the voice lander's `git fetch origin fix/retire-resemblyzer` rewrote it in between, so
  the deploy targeted an UNMERGED branch commit (`fa8952ef9`) instead of `main`. The voice gate refused
  it (fail-closed), but a non-voice branch would have been reset onto the live checkout and restarted.
  Now `deploy.yml` (and `deploy_live.sh`) fetch `+refs/heads/main:refs/zoe-deploy/main` with
  `--no-write-fetch-head`, require that ref to equal `git ls-remote origin refs/heads/main` (retrying
  if main advanced mid-fetch), and refuse any target that is not a descendant of the live HEAD
  (`merge-base --is-ancestor`). Pinned by `tests/unit/test_deploy_never_reads_fetch_head.py`.
- **The artifact is BOUND to the deployed tree (`--expect-tree-of`, since 2026-09-28).** Incident:
  #1745 (chromadb 1.5.9 pins in `requirements-py312.txt`) was expected to be refused until a replay
  for that commit existed, and was not — the gate checked only freshness + status, and a replay from
  an UNRELATED landing a few hours earlier satisfied it. The venv refreshed while the memory store
  was still on the 0.6 format; memory degraded ~7 min until the swap was completed. The gate now
  accepts an artifact only when its recorded revision is **clean** and either (a) its commit IS the
  deploy target, or (b) its recorded `revision.tree` equals `git rev-parse <target>^{tree}`. (b)
  exists because **a squash merge mints a new sha**: an artifact bound to the PR head can never equal
  the merge commit, but for a branch that was up to date with `main` (branch protection's `strict`)
  the merge commit's tree is byte-identical to the PR head's — the same code. It is refused, correctly,
  when another PR merged after this one before its deploy ran (the target is then a newer tree). The checker runs from the live tree at `prev`; a copy predating
  `--expect-tree-of` gets the stricter `--expect-revision "$target"` instead (feature-detected — never
  an unbound call). Pinned by `tests/unit/test_deploy_voice_gate_binding.py`, which executes the real
  deploy.yml gate snippet, and `tests/unit/test_voice_gate_check.py`.
  - **What the binding does NOT buy**, stated so a green gate is not over-read: the probe measures the
    RUNNING stack and never installs a requirements file, so for a dependency-pin diff the evidence
    still exercises the old venv; the binding makes the
    deploy **refusal a dependable hold**, it does not make the probe see the pins. A refusal holds only
    while no artifact for that tree exists — producing the evidence is what releases it. So for a
    change that needs an operator window (a store migration, a venv swap), run the probe as a step
    **inside** that window, not before merge.
- **Blocking happens before the reset**, so the live tree stays at `prev` — nothing is migrated or
  restarted, and a retry re-evaluates the *same* change instead of fast-forwarding past it.
- **Documentation is never voice scope.** The `*kokoro*` / `*moonshine*` / `*silero*` globs match by
  substring and fnmatch's `*` crosses `/`, so they also matched `docs/knowledge/kokoro-onnx-migration.md`
  (2026-10-11: a docs-only note counted as a voice-runtime change and the deploys after it were refused).
  `VOICE_PATH_EXCLUDES = ("docs/*",)` in `voice_gate_check.py` now drops anything under `docs/` before the
  globs run (every caller, override included); `greptile-gate.yml` mirrors it (`VOICE_PATH_EXCLUDE`), drift-pinned.
  It is `docs/` and not every `*.md` on purpose: the persona `services/zoe-core/SOUL.md` is read at runtime.
  Like any change to this file it takes effect for the deploy AFTER the one that carries it.
- **A deploy waits out an open night window.** The first step of `deploy.yml` ("Wait out an open night window")
  polls every 30 s while `zoe-night-window.service` is active (the whole night flow, start to last stage) or
  `~/.zoe/night-window/WINDOW_OPEN` exists (the 12B window has stopped zoe-data, the 4B, Kokoro and the router),
  up to 250 min, and FAILS LOUDLY after that rather than restart zoe-data beside the loaded 12B. An unreadable
  unit state counts as active. Re-run the deploy once the flow has ended. The "Restart zoe-data" step repeats the same bounded wait
  immediately before `systemctl --user restart`, so a window that opens mid-deploy is not restarted beside either
  (it deliberately does NOT take `/tmp/zoe-brain-window.lock`, which benches and landings hold for hours; the
  remaining race is the instant between that check and the restart). Pinned by `tests/unit/test_deploy_night_window_wait.py`.
- **A deploy waits for a quiet household.** The step before "Restart zoe-data" runs `scripts/maintenance/wait_household_quiet.sh`: it holds while zoe-data `/health` reports a panel voice turn in the last 10 min (`last_voice_turn_age_s`), up to 60 min, then deploys anyway with a log line (fail open; an unreadable signal fails open after 60 s; docs-only deploys skip it). Night-window rules (`night_busy.sh deploy`) are never failed open. Knobs: `ZOE_DEPLOY_QUIET_*` (see the script header). Pinned by `tests/unit/test_deploy_wait_household_quiet.py`. It also holds (bounded, then fails open, logged) while a voice replay probe holds `/tmp/zoe-voice-harness.lock` or `/tmp/zoe-brain-window.lock` (`ZOE_DEPLOY_PROBE_LOCKS`, `ZOE_DEPLOY_PROBE_WAIT_MAX_MIN`, default 45) so a restart never lands mid-probe.
- **Not every gated file is equally evidenced, and the LiveKit lane is the weak one.** The replay
  corpus is replayed over `POST /api/voice/transcribe` (the HTTP lane) and **never traverses**
  `livekit_aiortc.py` / `routers/voice_livekit.py` / `services/livekit/config.yaml`. For a diff
  touching only those, a fresh passing artifact certifies **HTTP-corpus-path non-regression and the
  live service's import health, and nothing about the code that changed** — it is a *forcing
  function* (a human must produce head-bound evidence and therefore look), not verification. The
  verification for that lane is its deterministic `ci_safe` suites in the REQUIRED `validate` gate.
  Full statement + the deferred real-probe scope:
  [voice-pipeline.md](voice-pipeline.md#the-gated-set-is-not-all-equally-evidenced--the-livekitwebrtc-lane-read-before-believing-a-green).
- **A new `VOICE_PATH_PATTERNS` entry is not in force for the deploy that carries it** — the checker
  runs from the live checkout at `prev`, i.e. the currently **deployed** copy. So extending the tuple
  is **deployed-first, not merged-first**: land the tuple change, wait for its deploy to go green (the
  live tree is now reset past it), and only then merge the change it is meant to gate. Merging both
  before the first has deployed lets one run's `prev..target` span both commits, where the old checker
  classifies the pair and takes the no-op pass. The queue is serialized (`concurrency: production`,
  `cancel-in-progress: false`) but each run fetches `main` at its own start and the memory-headroom
  gate can hold a run for ~9 minutes, so the window is real.
- **Fail-closed has a cost, and it is intended.** Once a voice-path change is on `main`, *every*
  subsequent push carries that diff in `prev..target`, so **all deploys stay blocked** until someone
  produces a fresh passing artifact **for the target tree**. A probe against the live checkout does
  NOT unwedge it any more — the live tree is still at `prev`, so that artifact is evidence for the
  wrong code and is refused. Unwedge on the Jetson as user `zoe`, against a checkout of the target
  (the refused run prints the exact sha; `ZPY` = the zoe-data service interpreter,
  `bash scripts/deploy/zoe_data_python.sh`):

      git -C /home/zoe/assistant worktree add --detach ~/.worktrees/voice-gate-deploy <target-sha>
      cp -n /home/zoe/assistant/services/zoe-data/.env ~/.worktrees/voice-gate-deploy/services/zoe-data/.env \
        && chmod 600 ~/.worktrees/voice-gate-deploy/services/zoe-data/.env
      flock /tmp/zoe-voice-harness.lock \
        $ZPY ~/.worktrees/voice-gate-deploy/scripts/maintenance/voice_regression_probe.py \
          --samples 20 --service-dir ~/.worktrees/voice-gate-deploy/services/zoe-data

  **The `.env` copy is not optional.** A fresh worktree has no `services/zoe-data/.env` (gitignored),
  and the explicit `--service-dir` bypasses the probe's fallback to the live env, so without it the
  probe prints `no .env in <dir> … skipping` and records `status: error` — never a pass. The copy is
  gitignored, so the worktree still records `dirty: false`; mode 600, never committed, removed with
  the worktree. Then **re-run the deploy workflow** (`gh run rerun <id>`) and `git worktree remove` it. If more
  pushes landed meanwhile, the next run's target is newer — probe THAT sha. The `flock` is mandatory —
  two concurrent Kokoro loads OOM the box. The right move is to produce the evidence **before**
  merging (below), not after CD blocks. Detail: [voice-pipeline.md](voice-pipeline.md).

### Landing a voice-path PR (the rule since 2026-09-28)

The deploy accepts the PR-head artifact only when the squash merge is **tree-identical** to that head
and is still the deploy's `target` — i.e. nothing merged after it before its deploy fetched `main`
(earlier undeployed merges are fine: an up-to-date head already contains them). So:

1. **Serialise.** Drop `--auto` on every other open PR before starting; nothing may merge between
   this PR's merge and its deploy (a second merge changes the target tree and the head-bound artifact
   stops matching). Bring the branch up to date (`gh pr update-branch`) **first** — every update is a
   new head, and needs a new probe UNLESS the evidence may be reused there (*Reusing replay evidence*
   below: the update brought in nothing voice-relevant). `land_voice_pr.sh` automates this step (2026-11-10, the *voice hold*
   in `docs/knowledge/landing-tooling.md`): it drops other PRs' `--auto` before update-branch and again
   before arming, holds the docs chain, and re-arms them bound to their same head when it exits.
2. **Probe the final head.** On the Jetson, in a clean worktree at the PR head sha, first copy the
   live env in (`cp -n /home/zoe/assistant/services/zoe-data/.env <worktree>/services/zoe-data/.env
   && chmod 600 <worktree>/services/zoe-data/.env` — without it the probe records an error, see
   above), then in the Kokoro-paused window, under `flock /tmp/zoe-voice-harness.lock`,
   with `--service-dir <worktree>/services/zoe-data`. The window: `systemctl --user stop kokoro-tts`, run the probe, then
   `systemctl --user start kokoro-tts`; afterwards `curl http://localhost:10201/health` must show `pipeline_loaded: true` AND `device: cuda`, and `/readyz`
   `dependencies.tts` must name the `kokoro-sidecar` provider (`tts.ok` alone is not enough: it also goes green on a legacy-mode espeak fallback or a CPU-mode Kokoro).
   The window frees ~2 GB; hold the other PRs (drop `auto-merge`) while a voice PR lands, or it goes behind again. The PR's `voice-gate` check re-runs green
   (`--expect-revision <head> --allow-reuse`).
3. **Nothing may overwrite the artifact** before the deploy reads it — it is a single shared slot
   (`~/.cache/zoe/voice_regression_last.json`): no other PR's probe, and not the night flow's
   voice-regression stage (it runs inside `zoe-night-window.service`, which pauses landings for its whole run; on a night the unit
   did not finish, the 04:00-04:55 slot is held for the separate regression-service path), which replays the LIVE checkout and replaces it.
4. **Merge** (squash, never `--admin`). The deploy log should read
   `voice-gate: OK — voice replay-gate PASS (… tree-identical to <merge-sha> …)`, or, when the evidence
   is for an earlier head of the PR, `… REUSED evidence for <probed> at <merge-sha>: N path(s) differ …`.
5. **If the deploy is refused** anyway (branch was behind, another merge landed, artifact
   overwritten), use the unwedge recipe above against the **merged** commit it names, then
   `gh run rerun <id>`. That is the `land_voice_pr` path: evidence produced after merge, for the
   merged code.

- The runner resets to the **gate-checked `$target`**, not a re-read `FETCH_HEAD` — a concurrent fetch
  on the shared `.git` could otherwise advance the tree to a commit pushed *after* the gate ran, a
  silent bypass. (Same fix as #1344 on the manual path.)

### Landing a panel-program PR (owner, 2026-11-15: "panel programs should be tested")

The panel's own voice programs (`scripts/setup/zoe_voice_*.py`, `zoe_enroll_flow.py`, the
`zoe-voice.service` unit, `panel_care.py`, `pi_voice_daemon_install.sh`, `pi-requirements.txt`)
are voice scope (`VOICE_PATH_WIDE_PATTERNS` in `scripts/maintenance/voice_gate_check.py`), so they land
through the voice lander with a replay, never through the docs chain on CI alone. The replay proves the
server side the panel talks to; the panel program itself is proven by its own tests in CI and then by
the deploy, which is a separate step on the Pi and goes in this order:

1. `python3 scripts/setup/panel_care.py deploy --dry-run` from a clean checkout of the merged `main`: read
   the plan (what the panel runs now, the files it would ship, the backup suffix).
2. Only then the real `python3 scripts/setup/panel_care.py deploy` (it restarts and verifies the daemon itself,
   and reverts on any failed check), then one spoken turn (wake word, a short command, a reply).
3. Rollback by hand is the deploy's own `.bak-<suffix>` copies: `docs/knowledge/panel-care.md`.

### Reusing replay evidence across a voice-free update (since 2026-11-11)

**The problem.** A voice PR's probe passes for head P; then any other PR merges, `strict` forces an
update, and the new head H no longer matches the evidence at any of the three places that read it — the
PR gate (`--expect-revision <head>`), the deploy gate (`--expect-tree-of <target>`) and the lander's arm
(`--match-head-commit <probed head>`). So a 20-30 min re-probe ran even when what came in from `main` was,
say, two zoe-auth files (#2402 after #2403).

**The rule.** Evidence for P may stand for H when the **tree** diff `P^{tree} -> H^{tree}` touches nothing
*voice-relevant for reuse*. One helper decides it, offline, for all three consumers:
`voice_gate_check.reusable_evidence(repo, P, H, require_ancestor=…)` behind the opt-in `--allow-reuse`
flag. The strict binding is always tried first; reuse only runs after it fails on an otherwise
attributable artifact, and every other check (status pass, freshness, current baseline, clean + verified
tree, VAD, per-clip) still applies. Each decision is logged: `voice-gate: evidence reuse ACCEPTED|REFUSED
— <why, with the changed paths>`.

| consumer | call | extra binding |
|---|---|---|
| PR gate (`voice-gate.yml` `replay-evidence`) | `--require --expect-revision <head> --allow-reuse` | P must be an ancestor of the head (evidence from THIS PR's history) |
| deploy gate (`deploy.yml`, `deploy_live.sh`) | `--diff prev..target --expect-tree-of <target> --allow-reuse` (feature-detected, like `--expect-tree-of`) | none beyond the tree rule: a squash never descends from the PR head, and the deploy binding was already tree-based |
| lander (`land_voice_pr.sh` → `landing_evidence_reusable`) | `--require --expect-revision <new head> --allow-reuse`, after checking the shared slot still records ITS probe | ancestor, as the PR gate; at most `ZOE_LANDING_REBIND_MAX` (3) rebinds per landing |

Anything uncertain refuses (= re-probe): P or H not a full sha or not resolvable in the repo (not fetched,
pruned); the artifact's recorded `revision.tree` missing or not equal to `P^{tree}`; ancestry unknowable
(shallow history); a diff that cannot be read or parsed; any **symlink** or **submodule** (gitlink) entry,
any type change or unknown status, an undecodable or unnormalised path. Renames are read with
`--no-renames`, so both the old and the new path are classified (a voice file renamed out, or anything
renamed in, refuses); deletions and mode changes are classified by path like edits. **The merge commit is
not trusted either**: the rule is about trees, so a change that only the update's merge commit carries
(an "evil merge") is in the diff like any other.

**What "voice-relevant for reuse" means, and why it is WIDER than `VOICE_PATH_PATTERNS`.** The patterns
decide which diffs need evidence at all (since 2026-11-11 they cover the whole closure, below). Reuse asks a
different question: *would a fresh probe of H measure anything the probe of P did not?* So it must be at
least as strict as everything the probe's measurement can depend on from the tree. Measured 2026-11-11
by a static AST walk of the probe's exercised path (seeds: `services/zoe-data/tests/replay_samples.py`,
the probe, `voice_clip_checks.py`, `scripts/perf/measure_voice.py`, `measure_cold_first_turn.py`,
`voice_vad.py`; every `import` anywhere in a file incl. function-level and `try`, literal
`import_module`/`__import__`, resolved the way each process resolves it, plus the seven
`spec_from_file_location` path-loads followed by hand):

- **448 files** in the closure; the old (now `VOICE_PATH_NARROW_PATTERNS`) set matched **28** of them. The other
  **420 were the gap**, closed 2026-11-11 (*Scope* below), among them modules that run on every voice turn: `voice_stt_stream.py` (the in-process Moonshine
  STT the replay uses), `stt_wake_strip.py`, `self_model.py` (a fast_tiers tier), `db_pool.py`,
  `recall_every_turn.py`, `persona_layer.py`, `live_voice_gate.py`, `session_status.py`,
  `named_guest_clips.py`.
- **438 of the 551 non-test zoe-data modules** are in it, plus runtime data files an AST walk cannot see
  (`lexicons_data/`, `voice_phrases.json`, `authority_table.json`, `models/`, …) and dynamic imports
  (`auth_handoff.py` `import_module(mod)`, `forget_redact.py` `__import__(mod)`). So the only defensible
  boundary is the **whole `services/zoe-data/` tree** (its `tests/` carved out, except
  `replay_samples.py`, which the patterns name).
- Path-loads out of zoe-data: `scripts/maintenance/harness_quiet.py` (probe, replay, cold stage),
  `scripts/maintenance/zoe_crash_loop_watch.py` (`kv_miss_alert.py`), `scripts/setup/zoe_speaker_resnet34.py`
  (`omi_diarize.py`); a subprocess: `scripts/night/jobs/glinerel_worker.py` (`night_extract.py`).
- **One `docs/` file is read at runtime**: `self_model.py` reads `docs/knowledge/flag-inventory.json` for
  flag defaults — contradicting the `VOICE_PATH_EXCLUDES` note that no docs/ file is. It is gitignored
  since 2026-11-10 (the deploy regenerates it with `tools/audit/flag_inventory.py`), so no diff carries it;
  reuse counts it and its generator.

So `reuse_relevance(path)` = `VOICE_PATH_PATTERNS` ∪ `REUSE_EXTRA_PREFIXES` (`services/zoe-data/` minus
its tests, `labs/flue-zoe-brain-2x/` and `services/zoe-core/` whole, `services/livekit/`, `scripts/lib|perf|
deploy|setup/`, `config/`) ∪ `REUSE_EXTRA_FILES` (the path-loads above, the flag inventory + generator,
`deploy.yml`, `deploy_live.sh`) ∪ **every dependency manifest, lockfile, Dockerfile, compose file, env file,
systemd unit/drop-in and model/weights file anywhere, in any ecosystem (go.mod, Cargo.toml, Gemfile, Gradle, conda, ...), plus the checkout-control files `.gitattributes` / `.gitmodules` / `.lfsconfig` (an EOL, filter or working-tree-encoding change alters a fresh checkout of an IDENTICAL blob, which a tree diff cannot see)** — except inside `REUSE_ISOLATED_SERVICE_DIRS`, which
today is only `services/zoe-auth/`. That exception is evidenced, not assumed: compose builds zoe-auth from
its own dir, its `requirements.txt` is read only by its own Dockerfile and its own CI job, zoe-data reaches
it only over HTTP (`auth.py` → `ZOE_AUTH_URL`), and the replay runs in-process as a fixed member id, so a
probe of H and of P would hit the same LIVE container. Add a directory there only with the same evidence.
**And then an ALLOWLIST** (Codex cross-review round 2: a catalogue of file kinds can never be complete -
`Package.swift`, `*.weights`, `MODULE.bazel` ...): a path no veto names is reusable over ONLY if it lies in
`REUSE_SAFE_PREFIXES` (`docs/`, `tests/`, `services/zoe-data/tests/`, `services/zoe-auth/`, `services/zoe-ui/`,
`.github/`, `scripts/maintenance|landing|night/`, `tools/`, `labs/`, `skills/`, agent configs) or is a root
`*.md` / a short list of root config files. Anything else - a new top-level dir, `scripts/voice/`, `modules/`,
`homeassistant/`, an unknown root file - is doubt, and refuses. The vetoes still apply inside allowlisted areas.
`tests/unit/test_voice_evidence_reuse_closure.py` recomputes the closure on every run and fails the
required `validate` lane if any file in it (or a new path-load) is not voice-relevant for reuse — the
closure is pinned, not remembered.

**Scope: every zoe-data change is replay-gated (owner decision 2026-11-11, supersedes "widen the REUSE set, do
not widen `VOICE_PATH_PATTERNS`").** `VOICE_PATH_PATTERNS` = `VOICE_PATH_NARROW_PATTERNS` (the curated set the
gate used to be) + `VOICE_PATH_WIDE_PATTERNS`: `services/zoe-data/*` minus `services/zoe-data/tests/*` and
`services/zoe-data/*.md` (carved out in `touched_voice_files`; `replay_samples.py` stays voice through the
narrow list), plus the closure files outside zoe-data (`scripts/lib/service_dir.py`,
`scripts/maintenance/harness_quiet.py` + `zoe_crash_loop_watch.py`, `scripts/night/jobs/glinerel_worker.py`,
`scripts/perf/measure_cold_first_turn.py`, `scripts/setup/zoe_speaker_resnet34.py`, `tools/audit/flag_inventory.py`,
`services/zoe-core/SOUL.md`). `test_voice_evidence_reuse_closure.py::test_the_closure_is_fully_covered_by_the_voice_path_patterns`
re-traces the closure each run and requires **zero** ungated files, so a new import out of the probe's roots fails
`validate` until gated. **Consequence: every PR that touches a zoe-data module is voice-path.** At PR time the
verdict is VOICE; `autoland.sh` queues it in `voice-pending.txt` and it lands through the voice loop
(`land_voice_pr.sh` probe, or evidence reuse when the later diff is voice-free); at deploy, a range with any zoe-data
non-test change needs a fresh passing artifact for that tree. Docs and test-only PRs are unaffected. The
classifiers (`autoland.sh`, `docs_merge_chain.sh`, `deploy.yml`, `deploy_live.sh`, the lander) all call
`voice_gate_check.py`, so none keeps its own list. **Greptile does NOT follow this widening:** `greptile-gate.yml`
mirrors only `VOICE_PATH_NARROW_PATTERNS` (drift-pinned), so a plain zoe-data PR is not Greptile-eligible on its
own. Remember the base-ref rule: the widening is in force for PRs and deploys after the one that carries it.

**Trust model (PR gate).** The PR is still DATA: the self-hosted job now also fetches the PR head's and the
probed commit's git OBJECTS (`git fetch --no-tags --no-write-fetch-head --depth=100` into
`refs/voice-gate/*`; the probed sha comes only from the checker's validated `--print-artifact-commit`).
They are read by the BASE checker with `git diff-tree --raw` (tree entries only — no blob is read, no
textconv or external diff can run) and `git merge-base --is-ancestor`; nothing is checked out, merged,
built or executed, and a fetch runs no hook. A failed fetch leaves a commit unresolvable, which refuses.
Pinned by `test_voice_gate_reuse_reads_pr_objects_as_data_only` in `tests/unit/test_required_gate_workflows.py`.
The deploy gate and the lander read the box's own `/home/zoe/assistant` object store (the probe worktree
is created from it, so P is there). The rule itself takes effect the usual way: the PR gate reads the
BASE's checker (in force for PRs opened after this merges); the deploy gate runs the LIVE checker at
`prev`, so the first deploy carrying this change still uses the strict binding.

**Residuals, stated.** (1) A static closure cannot see a subprocess-run script or a data file read through
a computed path; the directory-level roots cover zoe-data, the brain lanes and the deploy/venv scripts,
and anything else would have to be added by hand. (2) As with every pattern edit, the rule a PR is judged
by is the base's: a PR that widens the reuse set is not protected by its own widening. (3) Reuse is
evidence-equivalence, not more: the probe still measures the LIVE brain sidecar and STT over HTTP and
never installs a dependency, so what an artifact proves is unchanged by reusing it. (4) The probe's
worktree has no `flag-inventory.json` (gitignored), so `self_model.py` runs its no-inventory fallbacks
inside every replay — a probe-fidelity gap, also in open-problems.

Tests (all `ci_safe`, synthetic temp repos): `tests/unit/test_voice_evidence_reuse.py` (accept the pure
non-voice update; refuse each of: voice file, manifests/lockfile/Dockerfile/compose/env/unit/model,
rename out, rename in, delete, mode change, new file in a voice dir, closure module outside the patterns,
the flag-inventory generator, symlink, submodule, type change, undecodable path, unresolvable P, dirty or
unverified probe, failed/skipped probe, stale, baseline drift, recorded-tree mismatch, an unrelated PR's
evidence, a rebased PR, an evil merge — each with a monkeypatched negative control),
`test_voice_evidence_reuse_closure.py`, `test_deploy_voice_gate_binding.py` (the real deploy.yml snippet,
reuse accepted/refused, bootstrap feature-detection) and `test_landing_evidence_reuse.py` (the real
post-probe section of `land_voice_pr.sh`: rebind + arm at the updated head, refuse a voice update,
overwritten artifact slot, rebind cap).

### Manual deploy + the shared lock

`scripts/maintenance/deploy_live.sh` is the blessed **manual** path (fetch main → voice-gate → `merge
--ff-only` → restart → health/rollback). It **double-drives the same `.git`/worktree** as the CD
runner. Both fetch+advance `main` on a merge event, so without coordination they lose the ref-lock race
and the manual path aborts mid-op. Both now take a shared **`flock /tmp/zoe-deploy.lock`** (runner: its
pull/reset step; script: across its whole mutating section) so they take turns instead of colliding.
The `production` concurrency group does **not** cover this — it only serializes runner-vs-runner.

**Lock scope is deliberately the git tree mutation, not the whole deploy.** The runner holds the lock
only across its pull/reset step (the tree mutation that caused the ref-lock abort), then releases it
before its migrate/restart steps — wrapping the whole multi-step job would mean restructuring the
production CD workflow, which is out of scope. Edge case for operators: if you run `deploy_live.sh` by
hand at the exact moment a merge is auto-deploying, the manual path can win the lock in the gap after
the runner's reset and restart `zoe-data` while the runner is also restarting it — worst case is one
redundant restart and a brief, self-correcting rollback on the manual path (both converge to the same
`main` SHA, so nothing diverges). Prefer **either** the manual path **or** letting CD run, not both at
once. A full-span lock (or an autostash before the runner's `reset --hard`) is a possible follow-up.

`deploy_live.sh`'s pre-pull gate blocks only on **uncommitted TRACKED** changes (a fast-forward would
clobber them); untracked runtime artifacts on the live tree (`data/chroma/`, `data/music-assistant/`
sidecars, HACS, …) do **not** block and are gitignored. The runner's `reset --hard` intentionally has
**no** clean-tree refuse — CD overwrites the tree to match `main` by contract.

### Landings and the night window (rationale; the rule is binding in scripts/AGENTS.md)

The rule itself lives in [scripts/AGENTS.md](../../scripts/AGENTS.md) ("Brain-window quiet hours"), and is a
**measured pause**, not a fixed blackout (owner decision 2026-10-19, replacing the 01:50-04:55 span of 2026-10-13):

- the night is ONE flow run by one unit, `zoe-night-window.service` (timer 02:00): pre-sleep stages (training prep,
  backup, memory export), Zoe asleep from about 02:20 until 03:55 at the latest, then the awake stages (router finish,
  voice regression, code-tool restart, off-box backup, backup verify) inside the same unit until 05:50 at the latest
  ([night-flow-plan-2026-12-01.md](night-flow-plan-2026-12-01.md));
- voice landings and harnesses (including `land_voice_pr.sh`) do not START from 01:55 until tonight's unit has
  finished (fallback: paused until 03:30 if the unit never ran); the pause is released the moment the unit goes
  inactive, not at a fixed time. The fixed 04:00-04:55 slot (the replay owns the single voice-gate artifact slot) is
  held ONLY on a night the unit did not finish, for the old separate regression-service path;
- deploys (merges that trigger `deploy.yml`) pause from 01:55 until the unit has finished (same 03:30 fallback);
  `deploy.yml` itself waits while the unit is active or the window marker exists, bounded at 250 minutes, and treats an
  unreadable unit state as active;
- agent test runs pause while the night window or `zoe-backup.service` is active;
- any work at all pauses while `zoe-night-window.service` is active;
- one-night override (2026-11-28): `~/.zoe/agent-tools/night-skip`, written after midnight with that day's date (`date +%F`),
  lifts the 01:55 fall-backs and that night's 01:50 deadline, only while `zoe-night-window.timer` is inactive (the 04:00-04:55 slot held on a night the unit did not finish still holds).
  Per night only, never a running window; meant for a night whose window was cancelled, so it costs that night's 12B jobs and backup;
- unchanged: nothing may hold `/tmp/zoe-brain-window.lock` or be a live lander past the window's 20-min busy grace,
  i.e. gone before the pre-sleep stops. The lander enforces this itself against `night_busy.sh deadline` (the next 01:50):
  gate first, every wait deadline-bounded, no probe start with under 25 min left, lock held only for the probe, post-probe
  CI wait bounded. The window waits for a held lock instead of refusing, and retries at 03:05 / 03:15 only after a refused start (see
  [night-window.md](night-window.md) section 16).
  The lander takes its night gate and that deadline from ONE call (`night_busy.sh voice-deadline`, one clock reading, 2026-12-07): asked in two
  calls, "may run" at 01:54:59 could be followed a second later by tomorrow's deadline, a day of budget across tonight's window.

The operator-local gate that landers consult is `~/.zoe/agent-tools/night_busy.sh voice|deploy|test` (exit 0 =
pause, 1 = may run). This section keeps the why.

**The measurement.** `zoe-night-window.service` was observed 2026-10-12 to 2026-10-18 (when it started at 02:50 and
finished between 02:52 and 03:10 every night - roughly 15 minutes, not the "about an hour, over by 03:55" the
2026-10-13 span was sized for). The owner asked "doesn't the night brain only take like 15 minutes", and the answer
was yes, so the pause tracks the unit (active-state check, and `ExecMainExitTimestamp` after 01:55 means tonight's
has finished) with a 03:30 fallback instead of idling the box for a fixed span.

The 12B night window (`scripts/night/night_window.py`, timer 02:00 +0-2 min - pre-sleep stages first, sleep at about 02:20; see [night-window.md](night-window.md))
takes the **brain**. On 2026-10-13 a lander that was sleeping (waiting, but still a live `land_voice_pr.sh`
process) when the window reached its stops made the window wait and then refuse, and the 12B night was lost. That incident is why a voice
lander must not start from 01:55 (a lander holds the brain-window lock for up to ~45 min) and why a deploy, whose
`zoe-data` restart collides with the pre-sleep stages and the window's stops, pauses from 01:55. The 04:00-04:55 voice pause is the
old separate regression-service slot, held only on a night the unit did not finish.

What the window does about it (read-only facts, pinned by `tests/unit/test_night_window_landing_contract.py`):

- the brain-window lock held: **refuse at once**, nothing stopped (`probe_lock` in preflight).
- a live lander (anchored `pgrep -f`, the same patterns as the bake-off, interpreter path free), a samantha
  bar or a voice probe, or `/tmp/zoe-voice-harness.lock` held, or a panel voice turn in the last 10 minutes:
  **wait**, polling every 60 s, up to `NIGHT_QUIET_WAIT_MIN` (30 min), then refuse. A running nightly timer job
  waits up to 20 min first. After taking the lock it checks the same things once more.

## Protected `main` — the merge gates (re-tiered 2026-07-31)

**The required gate is DETERMINISTIC and locally runnable.** Anything judgement-shaped —
an LLM reading a diff — is advisory. Rationale, tiering and worker routing:
[`AGENTS.md`](../../AGENTS.md) "Review pipeline".

- `strict = true` — a PR must be **up to date with `main`** to merge (it can sit **BEHIND** if `main`
  races ahead; clear with update-branch / re-run).
- Required status checks: **`validate`**, **`secret-scan`**. That is the whole list.
  - The GitGuardian App check is informational — the first-party `secret-scan` job replaced
    it as required so an App outage cannot freeze `main`.
  - **`voice-gate` is INFORMATIONAL, not required** (descoped 2026-07-31 — see below). It
    runs on every PR, fails closed, and publishes a visible `voice-gate` check on the PR
    head. Red must be heeded; it does not branch-protection-block on its own.
  - **`Greptile Review` was DEMOTED from required to advisory on 2026-07-31.** It was a
    required status check from 2026-07-27 until then. It came off the required path because
    a non-deterministic third-party service we do not control must not be able to freeze
    `main` — the same reasoning that moved secret scanning from the GitGuardian App to the
    first-party `secret-scan` job. Greptile still runs and still posts its review; nothing
    about its findings changed, only whether they hold the merge button.
- `required_conversation_resolution = true` — **every review thread must be resolved**, not just replied to.
- `0` required human approvals → green checks + resolved threads = mergeable; repo `allow_auto_merge = true`.
- **Never** `--admin` / `--force` (no bypassing protection). Merge with `gh pr merge <n> --squash --auto`.

### A required context that does not REPORT blocks forever

GitHub waits on a required context indefinitely — there is no timeout — and `enforce_admins
= true` means the owner cannot merge past it either. Three ways to create that state, all
of which have bitten this repo or were one step away from it:

- adding a context to branch protection **before** the workflow producing it is on `main`;
- a `paths:` filter on a required workflow (it simply does not report on unmatched PRs);
- a job-level `if:` without `always()` on the job carrying the required name.

`tests/unit/test_required_gate_workflows.py` asserts against all three.

The inverse matters for **auto-merge**: a required context that has not yet reported does
not hold the merge. Measured on #1587 — the PR merged 3 seconds before its review check
started, which then concluded `failure` on code already on `main`. "Green" means "every
required context has REPORTED success"; a missing context is not the same as a red one.

### The gate's own trust model (why `voice-gate` is `pull_request_target`)

A `pull_request`-triggered workflow runs **the workflow file from the PR head**. For a workflow
that produces a REQUIRED context that is a self-referential hole: the PR authors the check that
gates it. A PR could delete the fork gate, repoint the "trusted" checkout at its own head, or make
the verdict `exit 0` — and for `voice-gate` the second of those means **arbitrary code execution on
the Jetson**, which also runs the live voice brain.

`voice-gate.yml` and `break-glass.yml` therefore both trigger on **`pull_request_target`**, which
reads the definition from the base ref. The PR under review cannot rewrite either one.

`pull_request_target` is dangerous by default — it runs with a write token and repository secrets —
and is safe here for exactly one reason: **neither workflow ever checks out or executes a byte the
PR author controls.** Every checkout pins `base.sha`; the PR enters only as an API-supplied
changed-file list and a 40-hex head sha. Adding a step that fetches the head ref, runs an install,
or executes a script from the PR tree converts this trigger into RCE with a write token.
`tests/unit/test_required_gate_workflows.py` asserts all of it: base-pinned checkouts,
`persist-credentials: false`, the fork gate, and that only these two workflows hold `checks: write`.

Because a `pull_request_target` run is associated with the **base** commit, the verdict cannot be a
job named `voice-gate` (it would report on the wrong SHA and the PR would wait forever). The
`verdict` job publishes a check run explicitly named `voice-gate` against `pull_request.head.sha`.

**What this trust model does and does not cover.** It protects the *self-hosted execution*
and the *honesty of the published result*: a PR cannot run its own code on the Jetson, and
cannot rewrite the verdict that gets published about it. It does NOT make the published check
unforgeable — any workflow job named `voice-gate` publishes a check of that name. That is
precisely why `voice-gate` is informational rather than required; see *Why `voice-gate` is not
a required context* below. A forged green `voice-gate` on an informational check buys an
attacker nothing except a misleading badge, and the deploy gate still refuses the change.

Three things bound the remaining exposure, in order of how much they actually do:

1. **`Require approval for all external contributors`** (repo setting; see below). A PR cannot
   disable it, and it stops fork workflows running at all until a maintainer approves. This is
   the real control for the self-hosted-runner exposure.
2. **Mandatory multi-agent review of every workflow change.** A `.github/workflows/**` diff is
   highly visible and is exactly what the cross-vendor review step exists to catch. This is
   process, not enforcement — treat it as such.
3. **The solo-owner threat model.** PRs come from the owner and trusted agents. This is the
   assumption everything above is proportionate to, and it is the assumption that would have to
   be revisited first if the repo ever accepted untrusted external contributions.

**Known residual, not closed:** a malicious edit to `voice-gate.yml` itself still lands if it
is MERGED (it cannot affect the PR that carries it, since the definition comes from the base
ref). That is a review problem, not a workflow one.

**The native GitHub settings that harden this further:**

- `Settings → Actions → General → Fork pull request workflows from outside collaborators →`
  **`Require approval for all external contributors`** — a maintainer must approve before ANY
  workflow runs for a fork PR. This is repo configuration, not workflow content, so a PR cannot
  disable it. It is the real control for the self-hosted-runner exposure; the `voice-gate-approved`
  label gate in the workflow is defence in depth on top of it, not a substitute.
- Branch protection **`Require review from Code Owners`** plus a `CODEOWNERS` entry for
  `/.github/**`, which forces a second party to approve any workflow change. This does not bite
  today (`required_approving_review_count` is 0 on a solo-owner repo) and turning it on would mean
  no PR can ever merge without a second human — which is why it is documented rather than enabled.

Running a self-hosted runner for a PUBLIC repo is something GitHub explicitly warns against. The
combination that makes it acceptable here is: trusted code only, fork PRs gated, and the external-
contributor approval setting above.

### Break-glass — recovery from a required-check outage

On 2026-07-27 a repo-wide Copilot outage deadlocked every open PR, including the one
carrying the fix. `.github/workflows/break-glass.yml` is the in-band escape:

1. Apply the **`break-glass`** label to the PR (create it once: `gh label create break-glass
   -d "audited admin override of a stuck required context"`), or run the workflow manually
   with a PR number and a reason.
2. It verifies the actor is a repo **admin** via the API — `write` (enough to apply a
   label) is deliberately not enough. A non-admin's label is stripped and refused.
3. It force-publishes the required contexts that are not already green, each carrying an
   output naming the override, the actor and the context's real state.
4. It posts a permanent audit comment and **removes the label**. The override is
   single-use and bound to that head commit; a new push re-blocks normally.

**What it actually overrides — stated plainly.** It cannot distinguish "the check never
reported because the vendor is down" from "the check ran and said no". **Any non-green
required context is forced, including a genuinely FAILING one.** `secret-scan` is in the
covered set, so this **can override a real secret-scan failure** and merge a commit the
scanner flagged. That is a deliberate, audited, owner-emergency capability: excluding
`secret-scan` would recreate the permanent freeze whenever GitGuardian is the thing that
is down, which is the failure this exists to fix. The audit comment records each context's
real state, so a forced `failure` is permanently distinguishable from a forced `missing`.

It does **not** bypass `required_conversation_resolution` — unresolved threads still block,
deliberately, because an outage cannot make a thread unresolvable. It also cannot force-push,
merge, or alter branch protection; it only publishes check runs through the normal API. The
intended use is an OUTAGE; using it on a genuinely red check is a decision to merge known-bad
code, permanently attributable to whoever did it.

### Cutover: nothing to change in branch protection

**The required set is already `validate` + `secret-scan` and stays that way.** `voice-gate`
is informational, so there is no context to add and no `gh api` call to run. The whole
post-merge step is creating the break-glass label:

```bash
gh label create break-glass -d "audited admin override of a stuck required context" -c B60205
```

If you want to confirm the required set is what this doc claims:

```bash
gh api repos/jason-easyazz/zoe-ai-assistant/branches/main/protection/required_status_checks \
  --jq '{strict, contexts}'
```

(An earlier draft of this work planned to add `voice-gate` here. That plan is withdrawn —
see *Why `voice-gate` is not a required context* below. If you are following an old runbook
or PR description that says to add it, do not.)

### Why `voice-gate` is not a required context

**A name-only required context cannot authenticate its PRODUCER.** Branch protection's legacy
`contexts` form matches purely by name, and GitHub publishes a check run for every workflow
job automatically — no `checks: write` needed. So if `voice-gate` were required, a PR could
satisfy it by adding any workflow with a job named `voice-gate`, on its own head, before
merge.

**A code-scanning guard against that is an arms race, and we lost the first round.** A guard
in the base-owned verdict job scanned the PR's changed workflow files for a competing
`voice-gate` producer. It keyed on a two-space-indented job id and was bypassed with **four
spaces**. Every fix in that direction is a new regex against an attacker with a YAML parser;
the guard is gone, along with the requirement that made it necessary.

**The requirement was never where voice enforcement lived.** What actually stops an unproven
voice change:

1. **The post-merge deploy gate — the real block.** `deploy.yml` refuses to
   advance the live tree when the incoming diff touches the voice path without a fresh
   passing artifact for the tree being deployed (`--expect-tree-of`, since 2026-09-28). It is fail-closed, it runs on the box, and nothing in a PR can influence
   it. This is the control that matters.
2. **The visible PR-time result**, plus mandatory multi-agent review of the diff and
   `required_conversation_resolution`. A red `voice-gate` is unmissable on the PR and is meant
   to be heeded; it is enforced by review discipline, not by branch protection.

Note the cost of the descope, honestly: the "green main that will not deploy" gap is narrowed
rather than closed. A voice PR can still merge red and then be refused at deploy — the
difference is that now you were *told* before merging.

**The proper fix, deferred.** Authenticate the producer instead of its name:

- **Repository RULESETS → required workflows.** These authenticate by workflow **PATH**, not
  by check name, which is exactly the property missing here — and it is a settings change with
  no code to maintain and no regex to lose. This is the preferred path.
- **A dedicated GitHub App** publishing the context, with branch protection pinning the
  required context to its `app_id`.

Adopt either **only if this repo starts taking untrusted external contributors** — that is the
trigger condition, not a vague someday. Note that app-pinning also conflicts with break-glass
(a pinned context cannot be substituted by the Actions token), so that trade would have to be
re-decided at the same time.

**Still true of `validate` and `secret-scan`:** they are produced by `pull_request`-triggered
jobs, so a PR can weaken them in its own run. That is the general "a PR supplies its own CI"
property, covered by the same review discipline, and it is the reason the required set is kept
small and boring rather than clever.

## Greptile / greploop gotchas

Greptile is **advisory** as of 2026-07-31 — it no longer gates a merge, so none of these
stall a PR any more. They still decide whether you get the advisory review you paid for.

- **Greptile silently SKIPS large PRs** (>~50 files) and ignores `docs/archive/**`. The credit
  is spent and no review exists → **keep PRs small** (use `/split-to-prs` when a branch grows).
  `greptile-gate.yml` bounds re-summons at 3 per head and then says so, loudly, once.
- **Resolve threads via GraphQL `resolveReviewThread`** — replying to a Greptile comment does NOT
  satisfy `required_conversation_resolution`; the thread must be marked resolved. This one DOES
  still block a merge: thread resolution is required regardless of who opened the thread.
- **Verify a merge via REST, not GraphQL.** On this host the GraphQL `pr view` is unreliable (phantom
  merged states / SHAs). Trust `gh api repos/:owner/:repo/pulls/N --jq .merged` and the commits on
  `main`.
- **A green `Greptile Review` check ≠ threads resolved.** Greptile's *status check* can pass while
  review *threads* are still open; `required_conversation_resolution` is the gate that actually
  enforces "5/5 + every comment sorted." Always check unresolved-thread count, not just the check.

## Strict-mode cascade — draining a batch of ready PRs

With `strict = true` only **one** PR can be up-to-date at a time, so a batch of green PRs drains
**serially**, not in parallel:

- The instant one PR merges, every other open PR goes **BEHIND** and must be branch-updated
  (`gh pr update-branch <n>`) before it can merge. Cascade: nudge **one** PR per merge.
- **Each branch-update re-runs all required checks.** It also re-triggers Greptile on any PR
  still carrying the `greptile` label, which frequently posts **new** threads — so updating a
  "clean" PR can un-clean it (the *re-review treadmill*). Since Greptile became advisory
  (2026-07-31) this is a cost and thread-resolution concern, not a merge blocker: only PRs you
  deliberately labelled for the advisory pass are affected. Still don't mass-update the batch.
- Branch-update re-review findings are usually **real** (the new commit pulls in others' merged
  changes): fix-if-real / reply+resolve-if-addressed — don't just re-update and hope. Note the
  resulting THREADS still block, because `required_conversation_resolution` applies to every
  thread regardless of who opened it.
- **Arm auto-merge** so a PR self-merges the moment it's green + resolved + current:
  `gh pr merge <n> --squash --auto --delete-branch`. This is **not** a bypass — GitHub still holds it
  until every gate passes; it just removes the manual click.
- The purpose-built fix for this serial churn WOULD BE a **GitHub merge queue**, but it is
  **not available to this repo** (org-owned repos only; verdict 2026-07-27, see
  merge-queue-switch.md) — serialisation stays the answer.

## GitGuardian: secrets live in branch *history*

- GitGuardian scans the **whole branch history**, so a fake/test credential added in an *intermediate*
  commit fails the check **even when the head tree is clean**. Squash-at-merge does **not** help — the
  check runs pre-merge on the branch as-is.
- Force-pushing to rewrite that history is blocked by the blast-radius guard (workers *and*
  orchestrator alike).
- **Workaround (no force-push):** make a fresh single squashed commit of the final state, push it to a
  **new** branch (a normal create), open a **replacement PR**, and close the old one. Identical final
  diff, clean history → GitGuardian passes. (Used for the panel-authz and auth-limiter PRs.)
- **Carry the review state forward.** A replacement PR starts with a blank slate — the old PR's resolved
  threads, unresolved findings, and approvals do **not** transfer. Before closing the original, copy any
  still-open review findings into the new PR (or re-run the cross-review against the final diff) so a
  fix doesn't silently drop prior review context. Cross-link the old and new PR numbers.

## CI test discovery — `validate.yml` runs an ENUMERATED list

- **The required `validate` is SHARDED (2026-11-10)**: the slow `ci_safe` lanes run as parallel matrix jobs
  (`zoe-data-shard` ×4, `unit-shard` ×2; `tools/ci/pytest_shard_ledger.py` cuts contiguous, time-weighted slices
  of the same ordered collection from the per-file `tools/ci/shard_weights.json`), and the job named `validate` is an aggregator: `needs:` every gate job,
  `if: always()`, red unless every result is exactly `success` (failed, cancelled and skipped are all red),
  and it verifies the shard ledgers (`tools/ci/shard_ledger.py`) partition the `collect` job's full selection
  — a test dropped or duplicated by the split fails the gate. Shards stay marker-based: nothing lists files.
  Changing a shard count means the matrix list, `--shard-count` and the aggregator's `--expect-shards` together
  (`tests/unit/test_ci_instrument_honesty.py` pins that they agree). Every shard prints its slowest tests
  (`--durations=50 --durations-min=1.0`) and records per-test durations in its ledger artifact; when shards drift
  uneven, refresh the weights from a run's ledgers: download the `shard-ledger-*` artifacts, then
  `python3 tools/ci/shard_ledger.py weights --out tools/ci/shard_weights.json <ledger>.json…` (by hand, never per PR).
- **The Python 3.12 lane is split the same way (2027-01-02), and is still NOT a required context.** `zoe-data-py312-shard`
  ×4 runs the required zoe-data shards' exact command on 3.12 (the live interpreter) with
  `services/zoe-data/requirements-py312.txt` installed (the required shards keep the slim list), and logs the key versions; the job named `zoe-data-py312` is its
  one verdict: `if: always()`, red unless the shards succeeded and their ledgers partition a full selection it collects on
  3.12 itself. Unsharded it had grown to 35-41 min against a 40 min step and timed out on most runs with no failing test.
  `max-parallel: 2` keeps it from taking four runners off the required shards when the account's parallel-job limit binds,
  so the verdict lands after two rounds of shards. Its artifacts are `py312-shard-ledger-*`, outside `validate`'s
  `shard-ledger-*` download. Change its shard count together with `zoe-data-shard`'s.

- **Lab tests in `validate` (2026-11-15):** the Zoe OS kernel suite (`labs/zoe-os/tests`, ~510 tests, ~55 s on the Jetson) is selected by the `ci_safe` marker its `conftest.py` applies and by its path being listed beside `tests/unit` in the unit shards and the `collect` job, so the shard ledger counts it in the `tests/unit` lane exactly once. Its weights live in `shard_weights.json`. Skipped, not dropped: the second-OS-user tests (need root). Not yet in CI: the `brain-lab-app` Node test.
- Parts of `validate.yml` run an **explicit, enumerated list of test files**, not pytest
  path-discovery. A new `tests/**` file **silently does not run in CI** unless its lane picks it up —
  so a brand-new regression test can "pass" by never executing.
- Lanes that are already enumeration-free: `services/zoe-data/tests` + repo-root `tests/unit`
  (marker-based, `-m ci_safe`) and `services/zoe-auth/tests` (full-directory run since P-F5 — the old
  4-file list silently dropped `test_oidc_login`/`test_rbac`/`test_security`). Elsewhere,
  **whenever you add a test file, add it to `validate.yml`'s test list** and confirm it actually runs
  in the CI job. Greptile flags this repeatedly; don't rely on that as the backstop.

## Merge queue (VERDICT 2026-07-27: unavailable — org-owned repos only)

**Resolved:** GitHub gates merge queues to organization-owned repositories; this repo is
personal, so the queue cannot be enabled by any setting we control. Full analysis,
org-transfer trade-offs and the executed secret-scan contexts swap:
[`merge-queue-switch.md`](merge-queue-switch.md). The prerequisites below are kept as the
historical record of what enabling WOULD take after an org transfer.

A merge queue would drain a clean batch without the serial branch-update treadmill (it rebases, tests,
and merges each PR in order automatically). **Hard prerequisites — without them it stalls every queued
PR forever:**

- Repo must be on a **GitHub Team/Enterprise** plan (the option is absent on Free/personal).
- Required checks must run on the **`merge_group`** event — add `on: merge_group:` to `validate.yml`;
  the queue evaluates checks on a temporary `gh-readonly-queue/...` ref.
- Every REQUIRED check must report on `merge_group`. The required set is `validate` + `secret-scan`,
  and both already carry `on: merge_group:`. **`voice-gate` is INFORMATIONAL, not required, so it is
  NOT a queue prerequisite** — the queue does not wait on it and it needs no `merge_group` path. (Its
  context is published against `pull_request.head.sha`; a merge_group event has no pull request, but
  since nothing gates on `voice-gate`, that is harmless rather than a stall.)
  **Greptile is no longer a factor here:** it was demoted to advisory on 2026-07-31, so a queue can
  never wait on a `Greptile Review` status that never arrives. Removing that dependency is one of
  the things the re-tiering bought.
- Changing branch protection / enabling the queue is an `enforce_admins`-protected operator action;
  agents prepare the `merge_group` CI wiring, the human flips the setting.

## Worktree hygiene

- Work in a **dedicated git worktree** (`~/.worktrees/<slug>`), branch off fresh `origin/main`. Never
  switch the live checkout (`/home/zoe/assistant`) to a feature branch for agent work.
- **One checkout-driver at a time.** Never run a background PR-merge/greploop driver (which does
  `git checkout`/`reset`) against the same working tree you're editing — it has silently wiped
  uncommitted work. Commit first, or isolate in a separate worktree.
- Branches die at merge (`delete_branch_on_merge`); merged task worktrees are auto-reclaimed.

## Restore: flue-zoe-telegram crash-loop from a tracked `node_modules` symlink (2026-11-06)

Symptom: `flue-zoe-telegram.service` crash-loops with `ERR_MODULE_NOT_FOUND @flue/runtime`. Cause: #2251 tracked
`labs/flue-zoe-telegram-2x/node_modules` as a symlink to its own live path (a worktree test trick); deploy checked it
out over the real dir. Fixed by untracking it, ignoring `node_modules` (no trailing slash — `node_modules/` never
matched a symlink) and `tests/unit/test_no_tracked_symlinks.py`. After the fix deploys, on the box:

    cd /home/zoe/assistant/labs/flue-zoe-telegram-2x
    [ -L node_modules ] && rm node_modules      # only if it is a symlink
    npm ci --omit=dev
    systemctl --user restart flue-zoe-telegram

Never commit a worktree's `node_modules` symlink; the guard test fails any tracked symlink into `/home/` or any tracked `node_modules`.

## Docs-only CI fast path (2026-12-06)

`validate.yml` starts with a `changes` job (`tools/ci/changed_scope.py`). On a pull request whose every changed path is a plain docs markdown file - `.md` under `docs/` or at the repo root, not `AGENTS.md`/`CLAUDE.md`, not under `docs/research/` (a test scans it), and whose file name no test or tool mentions (`git grep -F` over the non-markdown tracked files) - the heavy lanes (`zoe-auth`, the zoe-data and tests/unit shards, `collect`, and the informational `zoe-data-py312-shard` / `zoe-data-py312`) skip their install and test STEPS. The jobs still run and conclude `success` in seconds, so `validate`'s rule "every needed job must SUCCEED, skipped is red" is unchanged; `validate` only skips the shard-ledger proof (no shard ran, nothing to partition). Still run on a docs PR: `checks` (validate_structure, critical files, actionlint, Alembic), a household-data canary step in `checks` (the shards that normally carry it are skipped; same missing-key policy as `tests/unit/test_privacy_canary.py`), `secret-scan`, and the verdict. Fails closed: a push, a merge_group event, a checkout that is not a merge commit (diffed locally, never read from the API), an empty list, 2900+ files or any doubt is `docs_only=false` = every lane runs, exactly as before. Pinned by `tests/unit/test_ci_docs_only_fast_path.py`. To switch it off, make the `changes` step print `docs_only=false` (or delete the `needs: [changes]` gating) - nothing else depends on it.
