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

import posixpath
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

_REPO = Path(__file__).resolve().parents[2]
FOLDERS = ("docs/knowledge", "docs/architecture", "docs/research")
GENERATED = {"docs/knowledge/flag-inventory.json", "docs/knowledge/flag-inventory.md",
             "docs/knowledge/live-state.json", "docs/knowledge/memory-writer-map.md"}
# docs/knowledge/operator-skills is a frozen retirement archive of ~80 copied skill files (its own index.md says: preservation only,
# read by no runtime). A hand index per copied folder would be pure churn and drift from the originals. Exempt by exact path only.
EXEMPT_TREES = ("docs/knowledge/operator-skills",)
MISSING_BASELINE: set[tuple[str, str]] = set()  # (folder, file) - see module docstring

COMMENT = re.compile(r"<!--.*?-->", re.S)
FENCE = re.compile(r"^[ \t]*```.*?^[ \t]*```", re.S | re.M)
LINK = re.compile(r"\]\(([^)\s]+)\)")


def index_targets(index_text: str, folder: str) -> set[str]:
    """Repo-relative paths the index links to (anchors stripped, URLs and pure anchors skipped, ``..`` collapsed)."""
    out = set()
    index_text = FENCE.sub("", COMMENT.sub("", index_text))
    for raw in LINK.findall(index_text):
        if raw.startswith(("http://", "https://", "mailto:", "#")):
            continue
        target = raw.split("#", 1)[0]
        if target:
            out.add(posixpath.normpath(posixpath.join(folder, target)) if not target.startswith("/") else target.lstrip("/"))
    return out


def problems(folder: str, index_text: str, files: set[str], child_dirs: set[str], exists) -> list[str]:
    """One folder. files: names of *.md directly in it (index.md excluded). child_dirs: child folders that hold markdown at any depth.
    Each must be linked (a child is linked by its folder or its index.md); every link must resolve."""
    out = []
    targets = index_targets(index_text, folder)
    for f in sorted(files):
        if posixpath.join(folder, f) not in targets and (folder, f) not in MISSING_BASELINE:
            out.append(f"{folder}/{f}: not linked from {folder}/index.md")
    for d in sorted(child_dirs):
        child = posixpath.join(folder, d)
        if child not in targets and child + "/index.md" not in targets and child + "/" not in targets:
            out.append(f"{child}/: holds markdown but {folder}/index.md does not link it")
    for folder_f, f in sorted(MISSING_BASELINE):
        if folder_f == folder and (f not in files or posixpath.join(folder, f) in targets):
            out.append(f"{folder}/{f}: in MISSING_BASELINE but no longer missing - delete the entry")
    for t in sorted(targets):
        if t not in GENERATED and not exists(t):
            out.append(f"{folder}/index.md links to {t}, which does not exist")
    return out


def walk(repo: Path, roots=FOLDERS, exempt=EXEMPT_TREES) -> list[str]:
    """Every problem under ``roots`` at any depth: a folder holding markdown needs an index.md that links its files and child folders."""
    out = []
    for root in roots:
        for d in sorted([repo / root, *(p for p in (repo / root).rglob("*") if p.is_dir())]):
            rel = d.relative_to(repo).as_posix()
            if any(rel == e or rel.startswith(e + "/") for e in exempt):
                continue
            files = {p.name for p in d.glob("*.md") if p.name != "index.md"}
            kids = {c.name for c in d.iterdir() if c.is_dir()
                    and not any((c.relative_to(repo).as_posix() + "/").startswith(e + "/") for e in exempt) and any(c.rglob("*.md"))}
            if not files and not kids and not (d / "index.md").exists():
                continue
            if not (d / "index.md").exists():
                out.append(f"{rel}/: holds markdown but has no index.md")
                continue
            out += problems(rel, (d / "index.md").read_text(errors="replace"), files, kids, lambda t: (repo / t).exists())
    return out


@pytest.mark.parametrize("root", FOLDERS)
def test_every_folder_index_lists_its_files_and_children(root):
    assert len(list((_REPO / root).glob("*.md"))) > 10 or root == "docs/research", "folder scan collapsed - vacuous"
    assert walk(_REPO, roots=(root,)) == []


def test_the_exempt_trees_exist_and_are_linked_from_their_parent_index():
    for e in EXEMPT_TREES:
        assert (_REPO / e).is_dir(), f"{e} no longer exists - remove the exemption"
        parent = posixpath.dirname(e)
        assert e in index_targets((_REPO / parent / "index.md").read_text(), parent) or e + "/index.md" in index_targets(
            (_REPO / parent / "index.md").read_text(), parent)


def test_generated_exemptions_are_really_untracked():
    """GENERATED may only name documents the repo gitignores; a tracked file there would hide a dead link."""
    for rel in sorted(GENERATED):
        r = subprocess.run(["git", "-C", str(_REPO), "check-ignore", "-q", rel], capture_output=True)
        assert r.returncode == 0, f"{rel} is not gitignored - it needs a real index entry, not a GENERATED exemption"


# -- negative controls ------------------------------------------------------------------------------------------------------------


def _tree(tmp_path, spec: dict[str, str]):
    for rel, body in spec.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    return tmp_path


def _w(tmp_path, spec, exempt=()):
    return walk(_tree(tmp_path, spec), roots=("docs/x",), exempt=exempt)


GOOD = {"docs/x/index.md": "- [a](a.md) [s](sub/index.md)", "docs/x/a.md": "# a", "docs/x/sub/index.md": "- [b](b.md)", "docs/x/sub/b.md": "# b"}


def test_control_clean_tree_passes(tmp_path):
    assert _w(tmp_path, GOOD) == []


def test_control_unlisted_file_in_a_subfolder_fails(tmp_path):
    out = _w(tmp_path, {**GOOD, "docs/x/sub/c.md": "# c"})
    assert out == ["docs/x/sub/c.md: not linked from docs/x/sub/index.md"]


def test_control_dead_link_in_a_subfolder_index_fails(tmp_path):
    out = _w(tmp_path, {**GOOD, "docs/x/sub/index.md": "- [b](b.md) [gone](gone.md)"})
    assert out == ["docs/x/sub/index.md links to docs/x/sub/gone.md, which does not exist"]


def test_control_nested_folder_without_an_index_fails(tmp_path):
    out = _w(tmp_path, {**GOOD, "docs/x/sub/deep/d.md": "# d"})
    assert "docs/x/sub/deep/: holds markdown but has no index.md" in out
    assert "docs/x/sub/deep/: holds markdown but docs/x/sub/index.md does not link it" in out


def test_control_a_parent_that_does_not_link_its_child_folder_fails(tmp_path):
    out = _w(tmp_path, {**GOOD, "docs/x/index.md": "- [a](a.md)"})
    assert out == ["docs/x/sub/: holds markdown but docs/x/index.md does not link it"]


def test_control_exemption_is_exact_path_only(tmp_path):
    spec = {**GOOD, "docs/x/frozen/z.md": "# z", "docs/x/frozen2/z.md": "# z"}
    assert _w(tmp_path, spec, exempt=("docs/x/frozen",)) != []  # frozen2 and the parent's missing link still fail
    out = _w(tmp_path, spec, exempt=("docs/x/frozen", "docs/x/frozen2"))
    assert out == []


def test_control_urls_and_anchors_are_not_files():
    assert index_targets("[w](https://example.com) [h](#top) [a](a.md#s) [u](../y.md)", "docs/x") == {"docs/x/a.md", "docs/y.md"}


def test_control_links_in_comments_and_code_fences_do_not_count(tmp_path):
    spec = {"docs/x/index.md": "- [a](a.md)\n<!-- [b](b.md) -->\n```\n[c](c.md)\n```\n", "docs/x/a.md": "# a", "docs/x/b.md": "# b", "docs/x/c.md": "# c"}
    out = _w(tmp_path, spec)
    assert "docs/x/b.md: not linked from docs/x/index.md" in out and "docs/x/c.md: not linked from docs/x/index.md" in out
    assert not any("a.md" in o for o in out)
