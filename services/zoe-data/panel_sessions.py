"""The one reader of WHO is signed in at a panel (``ui_panel_sessions``) for the voice path. Two named entry points.

* ``own_row(db, panel_id, user_id)`` - "this user's own row": the panel's sign-in row ONLY if it is ``user_id``'s (keyed in the
  query, so nothing about another member's sign-in is read). For any question of the form "is the fresh sign-in here X's?".
* ``unplaced_fallback_row(db, panel_id)`` - "the unplaced-voice fallback": whoever's row it is (unkeyed). Only for a turn whose
  own voice names nobody, decided in exactly one place (``routers.voice_tts._resolve_recent_panel_session_user``, reached
  from ``voice_command``'s single unplaced read), plus the non-voice lanes that legitimately ask who is signed in at a panel
  (the wake prewarm guess, the LiveKit device-token lane, a device-token enrolment target). The callers are pinned by
  ``tests/test_panel_session_reads_scan.py``.

Freshness (the idle-logout window) stays with the caller: these return the raw ``(user_id, last_seen_at)`` row or None. A
delivery from a voice turn never asks either: it is addressed to the turn's own settled identity (``routers.voice_tts``).
"""
from __future__ import annotations

from typing import Any, Optional

_OWN_ROW_SQL = (
    "SELECT user_id, last_seen_at FROM ui_panel_sessions WHERE panel_id = ? AND user_id = ? "
    "ORDER BY last_seen_at DESC LIMIT 1"
)
_UNPLACED_FALLBACK_SQL = (
    "SELECT user_id, last_seen_at FROM ui_panel_sessions WHERE panel_id = ? ORDER BY last_seen_at DESC LIMIT 1"
)


async def own_row(db: Any, panel_id: str, user_id: str) -> Optional[Any]:
    """The panel's sign-in row if it is ``user_id``'s own, else None. Never reads another member's row."""
    if not panel_id or not user_id:
        return None
    cur = await db.execute(_OWN_ROW_SQL, (panel_id, user_id))
    return await cur.fetchone()


async def unplaced_fallback_row(db: Any, panel_id: str) -> Optional[Any]:
    """Whoever's sign-in row the panel has (unkeyed) - the unplaced-voice fallback and the listed non-voice lanes only."""
    if not panel_id:
        return None
    cur = await db.execute(_UNPLACED_FALLBACK_SQL, (panel_id,))
    return await cur.fetchone()
