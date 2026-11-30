"""The Zoe OS request scope (``kernel_door.request_scope``, ``middleware/request_scope.py``): ONE erase-stamp snapshot per request,
taken as the request BEGINS, before anything is awaited, and given back by every ``stamps_now`` of that request.

Invented member ids only. Flags go through ``memory_scenarios._setenv`` / ``_set`` (restored by the fixture), never ``monkeypatch``.

Negative controls run (each restored exactly, confirmed with ``git diff``):
  1. ``kernel_door.stamps_now`` ignoring the scope (always a fresh snapshot) -> the HTTP, the websocket and the voice-route tests fail;
  2. the websocket test's scope opened per CONNECTION (around the receive loop) -> the websocket test fails;
  3. the doors-off early return removed from ``kernel_door.request_scope`` -> the doors-off test fails.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient

import kernel_door
import memory_actor
import memory_scenarios as scenarios
import os_shadow
from middleware.request_scope import RequestScopeMiddleware

pytestmark = pytest.mark.ci_safe
SVC = Path(__file__).resolve().parents[1]
MEMBER = "mem_0a1b2c"


@pytest.fixture
def marks():
    os_shadow._forget_marks.clear()
    yield os_shadow._forget_marks
    scenarios._restore()
    os_shadow._forget_marks.clear()


def doors_on():
    scenarios._setenv(os_shadow.MEMORY_FLAG, "kernel")
    scenarios._setenv(os_shadow.LISTS_FLAG, "kernel")


def doors_off():
    for area in os_shadow.AREAS.values():
        scenarios._setenv(area.flag, "off")


def count(stamps) -> int:
    return os_shadow.erase_stamp(MEMBER, stamps)[1]


def app_with(route_setup) -> TestClient:
    app = FastAPI()
    route_setup(app)
    app.add_middleware(RequestScopeMiddleware)
    return TestClient(app)


# ---- (a) through the real ASGI stack: the stamp after an await is the one from when the request began --------------------------
def test_a_forget_confirmed_while_the_request_awaits_its_auth_does_not_move_the_requests_stamp(marks):
    doors_on()

    async def auth():                       # the request's auth await: the member's forget is confirmed meanwhile
        await asyncio.sleep(0)
        marks[MEMBER] += 1
        await asyncio.sleep(0)
        return MEMBER

    def setup(app):
        @app.post("/act")
        async def act(who: str = Depends(auth)):
            await asyncio.sleep(0)
            return {"member": count(memory_actor.member(who).stamps), "lists": count(kernel_door.stamps_now("lists"))}

    assert app_with(setup).post("/act").json() == {"member": 0, "lists": 0}
    assert count(None) == 1                 # the forget did land, during the request


# ---- (b) every door off: nothing taken, nothing set -------------------------------------------------------------------------------
def test_with_every_door_off_the_middleware_takes_nothing_and_sets_nothing(marks):
    doors_off()
    taken = []
    real = os_shadow.stamp_snapshot
    scenarios._set(os_shadow, "stamp_snapshot", lambda: taken.append(1) or real())

    def setup(app):
        @app.get("/look")
        async def look():
            return {"held": kernel_door._SCOPE.get() is not None, "stamps": kernel_door.stamps_now("memory")}

    assert app_with(setup).get("/look").json() == {"held": False, "stamps": None}
    with kernel_door.request_scope():
        assert kernel_door._SCOPE.get() is None
    assert taken == []


# ---- (c) an explicitly handed snapshot wins over the scope's ----------------------------------------------------------------------
async def test_an_explicitly_handed_snapshot_wins_over_the_requests(marks):
    doors_on()
    import memory_door

    sent = []

    async def ask_door(area, verb, user_id, **kw):
        sent.append(kw["stamps_at"])
        return "allow", "-", 1, {}

    scenarios._set(os_shadow, "ask_door", ask_door)
    explicit = {MEMBER: 7}
    with kernel_door.request_scope():
        marks[MEMBER] += 1                                   # the scope's snapshot (0) is not the live count (1) any more
        await kernel_door.gate("memory", "memory.remember", actor=MEMBER, target="r1", owner=MEMBER, household=False,
                               stamps_at=explicit, refused=kernel_door.Refused)
        assert sent == [explicit]
        assert memory_door._ids(memory_actor.Member(MEMBER, explicit), "r1", MEMBER, False)[1]["stamps_at"] is explicit
        held = memory_door._ids(memory_actor.Member(MEMBER, None), "r1", MEMBER, False)[1]["stamps_at"]
        assert count(held) == 0 and held is kernel_door._SCOPE.get()        # none handed: the request's, not a fresh copy


# ---- (d) a socket is scoped per inbound MESSAGE, never per connection --------------------------------------------------------------
def test_a_socket_takes_a_snapshot_per_message_not_per_connection(marks):
    doors_on()

    def setup(app):
        @app.websocket("/ws")
        async def ws(socket: WebSocket):
            await socket.accept()
            await socket.send_json({"connection_scoped": kernel_door._SCOPE.get() is not None})   # the middleware opens none
            try:
                while True:
                    text = await socket.receive_text()
                    with kernel_door.request_scope():
                        if text == "forget":
                            marks[MEMBER] += 1               # confirmed while THIS message is being handled
                        await asyncio.sleep(0)
                        await socket.send_json({"msg": text, "count": count(kernel_door.stamps_now("lists"))})
            except WebSocketDisconnect:
                pass

    with app_with(setup).websocket_connect("/ws") as socket:
        assert socket.receive_json() == {"connection_scoped": False}
        socket.send_text("one")
        assert socket.receive_json() == {"msg": "one", "count": 0}
        socket.send_text("forget")                           # a forget confirmed while a message is handled: that message keeps its stamp
        assert socket.receive_json() == {"msg": "forget", "count": 0}
        socket.send_text("two")                              # the next message on the SAME connection takes its own
        assert socket.receive_json() == {"msg": "two", "count": 1}


# ---- (e) spawned tasks: one that finishes the request's work inherits; one that outlives it opens its own -----------------------
async def test_a_spawned_task_inherits_the_requests_snapshot_and_a_fresh_one_takes_its_own(marks):
    doors_on()

    async def post_turn_step():
        await asyncio.sleep(0)
        return count(kernel_door.stamps_now("memory"))

    @kernel_door.fresh
    async def deferred_job():
        await asyncio.sleep(0)
        return count(kernel_door.stamps_now("memory"))

    @kernel_door.detached
    async def long_loop():
        return kernel_door._SCOPE.get()

    with kernel_door.request_scope():
        marks[MEMBER] += 1                                   # after the request began
        inherited = asyncio.create_task(post_turn_step())
        own = asyncio.create_task(deferred_job())
        loop = asyncio.create_task(long_loop())
        assert (await inherited, await own, await loop) == (0, 1, None)
        assert count(kernel_door.stamps_now("memory")) == 0                     # the request's own scope is untouched


# ---- (f) a snapshot outside any scope fails loudly in the tests; production falls back, counted and logged ------------------------
def test_an_unscoped_snapshot_raises_in_the_tests_and_is_counted_in_production(marks, caplog):
    doors_on()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:          # service code with no test of its own on the stack
        with pytest.raises(kernel_door.UnscopedSnapshot, match="ZOE_OS_SCOPE missing="):
            pool.submit(kernel_door.stamps_now, "lists").result()
        with pytest.raises(kernel_door.UnscopedSnapshot):
            pool.submit(kernel_door.held_or_now).result()
        scenarios._set(kernel_door, "STRICT_SCOPE", None)            # production
        scenarios._set(kernel_door, "UNSCOPED", type(kernel_door.UNSCOPED)())
        with caplog.at_level(logging.WARNING, logger="kernel_door"):
            assert pool.submit(kernel_door.stamps_now, "lists").result() == {}
        assert sum(kernel_door.UNSCOPED.values()) == 1 and "ZOE_OS_SCOPE missing=" in caplog.text
    doors_off()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:          # every door off: no snapshot at all, so nothing to scope
        assert pool.submit(kernel_door.stamps_now).result() is None


def test_the_request_scope_is_the_outermost_middleware_main_adds():
    """Starlette makes the LAST ``add_middleware`` the outermost: the scope is taken before the relay gate, CORS, the logging
    middleware and any route (auth included)."""
    src = (SVC / "main.py").read_text("utf-8")
    added = [line.strip() for line in src.splitlines() if line.strip().startswith("app.add_middleware(")]
    assert added[-1] == "app.add_middleware(RequestScopeMiddleware)" and len(added) == 4
    mw = (SVC / "middleware" / "request_scope.py").read_text("utf-8")
    assert "BaseHTTPMiddleware" not in mw.split('"""')[2]
