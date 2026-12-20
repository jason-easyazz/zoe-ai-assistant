"""calendar_forget - the member erase reaches the calendar store (gap audit 2026-11-13, lane D X2; migrations 0052 / 0078).

``MemoryService.delete_user`` calls ``forget_user``. It hard-deletes, under the member's erase gate:
  * every calendar the member owns (``calendars``: the name, description, sync cursor and account reference),
  * the member's events (``events.user_id``) that are theirs ALONE: those in their calendars, the synced ones, and their
    calendar-less local events (added by voice, the panel or the screen) that are not shared with the household. A calendar-less
    local event the member shared with the household (``visibility`` family) is KEPT: owner rule 2026-12-13, what a member
    made is tagged theirs and goes with them, unless it was shared or made for someone else, when it is no longer just theirs,
  * the attendees and alarms of those events.

ANOTHER member's event that sits in a calendar the forgotten member owns is never deleted: it is DETACHED (``calendar_id`` set to
NULL, so it stays that member's own event with its attendees and alarms) before the calendar row goes.

The anticipation offers (``pending_suggestions``, ``action_type`` ``anticipation``) that point at an erased event are withdrawn with it
(``withdraw_event_offers``, shared with ``calendar_feed``'s remote delete, forget and disconnect steps).

``redact_entity`` is the ENTITY forget's calendar step ("forget about X", run by ``memory_forget_cascade._run`` as the
``calendar_events`` step, with the cascade's own matcher): every event of the forgetting member (soft-deleted ones too, synced
copies too) whose title, place, description, links or metadata name X keeps its date, time, owner, visibility, attendees and
alarms, and loses the words: each span naming X becomes ``[forgotten]`` (``forget_match.MARKER``, the chat-title redaction's
marker); a title left with nothing but the marker and punctuation becomes "Event". Only the member's OWN events, as the
cascade's attendee step: the forget ledger is per member.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable

import user_erase_gate as erase_gate
from connected_accounts import _no_store

logger = logging.getLogger(__name__)

# the forgotten member's OWN rows only: an event is erased because it is THEIRS, never because of whose calendar it sits in
_EVENTS = ("SELECT id FROM events WHERE user_id = ? AND (calendar_id IN (SELECT id FROM calendars WHERE user_id = ?) "
           "OR external_uid IS NOT NULL OR source <> 'local' OR COALESCE(visibility, 'family') <> 'family')")
#: the event columns that hold words (``metadata`` is JSON: its string values are redacted, its keys and shape kept)
_TEXT_COLUMNS = ("title", "location", "description", "url", "conference_url")
_UNTITLED = "Event"
_UNSERIES = f"UPDATE events SET series_id = NULL WHERE series_id IN ({_EVENTS}) AND id NOT IN ({_EVENTS})"
_DETACH = ("UPDATE events SET calendar_id = NULL WHERE user_id <> ? "
           "AND calendar_id IN (SELECT id FROM calendars WHERE user_id = ?)")


#: ``anticipation.ACTION``: the offers that carry an ``event_id`` in their slots (a test pins the two together)
OFFER_ACTION = "anticipation"


async def withdraw_event_offers(db, user_id: str, event_ids: Iterable[str]) -> int:
    """Delete the member's anticipation offers whose ``event_id`` slot is one of ``event_ids`` (answered or not: the event is gone).
    Runs on the caller's connection, inside its transaction. A store without the table has nothing to withdraw."""
    gone = {str(e) for e in event_ids if e}
    if not gone:
        return 0
    try:
        cur = await db.execute("SELECT id, pre_filled_slots FROM pending_suggestions WHERE user_id = ? AND action_type = ?",
                               (user_id, OFFER_ACTION))
        rows = await cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        raise
    n = 0
    for row in rows:
        try:
            slots = json.loads(row[1] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(slots, dict) and str(slots.get("event_id") or "") in gone:
            await db.execute("DELETE FROM pending_suggestions WHERE id = ? AND user_id = ?", (row[0], user_id))
            n += 1
    return n


async def forget_user(user_id: str) -> int:
    """Rows removed. Raises on any failure but "nothing stored" (a database without 0052, or no pool ever): the caller fails closed."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    n = 0
    try:
        async with erase_gate.erasing(uid):
            from db_compat import get_compat_db
            async with get_compat_db() as db:
                async with db.transaction():
                    cur = await db.execute(_EVENTS, (uid, uid))
                    # UNFLAGGED on purpose (not behind ZOE_CALENDAR_FEED): forget completeness - an anticipation offer about one of
                    # the member's events otherwise outlives their delete. Cost: one read of the member's OWN offers per member
                    # delete that has events (none when they have none), never per turn; the event id is only inside the offer's
                    # JSON slots, so the read is narrowed by member and action type in SQL and by event id in Python.
                    n += await withdraw_event_offers(db, uid, [r[0] for r in await cur.fetchall()])
                    # ``events.series_id`` references ``events(id) ON DELETE CASCADE`` and nothing makes a series' parent and
                    # children share an owner or a visibility: every occurrence that is KEPT (another member's, or a shared
                    # one of mine) is cut loose first, so deleting a parent row can never cascade onto a kept event.
                    await db.execute(_UNSERIES, (uid, uid, uid, uid))
                    for sql in (f"DELETE FROM event_alarms WHERE event_id IN ({_EVENTS})",
                                f"DELETE FROM event_attendees WHERE event_id IN ({_EVENTS})",
                                f"DELETE FROM events WHERE id IN ({_EVENTS})"):
                        cur = await db.execute(sql, (uid, uid))
                        n += int(getattr(cur, "rowcount", 0) or 0)
                    await db.execute(_DETACH, (uid, uid))          # someone else's event in my calendar: kept, detached
                    cur = await db.execute("DELETE FROM calendars WHERE user_id = ?", (uid,))
                    n += int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        if _no_store(exc):
            return 0
        logger.error("CALENDAR forget failed (%s): rows NOT erased", type(exc).__name__)
        raise
    logger.info("CALENDAR forget rows=%d", n)
    return n


async def erase_event(user_id: str, event_id: str) -> int:
    """HARD-delete ONE event of ``user_id`` (its alarms, attendees and the row itself) under the member's erase gate: a panel
    just-added card's create that lost the race with a member erase (``panel_item_card.add``). Rows removed. Raises on ANY
    failure, an unreachable store included (the row it is asked to erase was just written, so "nothing stored" is never true
    here); the caller never reports a failed erase as done."""
    uid, eid = str(user_id or "").strip(), str(event_id or "").strip()
    if not uid or not eid:
        return 0
    n = 0
    try:
        async with erase_gate.erasing(uid, bump=False):
            from db_compat import get_compat_db
            async with get_compat_db() as db:
                async with db.transaction():
                    for sql in ("DELETE FROM event_alarms WHERE event_id IN (SELECT id FROM events WHERE id = ? AND user_id = ?)",
                                "DELETE FROM event_attendees WHERE event_id IN (SELECT id FROM events WHERE id = ? AND user_id = ?)",
                                "DELETE FROM events WHERE id = ? AND user_id = ?"):
                        cur = await db.execute(sql, (eid, uid))
                        n += int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:  # noqa: BLE001
        # NOT ``_no_store``-swallowed (unlike ``forget_user``): the card just WROTE this row, so a store that cannot be reached
        # now (no pool, a missing table) means the row may still be there, never that it is gone.
        logger.error("CALENDAR event erase failed (%s): row NOT erased", type(exc).__name__)
        raise
    logger.info("CALENDAR event erase rows=%d", n)
    return n


def _sub(rx: Any, text: str, marker: str) -> str:
    """``text`` with every span naming the entity replaced by ``marker``. The marker ALREADY in the text is never searched: a
    name that happens to occur inside the marker's own word (forgetting "forgotten") would otherwise match its own replacement
    on every later scan and the step would never settle. Idempotent: ``_sub(_sub(t)) == _sub(t)`` for any name."""
    return marker.join(rx.sub(marker, part) for part in text.split(marker))


def _names(rx: Any, text: str, marker: str) -> bool:
    return any(rx.search(part) for part in text.split(marker))


def _redact_json(rx: Any, value: Any, marker: str) -> Any:
    if isinstance(value, str):
        return _sub(rx, value, marker)
    if isinstance(value, list):
        return [_redact_json(rx, v, marker) for v in value]
    if isinstance(value, dict):
        return {k: _redact_json(rx, v, marker) for k, v in value.items()}
    return value


def _redact_metadata(rx: Any, raw: Any, marker: str) -> Any:
    """``events.metadata`` with every string value redacted (JSON text in, JSON text out). The JSON is PARSED first and its
    string values are searched, never the serialised text (an escaped name, ``Jos\\u00e9``, is invisible there); it is written
    back only when a value changed. Text that is not JSON is redacted whole."""
    if not raw:
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return _sub(rx, str(raw), marker) if _names(rx, str(raw), marker) else raw
    redacted = _redact_json(rx, parsed, marker)
    return json.dumps(redacted) if redacted != parsed else raw


_REDACT_TRIES = 3      # compare-and-swap attempts on one row
_REDACT_SCANS = 4      # scans of the member's events; the last one must find nothing left

def _redacted(rx: Any, old: list, marker: str) -> list:
    new = [_sub(rx, str(v), marker) if v and _names(rx, str(v), marker) else v for v in old[:-1]]
    new.append(_redact_metadata(rx, old[-1], marker))
    if new[0] != old[0] and not re.search(r"\w", str(new[0] or "").replace(marker, "")):
        # nothing of the title is left but the name: the plain fallback, unless the fallback word IS the name (forgetting
        # "Event"), when the marker itself is the title: the replacement never holds the name, so the next scan finds nothing
        new[0] = marker if rx.search(_UNTITLED) else _UNTITLED
    return new


async def redact_entity(db: Any, user_id: str, rx: Any) -> int:
    """The forget cascade's ``calendar_events`` step: redact the forgotten name from the member's events, in place. ``rx`` has
    ``.search`` / ``.sub`` (the cascade's name pattern, or the forget ledger's pattern on a retry). Events changed. Only the
    text is touched: every other column, ``updated_at`` included, is left as it was.

    Two fences against a write landing while the step runs. (1) Each row is written only if it still holds exactly what was
    read: an edit made meanwhile is never overwritten with stale words, and a name the edit removed is never put back; a row
    that changed is read again and redacted afresh, a few times. (2) The step is not done until a fresh scan of the member's
    events finds nothing left to redact: an event created, or edited to hold the name, during an earlier pass is caught by
    the next one. Raises on a store error, when a row keeps changing, or when the name keeps coming back (the cascade records
    the step as failed and leaves it pending for ``retry_pending``). An event written AFTER the forget finished is not this
    step's (the calendar does not check the forget ledger on writes)."""
    from forget_match import MARKER

    cols = (*_TEXT_COLUMNS, "metadata")
    read = "SELECT id, " + ", ".join(cols) + " FROM events WHERE user_id = ?"
    # compare-and-swap on every column the step read: a row somebody edited meanwhile is not written (0 rows), never overwritten
    write = ("UPDATE events SET " + ", ".join(f"{c} = ?" for c in cols) + " WHERE id = ? AND user_id = ? AND "
             + " AND ".join(f"COALESCE({c}, '') = ?" for c in cols))

    changed: set = set()
    for _scan in range(_REDACT_SCANS):
        cur = await db.execute(read, (user_id,))
        rows = [list(r) for r in await cur.fetchall()]
        wrote = 0
        for r in rows:
            eid, old = r[0], list(r[1:])
            for _attempt in range(_REDACT_TRIES):
                new = _redacted(rx, old, MARKER)
                if new == old:
                    break
                cur = await db.execute(write, (*new, eid, user_id, *[("" if v is None else v) for v in old]))
                if int(getattr(cur, "rowcount", 1) or 0) != 0:
                    wrote += 1
                    changed.add(eid)
                    break
                cur = await db.execute(read + " AND id = ?", (user_id, eid))      # it changed under us: read it again
                again = await cur.fetchone()
                if again is None:
                    break                                                  # gone meanwhile: nothing left to redact
                old = list(again)[1:]
            else:
                if changed:
                    await db.commit()
                raise RuntimeError("calendar event kept changing during the redaction")
        if wrote:
            await db.commit()
        else:
            return len(changed)                                            # a whole scan with nothing to redact: done
    raise RuntimeError("the name kept appearing in calendar events during the redaction")
