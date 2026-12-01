"""CI wrapper: run the Permissions section node harness (``zoe-ui/dist/test_touch_household_permissions.js``).

Pins, against the REAL js/household-permissions.js (no browser, no network): "<who> is <whom>'s <role>" with its four switches,
one PATCH per switch, remove only after the confirm, adding by three picks (never typed), unmount drops late answers, and the
panel's wiring (an admin only, loaded with routines on), and that the desktop Settings page loads and asks nothing of it.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_household_permissions_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_household_permissions.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout
