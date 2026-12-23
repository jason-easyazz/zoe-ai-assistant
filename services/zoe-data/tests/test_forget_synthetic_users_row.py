"""The forget-synthetic route's LAST step removes the made-up id's ``users`` row, only when nothing references it (SQLite, foreign keys ON).

``user_rows.remove_unreferenced_user_row`` reads every foreign key to ``users`` from the CATALOG at run time and runs ONE
``DELETE ... WHERE id = ? AND NOT EXISTS (...)`` over them. Driven through the REAL route (``POST
/api/memories/users/{id}/forget-synthetic``) with the memory service faked at its edge. The gate is a POSITIVE match on the route's
own synthetic-id pattern plus "no auth account": every refusal below leaves the row untouched even with ZERO references.
``test_forget_synthetic_users_row_postgres.py`` is the same on real Postgres, plus a forced interleaving. Invented ids only.

Negative controls (run by hand when written): with the NOT EXISTS clauses dropped, every "kept" case failed; with the catalog read
replaced by a fixed list, the table-added-later case failed.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3

import pytest

import db_compat
import user_rows
from db_pool import _Cursor, _ExecResult
from test_memory_forget_synthetic import HDR, _post, svc  # noqa: F401  (svc is a fixture)

pytestmark = pytest.mark.ci_safe

SYNTH = "demo_ztest_0a1b2c3d"


class _Sqlite:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA foreign_keys = ON")

    def execute(self, sql, params=()):
        async def _run():
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    async def commit(self):
        self.conn.commit()

    def users(self):
        return sorted(r[0] for r in self.conn.execute("SELECT id FROM users"))


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = _Sqlite(str(tmp_path / "zoe.db"))
    d.conn.executescript("""
        CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member');
        CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id));
        CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, FOREIGN KEY (user_id) REFERENCES users(id));
        CREATE TABLE notes (id TEXT PRIMARY KEY, owner TEXT REFERENCES users(id));
        CREATE TABLE unrelated (id TEXT PRIMARY KEY, user_id TEXT);
    """)
    d.conn.commit()

    @contextlib.asynccontextmanager
    async def fake():
        yield d

    monkeypatch.setattr(db_compat, "get_compat_db", fake)
    return d


def _user(db, uid):
    db.conn.execute("INSERT OR IGNORE INTO users (id, name, role) VALUES (?, ?, 'member')", (uid, uid))
    db.conn.commit()


def _refs(db):
    return asyncio.run(user_rows.users_references(db))


def test_the_references_come_from_the_catalog(db):
    assert _refs(db) == [("chat_sessions", "user_id"), ("notes", "owner"), ("reminders", "user_id")]


def test_an_unreferenced_synthetic_row_is_removed_and_a_second_call_is_a_no_op(svc, db):
    _user(db, SYNTH)
    _user(db, "member-ari")
    r = _post(SYNTH, HDR)
    assert r.status_code == 200 and r.json()["users_row"] == {"removed": 1, "kept": 0}
    assert db.users() == ["member-ari"]
    assert svc.deleted == [(SYNTH, "internal:forget-synthetic")]                      # the route's own forget ran first, as before
    again = _post(SYNTH, HDR)
    assert again.status_code == 200 and again.json()["users_row"] == {"removed": 0, "kept": 0}
    assert db.users() == ["member-ari"]


def test_any_one_reference_keeps_the_row(svc, db):
    """Every reference the CATALOG names (so a new referencing table is covered with no change here)."""
    _user(db, SYNTH)
    for table, column in _refs(db):
        db.conn.execute(f'INSERT INTO "{table}" (id, "{column}") VALUES (?, ?)', ("ref-1", SYNTH))
        db.conn.commit()
        r = _post(SYNTH, HDR)
        assert r.json()["users_row"] == {"removed": 0, "kept": 1}, table
        assert SYNTH in db.users(), table
        db.conn.execute(f'DELETE FROM "{table}" WHERE id = ?', ("ref-1",))
        db.conn.commit()
    assert _post(SYNTH, HDR).json()["users_row"] == {"removed": 1, "kept": 0}        # control: no reference left


def test_a_referencing_table_added_later_is_honoured(svc, db):
    _user(db, SYNTH)
    db.conn.execute("CREATE TABLE added_later (id TEXT PRIMARY KEY, who TEXT, FOREIGN KEY (who) REFERENCES users(id))")
    db.conn.execute("INSERT INTO added_later VALUES ('x', ?)", (SYNTH,))
    db.conn.commit()
    assert ("added_later", "who") in _refs(db)
    assert _post(SYNTH, HDR).json()["users_row"] == {"removed": 0, "kept": 1}
    assert SYNTH in db.users()


REFUSED = [
    "member-ari",                       # a real member's id
    "guest",                            # a guest sentinel
    "Demo_ztest_0a1b2c3d",              # wrong case
    "demo_ztest_0A1B2C3D",              # wrong case in the nonce
    "demo_ztest_0a1b2",                 # nonce too short
    "demo_ztest0a1b2c3d",               # a missing separator
    "demo__0a1b2c3d",                   # a missing tag
    "demox_ztest_0a1b2c3d",             # extra characters before the tag
    "demographic",                      # a real-looking id that merely starts with the same letters
    "demo_ztest_0a1b2c3d_x",            # a suffix
    "demo_ztest_0a1b2c3d ",             # trailing whitespace
]


@pytest.mark.parametrize("uid", REFUSED)
def test_anything_but_a_harness_minted_id_is_refused_and_nothing_is_deleted(svc, db, uid):
    _user(db, uid)
    before = db.users()
    r = _post(uid.replace(" ", "%20"), HDR)
    assert r.status_code == 403, (uid, r.text)
    assert db.users() == before and svc.deleted == []


def test_an_id_with_an_auth_account_is_refused(svc, db, monkeypatch):
    import routers.memories as memories_mod

    async def registered(_uid):
        return True

    monkeypatch.setattr(memories_mod, "_registered_account", registered)
    _user(db, SYNTH)
    assert _post(SYNTH, HDR).status_code == 403
    assert SYNTH in db.users() and svc.deleted == []


def test_an_allow_listed_id_is_refused(svc, db, monkeypatch):
    monkeypatch.setenv("ZOE_SYNTHETIC_USER_ALLOWLIST", SYNTH)
    _user(db, SYNTH)
    assert _post(SYNTH, HDR).status_code == 403
    assert SYNTH in db.users() and svc.deleted == []


def test_a_path_like_suffix_never_reaches_the_route_as_the_id(svc, db):
    _user(db, SYNTH)
    r = _post(SYNTH + "%2F..%2Fother", HDR)
    assert r.status_code in (403, 404), r.text
    assert SYNTH in db.users() and svc.deleted == []
