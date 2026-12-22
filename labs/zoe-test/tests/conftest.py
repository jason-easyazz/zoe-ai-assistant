"""Every lab test runs with the live gate OPEN in code (live.LIVE_RUNS_OPEN), so nothing here may reach the real box.

Autouse, for every test in this directory:
* a real HTTP request (``urllib.request.urlopen``) raises ``RealNetworkInTest``, and so does reading the service token
  (``live._token``). It is a BaseException, so no ``except Exception`` in the runner or the client can swallow it, and
  ``http_transport`` cannot turn it into an ordinary transport failure. A test that wants "the service is unreachable"
  patches urlopen itself, inside the test.
* the manual off switch points at this test's own temp directory, so the owner's real switch file never changes a
  result and no test can create it.
* the box waits are no-ops (`wait_for_quiet` True, the lane lock and the per-turn guard empty): they read the real
  box (night_busy, memory, systemd) and can sleep for minutes. A test of the waits patches them itself."""
import contextlib
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live  # noqa: E402


class RealNetworkInTest(BaseException):
    """A lab test tried to reach the real service, or to read its token."""


@pytest.fixture(autouse=True)
def _never_the_real_box(monkeypatch, tmp_path):
    def refuse(*_a, **_k):
        raise RealNetworkInTest("a lab test tried a real HTTP request")

    def no_token():
        raise RealNetworkInTest("a lab test tried to read the service token")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(live, "_token", no_token)
    monkeypatch.setattr(live, "OFF_SWITCH", tmp_path / "zoe-test-LIVE_OFF")
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print: True)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)
    yield
