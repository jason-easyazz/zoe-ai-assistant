"""The two anticipation routes are DARK with ``ZOE_ANTICIPATION`` off: the flag check is the first dependency, so every caller gets
the exact 404 an unknown path gets and auth / the feature check / the store are never reached."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import anticipation as ant
from routers import proactive as routes

pytestmark = pytest.mark.ci_safe

ROUTES = (("GET", "/api/proactive/anticipation/rules"), ("POST", "/api/proactive/anticipation/rules/leave"))
CALLERS = {"no session": {}, "guest session": {"x-test-user": "guest"}, "member session": {"x-test-user": "member"}}


@pytest.fixture
def client(monkeypatch):
    calls = []

    async def user(request=None):
        calls.append("auth")
        raise HTTPException(status_code=401, detail="auth reached")

    async def db():
        calls.append("db")
        yield None

    async def feature(*a, **k):
        calls.append("feature")
        raise HTTPException(status_code=403, detail="feature reached")

    async def explain(uid, db=None):
        calls.append("explain")
        return []

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user] = user
    app.dependency_overrides[routes.get_db] = db
    monkeypatch.setattr(routes, "require_feature_access", feature)
    monkeypatch.setattr(ant, "explain", explain)
    return TestClient(app), calls


def _send(c, method, path, headers, body):
    return c.request(method, path, headers=headers, json=body) if body is not None else c.request(method, path, headers=headers)


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("who", sorted(CALLERS))
@pytest.mark.parametrize("body", [None, {"enabled": True}, {"enabled": "not-a-bool-or-anything", "x": [1]}, "garbage"])
def test_flag_off_is_the_unknown_path_404_and_reaches_nothing(client, monkeypatch, method, path, who, body):
    monkeypatch.setenv("ZOE_ANTICIPATION", "off")
    c, calls = client
    unknown = c.request(method, "/api/proactive/anticipation-nope/x", headers=CALLERS[who])
    got = _send(c, method, path, CALLERS[who], body)
    assert (got.status_code, got.json()) == (unknown.status_code, unknown.json()) == (404, {"detail": "Not Found"})
    assert calls == []


def test_flag_on_the_routes_behave_as_before(client, monkeypatch):
    monkeypatch.setenv("ZOE_ANTICIPATION", "on")
    c, calls = client
    assert c.get(ROUTES[0][1]).status_code == 401 and calls == ["auth"]                 # auth is reached again
    assert c.post(ROUTES[1][1], json={"enabled": "nope", "x": 1}).status_code in (401, 422)
