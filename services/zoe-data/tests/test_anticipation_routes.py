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


JSON = {"content-type": "application/json"}
BODIES = {                       # (raw bytes, headers) - the five a dark route must not even look at
    "malformed json": (b'{"x":', JSON),
    "non-json content type": (b"enabled=true", {"content-type": "text/plain"}),
    "empty body": (b"", JSON),
    "well-formed but invalid": (b'{"enabled": "nope", "x": [1]}', JSON),
    "valid": (b'{"enabled": true}', JSON),
}


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("who", sorted(CALLERS))
@pytest.mark.parametrize("body", sorted(BODIES))
def test_flag_off_is_the_unknown_path_404_and_reaches_nothing(client, monkeypatch, method, path, who, body):
    from fastapi import Request

    monkeypatch.setenv("ZOE_ANTICIPATION", "off")
    touched = []

    async def no_json(self):
        touched.append("json")
        raise AssertionError("the body was read while dark")

    monkeypatch.setattr(Request, "json", no_json)
    monkeypatch.setattr(routes.AnticipationRuleBody, "model_validate", classmethod(lambda cls, *a, **k: touched.append("validate")))
    c, calls = client
    raw, hdrs = BODIES[body]
    unknown = c.request(method, "/api/proactive/anticipation-nope/x", headers={**CALLERS[who], **hdrs}, content=raw)
    got = c.request(method, path, headers={**CALLERS[who], **hdrs}, content=raw)
    assert (got.status_code, got.json()) == (unknown.status_code, unknown.json()) == (404, {"detail": "Not Found"})
    assert calls == [] and touched == []


@pytest.mark.parametrize("body,status", [("malformed json", 422), ("non-json content type", 422), ("empty body", 422),
                                         ("well-formed but invalid", 422), ("valid", 200)])
def test_flag_on_the_switch_route_answers_each_body_as_before(client, monkeypatch, body, status):
    monkeypatch.setenv("ZOE_ANTICIPATION", "on")
    c, calls = client
    app = c.app

    async def member():
        return {"user_id": "ava", "role": "member"}

    async def allowed(*a, **k):
        return None

    async def set_rule(uid, rule_id, enabled, db=None):
        return {"rule": rule_id, "enabled": enabled}

    app.dependency_overrides[routes.get_current_user] = member
    monkeypatch.setattr(routes, "require_feature_access", allowed)
    monkeypatch.setattr(ant, "set_rule", set_rule)
    raw, hdrs = BODIES[body]
    got = c.post(ROUTES[1][1], content=raw, headers=hdrs)
    assert got.status_code == status
    if status == 200:
        assert got.json() == {"rule": "leave", "enabled": True}


def test_flag_on_the_routes_reach_auth_again(client, monkeypatch):
    monkeypatch.setenv("ZOE_ANTICIPATION", "on")
    c, calls = client
    assert c.get(ROUTES[0][1]).status_code == 401 and calls == ["auth"]
