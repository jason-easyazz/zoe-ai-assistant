"""The routines card API (``routers/routines.py``), on main's store and on the Zoe OS door from its first line.

Flag off = 404 for everyone, before auth. A signed-in member sees their own and the family's routines and taps their own
lines, a medicine line included; the bare panel sees family routines only, taps them as the household, and cannot reach a
personal or a medicine line; nobody reaches another member's routine; anyone else is 403. A tap is the store's
``act_tapped``: with ``ZOE_OS_ROUTINES=kernel`` it is made first and the kernel is told afterwards, ids only. The module
holds no SQL. Each test names the control that was run against it. Synthetic members only.
"""
from __future__ import annotations

import re

import json
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import os_shadow
import panel_principal
import routines_store as rs
import sql_scan
import user_erase_gate
from routers import routines as rr
from routines_support import ALEX, SAM, run, store  # noqa: F401 - store is a fixture
from test_kernel_door import AreaKernel

pytestmark = pytest.mark.ci_safe
SVC = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(store, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    caller = {"user": None, "panel": False}

    async def is_panel(request, user, db=None, *, mode=None):      # the panel's own test: only ever asked about an anonymous device
        assert panel_principal.is_guest_id(user["user_id"]) and mode == "registered"
        return bool(caller["panel"])

    monkeypatch.setattr(panel_principal, "is_panel_guest", is_panel)
    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._caller] = lambda: caller["user"]
    app.dependency_overrides[rr.get_current_user] = lambda: caller["user"] or {"user_id": "guest", "role": "guest"}   # the declared auth dependencies
    mine = run(rs.create_routine(SAM, "Morning", "waking", steps=(("tablets", "medicine"), "stretch")))
    fam = run(rs.create_routine(ALEX, "Feed the dog", "dinner", visibility="family", steps=("feed the dog",)))
    return type("Env", (), {"c": TestClient(app), "caller": caller, "db": store, "mine": mine, "fam": fam})


def _member(env, uid):
    env.caller.update(user={"user_id": uid, "role": "user"}, panel=False)


def _panel(env):
    env.caller.update(user=None, panel=True)


def _today(env) -> dict:
    body = env.c.get("/api/routines/today").json()
    return {d["routine"]["name"]: d for d in body["routines"]}


def _act(env, step, action="done"):
    return env.c.post("/api/routines/steps/act", json={"step": step, "action": action})


def test_flag_off_every_route_is_404_before_anyone_is_identified(api, monkeypatch):
    """The gate runs FIRST: with the flag off neither route identifies anybody (the caller dependency, the real
    ``get_current_user`` and the panel test are each recorded if called) and both answer 404. Controls run (round 4, the gate is
    now ``_Gated`` at route matching): its flag test dropped (``if False:``) -> the member's ``/today`` is 200 and the caller is
    recorded."""
    called: list = []

    def caller():
        called.append("_caller")
        return api.caller["user"]

    async def authenticate(request):
        called.append("get_current_user")
        return api.caller["user"]

    async def panel(request, user, db=None, *, mode=None):
        called.append("is_panel_guest")
        return False

    api.c.app.dependency_overrides[rr._caller] = caller
    monkeypatch.setattr(rr, "get_current_user", authenticate)
    monkeypatch.setattr(panel_principal, "is_panel_guest", panel)
    monkeypatch.setenv("ZOE_ROUTINES", "off")
    _member(api, SAM)
    assert api.c.get("/api/routines/today").status_code == 404
    assert _act(api, "anything").status_code == 404
    assert called == []
    monkeypatch.setenv("ZOE_ROUTINES", "on")                       # the recorder records: the same requests, flag on
    assert api.c.get("/api/routines/today").status_code == 200 and called == ["_caller"]


def test_a_member_sees_their_own_and_the_familys_routines_and_ticks_their_own_medicine_line(api):
    """Control run: with the member session marked unverified in ``_who`` the medicine tick is 403."""
    _member(api, SAM)
    days = _today(api)
    assert set(days) == {"Morning", "Feed the dog"}
    assert [(s["text"], s["kind"], s["state"]) for s in days["Morning"]["steps"]] == [("tablets", "medicine", "pending"),
                                                                                    ("stretch", "check", "pending")]
    step = days["Morning"]["steps"][0]["id"]
    assert _act(api, step).json() == {"ok": True, "state": "done", "previous": "pending"}
    assert _act(api, step).status_code == 409                                          # already done: never a double act
    assert _act(api, step, "undo").json()["state"] == "pending"
    assert _act(api, step, "dance").status_code == 400 and _act(api, "").status_code == 400


def test_the_bare_panel_sees_family_routines_only_and_ticks_nothing(api):
    """Owner decision 2026-11-30: ticking is for anyone RECOGNISED (review of a9c99b31, finding 1). Control runs: with the panel
    given a member's id in ``_who`` it sees the personal routine; with the ``who.actor is None`` refusal dropped from ``act`` the
    family line is ticked as the household."""
    _member(api, SAM)
    personal = _today(api)["Morning"]["steps"]
    _panel(api)
    days = _today(api)
    assert set(days) == {"Feed the dog"}
    family = days["Feed the dog"]["steps"][0]["id"]
    for line in (family, *(x["id"] for x in personal)):                                 # the family line, the medicine one too
        for action in ("done", "skip", "snooze", "undo"):
            assert _act(api, line, action).status_code == 403
    assert api.db.q("SELECT COUNT(*) FROM routine_day_steps WHERE state != 'pending'") == [(0,)]
    _member(api, SAM)
    assert _act(api, family).json()["state"] == "done"                                 # a recognised member ticks it


def test_nobody_reaches_another_members_routine_and_a_stranger_is_403(api):
    """Control run: with ``_who`` answering the household for anyone, the signed-out caller gets 200."""
    _member(api, SAM)
    mine = _today(api)["Morning"]["steps"][1]["id"]
    _member(api, ALEX)
    assert set(_today(api)) == {"Feed the dog"} and _act(api, mine).status_code == 404
    api.caller.update(user=None, panel=False)
    assert api.c.get("/api/routines/today").status_code == 403 and _act(api, mine).status_code == 403
    api.caller.update(user={"user_id": SAM, "role": "user", "device_token_role": "panel"}, panel=False)
    assert api.c.get("/api/routines/today").status_code == 403                          # a device token is not the member's session


def test_a_one_off_line_is_marked_today_only_and_a_template_line_is_not(api):
    """Control run: with ``today_only`` dropped from ``_day_json`` the one-off's field is missing and this fails."""
    _member(api, SAM)
    run(rs.add_one_off(SAM, api.mine["id"], rs.household_today(), "take the drill"))
    steps = {s["text"]: s["today_only"] for s in _today(api)["Morning"]["steps"]}
    assert steps == {"tablets": False, "stretch": False, "take the drill": True}


def test_the_card_reads_the_date_once_for_every_copy_and_for_its_own_day(api, monkeypatch):
    """Around midnight the card must not mix two days. Control run: with ``today`` back to calling ``day_copy`` without a
    day and ``now`` (each reading the clock itself), the recorded calls carry no shared ``now`` and this fails."""
    _member(api, SAM)
    seen = []
    real = rs.day_copy

    async def spy(viewer, routine_id, day=None, *, now=None):
        seen.append((day, now))
        return await real(viewer, routine_id, day, now=now)

    monkeypatch.setattr(rs, "day_copy", spy)
    body = api.c.get("/api/routines/today").json()
    assert len(seen) >= 2 and len(set(seen)) == 1
    assert seen[0][0] is not None and seen[0][1] is not None and seen[0][0].isoformat() == body["day"]


def test_a_read_outage_keeps_its_reason_code_and_status(api, monkeypatch):
    """The erase-watermark check failing inside ``day_copy`` is the store's ``ledger_unavailable`` (503). Control run: with
    the ``except rs.StoreError`` removed from ``today`` the error escapes as an unhandled 500 and this fails."""
    _member(api, SAM)

    async def down(*a, **k):
        raise rs.StoreError("ledger_unavailable", 503)

    monkeypatch.setattr(rs, "day_copy", down)
    r = api.c.get("/api/routines/today")
    assert (r.status_code, r.json()["detail"]) == (503, "ledger_unavailable")


def test_a_tap_is_made_first_and_the_kernel_is_told_afterwards_with_ids_only(api, monkeypatch):
    """The API is on the door from its first line: a tap goes through the store, so with ``ZOE_OS_ROUTINES=kernel`` the
    kernel hears it after it happened, and a kernel "no" does not undo it. Control run: with the tell dropped from the
    store's ``_apply`` nothing is told."""
    k = AreaKernel()
    state = Path(tempfile.mkdtemp(prefix="osd"))
    (state / "creds.json").write_text(json.dumps({"socket": k.path, "creds": {s: c.hex() for s, c in k.creds.items()}}))
    (state / "people.json").write_text(json.dumps({"people": [ALEX, SAM]}))
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(state))
    monkeypatch.setenv("ZOE_OS_ROUTINES", "kernel")
    monkeypatch.setattr(os_shadow, "OP_TIMEOUT_S", 0.3)
    os_shadow._reset_for_tests()
    os_shadow.start_doors()                 # as main's lifespan does at start-up: a told change never starts the worker
    user_erase_gate.reset()
    try:
        _member(api, SAM)
        step = _today(api)["Morning"]["steps"][1]["id"]
        k.door = "refuse:not_owner"
        assert _act(api, step).json()["state"] == "done"                                # made, whatever the kernel says
        end = time.monotonic() + 2
        while time.monotonic() < end and not k.ops("door_ask"):
            time.sleep(0.01)
        ask = k.ops("door_ask")[0]
        assert (ask["verb"], ask["person"], ask["owner"], ask["target"]) == ("routine.tick", SAM, SAM, api.mine["id"])
        assert "stretch" not in json.dumps(k.calls, default=str) and "Morning" not in json.dumps(k.calls, default=str)
    finally:
        os_shadow._reset_for_tests()
        user_erase_gate.reset()
        k.close()
        shutil.rmtree(state, ignore_errors=True)


def test_the_module_holds_no_sql_and_is_mounted_behind_its_flag():
    """The store is the one writer. Control run: an ``UPDATE routine_day_steps`` planted in the router fails this."""
    src = (SVC / "routers" / "routines.py").read_text("utf-8")
    assert not sql_scan.writes(src, sql_scan.write_pattern("routines", "routine_steps", "routine_days", "routine_day_steps"))
    assert "db.execute" not in src and "get_compat_db" not in src and "rs.act_tapped(" in src
    assert "route_class=_Gated" in src
    # No ROUTER-level dependency (it would run before the flag gate). Each mutating route declares its own auth on its decorator
    # (``test_mutating_routes_declare_auth``); a gated route matches nothing while the flag is off, so those never run then
    # (``test_flag_off_every_route_is_404_before_anyone_is_identified`` records every auth call).
    router_call = re.search(r"APIRouter\((.*?)\)\n", src, re.S).group(1)
    assert "dependencies" not in router_call
    main = (SVC / "main.py").read_text("utf-8")
    assert "from routers.routines import router as routines_router" in main and "app.include_router(routines_router)" in main


_BROKEN = (("malformed JSON", {"content": b'{"step": ', "headers": {"content-type": "application/json"}}),
           ("wrong content type", {"content": b"step=x&action=done", "headers": {"content-type": "text/plain"}}),
           ("no body", {}),
           ("wrong parameter types", {"json": {"step": ["x"], "action": 7}, "params": {"step": "[]", "limit": "not-a-number"}}))


def _routes() -> list:
    """Every (method, path) of the router, read from the router itself (never listed by hand)."""
    from fastapi.routing import APIRoute

    out = [(m, r.path) for r in rr.router.routes if isinstance(r, APIRoute) for m in sorted(r.methods)]
    assert len(out) >= 2 and {m for m, _ in out} >= {"GET", "POST"}
    return out


def test_flag_off_the_routes_answer_as_if_nothing_were_mounted_whatever_the_request(api, monkeypatch):
    """Flag off is main: before this router was mounted every ``/api/routines`` request got the app's own 404
    ``{"detail": "Not Found"}``. With the flag off every route of the router, by EVERY method (its own and the others), with a
    malformed JSON body, a wrong content type, no body, or wrong parameter types, answers exactly what the same request gets
    from an app with nothing mounted: never 422 (the gate used to be a router dependency, and FastAPI parses the body before it
    solves any dependency), never 405, never the gate's own ``"Not found"``. Nobody is identified on the way.

    Controls run: the old gate restored (``dependencies=[Depends(_on)]``, ``_on`` raising 404 ``"Not found"``, no
    ``route_class``) -> the malformed-JSON POST is 422 and this fails; ``_Gated``'s flag test dropped (``if False:``) -> this
    fails (the routes answer)."""
    called: list = []
    api.c.app.dependency_overrides[rr._caller] = lambda: called.append("_caller")
    monkeypatch.setattr(rr, "get_current_user", lambda request: called.append("get_current_user"))
    monkeypatch.setenv("ZOE_ROUTINES", "off")
    _member(api, SAM)
    unmounted = TestClient(FastAPI())
    tried = 0
    for _method, path in _routes():
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for why, kw in _BROKEN:
                got, want = api.c.request(method, path, **kw), unmounted.request(method, path, **kw)
                assert (got.status_code, got.content) == (want.status_code, want.content), (method, path, why, got.text)
                assert got.status_code == 404, (method, path, why)
                if method != "HEAD":
                    assert got.json() == {"detail": "Not Found"}, (method, path, why)
                tried += 1
    assert tried >= 2 * 7 * 4 and called == []


def test_flag_on_a_malformed_body_is_still_422(api):
    """The gate changes nothing with the flag on: a malformed JSON body to every body-taking route of the router is FastAPI's
    422 as before (the request is never mistaken for a missing route), and a good one is answered. Control run: ``_Gated``
    gating whatever the flag says (``and not rs.enabled()`` dropped) -> 404 here and this fails."""
    _member(api, SAM)
    from fastapi.routing import APIRoute

    bodied = {(m, r.path) for r in rr.router.routes if isinstance(r, APIRoute) and r.body_field is not None for m in r.methods}
    writes = [(method, path) for method, path in _routes() if method in ("POST", "PUT", "PATCH", "DELETE") and (method, path) in bodied]
    assert writes
    for method, path in writes:
        bad = api.c.request(method, path, content=b'{"step": ', headers={"content-type": "application/json"})
        assert bad.status_code == 422 and bad.json()["detail"][0]["type"] == "json_invalid", (method, path, bad.text)
    assert api.c.get("/api/routines/today").status_code == 200


# ---- WHO, on the real path: nothing below is stubbed above the registry read and the authenticator ---------------------------------
@pytest.fixture
def real(store, monkeypatch):  # noqa: F811
    """The router with its REAL ``_caller``, ``_who`` and ``panel_principal`` tests. Only the two ends are set: what
    ``get_current_user`` answers (or raises), and whether the request's address is a registered panel's."""
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    monkeypatch.delenv("ZOE_PANEL_TOKEN_VIA_CF", raising=False)
    state = {"auth": None, "registered": False}

    async def authenticate(request):
        if isinstance(state["auth"], Exception):
            raise state["auth"]
        return state["auth"]

    async def registry(db, check, value):
        return bool(state["registered"])

    monkeypatch.setattr(rr, "get_current_user", authenticate)
    monkeypatch.setattr(panel_principal, "_with_registry", registry)
    app = FastAPI()
    app.include_router(rr.router)
    run(rs.create_routine(SAM, "Morning", "waking", steps=(("tablets", "medicine"), "stretch")))
    run(rs.create_routine(ALEX, "Feed the dog", "dinner", visibility="family", steps=("feed the dog",)))
    return type("Env", (), {"c": TestClient(app), "state": state})


TUNNEL = {"cf-ray": "synthetic-ray"}
BOUND_TOKEN = {"user_id": SAM, "role": "user", "device_token_role": "panel", "panel_id": "panel-qov"}


def _seen(env, headers=None):
    out = env.c.get("/api/routines/today", headers=headers or {})
    return out.status_code, ({r["routine"]["name"] for r in out.json()["routines"]} if out.status_code == 200 else None)


def test_a_device_token_bound_to_a_member_is_never_the_member_and_is_the_panel_only_where_a_device_token_is(real):
    """``ZOE_DEVICE_TOKEN_BINDS_MEMBER=1`` gives a device token a member principal (``device_token_role`` + ``panel_id``). It is
    not the member's own session, and being a member's must not make it the panel: it is judged as the device it is. Over the
    Cloudflare tunnel it is 403 for the read and the tap (it used to read and change family routines as the household); where
    a device token is the panel it sees what the bare panel sees, never the member's own routine. A member's own session is
    untouched by any of it.

    Controls run: ``_who`` calling ``panel_principal.member_or_panel(request, caller)`` again (the old line) -> the tunnel
    request is 200; ``_at_the_panel`` judging the principal as it came (``device = dict(u)``) -> the bound token is refused
    everywhere (not a guest id), failing the panel line."""
    real.state["auth"] = dict(BOUND_TOKEN)
    assert _seen(real, TUNNEL) == (403, None)
    assert real.c.post("/api/routines/steps/act", json={"step": "any", "action": "done"}, headers=TUNNEL).status_code == 403
    assert _seen(real) == (200, {"Feed the dog"})                                        # the panel: family only, not SAM's own
    real.state["auth"] = {"user_id": "guest", "role": "guest", "panel_id": "panel-qov"}  # the same token, bound to nobody
    assert _seen(real, TUNNEL) == (403, None) and _seen(real) == (200, {"Feed the dog"})
    real.state["auth"] = {"user_id": SAM, "role": "user"}                                # SAM's own session, wherever it is
    assert _seen(real, TUNNEL) == (200, {"Morning", "Feed the dog"})


@pytest.mark.parametrize("registered", [True, False])
def test_an_auth_outage_is_nobodys_evidence_even_at_a_registered_panel_address(real, registered):
    """Authentication failing closed (503) is the route's answer. It used to be turned into "nobody identified", which a
    request from a registered panel address then passed as the bare panel, reading and changing family routines during the
    outage. A degraded principal (the outage with fail-closed off) is 403. Only "no valid session" (401) reads as nobody
    identified: at a registered panel address that is the bare panel, anywhere else 403.

    Controls run: ``_caller`` swallowing every ``HTTPException`` again (the old ``except HTTPException: return None``) -> the
    503 case is 200 at the registered address and 403 elsewhere; the ``auth_degraded`` line dropped from ``_at_the_panel``
    -> a degraded principal at a registered address is 200."""
    from fastapi import HTTPException

    real.state["registered"] = registered
    real.state["auth"] = HTTPException(status_code=503, detail="auth unavailable")
    assert _seen(real) == (503, None)
    assert real.c.post("/api/routines/steps/act", json={"step": "any", "action": "done"}).status_code == 503
    real.state["auth"] = {"user_id": "guest", "role": "guest", "auth_degraded": True}
    assert _seen(real) == (403, None)
    real.state["auth"] = {"user_id": SAM, "role": "user", "auth_degraded": True}
    assert _seen(real) == (403, None)
    real.state["auth"] = HTTPException(status_code=401, detail="Invalid or expired session")
    assert _seen(real) == ((200, {"Feed the dog"}) if registered else (403, None))
    real.state["auth"] = {"user_id": "guest", "role": "guest"}                           # no credentials at all
    assert _seen(real) == ((200, {"Feed the dog"}) if registered else (403, None))


def test_flag_off_the_apps_openapi_document_is_the_same_as_with_nothing_mounted(monkeypatch):
    """FLAG OFF (#2714 round 5): the router is mounted whatever the flag says and only its matching was gated, so
    /openapi.json (and the docs page) listed both operations and the tap's body schema with ZOE_ROUTINES off; main
    lists neither. With the flag off an app with the router mounted has exactly the document of an app without it; with it
    on, both paths are there. Control run: with the include_in_schema property dropped from routers/routines._Gated
    the flag-off documents differ."""
    def document(mounted: bool) -> dict:
        app = FastAPI()
        if mounted:
            app.include_router(rr.router)
        return app.openapi()

    monkeypatch.setenv("ZOE_ROUTINES", "off")
    assert document(True) == document(False)
    assert "routines" not in json.dumps(document(True)).lower()
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    assert {"/api/routines/today", "/api/routines/steps/act"} <= set(document(True)["paths"])


def test_openapi_document_follows_the_flag_when_it_flips_both_ways(monkeypatch):
    """FLAG FLIP (#2714 round 7): FastAPI caches app.openapi_schema, so a flip after the first /openapi.json left a stale
    document (on->off still listed the routes; off->on never did). The same app is asked across flips in both directions; flag
    off equals an app with nothing mounted. Control run: remove the follow_flag_in_openapi(app) call below and both
    post-flip assertions fail. Round 8: FastAPI's own include_in_schema is not enough (it decides when routes change, not per
    request); control: make ``_without_routines`` return its document unchanged and ``off == bare`` fails."""
    bare = FastAPI().openapi()
    for first, second in (("on", "off"), ("off", "on")):
        app = FastAPI()
        app.include_router(rr.router)
        rr.follow_flag_in_openapi(app)
        monkeypatch.setenv("ZOE_ROUTINES", first)
        a = app.openapi()
        monkeypatch.setenv("ZOE_ROUTINES", second)
        b = app.openapi()
        on, off = (a, b) if first == "on" else (b, a)
        assert {"/api/routines/today", "/api/routines/steps/act"} <= set(on["paths"])
        assert off == bare


def test_openapi_document_is_built_once_per_flag_value_and_then_served_from_cache(monkeypatch):
    """ROUND 9 (flag-off cost): with the flag off every /openapi.json used to re-run the filter over the whole document. The
    filtered document is now built once and served as the same object, as FastAPI serves app.openapi_schema; a flip still
    takes effect, and the variants are separate copies. Control run: put the per-request filtering back (drop the cache) and
    the filter-count assertion fails."""
    import fastapi.applications as fa

    bare = FastAPI().openapi()
    filtered, built = [], []
    real_filter, real_build = rr._without_routines, fa.get_openapi
    monkeypatch.setattr(rr, "_without_routines", lambda doc: (filtered.append(1), real_filter(doc))[1])
    monkeypatch.setattr(fa, "get_openapi", lambda *a, **k: (built.append(1), real_build(*a, **k))[1])
    app = FastAPI()
    app.include_router(rr.router)
    rr.follow_flag_in_openapi(app)
    client = TestClient(app)

    monkeypatch.setenv("ZOE_ROUTINES", "off")
    first = app.openapi()
    assert first == bare and (len(filtered), len(built)) == (1, 1)
    assert app.openapi() is first and client.get("/openapi.json").json() == first
    assert (len(filtered), len(built)) == (1, 1)                  # nothing rebuilt, no second filtering pass

    monkeypatch.setenv("ZOE_ROUTINES", "on")
    on = app.openapi()
    assert {"/api/routines/today", "/api/routines/steps/act"} <= set(on["paths"])
    assert app.openapi() is on and len(built) == 2
    assert on is not first and first == bare                      # the two variants never alias; the off one was not touched
    assert on is not app.openapi_schema                           # flag on: served as a copy too, never FastAPI's own document
    on["paths"]["/mutated-on"] = {}
    assert "/mutated-on" not in app.openapi_schema["paths"]
    del on["paths"]["/mutated-on"]

    monkeypatch.setenv("ZOE_ROUTINES", "off")
    again, n = app.openapi(), len(filtered)
    assert again == bare and "routines" not in json.dumps(again).lower()
    assert app.openapi() is again and len(filtered) == n          # served from cache again
    again["paths"]["/mutated"] = {}                               # a mutation of the served copy cannot reach the app's own
    assert "/mutated" not in app.openapi_schema["paths"]

    # Built for the first time with the flag ON: FastAPI's own document already lists the routes, so the fix-up has nothing to
    # add and would hand FastAPI's document straight back. It is still served as a copy.
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    fresh = FastAPI()
    fresh.include_router(rr.router)
    rr.follow_flag_in_openapi(fresh)
    served = fresh.openapi()
    assert {"/api/routines/today", "/api/routines/steps/act"} <= set(fresh.openapi_schema["paths"])
    assert rr._with_routines(fresh.openapi_schema) is fresh.openapi_schema      # the case: nothing to add
    assert served is not fresh.openapi_schema and served == fresh.openapi_schema
    served["paths"]["/mutated-on"] = {}
    assert "/mutated-on" not in fresh.openapi_schema["paths"] and fresh.openapi() is served


@pytest.mark.parametrize("flag", ["off", "on"])
def test_the_panel_config_says_routines_only_when_the_flag_is_on(monkeypatch, flag):
    """Flag off = main for the kiosk (review of a9c99b31, finding 5): the panel's own config (which it already loads at boot) is
    the ONE switch for every routines piece of the kiosk, and with the flag off it is exactly the payload it was. Control run:
    with the ``enabled()`` check dropped from ``get_panel_config`` the "off" case carries ``routines``."""
    import asyncio

    from routers import panel_config as pc

    async def none(*_a, **_k):
        return None

    async def index():
        return {}

    monkeypatch.setattr(pc, "_load_panel_row", none)
    monkeypatch.setattr(pc, "_load_room", none)
    monkeypatch.setattr(pc, "_entity_index", index)
    monkeypatch.setattr(pc, "_global_default_player", lambda: None)
    monkeypatch.setenv("ZOE_ROUTINES", flag)
    out = asyncio.run(pc.get_panel_config("panel-1", db=None, caller={}))
    monkeypatch.setenv("ZOE_ROUTINES", "off")
    base = asyncio.run(pc.get_panel_config("panel-1", db=None, caller={}))
    if flag == "on":
        assert out.pop("routines") is True
    assert "routines" not in out and out == base


def test_with_the_flag_off_the_panel_config_never_imports_or_calls_the_routines_store(monkeypatch):
    """Landing review of a4761cf7, finding 3. Control run: with ``get_panel_config`` importing ``routines_store`` (and calling
    ``enabled()``) before the flag is read, this fails on the import."""
    import asyncio
    import sys

    from routers import panel_config as pc

    async def none(*_a, **_k):
        return None

    async def index():
        return {}

    monkeypatch.setattr(pc, "_load_panel_row", none)
    monkeypatch.setattr(pc, "_load_room", none)
    monkeypatch.setattr(pc, "_entity_index", index)
    monkeypatch.setattr(pc, "_global_default_player", lambda: None)
    monkeypatch.setenv("ZOE_ROUTINES", "off")
    monkeypatch.setitem(sys.modules, "routines_store", None)           # importing it now raises ImportError
    out = asyncio.run(pc.get_panel_config("panel-1", db=None, caller={}))
    assert "routines" not in out
