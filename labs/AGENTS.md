# labs — lab-only experiments & spikes

## Purpose

Throwaway-grade experiments and de-risking spikes that must run **isolated from
the Zoe runtime**. Most of `labs/` is never imported, built, or executed by any
production service, Docker image, or CI job — lab work proves (or kills) an idea
before any prod migration, per the Samantha guardrail: **lab-prove before prod**.

**Two lab directories are NOT lab-only: they are live production services.**
`flue-zoe-brain-2x/` is the voice brain sidecar (:3579, `flue-zoe-brain-2x.service`,
Pi on the Gemma 4 E4B+MTP rock) and `flue-zoe-telegram-2x/` is the Telegram bot
(:3582, `flue-zoe-telegram.service`). Both are auto-deployed on any diff (see
Forbidden). Treat edits there as production edits; they are lab-hosted until the
architecture deep-dive task B1 promotes them to `services/`.

## Ownership

Owned by whoever is running the spike. Each spike lives in its own subdirectory
with its own README/RUNBOOK and is self-contained.

## Forbidden

- Do **not** wire any lab code into the live voice path, `zoe-data`, a systemd
  unit, a Docker image, or CI. Labs run as hand-started processes only.
  (Deliberate exceptions, each an **operator opt-in** user-unit *template* that is
  never auto-installed or auto-enabled:
  `flue-zoe-brain-2x/` → `scripts/setup/systemd/flue-zoe-brain-2x.service` (port 3579);
  production reaches the sidecar only through zoe-data's `ZOE_BRAIN_BACKEND=flue`
  seam. The **shipped repo default is OFF** (`core` = `services/zoe-core`), but the
  seam is production-reachable and **this deployment has it live** (cut over to 2.x
  2026-08-09; the 1.x `flue-zoe-brain/` sidecar on :3578 was retired 2026-08-10) —
  so `flue-zoe-brain-2x/` is lab-hosted yet production-reachable, not "never live".
  That seam is CONFIGURED LANE SELECTION, not runtime failover: while this sidecar
  is down every brain turn fails with zoe-data's canned sentinel rather than
  falling through to `core` (failover behind `ZOE_BRAIN_FAILOVER`, default off —
  see `services/zoe-data/AGENTS.md`). Treat a stopped `flue-zoe-brain-2x` as a live
  outage, not a graceful degrade;
  `flue-zoe-telegram-2x/` → `scripts/setup/systemd/flue-zoe-telegram.service` (the
  long-poll Telegram bot; the operator installs it with their own bot token) plus
  its supervisor `scripts/setup/systemd/flue-zoe-telegram-watchdog.{service,timer}`
  (polls the bot's `GET /health` once a minute and restarts it when the poll loop
  has died but the process is still alive — the recovery the app's 503 health
  signal was designed for; also operator opt-in, never auto-enabled);
  `flue-executor/` → `scripts/setup/systemd/flue-executor.service` (the
  supervised single-lane consumer of Multica's real `agent_task_queue`, Phase 2
  of the executor migration). Operator opt-in, never auto-enabled, and gated
  THREE ways until deliberately lifted: it idles while the dispatch kill switch
  `~/.zoe/multica_dispatch_paused` exists, `ZOE_EXECUTOR_DISPATCH` defaults to
  `dry` (poll + log, mutate nothing), and it claims at most one task at a time.
  `self-heal/` -> `labs/self-heal/systemd/zoe-self-heal.{service,timer}` (the self-heal
  loop; templates kept under the lab, never installed by any script; dispatch defaults to
  `dry`, it idles while `~/.zoe/self_heal_paused` exists, and its GitHub landing only ever
  opens DRAFT PRs).
  `zoe-os/` -> `scripts/setup/systemd/zoe-os-shadow-kernel.service` (the Zoe OS SHADOW kernel, `labs/zoe-os/shadow_daemon.py`: a long-running
  stdlib process that records every real list add beside the live path in its OWN store under `~/.zoe/os-shadow/`; never authoritative, owner
  opt-in, never auto-installed or auto-enabled, and inert until `ZOE_OS_LIST_SHADOW=shadow` is also set for zoe-data. zoe-data reaches it ONLY over
  its Unix socket (`services/zoe-data/os_shadow.py`, no import from `labs/`); contract `docs/knowledge/zoe-os-list-shadow.md`).
  `speed-loop/` -> `labs/speed-loop/speed-loop.{service,timer}` (the guarded response-speed lab window; user-unit templates kept under the
  lab, never installed by any script, owner opt-in and never auto-enabled; the timer only proposes weekday windows mirrored from `windows.json`,
  and the service runs `run_window.sh` once per window under the declared limits in `labs/speed-loop/AGENTS.md`).
  No other lab may ship a unit without amending this contract.)
- ⚠ **`labs/flue-zoe-brain-2x/` AND `labs/flue-zoe-telegram-2x/` ARE AUTO-DEPLOYED.** They
  are the two labs where "it's only a lab directory" is false. `.github/workflows/deploy.yml`
  gates on `git diff --quiet "$OLD_SHA" HEAD -- labs/flue-zoe-brain-2x/` and, on ANY
  diff, runs `npm ci && npm run build && systemctl --user restart
  flue-zoe-brain-2x.service` on the Jetson — the live voice brain (retargeted to
  2.x in #1675 when the 1.x `labs/flue-zoe-brain/` lane was retired). A merged
  commit touching one line under that path reaches production without any further
  decision. So: **breaking or MAJOR-version work goes in a SIBLING directory**,
  never in place, and the deployed path stays byte-identical to `main` on such a
  branch (route (a), sibling + cutover — how #1675 took 1.x → 2.x). **Narrow exception
  (operator decision 2026-09-27, B1.11):** an in-place PATCH/MINOR dependency bump of
  `flue-zoe-brain-2x/` or `flue-zoe-telegram-2x/` — same major, no source change beyond
  comments and version pins — may land in place ONLY when the PR carries (i) parallel-port
  proof: the PR-head build run as a second sidecar on another port with an isolated
  `ZOE_BRAIN_DB` store, and `voice_regression_probe.py` (`--service-dir` on the PR worktree,
  `ZOE_FLUE_BRAIN_URL` at that port, remote STT) PASSING against it, posted on the PR with
  the head sha; and (ii) the normal head-bound voice-gate replay at land time. For sibling
  work, verify before committing with
  `git diff origin/main --stat -- labs/flue-zoe-brain-2x/` — it must print nothing.
  A sibling name does NOT match that pathspec (git treats the trailing slash as an
  exact directory component), which is what makes the pattern safe; re-verify if a
  future path is chosen differently.
- Do **not** let lab **harness/agent** work point at the local voice brain on
  `:11434` (Gemma-4-E4B) for *its own* engineering work — harnesses must use a
  separate harness model so the live GPU slot is never contended. (Exception: a
  spike whose explicit subject **is** the Gemma brain — e.g. `flue-zoe-brain-2x/`,
  porting Zoe's brain onto Flue per `docs/architecture/zoe-flue-integration.md`
  Seam M — points at `:11434` by design. The prod seam that reaches it ships
  default-OFF (`core`), but is production-reachable and is **live on this
  deployment** (2.x since 2026-08-09) via `ZOE_BRAIN_BACKEND=flue`.)
- Do **not** promote a spike to prod without passing its stated acceptance bar
  (the "Samantha tests") and showing no voice-latency regression.

## Work Guidance

- Keep each spike in its own `labs/<name>/` subtree; pin dependencies.
- Mark unverified third-party API calls in-source (e.g. `// FLUE-API:`) so a human
  confirms them against the installed package on first run.

## Verification

Repo structure validator must pass (`labs/**/*` is an approved manifest pattern in
`.zoe/manifest.json`). Lab code is not covered by production CI by design — a spike
that wants a regression net owns it locally and says so in its Child DOX Index entry
(today: `flue-executor/` `npm run test:unit`).

## Child DOX Index

- `anticipation/` - **the anticipation lab** (`docs/knowledge/anticipation.md`): 35 invented household-days (two adults, a child, a guest;
  placeholder names), hand-labelled with the offers a thoughtful human assistant would make (`days.py`; `DEV` 18 / `HELD` 17,
  the held-out ones labelled before the harness first ran), and `run_lab.py`, which runs the engine's PURE modules
  (`services/zoe-data/anticipation_situations.py` / `_rules.py` / `_learning.py`, imported read-only) and prints precision and
  recall against the labels, privacy violations from a checker that does not use the engine's clamp (must be 0; non-zero exits
  1), offers per person per day, and precision / recall after 30 / 90 / 180 simulated days of yes / no feedback. No database, no
  model, no network; deterministic. Hand-run under the light pre-check lock; never CI-wired. README is the record.
- `dock-pins-mockup/` — design spec + reproducible mockup for **user-pinned dock
  controls** on the touch panel (`SPEC-dock-pinned-controls.md`, `dock-mockup.html`,
  `shoot.js`). Research only; nothing here is wired to production. Verified against
  live HA 2026-07-17: the estate has **no `light.*` and no `climate.*` entities** —
  its "lights" are `input_boolean.*` (including a fan and a TV, both drawn as bulbs)
  and the thermostat is a `sensor` + `input_number` pair, so `.pc.temp` is dead code.
  Screenshots are build artifacts — regenerate with `node shoot.js`, don't commit them.

- `kokoro-voice-blend/` — custom "Zoe" persona voice spike: pure-numpy blends
  (linear + slerp) of Kokoro style tensors from the stock voices bin, committed
  candidate tensors (`voices/*.npy`, float16) + reproducible generator
  (`blend_zoe_voices.py`). Loads no model — tensor math only; auditioning is done
  through the live Kokoro sidecar after deploying an augmented voices bin. Not
  wired anywhere; deployment (augmented voices bin + env flip) is a documented
  operator step gated on the voice replay harness — see its README.
- `calendar-fetcher/` — the calendar subscription fetcher behind `calendar_feed`'s seam (stdlib; SSRF policy after
  resolution, pinned connect, capped redirects / body / time), written to be hosted by the credential broker after P0;
  unwired. Owns a local regression net (`tests/`) and a loopback lab; see its `AGENTS.md`.
- `presence/` — the presence-fusion lab: synthetic multi-day household traces with ground truth (`household.py`,
  placeholder people), a harness that runs `services/zoe-data/presence_fusion.py` over them and prints the numbers per
  sensor set (`harness.py`; chunk with `--seed N --save f.jsonl`, then `--report f.jsonl`), and its own checks
  (`test_lab.py`, hand-run). Stdlib only, reads nothing live. Results and the "which sensor buys the most" table:
  `docs/knowledge/presence-fusion.md`.
- `flue-harness-spike/` — Flue autonomous-harness substrate spike (scout → implement
  → verify → openPR slice); README + RUNBOOK + FINDINGS are records, not contracts.
- `flue-executor/` — Phase 1 of the Multica executor migration
  (`docs/architecture/multica-executor-migration.md`): the Flue-based
  claim → spawn → report → reap executor that will replace the Hermes gateway's
  `kanban_watchers`. Phase-1 contract lab-proven on BOTH lanes 2026-07-22
  (33/33 e2e asserts on 2026-07-22; suite since grown to 35): per-runtime advisory-lock + SKIP LOCKED single-lane
  claim; local lane = real `flue run phase-worker` child processes (still the lab's
  SYNTHETIC proof worker); heavy lane
  = live Omnigent (session + staged brief + runner +
  docker-exec kick, completion by nonce token — sessions settle to `idle`,
  never `completed`). Routing (2026-07-28): `context.lane='heavy'` OR any task
  carrying a real brief (`context.body`) spawns on the Omnigent lane — the
  local lane serves only synthetic lab tasks until real local phase workers
  land; reason-mandatory transitions written through to
  `activity_log` atomically; reap (#685) covers dead-pid running rows,
  age-stalled dispatched rows, and orphaned omnigent rows (recovered by token
  evidence). Runs only against the scratch `multica_executor_lab` DB (config
  allowlists that name); the local synthetic worker never opens a model
  session; the live omnigent e2e scenario runs one tiny real claude-sdk
  session. Flue gotcha on record: `src/db.ts` is a reserved filename
  (persistence adapter) — the lab DB module is `labdb.ts`. FINDINGS.md answers
  the migration doc's three §3 unknowns; README/FINDINGS are records, not
  contracts. **Phase 2 (live runner):** `src/live-runner.ts` (`npm run live`,
  `ZOE_EXECUTOR_MODE=live`) is the supervised consumer of Multica's REAL
  `agent_task_queue` — resolves the shared `Flue Executor (Zoe)` runtime by
  NAME (agreeing with `services/zoe-data/executors/executor_queue_backend.py`),
  idles on the `~/.zoe/multica_dispatch_paused` kill switch, defaults to `dry`
  dispatch, single-lane. Shipped as the opt-in `flue-executor.service` template
  (see Forbidden). `config.ts` gained a `lab|live` mode split; lab mode is
  unchanged and still the `npm run e2e` default. **Unit lane:** `npm run test:unit`
  (`node --test src/*.test.ts`) needs no DB, no Omnigent and no `npm install`; it
  pins the omnigent session-id shell guard (`assertSafeSessionId` — the third call
  site of the docker-exec kick, agreeing with `omnigent_issue_executor.py` and
  `cross_review.sh`) with a behavioural negative control.
  **Errand lane, first slice (lab only, offline only):** one household errand
  kind, "research a purchase", as a ticket type on this same executor (a queue
  row with `context.kind = 'errand'` and lane `errand:cloud`; no second queue or
  executor). Shared code takes a per-kind worker profile (`src/profiles.ts`,
  consulted by `src/tick.ts`, `failOrRequeue` and the reaper); the errand code is
  `src/errand/` and its acceptance tests are `src/errand.acceptance.test.ts` in
  the same unit lane, with a fake web, a scripted worker and an in-memory queue.
  Record of what is and is NOT proven, and the prerequisites for anything beyond
  read-only (vendor-terms check, kernel approval record, vault):
  [`flue-executor/ERRANDS.md`](flue-executor/ERRANDS.md). Forbidden in that
  slice: a real cloud worker run, a real web fetch, any errand runner registered
  in `live-runner.ts`, and real names or places in its fixtures (public repo).
- `flue-zoe-brain-2x/` — **THE LIVE BRAIN.** Flue 2.1.1-hosted Pi `Agent` on the
  local Gemma brain (the `flue` lane behind the `run_zoe_core` seam, per
  `docs/architecture/zoe-flue-integration.md`), cut over 2026-08-09 from the
  retired 1.x `flue-zoe-brain/` beta lane (stopped, disabled and source-removed
  2026-08-10). Serves 22 tools (21 capability tools against zoe-data + the
  `activate_abilities` activator; Waves 1–3 of the cut-list record
  `docs/knowledge/flue-cutover-tool-cut-list.md` §3, plus the
  `remember_emotional_moment` emotional-thread capture signal per
  `docs/architecture/zoe-memory-emotional-thread-handoff.md`, plus `memory_retire`: the chat lane's judge for a
  change of state, `docs/knowledge/memory-quote-retire.md`) with progressive
  tool disclosure at the wire (always-on core + activated groups per call;
  `src/tools/tool-groups.ts`) — the disclosed tool block is APPEND-ONLY per
  session (session-sticky groups, activation order) because it renders ahead of
  the history and any change re-prefills it; keep it that way (pinned by
  `test/tool_disclosure.test.ts` + `test/prompt_cache_prefix.test.ts`),
  per-request acting identity (the seam-forwarded
  `user_id` rides a message envelope, is bound per-turn by the AbortSignal in the
  capped-completions provider, and read by tools via `currentUserId(signal)` —
  `src/request-identity.ts`; env fallback), identity fail-closed, writes
  dry-run-gated. Emits the Seam-A text-delta + `__TOOL__`/`__THINKING__` sentinel
  stream (byte-pinned to the prod contract) via content-negotiated NDJSON
  (`src/streaming.ts`). Model text reaches that stream from an execution
  interceptor on the provider stream (`src/early-text.ts`, kill switch
  `ZOE_FLUE_EARLY_TEXT=0`), not from `observe()`, whose `text_delta` waits on
  the runtime's 1 s batched storage flush; the flushed copy is deduped by
  offset and the store is untouched (`test/early_text.test.ts`). A turn POST
  carrying `x-zoe-abort-on-cancel: 1` (zoe-data `ZOE_FLUE_ABORT_ON_CANCEL`) gets
  abort-on-cancel and first-chunk/stall deadlines (`src/turn-guard.ts`); Flue aborts
  whole INSTANCES, so never abort without the guard's latest-submission check.
  `Zoe.durability` is bounded (2 attempts / 120 s) (`test/abort_guard.test.ts`).
  Reached from prod via the `ZOE_BRAIN_BACKEND=flue` seam — the code default (rollback: `core`)
  and **live on this deployment**; supervised
  via the opt-in unit template `scripts/setup/systemd/flue-zoe-brain-2x.service`
  on **`:3579`** (see Forbidden above). Its memory caps (`MemorySwapMax=0` /
  `MemoryLow=512M` / `MemoryMax=2G`) are pinned by
  `tests/unit/test_systemd_memory_protection.py`. Persisted schema is **v8,
  reset-only** — the beta's v5 is not readable and there is no rollback to it —
  so leave `ZOE_BRAIN_DB` at its default. Quality gates hand-run against the live
  brain live in `parity/` — a committed harness (`gatelib.py` shared library +
  `run_gates.py` runner that discovers `*_gate.py` modules; corpus + adversarial
  gates). LAB-only, never CI-wired. See `parity/README-GATES.md`.
  What differed from the retired beta lane, all forced by deleted 2.x APIs:
  `flue build` → **Vite** (`vite.config.ts` + `@flue/vite`; the `'use agent'`
  build scan is what REGISTERS agents — mounting registers nothing);
  `defineAgent` → the `'use agent'` directive + `export function Zoe()` with
  `useModel`/`useTool` hooks (a module missing the directive is *silently* not an
  agent — `test/agent_registration.test.ts` guards it); `registerProvider` /
  `registerApiProvider` → `setProvider(createProvider({ api }))`, which is where
  the per-turn tool-iteration cap re-seats (still OUR code — pi-agent-core 0.83's
  loop is still `while (true)` with no first-party ceiling); the agent module's
  `export const route` auth convention → Hono middleware in `src/auth.ts`;
  `run({ input })` → `run({ data })` across all 22 tools.
  **The wire contract changed and is NOT backward-compatible**: `?wait=result` is
  actively rejected, and the POST body is a top-level DeliveredMessage
  (`{"kind":"user","body":"…"}`). The live `services/zoe-data/zoe_flue_client.py`
  speaks it BY DEFAULT since B6.5 (`ZOE_FLUE_WIRE` unset = 2, `ZOE_FLUE_BRAIN_URL`
  unset = `:3579`); `ZOE_FLUE_WIRE=1` opts back into the retired beta wire for parity only.
  `parity/flue_wire.py` is the reference implementation of the wire
  (fire-and-forget admission + NDJSON stream read).
  Also carries a prompt-prefix stability fix absent from the retired beta lane: the
  windowing anchor is quantised and derived from a mid-turn-stable basis, the
  tool-cap wrap-up note moved off the system prompt, and tool disclosure derives
  from the pre-window basis — see `src/context-window.ts` and
  `test/context_window_anchor.test.ts`.
  **The declared `contextWindow` is `0` ON PURPOSE — do not "fix" it to 8192.**
  pi-ai 0.83 added an output clamp that reads that field; declaring the real 8192
  left ~6 output tokens on a full prompt, truncating replies and killing tool turns
  (the 2026-08-06 flip's `CANT_DO`). Sizing the declaration instead of disabling it
  does NOT work: pi-ai's estimator is usage-anchored (previous turn's total plus an
  unbounded trailing term, ignoring the system prompt and tools), so no additive
  constant bounds it — measured, a 1600-token tool result puts an inflated
  declaration straight back to `maxTokens: 1`. `0` means "no clamp", and the real
  constraint is enforced from the real budget instead: `prompt ≤ W − reserve`
  (`src/context-window.ts`) and `output ≤ reserve` (`maxTokens =
  outputBudgetTokens()`), so the request always fits llama-server's 8192-token slot
  (context shifting is off on this build). Both rejected declarations are kept as
  executable negative controls in `test/output_budget_clamp.test.ts`; see also the
  README's "output-budget clamp" section.
  **Flip gate:** the runbook's post-flip step 6 asserts ZERO `stopReason:"length"`
  records via `parity/count_length_stops.py` (read-only; pinned both directions by
  `tests/unit/test_flue2x_length_stop_gate.py` — the one piece of this port that
  IS CI-covered). Replay verdict counts cannot see truncation and scored a
  mass-truncating lane 18/20. Run it with `--since <replay start>`, and note that
  **"0 assistant replies" is a FAILURE**, not a pass — an empty store means the
  replay never reached the 2.x sidecar.
  Carries per-request **replay isolation** too, and must keep it: this lane's
  `.env` sets `ZOE_BRAIN_ALLOW_WRITES=true`, so without it a voice replay-gate run
  commits real writes into live zoe-data. The
  seam-forwarded ` zoe-replay:1` marker rides AHEAD of the identity line on the
  wire, is bound per-turn by the AbortSignal in the capped-completions provider,
  and makes `runWrite` return its success text without dispatching
  (`src/replay-mode.ts`, `test/replay_isolation.test.ts`). `set_timer` needs its
  own check — it does not route through `runWrite`.
  Carries the B1.1 **speculative-turn echo** (flag-dark on the zoe-data side,
  `ZOE_SPECULATIVE_TURN`): the seam's ` zoe-spec:<turn_id>` line rides OUTERMOST
  (ahead of replay and identity), is bound per-turn by the same AbortSignal, is
  stripped before the model sees anything, and `dispatchIntent` echoes it as
  `speculative_turn_id` so zoe-data holds exactly that turn's writes for the panel
  daemon's verdict. Ordinary turns carry no line and send a byte-identical body
  (`src/speculative-turn.ts`, `test/speculative_turn.test.ts`; the prefix is
  pinned equal to `zoe_flue_client._SPECULATIVE_ENVELOPE_PREFIX` by zoe-data's
  `test_voice_speculation_write_deferral.py`).
  **Untrusted content is fenced and taints the turn** (`src/untrusted-content.ts`): web
  results (`web`) and, since 2026-10-19, quoted third-party text a producer fenced inside
  the member's own message - a FORWARDED Telegram message (`telegram`), pendant transcript
  text (`omi`). The provider (`bindIdentityForRound`) taints a turn whose NEWEST user
  message carries a quote fence's BEGIN line, from the first round; every write and
  `web_search` then refuses for that turn. The markers and neutraliser are mirrored in the
  Telegram bot (`src/untrusted.ts`) and zoe-data (`untrusted_content.py`) and pinned equal
  by `tests/unit/test_untrusted_fence_markers.py`: change all three or none
  (`test/quoted_untrusted.test.ts`). Every copy normalises FIRST (`foldCompatLookalikes`:
  a character whose NFKC form is exactly one of the checked ASCII characters is folded to
  it; everything else stays byte-identical, so other scripts are never rewritten), and all
  copies are held to one vector file, `test/fixtures/untrusted-fence-vectors.json`
  (`test/untrusted_fence_vectors.test.ts` in both packages). Look-alikes are derived by
  class at test time, never listed in the repo.
  Carries the **harness overlay seam** (flag-dark `ZOE_BRAIN_HARNESS_DIR`, self-evolution
  Phase 0 S-M, `src/harness.ts`, README "Harness overlay"): soul, the eight overlay doctrine
  slots (`src/doctrines.ts`), the English manner block, tool DESCRIPTIONS and the recall
  tool's shape may be loaded from an overlay directory; unset = `ZOE_INSTRUCTIONS` byte for
  byte, absent file = compiled-in text, anything outside `OVERLAY_SCHEMA` refuses the whole
  overlay (fail closed, loud log, `/health`). Versions + ledger + hot reload (SIGHUP, ~6 ms)
  via `scripts/harness-overlay.ts`. **Contract:** the self-evolution loop edits only overlay
  versions and switches them only through that script; restraint, authority, forget, guest
  policy, identity, the untrusted-content fence and tool permissions stay in code —
  `OVERLAY_SCHEMA` changes only by PR, with `test/harness_boundary.test.ts` edited beside it;
  an overlay soul must keep the persona opening and the recall floor verbatim; a turn keeps
  the harness it started under (bound to its AbortSignal).
  `src/soul.ts` is the soul's source of truth: `services/zoe-core/SOUL.md` plus the declared
  flue-only paragraphs, pinned by `test/soul_source.test.ts`.
  Regression net (hand-run, not CI-wired): `npm test` — 39 `test/*.test.ts` files
  driven against an in-process mock OpenAI-compatible model, so no llama-server
  and no ports; `npm run typecheck`; `./smoke-built.sh` boots the BUILT server on
  a throwaway port + data dir. Security- and cap-critical tests each carry a
  negative control.
- `needle-benchmark/` — LAB benchmark of Cactus Needle (26M single-shot
  function-calling model, MIT) as a CPU-only tool/intent router in front of the
  Gemma brain: routing accuracy vs the current Tier-0 regex + Tier-1 embedding
  routing on a labeled corpus, per-decision CPU latency, pre-brain
  classifier-chain cost, and tool-prefilter token savings. Hand-run only (venv
  built OUTSIDE the repo by `setup.sh`; weights from HF at run time, never
  committed). README.md carries the four measured numbers + the adopt/reject
  recommendation. Never wired into the voice path, `fast_tiers`, or CI.
- `digarr-spike/` — evaluation record for digarr (MIT, Bun/PGlite) as a hidden
  music-discovery engine behind Zoe: verified batch-run config against the local
  Gemma llama-server, footprint numbers, listening-source findings, and the
  recommendations→Music Assistant playlist bridge design. README is a record,
  not a contract; nothing runs resident and nothing is prod-wired.
- `functiongemma-feasibility/` — feasibility record for FunctionGemma-270M
  (Q8_0 GGUF via llama.cpp CPU-only on :11435) as a complete-call fast-tier
  router: RAM/latency/stock-accuracy/cold-load measured on-box; verdict **GO**
  for the fine-tune follow-up (stock 33% vs the 61.7% routing baseline, but
  ~0.4–0.8 s latency, 0% chat false-positives, 94% on a 3-tool block). README
  is a record, not a contract; harness is hand-run, hard-gated on
  MemAvailable ≥ 2 GB, never resident, never prod-wired. Weights stay at
  `/home/zoe/models/lab/`.
- `flue-zoe-telegram-2x/` — the **LIVE Telegram bot since the 2026-08-09 cutover**
  (Flue 2.1.1). `flue-zoe-telegram.service` runs THIS directory on `:3582` (via the
  operator drop-in; the tracked template also points here), and `deploy.yml`
  rebuilds + restarts the unit on any diff under `labs/flue-zoe-telegram-2x/` —
  this subtree is production-deployed, treat changes accordingly. The 1.x beta
  (`labs/flue-zoe-telegram/`, `@flue/*@1.0.0-beta.6`) was **retired by removal
  2026-09-25** — it had been the rollback target only, its `@flue/*` beta
  lockfile carried 35 of the repo's 52 open Dependabot alerts, and that rollback
  meant discarding everything 2.x had persisted (schema **v8** is unreadable by
  the beta's **v5**) for a store frozen at cutover — not a rollback after seven
  weeks live. There is **no rollback to 1.x**: rolling back means `git revert`
  of the offending 2.x commit (the README's step 7), which the auto-deploy then
  builds + restarts; recover the 1.x source with
  `git log --all -- labs/flue-zoe-telegram` if ever needed.
  Since the cutover the AUTO-DEPLOYED pathspec is `labs/flue-zoe-telegram-2x/` —
  breaking work on the LIVE bot needs its own sibling (the same rule that
  protected the beta). **Nothing it logs may carry the bot token** (`src/redact.ts`: every
  error is logged through `describeError`, and `installConsoleRedaction()` at module load
  redacts every `console.*` line); **a FORWARDED text message or voice note reaches the brain
  fenced as untrusted data** (`src/untrusted.ts`), never as the member's own command
  (`test/redact_and_forward.test.ts`). Regression net: `npm test` (84 tests, fully offline — a mock Telegram Bot
  API and a mock zoe-data on loopback, so no bot token, no real sends, and no
  metered model call) plus `npm run typecheck`, `npm run build`, and
  `./smoke-built.sh` (the only check that exercises the built artifact, because
  `start()` bypasses the `'use agent'` build scan the suite relies on).
  **Voice notes in and out (flag-dark, 2026-10-04, owner decision Q17 "reply in
  kind"):** `src/voice.ts` + a `message:voice`/`message:audio` handler registered
  ONLY under `ZOE_TELEGRAM_VOICE_NOTES=1` (unset = received and ignored, as
  before). Same linked-member identity gate as text; forwarded media refused
  before `getFile` unless `ZOE_TELEGRAM_ALLOW_FORWARDED`; duration/size capped
  before download; the token-bearing download URL is never logged. Audio goes
  to zoe-data's **new internal `routers/telegram_media.py`** (`ZOE_TELEGRAM_MEDIA`)
  for ffmpeg decode → Moonshine (capture OFF, NO panel broadcast) and Kokoro →
  libopus OGG back — never `/api/voice/*`, which broadcasts to every panel. The
  brain turn is the SAME `/api/chat` call as text. `/talk` (when `ZOE_BASE_URL`
  is set) is a URL button to the existing `voice.html` push-to-talk page. **The
  "voice path untouched" contract holds:** nothing under `VOICE_PATH_PATTERNS`
  changes and the panel/Pi voice path is not involved; the flag-off control is
  `test/voice_note_off.test.ts`. Record: `docs/knowledge/telegram-voice-notes.md`.
  README is a record, not a contract.
- `functiongemma-finetune/` — fine-tune FunctionGemma-270M as the complete-call
  fast-tier router (follow-up to the feasibility spike, PR #1283): committed
  training set (2,950 examples; templates + setfit-seed chat negatives + brain
  paraphrases, held-out-guarded against `needle-benchmark/corpus.jsonl`),
  LoRA training script with a functional-token (Octopus-style, `<unusedK>`
  vocab rows) vs plain A/B, GGUF export, and the :11435 eval harness. All
  scripts enforce the 2 GB `MemAvailable` gate; brain `:11434` was used only
  for gentle serial synthetic-data paraphrasing (operator-sanctioned for this
  spike), never as a lab engineering model. Hand-run only; README carries
  status (packet-ready) + numbers. Never wired into the voice path or CI.
- `setfit-router/` — supervised classifier head (logreg/MLP) on the frozen prod
  bge-small embedding to raise fast-tier routing coverage: 13-domain label set
  (live ROUTES + missing notes/journal/music/smart_home + chat none-class),
  1,121-example train set (seeds + local-Gemma paraphrases), heads + eval vs the
  needle-benchmark 81-case corpus, and a fast_tiers integration PLAN. Verdict:
  adopt logreg @ conf 0.4 (79.0% raw / 0% chat-FP gated vs 61.7% baseline).
  Nothing prod-wired; README is a record, not a contract.
- `router-selftrain/` — MINER + LABELER (lane A) of the router self-training loop:
  turns real family traffic into labelled training examples of the router's own
  measured mistakes. Joins the hash-keyed shadow log to raw text (forward: the
  `ZOE_ROUTER_SHADOW_TEXT=1` opt-in adds `utt_text` to the shadow-log FILE, default
  OFF, only while a round is open (`ZOE_ROUTER_SHADOW_TEXT_UNTIL`, <= 30 days), never leaves the box; bootstrap: re-hash `chat_messages.content` with the
  router's own `sha256(text)[:12]` and join), mines three reasons (disagreement /
  abstention / chat-negative), and labels each with the local Gemma brain
  (`:11434`, `json_schema`-constrained, serial + `/slots`-gated — a labeling
  ORACLE, the `functiongemma-finetune` paraphrase precedent, not a lab engineering
  model). Writes `data/router_selftrain/candidate_<stamp>.jsonl` (+ `.meta.json`)
  in the shape `train_lora.py` consumes, for the lane-B train→eval→promote
  orchestrator. **Hard rails:** an explicit held-out guard ABORTS the run (writing
  nothing) on any collision with the frozen `needle-benchmark/corpus.jsonl` eval
  corpus — the promotion gate's integrity; a label survives only on two-source
  agreement (independent oracle + live route), so the live router's own misroutes
  are dropped, not learned; ≤400 examples/round; candidate files are git-ignored
  (raw family text is never committed). Hand-run; `mine_candidates.py` is the only
  entrypoint. The `semantic_router.py` opt-in flag is the one prod-side seam.
- `router-90-campaign/` — campaign lab to push the tool-level router to ≥90%
  on the 81-case corpus: GBNF grammar-constrained eval harness
  (`run_grammar_eval.py`, :11435; grammar(a) all-21 names, grammar(b)
  SetFit-shortlist, incl. the hybrid shortlist+functok config), the queued
  definitive expanded-data training launcher, a running scoreboard README and
  HANDOFF.md. Companion dataset `functiongemma-finetune/build_sibling_dataset.py`
  → `data/train_sibling.jsonl` (275 sibling-discrimination examples,
  held-out-guarded). Hand-run only, memory-gated (500 MB non-prod floor),
  never prod-wired. Best measured so far: hybrid 75.3%; verdict: grammar is
  hygiene (~0–1.5 pts), sibling training data is the 90% lever.
  `prod_path_eval.py` (the frozen corpus through the real production router) is
  the eval both router loops call; `--corpus` swaps in another cases file of
  the same shape (the struggle-fed retrain scores its held-out failures with it;
  its results then carry ids + verdicts only, the caller strips `args`).
- `b3-1-supersession/` — B3.1 lab: **bi-temporal supersession + keep-the-richer-fact
  reconciliation**, pure Python, no model, no I/O, flag-dark
  (`ZOE_BITEMPORAL_SUPERSEDE`, default off, read by nothing in prod). Graphiti's
  overlap rule (contradiction only when validity intervals overlap; invalidate by
  `valid_until = new.valid_from` + `expired_at = now`, never delete), mem0's
  ADD/UPDATE/SUPERSEDE/NONE controller with integer-id candidates and an injectable
  LLM `judge` (fake in tests; a judge naming an unseen id degrades to ADD), the
  `attribute_key` normalisation that closes the M7 "works at X" gap, and the
  richer-fact rule. 50-pair SYNTHETIC fixture (Person A/B/C, invented employers —
  never household data) + `run_fixture.py` scorer with both negative controls.
  Design + schema/migration PLAN + prod wiring:
  `docs/architecture/b3-1-bitemporal-supersession.md`. Regression net
  `test_supersession_lab.py` lives INSIDE the lab dir (hand-run:
  `nice -n 15 python3 -m pytest labs/b3-1-supersession -q -p no:cacheprovider`) —
  `pytest.ini` `testpaths` and both CI lanes never collect `labs/`, so nothing in
  CI imports it. README is a record, not a contract.
- `omi-receiver/` — **B9.1 Omi lab receive** (P0 of
  `docs/architecture/omi-integration-plan.md`): a hand-run, OFF-Orin BLE receiver
  for the Omi CV1 pendant — `omi_bridge.py` (bleak 0.22.3 → 3-byte-header framer
  with gap/wrap/fragment/resync accounting → opuslib decode → rolling 16 kHz WAVs;
  registers its own `disconnected_callback` because the official SDK never sees
  drops, #13290; prints the P0 numbers: gaps %, reconnects, battery drop/h),
  `wer.py` + `split_on_silence.py` for the Moonshine WER comparison, and the
  README's manual protocol + gate + open questions for Jason. Wire format verified
  against the firmware's `push_to_gatt()` (id advances per NOTIFICATION; CV1
  reports codec **21**, not the plan's 20). Regression net (hand-run, slim-venv
  green, `ci_safe`-marked but NOT in production CI by this contract):
  `pytest labs/omi-receiver/tests -q -x -p no:cacheprovider` — includes a
  negative control on the gap detector and a real opuslib round trip that SKIPS
  with a reason when libopus is absent. Scaffold + fixtures only until the pendant
  is run: no live result is claimed. Never wired into the Pi daemon, `zoe-data`,
  or CI. The PRODUCT path for the pendant (owner decision 2026-10-12: record on
  the pendant, sync the SD ring when in range — NOT the live-stream bridge this
  lab measures) lives in `services/omi-sync/` + `zoe-data/omi_recordings.py`,
  not here; this lab stays the hand-run hardware measurement tool (live-stream
  packet loss, WER) and the source of the codec facts.
- `omi-firmware/` — **Omi phase-2 firmware** (owner decision OD1 2026-10-19; closes gap-audit P0-1): a patch series +
  overlay on the PINNED upstream `Omi_CV1_v3.0.21` (fetched sparse by `fetch.sh`, never vendored) that makes every Omi
  characteristic and the SMP/OTA service require an encrypted link, refuses pairing outside a physical button window
  (LE Secure Connections, one bond, stock-era bonds wiped; no automatic window), CRYPTO-WIPES on every new bond (key
  destroyed, ring emptied, other bonds deleted, ordered behind persisted intents; unreadable records and a failed ring
  clear fail closed), and encrypts the SD ring at rest
  (AES-128-CTR, on-device key, persisted monotonic per-batch salt + re-key), and drives the status LED (dim blue
  normal; documented states and priority). `build.sh` compiles it in the pinned Zephyr CI image (NCS v2.9.0) with a capped container
  (refuses below 2000 MB `MemAvailable` or while `night_busy` says pause; holds the test lane); signing keys stay outside the
  repo. Never flashes and never touches a pendant: flashing, pairing and recovery are owner steps in `RUNBOOK.md`. Pi side
  lives in `services/omi-sync` (`OMI_SYNC_REQUIRE_BOND`) and `services/panel-bluetooth` (`omi_bond`). Regression net
  (hand-run, never CI): `nice -n 10 python3 -m pytest labs/omi-firmware/host-test -q -p no:cacheprovider` (32 tests: the
  ring-crypt IV layout and CTR against an independent reference, the re-key, the salt allocator, the gesture, and the REAL
  `zoe_ble_sec.c` against stubbed Zephyr - pairing gate, wipe ordering with a power cut before each MODELLED persistent
  step, unreadable records, a failed ring clear, reconnect-never-wipes, the LED state/priority/pattern map; it re-states `sd_card.c` / `zoe_ring_crypt_psa.c`
  through the same pure decisions rather than running them - README section 2.1 says what it does not prove). README is
  the record.
- `two-stage-router-eval/` — honest end-to-end eval of the SetFit-top-3 →
  stock-FunctionGemma two-stage router on the full 81-case corpus (replaces
  the oracle-shortlist 16-case 93.8% claim): real pipeline scores 35.8%
  (stage 2 collapses on sibling-tool blocks; stage-1 shortlist near-perfect).
  Verdict: plan around SetFit-alone 80.2%; a two-stage needs a fine-tuned
  decoder. Hand-run only (`run_two_stage.py`, :11435, memory-gated); results
  committed under `results/`.
- `offbox-backup/` — **A5 off-box backup lab** (`docs/knowledge/offbox-backup.md`
  section 5): a rest-server container (image + OPTIONS parsed from
  `scripts/setup/offbox-backup/the411/compose.yaml`, random loopback port, a throwaway
  volume), the sha256-pinned restic + age in `.bin/` (gitignored), a synthetic box with
  canary values, and the REAL `zoe_offbox.py` and `the411/prune.sh`. 19 cells
  (backup, tier policy, ciphertext-only stage, drill checksum, dedup, forget propagation;
  negative controls: wrong password, append-only delete, cross-household, identity on the
  box, wrong identity, the 35-day retention bound). Hand-run via `run.sh` (01:35-04:55
  refused, `MemAvailable` >= 1500 MB, `flock /tmp/zoe-test-lane.lock`, asserts its own
  teardown). 19/19 on 2026-10-18. Its tier-policy cell (B2) also covers the deep dive 2
  S0-8 host sources.
- `restore-drill/` — **S0-8 weekly restore drill + host sources** (`docs/knowledge/offbox-backup.md`
  section 7): a synthetic source database in its own capped `--network none` container
  (the pinned live image), a synthetic chromadb 1.5.9 palace, a synthetic box, and the
  REAL nightly scripts, `zoe_host_snapshot.py`, `zoe_restore_drill.py` and the two backup
  root helpers (repo copies, run unprivileged). Cells S1-S5, D1, negative controls N1-N10
  (corrupted dump, missing table, wrong pgvector, palace without HNSW, tampered host file,
  a planted same-name container, a truncated encrypted archive,
  planted symlinks, memory floor, helper argv), T1 teardown + the live database's database
  list unchanged. Hand-run via `run.sh` (`night_busy.sh test`, 01:35-04:55 refused,
  `MemAvailable` >= 2000 MB, the test-lane lock). 18/18 on 2026-10-19.
- `comms-matrix/` — **household comms gates 1 and 2** (deep dive 2026-10-18 section 8): a hermetic
  Docker lab (internal network, nothing published, every container memory-capped, homeservers
  on 2 CPUs) running Tuwunel 1.9.4 or Synapse 1.163.0 + Postgres one at a time, an nginx TLS
  front as `hs.lab`, LiveKit + lk-jwt-service (the MatrixRTC focus) and `lk load-test`. Cells:
  boot/idle RAM, synthetic accounts, federation off, a room + DMs + 300 messages, MSC4140
  delayed events, MSC4143 focus, OpenID -> LiveKit token, a 20 s two-party audio call. Hand-run
  via `run.sh` (refuses while `night_busy.sh test` says pause, `MemAvailable` >= 2000 MB before
  the lock, `flock /tmp/zoe-test-lane.lock`, tears down with `compose down -v`). README holds the
  2026-10-19 results and the Matrix vs Plan B recommendation (a record, not a contract); raw
  reports in `results/`. Never deployed to the411.
- `relay/` — **F0 / R0 of panel anywhere** (`docs/architecture/panel-anywhere.md`
  section 10): a hermetic Docker lab (internal network, nothing published) with an nginx
  stream front + frp v0.71.0 `frps` behind a fail-closed preflight, a session-master
  plugin stub (loopback, stdlib Python), two fake household boxes (`frpc` pinning the relay
  CA + an nginx relay-listener stub with mTLS) and a panel (curl, `requests`). Cells T1-T4,
  T6, T7, T9, A1 (+ plugin-down, rate/suspension and listener-stub self-checks), each with
  its positive and negative control. Hand-run via `labs/relay/run.sh` (takes
  `flock /tmp/zoe-test-lane.lock`; refuses 01:50-04:55 and `MemAvailable` < 1500 MB;
  asserts its own teardown). Pinned by frp release sha256 + base-image index digests.
  Never wired into zoe-data, a systemd unit, an image or CI; T5/T10/T11/C3 and the real
  nginx listener are the next PR (interface in its README). `RUNBOOK-R1.md` is the
  docs-only plan for the the411 relay host (nothing in it has been run there). README
  and RUNBOOK are records, not contracts. Unit net: `labs/relay/run.sh unit` (Python 3.12).
- `multica-signin-gate/` — **the Multica board behind Zoe's sign-in** (`docs/knowledge/multica-zoe-signin.md`): one INTERNAL docker network with the LIVE Multica backend + web images by digest, a tmpfs Postgres (the `multica` DB plus the two tables the adults-only check reads, synthetic people), the REAL zoe-data gate router from the worktree (with a zoe-auth stand-in for `/api/auth/user`), the repo's REAL nginx conf + `dist/` (only upstream hosts re-pointed), a negative-control nginx with the three `auth_request` lines removed, and a stdlib driver. Cells A (anonymous: no board, code login unreachable), B (adult member: cookie, board, Multica's own login as the second step), C (child / minor / unknown role / guest refused), D (cookie key / purpose / expiry), E (gate down = closed), N (control). Hand-run via `run.sh` (`MemAvailable` >= 2000 MB, `night_busy.sh test`, `flock /tmp/zoe-test-lane.lock`, every container capped, asserts its own teardown). README is the record.
- `forget-first-memory/` — **lineage-enforced forget, lab only** (2026-11-11): a stdlib sqlite3 store whose derived-write
  choke-point refuses any artifact without lineage, a two-phase generic forget (tombstone + quarantine the closure, then purge,
  rebuild from survivors, FTS optimize), a fail-closed serve wall, and a salted re-ingest ledger. Seeded property tests with a
  lineage-less negative control (hand-run, never CI-wired, scratch temp-dir data only) + `bench.py` (forget latency, fan-out,
  on-disk residue per strategy). README is the record, including a writer-lineage table read from `services/zoe-data`.
- `calendar-feed/` - **calendar subscription engine, end to end** (2026-11-14; record `docs/knowledge/connected-accounts.md`):
  `run_lab.py` drives the REAL `services/zoe-data/calendar_feed.py` against a loopback `http.server` serving a synthetic .ics
  with an ETag (mutated between runs), a scratch SQLite database (migrations 0052 / 0078 / 0079, temp dir, removed after) and the
  forget ledger's in-memory backend: create, unchanged (304 and same sha256), change, remote delete, the mass-delete guard, the
  forget shield and disconnect. `--big N` measures parse time and peak RSS of a synthetic N MB feed in child processes. The
  loopback address lives in the process only; nothing stores a link. Needs `icalendar` on `PYTHONPATH`; hand-run under
  `flock -x /tmp/zoe-test-lane.lock`, never CI-wired. README is the record (counts table + the 5 MB measurement).
- `voice-reflex-sim/` - **voice reflex projection** (`docs/knowledge/voice-reflex.md`): `sim.py` runs the REAL `scripts/setup/zoe_voice_reflex.py` `decide()` over per-turn (timestamp, close ms, TTFA) rows from the felt scorecard's allowlisted panel extract (or a saved file, or invented turns) and reports per-rule skips and the first-sound distribution with the reflex on versus today's; rules the log cannot state are explicit `Assumptions` (default = the ceiling) with a sensitivity grid. `--decisions` summarises the panel's `REFLEX_DECISION` shadow lines and `--markers` counts would-play turns near a server safety marker (timestamps and three marker names only). Reads no audio, loads no model, writes nothing; self-check `tests/unit/test_voice_reflex_sim.py` (CI).
- `felt-scorecard/` - **felt scorecard** (`docs/research/samantha-frontier-2026-11-11.md`
  section 4, P1): one read-only script, `scorecard.py`, that prints (table or `--json`) whether
  the memory circuit is closed on real household turns, from live log-marker counts, aggregate
  Postgres SELECTs (read-only session + read-only transaction; queries must return numbers),
  MemPalace `chroma.sqlite3` opened `mode=ro`, and `night-window.log`; an ALERTS section reads the
  crash-loop, backup-verify and health logs and the night reports (labels allowlisted); an INSTRUMENTS section
  reads one log-only marker per row (the before/after number of a change; README table), `unmeasured` while its
  marker is absent. It prints counts and
  timings only, never a log line, row or env value; unmeasurable numbers print `unmeasured`
  with the reason. The panel log on the Pi is opt-in (`--panel`, over ssh; the Pi side emits only an
  allowlist of timestamps and numeric timing fields). `test_scorecard.py` feeds the parsers synthetic lines
  and is hand-run under `flock -x /tmp/zoe-test-lane.lock` (no `ci_safe` marker, not CI-wired).
  README holds the 2026-11-12 output and the comparison with the 2026-11-11 hand measurement.
- `panel-extraction-split/` - **idle consolidation on panel-style turns, synthetic split** (samantha frontier 2026-11-11, lane 7 E1): 20 invented panel-style sessions (`fixtures.py`) replayed through the REAL `memory_idle_consolidation.consolidate_session` with in-memory stand-ins for every store (`run_split.py`; default = deterministic gates only, no model; `--model` = at most 20 local-brain calls under `/tmp/zoe-voice-harness.lock`, refused while `night_busy.sh voice` exits 0 or a `land_voice_pr.sh` runs). Fail-closed isolation: store/DB env names set to invalid temp values before import, DB pool / Chroma / MemPalace constructors and outbound clients raise if built, `--selftest` proves the guard trips. Never writes a live store; `--out` refuses paths inside the repo. README is the record.
- `p0-deroot/` — **P0 de-root lab** (`docs/architecture/p0-deroot.md` section 6): one
  no-network container booting systemd 249 (not `--privileged`) with the deliverables
  of `scripts/setup/p0-deroot/` installed verbatim, three stand-in services probing
  from inside their own sandbox (S cells), the `zoe` uid after P0-3 (Z cells) and
  negative controls with today's rights (C cells). Fake dockerd, synthetic secrets;
  touches no host user, sudoers rule, daemon or service. Hand-run via `run.sh`
  (01:35-04:55 refused, `MemAvailable` >= 1500 MB, `flock /tmp/zoe-test-lane.lock`,
  asserts its own teardown). Host cgroup namespace (systemd will not boot otherwise),
  not `--privileged`. 47/47 on 2026-10-18; README is the record.
- `p0-2-root-paths/` — **P0-2 root-path lab** (`docs/architecture/p0-deroot.md` section 8): each root route that
  survives removing sudo and docker (config-load, bind-source swap incl. a crash-triggered restart and a file
  bind, set-uid plant from an unprivileged root container, a root unit running a writable file, a dormant
  container definition) shown open, closed by the shipped `scripts/setup/p0-deroot/p0-2/` deliverables with a
  negative control each, and still working; plus the omnigent exec helper (B4). A runtime stand-in, no Docker
  inside; one container, no network, no host mount, not `--privileged`, only `SYS_ADMIN` added. Hand-run via
  `run.sh` (01:00-05:00 refused, no voice probe, `MemAvailable` >= 2000 MiB, the test-lane lock, asserts its
  teardown). Unit net: `tests/unit/test_p0_2_paths.py`, `test_omnigent_exec_routing.py`. README is the record.
- `credential-vault/` — **phases V0 + V1 of the credential vault** (`docs/architecture/credential-vault.md`
  section 16): an internal Docker network (no route out, cell H1) with Vaultwarden 1.37.4 (digest-pinned, non-root,
  256 MB), the test sites + witness (96 MB) and a client (768 MB) holding the official `bw` CLI 2026.9.1 (sha256-pinned
  OSS build in `.bin/`, gitignored), a scripted synthetic family with canary values, and the REAL broker
  `services/zoe-vaultd/` under its own uids (core, browser, phone; `zoe-svc` stands in for zoe-data). Negative
  controls are monkeypatches in `lab/labcore.py`, never switches in the broker. Hand-run via `run.sh` in PIECES
  (v0, A-F): each piece brings the lab up, seeds, runs one cell group and tears down inside ONE hold of
  `flock /tmp/zoe-test-lane.lock` (watchdog cap 15 min), releasing the lane between pieces; refuses while
  `night_busy.sh test|deploy` says pause and 02:05-02:45, waits for `MemAvailable` >= 2000 MB, asserts its teardown.
  Unit net for the broker: `tests/unit/test_zoe_vaultd.py` (ci_safe). README is the record.
- `recall-match-lab/` — retrieval-only, offline, SYNTHETIC lab (invented household: 40 facts, 60 direct / oblique /
  irrelevant turns) scoring which rule puts the needed fact in front of the brain: the production
  `recall_every_turn._ranked` called as a library on an in-memory index (plus lowered thresholds), bge-small cosine
  top-3 (fastembed, local cache only, CPU), a 150-token standing card, and their union. Never opens a database, Chroma,
  the network or the brain. Hand-run under `flock /tmp/zoe-test-lane.lock`; no regression net. README is the record.
- `self-heal/` - **the self-heal loop, lab** (2026-11-13, lane F of the gap audit): a failing test on
  the base branch -> a coding engine (codex | claude adapter, the buyer's subscription) fixes it in
  `~/.worktrees/heal-<id>` -> diff policy (forbidden paths, 300-line cap) + local gates -> landing
  adapter (`github`: DRAFT PR only; `local`: snapshot, fast-forward, verify, automatic rollback, no
  `gh` / network) -> verify re-runs the ORIGINAL reproduction, not-healed faults are parked. `full` + `local` (no human
  reads the diff) requires the supervised gate (one sandboxed process per base node, verdict = exit
  status + token; its in-process residual is in the README). Has its
  own AGENTS.md with the Forbidden list. Local net: `python3 -m pytest labs/self-heal/tests` (fake
  engine, throwaway repos; run it in parts); `e2e_scratch.py` is the synthetic end-to-end proof. v4 (lab,
  fake engine only): the `propose(fault_packet) -> patch` engine protocol, landing with no GitHub
  (proof on the merged tree, health window, ledger, rollback, kill recovery) and the loop driver
  (`loop_scratch.py` prints the result JSON with the measures).
- `memory-claims-lab/` - **the memory-correction golden set's baseline runner** (2026-11-14): `run_baseline.py` scores TODAY'S
  `value_correction` / `memory_quality` / emergency-filing code against `services/zoe-data/tests/fixtures/memory_claims_golden.json`
  on in-memory doubles (no database, no model, no network) as a REPORT (PASS / FAIL / NOT_RUNNABLE), never a gate.
  `baseline-today.json` is the committed score; `test_memory_claims_golden.py` pins it. Synthetic data only.
- `web-lookup/` - **the privacy-first web lookup's lab proof** (2026-11-14): `run_lab.py` drives a FROZEN 40-question
  corpus (`corpus.json`, synthetic household, scripted provider responses) through zoe-data's `web_lookup_scrub` ->
  `web_lookup_provider` (FakeProvider) -> `web_lookup_answer`, called as a library - no network, no model, no database -
  and reports answered with a source / refused / unavailable / withheld, privacy leaks (must be 0) and injected
  instructions followed (must be 0); `--negative-control` proves both counters can go red. `report.json` is the
  committed result; `services/zoe-data/tests/test_web_lookup_lab.py` pins it. README is the record; operator doc
  `docs/knowledge/web-lookup.md`.
- `plan-loop/` - **the plan loop lab** (2026-11-14): `corpus.json` is 56 frozen synthetic multi-part asks (reminders, lists, calendar, timers,
  memory, tool faults, and the adversarial set: child / guest / unrecognised voice / list deletion / repeated tool / planted
  instructions); `harness.py` runs them through the real `services/zoe-data/plan_loop*.py` with a scripted planner and in-memory
  tool fakes and prints the numbers (false claims must be 0; ground truth is the fake world). No database, model or network.
  Local net: `python3 -m pytest labs/plan-loop/test_harness.py`. Record: `docs/knowledge/plan-loop.md`.
- `first-boot/` - **the first-boot simulator** (2026-11-14; design `docs/architecture/first-boot.md`): drives
  `services/zoe-data/first_boot.py` (the ordered setup checklist), `first_boot_probe.py` (reads it from the real tables) and the
  flow script (`lexicons_data/first_boot.json` + `first_boot_en.json`) against a throwaway SQLite store with scripted synthetic
  people (silence, "later", mistakes, a child answering, walking away, power loss). `--today` makes every step whose mechanism is
  `missing` fail, so it reports where a buyer stops. Hand-run under `flock /tmp/zoe-precheck.lock`; its own checks are
  `test_sim.py` (plain asserts, not CI). No live database, model or network.
- `zoe-os/` — **Zoe OS kernel** (binding local contract: [zoe-os/AGENTS.md](zoe-os/AGENTS.md); `docs/architecture/zoe-os.md`): stdlib Python, SQLite in a temp dir,
  synthetic people. An event spine (closed set of kinds, private by default, durable append, capability-filtered
  subscriptions, bounded queues with lag-to-replay, replay, forget with cascade + on-disk erase + a re-publish
  shield), skill manifests and per-person grants with one enforcer, an action dispatcher with read-back receipts and
  a claim-without-receipt detector, a per-person attention router, three toy skills (one deliberately malicious) and
  thin bridge adapters for five production call sites. Never imported by production, no flag, no unit; in-process, so
  it proves the rules and NOT isolation. Regression net: its ~510 tests are in the REQUIRED `validate` gate (2026-11-15):
  `labs/zoe-os/conftest.py` marks every test under it `ci_safe`, and `validate.yml`'s `tests/unit` shards + `collect` take the path
  `labs/zoe-os/tests` beside `tests/unit`. Keep them hosted-runner safe (no network, model, household data, root); the
  second-OS-user tests self-skip off root. `brain-lab-app` Node tests are NOT in CI yet. Hand-run:
  `python3 -m pytest -p no:cacheprovider -q labs/zoe-os/tests`; every guarantee has a monkeypatched negative control
  (README table). `bench.py` is one capped benchmark (60 s, 100k events). README is a record, not a contract.
  `zoe_os/brain/` is the brain bridge (`docs/architecture/zoe-os-brain-bridge.md`): an adapter that presents the kernel's
  declared actions as tools and turns a tool call into one kernel `act` (the brain proposes, the kernel disposes),
  proven with a scripted and a recorded driver; NO real model turn has run through it (single llama slot shared with
  the household), and it must not be wired to `flue-zoe-brain-2x/`. `bench_brain.py` measures the hop.
  `shadow_daemon.py` is the one long-running entry point: the kernel + the lab list, reminder and alarm drivers (plus its own `list.remove` over the list rows) for zoe-data's SHADOW of list add / list remove / reminder create / alarm create (`docs/knowledge/zoe-os-list-shadow.md`, `docs/knowledge/zoe-os-integration.md`),
  started only by the owner-installed `zoe-os-shadow-kernel.service` (see Forbidden); `services/zoe-data/tests/test_os_shadow_contract.py` runs the zoe-data client against it
  and is skipped with a named reason when this lab is absent.
- [speed-loop/AGENTS.md](speed-loop/AGENTS.md) — unwired single-knob response-speed
  search with a numeric ledger, declared windows, safe surface loader, fake backend
  and refusing replay stub. Local net: `test_speed_loop.py` (no ci_safe marker).
- [zoe-test/AGENTS.md](zoe-test/AGENTS.md) — **Zoe's test v1** (lane 10 of `docs/research/zoe-evolution-2026-12-21`): an
  independent instrument for "is she still Zoe, and is she better?". `runner.py` drives made-up users (`demo_ztest_*`)
  through the live API, judges only by STATE / RULE / OWNER / INSTRUMENT (never the brain under test), imports the voice
  replay and first-sound result files, and writes a private scorecard; `stats.py` (Wilson, zero-failure bound, exact sign
  test, non-inferiority). The deciding cases are SEALED off-repo under `~/.zoe/zoe-test/sealed/`; `manifest.json` holds
  their salted hashes and the runner refuses to run or score on a mismatch. It never writes to or reads anything
  household-visible or another member's: only memory / question / refusal kinds run live, every other kind is refused
  before any request (hard-coded deny list; list / calendar / note / reminder cases wait for a private test household an
  admin creates once). Hand-run only; local net `tests/test_stats.py` + `tests/test_seal_and_rules.py` +
  `tests/test_no_household_reach.py` + `tests/test_case_and_cleanup_guards.py` (no ci_safe marker). Each safe kind
  accepts only allowed text shapes (any action verb refused) plus a write-shape second layer, a reply claiming a
  household write halts the run, cleanup runs in a `finally`, and `runner.py --check-sealed` prints counts only.
  **Live runs are gated and closed in code** (`live.LIVE_RUNS_OPEN`, a manual off switch, and a fail-closed preflight
  that probes owner-scoped conversations and the self-cleanup); every made-up user's memory and conversations are
  erased and proved gone; everything offline works. Local net also `tests/test_gate_reasons_preconditions.py`.
