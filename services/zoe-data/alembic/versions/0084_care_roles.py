"""0084 - relationship roles and their permissions: who is whose carer, parent or guardian, and what each may do, chosen by an
admin per pair (owner, 2026-12-01: "a permissions section with the ability to set a carer, parent or guardian") (owner decisions 2026-12-01: "It should just be
based off permissions in settings"; "if someone is setup as a carer, they should be able to see all routines ... has dad taken
his medication or is dad up yet"). Writer and only reader ``routines_store.py``.

FIVE columns on ``carer_grants`` (a grant = person, role, cared-for, permissions):

  * ``role``          (DEFAULT 'carer') - carer | parent | guardian. An existing grant is a carer's.

and four yes/no integers (no words). Their column defaults are the CARER template, so every existing grant keeps exactly what it
allowed before; a new grant starts from its role's template (``routines_store.ROLE_DEFAULTS``: a parent or guardian, all four):

  * ``see_routines``  (DEFAULT 1) - the carer sees all of the cared-for person's routines and today's status, read only.
  * ``see_medicine``  (DEFAULT 1) - ... medicine lines and their status included.
  * ``tick_ordinary`` (DEFAULT 1) - the carer ticks an ordinary line for them.
  * ``tick_medicine`` (DEFAULT 0) - the carer ticks a medicine line for them (off unless an admin turns it on: the owner's
                                    medicine question stays the admin's choice per carer).

FORGET. Out of scope (``forget_reach``): yes/no only, on a table of ids and times.

Guarded (each column added only if missing), so a rerun is a no-op. CHAIN: 0084, on 0083. The downgrade drops the five columns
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
    if pg:
        op.execute("ALTER TABLE carer_grants ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'carer'")
    elif "role" not in have:
        op.execute("ALTER TABLE carer_grants ADD COLUMN role TEXT NOT NULL DEFAULT 'carer'")
    for name, default in COLUMNS:
        if pg:
            op.execute(f"ALTER TABLE carer_grants ADD COLUMN IF NOT EXISTS {name} INTEGER NOT NULL DEFAULT {default}")
        elif name not in have:
            op.execute(f"ALTER TABLE carer_grants ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for name in ("role", *(c for c, _ in COLUMNS)):
            op.execute(f"ALTER TABLE carer_grants DROP COLUMN IF EXISTS {name}")
