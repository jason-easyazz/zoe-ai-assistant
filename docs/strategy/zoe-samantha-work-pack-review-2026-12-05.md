---
type: research-review
audience: Jason + every agent
date: 2026-12-05
---
# Review of the Samantha / Muse work pack and its addendum and research docs (5 December 2026)

A second set of eyes on Zoe (Muse) wrote the work pack, an addendum on open pull requests and three research docs in this
folder. This page records what was checked against the code and the live box on 2026-12-05, what was taken into the roadmap,
and what does not hold. Where this page and those docs disagree, this page is the checked version.

## Taken into the roadmap (owner yes, 2026-12-05)

- **Zoe knows herself and you, on every turn** (roadmap Next 1; work pack item 3): the self-model's existing block now goes to
  the brain behind `ZOE_CAPABILITY_BLOCK` (#2795); open promises and an adults-only mood line join the nightly now card (#2796).
- **She learns from "that's wrong"** (Next 2; item 11) and **the repeat-call breaker, wired in** (Next 3; item 4).
- **Land what is built** (Now 3): the addendum's main finding holds. Sixteen drafts of 2026-11-28 (#2743 to #2759) sit on a
  week-old base and are real, flag-off work; its landing order (instruments and fencing, then voice honesty, then memory with
  #2766 before #2757, then home / panel / night) is the order to land them in.
- **Design input kept for later items:** a one-time approval bound to the exact words asked and checked by code, never a model
  (the approval record, item 2, on top of #2741); a vault the model never sees secrets from (an acceptance test for the credential
  broker); an hourly daytime check that stays silent unless there is something to offer through the pull queue (the owner's
  "think ahead" decision; nothing is spoken first); skill learning with panel approval, never auto-promoted (the owner's skills
  decision).

## Checked and does not hold (or is already done)

| Claim | Checked state on 2026-12-05 |
|---|---|
| Voice sessions, enrolment offers and face recognition are off; run a speaker-ID shadow week | all three are switched on live; speaker ID runs on a ResNet34 model (the ECAPA suggestion, C5, is superseded) |
| Expressive voice is off | switched on live |
| "Make failure loud" fixes are open / draft (#2457, #2458, #2459, #2462) | all merged |
| The brain's `--cache-ram` 512 is not applied | applied live |
| Routines need a design note first | built and merged (switched off) |
| The user-model block is still to build | built and live (`ZOE_USER_MODEL_BLOCK`): the nightly user-model card reaches the brain |
| `zoe_capability_profile` is only a plan | it exists in code, as the self-improvement pipeline's contract; the runtime "what I can do" list is the self-model |
| The voice path hardcodes STT confidence 1.0 | only a confirmed "yes" carries 1.0; a mishearing-correction step (STT snap) exists in shadow; a real STT confidence score does not |
| Tools are picked from the last user message only | that is the non-default mode; the default keeps tools across the conversation |
| 9 proactive triggers; soul + 9 doctrines | 7 to 8 triggers; 12 doctrines |
| Pin Flue at 2.1.1 | already pinned at exactly 2.1.1 |
| Adopt openWakeWord on the panel | the panel already uses it |
| Adopt Smart Turn v3.2 | already vendored (the LiveKit lane); bringing it to the panel is the open part |
| Tiered memory on sqlite-vec (C3) | not adopted: Zoe's own memory store won the 2026-10 bake-off and was kept |
| EmbeddingGemma 2 as the recall embedder (A3) | a lab comparison at most: changing the embedder re-indexes every memory |
| Qwen3.5-4B (B1) | Gemma is a fixed model; a parity eval is harmless but low value |
| The roadmap's Now / Next numbering | the roadmap was rewritten on 2026-12-01 (#2772); the pack cites the older numbering |

## Not changed

The rules the pack repeats stand: no unprompted speech without the owner's written decision (VISION principle 10; the owner
has since allowed the doorbell as an exception, 2026-11-30), the three fixed models, no auto-sent email, no training on the
household's data, no ambient capture without speaker ID and consent, nothing installed from Nod, n8n, Hermes Agent, OpenClaw or
OpenMausBot (patterns only).
