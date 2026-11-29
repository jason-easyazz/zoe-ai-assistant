"""Start-up warm-up of the unclear-turn check is gated on ``ZOE_UNCLEAR_TURN_NOTE``: flag off starts no thread and imports nothing new.

Negative control (run by hand): replace the ``if not flag(...)`` early return in ``main._schedule_unclear_turn_warm`` with ``pass``;
``test_flag_off_starts_nothing`` fails. Test 2 is the control for the flag-on side.
"""
from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.ci_safe


def _run(monkeypatch, value):
    import main
    import unclear_turn

    monkeypatch.setenv("ZOE_UNCLEAR_TURN_NOTE", value)
    calls = []
    monkeypatch.setattr(unclear_turn, "warm", lambda: calls.append(1) or True)

    async def go():
        started = main._schedule_unclear_turn_warm()
        await asyncio.sleep(0.05)
        return started

    return asyncio.run(go()), calls


def test_flag_off_starts_nothing(monkeypatch):
    started, calls = _run(monkeypatch, "0")
    assert started is False and calls == []


def test_flag_on_still_warms(monkeypatch):
    started, calls = _run(monkeypatch, "1")
    assert started is True and calls == [1]
