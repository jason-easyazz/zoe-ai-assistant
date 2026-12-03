"""CI wrapper: run the Routines screen node harness (``zoe-ui/dist/test_touch_routines_space.js``).

Pins, against the REAL js/touch-routines-space.js (no browser, no network): a refused read is the sign-in prompt with no rows,
moves and removals (removal and delete only after the confirm), pause, a new routine only from three chip choices then the voice
cue, no text input anywhere, unmount empties the host, and home.html's wiring (tile hidden until the server answers, unmounted on
every navigation and clearPrivate).
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_routines_space_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_routines_space.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout
