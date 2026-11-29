"""A one-slot FAKE brain on a virtual clock, plus the scripted day the flag-off test replays (``test_brain_gate.py``).

No model, no network, no real waiting: ``Sim`` owns the clock (``brain_slot_guard._clock`` and ``asyncio.sleep`` are pointed
at it) and time moves only when every task is blocked on a timer. ``FakeBrain`` is an ``httpx`` transport that serves ONE
request at a time in arrival order (llama-server's one slot) and records, per request, when it arrived, started and ended.
All names and words in here are invented.

Run as a script against ANY zoe-data tree to record the scripted day there (how the committed fixture was made from an
export of ``origin/main``; see ``fixtures/brain_gate/README.md``)::

    python3 tests/brain_gate_sim.py <path/to/services/zoe-data>  >  recording.json
"""
from __future__ import annotations

import asyncio
import heapq
import json
import os
import sys
from contextlib import nullcontext

BRAIN_URL = "http://127.0.0.1:11434/v1/chat/completions"
_real_sleep = asyncio.sleep
_SETTLE = 40   # loop passes with no timer fired before time is allowed to move


class Deadlock(AssertionError):
    """Tasks are still pending and nothing is waiting on the clock: they will never finish."""


class Sim:
    def __init__(self):
        self.t = 1000.0
        self.t0 = self.t
        self._timers: list = []
        self._n = 0
        self.events: list = []   # [seconds since start, what, who]

    def clock(self) -> float:
        return self.t

    def ev(self, what: str, who: str) -> None:
        self.events.append([round(self.t - self.t0, 3), what, who])

    async def sleep(self, delay, result=None):
        if delay <= 0:
            await _real_sleep(0)
            return result
        fut = asyncio.get_running_loop().create_future()
        self._n += 1
        heapq.heappush(self._timers, (self.t + delay, self._n, fut))
        await fut
        return result

    async def at(self, when: float) -> None:
        """Sleep until ``when`` seconds after the start."""
        await self.sleep(self.t0 + when - self.t)

    async def run(self, *coros, limit_s: float = 5000.0):
        tasks = [asyncio.ensure_future(c) for c in coros]
        try:
            while True:
                for _ in range(_SETTLE):
                    await _real_sleep(0)
                if all(t.done() for t in tasks):
                    break
                while self._timers and self._timers[0][2].done():
                    heapq.heappop(self._timers)   # a cancelled sleeper
                if not self._timers:
                    raise Deadlock("pending: %s" % [t for t in tasks if not t.done()])
                when, _, fut = heapq.heappop(self._timers)
                self.t = max(self.t, when)
                if self.t - self.t0 > limit_s:
                    raise Deadlock("still running after %d virtual seconds" % limit_s)
                fut.set_result(None)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [t.result() for t in tasks]

    def starts(self) -> list:
        return [who for _, what, who in self.events if what == "start"]

    def when(self, what: str, who: str) -> float:
        return next(t for t, w, x in self.events if w == what and x == who)


def install(sim: Sim, guard, setattr_=setattr) -> None:
    """Point the guard's clock and ``asyncio.sleep`` at the simulator (pass ``monkeypatch.setattr`` in a test)."""
    setattr_(guard, "_clock", sim.clock)
    setattr_(asyncio, "sleep", sim.sleep)


def make_brain(sim: Sim):
    import httpx

    class FakeBrain(httpx.AsyncBaseTransport):
        """One slot, first come first served. A request body is ``{"who": <name>, "service": <seconds>}``.

        The caller's ``httpx`` read timeout is honoured the way the real transport honours it: the timer starts when the
        request is handed to the transport, so time spent queued INSIDE the slot counts and time spent before the hand-off
        does not."""

        def __init__(self):
            self._slot = None

        async def handle_async_request(self, request):
            if self._slot is None:
                self._slot = asyncio.Lock()
            body = json.loads(request.content)
            who, service = body["who"], float(body["service"])
            arrived = sim.t
            sim.ev("arrive", who)
            try:
                async with self._slot:
                    sim.ev("start", who)
                    await sim.sleep(service)
                    read = (request.extensions.get("timeout") or {}).get("read")
                    if read is not None and sim.t - arrived > read:
                        sim.ev("timeout", who)
                        raise httpx.ReadTimeout("fake brain: read timeout", request=request)
                    sim.ev("end", who)
            except asyncio.CancelledError:
                sim.ev("cancelled", who)
                raise
            if body.get("stream"):
                async def chunks():
                    yield b"{}"

                return httpx.Response(200, content=chunks())
            return httpx.Response(200, json={"who": who})

    return FakeBrain()


async def post(brain, scheduler, label: str, who: str, service: float, *, timeout=None):
    """One brain call named ``label`` (the label ``brain_scheduler`` and the gate see)."""
    import httpx

    with scheduler.declare(label):
        async with httpx.AsyncClient(transport=brain, timeout=timeout) as c:
            return await c.post(BRAIN_URL, json={"who": who, "service": service})


async def scripted_day(sim: Sim, guard, scheduler, *, wake=lambda: None, foreground=lambda label: nullcontext()):
    """One invented stretch of household traffic, using only what ``origin/main`` has. Returns ``sim.events``.

    ``wake`` and ``foreground`` are the two hooks this change adds (``brain_gate.note_wake`` / ``brain_gate.foreground``); on
    ``main`` they do nothing, and with the flag off they must change nothing.
    """
    brain = make_brain(sim)

    async def unguarded(at, label, who, service):
        await sim.at(at)
        try:
            await post(brain, scheduler, label, who, service)
            sim.ev("done", who)
        except Exception as exc:  # noqa: BLE001
            sim.ev("failed:" + type(exc).__name__, who)

    async def guarded(at, label, who, service):
        await sim.at(at)
        await guard.run_background(label, lambda: post(brain, scheduler, label, who, service))
        sim.ev("done", who)

    async def flue_turn(at, who, rounds, tool_s):
        await sim.at(at)
        guard.turn_started()
        try:
            for i, service in enumerate(rounds):
                await post(brain, scheduler, "turn:" + who, "%s.r%d" % (who, i + 1), service)
                if i + 1 < len(rounds):
                    await sim.sleep(tool_s)   # a tool runs; nothing is on the model
        finally:
            guard.turn_finished()
        sim.ev("done", who)

    async def core_turn(at, who, service):
        await sim.at(at)
        with foreground("zoe_core_turn"):
            await post(brain, scheduler, "zoe_agent._llm_call", who, service)
        sim.ev("done", who)

    async def wake_at(at):
        await sim.at(at)
        wake()
        sim.ev("wake", "panel")

    await sim.run(
        unguarded(0.0, "memory_digest._facts_call", "facts-1", 5.0),
        wake_at(1.0),
        flue_turn(2.0, "turn-a", [1.0, 1.5], 3.0),
        unguarded(2.5, "proactive.composer.compose_message", "nudge-1", 2.0),
        guarded(3.0, "turn_digest", "digest-1", 0.5),
        guarded(3.2, "person_extractor_llm", "people-1", 0.5),
        unguarded(12.0, "ui_compose.compose_card", "card-1", 4.0),
        wake_at(13.0),
        unguarded(13.5, "memory_digest._is_contradiction", "judge-1", 0.3),
        flue_turn(15.0, "turn-b", [2.0], 0.0),
        core_turn(40.0, "core-1", 1.0),
        unguarded(40.2, "user_portrait._call_llm_for_portrait", "portrait-1", 6.0),
        unguarded(300.0, "memory_digest._emotional_call", "moments-1", 1.0),
    )
    return sim.events


def record(service_dir: str) -> list:
    """Run the scripted day against the zoe-data tree at ``service_dir`` (flag untouched: whatever that tree does by default)."""
    sys.path.insert(0, service_dir)
    for k in ("GEMMA_SERVER_URL", "ZOE_BRAIN_GATE", "ZOE_BRAIN_SLOT_GUARD"):
        os.environ.pop(k, None)
    os.environ.update(ZOE_BRAIN_SCHEDULER="log", ZOE_BRAIN_SLOT_QUIET_S="45", ZOE_BRAIN_SLOT_MAX_DEFER_S="240")
    import brain_scheduler
    import brain_slot_guard

    sim = Sim()
    install(sim, brain_slot_guard)
    brain_scheduler.install()

    async def main():
        return await scripted_day(sim, brain_slot_guard, brain_scheduler)

    return asyncio.run(main())


if __name__ == "__main__":
    json.dump(record(sys.argv[1]), sys.stdout, indent=0)
    sys.stdout.write("\n")
