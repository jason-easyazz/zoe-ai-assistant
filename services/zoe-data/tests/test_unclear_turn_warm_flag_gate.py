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


def test_start_up_warm_runs_in_a_worker_thread_not_on_the_loop(monkeypatch):
    """Runs the real ``_schedule_unclear_turn_warm`` with the hand-off spied: warm must go through ``asyncio.to_thread`` and run
    on a thread other than the loop's. Negative control: call ``unclear_turn.warm()`` directly in the scheduler -> the to_thread
    spy sees nothing and the thread ids match -> red."""
    import threading

    import main
    import unclear_turn

    monkeypatch.setenv("ZOE_UNCLEAR_TURN_NOTE", "1")
    seen = {}
    monkeypatch.setattr(unclear_turn, "warm", lambda: seen.setdefault("warm_thread", threading.get_ident()) and True)
    real_to_thread = asyncio.to_thread
    handed = []

    async def spy(fn, *a, **k):
        handed.append(fn)
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(asyncio, "to_thread", spy)

    async def go():
        loop_thread = threading.get_ident()
        assert main._schedule_unclear_turn_warm() is True
        await asyncio.sleep(0.1)
        return loop_thread

    loop_thread = asyncio.run(go())
    assert handed == [unclear_turn.warm] and seen["warm_thread"] != loop_thread


def test_lifespan_calls_the_start_up_warm():
    """Running ``lifespan`` for real needs the database and the whole service, so this pins the call by AST: a call to
    ``_schedule_unclear_turn_warm`` sits in ``main.lifespan``'s own body. Negative control: delete that call -> red."""
    import ast
    import inspect
    import textwrap

    import main

    tree = ast.parse(textwrap.dedent(inspect.getsource(main.lifespan)))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
             and n.func.id == "_schedule_unclear_turn_warm"]
    assert len(calls) == 1
