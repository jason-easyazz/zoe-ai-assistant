#!/usr/bin/env python3
"""Docs-only detector for the `changes` job of .github/workflows/validate.yml (the docs-only CI fast path).

Reads the PR's changed paths (one per line on stdin; renames contribute BOTH names) and prints ``docs_only=true|false``
(also appended to ``$GITHUB_OUTPUT`` when set). It answers one question: "may the heavy test lanes be skipped for this
change?" - and it fails CLOSED: an empty list, an unreadable repo, a non-PR event or any doubt is ``false``, which is
exactly today's behaviour (every lane runs).

A path is docs-only when ALL of these hold:
  * it is a ``.md`` file under ``docs/`` or at the repo root (no other file kind: a .json/.png/.yml under docs/ can be
    read by code, and the flag inventory JSON is read at runtime by the voice service);
  * it is not in PINNED_DIRS (a test scans the whole directory: tests/unit/test_research_index.py globs docs/research);
  * its basename is not named anywhere in the repo's code (``git grep -F`` over every non-markdown file outside docs/):
    a test or tool that reads ``docs/knowledge/voice-behaviour.md``, ``ROADMAP.md`` or ``AGENTS.md`` pins that file, and a
    change to it must still run the lanes that read it.
What the fast path does NOT skip: ``checks`` (validate_structure, critical files, actionlint, Alembic), the privacy canary
(re-run by a `checks` step on docs-only PRs), ``secret-scan`` and the `validate` verdict.

Usage: changed_scope.py [--repo DIR] < paths
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import PurePosixPath

# Directories a test scans as a whole (glob/rglob/iterdir), so ANY .md added or removed there changes a test's result.
PINNED_DIRS = ("docs/research/",)
# Hard floor independent of the grep: instruction files the agents and the structure validator parse.
PINNED_NAMES = frozenset({"AGENTS.md", "CLAUDE.md"})


def _is_doc_candidate(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or any(seg in ("", ".", "..") for seg in path.split("/")):
        return False
    if not path.endswith(".md"):
        return False
    if PurePosixPath(path).name in PINNED_NAMES:
        return False
    if path.startswith(PINNED_DIRS):
        return False
    return path.startswith("docs/") or "/" not in path


def _named_in_code(repo: str, basename: str) -> bool | None:
    """True/False = the basename does / does not appear in a tracked non-markdown file outside docs/; None = could not tell."""
    try:
        r = subprocess.run(
            ["git", "-C", repo, "grep", "-l", "-F", "-q", "-e", basename, "--", ".", ":(exclude)docs", ":(exclude)*.md"],
            capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    return None


def classify(paths: list[str], repo: str = ".") -> tuple[bool, str]:
    paths = [p.strip() for p in paths if p.strip()]
    if not paths:
        return False, "no changed paths listed (unknown is not docs-only)"
    for p in paths:
        if not _is_doc_candidate(p):
            return False, f"{p}: not a plain docs markdown file"
        named = _named_in_code(repo, PurePosixPath(p).name)
        if named is None:
            return False, f"{p}: could not search the code for references"
        if named:
            return False, f"{p}: a test or tool names this file"
    return True, f"{len(paths)} docs-only path(s)"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    args = ap.parse_args(argv)
    try:
        ok, why = classify(sys.stdin.read().splitlines(), args.repo)
    except Exception as exc:  # noqa: BLE001 - fail closed
        ok, why = False, f"classifier error ({type(exc).__name__})"
    line = f"docs_only={'true' if ok else 'false'}"
    print(line)
    print(f"changed_scope: {why}", file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
