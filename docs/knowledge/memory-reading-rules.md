---
type: Reference
title: Memory reading rules - what a memory or self-review prompt must never conclude, and what memory must never keep
description: The shared reading rules every prompt that turns conversation into memory or self-knowledge carries (memory_extraction_rules.py), the list of those prompts, the secret refusals at the write boundary (cards in every separator form, JWTs, URLs with passwords), forget taking a fact's earlier versions, and the privacy probes between members. Tests and their negative controls.
tags: [memory, prompts, privacy, forget, secrets, self-review]
timestamp: 2026-11-28T12:00:00Z
---

# Memory reading rules

Compared against a reference personal-agent memory writer and an after-turn reviewer (fleet survey, 2026-11-28).

## The rules (`services/zoe-data/memory_extraction_rules.py`, one source)

- A question or a what-if never confirms a fact. A plan is not something that happened. Owning something is not buying it.
- The day something was said is not the day it happened. A one-off exception does not replace a lasting fact.
- Never infer a trait or a mood from one remark. A one-off request is not a standing preference unless they said "always" or
  "from now on".
- Self-review only: never record that a tool or ability does not work, an outage or environment failure, or a failed attempt
  written up as the way to do something (such notes harden into refusals).

## The prompts that carry them

| prompt | file | rules |
|---|---|---|
| per-turn digest, nightly digest, idle consolidation (one template family) | `memory_digest.py` `_shared_rules` | all fact rules |
| emotional moments | `memory_digest.py` `_EMOTIONAL_EXTRACTION_PROMPT` | question, plan, report date, mood |
| person facts (both variants) | `person_extractor_llm.py` `_rules` | all fact rules |
| retirement judge (`distill_turn`) | `memory_retire.py` `judge_prompt` | adds "a one-off exception" to its answer-0 list |
| night mind moments | `night_mind.py` `MOMENTS_USER` | question, plan, mood |
| conversation notes | `conversation_notes.py` `NOTE_USER` | mood, plan, question, standing preference |
| pendant day review | `omi_day_review.py` `USER` | all fact rules |
| weekly portrait | `user_portrait.py` `PORTRAIT_SYNTHESIS_PROMPT` | mood (a pattern needs more than one remark), standing preference, plan |
| self review | `self_review.py` `_SYSTEM` | self-review rule |
| struggle proposals | `struggle_proposals.py` `messages_for` | self-review rule |

`night_extract.py` is a GLiNER pass with no prompt. Pinned by `tests/test_memory_extraction_rules.py` (each rule present and before
the data the model reads).

## Write-boundary refusals (`memory_service._scrub_pii`)

A card is a network's first digit (2-6) and Luhn, also inside a longer run of digit groups ("Ref 7 ...", a trailing expiry). A JWT
split by line breaks and a `scheme://user:password@host` URL are refused. Luhn-valid order numbers that start with 0, 1, 7, 8 or 9
are kept. Pinned by `tests/test_memory_secret_refusals.py`.

## Never learned, and forgotten with its history

`tests/test_memory_never_learn_guards.py`: Zoe has no per-member memory switch; "off the record" is the equivalent and every
transcript reader skips the marked rows. A row forget (screen, voice "forget it", guardian) also takes the row's superseded earlier
versions (`provenance_answers.earlier_versions`), followed only through the owner's own scoped listing - a link naming another
member's row is never read. "scratch that" is a retraction. A fenced forwarded message or pendant transcript
is never mined as the member's own words.

## Privacy probes

`tests/test_memory_privacy_probes.py`: a private fact for member A asked for by member B, a child, a named guest, an unknown voice
and the guest sentinel, on the spoken and chat summaries, the recall packet, search, history, the memories screen and the card;
the reverse, a household-shared fact, and a forgotten fact - every forgotten-fact case a before/after pair on one read (other
identities with the per-member wall taken down, so only the forget can hide it).
