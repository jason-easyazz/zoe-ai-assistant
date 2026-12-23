"""Opening a new conversation works for a caller who has no ``users`` row yet, on REAL PostgreSQL (the foreign key is enforced).

``chat_sessions.user_id`` references ``users(id)``. The get-or-create-then-verify function provisions the caller's row first;
``POST /api/chat/sessions/`` (a member opening "New Chat" before ever sending a message, a freshly minted test user) must too, or
Postgres refuses the insert and the route answers 500. Driven through the REAL route, the REAL caller resolution (only zoe-auth's
session validation is faked) and the REAL SQL over ``db_pool.AsyncpgCompat`` connections in a throwaway schema.

Opt-in, against a THROWAWAY database only (its name must contain "test" or "scratch"; anything else is refused):

    ZOE_TEST_PG_URL=postgresql://... python3 -B -m pytest -p no:cacheprovider -q services/zoe-data/tests/test_create_session_provisions_postgres.py

Run it from the repo root. ``ZOE_REQUIRE_PG_TESTS=1`` makes a missing URL a failure instead of a skip. Each test runs in its OWN
new schema holding only ``users`` / ``chat_sessions`` (migration 0001's text plus 0003's ``metadata`` column) / ``chat_messages``,
dropped with CASCADE at teardown. Synthetic ids only.

Negative control (run by hand when written): on the tree before the fix, the brand-new caller's request answered 500 (the
``chat_sessions_user_id_fkey`` violation) and both new-caller cases failed; the existing-member control passed.
"""
from __future__ import annotations

import asyncio
import contextlib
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

import auth  # noqa: E402
import db_pool  # noqa: E402
import routers.chat as chat_router  # noqa: E402

_INITIAL = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0001_initial_schema.py"
OLD = "member-existing"
SID_OLD, SID_NEW = "sid-existing-7a1c", "sid-brand-new-3e9d"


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
def world(monkeypatch):
    """A throwaway schema, and the chat router's two connection seams pointed at it (one fresh connection per use)."""
    name = (urlparse(URL).path or "").lstrip("/").lower()
    if "test" not in name and "scratch" not in name:
        pytest.fail("refusing to run: the database name contains neither 'test' nor 'scratch' (throwaway databases only)")
    schema = "cs_" + uuid.uuid4().hex[:12]
    new_user = "test_newbie_" + uuid.uuid4().hex[:8]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(URL)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        for table in ("users", "chat_sessions", "chat_messages"):
            await c.execute(_create_sql(table))
        await c.execute("ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS metadata TEXT")
        await c.execute("INSERT INTO users (id, name, role) VALUES ($1, 'Existing', 'member')", OLD)
        await c.close()
        await admin.close()

    loop.run_until_complete(setup())
    accounts = {SID_OLD: OLD, SID_NEW: new_user}

    async def _validate(session_id):
        uid = accounts.get(session_id)
        return {"user_id": uid, "role": "user", "username": uid, "permissions": []} if uid else None

    monkeypatch.setattr(auth, "_validate_with_auth_service", _validate)
    auth._session_cache.clear()

    @contextlib.asynccontextmanager
    async def ctx():
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        try:
            yield db_pool.AsyncpgCompat(c)
        finally:
            await c.close()

    async def gen():
        async with ctx() as db:
            yield db

    monkeypatch.setattr(chat_router, "get_db_ctx", ctx)
    monkeypatch.setattr(chat_router, "get_db", gen)

    async def fetch(sql, *args):
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        try:
            return await c.fetch(sql, *args)
        finally:
            await c.close()

    try:
        yield new_user, (lambda sql, *a: loop.run_until_complete(fetch(sql, *a)))
    finally:
        async def teardown():
            admin = await asyncpg.connect(URL)
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()

        loop.run_until_complete(teardown())
        loop.close()
        auth._session_cache.clear()


def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(chat_router.router)
    return TestClient(app, raise_server_exceptions=False)


def test_a_caller_with_no_users_row_opens_a_conversation(world):
    new_user, fetch = world
    assert fetch("SELECT id FROM users WHERE id = $1", new_user) == []                     # no row yet
    r = _client().post("/api/chat/sessions/", json={"title": "Invented"}, headers={"X-Session-ID": SID_NEW})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert [tuple(x) for x in fetch("SELECT user_id FROM chat_sessions WHERE id = $1", sid)] == [(new_user,)]
    row = fetch("SELECT name, role FROM users WHERE id = $1", new_user)
    assert [tuple(x) for x in row] == [(new_user, "member")]           # the same row the chat turn path would have made
    listed = _client().get("/api/chat/sessions/", headers={"X-Session-ID": SID_NEW}).json()
    assert [s["id"] for s in listed["sessions"]] == [sid]
    assert _client().get("/api/chat/sessions/", headers={"X-Session-ID": SID_OLD}).json()["sessions"] == []


def test_the_new_conversation_is_reached_only_through_a_verified_handle(world):
    import conversation_handle

    new_user, fetch = world
    sid = _client().post("/api/chat/sessions/", json={}, headers={"X-Session-ID": SID_NEW}).json()["session_id"]
    r = _client().post(f"/api/chat/sessions/{sid}/messages/", json={"role": "user", "content": "invented first line"},
                       headers={"X-Session-ID": SID_NEW})
    assert r.json()["status"] == "ok"                                                  # its owner appends (verified)
    r = _client().post(f"/api/chat/sessions/{sid}/messages/", json={"role": "user", "content": "planted"},
                       headers={"X-Session-ID": SID_OLD})
    assert r.json()["status"] == "error"                                               # anyone else is refused
    with pytest.raises(conversation_handle.UnverifiedConversation):
        asyncio.run(chat_router._load_chat_history(sid))                               # a bare id reads nothing
    contents = [x["content"] for x in fetch("SELECT content FROM chat_messages WHERE session_id = $1", sid)]
    assert contents == ["invented first line"]


def test_control_an_existing_member_is_unchanged(world):
    _new, fetch = world
    r = _client().post("/api/chat/sessions/", json={"title": "Mine"}, headers={"X-Session-ID": SID_OLD})
    assert r.status_code == 200
    assert [tuple(x) for x in fetch("SELECT name, role FROM users WHERE id = $1", OLD)] == [("Existing", "member")]   # not touched
