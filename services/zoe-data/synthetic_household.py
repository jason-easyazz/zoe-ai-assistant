"""A made-up TEST user's own household rows, hard-deleted by ``POST /api/memories/users/{id}/forget-synthetic``.

Test teardown, NOT a household forget: a real member's forget never calls this, and ``purge`` refuses any id that
``user_filters.synthetic_forget_refusal`` refuses, whoever calls it.

A row goes only when it is BOTH the id's own AND still private (``visibility = 'personal'``, a positive match): its lists, the items
on them, its notes and its reminders, soft-deleted ones included, plus the sends queued for those reminders. Kept, and counted in
``left``: a list, note or reminder of its own that is shared with the household, an item given to somebody else (and the list that
holds it), and an item on another person's list that is given to this id. An item it ADDED to another person's list carries no author,
so it cannot be recognised: it is neither touched nor counted here (labs/zoe-test counts every household row instead, and halts).

Table names are interpolated from the constants below, as every eraser here does (``member_derived_forget``).
"""
from __future__ import annotations

import contextlib

from user_filters import synthetic_forget_refusal
from user_rows import _is_postgres

LISTS, ITEMS, NOTES, REMINDERS = "lists", "list_items", "notes", "reminders"
SENDS = ("proactive_pending", "proactive_scheduled")       # queued from the id's reminders; they also hold its ``users`` row
_PRIVATE = "user_id = ? AND visibility = 'personal'"
_OWN_LISTS = f"SELECT id FROM {LISTS} WHERE user_id = ?"


@contextlib.asynccontextmanager
async def _transaction(db):
    """All of it or none of it, on Postgres (the pool autocommits) and on SQLite."""
    if _is_postgres(db):
        async with db.transaction():
            yield
        return
    try:
        yield
    except BaseException:
        await db.rollback()
        raise
    await db.commit()


async def _count(db, sql: str, params: tuple) -> int:
    return int((await (await db.execute(sql, params)).fetchone())[0])


async def _cancel_jobs(db, user_id: str) -> None:
    """The scheduler's jobs for the private reminders about to go, on THIS connection. They are not in the transaction; a job
    that outlives its row delivers nothing (the send claims its row first)."""
    from proactive.triggers.reminders import cancel_reminder_jobs, on_connection

    rows = await (await db.execute(f"SELECT id FROM {REMINDERS} WHERE {_PRIVATE}", (user_id,))).fetchall()
    with on_connection(db):
        for row in rows:
            await cancel_reminder_jobs(row[0])


async def purge(db, user_id: str) -> dict:
    """``{"removed": n, "left": m}``, counts only. ``removed``: lists, items, notes and reminders deleted by this call. ``left``: rows
    of those tables and ``SENDS`` that are still this id's. A second call removes 0. Raises (and deletes nothing) on any failure."""
    refusal = synthetic_forget_refusal(user_id)
    if refusal:
        raise ValueError(f"not a made-up test user: {refusal}")
    await _cancel_jobs(db, user_id)
    me = (user_id,)
    removed = 0
    async with _transaction(db):
        if _is_postgres(db):       # no item can land on, and nobody can share, a list between the two deletes below
            await db.execute(f"SELECT id FROM {LISTS} WHERE {_PRIVATE} FOR UPDATE", me)
        for sql, params in (
            (f"DELETE FROM {ITEMS} WHERE list_id IN (SELECT id FROM {LISTS} WHERE {_PRIVATE}) "
             "AND (assigned_to IS NULL OR assigned_to = ?)", me * 2),
            (f"DELETE FROM {LISTS} WHERE {_PRIVATE} AND NOT EXISTS (SELECT 1 FROM {ITEMS} i WHERE i.list_id = {LISTS}.id)", me),
            (f"DELETE FROM {NOTES} WHERE {_PRIVATE}", me),
            (f"DELETE FROM {REMINDERS} WHERE {_PRIVATE}", me),
        ):
            removed += int((await db.execute(sql, params)).rowcount or 0)
        for table in SENDS:        # never the send of a reminder that stays
            await db.execute(f"DELETE FROM {table} WHERE user_id = ? AND NOT EXISTS "
                             f"(SELECT 1 FROM {REMINDERS} r WHERE r.id = {table}.item_id)", me)
        left = await _count(db, f"SELECT COUNT(*) FROM {ITEMS} WHERE assigned_to = ? OR list_id IN ({_OWN_LISTS})", me * 2)
        for table in (LISTS, NOTES, REMINDERS, *SENDS):
            left += await _count(db, f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", me)
    return {"removed": removed, "left": left}
