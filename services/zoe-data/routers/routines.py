"""The routines card API (flag-dark ``ZOE_ROUTINES``: off = the routes do not exist, read per request (``_Gated``): the app's
own 404, as for a path nobody mounted, before the method, the body, auth or the database is looked at).

  GET  /api/routines/today        today's copy of every routine the caller may see (``?for=<routine id>``: one routine the caller
                                  MANAGES, e.g. an adult's view of a child's routine to tick for them)
  POST /api/routines/steps/act    ``{"step", "action"}``  action = done | skip | snooze | undo (a member's own session may tick an
                                  ordinary line of anyone's routine: ``carer``; a medicine line stays its verified subject's, as on main; the bare
                                  panel with nobody identified ticks nothing: 403)

  MANAGING (a member's own signed-in session only, a PIN sign-in at the panel included; never the bare panel or a device):
  GET    /api/routines/manage                      the routines the caller manages, whom they may set one up for, the choices
  POST   /api/routines                             ``{"for": <id>|"me"|"house", "name", "anchor", "days", "steps": [{text, kind}]}``
  PATCH  /api/routines/{id}                        ``{"name"?, "days"?}`` (days: one of ``rs.DAY_CHOICES``)
  DELETE /api/routines/{id}
  POST   /api/routines/{id}/steps                  ``{"text", "kind"}`` (a permanent step)
  DELETE /api/routines/{id}/steps/{step}
  POST   /api/routines/{id}/steps/{step}/move      ``{"to": up|down|first|last}``
  POST   /api/routines/{id}/pause                  ``{"from": YYYY-MM-DD (default today), "until": YYYY-MM-DD (default from)}``
  DELETE /api/routines/{id}/pause                  resume

  CARERS (an admin's own session; the settings home is the permissions work's): GET /api/routines/carers, POST
  /api/routines/carers ``{"cared_for", "carer" (a member id) | "carer_guest" (a named guest's people id), "role"? (carer |
  parent | guardian), "expires_at"?, "permissions"?}``, PATCH /api/routines/carers/{grant id} ``{"permissions": {see_routines, see_medicine, tick_ordinary,
  tick_medicine}}`` (any of them), DELETE /api/routines/carers/{grant id}.

  THE PANEL CARD (``routines_card``): POST /api/routines/card ``{"action": done|later}`` with the ``X-Panel-Card`` token a voice
  turn pushed; the panel or the card's member's own session; acts only on the step Zoe just named.

WHO:
  * a signed-in member's own session (never a device token, a panel principal or an auth outage): acts as the member, verified.
  * the panel with nobody identified: sees FAMILY routines only, never verified, and ticks nothing (owner decision 2026-11-30:
    ticking is for anyone RECOGNISED).
    "The panel" is PROVED by the request, never by who a credential names (``_at_the_panel``): the strict ``registered`` test
    of ``panel_principal.is_panel_guest`` (a device token not presented over the Cloudflare tunnel, the kiosk credential, a
    registered panel address). A device token BOUND TO A MEMBER (``ZOE_DEVICE_TOKEN_BINDS_MEMBER=1``) is judged as the device it
    is, by that same test: it is never the member, and being a member's does not make it the panel.
  * anyone else: 403. An AUTH OUTAGE is nobody's evidence: a fail-closed 503 from authentication is the route's answer (it is
    never turned into "nobody identified", which a registered panel address would then pass), and a degraded principal is 403.
    Only "no valid session" (401) reads as nobody identified.

Every rule that decides a tick (who may see, the fridge rule, a medicine line only for its verified subject, no double act) is
in ``routines_store``; this module only says who is asking. A tap is ``routines_store.act_tapped``, so with
``ZOE_OS_ROUTINES=kernel`` it is made first and the Zoe OS kernel is told afterwards (``routine_door``); the store is the one
writer and this module holds no SQL. A kernel refusal of a change (none is made here today) is the app's 403 for
``kernel_door.Refused``. The voice tier's private card (an ``X-Panel-Card`` token) is not built on main and is not here.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from starlette.routing import Match

import panel_principal
import routines_store as rs
from auth import get_current_user, require_admin

ACTIONS = ("done", "skip", "snooze", "undo")


class _Gated(APIRoute):
    """A route of this router MATCHES NOTHING while ``ZOE_ROUTINES`` is off (read per request), so the app answers exactly as it
    did before the router was mounted: its own 404 ``{"detail": "Not Found"}`` for every method, body and parameter. A gate in a
    dependency runs too late: FastAPI parses the body (a malformed one is 422) before it solves any dependency."""

    @property
    def include_in_schema(self) -> bool:
        """Off = not in the app's OpenAPI document or its docs page either (they would otherwise list both operations and the
        tap's body schema with the flag off, where main lists neither). Read when the document is built."""
        return rs.enabled()

    @include_in_schema.setter
    def include_in_schema(self, value) -> None:      # (APIRoute.__init__ assigns it: the flag decides, not the mount)
        pass

    def matches(self, scope):
        match, child_scope = super().matches(scope)
        if match is not Match.NONE and not rs.enabled():
            return Match.NONE, {}
        return match, child_scope


router = APIRouter(prefix="/api/routines", tags=["routines"], route_class=_Gated)


def _refs(node, found: set) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/"):
            found.add(tuple(ref[len("#/components/"):].split("/", 1)))
        for value in node.values():
            _refs(value, found)
    elif isinstance(node, list):
        for value in node:
            _refs(value, found)


def _without_routines(doc: dict) -> dict:
    """``doc`` with this router's paths removed, and every component only they used (a copy: the cached document is untouched).
    What is left is what an app with the router never mounted would have generated."""
    ours = {r.path_format for r in router.routes if isinstance(r, _Gated)}
    out = dict(doc)
    out["paths"] = {k: v for k, v in doc.get("paths", {}).items() if k not in ours}
    components = doc.get("components")
    if not components:
        return out
    wanted: set = set()
    _refs({k: v for k, v in out.items() if k != "components"}, wanted)
    kept: dict = {}
    todo = list(wanted)
    while todo:                                   # a kept component may itself refer to others
        kind, name = todo.pop()
        if name in kept.get(kind, {}) or name not in components.get(kind, {}):
            continue
        kept.setdefault(kind, {})[name] = components[kind][name]
        more: set = set()
        _refs(components[kind][name], more)
        todo.extend(more)
    if kept:
        out["components"] = {kind: {n: components[kind][n] for n in components[kind] if n in names} for kind, names in kept.items()}
    else:
        out.pop("components", None)
    return out


def _with_routines(doc: dict) -> dict:
    """``doc`` with this router's operations in it (a copy; the cached document is untouched). FastAPI decides which routes a
    document lists in its own bookkeeping, and in some versions fixes that when the router is MOUNTED, so a router mounted while
    the flag was off stays out of the document after the flag comes on. When that has happened, this router's own part is
    generated from its routes and added; when FastAPI already listed them, ``doc`` is returned as it is."""
    ours = {r.path_format for r in router.routes if isinstance(r, _Gated)}
    if ours <= set(doc.get("paths", {})):
        return doc
    from fastapi.openapi.utils import get_openapi

    mine = get_openapi(title=str(doc.get("info", {}).get("title", "")), version=str(doc.get("info", {}).get("version", "")),
                       routes=router.routes)
    out = dict(doc)
    out["paths"] = {**doc.get("paths", {}), **mine.get("paths", {})}
    components = {kind: dict(items) for kind, items in (doc.get("components") or {}).items()}
    for kind, items in (mine.get("components") or {}).items():
        for name, schema in items.items():
            components.setdefault(kind, {}).setdefault(name, schema)
    if components:
        out["components"] = components
    return out


def follow_flag_in_openapi(app) -> None:
    """The served OpenAPI document follows ``ZOE_ROUTINES`` at request time, in both directions. FastAPI caches the generated
    document and decides which routes to list when it builds it (and, in recent versions, only when the routes change), so
    ``_Gated.include_in_schema`` alone can leave a stale or wrong document after a flip. On: the cached document, rebuilt when
    the flag flipped since it was built. Off: a copy with this router's paths and the components only they used removed, which
    equals the document of an app that never mounted it. Call once on the app the router is mounted on."""
    build = app.openapi
    built_under: list = [None]
    # The filtered document, built once per (flag value, FastAPI document it was made from) and served as that same object after,
    # as FastAPI serves ``app.openapi_schema``. Like FastAPI's, it is never invalidated by adding routers later (FastAPI builds
    # once and keeps it); it is dropped only when FastAPI hands back a different document object (the flag flip below resets
    # it, or someone cleared ``app.openapi_schema``). ``base`` is held so ``is`` cannot be fooled by a reused id.
    cache: dict = {"base": None, "docs": {}}

    def openapi():
        now = rs.enabled()
        if built_under[0] is not None and built_under[0] != now:
            app.openapi_schema = None
        built_under[0] = now
        doc = build()
        if cache["base"] is not doc:
            cache["base"], cache["docs"] = doc, {}
        served = cache["docs"].get(now)
        if served is None:
            served = _with_routines(doc) if now else _without_routines(doc)
            served = copy.deepcopy(served)           # ALWAYS an own copy (flag on too, where the document may be FastAPI's own):
            #                                          a mutation of a served variant never reaches the other or the app's schema
            cache["docs"][now] = served
        return served

    app.openapi = openapi


async def _caller(request: Request) -> Optional[dict]:
    try:
        return await get_current_user(request)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise                        # an auth outage (503, fail closed), anything unexpected: the request fails as it is
        return None                      # no valid session: nobody is identified (the panel, if the request proves it is one)


@dataclass
class Who:
    actor: Optional[str]                 # None = the household at the panel
    verified: bool


def _own_session(u: dict) -> bool:
    return ("device_token_role" not in u and not u.get("panel_id") and not u.get("auth_degraded")
            and panel_principal.is_member(u) and not panel_principal.is_guest_id(u.get("user_id")))


async def _at_the_panel(request: Request, u: dict) -> bool:
    """Is this request, which is NOT a member's own session, demonstrably the wall panel? Whoever its credential names is set
    aside: it is judged as an anonymous device carrying only its panel id. Never an auth-outage principal. Fails closed."""
    try:
        if u.get("auth_degraded"):
            return False
        device = {"user_id": "guest", "role": "guest"}
        if u.get("panel_id"):
            device["panel_id"] = u["panel_id"]
        return bool(await panel_principal.is_panel_guest(request, device, None, mode="registered"))
    except Exception:  # noqa: BLE001 - fail closed
        return False


async def _which_panel(request: Request, u: dict) -> str:
    """WHICH panel this request is (``panel_principal.panel_of``, judged as the anonymous device it is, as ``_at_the_panel``):
    a concrete panel id, or "" when it cannot be resolved. Never raises."""
    try:
        if u.get("auth_degraded"):
            return ""
        device = {"user_id": "guest", "role": "guest"}
        if u.get("panel_id"):
            device["panel_id"] = u["panel_id"]
        return str(await panel_principal.panel_of(request, device, None) or "")
    except Exception:  # noqa: BLE001 - fail closed
        return ""


async def _who(request: Request, caller: Optional[dict] = Depends(_caller)) -> Who:
    u = caller or {}
    if _own_session(u):
        return Who(str(u["user_id"]), True)
    if await _at_the_panel(request, u):
        return Who(None, False)
    raise HTTPException(status_code=403, detail="Sign in, or use the wall panel")


def _day_json(d: dict, *, paused: bool = False) -> dict:
    r = d["routine"]
    return {"routine": {"id": r["id"], "name": r["name"], "anchor": r["anchor"], "visibility": r["visibility"]}, "paused": paused,
            "day_id": d["day_id"],
            "steps": [{"id": s["id"], "text": s["text"], "kind": s["kind"], "state": s["state"], "today_only": bool(s.get("today_only"))}
                      for s in d["steps"]]}


@router.get("/today")
async def today(who: Who = Depends(_who), for_: Optional[str] = Query(None, alias="for")):
    now = rs._now_utc()                                      # the store's own clock, read ONCE: every copy and the answer's day are the same day
    day = rs.household_today(now)
    out = []
    try:
        if for_:
            if not who.actor:
                raise HTTPException(status_code=403, detail="Sign in to see that routine")
            d = await rs.day_for(who.actor, for_, day)
            if d is None:
                raise HTTPException(status_code=404, detail="not_found")
            return {"day": day.isoformat(), "routines": [_day_json(d, paused=await rs.paused_on(who.actor, for_, day))]}
        for r in await rs.list_routines(who.actor):
            if not r.get("enabled", 1):
                continue
            d = await rs.day_copy(who.actor, r["id"], day, now=now)   # None: it does not run today, or its name is shielded
            if d is not None:
                out.append(_day_json(d, paused=await rs.paused_on(who.actor, r["id"], day)))
    except rs.StoreError as exc:                             # as ``act`` does: the store's fixed code and status, never free text
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    return {"day": day.isoformat(), "routines": out}


class _Act(BaseModel):
    action: str
    step: str = ""                       # a day-line id from ``/today``


@router.post("/steps/act")
async def act(body: _Act, who: Who = Depends(_who)):
    if body.action not in ACTIONS:
        raise HTTPException(status_code=400, detail="unknown action")
    if not body.step:
        raise HTTPException(status_code=400, detail="step required")
    if who.actor is None:
        # Owner decision 2026-11-30: ticking is for anyone RECOGNISED in the household. The bare panel with nobody identified
        # still SEES the family routines; it ticks nothing (main's household tap stays in the store for main's own callers).
        raise HTTPException(status_code=403, detail="Say who you are to tick that")
    try:
        out = await rs.act_tapped(who.actor, body.step, body.action, verified=who.verified, carer=who.verified)
    except rs.StoreError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    return {"ok": True, "state": out["state"], "previous": out["previous"]}


# -- managing (own session only) ---------------------------------------------------------------------------------------------------
async def _manager(request: Request, caller: Optional[dict] = Depends(_caller)) -> str:
    """A member's own signed-in session (a PIN sign-in at the panel is one); the bare panel, a device token, a guest: 403."""
    u = caller or {}
    if _own_session(u):
        return str(u["user_id"])
    raise HTTPException(status_code=403, detail="Sign in to change routines")


def _store_error(exc: "rs.StoreError"):
    raise HTTPException(status_code=exc.status, detail=exc.code) from exc


def _routine_json(r: dict) -> dict:
    days = next((k for k, v in rs.DAY_CHOICES.items() if v == r.get("days_rule")), "custom")
    return {"id": r["id"], "name": r["name"], "anchor": r["anchor"], "days": days, "for": r["user_id"],
            "household": r["visibility"] == "family", "given": bool(r.get("given")), "paused": list(r.get("paused") or []),
            "steps": [{"id": s["id"], "text": s["text"], "kind": s["kind"], "position": s["position"]} for s in r.get("steps") or []]}


@router.get("/manage")
async def manage(actor: str = Depends(_manager)):
    try:
        routines = await rs.manageable_routines(actor)
        people = await rs.people_for(actor)
    except rs.StoreError as exc:
        _store_error(exc)
    return {"routines": [_routine_json(r) for r in routines], "people": people, "anchors": list(rs.ANCHORS),
            "days": list(rs.DAY_CHOICES), "kinds": list(rs.KINDS)}


class _Step(BaseModel):
    text: str
    kind: str = "check"


class _Create(BaseModel):
    for_: str = Field("me", alias="for")
    name: str
    anchor: str
    days: str = "every_day"
    steps: list[_Step] = []


@router.post("", dependencies=[Depends(panel_principal.require_member)])
async def create(body: _Create, actor: str = Depends(_manager)):
    house = body.for_ == "house"
    subject = actor if body.for_ in ("me", "house") else body.for_
    try:
        r = await rs.create_for(actor, subject, body.name, body.anchor, days=body.days, household=house,
                                steps=[(s.text, s.kind) for s in body.steps])
    except rs.StoreError as exc:
        _store_error(exc)
    return _routine_json(r)


class _Change(BaseModel):
    name: Optional[str] = None
    days: Optional[str] = None                     # one of ``rs.DAY_CHOICES``


@router.patch("/{routine_id}", dependencies=[Depends(panel_principal.require_member)])
async def rename(routine_id: str, body: _Change, actor: str = Depends(_manager)):
    """A new name and/or which days it runs; each its own store write, with its own permission and kernel ask."""
    if body.name is None and body.days is None:
        raise HTTPException(status_code=400, detail="nothing_to_change")
    out: dict = {"id": routine_id}
    try:
        if body.name is not None:
            out.update(await rs.rename_routine(actor, routine_id, body.name))
        if body.days is not None:
            out.update(await rs.set_days(actor, routine_id, body.days))
    except rs.StoreError as exc:
        _store_error(exc)
    return out


@router.delete("/{routine_id}", dependencies=[Depends(panel_principal.require_member)])
async def delete(routine_id: str, actor: str = Depends(_manager)):
    try:
        return await rs.delete_routine(actor, routine_id)
    except rs.StoreError as exc:
        _store_error(exc)


@router.post("/{routine_id}/steps", dependencies=[Depends(panel_principal.require_member)])
async def add_step(routine_id: str, body: _Step, actor: str = Depends(_manager)):
    try:
        return await rs.add_step_managed(actor, routine_id, body.text, body.kind)
    except rs.StoreError as exc:
        _store_error(exc)


@router.delete("/{routine_id}/steps/{step_id}", dependencies=[Depends(panel_principal.require_member)])
async def remove_step(routine_id: str, step_id: str, actor: str = Depends(_manager)):
    try:
        return await rs.remove_step(actor, routine_id, step_id)
    except rs.StoreError as exc:
        _store_error(exc)


class _Move(BaseModel):
    to: str


@router.post("/{routine_id}/steps/{step_id}/move", dependencies=[Depends(panel_principal.require_member)])
async def move_step(routine_id: str, step_id: str, body: _Move, actor: str = Depends(_manager)):
    try:
        steps = await rs.move_step(actor, routine_id, step_id, body.to)
    except rs.StoreError as exc:
        _store_error(exc)
    return {"steps": [{"id": s["id"], "text": s["text"], "kind": s["kind"], "position": s["position"]} for s in steps]}


class _Pause(BaseModel):
    from_: Optional[str] = Field(None, alias="from")
    until: Optional[str] = None


def _date(value: Optional[str]):
    from datetime import date

    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise HTTPException(status_code=400, detail="bad_date") from None


@router.post("/{routine_id}/pause", dependencies=[Depends(panel_principal.require_member)])
async def pause(routine_id: str, body: _Pause, actor: str = Depends(_manager)):
    start = _date(body.from_) or rs.household_today()
    try:
        return await rs.pause_routine(actor, routine_id, start, _date(body.until))
    except rs.StoreError as exc:
        _store_error(exc)


@router.delete("/{routine_id}/pause", dependencies=[Depends(panel_principal.require_member)])
async def resume(routine_id: str, actor: str = Depends(_manager)):
    try:
        return await rs.resume_routine(actor, routine_id)
    except rs.StoreError as exc:
        _store_error(exc)


# -- the panel's routine card (routines_card): a tap is a spoken "done" / "later" on the step Zoe just named ---------------------
class _CardTap(BaseModel):
    action: str


@router.post("/card", dependencies=[Depends(panel_principal.require_member_or_panel)])
async def card_tap(body: _CardTap, request: Request, caller: Optional[dict] = Depends(_caller)):
    """``X-Panel-Card`` = the card's token (header only). The request must be the panel itself, or the card's member's own
    session; the tap then acts as that member on the one step Zoe named (``routines_card.tap``)."""
    import routines_card

    token = request.headers.get("X-Panel-Card", "")
    card = routines_card._CARDS.get(token)
    u = caller or {}
    if card is None:
        raise HTTPException(status_code=404, detail="card_gone")
    mine = _own_session(u) and str(u.get("user_id")) == card.member
    if not mine and not await _at_the_panel(request, u):
        raise HTTPException(status_code=403, detail="not_your_card")
    panel = "" if mine else await _which_panel(request, u)
    try:
        return await routines_card.tap(token, body.action, caller=u, panel=panel)
    except routines_card.CardError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    except rs.StoreError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc


# -- carer grants (an admin sets "this person is cared for by these people") -------------------------------------------------------
class _Carer(BaseModel):
    cared_for: str
    carer: Optional[str] = None
    carer_guest: Optional[str] = None
    expires_at: Optional[str] = None
    permissions: Optional[dict] = None             # any of ``rs.CARER_PERMS`` -> bool; the rest the role's template
    role: str = "carer"                            # carer | parent | guardian (``rs.ROLE_DEFAULTS``)


class _CarerPerms(BaseModel):
    permissions: dict


@router.get("/carers", dependencies=[Depends(require_admin)])
async def carers(actor: str = Depends(_manager)):
    try:
        return {"grants": await rs.carer_grants(actor), **await rs.carer_people(actor)}
    except rs.StoreError as exc:
        _store_error(exc)


@router.post("/carers", dependencies=[Depends(require_admin)])
async def grant_carer(body: _Carer, actor: str = Depends(_manager)):
    from datetime import datetime

    if bool(body.carer) == bool(body.carer_guest):
        raise HTTPException(status_code=400, detail="carer_or_carer_guest")
    try:
        until = datetime.fromisoformat(body.expires_at) if body.expires_at else None
    except ValueError:
        raise HTTPException(status_code=400, detail="bad_date") from None
    ref = body.carer or rs.guest_ref(str(body.carer_guest))
    try:
        return await rs.grant_carer(actor, body.cared_for, ref, expires_at=until, permissions=body.permissions,
                                     role=body.role)
    except rs.StoreError as exc:
        _store_error(exc)


@router.patch("/carers/{grant_id}", dependencies=[Depends(require_admin)])
async def set_carer_permissions(grant_id: str, body: _CarerPerms, actor: str = Depends(_manager)):
    """An admin changes what one carer may do (owner 2026-12-01: carers are "based off permissions in settings")."""
    try:
        return await rs.set_carer_permissions(actor, grant_id, body.permissions)
    except rs.StoreError as exc:
        _store_error(exc)


@router.delete("/carers/{grant_id}", dependencies=[Depends(require_admin)])
async def revoke_carer(grant_id: str, actor: str = Depends(_manager)):
    try:
        return await rs.revoke_carer(actor, grant_id)
    except rs.StoreError as exc:
        _store_error(exc)
