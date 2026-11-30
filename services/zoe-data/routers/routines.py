"""The routines card API (flag-dark ``ZOE_ROUTINES``: off = the routes do not exist, read per request (``_Gated``): the app's
own 404, as for a path nobody mounted, before the method, the body, auth or the database is looked at).

  GET  /api/routines/today        today's copy of every routine the caller may see
  POST /api/routines/steps/act    ``{"step", "action"}``  action = done | skip | snooze | undo

WHO:
  * a signed-in member's own session (never a device token, a panel principal or an auth outage): acts as the member, verified.
  * the panel with nobody identified: sees FAMILY routines only and taps as the household (the fridge rule), never verified.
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

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.routing import Match

import panel_principal
import routines_store as rs
from auth import get_current_user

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


async def _who(request: Request, caller: Optional[dict] = Depends(_caller)) -> Who:
    u = caller or {}
    if _own_session(u):
        return Who(str(u["user_id"]), True)
    if await _at_the_panel(request, u):
        return Who(None, False)
    raise HTTPException(status_code=403, detail="Sign in, or use the wall panel")


def _day_json(d: dict) -> dict:
    r = d["routine"]
    return {"routine": {"id": r["id"], "name": r["name"], "anchor": r["anchor"], "visibility": r["visibility"]},
            "day_id": d["day_id"],
            "steps": [{"id": s["id"], "text": s["text"], "kind": s["kind"], "state": s["state"], "today_only": bool(s.get("today_only"))}
                      for s in d["steps"]]}


@router.get("/today")
async def today(who: Who = Depends(_who)):
    now = rs._now_utc()                                      # the store's own clock, read ONCE: every copy and the answer's day are the same day
    day = rs.household_today(now)
    out = []
    try:
        for r in await rs.list_routines(who.actor):
            if not r.get("enabled", 1):
                continue
            d = await rs.day_copy(who.actor, r["id"], day, now=now)   # None: it does not run today, or its name is shielded
            if d is not None:
                out.append(_day_json(d))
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
    try:
        out = await rs.act_tapped(who.actor, body.step, body.action, verified=who.verified)
    except rs.StoreError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from exc
    return {"ok": True, "state": out["state"], "previous": out["previous"]}
