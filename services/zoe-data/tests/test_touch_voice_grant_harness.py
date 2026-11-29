"""CI wrapper: run the screens-grant node harness (ZOE_VOICE_SESSION_SCREENS, docs/knowledge/voice-unlocks-screens.md).

Pins, against the REAL js/touch-ui-executor.js, js/touch-voice-grant.js and touch/home.html blocks (no browser, no network):
the voice_screen relay names THIS panel; the grant is held in memory only and dies with the session; it rides on GET reads only
and never beside a PIN member; a close or a member change clears private content at once and leaves for Home; a refused read
is a sign-in button; the who + PIN card opens with the pad up and the likely name picked; the people domain lands on Contacts.
Each check is followed by its negative control inside the harness (the fault planted, the check must go red).
"""
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_touch_voice_grant_node_harness():
    """Negative controls run inside the harness: e.g. drop the voice_screen relay or the grant from sessKey and it fails."""
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_touch_voice_grant.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "26 checks passed" in proc.stdout
