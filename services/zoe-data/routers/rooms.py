"""Zoe-owned rooms: create rooms, put devices in them.

Rooms are a ZOE concept, not a Home Assistant one. A user with no HA knowledge
creates "Bedroom" and drops devices into it; a power user can additionally point
a room at an HA area (``ha_area_id``) so a later import can pull that area's
devices in. The link is enrichment — a room without one is completely normal.

Why this exists at all: rooms today are inferred by reading a room word out of a
device's friendly name (``smart_home_service._room_of``). That is invisible
storage the user cannot edit, and it silently fails on any device whose name
omits its room — the live house's first real switch arrived as "Bedroom 1 Switch
1". Storing the mapping makes it correctable and makes "the light in HERE"
answerable.

Contract shape — FLAT and already-resolved, matching ``panel_config.py``: a room
carries its devices with their live name/state/icon resolved server-side, so the
client renders rather than making a second round-trip and re-deriving shape.

``entity_id`` is validated for SHAPE ONLY, never against a domain allow-list —
the same rule ``panel_config.py`` documents. This house has zero ``light.*``;
its controls are ``input_boolean.*``, ``switch.*``, ``input_number.*`` and
``scene.*``, so an allow-list would reject every real device.

Auth mirrors ``panel_config.py`` (security follow-up 2026-10-18):
  - GETs need a signed-in MEMBER or THE PANEL
    (``panel_principal.require_member_or_panel``): every device carries its live
    HA state, the same presence/lock signal ``/api/ha/entities`` refuses to an
    anonymous LAN caller since #2089. The kiosk reads them as the panel.
  - Writes need a MEMBER (``panel_principal.require_member``; with the two home levels on, an ADULT: ``require_room_editor``). They take no HA
    action, but a renamed, deleted or re-stocked room re-targets "the light in
    here" on the panel and the voice path. ``get_current_user`` alone resolved
    an anonymous LAN caller to ``guest`` and let it through. The estate answers a
    refusal with "Sign in to manage rooms".
  - WHAT A DEVICE IS AND WHO MAY USE IT (``GET /api/rooms/devices``, ``PUT /api/rooms/devices/{entity_id}``; ``home_devices.py``)
    is read by a member or the panel and SET ONLY BY AN ADULT identified as strongly as for opening the house
    (``require_adult`` -> ``acting_adult`` -> ``home_opening.full_adult``, asked on every write): an adult signed in on their
    own device, or the panel inside an adult's verified voice session. The bare panel, a guest, a child and an expired voice
    session cannot change who may use what. Two interfaces, one API: the panel's Rooms screen and the phone page
    ``setup-home.html``.
  - ROOM WRITES (create, rename, delete, set / remove a room's devices) go through ``require_room_editor``: with the two
    home-control levels on (``ZOE_OS_HOME=kernel``) the same adult check as the device PUT, on every write; with them off,
    main's rule (any signed-in member, never the panel). Reads are unchanged.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

import home_devices
from database import get_db
from panel_principal import get_current_user, require_member, require_member_or_panel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/rooms", tags=["rooms"])

MAX_ROOM_NAME_LEN = 40

# Domains the PICKER suggests. This is a suggestion filter, NOT a storage rule:
# `normalize_entity_id` still accepts any well-formed id, so an operator or a
# future importer can put anything in a room. Without it the picker offers all
# 48 live entities — `event.backup_automatic_backup`, every diagnostic
# `sensor.backup_*`, the assist-satellite plumbing — none of which are things
# anyone means by "a device in this room". Mirrors the dock's `_PINNABLE`.
_PICKABLE_DOMAINS = {
    "light", "switch", "input_boolean", "fan", "cover", "media_player",
    "climate", "scene", "input_number", "number", "lock", "vacuum",
}

# A device is in exactly one room, so a move is an UPSERT that steals the row
# from whatever room previously held it (see _link_device). Without that, the
# UNIQUE(entity_id) constraint would turn an ordinary "move the lamp to the
# bedroom" into a 500.


def normalize_room_name(raw: Any) -> str:
    """A display name. Free text (rooms are prose, not dock labels) but bounded.

    Unlike a dock pin name this may contain spaces — "Living Room" is the
    canonical example and forcing it to one word would be actively wrong.
    """
    if not isinstance(raw, str):
        raise ValueError("name must be a string")
    name = " ".join(raw.split())
    if not name:
        raise ValueError("name must not be empty")
    if len(name) > MAX_ROOM_NAME_LEN:
        raise ValueError(f"name must be at most {MAX_ROOM_NAME_LEN} characters")
    return name


def slugify(name: str) -> str:
    """The stable key an intent or panel matches on ("Living Room" → living_room).

    Derived once at creation and NOT re-derived on rename: a rename must not
    silently break a panel that is already pointing at the slug.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or "room"


def normalize_entity_id(raw: Any) -> str:
    """Accept ANY Home Assistant entity id — SHAPE ONLY (see module docstring)."""
    if not isinstance(raw, str):
        raise ValueError("entity_id must be a string")
    entity_id = raw.strip()
    if not entity_id:
        raise ValueError("entity_id must not be empty")
    if len(entity_id) > 256:
        raise ValueError("entity_id is too long")
    domain, sep, object_id = entity_id.partition(".")
    if not sep or not domain or not object_id:
        raise ValueError("entity_id must look like 'domain.object_id'")
    return entity_id


def normalize_ha_area_id(raw: Any) -> str | None:
    """Optional link to a Home Assistant area. Empty/None clears it."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("ha_area_id must be a string")
    area = raw.strip()
    if not area:
        return None
    if len(area) > 128:
        raise ValueError("ha_area_id is too long")
    return area


# ── resolution (pure — unit-tested without a DB) ──────────────────────────────

def resolve_device(entity_id: str, entity_index: dict[str, dict] | None) -> dict[str, Any]:
    """One device, flat and render-ready.

    A device HA does not currently return is kept and marked ``available:false``
    rather than dropped: the user put it in this room deliberately, and an HA
    hiccup must not silently empty their room. (``panel_config`` drops stale
    PINS because a pin it cannot resolve is unrenderable; a room membership is
    the user's own record and outlives HA's view of it.)
    """
    base: dict[str, Any] = {
        "entity_id": entity_id,
        "name": None,
        "state": None,
        "icon": None,
        "available": False,
    }
    if entity_index is None:
        return base
    entity = entity_index.get(entity_id)
    if entity is None:
        return base
    attrs = entity.get("attributes") or {}
    state = entity.get("state")
    base["name"] = attrs.get("friendly_name")
    base["state"] = state
    base["icon"] = attrs.get("icon")
    base["available"] = state not in (None, "unavailable", "unknown")
    return base


def build_room_payload(
    row: Any,
    entity_ids: list[str],
    entity_index: dict[str, dict] | None,
) -> dict[str, Any]:
    """Compose one flat room payload."""
    return {
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "ha_area_id": row["ha_area_id"],
        "linked_to_ha": bool(row["ha_area_id"]),
        "devices": [resolve_device(eid, entity_index) for eid in entity_ids],
        "ha_available": entity_index is not None,
    }


# ── live lookups ──────────────────────────────────────────────────────────────

async def _entity_index() -> dict[str, dict] | None:
    """Live HA entities by entity_id, or None when HA is unreachable.

    Reuses ``panel_config``'s reader rather than duplicating an entity store —
    None (not {}) means "unknown", so a blip cannot mark every device stale.
    """
    from routers.panel_config import _entity_index as panel_entity_index

    return await panel_entity_index()


async def room_entity_ids_for_panel(db, panel_id: str) -> set[str]:
    """The entity ids in the room a panel is standing in — "in here".

    Used by the voice path to break an otherwise-ambiguous bare command. Returns
    an EMPTY set for every "we don't know" case (no panel id, panel not in a
    room, room deleted, lookup failed), because the caller treats empty as "no
    room context" and behaves exactly as it did before rooms existed. A partial
    or wrong answer here would silently act on the wrong room's light, so
    "unknown" must never be approximated.
    """
    if not panel_id:
        return set()
    try:
        cursor = await db.execute(
            "SELECT room_id FROM panels WHERE panel_id = ?", (panel_id,)
        )
        row = await cursor.fetchone()
        room_id = row["room_id"] if row is not None else None
        if not room_id:
            return set()
        cursor = await db.execute(
            "SELECT entity_id FROM room_devices WHERE room_id = ?", (str(room_id),)
        )
        return {str(r["entity_id"]) for r in await cursor.fetchall()}
    except Exception:  # noqa: BLE001 — a lookup failure must not break the turn
        logger.warning("room lookup failed for panel %s", panel_id, exc_info=True)
        return set()


async def _room_row(db, room_id: str):
    cursor = await db.execute(
        "SELECT id, name, slug, ha_area_id FROM rooms WHERE id = ?", (room_id,)
    )
    return await cursor.fetchone()


async def _device_ids(db, room_id: str) -> list[str]:
    cursor = await db.execute(
        "SELECT entity_id FROM room_devices WHERE room_id = ? ORDER BY sort, entity_id",
        (room_id,),
    )
    return [str(r["entity_id"]) for r in await cursor.fetchall()]


# ── routes ────────────────────────────────────────────────────────────────────

# ── what a device IS and WHO may use it (home_devices.py) ──────────────────────────────────────────────────────────────────────
#: entities that RUN other things are not devices with a kind: who may run one is decided by what it does (home_runnables.py)
_NOT_DEVICES = {"scene", "script", "automation"}
NEEDS_ADULT = "Say “Zoe, it’s me” or sign in to change these."
#: a device moved to a room in ONE statement (an upsert on its unique entity id): never briefly in no room, and a move that
#: fails leaves it where it was (PostgreSQL and SQLite share this syntax; ``tests/test_home_devices_postgres.py``)
MOVE_DEVICE = ("INSERT INTO room_devices (room_id, entity_id, sort, created_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
               "ON CONFLICT (entity_id) DO UPDATE SET room_id = excluded.room_id, sort = excluded.sort")
_DEVICE_ERRORS = {
    "bad_entity": "That is not a device id.",
    "bad_kind": "kind must be one of: " + ", ".join(home_devices.KINDS),
    "bad_who": "who must be everyone, household or adults",
    "fixed_kind": "A lock or a cover is always that: it cannot be called something else.",
    "always_adults": "A lock or a cover is always for adults only.",
    "kind_not_for_device": "That device can't be called that: only a switch can be set to be something else.",
    "adults_only_device": "Zoe can't let anyone but an adult use that kind of device yet, so it stays adults only.",
    "unreadable": "Couldn't read that device's current setting, so nothing was changed. Try again in a moment.",
}


async def acting_adult(request: Any, user: dict | None) -> str | None:
    """The id of the ADULT acting on this request, identified as strongly as for opening the house (``home_opening.full_adult``),
    or None. Two ways and no other: a member signed in on their own device who is positively an adult by the account record;
    or THE PANEL while an adult's VERIFIED VOICE SESSION is open on it (``voice_session.active_member``: it closes
    ``ZOE_VOICE_SESSION_TTL_S``, default 120 s, after the last verified turn). A principal that carries panel identity (a
    device token, even one bound to an adult member; a kiosk credential; a registered address) is the panel and nothing more:
    only its voice session counts. The bare panel, a guest, a child and an expired session are None."""
    import home_opening
    from panel_principal import is_member

    u = dict(user or {})
    if "device_token_role" in u or u.get("panel_id") or not is_member(u):
        u = {**u, "user_id": "guest", "role": "guest"}
    return await home_opening.full_adult(u, request)


async def require_adult(request: Request, user: dict = Depends(require_member_or_panel)) -> dict:
    """An adult identified on THIS request (``acting_adult``): 403 otherwise. Asked on EVERY write, never once on entering a
    screen, so a voice session that has closed since the screen was opened changes nothing. Returns the caller's record with
    ``acting_adult`` set to who it is (the kernel is asked as that adult)."""
    adult = await acting_adult(request, user)
    if adult is None:
        raise HTTPException(status_code=403, detail=NEEDS_ADULT)
    return {**(user or {}), "acting_adult": adult}


async def require_room_editor(request: Request, user: dict = Depends(get_current_user)) -> dict:
    """Who may change ROOMS (create, rename, delete, set or remove a room's devices): the ONE rule for those five writes, a
    dependency, so it runs on EVERY write.

    * The two home-control levels ON (``ZOE_OS_HOME=kernel``, ``os_shadow.area_on("home")``): an ADULT identified on this
      request, the same check as ``PUT /devices/{id}`` (``require_member_or_panel`` then ``require_adult``: signed in on their
      own device, or the panel inside their verified voice session). A child, a guest, the bare panel and an expired session
      are refused 403 with the one sentence, ``NEEDS_ADULT``.
    * The levels OFF (any other value, the default): main's rule, unchanged: any signed-in member (``require_member``); the
      panel never."""
    import os_shadow

    if not os_shadow.area_on("home"):
        return await require_member(request, user)
    return await require_adult(request, await require_member_or_panel(request, user))


async def _devices_payload(db, caller: dict, request: Any) -> dict[str, Any]:
    import os_shadow

    entity_index = await _entity_index()
    cursor = await db.execute("SELECT id, name FROM rooms ORDER BY sort, name")
    rooms = [{"id": r["id"], "name": r["name"]} for r in await cursor.fetchall()]
    names = {r["id"]: r["name"] for r in rooms}
    cursor = await db.execute("SELECT room_id, entity_id FROM room_devices ORDER BY sort, entity_id")
    room_of = {str(r["entity_id"]): str(r["room_id"]) for r in await cursor.fetchall()}
    ids = list(room_of) + [e for e in (entity_index or {}) if e not in room_of and is_pickable(e)]
    ids = [e for e in ids if e.partition(".")[0] not in _NOT_DEVICES]
    facts = await home_devices.facts(ids, db)
    devices = []
    for entity_id in ids:
        fact = facts.get(entity_id.strip().lower()) or home_devices.settle(entity_id, None, home_devices.ADULTS)
        devices.append({**resolve_device(entity_id, entity_index), "room_id": room_of.get(entity_id),
                        "room_name": names.get(room_of.get(entity_id, "")), **home_devices.describe(entity_id, fact)})
    devices.sort(key=lambda d: (d["room_name"] is None, (d["room_name"] or "").lower(), (d.get("name") or d["entity_id"]).lower()))
    adult = await acting_adult(request, caller)
    return {"devices": devices, "rooms": rooms, "kinds": list(home_devices.KINDS), "ha_available": entity_index is not None,
            # who is looking, NOW: an adult identified as strongly as for opening the house (signed in on their own device, or
            # the panel inside an adult's verified voice session) may change these. Every write asks again.
            "can_edit": adult is not None, "viewer_full": adult is not None, "needs_adult": NEEDS_ADULT,
            # the two levels are the Zoe OS kernel's (ZOE_OS_HOME=kernel): until it is on, nothing here restricts anyone
            "enforced": bool(os_shadow.area_on("home"))}


@router.get("/devices")
async def list_devices(request: Request, db=Depends(get_db), caller: dict = Depends(require_member_or_panel)) -> dict[str, Any]:
    """Every device (in a room or not) with its room, what it IS (``kind``) and WHO may use it (``who``). A member or the panel."""
    return await _devices_payload(db, caller, request)


@router.put("/devices/{entity_id}")
async def set_device(entity_id: str, request: Request, user: dict = Depends(require_adult), db=Depends(get_db)) -> dict[str, Any]:
    """Say what a device is, who may use it, and / or which room it is in. AN ADULT ONLY, identified on this request
    (``require_adult``: signed in, or at the panel inside their verified voice session). Partial: an absent key is
    untouched. ``kind`` / ``who`` go through the Zoe OS kernel's door when it is on (``home_devices.set_facts``: asked first,
    never changed unchecked); ``room_id`` (null = no room) moves the device as ``PUT /{room_id}/devices`` does."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    try:
        entity_id = normalize_entity_id(entity_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if entity_id.partition(".")[0] in _NOT_DEVICES:
        raise HTTPException(status_code=400, detail="A scene or a script is not a device: who may run one depends on what it does")
    room_id = body.get("room_id") if "room_id" in body else False
    if room_id not in (False, None) and (not isinstance(room_id, str) or await _room_row(db, room_id) is None):
        raise HTTPException(status_code=404, detail="room not found")
    if "kind" in body or "who" in body:
        try:
            await home_devices.set_facts(db, entity_id, actor=str(user["acting_adult"]), kind=body.get("kind"), who=body.get("who"))
        except home_devices.DeviceError as exc:
            raise HTTPException(status_code=503 if exc.code == "unreadable" else 400,
                                detail=_DEVICE_ERRORS.get(exc.code, "That cannot be set."))
    if room_id is not False:
        # ONE statement moves the device (an upsert on its unique entity id), so it is never briefly in no room; taking it out
        # of every room is one DELETE
        if room_id is None:
            await db.execute("DELETE FROM room_devices WHERE entity_id = ?", (entity_id,))
        else:
            cursor = await db.execute("SELECT COALESCE(MAX(sort), -1) + 1 AS next FROM room_devices WHERE room_id = ?", (room_id,))
            row = await cursor.fetchone()
            await db.execute(MOVE_DEVICE, (room_id, entity_id, int(row["next"] or 0)))
        await db.commit()
    payload = await _devices_payload(db, user, request)
    return {"device": next((d for d in payload["devices"] if d["entity_id"] == entity_id), None), **payload}


@router.get("")
async def list_rooms(
    db=Depends(get_db), caller: dict = Depends(require_member_or_panel)
) -> dict[str, Any]:
    """Every room with its devices resolved. A member or the panel (module docstring)."""
    cursor = await db.execute(
        "SELECT id, name, slug, ha_area_id FROM rooms ORDER BY sort, name"
    )
    rows = await cursor.fetchall()
    entity_index = await _entity_index()
    rooms = []
    for row in rows:
        rooms.append(build_room_payload(row, await _device_ids(db, row["id"]), entity_index))
    return {"rooms": rooms, "ha_available": entity_index is not None}


def is_pickable(entity_id: str) -> bool:
    """Whether the PICKER should suggest this entity (see ``_PICKABLE_DOMAINS``)."""
    return entity_id.partition(".")[0] in _PICKABLE_DOMAINS


@router.get("/unassigned")
async def unassigned_devices(
    db=Depends(get_db), caller: dict = Depends(require_member_or_panel)
) -> dict[str, Any]:
    """Controllable devices not yet in any room — the picker's source.

    Filtered to `_PICKABLE_DOMAINS`: the live house exposes 48 entities, most of
    which are backup/diagnostic sensors nobody would call "a device in this
    room". Storage stays permissive; only the suggestion list is narrowed.

    Returns an empty list (with ``ha_available:false``) when HA is unreachable,
    never an error: a picker that cannot be populated should say so, not 500.
    """
    entity_index = await _entity_index()
    if entity_index is None:
        return {"devices": [], "ha_available": False}
    cursor = await db.execute("SELECT entity_id FROM room_devices")
    taken = {str(r["entity_id"]) for r in await cursor.fetchall()}
    devices = [
        resolve_device(eid, entity_index)
        for eid in entity_index
        if eid not in taken and is_pickable(eid)
    ]
    devices.sort(key=lambda d: (d.get("name") or d["entity_id"]).lower())
    return {"devices": devices, "ha_available": True}


@router.post("")
async def create_room(
    request: Request,
    user: dict = Depends(require_room_editor),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Create a room. Only ``name`` is required — no Home Assistant needed."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    try:
        name = normalize_room_name(body.get("name"))
        ha_area_id = normalize_ha_area_id(body.get("ha_area_id"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    slug = slugify(name)
    cursor = await db.execute("SELECT id FROM rooms WHERE slug = ?", (slug,))
    if await cursor.fetchone():
        raise HTTPException(status_code=409, detail=f"a room called “{name}” already exists")

    room_id = str(uuid.uuid4())
    await db.execute(
        "INSERT INTO rooms (id, name, slug, ha_area_id, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (room_id, name, slug, ha_area_id),
    )
    await db.commit()
    row = await _room_row(db, room_id)
    return build_room_payload(row, [], await _entity_index())


@router.put("/{room_id}")
async def update_room(
    room_id: str,
    request: Request,
    user: dict = Depends(require_room_editor),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Rename a room or (un)link its HA area. Partial — an absent key is untouched.

    The slug is deliberately NOT re-derived on rename: it is the key a panel or
    intent already points at, and silently rotating it would unbind them.
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    if await _room_row(db, room_id) is None:
        raise HTTPException(status_code=404, detail="room not found")

    if "name" in body:
        try:
            name = normalize_room_name(body["name"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await db.execute(
            "UPDATE rooms SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (name, room_id),
        )
    if "ha_area_id" in body:
        try:
            ha_area_id = normalize_ha_area_id(body["ha_area_id"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await db.execute(
            "UPDATE rooms SET ha_area_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (ha_area_id, room_id),
        )
    await db.commit()
    row = await _room_row(db, room_id)
    return build_room_payload(row, await _device_ids(db, room_id), await _entity_index())


@router.delete("/{room_id}")
async def delete_room(
    room_id: str,
    user: dict = Depends(require_room_editor),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Delete a room. Its device links go with it (FK ON DELETE CASCADE) — the
    devices themselves are untouched and simply become unassigned again.
    """
    if await _room_row(db, room_id) is None:
        raise HTTPException(status_code=404, detail="room not found")
    # Explicit: SQLite does not enforce FKs unless PRAGMA foreign_keys is ON,
    # so relying on the CASCADE alone would orphan rows on a test DB.
    await db.execute("DELETE FROM room_devices WHERE room_id = ?", (room_id,))
    await db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    await db.commit()
    return {"deleted": room_id}


@router.put("/{room_id}/devices")
async def set_room_devices(
    room_id: str,
    request: Request,
    user: dict = Depends(require_room_editor),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Replace this room's device list, in order.

    A device already in ANOTHER room is MOVED here, not rejected: "put the lamp
    in the bedroom" is the same gesture whether or not it was somewhere else,
    and a 409 would make the user hunt for its previous room first.
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected JSON object")
    if await _room_row(db, room_id) is None:
        raise HTTPException(status_code=404, detail="room not found")

    raw = body.get("devices")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="devices must be a list")
    entity_ids: list[str] = []
    seen: set[str] = set()
    for item in raw:
        candidate = item.get("entity_id") if isinstance(item, dict) else item
        try:
            entity_id = normalize_entity_id(candidate)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if entity_id in seen:
            raise HTTPException(status_code=400, detail=f"duplicate device {entity_id}")
        seen.add(entity_id)
        entity_ids.append(entity_id)

    await db.execute("DELETE FROM room_devices WHERE room_id = ?", (room_id,))
    for sort, entity_id in enumerate(entity_ids):
        # Steal the row from any other room: UNIQUE(entity_id) means a plain
        # INSERT would 500 on a move.
        await db.execute("DELETE FROM room_devices WHERE entity_id = ?", (entity_id,))
        await db.execute(
            "INSERT INTO room_devices (room_id, entity_id, sort, created_at)"
            " VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (room_id, entity_id, sort),
        )
    await db.commit()
    row = await _room_row(db, room_id)
    return build_room_payload(row, await _device_ids(db, room_id), await _entity_index())


@router.delete("/{room_id}/devices/{entity_id}")
async def unlink_device(
    room_id: str,
    entity_id: str,
    user: dict = Depends(require_room_editor),
    db=Depends(get_db),
) -> dict[str, Any]:
    """Take one device out of a room. It becomes unassigned, not deleted."""
    if await _room_row(db, room_id) is None:
        raise HTTPException(status_code=404, detail="room not found")
    await db.execute(
        "DELETE FROM room_devices WHERE room_id = ? AND entity_id = ?", (room_id, entity_id)
    )
    await db.commit()
    row = await _room_row(db, room_id)
    return build_room_payload(row, await _device_ids(db, room_id), await _entity_index())
