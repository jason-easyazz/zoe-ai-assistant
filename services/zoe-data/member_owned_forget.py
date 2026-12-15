"""member_owned_forget - a member delete removes what the member OWNS (owner decision 2026-11-15: "deleting a member should delete
everything"; kept simple on purpose, 2026-12-15).

``MemoryService.delete_user`` already erased the palace, what Zoe derived about the member (``member_derived_forget``) and every store
with its own eraser. This module only reaches the stores the delete did not reach before: the transcript of the sessions the member
owns, what they wrote (notes, journal, reminders, transactions), their queued and scheduled sends, their ambient recordings, their own
contacts, their voice and face embeddings, and the small per-member tables.

THE SHARED-OBJECT RULE (one line). A row the member wrote alone goes, whatever its visibility. A household-SHARED container (a family
list, a family-visible contact) stays: only the member's own entries on it go. Where a row records no author
(``list_items``, ``people_field_values``) nothing is guessed: it stays, listed as a gap in forget-reach.

Not here, on purpose: events and attendees (``calendar_forget``, owner rule 2026-12-13). Also no (simple rule: no race / retry / shielding machinery): a turn another member wrote in a session the member owned
stays (only the member's own turns go, see ``_transcript``); a reminder fire needs no cancel, because the
fire finds its row gone and skips.

Same shape as ``member_derived_forget``: one DELETE per table, children before parents, idempotent (the caller retries the whole
delete). A table that is not migrated, or a process with no database pool (a lab / bare unit run), holds nothing. Logs counts only.
"""
from __future__ import annotations

import json
import logging
import re

logger = logging.getLogger(__name__)

#: single-author tables: every row whose ``user_id`` is the member goes. The UI-action ledger is listed before its actions
#: (``action_id REFERENCES ui_actions``). ``person_*`` rows the member wrote go here; rows about their private contacts go in ``_people``.
OWNED = ("chat_feedback", "background_tasks", "ui_action_ledger", "ui_actions", "notes", "journal_entries", "reminders", "transactions",
         "voice_announcements", "openclaw_approvals", "openclaw_run_state", "memory_consolidation_state",
         "person_activities", "person_bucket_list", "person_gift_ideas", "person_important_dates", "person_relationships",
         "ambient_memory",
         # device links: the member's web-push endpoints and the panel rows they are signed in / verified on
         "push_subscriptions", "ui_panel_sessions",
         # voice and face embeddings (``speaker_profiles`` carries the adapted vector on the same row)
         "speaker_profiles", "face_profiles")
#: notes / journal entries of ANOTHER member that point at a deleted private contact (a plain ``REFERENCES people(id)``) keep the row
NULLED = ("notes", "journal_entries")
_CHUNK = 200


def _missing_table(exc: BaseException) -> bool:
    s = str(exc)
    return "no such table" in s or ("does not exist" in s and "relation" in s)


def _no_pool(exc: BaseException) -> bool:
    if isinstance(exc, RuntimeError) and re.match(r"(?:db[_ ])?pool not initialised", str(exc)):
        from db_pool import pool_ever_initialised

        return not pool_ever_initialised()
    return False


def _db():
    from db_compat import get_compat_db
    return get_compat_db()


class _Run:
    def __init__(self, db):
        self.db, self.removed = db, 0

    async def rows(self, sql: str, params: tuple) -> list:
        try:
            cur = await self.db.execute(sql, params)
            return list(await cur.fetchall())
        except Exception as exc:  # noqa: BLE001
            if _missing_table(exc):
                return []
            raise

    async def run(self, sql: str, params: tuple) -> None:
        try:
            cur = await self.db.execute(sql, params)
        except Exception as exc:  # noqa: BLE001
            if _missing_table(exc):
                return
            raise
        self.removed += max(int(getattr(cur, "rowcount", 0) or 0), 0)

    async def by_ids(self, sql_prefix: str, ids: list) -> None:
        """``<sql_prefix> IN (ids)`` in chunks (``sql_prefix`` ends with the column name)."""
        for at in range(0, len(ids), _CHUNK):
            part = ids[at:at + _CHUNK]
            await self.run(f"{sql_prefix} IN ({', '.join('?' * len(part))})", tuple(part))


def _turn_owner(metadata, session_owner) -> str:
    """Who a turn belongs to: the per-turn ``metadata.user_id`` when it names one (chat.py writes it), else the session owner."""
    meta = metadata
    if isinstance(meta, str):
        try:
            meta = json.loads(meta) if meta.strip().startswith("{") else {}
        except ValueError:
            meta = {}
    uid = str(meta.get("user_id") or "").strip() if isinstance(meta, dict) else ""
    return uid or str(session_owner or "").strip()


async def _transcript(r: _Run, uid: str) -> None:
    """A session the member owns where nobody else has a turn goes whole (turns and runs). In a session where another member has a turn,
    only the member's OWN turns go (and the runs the member started); the session row and the other member's turns stay, and so does the
    row's owner column (a hand-over would need attribution rules; the column is NOT NULL and a foreign key, so it is left as it is).
    In another member's session the member's own turns go too. A turn's member is ``metadata.user_id``, else its session's owner."""
    rows = await r.rows("SELECT cm.id, cm.session_id, cm.metadata, cs.user_id FROM chat_messages cm "
                        "JOIN chat_sessions cs ON cs.id = cm.session_id "
                        "WHERE cs.user_id = ? OR CAST(cm.metadata AS TEXT) LIKE ?", (uid, f"%{uid}%"))
    owned = [str(x[0]) for x in await r.rows("SELECT id FROM chat_sessions WHERE user_id = ?", (uid,))]
    others = {str(x[1]) for x in rows if _turn_owner(x[2], x[3]) not in ("", uid)}
    whole = [sid for sid in owned if sid not in others]
    mine = [str(x[0]) for x in rows if _turn_owner(x[2], x[3]) == uid and str(x[1]) not in set(whole)]
    # the runs the member started (openclaw_run_state is the link; it goes later with the OWNED rows), in any session
    started = sorted({str(x[0]) for x in await r.rows("SELECT id FROM openclaw_run_state WHERE user_id = ?", (uid,)) if x[0]})
    await r.by_ids("DELETE FROM chat_ag_ui_runs WHERE run_id", started)
    await r.by_ids("DELETE FROM chat_messages WHERE id", mine)
    await r.by_ids("DELETE FROM chat_ag_ui_runs WHERE session_id", whole)
    await r.by_ids("DELETE FROM chat_messages WHERE session_id", whole)
    await r.by_ids("DELETE FROM chat_sessions WHERE id", whole)


async def _lists(r: _Run, uid: str) -> None:
    """The member's PRIVATE lists and their items go; a family list keeps its items (they record no author); the member's
    assignments on any item are cleared."""
    mine = [str(x[0]) for x in await r.rows("SELECT id FROM lists WHERE user_id = ? AND COALESCE(visibility, 'family') <> 'family'", (uid,))]
    await r.by_ids("DELETE FROM list_items WHERE list_id", mine)
    await r.by_ids("DELETE FROM lists WHERE id", mine)
    await r.run("UPDATE list_items SET assigned_to = NULL WHERE assigned_to = ?", (uid,))


async def _people(r: _Run, uid: str) -> None:
    """The member's PRIVATE contacts go with every row about them; a family-visible contact stays (other members know them)."""
    mine = [str(x[0]) for x in await r.rows("SELECT id FROM people WHERE user_id = ? AND COALESCE(visibility, 'family') <> 'family'", (uid,))]
    for t in NULLED:
        for at in range(0, len(mine), _CHUNK):
            part = mine[at:at + _CHUNK]
            await r.run(f"UPDATE {t} SET person_id = NULL WHERE person_id IN ({', '.join('?' * len(part))})", tuple(part))
    for t in ("people_field_values", "person_activities", "person_bucket_list", "person_gift_ideas", "person_important_dates"):
        await r.by_ids(f"DELETE FROM {t} WHERE person_id", mine)
    await r.by_ids("DELETE FROM person_relationships WHERE person_a_id", mine)
    await r.by_ids("DELETE FROM person_relationships WHERE person_b_id", mine)
    await r.by_ids("DELETE FROM people WHERE id", mine)


async def _panel_voices(r: _Run, uid: str) -> None:
    clusters = [str(x[0]) for x in await r.rows("SELECT id FROM panel_voice_clusters WHERE user_id = ?", (uid,))]
    await r.by_ids("DELETE FROM panel_voice_samples WHERE cluster_id", clusters)
    await r.by_ids("DELETE FROM panel_voice_clusters WHERE id", clusters)


async def forget_user(user_id: str) -> int:
    """Erase every member-owned row the other erasers do not reach. Returns rows changed. RAISES on any failure but a missing table /
    no pool."""
    uid = str(user_id or "").strip()
    if not uid:
        return 0
    try:
        async with _db() as db:
            r = _Run(db)
            # queued / scheduled sends first: a reminder fire that finds its row gone skips; then the transcript (a session seeded from
            # a send), then single-author rows, then containers (lists before contacts)
            await r.run("DELETE FROM proactive_scheduled WHERE user_id = ?", (uid,))
            await r.run("DELETE FROM proactive_pending WHERE user_id = ?", (uid,))
            await _transcript(r, uid)
            await _lists(r, uid)
            await _people(r, uid)
            await _panel_voices(r, uid)
            # ambient recordings keyed only by a speaker profile of the member: before the profiles go
            profiles = [str(x[0]) for x in await r.rows("SELECT id FROM speaker_profiles WHERE user_id = ?", (uid,))]
            await r.by_ids("DELETE FROM ambient_memory WHERE speaker_id", profiles)
            for table in OWNED:
                await r.run(f"DELETE FROM {table} WHERE user_id = ?", (uid,))
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        if _no_pool(exc):
            return 0
        logger.error("member_owned_forget: member-owned stores NOT erased (%s)", type(exc).__name__)
        raise
    if r.removed:
        logger.info("member_owned_forget: removed or cleared %d row(s)", r.removed)
    return r.removed
