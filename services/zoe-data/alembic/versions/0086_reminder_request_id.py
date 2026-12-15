"""0086 - reminders: a caller's request id, so a retried create returns the first reminder instead of making a second.

``reminders.request_fp`` (TEXT, NULL) holds a hash of the RAW submitted fields of that create, so a repeat is judged by what the caller
SENT (never by dates re-resolved against a later clock) and a different request under the same id is refused.

``reminders.request_id`` (TEXT, NULL): the token a client or the brain sends with a create (issue #2819, "request id on writes,
reminders first"). A PARTIAL UNIQUE index on ``(user_id, request_id) WHERE request_id IS NOT NULL`` makes "this member already made
a reminder for this request" a fact the database enforces: ``reminder_service.create_reminder_record`` inserts with
``ON CONFLICT DO NOTHING`` and, on a conflict, returns the existing row. Every existing row and every create without a request id
keeps NULL, which the index ignores, so nothing about today's behaviour changes.

Guarded (``IF NOT EXISTS`` on PostgreSQL, a column probe on SQLite), so a rerun is a no-op. CHAIN: 0086, on 0085 (main's head when
this was built). The downgrade drops the index and the column (retries are no longer deduplicated; the reminders stay).
"""

from __future__ import annotations

from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None

_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS uq_reminders_user_request ON reminders (user_id, request_id) WHERE request_id IS NOT NULL"


def _has_column(bind) -> bool:
    return "request_id" in {r[1] for r in bind.exec_driver_sql("PRAGMA table_info(reminders)").fetchall()}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS request_id TEXT")
        op.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS request_fp TEXT")
    elif not _has_column(bind):
        op.execute("ALTER TABLE reminders ADD COLUMN request_id TEXT")
        op.execute("ALTER TABLE reminders ADD COLUMN request_fp TEXT")
    op.execute(_INDEX)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_reminders_user_request")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE reminders DROP COLUMN IF EXISTS request_id")
        op.execute("ALTER TABLE reminders DROP COLUMN IF EXISTS request_fp")
    elif _has_column(bind):
        with op.batch_alter_table("reminders") as batch:
            batch.drop_column("request_id")
            batch.drop_column("request_fp")
