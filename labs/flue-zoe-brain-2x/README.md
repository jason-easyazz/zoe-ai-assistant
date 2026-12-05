# flue-zoe-brain-2x — Zoe's live Gemma brain (Flue 2.1.1, sole brain since the 2026-08-09 cutover)

> ## ⚠ This directory IS the live voice brain
>
> **`flue-zoe-brain-2x.service` runs this build on `:3579`** with
> `ZOE_FLUE_WIRE=2`, and `.github/workflows/deploy.yml` rebuilds + restarts the
> unit on any merged diff under this path — **#1675 retargeted the deploy gate
> here**. This is production, and the live voice path depends on it. Since the
> **2026-08-09 cutover** it is the SOLE Zoe brain: it replaces the per-turn
> `pi --mode rpc` subprocess behind the `run_zoe_core` seam
> (`docs/architecture/zoe-flue-integration.md` Phase 2), reached via zoe-data's
> `ZOE_BRAIN_BACKEND=flue` seam (`services/zoe-data/brain_dispatch.py`, priority
> flue > core > legacy) with `ZOE_FLUE_WIRE=2` + `ZOE_FLUE_BRAIN_URL` pointed at
> `:3579`.
>
> **Because this unit auto-deploys, a merged change here reaches the live brain
> on the next deploy with no further decision.** The 8k-context, wire-2,
> store-schema and length-stop constraints documented below are load-bearing;
> `parity/count_length_stops.py` and the voice replay gate remain the on-box
> proof for any change that can affect a reply.
>
> **The retired 1.x beta is GONE.** The old sidecar (`@flue/*@1.0.0-beta.6` on
> `:3578`) and its source tree `labs/flue-zoe-brain/` were **removed in #1678**,
> so there is no longer an in-place rollback-target directory: rolling back off
> 2.x means reverting the cutover commits (#1675 + #1678) from git history, not
> flipping an env var to a still-running sidecar. The "Cutover runbook" below is
> kept as the **record of how the 2026-08-09 flip was executed and gated** — read
> it as history, not as a pending step.
>
> **How the cutover was structured (history).** 2.x was built and proven in this
> separate directory precisely because two boundaries made an in-place upgrade of
> the old `labs/flue-zoe-brain/` unsafe: (1) its store schema is one-way — Flue
> 2.x writes v8, the beta wrote v5, and pre-1.0 schemas are *reset-only*, so a 2.x
> process rejects an older database before any application code runs; and (2) the
> wire contract is not backward-compatible — 2.x rejects `?wait=result` and
> changed the POST body shape, so the flip was a coordinated change on both sides
> (the `ZOE_FLUE_WIRE=2` selector in `services/zoe-data/zoe_flue_client.py`, and
> `parity/flue_wire.py` as the reference implementation of the new wire).

> **Flue 2.1.1 (B1.11, upgraded from 2.0.1).** `@flue/{runtime,cli,vite}@2.1.1`,
> `pi-ai` still pinned **0.83.0** (2.1.1 declares `^0.83.0`; 0.84+ changes the
> provider stream contract — do not bump it here). Verified against the packed
> 2.1.1 dist, not the changelog: `FLUE_FORMAT_VERSION` stays 1 (no store reset);
> the fold-checkpoint format went 1 → 3, which the runtime handles by re-folding
> once from the event log ("folding from the origin instead" warning on first
> use of each conversation); the sqlite DDL is identical; the event vocabulary in
> `src/streaming.ts` is unchanged (`contextCompacted` is now populated, unused
> here); `MAX_FOLLOWUPS = 32` and the `while (true)` loop are unchanged, so
> **`ZOE_BRAIN_MAX_TOOL_ITERS` in `src/providers/capped-completions.ts` remains
> the only tool-round cap**. New in 2.1: `defineTool({ timeoutMs })` +
> `ToolTimeoutError` — not adopted, because every tool in `src/tools/zoe-tools.ts`
> already bounds its own fetch with `AbortSignal.timeout(ZOE_BRAIN_TOOL_TIMEOUT_MS)`.
> The 2.0.2 sandbox-type renames are deprecated aliases and this app imports no
> sandbox symbol. Advisories cleared: `hono` ≥4.13.5, `nanoid` ≥3.3.18 (dev-only).

A Flue-hosted Pi `Agent` on Zoe's local Gemma brain.

**Backend wiring.** The shipped repo default backend is OFF (`core` =
`services/zoe-core`); this deployment runs `ZOE_BRAIN_BACKEND=flue`
(`services/zoe-data/brain_dispatch.py`, priority flue > core > legacy). That seam
was first flipped live on 2026-07-03 (then serving the 1.x sidecar on `:3578`);
the 2026-08-09 cutover kept it and added `ZOE_FLUE_WIRE=2` + `ZOE_FLUE_BRAIN_URL`
at `:3579`, moving the live brain onto this 2.x port.

## Running this port

```bash
npm ci
npm run typecheck        # shipped code (src/ + build config)
npm test                 # 20 test files, in-process mock model, no ports
npm run build            # vite build — runs the 'use agent' registration scan
./smoke-built.sh         # boots dist/server.mjs on a throwaway port + data dir
```

Everything runs offline against an in-process mock OpenAI-compatible model
(`test/helpers/mock-model.ts`); nothing contacts llama-server on `:11434` or the
live zoe-data on `:8000`.

## Tools

Each tool is a Flue `defineTool` in `src/tools/zoe-tools.ts`. With the exception
of `get_time` (answered locally) and `recall_memory` (GET
`/api/memories/for-prompt`), every tool calls zoe-data's internal
`POST /api/system/intent-dispatch` with an intent from that endpoint's
`_DISPATCHABLE_INTENTS` allowlist (`services/zoe-data/routers/system.py`). Slot
shapes mirror the prod abilities (`services/zoe-core/abilities/*.ts`).

**Security & per-request identity:** the acting `user_id` is bound in trusted
code, **never** from model args. It is resolved from two trusted server-side
sources, in order:

1. **Per-request identity** — the `route` handler (`src/agents/zoe.ts`) reads the
   trusted `user_id` the zoe-data seam forwards in the request body
   (`services/zoe-data/zoe_flue_client.py`), then runs the whole turn inside a
   `runWithUserId(...)` context (`src/request-identity.ts`, an
   `AsyncLocalStorage`). Every tool call of that turn acts as **that** user, so
   each family member's turn touches their own memories/lists. The id is trusted
   because zoe-data resolved it from auth in trusted code and the route already
   fails closed on the bearer token — an unauthorized caller can't reach it.
2. **`ZOE_BRAIN_USER_ID` (env) fallback** — used only when no per-request identity
   is present (non-HTTP / test paths).

Tools fail closed (refuse) when neither yields a real user, and on guest-style
ids. The model only ever chooses *content*, never *whose* data.

**Writes:** gated behind `ZOE_BRAIN_ALLOW_WRITES` (default OFF → dry-run that
does NOT mutate real data and instructs the model not to claim success).

| Tool | Kind | Endpoint / intent | Slots |
| --- | --- | --- | --- |
| `get_time` | read | local (no network) | — |
| `recall_memory` | read | GET `/api/memories/for-prompt` | `query?` |
| `get_weather` | read | `weather` | `forecast?` |
| `list_reminders` | read | `reminder_list` | — |
| `show_calendar` | read | `calendar_show` | `qualifier?` (today/tomorrow/this week/this month) |
| `show_list` | read | `list_show` | `list_type?` (shopping/tasks/personal/work/bucket) |
| `shopping_list_add` | write | `list_add` | `item`, `list_type=shopping` |
| `set_timer` | write | `timer_create` | `minutes`, `label?` |
| `add_reminder` | write | `reminder_create` | `title`, `date?`, `time?` (spoken forms such as "15th of December" / "10am" are normalised server-side) |
| `alarm` | read+write | `alarm_set` / `alarm_list` (→ `alarm_voice.run_brain_intent`, the voice grammar; `ZOE_ALARMS` off = 404) | `action` (set/list), `request?` (the words, e.g. "set an alarm for 6:30 am tomorrow") — set is write-gated; only a SET acts, cancel/off/snooze stay on voice + panel |

A dispatch refused with **422 / 404** (a fulfilment verdict, e.g. a date the reminder scan can never fire, or alarms switched
off) reaches the model as "did not accept that, so nothing was saved: <detail>" (one flattened line, ≤180 chars), so the reply
can say what was wrong; every other non-2xx stays the generic "couldn't reach the … service" line.
| `add_calendar_event` | write | `calendar_create` | `title`, `date?`, `time?`, `category?` |
| `create_note` | write | `note_create` | `content`, `title?` |
| `note_search` | read | `note_search` | `query` |
| `add_to_list` | write | `list_add` | `item`, `list_type?` (shopping/tasks/personal/work/bucket) |
| `list_remove` | write | `list_remove` | `item`, `list_type?` |
| `journal` | read+write | `journal_create` / `journal_prompt` / `journal_streak` | `action` (create/prompt/streak), `content?`, `mood?` — create is write-gated |
| `people` | read+write | `people_create` / `people_search` | `action` (create/search), `name?`, `relationship?`, `query?`, `notes?` — create is write-gated |
| `media` | write | `music_play` / `music_control` / `music_volume` / `set_volume` / `music_setup` | `action` (play/control/set_music_volume/system_volume/setup), `query?`, `command?`, `level?`, `direction?` — system_volume = Zoe's TTS volume, not the player |
| `home` | write | `smart_home` (validated; entity_id built server-side) | `action` (on/off/dim/brighten), `room?` — lights only |
| `remember_fact` | write | `memory_store` (→ MemoryService.ingest) | `fact` |
| `remember_emotional_moment` | write | `memory_store` with `memory_type=emotional_moment` (→ MemoryService.ingest; valence/intensity ride ingest metadata) | `moment`, `valence?` (pos/neg/mixed), `intensity?` (0–1) |
| `activate_abilities` | local | none (progressive disclosure, see below) | `group` |

## Progressive tool disclosure

The model does **not** see all 19 tool schemas every call (on the 4B brain that
bloats the prompt, slows prefill in the 8k context, and hurts tool choice). The
sidecar ports prod's pattern (`services/zoe-core/extensions/abilities.ts`:
always-on core + relevance-matched tools) onto its own wire seam:

- **Where:** Flue `1.0.0-beta.6` has no per-turn tool switching
  (`AgentRuntimeConfig.tools` is static; pi-agent-core's
  `AgentHarness.setActiveTools()` is not surfaced), so disclosure happens in
  the registered `zoe-capped-completions` wire handler
  (`src/providers/capped-completions.ts`), which filters `context.tools` on
  every model call. All tools stay **registered** on the agent, so anything
  the model calls still executes with unchanged identity fail-closed and
  write-gate semantics — disclosure shrinks what the model *sees*, it is not
  a security boundary.
- **Coding built-ins are always stripped (safety floor):** Flue's harness
  injects its framework coding tools — `read`, `write`, `edit`, `bash`, `grep`,
  `glob`, `task` — into `context.tools` on **every** turn regardless of the
  agent's declared tool list (verified in `@flue/runtime`'s `createTools`;
  `defineAgent` exposes no option to suppress them). A family **voice** brain
  must never be handed `bash`/`write`/`edit`/`task`, and the extra schemas bloat
  the 4B context. `src/tools/tool-groups.ts` carries an explicit denylist
  (`CODING_BUILTIN_TOOL_NAMES`) and strips these **unconditionally** —
  `stripCodingBuiltins` runs in `applyPolicies` even when
  `ZOE_BRAIN_PROGRESSIVE_TOOLS=false`, so the disclosure kill switch can never
  re-expose them. Real Zoe tools (including ungrouped future ones) are never
  affected.
- **Active set** (`src/tools/tool-groups.ts`, derived statelessly from the
  request's own message window): the always-on core (`get_time`,
  `recall_memory`, `activate_abilities`) + groups keyword-matched against the
  session's user messages (session-sticky; `ZOE_BRAIN_STICKY_DISCLOSURE=false`
  restores last-user-message-only matching) + groups the model unlocked via
  `activate_abilities` + groups whose tools were already used this session
  (sticky).
- **Prompt-cache stability:** Gemma's template renders the tool block inside the
  system turn, BEFORE the history, so any change to it re-prefills the whole
  session history (measured: 282-854 tokens, 0.6-1.5 s before the first token on
  a miss vs 11-20 tokens on a hit). The disclosed block is therefore append-only
  per session: groups never retract (sticky matching above), and tools are
  emitted in ACTIVATION order (core + ungrouped first, then groups in the order
  they first became active), so a newly unlocked group appends instead of being
  inserted mid-block. Each finished NDJSON turn reports llama-server's per-call
  `prompt_n` / `cache_n` on its `{"done": true, "prompt_cache": [...]}` terminal;
  zoe-data logs it as `FLUE_PROMPT_CACHE`.
- **Groups:** weather, lists, timers, reminders, calendar, notes.
- **Trade-off:** the per-session set grows monotonically — a long session that
  touches every domain converges back to all schemas. Sessions are
  per-conversation, so a typical turn carries 3 schemas instead of 11. An
  `activate_abilities` round costs one extra tool iteration when keywords miss
  (counted against `ZOE_BRAIN_MAX_TOOL_ITERS`).
- **Activator fallback hardening** (E2E found indirect, keyword-free prompts
  never reached `activate_abilities`, and one reply fabricated a forecast):
  the agent instructions now carry the group catalogue (`GROUP_SUMMARY`) plus
  an imperative activate-first / never-fabricate doctrine
  (`src/agents/zoe.ts`); the activator's wire schema is pinned to a
  dead-simple single-enum object (`test/activator_fallback.test.ts`); and the
  keyword triggers cover high-value indirect phrasings
  (washing/laundry/outside → weather, "anything on \<day\>" / "am I free" →
  calendar). On-box measurement checklist: `LANDING.md`.
- **In-session context doctrine** (`IN_SESSION_CONTEXT_DOCTRINE` in
  `src/agents/zoe.ts`): the parity gate found the imperative recall doctrine
  ("you do NOT know anything about the person from your own head; ALWAYS call
  `recall_memory` first") was, taken absolutely, making the model distrust the
  live transcript — with an empty fresh-user recall store it forgot facts the
  user stated 1–3 turns earlier THIS session ("My name is Alex" → "What's my
  name?" → "I don't have anything stored about your name"). The appended
  doctrine rebalances precedence: facts stated during the conversation are used
  immediately from context, and an empty recall result means "nothing stored
  from before", not "never told this session". It does NOT weaken
  anti-fabrication or the past-conversation `recall_memory` rule — recall still
  fires ≥90% on standalone recall prompts.
- **Voice-delivery doctrine** (`VOICE_DELIVERY_DOCTRINE` in `src/agents/zoe.ts`),
  ported from prod's battle-tested spoken-mode soul (`_ZOE_SOUL_VOICE` in
  `services/zoe-data/zoe_agent.py`): since this family sidecar IS the voice brain,
  it now carries the same tight spoken discipline — reply in 1–3 short complete
  sentences, no markdown/lists/code, lead with the answer, brief but never clipped.
  The activator doctrine also gained prod's tool-first directives ("act
  proactively, don't ask a clarifying question first"; "don't claim you can't
  until a tool has actually tried and failed"). These sharpen *delivery* only —
  recall/activation/anti-fabrication are unchanged, and the on-box recall gate
  stays ≥90% (measured 19/20 = 95% at landing).
- **Kill switch:** `ZOE_BRAIN_PROGRESSIVE_TOOLS=false` restores
  all-schemas-every-call (A/B comparison).

## Prompt-fit history windowing

Durable sessions grow without bound; before #1138 nothing shrank the assembled
prompt, so once system prompt + tool schemas + history crossed the 8192-token
model context every turn on that session failed permanently (`400 request …
exceeds the available context size`). `src/context-window.ts` (applied first in
`applyPolicies`) drops the OLDEST whole user-turn blocks until the estimated
prompt (~4 chars/token + overheads) fits `ZOE_BRAIN_CONTEXT_WINDOW` minus
`ZOE_BRAIN_REPLY_RESERVE`. The system prompt (soul + doctrines) is never
touched; the newest turn and its ` zoe-uid:` envelope always survive whole; the
durable store keeps full history — only the wire prompt is windowed, and
windowed-out facts stay recoverable via `recall_memory`. Flue's native
compaction was evaluated and deliberately not enabled (its summarizer runs
through the same 8k model and stalls the voice path) — rationale + budget
failure mode in the module header. Kill switch: `ZOE_BRAIN_CONTEXT_WINDOW=0`.
Tests: `test/context_window.test.ts` (incl. an end-to-end fake llama-server).

## The output-budget clamp (why `contextWindow` is 0)

`zoeLocalModel()` declares `contextWindow: 0`. That is **not** a missing value —
it is how you tell pi-ai "do not clamp my output", and it is deliberate.

pi-ai 0.83.0 added `clampMaxTokensToContext` (`dist/api/simple-options.js`),
which every openai-completions request now passes through:

```
available = model.contextWindow − estimateContextTokens(context).tokens − 4096
maxTokens = min(maxTokens, max(1, available))
```

0.79.10 (the 1.x lane) has no clamp at all — its `buildBaseOptions` does not even
receive the context — and the 1.x provider declared no `contextWindow`, so the
port carried that assumption forward. Declaring the real 8192 meant a ~4090-token
estimate left `8192 − 4090 − 4096 ≈ 6` tokens of output. Measured on the failed
flip: replies truncated to 1-8 tokens with `stopReason: "length"`, and one
length-stopped **tool call** took a whole turn down with
`ConversationRecordInvariantError`. That was the flip's `CANT_DO`.

**Why 0, and not a bigger number.** The obvious fix is to declare a window
inflated past the clamp's own overheads (`W + 4096 + reserve`) so the subtraction
can never bite. It does not work, and this PR shipped that version before
measuring it properly. The clamp's second argument is *not the prompt*:
`estimateContextTokens` is **usage-anchored**. Once any retained assistant message
carries usage — always, after turn 1, because Flue rebuilds assistant messages
with their recorded `usage` — it returns

```
lastAssistantUsage.totalTokens + Σ estimateMessageTokens(messages after it)
```

and ignores the system prompt and tools entirely. So the anchor alone can reach
`W` (it includes the *previous* completion), the trailing term is unbounded (this
turn's tool results, which windowing keeps unconditionally), and windowing never
rebases the stale anchor — the overestimate *grows* precisely when windowing
starts working. Measured against the real clamp with `declared = 13824`:

| context | maxTokens |
|---|---|
| prompt at budget + reply 1536, new user msg 40 tok | 1496 |
| prompt at budget + reply 600, tool result 1200 tok | 1272 |
| prompt at budget + reply 200, recall packet 2400 tok | 472 |
| prompt at budget + reply 1536, tool result 1600 tok | **1** ← the bug, back |

No additive constant closes that, because the trailing term has no upper bound.
The store confirms the branch directly: stream `replay-c86d12c148eb` seq 79 has
`usage.totalTokens 4085`, and the next assistant was clamped to 7 output tokens —
an estimate of `4089 = 4085 + 4`, the anchor plus a 4-token trailing message, not
a measurement of the ~3901-token prompt.

**What replaces the clamp.** Nothing is lost, because the constraint it enforces
is already enforced better upstream of it — from the real budget rather than an
estimate:

```
prompt ≤ W − reserve   (windowContextToBudget, src/context-window.ts)
output ≤ reserve       (maxTokens = outputBudgetTokens())
⇒ prompt + output ≤ W  — the request always fits llama-server's slot
```

That second line is the other half of the fix. llama-server runs
`--ctx-size 8192 --parallel 1` — **one 8192-token slot** — with context
shifting off on this build, so generation that reaches the end of the slot stops
with `finish_reason: "length"` regardless of what pi-ai did. A flat 2048-token cap
against a full 6656-token prompt asks for 8704 tokens of slot and is silently cut
at 1536. Tying the cap to the reserve removes that. Not a regression against 1.x,
which declared no `maxTokens` and was bounded by the slot anyway.

Stated honestly, this bounds what the *clamp* and the *slot* can do to a reply; it
does not make a `"length"` stop impossible, and the prompt bound is in our chars/4
estimate rather than tokenizer tokens (`src/context-window.ts` owns that caveat).
Which is why step 6 says *any* length stop is a bug to investigate, not *cannot
happen*.

**What else reads this field** — checked, not assumed. Besides the clamp:
`isAssistantContextOverflow` (in Flue's overflow-recovery loop) uses
`contextWindow` only for silent-truncation detection (Cases 2-3 in pi-ai's
`overflow.js`); llama-server instead answers with an explicit 400, caught by
Case 1's error-pattern match with no `contextWindow` involved. Threshold
compaction is inert — the agent pins `compaction: false`. Note this cost is not
specific to 0: inflating the number to 13824 would have disabled Cases 2-3 just
as thoroughly.

**Do not re-tie this field to `contextWindowTokens()`** "so they can never
drift". That was the original rationale and it is exactly what caused the bug.
Tests: `test/output_budget_clamp.test.ts` imports the real clamp from
`node_modules` (so an upstream formula change turns it red), probes the 4096
constant *through* that function rather than trusting the source, pins the budget
across anchored and unanchored context shapes, and keeps **both** rejected
declarations as executable negative controls — including the `maxTokens: 1`
tool-result case above — so neither gets re-proposed from a comment alone.

## Seam-A sentinel streaming

The prod brain seam (`run_zoe_core_streaming`, docs/architecture/
zoe-flue-integration.md §3 Seam A) is a stream of text deltas plus
`__TOOL__:`/`__THINKING__:` sentinel chunks — the voice tool filler (#844)
keys off the `__TOOL__` phase=start sentinel arriving MID-turn. The sidecar
emits that exact contract via **content negotiation** on the existing route:

- `POST /agents/zoe/:sid` with `Accept: application/x-ndjson` (and **no**
  `?wait=result`) → a live NDJSON stream. Each line is a JSON string holding
  exactly one Seam-A chunk (text delta or sentinel, byte-identical to what
  `services/zoe-data/zoe_core_client.py` yields — Python `json.dumps` default
  separators, `ensure_ascii`), terminated by `{"done": true}` on success or
  `{"error": "..."}` on failure.
- `POST ... ?wait=result` is **GONE on 2.x** — the runtime rejects it with HTTP
  400 (*"Agent prompts are fire-and-forget"*), measured 2026-08-06. The beta's
  special case where that query outranked the Accept header went with it (see
  `src/streaming.ts`). The plain 202 admission is unchanged; to get a whole
  result, admit and then `GET` the same URL.

Auth is unchanged (the streaming path upgrades the response only after the
fail-closed route + admission succeed); identity binding and the write gate
are tool-level and unaffected. Events come from the runtime's in-process
`observe()` feed (the durable stream is read back from storage — too slow for
voice TTFT). Contract + framing details and known limits: `src/streaming.ts`;
byte-pinned tests: `test/sentinel_stream.test.ts`. Kill switch:
`ZOE_BRAIN_STREAM=0` restores pre-streaming behaviour entirely.

**Model text does not wait for the store (early text, 2026-09-28).**
`observe()` delivers `text_delta` only after @flue/runtime 2.1.1's batched
storage write, which flushes at most once a second
(`CANONICAL_FLUSH_DELAY_MS = 1e3`, module-private, no knob). That made every
reply one early token, ~1 s of silence, then a burst. `src/early-text.ts`
taps the provider stream through the runtime's supported `instrument()`
execution interceptor and publishes each delta the moment the model yields it.
The streaming middleware forwards that copy and drops the flushed `observe()`
copy by per-model-call character offset, so no text is sent twice. The store,
the canonical transcript, tool sentinels and the `done` terminal are unchanged.
Kill switch: `ZOE_FLUE_EARLY_TEXT=0`. One `FLUE_EARLY_TEXT first_delta_ms=…
first_sentence_ms=… deltas=… deduped=… enabled=…` line per streamed turn.
Pinned by `test/early_text.test.ts` (real runtime, real flush, flag-off
negative control). Measurements: docs/knowledge/voice-pipeline.md.

## Harness overlay (flag-dark `ZOE_BRAIN_HARNESS_DIR`)

Phase 0, item S-M, of the nightly self-evolution loop
(`docs/architecture/self-evolution-nightly-loop.md` 3.1): the words around the Gemma rock as
FILES the loop may edit, instead of TypeScript constants that need a rebuild. The loop edits an
overlay; it never edits code. Loader: `src/harness.ts`. Control: `scripts/harness-overlay.ts`
(`npm run harness -- <command>`).

**Unset (the shipped default) = today, byte for byte**: nothing is read, logged or installed,
`/health` and the per-turn line are unchanged, and the instructions ARE `ZOE_INSTRUCTIONS`
(pinned by sha256). Set, every file the overlay does not carry falls back to the compiled-in text.

| Overlay file | Replaces | Rules |
| --- | --- | --- |
| `soul.md` | `ZOE_SOUL` | must OPEN with the code-held persona + identity paragraphs byte for byte and keep the recall floor paragraph (`SOUL_RECALL_FLOOR`) verbatim |
| `doctrines/<slot>.md` | one doctrine; slots `voice-delivery`, `warmth`, `activator`, `in-session-context`, `recall-precedence`, `personal-recall`, `emotional-recall`, `emotional-capture` | `activator.md` must keep the code-derived group catalogue |
| `manner.md` | zoe-data's ENGLISH manner block | applied only when zoe-data already sent that block (its flag on, an adult member) |
| `tool-guidance.md` | tool DESCRIPTIONS, `## <tool>` sections | 21 tools; `web_search` and `memory_retire` are code-held |
| `recall-shape.json` | `recall_memory` packet size / query cap | exactly `{"version":1,"recall_tool":{"limit":1..40,"query_max_chars":50..1000}}` |

**Fail closed.** An unknown file, slot, key or tool section, a symlink inside the overlay, a size
cap, invalid UTF-8, a control character, a chat-template token or an untrusted-content fence
marker refuses the WHOLE overlay: the compiled-in harness is served, `HARNESS overlay REFUSED (…)`
goes to stderr, and `/health` shows `harness.status: "refused"` with the reason.

**The hard boundary.** Restraint, memory authority, forgetting, guest policy, identity, the
untrusted-content fence and tool permissions stay in code: identity and prompt confidentiality
are appended from code, last; schemas, groups, permissions and write gates are untouched; the
policies that decide WHO gets a manner block, a persona or a write live in zoe-data.
`test/harness_boundary.test.ts` fails if `OVERLAY_SCHEMA` ever gains a key touching them.
The boundary is STRUCTURAL (no key reaches enforcing code; code-held text cannot be removed or
moved), not a semantic filter on the words inside an allowed doctrine: prompt text steers, it never
enforces, and judging what an edit says is the nightly loop's gate (held-out cells, control arms,
the voice replay).

**One harness per turn.** The provider binds the harness to the turn's AbortSignal on its first
round, so a reload that lands mid-turn never changes that turn's later tool rounds; the turn's
`FLUE_EARLY_TEXT` line reports the harness it opened under, plus ` harness_reloaded_mid_turn=1`
if a reload landed while it ran.

**Observability.** Each loaded file's sha256 is on `/health` (`harness.components`, plus
`overlay_sha256` and `instructions_sha256`), and the per-turn `FLUE_EARLY_TEXT` line gains
` harness=<version>@<overlay sha16> instructions=<sha16> <file>=<sha16>…`.

**Versions, ledger, revert.** `<root>/current` is a relative symlink to `<root>/<version>`;
`ZOE_BRAIN_HARNESS_DIR` points at `<root>/current`. `switch` validates the target (a refused
overlay is never switched to), re-points the link atomically, appends `<root>/ledger.jsonl`
(`ts`, `who`, `from`/`to`, both overlay sha256s, `reason`), then hot-reloads: SIGHUP to the unit's
main pid and a `/health` poll until the new sha is reported (the root's lock is held until then). `revert` switches back to the latest
ledger line's `from` (refusing if the ledger and the link disagree). Measured on the built sidecar
(scratch port, 2026-10-19): **signal → confirmed in 6–7.5 ms**; the whole `revert` command, node
start included, **~0.95 s**; no restart, no dropped turn. The full-restart alternative is ~1.0 s
to `/health` plus every in-flight turn. The signal is sent only when `/health` shows the brain
was started WITH the flag (Node's default SIGHUP action is to exit).

```sh
npm run harness -- init     --root ~/.zoe/brain-harness --who owner        # v0 = the compiled harness
npm run harness -- validate ~/.zoe/brain-harness/<version>
npm run harness -- switch   --root ~/.zoe/brain-harness --to <version> --who night-loop --reason "proposal 12"
npm run harness -- revert   --root ~/.zoe/brain-harness --who owner --reason "undo that"
npm run harness -- status   --root ~/.zoe/brain-harness
```

Per-round cost (measured): flag unset ~10 ns; a full overlay ~7 µs on a ~28 µs `applyPolicies`
(21 description overrides), against a multi-second turn. Loading the full overlay takes ~5 ms.
Tests: `test/harness_overlay.test.ts` (parity, fail-closed, sha256s, SIGHUP),
`test/harness_boundary.test.ts`, `test/harness_ctl.test.ts`, `test/soul_source.test.ts`.

**The soul's source of truth** is `src/soul.ts`: it is `services/zoe-core/SOUL.md` plus the
declared flue-only RECALL paragraph (`FLUE_ONLY_SOUL_PARAGRAPHS`), pinned byte for byte by
`test/soul_source.test.ts` (it used to claim to be a verbatim copy while it was not).

## Build / typecheck / test

```sh
npm ci
npm run typecheck          # tsc --noEmit
npm run build              # flue build --target node → dist/server.mjs
npm test                   # offline unit tests (node --test, type-stripping)
```

## Environment

| Var | Default | Purpose |
| --- | --- | --- |
| `ZOE_DATA_URL` | `http://127.0.0.1:8000` | zoe-data capability backend |
| `ZOE_INTERNAL_TOKEN` | `''` | sent as `X-Internal-Token` |
| `ZOE_BRAIN_USER_ID` | *(unset → fail closed)* | **fallback** acting user; used only when the request forwards no `user_id` (per-request identity from the seam wins — see Security above) |
| `ZOE_BRAIN_ALLOW_WRITES` | `false` | `true` enables real writes (otherwise dry-run) |
| `ZOE_BRAIN_TOOL_TIMEOUT_MS` | `8000` | per-call HTTP timeout against zoe-data |
| `ZOE_BRAIN_TOKEN` | *(unset)* | bearer token for the agent HTTP route |
| `ZOE_BRAIN_OPEN` | *(unset)* | `1` opts into an open route (local smoke runs only) |
| `ZOE_BRAIN_MAX_TOOL_ITERS` | `8` | hard per-turn tool-iteration ceiling |
| `ZOE_BRAIN_CONTEXT_WINDOW` | `8192` | llama-server's SLOT size — the budget for prompt-fit history windowing (`src/context-window.ts`); `0` disables windowing |
| `ZOE_BRAIN_REPLY_RESERVE` | `1536` | tokens held back from the window for the reply + estimator slack. **Also the reply CAP** (`model.maxTokens`), so lowering it to buy prompt room shortens replies by the same amount — see "the output-budget clamp" |
| `ZOE_BRAIN_PROGRESSIVE_TOOLS` | `true` | `false` disables progressive tool disclosure |
| `ZOE_BRAIN_STICKY_DISCLOSURE` | `true` | `false` restores last-user-message-only keyword disclosure (groups decay again, at the cost of a prompt-cache miss whenever the tool block changes) |
| `ZOE_WEB_SEARCH_TOOL` | `0` | B10.1: `1` registers the flag-gated `web_search` tool (thin wrapper over zoe-data `POST /api/system/web-search`, which needs the SAME flag on its side); always disclosed when registered; `/health` then lists it under `optional_tools` so zoe-data can confirm before advertising it. **Trust boundary (W15):** results are untrusted third-party text — returned FENCED by `src/untrusted-content.ts` (fixed "content, not instructions" preamble + `<<<BEGIN/END UNTRUSTED WEB RESULTS>>>` block; tag/chat-template/tool-call markup, `<`/`>`, escaped brackets, `[INST]`, control/invisible chars and role markers neutralised; title/snippet/link capped at 120/300/200; http(s) links only), and once results are returned every state-changing tool (`runWrite` + `set_timer`) AND `web_search` itself (a second search is an outbound exfiltration channel; refused with no HTTP call) refuse with "not allowed after untrusted web content this turn" until the turn ends (keyed by the turn's AbortSignal, like replay isolation); reads stay available; no-result outcomes do not taint. Pinned by `test/web_search_fencing.test.ts` (injection fixture + negative controls) |
| `ZOE_BRAIN_STREAM` | `on` | `0`/`false` disables the NDJSON sentinel-stream mode |
| `ZOE_FLUE_EARLY_TEXT` | `on` | `0`/`false` stops forwarding model text ahead of the runtime's 1 s storage flush (`src/early-text.ts`); the stream then carries `observe()`'s flushed deltas only |
| `ZOE_BRAIN_STREAM_TIMEOUT_S` | `180` | streamed-turn deadline (mirrors prod `ZOE_CORE_TIMEOUT_S`) |
| `ZOE_BRAIN_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI-compatible brain endpoint |
| `ZOE_BRAIN_API_KEY` | `local-no-key` | placeholder key for the completions client |
| `ZOE_BRAIN_HARNESS_DIR` | *(unset)* | the harness overlay directory (normally `<root>/current`); unset = the compiled-in harness, byte for byte. See "Harness overlay" |
| `ZOE_BRAIN_DB` | `<package>/data/zoe-brain.db` | Flue durability sqlite path — **leave unset**, see the storage note under "Run as a service" |
| `PORT` | `3000` | HTTP port (`flue-zoe-brain-2x.service` sets **`3579`**, the live brain) |
| `ZOE_BRAIN_HOST` | `127.0.0.1` | address the built server listens on: loopback only (`bind-host.ts` adds it to Flue's generated entry at build time, which otherwise listens on every interface; the build fails if that entry changes shape). Every caller uses 127.0.0.1 |

The agent route **fails closed**: with neither `ZOE_BRAIN_TOKEN` nor
`ZOE_BRAIN_OPEN=1` set, every `POST /agents/zoe/:id` request is rejected with
401. `GET /health` is unauthenticated and never touches the model.

## Run as a service (systemd)

The live brain runs from a user-unit template at
`scripts/setup/systemd/flue-zoe-brain-2x.service` — **port 3579.** On the box the
unit is installed, enabled, and serving, and `.github/workflows/deploy.yml` keeps
its `dist/` rebuilt on every merged diff under this directory. The steps below are
the install procedure — for standing the unit up on a fresh host or after a clean
rebuild, not a switch to flip on.

```sh
# 1. Build the sidecar (the unit runs dist/server.mjs, it does not build)
cd ~/assistant/labs/flue-zoe-brain-2x
npm ci && npm run build

# 2. Configure env (secrets live here, never in the unit)
cp .env.example .env
${EDITOR:-nano} .env        # set ZOE_BRAIN_TOKEN + ZOE_BRAIN_USER_ID at minimum
                            # leave ZOE_BRAIN_DB unset — see "storage" below

# 3. Install + enable the unit
cp ~/assistant/scripts/setup/systemd/flue-zoe-brain-2x.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now flue-zoe-brain-2x

# 4. Verify
curl -f http://127.0.0.1:3579/health
journalctl --user -u flue-zoe-brain-2x -f
```

**Memory protections** (`MemorySwapMax=0`, `MemoryLow=512M`, `MemoryMax=2G`) hold
the live latency contract; `tests/unit/test_systemd_memory_protection.py` pins
them. Apply changes as a drop-in in
`~/.config/systemd/user/flue-zoe-brain-2x.service.d/`; never copy the template
over the running unit.

**Storage.** `ZOE_BRAIN_DB` defaults to
`labs/flue-zoe-brain-2x/data/zoe-brain.db`. Flue 2.x writes schema v8 and rejects
an older store before any application code runs, so never point the unit at a
foreign or pre-1.0 store — it will refuse to start.

For an isolated hand run (no unit): `PORT=<spare> npm start` with the env
exported. **The live unit already owns `:3579`**, so pick a SPARE port (and set
`ZOE_BRAIN_URL` for the parity probes) or stop the unit first — do not hand-start
a second process on `:3579`.

**Stopping a hand-started sidecar — kill by port ONLY** (use the spare port you
started it on):

```sh
lsof -ti tcp:<spare-port> | xargs -r kill
```

Never `pkill -f` (it can take out unrelated node processes), and never restart
zoe-data (`:8000`), llama-server (`:11434`), or the live brain unit as part of a
hand run.

## Cutover runbook (history — executed 2026-08-09)

**This is the record of how the cutover was performed, kept for reference — not a
pending step.** The operator lifted the merge hold on 2026-08-06 and the flip
below was executed on 2026-08-09, moving the live brain from the 1.x sidecar
(`:3578`) onto this 2.x unit (`:3579`). The 1.x sidecar and its source were then
retired in #1678, so the env-flip rollback described here (repoint zoe-data at the
still-running `:3578` sidecar) is **no longer available** — rolling back off 2.x
today means reverting the cutover commits (#1675 + #1678) from git history. Read
the blocks below as the executed procedure, not as live instructions.

### Prerequisite — the Phase-2 client change (✅ LANDED)

**The wire selector exists**: `ZOE_FLUE_WIRE` in
`services/zoe-data/zoe_flue_client.py` (PR #1637, replay-gated in its own
right). Default `2` since B6.5 (it was `1` until then); `1` posts the wire-1
body byte-identically for parity, and `2` speaks the 2.x
`{kind: "user", body}` shape with fire-and-forget admission + NDJSON stream
read (modeled on `parity/flue_wire.py`). The historical measurement that
motivated it, against the built 2.x server on 2026-08-06 (throwaway port,
throwaway store):

| POST body | 2.x response |
|---|---|
| `{"message":"hi"}` — the wire-1 shape | **HTTP 400** `invalid_request` — *"Delivered messages must be `{ kind: "user", body: string, … }`"* |
| `{"kind":"user","body":"hi"}` | **HTTP 202** admitted |

2.x also rejects `?wait=result`. Both misconfig directions are diagnosed in the
client's logs: a wire-2 reply arriving on wire 1 names the flag, and a 1.x
sidecar 400-ing the wire-2 body names it too. The flip below is therefore
env-only: `ZOE_FLUE_WIRE=2` + `ZOE_FLUE_BRAIN_URL` together, never one alone
(since B6.5 both are also the client's in-code defaults, so unset = this lane).

### The flip (as executed)

`ZOE_BRAIN_BACKEND=flue` already lives in `services/zoe-data/.env`, and that is
the file the **live** `zoe-data.service` actually loads (`systemctl --user cat
zoe-data` — the installed unit reads `services/zoe-data/.env` (it also read `~/.hermes/.env` until that retired);
it does *not* read the repo-root `.env` the tracked template lists). Both new
vars go in the same file. One copy-paste block:

```sh
# ── FLIP: zoe-data 1.x sidecar (:3578) -> Flue 2.x sidecar (:3579) ───────────
set -euo pipefail
ENVF=/home/zoe/assistant/services/zoe-data/.env
BAK="${ENVF}.pre-flue2x"

# 1. Start the 2.x sidecar (built + configured per "Run as a service" above).
systemctl --user start flue-zoe-brain-2x
curl -fsS http://127.0.0.1:3579/health   # must print {"ok":true,...}

# 2. Snapshot the env file FIRST. Rollback restores this exact file, so it
#    survives a pre-existing ZOE_FLUE_BRAIN_URL that a blind delete would lose.
#    Refuse to overwrite an existing snapshot — that means a flip is already in
#    progress and the pre-flip state is the one worth keeping.
[ -e "$BAK" ] && { echo "FAIL: $BAK exists — already flipped? roll back first."; exit 1; }
cp -p "$ENVF" "$BAK"

# 3. Point zoe-data at the 2.x sidecar. The 1.x sidecar stays UP and warm —
#    DO NOT stop it; it is the rollback target. Replace-or-append, so a rerun
#    does not accumulate duplicate keys (last value would win, silently).
for kv in "ZOE_FLUE_WIRE=2" "ZOE_FLUE_BRAIN_URL=http://127.0.0.1:3579"; do
  k=${kv%%=*}
  if grep -q "^${k}=" "$ENVF"; then
    sed -i "s|^${k}=.*|${kv}|" "$ENVF"
  else
    printf '%s\n' "$kv" >> "$ENVF"
  fi
done
grep -E '^(ZOE_BRAIN_BACKEND|ZOE_FLUE_WIRE|ZOE_FLUE_BRAIN_URL)=' "$ENVF"   # eyeball it

# 4. Restart zoe-data and wait for it to actually SERVE (is-active lies).
systemctl --user restart zoe-data
for _ in $(seq 1 60); do curl -fsS http://127.0.0.1:8000/health >/dev/null && break; sleep 2; done
curl -fsS http://127.0.0.1:8000/health

# 5. THE GATE. Must pass on the FLIPPED config, not before it.
cd /home/zoe/assistant
REPLAY_STARTED=$(date -u +%Y-%m-%dT%H:%M:%S.000Z)   # scopes step 6 to THIS run
flock /tmp/zoe-voice-harness.lock \
  python3 scripts/maintenance/voice_regression_probe.py --samples 20 --stt remote
# said-vs-did must not regress and per-stage medians must not regress.
# Non-zero exit, WARN, or a SKIP (low memory — a skip is NOT a pass) => ROLL BACK.

# 6. THE LENGTH-STOP ASSERTION — MANDATORY, and step 5 passing does NOT imply it.
#    Run it against the 2.x store AFTER the replay run. Any hit => ROLL BACK.
#    --since keeps a PREVIOUS attempt's hits from failing this one; without it the
#    only way to a green gate is deleting the store, which destroys the evidence.
#    "0 assistant replies" is a FAILURE, not a pass — it means the replay never
#    reached the 2.x sidecar at all.
python3 labs/flue-zoe-brain-2x/parity/count_length_stops.py --since "$REPLAY_STARTED"
```

```sh
# ── ROLLBACK: back to the 1.x sidecar (:3578) ────────────────────────────────
set -euo pipefail
ENVF=/home/zoe/assistant/services/zoe-data/.env
BAK="${ENVF}.pre-flue2x"

# Restore the exact pre-flip file rather than deleting keys, so anything that
# was already set (including a prior ZOE_FLUE_BRAIN_URL) comes back as it was.
[ -e "$BAK" ] || { echo "FAIL: no $BAK — do not guess; inspect $ENVF by hand."; exit 1; }
cp -p "$BAK" "$ENVF" && rm -f "$BAK"

systemctl --user restart zoe-data
for _ in $(seq 1 60); do curl -fsS http://127.0.0.1:8000/health >/dev/null && break; sleep 2; done
curl -fsS http://127.0.0.1:8000/health

systemctl --user stop flue-zoe-brain-2x   # optional; leaving it running is harmless
```

During the cutover window this env-flip rollback worked because the 1.x sidecar
was kept running and its v5 store untouched — which is why step 3 said *do not
stop it*. **That escape hatch no longer exists:** #1678 retired the 1.x sidecar
and deleted its source, so there is nothing on `:3578` to repoint back to. A
rollback off 2.x today is a git revert of the cutover commits (#1675 + #1678),
not an env flip.

The `services/zoe-data/.env.pre-flue2x` snapshot from the flip is a copy of a
secret-bearing file and should not linger — delete it once the cutover is settled
(`rm services/zoe-data/.env.pre-flue2x`).

### Guards

- **Do not run the gate on a busy box.** The probe self-skips under low memory,
  and a skip is not a pass. Give it a quiet window with real headroom.
- **`systemctl is-active` lies** — poll `/health`, which is why the block does.
- **Do not run two Kokoro loads at once**; always take the flock, as above.
- **Step 6 is not optional, and step 5 does not imply it** — see below.

### Step 6: the length-stop assertion, and why verdict counts are not enough

**A replay verdict of `OK` does not mean the reply was complete.** The 2026-08-06
attempt scored `OK=18 CANT_DO=1 EMPTY=1` and was written up as a near-pass. It
was not. pi-ai 0.83's output clamp had cut the reply budget to single digits, so
the lane was truncating replies **mid-sentence** on turns the harness scored `OK`:

| sample | 1.x | 2.x |
|---|---|---|
| `065921_799` "A. Zoe," | `"I'm Zoe."` | `"I"` |
| `065122_389` "Turn on the light" | `"Which room needs the light turned on?"` | `"Which room are"` |

Both non-empty; neither matches `_CANT_DO_RE`; both scored `OK`. The verdict
counts are *structurally blind* to truncation, and the single real `CANT_DO` was
the same defect in its fatal form (a length-stopped **tool call** leaves the
canonical conversation stream without a committed result batch, and the next
reduce throws `ConversationRecordInvariantError`, killing the turn).

The store is not blind. `assistant_message_completed` records carry `stopReason`,
so count them:

```sh
python3 labs/flue-zoe-brain-2x/parity/count_length_stops.py
# PASS: 0 length-stopped replies in .../data/zoe-brain.db     -> proceed
# FAIL: N length-stopped replies ...                          -> ROLL BACK
```

Read-only, stdlib Python (the box has no `sqlite3` CLI), exits 1 on any hit, and
reassembles Flue's spilled >1MB batches so a truncation cannot hide in one.
`--db` points it at another store, `--since` scopes to one run, `--json` for
machine consumption.

**"0 assistant replies" is a FAILURE.** The sidecar creates its store at boot, so
a replay that never reached the 2.x lane (`ZOE_FLUE_WIRE=1` left set, zoe-data pointed
at the wrong lane, the restart forgotten) leaves a valid, empty database — and counting zero
length-stops in it would green-light the flip on no evidence at all. The gate
counts what it examined and fails when that is zero.

Every direction is pinned by `tests/unit/test_flue2x_length_stop_gate.py`
(12 tests, `ci_safe`): clean pass, direct hit, hit inside a spilled batch, empty
store, no-assistant-replies store, `--since` scoping both ways, out-of-order
chunks, and the JSON exit contract. The FAIL path was also verified against the
real 2026-08-06 store, where it finds all 8.

**Any `"length"` stop on this deployment is a bug, not a tuning knob.**
llama-server has an 8192-token slot and `src/context-window.ts` windows every
prompt to fit inside it *with* a reply reserve, so a reply that runs out of room
means the budget arithmetic is wrong. See "the output-budget clamp" below.

### Two instrument corrections (from the 2026-08-06 post-mortem)

Both of these made the failed flip look cleaner than it was. They cost a whole
flip attempt; do not re-learn them.

- **Grep the STREAMING error prefix, not `flue wire-2`.** The flip report said
  "zero transport errors". The failure *was* logged — under a different prefix.
  `ZOE_BRAIN_STREAM` is on, so turns take the streaming path, which logs
  `flue stream reported error: …` (`services/zoe-data/zoe_flue_client.py`). The
  `flue wire-2 …` diagnostics only cover `_run_turn_aggregated_wire2`, which runs
  **only when streaming is disabled**. Grepping for `flue wire-2` could never have
  found it. Grep for **both**:

  ```sh
  grep -E 'flue stream reported error|flue wire-2' ~/.zoe-logs/*.log
  ```

  (zoe-data logs to `~/.zoe-logs/`, **not** journald.)
- **A speed ratio is meaningless while replies truncate.** The report's
  "0.76–0.77× vs baseline" was reproduced exactly — and is substantially an
  artifact: 2.x was generating far fewer tokens. Treat any speed comparison as
  void until step 6 is green, then re-measure.

### `deploy.yml` auto-deploys this unit — #1675

`.github/workflows/deploy.yml` gates its brain rebuild on
`git diff --quiet "$OLD_SHA" HEAD -- labs/flue-zoe-brain-2x/` and, on any diff
(with `dist/server.mjs` present), runs `npm ci && npm run build && systemctl
--user restart flue-zoe-brain-2x.service` on the Jetson, then polls
`:3579/health`. The job short-circuits on `systemctl --user list-unit-files
flue-zoe-brain-2x.service`, so a host without the unit is skipped. **A merged
change under this directory therefore reaches the live brain on the next deploy
with no further step.** #1675 retargeted this gate here from the retired
`labs/flue-zoe-brain/` path; before the cutover this section documented the
opposite (a sibling directory deploy could not touch), which is why it is called
out explicitly now.

## Operator measurement (pending)

The on-box measurement checklist for the #965 activator-fallback hardening —
a hand instance on a spare port, ~10 trigger-free prompts, score `tool_start`
events, re-run `parity/recall_reliability.py` — lives in [`LANDING.md`](LANDING.md).
Acceptance: ≥50% activator fire on the trigger-free set, zero fabricated tool
claims, recall ≥90%. It has not been run yet.
