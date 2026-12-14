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
import contextlib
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


# ---- (f2) the suite's strict check: only the test's OWN code (the test, or a lambda / helper it defined) is excused --------------------------------------------
def test_strict_scope_excuses_only_the_tests_own_code(marks):
    import memory_door

    doors_on()
    assert count(kernel_door.stamps_now("memory")) == 0                       # the test itself is the entry point: allowed
    assert count(memory_actor.member(MEMBER).stamps) == 0
    helper = lambda: count(kernel_door.stamps_now("memory"))                   # noqa: E731  a closure the test defined and calls: still the test
    assert helper() == 0
    with pytest.raises(kernel_door.UnscopedSnapshot):                          # app code between the test and the snapshot
        memory_door._ids(memory_actor.Member(MEMBER, None), "r1", MEMBER, False)

    def setup(app):
        @app.get("/bare")
        async def bare():                                                      # a handler in a test file is NOT a test function
            return {"n": count(kernel_door.stamps_now("memory"))}

    app = FastAPI()                                                            # in-process request, NO scope middleware
    setup(app)
    with pytest.raises(kernel_door.UnscopedSnapshot):
        TestClient(app).get("/bare")


# ---- (g) the middleware cannot change what sits inside it: a failed SET-UP serves the app unscoped; the app's own errors propagate --
class _GateStandIn:
    """Plain ASGI layer just inside the scope (what ``RelayIngress`` is in production): answers 403 with a body, counts its calls."""
    calls: list = []

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        type(self).calls.append(1)
        if scope["path"] == "/blocked":
            await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"gate says no"})
            return
        await self.app(scope, receive, send)


def _gated(route_setup, monkeypatch) -> TestClient:
    monkeypatch.setattr(_GateStandIn, "calls", [])                       # a fresh list per test, restored after it (repo rule: no bare class mutation)

    def setup(app):
        route_setup(app)
        app.add_middleware(_GateStandIn)

    return app_with(setup)


def test_a_failed_scope_setup_serves_the_inner_layers_own_response_unscoped(marks, caplog, monkeypatch):
    doors_on()

    def boom():
        raise OSError("snapshot unavailable")

    scenarios._set(os_shadow, "stamp_snapshot", boom)

    with caplog.at_level(logging.WARNING, logger="middleware.request_scope"):
        resp = _gated(lambda app: None, monkeypatch).get("/blocked")
    assert (resp.status_code, resp.text) == (403, "gate says no")        # the gate's answer, not a 500
    assert _GateStandIn.calls == [1]                                       # the app ran once
    assert "OSError" in caplog.text and "snapshot unavailable" not in caplog.text


def test_an_error_raised_by_the_app_itself_still_propagates_and_the_app_runs_once(marks, monkeypatch):
    doors_on()
    ran = []

    def setup(app):
        @app.get("/explode")
        async def explode():
            ran.append(1)
            raise RuntimeError("app error")

    with pytest.raises(RuntimeError, match="app error"):
        _gated(setup, monkeypatch).get("/explode")
    assert ran == [1] and _GateStandIn.calls == [1]
    assert kernel_door._SCOPE.get() is None                                # the scope was exited


# ---- (h) a scheduled job runs in its own scope from its first statement, however it is registered --------------------------------
_JOB_SEEN: dict = {}


async def _scoped_job_probe():
    _JOB_SEEN["held_at_start"] = kernel_door._SCOPE.get() is not None
    _JOB_SEEN["first"] = count(kernel_door.stamps_now("memory"))
    await asyncio.sleep(0.01)
    os_shadow._forget_marks[MEMBER] += 1                                   # a forget is confirmed while the job awaits
    await asyncio.sleep(0.01)
    _JOB_SEEN["after"] = count(kernel_door.stamps_now("memory"))
    _JOB_SEEN["done"] = True


def _plain_job_probe():
    _JOB_SEEN["held_at_start"] = kernel_door._SCOPE.get() is not None
    _JOB_SEEN["done"] = True


async def _run_registered(fn, tmp_path):
    """Register ``fn`` the way production does (the scheduler built by ``proactive.scheduler``, a persisted job store, so the job
    is rebuilt from its stored reference when it fires) and wait for it to run."""
    from datetime import datetime, timedelta, timezone

    from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
    import proactive.scheduler as sched_mod

    _JOB_SEEN.clear()
    sched = sched_mod._build_scheduler(jobstores={"default": SQLAlchemyJobStore(url=f"sqlite:///{tmp_path / 'jobs.sqlite'}")},
                                       timezone="UTC")
    sched.start()
    try:
        sched.add_job(fn, trigger="date", run_date=datetime.now(timezone.utc) + timedelta(milliseconds=50), id="probe",
                      replace_existing=True)
        for _ in range(200):
            if _JOB_SEEN.get("done"):
                break
            await asyncio.sleep(0.05)
    finally:
        sched.shutdown(wait=False)
    return dict(_JOB_SEEN)


async def test_a_scheduled_job_runs_in_its_own_scope_from_its_first_statement(marks, tmp_path):
    doors_on()
    seen = await _run_registered(_scoped_job_probe, tmp_path)
    assert seen == {"held_at_start": True, "first": 0, "after": 0, "done": True}      # the forget did not move the job's stamp
    assert count(None) == 1


def _wrapper_depth(fn) -> int:
    """How many ``functools.wraps`` layers sit over the original (``__wrapped__`` links)."""
    depth = 0
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
        depth += 1
    return depth


async def test_with_every_door_off_a_scheduled_job_sets_no_scope(marks, tmp_path):
    doors_off()
    assert await _run_registered(_plain_job_probe, tmp_path) == {"held_at_start": False, "done": True}
    assert kernel_door.job(_plain_job_probe) is not _plain_job_probe
    once = kernel_door.job(_plain_job_probe)
    twice = kernel_door.job(once)
    assert twice is once and twice.__name__ == "_plain_job_probe"      # idempotent, name kept
    assert _wrapper_depth(twice) == 1                                   # exactly ONE wrapper (functools.wraps keeps the name when stacked)


def test_the_request_scope_is_the_outermost_middleware_main_adds():
    """Starlette makes the LAST ``add_middleware`` the outermost: the scope is taken before the relay gate, CORS, the logging
    middleware and any route (auth included)."""
    src = (SVC / "main.py").read_text("utf-8")
    added = [line.strip() for line in src.splitlines() if line.strip().startswith("app.add_middleware(")]
    assert added[-1] == "app.add_middleware(RequestScopeMiddleware)" and len(added) == 5
    mw = (SVC / "middleware" / "request_scope.py").read_text("utf-8")
    assert "BaseHTTPMiddleware" not in mw.split('"""')[2]


class _FakeJob:
    def __init__(self, func):
        self.func = func


def _submit_through_executor(monkeypatch, func):
    """Run ``func`` through the scheduler's executor hook (its ``submit_job``) with the base executor stubbed out; return the job
    as it would be handed to APScheduler, plus how many request scopes were opened."""
    from apscheduler.executors.asyncio import AsyncIOExecutor
    from proactive import scheduler as sched_mod

    opened = []
    real_fresh = kernel_door.fresh_scope

    @contextlib.contextmanager
    def spy():
        opened.append(1)
        with real_fresh():
            yield

    monkeypatch.setattr(kernel_door, "fresh_scope", spy)
    monkeypatch.setattr(AsyncIOExecutor, "submit_job", lambda self, job, run_times: None)
    job = _FakeJob(func)
    sched_mod._FreshScopeExecutor().submit_job(job, [])
    return job, opened


def test_with_every_door_off_the_job_is_called_directly_and_no_scope_is_made(marks, monkeypatch):
    doors_off()
    job, opened = _submit_through_executor(monkeypatch, _plain_job_probe)
    assert job.func is _plain_job_probe                      # not wrapped at all
    job.func()
    assert opened == []                                      # no scope created
    assert _JOB_SEEN["held_at_start"] is False


def test_with_a_door_on_the_job_is_wrapped_and_makes_a_scope(marks, monkeypatch):
    doors_on()
    job, opened = _submit_through_executor(monkeypatch, _plain_job_probe)
    assert job.func is not _plain_job_probe
    job.func()
    assert opened == [1]
    assert _JOB_SEEN["held_at_start"] is True


def _function_defined_in(filename: str, name: str):
    """A function called ``name`` whose code object claims to live in ``filename``; it asks the suite's strict guard."""
    ns: dict = {}
    exec(compile(f"def {name}(guard):\n    return guard()\n", filename, "exec"), ns)
    return ns[name]


def test_the_strict_guard_looks_through_a_wrapper_by_file_and_name_not_by_name_alone():
    guard = kernel_door.STRICT_SCOPE
    # control: the real wrapper (right file, right name) is looked through; the test is the entry, so strict is OFF
    assert guard is not None
    real = _function_defined_in(str(SVC / "memory_actor.py"), "member")
    assert real(guard) is False
    # a service function elsewhere that merely shares a transparent NAME is NOT looked through: strict stays ON
    for name in ("member", "stamps_now", "held_or_now", "note_actor", "rebind_actor"):
        impostor = _function_defined_in(str(SVC / "some_other_service.py"), name)
        assert impostor(guard) is True, name
