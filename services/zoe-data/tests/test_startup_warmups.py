"""A6 step 2: the two start-up stalls the stall recorder caught after a restart move off the event loop.

* HTTP: the first httpx request of a process imports the connection pool / HTTP/1.1 / async backend modules inside
  ``AsyncClient.send``. Proof is deterministic, not a timing guess: in a fresh process, the first real request after
  ``warm_http_stack_sync`` (run in a thread) loads NO new module on the loop; the negative control without it loads several.
* Routes: FastAPI builds an included router's route table (pydantic fields) on the first request matched against it.
  After ``prebuild_route_tables`` (in a thread) the first request finds it built; the control without it builds it on the loop.
* Failure injected (raises, hangs): start-up and the first request still work, nothing raises.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import pytest

import startup_warmups

pytestmark = pytest.mark.ci_safe

SERVICE = Path(__file__).resolve().parents[1]
_HTTP_CHILD = r"""
import asyncio, sys
sys.path.insert(0, sys.argv[1])
async def handle(r, w):
    await r.readuntil(b"\r\n\r\n"); w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"); await w.drain(); w.close()
async def main():
    import httpx, startup_warmups
    if sys.argv[2] == "warm":
        assert await asyncio.to_thread(startup_warmups.warm_http_stack_sync)
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    before = set(sys.modules)
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.get(f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}/health")
    srv.close()
    print(r.status_code, len(set(sys.modules) - before))
asyncio.run(main())
"""


def _first_request_new_modules(mode: str) -> tuple[int, int]:
    r = subprocess.run([sys.executable, "-c", _HTTP_CHILD, str(SERVICE), mode], capture_output=True, text=True,
                       timeout=120, env={"PATH": "/usr/bin:/bin"})
    status, new = r.stdout.strip().splitlines()[-1].split()
    return int(status), int(new)


def test_after_the_http_warm_up_the_first_request_loads_nothing_on_the_loop():
    assert _first_request_new_modules("warm") == (200, 0)


def test_negative_control_without_it_the_first_request_imports_on_the_loop():
    status, new = _first_request_new_modules("cold")
    assert status == 200 and new >= 3, new


from pydantic import BaseModel  # noqa: E402


class Body(BaseModel):  # module level: the file uses postponed annotations, so FastAPI must resolve "Body" by name
    text: str
    count: int = 0


def _app():
    from fastapi import APIRouter, FastAPI

    router = APIRouter()

    @router.post("/echo")
    async def echo(body: Body) -> dict:
        return {"n": body.count}

    app = FastAPI()
    app.include_router(router, prefix="/api")
    return app


def _included(app):
    return [r for r in app.routes if callable(getattr(r, "effective_candidates", None))]


async def _post(app):
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return (await c.post("/api/echo", json={"text": "x", "count": 2})).json()


async def test_route_tables_are_built_before_the_first_request():
    app = _app()
    lazy = _included(app)
    if not lazy:
        pytest.skip("this FastAPI builds route tables at include time: nothing is lazy")
    assert all(r._effective_candidates_version is None for r in lazy)       # negative control: still lazy
    assert await asyncio.to_thread(startup_warmups.prebuild_route_tables, app) == len(lazy)
    built = [r._effective_candidates_version for r in lazy]
    assert None not in built
    assert await _post(app) == {"n": 2}
    assert [r._effective_candidates_version for r in lazy] == built        # the first request built nothing new


async def test_negative_control_without_the_prebuild_the_first_request_builds_the_table():
    app = _app()
    lazy = _included(app)
    if not lazy:
        pytest.skip("this FastAPI builds route tables at include time: nothing is lazy")
    assert await _post(app) == {"n": 2}
    assert all(r._effective_candidates_version is not None for r in lazy)   # built ON the request


async def test_a_failing_prebuild_never_raises_and_the_first_request_still_works(monkeypatch):
    app = _app()
    for r in _included(app):
        monkeypatch.setattr(r, "effective_candidates", lambda: (_ for _ in ()).throw(RuntimeError("boom")), raising=False)
    assert await asyncio.to_thread(startup_warmups.prebuild_route_tables, app) == 0
    monkeypatch.undo()
    assert await _post(app) == {"n": 2}


def test_a_failing_or_hanging_http_warm_up_returns_false_within_its_bound(monkeypatch):
    async def boom():
        raise OSError("no loopback")

    monkeypatch.setattr(startup_warmups, "_once", boom)
    assert startup_warmups.warm_http_stack_sync() is False

    async def hang():
        await asyncio.sleep(30)

    monkeypatch.setattr(startup_warmups, "_once", hang)
    t0 = time.monotonic()
    assert startup_warmups.warm_http_stack_sync(timeout_s=0.3) is False
    assert time.monotonic() - t0 < 2.0


async def test_the_readiness_probe_runs_even_when_the_warm_up_fails(monkeypatch):
    import main

    calls = []

    async def ready(timeout_s=2.0):
        calls.append(timeout_s)
        return {"ok": True}

    def boom(*a, **k):
        raise RuntimeError("warm-up broke")

    monkeypatch.setattr(main, "_check_brain_ready", ready)
    monkeypatch.setattr(startup_warmups, "warm_http_stack_sync", boom)
    await asyncio.wait_for(main._wait_for_brain_startup(), 5)
    assert calls == [2.0]

    monkeypatch.setattr(startup_warmups, "WARM_TIMEOUT_S", 0.2)
    monkeypatch.setattr(startup_warmups, "warm_http_stack_sync", lambda *a, **k: time.sleep(3))
    t0 = time.monotonic()
    await asyncio.wait_for(main._wait_for_brain_startup(), 5)              # a hung warm-up costs at most its bound
    assert calls == [2.0, 2.0] and time.monotonic() - t0 < 1.5


def test_safety_patterns_are_built_by_the_start_up_warm_not_the_first_turn():
    """First sound, 2026-12-05: medical_safety's lazy regexes cost 450-763 ms of event-loop block on the first voice turn after
    every restart (13 of 72 turns). The start-up warm builds them in a thread; startup wires it off the loop."""
    import inspect
    import main
    import medical_safety

    medical_safety._sa_present_re.cache_clear()
    assert medical_safety._sa_present_re.cache_info().currsize == 0
    assert startup_warmups.warm_safety_patterns() is True
    assert medical_safety._sa_present_re.cache_info().currsize == 1, "the self-assessment pattern was not built by the warm"
    src = inspect.getsource(main)
    assert "asyncio.to_thread(startup_warmups.warm_safety_patterns)" in src


# -- the registered-address report: a stalled database never holds start-up ----------------------------------------------------

def _hang_the_pool(monkeypatch):
    import contextlib

    import db_pool

    asked = []

    @contextlib.asynccontextmanager
    async def hanging():
        asked.append(1)
        await asyncio.sleep(3600)                                    # a pool that never hands out a connection
        yield None
    monkeypatch.setattr(db_pool, "get_db_ctx", hanging)
    return asked


def _main_report_block():
    """The exact ``try`` block main's lifespan runs for the report (compiled from main.py, so the test follows the code)."""
    import ast

    tree = ast.parse((SERVICE / "main.py").read_text(encoding="utf-8"))
    life = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    blocks = [n for n in life.body if isinstance(n, ast.Try) and "_pp_start" in ast.dump(n)]
    assert len(blocks) == 1, "main's lifespan runs the registered-address report in exactly one block"
    return blocks[0]


def _run_as_lifespan(block):
    """``async def`` around the block, so an ``await`` in it would really be awaited."""
    import ast
    import logging

    fn = ast.parse("async def go():\n    pass").body[0]
    fn.body = [block]
    ns = {"logger": logging.getLogger("startup-test")}
    exec(compile(ast.fix_missing_locations(ast.Module([fn], [])), "main-lifespan-excerpt", "exec"), ns)
    return ns["go"]


def test_a_hanging_pool_never_holds_startup_and_the_address_report_gives_up_with_a_code(monkeypatch, caplog):
    import logging

    import panel_principal

    asked = _hang_the_pool(monkeypatch)
    monkeypatch.setattr(panel_principal, "_REPORT_TIMEOUT_S", 0.3)
    startup = _run_as_lifespan(_main_report_block())

    async def go():
        t0 = time.monotonic()
        await startup()
        took = time.monotonic() - t0
        tasks = list(panel_principal._report_tasks)
        assert len(tasks) == 1 and not tasks[0].done()               # held by a strong reference, still running
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        return took

    with caplog.at_level(logging.WARNING, logger="panel_principal"):
        took = asyncio.run(go())
    assert took < 0.2, took                                          # start-up went on without it
    assert asked == [1] and panel_principal._report_tasks == set()
    assert [r.getMessage() for r in caplog.records if r.name == "panel_principal"] == [
        "panel_principal: startup address report gave up reason=timeout"]


def test_negative_control_awaiting_the_address_report_would_hold_startup(monkeypatch):
    import ast

    _hang_the_pool(monkeypatch)
    old = ast.parse("async def f():\n    import panel_principal as _pp_start\n    await _pp_start.log_registered_addresses()").body[0]
    block = ast.Try(body=old.body, handlers=[], orelse=[], finalbody=[ast.Pass()])

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_run_as_lifespan(block)(), 0.3)   # the previous shape: still waiting on the pool
    asyncio.run(go())


def test_the_address_report_timeout_is_two_seconds_or_less_and_a_failure_is_a_code(monkeypatch, caplog):
    import contextlib
    import logging

    import db_pool
    import panel_principal

    assert 0 < panel_principal._REPORT_TIMEOUT_S <= 2.0

    @contextlib.asynccontextmanager
    async def broken():
        raise ConnectionError("secret detail")
        yield None
    monkeypatch.setattr(db_pool, "get_db_ctx", broken)

    async def go():
        assert panel_principal.start_registered_address_report() is True
        await asyncio.gather(*panel_principal._report_tasks)
    with caplog.at_level(logging.WARNING, logger="panel_principal"):
        asyncio.run(go())
    assert [r.getMessage() for r in caplog.records if r.name == "panel_principal"] == [
        "panel_principal: startup address report failed reason=ConnectionError"]
