"""Host and Origin check (``middleware/host_origin.py``, flag ``ZOE_HOST_ORIGIN_CHECK`` = off | shadow | enforce).

Every case goes over real HTTP or a real WebSocket handshake (``TestClient``) through the real middleware wrapped round a
small app with a path-parameter route, a body-reading POST route, a streaming route and a socket. All names are invented
(``zoe.example.test`` plays the box, ``elsewhere.example`` the foreign site). ``main.py``'s wiring is pinned statically at the
end, so the suite does not import the whole service.

Negative controls run for real while writing this (each turned the named test red, then was restored):
  * ``host_allowed`` changed to always return True -> ``test_foreign_host_refused_in_enforce``,
    ``test_foreign_host_websocket_refused`` and ``test_ip_literal_not_on_this_box_refused`` fail.
  * the ``Origin`` branch of ``evaluate`` removed -> ``test_cross_site_post_refused_by_origin`` and
    ``test_null_origin_post_refused`` fail.
  * the ``Sec-Fetch-Site`` branch removed -> ``test_cross_site_post_refused_by_sec_fetch_site`` fails.
  * the shadow early-return removed (shadow then refuses like enforce) -> ``test_foreign_host_only_logged_in_shadow`` and
    ``test_off_and_shadow_are_byte_identical_to_no_middleware`` fail.
  * the websocket branch made to treat a socket like a GET -> ``test_cross_site_websocket_refused`` fails.
Each positive test is next to its negative: the same request with the allowed value passes, so the probe reaches the route.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import log_throttle  # noqa: E402
from middleware import host_origin  # noqa: E402
from middleware.host_origin import HostOriginMiddleware  # noqa: E402

pytestmark = pytest.mark.ci_safe

BOX = "zoe.example.test"
BOX_ORIGIN = f"https://{BOX}"
FOREIGN = "elsewhere.example"
FOREIGN_ORIGIN = f"https://{FOREIGN}"
WRITES: list[str] = []


def _bare_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/things/{thing_id}")
    async def get_thing(thing_id: str):
        return {"thing": thing_id, "n": 1}

    @app.post("/api/things")
    async def add_thing(request: Request):
        WRITES.append((await request.body()).decode())
        return PlainTextResponse("added", headers={"x-probe": "1"})

    @app.get("/api/stream")
    async def stream():
        async def gen():
            for i in range(3):
                yield f"chunk{i};"
        return StreamingResponse(gen(), media_type="text/plain")

    @app.websocket("/ws/echo")
    async def echo(ws: WebSocket):
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    return app


def _guarded_app() -> FastAPI:
    app = _bare_app()
    app.add_middleware(HostOriginMiddleware, allowed_origins=lambda: [BOX_ORIGIN, "http://localhost"])
    return app


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("ZOE_HOST_ORIGIN_CHECK", "ZOE_HOST_ORIGIN_ALLOWED_HOSTS", "ZOE_BASE_URL", "ZOE_PUBLIC_URL"):
        monkeypatch.delenv(k, raising=False)
    with log_throttle._lock:
        log_throttle._state.clear()
    WRITES.clear()
    yield


def _client(app=None) -> TestClient:
    return TestClient(app or _guarded_app(), base_url=f"http://{BOX}")


def _mode(monkeypatch, value: str) -> None:
    monkeypatch.setenv("ZOE_HOST_ORIGIN_CHECK", value)


def test_default_is_shadow(monkeypatch):
    """Registry default is shadow. Control: with the env set the read follows it (proves the read is live, not a constant)."""
    assert host_origin.mode() == "shadow"
    _mode(monkeypatch, "enforce")
    assert host_origin.mode() == "enforce"
    _mode(monkeypatch, "bogus")
    assert host_origin.mode() == "shadow"


# ── rule a: Host ──────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("host", [BOX, f"{BOX}:443", "localhost:8000", "127.0.0.1:8000", "[::1]:8000", "host.docker.internal:8000"])
def test_allowed_host_passes_in_enforce(monkeypatch, host):
    """Configured names, loopback and the container-to-host name pass. Negative control: the next test, same route, foreign Host."""
    _mode(monkeypatch, "enforce")
    r = _client().get("/api/things/t1", headers={"host": host})
    assert r.status_code == 200 and r.json() == {"thing": "t1", "n": 1}


def test_foreign_host_refused_in_enforce(monkeypatch):
    """A rebinding-class Host (a name that is not this box) is a 403 with one sentence, before the route runs.
    Negative control run: ``host_allowed`` forced to True -> 200, this fails."""
    _mode(monkeypatch, "enforce")
    r = _client().get("/api/things/t1", headers={"host": FOREIGN})
    assert r.status_code == 403
    assert r.json() == {"detail": host_origin.REFUSAL_SENTENCE}
    assert host_origin.REFUSAL_SENTENCE.count(".") == 1


def test_ip_literal_not_on_this_box_refused(monkeypatch):
    """An IP literal is allowed only when it is one of this machine's addresses; a documentation-range address is not.
    Negative control run: ``host_allowed`` forced to True -> 200, this fails."""
    _mode(monkeypatch, "enforce")
    assert _client().get("/api/things/t1", headers={"host": "203.0.113.9"}).status_code == 403
    assert _client().get("/api/things/t1", headers={"host": "127.0.0.1"}).status_code == 200


def test_extra_hosts_env_extends_the_list(monkeypatch):
    """``ZOE_HOST_ORIGIN_ALLOWED_HOSTS`` adds names. Control: the same Host without the env var is refused."""
    _mode(monkeypatch, "enforce")
    assert _client().get("/api/things/t1", headers={"host": "panel.example.test"}).status_code == 403
    monkeypatch.setenv("ZOE_HOST_ORIGIN_ALLOWED_HOSTS", "panel.example.test, other.example.test")
    assert _client().get("/api/things/t1", headers={"host": "panel.example.test"}).status_code == 200


def test_foreign_host_only_logged_in_shadow(monkeypatch, caplog):
    """Shadow: the foreign-Host request is answered exactly as without the check, and ONE line says enforce would refuse it,
    by class and route TEMPLATE, never the header value. Negative control run: the shadow early-return removed -> 403, fails."""
    _mode(monkeypatch, "shadow")
    with caplog.at_level(logging.WARNING, logger="middleware.host_origin"):
        r = _client().get("/api/things/t-secret-7", headers={"host": FOREIGN})
    assert r.status_code == 200 and r.json() == {"thing": "t-secret-7", "n": 1}
    lines = [rec.getMessage() for rec in caplog.records if "ZOE_HOST_ORIGIN" in rec.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    assert "would_refuse" in line and "class=foreign_host" in line and "route=/api/things/{thing_id}" in line
    assert FOREIGN not in line and "t-secret-7" not in line
    assert re.search(r"fp=[0-9a-f]{8}\b", line)


def test_allowed_request_logs_nothing_in_shadow(monkeypatch, caplog):
    """Shadow says nothing about a request enforce would pass. Control: the previous test, foreign Host, logs one line."""
    _mode(monkeypatch, "shadow")
    with caplog.at_level(logging.WARNING, logger="middleware.host_origin"):
        assert _client().post("/api/things", content="x", headers={"origin": BOX_ORIGIN}).status_code == 200
    assert not [r for r in caplog.records if "ZOE_HOST_ORIGIN" in r.getMessage()]


# ── rule b: state-changing requests ─────────────────────────────────────────────────────────────────────────────────────────

def test_cross_site_post_refused_by_origin(monkeypatch):
    """A form/text POST from a foreign page (no preflight; CORS would let it through) is refused and NOT executed.
    Negative control run: the Origin branch of ``evaluate`` removed -> 200 and a write, fails."""
    _mode(monkeypatch, "enforce")
    r = _client().post("/api/things", content="planted", headers={"origin": FOREIGN_ORIGIN, "content-type": "text/plain"})
    assert r.status_code == 403
    assert WRITES == []


def test_null_origin_post_refused(monkeypatch):
    """``Origin: null`` (sandboxed frame, cross-site redirect) on a state change is refused. Negative control: as above."""
    _mode(monkeypatch, "enforce")
    assert _client().post("/api/things", content="x", headers={"origin": "null"}).status_code == 403
    assert WRITES == []


def test_cross_site_post_refused_by_sec_fetch_site(monkeypatch):
    """A browser POST marked ``Sec-Fetch-Site: cross-site`` is refused even with no Origin.
    Negative control run: the Sec-Fetch-Site branch removed -> 200, fails."""
    _mode(monkeypatch, "enforce")
    assert _client().post("/api/things", content="x", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert WRITES == []


@pytest.mark.parametrize("headers", [
    {"origin": BOX_ORIGIN, "sec-fetch-site": "same-origin"},
    {"origin": f"{BOX_ORIGIN}:8443", "sec-fetch-site": "same-site"},
    {"origin": "http://localhost:8080"},
    {"sec-fetch-site": "none"},
])
def test_same_site_post_passes(monkeypatch, headers):
    """A POST from the box's own pages passes and runs (an Origin is compared by host, so another port of the box counts).
    Negative control: the three refusal tests above, same route, foreign values."""
    _mode(monkeypatch, "enforce")
    r = _client().post("/api/things", content="ok", headers=headers)
    assert r.status_code == 200 and r.text == "added"
    assert WRITES == ["ok"]


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "host.docker.internal:8000", BOX])
def test_headerless_service_call_passes(monkeypatch, host):
    """Server-to-server callers (bot, panel daemon, brain, MCP bridges, Home Assistant, Multica) send no Origin and no
    Sec-Fetch headers; they pass in enforce. Node's fetch sends ``Sec-Fetch-Mode: cors`` alone, which is not a refusal.
    Negative control: ``test_cross_site_post_refused_by_sec_fetch_site`` (one header added flips it)."""
    _mode(monkeypatch, "enforce")
    r = _client().post("/api/things", content="svc", headers={"host": host, "sec-fetch-mode": "cors"})
    assert r.status_code == 200
    assert WRITES == ["svc"]


def test_cross_site_get_is_not_refused(monkeypatch):
    """Rule b is for state changes only: a cross-site GET to an allowed Host passes (CORS still hides its response).
    Control: the same headers on a POST are refused (``test_cross_site_post_refused_by_origin``)."""
    _mode(monkeypatch, "enforce")
    r = _client().get("/api/things/t1", headers={"origin": FOREIGN_ORIGIN, "sec-fetch-site": "cross-site"})
    assert r.status_code == 200


# ── rule c: websockets ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_websocket_same_origin_passes(monkeypatch):
    """Positive control for the socket cases below."""
    _mode(monkeypatch, "enforce")
    with _client().websocket_connect(f"ws://{BOX}/ws/echo", headers={"origin": BOX_ORIGIN}) as ws:
        assert ws.receive_text() == "hello"
    with _client().websocket_connect(f"ws://{BOX}/ws/echo") as ws:  # native client: no Origin
        assert ws.receive_text() == "hello"


def test_cross_site_websocket_refused(monkeypatch):
    """A socket handshake is checked whatever its method: a foreign Origin or ``Sec-Fetch-Site: cross-site`` is closed (1008)
    before accept. Negative control run: sockets treated like a GET -> the handshake is accepted, fails."""
    _mode(monkeypatch, "enforce")
    for headers in ({"origin": FOREIGN_ORIGIN}, {"sec-fetch-site": "cross-site"}):
        with pytest.raises(WebSocketDisconnect) as exc:
            with _client().websocket_connect(f"ws://{BOX}/ws/echo", headers=headers) as ws:
                ws.receive_text()
        assert exc.value.code == 1008


def test_foreign_host_websocket_refused(monkeypatch):
    """A socket on a rebinding-class Host is refused in enforce and passes (logged) in shadow."""
    _mode(monkeypatch, "enforce")
    with pytest.raises(WebSocketDisconnect):
        with _client().websocket_connect(f"ws://{BOX}/ws/echo", headers={"host": FOREIGN}) as ws:
            ws.receive_text()
    _mode(monkeypatch, "shadow")
    with _client().websocket_connect(f"ws://{BOX}/ws/echo", headers={"host": FOREIGN}) as ws:
        assert ws.receive_text() == "hello"


# ── off / shadow change nothing ─────────────────────────────────────────────────────────────────────────────────────────────

_SAMPLE = [
    ("GET", "/api/things/t1", {}, None),
    ("GET", "/api/things/t1", {"host": FOREIGN}, None),
    ("POST", "/api/things", {"origin": FOREIGN_ORIGIN, "content-type": "text/plain"}, "body"),
    ("POST", "/api/things", {"sec-fetch-site": "cross-site"}, "body"),
    ("GET", "/api/stream", {"host": FOREIGN}, None),
    ("GET", "/api/missing", {}, None),
    ("PUT", "/api/things", {"origin": FOREIGN_ORIGIN}, "x"),  # 405
]


def _snapshot(client: TestClient):
    out = []
    for method, path, headers, body in _SAMPLE:
        r = client.request(method, path, headers=headers, content=body)
        out.append((r.status_code, sorted(r.headers.items()), r.content))
    return out


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_are_byte_identical_to_no_middleware(monkeypatch, mode):
    """Status, headers and body bytes for a sample of routes (including ones enforce refuses, a stream, a 404 and a 405) equal
    the app with no middleware at all. Negative control run: the shadow early-return removed -> the shadow row differs, fails;
    the same comparison in enforce differs (asserted below), so the comparison can see a difference."""
    bare = _snapshot(_client(_bare_app()))
    _mode(monkeypatch, mode)
    assert _snapshot(_client()) == bare
    _mode(monkeypatch, "enforce")
    assert _snapshot(_client()) != bare


def test_off_does_not_evaluate(monkeypatch):
    """``off`` is one flag read: the check never runs. Control: in shadow it does."""
    calls = []
    monkeypatch.setattr(host_origin, "evaluate", lambda *a, **k: calls.append(1))
    _mode(monkeypatch, "off")
    _client().get("/api/things/t1", headers={"host": FOREIGN})
    assert calls == []
    _mode(monkeypatch, "shadow")
    _client().get("/api/things/t1", headers={"host": FOREIGN})
    assert calls == [1]


def test_check_error_passes_in_shadow_and_refuses_in_enforce(monkeypatch):
    """A bug in the check never changes a shadow response, and never opens enforce."""
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(host_origin, "evaluate", boom)
    _mode(monkeypatch, "shadow")
    assert _client().get("/api/things/t1").status_code == 200
    _mode(monkeypatch, "enforce")
    assert _client().get("/api/things/t1").status_code == 403


# ── main.py wiring (static) ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_main_registers_the_middleware_between_cors_and_relay():
    """The check sits outside CORS (so a simple cross-site request is judged before CORS passes it on) and inside the relay
    gate (which stays outermost), and reads the same origin list as CORS. Control: the regex finds each anchor exactly once."""
    src = (ROOT / "main.py").read_text()
    cors = [m.start() for m in re.finditer(r"app\.add_middleware\(\s*CORSMiddleware", src)]
    mine = [m.start() for m in re.finditer(r"app\.add_middleware\(HostOriginMiddleware, allowed_origins=_allowed_browser_origins\)", src)]
    relay = [m.start() for m in re.finditer(r"app\.add_middleware\(relay_ingress\.RelayIngressMiddleware\)", src)]
    assert len(cors) == len(mine) == len(relay) == 1
    assert cors[0] < mine[0] < relay[0]


def _hostile_scope(method: str) -> dict:
    hdrs = [
        (b"host", b"evil\r\nFORGED line\x1b[31m.example"),
        (b"origin", b"https://o\nrigin\x1b[2J.example"),
    ]
    return {"type": "http", "method": method, "path": "/api/things", "raw_path": b"/api/things", "query_string": b"",
            "headers": hdrs, "scheme": "http", "server": ("testserver", 80), "client": ("1.2.3.4", 1), "app": _bare_app()}


def _drive(scope: dict) -> None:
    import asyncio

    async def inner(scope, receive, send):
        return None

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        return None

    asyncio.run(HostOriginMiddleware(inner, allowed_origins=lambda: [BOX_ORIGIN])(scope, receive, send))


@pytest.mark.parametrize("method", ["GET\nFAKE LOG LINE", "\x1b[31mPWN", "X" * 500, "get"])
def test_hostile_method_host_origin_never_reach_the_log_verbatim(monkeypatch, caplog, method):
    """A crafted method (any token) plus a foreign Host/Origin with newlines and ANSI escapes cannot inject text into the log:
    unknown methods log as OTHER, and no control character survives. Red control: logging the raw method fails this."""
    _mode(monkeypatch, "shadow")
    with caplog.at_level(logging.WARNING, logger="middleware.host_origin"):
        _drive(_hostile_scope(method))
    lines = [rec.getMessage() for rec in caplog.records if "ZOE_HOST_ORIGIN" in rec.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    assert not any(ord(c) < 32 or ord(c) == 127 for c in line), repr(line)
    assert "FORGED" not in line and "FAKE" not in line and "PWN" not in line and "XXXX" not in line
    assert ("method=GET " in line) if method == "get" else ("method=OTHER " in line)


def test_log_text_bounds_and_strips():
    assert host_origin._log_text("a\x1b[31mb\nc" + "z" * 200) == "a[31mbc" + "z" * 73
    assert host_origin._log_method("TRACE") == "OTHER" and host_origin._log_method(None) == "OTHER"
