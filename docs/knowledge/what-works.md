---
type: scorecard
title: What works in the house
description: One line per thing a person would notice, each with how far it has really got (merged, on, replayed) and the date of the evidence, plus the measured voice-feel baseline.
audience: owner + all agents
updated: 2026-12-06
timestamp: 2026-12-06T00:00:00+08:00
---
# What works in the house

One line per thing a person would notice. Every claim says how far it has really got, with a date:

- **Merged**: the change is on main.
- **On**: it is switched on in the live services (a flag set, or no flag).
- **Replayed**: proven on the real voice path with recorded speech (the voice replay probe, or a named bench).
- **Observed**: seen working on the kitchen panel in real use (panel `FIRST_SOUND` / turn logs, or a person's ear test).

A level is only claimed with evidence; "not yet" is a normal answer. A pass at one level never stands in for another
(the household harness, a real-model replay and the panel each catch different failures). Update a line when its state
changes; keep the date of the evidence, not of the edit. Ideas live in [IDEAS.md](../IDEAS.md), the order of work in
[ROADMAP.md](../ROADMAP.md), deferred findings in the follow-ups register.

## How it feels now (the numbers a person feels)

| Measure | Value | Evidence (date) |
|---|---|---|
| End of speech to Zoe's first sound | p50 2.73 s, p90 5.78 s (n=123) | panel `FIRST_SOUND`, 2026-11-15 to 12-05 |
| End of speech to first useful words, brain turns | p50 3.84 s, p90 7.70 s (n=60) | same |
| Speech detected within 1.5 s after the turn closed (a cut-off proxy) | 9.2 % (27 % when they hesitated) | panel turns, still talking 1.5 s after close, same window |
| Spoken reply length, brain turns | p50 6.6 s; 31 of 123 over 8 s | same |
| Brain turns that re-read 1,000+ prompt tokens | 24 % (54 % re-read 200+) | brain journal joined to voice turns, 11-17 to 12-04 |

Both first-sound and first-useful-words are tracked: a quick acknowledgement is a response, not an answer. These figures are the BASELINE before the 2026-12-05 changes (#2806 and the b13004 brain): the after-measurement (the same short set, warm and after a restart, acknowledgements excluded from useful audio) is not yet taken.

### After-measurement, 2026-12-06 (level: replayed, not observed)

Voice replay of the 20 pinned clips (the 2026-11-29 baseline set) on main of 2026-12-06 with #2806 and the b13004
brain live, in the landing probe's own environment; 18/18 held their expected outcome (2 clips are empty), VAD pass.
Medians in ms (the probe stores no per-clip timings, so no p90 yet):

| Run | Speech to text | Brain first text | Harness end to end |
|---|---|---|---|
| Baseline, 2026-11-29 | 536 | 1,699 | 1,657 |
| Cold (zoe-data restarted just before) | 672 | 1,424 (-275) | 1,756 (+100) |
| Warm | 535 | 1,637 (-63) | 1,872 (+215) |

Cold first turn: 99 % of the prompt cached, brain first token 492 ms (baseline 514). Reading: brain first text is a
little faster; the harness end-to-end is within run-to-run noise at n=18. The replay stops at text, so it cannot show
the #2806 saving in the panel's first sound; that needs panel turns, and there were none between 12-05 21:45 and
12-06 07:40 (one false wake, no speech). The table at the top stays the baseline until panel turns exist.

## The household journeys (the proof that matters)

| Journey | Harness | Real-model replay | Panel |
|---|---|---|---|
| Interrupt and correct ("No, Friday" mid-answer, answered without a repeat, nothing changed) | not yet | lab pass 2026-12-05 with #2808's seed flag + #2813 (real panel daemon and server code; simulated mic and room): stopped ~0.2 s, "No friday" heard in full, right Friday answer, no rows changed. Main: words lost; seed alone: wrong answer. Open before switch-on: seeds skip the speaker gate; "mm-hm" becomes a turn | not yet |
| Recall a corrected fact the next day (and not for the next speaker; gone after a forget) | not yet | not yet | not yet |
| Set and deliver one reminder: reaches the intended person once, on time, says what it is, and still does after a restart | harness yes, #2759 (2026-12-05) | live box 2026-12-06 (demo member, API path): created 07:40:35 for 07:46, zoe-data restarted 07:40:44, fired 07:46:00 to that member only, once (re-checked 07:49:52); legacy scheduler path (the kernel door timed out at 150 ms and failed open). Spoken delivery at the panel not covered | not yet |
| Switch speakers at the wall | not yet | not yet | not yet |
| Lose the internet and still do the basics | not yet | not yet | not yet |
| Two requests in one sentence ("add milk and what's on tomorrow") | a strict known-fault test on main (second half dropped); fix in progress | not yet | not yet |

## Changes (2026-12-05)

| What a person notices | Merged | On | Replayed | Observed |
|---|---|---|---|---|
| The first sentence no longer waits for the second (~0.5 s on most brain turns) | #2806, 12-05 | yes, 12-05 21:45 (no flag) | voice replay on the PR head, 12-05 | not yet (no panel turns since) |
| The first turn after a restart no longer stalls on safety patterns (~0.5 s) | #2806, 12-05 | yes, 12-05 21:45 | voice replay, 12-05 | not yet |
| Faster brain build (llama.cpp b13004: first token ~12 % sooner, long input ~29 % faster) | #2805, 12-05 | yes, live since 12-05 ~19:40 | not a voice replay (engine + tool benches, 12-05); voice replay 2026-12-06 above: brain first text -63 ms warm, -275 ms cold | not yet |
| The brain answers only on the box itself (not the LAN) | #2800, 12-05 | yes (bound to 127.0.0.1, checked 12-05) | n/a | n/a |
| One transcript line per spoken turn | #2802, 12-05 | not verified | voice replay, 12-05 | not yet |
| "Turn on the air con" reaches the unit, not its feature switches; temperature by voice | #2789, 12-05 | yes (owner: live on merge) | voice replay, 12-05 | not yet |
| Pre-recorded acknowledgements on slow turns, including chat | #2809 open | no | no | no |
| Interrupting keeps your words; history keeps only what you heard | #2808 / #2809 open | no | lab run in progress | no |
| Shorter spoken replies (about 2 sentences, the rest on the card) | #2807 open | no | no | no |
| The first phrase is spoken as soon as it is safe | #2807 open | no | no | no |
| Each adult's brain prompt warmed after restarts | in progress | no | no | no |

## Already working (observed)

| What | Evidence |
|---|---|
| Lists, reminders and notes run on the kernel and are used every day | in daily use since 11-19 / 11-30 (an area being used is NOT the same as the reminder delivery journey above passing: that has its own row and is not yet proven on the panel) |
| A short "one moment" on tool turns | on; fired on 9 of 72 brain turns (11-17 to 12-04), late (~2.5 s) because it is synthesised on the spot |
| Speech-to-text runs while the person is still talking | on; 20 ms median after speech ends (panel, 11-15 to 12-05) |
| Follow-up without the wake word (5 s window) | used more than the wake word: 111 follow-ups vs 92 wakes (same window) |
| Talking over Zoe stops her | stops in ~250-400 ms; but the interrupting words are dropped (2 of 4 interruptions went unanswered, panel 11-15 to 12-05) |
