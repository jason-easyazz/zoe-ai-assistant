---
type: Reference
title: Zoe Voice Pipeline
description: The end-to-end voice path (STT → brain → TTS), how it's measured, and the regression corpus — plus the load-bearing caveat that the warm replay harness understates real live latency.
tags: [voice, stt, tts, performance, testing]
timestamp: 2026-10-18T00:00:00Z
---

# Zoe Voice Pipeline

How a spoken turn flows through Zoe, and how we measure it without regressing. The three stages are
**rocks** — never swap them, only optimise around them (see [CANONICAL.md](../CANONICAL.md) and
`VISION.md` principle 1). Topology/ports live in [runtime-topology.md](runtime-topology.md).

## The path

1. **STT — Moonshine v2 Medium.** Runs **in-process inside `zoe-data` on CPU** (onnxruntime GPU
   discovery fails on Tegra). Warmed at startup via `warm_moonshine` (`services/zoe-data/main.py`,
   `routers/voice_tts.py`). Since **#854 Moonshine is the ONLY live STT engine** — faster-whisper was
   removed from the live path (it cold-loaded onto a memory-starved GPU and clouded accuracy); whisper
   helpers remain defined for offline tooling but never run on a live turn. `_run_moonshine` also runs
   a `_strip_wake_word` pass removing the "Hey Zoe" wake bleed (Moonshine emits the wake on its own
   line; greeting-prefixed homophones like "hey joey" strip, bare real names like "Joe" are kept).
   Package upgrade to `moonshine-voice` 0.1.5 (speculative decoding, `set_keyterms` biasing behind
   `ZOE_MOONSHINE_KEYTERMS`, default off) is B1.10 — **HELD 2026-09-26**: call sites are unchanged
   and said-vs-did passed, but STT ran +43 % median / ~1.9× per file slower on the Orin CPU. The
   box moved to 0.1.3 instead on 2026-09-27 (STT at parity with 0.0.62). Numbers, method and
   retest conditions are in [moonshine-0-1-5-upgrade.md](moonshine-0-1-5-upgrade.md).
   **`STT_EMPTY` marker (2026-11-13).** One INFO line per empty batch transcription:
   `STT_EMPTY src=<panel|pendant|probe|harness|other> [trigger=wake|followup] reason=<no_segments|blank_lines|bad_sample_rate> lines= audio_s= active_s= peak=`
   (counts and fields only, never text). `src` is passed as an argument from the caller (the executor thread has no request
   context); the traffic class turns a probe/harness turn into `probe`/`harness`; `trigger` is on panel turns only (absent
   `window` = wake). Count household empties with `grep 'STT_EMPTY src=panel'`; LiveKit and Telegram log `src=other`.
   **VAD state (2026-10-28).** moonshine-voice 0.1.3 and 0.1.5 segment every batch clip with ONE
   process-global Silero (`VoiceActivityDetector::silero_vad`, `core/voice-activity-detector.cpp`
   L22/L35) whose LSTM state + 64-sample context (`core/silero-vad.cpp` L48-49) are never cleared, so a
   clip's segmentation, and thus its transcript or an empty one, depended on the audio heard before it
   (measured: one clip after 19 different predecessors gave up to 12 segmentations / 5 transcripts;
   identical segmentations always decoded identically, so the model is stateless). 0.1.5 does not fix
   it, and priming with silence/noise does not converge. `moonshine_vad_state.reset_silero_state`
   zeroes the state under the infer lock before each `_run_moonshine` call (`ZOE_MOONSHINE_VAD_RESET`,
   default on); the layout is self-validated and any mismatch is a no-op. Consequence for the pinned
   corpus: transcripts are now order-independent, so a few `heard` hashes recorded under the old
   history-dependent behaviour move once (re-record the baseline after the landing). The under-speech
   streaming path shares the same Silero: `_open_moonshine_stream` resets it once at session start (best
   effort, `acquire(timeout=0.25)` on the infer lock - skipped rather than stalling the first chunk), but
   concurrent streams/batch calls still interleave on it mid-utterance; the library offers no per-stream VAD.
2. **Brain — Gemma 4 E4B-QAT + MTP**, host-native `llama-server` on `:11434`. Since **#1322 a
   two-stage router runs as a fast-tier FRONT** for the brain (`ZOE_ROUTER_HEAD=active`, live-verified):
   a SetFit/MLP head (`models/router_head_mlp.joblib`) shortlists the top-3 domains + a chat gate,
   then a resident FunctionGemma sidecar (`:11436`, CPU, ~600 MB) does a shortlist-restricted GBNF
   decode (strict 1.5 s timeout). The Gemma brain stays the rock and the fallback for every
   gate-abstain, shortlist miss, sidecar failure, timeout, or malformed decode — never an error to
   the user (~14.8% of turns fall through to the brain; router decision p50 ~393 ms). This front is
   the biggest single contributor to the post-2026-07-02 median drop (see *Latency wins* below).
3. **TTS — Kokoro on CUDA** (PyTorch, RTF ~0.08, live-verified `device":"cuda"` on
   `:10201/health`), out-of-process sidecar on `127.0.0.1:10201`. **Kokoro is the ONLY voice**
   (owner decision 2026-10-21; `ZOE_TTS_MODE` default `kokoro`): no fallback voice and **no
   off-box TTS**: the Microsoft Edge TTS cloud voice was retired 2026-11-16 (owner: "retire
   it"), and `test_canonical_invariants.py` pins its absence. If Kokoro fails, `/synthesize`
   returns 503 and `/stream` an error line per chunk (the turn is silent, never a different
   voice). A LOCAL legacy waterfall (Kokoro → local sidecar → espeak-ng) still exists only for
   an explicitly set non-default mode (`hybrid`/`local`/`offline`); the retired `cloud`/`edge`
   values, and any unknown value, read as `kokoro`. The PANEL's own espeak-ng is separate:
   the Pi daemon speaks a short fixed line with it when zoe-data cannot be reached.
   PyTorch/CUDA is the sidecar's sole backend; it falls back to CPU on its own only if CUDA
   cannot load, reporting `degraded=true` on `/health`. zoe-data holds no in-process TTS model.
   An ONNX Runtime CUDA backend was built and measured NOT a win (2026-09-27; code kept on
   branch `feat/b5-1-kokoro-onnx`, not merged) — see [kokoro-onnx-migration.md](kokoro-onnx-migration.md).

Per-stage timings are exported to Prometheus as `zoe_voice_stage_seconds`
(`services/zoe-data/voice_metrics.py`), scraped at `:8000/metrics`.

### The Skybridge fast path defers to the router (2026-09-28)

Before the router/brain, `voice_command` offers the turn to the **Skybridge fast path**
(`skybridge_service.resolve_skybridge_request`) — a regex classifier that answers
calendar/lists/people/weather/clock/timer/music/smart-home asks deterministically with a card.
Live 2026-09-28 18:26 it answered the statement "…and just get updates from the family." with
"I found 0 contacts." while the two-stage router had said `chat`. Two guards since:

- **Shape.** The people matchers claim only a command/question anchored at the start, never a
  people word inside a statement (contract: `services/zoe-data/AGENTS.md`).
- **Router veto.** The call carries the turn's router verdict; when the ACTIVE two-stage router
  picked `chat` or an incompatible domain, Skybridge declines and the turn continues to the
  intent/expert lanes and the brain. Every gated decision logs one line — grep
  `SKYBRIDGE_GATE` in `~/.zoe-logs/zoe-data.app.log`:
  `SKYBRIDGE_GATE router=chat conf=0.9185 skybridge=people action=show decision=veto reason=router_chat`.
  `reason=router_unavailable` means the router was off/similarity-only (no veto, pre-fix
  behaviour). A `decision=veto` on a legitimate ask is a router miss worth mining for the
  self-training loop, not a reason to flip the flag. Kill switch: `ZOE_SKYBRIDGE_ROUTER_VETO=false`.
- **A plain air-con on / off is not vetoed when it resolves to a climate unit (2026-12-21).** "turn off the air con", "stop the
  AC", "air con off" in a CLOSED grammar (`skybridge_service.climate_switch`: fixed opener, one switch form, an air-con noun,
  fixed closer, no other word; the forms are `CLIMATE_SWITCH_ADVERTISED`) whose target the resolver itself picks as CLIMATE units only
  (`smart_home_service.resolves_to_climate`, asked only for such a sentence and only for a caller whose turn recorded a positive
  home-control verdict) is allowed through the router's veto, `reason=climate_switch`;
  typed chat does the same after the head's veto (`intent_router.climate_veto_exemption`). A switch named "Air Con", every other device and
  any other wording keep the veto exactly. The grammar refuses negations, questions, reports, delays and second requests by its
  closed form; for other devices, negated / reported sentences read as on main. Pinned by
  `services/zoe-data/tests/test_aircon_resolved_device.py`.

**The replay harness does not exercise Skybridge.** `replay_samples.py` runs STT → `semantic_router`
→ `fast_tiers.resolve` → brain; it never calls `resolve_skybridge_request`, and its verdicts come
from the reply text (`_classify`), not from per-sample expectations — there is no sidecar/expectation
file per clip. So a Skybridge over-claim is invisible to said-vs-did; the classifier + gate are pinned
by `services/zoe-data/tests/test_skybridge_router_veto.py` instead. The bug's audio,
`~/.zoe-voice-samples/182627_117.wav`, is in the corpus and replays through the router → brain path.

### Nothing on the turn path blocks the event loop (A1, 2026-10-18)

zoe-data is ONE uvicorn worker on ONE asyncio loop. `semantic_router.route` is synchronous (bge embed plus a
blocking `urlopen` to the FunctionGemma sidecar) and used to be called inline from `voice_command`, `fast_tiers.resolve`,
the STT-snap re-route and `/api/router/classify`, so every routed turn froze every other request, push socket and voice
stream for the router's whole decision. Measured in-process on the live sidecar (20 household utterances per arm, arms
alternated, a 10 ms ticker beside each call; worst ticker gap = time the loop was blocked): **inline 346 ms median of loop blocked (p90 454, max 516) → off the
loop 10 ms (p90 22, max 34)**, router time unchanged (345 ms). Every async caller now runs it via
`await asyncio.to_thread(_sr.route, text)`. The gauge: `zoe_event_loop_lag_seconds` (histogram) and
`zoe_event_loop_lag_max_seconds` on `:8000/metrics` (`event_loop_lag.py`, a 250 ms sleeper's lateness), plus one
`EVENT_LOOP_LAG` WARNING per 10 s in `~/.zoe-logs/zoe-data.app.log` when a wake-up is 250 ms or more late. A new
blocking call anywhere shows up there whoever made it. The replay harness calls `route()` itself before
`fast_tiers.resolve(router_decision=...)`, so said-vs-did is unchanged by construction; the win is the OTHER work on the
loop during a turn (a second panel, the push socket, `/health`).

### Panel text lifecycle — what the kiosk shows for a turn (2026-09-28)

The panel's on-screen text for a turn is a separate channel from its audio: the daemon plays the
`turn_stream` frames, while the estate (`touch/home.html`) draws from push events sent by
`zoe-data` on `/ws/push` (the executor socket in `js/touch-ui-executor.js`). **Since A11 (2026-10-18) every one of them
goes to the originating panel's own channel (`push.panel_channel` → `panel_<id>`), never `"all"`**, and the executor acts
on a `voice:*` frame only when it arrived on its own channel or names this panel: with two panels, a turn on one is
never shown on the other, and desktop sockets no longer receive the household's voice turns:

| event | from | estate shows |
|---|---|---|
| `voice:listening_started` | `/api/voice/wake` (wake word, each follow-up window, each "let's talk" window) | orb; holds the current answer for 10 s |
| `voice:transcript` | `/turn_stream` right after STT (and again in `voice_command`) | "Heard: …" in the dock (8 s) |
| `voice:thinking` | `voice_command` | orb busy; Ask answer → "…" |
| `voice:responding` | `voice_command`, per sentence; `show_card` carries the whole reply | the answer on the Ask surface |
| `voice:done` | end of `voice_command`'s stream (+ `conversation_mode` / `conversation_end` on the "let's talk" fast path) | starts the dismiss clock |

- **Brain/chat text travels ONLY over that socket.** Domain commands also arrive as a DB-queued,
  polled `panel_navigate` (`?heard=&say=`, a page reload), which is why "regular" turns kept showing
  text while every "let's talk" turn (all chat) showed none: the socket pinged once on open and never
  reconnected, and the server drops a silent socket after `ZOE_WS_IDLE_TIMEOUT_SECONDS` (120 s) — or
  on any zoe-data restart. It now pings every 30 s and reconnects with capped backoff. Diagnose a deaf
  panel with `WebSocket idle timeout on channel panel_<id>` in `~/.zoe-logs/zoe-data.stderr.log`: after
  the fix that line should not recur for a live kiosk.
- **A deaf panel is now visible server-side (2026-10-12).** An expired PIN session used to make the
  executor close its own socket, so voice text vanished until a reload while the server saw nothing.
  Fixed client-side (a 401 recovers as guest and never closes the socket; kiosk watchdog) and
  observable server-side: `push.broadcaster.warn_if_panel_deaf` logs ONE rate-limited WARNING
  (`... push channel has ZERO subscribers ...`) per voice turn whose panel channel is empty;
  `GET /api/panels/<id>/push-status` (unauthenticated, count + timestamps) and the WALL PANEL PUSH
  CHANNEL section of `scripts/maintenance/zoe_ground_truth.sh` show it live. `push.panel_live(id)`
  (subscriber, or a success ack < 60 s) gates every "check the panel / tap Done / tap Confirm" line in
  `voice_tts` (`_panel_can_see`); when the panel cannot see, the result is said aloud instead. The
  stream path always ends the screen's turn (`_finish_panel_screen`: full-text card, then `voice:done`,
  also on barge-in/disconnect/error) and never slices the answer (it used to cut at 300/200 chars).
- **The "let's talk" opener/ender is a fast path** that returns before `voice_command`, so it broadcasts
  its own `voice:responding` (the ack) + `voice:done` with the conversation flag
  (`conversation_opener.broadcast_conversation_turn`). Turns *inside* a conversation are ordinary
  `voice_command` turns — the same broadcasts as a regular turn.
- **Dismissal.** An answer drifts home after the reading-time dwell once Zoe is done; a follow-up
  window holds it only 10 s (`VOICE_HOLD_MS`); inside an open conversation every hold is ≥ 30 s
  (`VOICE_CONV_HOLD_MS`) until `conversation_end` or 30 s of voice silence; a new turn resets the clock.
  Before the fix a follow-up window CANCELLED the drift and nothing re-armed it, so the answer stayed
  up until idle-sleep — which the sleep gate blocks in a lit room. Contract:
  `services/zoe-ui/AGENTS.md`; pinned by `dist/test_touch_voice_text_lifecycle.js`.

## Measuring it — the replay harness

Jason's saved WAVs at **`~/.zoe-voice-samples`** (1001 curated clips as of 2026-08-04, and growing)
are a **permanent regression corpus** — `ZOE_VOICE_SAVE_AUDIO=1` auto-captures real turns, so the
corpus (and the bar) **evolves with real use**. Replay-gating **every** voice change is MANDATORY
(root `AGENTS.md`); the said-vs-did mapping must not regress — "can't do it" on a sample is a bug,
not an excuse.

- Harness: `scripts/perf/measure_voice.py` + `scripts/perf/measure_tts.py` (set `ZOE_PERF=1`); they
  wrap `services/zoe-data/tests/replay_samples.py`.
- **Always run under `flock /tmp/zoe-voice-harness.lock`** — two Kokoro loads (~2.3 GB each) will OOM
  the memory-tight box.
- Session hygiene: each harness run uses a **fresh brain session id** (`replay-<epoch>`; samples
  within a run share it). A fixed id once grew the flue sidecar's durable session past the model
  context (8288 > 8192 tokens → HTTP 500 every turn, 2026-07-07). The flue client's
  brain-unreachable fallback text now classifies as **ERROR**, never OK — a dead brain lane can't
  silently pass the gate.
- Fixed lines (fast-tier acks, fallbacks, errors, the LiveKit empty-transcript re-ask) come from ONE
  phrase set, `services/zoe-data/voice_phrases.json`; the variant is a hash of the turn key, so a
  replay hears the same words. `tests/test_voice_phrases.py` pins that the `brain_fallback` lines stay
  ERROR (replay + struggle detector) and that no other line matches the replay's CANT_DO classifier.

### The corpus contract — auto-captured, so it needs curating

The corpus is **untrusted input**: it grows by itself from whatever the wake word fired on, including
TV false-wakes and captures written by a resampling-era pipeline. Two rules make it gate-safe.

**1. Every member SHOULD be 16 kHz mono 16-bit PCM — but off-contract is not the same as unusable.**
16 kHz mono s16 is the capture contract. Missing it is a real signal about the capture path, and it
is REPORTED as drift; it is not grounds for eviction. The replay path
(`replay_samples.py` → `routers.voice_tts._run_moonshine` → `_prepare_audio_for_moonshine`,
`voice_tts.py:2071`) **resamples off-rate audio to 16 kHz and downmixes multi-channel** before
transcription, so a 24 kHz mono s16 capture is a perfectly good regression sample. The only input it
refuses is a rate it cannot honestly resample (`sr <= 0`), which it explicitly declines to pretend is
16 kHz. So the quarantine class is exactly the audio STT itself cannot consume: unparseable RIFF,
zero frames, or `rate <= 0`.

Measured 2026-08-04 over 1151 files: **5 unusable** (not valid RIFF at all), **95 × 24 kHz drifted
but transcribable** (a 2026-06-21..07-13 resampling-era window — these STAY in the corpus and are
reported), and **50 clear non-speech**. The first executed run predated this distinction and moved
all 150; the 95 were restored, leaving the live top-level corpus at **1099 WAVs**. #1642 is the
non-speech class one file wide.

The right fix for capture drift is a **rate assertion at the SAVE path** — catching it when the file
is written, not deleting the evidence afterwards. Curating a shrunken corpus and re-baselining
against it makes the gate agree with itself while measuring less.

**2. Quarantine is a MOVE into a dated subdirectory, never a delete.**
`scripts/maintenance/curate_voice_corpus.py` audits every top-level WAV (stdlib format probe + the
**real** `voice_vad` Silero path) and moves failures into `quarantine-format-YYYYMMDD/` and
`quarantine-nonspeech-YYYYMMDD/` beside a `manifest.json` recording file, reason, scores, mtime and
the VAD model sha. Dry-run by default; `--execute` under `flock /tmp/zoe-voice-harness.lock` so no
probe enumerates the corpus mid-move. It has no delete path at all (AST-pinned by
`tests/unit/test_curate_voice_corpus.py`), so a wrong call is always reversible with `mv`.

**Quarantine subdirectories are excluded from replay BY DESIGN, and that is a verified property, not
a convention.** Every corpus consumer globs `<corpus>/*.wav` — non-recursive:
`replay_samples.py::_select` (the SSOT behind `voice_regression_probe.py` and
`scripts/perf/measure_voice.py`) and `test_voice_barge_in.py`'s real-voice replay. The unit test
executes `_select`'s real source against a fixture tree containing a quarantine subdir, so making
any of them recursive — which would silently re-admit quarantined audio to the gate — goes red.

**The quarantine line is 0.20 peak speech probability, NOT the runtime 0.50.**
`voice_vad.speech_threshold()` = 0.5 is the live barge-in decision and is deliberately not reused:
the corpus median peak is 0.829 with ~11% under 0.5, and that 11% is quiet, distant or
clipped-but-real speech — the hardest and most valuable gate samples. A peak under 0.20 means the
model never once, in any 32 ms hop of the whole recording, thought it heard speech. Files in
`0.20 ≤ peak < 0.50` are reported as **BORDERLINE and kept** (61 of them). Consequence, stated
plainly: the specific TV false-wake that reddened #1642 scores 0.366 and is **kept** — the fixture
fix is what handles that file; curation only removes what is unambiguous.

**Curating changes the gate's input, so re-run the probe after a curation pass** and decide
explicitly whether to `--update-baseline`. Post-curation the corpus is 93.9% above the runtime
threshold (was 89.4%), so both the OK-rate and the per-stage medians move for a reason the
baseline does not know about.

## Regression + speed gate — `voice_regression_probe.py` (fleet tool, evolving)

`scripts/maintenance/voice_regression_probe.py` is the **baseline-compared** wrapper any agent (or a
human, or the scheduled timer) runs to catch drift on TWO axes at once:
- **function** — the corpus OK-rate must not drop / CANT_DO+ERROR must not rise (Zoe mustn't lose an ability);
- **speed** — per-stage medians (STT / brain / e2e) must not regress beyond a ratio + absolute-ms gate.
It mirrors `zoe_latency_probe.py`: `--update-baseline` to set the bar, baseline at
`~/.cache/zoe/voice_regression_baseline.json`, a `…_trend.jsonl` history, non-zero exit + `WARN` on
regression. It self-guards: **SKIPs if available memory is low** (never OOMs the box) and runs the
harness under the shared flock.

**Harness quiet hours (2026-10-19, `scripts/maintenance/harness_quiet.py`).** The probe shares the brain's one
llama slot with the household, so an ad-hoc run REFUSES 07:00-22:00 local (exit 3, before its lock and before any
artifact write - a refusal never overwrites the shared artifact) and, outside those hours, waits (up to
`ZOE_HARNESS_PANEL_WAIT_S`, 2700 s) while the panel was used in the last 10 min. **The landing loop's probe is
exempt from the hours** (`land_voice_pr.sh` exports `ZOE_HARNESS_LANDING=1`) and only yields to the panel; once it
starts, the replay also waits between clips while the panel is in use (`ZOE_HARNESS_YIELD_TO_PANEL=1`).
`ZOE_HARNESS_FORCE=1` is the deliberate override. The replay process tags itself `probe`
(`ZOE_TRAFFIC_CLASS`, `services/zoe-data/traffic_class.py`), so its log lines and records are not the household's.
A household panel turn that re-prefills more than 500 prompt tokens logs `PANEL_KV_MISS` (record:
[panel-kv-residency-2026-10-19.md](panel-kv-residency-2026-10-19.md)), with `cause=` naming the first prefix section that
changed since the session's previous turn (`member_switch`, `tool_block_changed`, `elided_block`, ...). Every brain turn
also logs `FLUE_PREPOST total_ms= ... <block>_ms=`: what the context-block awaits cost before the POST (numbers only).

**Prompt-cache stability flags (flag-dark, 2026-11-14 speed audit B3 / B6; replay-gate before turning on).**
`ZOE_BRAIN_VOLATILE_AFTER_USER=1`: the user's words lead; right after them the risk-cue and every-turn blocks; then the run
that rode BEFORE the words, in its own order (identity, bridge, notes, fast-path, the claim-correction line, the recall
packet whole, offer / list share, hop preamble); then continuity / hop / brief / raise / date / verify as before. The sidecar
elides every block from older user messages (`ZOE_BRAIN_ELIDE_STALE_BLOCKS`), so with the blocks first the previous turn's
cached bytes diverge before its words; after the words they stay equal through them (pinned, hash-equal, by
`services/zoe-data/tests/test_brain_cache_stability.py`; off = byte-identical to a golden corpus). The saving per elided
turn is the previous turn's words and template tokens only: the previous reply and the new turn still re-prefill.
`ZOE_CONTINUITY_CEILING_S` (default 3.0, unchanged) is the continuity packet's wait; **0.4 is the candidate** (the household
fallback's budget): a late packet is simply not carried, so SEAM_CONTINUITY matches may drop on a slow day.
`ZOE_FLUE_PREPOST_CONCURRENT=1` (default off) starts the blocks every brain turn awaits whatever the precedence chain
decides - READS only: fast-path, bridge, notes, identity / named guest, now card, manner, persona (the style-request WRITE
and the register line it feeds stay in sequence where they ran) - as tasks
right after the verify-on-challenge return, beside the sequential precedence chain (recall > continuity > hop > offer /
list share > risk > every turn, whose blocks consume state only when they win). Same bytes in the same order (golden
corpus test); a turn closed before its POST cancels and then awaits what it started, and every prefetch's outcome is
retrieved. The bridge and the conversation notes change state when built (turn counts; the notes' 6 h cooldown and
persisted served count): they are prefetched as a pure read (`prepare_block`, a `turn_draft.TurnDraft`) and their state
change is committed only when the turn reaches the POST, so an aborted turn burns nothing. Synthetic plain turn:
`FLUE_PREPOST total_ms` 253 -> 117 (`tests/test_flue_prepost_concurrent.py`, measured on the final tree); the live gain
is what `FLUE_PREPOST` shows before and after.

**The clip set is PINNED (2026-10-13).** The probe used to replay "the newest N clips by mtime", so every
new recording silently changed the set and the speed bar with it (STT read ~400 ms against a 921 ms
baseline recorded on another set; a 2x STT regression would have passed). Now the baseline stores
`summary.clip_ids` (sha256 of basename + byte size, 12 hex; never content or names) and every run replays
exactly that set (`measure_voice.py --files-from`). A baseline whose clips are not all in the corpus
(deleted, quarantined, re-encoded) or that predates pinning REFUSES speed: status `error`/`fail` with a
`BASELINE-SET` reason and `speed_comparison: "refused: …"` in the artifact; function (OK-rate) is still
compared on a legacy baseline. `--update-baseline` re-pins to the newest `--samples` clips (speed is not
compared across sets on that run). `summary.stt_ms_per_audio_s` (total STT ms per second of audio) is a
length-normalised metric gated at the same ratio, with a 50 ms/s floor. Artifact keys added (additive,
the deploy gate ignores them): `speed_comparison`, `baseline_ref.clip_set_size`, `summary.clip_ids`,
`summary.clip_id_scheme`, `summary.stt_ms_per_audio_s`.
**Operator step after this lands (one time, and again whenever the pinned clips are retired):** in a
quiet window run `flock /tmp/zoe-voice-harness.lock python3 scripts/maintenance/voice_regression_probe.py
--samples 20 --update-baseline`. Until then the probe reports `BASELINE-SET` (status fail) and the
deploy gate blocks voice-path deploys (fail-closed); `curate_voice_corpus.py` quarantining a pinned clip
has the same effect, so re-pin after a curation.

**Flaky brain-wording tolerance (2026-10-15).** A pinned clip that falls through to the free-text brain
has a verdict that depends on the brain's wording, and that varies run to run (same code: OK, OK,
CANT_DO, so a PR failed ~1/3 of the time with no regression). When the FUNCTION comparison fails, the
probe re-runs ONLY the clips that were OK in the baseline and are now `CANT_DO` or `ERROR` with the
IDENTICAL heard hash as the baseline (the clip did not change, only the reply or route did; widened
2026-10-27 from brain wording on the baseline route, after a clip failed the gate one run in three with
the STT unchanged), up to 2 more times in the same harness on the same code, and counts a
clip regressed only if it fails in >= 2 of its runs. A retry passes only when it is `OK` on the reference
route (the first run's for a brain `CANT_DO` that stayed on the baseline route, the baseline's otherwise).
A deterministic regression fails every run, and a CHANGED STT transcript (or an `ERROR` with none)
fails on the FIRST run with no retry. More than 3 candidates, a retry that cannot run, has
no recall evidence or comes back on another route, is never tolerated; `--update-baseline` never
retries (it records first-run truth). Artifact keys (additive): `flaky_retried`, `flaky_clips`
(`clip_id`, per-run `runs`, `failures`, `of`, `regressed`, `note` such as "clip <id> flaky: 1/3 CANT_DO
(brain wording): not counted"), `flaky_note`; `voice_gate_check.py` prints how many tolerated clips a
PASS carried. The replay rows gain content-free `via_brain` + `route_hash`, and a baseline written by
this probe stores `summary.clip_profile` (per clip id: verdict, route, heard hash). A baseline without
it still gets the tolerance (route change then cannot be checked); re-record it once with
`--update-baseline` in a quiet window to get the strict route check. Pinned by
`tests/unit/test_voice_probe_flaky_retry.py`.

**What makes `revision.dirty` true (2026-10-27).** `service_revision` reads `git status --porcelain -z
--untracked-files=all` over the whole probe checkout. Ignored files (`.env`, `__pycache__`) never reach it.
An UNTRACKED file matching `RUNTIME_ARTIFACT_PATTERNS` (the router shadow log's `.lock` and rotated `.N`
segments; `.env`; a `.pyc` directly inside a `__pycache__/`) is listed under `runtime_artifacts_ignored` and does not count: it is written by
the replay itself, so six probe runs on PR #2110 were refused as dirty. Every tracked modification, staged
change, deletion and every other untracked file still counts and is named in `dirty_paths` (capped, paths
only, 20 max; the verdict uses the full list). An unparseable status record or a status git cannot read is dirty (rename/copy records in either column consume their source field). New runtime files under the repo should
be `.gitignore`d; the list is the backstop. Pinned by the `repo` tests in `test_voice_probe_flaky_retry.py`.

**A blank retry is inconclusive (owner decision 2026-10-20).** One pinned clip (id `d15a8f1d4fc3`) has an
unstable STT: in 6 of 65 runs since 10-15 (on unrelated PRs; main's nightly always scored it OK) the first run
was `CANT_DO` or `EMPTY` and the flaky retry then heard nothing (`EMPTY`), which counted as a second failure
and blocked the PR. Now a retry that comes back `EMPTY` is NOT a failure: it is re-run ONCE more
(`FLAKY_EMPTY_RERUNS = 1`, so a clip gets at most 3 retries instead of 2, a count and never a loop). Only
that extra retry's non-blank result counts: `OK` on the reference route passes the clip (listed in
`flaky_clips`, `regressed: false`); `CANT_DO` / `ERROR` / a wrong route fails it as before; a second `EMPTY`
fails it as before. The inconclusive retry stays in `runs` but is left out of `failures` / `of`, and the
entry carries `retry_empty_rerun: true` (always present, `false` when no blank was re-run) so the extra
retry is auditable. A retry that is not blank is untouched: a real regression (retry `CANT_DO`, wrong route,
first-run route/transcript change) fails exactly as above.

**What "OK" means per clip — the per-clip outcome checks (T-3, deep dive 2, 2026-10-19).** `_classify`'s OK
only ever meant "heard something, no error, no refusal phrase", so a list add answered as small talk scored OK.
Every pinned clip is now held to an EXPECTATION (`scripts/maintenance/voice_clip_checks.py`): an owner label
from `~/.zoe/voice-gate/clip_expectations.json` (`--expectations`, env `ZOE_VOICE_CLIP_EXPECTATIONS`; OFF the
repo, field-by-field: `lane`, `tier`, `domain`, `intent`, `router_domain`, `router_tool`, `tier0`; a field the
label omits - `seed` writes only the first four - is still held to the baseline's recorded value), else the
baseline's `clip_profile` for every clip that was OK there. A clip with an expectation must:
1. still be heard: a clip that was OK and is now `EMPTY` is a regression (it was heard before), no longer an
   excluded silent recording;
2. still be `OK` (no `CANT_DO` / `ERROR` / `DEFERRED`);
3. take the same route: the lane and the fast path's `tier:domain:intent` (the legacy `route_hash`), and,
   once the baseline is recorded by a T-3 replay, the full `route_sig` (adds the router's domain + chosen
   tool and the Tier-0 intent). `replay_samples._route_labels` writes the labels; anything that is not a
   plain identifier is hashed, so no transcript can leak in.
One failing clip fails the run (`said_vs_did_regressions` gains `FUNCTION: clip <id> <kind>`, ids and the
mismatch kind only, because `reason` reaches the public voice-gate log); a pinned set where no clip has an
expectation judged nothing and fails. A newly `EMPTY` clip gets the same 2-of-3 retry as brain wording (one
transient empty transcript was measured in 44 runs), and so does a clip that comes back OK on ANOTHER route
(one pinned clip did, in 2 isolated runs of 44: a router sidecar timeout falls back to the similarity route).
A real route regression fails every run, so it still fails; a tolerated clip is listed in `flaky_clips` with
its per-run outcomes and the gate message counts it. More than 3 such clips are never retried.
**What it still cannot see:** the brain's own tool choice (sampled at temperature 0.7: a brain-lane clip is
checked for its lane and router decision, not which tool the brain then called), wording beyond the refusal
patterns, and everything after the brain. Artifact keys (additive): `clip_checks: true`, `clip_summary`
(`checked`, `passed`, `failed`, `unchecked`, `owner_labelled`, `compared`), `clip_results` (per clip: id,
result, verdict, route hashes, labels, `heard_changed`), `self_test: false`. `voice_gate_check.py` re-derives
the verdict from them (`clip_block_ok`): a claimed block that is missing, judged 0 clips (a first or re-pin
run), or has any failed clip blocks; an artifact without the claim predates T-3 and is no opinion. Inspect
locally with `voice_clip_checks.py show`; seed owner labels from the last PASS with `voice_clip_checks.py seed`
(then correct them: a wrong label is a wrong bar). Pinned by `tests/unit/test_voice_probe_clip_checks.py`,
`tests/unit/test_voice_gate_clip_block.py`, `services/zoe-data/tests/test_replay_route_labels.py`.

**The negative control — `--self-test`.** The probe replays the pinned clips once per injected fault
(`ZOE_REPLAY_FAULT`, read by `replay_samples.py`: `blank_stt` = STT hears nothing on every clip; `misroute` =
every clip's router domain moved to another one and its two-stage tool dropped) and judges each run with the
SAME per-clip checks. Exit 0 only when every fault went red (blank: EVERY expected clip fails as stt-empty;
misroute: at least one fails on its route); 1 when a fault stayed green (the instrument is broken; do not
trust a pass); 2 when it could not run (a replay that predates fault injection reports no fault, which is
never a pass). It writes `~/.cache/zoe/voice_probe_selftest.json` (+ its own trend) and NEVER the shared
artifact, trend or baseline; a normal run strips an inherited `ZOE_REPLAY_FAULT`, refuses a report that
carries one (`status: error`), and `voice_gate_check.py` refuses any `self_test: true` artifact. Quiet hours
apply; run it with the baselines: `scripts/maintenance/record_bench_baselines.sh`.

**A balanced pinned set (V-8).** The 20 pinned clips are 14 brain-lane and no list, music or reminder clip.
`scripts/maintenance/voice_corpus_strata.py` labels the corpus by route (a dry, no-brain replay, or
`--from-json` a replay dump), proposes ~60 clips spread across lists / timers / reminders / calendar / music /
smart home / weather-time / notes / people-memory / chat, and writes clip ids + categories only to
`~/.zoe/voice-gate/proposed_pins.json` (mode 600; counts printed, never audio or text). Adopt deliberately:
`voice_regression_probe.py --update-baseline --pin-from <that file>`, then a normal run (a re-pin run is
judged against the OLD profile and its artifact is written `status: "skip"` with a re-pin reason, so it can
never be deploy evidence; the follow-up normal run against the completed new profile is). ~1.5 s per clip over ~1,500 clips (~40 min), so run it in the evening, NOT overnight: the dry replay takes the harness lock and refuses a start inside the 01:50-04:55 brain window, or one whose clip-count budget (`--budget-min` to override) would still be alive at 01:50, before the lock is taken (`--force` does not skip it; `--from-json` is never gated).

**STT mode — `--stt remote` is the nightly default** (unit template sets
`ZOE_VOICE_REPLAY_STT=remote`). In-process mode lazy-loads a SECOND Moonshine next to the live
service's warm one, which is why the gate demanded 1500MB and skipped for days on a box whose
steady state leaves ~350–1200MB. Remote mode POSTs each WAV to the live `/api/voice/transcribe`
(auth: `ZOE_DEVICE_TOKEN` — `DEVICE_TOKEN` also honoured as the fallback name, matching
`zoe_latency_probe` — in the environment, provisioned in `services/zoe-data/.env`, which the voice-regression unit loads): measured
2026-07-27, a full run peaks at **445MB** and the per-mode memory floor is 700MB vs 1500MB.
Transcripts are engine-identical across modes (same Moonshine, same box), so baselines carry
over; the replay JSON records `stt_mode`. **Remote STT targets the LOCAL service by number:**
`--base-url`, else `ZOE_REPLAY_BASE_URL` (the unit sets it), else `http://127.0.0.1:8000` —
never `ZOE_BASE_URL`, the public URL, whose mDNS lookup hung the nightly run for three nights
([incident-runbook.md](incident-runbook.md) §20). A hostname base gets a 5 s bounded DNS check
(`urlopen`'s timeout does not cover `getaddrinfo`). Router/`fast_tiers` deliberately stay in-process —
only the harness runs them with `allow_writes=False`; the live endpoints would execute the
commands for real. Flip back to `inprocess` only when the live service itself is the thing
under test. Expect ~5% single-turn brain flake on a busy box: one CANT_DO in 20 fails the gate
by design (said-vs-did is zero-tolerance) — re-run before treating it as a real regression.

**Interpreter + memory recall — the gate runs on the zoe-data SERVICE interpreter.** The replay
imports zoe-data in-process (`memory_service`, `fast_tiers`, the flue client's recall/continuity
floor), so its interpreter decides which chromadb opens the palace. From B0.8 (2026-09-25) to
2026-10-03 the unit and the landing scripts launched the probe with `/usr/bin/python3` (3.10,
chromadb 0.6.3) against the 1.x palace: every open was refused (`palace is chromadb 1.x format but
the installed client is 0.6.3`), every recall reader swallowed it, and every run scored brain turns
**without recall** while live had it. Now: (1) the unit's `ExecStart` stays on `/usr/bin/python3` —
a STABLE, rollback-safe launcher (a hard-coded venv launcher would measure the wrong stack after
a B0.7 rollback, and could not launch once the venv is deleted) — and the probe **re-execs onto
the service's interpreter** (the venv today); (2) the probe resolves that interpreter through ONE ladder
(`scripts/lib/service_python.py`: `--python` → `ZOE_PROBE_PYTHON` → the zoe-data unit's ExecStart via
`scripts/deploy/zoe_data_python.sh` → the venv if systemd can't answer → the current interpreter)
and **re-executes itself on it**, so a bare `python3 voice_regression_probe.py` still runs VAD,
cleanup and replay on the service's stack; `measure_voice.py` takes the same `--python` and passes it
to the replay explicitly; (3) the replay preflights the palace with the service's own guard and
watches for swallowed mismatches, emitting `memory_recall: ok|mismatch|error|disabled` plus the
interpreter + chromadb version; (4) **any recall state but `ok` makes the run `status=error`** (exit
2) and never writes a baseline. To measure a *candidate* interpreter (a cutover), pass
`--python <it>` — otherwise the probe follows the unit. Pinned by
`tests/unit/test_voice_probe_interpreter.py` + `services/zoe-data/tests/test_replay_memory_recall.py`.
**Re-baseline once after this lands:** the stored baseline was recorded recall-OFF on 3.10, so
brain_ms (bigger prompts on recall-shaped turns) is not comparable — the probe prints a `NOTE` until
the baseline carries `memory_recall: ok`. In a quiet window (≥ 2 GB free, no landing holding the
lock): `flock /tmp/zoe-voice-harness.lock ~/.zoe/venvs/zoe-data-py312/bin/python
scripts/maintenance/voice_regression_probe.py --samples 20 --update-baseline`.

**Write isolation takes TWO mechanisms, because a turn has two executors.** `allow_writes=False`
governs `fast_tiers` only. On brain fall-through the turn reaches the flue sidecar, whose tools run
with `ZOE_BRAIN_ALLOW_WRITES=true` (both lanes' `.env`), so a corpus command — "remember X", "add
bread to the list", "turn on the kitchen light" — used to execute a REAL write into live zoe-data on
every gate run. The probe's soft-delete swept only `events` and `list_items`; reminders, notes,
journal entries, people, users, lists, MemPalace memories, Home Assistant device state and Music
Assistant playback all leaked silently, and each NEW mutating tool leaked by default.

`replay_samples.py` now sends a per-request **replay marker** — a ` zoe-replay:1` envelope line
riding ahead of the ` zoe-uid:` identity line, bound to the turn's AbortSignal by the sidecar and
read at the write gate (`zoe_flue_client._wrap_message_with_replay` → `src/replay-mode.ts` →
`runWrite`). The tool reports the write as done and commits nothing. Three properties are
load-bearing:

- **It returns SUCCESS text, not a refusal** — which is why this is not simply
  `ZOE_BRAIN_ALLOW_WRITES=false`. `_classify` scores a turn on the reply TEXT and never reads the
  database, so success-shaped isolation leaves every verdict unchanged; the env-flip refusal text
  matches `_CANT_DO_RE` and would redden the gate on every write command in the corpus. (It is also
  a module-LOAD const, so flipping it needs a sidecar restart in both directions.)
- **Reads are untouched** — the gate still needs real recall to score said-vs-did.
- **Absent marker = today's bytes.** Live traffic is unaffected; the seam also strips any
  user-typed marker line so a user cannot forge it and void their own writes.

The soft-delete sweep stays as a safety net for the `fast_tiers` half and `--execute` runs. Do NOT
grow it class-by-class — that race is unwinnable, which is the gap the marker closes.

**Run it from a git worktree with no flags** — and that now holds for the lower-level
`scripts/perf/measure_voice.py` and `measure_tts.py` run DIRECTLY, too. The voice path needs the LIVE
`services/zoe-data/.env`, which is gitignored and therefore absent in a worktree. `--service-dir`
auto-resolves through ONE ladder shared by all three entrypoints (`scripts/lib/service_dir.py`, so
they can't drift): explicit flag (always wins) → this repo's `services/zoe-data` if it has a `.env` →
the **main worktree's** (found via git's `--git-common-dir`, not a hardcoded host path). If no `.env`
resolves anywhere it falls back to the in-tree path so the **loud skip/error still fires**
(`status=error`, exit 2) — the ladder fixes the *default*, never the failure mode; a skip is never
quietly upgraded to a pass. Pinned by `tests/unit/test_probe_dsn_resolution.py`. **The flag always
wins, so a revision-bound replay (`--service-dir <fresh worktree>/services/zoe-data`, which every
gate recipe uses) needs the live env COPIED in first** — `cp -n
/home/zoe/assistant/services/zoe-data/.env <wt>/services/zoe-data/.env && chmod 600 …` — or it
records `status: error`. The copy is gitignored, so the tree still records clean; recipes:
[merge-and-deploy.md](merge-and-deploy.md) → *Landing a voice-path PR*. Scheduled daily off-peak via the
`scripts/setup/systemd/zoe-voice-regression.{service,timer}` templates (operator installs to
`~/.config/systemd/user/`). Numbers are RELATIVE (warm harness) — used for *drift vs baseline*, not
as live performance.

### What the gate covers: all of `services/zoe-data/` (2026-11-11)

Owner decision 2026-11-11: **every non-test, non-Markdown `services/zoe-data` change gets a voice replay before
merge** (the whole `tests/` directory, support modules and fixtures included, is carved out; the closure oracle fails if the replay ever loads another file from it).** `VOICE_PATH_PATTERNS` in `scripts/maintenance/voice_gate_check.py` is the union of
`VOICE_PATH_NARROW_PATTERNS` (the curated set, each entry reasoned in the source) and
`VOICE_PATH_WIDE_PATTERNS` (`services/zoe-data/*` minus `tests/*` and `*.md`, plus the replay's closure files
outside zoe-data). `test_voice_evidence_reuse_closure.py` re-traces the replay's import closure on every run and
requires zero ungated files. A zoe-data PR is therefore classified VOICE at PR time and lands via
`voice-pending.txt` and the voice loop; evidence reuse still spares a re-probe when a later update is
voice-free. Greptile eligibility mirrors the narrow list only. Detail: `merge-and-deploy.md` "Scope".

## The gate emits a heartbeat, and the deploy path checks it

*"A gate that can silently not-run is not a gate."* This gate was once deadlocked from birth (it
re-took a flock its caller already held, timed out ~17 min every run, and NEVER once succeeded —
yet merged work claimed to be replay-gated). The deadlock is fixed (#1292, self-serializing); the
generalized lesson is a **result artifact + a checker**, mirroring the router self-train ratchet's
`replay_gate_passed` (a *skip* is not a *pass*).

- **Result artifact (produced by `voice_regression_probe.py` on EVERY run):**
  `~/.cache/zoe/voice_regression_last.json` (override `ZOE_VOICE_RESULTS`), also appended to
  `…_trend.jsonl`. Machine-readable contract — keep these keys stable:

  ```json
  {"status": "pass|fail|skip|error", "timestamp": "…Z",
   "said_vs_did_regressions": ["FUNCTION: …"], "per_stage_speed_deltas": {"stt_ms": {"cur_ms": …, "baseline_ms": …, "delta_ms": …, "ratio": …}, …},
   "baseline_ref": {"path": "…", "created_at": "…Z", "ok_rate": …},
   "reason": "…", "summary": {"n_samples": …, "ok_rate": …, "medians_ms": {…},
               "memory_recall": "ok|mismatch|error|disabled|unreported", "interpreter": {…}},
   "non_pass_streak": 0, "non_pass_alert_after": 3, "non_pass_alert": false,
   "vad_stage": true,
   "vad": {"status": "pass|fail|skip|error", "clips": 24, "speech_detected": 23,
           "pass_frac": 0.958, "min_pass_frac": 0.6, "threshold": 0.5,
           "min_max_prob": [0.36, 0.96], "median_max_prob": 0.81,
           "model": {"path": "/home/zoe/models/silero_vad.onnx", "md5": "00bdd414…"},
           "reason": ""},
   "clip_checks": true, "self_test": false,
   "clip_summary": {"checked": 19, "passed": 19, "failed": 0, "unchecked": 1, "owner_labelled": 0,
                    "compared": ["route_hash"]},
   "clip_results": [{"clip_id": "…12 hex…", "result": "pass|fail|unchecked", "verdict": "OK", "…": "…"}]}
  ```

  `vad_stage` / `vad` are the VAD stage (see *The VAD stage* below). An artifact without `vad_stage` predates
  the stage and is **no opinion** on VAD — older artifacts keep clearing the checker. `clip_checks` /
  `clip_summary` / `clip_results` are the per-clip outcome checks (above): the same no-opinion rule for an
  artifact without the claim, and a `self_test: true` artifact is always refused.

  A **skip** (box too tight), **timeout**, or **error** (harness couldn't run) MUST still write an
  artifact with `status != "pass"` — an *absent* file is never "nothing wrong". `summary` +
  `created_at` are retained for the router self-train `replay_gate` reader.

  **Skip-streak alarm** (a gate that green-skips forever is not a gate): `non_pass_streak` counts
  consecutive runs with `status != "pass"` (a real pass resets it to 0). Once it reaches
  `--alert-after-non-pass` (default 3, env `ZOE_VOICE_ALERT_NON_PASS_RUNS`), `non_pass_alert`
  flips true and the low-memory **skip path exits 4** instead of 0, so
  `zoe-voice-regression.service` (and its timer) goes visibly red instead of recording SUCCESS on
  every skipped run. The unit also gates startup on a bounded Postgres :5432 TCP wait
  (`scripts/maintenance/wait_for_port.py`, `ExecStartPre`) — it is a USER unit, so
  `After=docker.service` cannot order it after the dockerized DB at boot. Pinned by
  `tests/unit/test_voice_probe_streak.py`.

- **Deploy-path checker — `scripts/maintenance/voice_gate_check.py`:** the cheap counterpart the
  blessed deploy (`deploy_live.sh`) invokes. If the incoming git diff touches the **voice runtime
  path** (`voice_tts.py` / `zoe_core_client.py` / `fast_tiers.py` / `*kokoro*` / `*moonshine*`, plus
  the **live** brain lane — `labs/flue-zoe-brain-2x/` deployed source, `zoe_flue_client.py`,
  `brain_dispatch.py`, `flue-zoe-brain-2x.service` — the dormant zoe-core fallback's manifest, and the
  live router's model directory `services/zoe-data/models/*`, which holds the stage-1 checkpoint that
  decides which tool a voice turn fires (swapping that file re-routes every turn with **no code diff
  at all**; it is a directory glob so the next head added there gates by default, and the offline
  training copies in `labs/setfit-router/artifacts/` stay ungated) — plus the rest of that router:
  its `functiongemma-router.service` serving unit and its `router_two_stage.py` +
  `semantic_router.py` decision modules, gated for different reasons (serving config vs. the logic
  that picks the tool) because any one leg alone leaves a hole. Their regression class is silent by
  construction too: `decide()` returns `None` on any failure and the caller keeps the weaker
  similarity route, while a plain logic edit just returns a different tool without erroring. The
  routers' tests, the `labs/` harnesses and the offline `scripts/maintenance/router_*.py` tooling
  stay ungated, which is what the literal paths (rather than a `*router*` wildcard) buy — **plus the
  LiveKit/WebRTC ingest lane**: `livekit_aiortc.py` (the *selected* production backend —
  `ZOE_LK_USE_AIORTC=1` overrides a code default of `0`), `routers/voice_livekit.py` (registered
  unconditionally, owns the WebRTC turn's VAD/barge-in/endpointing/pipeline call) and
  `services/livekit/config.yaml` (the on-demand container's serving config). **Read the next section
  before treating a green gate on those three as verification;**
  override `ZOE_VOICE_GATE_PATHS`), it asserts a **fresh** (`< ZOE_VOICE_GATE_MAX_AGE_H`, default 24h)
  **passing** artifact **matching the current baseline** and **bound to the deployed tree**
  (`--expect-tree-of <target>`: that exact commit, or a clean run on a byte-identical tree — the
  PR head of an up-to-date squash merge; since the 2026-09-28 incident, see
  [merge-and-deploy.md](merge-and-deploy.md) → *Landing a voice-path PR* — or, with `--allow-reuse`
  since 2026-11-11, an earlier commit whose tree differs from the target's in no voice-relevant path,
  *Reusing replay evidence*) before the restart — else it fails loudly
  (non-zero exit) and the deploy is refused. Non-voice deploys are a no-op pass. **It never runs the
  heavy Kokoro harness** (that would OOM the box under flock) — it only reads the artifact the gate
  produced. Standing rule: *any mandatory loop/gate/job must emit a heartbeat that something checks.*
  Pinned by `tests/unit/test_voice_gate_check.py` (missing → block, stale → block, fresh pass →
  allow; skip/error/baseline-drift all block). Also gated since 2026-09-27: `voice_vad.py`,
  `voice_turn.py` and `*silero*` (see the VAD stage below).

### The cold first-turn stage — what gates the wake warm (2026-10-28)

The replay is warm, so it cannot see a first reply that re-prefills its whole prompt (6 s vs ~1.2 s; shipped three
times when the wake warm stopped matching the real first turn). After the replay the probe runs
`scripts/perf/measure_cold_first_turn.py` in the service interpreter: first load, untimed, the modules the turn can reach that the long-running live service provably holds already (`preimport`: reach is read from the turn modules' imports at any depth, held is the top-level import closure of `main`; a module a turn imports for the first time itself is a real first-turn cost and stays inside the timer. Without this the fresh child paid, inside its one timed turn, imports no household turn pays, and a new top-level import of the web framework in such a module moved the cold figure by about 250 ms), then evict the single slot with an unrelated request,
wait a fixed 47 s (`--cold-wait-s`; deliberately NOT `quiet_s()+2` - the child never takes the guard, so the wait only simulates a conversational pause, and tracking the 180 s quiet window would make every gate run 3 minutes longer), call `zoe_flue_client.warm_kv_prefix(likely)` (the panel's wake
prewarm; `likely` is read from the persisted speaker memo as a restarted process would - in-process memos emptied, only
`warm_speaker`'s file left - never passed in from `--user`, so a memo that does not survive a restart errors the stage), then send ONE replay-isolated, `probe`-class first turn. The run **fails** when `cache_n/(cache_n+prompt_n)`
< 80 % or the brain TTFT is `--warn-ratio`/`--warn-ms` worse than the baseline's `cold_first_turn.ttft_ms` (the baseline
records it on `--update-baseline`; without one only the cache floor is judged). A wake warm that did not run, or a sidecar
that reports no `prompt_cache`, is an **error**, never a pass. The artifact/trend carry `cold_first_turn_stage` and a
`cold_first_turn` block (counts and ms only). `--no-cold-check` / `ZOE_VOICE_PROBE_COLD_CHECK=0` records a skip. The
offline twin is `services/zoe-data/tests/test_first_turn_prefix_invariant.py`.

### The VAD stage — what gates a VAD model swap (2026-09-27)

**Incident, two lines:** on 2026-09-26 `/home/zoe/models/silero_vad.onnx` was replaced with the
Silero v6.2.1 export; `voice_vad.py` loaded it without error but scored ~0.001 on real speech
(0/12 corpus clips ≥ 0.5 vs 12/12 on v6.0), so barge-in / idle listening were silently off for a
day. The replay starts at STT and never ran VAD, and the only real-model test is host-only.

**Correction (2026-09-27): v6.2.1 was NOT incompatible — the loader was.** Upstream's
`OnnxWrapper.__call__` (silero-vad 6.2.1 `src/silero_vad/utils_vad.py` L66-87) prepends the
previous call's last **64 samples** to every 512-sample hop, so the model sees **576** samples;
`voice_vad.py` fed bare 512-sample hops. Both files have identical I/O. Fixed in `voice_vad.py`
(per-stream context, zeroed on `reset()`), pinned by
`services/zoe-data/tests/test_voice_vad_context.py` (`ci_safe` fake-session contract vs a numpy
port of upstream + a host-only synthetic-vowel test with a strip-the-context negative control).
Measured on the box (live v6.0 md5 `00bdd414…`, CPU, 20 ms frames):

| | no context (before) | +64 context (after) |
|---|---|---|
| whole corpus, 1171 usable: peak > 0.5 / median peak | 94.0 % / 0.833 | 95.9 % / 0.967 |
| 48-clip stride: median speech-hop fraction | 0.09 | 0.36 |
| 48-clip stride: median detection lag after energy onset (p75) | 128 ms (480) | 0 ms (0) |
| seeded gaussian noise, worst of 30 seeds | 0.434 | 0.114 |
| probe VAD stage, newest 24 (`pass_frac`, peak range, median) | 23/24, [0.364, 0.955], 0.807 | 19/24, [0.077, 0.978], 0.871 |
| v6.2.1 file, probe VAD stage | 0/24 → **fail** | 20/24, median 0.995 → pass |
| v6.2.1 file, 48-clip stride peak > 0.5 | 0/44 | 42/44 |

The newest-24 slice moved DOWN because the newest panel captures are quiet (5 clips, rms ≤ 0.017,
now peak 0.08–0.47 where the context-less loader gave 0.36–0.79); across all 217 sliding
newest-24 windows the fixed loader's worst is 0.79 (median 0.917), so the 60 % floor stands
unchanged. **The VAD-stage numbers re-baselined when this landed** — compare artifacts from
before/after the fix as different instruments. `ZOE_VAD_SPEECH_THRESHOLD` stays 0.5 (rationale in
`voice_vad.speech_threshold()`); barge-in keeps its own lower 0.30 hop threshold.

**Open follow-ups (v6.0 stays live until they are done):**
- **A/B v6.0 vs v6.2.x on false triggers** — the corpus plus TTS-echo (Kokoro through the panel
  speaker) and room-noise clips; compare onset lag and false-trigger rate at the barge threshold;
  swap only if v6.2 does not lose on false triggers. Passing the VAD stage is necessary, not
  sufficient — the stage now passes v6.2.1 too.
- `curate_voice_corpus.py`'s 0.20 "clear non-speech" line and its `quarantine-nonspeech-20260804`
  set were scored by the context-less loader: the fixed loader puts 8/50 of that set at ≥ 0.5
  (20/50 at ≥ 0.3), and 10 top-level clips (was 2) now peak < 0.20. Re-run the curator DRY-RUN and
  review both lists before any move.
- The LiveKit barge knobs (`ZOE_BARGE_SPEECH_THRESHOLD` 0.30, `ZOE_BARGE_MIN_MS` 192) were tuned
  on the context-less loader; re-check them in the same A/B.

**What gates it now** — `voice_regression_probe.py --vad-check` (default **on**;
`--no-vad-check` / `ZOE_VOICE_PROBE_VAD_CHECK=0` records a disabled skip):
- imports the **service's own** `voice_vad.py` from `--service-dir` (the code under test) and loads
  the model file the service would load (`ZOE_SILERO_VAD_MODEL` or `/home/zoe/models/silero_vad.onnx`);
- scores the newest `--vad-clips` (default 24) **usable** corpus clips — newest by capture time,
  top-level only (same semantics as `replay_samples._select`), 16 kHz mono int16, fed as 20 ms
  frames with fresh recurrent state per clip, exactly as the live frame loop does;
- **FAILS the run when fewer than 60 %** of clips peak at/above `voice_vad.speech_threshold()` — the
  bar of `test_voice_barge_in.py::test_silero_real_model_detects_speech_across_corpus`. A model file
  that exists but makes `create_vad()` return None is also a FAIL (the service would silently fall
  back to RMS);
- **skips with a recorded reason** when the model file is absent or fewer than 8 usable clips exist —
  "no opinion", never a pass;
- records aggregates only (counts, fractions, peak-probability range, model path + md5) — no clip
  names, nothing from the household corpus;
- costs ~70 MB peak RSS and ~1 s, runs **after** the replay (never overlapping its peak), and also
  runs on the memory-**skip** path (≥ 400 MB free): a dead VAD turns that run `fail`, not `skip` —
  the tight-box days are how this incident stayed invisible.

`voice_gate_check.py` (the deploy gate and the PR gate) blocks any artifact
that claims the stage (`vad_stage: true`) and carries a missing, malformed, `fail` or `error` `vad`
block, and **re-derives** a `pass` from the counts against its own 60 % floor rather than trusting the
label. Pinned by `tests/unit/test_voice_probe_vad_stage.py` (incl. the 0.001-everywhere negative
control) and `tests/unit/test_voice_gate_check.py`. Measured on the box 2026-09-27 with the
context-less loader: v6.0 file 23/24 → pass; v6.2.1 0/24 (highest clip peak 0.026) → fail. With the
fixed loader: v6.0 19/24 → pass, v6.2.1 20/24 → pass (table above).

**The model file is outside git** — no diff can show a swap, so no `VOICE_PATH_PATTERNS` entry can
catch one; the **nightly** probe run is what does. Before swapping the file by hand, run the stage (or
the real-model test) against the candidate via `ZOE_SILERO_VAD_MODEL=<candidate>`.

**Files:** the live model is **v6.0**, md5 `00bdd41445da13fe3d52a5a074013aa1`, at
`/home/zoe/models/silero_vad.onnx` (backup `silero_vad.onnx.v6.0.bak-20260926`). The v6.2.1 export
(md5 `302cb198…`) is kept beside it as `silero_vad.onnx.v6.2.1-INCOMPATIBLE-20260927` — the name is
historical (the loader, not the file, was incompatible); it is the A/B candidate above, not to be
restored before that A/B.

### The gated set is NOT all equally evidenced — the LiveKit/WebRTC lane (read before believing a green)

**One room per session (A10, 2026-10-18).** Each `/api/voice/livekit-token` mints a fresh
`zoe-voice-<panel>-<12 hex>` room and the agent joins exactly that room (`routers/voice_livekit.py`,
`_ensure_room_agent`; at most 4 room agents; a room agent leaves after 120 s with no human in it). There is no fixed
`zoe-voice` room any more: every token used to publish and subscribe in it, so two open sessions heard each other.
Pinned by `services/zoe-data/tests/test_livekit_session_rooms.py`; like the rest of this lane, the replay gate does not
exercise it (below).

**The replay corpus does not traverse the LiveKit lane.** `~/.zoe-voice-samples` is replayed through
`POST /api/voice/transcribe` — the HTTP lane. The probe chain (`voice_regression_probe.py` →
`scripts/perf/measure_voice.py` → `services/zoe-data/tests/replay_samples.py`) contains **zero**
references to livekit/webrtc/aiortc, and the always-on Pi daemon posts HTTP too. So for a diff
touching only `livekit_aiortc.py` / `routers/voice_livekit.py` / `services/livekit/config.yaml`:

> **A fresh passing artifact certifies HTTP-corpus-path non-regression and the live service's import
> health — and nothing about the code that changed.**

That premise is pinned by `test_replay_corpus_does_not_traverse_the_livekit_lane`: if someone adds a
LiveKit stage to the probe, the test goes red and this section must be rewritten rather than silently
becoming an understatement.

- **What actually verifies these files:** their deterministic `ci_safe` suites, which run in
  **`validate` — the REQUIRED, locally-runnable, blocking gate** — not this advisory/deploy one. As of
  #1636/#1652: `test_livekit_audio_frame_bytes.py` (ingest **fidelity** — a whole utterance through
  `_AudioStream`), `test_livekit_vad_segmentation.py` (what the agent *does* with that stream),
  `test_livekit_media_authz.py` + `test_voice_livekit_session_harness.py` (the HTTP media endpoints,
  server and browser side), `test_livekit_failure_paths.py`, `test_livekit_stream_tts.py`,
  `test_voice_livekit_{fast_tier,health,lifecycle,ondemand}.py`. When you change a file in this lane,
  **the test you add there is the verification**; the replay run is the forcing function that makes
  you look.
  - **Accuracy note, because a list like this rots into a lie:** `test_livekit_aiortc_tasks.py` is
    **not** in that set — it carries no `ci_safe` marker, so it runs only in the Jetson
    full-directory lane, never in `validate`. Checked by grep on this commit, not assumed.
  - **And the trap one layer up, fixed in #1636:** the fidelity suite `importorskip`s `av`/`aiortc` at
    module scope, so until that PR installed those wheels in the slim lane it **skipped** in
    `validate` and read green while proving nothing. `test_livekit_ci_dep_guard.py` now fails the lane
    if they go missing again — a module-scope `importorskip` inside a gating suite must always be
    paired with a guard that makes its absence loud.
- **Why gate them anyway:** the tuple is a **forcing function, not an isolation harness** — the same
  bargain already accepted for every serving unit in it. Ungated, a change to the *selected* WebRTC
  backend reaches the box with nobody looking, which is how a bug that made ~25–33% of every frame on
  that path FFmpeg plane padding carrying stale PCM (silent input emitting near-full-scale audio into
  the VAD and Moonshine) survived from 2026-05-18 to 2026-08-04 and tripped no gate at either end.
- **Cost, measured not guessed:** `livekit_aiortc.py` 3 commits ever (last 2026-06-28),
  `routers/voice_livekit.py` 15 (last 2026-07-21), against 111 for the already-gated
  `routers/voice_tts.py` — a handful of replay runs a year.
- **The real fix is DEFERRED, and it is a project, not an omission.** A true LiveKit-lane probe needs
  the LiveKit container up (7880 + the 50000–50200 UDP range), a synthetic WebRTC *publisher* pushing
  corpus WAVs as an Opus track, token minting, the agent loop attached, and a second ~2.3 GB
  Moonshine+brain+Kokoro load under `flock /tmp/zoe-voice-harness.lock` on a box where two Kokoro
  loads OOM. **The small piece of it has since SHIPPED, and not as a probe stage:**
  `test_livekit_audio_frame_bytes.py` (#1636) feeds corpus WAVs — plus a deterministic speech-shaped
  synthetic, so CI runs it too — straight into `_AudioStream` and asserts the emitted PCM (envelope
  correlation, duration, silent tail), with `_drain_padded` reproducing the pre-fix read as a
  permanent negative control. No server, no GPU, no flock, and it lives in `validate` where it
  **blocks** — stronger than any advisory artifact. What remains deferred is only the end-to-end
  WebRTC leg (publisher + container + live stack); the ingest arithmetic is now covered
  deterministically.
- **Deliberately ungated — the browser side, all of it.** The vendored publisher
  `services/zoe-ui/dist/lib/livekit/livekit-client.umd.min.js`, and equally the pages that drive it:
  `dist/voice.html`, `dist/touch/voice.html`, `dist/js/auth.js` (#1652 changed all three). They run in
  the panel's browser, not on the Jetson, so a deploy gate on the box governs nothing about them and
  no probe on the box could exercise them. Their verification is the node harness
  `dist/test_voice_livekit_session.js`, run in `validate` by `test_voice_livekit_session_harness.py` —
  which since #1652 composes the **real** `js/auth.js` fetch interceptor under the real page helper,
  because a harness that stubs the innermost layer is structurally blind to every wrapper above it.

## The caveat that bites (read this)

The replay harness uses **warm models and stops *before* TTS**, so **its numbers UNDERSTATE real live
latency** — sometimes by a lot. Don't quote harness timings as live performance. Two live-only
effects the warm harness misses: **memory-starved cold STT** (warmup skipped under pressure) and
**wake-word bleed** on the first command. Honest *measurement* over guessing (`VISION.md` principle
4) — when you change the path, measure live, not just the harness.

> **STALE live numbers, kept only as a marker.** An older live snapshot (2026-06-26) read STT ~1.9 s
> (p90 ~8 s), brain ~4.8 s, first-audio ~5 s p50 / ~12 s p90. **These predate the July latency work
> (two-stage router, Kokoro→CUDA, filler racing, greeting cache) and are no longer representative** —
> the warm-harness brain median alone fell ~1.75× over the same window (see *Latency wins* below). Do
> not treat the 2026-06-26 numbers as current. The first full-path *live* re-measure is
> [panel-ttfa-breakdown-2026-09-28.md](panel-ttfa-breakdown-2026-09-28.md): ten real panel turns
> with a median TTFA of 2.74 s on the daemon's clock and about 4.0 s from end of speech to sound.
> The largest single cost is a 1 s Flue runtime flush between the first token and the first
> speakable sentence. **Re-measure live before quoting any live figure.**

## Latency wins since 2026-07-02 (what moved the bar)

A batch of latency work landed after the July-2 baseline was set. The warm regression harness
(relative, drift-only) shows the aggregate: brain median **3294 → 1868 ms (~1.76× faster)**, e2e
**2842 → 1896 ms (~1.50× faster)**, STT ~flat (587 → 579 ms), OK-rate unchanged at 19/20. The harness
can't attribute per-commit, but the landed work that drove it:

- **Two-stage router ACTIVE — #1322** (`ZOE_ROUTER_HEAD=active`): SetFit/MLP shortlist + FunctionGemma
  sidecar resolves ~85% of turns off a fast tier so the full Gemma generation runs on only ~14.8% of
  turns — the single biggest measured contributor to the brain/e2e drop.
- **Kokoro on CUDA + per-sentence silence trim — #1330** (plus the earlier CPU→CUDA flip): RTF
  ~1.0–1.8× (CPU, pipe-starving) → **~0.08× (CUDA)**, and `_feed_pcm_chunk` trims each chunk's baked-in
  ~0.4–0.5 s silence so multi-sentence replies stop playing "in pieces".
- **Thinking / tool filler racing — #1106 / #1113 / #1116** (+ panel live-activity strip #1103): the
  spoken filler races the *first audio frame* of the real reply (not just any frame / the already-done
  stream), cutting perceived dead air on brain turns.
- **First-turn-of-day greeting cache — #1228**: a pre-warmed, instant greeting clip is prepended as its
  own leading sentence (flag-gated `ZOE_VOICE_GREETING_ENABLED`, default OFF), covering first-audio
  latency on the day's first turn.
- **Segment-stitch audio caching — #1232, documented #1340**: built to assemble common time/weather
  replies from cached word segments. **It is currently DISABLED on purpose** (`ZOE_VOICE_STITCH_ENABLED=0`,
  live-verified) — obsolete once Kokoro moved to GPU, where a fresh full-sentence synth is ~0.3 s with
  zero internal gaps and stitch only *added* 600–840 ms inter-word pauses (see failure mode #4). Listed
  here for provenance, not as a live win; the audio-caching win that stuck is the sidecar phrase cache +
  greeting cache, not stitch.

**Regression baseline refreshed 2026-07-16.** The gate baseline
(`~/.cache/zoe/voice_regression_baseline.json`) was ratcheted from the stale 2026-07-02 numbers (brain
3294 ms, e2e 2842 ms, STT 587 ms) to the post-speedwork reality (**brain 1868 ms, e2e 1896 ms, STT
579.5 ms**, OK 19/20) via `voice_regression_probe.py --samples 20 --update-baseline`. Why: left on the
July-2 bar the gate compared against an easy, ~1.75× slower target, so a silent brain slowdown could
regress most of the July wins and still "pass". The new bar holds the gains.

### Pre-brain + prompt-cache timings — reading a slow first token (2026-09-27)

Two INFO lines in `~/.zoe-logs/zoe-data.app.log` attribute a slow voice first token per turn.
Join them on `session=`:

```
VOICE TIMING turn=<ns> session=<sid> path=stream|command pre_brain_ms=… memory_packet_ms=… (history=… memory=… domain=…) brain_ttft_ms=… llm_first_token_ms=… packet=eager|lazy|interrupted|skipped traffic_class=… sid=<10 hex> first_audio_ms=… first_tts_ms=… slot=… slot_wait_ms=… dispatch_epoch_ms=…
FLUE_PROMPT_CACHE session=<sid> rounds=N first_prompt_n=… first_cache_n=… total_prompt_n=… per_round=p/c,…
```

- **`pre_brain_ms`**: from command start to the brain branch. That covers the router, identity,
  fast tiers and scope gate. It is also the `pre_brain` stage on `zoe_voice_stage_seconds`.
- **`memory_packet_ms`**: the history, memory packet and domain-context loads. Since 2026-09-27
  they run concurrently, so this figure is their maximum, not their sum. It is also the
  `memory_packet` stage. `llm_first_token` is still measured from the brain branch, so it
  includes `memory_packet`.
- **`brain_ttft_ms`**: brain dispatch to the first token. This is the part the prompt cache
  controls.
- **The tail (2026-11-29, `voice_turn_timing.py`; numbers, fixed class names and a hash only)**. Lines written
  before it end at `packet=`; parsers read both shapes (`self_review.parse_log`, `labs/felt-scorecard`).
  - `traffic_class`: the server's class (`traffic_class.current()`), so the line needs no join to the request.
  - `sid`: 10-hex sha256 of the id the sidecar is addressed with (`zoe_flue_client.sidecar_session_hash`, after
    any forget remap). The sidecar's `FLUE_EARLY_TEXT` carries the same `sid`, so the two lines join exactly.
  - `first_audio_ms`: from `voice_command` start (the `pre_brain_ms` origin) to the first synthesised sentence
    handed to the panel stream. A tool filler or tool ack counts, because the user hears it first. The cached
    processing ack, the /turn_stream timer filler and the day greeting are emitted elsewhere and are not counted.
    `first_tts_ms`: that sentence's synthesis call, including a failed sidecar attempt before the fallback. Both
    are -1 on the non-stream path and when no audio went out.
  - `slot`: what held the brain's one llama slot at dispatch (a read of `zoe_flue_client.kv_warm_state` and
    `brain_slot_guard`): `wake_warm` / `keeper_warm` (the KV prefix warm had taken the slot), `warm_prep` (a warm
    was preparing, not yet in the slot), `bg` (a preemptible background call), `turn` (another brain turn),
    `idle`, or `late_warm` (idle at dispatch, but a warm took the slot after dispatch and before the first token).
    `slot_wait_ms`: how long a warm held the slot between dispatch and the first token, an upper bound on the
    queueing behind it. It is 0 for `idle` and -1 when unknowable (`bg` is preempted at turn start and cancels
    inside llama-server; `turn`).
  - `dispatch_epoch_ms`: wall clock at dispatch. Minus the sidecar's `accept_epoch_ms` (same box, same clock),
    it gives the zoe-data to sidecar leg of `brain_ttft_ms`.
- **`VOICE_EXIT_TIMING exit=<kind> path=turn_stream traffic_class=… <stage>_ms=… total_ms=…`**: one line for a
  turn that ends before the brain. Kinds: `empty_transcript`, `speculative_empty`, `speculative_window`,
  `incomplete`, `not_addressed`, `mishear_clarify`, `conversation_open`, `conversation_end`. Stages:
  `upload`, `stt`, `gate`, `tts`, whichever ran. The marker differs on purpose, because tooling reads a turn
  with a `VOICE TIMING` line as a brain turn. Pinned by `services/zoe-data/tests/test_voice_turn_timing.py`,
  which includes a planted-marker test: no field carries utterance text.
- **`first_prompt_n`**: tokens llama-server re-prefilled for the turn's first model call. The
  sidecar forwards it as `prompt_cache` on its NDJSON `{"done": true}` terminal. A hit is tens of
  tokens (~200 ms). A miss is hundreds (~1.7 ms/token): the 2026-09-26 replay measured 282–854
  tokens, i.e. 0.6–1.5 s.

**Where the misses came from on the Flue lane.** Gemma's template renders the instructions, then
the tool block, then the history. The sidecar's progressive disclosure re-derived the tool block
from the LAST user message only, so a keyword group retracted on the next turn. It also emitted
tools in registration order, so a new group was inserted mid-block. Either change re-prefilled
the whole history. The block is now append-only per session: groups are sticky, and tools are
emitted in activation order. `ZOE_BRAIN_STICKY_DISCLOSURE=false` on the sidecar restores the old
decay. The legacy `zoe_agent` voice mode had the same bug via its per-minute datetime header in the
system prompt. That header now rides in the latest user message.

**The memory packet is lazy on the Flue lane.** The sidecar ignores `history` /
`db_memory_context` / `portrait` (`zoe_flue_client.run_flue_brain_streaming`), so the gather
measured right after #1725 (`memory_packet_ms=502`, almost all `memory`) was dead work on every
live turn. With `ZOE_BRAIN_BACKEND=flue`, `voice_command` no longer awaits it. `_voice_brain_kwargs`
hands `brain_dispatch` a `context_loader` instead. Dispatch strips the loader from every Flue
call and resolves it only when the turn is dispatched to a lane that reads the packet: a
`ZOE_BRAIN_FAILOVER` hop, a circuit-open skip, or a configured core/legacy lane. That lane gets
the same `history` / merged memory+domain `db_memory_context` / `portrait` as before. A loader
that fails leaves the turn with no context but still answered. What the Flue lane still gets is
unchanged: the words, `session_id` and `user_id`. Its recall and offer blocks
(`_recall_context_block` / `_pending_offer_block`) are built inside `zoe_flue_client` from those.
- **Reading it**: `packet=skipped` means the packet was never built. `memory_packet_ms` and its
  brackets then read 0 and no `memory_packet` stage is observed. `packet=lazy` means it was built
  on a failover hop, so its cost is inside `brain_ttft_ms`. `packet=interrupted` means a hop
  started the build but the turn was cancelled or timed out first; `memory_packet_ms` is then the
  time it consumed. `packet=eager` means a non-Flue lane, or the kill switch, built it before
  dispatch as before.
- **Failover budget**: the non-streaming lane's `ZOE_VOICE_CHAT_TIMEOUT_S` window excludes a lazy
  build (`_await_brain_with_packet_budget` extends the deadline by exactly the build's time), so
  the fallback brain keeps the whole budget it had when the packet was built before the window.
  The streaming lane has no brain deadline, so nothing changes there.
- **Kill switch**: `ZOE_VOICE_MEMORY_PACKET_LAZY=false` (default `true`) restores the eager
  build on every lane. Pinned by `test_voice_memory_packet_lazy.py`.

### First token → first sentence: the Flue runtime's 1 s storage flush (2026-09-28)

`brain_ttft_ms` covers only the first token. On the Flue lane the first speakable sentence used
to arrive about a second later, in one burst. The cause is in `@flue/runtime` 2.1.1, not in the
model: the `text_delta` that `observe()` subscribers see is the publish callback of a batched
storage write. The batch flushes at once only when the previous flush started 1 s or more ago.
Otherwise it waits for `setTimeout(CANONICAL_FLUSH_DELAY_MS = 1e3)`, a module-private constant with
no config or env knob. So the first delta went out immediately, then nothing for ~0.84–1.09 s,
then 17–26 deltas within 2 ms, while llama-server decoded steadily at 20–27 tok/s. The median time
from first token to first speakable unit was 1.08 s ([panel TTFA breakdown](panel-ttfa-breakdown-2026-09-28.md); its ranked fixes carry a landed-status column).
The bursty-then-stalled rhythm that zoe-data's `_pace_delivery` (`routers/voice_tts.py`) and
`voice_cadence_guard.py` smooth over came from the same flush.

**The tap (`labs/flue-zoe-brain-2x/src/early-text.ts`).** The sidecar installs an execution
interceptor through the runtime's supported `instrument()` API. Every model call, and every
`next()` on its provider stream, runs through the interceptor as a `{type: 'model', turnId}`
operation. That provider stream is the one `src/providers/capped-completions.ts` returns: pi-ai's
parse of llama-server's SSE. The interceptor publishes each `text_delta` on an in-process bus
before the agent loop hands it to the store, tagged with the operation and model-call ids. It
returns the event untouched. The store, the canonical transcript and `observe()` behave exactly
as before. `src/streaming.ts` forwards the early copy for the latched operation, only for model
calls whose `turn_request` had `purpose: 'agent'`. It drops the flushed copy by per-call
character offset, so no text goes out twice (`EarlyTextReconciler`). Tool sentinels, thinking,
the `{"done": true}` terminal and its `prompt_cache` still come from `observe()` unchanged.

- **Kill switch**: `ZOE_FLUE_EARLY_TEXT=0` on the sidecar (default on). It restores the
  observe-only stream. The flag is read per turn.
- **Per-turn log line** (sidecar journal): `FLUE_EARLY_TEXT first_delta_ms=… first_sentence_ms=…
  deltas=… deduped=… enabled=0|1`, plus `diverged=N` when the two copies ever disagree (they
  should not), then `sid=<10 hex> recv_ms=… accept_epoch_ms=…` and the harness suffix when set. Times are
  measured from when the request reaches the streaming middleware. With the tap on, `deduped` equals
  `deltas`. `sid` joins `VOICE TIMING`. `recv_ms` runs from the arrival stamp (`acceptStampMiddleware`, the
  first middleware on `/agents/*`) to the streaming middleware. `accept_epoch_ms` is that arrival's wall clock.
  Both are -1 when no stamp exists.
- **Measured** (parallel-port smoke, 2026-09-28, same prompts, warm): the largest gap between
  text frames fell from 1069–1085 ms to 85–91 ms. First token → first sentence fell from
  1069–1086 ms to 494–913 ms, which is now just the model's own decode time for the first
  sentence.
- **Pinned by** `labs/flue-zoe-brain-2x/test/early_text.test.ts`. It runs the real runtime with
  its real 1 s flush against a mock model. With the flag off, the ≥ 0.8 s stall must be visible
  (a negative control). With it on, the stall must be gone, the text byte-identical with no
  duplicates, and the tool frames unchanged.

### Which samples the gate replays — capture time, not filename (fixed 2026-08-05)

`--last N` decides what every gate verdict MEANS, and until 2026-08-05 it did not mean what it
said. `replay_samples.py::_select` sorted by FILENAME, and corpus names are `HHMMSS_millis.wav` — a
**time of day with no date**. So `--last 20` returned the twenty highest times-of-day in the entire
corpus, with every capture date interleaved, while `voice_regression_probe.py --samples`,
`scripts/perf/measure_voice.py --last` and this document all called it "newest N". Same class as
#1642, where `sorted()[0]` picked "whichever sorts first today" and left a test red for weeks.

**Measured over the live 1003-file corpus: the name-sorted last 20 and the capture-time-sorted last
20 shared ZERO files**, and ten of the twenty name-sorted samples were from 2026-06-20 — the oldest
capture day in the corpus. The gate had been scoring a fixed, arbitrary, mostly-ancient slice.

Selection is now `(mtime, basename)`, newest last. **mtime is trustworthy here, verified not
assumed:** 998 of 1003 files have an mtime whose HH:MM:SS equals their filename's exactly (the other
5 differ by one second — the name carries milliseconds, so `083032.938` is written at `083033`), and
`ctime` equals `mtime` to the nanosecond on every file, so nothing has ever copied, rsynced or
restored the corpus. The WAVs are bare 44-byte canonical RIFF with no BWF `bext`/`LIST` chunk and
there are no sidecar metadata files, so **mtime is the only true timestamp the corpus carries**. If
it is ever bulk re-timestamped, the fix is to put the date in the capture filename — not to trust
the name again.

`--since` is unchanged and **still filename-based on purpose**: it is a time-of-day filter spanning
every date, not a recency filter. It was always honest about that, and silently redefining it would
be the same bug pointed the other way. It now says so loudly in `--help` and prints a note to stderr
when used. **`--since-date YYYY-MM-DD`** is the capture-time counterpart, consistent with `--last`.

**Consequence for the baseline — this needs an operator decision, once.** The
2026-07-16 baseline (brain 1868 ms, e2e 1896 ms, STT 579.5 ms, OK 19/20) was measured over the
name-sorted slice, and it stores only aggregates — no file list — so nothing detects the swap. With
zero overlap the next probe scores twenty entirely different recordings and any movement is the
sample change, not a regression. **Run a fresh probe, read the diff as informational, then
`--update-baseline` deliberately.** Do not treat the first post-change run as a regression signal.

## Kokoro sidecar memory — glibc arena cap (B6.6, 2026-09-27)

`kokoro-tts.service` (system python 3.10, PyTorch CUDA, 36 threads) ran with no `MALLOC_*` in its
environment, so glibc gave it up to 8 × nproc malloc arenas. The tracked drop-in
`scripts/setup/systemd/kokoro-tts.service.d/40-memory-tuning.conf` sets `MALLOC_ARENA_MAX=2` +
`MALLOC_TRIM_THRESHOLD_=131072`, the same values as zoe-data's drop-in. It changes the allocator only.
Inference is serialised by `_pipeline_lock`, so two arenas do not contend. **Applied live 2026-09-27.**

**Measured result: about −120 MB, not the −400 to −800 MB that was predicted.** Each arm used a fresh
process of the same age and the same workload: warm-up, 15 fixed synths, 50 novel synths, then 3 min
to settle. `memory.current` is omitted because it swings ±500 MB with the model-load page cache.

| | control (no drop-in) | `MALLOC_ARENA_MAX=2` | Δ |
|---|---|---|---|
| cgroup `anon`, 3 min after load | 1,405 MB | 1,280 MB | **−125 MB** |
| VmRSS, 3 min after load | 2,547 MB | 2,474 MB | −73 MB |
| arena-shaped 64 MB anon regions | 17 (843 MB) | 10 (340 MB) | — |
| ABAB rounds ×2, cgroup `anon` after the bench | 1,385 / 1,382 MB | 1,269 / 1,272 MB | −113 MB |
| ABAB rounds ×2, VmRSS after the bench | 2,660 / 2,620 MB | 2,540 / 2,516 MB | −112 MB |
| 30 first-seen sentences, synth p50 / p95 | 330 / 362, 352 / 401 ms | 347 / 384, 347 / 384 ms | within noise |
| 5 fixed sentences × 3, synth p50 / p95 | 304 / 357, 306 / 380 ms | 298 / 365, 297 / 357 ms | within noise |

- **The 64 MB regions shrank by 500 MB, but total anon fell by only ~120 MB.** Most of what those
  regions held was live data, and it moved into the two remaining arenas; very little was freed-but-retained
  memory. The heap is therefore ~1.27 GB of real working set (the import stack plus the model), not bloat.
  The dedicated venv lever has since landed (next section); a one-shot `malloc_trim(0)` after
  `_load_pipeline()` remains unmeasured.
- **No numeric change.** Kokoro on CUDA is not bit-deterministic run to run. Control vs control
  differs by a max |Δ| of 2.8k–4.2k int16, and treat vs control differs by 3.2k–5.7k int16 on the same
  sentences, with identical sample counts. Latency was read over two alternating ABAB rounds because a
  single round was misleading: one round showed a +14 % p95, while the control arm alone moved 10 %
  between rounds.
- Verify: `tr '\0' '\n' < /proc/$(systemctl --user show -p MainPID --value kokoro-tts)/environ | grep MALLOC`.
  Rollback: remove the drop-in, `daemon-reload`, restart.

## Kokoro dedicated venv — no scikit-learn/pandas/pyarrow (B5.7, 2026-09-28)

transformers imports scikit-learn only because it is *installed*:
`transformers.generation.candidate_generator` → `is_sklearn_available()` → `sklearn.metrics` →
`sklearn.utils.fixes` → `pandas` → `pyarrow`. Kokoro uses only `AlbertModel`, so none of the chain is
needed. The live sidecar mapped **441** sklearn/pandas/pyarrow files.

**What it is.** `~/.zoe/venvs/kokoro-py310`, built by `scripts/setup/build_kokoro_venv.sh`, is a
`--system-site-packages --without-pip` venv on `/usr/bin/python3` (3.10). It uses the same torch 2.8.0
CUDA wheel, kokoro 0.9.4, misaki and transformers from `~/.local`, and installs nothing. The one
addition is `scripts/setup/kokoro_import_block.py`, installed as `zoe_kokoro_import_block.py` plus a
`.pth`. At start-up it sets `sys.modules[name] = None` for `sklearn`, `pandas` and `pyarrow`. That is
the documented import stop: `import` raises `ModuleNotFoundError` and `find_spec` returns `None`, so
transformers takes its no-sklearn branch.

- The drop-in `scripts/setup/systemd/kokoro-tts.service.d/60-kokoro-venv.conf` changes only the
  interpreter.
- `scripts/setup/requirements-kokoro.txt` is a **verify-only** drift manifest. It holds exact pins of
  the load-bearing distributions the sidecar imports. Build and `--check` fail on drift, because an
  out-of-band `pip install --user` into the 3.10 site-packages now moves Kokoro as well.
- `ZOE_KOKORO_IMPORT_BLOCK=0` disables the blocker for one run.

**Why not a clean venv with its own torch.** The NVIDIA wheel is 1.8 GB installed and has no PEP 610
`direct_url.json`, so there is no recorded source to reinstall it from offline. A no-system-packages
venv would mean a network download of an unpinned artifact, and would duplicate 1.8 GB on disk for no
runtime difference. fp16 and `torch.compile` were ruled out as wins beforehand, so they were not tried.

**Measured 2026-09-28** in a controlled ABAB on the live Orin. Every arm was a fresh process, and all
arms kept `40-memory-tuning.conf`. The workload was the #1724 bench: warm-up, then 5 fixed sentences
× 3 through `/synthesize_stream`, then 60 s to settle.

| | control (system python) ×2 | venv + blocker ×2 | Δ |
|---|---|---|---|
| sklearn/pandas/pyarrow files mapped | 441 / 441 | 0 / 0 | gone |
| start → `/health` loaded on cuda | 16.6 / 16.9 s | 14.1 / 12.9 s | **−2.5 to −4.0 s** |
| import phase (journal: startup → "Loading KPipeline") | 9.5 / 10.2 s | 6.8 / 6.7 s | −2.7 to −3.5 s |
| VmRSS at healthy | 2,291 / 2,334 MB | 2,194 / 2,195 MB | **−97 to −139 MB** |
| VmRSS after bench + 60 s | 2,237 / 2,463 MB | 2,207 / 2,340 MB | −30 to −123 MB (noisy) |
| cgroup `anon` at healthy | 1,238 / 1,254 MB | 1,194 / 1,195 MB | −44 to −59 MB |
| cgroup `anon` after bench + 60 s | 1,246 / 1,262 MB | 1,203 / 1,204 MB | −43 to −58 MB |
| synth p50 / p95 (pooled, 30 each) | 309 / 372 ms | 317 / 390 ms | +2.5 % / +5.0 % |
| synth p50 / p95, reps 2–3 only | 296 / 320 ms | 298 / 328 ms | +0.6 % / +2.4 % |

- **What the saving is made of.** It is roughly half anon (the imported modules' heap) and half
  file-backed pages (the mapped `.so`s). Offline, with no model, `import kokoro` measured 640 → 560 MB
  RSS.
- **Latency.** The pooled p95 is driven by one first-rep outlier in the first treat arm (427 ms). The
  second treat arm matched control (369 vs 368 ms). #1724 showed a single control arm moving 10 %
  between rounds, so this is within noise and inside the 10 % rollback bar.
- **Verify the live process:**
  `grep -cE '/(sklearn|pandas|pyarrow)/' /proc/$(systemctl --user show -p MainPID --value kokoro-tts)/maps`
  should print `0`, and `ExecStart` should name `~/.zoe/venvs/kokoro-py310/bin/python`.
- **Rollback:** remove `60-kokoro-venv.conf`, `daemon-reload`, then restart. Nothing was uninstalled.
- **Follow-ups (unmeasured):** the same survey shows transformers also loads scipy (via
  `transformers.loss.loss_for_object_detection`, ~0.2 s) plus librosa and matplotlib. scipy is not
  blocked, because `spacy.scorer` references it. Each would need its own runtime proof.

## Stopping the brain does NOT guarantee it restarts (2026-07-26)

Freeing RAM by stopping `llama-server` — the documented move for a build or training window —
has a trap that cost ~20 minutes of total voice outage on 2026-07-26.

**What happened.** Brain stopped for a Docker build. Build succeeded. Brain then refused to
start, crash-looping with:

```
ggml_backend_cuda_buffer_type_alloc_buffer: allocating 2493.32 MiB on device 0:
cudaMalloc failed: out of memory
```

...while `MemAvailable` showed **6.5 GB free**. Dropping page cache changed nothing.

**Why.** This is Tegra unified memory: the brain needs a ~2.5 GB *contiguous CUDA* buffer, and
that is a different resource from free system RAM. While the brain was down, the **Kokoro
sidecar expanded into the freed GPU memory and did not give it back** (`kokoro-tts.service`,
PyTorch/CUDA backend, ~2.45 GB RSS holding `/dev/nvmap`). System RAM was plentiful; GPU memory
was not.

**The ordering that works** — stop Kokoro too, and start the brain FIRST so it claims its
buffer before anything else can:

```bash
systemctl --user stop llama-server.service
systemctl --user stop kokoro-tts.service     # ← the step that is easy to forget
# ... do the RAM-hungry work ...
systemctl --user start llama-server.service  # ← brain first: it needs the CONTIGUOUS buffer

# WAIT — do not just probe once. The model takes ~60-120s to load, so a single `curl`
# fails immediately and the next line would start Kokoro into the memory the brain is
# still claiming — reproducing the exact OOM this ordering exists to prevent.
for i in $(seq 1 120); do
  curl -sf http://127.0.0.1:11434/health 2>/dev/null | grep -q ok && break
  sleep 2
done
curl -sf http://127.0.0.1:11434/health | grep -q ok || { echo "brain did not come up — do NOT start Kokoro"; exit 1; }

systemctl --user start kokoro-tts.service    # Kokoro fits in what remains
```

**Diagnosing it:** `sudo fuser -v /dev/nvmap` lists the GPU holders — that is the question to
ask, not `free -m`. A CUDA OOM with gigabytes of free system RAM always means a *GPU* holder,
so find it rather than dropping caches.

**Two process notes from the same incident:** run the long build in the BACKGROUND (a
foreground timeout killed it with the brain already stopped — silent Zoe, no build running),
and if a `trap` restarts the brain on exit, do not also call `start` explicitly — the race
produces a "Job failed" that looks like a hard failure while the service is actually mid-load.

## Brain build + flags — B0.4: llama.cpp b11194, FlashAttention on, q8_0 K+V (2026-09-27)

> **Build moved 2026-12-05 to b13004** (`~/llama.cpp-b13004/build-jetson`, commit `a105b19`; same flags, same cmake set; first token
> ~12% sooner, decode ~8% faster, long-input prefill ~29% faster - [A/B](llama-cpp-bump-b13004-ab.md)). b11982 stays on disk for rollback.
>
> **Build moved 2026-10-30 to b11982** (`~/llama.cpp-b11982/build-jetson`, commit `8a199ad31`; same flags, same cmake set;
> +6% prompt processing, otherwise equal - [A/B](llama-cpp-bump-b11982-ab.md), [switch runbook](llama-cpp-b11982-switch-runbook.md)).
> The recipe below is the b11194 record; for b11982 substitute the tag. b11194 stays on disk for rollback.

The tracked template `scripts/setup/systemd/llama-server.service` targeted **llama.cpp b11194** at B0.4
(`~/llama.cpp-b11194/build-jetson`, commit `9f70b2cec`; built `GGML_CUDA=ON`,
`CMAKE_CUDA_ARCHITECTURES=87`, `GGML_CUDA_FA=ON`, `GGML_CUDA_GRAPHS=ON`, `GGML_NATIVE=ON`,
Release) with `--flash-attn on --cache-type-k q8_0 --cache-type-v q8_0` beside the MTP drafter.
On the previous build (b9733, `~/llama.cpp/build-jetson-new`) FA crashed with `draft-mtp`
(fixed upstream in #25148), which forced FA off and therefore V at f16. Measured in two
replay-gated brain windows on 2026-09-27, same rock, same other flags:

| candidate | KV cache | replay | brain median | error lines |
|---|---|---|---|---|
| **A (adopted)** | K q8_0 / V q8_0 | PASS 11/11 scoreable, 0 fail | 1754 ms | 0 |
| B | K q8_0 / V f16 | PASS 11/11 scoreable, 0 fail | 1752.5 ms | 0 |

A wins on memory at equal latency. The single-stream replay results carry over to the adopted
template's `--parallel 1` and `--fit off`, which were added after both windows. The apply window's
replay gate is the measurement of the exact committed config. `tests/unit/test_llama_server_unit_flags.py` pins the
couplings that would otherwise only fail at brain startup.

**Build** (source only: the prebuilt arm64 asset targets CUDA 13.x, not JetPack's 12.6). This is the
configuration measured on the box (`CMakeCache.txt` of `~/llama.cpp-b11194/build-jetson`). Build
it in a brain-stop window, because the compile is RAM-hungry. The installer refuses to install the
unit until this binary exists.

```bash
git clone https://github.com/ggml-org/llama.cpp ~/llama.cpp-b11194
git -C ~/llama.cpp-b11194 checkout b11194
cmake -S ~/llama.cpp-b11194 -B ~/llama.cpp-b11194/build-jetson -DCMAKE_BUILD_TYPE=Release \
  -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=87 -DGGML_CUDA_FA=ON -DGGML_CUDA_GRAPHS=ON -DGGML_NATIVE=ON
cmake --build ~/llama.cpp-b11194/build-jetson --target llama-server -j 4
~/llama.cpp-b11194/build-jetson/bin/llama-server --version   # -> build 11194 (9f70b2cec)
```

**Flag renames in b11194** (an old spelling on the new binary is an unknown-flag startup failure,
and a new spelling on b9733 is the same failure in reverse):

- `--mlock` is **removed** → `--load-mode mmap+mlock`.
- `--chat-template-kwargs '{"enable_thinking":false}'` is **deprecated** → `--reasoning off`.
- `--fit` defaults to **on** in b11194 (and in b9733). The unit sets **`--fit off`** explicitly, so
  the written config is the served config.

**Single slot: `--parallel 1` (correctness over concurrency).** Upstream
[ggml-org/llama.cpp#28286](https://github.com/ggml-org/llama.cpp/issues/28286) (filed
2026-09-03; closed by the stale bot 2026-10-18 as not_planned, never fixed, reported on a Qwen hybrid on ROCm -
see [brain-slot-isolation-2026-10-29.md](../research/brain-slot-isolation-2026-10-29.md)) reports that draft-MTP with `--parallel` > 1 leaks content between concurrent
requests' prompts and completions, with no garbage-token signature to catch it by. The unit ran
`--parallel 2` from 2026-07-21 until B0.4, so the live brain has been exposed. With one slot,
concurrent requests (voice and chat) queue rather than run side by side, and the full
`--ctx-size` belongs to that slot (8192 from B6.6, the Flue client's window; see
[brain-flags-tuning-2026-09.md](brain-flags-tuning-2026-09.md)). The `--cache-ram 2048` host
prompt cache is what keeps the prefixes warm between them. It is load-bearing with one slot:
`--cache-ram 0` measured +4.1 s TTFT on every repeat chat turn. The test pins `draft-mtp` ⇒ `--parallel 1`. Raise it only once #28286
is fixed upstream and replay-gated here.

**MTP draft depth stays `--spec-draft-n-max 4 --spec-draft-p-min 0.6`.** The full 3×3 grid,
n-max {3,4,6} × p-min {0.4,0.6,0.8}, was measured on 2026-09-27 (W3 in
[brain-flags-tuning-2026-09.md](brain-flags-tuning-2026-09.md)) and produced no win.
Total decode time is flat across arms. The replay probe's brain median moves with
prefix-cache reuse, which speculation does not affect, so do not read an MTP gain off the
probe median alone.

**Apply** (operator/coordinator only, in a Kokoro-paused brain window, after the PR merges and
the live checkout is fast-forwarded):

```bash
# 0. Preconditions: the binary is the gated build, the box has >= 2 GB quiet headroom, and no
#    other voice harness is running.
~/llama.cpp-b11194/build-jetson/bin/llama-server --version   # -> build 11194 (9f70b2cec)

# 1. Keep the running unit for rollback (outside the systemd search path), then install the
#    template. The drop-ins in ~/.config/systemd/user/llama-server.service.d/ (memory.conf,
#    priority.conf) are separate files, and copying the unit file leaves them in place.
#    The rollback copy is made ONCE and never overwritten. A repeat apply (after B0.4 is already
#    installed) must not replace the known-good b9733 unit with the b11194 one.
RB=~/.cache/zoe/llama-server.service.b9733
mkdir -p ~/.cache/zoe
if [ -e "$RB" ]; then
  echo "rollback copy already exists — not overwriting"
elif grep -q 'llama.cpp/build-jetson-new/bin/llama-server' ~/.config/systemd/user/llama-server.service; then
  cp -n ~/.config/systemd/user/llama-server.service "$RB"
else
  echo "installed unit is not the b9733 build and no rollback copy exists — stop"; exit 1
fi
grep -q 'llama.cpp/build-jetson-new/bin/llama-server' "$RB" || { echo "rollback copy is not b9733 — stop"; exit 1; }
install -m 644 ~/assistant/scripts/setup/systemd/llama-server.service ~/.config/systemd/user/llama-server.service
# The template overwrites any host-specific edit in the installed unit, so read the diff: only
# the B0.4 lines (binary + LD_LIBRARY_PATH, --flash-attn, --cache-type-v, --load-mode,
# --reasoning, --parallel 1, --fit off) and comments may differ. On 2026-09-27 the installed
# ExecStart matched the pre-B0.4 template exactly, including --host 127.0.0.1. Carry any other
# difference into the new copy.
diff "$RB" ~/.config/systemd/user/llama-server.service
systemctl --user daemon-reload
systemctl --user show llama-server -p DropInPaths -p MemorySwapMax   # both drop-ins listed, MemorySwapMax=0

# 2. Kokoro-paused restart. ExecStartPost blocks until /health is ok, for up to 120 s.
systemctl --user stop kokoro-tts.service
systemctl --user restart llama-server.service
curl -sf http://127.0.0.1:11434/health | grep -q ok || { echo "brain down: roll back"; exit 1; }
ps -o args= -C llama-server | grep 11194            # the new binary, with --flash-attn on and q8_0 V
journalctl --user -u llama-server -n 300 | grep -Ei 'error|fail|abort'   # expect nothing

# 3. Replay gate while Kokoro is still paused (frees ~2 GB). The probe takes the shared
#    harness flock itself, so do not wrap it in another flock.
python3 ~/assistant/scripts/maintenance/voice_regression_probe.py --stt remote

# 4. Kokoro back, then verify it is the real CUDA sidecar and not a fallback.
systemctl --user start kokoro-tts.service
curl -s http://localhost:10201/health   # pipeline_loaded: true AND device: cuda
# and /readyz dependencies.tts must name the kokoro-sidecar provider (tts.ok alone is not enough)
```

**Rollback** is any error line, a replay FAIL, or a brain-median regression:

```bash
RB=~/.cache/zoe/llama-server.service.b9733
# Verify the saved copy is still the b9733 unit BEFORE installing it.
grep -q 'llama.cpp/build-jetson-new/bin/llama-server' "$RB" || { echo "rollback copy missing or not b9733 — stop"; exit 1; }
systemctl --user stop kokoro-tts.service
cp "$RB" ~/.config/systemd/user/llama-server.service
sed -i 's/--parallel 2 \\/--parallel 1 \\/; s/^  --cont-batching \\$/  --cont-batching \\\n  --fit off \\/' \
  ~/.config/systemd/user/llama-server.service   # keep one slot + fit off on rollback (#28286)
grep -E -- '--parallel|--fit' ~/.config/systemd/user/llama-server.service
systemctl --user daemon-reload && systemctl --user restart llama-server.service
# then poll /health, start kokoro-tts, and verify it as in step 4
```

The saved copy is the b9733 configuration: binary and `LD_LIBRARY_PATH` at
`%h/llama.cpp/build-jetson-new/bin`, `--flash-attn off`, no `--cache-type-v` (V must be f16 when
FA is off, or startup throws), `--mlock`, and the `enable_thinking` kwargs line. **It also carries
`--parallel 2`, which re-exposes #28286.** Before the `daemon-reload`, edit it to `--parallel 1` and
add `--fit off`. #28286 does not depend on the build, and b9733 accepts both flags. The template
header lists the same rollback. The `functiongemma-router` unit still runs the b9733 binary and is
not touched by B0.4.

## Failure modes that are easy to misdiagnose (2026-07-14 / -15)

All were reported as "the wake word gets the first use wrong" or "the voice is choppy / broken into
pieces". None was a model problem — Moonshine and Kokoro were fine. Symptoms in the voice path are
usually **plumbing**, so measure the audio before blaming the model. Several of these were latency
hacks from the slow-**CPU** Kokoro era that became pure downside once Kokoro moved to GPU — when
synthesis is fast, splitting/stitching for speed only adds pauses.

**1. Dead air between wake and capture (STT looks like it mis-hears).**
The daemon closed the mic on wake, played the chime with a *blocking* `subprocess.run`, then opened a
fresh mic stream — several hundred ms in which the user was already talking. Those words were deleted
before STT ever saw them, so a *correct* transcript of a *mutilated* recording looked like a bad model:

    "Hey Zoe, what's my name?"           -> "My name."
    "Hey Zoe, what's on my calendar?"    -> "That's not my calendar this week."

It only bit when the wake word and command were spoken **in one breath**; pausing after "Hey Zoe" let
the hole land in silence, which is why it seemed intermittent. Tell: the capture starts *hot* (no
lead-in silence) and the raw Moonshine lines begin at `"Zoe."` with `"Hey"` chopped off. Fix: record
from the still-open wake stream (`record_command(pa, stream=...)`), chime fire-and-forget, pre-roll
widened to ~1.6 s. Pinned by `tests/unit/test_voice_wake_no_dead_air.py`.

**1b. The residual of that fix: wake-word bleed on the wake path only.**
Widening pre-roll to ~1.6 s (`PREROLL_CHUNKS=20` x 1280 @ 16k) deliberately reaches back to *before*
"Hey" — at 12 chunks it opened mid-phrase and ate the command onset. The cost is that the wake phrase
itself is now inside essentially every wake-triggered capture, where it corrupts the head of the
command. **Follow-up turns take a different path** (`FOLLOWUP_LOOKBACK_CHUNKS=4`, no wake word spoken),
which makes them a free control group — the asymmetry between the two is the measurement:

| metric (Pi `voice.log`, n=393 wake / 607 follow-up) | wake path | follow-up |
|---|---|---|
| wake token leaks into the transcript | 26.7% | 4.4% |
| user repeats within 60s (near-duplicate utterance) | 27.2% | 16.6% |

Verified by transcribing the bursts of a suspect capture separately: burst 1 is literally `"Hey Zoe"`,
and removing it turns `"Let's see what they're like"` back into `"What's the weather like?"`. Matched
pairs recur throughout the log — the same phrase misheard on wake, then correct on the repeat seconds
later (`"Two on the one."` -> `"Turn on the light"`, `"Most of the time"` -> `"What's the time?"`).

Two failure shapes, and only one is fixable in software today:

- **Text bleed-through** — the wake word survives into the transcript because Moonshine split it
  across lines (`["Hey", "Zoe. Show me my contacts."]`) or a pre-roll filler line preceded it
  (`["Yeah.", "Hey Zoe.", ...]`), so the leading-wake-line drop never fired. `_strip_wake_word` now
  tolerates both (`stt_wake_strip.py`).
- **Acoustic corruption** — the wake word perturbs the command head with no wake token left in the
  text (`"What's the weather like?"` -> `"Let's see what they're like"`). This is the *majority* of
  the damage and no transcript-side rule can reach it.

**Do not "fix" this by trimming the pre-roll audio.** Measured over 54 wake-path corpus clips, cutting
the wake burst changed 19 transcripts: ~6 repaired, ~4 broken (`"Turn on the light"` -> `"10 on the
light"`), rest a wash — the same result `_prepare_audio_for_moonshine` records for every other
per-sample edit. Narrowing `PREROLL_CHUNKS` re-opens the onset clipping in **1** above. A real fix
needs the daemon to send the *wake-fire offset* as metadata so the server can drop transcript lines
that end before it — selection, never resampling.

**2. TTS slower than real time (reply plays back chopped).**
`turn_stream` synthesizes the reply sentence-by-sentence and feeds a single persistent `aplay` pipe.
That only works if synthesis outruns playback. On a **CPU** backend Kokoro ran at **RTF
~1.0–1.8x** — slower than real time — so the pipe *had* to run dry at every chunk boundary (ALSA
underrun -> gap). Short chunks made it worse: per-call overhead pushed a 10-char stub to RTF 1.8x,
so the very chunking that bought fast first-audio was what starved the pipe. Fix: the Kokoro
PyTorch sidecar on CUDA, RTF **0.08x** (it falls back to CPU only if CUDA cannot load, and reports
`degraded=true` on `/health` when it does). **Diagnostic: if replies ever sound chopped again,
check `curl localhost:10201/health` for `device` and `degraded` first** — a busy box can OOM the
CUDA init and silently drop back to CPU.

**3. Per-sentence chunking split short replies mid-sentence (#1330 / #1331).** Two compounding
issues once the pipe no longer starved: (a) Kokoro pads every utterance with ~0.4–0.5 s of silence
front and back, and the panel concatenated the chunks keeping all of it → ~0.9 s dead air at each
sentence join → trim it in the daemon (`_trim_chunk_silence`, keep ~130 ms tail); (b) the server's
`_extract_first_unit` broke the first chunk at the first comma/colon — even *inside* a number
("The time is 8:" ⏸ "05…") — and each fragment is a standalone utterance with sentence-final prosody,
so a short reply sounded broken. Fix: only sentence-boundary chunks for short replies; clause-break
only long openings; every boundary needs a following space. Pinned by `test_voice_first_audio.py` /
`test_voice_invariants.py`.

**4. Voice stitch made ONLY time/weather choppy — a live-`.env` landmine (2026-07-15).**
Tell: *chat replies (e.g. "meaning of life") are smooth but time/weather are choppy.* They take
different paths — chat streams through the brain + `_extract_first_unit`; the **fast-path** domains
(time/weather/date/list/calendar via `fast_tiers.resolve`) are synthesized in
`turn_stream._wrapped()`'s `elif reply_text:` branch, which first tries `voice_stitch.stitch_reply`.
Stitch assembles time/weather from **cached word-level segments glued with a 70 ms micro-pause**
(`_GAP_MS`); with each segment's own baked-in silence it measured **600–840 ms gaps between words**
("it's" ⏸ "twenty-two" ⏸ "degrees"…). It was a CPU-era latency hack — obsolete on GPU (a fresh
full-sentence synth is ~0.3 s with **zero** internal gaps). **The code default is OFF; the choppiness
came from `ZOE_VOICE_STITCH_ENABLED=1` set in the live `services/zoe-data/.env`.** Fix: set it to `0`
+ restart zoe-data. No repo change is needed — verified nothing git-tracked sets `=1` (the code
default in `voice_stitch.py` is OFF and no `.env.example` / installer / provisioning file references
it), so the `=1` was a purely local live-`.env` override with **no template source to correct**. If a
host-level provisioning script outside this repo ever sets it, fix it there too. **Diagnostic: if
time/weather (but not chat) go choppy, `grep ZOE_VOICE_STITCH services/zoe-data/.env` FIRST.**

Meta-lesson: the fast-path and the brain path have **separate chunkers** (`_split_sentences` +
`stitch_reply` vs `_extract_first_unit`), so a voice-naturalness fix must cover BOTH — fixing one
leaves the other symptom live (exactly how #1331 fixed chat while time/weather stayed choppy).

## Voice selection — "Zoe's voice" (user-facing)

Zoe's speaking voice is a **household setting**, picked from the touch panel's "Zoe's voice"
settings card (or by voice: "change your voice to ember").

- **Preference:** `app_settings.tts_voice` (migration `0018`), managed by
  `services/zoe-data/voice_settings.py`. Per-synth resolution: explicit override → persisted pref
  (5 s in-process TTL cache) → `ZOE_KOKORO_VOICE`/`af_sky`. Fail-open — a broken DB never breaks speech.
- **Catalogue:** the loaded voices bin (`ZOE_KOKORO_VOICES`, an NPZ) is the single source of truth;
  `GET /api/voice/voices` lists it, the UI never hardcodes names.
- **Preview:** `POST /api/voice/preview` synthesizes a **server-fixed** sample sentence
  (`voice_settings.PREVIEW_TEXT`) in any catalogue voice; the panel plays the returned WAV.
- **Cache correctness:** the sidecar phrase cache (memory + `~/.zoe/kokoro_cache/`) keys on
  `<voice>|<text>` — a voice switch never replays stale audio in the old voice.

**Operator step — enabling the custom `zoe_*` blended voices** (they appear in the picker only once
the augmented bin is installed):

```bash
cd labs/kokoro-voice-blend
python3 blend_zoe_voices.py --emit-bin          # writes the augmented voices bin
# point ZOE_KOKORO_VOICES (zoe-data env AND kokoro-tts.service env) at the new bin, then:
systemctl --user restart kokoro-tts.service     # sidecar loads the new tensors
systemctl --user restart zoe-data.service       # picks up the env change
```
The catalogue endpoint re-reads the bin by mtime, so zoe-data shows the new names without a code change.


## Endpointing fast-tail rollout (staged 2026-07-28)

`ZOE_VAD_TAIL_MS=640` is live on zoe-pi (`/home/pi/.zoe-voice/.env.voice`): the daemon
closes a turn after 640 ms of consecutive DEEP silence (Silero prob < `ZOE_VAD_TAIL_DEEP_PROB`,
default 0.10) instead of the full 800 ms — ambiguous pauses still wait the full tail, and a
Silero inference failure counts toward the long tail but never the deep counter (a broken VAD
degrades to the old timeout, never a hang and never an early cut). Deployed two-step from a
clean main worktree (code flag-off first — proven byte-identical no-op — then the flag). No
backup copy is kept beside the installed daemon — git is the history and rollback is the flag,
so a stale `.bak-*` would just be a second source of truth for a panel diagnostic to trip over.
Rollback: set `ZOE_VAD_TAIL_MS=0` and
`systemctl --user restart zoe-voice` — behaviour is byte-identical to pre-flag. Corpus evidence
(#1573): −160 ms median tail on ~80 % of turns, +2.7 pt false-cut upper bound; the probe
(`scripts/perf/measure_endpointing.py`) can exercise old and new behaviour for before/after.

## Panel speaker-ID shadow score — off the first-audio path (2026-09-28)

The Pi daemon (`scripts/setup/zoe_voice_daemon.py`) used to score each turn's
speaker (resemblyzer) **before** it started the upload to `/api/voice/turn_stream`.
In W5 shadow mode (`SPEAKER_ID_SHADOW`, default on) the claim is only logged and
never attached, so that wait bought nothing. It cost a median **0.54 s** (0.37 s on
brain turns) and up to **1.12 s** on long clips, measured from the `Recorded …` →
`Speaker ID (shadow)` log gap. That is fix #1 in the
[panel TTFA breakdown](panel-ttfa-breakdown-2026-09-28.md).

- **Now:** `_speaker_claim_to_attach` hands the score to a background thread
  (`_start_shadow_scoring`) and the POST starts at once. The thread still calls
  `_speaker_claim_for_turn` once per turn, so the JSONL row and the
  `Speaker ID (shadow): <user> (<score>) — logged, not acted on` journal line are
  unchanged. The line now usually lands *after* the POST starts, not before it.
- **One inference at a time.** Each scorer joins the previous one before it
  touches the encoder. Only one resemblyzer inference runs at once, there is one
  model copy, and rows land in turn order.
- **Still one row per turn at the edges.** Orderly shutdown (SIGTERM/SIGINT, or
  the main loop exiting) waits up to 3 s for pending scorers
  (`_drain_shadow_scoring`), so a restart right after a turn keeps its row. If a
  scorer thread cannot start, that turn is scored inline (WARNING in the journal),
  and later turns score in the background as normal. The inline score waits up to
  10 s for the previous scorer. If that one is still running, the turn is skipped
  with `speaker shadow: skipped (predecessor still running)` instead of running two
  inferences at once and writing rows out of order.
- **Active mode is unchanged.** With shadow off, the claim rides in the payload
  (`voice_user_id` / `voice_score`), so it is still scored inline before the POST.
  No follow-up path exists to deliver a late claim. Build one before flipping
  shadow off if the 0.5 s matters then.
- **TTFA clock note.** The daemon's `turn_stream TTFA=` starts at the POST, so it
  **never included** the speaker-ID time, and this fix does not move that number.
  The saving shows up as a shorter `Recorded …` → POST gap, and in end-of-speech →
  first-sound time. The daemon does not log the POST start, so measure the gap with
  the cross-host join in the breakdown: Pi `Recorded …` against the server's
  `STT_CAPTURE` for the same turn. It should drop by roughly the old speaker-ID time.
- Pinned by `tests/unit/test_voice_daemon_speaker_shadow.py`: the upload must start
  before the score completes, on both the stream and the blocking turn paths. Scoring
  synchronously again turns those tests red.

### The `speaker` block — the gate's verdict reaches memory provenance (2026-10-06)

With the gate ACTIVE (`SPEAKER_ID_ENABLED=true`, `SPEAKER_ID_SHADOW=false`) the daemon adds
`speaker: {"verified": null|false, "member": <id>|null, "score": <float>|null}` to the turn payload of
`/api/voice/turn` and `/api/voice/turn_stream`, beside the unchanged `voice_user_id` / `voice_score`:

| gate said | `speaker` | server `speaker_verified` |
|---|---|---|
| scored a candidate (score = the raw cosine) | `{"verified": null, "member": "<id>", "score": 0.8123}` | `True` if score >= `ZOE_SPEAKER_ID_THRESHOLD` and the member's profile consent stands, else `False` |
| scored, nobody matched (`SCORED_NO_MATCH`) | `{"verified": false, "member": null, "score": null}` | `False` |
| gate off / W5 shadow / identify error / encoder missing | key absent | `None` (no verdict: today's behaviour) |

The daemon never sends `verified: true` (the server decides; a `true` on the wire is ignored). `speaker_verified`
then reaches every memory write the turn causes: `False` makes a self-fact `user_unverified`, never the owner's own
statement ([memory-authority.md](memory-authority.md), "The speaker verdict"). Pinned by
`tests/unit/test_voice_daemon_speaker_verdict.py` (the real request builders, the gate stubbed). **Deploy**: the
daemon change is a replay-gated Pi step (`scripts/setup/zoe_voice_daemon.py`); an old daemon keeps working (no
`speaker` key = no verdict) and an old server ignores the new key. The field is inert until the gate leaves
shadow mode.

## Panel barge-in — anchored to playback start (2026-09-28)

The Pi daemon's barge-in decides "the user is talking over Zoe, stop playback". Two
paths feed it: `_BargeMonitor`, a mic stream of its own opened for each voice turn (the wake
stream is closed then), and `_barge_in_vad_thread`, which reads the wake stream's
`_BARGE_QUEUE` and only hears anything while that stream is open, which means announcements.
Both now ask one `_BargeDetector`. The monitor opens at turn **start**, so it hears the whole
STT/brain wait. Nothing it hears before playback begins may count:

1. **Stale audio is dropped.** When a new player registers (`_register_tts_process`
   stamps `_tts_started_at`), the window is cleared, whole chunks already buffered on the
   monitor's stream are read and discarded (`barge monitor: dropped N stale chunks (~ms)`),
   and queue items stamped before that instant are dropped (`barge queue: dropped …`).
   Any chunk whose capture began before `started_at + grace` is ignored.
2. **Grace.** `BARGE_GRACE_MS` (default 800) after the first write is ignored. aplay and the
   Pulse sink add ~70–90 ms before the first sound, so this covers ~0.7 s of Zoe's audible
   onset while the Jabra's echo canceller settles.
3. **Sustained speech.** `BARGE_MIN_CHUNKS` of the last `BARGE_WINDOW_CHUNKS` (default 3 of 6,
   ~240 ms of speech in ~480 ms) at `BARGE_IN_THRESHOLD`, or the fast path:
   `BARGE_FAST_CHUNKS` (default 2) consecutive chunks at `BARGE_FAST_PROB` (default 0.95, never
   below the threshold; `BARGE_FAST_CHUNKS=0` disables it). It fires at most once per playback.

A real interruption still stops playback quickly. Speech that starts 1 s into the reply fires
within ~160 ms of its start on the fast path, and within ~240 ms on the window. The tests put
this at t+1120 ms and t+1200 ms.

Every fire logs its timing and the window, so the next false fire can be diagnosed from the
log alone:

```
Barge-in detected during playback (monitor, prob=0.99, th=0.75, t+1120ms, window=2/6[0.01 0.01 0.01 0.01 0.99 0.99]+fast)
```

`th=` is the effective `BARGE_IN_THRESHOLD`. `t+` is measured from the first write to the player.
`window=` gives hits/size, the probabilities, and which rule fired. Tune with the env knobs in `/home/pi/.zoe-voice/.env.voice`.
`BARGE_IN_THRESHOLD=0.75` is live there. Every knob is validated at import. A probability must be finite and within [0, 1], and the threshold must be above 0. Counts must be ≥ 1, except the grace and the fast path, where 0 means off. Anything else logs a WARNING naming the value and keeps the default, so a typo can never silently disable a guard. The VAD thresholds for normal listening
(`VAD_ENDPOINT_THRESHOLD`, `FOLLOW_UP_VAD_THRESHOLD`) are separate and unchanged.

- **Reading the old log line.** `turn_stream TTFA=` is logged after playback drains, so its
  timestamp is not the first-audio time. The first write is at `t0 + TTFA`, and `t0` is the POST.
  On 2026-09-28 `t0` was just after the `Speaker ID (shadow)` line. A barge line a few ms
  before the TTFA line means the kill ended the drain. It does not mean the barge came before audio.
- Pinned by `tests/unit/test_voice_daemon_barge_in.py`, which drives the real
  `_BargeMonitor._run` against a scripted mic and a fake clock. Removing the drain, the grace or
  the sustained-speech rule each turns a test red.
- The replay gate cannot see this: it starts from saved recordings and stops before TTS.

### Phase 1 — duck → decide → resume (flag-dark, 2026-10-04)

Design record: [`docs/research/barge-in-duck-decide-resume-2026-10-04.md`](../research/barge-in-duck-decide-resume-2026-10-04.md)
§4.1 (owner decision Q14: "Go, phase 1"). Pi daemon only; the Jetson is untouched (RAM delta 0).
With `BARGE_DUCK_ENABLED` off (the default) nothing above changes, byte for byte — the "stops
within 300 ms" tests run with the flag off and are the lock. With it on, the detector's fire
becomes stage 1 of three:

1. **Duck.** `pactl set-sink-input-volume <idx> -15dB` on the player's own PulseAudio
   **sink-input** (found by the aplay pid in `pactl list sink-inputs`; the baseline volume is read
   from the same listing and restored as an absolute value). Applied at the mixer, so the
   up-to-a-sentence already queued in the stream is ducked too. Never the sink: the AirPlay-2 "Zoe
   Panel" output shares it. `BARGE_DUCK_DB` (−15), `BARGE_DUCK_RAMP_MS` (0 = one step; >0 = up to
   3 relative steps on a helper thread). No `pactl`, or no sink-input for the player yet, means the
   fire falls back to today's hard stop (`Barge-in duck unavailable … — hard stop`).
2. **Decide** (`_BargeDecider`, on the same feeder thread as the detector — the stream loop only
   sees a barge at NDJSON line boundaries). Speech accumulated since onset (the detector's window
   hits count) ≥ `BARGE_COMMIT_SPEECH_MS` (900) → **commit**: restore the volume, terminate the
   player, set the barge flag, `close()` the turn's HTTP response so the server-side cancel (and
   A1's abort) lands at the commit instant, and record the played prefix — the sentence writes
   are kept in `_PlayoutLedger` (write time + duration, sentence k starts at
   `max(write_k, end_{k-1})`), heard when `end_k + BARGE_PLAYOUT_LATENCY_MS` (100) ≤ commit →
   `_last_barge_commit = {heard_chunks, heard_ms}` for phase 3. `BARGE_RESUME_SILENCE_MS` (400) of
   quiet first → **resume**: restore, playback carries on, the detector re-arms for the same
   playback. Nothing resolved `BARGE_DECIDE_MAX_MS` (2000) after onset → **ceiling** (a resume).
   The reply finishing inside the window → **ended** (no kill; someone still talking becomes the
   next turn). The −1.0 VAD-failure sentinel counts toward neither speech nor quiet, so a broken
   VAD can only resume or hit the ceiling.
3. **Seed the next turn** (`BARGE_SEED_NEXT_TURN`, default true, only read with the duck on). A
   commit keeps recording on the monitor's stream to the normal endpoint (`_Endpointer(spoke=True)`,
   `RECORD_SECONDS_MAX` cap): the `FOLLOWUP_LOOKBACK_CHUNKS` ring before onset, the decide window
   (frames capped at lookback + ceiling/chunk + 1, ~75 KB), then the rest of the utterance. The
   WAV is handed to `voice_command` (`_monitor.take_seed()` → `_follow_up_source`), which runs the
   next turn on it **without** the follow-up beep or a fresh listen — the dormant LiveKit lane's
   `barge_frames` shape. Off: the commit still happens; the follow-up beeps and listens as today.

One line per event, countable from the log alone:

```
Barge-in detected during playback (monitor, prob=0.99, th=0.75, t+1120ms, window=…+fast) — ducked -15dB, deciding
BARGE_DECIDE outcome=commit ms=960 speech_ms=960 duck_db=-15.0 heard_chunks=1 heard_ms=1000 (monitor)
```

`ms=` is measured from speech onset; `heard_*` is −1 unless the outcome is `commit`; the source is
`monitor` (a reply) or `queue` (an announcement — same duck and decide, no seed, since the wake
stream owns the mic there). **Trap:** PulseAudio's `module-stream-restore` persists a stream's
volume per application. A player that exits while ducked (the reply ends mid-window) or a restore
whose `pactl` fails leaves every later `aplay` stream at −15 dB — the daemon records `_duck_leak`
and heals the next player's sink-input from the feeder thread, once per player, until a `pactl`
succeeds (`healed leaked stream volume`). The honest trade (research §5): a true interruption is
*acknowledged* as fast as today (the duck) but *stopped* ~0.7–0.9 s later; false barges (noise,
"mm-hmm") no longer kill the reply.

- Pinned by the phase-1 lanes in `tests/unit/test_voice_daemon_barge_in.py` (flag-off lock,
  commit ≤ 1.1 s from onset, resume + re-arm, ceiling, sentinel never commits, sink-input not sink,
  no-sink-input fallback, seed shape + bound + off, the stream-restore heal). Negative controls
  measured 2026-10-04: removing the flag read, counting the sentinel as speech, ducking the sink,
  dropping the re-arm, skipping `r.close()`, or lifting the seed cap each turns exactly one red.
- **The replay gate cannot see any of this**: it starts from saved recordings and stops before
  TTS, so it measures only that the Silero loader and the STT/brain path are unchanged (phase 1
  touches neither). Its PASS is a necessary no-regression check, not evidence the duck works.
- **Pi lab (operator, panel on; research §6.3).** Deploy the daemon from a worktree
  (`python3 scripts/setup/panel_care.py deploy` — ships the daemon set, leaves the unit alone, verifies, reverts itself on a failed check;
  runbook `docs/knowledge/panel-care.md`), add `BARGE_DUCK_ENABLED=1` to `/home/pi/.zoe-voice/.env.voice`,
  `systemctl --user restart zoe-voice`, then: (1) confirm the duck is audible —
  `pactl list sink-inputs` while a reply plays must show the aplay stream and its volume drop
  on a barge, the sink volume unchanged; (2) play one ~20 s reply and inject three sets through the
  room — 10 backchannels ("mm-hmm", "yeah"), 10 real interruptions ("stop", a full sentence), and
  clips from the corpus quarantine folders `quarantine-nonspeech-20260804` and
  `quarantine-tv-falsewakes-20260719` (aggregates only, no clip names in results); (3) read the
  `BARGE_DECIDE` lines (`journalctl --user -u zoe-voice | grep BARGE_DECIDE`). First bar: false
  commits on backchannels/noise ≤ 10 %, resume on noise ≥ 90 %, real-interruption commit ≤ 1.1 s
  from onset, no self-interruption regression (the grace is unchanged), no −15 dB reply after a
  reply that ended mid-window. Phase 2 (STT-assisted decide for short bursts) exists to fix whatever
  false-commit rate this shows; phase 3 (heard prefix on the wire + sidecar trim) pairs with A1.
  Rollback: remove the flag, restart.

### Brain side of a barge-in — abort the Flue turn (flag-dark, 2026-10-03)

Stopping playback does not stop the brain. With `ZOE_FLUE_ABORT_ON_CANCEL` off (the default), a
barge-in, disconnect or B1.1 speculative cancel only closes the stream. The Flue run then
finishes on llama-server's single slot, the next turn queues behind the unheard reply, and the
reply is stored as said. The live store had 0 aborts in 4,620 submissions. With the flag ON:

- **Both layers abort.** The sidecar aborts the run when its stream is cancelled, and zoe-data
  sends a guarded `POST /agents/zoe/:id/abort` that names the submission. Flue aborts every
  unsettled submission of a session, so the sidecar refuses an abort whose submission is no
  longer the latest admission (`skipped:superseded`) and holds new admissions while an abort is
  recorded (`labs/flue-zoe-brain-2x/src/turn-guard.ts`).
- **The slot frees.** Flue's abort closes its model request, and llama-server b11194 releases
  the slot. Measured live: free 0.2 s after a disconnect at chunk 5, with 11 of 400 tokens made.
- **The next turn's context.** Flue drops the aborted partial. The model sees the interrupted
  user message and then `<signal type="submission_aborted">Submission was aborted.</signal>` as
  a user turn (the Gemma template accepts consecutive user turns). The model therefore does not
  know what the user heard. Fixing that is A3, and it can use `emitted_chars` from the
  `FLUE_ABORT` log line.
- **Deadlines (A5, sidecar, opted-in turns only).** `ZOE_FLUE_FIRST_CHUNK_MS` (30000) is the
  allowed silence after a model call starts, and `ZOE_FLUE_STALL_MS` (10000) is the allowed gap
  between outputs. Either one ends the stream with `{"error"}` (the existing fallback) and
  aborts the run. Basis: first text on single-round turns is p99 5.5 s, p99.9 6.3 s, max 6.9 s
  (n=1,406). The largest prompt (4,760 tokens at ~2.1 ms/token) takes ~10 s, and a call can
  queue behind another session (max submission 21.6 s). Decoding runs at 20–27 tok/s.
- **A2 (not flagged).** `Zoe.durability = {maxAttempts: 2, timeoutMs: 120_000}`.
- **Landing.** Use the replay gate plus an A/B: barge-in replay, and the next turn's
  `brain_ttft_ms` / `FLUE_PROMPT_CACHE` with the flag off and on. On the sidecar,
  `ZOE_FLUE_ABORT_GUARD=0` ignores the opt-in header.

## Panel Silero feed — one contiguous stream per consumer (deep dive 2 V-3/V-5, 2026-10-19)

**What was wrong.** The daemon's `_vad_prob` fed each 1,280-sample mic chunk to Silero as two
512-sample windows and dropped the last 256 samples — 16 ms of every 80 ms never reached the model,
while its 64-sample context (silero-vad 6.x JIT `forward`) jumped over the gap. One global model was
shared by the endpointer, the barge monitor, the barge queue thread, the follow-up listener and
ambient capture, and `reset_states()` was never called, so each recording started on whatever state
the previous turn or the barge monitor left behind (open-problems 2026-10-05, SP gap 2).

**The fix.** `_VadStream` carries the remainder into the next chunk and owns a `copy.deepcopy` of the
model (~8 ms per copy on the Jetson). `_new_vad_stream()` hands each consumer its own, born reset;
the reset boundaries are a new recording (after a wake), a new follow-up window (after a turn), a
new playback (barge listeners, after a dropped backlog) and an ambient pause. A recording that
continues audio a listener already scored takes that listener's stream (follow-up trigger, barge
seed). Inference also runs under `torch.no_grad()` now (the old calls built autograd state).

**Measured, before vs after** (`scripts/perf/measure_vad_feed.py`, 279 usable clips of the newest
300 in `~/.zoe-voice-samples`, the main daemon `94c26ffd` = the live panel file vs this change; real
Silero 6.2.1 JIT; `flock /tmp/zoe-voice-harness.lock`):

| | old feed | new feed |
|---|---|---|
| matches upstream `get_speech_timestamps` windows | no | **exactly** (max abs diff 0.0) |
| clips with speech at 0.35 | 274 | 273 |
| onset (median) | 240 ms | 240 ms (same on 225 clips; 20 earlier, 27 later, ±80 ms mostly) |
| endpoint close, same clip, live 640 ms tail | — | earlier on 130, later on 19, same on 130; mean −74 ms per turn, p10 −160 ms |
| closes before the reference's last speech (cut risk) | 54 | 54 (5 swapped each way) |

`measure_endpointing.py` (200 clips, live 640 ms tail, each arm trimmed by its own detector):
tail median / p90 640 / 720 ms both; natural cuts 42 → 36; synthetic-pause false cuts 200 ms 6% → 5%,
400 ms 12% → 14%, 600 ms 19% → 20%, 800 ms 99% → 97%. Net: the endpoint closes about one chunk
sooner on half the turns with no measured rise in cuts. The server replay gate does not run the
daemon, so these probes are the evidence; the ear check is part of the owner's panel deploy.

**Panel config as code (same change).** `scripts/setup/zoe-voice.env.example` now lists every key
the panel reads with the live tuned values (it held 14 of the panel's 46 keys; 36 lived only on the
Pi); `scripts/maintenance/panel_env_drift.py` reports drift (names only, secrets masked at parse).
`/health` reports `build` (written by `panel_care.py deploy`), `code_sha256` and `wake_model_sha256`;
`zoe_ground_truth.sh` compares the code sha with the checkout (PANEL VOICE DAEMON). The custom wake
model is pinned in `models.lock` and backed up to `~/.zoe/backups/panel/` (off-box: artefacts tier).

## Panel per-turn dead time — adaptive endpoint tail, cooldown, cap (2026-09-28)

These are the daemon knobs between the user's last word and the next thing the panel does.
They were measured on the 14 panel clips captured 2026-09-28 (18:24–18:27 and 20:43–20:45).
The script replayed each clip's per-chunk Silero probabilities through the **real**
`_Endpointer` with the live Pi config (`VAD_ENDPOINT_ENABLED=1`, `ZOE_VAD_TAIL_MS=640`).
Clean-tail cut risk was checked the same way on the newest 400 corpus clips, 246 of which
had speech after the wake pre-roll. The probabilities came from the v6.0 ONNX Silero on the
Jetson, not the Pi's torch-hub copy, so read chunk counts as ±1.

- **The endpoint is already ~0.7–0.9 s, not 1.5 s.** The old `silence_timeout=1.50s` field of the
  `Recorded …` line was the amplitude timeout used before any speech (since 2026-11-06 the line logs
  `close=<rule>=<ms>`, the rule that really closed it). After speech, the live
  close is 640 ms of deep quiet (or 800 ms of any quiet). Silero decays through the ambiguous
  band for 1–2 chunks before the deep count starts, so the measured gap from speech end to
  close is **720–880 ms**.
- **`ZOE_VAD_CLEAN_TAIL_MS`** (default 0 = off, behaviour unchanged). This is a clean stop: at most
  `ZOE_VAD_CLEAN_FALL_CHUNKS` (2) ambiguous decay chunks, then nothing but deep quiet, after
  at least `ZOE_VAD_CLEAN_MIN_SPEECH_MS` (480) of speech. When that holds, the recording
  closes once the whole quiet run reaches this value. The floor is 500 ms, which rounds up
  to 560 ms. At 560:
  - **Today:** 10 of 11 endpointed turns would have closed earlier, by a median of 160 ms
    (max 240), and none were cut. The other 3 clips were two 8 s cap hits and one with no
    speech.
  - **Corpus:** 124 of 246 turns closed earlier by a median of 160 ms, and **5 were cut
    mid-sentence (2.0 %)**. Those were real 0.5–0.7 s pauses after long speech, which Silero
    cannot tell apart from the end of a turn.
  It stays off until the operator accepts that trade (see the PR). Stage it with
  `ZOE_VAD_CLEAN_TAIL_MS=560` in `.env.voice`. Roll back by setting it to 0.
- **`ZOE_VAD_HESITATION_TAIL_MS`** (default 0 = off). When a quiet run goes deep and then comes
  back up into the ambiguous band (a breath or an "um"), the any-quiet limit becomes this
  value, capped at 1.5 s. It only ever makes turns slower: on the corpus it made 20 of 246
  close later. The captured clips cannot show whether it saves a cut, because they were
  recorded behind the live endpoint. Treat it as an ear-tuning knob for someone who hesitates.
- **`Recorded …` now logs `tail=clean|deep|quiet|hesitation|no_speech`.** It names the rule
  that closed the recording, so a staged flag can be read from the log.
- **`POST_PLAY_COOLDOWN_S` default is now 0.4 s (was 1.5).** It only gates the **wake word**
  after a voice cycle or an announcement. It is not on the follow-up path, and it is not
  barge-in. The 1.5 s dates from the Whisper era, when the echo of a reply re-woke the panel
  and was transcribed as "yes" in a loop. What prevents that now:
  - `voice_command()` ends with `oww.reset()`.
  - A reply is followed by `POST_PLAY_TAIL_S`.
  - The main loop sleeps 0.5 s before it reopens the wake stream.
  So wake is scored no sooner than ~0.75 s plus the cooldown after Zoe's last sample.
  **The Pi's `.env.voice` pins `POST_PLAY_COOLDOWN_S=1.5`, so the line must be removed or
  changed at deploy.**
- **`RECORD_SECONDS_MAX` default is now 12 s (was 8).** On 2026-09-28, 2 of 10 turns hit the 8 s
  cap mid-sentence. STT costs ~0.25 s per second of clip, so only long turns pay for the extra
  time. **`.env.voice` pins `RECORD_SECONDS_MAX=8`, so change it at deploy.**
- Pinned by `tests/unit/test_voice_daemon_dead_time.py`, with negative controls for the floor,
  the hesitation check, the speech minimum and the 1.5 s cap. The replay gate cannot see any
  of this, because it starts from saved recordings. `scripts/perf/measure_endpointing.py` is the
  endpointing instrument.

## Panel first-sound instrument — `PCM_WRITE` / `FIRST_SOUND` (S0, log-only, 2026-11-14)

The daemon logs two lines per streamed turn, **both after the stream ends** (`turn_stream TTFA=` first, then
`PCM_WRITE`, then `FIRST_SOUND`). Nothing is logged inside the playback loop: a slow log handler or a full disk
must never stall audio. The per-chunk data lives in plain ints on `_FirstSound` (counts, first and last landing,
longest gap, underrun max and sum), and a test with a 200 ms-per-line handler pins that the chunk writes are not
delayed. They change nothing the panel does: no flag, no new sound. They carry **counts, ms and fixed enums
only**: never a transcript, a name or any reply text. All ms are relative to `t_close`. That is the monotonic
stamp taken where the capture loop ends: the chunk where `_Endpointer.push` returned True, or the cap. The stamp
is taken in `record_command`, `_follow_up_listen` and the barge seed, and it reaches the next streamed turn
through `_turn_close` (the same hand-off as `_pending_stt_stream`). `-1` means unknown. One monotonic clock read
per chunk (a vDSO call, tens of ns) is the whole per-chunk cost, against chunks tens of ms long.

- `PCM_WRITE n=<writes> first_ms=<n> last_ms=<n> dur_ms=<total pcm ms after trim> gap_max_ms=<n> starved=<n> underrun_max_ms=<n>
  underrun_sum_ms=<n> first_end_ms=<n>`. One line per turn; `n=0` and `-1` stamps when nothing was streamed. **Two
  stamps per write**: `t_start` just before `write()` and `t_end` after `write()` + `flush()` return. A sentence
  chunk bigger than the pipe buffer (64 KiB is about 1.3 s at 24 kHz mono 16-bit) makes `write()` BLOCK while the
  player is already playing the start of it, so:
  - `first_ms` is the `t_start` of the first write: when the first audio bytes were OFFERED to the player (the
    pipe takes the first bytes at once). It is a **lower bound** on first sound. The first chunk spawns the player
    just before it, so `first_ms` is after the spawn returned but before the player has opened its device; the
    player's start-up (about 70-90 ms, not measured on the Pi) is in neither stamp.
  - `first_end_ms` is the `t_end` of the first write: when the pipe accepted the whole first chunk. For a big
    chunk, first sound lies at or after `first_ms` and the chunk's start is already playing before `first_end_ms`;
    for a small chunk the write returns at once and `first_end_ms` is no upper bound. It is there so the gap is
    visible, not as a second estimate.
  - `last_ms` and `gap_max_ms` use `t_start` of the last write and the longest gap between consecutive `t_start`s.
  - Playback is modelled `chunk_start = max(t_start, prev_end)`, `prev_end = chunk_start + dur`. A write is
    `starved` when its `t_start` is after `prev_end`; `underrun_*` are those gaps (sum and max). Back-to-back chunks
    that block in `write()` are not starved, and a blocked write is never added on top of audio already playing.
    The kept 130 ms tail is inside `dur_ms`.
- `FIRST_SOUND close=<rule>=<ms>ms post_ms=<close->POST> reflex=none skip=- reflex_at_ms=-1 reflex_dur_ms=-1
  reflex_cut=0 reflex_wait_ms=0 server_first_ms=<n> server_kind=<content|filler|tool_ack|greeting|canned|unknown|none>
  gap_ms=-1 still_talking=<0|1> talk_chunks=<n> chunks=<n> underrun_max_ms=<n> underrun_sum_ms=<n>
  obs_ms=<n> win=<wake|followup|conversation|barge> quiet_ms=<n> fall=<clean|hesitating|none> muted_ms=<n> first_end_ms=<n>`.
  Every `_do_single_turn_stream` call logs exactly one, after
  `turn_stream TTFA=` and `PCM_WRITE`, also when nothing played (`server_first_ms=-1 server_kind=none`).
  - `close` is `deep|quiet|clean|hesitation|no_speech` with the rule limit (as on the `Recorded` line), `cap=0ms`,
    `other=0ms`, or `none=0ms` when no close is known. `post_ms` is negative on a speculative turn, because the POST
    goes out before the close.
  - The `reflex*` and `gap_ms` fields are constants (`reflex=none ... -1`) unless a take was really written, which today
    never happens: `REFLEX_MODE=on` is BLOCKED in code (it runs as shadow; see voice-reflex.md). Were it allowed:
    `reflex=heard`, `reflex_at_ms` (close to first sample offered), `reflex_dur_ms`, `reflex_cut` (1 =
    the reply's first audio cut it) and `gap_ms` (reflex end to server first sound, 0 when cut). The line's shape never
    changes, so a parser written earlier keeps working. In `shadow` they stay constants and the decision is on a separate
    `REFLEX_DECISION` line; see [voice-reflex.md](voice-reflex.md).
  - `server_first_ms` is the `t_start` of the first PCM write (offered, a lower bound; see `PCM_WRITE`), and the
    appended `first_end_ms` is the `t_end` of that write. A whole-blob reply (a
    `full_audio` frame played by the file player) has no observable first-sample time, so it records `-1`, never
    the dispatch time; `server_kind` is still read, and `PCM_WRITE n=0` shows nothing was streamed.
  - `server_kind` is read from the first audio header: chunk -2 / `greeting` gives greeting; chunk -1 / `filler` /
    `processing_ack` gives filler; provider `kokoro` gives canned (only `_canned_turn_response` sends it); `stitch`
    gives content. A `kokoro-sidecar` sentence is content OR a tool ack, so it is `unknown` until the server adds a
    `"kind"` field (enum-checked by the daemon) to the `_emit_sentence` headers.
  - `talk_chunks` is the barge monitor's speech chunks (prob >= `VAD_ENDPOINT_THRESHOLD`) in its idle branch inside
    a FIXED window: from the close to 1500 ms after it, or until the first server sound if that is earlier (a reply
    that finished inside the window must not feed its own echo back in). `still_talking=1` means >= 3 of them.
    `obs_ms` is the window actually observed, from the monitor's first idle chunk (the mic opens after the close) to
    the end of its last in-window chunk, so a fast canned reply or a late mic shows as a short `obs_ms` and is never
    read as "nobody spoke". `talk_chunks=-1 obs_ms=0` when no monitor listened (barge-in off, mic did not open) or no
    close is known. The monitor's decisions never read any of it.
  - `win` is the turn kind: `wake`, `followup`, `conversation`, or `barge` (a barge-in seed turn, no window).
  - `quiet_ms` is the endpointer's own measured quiet run at the commit (its `_quiet` counter, in ms), beside the
    rule limit in `close=`; `fall` is its own `_hesitating` flag (`clean` / `hesitating`). Both read at the commit,
    never recomputed; `-1` / `none` when the recording ended on the cap or no close is known.
  - `muted_ms` is the digital-silence ms of the recording behind the turn (the figure `Recorded command` prints as
    `muted=`), for every turn kind, so the follow-up path has it without touching its own line. It is summed at the
    turn's end, off the path to the first sound. `-1` when no recording is known.
  - `media=<1|0|-1> media_age_ms=<n|-1>` (appended last, 2026-11-14): the media watch's snapshot at the close (see
    below). `-1 -1` while `MEDIA_WATCH_ENABLED` is off (the default).
  - `spk=<1|0|-1> spk_ms=<n|-1>` (appended after the media pair, ONLY with `REFLEX_MODE` shadow / on; with the default
    `off` the line is byte-equal to the line before the reflex existed): this turn's speaker claim judged by the model's OWN
    accept at the stricter window bar (ResNet34 FAR 0.1 %: 0.309 for 2 s or less, 0.351 longer; an env override can
    only raise it): `1` a member cleared it and no named guest is closer, `0` scored and not accepted (under the bar, a
    scored no-match, a closer guest), `-1` not scored on this turn (speaker shadow mode, no claim, encoder missing, an
    unknown model, a claim carried in from a speculative stream). `spk_ms` = close -> the verdict ready (the inline
    score before the POST; with `SPEAKER_ID_ASYNC` the moment the background scorer finished, read at the turn's end,
    and a scorer still running then is `-1`), `-1` with `spk=-1` or a carried claim. No id, no score.
  - `skip=` is the SHADOW reflex decision, made ONLY when the panel's `REFLEX_MODE` is `shadow` (or `on`); with the
    default `off` nothing reflex-related runs (no decide(), no pre-roll RMS) and the line says `skip=-`. In shadow it is
    `zoe_voice_reflex.decide()` over this turn's real close-time inputs (committed close, rule, speech length, mute,
    another player, `media`, pre-roll level, hour, idle time, the speaker as `guest` + `speaker_accept` +
    `verdict_ms`: a member's claim under the bar is `low_confidence`, a scored no-match or a closer named guest is
    `guest`, a member listed in `REFLEX_SILENT_MEMBERS` is `guest`), with the master switch forced on inside that one
    call. It runs at the turn's
    end, after the stream; it creates no player, loads no bank and changes nothing. With no bank, a turn every guard
    clears reads `skip=no_bank` - that is "would have played". Unknown inputs map to the silent side (unknown speech
    -> `short`, unknown mute -> `muted`, unknown pre-roll -> `noisy`, unknown idle -> `idle_greeting`). `-` when
    `zoe_voice_reflex.py` is not deployed. OPEN: the pre-roll holds the wake word, so expect `noisy` to dominate
    ([voice-reflex-noise-input.md](voice-reflex-noise-input.md)).
- **Media watch** (`_MediaWatch`, flag `MEDIA_WATCH_ENABLED` in `.env.voice`, default off, LOG-ONLY): is anything that
  is not the daemon playing into the panel's PulseAudio server (AirPlay, the kiosk browser)? The reflex's `media`
  input. A `media-watch` thread re-reads `pactl list sink-inputs` (C locale) on a `pactl subscribe` sink-input event
  (coalesced to one read per 200 ms) and on a 1 s heartbeat; the close only reads the cached snapshot under a lock.
  Foreign = an uncorked sink-input whose `application.process.id` is neither the daemon nor a direct child (parent
  pid from `/proc/<pid>/stat`); an unattributable stream is foreign. `media=0` only when the snapshot is under
  2000 ms old, the thread is alive, the last read succeeded and 1000 ms of clean reads exist; `1` when a foreign
  stream was seen at the last read or went away under 1000 ms ago; else `-1`. pactl absent or dying: the
  `media-watch-events` reader respawns `pactl subscribe` with a 1 s -> 60 s backoff while the heartbeat keeps reading.
  Bounded: two threads, one `pactl subscribe` child, five scalars of state, subscribe lines read 512 bytes and
  discarded, a listing parsed from at most 256 KB. RSS of the child and the per-read cost on the Pi are UNMEASURED:
  measure on the panel before flipping it on. Pinned by `tests/unit/test_voice_daemon_media_watch.py` (every unknown
  is `-1`, attribution, the hold, the threads surviving a dead pactl, the close never running pactl or waiting on
  a hung read, one source mutation per rule).
- `_PLAYOUT` (the barge ledger) is untouched. The instrument keeps its own playout model, because noting
  `_PLAYOUT` with duck off would grow it without a reset.
- **Deploy (owner-run, Pi step is manual):** after the replay gate and landing, from a clean worktree at the merged commit
  (never the live checkout) run `python3 scripts/setup/panel_care.py deploy --dry-run`, then
  `python3 scripts/setup/panel_care.py deploy` (keeps a backup set in `~/.zoe-voice/.panel-care-backups/<ts>/`, restarts `zoe-voice`, verifies, reverts itself on a failed check). No `.env.voice`
  change: there is no flag. Read the lines with `ssh zoe-pi "grep -E 'PCM_WRITE|FIRST_SOUND' /home/pi/.zoe-voice/voice.log"`.
  **Rollback:** a failed deploy reverts itself; by hand, follow "Roll back by hand" in `docs/knowledge/panel-care.md` (copy the files from the backup set under `.panel-care-backups/<ts>/`, then `systemctl --user restart zoe-voice`). Nothing server-side changes.
- The speaker fields and the shadow decision are pinned by `tests/unit/test_voice_daemon_shadow_reflex.py` (far01 vs
  far1, each real input moving the skip, no player or bank touched, identical playback with the shadow on, off or
  raising).
- Pinned by `tests/unit/test_voice_daemon_first_sound_log.py`. It covers field order, sentinels, underrun
  arithmetic, close carry on wake and follow-up, talk counting, no text, the two existing lines byte-identical, and
  identical playback, POSTs and barge decisions with the instrument stubbed out or raising.

## Long speech is one turn — caps, trailing "and", side speech (2026-10-12)

**What the Pi log showed (2026-10-12, no transcripts here).** Four follow-up recordings
(18:34:24, 18:47:53, 18:48:23, 18:48:53) stopped at `stop=max_duration duration=12.32s tail=-`: the
speaker was mid-sentence, Zoe answered the first half, and the leftover was recorded as a separate
1.2 s turn (empty or garbage transcript, which the brain read as distress). A recording closed on
the fixed pause at a trailing "and" (17:20:20), so Zoe answered half a thought. The follow-up and
conversation windows (no wake word) accepted the owner talking to someone else as commands.

| Saved clip (`~/.zoe-voice-samples`) | What it is | Fixed by |
|---|---|---|
| `183428_411`, `184758_824`, `184827_246`, `184857_782` (12.32 s each) | cap hit mid-speech | (a) |
| `183433_104`, `184910_027` (1.2 s each) | the leftover tail that became its own turn | (a): never exists now |
| `172020_735` (6.4 s) | closed on silence; the logged transcript ends on "and" | (b) |
| `184728_290` (5.28 s) | control: a full sentence closed on silence; must replay unchanged | none |
| `184053_605`, `184651_163` | side speech, a person addressed by name mid-utterance | (c) |

### (a) Soft cap, hard cap, snap to a pause — daemon, on by default

`RECORD_SECONDS_MAX` (12) is now the **soft** cap. Between it and the hard cap
(`RECORD_SECONDS_HARD_MAX`=30; `CONV_RECORD_SECONDS_HARD_MAX`=60 in an open conversation) a
recording stays open only while the speaker is still flowing: Silero speech in at least
`RECORD_STILL_SPEAKING_RATIO` (0.5) of the last ~2 s, so a TV or a stuck mic still stops at 12 s (never while the current chunk is speech: a
speaker who paused and resumed just before 12 s runs on to the next quiet chunk).
At the hard cap it runs on, up to `RECORD_SNAP_S` (3), to the first non-speech chunk, so the cut
falls in a pause, never inside a word. All three recorders (wake command, follow-up/conversation
window, barge-in seed) share one rule, `_record_cap_stop`. A recording that still ends on the hard
cap **mid-speech** is not sent: `_gather_capped_continuation` listens `ZOE_CONTINUE_WINDOW_S` (2)
for the rest and sends one merged clip (at most 3 merges), so there is no second turn and no
sub-second tail. Cost: STT is ~0.25 s per second of clip, so a 30 s monologue spends ~7 s in STT
before Zoe answers, and only turns that are actually that long pay it. Verify a 30 s clip in
Moonshine on the first replay (the corpus has no clip over 12.32 s).

### (b) Trailing "and": the server holds, the daemon waits once

The daemon has no transcript at endpoint time; a per-turn STT just to peek would slow every fast
turn. So the decision is the server's, after STT and before the brain
(`services/zoe-data/voice_utterance_shape.py`). Every non-speculative streamed turn carries
`can_continue`; if the transcript ends on a continuation word (en + es data in `_LANGS`: and, but,
because, or, if, unless, although, whether, until, plus, trailing um/uh/er/erm, and the Spanish
y/e/o/u/ni/pero/porque/aunque/sino/pues/mientras) the server answers `{"done": true, "incomplete": true}`
**without running the brain** (nothing written, nothing broadcast). The daemon (`_turn_with_monitor`)
stops the barge monitor (the Jabra holds one input stream), listens `ZOE_CONTINUE_WINDOW_S` (2.0 s)
and re-sends one merged clip marked `continued` (never held twice), or the original clip if nobody
resumes. Conservative on purpose: fewer than 3 words, a `?`/`!` ending, "so" and "though" never
hold; "that"/"which"/"que"/"si"... only hold in a 6+ word utterance that does not open like a
question ("what was that" is complete); "cause" holds only as a conjunction (not after
the/a/my/root/... or a pronoun/modal, unless written `'cause`, and not at the end of a finished verb-final question - an
object-fronted wh-question ("what"/"which"/"who") with a subject-auxiliary before a `verb_final` verb, so "What symptoms does
mold cause" with no punctuation is complete and costs no extra wait or second transcription; but when a pronoun subject follows the auxiliary and another word comes before the last, the question already has its own main verb and "cause" is "because" - "What should I do cause" still holds). **Cost:** only a turn ending on such a word pays — the
wait, plus a second STT pass on the retry. Every other turn is byte-identical. **Known limit:** the
mic is closed for the STT round trip (~0.5 s), so a word spoken in that gap is lost; the listen
opens right after, and a pause after "and" is normally longer. The seamless fix is the under-speech
STT stream (`ZOE_STT_STREAM_UNDER_SPEECH`, still flag-dark; its per-session cap is 64 s since 2026-10-18, covering the
conversation hard cap 60 s + 3 s snap, so a long conversation turn no longer breaks its stream). Kill switch on the server:
`ZOE_VOICE_CONTINUATION_HOLD=off`; on the Pi: `ZOE_CONTINUE_WINDOW_S=0` (the daemon then never
asks).

### (c) Addressedness in follow-up windows — server, `ZOE_FOLLOWUP_ADDRESSED=off|on|strict`, default OFF

A product decision, so it ships dark. The daemon labels a no-wake-word turn `window=followup`
(5 s) or `conversation` (12 s) and, in a follow-up, sends `prev_reply_question` when Zoe's last
reply ended in a question. A barge-in seed is deliberate speech to Zoe and carries no label. When
the server decides the speech was not for Zoe it answers `{"done": true, "skipped": "not_addressed"}`:
no brain, no memory write, no chime; a 5 s follow-up loop drops back to wake mode, an open
conversation keeps listening. A soft "were you talking to me?" was rejected: it is exactly the
noise a side conversation does not want.

| Mode | Drops | Trade-off |
|---|---|---|
| `off` (default) | nothing | today's behaviour |
| `on` | an utterance that names another person as the addressee (a vocative: `, Name.` or `Hey Name`) **and** has no question/command shape **and** does not say "Zoe". An acknowledgement ("Thanks for the help, Casey.") is the shape of a reply TO Casey, so it does not override the vocative; the one exception is a bare short answer (`short_answers` data: yes / yeah / okay / sure / no ... plus the name, at most 3 words) right after Zoe asked a question (`prev_reply_question`), which may be the answer; gratitude and praise to someone else ("Thanks for the help, Casey.", "Great job today, Casey.") are dropped even then | catches both 2026-10-12 side-speech clips and nothing else; a statement with no such evidence is let through, so the owner can keep talking to Zoe in statements |
| `strict` | `on`, plus in a 5 s follow-up any plain statement that is not a question/command/acknowledgement, not an answer to a question Zoe asked, and longer than 3 words | the most protection from side speech, but it also drops a real statement meant for Zoe (the 2026-10-12 evening was mostly statements to Zoe in follow-up windows), so it needs the owner's explicit choice |

Known false-positive risk of `on`: a place or brand after a comma (`..., Lisbon.`) looks like a
vocative; a question or command shape wins, and a weekday/month/"thanks" list is excluded. Recommend
trying `on`, then reading `not_addressed (<reason>)` lines in `~/.zoe-logs` (zoe-data does not log
to journald) before ever considering `strict`.

### Offline replay check (no live probe)

The replay gate starts from saved WAVs, so it cannot see any of this (capture rules live before the
WAV exists), and its POSTs carry none of the new fields, so the server gate returns `None` for every
replayed turn (wake-path behaviour is unchanged by construction). The instrument is
`scripts/perf/measure_long_speech_capture.py`: it feeds the saved clips above through the REAL
`_Endpointer` + `_record_cap_stop`, prints `would_continue` for each cap-hit clip and the
`ends_incomplete` / `addressedness` verdicts for each logged transcript (booleans and the last word
only). Energy VAD by default (no model, RAM-free); `--vad silero` is the faithful run, under
`flock /tmp/zoe-voice-harness.lock` and not while Kokoro loads. Expected: the four 12.32 s clips
`would_continue=true`; `184728_290` closes on silence unchanged; `172020_735` `held=true`
(last word "and"); the two side-speech clips `side_speech_in_followup=true`. Negative control:
`--hard-s 12 --snap-s 0` makes the long clips `max_duration` again. Pinned by
`tests/unit/test_voice_daemon_long_speech.py` and `services/zoe-data/tests/test_voice_utterance_shape.py`
(both `ci_safe`, break-the-fix controls).

### Operator deploy (replay-gated voice path; the Pi step is manual)

Mixed versions are safe in both directions: a new server ignores a daemon that sends none of the
new fields, and an old server ignores them, so the order is only a convenience.

1. **Server first.** Land the PR; deploy zoe-data by the blessed path (the voice-path deploy gate
   applies — [merge-and-deploy.md](merge-and-deploy.md) → *Landing a voice-path PR*; the artifact must
   be for the deployed tree). Poll `/health` after the restart. Nothing changes yet: `incomplete`
   needs the new daemon, and `ZOE_FOLLOWUP_ADDRESSED` is off.
2. **Pi daemon**, from a clean worktree at the merged commit (never the live checkout):
   ```
   git -C /home/zoe/assistant fetch origin
   git -C /home/zoe/assistant worktree add ~/.worktrees/voice-capture origin/main
   cd ~/.worktrees/voice-capture
   python3 scripts/setup/panel_care.py deploy --dry-run     # plan only, touches nothing
   python3 scripts/setup/panel_care.py deploy               # stage, parse-check, back up, swap, restart, verify; reverts on failure
   ```
   No `.env.voice` change is needed (the defaults are the new behaviour; `RECORD_SECONDS_MAX=12`
   is already pinned there).
3. **Smoke on the panel** (watch `ssh zoe-pi "tail -f /home/pi/.zoe-voice/voice.log"`):
   - speak ~20 s without stopping in a follow-up window: `Recording ran past the 12s soft cap` and
     ONE `turn_stream ... transcript=`; no 1 s leftover turn;
   - say a sentence ending in "and", pause a second, then finish it: `Turn held`, then
     `Continuation merged`, then one answer;
   - ordinary short turns: `Recorded command: ... tail=deep` as before, no `Turn held`.
4. **Side speech (optional, the owner's call).** On the Jetson set `ZOE_FOLLOWUP_ADDRESSED=on` in the
   zoe-data service environment (the file each `ZOE_*` flag is read from is in
   [flag-inventory.md](flag-inventory.md)), restart zoe-data, poll `/health`. Say an invented
   side sentence ending `, <a name>.` in a follow-up window: expect `not_addressed (vocative)` in
   `~/.zoe-logs` and silence on the panel.

**Rollback**, cheapest first:
- *Side speech:* unset `ZOE_FOLLOWUP_ADDRESSED` (or `off`) on the Jetson, restart zoe-data.
- *Trailing "and":* `ZOE_VOICE_CONTINUATION_HOLD=off` on the Jetson (restart zoe-data), or
  `ZOE_CONTINUE_WINDOW_S=0` in `/home/pi/.zoe-voice/.env.voice`.
- *Long speech, back to the flat 12 s cap with no redeploy:* in `.env.voice` set
  `RECORD_SECONDS_HARD_MAX=12 CONV_RECORD_SECONDS_HARD_MAX=12 RECORD_SNAP_S=0 ZOE_CONTINUE_WINDOW_S=0`,
  then `ssh zoe-pi "systemctl --user restart zoe-voice"`.
- *Whole daemon:* the deploy prints the backup set it made; restore the files from it as in "Roll back by hand" in
  `docs/knowledge/panel-care.md` (`cp -p ~/.zoe-voice/.panel-care-backups/<ts>/<file> ~/.zoe-voice/<file>` for each file, including
  `zoe_voice_announce.py`), then `systemctl --user restart zoe-voice`. A server rollback needs
  nothing on the Pi: an old server ignores the new fields.

## Panel cut-offs — the pause after the chime, and the continuation (2026-11-06)

Two cut-offs from the owner's first evening session (2026-11-05; evidence is private, not in the repo).

**1. A pause after "Hey Zoe" closed the recording on the wake word (fixed, ON by default).** The wake
recording's no-speech limit was `SILENCE_TIMEOUT_S` (1.5 s, 18 chunks) counted from recording START. That span
holds the chime (~0.27 s) and the speakerphone's echo suppression after it (~0.9 s of near-zero samples), so a
~1.5 s pause left almost no time; the transcript was only the wake word and the server's greeting ("Good evening.
What can I do for you?") then played over the command.
- `POST_WAKE_NO_SPEECH_S` (default **3.0**; 0 = the old rule AND the wake-only greeting back - the rollback of both halves;
  unprefixed like its neighbour `SILENCE_TIMEOUT_S`): the wake recording's own no-speech window,
  counted from listen start — the chime thread has finished (`_wake_chime_done`, waited on at most 1.5 s) AND the
  muted run after it is over (chunks with mean |amplitude| < 6, a fixed constant; room noise is
  ~8-18, echo suppression 0-5; skipped for at most 1200 ms). Follow-up windows and
  the barge seed are unchanged (they start on detected speech). Worst case a wake with no command now records
  ~0.3 + 1.2 + 3.0 s instead of 1.44 s.
- **Wake-only listen** (on whenever the window above is): a WAKE turn whose transcript is only the wake word is dropped
  before any audio plays (the transcript frame leads the stream; closing it cancels the server's work, as for
  junk); the daemon plays the short follow-up cue and listens once (≥ 3 s, no wake word), running what it hears as
  a wake turn. Daemon-only: the server is unchanged. Not applied on a speculative stream.
- The `Recorded command|follow-up` line now logs `close=<rule>=<ms>` (e.g. `close=deep=640ms`,
  `close=no_speech=3040ms+listen@1120ms`) instead of the misleading `silence_timeout=1.50s`.

**2. A continuation after a complete sentence was never heard (flag-dark).** A follow-up turn paused 1.19 s between
two sentences; the recorder closed at 0.8 s any-quiet and the mic stayed closed until Zoe spoke. A plain longer
tail costs ~0.6 s on every turn, and listening between the close and Zoe's reply cannot safely merge a turn whose
writes may already have run. So B1.1 speculation now covers follow-up and conversation windows
(`ZOE_SPECULATIVE_TURN=windows` on the Pi, default off) — see
[b1-speculative-turn-start.md](../architecture/b1-speculative-turn-start.md) → *Follow-up and conversation windows*
for the protocol and the recommended values (speculate at 640 ms, close at ~1.4 s, re-answer a continuation).

**Small fixes in the same change.** zoe-data's `voice claim rejected` line logs the threshold to 3 decimals (a
0.3506 vs 0.351 rejection printed as `< 0.35`). Corpus captures are named `YYYYmmdd-HHMMSS_mmm.wav`;
`scripts/lib/panel_voice_log.clip_time` reads the date from the name, and `replay_samples.py --since` compares a
dated name on its time-of-day part as before. Old `HHMMSS_mmm.wav` names are still read.

**Operator deploy.** Server first (blessed voice-path deploy, poll `/health`), then the Pi daemon from a clean
worktree at the merged commit with `python3 scripts/setup/panel_care.py deploy` (`--dry-run` first) — the recipe under
*Long speech is one turn → Operator deploy* above. No `.env.voice` change is needed for fix 1. Fix 2 is the owner's
step after the replay gate + a lab check. Rollback for fix 1: `POST_WAKE_NO_SPEECH_S=0` in `/home/pi/.zoe-voice/.env.voice`, then `systemctl --user restart zoe-voice`.
Pinned by `tests/unit/test_voice_daemon_panel_cutoffs.py` (negative controls: the old window closes before the
command; the live 640/800 values close before the continuation; a follow-up wake-word-only line still plays).

## STT accuracy score — a local, weakly-labelled word-error proxy + the keyterm A/B (2026-10-14)

**Why.** Moonshine (the rock) exposes no confidence (word confidences need the attention decoder this deployment does not
load), so "is our voice-to-text as good as it can be?" had no number. The household supplies one: a turn the struggle
detector calls a MISHEAR or a RE_ASK, followed within ~30 s by the person saying it again, is a weakly-labelled pair —
(what Moonshine heard, what was meant ≈ the repeat). `scripts/maintenance/stt_accuracy_report.py` collects and scores them.

**LOCAL ONLY.** Reads `~/.zoe-voice/voice_stt.jsonl` (+ `.1`) and `struggle_events` read-only (needs the service's
`POSTGRES_URL`; without it the log alone labels pairs and the report says so). Writes ONLY under `~/.zoe/stt-accuracy/`
(`stt-accuracy-<utc stamp>.json` with the pair rows + a `.txt` summary); a path inside the repo is refused before anything is
read — the pairs are household words. Stdout carries counts only.

```bash
python3 scripts/maintenance/stt_accuracy_report.py                 # 8 weeks, log + struggle_events labels
python3 scripts/maintenance/stt_accuracy_report.py --no-db --weeks 4
python3 scripts/maintenance/stt_accuracy_report.py --keyterm-ab "<comma-separated candidate terms>"
```

**Labels** (both sources, de-duplicated; a pair both find is `both`): (1) the log — consecutive transcripts on one panel at
most `--window-s` (30) apart that the detector's own pure pair rule (`struggle_signals.detect`) calls MISHEAR / RE_ASK of
the first; (2) `struggle_events` — a voice MISHEAR / RE_ASK row mapped back to its two transcripts by panel and time (the
repeat = the panel's last transcript at or before the event, the misheard turn = the one before it, within the window).
Harness / test panels (`replay-*`, `test*`, `probe*`, ...) never count.

**Score, per ISO week (UTC).** `turns` (live voice transcripts), `pairs`, `mishears` (pairs whose transcripts DIFFER after the
detector's normalisation — an identical repeat means the words were heard right and something else failed), `mishear_rate`
= mishears / turns, `proxy_wer` = word edits / repeat words over the mishear pairs. A **proxy**: the repeat is not a reference
transcript (people rephrase), so read it as a trend. First run (2026-10-14, 8 weeks): 218 live voice turns, 6 labelled pairs
(5 from the log, 1 only from `struggle_events`), 5 mishears — the week of 2026-10-12 at 3.7% of turns, proxy WER 60% over
those 5. Small numbers: the panel's live traffic is low, and the corpus grows
as the household talks.

**Keyterm A/B** (`--keyterm-ab TERMS`). The clip behind each labelled misheard turn (`~/.zoe-voice-samples`, matched to the
log row by file time within 2 s — measured median gap 5 ms; two clips that close are both refused) is transcribed twice by
the SERVICE's own path (`routers.voice_tts._run_moonshine`, so the wake-word strip and the keyterm loader are the live ones),
each in a child process on the service interpreter: once with `ZOE_MOONSHINE_KEYTERMS` unset, once with the candidate list,
set for that child only (the live service is never touched; the child's STT log, palace and app log are pinned to a
throwaway directory and it never captures audio). Reported per clip: changed or not, and closer to / further from / as far
from the repeat as before (word edits), plus each arm's `moonshine_keyterms_state` (configured / applied / supported) as
proof the B arm was biased. Runs under `/tmp/zoe-voice-harness.lock` and only with `--min-mem-mb` (1500) available — a second
Moonshine load beside the live one; below it the report records `skipped: MemAvailable ...`, and it never starts inside the night brain window
(01:35-04:55 local, `scripts/AGENTS.md` quiet hours). First A/B (2026-10-15, a generic 5-term command list, no names): 5
labelled clips, keyterms applied 5/5 in the B arm, **0 transcripts changed** — that list would not have fixed those
mishears. Only clips
captured while `ZOE_VOICE_SAVE_AUDIO` was on can take part. A candidate list that moves clips closer and none further is the
evidence for setting `ZOE_MOONSHINE_KEYTERMS` (then the replay gate in
[moonshine-0-1-5-upgrade.md](moonshine-0-1-5-upgrade.md) §6 before it ships).

Pinned by `tests/unit/test_stt_accuracy_report.py` (`ci_safe`, synthetic rows only: pairing from the log and from events with
a window negative control, merge, weekly numbers, clip matching, the A/B comparison with a fake transcriber, the child env,
and the never-into-the-repo guard).

## Mishear clarification — "Sorry, what was that?" instead of a counsellor reply (flag-dark, 2026-10-14)

**The failure (owner, 2026-10-14).** A short spoken device command was heard by Moonshine as a short feeling-shaped line (STT took
1.47 s, unusually slow for the clip), routed to chat, and the brain answered it as a disclosure ("It sounds like you're carrying a heavy
load ..."). The command was repeated 16 s later and worked. Nothing downstream can know the words were wrong; the only evidence is on the
STT side. `ZOE_MISHEAR_CLARIFY=off|shadow|on` (default **off**; a typo is off) adds one pre-brain decision in `/api/voice/turn_stream`
(`services/zoe-data/mishear_clarify.py`), right after the utterance gate and before the `voice:transcript` broadcast.

**Which STT signals exist (read from the code).** Moonshine v2 (`moonshine-voice` 0.1.3) is called with `transcribe_without_streaming`. Its
transcript lines carry `last_transcription_latency_ms` and `words`, but `words` (per-word `confidence`) is filled only with the optional
attention decoder (`word_timestamps`) that this deployment does not load, and there is **no no-speech probability** anywhere. So no engine
confidence is readable. What a turn has is: the STT wall time (`t_stt`), the clip length (the WAV header) and the transcript.

| Signal | Rule | Evidence (1,497 short turns in `~/.zoe-voice/voice_stt.jsonl`, replays + live) |
|---|---|---|
| `slow_stt` | `t_stt >= 1.0 s` AND `t_stt / clip >= 0.6` AND (with 3+ earlier turns known) ratio >= 2.5x the recent median | ratio p50 0.19, p90 0.35, p99 0.52, so 0.6 is above p99; fires on ~0.4% of short turns. The relative clause is a load guard: a box where every turn is slow clarifies nobody |
| `sparse` | clip >= 2 s, <= 0.5 words/s, ratio >= 0.4 | a long recording that produced almost no words |
| NOT signals | words/s alone (p5 = 0.49), a missing final full stop (24% of short live lines) | measured, far too common |

**When it clarifies** (every one is a veto on its own; the default and every doubt is *answer normally*): flag on; a real,
unspeculative, un-merged turn; at most 5 words and a language with a `mishear_clarify` lexicon entry (en, es; others are inert);
an unreliable-STT signal; no explicit emotional cue (distress hand-off at any tier, restraint classes affect / health / grief /
family conflict, the risk-cue tier, plus the lexicon's own `cues` — "I'm really stressed about work" is never clarified);
feeling-shaped (first-person or a "feel" lead, not a question); no deterministic owner (conversation opener / ender, a keyword
intent, a Skybridge card, a goodbye, a "what's up" pull, a spoken mute); the router says **chat** (a tool domain or an unavailable
router answers); Zoe did not just ask a question (`prev_reply_question`); and the previous turn on that panel was not itself a
clarification. **One clarification in a row**: the next turn on the panel (within 90 s) is answered whatever it is.

**What it does.** Speaks one varied line from the lexicon (`phrases`; every one ends in `?`) through the Kokoro sidecar and returns
a normal done frame. Because the reply is a question the daemon's existing follow-up window opens and tags the repeat
`prev_reply_question` — no daemon change. The garbled line is never broadcast to the panel UI, never saved, never reaches memory.
No TTS audio means no clarification (the turn is answered as today). The router verdict computed on the way is handed to
`voice_command` (`_router_decision` / `_router_text`) so the rare "answer" turn does not route twice.

**Metric line** (one per short turn, never any transcript text; grep `MISHEAR_CLARIFY` in `~/.zoe-logs/zoe-data.app.log`):
`MISHEAR_CLARIFY mode=on decision=clarify reason=unreliable words=4 clip=1.60 stt=1.47 ratio=0.92 base=0.20 signals=slow_stt lang=en routed=chat window=-`.
`reason` is `reliable`, `unreliable`, `repeat`, `answers_question`, `disclosure:<tier>`, `command:<owner>`, `not_feeling_shaped`,
`router_unavailable`, `no_lexicon`. Use `ZOE_MISHEAR_CLARIFY=shadow` first: it logs `decision=would_clarify` and answers as today.
Tune from those lines before flipping to `on`; the constants are at the top of the module.

**Cost.** Measured (warm micro-benchmark, Orin, `nice -n 10`): flag off **2.1 us** per turn (one env read); flag on, any long or ordinary turn **10-11 us** p50 (word count, ratio, deque update); the full path for the rare short + slow turn **~1.0 ms** p50 (lexicon tiers, keyword intent, Skybridge classifier, router stubbed). The router itself is the existing call, made once and handed to `voice_command` instead of twice. A clarified turn skips the brain and TTS of a long reply, so it answers sooner than the turn it replaces. (A cold first full-path call in a fresh process took 2.0 s: module imports, already resident in the server.)

**Found on the way.** `routers/voice_tts.py` used `wave` without importing it, so `_wav_duration_seconds` swallowed a `NameError` and
`audio_duration_seconds` in `voice_stt.jsonl` was `null` on every live turn; fixed (one import), pinned by a test.

**Not covered, and the replay gate.** The blocking `/voice/turn` lane and the LiveKit lane (the panel's real lane is `/turn_stream`). The
replay harness takes STT from `/api/voice/transcribe` and runs the router, `fast_tiers` and the brain in-process, so it never enters
`/turn_stream` and cannot exercise this guard at all: with the flag off the route is byte-identical (pinned: no new payload keys, same
frames, no state), so said-vs-did and per-stage speed are unchanged by construction. The guard is judged from its own metric lines
(`shadow` first) and the live panel, not from the corpus. Pinned by `services/zoe-data/tests/test_mishear_clarify.py` (`ci_safe`, a
paired negative control for each behaviour).

## STT snap — one misheard command word, snapped back (`ZOE_STT_SNAP`, default shadow, 2026-10-14)

**The failure.** A device command with ONE word misheard as a sound-alike ("two on the light" for "turn on the light", "turn of
the lights", "set a time for 5 minutes") matches no deterministic matcher, so it falls through every fast path to the slow brain,
which may or may not work out what was meant. Moonshine is a rock (never retrained or swapped); this step works on its output.
`services/zoe-data/stt_snap.py`, called from `routers/voice_tts.voice_command`.

**Where it runs.** Right after the conversation tiers (`fast_tiers.resolve(phase="conversation")`) missed, before the Pi hybrid /
Skybridge / keyword-intent stages. `stt_snap.decide` returns nothing unless ALL of: no matcher claims the words
(`classify_skybridge_intent` with the panel's Skybridge context, then `intent_router.detect_intent`); the words are not a question or
statement ABOUT a write (`command_shapes.asks_or_mentions`); and the domain experts could not act on them
(`expert_may_claim`: expert mode active + an allow-listed, non-deferred domain over its threshold — a conservative stand-in for the
Tier-1.5 dispatch that runs later in the lane). So a turn any fast tier owns is never touched.

**How a candidate is made (deterministic, no model).**

* Only the first three words of the command (`command_shapes.command_core`: wake / politeness words off), ONE word swapped. Polarity
  words (on/off/up/down/start/stop/...), negations and quantifiers are never swapped; a number word only as the FIRST word
  ("two on ..."), never later (it is a slot there).
* Targets come from `lexicons_data/stt_snap_vocab.json` — GENERATED from the HA/OVOS phrasing-corpus sentences the voice cascade
  already claims correctly (the words at each of the first three places, plus the place-to-place word pairs) and the command verbs of
  `command_shapes` (cancel / change shapes). Drift-pinned: regenerate with
  `python3 services/zoe-data/tests/stt_snap_eval.py --write-vocab` after a matcher or corpus change.
* Sound-alike: the same onset, and a cost <= `MAX_COST` (0.45) = the cheaper of character dissimilarity and the distance between
  consonant skeletons (non-rhotic "r", silent "w" / "h" / final "e" dropped; "sh" / "ch" / "th" kept apart; voicing pairs t/d, p/b,
  ... cost 0.4). A final "n" / "m" may be heard as the start of a following vowel-initial word ("turn on" -> "two on") for
  `LIAISON_COST` (0.2). Swapping a word that already opens Zoe's commands at that place costs `IN_VOCAB_PENALTY` (0.3) more. Words
  whose skeletons are further apart than 0.6 never sound alike, however they are spelled ("front" / "forecast").
* Context: the swapped-in word must sit next to a neighbour it is seen with in a handled command (the word before, the word after,
  or the one after that), and the words BEFORE it must already open a handled command (only one word is misheard: "as the front
  door locked" never becomes "as the forecast door locked"). A swap that makes a command nobody says ("set timer table") is not
  a candidate.

**When it snaps.** Every candidate goes back through the same two matchers. It snaps only when the claims name exactly ONE command
(grouped by intent + slots), in a domain the snap may serve (clock, weather, timers, lists, calendar, smart home, music — never
people, memory, notes, greetings, panels, engineering), the next-best DIFFERENT command costs at least `MARGIN` (0.15) more, and no
clearly likelier repair anywhere in the words (by `MARGIN`) makes a command Zoe cannot serve ("pours our tv shows": "pause" is the
likely word, so it never snaps to "play").

**Safety.** `read` (time, weather, a list / timer / calendar read, a delayed command's honest "can't schedule that") and `act` (one
light on/off, music play/pause/resume, ONE item added to a list, one new timer) continue as the snapped command — its own spoken
receipt says the command back ("Turned the bedroom light on.", "Your timer is set for 5 minutes."). Everything else asks ONE
question, never silently: cancel / delete / remove / complete, a timer change, scenes, brightness, volume, calendar writes,
keyword-intent writes, "all" / "everything", a plural device group ("the lights"), and anything naming a lock, door, gate, garage,
alarm, camera, thermostat / heating, oven, blinds, vacuum or water. The question is "Did you mean: cancel the timer?" (a pending
confirmation, 30 s): "yes" makes the snapped words that turn's words, so every gate (PIN / guest policy / speculation / Skybridge's
router veto, re-run on the snapped words) judges it like any other command; "no" says "Okay, cancelled."; anything else is a new
request. A speculative turn waits for the daemon's verdict before it asks or acts.

**Flag.** `ZOE_STT_SNAP` = `off` | `shadow` (default) | `on`, read per turn. `shadow` decides, logs and feeds the struggle detector,
and changes nothing; `on` acts. Flip to `on` only after reading a few days of shadow lines.

**Log + struggle feed.** One line per snap (never for a turn that does not snap):
`STT_SNAP from=<sha1-12 of the heard words> to=<intent tag> outcome=<shadow_read|shadow_act|shadow_confirm|acted|asked|confirmed> safety=... cost=... pos=... mode=...`;
a member's line also carries `heard=` / `as=`, a guest's (or a voice the speaker gate rejected) never does. The turn is recorded by the
struggle detector as `MISHEAR` with fix `stt_snapped` (`struggle_detector.note_snap`, text-free detail: outcome, intent, safety,
cost, position) — a recurring one is a Moonshine keyterm candidate (`ZOE_MOONSHINE_KEYTERMS`, [moonshine-0-1-5-upgrade.md](moonshine-0-1-5-upgrade.md)).

**Measured on the HA/OVOS corpus** (`stt_snap_eval.py`; synthetic mishears: one of the first three words of every corpus sentence
swapped for a sound-alike from an independent hand table of STT confusions, 2 draws per sentence, fixed seed 20261014):

| | count |
|---|---|
| synthetic mishears | 4,891 (1,749 still claimed by a matcher as heard; the snap never runs on those) |
| recoverable (unclaimed, and the matchers get the correctly-heard sentence right) | 1,125 |
| **recovered** | **922 (82.0% of recoverable)** — read 169, act 182, confirm 571 |
| wrong (not the label's command) | **0** |
| **wrong write (the gate)** | **0** |
| inherited (the snap restored the words; the MATCHERS mis-claim the clean sentence, the phrasing ratchet's to own) | 17 wrong, 17 wrong writes — every one a `confirm`, none acts |
| hard negatives ("two people are coming", "to be honest", "whether or not", ... 40 sentences) | 0 snapped |

Cost: ~5-10 ms per unclaimed turn on the Orin (up to 40 candidates through two regex matchers; the turn was heading to a
multi-second brain call). Pinned by `tests/test_stt_snap.py` (`ci_safe`: the owner's examples, hard negatives, the safety classes,
the corpus gate with a planted-greedy negative control, the vocabulary drift pin, the struggle feed) and
`tests/test_stt_snap_voice_lane.py` (the real `voice_command` through the lane-parity rig: act, ask + "yes", "no", shadow, off).

**Replay gate.** In `shadow` (the default) the lane's behaviour is byte-identical — the step only logs. The replay harness mirrors
`fast_tiers.resolve`, not `voice_command`, so it cannot see the snap either way; the lane-parity rig test is what covers it.

### Two-word light mishear + lists-route device guard (`ZOE_DEVICE_MISHEAR_GUARD`, default off, 2026-11-06)

The snap repairs ONE word. A short "turn on the light" was heard with BOTH command words gone: the verb and its particle fused
into one word ("shown"/"shone" for "turn on") and the noun heard as "lot". Nothing claimed it, the router head said `lists`
@ 0.98, the lane spoke the lists tool-ack and the brain answered a request nobody made. With the flag on
(`skybridge_service`): "lot"/"lots" join the misheard light nouns of `_repair_light_mishear` in a switch frame; the WHOLE
utterance `<fused on-verb> the <light noun>` (only polite filler around it) reads as "turn on the light"; and
`skybridge_router_gate` allows a smart-home on/off parse through a `lists` verdict (`reason=device_command_not_list`) when the
words hold no list noun, list verb or item word and open with a switch verb + on/off. Off is byte-identical. Pinned by
`tests/test_device_mishear_guard.py`; neutral router rows in both `misses.jsonl` files (source `stt_mishear_2026-11-06`) teach
the head the same class at its next retrain.

## Device confirm guard — a garbled short light command gets ONE question (`ZOE_DEVICE_CONFIRM_GUARD`, default ON, 2026-11-07)

**The failure (the owner's first turns, 2026-11-06/07).** Every panel sitting opened with the same quiet request — the bedroom
light on or off — and every first attempt failed. Said softly, the words reached Zoe as sound-alikes with BOTH command words gone:
the verb and its particle fused into one word, the noun heard as a "lot" / "lines" / "one" / "1". No matcher claimed them, the
router guessed lists / memory / music / chat, a domain acknowledgement played ("Let me check your lists.", "On it."), and the brain
answered "I'm Zoe.", read a feeling into the words, or promised to switch the light with no tool call. The louder retry worked each
time. The STT snap cannot help: it repairs ONE word.

**What it does** (`services/zoe-data/device_confirm.py`, called from `routers/voice_tts.voice_command` right after the STT snap,
before the Skybridge cards). A transcript qualifies when, after wake / politeness words: it is 2-6 words and not a question; its
LAST content word is a light-like noun after a determiner ("the lot", "a lot", "the one"); a command-like verb comes before it; and
nothing follows it but an on/off particle — the words are lexicon DATA (`lexicons_data/en.json` "device_confirm"). Zoe asks ONE
short question ("Light on?" / "Turn the light off?"; "of" reads as off, a fused on-verb or no particle as on). The ask is the STT
snap's pending confirmation, so a plain "yes" turns that turn's words INTO "turn on the light" and every gate below — PIN, guest
policy, home control, Skybridge's router veto — judges it like a spoken command; the resolver's receipt says it back ("Turned
Bedroom Light on."). "No" cancels; anything else is a new request.

**Never** (each a veto): a turn any matcher claims (Skybridge or `intent_router`: it just runs); a member's own session (desktop,
phone — panel only, `at_the_panel`); a router verdict that confidently says smart_home (not gated, `head_conf >= 0.8`: the brain's
home tool owns it); the middle of a conversation about something else (the panel's previous turn was under 90 s ago and not about a
device); "you" / "me" / "this" in the words ("do you like this one"); a caller who may not drive the house
(`panel_principal.home_control_refused` — logged `outcome=refused_home`, the turn goes on as today). Negative controls pinned:
"I've had a lot on", "what's on the TV", "a lot of patience", "show me the one" never ask.

**Metric line** `DEVICE_CONFIRM to=device_confirm/turn_on outcome=asked` (a member's line also carries the heard words, a guest's
never). Kill switch: `ZOE_DEVICE_CONFIRM_GUARD=0`. Pinned by `tests/test_garbled_light_first_turn.py` (`ci_safe`) and
`tests/test_device_confirm_voice_lane.py` (the real `voice_command` through the lane-parity rig: ask, yes switches, no does nothing).

**What else changed with it (same incident).** (1) `voice_spacer` (`ZOE_SPACER_REQUIRE_CLAIM`, default on): a domain's own
acknowledgement ("Let me check your lists.", "On it.") is spoken only when the WORDS name that domain (`command_shapes.named_domains`
or the lexicon's `spacer.domain_words`); a router guess gets the neutral generic line. (2) The write-claim guard knows a DEVICE
switch: "I'll turn the lights on for you" / "Turning it off now" need a `device` receipt, which the Skybridge resolver and the
brain's home-tool path record only for a switch the hub confirmed (`smart_home_service.record_device_receipt`;
[write-claim-guard.md](write-claim-guard.md)). (3) The brain's warmth doctrine opens with *unclear words*: speech-to-text mishears,
so ask briefly and offer the likely reading, never read a feeling into an unclear or very short message, never answer with just a
name; the identity doctrine lost its copyable "I'm Zoe." line. (4) Neutral paraphrases of the class joined the router miss sets
(`labs/setfit-router/data/misses.jsonl`, `labs/functiongemma-finetune/data/train_misses.jsonl`, source `garbled_light_2026-11-07`).

**Replay gate.** The replay harness mirrors `fast_tiers.resolve`, not `voice_command`, so it cannot see the guard; the lane-parity
rig test covers it. The spacer, claim-guard and doctrine changes do reach replayed brain turns: the lander runs the voice
regression probe before deploy.

## Unclear first turn — a hearing note for the brain (`ZOE_UNCLEAR_TURN_NOTE`, default ON, 2026-11-28)

**The failure (reported by the owner, 2026-11-28).** The first thing said to the panel is misheard, and Zoe answers it as if the
person were in trouble when they only wanted the light. The device confirm guard above catches the garbles its lexicon knows; the rest still reached the brain, which answered a
few unrelated words as a confidence (a feelings reply, "what's on your mind").

**Measured first** (a month of wake turns at the panel: 101 recordings joined to the Pi's `voice.log`, the service's own Moonshine
path, under the harness lock; the per-clip results hold household words and stay outside the repo):

| | |
|---|---|
| wake turns heard as a recognised command | 28 |
| NOT recognised, said again within 30 s and then recognised | 21 (about 14 of them the light) |
| chat / other | 34 |
| empty | 18 |

- Every wake clip has the same anatomy: the wake phrase at ~0.9-1.5 s (the wake fires at 1.60 s, the end of the 20-chunk pre-roll),
  a gap of ~0.4-1.5 s, then the command. "A short lead burst, a gap, then speech" is true of 69 of the 101 clips, the correctly
  heard ones included. It is not a mark of the failing turns.
- **Cutting the wake phrase out of the audio does not repair the hearing — measured again, three ways.** Cut 0.2 s before the
  command: 5 commands gained, 4 lost (69 clips). Cut just after the wake burst: 4 gained, 3 lost. Cut at the wake-fire instant
  (the detector's own end time): 2 gained, 10 lost (101 clips). Of the 21 misheard-then-repeated turns a cut recovers 2, 1 and 1.
  The garble is in the COMMAND burst and survives every cut as a different garble. This is the same wash the 54-clip measurement
  under *1b* above recorded, and the rule there stands: **do not trim the pre-roll audio.**
- Not dropped audio (wall clock vs captured audio over 121 wake recordings: median -0.01 s, max +0.10 s), not level or length
  (command burst 0.71 s misheard vs 0.77 s recognised; command/wake level ratio 0.74 vs 0.78). Moonshine is simply unstable on a
  ~0.7 s four-word command: the live STREAM transcript differs from an offline BATCH transcript of the same clip in 21 of 101, and
  neither path is better.
- The under-speech stream is fed from the same pre-roll (the daemon's `_PREROLL` ring, uploaded first by `_start_stt_stream`), so
  it hears exactly the bytes of the WAV. The pre-roll is the daemon's; zoe-data adds none.
- **Empty captures are false wakes, not late captures.** 11 of the 18 empty wake turns have no energy burst anywhere in the clip
  (peak 0.003-0.033), the 1.6 s pre-roll included — and the pre-roll is the very audio the detector scored. The clip length
  (4.64 s = 20 pre-roll chunks + the 3.04 s no-speech close) and the wall clock agree. The wake model fires on near-silent audio;
  a floor on the pre-roll's energy at wake time would stop them. Not fixed here (different root cause, a daemon change).

**What changed.**

1. **Wake strip** (`stt_wake_strip.py`, text selection, no flag): three more renderings of the wake phrase that survived into 7 of
   ~83 non-empty wake transcripts: a whole line "A Zoe." ("hey" heard as the article; whole line only), "Howdy, Zoe" (only with a
   zoe-family name after it), and the fused spellings "Azoy" / "Azai".
2. **Device confirm guard** lexicon: "tune" / "chill" / "chilling" as fused verbs and "white" as the noun (four of the month's
   light garbles that the guard did not ask about).
3. **Hearing note** (`services/zoe-data/unclear_turn.py`). `routers/voice_tts.voice_command` asks `_hearing_note_kwargs` just
   before the brain is dispatched — after every fast tier, the STT snap and the device confirm guard passed on the words — and
   passes `hearing_note=True` with that one brain call (an explicit argument; `brain_dispatch` drops it for any other lane) when it is the first after a WAKE (no follow-up / conversation window) at the PANEL and its words have the shape of a possible
   mishear: at most 6 words, not a question, none of the speaker's own words ("I", "my", "you" ... : a person talking about
   themselves makes sense), not a plain short line ("thank you", "good morning"), and no feeling in it (the distress lexicon at
   any tier and the affect lexicon decide; data in `lexicons_data/en.json` "unclear_turn"). The Flue lane (`zoe_flue_client`) then
   appends ONE delimited line after the user's words: these words may be misheard; if they plainly make sense answer as usual; if
   not, say you didn't catch that and ask again, or ask whether a household request was meant; do not guess at a feeling, ask
   what is on their mind, or bring up memory. It rides in the `[MEMORY CONTEXT … [END MEMORY CONTEXT]` pair the sidecar already
   elides from older messages, so there is no sidecar or daemon change.

**The floors are untouched.** The distress hand-off and the medical floor run in `run_flue_brain_streaming` before the brain turn
is composed; the note is composed inside that turn, so a hand-off phrase never meets it, and `unclear_turn.shape` refuses every
hand-off and gentle-tier phrase of `tests/fixtures/distress_labelled.json` (pinned).

**Lab A/B on the live brain** (ten invented phrases, replay-isolated, note off vs on): the six nonsense lines went from a guess, a
confabulated task or a feelings probe ("What's making you feel that way right now?", "What's on your mind ...?") to "I didn't catch
that, could you say that again?" (three of them offering a light / timer / music reading); "tell a joke" was byte-identical,
"sing a song" and a two-word tired line were still answered as what they are. The A/B ran without the member's card (no database
pool in the lab process), so the live proof with the card present is an owner step after deploy.

**Warm-up.** Lexicons and modules are preloaded at start-up in a thread (`main._schedule_unclear_turn_warm` -> `unclear_turn.warm`). Until `warm()` has finished successfully the check declines every turn (`unclear_turn.ready()`), so a turn that arrives first is simply not noted and nothing loads on the event loop.

**Metric line** `UNCLEAR_TURN noted len=N utt=<hash>` (never the words). Kill switch: `ZOE_UNCLEAR_TURN_NOTE=0` (the wire is then
byte-identical, pinned). Only the Flue lane reads the argument; a failover hop to another lane answers as before. Pinned by
`services/zoe-data/tests/test_unclear_turn.py` (`ci_safe`).

**Still open.** `ZOE_STT_SNAP` is `shadow` and `ZOE_MISHEAR_CLARIFY` is off on the box; the snap would have run one of the month's
21 misheard turns. The hearing itself (Moonshine on a fast, quiet four-word command) is not improved by anything here.

## Smart Turn v3 end-of-turn scorer (LiveKit lane)

**Not in the panel daemon (offline verdict 2026-11-04):** on 979 corpus turns every Smart Turn policy that cuts
≥300 ms of lag cuts the speaker off 1.3-3x as often as the live 640deep/800 tail —
[smart-turn-offline-eval-2026-11-04.md](smart-turn-offline-eval-2026-11-04.md) (`scripts/perf/smart_turn_offline_eval.py`).

`services/zoe-data/voice_turn.py` wraps pipecat's `smart-turn-v3.2-cpu.onnx`
(`/home/zoe/models/`, override `ZOE_SMART_TURN_MODEL`): input `input_features` float32
`[1, 80, 800]` — a Whisper log-mel of the last 8 s at 16 kHz, front-padded with zeros when
shorter — output the probability the speaker has finished. `routers/voice_livekit.py` consults
it at the silence window when `ZOE_SMART_TURN_ENABLED=1` (threshold `ZOE_SMART_TURN_THRESHOLD`,
0.5; at most `ZOE_SMART_TURN_MAX_CHECKS` extensions; any load failure → the fixed-silence
endpoint). Inference runs in `asyncio.to_thread`.

**Features are pure numpy (2026-09-27, B6.6 follow-up).** `log_mel_features` replaced
`transformers.WhisperFeatureExtractor(chunk_length=8)(…, do_normalize=True)`, because in
transformers 5.x that import pulls torch in unconditionally: **+~360 MB resident for the life of
zoe-data** from the first LiveKit turn, to compute one spectrogram. Measured in a fresh
interpreter (detector + one scoring call): **446–455 MB → 84 MB RSS**, torch and transformers no
longer loaded; feature extraction ~7–14 ms.

- **Parity is bit-exact, on purpose.** The output is bit-identical to transformers' own numpy
  path (mel bank, complex64 STFT storage, float32 clamp/rescale — all reproduced), pinned by
  `tests/test_voice_turn_logmel_parity.py` (host-only: needs transformers). Against the torch
  path that ran live before, features differ by ≤ 2.4e-5 (float32 `torch.stft` rounding).
- **The model is sharply sensitive to that rounding on some turns.** A float64 clamp (1-ULP
  feature change) moved one corpus clip from 0.44 to 0.19. Old (torch-path) vs new on 302 corpus
  turns (every 8th clip, full + half-truncated): median |Δp| 0, p90 4e-3, p99 0.11, max 0.21,
  **zero decisions flipped at 0.5**, mean p 0.7623 → 0.7627. The same spread exists between
  transformers' own torch and numpy paths — it is not introduced by the port.
- `tests/test_voice_turn_no_torch.py` (`ci_safe`) pins that `voice_turn` imports no
  torch/transformers (AST check + a fresh-interpreter run of the real scoring path).

## Owner-session small fixes (2026-11-06)

- **Clock-time statements are not weather.** A remark that states a clock time ("... it's 9:15, so probably soon") was head-routed to
  weather ("Let me look at the weather."). `ZOE_ROUTER_CLOCK_STATEMENT_PRECEDENCE=1` (default off) re-points a weather-domain claim
  with no weather word, or a time-domain claim that is not asking for the time, on an utterance carrying `h:mm` to chat, on both head
  surfaces (`semantic_router.clock_statement_target`, wired into `question_precedence`). Timers, reminders and calendar keep their claim.
- **Smart-home turn is bounded.** `smart_home_service` reads the three device lists and scenes concurrently, bounds the post-command
  card refresh to 2 s, takes a per-call timeout `ZOE_HA_CALL_TIMEOUT_S` (default 4 s, was 6 s) and runs the whole turn under
  `ZOE_HA_TURN_BUDGET_S` (default 9 s, `resolve_smart_home_bounded`). A timed-out command is spoken as "taking longer than usual, so I
  can't tell yet whether it changed" - never "done", never a proven failure. The success check is unchanged (the bridge acknowledges).
- **Window bar + media skip:** see `voice-verified-session.md` section 3b.
- **Per-speaker panel sessions (`ZOE_VOICE_SESSION_PER_SPEAKER`, default off):** one conversation per speaker instead of per panel, chosen after the speaker is final; the wake warm never creates or extends a session. See `voice-speaker-sessions.md` (replay sequence A, A, B, A before turning on).

## Talking to a human — early acknowledgements, late speaker claim, heard-only history, "Sorry?" (2026-12-05, flag-dark)

Owner-approved 2026-12-05 from the turn-taking deep dive (123 live panel turns 11-15..12-05: speech end to first offered
sound p50 2.73 s / p90 5.78 s; 53 of 60 brain turns silent for ~4 s). The panel half (`SPEAKER_ID_ASYNC`, `VAD_TAIL_AB`,
`FOLLOW_UP_HANDOFF`, `VOICE_PLAYED_REPORT`, `BARGE_SEED_HARD_STOP`) is in voice-feel-switch-on.md. Every zoe-data flag
below defaults OFF and is read per call (a `zoe-data` restart is NOT needed to flip them, but the env lives in the unit's
environment file, so in practice set + restart).

| Flag | What it does |
|---|---|
| `ZOE_ACK_CACHED` (+ `ZOE_ACK_CACHE_DIR`, `ZOE_ACK_MIN_WAIT_S` 1.2) | Renders every spacer / tool-ack / chat-starter / repair line ONCE with the live Kokoro voice (`voice_ack_bank`: memory + `~/.zoe/voice-ack-cache`, keyed by voice + text; a voice change re-renders the bank in the background). On a brain turn, right after routing and BEFORE the context is built, `SpacerTurn.early_ack` decides: tool-class domains (with the existing `ZOE_FIRST_SOUND_TOOL_ACK`, same pools + corroboration) speak a cached line when the predicted wait passes 1.2 s. The line goes out as its own chunk (`provider=ack-cache`, `kind=tool_ack`); the reply's audio follows on the same stream. A bank miss never synthesizes inline: silent turn, render in the background. |
| `ZOE_ACK_CHAT` (+ `ZOE_ACK_CHAT_MIN_WAIT_S` 2.0) | Owner-approved: chat turns too, when the predicted wait passes 2.0 s and the turn is not a disclosure (`voice_spacer.is_disclosure`: the restraint classes + the first-person-feeling shape). Pools: `spacer.families.chat_question` when the words ask something, else `chat` ("Mm.", "Oh, okay." - never "Good question." after a statement). Non-committal, so the reply cannot contradict it. |
| `ZOE_SPEAKER_LATE_CLAIM` (+ `_WAIT_S` 2.0) | Accepts a claim that follows its turn (`POST /api/voice/turn_stream/speaker`, `voice_turn_mailbox`). The turn waits for it right after STT - before the window speaker gate and before voice_command's claim / scope / PIN / permission gates - while a wake turn's router runs in parallel (handed over, never twice). No claim within the wait = `speaker: {verified: false}`: an unverified voice (a window turn is dropped, a wake turn is a guest). Turn on BEFORE the panel's `SPEAKER_ID_ASYNC`. |
| `ZOE_VOICE_SAVE_HEARD` (+ `_WAIT_S` 4.0) | The reply's history row (and the memory passes) keep only the chunks the panel reports as fully played (`POST /api/voice/turn_stream/played`). The save waits for the report at most the audio the panel has not played yet (+0.3 s) - a reply that plays to its end sends no report and is saved whole as it ends; a barged one waits up to 4 s. No report = today's behaviour. |
| `ZOE_STT_EMPTY_REPAIR` (+ `_COOLDOWN_S` 30) | A wake turn whose recording closed on real speech (`empty_repair_ok` from the panel) but came back empty from STT hears a short pre-rendered "Sorry?" line (`spacer.repair`) instead of the chime; the panel then opens its follow-up window. One per 30 s per panel; no-speech wakes keep the chime. |
| `ZOE_UNCLEAR_TURN_NOTE_FOLLOWUP` | The hearing note (`unclear_turn`) also on follow-up / conversation window turns (a follow-up variant of the block), except after a reply that asked a question. |

**The wait predictor** (`voice_spacer.predict_wait_s`): base 1.8 s when the brain prefix is warm (a brain dispatch on the
panel < 30 s ago, or a wake prewarm < 15 s ago), else 2.6 s; +1.0 s for a tool-class domain; +0.2 s for >= 40 characters;
+0.6 s first-sentence synthesis; a fast lane (identity / recall-floor) is 1.1 s. Measured against the 72 live brain turns
with VOICE TIMING + ROUTER_SHADOW rows (`scripts/perf/ack_wait_predictor_eval.py`): at 1.2 s, 72 of 72 agree (every brain
turn's content came later than 1.2 s); at 2.0 s, 63 of 72 agree (88 %): 63 slow and acknowledged, 0 slow and silent, 9
acknowledged turns whose content arrived 1.5-2.0 s after the slot (an ack followed closely by the answer, not a wrong one). Brain TTFT p10 is
1.3 s, so the predictor's real job is keeping acks off the fast lanes. Live accuracy: `ACK skip ... predicted_wait_ms=`
and `FIRST_SOUND early_ack ... predicted_wait_ms= turn=` join the `VOICE TIMING turn=` row.

**Expected effect** (deep dive simulation over the 123 turns): cached ack on brain turns, first sound p50 2.73 -> 1.54 s,
p90 5.78 -> 2.99 s, share under 1.5 s 13 % -> 49 % (first SOUND; first content is still brain TTFT-bound). Speaker id off
the critical path: p50 2.73 -> 2.55 s. Both: ~1.4 s p50.

**B1.1 speculative turn (`ZOE_SPECULATIVE_TURN`)**, verified for the one-week trial: a cancelled speculative start now also
leaves nothing on the panel SCREEN - the prefix transcript push is deferred like the history rows (`_spawn_bg` under the
gate) and the per-sentence `voice:responding` text and the answer card wait for the verdict (`await_commit("ui:answer_card")`;
dropped on cancel, `voice:done` still sent). Writes, history rows, memory passes, intent dispatches and audio were already
held. Residual, unchanged and documented in docs/architecture/b1-speculative-turn-start.md: the brain's own session may keep
the prefix user message when a speculative call is cancelled mid-generation (a sidecar-side fix).

**STT snap trial counters**: `zoe_voice_stt_snap_count{reason,safety,mode}`, an in-memory counter incremented once per decision
(no log line on the turn path), so the shadow week has its denominator (eligible turns by reason), not only the snapped rows.
