"""CI wrapper: run the estate Check-Zoe node harness (``services/zoe-ui/dist/test_touch_check_zoe.js``).

Pins, against the REAL js/touch-check-zoe.js (DOM shim whose innerHTML throws; no browser, no network): sections in the server's
order, the server's sentences verbatim, the "Needs an adult" tag only on rows that need attention, no text input, "Check again",
the 403 / 404 lines, a late answer dropped after unmount; and home.html's wiring (stage, unmount on navigation, the hidden Settings >
System row, zfetch with a deadline, no desktop link). Negative controls: listed in the harness header (innerHTML for the sentence,
the tag on ok rows, the dropped generation check) - each turned it red.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_check_zoe_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_check_zoe.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout
