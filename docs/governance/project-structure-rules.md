# Project Structure Rules

Condensed from the former root `PROJECT_STRUCTURE_RULES.md` (retired; see git
history for the long form). Only rules that are still true are kept here.

## Where things go

- One rule: every file has exactly one correct home, chosen by its purpose.
- Root holds only the files listed in `approved_root_files` in
  `.zoe/manifest.json` (README, LICENSE, compose files, `pytest.ini`, agent
  entrypoints, dotfiles). Anything else in root fails the structure check.
- Root `.md` files are capped by `notes.max_root_md_files` in the manifest.
  Guides go in `docs/guides/`, governance and policy in `docs/governance/`,
  designs in `docs/architecture/`, research in `docs/research/`.
- No `test_*.py` in root; tests live under `tests/` (`tests/unit/`, etc.).
- Shell and maintenance scripts live under `scripts/<category>/`
  (`setup/`, `maintenance/`, `deploy/`, ...), not in root.
- Reusable audit and automation tools live under `tools/`.
- Superseded or retired material is deleted; git history keeps it. Do not
  keep `*_backup.*`, `*_old.*`, `*.bak`, logs or temp files in the tree.

## Data and runtime

- Runtime data lives in PostgreSQL (`POSTGRES_URL`). Use `db_pool.get_db()` /
  `get_db_ctx()` or an established wrapper. SQLite is for migration tooling,
  module-local caches and offline fixtures only. Migrations live under
  `services/zoe-data/alembic/versions/`.
- Every endpoint that serves user data must require an authenticated session
  (`Depends(validate_session)`); never default `user_id` from a query
  parameter or make authentication optional.
- Model and agent calls go through the router in `services/zoe-data`
  (`intent_router.route_intent`) and the host `llama-server`; do not call
  retired LiteLLM or Dockerized llama.cpp URLs.

## Enforcement

- `python3 tools/audit/validate_structure.py` checks every tracked file
  against `.zoe/manifest.json` (pre-commit and the `validate` CI workflow).
- `python3 tools/audit/validate_critical_files.py` checks critical files.
- `python3 tools/audit/enforce_structure.py` checks the folder rules above.
- Adding a root file means adding it to the manifest in the same change.
