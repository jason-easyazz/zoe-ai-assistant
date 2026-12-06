"""0083 - carer grants: "this person is cared for by these people" (owner decision 2026-11-30; design
``docs/architecture/routines-usable-design.md``, slice D; writer ``routines_store.py``, the only reader today).

ONE table, ids and times only (no words), and ONE column:

  * ``carer_grants`` - ``user_id`` = the member who is cared for (the SUBJECT, as ``routines.user_id``); ``carer_kind`` = member | guest;
                       ``carer_ref`` = the carer: a member's user id, or ``person:<people id>`` for a NAMED GUEST Zoe recognises by
                       voice (``named_guests``; never an unknown voice); ``granted_by`` = the admin who set it (NULL once that admin
                       is erased: the grant stays, it says nothing about them); ``expires_at`` = NULL (until revoked) or an ISO
                       time after which the grant is void by itself (the time-limited hand-over is DEFERRED; the column is here so
                       it needs no redesign).

  * ``routine_steps.by_adult`` (INTEGER NOT NULL DEFAULT 0) - 1 when an ADULT added the step to a routine whose subject is not
                       them (``routines_store.add_step_managed``). A role yes/no, never who (as ``routines.given``): the owner's rule
                       "a child may add to a routine a parent made, but not take a parent's steps away or change them" holds for it
                       on a child's own routine too, and survives the adult's erase. Main's writers leave it 0.

FORGET. Out of scope (``forget_reach``): ids and times only, no words. Deleting a person never writes here (owner, 2026-12-01:
deleting someone does not rewrite routine history); a deleted carer's leftover grant is INERT ON READ
(``routines_store._carer_still_known``: a member still on the roster, a named guest whose person is still kept).

Guarded (``IF NOT EXISTS``), so a rerun is a no-op. CHAIN: 0083, on 0082. The downgrade drops the table and the column (the grants and the yes/no are lost).
"""

from __future__ import annotations

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None


def _has_by_adult(bind) -> bool:
    return "by_adult" in {r[1] for r in bind.exec_driver_sql("PRAGMA table_info(routine_steps)").fetchall()}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE routine_steps ADD COLUMN IF NOT EXISTS by_adult INTEGER NOT NULL DEFAULT 0")
    elif not _has_by_adult(bind):
        op.execute("ALTER TABLE routine_steps ADD COLUMN by_adult INTEGER NOT NULL DEFAULT 0")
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
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE routine_steps DROP COLUMN IF EXISTS by_adult")
    elif _has_by_adult(bind):
        op.execute("ALTER TABLE routine_steps DROP COLUMN by_adult")
