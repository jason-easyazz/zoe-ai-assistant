"""0082 - a named guest's recognition can end (``named_guests.py``; flag ``ZOE_NAMED_GUEST_EXPIRY``, default off).

  * ``learned_voiceprints.guest_expires_at`` TEXT NULL - for a panel print (``channel='panel'``, a named guest): the ISO-UTC
    moment Zoe stops recognising that guest. NULL = forever (recognised until removed). Unused for pendant prints.

Why a NEW column and not the table's own ``expires_at``: that one is Omi's DELETION date (``omi_voices.sweep`` deletes prints past it
whenever a voiceprint expiry is configured, on every channel), and an expired guest must never be deleted - only no longer matched.

Every existing row gets NULL, so every guest enrolled before this migration stays forever until an adult chooses otherwise. Nothing
is backfilled. Postgres: ``ADD COLUMN IF NOT EXISTS`` (no live-bind inspection, so the offline render works); SQLite (labs / unit
tests) checks the column first. Idempotent. The downgrade drops the column (the end dates are lost: every guest is forever again).

CHAIN: 0082, on 0081 (``0081_routines``, main's head when this was built); whichever open migration lands second re-parents.
"""

from __future__ import annotations

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

TABLE, COLUMN = "learned_voiceprints", "guest_expires_at"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {COLUMN} TEXT")
        return
    import sqlalchemy as sa

    insp = sa.inspect(bind)
    if not insp.has_table(TABLE):
        return                      # a bare lab database without 0053 has no prints to date
    if COLUMN not in {c["name"] for c in insp.get_columns(TABLE)}:
        op.execute(f"ALTER TABLE {TABLE} ADD COLUMN {COLUMN} TEXT")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"ALTER TABLE {TABLE} DROP COLUMN IF EXISTS {COLUMN}")
        return
    import sqlalchemy as sa

    insp = sa.inspect(bind)
    if insp.has_table(TABLE) and COLUMN in {c["name"] for c in insp.get_columns(TABLE)}:
        op.execute(f"ALTER TABLE {TABLE} DROP COLUMN {COLUMN}")
