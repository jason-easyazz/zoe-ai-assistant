"""The simulated household's database: a real in-memory SQLite store behind the same handle production code gets from
``db_pool.get_db_ctx`` (the ``AsyncpgCompat`` shape: ``execute`` awaitable AND async-context-manager, ``fetch`` / ``fetchrow`` /
``fetchval``, ``transaction()``, rows readable by name and by position).

Not a test module. The tables are the REAL ones: EVERY Alembic migration's ``upgrade()`` is run, in order, against SQLite
once per process (Postgres spellings translated; a statement SQLite cannot run is skipped and named in ``SCHEMA_SKIPPED``),
and each household gets a copy of that schema. So a renamed column breaks the harness instead of drifting from it. At run
time the same translation applies (``$1`` -> ``?1``, ``::text`` casts, ``ILIKE``, ``NOW()`` on the household clock, advisory
locks); anything it does not cover RAISES, as Postgres would on bad SQL, and is kept in ``Store.errors`` so a scenario can
never pass because the harness quietly swallowed a write (``violations()`` reports it).
"""
from __future__ import annotations

import contextlib
import functools
import importlib.util
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable

from db_pool import _Cursor, _ExecResult

SVC = Path(__file__).resolve().parents[2]
VERSIONS = SVC / "alembic" / "versions"

#: tables the household needs; building the schema fails loudly if a migration stops creating one
REQUIRED = ("users", "events", "lists", "list_items", "reminders", "chat_sessions", "chat_messages", "people", "proactive_pending",
            "proactive_scheduled", "panels", "notifications", "member_modes", "ui_panel_sessions", "panel_auth_challenges")
#: tables zoe-data reads that no zoe-data migration creates (the account record lives in zoe-auth's schema)
EXTRA = (
    "CREATE TABLE IF NOT EXISTS auth_users (user_id TEXT PRIMARY KEY, username TEXT, role TEXT NOT NULL, settings TEXT DEFAULT '{}')",
)
#: what a "nothing else changed" snapshot covers: every row of these tables
SNAPSHOT_TABLES = ("users", "events", "lists", "list_items", "reminders", "notes", "people", "proactive_pending",
                   "proactive_scheduled", "notifications")
#: statements the migrations hold that SQLite could not run (filled once per process; a harness fact, not a test result)
SCHEMA_SKIPPED: list = []


def _split(sql: str) -> list[str]:
    """Statements of one ``op.execute`` text, split on ``;`` outside quotes (SQLite runs one statement per call)."""
    parts, buf, quote = [], [], None
    for ch in sql:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ";":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


class _TolerantOp:
    """``alembic.op`` for SQLite: raw SQL translated and run statement by statement, every other operation delegated; anything
    SQLite cannot do is skipped and recorded (Postgres-only indexes, ``ALTER COLUMN``, ``DO $$`` blocks, data fixes)."""

    def __init__(self, real, conn, where: str) -> None:
        self._real, self._conn, self._where = real, conn, where

    def execute(self, sql, *_a, **_k):
        text = getattr(sql, "text", None) or str(sql)
        stmts = []
        for stmt in _split(text):
            m = re.match(r"(?is)^\s*ALTER\s+TABLE\s+(\w+)\s+(ADD\s+COLUMN.+)$", stmt)
            if m and re.search(r"(?i),\s*ADD\s+COLUMN", m.group(2)):      # SQLite adds one column per statement
                stmts += [f"ALTER TABLE {m.group(1)} {part.strip()}" for part in re.split(r"(?i),\s*(?=ADD\s+COLUMN)", m.group(2))]
            else:
                stmts.append(stmt)
        for stmt in stmts:
            lite = to_sqlite(_ddl_for_sqlite(stmt))
            try:
                self._conn.exec_driver_sql(lite)
            except Exception as exc:  # noqa: BLE001 - recorded: a Postgres-only statement
                SCHEMA_SKIPPED.append((self._where, " ".join(stmt.split())[:120], type(exc).__name__))

    def __getattr__(self, name):
        fn = getattr(self._real, name)
        if not callable(fn) or name in ("get_bind", "get_context", "f", "inline_literal"):
            return fn

        def tolerant(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as exc:  # noqa: BLE001
                SCHEMA_SKIPPED.append((self._where, f"op.{name}", type(exc).__name__))
                return None
        return tolerant


@functools.lru_cache(maxsize=1)
def _template() -> sqlite3.Connection:
    """The whole migrated schema, built once per process."""
    import sqlalchemy as sa
    from alembic import op as real_op
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.pool import StaticPool

    raw = sqlite3.connect(":memory:", check_same_thread=False)
    _functions(raw, lambda: "2026-01-01 00:00:00")
    engine = sa.create_engine("sqlite://", creator=lambda: raw, poolclass=StaticPool)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        for path in sorted(VERSIONS.glob("[0-9][0-9][0-9][0-9]_*.py")):
            spec = importlib.util.spec_from_file_location(f"sim_mig_{path.stem}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.op = _TolerantOp(real_op, conn, path.stem)
            try:
                mod.upgrade()
            except Exception as exc:  # noqa: BLE001 - the rest of that migration is a Postgres data step
                SCHEMA_SKIPPED.append((path.stem, "upgrade() stopped", type(exc).__name__))
    for stmt in EXTRA:
        raw.execute(stmt)
    # a row's DEFAULT CURRENT_TIMESTAMP is the real clock (SQLite allows nothing else in a DEFAULT): move it to the household's
    for (table,) in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
        for col in (r[1] for r in raw.execute(f"PRAGMA table_info({table})") if r[4] and "CURRENT_TIMESTAMP" in str(r[4]).upper()):
            raw.execute(f"CREATE TRIGGER sim_clock_{table}_{col} AFTER INSERT ON {table} WHEN NEW.{col} = CURRENT_TIMESTAMP "
                        f"BEGIN UPDATE {table} SET {col} = NOW() WHERE rowid = NEW.rowid; END")
    raw.commit()
    have = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    missing = set(REQUIRED) - have
    assert not missing, (f"the migrations no longer create {sorted(missing)} in the simulated store: update sim_store "
                         f"(first statements SQLite refused: {SCHEMA_SKIPPED[:12]})")
    return raw


def _functions(conn: sqlite3.Connection, now) -> None:
    conn.create_function("NOW", 0, now)
    conn.create_function("pg_advisory_xact_lock", 1, lambda _k: 0)
    conn.create_function("pg_advisory_lock", 1, lambda _k: 0)
    conn.create_function("pg_advisory_unlock", 1, lambda _k: 1)
    conn.create_function("hashtext", 1, lambda s: hash(str(s)) & 0x7FFFFFFF)
    conn.create_function("hashtextextended", 2, lambda s, _seed: hash(str(s)) & 0x7FFFFFFF)
    conn.create_function("GREATEST", -1, lambda *a: max((x for x in a if x is not None), default=None))
    conn.create_function("LEAST", -1, lambda *a: min((x for x in a if x is not None), default=None))


def _ddl_for_sqlite(sql: str) -> str:
    s = re.sub(r"NOW\(\)\s*::\s*TEXT", "CURRENT_TIMESTAMP", sql, flags=re.I)
    s = re.sub(r"DEFAULT\s+\(?\s*NOW\(\)\s*\)?", "DEFAULT CURRENT_TIMESTAMP", s, flags=re.I)
    s = re.sub(r"\bSERIAL PRIMARY KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.I)
    s = re.sub(r"\bBIGSERIAL PRIMARY KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.I)
    s = re.sub(r"\bADD COLUMN IF NOT EXISTS\b", "ADD COLUMN", s, flags=re.I)
    s = re.sub(r"\bJSONB\b", "TEXT", s, flags=re.I)
    s = re.sub(r"::\w+", "", s)
    return s


_CAST = re.compile(r"::\s*(?:text|int|integer|bigint|jsonb|json|timestamptz|timestamp|date|boolean|bool|float|real|numeric)(?:\[\])?",
                   re.I)
_DOLLAR = re.compile(r"\$(\d+)")
_FOR_UPDATE = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE(?:\s+SKIP\s+LOCKED)?\b", re.I)


_INTERVAL = re.compile(r"\b(NOW\(\)|CURRENT_TIMESTAMP)\s*([-+])\s*INTERVAL\s*'(\d+)\s*([a-z]+?)s?'", re.I)


def to_sqlite(sql: str, *, runtime: bool = False) -> str:
    """The few Postgres spellings zoe-data's turn paths use, in SQLite. Quoted literals are left alone. ``runtime``: a statement
    a turn runs (not schema), where ``NOW()`` and ``CURRENT_TIMESTAMP`` are the household clock."""
    sql = _INTERVAL.sub(lambda m: f"datetime(NOW(), '{m.group(2)}{m.group(3)} {m.group(4).lower()}s')", str(sql))
    parts = re.split(r"('(?:[^']|'')*')", sql)
    out = []
    for i, part in enumerate(parts):
        if i % 2:                      # a quoted literal
            out.append(part)
            continue
        part = _CAST.sub("", part)
        part = _DOLLAR.sub(r"?\1", part)
        part = re.sub(r"\bILIKE\b", "LIKE", part, flags=re.I)
        part = _FOR_UPDATE.sub("", part)
        # ``x = ANY($1)`` with a list parameter (``_adapt`` hands a list over as JSON): membership in that JSON array
        part = re.sub(r"=\s*ANY\s*\(\s*(\?\d*)\s*\)", r"IN (SELECT value FROM json_each(\1))", part, flags=re.I)
        if runtime:
            part = re.sub(r"\bCURRENT_TIMESTAMP\b", "NOW()", part, flags=re.I)
        out.append(part)
    return "".join(out)


class Row:
    """An asyncpg ``Record``-like row: by name, by position, ``.get``, ``dict(row)``, and unpacking yields the VALUES."""

    __slots__ = ("_keys", "_vals")

    def __init__(self, keys, vals):
        self._keys, self._vals = tuple(keys), tuple(vals)

    def __getitem__(self, k):
        if isinstance(k, (int, slice)):
            return self._vals[k]
        try:
            return self._vals[self._keys.index(k)]
        except ValueError:
            raise KeyError(k) from None

    def get(self, k, default=None):
        return self[k] if k in self._keys else default

    def keys(self):
        return list(self._keys)

    def values(self):
        return list(self._vals)

    def items(self):
        return list(zip(self._keys, self._vals))

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __contains__(self, k):
        return k in self._keys

    def __repr__(self):
        return f"Row({dict(self.items())!r})"


def _adapt(v: Any) -> Any:
    import datetime as _dt

    if isinstance(v, _dt.datetime):          # also the household clock's subclass, which sqlite3 has no adapter for
        return v.isoformat(" ")
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    if isinstance(v, bool):
        return int(v)
    return v


class Store:
    """``store = Store(now=lambda: "...")``. ``store.handle()`` is what ``get_db_ctx`` yields."""

    def __init__(self, now: Callable[[], str]) -> None:
        self._now = now
        self.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        _template().backup(self.conn)
        _functions(self.conn, lambda: self._now())
        self.statements: list[str] = []
        self.errors: list[tuple[str, str]] = []

    # ── the production handle ────────────────────────────────────────────────
    def run(self, sql: str, params: Iterable = ()) -> _Cursor:
        lite = to_sqlite(sql, runtime=True)
        self.statements.append(" ".join(str(sql).split())[:200])
        try:
            cur = self.conn.execute(lite, tuple(_adapt(p) for p in params))
        except Exception as exc:
            self.errors.append((" ".join(str(sql).split())[:200], f"{type(exc).__name__}: {exc}"))
            raise
        if cur.description:
            keys = [d[0] for d in cur.description]
            return _Cursor([Row(keys, r) for r in cur.fetchall()])
        return _Cursor([], rowcount=cur.rowcount)

    def handle(self) -> "Handle":
        return Handle(self)

    # ── reading it back (tests) ──────────────────────────────────────────────
    def rows(self, table: str, where: str = "", params: Iterable = ()) -> list[dict]:
        cur = self.conn.execute(f"SELECT * FROM {table} {('WHERE ' + where) if where else ''}", tuple(params))
        keys = [d[0] for d in cur.description]
        return [dict(zip(keys, r)) for r in cur.fetchall()]

    def insert(self, table: str, **values) -> None:
        cols = ", ".join(values)
        self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' for _ in values)})",
                          tuple(_adapt(v) for v in values.values()))

    def snapshot(self) -> dict:
        return {t: sorted((tuple(sorted(r.items())) for r in self.rows(t)), key=repr) for t in SNAPSHOT_TABLES}


class Handle:
    """What production code holds: ``AsyncpgCompat``'s surface over the SQLite store."""

    def __init__(self, store: Store) -> None:
        self._s = store

    row_factory = None

    def execute(self, sql, *params):
        if len(params) == 1 and isinstance(params[0], (list, tuple)):
            params = params[0]

        async def _go():
            return self._s.run(sql, params)

        return _ExecResult(_go())

    async def execute_fetchall(self, sql, params=()):
        return list((await self.execute(sql, params))._rows)

    async def executemany(self, sql, seq):
        for params in seq:
            self._s.run(sql, params)

    async def fetch(self, sql, *args):
        return list((await self.execute(sql, args))._rows)

    async def fetchrow(self, sql, *args):
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return row[0] if row else None

    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def close(self):
        return None

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield self

    def is_in_transaction(self):
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False
