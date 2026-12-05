---
type: Reference
title: Voice first on the one model slot (2026-11-28) - the brain gate, every caller's class, and where each background job should run instead
description: brain_gate (ZOE_BRAIN_GATE, default off) queues every background call to the 4B behind a person's turn and behind a wake, at the httpx choke point brain_scheduler already owns. Lists every caller with its class, the gate's rules, the log lines, what is not proven without a live measurement, and the follow-up home for each background job with its cost.
tags: [voice, latency, llama-server, slot, brain_gate, brain_slot_guard, brain_scheduler, prefix-cache]
timestamp: 2026-11-28T23:30:00+08:00
---

# Voice first on the one model slot (2026-11-28)

Builds on [brain-slot-isolation-2026-10-29.md](../research/brain-slot-isolation-2026-10-29.md) (a second slot is the
destination, lab-first), [cold-wake-2026-11-02.md](cold-wake-2026-11-02.md) (10 of 12 cold wakes followed helper prompts,
"plus unguarded callers") and [reasoning-scheduler-2026-11-05.md](reasoning-scheduler-2026-11-05.md) (the one choke point).
Nothing here moves a job to another model or process, and no server flag changes.

## What was wrong, as the code has it

- `brain_slot_guard` already does most of a scheduler for the callers that use `run_background`: they wait for a quiet
  conversation, never start under a household turn, and are cancelled when one starts. **Callers that post straight to the
  slot get none of that.** The scheduler's own log (2026-11, label counts only) shows `memory_digest._facts_call` classed
  `idle` and `would_defer` by day about 400 times and `proactive.composer.compose_message` about 40: daytime calls with
  nothing between them and the slot.
- `zoe_core_client._BRAIN_SEM` is not the slot guard it is sometimes taken for: it only bounds how many core-lane (Pi worker)
  turns run at once (2). No background helper ever takes it, so "a helper holds the semaphore while a person waits" cannot
  happen there; the helper holds the SLOT, and nothing ordered the two.

## The gate (`services/zoe-data/brain_gate.py`, `ZOE_BRAIN_GATE`, default off)

One flag. Off is today exactly: `brain_scheduler`'s wrapper sends the request as before, `brain_gate.foreground()` is a no-op
and the wake stamp is read by nobody (pinned against a recording made on an export of `main`).

On, every generation request to the brain port is sorted by its caller label into two classes:

1. **Foreground** (a person's voice or chat turn) never waits in the gate. It is counted while it runs: a Flue turn from
   `brain_slot_guard.turn_started()` to `turn_finished()` (the whole streamed turn, tool rounds included), a core-lane turn by
   `brain_gate.foreground("zoe_core_turn")`, an in-turn httpx call for its own duration.
2. **Background** (everything else) runs one at a time in arrival order and does not START while: another background call
   holds the gate; a foreground turn is in flight; a wake word was heard under 10 s ago (`/api/voice/wake` calls
   `brain_gate.note_wake()`); or the conversation is still hot (the guard's quiet window, for callers the guard does not
   already hold back, for at most `max_defer_s`).
3. A `skip` caller (the card composer, whose chat stream is waiting on it) is refused instead of queued
   (`BrainGateBusy`, an `httpx.HTTPError`: "no card").
4. A running background call is **not** interrupted by the gate. (The guard's existing `run_background` preemption, live
   since 2026-11-03, is unchanged: it cancels the HTTP request and llama-server drops the task.)
5. A background caller's `httpx` timeout starts at the grant: the wait happens before the request reaches the transport.
6. Bounds: a background call starts anyway `2 * max_defer_s` (480 s) after it arrived, one per such window (a leaked turn
   counter cannot park it); a hold older than 300 s is dropped as leaked; a fault in the gate fails open.
7. An unclassified label is never foreground and never queued: it passes through as today and logs
   `BRAIN_GATE_UNCLASSIFIED` once. CI fails until every call site is classified (`tests/test_brain_gate.py`).

Log lines (labels and numbers only):

```
BRAIN_GATE_FG_WAIT code=<behind_background|background_cancelled> fg=<label> behind=<label> waited_ms=<n> held_ms=<n> n=<n>
BRAIN_GATE_BG label=<label> released=<after_background|after_foreground|after_wake|after_quiet|ceiling|skipped> blocked_by=<...> waited_ms=<n>
```

`BRAIN_GATE_FG_WAIT` is written once per background hold that a person arrived behind, when that hold ends. `waited_ms` is
an upper bound (first arrival to release; the turn's own preparation overlaps it).

## Every caller, and its class

| caller (label) | class | reaches the slot | today |
|---|---|---|---|
| `flue_turn` (a person's turn, Flue lane) | foreground | sidecar; guard bracket | brackets the guard |
| `wake_prewarm` (the wake's prefix warm) | foreground | sidecar; guard bracket, `keeper=False` | same |
| `zoe_core_turn` (a person's turn, core lane) | foreground | Pi worker; `brain_gate.foreground()` | `_BRAIN_SEM` only |
| `zoe_agent._context_enhance`, `._llm_call`, `.run_zoe_agent_streaming` | foreground | httpx | unordered |
| `nlu_extractor._call_with_tool` | foreground | httpx | unordered |
| `intent_classifier_llm.classify_intent_with_context` | foreground | httpx | unordered |
| any label declared `turn:...` (`turn:portrait_refresh`, `turn:compose_message`) | foreground | httpx | unordered |
| `person_extractor_llm` | background | httpx via `run_background` | guard |
| `turn_digest` | background | httpx via `run_background` | guard |
| `latent_intent_detector` | background | httpx via `run_background` | guard |
| `structural_reader`, `structural_verifier` | background | httpx via `run_background` | guard |
| `quote_retire_judge` | background | httpx via `run_background` | guard |
| `conversation_notes` | background | httpx via `run_background` | guard |
| `memory_digest._facts_call`, `._emotional_call`, `._is_contradiction`, `._extract_concept_tags`, `._synthesis_pass`, `._extract_open_loops` | background | httpx | **nothing** |
| `user_portrait._call_llm_for_portrait` | background | httpx | **nothing** |
| `contact_backfill._llm_extract_people` | background | httpx | **nothing** |
| `proactive.composer.compose_message` (not in a turn) | background | httpx | **nothing** |
| `ui_compose.compose_card` | background, `skip` | httpx | **nothing** |
| `night_mind._complete`, `omi_day_review._complete`, `omi_repass_clean.call` | background | httpx (night model on the brain port) | **nothing** |
| `prefix_keeper` (idle prefix re-warm) | background | sidecar; declines while `brain_gate.must_wait()` | declines while hot |

`brain_scheduler` classes the card composer as `turn` (for its day/night count). For the slot it is background: the answer has
already streamed when the card is composed.

## Where each background job should run instead (follow-ups, not done here)

| job | should run on | cost |
|---|---|---|
| `structural_reader`, `structural_verifier` | the night 12B pass | none the product can see: they are shadow measurements (2026-10-29 record, option 3d); two fewer slot users per turn |
| `memory_digest` passes run by day (`_facts_call` is the largest daytime unguarded caller) | the night 12B pass they already belong to; the daytime trigger was not traced here and is the first thing to find | none if the daytime run is unintended; otherwise the facts from it land the next morning instead of the same day |
| `user_portrait._call_llm_for_portrait`, `night_mind`, `omi_*` | the night 12B (already their home); a daytime portrait only by spoken request | none |
| `conversation_notes` | the night 12B (already nightly; the backfill is owner-run) | none |
| `person_extractor_llm`, `turn_digest`, `latent_intent_detector`, `quote_retire_judge` | a second llama-server slot (pinned, slot 1) | +238 MiB of KV, a newer llama.cpp build (busy-pin fix), `--lazy-mode on` to pay for it, a brain-window lab with the isolation gate G1 (2026-10-29 record, sections 3a and 6). Night-only instead costs same-day recall |
| `ui_compose.compose_card` | a second slot; or a grammar-constrained call on the router sidecar after a quality bake-off | second slot as above. Router sidecar: a 270M tool-picker with a 1,024-token context, CPU only; it would need a card fine-tune and a bake-off, and a 700-token card does not fit beside its prompt today |
| `proactive.composer.compose_message` | a second slot; or compose at night for the next day's triggers | second slot as above; night composing loses same-hour context |
| `contact_backfill._llm_extract_people` | a second slot, or the night pass | as above; night means the person waits a day for a button they pressed |
| `prefix_keeper` | stays (it IS the slot's maintenance) and goes away once the conversation has its own slot | none |

## Not proven without a live measurement

- That turning the flag on lowers the cold-wake share or the first-word time. The gate removes one mechanism (an unguarded
  call starting under a wake or a turn, or right after one); how often that mechanism is the cause on this box is not
  measured. After the flag is on: `BRAIN_GATE_FG_WAIT` and `BRAIN_GATE_BG` counts, `FLUE_KV_WARM first_cache_n=0` per day,
  `PANEL_KV_MISS`.
- That 10 s is the right wake grace and that the 45-180 s quiet window is right for the unguarded callers.
- That no classified background call is awaited by a turn through a path not read here (a Flue tool call that reaches
  `memory_digest`, say). Such a call would wait for its own turn to end; the 480 s ceiling bounds it, the log shows it
  (`released=after_foreground` with a long `waited_ms`), and the fix is a `turn:` declaration at that call site.
- The card composer's 5-12 s holds: the gate keeps a card from starting under a turn or a wake; it cannot shorten one that
  has started, and a voice turn that arrives in the middle still waits and still re-prefills.

## Turning it on

`ZOE_BRAIN_GATE=1` in the zoe-data environment, restart zoe-data, then watch the two log lines for a day. Off again is the
same in reverse; there is no state to migrate.
