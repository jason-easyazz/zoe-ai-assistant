"""0084 - carer permissions: what each carer may do, chosen by an admin per grant (owner decisions 2026-12-01: "It should just be
based off permissions in settings"; "if someone is setup as a carer, they should be able to see all routines ... has dad taken
his medication or is dad up yet"). Writer and only reader ``routines_store.py``.

FOUR columns on ``carer_grants``, yes/no integers (no words); their defaults ARE the default template, so every existing grant
keeps exactly what it allowed before:

  * ``see_routines``  (DEFAULT 1) - the carer sees all of the cared-for person's routines and today's status, read only.
  * ``see_medicine``  (DEFAULT 1) - ... medicine lines and their status included.
  * ``tick_ordinary`` (DEFAULT 1) - the carer ticks an ordinary line for them.
  * ``tick_medicine`` (DEFAULT 0) - the carer ticks a medicine line for them (off unless an admin turns it on: the owner's
                                    medicine question stays the admin's choice per carer).

FORGET. Out of scope (``forget_reach``): yes/no only, on a table of ids and times.

Guarded (each column added only if missing), so a rerun is a no-op. CHAIN: 0084, on 0083. The downgrade drops the four columns
(Postgres; SQLite keeps them, unused, as 0083 keeps nothing else it cannot drop cleanly).
"""

from __future__ import annotations

from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None

COLUMNS = (("see_routines", 1), ("see_medicine", 1), ("tick_ordinary", 1), ("tick_medicine", 0))


def _have(bind) -> set:
    return {r[1] for r in bind.exec_driver_sql("PRAGMA table_info(carer_grants)").fetchall()}


def upgrade() -> None:
    bind = op.get_bind()
    pg = bind.dialect.name == "postgresql"
    have = set() if pg else _have(bind)
    for name, default in COLUMNS:
        if pg:
            op.execute(f"ALTER TABLE carer_grants ADD COLUMN IF NOT EXISTS {name} INTEGER NOT NULL DEFAULT {default}")
        elif name not in have:
            op.execute(f"ALTER TABLE carer_grants ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for name, _ in COLUMNS:
            op.execute(f"ALTER TABLE carer_grants DROP COLUMN IF EXISTS {name}")
