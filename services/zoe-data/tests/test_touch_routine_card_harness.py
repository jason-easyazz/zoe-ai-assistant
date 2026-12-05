"""CI wrapper: run the routine card node harness (``zoe-ui/dist/test_touch_routine_card.js``).

Pins, against the REAL js/touch-voice-session.js + js/touch-routine-card.js (no browser, no network): one step with Done / Not
now, the card token only in the X-Panel-Card header, the next step replacing the old one with its new token, "All done" at the
end, a refusal keeping the step, another member's card never drawn, the session closing removing it, and home.html loading the
module before the executor.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_routine_card_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_routine_card.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout
