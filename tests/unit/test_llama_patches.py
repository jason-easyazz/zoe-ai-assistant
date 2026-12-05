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


def test_build_recipe_refuses_the_live_tree(tmp_path):
    home = tmp_path
    (home / "llama.cpp-b13004").mkdir()
    r = subprocess.run(["bash", str(PK / "apply_and_build.sh"), "--dest", str(home / "llama.cpp-b13004")],
                       env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "refusing" in r.stderr


def test_lab_script_refuses_the_live_port_and_filler_is_stable():
    spec = importlib.util.spec_from_file_location("swa_lab", REPO / "scripts" / "perf" / "swa_full_state_lab.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    assert mod.filler(50, 7) == mod.filler(50, 7) != mod.filler(50, 8)
    with pytest.raises(SystemExit, match="scratch port"):
        sys.argv = ["x", "--server", "/bin/true", "--model", "m", "--port", "11434"]
        mod.main()
