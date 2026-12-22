"""The made-up id's ``users`` row is removed only when nothing references it, on REAL PostgreSQL (``user_rows``).

The references come from ``pg_constraint`` at run time; ONE ``DELETE ... WHERE id = $1 AND NOT EXISTS (...)`` runs inside a
savepoint, and a foreign-key violation (a reference written meanwhile) keeps the row. Forced interleaving, no sleeps-and-hope: a
second connection inserts a referencing row and holds its transaction open while the removal runs; whichever way Postgres orders
them, the users row is kept and no reference dangles.

Opt-in, against a THROWAWAY database only (its name must contain "test" or "scratch"; anything else is refused):

    ZOE_TEST_PG_URL=postgresql://... python3 -B -m pytest -p no:cacheprovider -q services/zoe-data/tests/test_forget_synthetic_users_row_postgres.py

Run it from the repo root. ``ZOE_REQUIRE_PG_TESTS=1`` makes a missing URL a failure instead of a skip. Each test runs in its OWN
new schema, dropped with CASCADE at teardown. Synthetic ids only.

Negative control (run by hand when written): with the savepoint's foreign-key catch removed, the interleaving case raised instead
of keeping; with the NOT EXISTS clauses dropped, the referenced cases removed the row (Postgres then refused it on the key) - the
kept answer comes from the statement, not from luck.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from urllib.parse import urlparse

import pytest

URL = os.environ.get("ZOE_TEST_PG_URL")
REQUIRED = bool(os.environ.get("ZOE_REQUIRE_PG_TESTS"))
if REQUIRED:
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
    import asyncpg
else:
    asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")

import db_pool  # noqa: E402
import user_rows  # noqa: E402

SYNTH = "demo_ztest_0a1b2c3d"


@pytest.fixture
async def world():
    name = (urlparse(URL).path or "").lstrip("/").lower()
    if "test" not in name and "scratch" not in name:
        pytest.fail("refusing to run: the database name contains neither 'test' nor 'scratch' (throwaway databases only)")
    schema = "su_" + uuid.uuid4().hex[:12]
    admin = await asyncpg.connect(URL)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    conns = []

    async def connect():
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        conns.append(c)
        return c

    c = await connect()
    await c.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member')")
    await c.execute("CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id))")
    await c.execute("CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, FOREIGN KEY (user_id) REFERENCES users(id))")
    await c.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, owner TEXT REFERENCES users(id))")
    await c.execute("CREATE TABLE unrelated (id TEXT PRIMARY KEY, user_id TEXT)")
    await c.execute("INSERT INTO users (id, name) VALUES ($1, $1)", SYNTH)
    try:
        yield c, connect
    finally:
        for conn in conns:
            await conn.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _remove(connect):
    return await user_rows.remove_unreferenced_user_row(db_pool.AsyncpgCompat(await connect()), SYNTH)


async def test_the_references_come_from_the_catalog(world):
    c, _connect = world
    refs = await user_rows.users_references(db_pool.AsyncpgCompat(c))
    assert refs == [("chat_sessions", "user_id"), ("notes", "owner"), ("reminders", "user_id")]


async def test_unreferenced_is_removed_and_a_second_call_is_a_no_op(world):
    c, connect = world
    assert await _remove(connect) == {"removed": 1, "kept": 0}
    assert await c.fetchval("SELECT COUNT(*) FROM users WHERE id = $1", SYNTH) == 0
    assert await _remove(connect) == {"removed": 0, "kept": 0}


async def test_any_one_reference_keeps_the_row(world):
    c, connect = world
    for table, column in await user_rows.users_references(db_pool.AsyncpgCompat(c)):
        await c.execute(f'INSERT INTO "{table}" (id, "{column}") VALUES ($1, $2)', "ref-1", SYNTH)
        assert await _remove(connect) == {"removed": 0, "kept": 1}, table
        await c.execute(f'DELETE FROM "{table}" WHERE id = $1', "ref-1")
    assert await _remove(connect) == {"removed": 1, "kept": 0}                    # control


async def test_a_referencing_table_added_later_is_honoured(world):
    c, connect = world
    await c.execute("CREATE TABLE added_later (id TEXT PRIMARY KEY, who TEXT REFERENCES users(id))")
    await c.execute("INSERT INTO added_later VALUES ('x', $1)", SYNTH)
    assert ("added_later", "who") in await user_rows.users_references(db_pool.AsyncpgCompat(c))
    assert await _remove(connect) == {"removed": 0, "kept": 1}
    assert await c.fetchval("SELECT COUNT(*) FROM users WHERE id = $1", SYNTH) == 1


async def test_a_reference_written_meanwhile_keeps_the_row_and_never_dangles(world):
    c, connect = world
    other = await connect()
    tx = other.transaction()
    await tx.start()
    await other.execute("INSERT INTO reminders (id, user_id) VALUES ('mid', $1)", SYNTH)     # uncommitted: holds the key lock
    removal = asyncio.ensure_future(_remove(connect))
    await asyncio.sleep(0)
    for _ in range(200):                                     # the removal is now blocked on the key the insert holds
        waiting = await c.fetchval("SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")
        if waiting or removal.done():
            break
        await asyncio.sleep(0.01)
    await tx.commit()
    out = await asyncio.wait_for(removal, 10)
    assert out == {"removed": 0, "kept": 1}
    assert await c.fetchval("SELECT COUNT(*) FROM users WHERE id = $1", SYNTH) == 1
    assert await c.fetchval("SELECT COUNT(*) FROM reminders r LEFT JOIN users u ON u.id = r.user_id WHERE u.id IS NULL") == 0
