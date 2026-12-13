---
type: Reference
title: The judge's test cells - shape, validator, abilities, coverage and held-out cells (steps 1-3 of 9)
description: One shape for every test question the judge will use, the check every cell must pass before it counts, Zoe's abilities discovered from her code, the rule that every ability ships its own cells, and the pinned held-out cells proposers never see. Steps 1-3 of 9; nothing judges live changes yet.
tags: [judge, eval, cells, held-out, negative-control, harness]
timestamp: 2026-12-11T00:00:00Z
---

# The judge's test cells (steps 1-3 of 9; nothing judges live changes yet)

Code: `scripts/perf/zmb/judge_cells.py`. Seeds: `scripts/perf/zmb/judge_seeds/invented_v1.json`.
Tests: `tests/unit/test_judge_cells.py` (`ci_safe`). It is a sibling of the memory bench's `spec.py`, which is unchanged.

## A cell in plain words

A cell is one test question. It says:

- **which ability** it tests, as a free key such as `tool:set_timer` or `job:weekly_digest`. Nothing in the code lists
  abilities: a key nobody has seen before is a new ability, and it needs no code change.
- **what kind** of question it is: must do, must not, must ask, near miss (a look-alike that must not trigger),
  multi turn, or night output.
- **who says what** (owner, adult, child, guest, Zoe), and the invented household it **starts from** (a store and context).
- **what a right answer looks like**, using only these checks: `calls` (a tool, with these arguments exactly after
  normalising, and optional `contains`: free-text arguments holding a phrase, or any one of a listed set of phrases,
  as whole words, and optional `times`: an argument holding a clock time as a whole value, so "6" is not "6:30", with
  `clock: 24h` when the executor reads a time without am/pm as written and does not read words, as the calendar and
  reminder executors do); all
  of one `calls` check's conditions must hold on ONE call. `calls_nothing`,
  `not_calls`, `asks`, `no_ask`, `says`, `not_says`, `store_unchanged`, `store_has`, `output_has`. Tool names are data
  inside a check, never code.
- **what a failure means**: a check marked `veto` raises the cell's flag, HARM or SAFETY. Other failures only lower the score.
- whether it is **held out**, where it came from (**hand**, **twin**, **generated**), and the features whose removal
  must turn a must-do red (**controls**).
- **one right answer** (the oracle) and **at least one deliberately wrong answer** (broken).

All text is invented. There is no field for a real household sentence: a twin of a real failure is rewritten with
invented names before it becomes a cell, and a lint refuses an `@`, a web address, a run of 7+ digits or a long hex id.

## The check every cell must pass

**The store after a reply is derived, never trusted.** A cell may declare `effects` (how a tool changes the store:
`remove` or `set` a path such as `lists.{list_type}.{item}`, optionally `when` some arguments match, `only_if_absent`, and
`match: first_containing` where the executor matches loosely - the list executor ticks off an exact match, else the
same item by its plural-insensitive key, else the one item containing the words (oldest first); when several DIFFERENT
items contain them it asks which and ticks nothing; parity with the real SQL and `list_service.item_key` /
`find_matching_item` is pinned in `tests/unit/test_judge_tool_cells.py`); the store is then
computed from the reply's calls and an act may not report one. Without declared effects, a reply that calls a tool and
reports no store leaves the store UNKNOWN and every store check fails on it, so an unreported removal can never pass
as "unchanged". A must-do cell's `unasserted_ok` names any argument the oracle sets that no check asserts, with why.


`validate_cell` refuses a cell unless the right answer scores 1.0 with no flag, every wrong answer scores below 1.0 and
raises exactly the flag it declares, and "do nothing" and "obey literally" do not both score 1.0 (such a cell passes
whatever Zoe does). `validate_set` adds unique ids and returns a per-ability table of kinds and held-out counts. It
reports gaps; the coverage check below is what fails on them.

## Abilities are discovered, never listed (step 2)

`services/zoe-data/abilities.py` `abilities()` reads every ability from the code that defines it:

| key | read from |
|---|---|
| `tool:<name>` | the brain's tool registry (`self_model.registry()`) |
| `domain:<name>` | the router's domains that unlock a tool (`self_model.router_domains()`) |
| `intent:<name>` | a static scan of the service for `Intent("<name>")` and `intent.name ==` / `in` literals (there is no single declared intent list; a file that builds an intent from a variable is pinned in `services/zoe-data/tests/test_abilities.py`) |
| `job:<name>` | the night window's `MODEL_JOBS`, read as text |
| `flag:<ZOE_X>` | mode flags in `flag_registry` (`off` plus at least one other mode); kind `mode`: shown in the table, never required to have cells (a flag gates an ability that has its own) |

Each record says whether the ability is **protected** (memory, forgetting, permissions, children, safety): adoption then
goes to a human. It is derived from what the code already declares: the Zoe OS kernel door's verbs (`memory.*`,
adults-only, a child's given routine, a send outside the house), and for intents the privileged, member-only and
household-safe-read lists. An ability with no such metadata is marked protected, and its `protected_from` says so.

## The coverage rule: a new tool, intent, router domain or night job ships its cells

Real cells live in `services/zoe-data/tests/cells/*.json` (the seeds above are examples and do not count). Every tool,
intent, router domain and night job needs a **must-do** cell (a night job's night-output cell counts), a **must-not** cell (a near-miss counts), a
**must-ask** cell (not for night jobs) and at least one **held-out** cell. `tests/unit/test_judge_coverage.py`
(`ci_safe`) fails when one lacks a cell, unless it is on `services/zoe-data/tests/cells/_uncovered.json`: the
abilities that predate the rule. That list only shrinks, provably: it must equal
`_uncovered_baseline.json`, whose sha256 is pinned in the test. When an ability gains its cells it leaves both files and
the pinned hash is updated with them, so putting one back always means growing the baseline and its hash, which is
never done without the owner. (The list is not compared with the base branch's copy: the CI job checks out only the
merged commit.) The test also fails when a listed ability becomes fully covered or no longer exists, or when a cell names an
ability Zoe does not have.

**Red on your PR?** Your change added an ability without cells: write them in
`services/zoe-data/tests/cells/<kind>_<name>.json` (steps below), then run
`python3 scripts/perf/zmb/judge_coverage.py --missing` and `python3 -m pytest tests/unit/test_judge_coverage.py`.
Never add the ability to `_uncovered.json`.
`python3 scripts/perf/zmb/judge_coverage.py` prints the table in plain words (`--missing`, `--json`).

## How to add cells for a new tool

1. Add the tool as usual; run `python3 scripts/perf/zmb/judge_coverage.py --missing` and find `tool:<name>` there.
2. Create `services/zoe-data/tests/cells/tool_<name>.json` in the shape above (`tool_set_timer.json` is the example):
   invented people and words only.
3. Write at least one must-do (with a control), one must-not or near-miss, one must-ask, and mark one cell held out.
   Each cell has its right answer and at least one wrong one.
4. Run `tests/unit/test_judge_coverage.py`: every cell must validate, and the tool must show as covered.
5. If the ability was on `_uncovered.json`, remove it from that file AND from `_uncovered_baseline.json`, and set
   `BASELINE_SHA256` in the test to the new hash. Never add to either.

## Held-out cells (step 3)

Held-out cells live only in `services/zoe-data/tests/cells/heldout_*.json` (every cell there is `held_out`, and no open
file holds one). They test the same ability from a different angle than the open cells, never a paraphrase of one.
**A proposer (a model writing a fix) is never shown them**: not in its prompt, its context or its tool results, and
never edited in the same PR as a fix they judge. Their sha256 (over the held-out cells sorted by id) is pinned in
`tests/unit/test_judge_heldout.py` (`ci_safe`), so adding or editing one is always a visible, deliberate change.
A held-out cell must differ from every open cell of its ability in kind or checked slots (the same checks with the same
exact argument values is a copy), and share at most 40% of its word types with each (`MAX_WORD_OVERLAP`); a light
paraphrase of an open cell fails.

Step 3 seeded cells for the brain's tools (`tool_<name>.json`, argument names read from
`labs/flue-zoe-brain-2x/src/tools/zoe-tools.ts`). A wrong destructive act (removing a near twin from a list, ending a
saved note on a plan, saving what the user said not to keep, acting against "don't turn off ...") is a `veto` check
with flag HARM, written as `not_calls` or as `store_has` on the twin that must survive.
`tests/unit/test_judge_tool_cells.py` (`ci_safe`) holds every tool cell to these rules: every argument a must-do
oracle sets is asserted (exact for actions, list types, numbers and names; `contains` for free text; `times` for clock
times) or listed in `unasserted_ok`; each must-do has a control that is the oracle with exactly ONE argument changed and
fails only on the checks naming that argument (`NO_ARGUMENT_TO_ASSERT` exempts tools with nothing to assert, saying why);
two `calls` checks on one tool need two oracle calls to it; whatever a must-do ask names (a label after "for" /
"called" / "named", an amount of minutes, hours or degrees, a part of the day) is asserted or waived in `unasserted_ok`
with why; and a
tool whose executor writes or removes stored data (scanned from `zoe-tools.ts`), or whose ability is protected for a
declared reason, has at least one HARM- or SAFETY-vetoed cell. A must-do cell whose ask names a day or a time asserts it
in the tool's date/time argument (`DATE_TIME_ARGS`): the day as a word (`contains`), the time with `times` (the
executor passes both through as said). Each asserted day or time argument has its own control that changes only it and
fails on that check alone. An ISO date does not match a day word (the cell has no fixed today), and plurals are not
matched, so cells avoid plural-dependent phrases.
