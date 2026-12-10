# docs/ — project documentation

## Purpose

All project documentation, organized by category. The root of the repository holds at most 10 markdown files; everything else lives here.

## Ownership

- `governance/` — `ZOE_DESIGN_PRINCIPLES.md` (the design charter — NORMATIVE for large design changes), `emotional-safety-note.md` (NORMATIVE for anything that shapes, reads or keeps how a person feels: persona boundaries, kids, guests, affective retention, crisis language, persona drift), cleanup safety, critical-files list, manifest system.
- `architecture/`, `api/`, `guides/`, `developer/`, `deployment/`, `adr/` — technical reference by audience.
- `strategy/`, `research/`, `reviews/`, `post-mortems/`, `implementation/`, `performance/` — working documents.
- `ROADMAP.md` — the ONE ordered list of what is next (Now at most 5, Next at most 10, Later). `PLANS.md` is the per-workstream status index; `IDEAS.md` the pin board. `FOLLOW-UPS.md` is the register of review findings and small bugs deferred from merged PRs (fixed in batches, one PR per area).

## Local Contracts

- New documentation goes in `docs/{category}/`, NEVER in the repository root.
- The charter in `governance/` is normative: read it before large design changes; the enforceable subset is mirrored in `.cursorrules` and `.cursor/rules/`.
- `ROADMAP.md` is the only place that says what is next: no plan, tracker or research record carries its own "NEXT ACTION" section (point to the roadmap instead). A code default quoted there is written `[default ZOE_NAME=value]` and is checked by `tests/unit/test_roadmap_flag_claims.py` against the code defaults it derives in memory (the same derivation `tools/audit/live_state.py` writes to the local, gitignored `knowledge/live-state.json`; NOT live values).
- `knowledge/`, `architecture/` and `research/` each have an `index.md` that links every markdown file in the folder, and living docs may not contradict `services/zoe-data/flag_registry.py` about a `ZOE_*` flag: `tests/unit/test_doc_indexes.py`, `tests/unit/test_doc_flag_claims.py`; see `knowledge/doc-truth-checks.md`.
- Every file in `research/` has a status row in `research/index.md` (`open` | `absorbed` | `retired`): absorb its findings into code, a contract, `knowledge/` or the ledger, then delete the file 30 days later; at most 25 `open` records (`tests/unit/test_research_index.py`).
- `knowledge/open-problems.md`: a line is deleted when its fix is verified (history keeps it); a line older than 21 days becomes a roadmap item or is deleted with a one-word reason.
- Retired documents are removed from the working tree; git history keeps the old bytes. Do not create or restore `docs/archive/`.
- `knowledge/` is an OKF knowledge bundle (markdown + YAML frontmatter, agent-curatable records — see root "Knowledge vs. Records (OKF)"). It holds descriptive facts, NOT contracts; binding rules stay in `AGENTS.md`.

## Forbidden

The autonomous knowledge/memory loop curates `knowledge/` only. It must NEVER:
- edit any `AGENTS.md` contract (contracts change only via the DOX pass + human review)
- create, modify, or delete documentation outside `knowledge/`
- alter `governance/` (the normative charter) or create/restore `docs/archive/`
- add files to the repository root

## Work Guidance

Several loose top-level .md files predate the category structure; place new material in categories rather than adding more loose files.

## Verification

`python3 tools/audit/validate_structure.py` (enforces the root .md cap and manifest coverage).

## Child DOX Index

No child AGENTS.md files yet.

OKF knowledge bundles (records, not contracts — see root "Knowledge vs. Records (OKF)"):
- [knowledge/](knowledge/index.md) — curated Zoe reference knowledge (tool stack, topology); agent-curatable.
- [knowledge/autopilots/](knowledge/autopilots/index.md) — Loop-Engineering contracts for the live Multica autopilots (Job/Inputs/Allowed/Forbidden/Output/Evaluation); agent-curatable.
- [knowledge/operator-skills/](knowledge/operator-skills/index.md) — retirement archive for the Hermes + OpenClaw operator skills: every skill under `~/.hermes/skills` and `~/.openclaw` that is not recoverable from a public source, plus a named source for each exclusion. Preservation only; read by no runtime, and NOT a substitute for `skills/` (whose contract forbids operator skills). Restore is manual. Archive coverage is the precondition for deleting the live installs — verify it before any `rm`.
