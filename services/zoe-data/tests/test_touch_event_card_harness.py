"""CI wrapper: the panel's just-added event card (no browser, no network).

Owner 2026-12-10: Zoe saves the event at once, says she added it and shows the card while she listens; changes show on the card
in real time. The node harness runs the REAL ``js/touch-event-detail.js`` renderer and the REAL EVCARD block of
``touch/home.html`` against a small DOM and a recording server: the card's rows and marks, content-free pushes with every
item fetched by id (an edit repainted at once, a removal shown before it closes), a lost close caught by the re-check and by a
reconnect, closing when listening ends or the seconds run out, touch changes sent by card id, and the 48 px floor.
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
