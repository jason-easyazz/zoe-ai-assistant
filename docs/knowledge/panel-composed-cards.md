---
type: Reference
title: A composed card on the panel when no built screen exists (ZOE_PANEL_COMPOSE, flag-dark)
description: The order built screen, composed card, text; the deterministic pre-check; where composing runs and what it costs the voice brain's one slot (measured); the panel_card frame; the page rules for a late card; bounds for 1280x720; how to check it on the panel over CDP; follow-ups.
tags: [touch-ui, voice-path, generative-ui, zoe-data, brain-slot, flag-dark]
timestamp: 2026-11-28T00:00:00+08:00
---

# A composed card on the panel (`panel_compose.py`, `js/touch-composed-card.js`)

Owner (2026-11-28): "I don't want to retire our own cards, but I want zoe to be able to create and display information
requested dynamically for scenarios we haven't built interfaces for." This is Phase 2 of
[the Ask-card plan](../architecture/ask-card-conversation-plan.md) for the VOICE path. Default off.

## 1. The order

Decided in code (`panel_compose.decide`), never by a model:

1. **Built first.** The router sent the turn to a built domain, a fast tier answered it, or the brain started a tool
   that changes something: no composed card. Nothing about a hand-built screen changes.
2. **Composed second.** A brain answer on the chat lane that would otherwise be text on the Ask surface, and only when
   the pre-check `structure(heard, reply)` finds a shape: step words leading two or more sentences, two or more clock
   times, a choice ("or", "vs") answered with numbers, a list of three or more short items, two to four numbers with units.
3. **Text last.** Chit-chat and prose (`plain`), a reply that is only a question (`clarifying`), a one-word transcript
   or the turn-failed phrase (`unclear`), and anything `restraint.classify` puts in a sensitive class while the turn has
   no verified member (`private`; a lexicon that cannot be read counts as private). Every failure is text too.

The card is drawn from the answer text that is already on the screen for that turn, so it shows nothing the text did not.

## 2. Where composing runs

`ZOE_PANEL_COMPOSE` (and, for `model`, `ZOE_PANEL_COMPOSE_URL`):

| value | composer | cost to the voice brain |
|---|---|---|
| `off` (default) | none | none: no task, no frame, no state |
| `local` | `compose_local`: the reply's own words rearranged into catalogue primitives, in process | none (no model call) |
| `model` | `ui_compose.compose_card(may_decline=True, base_url=ZOE_PANEL_COMPOSE_URL)`, after the pre-check | none, by construction: see below |

**`model` never runs on the voice brain.** `panel_compose.endpoint()` returns no composer when
`ZOE_PANEL_COMPOSE_URL` is unset (`no_endpoint`: no task, the text stays) or when it names a server on the voice
turn's path (`voice_brain`): the host and port of `GEMMA_SERVER_URL`, `ZOE_BRAIN_BASE_URL`, `ZOE_LLAMA_URL`,
`LLAMA_SERVER_URL`, `ZOE_ROUTER_SIDECAR_URL`, plus the fixed `127.0.0.1:11434` and `:11436` whatever those say,
loopback names folded together; an unreadable URL is refused too. The check runs in `offer` and again in `_compose`
right before the call. `ZOE_PANEL_COMPOSE=brain` (an earlier draft's value) is no longer a mode and reads as `off`.
Desktop chat's `ZOE_COMPOSE_UI` composer is unchanged (it still posts to `GEMMA_SERVER_URL`; see follow-up 7).

**Composing on the voice brain evicts the conversation.** The brain has one slot (`--parallel 1`). The composer's
request has a different system prompt, so it does not extend the conversation's prompt: llama-server saves the
conversation to the host cache and loads the composer. `ui_compose.py` posts straight to `GEMMA_SERVER_URL` with no
slot logic (that is also true of desktop chat today, and of the panel's tapped ask, whose composed card `home.html`
throws away). `brain_slot_guard` exists to stop exactly this for 180 s after a turn, which is when a card is wanted,
so a composer that obeyed the guard would arrive minutes late and one that ignores it pays the eviction.

Measured on the live brain, 2026-11-28 21:53, idle box, under the voice-harness lock (a stand-in 2,439-token
conversation prompt with invented text; llama-server's own `timings`):

| step | new prompt tokens | reused | prompt time | wall |
|---|---|---|---|---|
| conversation turn 2, nothing in between (control) | 34 | 2,405 | 0.11 s | 0.34 s |
| one compose call (steps card, 210 tokens out) | 626 | 4 | 0.87 s | **4.95 s** |
| a second compose call (comparison, 625 tokens out) | 51 | 588 | 0.12 s | **12.13 s** |
| conversation turn 2 after a compose, change at the tail | 34 | 2,405 | 0.10 s | 0.34 s |
| conversation turn 2 after a compose, change deep in the prompt | 2,439 | **0** | 3.42 s | 3.67 s |
| the same deep change with no compose in between (control) | 854 | 1,585 | 1.28 s | 1.51 s |

Reading: the composer holds the slot for 5 to 12 s per card (a turn that starts meanwhile queues behind it). A next
turn that only appends is restored from the host cache for free, but one whose prompt changed deeper than the last
~512 positions re-prefills everything: +2.2 s here at 2.4k tokens, more at the live 3.2k to 4.4k. The slot-guard
record measured that kind of change on about half of the live voice turns. At the default 4 s budget a brain card
would usually time out anyway; a model composer needs `ZOE_PANEL_COMPOSE_BUDGET_S` of 12 or more at that speed.

**So model composing needs a server of its own, and where is an owner decision.** Candidates (estimates, not measured):

- *A second llama-server process for the composer* (same E4B weights, `--parallel 1`, small context ~2k): about 3 GB
  more resident memory on a 15.6 GB box that already holds the brain, Kokoro (~2.3 GB) and the router sidecar, and
  it competes with the voice brain for the GPU while a card decodes (5 to 12 s of decode, right after a turn, which
  is when the next turn tends to come). Lowest latency of the options; the memory is the hard part (the 2026-07-16
  OOM of the live brain was memory pressure).
- *A second slot on the voice brain's server* (`--parallel 2` with a pinned slot id, the
  [brain-slot-isolation](../research/brain-slot-isolation-2026-10-29.md) lab item): no second copy of the weights,
  only a second KV cache (the context is split per slot, so the conversation's slot shrinks unless `-c` grows), and
  decode still shares the GPU. A server on the voice path is refused by `endpoint()`, so this option needs that rule
  relaxed for one named slot, deliberately; it is not reachable by setting the URL alone.
- *The night/agent lane* (the 12B or the agent runner): no daytime cost, but a card is wanted within seconds of the
  answer, so this only fits a templated or pre-composed card (for example a layout learned overnight and filled in
  code by day), not a live compose.
- *No model* (`local` today, and the templated tier of follow-up 1): no cost at all; shows only what was said.

Whatever runs it, a compose is cancelled the moment the panel's next turn starts (`note_turn`).

## 3. Never on the critical path

`voice_tts.voice_command` touches the feature in two places: `note_turn(panel_id, turn_key)` when a turn starts, and
`offer(...)` after `_finish_panel_screen` on the streamed happy path, when every sentence has been synthesized and
`voice:done` has been sent. `offer` runs the pure gate and creates one task. The compose step has a hard budget
(`ZOE_PANEL_COMPOSE_BUDGET_S`, 4.0 s). Timeout, a decline, an invalid tree, a tree over the panel bounds, an
undelivered frame: the text simply stays. A barge-in or a failed turn is never offered.

## 4. The frame

One new push frame, on the panel's own channel only (`voice_session.send_to_panel`, never the `all` fallback):

```
panel_card  {"panel_id": "...", "turn": "<turn key>", "engine": "local"|"model", "tree": {catalogue tree}}
```

One existing frame gains one key, with the flag ON only: each answer sentence's `voice:responding` carries
`"turn": "<turn key>"` (the same key as the card; the spoken filler `processing_ack` frame does not). Everything else in
every existing frame is unchanged (`test_flag_on_adds_one_late_card_and_names_the_turn_on_answer_frames` compares the
full frames byte for byte with that key included). It cannot live on `panel_card` alone: the page has to know which
server turn the answer ON SCREEN belongs to, and only the answer frames carry that answer, so without it a delayed card
from an older turn could land over a newer answer (`B2b` / `NC22` in `test_touch_composed_card.js`). With the flag off
a streamed turn sends exactly what it sends on main (`test_flag_off_sends_exactly_todays_frames`). A card whose turn
is no longer the panel's newest is dropped on the server, and again on the page.

## 5. The page

`js/touch-ui-executor.js` relays `panel_card` as `zoe:panel-card` only when the frame names this panel.
`ZoeEstateVoice.card(d)` in `touch/home.html`:

- draws only over the answer text of the SAME turn (`_ansTurn === _turnSeq`; a new transcript moves the turn on), and
  only when the card's `turn` is the one the answer's `voice:responding` named (`_ansKey`);
- never calls `show()`: a panel on the night clock, the home screen or any other screen is left alone;
- a card that arrives inside the 1.2 s the estate defers a chat answer waits for that answer, and dies with its turn;
- an undrawable card leaves the text untouched and says nothing; the next answer removes the card.

`js/touch-composed-card.js` re-checks the whole tree (one bad node rejects the card), builds DOM with `textContent`
only, takes ink and surfaces from the estate's tokens, and has a fixed 430 px height with no inner scroll. A button
(at most two) only hands its phrase to the estate's own ask path; rows are not tappable. It does not use
`touch/js/zoe-compose.js`, which builds markup strings for desktop chat.

Bounds (server `fit_panel` and the page, pinned equal): 28 nodes, depth 4, 8 rows, 3 options, 4 stats, 2 buttons,
160 characters a field, 320 a text block, 900 in all, 80 a spoken phrase.

## 6. Checking it on the panel (coordinator, over CDP)

Not yet looked at on the real 1280x720 panel. With the page open on the Ask surface showing an answer:

```js
// 1. draws a card over the current answer (returns true)
ZoeEstateVoice.transcript('how do i fold a paper womble'); ZoeEstateVoice.thinking();
ZoeEstateVoice.responding('First, crease the sheet in half. Then tuck the tail under.'); ZoeEstateVoice.done(null);
setTimeout(() => console.log(ZoeEstateVoice.card({tree: {component:'Stack', tone:'cool', children:[
  {component:'Text', role:'kicker', text:'How do i fold a paper womble'},
  {component:'Steps', children:[{component:'Step', title:'Crease the sheet in half'}, {component:'Step', title:'Tuck the tail under'}]}]}})), 1400);
// 2. from the home screen or the night clock it must return false and the screen must not change
ZoeEstateVoice.card({tree: {component:'Stack', children:[{component:'Text', text:'x'}]}})
```

Look at: eight rows inside the card without clipping, the Compare columns, the card clear of the dock and the Talk
button, the drift home still firing. Then set `ZOE_PANEL_COMPOSE=local` and ask something with steps or a list.

## 7. Follow-ups (not built here)

1. A TEMPLATED tier between built screens and composed cards: a skill declares a card tree with bindings to its tool
   result, filled in code with no model call. Probably the better answer for most "no built screen" cases, and the
   only way a tool turn that changes something should get a card.
2. New bounded primitives: Table (4x6), Chart (bar/line as inline SVG, 12 points), Timeline, Countdown from an
   absolute `endsAt` ticking in the page, Fields, Callout, DidRow (target, new state, ok or failed, undo phrase).
3. Live cards: surface id = turn id, bound props, a data-update frame.
4. "What is on screen" in the next turn's context.
5. A second factor (the owner's phone present) before a private composed card.
6. Choose where model composing runs (section 2) and set `ZOE_PANEL_COMPOSE_URL`.
7. Desktop: `ui_compose` still posts to the brain with no slot logic, and the panel's tapped ask (`/api/chat/`) still
   pays for a composed card the estate discards. The dead compose voice-budget line (a flag with no reader) is still in the live `.env`.
8. The local composer's word lists are English only.
