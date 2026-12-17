---
type: Reference
title: Per-speaker panel voice sessions - one conversation per speaker, not per panel
description: Why a second voice at the kitchen panel continued the first person's conversation, and the flag-dark fix - conversation slots keyed by verified member, named guest or one shared unknown slot, chosen once the speaker is final, with a separate words-free "household just-now" item for the coreference resolver.
tags: [voice-path, privacy, speaker-id, zoe-data, flag-dark]
timestamp: 2026-11-28T00:00:00+08:00
---

# Per-speaker panel voice sessions (`voice_speaker_sessions.py`)

Flag: `ZOE_VOICE_SESSION_PER_SPEAKER` (default **off** = main, byte for byte). Not on anywhere. Replay-gate before turning on
(see *Replay gate* below).

## The fault

`routers/voice_tts._VOICE_SESSIONS` keeps ONE conversation per panel for five minutes. A different voice inside that window
continues the first person's session: their history (the sidecar and `chat_messages` are keyed on the session id), their
"it / that" context, their Skybridge follow-up context. The wake warm also created and extended that session, so a wake word
with no utterance kept a conversation alive.

## The rule (flag on)

A panel holds up to `MAX_SLOTS` (4) conversations, least recently used evicted. The slot is chosen in `voice_command` only
after the speaker is final (the claim, the voice-session decision, the PIN, the named-guest override), once per turn; a turn
never migrates.

| key | who | idle |
|---|---|---|
| `m:<member>` | a member the server accepts for this turn: accepted claim, voice session, a fresh PIN with no verdict, the PIN replay, the member's own signed-in session. Children are members. | `MEMBER_RESUME_S` (5 min from THEIR OWN last utterance) |
| `g:<person>` | a named guest | same |
| `u:<member>` | a voice the gate did not confirm (or whose scope was withheld) on a turn the existing attribution rules still file under a member (a fresh PIN). Never the member's `m:` slot, never the shared slot. | `UNKNOWN_IDLE_S` (2 min) |
| `anon` | everything else: one shared slot per panel | `UNKNOWN_IDLE_S` (2 min) |

- Session ids keep the `voice-panel-<panel>-<hex>` shape. The key is in memory only: never in an id, never logged.
- An explicit payload `session_id` still wins and the turn is not keyed at all (it uses the panel-level context, as on main).
  The exception is the internal PIN replay of a session this store minted: it is re-keyed to the PIN member's slot.
- **The clock**: only `commit` (a committed utterance in `voice_command`, after the window drop, which happens in the /turn
  routes before the hand-over) writes a slot's `last_at`, and only its own slot's. `peek` and `reserve` write no clock and
  create no slot. The wake warm reserves: the likely speaker's live session, else an id held 30 s that only the same key's
  next commit adopts.
- **Speculative turns** (`ZOE_SPECULATIVE_TURN`, not live): an unverified voice waits for the commit before a slot is chosen;
  a member / named guest runs on a reserved id that is committed only when the turn is.
- **Bridge**: `voice_session_bridge.note_rollover` chains a slot's new session to that slot's old one only.
- **Forget**: `forget_redact.clear_turn_caches` and `forget_session.note_forget` call `drop_member`: the member's `m:` and
  `u:` slots go whole, on every panel.

## Two contexts

- **Per slot**: the `ConversationContext` ("it / that") and the Skybridge follow-up context.
- **Per panel, "household just-now"** (`HouseholdNow`): the intent class and a few structured slots of the last allowlisted
  household action, for `HOUSEHOLD_NOW_S` (120 s). No words, no speaker. Allowlist: lights (`smart_home`), `set_volume`,
  music, a timer, an item on the household shopping list (a named or personal list is not household). It is read by
  `TurnContext.resolve_coreference` only, as a fallback after the speaker's own context, and may resolve only to the
  allowlisted result classes. `TurnContext.last_text` / `last_intent` (what the intent classifier is told about "the
  previous turn") are the speaker's own; the item is exposed to nothing else, so it cannot reach the brain prompt.
- Follows the code: the resolver has no timer follow-up (it tests `timer_set`; the intent is `timer_create`), so "cancel the
  timer" is not a coreference case for anyone. A timer is still kept as a household item so a resolver branch added later
  works for the household without a change here.

## Owner decisions pending

The defaults are the design's recommended answers, each a named constant in the module:

1. Unknown voices share one conversation per panel, with a 2-minute idle (`UNKNOWN_VOICES_SHARE_ONE_SLOT`, `UNKNOWN_IDLE_S`).
2. Anyone may act on an allowlisted household just-now item within 2 minutes; Zoe never says who set it (`HOUSEHOLD_NOW_S`).
3. A member may resume their own thread within 5 minutes of their own last utterance (`MEMBER_RESUME_S`).

## Not covered

- `turn_continuation` (a bare "what else?" follows the panel's previous ROUTE) and `named_guest_learning.observe` are still
  keyed by panel. They hold a route name / an embedding, no words.
- `_PENDING_VOICE_IDENT` (the turn awaiting a PIN) and `_INTRO_STATE` are per panel. Pending confirmations are per panel but
  already answer only to the asking speaker.
- The in-process "it / that" context (main's per-panel one and the per-slot one here) is not a store in the forget-reach
  inventory (`forget_reach.py`). With the flag on a forget does drop the member's slots; the inventory entry is still owed.

## Replay gate

Run `voice_regression_probe.py` under the harness lock with a speaker sequence **A, A, B, A** on one panel, flag off and on.
Pass: same-speaker turn 2 `first_prompt_n` unchanged; A-after-B no worse than flag off; `pre_brain_ms` p50 / p90 within noise
of the 2026-11-28 baseline (163 / 581 ms); said-vs-did unchanged.

Tests: `services/zoe-data/tests/test_voice_speaker_sessions.py`.
