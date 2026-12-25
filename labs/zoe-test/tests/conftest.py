"""Every lab test runs with the live gate OPEN in code (live.LIVE_RUNS_OPEN), so nothing here may reach the real box.

Autouse, for every test in this directory:
* a real HTTP request (``urllib.request.urlopen``) raises ``RealNetworkInTest``, and so does reading the service token
  (``live._token``). It is a BaseException, so no ``except Exception`` in the runner or the client can swallow it, and
  ``http_transport`` cannot turn it into an ordinary transport failure. A test that wants "the service is unreachable"
  patches urlopen itself, inside the test. The household-state count (statecount) has no credential file and cannot
  connect; a test of it puts a fake in statecount.COUNTER.
* the manual off switch points at this test's own temp directory, so the owner's real switch file never changes a
  result and no test can create it.
* the box waits are no-ops (`wait_for_quiet` True, the lane lock and the per-turn guard empty): they read the real
  box (night_busy, memory, systemd) and can sleep for minutes. A test of the waits opts back in to the REAL functions
  (captured here as REAL_WAIT_FOR_QUIET, REAL_LANE_LOCK, REAL_TURN_GUARD) and injects every probe; every DEFAULT probe
  (clock, sleep, night_busy, voice probe, deploy lock, dreaming, memory) raises RealNetworkInTest, so a probe a test
  forgot to inject can never read or wait on the real box."""
import contextlib
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live  # noqa: E402
import statecount  # noqa: E402


class RealNetworkInTest(BaseException):
    """A lab test tried to reach the real service, or to read its token, or to read the real box."""


REAL_WAIT_FOR_QUIET, REAL_LANE_LOCK, REAL_TURN_GUARD = live.wait_for_quiet, live.lane_lock, live.turn_guard
REAL_QUIET_NOW = live.quiet_now
REAL_REQ = live.Client._req
REAL_CONNECT = statecount._connect


class FakeShapeMismatch(BaseException):
    """A fake answered a 2xx reply that is not the service's recorded real shape (tests/shapes.py)."""


def pytest_configure(config):
    config.addinivalue_line("markers", "bad_shape: the test sends a deliberately malformed service reply")


def _real_box(name):
    def refuse(*_a, **_k):
        raise RealNetworkInTest(f"a lab test tried to read the real box: probe {name!r} was not injected")
    return refuse


@pytest.fixture(autouse=True)
def _fakes_answer_real_shapes(request, monkeypatch):
    """Every 2xx object a fake answers must be the service's recorded real shape for that route (tests/shapes.py,
    pinned to the service's code by services/zoe-data/tests/test_zoe_test_reply_contract.py). A test that sends a
    deliberately bad shape is marked bad_shape. A BaseException, so no runner catch can swallow it."""
    if request.node.get_closest_marker("bad_shape") is not None:
        yield
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import shapes

    def checked(self, method, path, user, body=None, timeout=60, on_response=None):
        code, resp = REAL_REQ(self, method, path, user, body, timeout, on_response)
        found = live.match_route(method, path)
        if found and 200 <= code < 300 and isinstance(resp, dict):
            bad = shapes.problems((method, found[0]), resp)
            if bad:
                raise FakeShapeMismatch(f"{method} {found[0]}: {bad}")
        return code, resp
    monkeypatch.setattr(live.Client, "_req", checked)
    yield


@pytest.fixture(autouse=True)
def _never_the_real_box(monkeypatch, tmp_path):
    def refuse(*_a, **_k):
        raise RealNetworkInTest("a lab test tried a real HTTP request")

    def no_token():
        raise RealNetworkInTest("a lab test tried to read the service token")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(live, "_token", no_token)
    monkeypatch.setattr(live, "OFF_SWITCH", tmp_path / "zoe-test-LIVE_OFF")
    monkeypatch.setattr(live, "DEFAULT_PROBES", {k: _real_box(k) for k in live.DEFAULT_PROBES})
    async def no_database(_dsn):
        raise RealNetworkInTest("a lab test tried to connect to a database")
    # no count credential, also for a runner started as a real process (the variable is inherited), and no connection
    monkeypatch.setenv(statecount.ENV_FILE_VAR, str(tmp_path / "no-count.env"))
    monkeypatch.setattr(statecount, "_connect", no_database)
    monkeypatch.setattr(live, "wait_for_quiet", lambda log=print, probes=None: True)
    monkeypatch.setattr(live, "quiet_now", lambda probes=None: None)    # `run --plan` reads no box (REAL_QUIET_NOW)
    monkeypatch.setattr(live, "lane_lock", contextlib.nullcontext)
    monkeypatch.setattr(live, "turn_guard", contextlib.nullcontext)
    monkeypatch.setattr(live.time, "sleep", lambda s: None)        # a real client's polling sleeps (drain, settle)
    yield


@pytest.fixture(autouse=True)
def _record_who_chatted(monkeypatch):
    """shapes.CHATTED: the users this test's clients sent a chat turn as (for fakes answering capture-status as the
    service does: 0 / 0 for a user that never chatted)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import shapes
    shapes.CHATTED.clear()
    shapes.ROWS_REMOVED.clear()
    real = live.Client.chat

    def chat(self, user, *a, **k):
        shapes.CHATTED[user] = shapes.CHATTED.get(user, 0) + 1
        return real(self, user, *a, **k)
    monkeypatch.setattr(live.Client, "chat", chat)
    yield
    shapes.CHATTED.clear()
