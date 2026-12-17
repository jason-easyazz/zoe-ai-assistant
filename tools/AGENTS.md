# tools/ — repo audit and maintenance utilities

## Purpose

Tooling that enforces repository structure and safety: validators, cleanup, generators, and verification helpers.

## Ownership

- `audit/` — `validate_structure.py` (manifest/orphan check, root .md cap), `validate_critical_files.py`, `live_state.py` (derives the LOCAL, gitignored `docs/knowledge/live-state.json`, the flag DEFAULTS the code ships, from the flag inventory plus the reader shape at each call site, so a 1/0 default is `on`/`off` only for a flag read as a bool and stays numeric for an int flag; `--check` exits 1 when the local file is stale; `--inventory`/`--out` for a pre-generated inventory / another output path), `sw_precache_digest.py` (records a digest of the service worker's precached files next to `SW_VERSION`; `tests/unit/test_sw_precache_digest.py` fails on drift — bump `SW_VERSION`, then `--write`). `privacy_canary.py` (the household-data canary for this PUBLIC repo: `--scan` fails on a tracked file carrying a household name, personal email, home coordinate or phone number; the repo holds only keyed HMAC digests in `privacy_canary_digests.json` — the key (`ZOE_PRIVACY_CANARY_KEY` / `~/.zoe/privacy-canary/key`) and the plaintext list (`~/.zoe/privacy-canary/canaries.txt`) never enter the repo; `--rebuild` after adding a canary; `tests/unit/test_privacy_canary.py`).
- `audit/flag_inventory.py` — the `ZOE_*` flag inventory (local, gitignored `docs/knowledge/flag-inventory.{md,json}`; the deploy regenerates the JSON on the box for `self_model.py`) GENERATED from the flag registry (`services/zoe-data/flag_registry.py`) joined with an AST/TS scan; also the conflicting-default check, the legacy direct-read ratchet (`docs/knowledge/flag-ratchet.json`, `--tighten-ratchet`) and `--sync-registry`. `tests/unit/test_flag_registry.py` + `test_flag_inventory.py` enforce it; record `docs/knowledge/flag-registry.md`.
- `audit/memory_writer_map.py` — the memory writer map GENERATED from code (`docs/knowledge/memory-writer-map.md`, a local gitignored build product; role lines in `docs/knowledge/memory-writer-notes.json`); `tests/unit/test_memory_writer_map.py` fails on a stale map or a new writer module with no note.
- `ci/` — helpers for the sharded `validate` gate: `pytest_shard_ledger.py` (pytest plugin: `--shard-count/--shard-index/--shard-weights` cut contiguous time-weighted slices of the ordered selection; `PYTEST_SHARD_LEDGER` records what a process selected, ran and how long each test took), `shard_ledger.py verify` (the aggregator's proof that the shards partition the full collection) and `shard_ledger.py weights` (refreshes `shard_weights.json`, per-file seconds, from shard ledgers — by hand, never per PR; stale only unbalances shards). Pure stdlib, runs locally; `tests/unit/test_shard_ledger.py`.
- `ci/home_write_guard.py` — the home-write guard the three test lanes' conftests load by path: an audit hook that records in-process writes under the real home directory or the checkout, so a `ci_safe` test that makes one fails (contract and allowlist rules: [tests/AGENTS.md](../tests/AGENTS.md); pure stdlib, records only).
- `ci/offline_tier.py` + `ci/offline_guard.py` + `ci/offline_tier.json` — the OFFLINE test tier (owner constraint: local tests work with no network). `offline_guard.py` is a pytest plugin (audit hook: a non-loopback connect / send / name lookup fails the test; it records started programs, per-file time, peak RSS and which zoe-data modules executed; `--offline-tier` collects only the manifest's files; the lane conftests register it so tier files are guarded in the `ci_safe` lanes). `offline_tier.py` prints the selection; `verify` runs it offline (empty network namespace when the kernel allows, throwaway `HOME`) and exits 1 on a failure, a network reach, a `HOME` write, a non-base program or a missing file; `measure` runs every `ci_safe` file alone; `select` regenerates the manifest (by hand, never per PR); a file counts as `ci_safe` by a parsed `ci_safe` attribute (`has_ci_safe_marker`), never by grepping the word. The manifest is generated but COMMITTED: a sold box must not need a measurement run to use it. Pure stdlib, no network; `tests/unit/test_offline_guard.py`, `test_offline_tier.py`; record `docs/knowledge/offline-test-tier.md`.
- `cleanup/` — `safe_cleanup.py` (dry-run first, `--execute` only after operator approval).
- `validate_module.py` — module structure + the `modules/AGENTS.md` security contract (service-token gate on state-changing `/tools/*`, fail-closed 503, loopback-only ports). Security checks are AST/parsed-compose, never text search; keep them that way, and keep the documented templates passing.
- `generators/`, `intent/`, `docker/`, `reports/`, `verification/`, `utilities/` — supporting tool groups.

## Local Contracts

- `python3 tools/audit/validate_structure.py` and `python3 tools/audit/validate_critical_files.py` must pass before every commit; the pre-commit hook runs them and must never be bypassed with `--no-verify`.
- New file locations must be reflected in `.zoe/manifest.json` `approved_patterns` or validation fails with orphan files.
- Cleanup is staged: dry-run, operator review, execute, validate. Never bulk-delete without this process.

## Work Guidance

Loose scripts in the `tools/` root predate the subfolder structure; place new tools in the appropriate subfolder, not the root.

## Verification

Run both validators; they exit non-zero on failure and print the offending paths.

## Child DOX Index

No child AGENTS.md files yet.
