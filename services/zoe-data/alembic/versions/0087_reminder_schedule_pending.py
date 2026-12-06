"""0087 - reminders: a durable "still owed a schedule" marker, so a create interrupted before its job existed is recovered.

``reminders.schedule_pending`` (INTEGER NOT NULL, DEFAULT 1 for NEW rows): every reminder insert therefore carries it, in the same
statement and transaction as the row, without any writer having to remember (``create_reminder_record``'s INSERT is unchanged), and ``proactive.triggers.reminders.schedule_reminder`` clears it in
the same transaction as the first ``proactive_scheduled`` row. A live one-off that is past due and still carries it is one the
process died on between the two; the scan recovers ONLY those. Every EXISTING row is set to 0 here, so a reminder created before this change is
never newly fired or noticed.

Guarded (``IF NOT EXISTS`` on PostgreSQL, a column probe on SQLite), so a rerun is a no-op. CHAIN: 0087, on 0086. The downgrade drops
the column (interrupted creates are no longer recovered; the reminders stay).
"""

from __future__ import annotations

from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None


def _has_column(bind) -> bool:
    return "schedule_pending" in {r[1] for r in bind.exec_driver_sql("PRAGMA table_info(reminders)").fetchall()}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS schedule_pending INTEGER NOT NULL DEFAULT 0")   # existing rows: 0
        op.execute("ALTER TABLE reminders ALTER COLUMN schedule_pending SET DEFAULT 1")                      # new rows: owed
    elif not _has_column(bind):                       # SQLite cannot change a default: add with 1, then clear what already exists
        op.execute("ALTER TABLE reminders ADD COLUMN schedule_pending INTEGER NOT NULL DEFAULT 1")
        op.execute("UPDATE reminders SET schedule_pending = 0")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE reminders DROP COLUMN IF EXISTS schedule_pending")
    elif _has_column(bind):
        with op.batch_alter_table("reminders") as batch:
            batch.drop_column("schedule_pending")
