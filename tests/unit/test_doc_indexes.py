"""Every docs folder's index lists its files, and lists nothing that is gone.

Indexes (the contract is docs/AGENTS.md; the rule is the same for each): ``docs/knowledge/index.md``, ``docs/architecture/index.md``,
``docs/research/index.md`` (research rows also carry a status, pinned separately by ``tests/unit/test_research_index.py``).
For each: every ``*.md`` directly in the folder (other than the index) must be the target of a link in the index, every local link in the
index must resolve to a file or folder that exists, and every subfolder holding markdown needs its own ``index.md``.
Offline: reads the working tree only. Documents the repo deliberately does not track (root AGENTS.md "Generated docs are local build
products") are linked from the knowledge index but absent from a clean checkout; they are named in GENERATED and must be gitignored.

A backlog would be pinned in MISSING_BASELINE as a ratchet (a new gap fails; a fixed gap must be deleted from it). It is empty:
the 5 knowledge files and the 84 architecture files that lacked an entry were listed in the same change.
See docs/knowledge/doc-truth-checks.md.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

_REPO = Path(__file__).resolve().parents[2]
FOLDERS = ("docs/knowledge", "docs/architecture", "docs/research")
GENERATED = {"docs/knowledge/flag-inventory.json", "docs/knowledge/flag-inventory.md",
             "docs/knowledge/live-state.json", "docs/knowledge/memory-writer-map.md"}
MISSING_BASELINE: set[tuple[str, str]] = set()  # (folder, file) - see module docstring

LINK = re.compile(r"\]\(([^)\s]+)\)")


def index_targets(index_text: str, folder: str) -> set[str]:
    """Repo-relative paths the index links to (anchors stripped, URLs and pure anchors skipped)."""
    out = set()
    for raw in LINK.findall(index_text):
        if raw.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target = raw.split("#", 1)[0]
        if target:
            out.add(str((Path(folder) / target)).replace("\\", "/") if not target.startswith("/") else target.lstrip("/"))
    return {str(Path(p)) for p in out}


def problems(folder: str, index_text: str, files: set[str], subdirs_with_md: dict[str, bool], exists) -> list[str]:
    """files: names of *.md directly in the folder (index.md excluded). subdirs_with_md: subdir -> has its own index.md."""
    out = []
    targets = index_targets(index_text, folder)
    for f in sorted(files):
        if str(Path(folder) / f) not in targets and (folder, f) not in MISSING_BASELINE:
            out.append(f"{folder}/{f}: not linked from {folder}/index.md")
    for folder_f, f in sorted(MISSING_BASELINE):
        if folder_f == folder and (f not in files or str(Path(folder) / f) in targets):
            out.append(f"{folder}/{f}: in MISSING_BASELINE but no longer missing - delete the entry")
    for t in sorted(targets):
        if t not in GENERATED and not exists(t):
            out.append(f"{folder}/index.md links to {t}, which does not exist")
    for sub, has_index in sorted(subdirs_with_md.items()):
        if not has_index:
            out.append(f"{folder}/{sub}/: holds markdown but has no index.md")
    return out


def _scan(folder: str):
    base = _REPO / folder
    files = {p.name for p in base.glob("*.md") if p.name != "index.md"}
    subs = {}
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        if any(d.rglob("*.md")):
            subs[d.name] = (d / "index.md").exists()
    return (base / "index.md").read_text(), files, subs


@pytest.mark.parametrize("folder", FOLDERS)
def test_folder_index_lists_its_files(folder):
    text, files, subs = _scan(folder)
    assert len(files) > 10, "folder scan collapsed - the check would be vacuous"
    assert problems(folder, text, files, subs, lambda t: (_REPO / t).exists()) == []


def test_generated_exemptions_are_really_untracked():
    """GENERATED may only name documents the repo gitignores; a tracked file there would hide a dead link."""
    for rel in sorted(GENERATED):
        r = subprocess.run(["git", "-C", str(_REPO), "check-ignore", "-q", rel], capture_output=True)
        assert r.returncode == 0, f"{rel} is not gitignored - it needs a real index entry, not a GENERATED exemption"


# -- negative controls ------------------------------------------------------------------------------------------------------------


def _p(text, files, subs=None, exists=lambda t: True):
    return problems("docs/x", text, set(files), subs or {}, exists)


def test_control_a_file_missing_from_the_index_is_caught():
    assert _p("- [a](a.md)", {"a.md"}) == []
    assert _p("- [a](a.md)", {"a.md", "b.md"}) == ["docs/x/b.md: not linked from docs/x/index.md"]


def test_control_a_link_to_a_file_that_is_gone_is_caught():
    out = _p("- [a](a.md) [b](b.md#sec)", {"a.md"}, exists=lambda t: t != "docs/x/b.md")
    assert out == ["docs/x/index.md links to docs/x/b.md, which does not exist"]


def test_control_a_subfolder_without_an_index_is_caught():
    assert _p("- [a](a.md)", {"a.md"}, {"deep": False}) == ["docs/x/deep/: holds markdown but has no index.md"]
    assert _p("- [a](a.md)", {"a.md"}, {"deep": True}) == []


def test_control_urls_and_anchors_are_not_files():
    assert _p("[w](https://example.com) [h](#top) [a](a.md)", {"a.md"}) == []
