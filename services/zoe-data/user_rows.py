"""The data-plane ``users`` row a member's rows point at (``reminders.user_id`` and a dozen tables FK to ``users.id``).

That row used to appear only on a member's first chat turn (``routers.chat._ensure_user_and_chat_session``), so a member who set
a reminder BEFORE ever chatting got a 500 (``reminders_user_id_fkey``). ``ensure_user_row`` is the one statement the chat path,
the people path and the pending-suggestion path already issue, in one place; it is idempotent (``ON CONFLICT DO NOTHING``) and
never overwrites an existing row's name or role.
"""
from __future__ import annotations


async def ensure_user_row(db, user_id: str) -> None:
    """Create the ``users`` row for ``user_id`` if it is missing. The caller owns the commit."""
    if not user_id:
        return
    await db.execute(
        "INSERT INTO users (id, name, role) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        (user_id, user_id, "member"),
    )


# -- removing a SYNTHETIC test user's row (the forget-synthetic route's last step; never a household path) -----------------------
import logging as _logging
import re as _re

_log = _logging.getLogger(__name__)
_IDENT = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: every (table, column) whose foreign key points at ``users``, read from the catalog at run time (nothing hard-coded)
PG_REFERENCES_SQL = ("SELECT cl.relname, a.attname FROM pg_constraint c "
                     "JOIN pg_class cl ON cl.oid = c.conrelid "
                     "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
                     "WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass")


def _is_postgres(db) -> bool:
    return type(db).__name__ == "AsyncpgCompat"


async def users_references(db) -> list[tuple[str, str]]:
    """``[(table, column)]`` of every foreign key to ``users`` in THIS database (Postgres ``pg_constraint``; SQLite
    ``pragma_foreign_key_list`` over every table). Order is stable (sorted)."""
    if _is_postgres(db):
        rows = await (await db.execute(PG_REFERENCES_SQL)).fetchall()
        refs = {(str(r[0]), str(r[1])) for r in rows}
    else:
        tables = [str(r[0]) for r in await (await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")).fetchall()]
        refs = set()
        for t in tables:
            if not _IDENT.match(t):
                refs.add((t, ""))                     # unreadable: an unusable reference keeps every row (fail closed)
                continue
            for fk in await (await db.execute(f'SELECT "table", "from" FROM pragma_foreign_key_list(\'{t}\')')).fetchall():
                if str(fk[0]).lower() == "users":
                    refs.add((t, str(fk[1])))
    return sorted(refs)


async def remove_unreferenced_user_row(db, user_id: str) -> dict:
    """Remove ``user_id``'s ``users`` row ONLY when no table references it: ONE ``DELETE ... WHERE id = ? AND NOT EXISTS (...)``
    over every reference the catalog names, so the references are re-read by the same statement that deletes. On Postgres inside
    a savepoint: a foreign-key violation (a reference written meanwhile) means "still referenced" and the row is kept. The CALLER
    has gated the id (the forget-synthetic route: a harness-minted synthetic id with no account). Returns counts only:
    ``{"removed": 0|1, "kept": 0|1}`` (both 0 when there was no row). Logs table names at debug only, never an id or a row."""
    refs = await users_references(db)
    if any(not (_IDENT.match(t) and _IDENT.match(c)) for t, c in refs):
        present = await (await db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,))).fetchone()
        return {"removed": 0, "kept": 1 if present else 0}
    _log.debug("users row removal: checking %d referencing tables (%s)", len(refs), ", ".join(sorted({t for t, _c in refs})))
    where = "".join(f' AND NOT EXISTS (SELECT 1 FROM "{t}" WHERE "{c}" = ?)' for t, c in refs)
    sql = "DELETE FROM users WHERE id = ?" + where
    params = (user_id,) * (1 + len(refs))
    removed = 0
    if _is_postgres(db):
        import asyncpg

        try:
            async with db.transaction():
                cur = await db.execute(sql, params)
                removed = int(getattr(cur, "rowcount", 0) or 0)
        except asyncpg.exceptions.ForeignKeyViolationError:
            removed = 0                               # referenced by a row written meanwhile: keep
    else:
        cur = await db.execute(sql, params)
        removed = int(getattr(cur, "rowcount", 0) or 0)
        await db.commit()
    if removed:
        return {"removed": 1, "kept": 0}
    present = await (await db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,))).fetchone()
    return {"removed": 0, "kept": 1 if present else 0}
