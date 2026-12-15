"""The routines management routes (``routers/routines.py``, ``docs/architecture/routines-usable-design.md``): a member's own
signed-in session only (never the bare panel, a device or a guest); an adult sets up and changes a child's routine; anyone in
the house pauses one; an adult's own session ticks an ordinary line of a child's routine and never a medicine one.

Flag off is covered by ``test_routines_card_api.py``'s walk of EVERY route of the router. Synthetic members only: ``m-alex`` /
``m-sam`` adults, ``m-riley`` a child (``member_role`` stubbed).
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from middleware.request_scope import RequestScopeMiddleware

import panel_principal
import routines_store as rs
from routers import routines as rr
from routines_support import ALEX, RILEY, SAM, run, store  # noqa: F401 - store is a fixture

pytestmark = pytest.mark.ci_safe
ROLES = {ALEX: "adult", SAM: "adult", RILEY: "child"}


@pytest.fixture
def api(store, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    caller = {"user": None, "panel": False}

    async def is_panel(request, user, db=None, *, mode=None):
        return bool(caller["panel"])

    async def role(uid):
        return ROLES.get(uid)

    monkeypatch.setattr(panel_principal, "is_panel_guest", is_panel)
    monkeypatch.setattr(rs, "member_role", role)
    app = FastAPI()
    app.add_middleware(RequestScopeMiddleware)   # as main.py: one erase-stamp snapshot per request
    app.include_router(rr.router)
    app.dependency_overrides[rr._caller] = lambda: caller["user"]
    app.dependency_overrides[rr.get_current_user] = lambda: caller["user"] or {"user_id": "guest", "role": "guest"}   # the declared auth dependencies
    store.conn.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
    store.conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [(ALEX, "Alex", "user"), (SAM, "Sam", "user"),
                                                                   (RILEY, "Riley", "user"), ("guest", "Guest", "guest")])
    store.conn.commit()
    return type("Env", (), {"c": TestClient(app), "caller": caller, "db": store})


def _as(env, uid):
    env.caller.update(user={"user_id": uid, "role": "user"}, panel=False)


def _make(env, **kw):
    body = {"for": RILEY, "name": "Morning", "anchor": "waking", "days": "school_days",
            "steps": [{"text": "teeth", "kind": "check"}, {"text": "tablets", "kind": "medicine"}], **kw}
    return env.c.post("/api/routines", json=body)


def test_an_adult_sets_up_a_childs_routine_and_sees_whom_they_may_set_one_up_for(api):
    """Control run: with ``people_for``'s child filter dropped SAM (another adult) is offered."""
    _as(api, ALEX)
    got = _make(api)
    assert got.status_code == 200 and got.json()["for"] == RILEY and got.json()["given"] is True and got.json()["days"] == "school_days"
    body = api.c.get("/api/routines/manage").json()
    assert [(p["id"], p["me"]) for p in body["people"]] == [(ALEX, True), (RILEY, False)]
    assert [r["name"] for r in body["routines"]] == ["Morning"] and body["days"] == ["every_day", "school_days", "weekends"]


@pytest.mark.parametrize("who", ["panel", "guest", "device"])
def test_nobody_but_a_members_own_session_manages(api, who):
    """Control run: with ``_manager`` accepting the panel the bare panel creates a routine."""
    if who == "panel":
        api.caller.update(user=None, panel=True)
    elif who == "guest":
        api.caller.update(user={"user_id": "guest", "role": "guest"})
    else:
        api.caller.update(user={"user_id": ALEX, "role": "user", "device_token_role": "panel"})
    assert _make(api).status_code == 403
    assert api.c.get("/api/routines/manage").status_code == 403
    assert api.db.q("SELECT COUNT(*) FROM routines")[0][0] == 0


def test_a_child_sets_up_their_own_and_nobody_elses(api):
    """Owner answer 2026-11-30. Control run: with the child clause refusing every child the first create is 403."""
    _as(api, RILEY)
    got = _make(api, **{"for": "me", "steps": [{"text": "read", "kind": "check"}]})
    assert got.status_code == 200 and got.json()["given"] is False
    assert _make(api, **{"for": "house"}).json()["detail"] == "adults_only"
    assert _make(api, **{"for": SAM}).json()["detail"] == "adults_only"


def test_the_whole_edit_cycle_for_a_childs_routine(api):
    """Add, move, remove, rename, delete: each through the store's management entry points. Control run: with the add route
    calling main's ``add_step`` the adult's add is ``not_found`` (main's ``can_see`` hides a child's routine from an adult)."""
    _as(api, ALEX)
    rid = _make(api).json()["id"]
    step = api.c.post(f"/api/routines/{rid}/steps", json={"text": "shoes", "kind": "check"})
    assert step.status_code == 200, step.text
    sid = step.json()["id"]
    moved = api.c.post(f"/api/routines/{rid}/steps/{sid}/move", json={"to": "first"}).json()["steps"]
    assert [s["text"] for s in moved] == ["shoes", "teeth", "tablets"]
    assert api.c.delete(f"/api/routines/{rid}/steps/{sid}").status_code == 200
    assert api.c.patch(f"/api/routines/{rid}", json={"name": "School"}).json()["name"] == "School"
    _as(api, RILEY)                                                      # the child adds, and may not rename
    assert api.c.post(f"/api/routines/{rid}/steps", json={"text": "fish", "kind": "check"}).status_code == 200
    assert api.c.patch(f"/api/routines/{rid}", json={"name": "Mine"}).json()["detail"] == "adults_only"
    _as(api, ALEX)
    assert api.c.delete(f"/api/routines/{rid}").status_code == 200
    assert api.db.q("SELECT COUNT(*) FROM routines")[0][0] == 0


def test_another_adult_routine_is_not_found(api):
    _as(api, SAM)
    rid = _make(api, **{"for": "me"}).json()["id"]
    _as(api, ALEX)
    assert api.c.patch(f"/api/routines/{rid}", json={"name": "x"}).status_code == 404
    assert api.c.delete(f"/api/routines/{rid}").status_code == 404


def test_the_child_pauses_and_the_card_says_paused(api):
    """Owner decision 5. Control run: with ``_day_json`` ignoring ``paused`` the card's flag stays False."""
    _as(api, ALEX)
    rid = _make(api).json()["id"]
    _as(api, RILEY)
    assert api.c.post(f"/api/routines/{rid}/pause", json={}).json()["paused"] == ["2026-11-12"]
    day = api.c.get("/api/routines/today").json()["routines"][0]
    assert day["paused"] is True and day["steps"] == []
    assert api.c.post(f"/api/routines/{rid}/pause", json={"from": "2026-11-01"}).json()["detail"] == "past_day"
    assert api.c.delete(f"/api/routines/{rid}/pause").json()["resumed"] == 1
    assert api.c.get("/api/routines/today").json()["routines"][0]["paused"] is False


def test_an_adults_own_session_ticks_a_childs_ordinary_line_not_the_medicine(api):
    """Owner decision 6. Control run: with ``carer`` passed False from ``act`` the adult's tick is 404."""
    _as(api, ALEX)
    rid = _make(api).json()["id"]
    day = api.c.get(f"/api/routines/today?for={rid}").json()["routines"][0]
    teeth, tablets = [s["id"] for s in day["steps"]]
    _as(api, SAM)
    assert api.c.post("/api/routines/steps/act", json={"step": teeth, "action": "done"}).json()["state"] == "done"
    assert api.c.post("/api/routines/steps/act", json={"step": tablets, "action": "done"}).status_code == 404
    api.caller.update(user=None, panel=True)                              # the bare panel ticks nothing (owner 2026-11-30)
    assert api.c.post("/api/routines/steps/act", json={"step": tablets, "action": "skip"}).status_code == 403
    assert api.c.get(f"/api/routines/today?for={rid}").status_code == 403



def test_an_admin_sets_a_carer_who_then_ticks_an_ordinary_line_and_not_the_medicine(api):
    """Control run: with ``_manager`` skipped for the carer routes the plain member's grant is 200."""
    api.db.conn.execute("CREATE TABLE IF NOT EXISTS auth_users (user_id TEXT PRIMARY KEY, role TEXT)")
    api.db.conn.executemany("INSERT INTO auth_users VALUES (?, ?)", [(ALEX, "admin"), (SAM, "user")])
    api.db.conn.commit()
    _as(api, SAM)
    assert api.c.post("/api/routines/carers", json={"cared_for": SAM, "carer": SAM}).status_code in (400, 403)
    r = api.c.post("/api/routines/carers", json={"cared_for": ALEX, "carer": SAM})
    assert r.status_code == 403 and r.json()["detail"] == "Admin access required"      # the route's declared require_admin
    assert api.db.q("SELECT COUNT(*) FROM carer_grants") == [(0,)]
    rid = _make(api, **{"for": "me", "steps": [{"text": "tablets", "kind": "medicine"}, {"text": "walk", "kind": "check"}]}).json()["id"]
    api.caller.update(user={"user_id": ALEX, "role": "admin"}, panel=False)   # the admin's own session
    g = api.c.post("/api/routines/carers", json={"cared_for": SAM, "carer": RILEY})
    assert g.status_code == 200 and api.c.get("/api/routines/carers").json()["grants"][0]["carer_ref"] == RILEY
    assert api.c.post("/api/routines/carers", json={"cared_for": SAM}).status_code == 400
    _as(api, RILEY)
    line = api.c.get(f"/api/routines/today?for={rid}")
    assert line.status_code == 404                                       # a carer ticks; they do not manage the routine
    import routines_store as _rs
    lines = run(_rs.open_lines_for(RILEY, SAM))
    assert [x["text"] for x in lines] == ["walk"]                         # never the medicine line (as on main)
    assert api.c.post("/api/routines/steps/act", json={"step": lines[0]["id"], "action": "done"}).json()["state"] == "done"
    med = api.db.q("SELECT id FROM routine_day_steps WHERE text = 'tablets'")[0][0]
    assert api.c.post("/api/routines/steps/act", json={"step": med, "action": "done"}).status_code == 404
    gid = g.json()["id"]
    # the carer's permissions are an admin's choice (owner 2026-12-01); the defaults are the template. A non-admin's PATCH is
    # refused by the route (require_admin) AND by the store (_require_admin); the route's declaration is pinned by
    # test_mutating_routes_declare_auth (control: the declaration dropped fails that scan).
    assert g.json()["permissions"] == {"see_routines": True, "see_medicine": True, "tick_ordinary": True, "tick_medicine": False}
    assert api.c.patch(f"/api/routines/carers/{gid}", json={"permissions": {"tick_medicine": True}}).status_code == 403
    api.caller.update(user={"user_id": ALEX, "role": "admin"}, panel=False)
    assert api.c.patch(f"/api/routines/carers/{gid}", json={"permissions": {"tick_medicine": "yes"}}).status_code == 400
    assert api.c.patch(f"/api/routines/carers/{gid}", json={"permissions": {"tick_medicine": True}}).json()["permissions"][
        "tick_medicine"] is True
    _as(api, RILEY)
    assert api.c.post("/api/routines/steps/act", json={"step": med, "action": "done"}).json()["state"] == "done"
    api.caller.update(user={"user_id": ALEX, "role": "admin"}, panel=False)   # the admin's own session
    assert api.c.delete(f"/api/routines/carers/{gid}").json()["revoked"] is True
    # a relationship ROLE (owner 2026-12-01: "set a carer, parent or guardian"): each starts from its own template. Control run:
    # with ``grant_carer`` ignoring ``role`` (always the carer template) the parent cannot tick the medicine.
    listing = api.c.get("/api/routines/carers").json()
    assert {m["id"] for m in listing["members"]} >= {ALEX, SAM} and listing["guests"] == []    # picked from a list, never typed
    assert api.c.post("/api/routines/carers", json={"cared_for": SAM, "carer": RILEY, "role": "uncle"}).status_code == 400
    p = api.c.post("/api/routines/carers", json={"cared_for": SAM, "carer": RILEY, "role": "parent"}).json()
    assert p["role"] == "parent" and all(p["permissions"].values())
    api.db.conn.execute("UPDATE routine_day_steps SET state = 'pending' WHERE text = 'tablets'")
    api.db.conn.commit()
    _as(api, RILEY)
    assert api.c.post("/api/routines/steps/act", json={"step": med, "action": "done"}).json()["state"] == "done"


def test_an_existing_routines_days_change_and_only_who_may_rename_may_change_them(api):
    """Landing review of f15fc096: PATCH takes the days too. Control runs: with the route ignoring ``days`` the list still says
    school days; with ``set_days`` asking ``_managed`` without ``change=True`` the child changes the days of a routine an adult
    made for them."""
    _as(api, ALEX)
    rid = _make(api).json()["id"]
    got = api.c.patch(f"/api/routines/{rid}", json={"days": "weekends"})
    assert got.status_code == 200 and got.json()["days"] == "weekends", got.text
    assert [r["days"] for r in api.c.get("/api/routines/manage").json()["routines"]] == ["weekends"]
    assert api.c.patch(f"/api/routines/{rid}", json={"days": "fortnightly"}).status_code == 400
    assert api.c.patch(f"/api/routines/{rid}", json={}).json()["detail"] == "nothing_to_change"
    _as(api, RILEY)                                                      # the child may not change an adult's routine
    assert api.c.patch(f"/api/routines/{rid}", json={"days": "every_day"}).json()["detail"] == "adults_only"
    _as(api, ALEX)
    assert [r["days"] for r in api.c.get("/api/routines/manage").json()["routines"]] == ["weekends"]
