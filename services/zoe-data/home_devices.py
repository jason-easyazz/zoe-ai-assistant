"""What each device in the house IS and WHO may use it: the two facts an admin sets (table ``home_devices``, alembic 0085).

    kind   light | fan | plug | heating | media | cover | lock | other
    who    everyone | household | adults      a SETTING per device (owner's standing rule 2026-12-01: "permissions for
                                              individual items will be determined by settings")
           everyone   every member, children included, a guest and the bare shared panel too
           household  the household's members, adults and children (not a guest, not the bare panel)
           adults     a full adult only (signed in, or verified by voice at the panel)

A device with nothing set has the kind of its entity's own Home Assistant domain (``default_kind``): a ``switch.*`` or an
``input_boolean.*`` is ``other``, NEVER guessed from its name (a switch can be a wall light, a heater or a pump: the household
says which). ``who`` defaults from the kind (``default_who``): a light (a wall switch the household calls a light included) is
for ``everyone``; everything else, the heating included, for ``adults``. A speaker's quiet stops (pause, stop, turn down) are
open to everyone whatever is set (``action_doors.QUIET_FREE``).

TWO RULES NO SETTING GETS ROUND (``settle``; applied on every read AND every write, so a row edited by hand cannot get round
them; the integrity rule that what opens the house needs a verified adult):
  * an entity whose own domain is a lock, an alarm panel, a cover or a valve IS that (``lock`` / ``cover``), whatever is stored;
  * a ``lock`` or a ``cover`` (by domain, or because the household marked a switch as one: a relay on a garage door) is ALWAYS
    ``adults``.

WHO READS THIS. With ``ZOE_OS_HOME=kernel`` the home door does (``action_doors.home_command``): the kind and who of each device
a command names cross to the kernel as closed codes inside the verb (``heating.set.household``), and the kernel decides by the
asker's level. Flag off, nothing about who may switch what reads this table (main's behaviour: only opening the house is
adults-only, ``home_opening``).

SETTING a device's kind or who is ADULT-ONLY (``routers/rooms.require_adult``: signed in, or at the panel inside their
verified voice session; the kernel is asked AS THAT ADULT) and goes through the kernel's door when it is on (``device.set.<kind>.<who>``;
never changed while the kernel cannot be asked). No member id is stored here: who changed a row is the kernel's record.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

KINDS = ("light", "fan", "plug", "heating", "media", "cover", "lock", "other")
EVERYONE, HOUSEHOLD, ADULTS = "everyone", "household", "adults"
WHOS = (EVERYONE, HOUSEHOLD, ADULTS)            # widest first: the same order as ``action_doors.WHOS``
#: kinds that are ALWAYS adults-only, whatever anyone sets
SECURE_KINDS = ("cover", "lock")
#: the default ``who`` of a kind nobody has set anything for (anything not here: ``adults``)
DEFAULT_WHO = {"light": EVERYONE}
#: an entity's own domain -> its kind. Anything not here (and ``switch`` / ``input_boolean`` on purpose) is ``other``.
_KIND_OF_DOMAIN = {"light": "light", "fan": "fan", "climate": "heating", "water_heater": "heating", "humidifier": "heating",
                   "media_player": "media", "cover": "cover", "valve": "cover", "lock": "lock", "alarm_control_panel": "lock"}


class DeviceError(ValueError):
    """What was asked cannot be set. ``code`` is closed: bad_entity | bad_kind | bad_who | fixed_kind | always_adults."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _domain(entity_id: Any) -> str:
    return str(entity_id or "").partition(".")[0].strip().lower()


def default_kind(entity_id: Any) -> str:
    """The kind of an entity nobody has said anything about: by its own domain, ``other`` when the domain does not say."""
    return _KIND_OF_DOMAIN.get(_domain(entity_id), "other")


def fixed_kind(entity_id: Any) -> Optional[str]:
    """``lock`` / ``cover`` for an entity whose own domain is one (it cannot be called anything else), else None."""
    kind = _KIND_OF_DOMAIN.get(_domain(entity_id))
    return kind if kind in SECURE_KINDS else None


def default_who(kind: str) -> str:
    return ADULTS if kind in SECURE_KINDS else DEFAULT_WHO.get(kind, ADULTS)


def settle(entity_id: Any, kind: Any = None, who: Any = None) -> tuple:
    """``(kind, who)`` for this entity given what is stored (or nothing), with the two rules applied (module docstring).
    Anything stored that is not a known code counts as nothing stored."""
    kind = fixed_kind(entity_id) or (kind if kind in KINDS else default_kind(entity_id))
    if kind in SECURE_KINDS:
        return kind, ADULTS
    return kind, who if who in WHOS else default_who(kind)


def who_choices(kind: str) -> tuple:
    """What ``who`` may be set to for a device of this kind."""
    return (ADULTS,) if kind in SECURE_KINDS else WHOS


async def stored(db: Any, entity_ids: Optional[Iterable[str]] = None) -> dict:
    """``{entity id: (kind, who)}`` exactly as stored (all rows, or those of ``entity_ids``)."""
    if entity_ids is None:
        cursor = await db.execute("SELECT entity_id, kind, who FROM home_devices")
        return {str(r["entity_id"]): (r["kind"], r["who"]) for r in await cursor.fetchall()}
    out = {}
    for entity_id in entity_ids:
        cursor = await db.execute("SELECT kind, who FROM home_devices WHERE entity_id = ?", (str(entity_id),))
        row = await cursor.fetchone()
        if row is not None:
            out[str(entity_id)] = (row["kind"], row["who"])
    return out


async def _read(ids: list, db: Any = None) -> dict:
    """The stored rows of these ids, on the caller's connection or one of our own (a sender has none)."""
    if db is not None:
        return await stored(db, ids)
    from database import get_db_ctx

    async with get_db_ctx() as conn:
        return await stored(conn, ids)


async def facts(entity_ids: Iterable[str], db: Any = None) -> dict:
    """``{entity id: (kind, who)}`` for each id, settled. Never raises: when the table cannot be read every device is
    ``adults`` (its kind by its domain), so a broken read opens nothing."""
    ids = [str(i).strip().lower() for i in entity_ids if i]
    try:
        rows = await _read(ids, db)
    except Exception as exc:  # noqa: BLE001 - not knowing who a device is for means adults
        logger.warning("home_devices: read failed (%s): every device treated as adults-only", type(exc).__name__)
        return {i: (settle(i)[0], ADULTS) for i in ids}
    return {i: settle(i, *rows.get(i, (None, None))) for i in ids}


def wanted(entity_id: str, now: tuple, kind: Any = None, who: Any = None) -> tuple:
    """``(kind, who)`` to store for a requested change (``None`` = leave as it is), or ``DeviceError``. A change of kind alone
    takes the new kind's default who."""
    if kind is not None and kind not in KINDS:
        raise DeviceError("bad_kind")
    if who is not None and who not in WHOS:
        raise DeviceError("bad_who")
    fixed = fixed_kind(entity_id)
    if kind is not None and fixed and kind != fixed:
        raise DeviceError("fixed_kind")
    new_kind = kind if kind is not None else now[0]
    if who is not None and who != ADULTS and new_kind in SECURE_KINDS:
        raise DeviceError("always_adults")
    if who is None:
        who = default_who(new_kind) if (kind is not None and kind != now[0]) else now[1]
    return settle(entity_id, new_kind, who)


async def set_facts(db: Any, entity_id: str, *, actor: str, kind: Any = None, who: Any = None) -> tuple:
    """Set a device's kind and / or who, as ``actor`` (the caller has already established that ``actor`` is an adult).
    Asked first when the home door is on: a refusal raises ``action_doors.HomeRefused``, and so does a kernel that could not be
    asked (``unavailable``): who may use a device is never changed unchecked. Returns ``(kind, who)`` as stored."""
    import action_doors
    import kernel_door
    import os_shadow

    stamps_at = kernel_door.stamps_now("home")
    entity_id = str(entity_id or "").strip().lower()
    if not action_doors._ID.match(entity_id) or "." not in entity_id:
        raise DeviceError("bad_entity")
    now = (await facts([entity_id], db))[entity_id]
    new = wanted(entity_id, now, kind, who)
    asked = None
    if stamps_at is not None:
        verb = f"device.set.{new[0]}.{new[1]}"
        decision, reason, ask, stamps = await os_shadow.ask_door("home", verb, str(actor), target=entity_id, owner=None,
                                                                 household=True, stamps_at=stamps_at)
        if decision != "allow":
            raise action_doors.HomeRefused(reason if decision == "refuse" else "unavailable")
        asked = kernel_door.Decision(decision, reason, ask, stamps=stamps, area="home")
    try:
        await db.execute("DELETE FROM home_devices WHERE entity_id = ?", (entity_id,))
        await db.execute("INSERT INTO home_devices (entity_id, kind, who, updated_at) VALUES (?, ?, ?, ?)",
                         (entity_id, new[0], new[1], datetime.now(timezone.utc).isoformat()))
        await db.commit()
    except BaseException:
        kernel_door.wrote(asked, "failed")
        raise
    kernel_door.wrote(asked)
    return new


def describe(entity_id: str, fact: tuple) -> Mapping[str, Any]:
    """The render-ready facts of one device for the API."""
    kind, who = fact
    return {"kind": kind, "who": who, "kind_fixed": fixed_kind(entity_id) is not None, "who_choices": list(who_choices(kind)),
            "who_default": settle(entity_id, kind, None)[1]}


RETIRED_LEVELS_FILE = "home-levels.json"      # the per-child levels of #2703, read by nothing since the per-device setting
#: the prefix of the retired writer's temp file (``tempfile.mkstemp(dir=<the levels file's directory>, prefix=...)`` in the
#: removed ``home_level._write``): a writer that died between writing and renaming left a full copy of the levels behind
RETIRED_LEVELS_TMP = ".home-levels-"


async def forget_retired_levels(member: str) -> int:
    """A member is forgotten: the retired per-child levels file (``home-levels.json`` beside the roster; member ids and a level
    name, read and written by nothing any more) and every orphaned temp copy of it (``.home-levels-*`` in the same directory)
    are removed WHOLE, so no member id can outlive a forget in them. Returns how many files were removed. Raises on one it
    cannot remove (``delete_user`` fails closed). Off the event loop."""
    import asyncio
    import os

    import os_shadow

    if not (isinstance(member, str) and member):
        return 0

    def drop() -> int:
        where = os_shadow.state_dir()
        try:
            names = [e.name for e in os.scandir(where)
                     if e.name == RETIRED_LEVELS_FILE or e.name.startswith(RETIRED_LEVELS_TMP)]
        except FileNotFoundError:
            return 0
        gone = 0
        for name in names:
            try:
                (where / name).unlink()
                gone += 1
            except FileNotFoundError:
                continue
        return gone

    return await asyncio.to_thread(drop)
