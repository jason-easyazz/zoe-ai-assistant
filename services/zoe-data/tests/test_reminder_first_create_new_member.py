"""A brand-new member's FIRST reminder (issue #2819): the ``users`` row it points at must exist.

``reminders.user_id`` is a foreign key to ``users.id`` (``reminders_user_id_fkey``), and that row used to be made only on a
member's first CHAT turn. A member who set a reminder first (the screen, the brain's tool, the spoken path) got a 500
(asyncpg ``ForeignKeyViolationError``). ``reminder_service.create_reminder_record`` now ensures the row first
(``user_rows.ensure_user_row``: the chat path's own statement, ``ON CONFLICT DO NOTHING``).

SQLite does not enforce a foreign key unless asked, so these tests turn ``PRAGMA foreign_keys=ON`` on the Scenario World's migrated
schema, as Postgres enforces it. (There is deliberately NO Postgres test here: the fix was reproduced by hand on a disposable scratch
Postgres, and no test in this file has any path to a database server.)

Control (run once by hand when written, then restored): with ``ensure_user_row`` replaced by a no-op the same call raises the FK
error, which is the 500 on main. Invented members only.
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import reminder_service as rs
from models import ReminderCreate

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "scenarios")]
from sim_store import Store  # noqa: E402

USER = {"role": "user"}


def _payload() -> ReminderCreate:
    when = datetime.utcnow() + timedelta(days=2)
    return ReminderCreate(title="water the plants", due_date=when.strftime("%Y-%m-%d"), due_time="09:00")


async def _noop(*_a, **_k):
    return None


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(rs.broadcaster, "broadcast", _noop)


@pytest.fixture
def sqlite_store():
    store = Store(now=lambda: "2026-06-10 10:00:00")
    store.conn.execute("PRAGMA foreign_keys=ON")                 # SQLite does not enforce the key unless told to, as Postgres does
    return store


@pytest.mark.ci_safe
async def test_sqlite_new_member_first_reminder_succeeds(sqlite_store, quiet):
    uid = "demo-new-a"
    assert sqlite_store.rows("users", "id = ?", (uid,)) == []        # the precondition: never chatted
    made = await rs.create_reminder_record(_payload(), user={"user_id": uid, **USER}, db=sqlite_store.handle(), schedule=False)
    assert made["user_id"] == uid
    assert len(sqlite_store.rows("reminders", "user_id = ?", (uid,))) == 1
    assert len(sqlite_store.rows("users", "id = ?", (uid,))) == 1


@pytest.mark.ci_safe
async def test_sqlite_existing_member_keeps_their_row(sqlite_store, quiet):
    uid = "demo-old-b"
    sqlite_store.insert("users", id=uid, name="Demo B", role="admin")
    await rs.create_reminder_record(_payload(), user={"user_id": uid, **USER}, db=sqlite_store.handle(), schedule=False)
    rows = sqlite_store.rows("users", "id = ?", (uid,))
    assert [(r["name"], r["role"]) for r in rows] == [("Demo B", "admin")]       # never overwritten


@pytest.mark.ci_safe
async def test_control_sqlite_without_the_ensure_the_foreign_key_fails(sqlite_store, quiet, monkeypatch):
    monkeypatch.setattr(rs, "ensure_user_row", _noop)
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await rs.create_reminder_record(_payload(), user={"user_id": "demo-new-c", **USER}, db=sqlite_store.handle(), schedule=False)
