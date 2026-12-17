"""CI wrapper: desktop chat.html after the run-replay retirement (2026-11-29).

Runs ``services/zoe-ui/dist/test_chat_unfinished_turn.js``: a reload mid-reply shows a one-time "may not have finished"
notice, the word-free flag behind it, and that the page never calls the retired ``/api/chat/runs/*`` routes.

Negative controls (run by hand, listed in the harness header): removing ``markTurnOpen();`` before the stream fetch,
dropping the flag's removeItem, or restoring the '/resume last operation' block each fails the harness.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]


def test_chat_unfinished_turn_node_harness():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required on CI to run the chat UI harness")
        pytest.skip("Node.js is not installed on this host")
    harness = ROOT / "zoe-ui" / "dist" / "test_chat_unfinished_turn.js"
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout
