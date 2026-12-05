"""Pin the llama.cpp swa-full state patch pack: shape of the patch, the build recipe's guard, the lab script's helpers.

Break it: point ``apply_and_build.sh`` at the live tree and it must refuse; drop the ``keep_masked_swa`` flag from the patch and the
first test fails.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[2]
PK = REPO / "scripts" / "setup" / "llama-patches"


def test_patch_is_small_and_gated_on_swa_full():
    p = (PK / "b13004-swa-full-state.patch").read_text()
    assert "keep_masked_swa" in p and "set_keep_masked_swa(swa_full)" in p
    assert "src/llama-kv-cache.cpp" in p and "src/llama-kv-cache-iswa.cpp" in p
    changed = [ln for ln in p.splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    assert len(changed) < 30


def _run_recipe(home: Path, dest) -> "subprocess.CompletedProcess":
    """The recipe under a fake HOME. A recipe that fails to refuse would only ever touch ``home`` (a temp dir), never the real tree;
    a timeout (it passed the guard and sits in its wait/build steps) is reported as a failed refusal."""
    try:
        return subprocess.run(["bash", str(PK / "apply_and_build.sh"), "--dest", str(dest)],
                              env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([], 99, "", "did not refuse (still running past the guard)")


def _live(home: Path) -> Path:
    live = home / "llama.cpp-b13004"
    live.mkdir()
    return live


def test_build_recipe_refuses_the_live_tree(tmp_path):
    live = _live(tmp_path)
    r = _run_recipe(tmp_path, live)
    assert r.returncode == 2 and "refusing" in r.stderr


def test_build_recipe_refuses_a_destination_inside_the_live_tree(tmp_path):
    live = _live(tmp_path)
    for dest in (live / "sub", live / "a" / "b", str(live) + "/./x/../y", str(live) + "/"):
        r = _run_recipe(tmp_path, dest)
        assert r.returncode == 2 and "refusing" in r.stderr, dest
    assert list(live.iterdir()) == []   # nothing was created in the (fake) live tree


def test_build_recipe_refuses_a_symlink_into_the_live_tree_and_a_parent_of_it(tmp_path):
    live = _live(tmp_path)
    link = tmp_path / "innocent"
    link.symlink_to(live)
    r = _run_recipe(tmp_path, link / "build")
    assert r.returncode == 2 and "refusing" in r.stderr
    r = _run_recipe(tmp_path, tmp_path)   # contains the live tree
    assert r.returncode == 2 and "contains the live tree" in r.stderr
    assert list(live.iterdir()) == []


def test_control_a_sibling_destination_passes_the_guard(tmp_path):
    """A name that merely shares the live tree's prefix is not inside it: the recipe gets past the guard (and, with no source to copy
    here, fails or waits later, never with the guard's message)."""
    _live(tmp_path)
    r = _run_recipe(tmp_path, tmp_path / "llama.cpp-b13004-swafix")
    assert "refusing" not in r.stderr


def test_lab_script_refuses_the_live_port_and_filler_is_stable():
    spec = importlib.util.spec_from_file_location("swa_lab", REPO / "scripts" / "perf" / "swa_full_state_lab.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.filler(50, 7) == mod.filler(50, 7) != mod.filler(50, 8)
    with pytest.raises(SystemExit, match="scratch port"):
        sys.argv = ["x", "--server", "/bin/true", "--model", "m", "--port", "11434"]
        mod.main()
