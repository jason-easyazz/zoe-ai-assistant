"""0083 - carer grants: "this person is cared for by these people" (owner decision 2026-11-30; design
``docs/architecture/routines-usable-design.md``, slice D; writer ``routines_store.py``, the only reader today), and who wrote
words into SOMEONE ELSE's routine.

TWO tables, ids and times only (no words):

  * ``carer_grants`` - ``user_id`` = the member who is cared for (the SUBJECT, as ``routines.user_id``); ``carer_kind`` = member | guest;
                       ``carer_ref`` = the carer: a member's user id, or ``person:<people id>`` for a NAMED GUEST Zoe recognises by
                       voice (``named_guests``; never an unknown voice); ``granted_by`` = the admin who set it (NULL once that admin
                       is erased: the grant stays, it says nothing about them); ``expires_at`` = NULL (until revoked) or an ISO
                       time after which the grant is void by itself (the time-limited hand-over is DEFERRED; the column is here so
                       it needs no redesign).

  * ``routine_contributions`` - ``user_id`` = a member who wrote words into another member's PERSONAL routine through the managing
                       paths: a step they added (``step_id``) or a name they gave it (``step_id`` NULL). A routine they SET UP for
                       someone else is known by ``routines.created_by`` and needs no row.

FORGET. ``routine_contributions`` and what it points at: the member erase (``routines_store.forget_contributions``, run BEFORE
``forget_user``) deletes every routine the member set up or named for someone else, whole, and every step they added to one, with
its day lines; their words never stay readable after them. Reached by the member erase (``routines_store.forget_user``: a grant FOR or BY the member goes; their id as granter is
blanked) and by the named-guest erase (``routines_store.forget_guest_refs``, called from ``named_guest_memory.erase_people``).

Guarded (``IF NOT EXISTS``), so a rerun is a no-op. CHAIN: 0083, on 0082. The downgrade drops both tables (the grants and the record of who wrote what are lost).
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
    op.execute(
        """CREATE TABLE IF NOT EXISTS routine_contributions (
           id TEXT PRIMARY KEY,
           user_id TEXT NOT NULL,
           routine_id TEXT NOT NULL,
           step_id TEXT,
           created_at TEXT NOT NULL
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_routine_contributions_user_id ON routine_contributions (user_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS routine_contributions")
    op.execute("DROP TABLE IF EXISTS carer_grants")
