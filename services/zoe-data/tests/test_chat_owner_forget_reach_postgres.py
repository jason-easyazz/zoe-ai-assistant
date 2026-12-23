"""A member's forget reaches every conversation row a reader attributes to them, on REAL PostgreSQL.

Readers attribute a row by the server-recorded conversation owner (``user_filters.message_owner_expr``); a forget / erase
matches with ``user_filters.message_forget_match_sql``, which is built from that same expression plus the per-turn rule, so it
reaches every row a reader serves as the member's AND every row it reached before. Driven over the same fixture rows: every
combination of session owner (member A, member B, the shared identity, a ``guest-<id>`` principal) and per-turn metadata (none,
naming A, naming B, naming B only in a NESTED object, non-JSON, naming the shared identity).

Opt-in, against a THROWAWAY database only (its name must contain "test" or "scratch"; anything else is refused):

    ZOE_TEST_PG_URL=postgresql://... python3 -B -m pytest -p no:cacheprovider -q services/zoe-data/tests/test_chat_owner_forget_reach_postgres.py

Run it from the repo root. ``ZOE_REQUIRE_PG_TESTS=1`` makes a missing URL a failure instead of a skip. Each test runs in its OWN
new schema holding only ``users`` / ``chat_sessions`` / ``chat_messages`` (migration 0001's own CREATE TABLE text), dropped with
CASCADE at teardown. Synthetic ids and words only.

Negative control (run by hand when written, on an export of main): the A-session row naming B is NOT redacted by A's forget
there (main's readers and forget both followed the row's own id), so the served-before/after case fails on main.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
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
import forget_redact  # noqa: E402
import user_filters  # noqa: E402

_INITIAL = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0001_initial_schema.py"
NAME = "Zorbalina"
A, B = "member-ari", "member-bex"
SESSIONS = {"s-a": A, "s-b": B, "s-shared": "guest", "s-gid": "guest-7e1f"}
METAS = {
    "none": None,
    "names-a": json.dumps({"user_id": A}),
    "names-b": json.dumps({"user_id": B}),
    "nested-b": json.dumps({"client": {"user_id": B}}),
    "not-json": "plain text, not json",
    "names-shared": json.dumps({"user_id": "guest"}),
}


def _create_sql(table: str) -> str:
    text = _INITIAL.read_text(encoding="utf-8")
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\s*\(", text)
    assert m, f"no CREATE TABLE for {table}"
    depth, i = 1, m.end()
    while depth:
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
    return text[m.start():i]


@pytest.fixture
async def conn():
    name = (urlparse(URL).path or "").lstrip("/").lower()
    if "test" not in name and "scratch" not in name:
        pytest.fail("refusing to run: the database name contains neither 'test' nor 'scratch' (throwaway databases only)")
    schema = "ow_" + uuid.uuid4().hex[:12]
    admin = await asyncpg.connect(URL)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    c = await asyncpg.connect(URL, server_settings={"search_path": schema})
    try:
        for table in ("users", "chat_sessions", "chat_messages"):
            await c.execute(_create_sql(table))
        for uid in sorted(set(SESSIONS.values())):
            await c.execute("INSERT INTO users (id, name) VALUES ($1, 'synthetic')", uid)
        for sid, owner in SESSIONS.items():
            await c.execute("INSERT INTO chat_sessions (id, user_id) VALUES ($1, $2)", sid, owner)
            for tag, meta in METAS.items():
                await c.execute("INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES ($1, $2, 'user', $3, $4)",
                                f"{sid}:{tag}", sid, f"I told {NAME} about the synthetic garden", meta)
        yield c
    finally:
        await c.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _ids(c, where: str, *args) -> set:
    sql = "SELECT cm.id FROM chat_messages cm JOIN chat_sessions cs ON cm.session_id = cs.id WHERE " + where
    compat = db_pool.AsyncpgCompat(c)
    return {r[0] for r in await (await compat.execute(sql, args)).fetchall()}


async def _reader(c, member):
    return await _ids(c, f"({user_filters.message_owner_expr()}) = ?", member)


async def _content(c, mid):
    return await c.fetchval("SELECT content FROM chat_messages WHERE id = $1", mid)


async def test_every_row_a_reader_gives_a_member_is_in_that_members_forget(conn):
    for member in (A, B):
        reader = await _reader(conn, member)
        forget = await _ids(conn, user_filters.message_forget_match_sql(), member, member)
        per_turn = await _ids(conn, f"({user_filters._per_turn_owner_expr()}) = ?", member)
        assert reader, member                                         # control: the reader does attribute rows
        assert reader <= forget, sorted(reader - forget)              # nothing a reader serves as theirs escapes their forget
        assert per_turn <= forget, sorted(per_turn - forget)          # and the forget reaches no less than before


async def test_readers_take_the_conversation_owner_never_a_rows_own_id(conn):
    assert await _reader(conn, A) == {f"s-a:{t}" for t in METAS}
    assert await _reader(conn, B) == {f"s-b:{t}" for t in METAS}     # the nested and top-level B claims elsewhere: not B's
    for shared in ("guest", "guest-7e1f"):
        assert await _reader(conn, shared) == set()


async def test_a_members_forget_takes_the_row_a_reader_served_them_even_when_it_names_another(conn):
    row = "s-a:names-b"
    assert row in await _reader(conn, A) and NAME in await _content(conn, row)          # served to A before A's forget
    await forget_redact.redact_transcripts(A, NAME, db=db_pool.AsyncpgCompat(conn))
    assert row in await _reader(conn, A) and NAME not in await _content(conn, row)      # ... and not after
    assert NAME in await _content(conn, "s-b:none")                                     # control: B's own rows untouched


async def test_the_member_a_row_names_still_reaches_it_with_their_forget(conn):
    await forget_redact.redact_transcripts(B, NAME, db=db_pool.AsyncpgCompat(conn))
    for row in ("s-a:names-b", "s-shared:names-b", "s-gid:names-b", "s-b:none"):         # as before, and their own
        assert NAME not in await _content(conn, row), row
    assert NAME in await _content(conn, "s-a:none") and NAME in await _content(conn, "s-a:names-a")   # control: A's untouched
