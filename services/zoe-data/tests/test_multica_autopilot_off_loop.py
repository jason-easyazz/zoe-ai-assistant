"""The Multica autopilot sync never blocks the event loop building its HTTP clients.

``httpx.AsyncClient()`` builds its TLS context (reads and parses the CA bundle) in its constructor, synchronously. The sync builds one client per
autopilot, so on the single zoe-data loop each one was a stall attributed to ``get_autopilot_triggers``.
"""
from __future__ import annotations

import asyncio
import time

import pytest

import multica_autopilot_sync as mas

pytestmark = pytest.mark.ci_safe

_BUILD_S = 0.4      # the stubbed TLS context's synchronous cost
_LIMIT_S = 0.2      # a blocked loop shows a gap of at least _BUILD_S; half of it leaves room for a busy runner


class _Response:
    def raise_for_status(self):
        return None

    def json(self):
        return {"autopilots": [{"id": "ap-1"}], "triggers": [{"cron_expression": "0 8 * * *"}], "issues": []}


_CONTEXT = object()


def _slow_context():
    time.sleep(_BUILD_S)
    return _CONTEXT


class _Client:
    """Like httpx's: without a ready context it builds one itself, on whatever thread constructs it."""

    built = 0

    def __init__(self, **kwargs):
        assert kwargs.pop("timeout") == mas._TIMEOUT
        context = kwargs.pop("verify", None) or _slow_context()
        assert context is _CONTEXT and not kwargs    # httpx's own default context: certificate checks are not relaxed
        type(self).built += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, *_args, **_kwargs):
        return _Response()


async def _worst_gap(call):
    """(the longest time the loop went without running a 10 ms ticker while ``call()`` ran, its result)."""
    worst, done = 0.0, False

    async def _tick():
        nonlocal worst
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            worst, last = max(worst, now - last), now

    ticker = asyncio.create_task(_tick())
    await asyncio.sleep(0)
    result = await call()
    done = True
    await ticker
    return worst, result


@pytest.fixture(autouse=True)
def _slow_client(monkeypatch):
    _Client.built = 0
    monkeypatch.setattr(mas, "_is_configured", lambda: True)
    monkeypatch.setattr(mas.httpx, "create_ssl_context", _slow_context)
    monkeypatch.setattr(mas.httpx, "AsyncClient", _Client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call, expected",
    [
        (lambda: mas.get_autopilot_triggers("ap-1"), [{"cron_expression": "0 8 * * *", "cron": "0 8 * * *"}]),
        (mas.get_multica_autopilots, [{"id": "ap-1"}]),
        (lambda: mas.close_stale_autopilot_wrappers(statuses=("todo",)), 0),
    ],
    ids=["triggers", "autopilots", "stale-wrappers"],
)
async def test_building_the_client_does_not_block_the_loop(call, expected):
    gap, result = await _worst_gap(call)
    assert result == expected and _Client.built == 1
    assert gap < _LIMIT_S, f"the loop stood still for {gap:.3f} s"


@pytest.mark.asyncio
async def test_control_the_old_shape_blocks_and_the_probe_sees_it(monkeypatch):
    async def _no_context():
        return None     # the client then builds its own, as it did before

    monkeypatch.setattr(mas, "_tls", _no_context)
    gap, result = await _worst_gap(lambda: mas.get_autopilot_triggers("ap-1"))
    assert result and gap >= _BUILD_S * 0.9
