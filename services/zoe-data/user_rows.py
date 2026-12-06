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
