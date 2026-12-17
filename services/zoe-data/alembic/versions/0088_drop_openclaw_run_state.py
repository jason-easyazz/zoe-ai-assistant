"""0088 - drop ``openclaw_run_state``: a copy of each chat request's words that no forget reached.

Every chat turn wrote the person's request text (and Zoe's reply) into this table, a leftover of the retired
OpenClaw lane, and ``POST /api/chat/runs/{session}/resume`` handed the request back so the chat page could send it
again. Neither forget path reached it (``forget_reach.py`` ledgered it as a gap), which broke the owner rule that
forgotten means forever. The writes and the ``/api/chat/runs/*`` routes are removed in the same change; this
migration removes the stored rows.

APPLYING IT DELETES THE STORED REQUEST AND REPLY TEXT. That is the point, so there is deliberately NO backup table
(``0028``'s copy-before-drop would keep exactly the words this exists to remove). The chat transcript itself lives in
``chat_messages`` and is untouched. The nightly Postgres dumps still hold the old rows until they age out
(``forget_reach.BACKUP_MAX_AGE_DAYS``).

The downgrade recreates the empty table with ``0001``'s shape (nothing writes it any more); the rows do not come back.

Guarded (``IF EXISTS`` / ``IF NOT EXISTS``), so a rerun is a no-op, and nothing inspects the live bind, so
``alembic upgrade head --sql`` renders it. CHAIN: 0088, on 0087 (``0087_reminder_schedule_pending``, main's head when this was built);
whichever open migration lands second re-parents at landing.
"""

from __future__ import annotations

from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_openclaw_run_state_session")
    op.execute("DROP TABLE IF EXISTS openclaw_run_state")


def downgrade() -> None:
    # 0001's default is Postgres text; a SQLite lab/test database takes the portable spelling.
    now = "NOW()::TEXT" if op.get_bind().dialect.name == "postgresql" else "CURRENT_TIMESTAMP"
    op.execute(f"""
CREATE TABLE IF NOT EXISTS openclaw_run_state (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL DEFAULT 'running',
    request_text TEXT,
    response_text TEXT,
    metadata TEXT,
    started_at TEXT NOT NULL DEFAULT {now},
    finished_at TEXT
)
""")
    op.execute("CREATE INDEX IF NOT EXISTS idx_openclaw_run_state_session ON openclaw_run_state(session_id)")
