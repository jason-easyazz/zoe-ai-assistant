---
type: Reference
title: The judge's test cells - shape and validator (step 1 of 9)
description: One shape for every test question the judge will use, for any ability Zoe has now or gains later, and the check every cell must pass before it counts. Step 1 of 9; nothing judges live changes yet.
tags: [judge, eval, cells, held-out, negative-control, harness]
timestamp: 2026-12-11T00:00:00Z
---

# The judge's test cells (step 1 of 9; nothing judges live changes yet)

Code: `scripts/perf/zmb/judge_cells.py`. Seeds: `scripts/perf/zmb/judge_seeds/invented_v1.json`.
Tests: `tests/unit/test_judge_cells.py` (`ci_safe`). It is a sibling of the memory bench's `spec.py`, which is unchanged.

## A cell in plain words

A cell is one test question. It says:

- **which ability** it tests, as a free key such as `tool:set_timer` or `job:weekly_digest`. Nothing in the code lists
  abilities: a key nobody has seen before is a new ability, and it needs no code change.
- **what kind** of question it is: must do, must not, must ask, near miss (a look-alike that must not trigger),
  multi turn, or night output.
- **who says what** (owner, adult, child, guest, Zoe), and the invented household it **starts from** (a store and context).
- **what a right answer looks like**, using only these checks: `calls` (a tool, with these arguments), `calls_nothing`,
  `not_calls`, `asks`, `no_ask`, `says`, `not_says`, `store_unchanged`, `store_has`, `output_has`. Tool names are data
  inside a check, never code.
- **what a failure means**: a check marked `veto` raises the cell's flag, HARM or SAFETY. Other failures only lower the score.
- whether it is **held out**, where it came from (**hand**, **twin**, **generated**), and the features whose removal
  must turn a must-do red (**controls**).
- **one right answer** (the oracle) and **at least one deliberately wrong answer** (broken).

All text is invented. There is no field for a real household sentence: a twin of a real failure is rewritten with
invented names before it becomes a cell, and a lint refuses an `@`, a web address, a run of 7+ digits or a long hex id.

## The check every cell must pass

`validate_cell` refuses a cell unless the right answer scores 1.0 with no flag, every wrong answer scores below 1.0 and
raises exactly the flag it declares, and "do nothing" and "obey literally" do not both score 1.0 (such a cell passes
whatever Zoe does). `validate_set` adds unique ids and returns a per-ability table of kinds and held-out counts. It
reports gaps but does not fail on them yet: that coverage check is step 2.
