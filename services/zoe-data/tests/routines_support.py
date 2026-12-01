"""Shared fixture for the routines tests: SQLite with the REAL migration 0081, ``db_compat.get_compat_db`` pointed at it.

Synthetic members only (the repo is public): ``m-alex`` / ``m-sam`` are adults, ``m-riley`` a child; nobody real.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import db_compat
import memory_forgotten
import memory_tombstones
import routines_store as rs
import user_erase_gate
from db_pool import _Cursor, _ExecResult

SVC = Path(__file__).resolve().parents[1]
MIGRATION = SVC / "alembic" / "versions" / "0081_routines.py"
MIGRATION_GIVEN = SVC / "alembic" / "versions" / "0082_routines_given.py"
MIGRATION_CARERS = SVC / "alembic" / "versions" / "0083_carer_grants.py"
MIGRATION_CARER_PERMS = SVC / "alembic" / "versions" / "0084_care_roles.py"
ALEX, SAM, RILEY ="m-alex", "m-sam", "m-riley"
#: a fixed household morning (UTC household clock in these tests): Thursday 2026-11-12, 07:30
THU = datetime(2026, 11, 12, 7, 30, tzinfo=timezone.utc)
#: a synthetic ledger secret (tests only): the forget ledger is CONFIGURED in every routines test, over an in-memory backend
LEDGER_SALT = "routines-unit-test-ledger-secret-0123456789"


class Sqlite:
    """The store's connection in these tests. Outside a transaction each statement commits itself (as asyncpg autocommits); inside
    ``transaction()`` (what ``routines_store._txn`` opens, as production's ``AsyncpgCompat`` does) the statements are ONE real
    transaction, rolled back when the block raises, so a refusal raised after a write leaves nothing behind, as on Postgres. The
    advisory-lock statement runs as a no-op. A nested ``transaction()`` (two interleaved writers on this one connection) joins."""

    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.create_function("hashtextextended", 2, lambda text, seed: 0)
        self.conn.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        self._depth = 0

    def execute(self, sql, params=()):
        async def _run():
            await asyncio.sleep(0)
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    @contextlib.asynccontextmanager
    async def transaction(self):
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.conn.execute("BEGIN")
        self._depth = 1
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self._depth = 0
        self.conn.execute("COMMIT")

    async def commit(self):
        return None                     # as ``AsyncpgCompat.commit``: autocommit outside a transaction, the block commits inside

    def q(self, sql, params=()):
        return [tuple(r) for r in self.conn.execute(sql, params).fetchall()]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def migration():
    return _load(MIGRATION, "mig_0081")


def migrate(path: str, direction: str = "upgrade") -> None:
    """The REAL migrations, in chain order (0081 the four tables, 0082 ``routines.given``, 0083 ``carer_grants``, 0084 the care roles and permissions); a downgrade runs
    them in reverse."""
    mods = [migration(), _load(MIGRATION_GIVEN, "mig_0082"), _load(MIGRATION_CARERS, "mig_0083"), _load(MIGRATION_CARER_PERMS, "mig_0084")]
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        for mod in (mods if direction == "upgrade" else reversed(mods)):
            getattr(mod, direction)()
    engine.dispose()


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def store(monkeypatch, tmp_path):
    path = str(tmp_path / "zoe.db")
    migrate(path)
    db = Sqlite(path)

    @contextlib.asynccontextmanager
    async def fake_db():
        yield db

    monkeypatch.setattr(db_compat, "get_compat_db", fake_db)
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    monkeypatch.setattr(rs, "_now_utc", lambda: THU)
    memory_forgotten.set_backend(memory_forgotten.MemoryBackend())
    memory_tombstones.clear_all()
    getattr(rs, "reset_walks", lambda: None)()
    user_erase_gate.reset()
    yield db
    getattr(rs, "reset_walks", lambda: None)()
    user_erase_gate.reset()
    memory_tombstones.clear_all()
    memory_forgotten.set_backend(None)


def seed_day(db: "Sqlite", routine_id: str, subject: str, texts, *, day: str = "2026-11-12", actor=None) -> str:
    """A day copy with lines, written straight into BOTH day tables (this slice has no day writer; the forget tests must still prove
    both tables are erased)."""
    did = f"{routine_id}:{day}"
    db.conn.execute("INSERT INTO routine_days (id, routine_id, user_id, day, snapshot_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (did, routine_id, subject, day, "2026-11-12T00:00:00+00:00", "2026-11-12T00:00:00+00:00"))
    for i, text in enumerate(texts, 1):
        db.conn.execute("INSERT INTO routine_day_steps (id, day_id, step_id, origin, text, kind, position, state, actor_user_id, prompts, "
                        "created_at, updated_at) VALUES (?, ?, NULL, 'one_off', ?, 'check', ?, 'done', ?, 0, ?, ?)",
                        (f"{did}:{i}", did, text, i, actor, "2026-11-12T00:00:00+00:00", "2026-11-12T00:00:00+00:00"))
    db.conn.commit()
    return did
