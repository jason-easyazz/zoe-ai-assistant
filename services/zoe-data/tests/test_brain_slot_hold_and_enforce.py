"""F3 of the 2026-12-05 brain prompt-cache work.

* ``ZOE_BRAIN_SLOT_HOLD_WHILE_HOT``: ``max_defer_s`` no longer releases a post-turn helper into a conversation that is still hot
  (13 ``released_max`` bursts in the window, each swapping the conversation out of the one slot mid-pause), bounded by
  ``ZOE_BRAIN_SLOT_HOLD_MAX_S``.
* ``ZOE_BRAIN_SCHEDULER=enforce``: a refused daytime idle call is an ``httpx.ConnectError``, so idle callers that catch only the
  transport errors they treat as "model unreachable, try later" (``night_mind``) take that path instead of failing as unknown.
* Idle runs are counted (``STATS["idle_runs"]``) for the prefix keeper's roster.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

import brain_scheduler as bs
import brain_slot_guard as g

pytestmark = pytest.mark.ci_safe


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    g.reset()
    monkeypatch.setattr(g, "_clock", c)
    monkeypatch.setenv(g.ENV, "on")
    monkeypatch.setenv(g.ENV_QUIET_S, "180")
    monkeypatch.setenv(g.ENV_MAX_DEFER_S, "240")
    monkeypatch.delenv("ZOE_BRAIN_SLOT_HOLD_WHILE_HOT", raising=False)
    monkeypatch.delenv("ZOE_BRAIN_SLOT_HOLD_MAX_S", raising=False)
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        c.t += s
        # a conversation that keeps talking: a new turn every 120 s keeps it hot until t=2000
        if c.t < 2000.0 and int(c.t) % 120 == 0:
            g.turn_started()
            g.turn_finished()
        await real_sleep(0)

    monkeypatch.setattr(g.asyncio, "sleep", fake_sleep)
    yield c
    g.reset()


async def _helper(ran, clock):
    async with g.background_slot("turn_digest"):
        ran.append(clock.t)


async def test_hold_while_hot_waits_for_the_quiet_window_not_max_defer(clock, monkeypatch):
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_WHILE_HOT", "1")
    ran = []
    g.turn_started()
    g.turn_finished()
    await asyncio.wait_for(_helper(ran, clock), 10)
    assert ran and ran[0] >= 2000.0, "released only once the conversation went quiet"
    assert g.STATS["released_max"] == 0 and g.STATS["released_quiet"] == 1


async def test_control_without_the_flag_max_defer_releases_into_the_hot_conversation(clock):
    ran = []
    g.turn_started()
    g.turn_finished()
    await asyncio.wait_for(_helper(ran, clock), 10)
    assert ran[0] < 1300.0 and g.STATS["released_max"] == 1   # 240 s after it queued, mid-conversation


async def test_the_hard_ceiling_still_releases_an_endless_conversations_helpers(clock, monkeypatch):
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_WHILE_HOT", "1")
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_MAX_S", "600")
    ran = []
    g.turn_started()
    g.turn_finished()
    await asyncio.wait_for(_helper(ran, clock), 10)
    assert 1600.0 <= ran[0] < 2000.0 and g.STATS["released_max"] == 1


async def test_the_hold_ceiling_is_hard_even_when_max_defer_is_longer_or_preemption_restarts_it(clock, monkeypatch):
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_WHILE_HOT", "1")
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_MAX_S", "600")
    monkeypatch.setenv(g.ENV_MAX_DEFER_S, "5000")                # longer than the ceiling
    ran = []
    g.turn_started()
    g.turn_finished()
    await asyncio.wait_for(_helper(ran, clock), 10)
    assert 1600.0 <= ran[0] < 1700.0 and g.STATS["released_max"] == 1


async def test_the_hold_ceiling_counts_from_the_first_wait_across_a_preemption(clock, monkeypatch):
    """A background call is released at the ceiling, runs, is PREEMPTED by a household turn, and retries: the retry must not get a fresh
    ceiling (that would stretch the total hold to twice HOLD_MAX_S)."""
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_WHILE_HOT", "1")
    monkeypatch.setenv("ZOE_BRAIN_SLOT_HOLD_MAX_S", "600")
    starts = []

    async def call():
        starts.append(clock.t)
        if len(starts) == 1:
            g.turn_started()           # a household turn arrives while we hold the slot: it preempts this call
            g.turn_finished()
            await asyncio.Event().wait()   # still running when the preemption lands: it is cancelled and retried
        return "ok"

    g.turn_started()
    g.turn_finished()                  # the conversation is hot from t=1000
    assert await asyncio.wait_for(g.run_background("turn_digest", call), 10) == "ok"
    assert len(starts) == 2, "the first attempt was preempted and retried"
    assert 1600.0 <= starts[0] < 1700.0, "first release at HOLD_MAX_S from the first wait"
    assert starts[1] < 1800.0, "the retry is not given a second full ceiling (a reset would put it past 2100)"


def test_enforce_refusal_is_a_connect_error():
    err = bs.BrainSchedulerDeferred("proactive.composer.compose_message")
    assert isinstance(err, httpx.ConnectError) and isinstance(err, httpx.HTTPError)


def test_enforce_makes_night_mind_see_an_unreachable_model_not_an_unknown_failure(monkeypatch):
    import night_mind

    monkeypatch.setenv("ZOE_BRAIN_SCHEDULER", "enforce")
    monkeypatch.setenv("ZOE_BRAIN_SCHEDULER_DAY", "00:00-24:00")      # always daytime
    monkeypatch.setattr(night_mind, "_LLM", None)
    # Never the network: the real transport is replaced BEFORE the scheduler wraps it, so if the scheduler fails to refuse the call,
    # the call lands here (recorded, loud) and never reaches a live llama-server whatever GEMMA_SERVER_URL says.
    reached = []

    async def _no_network(self, request, *a, **kw):
        reached.append(str(request.url))
        raise AssertionError("the scheduler let a brain request reach the transport: " + str(request.url))

    monkeypatch.setattr(httpx.AsyncClient, "send", _no_network)
    bs.reset()
    bs.install()
    try:
        cfg = night_mind.config_from_env(url="http://127.0.0.1:11434")
        with pytest.raises(night_mind.ModelUnreachable):
            asyncio.run(night_mind._complete([{"role": "user", "content": "x"}], 8, cfg, {"prompt_tokens": 0, "completion_tokens": 0}))
    finally:
        bs.uninstall()
    assert reached == [], "the refused call must never reach the transport"
    assert bs.STATS["deferred"] == 1 and bs.STATS["idle_runs"] == 0   # refused before the slot: not an idle run


def test_idle_runs_count_calls_that_reach_the_slot(monkeypatch):
    monkeypatch.setenv("ZOE_BRAIN_SCHEDULER", "log")
    monkeypatch.setenv("ZOE_BRAIN_SCHEDULER_DAY", "00:00-24:00")
    bs.reset()
    bs.admit("proactive.composer.compose_message")
    bs.admit("zoe_agent.run")                                        # a person's turn: not idle
    assert bs.STATS["idle_runs"] == 1
