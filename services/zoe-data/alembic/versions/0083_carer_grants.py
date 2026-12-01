"""0083 - carer grants: "this person is cared for by these people" (owner decision 2026-11-30; design
``docs/architecture/routines-usable-design.md``, slice D; writer ``routines_store.py``, the only reader today).

ONE table, ids and times only (no words):

  * ``carer_grants`` - ``user_id`` = the member who is cared for (the SUBJECT, as ``routines.user_id``); ``carer_kind`` = member | guest;
                       ``carer_ref`` = the carer: a member's user id, or ``person:<people id>`` for a NAMED GUEST Zoe recognises by
                       voice (``named_guests``; never an unknown voice); ``granted_by`` = the admin who set it (NULL once that admin
                       is erased: the grant stays, it says nothing about them); ``expires_at`` = NULL (until revoked) or an ISO
                       time after which the grant is void by itself (the time-limited hand-over is DEFERRED; the column is here so
                       it needs no redesign).

FORGET. Reached by the member erase (``routines_store.forget_user``, in its own transaction: a grant FOR or BY the member goes;
their id as granter is blanked) and by the named-guest erase (``routines_store.forget_guest_refs``, called from ``named_guest_memory.erase_people``).

Guarded (``IF NOT EXISTS``), so a rerun is a no-op. CHAIN: 0083, on 0082. The downgrade drops the table (the grants are lost).
"""

from __future__ import annotations

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS carer_grants (
           id TEXT PRIMARY KEY,
           user_id TEXT NOT NULL,
           carer_kind TEXT NOT NULL,
           carer_ref TEXT NOT NULL,
           granted_by TEXT,
           created_at TEXT NOT NULL,
           expires_at TEXT
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_carer_grants_user_id ON carer_grants (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_carer_grants_carer_ref ON carer_grants (carer_ref)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS carer_grants")
