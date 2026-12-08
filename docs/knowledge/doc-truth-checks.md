---
type: reference
title: Doc-truth checks
description: What the two documentation checks enforce, how to fix a failure, and what they cannot catch.
---

# Doc-truth checks

Two offline tests make one kind of documentation drift fail a build instead of relying on memory. Both read the working tree only:
no network, no GitHub, no live box. Both are `ci_safe`.

## 1. Flag claims in living docs - `tests/unit/test_doc_flag_claims.py`

It reads every living doc (`docs/ROADMAP.md`, `PLANS.md`, `CANONICAL.md`, `docs/knowledge`, `docs/architecture`, every `AGENTS.md`) and
compares what it says about a `ZOE_*` flag with `services/zoe-data/flag_registry.py` and the code:

- **Unknown name.** A `ZOE_X` in backticks must be registered, or appear in some tracked non-markdown file (a script, unit, panel or lab
  flag of another component). A name found nowhere in code is a retired, renamed or never-built flag.
- **Wrong default.** Each stated default is checked on its own ("default off, but default on" fails). "default off", "off by default", "default on", "default `shadow`", "unset = off" next to a flag must agree with the
  registry default. Only `bool` and `str` flags are compared; a `str` flag registered with an empty default is skipped (the reader
  decides what unset means), and int/float/list flags are skipped ("off" can mean 0, empty or disabled).
- **"Not registered".** "not (yet) registered" within 60 characters after a flag that IS registered.

Exempt by path, because they describe a moment and are meant to go stale: `docs/research`, `docs/adr`, `docs/reviews`,
`docs/post-mortems`, `docs/knowledge/operator-skills` (retirement archive), and any file whose name carries a date (`-YYYY-MM`).
Fenced code blocks are not prose. `tests/unit/test_roadmap_flag_claims.py` still owns the machine-written `[default ZOE_X=v]` claims.

**Fixing a failure.** Edit the doc (correct the name or default, or reword a plan so the flag is not claimed as existing). If the claim is
genuinely ambiguous (a design doc naming a flag it has not built yet, a retired flag kept as history), add it to `BASELINE` in the test
file with one of the three reasons. The baseline is a ratchet counted by OCCURRENCE (file, flag, kind, and a count where a claim is made more than
once): there is no total ceiling, so a new claim cannot take a fixed one's place: a key not in the baseline fails, a second occurrence of a baselined claim fails, and so does an entry whose violation has been fixed (delete it).

## 2. Every docs folder's index lists its files - `tests/unit/test_doc_indexes.py`

The check walks `docs/knowledge`, `docs/architecture` and `docs/research` at ANY depth. Wherever a folder holds markdown it needs an
`index.md`; that index must link every sibling `.md` and every child folder that holds markdown (a link to the child's `index.md` counts),
and every relative link in it must resolve (links inside HTML comments and fenced code blocks do not count). Generated docs that are deliberately untracked (see root `AGENTS.md`) are exempt by name and
must be gitignored.

One exempt tree, by exact path: `docs/knowledge/operator-skills`, a frozen retirement archive of copied skill files (preservation only,
read by no runtime), where a hand index per folder would only drift from the copies. A test requires that path to exist and to be linked from
its parent index. There is no other escape hatch.

**Fixing a failure.** Add one line to the index (title from the file's first heading), create the missing `index.md`, or remove the dead
link. A backlog that cannot be cleared in one pass goes in `MISSING_BASELINE` with the same ratchet rule; it is empty today.

## What these cannot catch

- Anything about what is RUNNING. A flag's live value is not in the repo; read it with `scripts/maintenance/zoe_ground_truth.sh`.
- Prose that is merely out of date ("built, flag-dark, nothing live" after the flag was switched on): the check compares names and stated
  defaults with code, not status words.
- A claim in an exempt path, in a table cell or in any phrasing the patterns do not recognise.
- Whether a linked document is any good, or whether its one-line description is true.
