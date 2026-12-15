"""0082 - routines: a stored ``given`` flag, so "an adult set this routine up for its subject" survives the creator's erasure.

``routines.given`` (INTEGER NOT NULL DEFAULT 0): 1 when the routine was made for its subject by someone else (``created_by`` was not
the subject when it was created), 0 when the subject made it for themself. ``routine_door.change`` reads it to ask the kernel
``routine.edit_given`` (a child may not change a routine set up for them) instead of ``routine.edit``.

WHY NOT ``created_by``. The member erase (``routines_store.forget_user``) REPLACES an erased creator's id on other members' routines
with the subject's id, so the erased adult's identity is not kept ("forgotten means forever"). Reading "given" as
``created_by != user_id`` then flips to false the moment the adult is erased, and the child could change what the rule says they may
not. The flag records only a yes/no, never who, and the erase rewrite leaves it alone.

BACKFILL. Existing rows get ``given = 1`` where ``created_by <> user_id``. A row whose creator was ALREADY erased before this
revision ran was rewritten to ``created_by = user_id`` and so cannot be told from a routine the subject made: it stays ``given = 0``
(the information was erased by design and cannot be recovered). ``ZOE_ROUTINES`` is off live and holds no household data yet.
The backfill only ever SETS 1 (``AND given = 0``), so a rerun never clears a flag the erase rewrite has since made unrecoverable.

Guarded like 0079 (``IF NOT EXISTS`` on PostgreSQL, a column probe on SQLite), so a rerun is a no-op. CHAIN: 0082, on 0081 (main's
head when this was built); whichever open migration lands second re-parents at landing. The downgrade drops the column (the flags
are lost; ``created_by`` is still there for the rows not yet erased).
"""

from __future__ import annotations

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None


def _has_column(bind) -> bool:
    return "given" in {r[1] for r in bind.exec_driver_sql("PRAGMA table_info(routines)").fetchall()}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE routines ADD COLUMN IF NOT EXISTS given INTEGER NOT NULL DEFAULT 0")
    elif not _has_column(bind):
        op.execute("ALTER TABLE routines ADD COLUMN given INTEGER NOT NULL DEFAULT 0")
    op.execute("UPDATE routines SET given = 1 WHERE created_by <> user_id AND given = 0")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE routines DROP COLUMN IF EXISTS given")
    elif _has_column(bind):
        op.execute("ALTER TABLE routines DROP COLUMN given")
