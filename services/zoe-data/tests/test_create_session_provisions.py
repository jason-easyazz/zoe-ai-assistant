"""Opening a new conversation provisions the caller's ``users`` row first (SQLite, with its foreign keys switched ON).

``chat_sessions.user_id`` references ``users(id)``. SQLite does not enforce a foreign key unless ``PRAGMA foreign_keys = ON`` (off
by default, so a plain SQLite test passes either way); production Postgres always enforces it. This file switches the pragma on so
the same rule bites here: a caller with no ``users`` row yet opens "New Chat" through the REAL route and caller resolution, gets a
2xx, owns the conversation, and only they list it. ``test_create_session_provisions_postgres.py`` is the same on real Postgres.

Negative control (run by hand when written): with the route's ``ensure_user_row`` call removed, the new-caller case answered 500
(``FOREIGN KEY constraint failed``); the existing-member control passed either way.
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import routers.chat as chat_router

pytestmark = pytest.mark.ci_safe

OLD, NEW = "member-existing", "test_newbie_0a1b2c"
SID_OLD, SID_NEW = "sid-existing-7a1c", "sid-brand-new-3e9d"


class _Cur:
    def __init__(self, cur):
        self._rows = cur.fetchall() if cur.description else []

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)


class _Db:
    def __init__(self, path):
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.create_function("NOW", 0, lambda: "2026-12-22 00:00:00+00:00")
        self.con.executescript("""
            CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member');
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT 'New Chat',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP, metadata TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id));
            CREATE TABLE chat_messages (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT, content TEXT, metadata TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE);
            INSERT INTO users (id, name, role) VALUES ('member-existing', 'Existing', 'member');
        """)
        self.con.commit()

    async def execute(self, sql, params=()):
        return _Cur(self.con.execute(sql.replace("NOW()::text", "NOW()"), tuple(params or ())))

    async def execute_fetchall(self, sql, params=()):
        return await (await self.execute(sql, params)).fetchall()

    async def commit(self):
        self.con.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = _Db(tmp_path / "chat.db")

    @asynccontextmanager
    async def _ctx():
        yield d

    async def _gen():
        yield d

    monkeypatch.setattr(chat_router, "get_db_ctx", _ctx)
    monkeypatch.setattr(chat_router, "get_db", _gen)
    accounts = {SID_OLD: OLD, SID_NEW: NEW}

    async def _validate(session_id):
        uid = accounts.get(session_id)
        return {"user_id": uid, "role": "user", "username": uid, "permissions": []} if uid else None

    monkeypatch.setattr(auth, "_validate_with_auth_service", _validate)
    monkeypatch.setattr(auth, "_UNAUTH_ROLE", "guest")
    auth._session_cache.clear()
    yield d
    auth._session_cache.clear()


def _client():
    app = FastAPI()
    app.include_router(chat_router.router)
    return TestClient(app, raise_server_exceptions=False)


def test_a_caller_with_no_users_row_opens_a_conversation(db):
    assert db.con.execute("SELECT id FROM users WHERE id = ?", (NEW,)).fetchall() == []
    r = _client().post("/api/chat/sessions/", json={"title": "Invented"}, headers={"X-Session-ID": SID_NEW})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert db.con.execute("SELECT user_id FROM chat_sessions WHERE id = ?", (sid,)).fetchone()[0] == NEW
    assert tuple(db.con.execute("SELECT name, role FROM users WHERE id = ?", (NEW,)).fetchone()) == (NEW, "member")
    assert [s["id"] for s in _client().get("/api/chat/sessions/", headers={"X-Session-ID": SID_NEW}).json()["sessions"]] == [sid]
    assert _client().get("/api/chat/sessions/", headers={"X-Session-ID": SID_OLD}).json()["sessions"] == []


def test_the_new_conversation_is_reached_only_through_a_verified_handle(db):
    import asyncio

    import conversation_handle

    sid = _client().post("/api/chat/sessions/", json={}, headers={"X-Session-ID": SID_NEW}).json()["session_id"]
    ok = _client().post(f"/api/chat/sessions/{sid}/messages/", json={"role": "user", "content": "invented first line"},
                        headers={"X-Session-ID": SID_NEW})
    assert ok.json()["status"] == "ok"
    other = _client().post(f"/api/chat/sessions/{sid}/messages/", json={"role": "user", "content": "planted"},
                           headers={"X-Session-ID": SID_OLD})
    assert other.json()["status"] == "error"
    with pytest.raises(conversation_handle.UnverifiedConversation):
        asyncio.run(chat_router._load_chat_history(sid))
    assert [r[0] for r in db.con.execute("SELECT content FROM chat_messages WHERE session_id = ?", (sid,))] == ["invented first line"]


def test_an_accountless_caller_still_cannot_open_one(db):
    assert _client().post("/api/chat/sessions/", json={}, headers={}).status_code == 403
    assert db.con.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 0


def test_control_an_existing_member_is_unchanged(db):
    assert _client().post("/api/chat/sessions/", json={"title": "Mine"}, headers={"X-Session-ID": SID_OLD}).status_code == 200
    assert tuple(db.con.execute("SELECT name, role FROM users WHERE id = ?", (OLD,)).fetchone()) == ("Existing", "member")
