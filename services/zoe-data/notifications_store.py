"""Household notifications on the wall panel: the store, the orb count, the panel card, and the first creator.

Flag ``ZOE_NOTIFICATIONS`` = off | on (default ON, read per call). Off = every hook here returns before any I/O: the orb inbox has no
``notify`` key, no card is pushed, the card routes are absent and nothing is created. Spec + owner acceptance:
``docs/knowledge/notifications.md``. The spoken side (the end-of-turn tail, "read them") is ``notification_tail.py``.

The table is the existing ``notifications`` (migration 0001): ``delivered`` 0/1 is unread/read; sensitivity rides in ``data``
(``{"sensitive": true}``), so no migration. A creator calls ``create`` (deterministic id, ON CONFLICT DO NOTHING) and nothing else.

PRIVACY. Every read is the member's OWN rows. The orb count is for the request's own member session (a guest, a device token or a
degraded session reads 0). The card goes only to THAT panel's own push channel (``voice_session.send_to_panel``) with a card token
(``panel_review_cards.mint``); a tap is honoured only while that member's voice session is open there, or with their own session.
A wearer proposal's lines (what the pendant heard) are read only to build that card and are never stored in a row, never logged.
Logs carry counts and types, never a title or message.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import time
import uuid
from typing import Any, Optional

import user_erase_gate as erase_gate
from typed_env import env_str

logger = logging.getLogger(__name__)

ENV = "ZOE_NOTIFICATIONS"
ENDPOINT = "/api/panel/notifications"
CARD_KIND = "notifications"
MAX_CARD = 8                       # rows on the card; the rest wait (do not overwhelm)
MAX_PROPOSALS = 3                  # wearer proposals shown at once
LINES_PER_PROPOSAL = 3
LINE_CHARS = 60
REFRESH_EVERY_S = 600.0            # creators that look at other stores run at most this often per member
WEARER_TYPE = "wearer_confirm"
WEARER_TITLE = "Please confirm this voice"
WEARER_MESSAGE = "I keep hearing the same voice on your pendant. Is it you?"
# RECEIPTS are not notifications: ``reminder_service`` writes one row for every reminder made, snoozed or ticked off (an echo of what
# the member just did, a fresh id each time, nothing to act on). They never light the dot, never ride the card and are never counted
# aloud - before this they piled up unread without end, so a cleared card filled again and the dot never went out.
RECEIPT_TYPES = ("reminder_created", "reminder_snoozed", "reminder_acknowledged")
_NO_RECEIPTS = "type NOT IN ('reminder_created', 'reminder_snoozed', 'reminder_acknowledged')"
COLLAPSE_TYPES = frozenset({"omi_sync"})   # many rows that say one thing: ONE row on the card, and its Done clears them all
# The panel's own card (an orb press with no voice): who is standing there is unknown, so it shows in words ONLY the notices about
# the household's kit - PANEL_DEVICE_TYPES (the pendant's battery / storage, a finished pendant sync, the panel's speaker ID):
# fixed text, nothing of a member's in it, and anyone at the panel may Clear it. EVERY other kind - a member's ask (confirm this
# voice, the transcript check), the owner alert, a reminder's words, a note, anything new - is inside ONE "Some are private" row:
# no title, no words, no count, so the panel never says which private thing is waiting or how many. A tap on it opens the mic.
PANEL_MEMBER = "__panel__"         # the ``member_id`` of a card minted for the panel itself; never an account id
PANEL_DEVICE_TYPES = ("omi_health", "omi_sync", "panel_speaker")
# What the panel's card SAYS for a device notice: fixed words per kind, written here. The row's stored title and message are never
# read for the panel - a member can create a row of any type with any words (``POST /api/notifications``), so the type alone proves
# nothing about the text. A member's own (verified) card still shows the stored words.
PANEL_DEVICE_TEXT = {
    "omi_health": ("Pendant", "A pendant needs a look: its battery or its storage."),
    "omi_sync": ("Pendant synced", "New recordings came in from a pendant."),
    "panel_speaker": ("Speaker ID", "Speaker ID on the panel is not working: everyone here is treated as a guest."),
}
# PLAIN = the panel itself may show and clear the row. Text SQL that reads the same on Postgres and SQLite (``data`` is TEXT), and it
# FAILS CLOSED: no payload, or a JSON object that does not mention "sensitive" anywhere. So every truthy form (true, 1, "true",
# ``"sensitive":true``) is private, and so is a payload that is not an object (malformed, cut short) - stricter than
# ``is_sensitive``, never looser (a ``"sensitive": false`` row is private too; no creator writes one). ``_sealed`` re-reads every
# row the panel would SHOW with ``is_sensitive``'s own truthiness, so an escaped key or broken JSON inside braces is not shown.
_PLAIN = "(data IS NULL OR data = '' OR (data LIKE '{%}' AND LOWER(data) NOT LIKE '%sensitive%'))"
_OF_A_MEMBER = "user_id IN (SELECT id FROM users WHERE COALESCE(role, '') <> 'guest')"
# what a tap on a row opens: an estate screen of ``dist/touch/home.html``, or "voice" (the mic, so a voice can prove who it is)
OPEN_BY_TYPE = {"reminder": "reminder", "transcript_check": "checks", "omi_health": "settings", "omi_sync": "settings",
                "panel_speaker": "settings"}
SCREENS = frozenset({"day", "calendar", "list", "reminder", "timer", "person", "settings", "memories", "checks", "music", "rooms",
                     "weather"})
LOCKED_TEXT = "Some are private"
LOCKED_META = "Tap, then say \"what's up?\" so I know it's you."
DETAIL_CHARS = 400                 # a wearer proposal's opened-out words
NOTE_DETAIL_MAX = 4000             # a note row's opened-out words: whole up to here, cut at this bound


def enabled() -> bool:
    return env_str("ZOE_NOTIFICATIONS", "on").strip().lower() != "off"


def touch_enabled() -> bool:
    """``ZOE_NOTIFICATIONS_PANEL_TOUCH`` = on | off (default ON, read per call): may the PANEL ITSELF (the kiosk, nobody identified)
    list and clear the household's touch-safe notifications on an orb press? Off = that press asks for a voice, as before."""
    # the touch flag FIRST: with it off this is exactly one flag read; the master is read only when touch is on
    return env_str("ZOE_NOTIFICATIONS_PANEL_TOUCH", "on").strip().lower() != "off" and enabled()


def _touch(touch_on: Optional[bool]) -> bool:
    """ONE read per request: every entry point below takes ``touch_on`` - the flag as its caller already read it - and hands it on.
    None = nobody read it yet, so read it here (once) and pass THAT down."""
    return touch_enabled() if touch_on is None else bool(touch_on)


def orb_touch(touch_on: Optional[bool] = None) -> Optional[bool]:
    """The inbox's ``notify_touch``: True when a press may open the list with no voice. None = the key is left out (the flag off),
    and the page's press is then exactly the old one - it never asks ``/open``."""
    return True if _touch(touch_on) else None


def _db():
    from db_compat import get_compat_db
    return get_compat_db()


def _account(user_id: str) -> Optional[str]:
    """A real member account id, else None (guest sentinels, ``guest-<id>``, a panel id, empty)."""
    m = str(user_id or "").strip()
    if not m or m.startswith("panel"):
        return None
    try:
        import identity_facts
        from user_filters import is_unidentified

        if is_unidentified(m) or not identity_facts._is_account_id(m):
            return None
    except Exception:  # noqa: BLE001
        return None
    return m


async def _names_forgotten(user_id: str, text: str, conn: Any = None) -> bool:
    """Does the text name an entity the member has forgotten (the in-flight tombstone, then the durable ledger)? Fail closed.
    ``conn``: the caller's held connection: the ledger is read on it, and a failure RAISES (the caller's savepoint rolls back and the
    create reports ``failed``, to be retried) rather than reading as a deliberate decline."""
    if not (text or "").strip():
        return False
    if conn is not None:
        import memory_forgotten
        import memory_tombstones

        return bool(memory_tombstones.matching_tombstone(user_id, text) or await memory_forgotten.matches(user_id, text, conn=conn))
    try:
        import memory_forgotten
        import memory_tombstones

        return bool(memory_tombstones.matching_tombstone(user_id, text) or await memory_forgotten.matches(user_id, text))
    except Exception:  # noqa: BLE001 - cannot tell = not created
        return True


class _Unreadable(Exception):
    """The forgotten-name lookup itself failed (not "the name is forgotten")."""


async def _forgotten_or_raise(user_id: str, text: str) -> bool:
    """``_names_forgotten`` without the fail-closed collapse: True / False when the lookup answered, ``_Unreadable`` when it failed."""
    if not (text or "").strip():
        return False
    try:
        import memory_forgotten
        import memory_tombstones

        return bool(memory_tombstones.matching_tombstone(user_id, text) or await memory_forgotten.matches(user_id, text))
    except Exception as exc:  # noqa: BLE001
        raise _Unreadable from exc


def _parse(raw: Any) -> dict:
    try:
        d = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def is_sensitive(n: dict) -> bool:
    return bool((n.get("data") or {}).get("sensitive"))


@contextlib.asynccontextmanager
async def _held(conn):
    """The caller's own connection when it passed one, else a borrowed one."""
    if conn is not None:
        yield conn
    else:
        async with _db() as db:
            yield db


def _sealed(raw: Any) -> bool:
    """The panel's own reading of a stored payload: ``is_sensitive``'s truthiness, and a payload that cannot be read as a JSON
    object counts as sensitive (fail closed)."""
    if raw is None or raw == "":
        return False
    try:
        d = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return True
    return not isinstance(d, dict) or bool(d.get("sensitive"))


def _receipts_out(touch_on: Optional[bool] = None) -> str:
    """The SQL that leaves the reminder receipts out of a member's unread rows. ``ZOE_NOTIFICATIONS_PANEL_TOUCH`` off = "" (every
    unread row counts and is listed, as before the flag existed - the spoken tail's count included)."""
    return f" AND {_NO_RECEIPTS}" if _touch(touch_on) else ""


# -- the store ---------------------------------------------------------------------------------------------------------------------
async def create_with_reason(user_id: str, type: str, title: str, message: str, data: Optional[dict] = None, *, dedupe_id: Optional[str] = None,
                 sensitive: bool = False, scheduled_at: Optional[int] = None, conn: Any = None) -> tuple[Optional[str], str]:
    """Same as ``create`` but returns ``(id, reason)``: reason is ``created``, ``duplicate``, ``failed`` (a DB error: worth retrying) or a
    deliberate decline (``off``, ``not_member``, ``erased``, ``forgotten``, ``no_member``), or ``lookup_failed`` (the forgotten-name lookup itself failed: nothing created, retry). One notification for ``user_id``; the id when a row was inserted, else None (off, not a member, a member being erased or erased
    since scheduled, a member with no household account, a forgotten name in the words, a duplicate ``dedupe_id``, a DB error).
    ``scheduled_at`` = the erase generation when the creator was scheduled (default now). The member rule is ``omi_devices.assign``'s:
    the erase gate first (an erase in progress or since scheduled refuses), then the account must still exist and not be a guest,
    read under that gate. ``conn``: a connection the caller already holds (inside its own transaction): everything runs on it and it is
    NOT committed here (the caller's commit carries it), so no second connection is borrowed. Never raises."""
    if not enabled():
        return None, "off"
    uid = _account(user_id)
    if uid is None:
        return None, "not_member"
    gen = erase_gate.generation(uid) if scheduled_at is None else scheduled_at
    nid = f"{type}:{uid}:{dedupe_id}" if dedupe_id else f"{type}:{uuid.uuid4().hex}"
    payload = {**(data or {}), **({"sensitive": True} if sensitive else {})}
    try:
        # On the caller's HELD connection the erase lock is NOT taken (a member erase holds it while it waits for a connection; waiting
        # for it here, with a connection and the reminder's lock already held, could deadlock). The generation is checked instead, here
        # and again right before the insert, in the same transaction: an erase that started or finished since ``scheduled_at`` drops it.
        def _erased() -> bool:
            return erase_gate.generation(uid) != gen or erase_gate.in_progress(uid)
        gate = contextlib.nullcontext(not _erased()) if conn is not None else erase_gate.writing(uid, gen)
        async with gate as live:
            if not live:
                logger.info("NOTIFY event=dropped reason=erased_since_scheduled type=%s", type)
                return None, "erased"
            if conn is None:
                try:
                    named = await _forgotten_or_raise(uid, f"{title} {message}")
                except _Unreadable:
                    logger.info("NOTIFY event=dropped reason=lookup_failed type=%s", type)
                    return None, "lookup_failed"      # still not created (fail closed), but NOT a definite "forgotten": a caller may retry
                if named:
                    logger.info("NOTIFY event=dropped reason=forgotten type=%s", type)
                    return None, "forgotten"

            async def _work(db):
                if conn is not None and _erased():
                    logger.info("NOTIFY event=dropped reason=erased_since_scheduled type=%s", type)
                    return None, "erased"
                if conn is not None and await _names_forgotten(uid, f"{title} {message}", conn):
                    logger.info("NOTIFY event=dropped reason=forgotten type=%s", type)
                    return None, "forgotten"
                ucur = await db.execute("SELECT role FROM users WHERE id = ?", (uid,))
                urow = await ucur.fetchone()
                if urow is None or str(urow[0] or "") in ("guest",):
                    logger.info("NOTIFY event=dropped reason=no_member type=%s", type)
                    return None, "no_member"
                cur = await db.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) "
                                       "VALUES (?,?,?,?,?,?,0,NOW()) ON CONFLICT (id) DO NOTHING",
                                       (nid, uid, type, title, message, json.dumps(payload)))
                return ((nid, "created") if (getattr(cur, "rowcount", 1) or 0) > 0 else (None, "duplicate"))

            if conn is None:
                async with _db() as db:
                    outcome = await _work(db)
                    await db.commit()
            else:
                # On the caller's connection, inside ITS transaction: a SAVEPOINT, so one failed statement (which on PostgreSQL aborts
                # the whole transaction) is undone alone and the caller's work, and its retry, survive. The caller commits.
                await conn.execute("SAVEPOINT notice_create")
                try:
                    outcome = await _work(conn)
                except BaseException:
                    await conn.execute("ROLLBACK TO SAVEPOINT notice_create")
                    await conn.execute("RELEASE SAVEPOINT notice_create")
                    raise
                await conn.execute("RELEASE SAVEPOINT notice_create")
    except Exception as exc:  # noqa: BLE001
        logger.warning("NOTIFY event=failed type=%s (%s)", type, exc.__class__.__name__)
        return None, "failed"
    logger.info("NOTIFY event=%s type=%s sensitive=%d", outcome[1], type, int(sensitive))
    return outcome


async def create(user_id: str, type: str, title: str, message: str, data: Optional[dict] = None, *, dedupe_id: Optional[str] = None,
                 sensitive: bool = False, scheduled_at: Optional[int] = None) -> Optional[str]:
    """One notification for ``user_id``; the id when a row was inserted, else None (off, not a member, a member being erased or erased
    since scheduled, a member with no household account, a forgotten name in the words, a duplicate ``dedupe_id``, a DB error).
    ``scheduled_at`` = the erase generation when the creator was scheduled (default now). The member rule is ``omi_devices.assign``'s:
    the erase gate first (an erase in progress or since scheduled refuses), then the account must still exist and not be a guest,
    read under that gate. Never raises."""
    return (await create_with_reason(user_id, type, title, message, data, dedupe_id=dedupe_id, sensitive=sensitive, scheduled_at=scheduled_at))[0]


async def unread(user_id: str, limit: int = MAX_CARD, *, touch_on: Optional[bool] = None) -> list[dict]:
    """The member's unread notifications, newest first; [] off, not a member, or unreadable."""
    uid = _account(user_id)
    if not enabled() or uid is None:
        return []
    try:
        async with _db() as db:
            cur = await db.execute("SELECT id, type, title, message, data, created_at FROM notifications WHERE user_id = ? AND delivered = 0"
                                   f"{_receipts_out(touch_on)} ORDER BY created_at DESC LIMIT ?", (uid, int(limit)))
            rows = await cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: unread failed (%s)", exc.__class__.__name__)
        return []
    return [{"id": r[0], "type": r[1], "title": r[2] or "", "message": r[3] or "", "data": _parse(r[4]), "created_at": r[5]} for r in rows]


async def unread_count(user_id: str, *, touch_on: Optional[bool] = None) -> int:
    uid = _account(user_id)
    if not enabled() or uid is None:
        return 0
    try:
        async with _db() as db:
            cur = await db.execute(f"SELECT COUNT(*) FROM notifications WHERE user_id = ? AND delivered = 0{_receipts_out(touch_on)}", (uid,))
            row = await cur.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:  # noqa: BLE001
        return 0


async def mark_read(user_id: str, nid: str, action: str = "done") -> bool:
    try:
        async with _db() as db:
            cur = await db.execute("UPDATE notifications SET delivered = 1, action_taken = ? WHERE id = ? AND user_id = ? AND delivered = 0",
                                   (action, nid, user_id))
            await db.commit()
        return (getattr(cur, "rowcount", 0) or 0) > 0
    except Exception:  # noqa: BLE001
        return False


# -- creators ----------------------------------------------------------------------------------------------------------------------
_REFRESHED: dict[str, float] = {}


async def refresh(user_id: str, *, touch_on: Optional[bool] = None) -> None:
    """Run the creators that read other stores, at most once per ``REFRESH_EVERY_S`` per member. Never raises."""
    uid = _account(user_id)
    if not enabled() or uid is None:
        return
    now = time.monotonic()
    if now - _REFRESHED.get(uid, -REFRESH_EVERY_S) < REFRESH_EVERY_S:
        return
    _REFRESHED[uid] = now
    await notify_wearer_proposals(uid, touch_on=touch_on)


ALERTING_TYPE = "ops_alerting_broken"
ALERTING_TITLE = "Phone alerts are not getting through"
ALERTING_HEALED_TITLE = "Phone alerts are working again"
ALERTING_HEALED_MESSAGE = "Zoe can reach your phone again. Any alerts that were held have been sent."
ALERTING_MESSAGE = {
    "auth": "Telegram is refusing the sign-in of Zoe's alert bot, so Zoe cannot warn your phone about problems. "
            "The alerts are being kept and will be sent once the bot's token is fixed.",
    "config": "Zoe's alert bot has no token or no recipient set, so Zoe cannot warn your phone about problems. "
              "The alerts are being kept and will be sent once it is set up.",
}


def _alerting_spells() -> list:
    import kv_miss_alert

    return kv_miss_alert.alerting_spells()


async def sync_alerting_broken(spells: Optional[list] = None) -> int:
    """The SECOND channel for "owner alerting is broken": an alert about the Telegram credential failing cannot travel
    over Telegram. The shared owner-alert helper (``scripts/maintenance/zoe_crash_loop_watch.deliver``, which may run in a
    systemd timer with no database) records each broken spell durably in its outbox; this turns every recorded spell
    into ONE fixed-text notification per owner (admin role), dedupe = the spell's start, and marks it resolved (never
    deletes it) once the spell healed. Idempotent. Runs WITHOUT anyone's request: zoe-data's 5-minute runtime-health
    tick (``main._runtime_health_refresh_loop``) and, when zoe-data itself was the sender, right away
    (``kv_miss_alert``). Returns the rows created. Never raises."""
    if not enabled():
        return 0
    made = 0
    try:
        spells = _alerting_spells() if spells is None else spells
        if not spells:
            return 0
        async with _db() as db:
            cur = await db.execute("SELECT id FROM users WHERE role IN ('admin', 'family-admin') ORDER BY id")
            owners = [str(r[0]) for r in await cur.fetchall()]
        for sp in spells:
            since = int(float(sp.get("since") or 0))
            reason = "auth" if sp.get("reason") == "auth" else "config"
            healed = sp.get("healed")
            for owner in owners:
                uid = _account(owner)
                if uid is None:
                    continue
                if await create(uid, ALERTING_TYPE, ALERTING_TITLE, ALERTING_MESSAGE[reason],
                                {"reason": reason, "since": since}, dedupe_id=str(since)):
                    made += 1
                if healed:
                    await _resolve_alerting(uid, since, reason, int(float(healed)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("NOTIFY event=failed type=%s (%s)", ALERTING_TYPE, exc.__class__.__name__)
    return made


async def _resolve_alerting(uid: str, since: int, reason: str, healed: int) -> None:
    """Mark the spell's row resolved (kept, never deleted); a no-op when already marked or absent."""
    nid = f"{ALERTING_TYPE}:{uid}:{since}"
    gen = erase_gate.generation(uid)
    async with erase_gate.writing(uid, gen) as live:
        if not live:
            return
        async with _db() as db:
            cur = await db.execute("SELECT data FROM notifications WHERE id = ? AND user_id = ?", (nid, uid))
            row = await cur.fetchone()
            if row is None or _parse(row[0]).get("resolved"):
                return
            # the row stays (it is the record of the spell) but must stop READING as broken once it healed
            await db.execute("UPDATE notifications SET title = ?, message = ?, data = ? WHERE id = ? AND user_id = ?",
                             (ALERTING_HEALED_TITLE, ALERTING_HEALED_MESSAGE,
                              json.dumps({"reason": reason, "since": since, "resolved": True, "healed_at": healed}), nid, uid))
            await db.commit()


async def _wearer_status(uid: str) -> Optional[dict]:
    from typed_env import env_bool

    if not env_bool("ZOE_OMI_SYNC_ENABLED", False):
        return None
    try:
        import omi_repass

        async with _db() as db:
            return await omi_repass.wearer_status(db, uid)
    except Exception as exc:  # noqa: BLE001 - no pendant tables on this box: nothing to ask
        logger.debug("notifications: wearer status unavailable (%s)", exc.__class__.__name__)
        return None


async def _unread_of_type(uid: str, type_: str) -> list[dict]:
    """The member's unread rows of one type, oldest first (so the original ask is the one kept); [] when unreadable."""
    try:
        async with _db() as db:
            cur = await db.execute("SELECT id, type, data FROM notifications WHERE user_id = ? AND delivered = 0 AND type = ? "
                                   "ORDER BY created_at ASC LIMIT 5", (uid, type_))
            rows = await cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: unread-of-type unavailable (%s)", exc.__class__.__name__)
        return []
    return [{"id": r[0], "type": r[1], "data": _parse(r[2])} for r in rows]


async def _asked_proposals(uid: str, ids) -> set:
    """Which of ``ids`` a READ "confirm this voice" row of the member already named - over ALL their read asks, however many newer
    ones there are. The ids live inside the JSON ``data``, so each is looked up with a ``LIKE`` on its quoted form (a prefilter,
    bounded by member + type + read) and then confirmed by parsing the payload, so a substring of another id never counts.
    Unreadable = none (the ask is made)."""
    found: set = set()
    try:
        async with _db() as db:
            for pid in {str(x) for x in ids}:
                like = '%"' + json.dumps(pid)[1:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + '"%'
                cur = await db.execute("SELECT data FROM notifications WHERE user_id = ? AND delivered = 1 AND type = ? "
                                       "AND data LIKE ? ESCAPE '\\'", (uid, WEARER_TYPE, like))
                if any(pid in {str(x) for x in (_parse(r[0]).get("proposals") or [])} for r in await cur.fetchall()):
                    found.add(pid)
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: asked proposals unavailable (%s)", exc.__class__.__name__)
        return set()
    return found


async def notify_wearer_proposals(user_id: str, *, touch_on: Optional[bool] = None) -> Optional[str]:
    """The pendant keeps hearing a regular voice and the member has no confirmed wearer print: ONE notification per batch of open
    proposals ("Please confirm this voice"). The row holds proposal ids only, never what was said. Never raises."""
    uid = _account(user_id)
    if not enabled() or uid is None:
        return None
    gen = erase_gate.generation(uid)       # BEFORE the read: an erase that completes during it stales this create
    st = await _wearer_status(uid)
    if not st or int(st.get("confirmed") or 0) >= int(st.get("needed") or 0) or not st.get("proposals"):
        return None
    ids = sorted(str(p["id"]) for p in st["proposals"])
    # one open ask per member: a batch that shrank (one proposal decided or expired) or grew is the SAME ask, so the unread row is
    # updated in place rather than a second "confirm this voice" appearing beside it
    for n in await _unread_of_type(uid, WEARER_TYPE):          # by type, not inside the newest-N window: an old ask is still THE ask
        if sorted(str(x) for x in (n.get("data") or {}).get("proposals") or []) != ids:
            try:
                async with erase_gate.writing(uid, gen) as live:
                    if live:
                        async with _db() as db:
                            await db.execute("UPDATE notifications SET data = ? WHERE id = ? AND user_id = ?",
                                             (json.dumps({**(n.get("data") or {}), "proposals": ids}), n["id"], uid))
                            await db.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("NOTIFY event=failed type=%s (%s)", WEARER_TYPE, exc.__class__.__name__)
        return None
    # cleared stays cleared: an ask the member already cleared or answered covered these proposals. A batch that only SHRANK since
    # (one expired, one decided) hashes differently but asks nothing new, so it is not asked again; a proposal never asked about is.
    if _touch(touch_on) and set(ids) <= await _asked_proposals(uid, ids):
        return None
    batch = hashlib.sha256("|".join(ids).encode()).hexdigest()[:16]
    return await create(uid, WEARER_TYPE, WEARER_TITLE, WEARER_MESSAGE, {"proposals": ids}, dedupe_id=batch, scheduled_at=gen)


# -- the orb -----------------------------------------------------------------------------------------------------------------------
async def orb_count(caller: Optional[dict], *, touch_on: Optional[bool] = None) -> Optional[int]:
    """The inbox's ``notify`` field: the request's OWN member's unread count. None = the key is left out: the flag is off, or the caller is
    not a member session (a guest, a device token, a degraded session - they get only ``orb_any``'s boolean)."""
    if not enabled() or not _member_session(caller):
        return None
    uid = str(_account(str((caller or {}).get("user_id") or "")))
    try:
        from proactive.pull import _member

        if not _member(uid):
            return 0
    except Exception:  # noqa: BLE001
        return 0
    touch_on = _touch(touch_on)                        # once, for the refresh and the count alike
    await refresh(uid, touch_on=touch_on)
    return await unread_count(uid, touch_on=touch_on)


_HOUSEHOLD_REFRESHED = [-REFRESH_EVERY_S]


async def _refresh_household(*, touch_on: Optional[bool] = None) -> None:
    """The creators for every member the pendant has proposals for, at most once per ``REFRESH_EVERY_S`` (the kiosk poll has no member
    to refresh for). Never raises."""
    from typed_env import env_bool

    now = time.monotonic()
    if now - _HOUSEHOLD_REFRESHED[0] < REFRESH_EVERY_S or not env_bool("ZOE_OMI_SYNC_ENABLED", False):
        return
    _HOUSEHOLD_REFRESHED[0] = now
    try:
        async with _db() as db:
            cur = await db.execute("SELECT DISTINCT user_id FROM omi_wearer_samples WHERE status = 'proposed'")
            uids = [str(r[0]) for r in await cur.fetchall()]
    except Exception:  # noqa: BLE001 - no pendant tables: nothing to create
        return
    if uids:
        touch_on = _touch(touch_on)                    # once for every member, not once per member
    for uid in uids:
        await refresh(uid, touch_on=touch_on)


def _member_session(caller: Optional[dict]) -> bool:
    c = caller or {}
    return _account(str(c.get("user_id") or "")) is not None and "device_token_role" not in c and not c.get("auth_degraded")


async def orb_any(caller: Optional[dict], *, touch_on: Optional[bool] = None) -> Optional[bool]:
    """The inbox's ``notify_any`` for a caller that is NOT a member session (the kiosk guest panel): True when ANY household member
    (never a guest) has an unread NON-sensitive notification. A bare boolean - never a count, never whose. None = the key is left out:
    the flag is off, or the caller is a member (they get their own ``notify`` count instead)."""
    if not enabled() or _member_session(caller):
        return None
    touch_on = _touch(touch_on)
    await _refresh_household(touch_on=touch_on)
    try:
        from proactive.pull import _member

        async with _db() as db:
            cur = await db.execute(f"SELECT user_id, data FROM notifications WHERE delivered = 0{_receipts_out(touch_on)} "
                                   "ORDER BY created_at DESC LIMIT 500")
            rows = await cur.fetchall()
        return any(_panel_owner_ok(str(r[0]), _member) and not _parse(r[1]).get("sensitive") for r in rows)
    except Exception:  # noqa: BLE001
        return False


# -- the card ----------------------------------------------------------------------------------------------------------------------
def _short(text: str, n: int = LINE_CHARS) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "..."


async def _open_proposals(uid: str, n: dict) -> list[dict]:
    st = await _wearer_status(uid)
    wanted = set((n.get("data") or {}).get("proposals") or [])
    return [p for p in (st or {}).get("proposals") or [] if str(p.get("id")) in wanted]


async def _proposal_lines(uid: str, pid: str) -> list[str]:
    """Owner-only output: what was said in a proposal's windows. Goes into that member's card and nowhere else."""
    try:
        import omi_repass

        async with _db() as db:
            rows = await omi_repass.proposal_lines(db, uid, pid, limit=LINES_PER_PROPOSAL)
        return [_short(r.get("text") or "") for r in rows if r.get("text")]
    except Exception:  # noqa: BLE001
        return []


def _open_target(n: dict, household: bool) -> str:
    """What a tap on the row opens: a screen the row's creator named (``data.open``), else the screen of its kind, else "" (the row
    opens out to its full words). A member's own screen cannot be opened for the panel itself: there it is the mic."""
    want = str((n.get("data") or {}).get("open") or "")
    target = want if want in SCREENS else OPEN_BY_TYPE.get(n["type"], "")
    if household and target in ("checks", "reminder", "memories", "person"):
        return "voice"
    return target


def _note_item(key: str, n: dict, household: bool) -> dict:
    """One row. EVERY row's words do something on a tap: ``open`` (a screen, or the mic) or ``detail`` (the row opened out to its
    full words). ``n["earlier"]`` = how many more unread rows of a folded kind this one stands for."""
    earlier = int(n.get("earlier") or 0)
    msg = " ".join(str(n["message"] or "").split())
    it = {"id": key, "text": _short(n["title"], 80), "meta": _short(msg, 120) + (f" (and {earlier} earlier)" if earlier else ""),
          "actions": [{"key": "done", "label": "Clear"}]}
    target = _open_target(n, household)
    if target:
        it["open"] = target
    else:
        it["detail"] = _short(msg or n["title"], NOTE_DETAIL_MAX)
    return it


def _row(r) -> dict:
    return {"id": r[0], "user_id": str(r[1]), "type": r[2], "title": r[3] or "", "message": r[4] or "", "data": _parse(r[5]),
            "created_at": r[6], "sealed": _sealed(r[5])}


_COLS = "id, user_id, type, title, message, data, created_at"
_FOLDED = "type IN (" + ", ".join(f"'{t}'" for t in sorted(COLLAPSE_TYPES)) + ")"


async def _folded(db, where: str, params: tuple, limit: int, *, plain: bool = False) -> list[dict]:
    """Unread rows matching ``where``, newest first, with every ``COLLAPSE_TYPES`` kind of a member folded BY KIND in SQL: its
    newest row stands for all of them (``earlier`` = the rest, counted over the whole table, not over a read window).
    ``plain`` (the panel's own card): a folded kind is read whole and only its rows ``_sealed`` passes stand or are counted."""
    cur = await db.execute(f"SELECT {_COLS} FROM notifications WHERE delivered = 0 AND {_NO_RECEIPTS} AND NOT {_FOLDED} AND {where} "
                           "ORDER BY created_at DESC LIMIT ?", (*params, int(limit)))
    rows = [_row(r) for r in await cur.fetchall()]
    cur = await db.execute(f"SELECT user_id, type, COUNT(*), MAX(created_at) FROM notifications WHERE delivered = 0 AND {_FOLDED} "
                           f"AND {where} GROUP BY user_id, type", params)
    for uid, type_, count, newest in await cur.fetchall():
        if plain:
            cur = await db.execute(f"SELECT {_COLS} FROM notifications WHERE delivered = 0 AND user_id = ? AND type = ? AND {where} "
                                   "ORDER BY created_at DESC", (uid, type_, *params))
            kept = [n for n in (_row(r) for r in await cur.fetchall()) if not n["sealed"]]
            if kept:
                rows.append({**kept[0], "earlier": len(kept) - 1})
            continue
        cur = await db.execute(f"SELECT {_COLS} FROM notifications WHERE delivered = 0 AND user_id = ? AND type = ? AND created_at = ? "
                               f"AND {where} LIMIT 1", (uid, type_, newest, *params))
        top = await cur.fetchone()
        if top is not None:
            rows.append({**_row(top), "earlier": int(count or 0) - 1})
    rows.sort(key=lambda n: str(n["created_at"] or ""), reverse=True)
    return rows


def _reg_note(n: dict, household: bool) -> dict:
    """What a Clear on the row may touch: the one row, or - for a folded kind - EVERY unread row of that kind of that member."""
    reg = {"type": "note", "ref": n["id"]}
    if n["type"] in COLLAPSE_TYPES:
        reg["kind"] = n["type"]
    if household:
        reg["user"] = n["user_id"]
    return reg


def _frame(panel_id: str, member: str, items: list, reg: dict, *, private: bool, touch: bool) -> Optional[dict]:
    if not items:
        return None
    more = len(items) - MAX_CARD                       # the cap holds AFTER a wearer notification expands into its proposals
    items = items[:MAX_CARD]
    reg = {it["id"]: reg[it["id"]] for it in items if it["id"] in reg}    # a row not on the card cannot be acted on
    import panel_review_cards as prc

    tok = prc.mint(panel_id, member, CARD_KIND, reg)
    frame = {"panel_id": panel_id, "member_id": member if private else "", "kind": CARD_KIND, "private": private,
             "title": "Notifications", "subtitle": "", "items": items, "more": max(0, more),
             "more_label": f"And {more} more." if more > 0 else "", "empty": "No new notifications.", "card_token": tok,
             "endpoint": ENDPOINT}
    if any(v.get("type") == "note" for v in reg.values()):
        frame["clear_all"] = "Clear all"               # one tap for the lot, the rows that did not fit included
    if touch:
        frame["touch"] = True                          # opened by a press: it does not live and die with a voice session
        frame["subtitle"] = "Press the orb again to talk to me."
    return frame


async def card(panel_id: str, member: str, *, touch: bool = False, touch_on: Optional[bool] = None) -> Optional[dict]:
    """The member's notifications card for ``panel_id`` (a ``voice_card`` frame), or None when there is nothing to show. ``touch`` =
    opened by a press; ``touch_on`` = the flag as the caller read it (``_touch``)."""
    uid = _account(member)
    if not enabled() or uid is None or not panel_id:
        return None
    if not _touch(touch_on):
        return await _card_flag_off(panel_id, uid)
    rows = await card_rows(uid)
    if rows is None:
        return None
    reg: dict = {}
    items: list = []
    for n in rows:
        if n["type"] == WEARER_TYPE:
            props = await _open_proposals(uid, n)
            if not props:                              # decided elsewhere (the CLI) or expired: nothing left to ask
                await mark_read(uid, n["id"], "stale")
                continue
            for p in props[:MAX_PROPOSALS]:
                key = f"w{len(reg) + 1}"
                reg[key] = {"type": "wearer", "ref": str(p["id"]), "nid": n["id"], "batch": list((n.get("data") or {}).get("proposals") or [])}
                said = await _proposal_lines(uid, str(p["id"]))
                meta = " / ".join(f'"{s}"' for s in said) if said else f"heard in {p.get('recordings', 0)} recordings"
                items.append({"id": key, "text": n["title"], "meta": meta, "detail": _short(f"{n['message']} {meta}", DETAIL_CHARS),
                              "actions": [{"key": "me", "label": "That's me"}, {"key": "not_me", "label": "Not me"},
                                          {"key": "clear", "label": "Not now"}]})
        else:
            key = f"n{len(reg) + 1}"
            reg[key] = _reg_note(n, False)
            items.append(_note_item(key, n, False))
    return _frame(panel_id, uid, items, reg, private=True, touch=touch)


async def card_rows(uid: str) -> Optional[list[dict]]:
    """The member's unread rows AS THE TOUCH CARD SHOWS THEM: receipts left out and every ``COLLAPSE_TYPES`` kind folded to ONE row
    (``_folded``). The ONE place that folding is applied for a member: the card draws these, and the spoken pull counts them, so
    the voice never says "three" for what the screen shows as one. None = unreadable."""
    try:
        async with _db() as db:
            return await _folded(db, "user_id = ?", (uid,), 50)
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: card unavailable (%s)", exc.__class__.__name__)
        return None


async def _card_flag_off(panel_id: str, uid: str) -> Optional[dict]:
    """``ZOE_NOTIFICATIONS_PANEL_TOUCH`` off: the member's card exactly as it was before the flag existed - every unread row
    (receipts too), nothing folded, "Done" on a note, no "Not now", no tap target, no "Clear all". Goes when the flag goes."""
    reg: dict = {}
    items: list = []
    for n in await unread(uid, limit=50, touch_on=False):     # already known off: no second read
        if n["type"] == WEARER_TYPE:
            props = await _open_proposals(uid, n)
            if not props:
                await mark_read(uid, n["id"], "stale")
                continue
            for p in props[:MAX_PROPOSALS]:
                key = f"w{len(reg) + 1}"
                reg[key] = {"type": "wearer", "ref": str(p["id"]), "nid": n["id"], "batch": list((n.get("data") or {}).get("proposals") or [])}
                said = await _proposal_lines(uid, str(p["id"]))
                meta = " / ".join(f'"{s}"' for s in said) if said else f"heard in {p.get('recordings', 0)} recordings"
                items.append({"id": key, "text": n["title"], "meta": meta,
                              "actions": [{"key": "me", "label": "That's me"}, {"key": "not_me", "label": "Not me"}]})
        else:
            key = f"n{len(reg) + 1}"
            reg[key] = {"type": "note", "ref": n["id"]}
            items.append({"id": key, "text": _short(n["title"], 80), "meta": _short(n["message"], 120),
                          "actions": [{"key": "done", "label": "Done"}]})
    if not items:
        return None
    more = len(items) - MAX_CARD
    items = items[:MAX_CARD]
    reg = {it["id"]: reg[it["id"]] for it in items}
    import panel_review_cards as prc

    tok = prc.mint(panel_id, uid, CARD_KIND, reg)
    return {"panel_id": panel_id, "member_id": uid, "kind": CARD_KIND, "private": True, "title": "Notifications", "subtitle": "",
            "items": items, "more": max(0, more), "more_label": f"And {more} more." if more > 0 else "", "empty": "No new notifications.",
            "card_token": tok, "endpoint": ENDPOINT}


async def panel_card(panel_id: str, *, touch_on: Optional[bool] = None) -> Optional[dict]:
    """The PANEL's own card: what an orb press shows when nobody has been identified (the kiosk). See the kinds above
    ``PANEL_DEVICE_TYPES``: device notices in words with Clear, and every other kind (a member's ask and the owner alert too)
    inside ONE locked row - no title, no words, no count - whose tap opens the mic; never whose. None = nothing to show, the touch flag off, or
    unreadable."""
    if not _touch(touch_on) or not panel_id:
        return None
    try:
        async with _db() as db:
            # the device kinds are picked in the WHERE, before the row limit: only they are shown here, and 500 newer rows of
            # other kinds must not push a device notice out of the read
            kinds = ", ".join(f"'{t}'" for t in PANEL_DEVICE_TYPES)
            rows = await _folded(db, f"{_PLAIN} AND {_OF_A_MEMBER} AND type IN ({kinds})", (), 500, plain=True)
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: panel card unavailable (%s)", exc.__class__.__name__)
        return None
    reg: dict = {}
    items: list = []
    from proactive.pull import _member

    rows = [n for n in rows if not n["sealed"] and _panel_owner_ok(n["user_id"], _member)]
    for n in rows:
        if n["type"] not in PANEL_DEVICE_TYPES:        # only a device notice is shown, or can be acted on, from the panel
            continue
        key = f"n{len(items) + 1}"
        reg[key] = _reg_note(n, True)
        items.append(_device_item(key, n))
    if await _any_private(lambda u: _panel_owner_ok(u, _member)):   # decided over the whole table, not over the rows read above
        items.insert(min(len(items), MAX_CARD - 1),    # the locked row always fits
                     {"id": "locked", "text": LOCKED_TEXT, "meta": LOCKED_META, "open": "voice", "actions": []})
    return _frame(panel_id, PANEL_MEMBER, items, reg, private=False, touch=True)


def _panel_owner_ok(user_id: str, member) -> bool:
    """The panel card's owner test, ONE rule for its rows, its "some are private" row and its clear: a real member account
    (``_account``), a member to the proactive selector (``member``), and a real member row (``user_filters.is_real_member_row``:
    never a synthetic / test id) - not the role alone (``_OF_A_MEMBER`` only narrows the SQL)."""
    from user_filters import is_real_member_row

    u = str(user_id or "")
    return bool(_account(u)) and member(u) and is_real_member_row(u)


def _device_item(key: str, n: dict) -> dict:
    """A device notice on the PANEL's card: the fixed words of its kind (``PANEL_DEVICE_TEXT``) and the screen of its kind - nothing
    stored in the row (title, message, ``data.open``) is read, so a row a member wrote cannot put words on the kiosk."""
    title, meta = PANEL_DEVICE_TEXT[n["type"]]
    earlier = int(n.get("earlier") or 0)
    return {"id": key, "text": title, "meta": meta + (f" (and {earlier} earlier)" if earlier else ""),
            "actions": [{"key": "done", "label": "Clear"}], "open": OPEN_BY_TYPE[n["type"]]}


async def _any_private(is_member) -> bool:
    """Is anything waiting at the panel that is NOT a device notice (so the one "Some are private" row is shown)? Its own query over
    every unread plain row of a member, newest first, stopping at the first that passes the same checks as the card's rows - so any
    number of newer device notices cannot hide it. Sensitive rows are absent, as from the kiosk dot."""
    kinds = ", ".join(f"'{t}'" for t in PANEL_DEVICE_TYPES)
    async with _db() as db:
        for page in range(0, 1_000_000, 200):
            cur = await db.execute(f"SELECT user_id, data FROM notifications WHERE delivered = 0 AND {_NO_RECEIPTS} AND {_PLAIN} AND "
                                   f"{_OF_A_MEMBER} AND type NOT IN ({kinds}) ORDER BY created_at DESC, id LIMIT 200 OFFSET ?", (page,))
            batch = await cur.fetchall()
            for uid, data in batch:
                if not _sealed(data) and is_member(str(uid)):
                    return True
            if len(batch) < 200:
                return False
    return False


async def _clear_plain(db, where: str, params: tuple, how: str, owner_ok=None) -> int:
    """The PANEL's clear: every unread row matching ``where`` that is plain - ``_PLAIN`` in SQL, then each payload re-read by
    ``_sealed`` - with no read window. Only the ids that passed are updated, so a row that is or may be sensitive is never cleared.
    ``owner_ok(user_id)``, when given, must also pass (the panel card's own owner test)."""
    cur = await db.execute(f"SELECT id, data, user_id FROM notifications WHERE delivered = 0 AND {_PLAIN} AND {where}", params)
    ids = [r[0] for r in await cur.fetchall() if not _sealed(r[1]) and (owner_ok is None or owner_ok(str(r[2])))]
    n = 0
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        cur = await db.execute("UPDATE notifications SET delivered = 1, action_taken = ? WHERE delivered = 0 AND id IN ("
                               + ", ".join("?" for _ in part) + ")", (how, *part))
        n += int(getattr(cur, "rowcount", 0) or 0)
    return n


async def clear_all(member: str) -> int:
    """"Clear all" on a card: every unread row its audience may clear - no read window, so the rows that did not fit on the card
    and the ones past any query cap go too. A member's own card clears all of THEIR rows (the old receipts too) except a "confirm
    this voice" ask (it wants an answer, or its own "Not now"). The panel's card clears the household's plain device notices
    (``PANEL_DEVICE_TYPES``) only. Returns the rows cleared."""
    async with _db() as db:
        if member == PANEL_MEMBER:
            kinds = ", ".join("?" for _ in PANEL_DEVICE_TYPES)
            from proactive.pull import _member

            # the SAME owner test the card's rows pass (a real account, never a guest sentinel or ``guest-*``), not the role alone
            n = await _clear_plain(db, f"type IN ({kinds}) AND {_OF_A_MEMBER}", tuple(PANEL_DEVICE_TYPES), "cleared_panel",
                                   lambda u: _panel_owner_ok(u, _member))
        else:
            cur = await db.execute("UPDATE notifications SET delivered = 1, action_taken = 'cleared' WHERE user_id = ? AND delivered = 0 "
                                   "AND type <> ?", (member, WEARER_TYPE))
            n = int(getattr(cur, "rowcount", 0) or 0)
        await db.commit()
    logger.info("NOTIFY act=clear_all rows=%d panel=%d", n, int(member == PANEL_MEMBER))
    return n


async def clear_kind(owner: str, kind: str, how: str, *, plain_only: bool) -> int:
    """Clear on a FOLDED row: every unread row of that kind of that member, in one update (never just the rows a card read)."""
    async with _db() as db:
        if plain_only:
            n = await _clear_plain(db, "user_id = ? AND type = ?", (owner, kind), how)
        else:
            cur = await db.execute("UPDATE notifications SET delivered = 1, action_taken = ? WHERE user_id = ? AND type = ? AND delivered = 0",
                                   (how, owner, kind))
            n = int(getattr(cur, "rowcount", 0) or 0)
        await db.commit()
    return n


async def push_card(panel_id: str, member: str, *, touch_on: Optional[bool] = None) -> int:
    """Send the card to THAT panel's own channel only. 0 = nothing sent. Never raises."""
    try:
        frame = await card(panel_id, member, touch_on=touch_on)
        if not frame:
            return 0
        import voice_session

        return int(await voice_session.send_to_panel(panel_id, "voice_card", frame) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: card not pushed (%s)", exc.__class__.__name__)
        return 0


async def shown_ids(member: str, frame: dict) -> set:
    """The notification ids a member's card actually put on the screen: the row behind each item (a wearer ask's own row), and
    for a folded kind every unread row its one row stands for. A row past the card's cap is NOT here - the member never saw it."""
    import panel_review_cards as prc

    held = prc.peek(str(frame.get("card_token") or ""))
    regs = list(held.items.values()) if held is not None else []
    ids = {str(v.get("nid") or v.get("ref")) for v in regs}
    kinds = sorted({v["kind"] for v in regs if v.get("kind")})
    uid = _account(member)
    if kinds and uid is not None:                      # a folded row stands for its WHOLE kind - announced by kind, as it is cleared
        async with _db() as db:
            cur = await db.execute("SELECT id FROM notifications WHERE user_id = ? AND delivered = 0 AND type IN ("
                                   + ", ".join("?" for _ in kinds) + ")", (uid, *kinds))
            ids.update(str(r[0]) for r in await cur.fetchall())
    return ids


_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine"}
ANNOUNCED: dict[str, set] = {}     # member -> notification ids already told (the orb press, the spoken tail): never told twice


def tail_key(member: str) -> str:
    """The ``app_settings`` row that persists the member's spoken-tail caps (last time, the day's count). Erased with the member."""
    return f"notification_tail:{member}"


def count_words(n: int) -> str:
    return "a notification" if n == 1 else f"{_WORDS.get(n, str(n))} notifications"


async def pull_addendum(user_id: str, channel: str, extra_ctx: Optional[dict], *, alone: bool, dry: bool = False) -> str:
    """The sentence a "what's up?" pull (the orb press) adds when the turn's member has unread notifications, after the card has gone
    to that panel. Voice on a panel only, the turn's own member only (``panel_review_cards._member``). "" otherwise. Never raises."""
    try:
        ctx = extra_ctx or {}
        panel_id = str(ctx.get("panel_id") or "")
        if not enabled() or dry or channel != "voice" or not panel_id:
            return ""                              # a dry run (a replayed pull) says nothing about notifications at all
        import panel_review_cards as prc

        member = prc._member(user_id, channel, ctx)
        if not member:
            return ""
        if touch_enabled():                            # the turn's ONE read of ZOE_NOTIFICATIONS_PANEL_TOUCH, which picks the path
            return await _touch_pull(panel_id, member, alone)
        await refresh(member, touch_on=False)          # off: main's lines (``touch_on=False``: the callees do not read it again)
        rows = await unread(member, limit=50, touch_on=False)
        if not rows or not await push_card(panel_id, member, touch_on=False):
            return ""
        ANNOUNCED.setdefault(member, set()).update(r["id"] for r in rows)
        return f"You have {count_words(len(rows))} on the screen." if alone else f"And {count_words(len(rows))} on the screen."
    except Exception as exc:  # noqa: BLE001
        logger.debug("notifications: pull addendum skipped (%s)", exc.__class__.__name__)
        return ""


async def _touch_pull(panel_id: str, member: str, alone: bool) -> str:
    """``pull_addendum`` with touch on: the card goes, and the spoken count is the card's count - ``card_rows``, the same folding the
    card applied (a run of pendant-sync notices is ONE row, so ONE notification). Unreadable folding = the raw count."""
    await refresh(member, touch_on=True)
    rows = await unread(member, limit=50, touch_on=True)
    if not rows or not await push_card(panel_id, member, touch_on=True):
        return ""
    ANNOUNCED.setdefault(member, set()).update(r["id"] for r in rows)
    shown = await card_rows(_account(member) or member)
    n = len(shown) if shown else len(rows)
    return f"You have {count_words(n)} on the screen." if alone else f"And {count_words(n)} on the screen."


class ActError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


async def act(member: str, item: dict, action: str, *, touch_on: Optional[bool] = None) -> dict:
    """A tap on one row of a card (``member`` = the card's member, or ``PANEL_MEMBER`` for the panel's own card, whose rows carry
    their owner). Raises ``ActError`` (400 unknown action, 409 already decided). ``touch_on`` = ``ZOE_NOTIFICATIONS_PANEL_TOUCH`` as the
    caller already read it (the card route reads it once per request); None = read it here. Off = main's lines, nothing else."""
    touch = _touch(touch_on)
    if item.get("type") == "note":
        if action != "done":
            raise ActError(400, "unknown action")
        if not touch:
            if not await mark_read(member, item["ref"], "done"):
                raise ActError(409, "already decided")
            return {"ok": True}
        owner = str(item.get("user") or member)
        how = "done_panel" if member == PANEL_MEMBER else "done"
        if item.get("kind") in COLLAPSE_TYPES:         # a folded row: the whole kind, not the rows one card happened to read
            cleared = await clear_kind(owner, item["kind"], how, plain_only=member == PANEL_MEMBER)
        else:
            cleared = int(await mark_read(owner, item["ref"], how))
        if not cleared:
            raise ActError(409, "already decided")
        return {"ok": True}
    if touch and item.get("type") == "wearer" and action == "clear":      # "Not now": the ask is cleared, the proposals stay undecided
        if not await mark_read(member, item["nid"], "later"):
            raise ActError(409, "already decided")
        return {"ok": True}
    if item.get("type") == "wearer":
        if action not in ("me", "not_me"):
            raise ActError(400, "unknown action")
        import omi_repass

        async with _db() as db:
            if action == "me":                         # confirm_wearer answers a dict that is always truthy: read its status
                res = await omi_repass.confirm_wearer(db, member, item["ref"])
                status = str((res or {}).get("status") or "")
                if status == "not_eligible":
                    raise ActError(403, "not available")
                changed = status == "confirmed"
            else:
                changed = await omi_repass.reject_wearer(db, member, item["ref"])
        if not changed:
            raise ActError(409, "already decided")
        if not await _open_proposals(member, {"data": {"proposals": item.get("batch") or []}}):
            await mark_read(member, item["nid"], "confirmed" if action == "me" else "rejected")
        logger.info("NOTIFY act=%s type=%s", action, WEARER_TYPE)
        return {"ok": True, "note": "Thanks, I'll remember your voice." if action == "me" else "Okay, that wasn't you."}
    raise ActError(404, "not on this card")


# -- forget ---------------------------------------------------------------------------------------------------------------------------
async def forget_user(user_id: str) -> int:
    """Right to be forgotten (``MemoryService.delete_user``): EVERY notification row of the member goes, whoever wrote it, whatever the flag
    says. Takes the member's erase gate, so a create already in flight lands before and is removed, and one scheduled before is dropped.
    Raises on a DB error (the caller fails closed)."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    try:
        async with erase_gate.erasing(uid):
            async with _db() as db:
                cur = await db.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                n = int(getattr(cur, "rowcount", 0) or 0)
                await db.commit()
                try:
                    await db.execute("DELETE FROM app_settings WHERE key = ?", (tail_key(uid),))
                    await db.commit()
                except Exception as exc:  # noqa: BLE001 - the tail-state row fails closed too; only "no such table / no pool" is nothing
                    from conversation_notes import _no_store

                    if not _no_store(exc):
                        raise
    except Exception as exc:  # noqa: BLE001
        from conversation_notes import _no_store       # the one "nothing stored to erase" rule (a lost pool still raises)

        if _no_store(exc):
            return 0
        logger.error("NOTIFY forget failed (%s): rows NOT erased", exc.__class__.__name__)
        raise
    ANNOUNCED.pop(uid, None)
    _REFRESHED.pop(uid, None)
    logger.info("NOTIFY forget rows=%d", n)
    return n


async def erase_entity(user_id: str, rx, *, strict: bool = False) -> int:
    """Entity forget ("forget Dana"): delete the member's notification rows whose title or words name the forgotten entity (``rx``, the
    cascade's whole-word name pattern), whoever wrote them and whatever the flag says. Takes the member's erase gate without staling
    their other writes (a create in flight lands first and is removed, or is refused by the forgotten ledger at its own write).
    Returns the count; 0 on any failure (logged), or, with ``strict``, the failure RAISES (the cascade records it)."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    try:
        n = 0
        async with erase_gate.erasing(uid, bump=False):
            async with _db() as db:
                cur = await db.execute("SELECT id, title, message FROM notifications WHERE user_id = ?", (uid,))
                for r in await cur.fetchall():
                    if rx.search(f"{r['title'] or ''} {r['message'] or ''}"):
                        await db.execute("DELETE FROM notifications WHERE id = ? AND user_id = ?", (str(r["id"]), uid))
                        n += 1
                if n:
                    await db.commit()
        return n
    except Exception as exc:  # noqa: BLE001
        from conversation_notes import _no_store

        if _no_store(exc):
            return 0
        if strict:
            raise
        logger.warning("NOTIFY entity forget failed (%s): rows NOT erased", exc.__class__.__name__)
        return 0


def reset() -> None:
    _REFRESHED.clear()
    _HOUSEHOLD_REFRESHED[0] = -REFRESH_EVERY_S
    ANNOUNCED.clear()
