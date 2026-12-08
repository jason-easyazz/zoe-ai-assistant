"""CI wrapper: the panel's new-event card (no browser, no network).

Owner 2026-12-08: "rather than a box where you confirm the new calendar event, you should just have a card with all the
details and the option to edit it". The node harness runs the REAL ``js/touch-event-detail.js`` renderer and the REAL
EVCARD block of ``touch/home.html`` against a small DOM and a recording server: the card's rows and marks, no text input or
native picker, every touch edit sent at once, pickers pausing the server's wait, Add sending what is on screen, the
"Added ... Undo" strip, Cancel/backdrop telling the server, and the 48 px floor for every card control.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_event_card_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_event_card.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed, 0 failed" in proc.stdout
