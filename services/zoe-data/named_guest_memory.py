"""A named guest's own memory, and erasing a guest (``named_guests.py`` owns who they are; this module owns what Zoe keeps).

``named_guest_turns`` (migration 0072) holds what Zoe and ONE named guest said to each other at the panel, keyed by the member layer
the guest lives in (user_id, people_id). Read ONLY for a turn the server matched to that guest by VOICE (``named_guests.accept``
-> ``named_guests.current()``); never served to any other speaker, the member who enrolled them included (default: never - no owner
rule says otherwise). A guest cannot reach it by saying a name.

Erasing (fail closed, a failure RAISES): "forget everything about Quinn" (the entity forget -> ``contacts_store.forget_voiceprints``
-> ``omi_voices.purge_people`` -> ``erase_people``), "forget Quinn's voice" / "forget Quinn" said by the member who enrolled them
(``named_guests.tier`` -> ``erase``), and ``DELETE /api/voice/guests/{id}``. The forget-reach inventory row is ``forget_reach.py``;
the forget-completeness probe row is ``tests/test_forget_completeness_probe.py`` (layer ``named_guest_turns``).

Flags: ``ZOE_NAMED_GUEST_MEMORY`` (default off; needs ``ZOE_NAMED_GUESTS=on``), ``ZOE_NAMED_GUEST_RECALL_TURNS`` (default 6).
"""
from __future__ import annotations

import logging
import uuid
from typing import Iterable, Optional

from named_guests import CHANNEL, Guest, _safe, default_expiry, expiry_on, is_expired, mode
from typed_env import flag

logger = logging.getLogger(__name__)

_MAX_STORED_CHARS = 600
_RECALL_CHARS = 1400


def memory_on() -> bool:
    return mode() == "on" and bool(flag("ZOE_NAMED_GUEST_MEMORY"))


async def remember(guest: Optional[Guest], session_id: str, user_text: str, reply: str) -> bool:
    """Keep one exchange in that guest's space. Never raises; False when not kept (flag off, nothing said, a failure)."""
    if guest is None or not memory_on() or not (user_text or "").strip():
        return False
    try:
        import contacts_store as cs
        from db_compat import get_compat_db

        async with get_compat_db() as db:
            await db.execute(
                "INSERT INTO named_guest_turns (id, user_id, people_id, session_id, user_text, reply, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), guest.owner_user_id, guest.person_id, str(session_id or "")[:120],
                 str(user_text).strip()[:_MAX_STORED_CHARS], str(reply or "").strip()[:_MAX_STORED_CHARS], cs.now_iso()))
            await db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("named_guests: turn not kept: %s", type(exc).__name__)
        return False


async def recall_lines(guest: Guest) -> list[str]:
    """That guest's own recent exchanges, oldest first, as prompt lines. Only ever called for a turn matched to THIS guest."""
    if not memory_on():
        return []
    n = max(0, min(int(flag("ZOE_NAMED_GUEST_RECALL_TURNS")), 20))
    if not n:
        return []
    from db_compat import get_compat_db

    async with get_compat_db() as db:
        async with db.execute(
            "SELECT user_text, reply, created_at FROM named_guest_turns WHERE user_id = ? AND people_id = ? "
            "ORDER BY created_at DESC LIMIT ?", (guest.owner_user_id, guest.person_id, n)) as cur:
            rows = await cur.fetchall()
    import memory_forgotten as mf

    # the serve wall: an exchange that names something the member forgot is never recalled (STRICT: an outage raises - no recall)
    rows, _dropped = await mf.keep_unforgotten(guest.owner_user_id, rows, text_of=lambda r: f"{r[0]} {r[1]}", strict=True)
    out, used = [], 0
    for said, reply, at in rows:
        line = f"- {str(at)[:10]}: {guest.name} said \"{_safe(said, 200)}\"; you said \"{_safe(reply, 200)}\""
        if used + len(line) > _RECALL_CHARS:
            break
        out.append(line)
        used += len(line)
    return list(reversed(out))


async def turns_since(owner_user_id: str, person_id: str, since_epoch: float) -> list[tuple]:
    """``(id, epoch, user_text, reply)`` of one guest's kept exchanges since ``since_epoch``, oldest first. The night pass that makes
    ``conversation_notes`` reads this; it is the guest's own layer, read for that guest's notes only."""
    from db_compat import get_compat_db
    from memory_episodes import _epoch

    async with get_compat_db() as db:
        async with db.execute("SELECT id, created_at, user_text, reply FROM named_guest_turns WHERE user_id = ? AND people_id = ? "
                              "ORDER BY created_at ASC", (owner_user_id, person_id)) as cur:
            rows = await cur.fetchall()
    out = []
    for r in rows:
        at = _epoch(r[1])
        if at is not None and at >= since_epoch:
            out.append((str(r[0]), at, str(r[2] or ""), str(r[3] or "")))
    return out


async def erase_people(db, owner_user_id: str, person_ids: Iterable[str]) -> int:
    """Every remembered turn of these guests in this member's layer (the forget path). RAISES on a failure, except a missing
    table (before 0072 there is nothing to erase)."""
    ids = sorted(set(person_ids))
    if not ids:
        return 0
    try:      # their saved corpus clips go with them (voice_clips; counts only, never raises, nothing when none were labelled)
        import voice_clips

        voice_clips.erase_guests(ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning("named_guests: saved clips of a forgotten guest not removed (%s)", type(exc).__name__)
    try:
        cur = await db.execute(f"DELETE FROM named_guest_turns WHERE user_id = ? AND people_id IN ({', '.join('?' * len(ids))})",
                               (owner_user_id, *ids))
    except Exception as exc:  # noqa: BLE001
        if "named_guest_turns" in str(exc) and ("no such table" in str(exc) or "does not exist" in str(exc)):
            return 0
        raise
    notes = 0
    try:      # the notes made from those turns are theirs too (conversation_notes; raises, except a missing table)
        import conversation_notes

        notes = await conversation_notes.erase_people(db, owner_user_id, ids)
    except ImportError:
        pass
    return int(getattr(cur, "rowcount", 0) or 0) + notes


async def list_for(owner_user_id: str, *, admin: bool = False) -> list[dict]:
    """The named guests an owner can see (their own; an admin sees the household's). Never an embedding."""
    from db_compat import get_compat_db

    dated = expiry_on()
    sql = ("SELECT v.people_id, p.name, v.owner_user_id, v.created_at" + (", v.guest_expires_at" if dated else "")
           + " FROM learned_voiceprints v JOIN people p ON p.id = v.people_id WHERE v.channel = ? AND (p.deleted = 0 OR p.deleted IS NULL)")
    params: tuple = (CHANNEL,)
    if not admin:
        sql += " AND v.owner_user_id = ?"
        params = (CHANNEL, owner_user_id)
    async with get_compat_db() as db:
        async with db.execute(sql + " ORDER BY p.name", params) as cur:
            rows = await cur.fetchall()
    if not dated:
        return [dict(guest_id=r[0], name=r[1], owner_user_id=r[2], enrolled_at=r[3]) for r in rows]
    return [dict(guest_id=r[0], name=r[1], owner_user_id=r[2], enrolled_at=r[3], **expiry_view(r[1], r[4])) for r in rows]


def expiry_view(name: str, expires_at) -> dict:
    """``expires_at`` (None = forever), ``expired`` and, once expired, the ONE line an adult is shown where guests are listed."""
    out = dict(expires_at=expires_at, expired=is_expired(expires_at))
    if out["expired"]:
        out["prompt"] = (f"Zoe stopped recognising {_safe(name, 40)}'s voice on {str(expires_at)[:10]}: renew it, keep it forever, "
                         f"or remove it.")
    return out


class ExpiryError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


async def set_expiry(owner_user_id: str, person_id: str, keep: str) -> dict:
    """An ADULT's answer to the prompt (the caller has checked that): ``renew`` = ``EXPIRY_DAYS`` from now, ``forever`` = NULL (the
    only way a new guest becomes forever). Every panel print of that guest in this member's layer. Raises ``ExpiryError``."""
    if not expiry_on() or mode() == "off":
        raise ExpiryError("guest expiry is off", 404)
    if keep not in ("renew", "forever"):
        raise ExpiryError("keep is renew or forever")
    until = None if keep == "forever" else default_expiry()
    from db_compat import get_compat_db

    async with get_compat_db() as db:
        cur = await db.execute("UPDATE learned_voiceprints SET guest_expires_at = ? WHERE owner_user_id = ? AND people_id = ? "
                               "AND channel = ?", (until, owner_user_id, person_id, CHANNEL))
        await db.commit()
    if not int(getattr(cur, "rowcount", 0) or 0):
        raise ExpiryError("no such guest", 404)
    logger.info("NAMED_GUEST expiry_set keep=%s", keep)
    return dict(ok=True, guest_id=person_id, expires_at=until)


async def erase(owner_user_id: str, person_id: str) -> bool:
    """"Forget <name>'s voice" / the owner's erase: the panel voiceprint AND every remembered turn of that guest in this member's
    layer. The person row (the member's contact) stays. RAISES on a failure (the caller says it could not)."""
    from db_compat import get_compat_db

    async with get_compat_db() as db:
        cur = await db.execute("DELETE FROM learned_voiceprints WHERE owner_user_id = ? AND people_id = ? AND channel = ?",
                               (owner_user_id, person_id, CHANNEL))
        gone = int(getattr(cur, "rowcount", 0) or 0)
        turns = await erase_people(db, owner_user_id, [person_id])
        await db.commit()
    return bool(gone or turns)
