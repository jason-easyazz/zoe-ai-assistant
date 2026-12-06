"""A brand-new member's FIRST reminder (issue #2819): the ``users`` row it points at must exist.

``reminders.user_id`` is a foreign key to ``users.id`` (``reminders_user_id_fkey``), and that row used to be made only on a
member's first CHAT turn. A member who set a reminder first (the screen, the brain's tool, the spoken path) got a 500
(asyncpg ``ForeignKeyViolationError``). ``reminder_service.create_reminder_record`` now ensures the row first
(``user_rows.ensure_user_row``: the chat path's own statement, ``ON CONFLICT DO NOTHING``).

Two halves, because SQLite does not enforce a foreign key unless asked:
  * SQLite, with ``PRAGMA foreign_keys=ON`` (ci_safe): the Scenario World's migrated schema;
  * PostgreSQL (the production database): opt-in on a SCRATCH database, as ``test_reminder_schedule_postgres.py`` (set
    ``ZOE_TEST_PG_URL`` to a disposable database migrated to head, e.g. ``scripts/perf/harness_scratch.py up``; never the live one).

Control (run once by hand when written, then restored): with ``ensure_user_row`` replaced by a no-op the same call raises the FK
error on both databases, which is the 500 on main. Invented members only.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import uuid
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


# ── PostgreSQL (opt-in, scratch only) ──────────────────────────────────────────────────────────────────────────────────────────
# Only ``ZOE_TEST_PG_URL`` is read (never ``POSTGRES_URL``, so a shell that exports the live URL cannot reach here). The URL must be
# PROVEN scratch before anything connects: not the live server by host and port (the live DSN is loaded the way
# ``scripts/perf/harness_scratch.py`` loads it: ``ZOE_LIVE_DSN`` and the ``POSTGRES_URL`` of the repo-root and service ``.env`` files, of
# this tree and of the main checkout; the value is never printed) AND a database whose name carries the scratch marker.
URL = os.environ.get("ZOE_TEST_PG_URL")
REQUIRED = bool(os.environ.get("ZOE_REQUIRE_PG_TESTS"))
if REQUIRED:
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
needs_pg = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")
SCRATCH_DB_MARKERS = ("zoe_scratch", "scratch")


def _harness():
    sys.path[:0] = [str(HERE.parents[2] / "scripts" / "perf")]
    try:
        import harness_scratch
        return harness_scratch
    finally:
        sys.path.pop(0)


def live_dsns() -> list:
    """Every live DSN this box can name, by the harness's own loader (names of files only; values stay in memory)."""
    hs, found = _harness(), []
    if os.environ.get("ZOE_LIVE_DSN"):
        found.append(os.environ["ZOE_LIVE_DSN"])
    dirs = [HERE.parent]                                                      # this tree's services/zoe-data
    try:
        import subprocess
        common = subprocess.run(["git", "-C", str(HERE), "rev-parse", "--git-common-dir"], capture_output=True, text=True,
                                timeout=10).stdout.strip()
        if common:
            dirs.append((Path(HERE) / common).resolve().parent / "services" / "zoe-data")    # the main checkout (the live one)
    except Exception:  # noqa: BLE001 - no git: the host/port rule and the name marker still apply
        pass
    for d in dirs:
        dsn = hs.service_env(d).get("POSTGRES_URL")
        if dsn:
            found.append(dsn)
    return found


def assert_scratch_dsn(url: str, live: list) -> None:
    """Refuse unless ``url`` is provably a scratch database: not the live server (any database on a live DSN's host and port, nor the
    default local port), and a database name with the scratch marker."""
    hs = _harness()
    if not url:
        raise RuntimeError("refusing: no database URL")
    for dsn in [None, *live]:
        hs.assert_not_live(url, dsn)
    name = hs.dsn_identity(url)[2]
    if not name.startswith(SCRATCH_DB_MARKERS):
        raise RuntimeError("refusing: the database name carries no scratch marker (zoe_scratch... / scratch...)")
    for dsn in live:
        if hs.dsn_identity(url)[:2] == hs.dsn_identity(dsn)[:2]:
            raise RuntimeError("refusing: that URL shares a host and port with the live database")


@pytest.mark.ci_safe
def test_the_postgres_guard_refuses_anything_live_looking_and_accepts_scratch():
    live = ["postgresql://zoe:x@db.example.invalid:6543/zoe"]
    refused = [
        "postgresql://zoe:x@127.0.0.1:5432/zoe_scratch",            # the live port on this box, whatever the name
        "postgresql://zoe:x@127.0.0.1:5432/zoe",
        "postgresql://zoe:x@db.example.invalid:6543/zoe_scratch",    # the live server (host and port), scratch-looking name
        "postgresql://zoe:x@db.example.invalid:6543/zoe",
        "postgresql://zoe:x@other.example.invalid:6000/zoe",         # another server, but no scratch marker
        "postgresql://zoe:x@127.0.0.1:50105/zoe",                   # a local scratch port, but not a scratch database name
        "",
    ]
    for url in refused:
        with pytest.raises((RuntimeError, _harness().Refused)):
            assert_scratch_dsn(url, live)
    assert_scratch_dsn("postgresql://zoe_scratch:x@127.0.0.1:50105/zoe_scratch", live)      # what harness_scratch.py up makes


@pytest.fixture
async def pg(quiet):
    asyncpg = pytest.importorskip("asyncpg")
    assert_scratch_dsn(URL, live_dsns())                                       # before anything connects
    import db_pool

    conn = await asyncpg.connect(URL)
    uid = "pgtest-" + uuid.uuid4().hex[:10]
    try:
        assert await conn.fetchval("SELECT count(*) FROM users WHERE id=$1", uid) == 0
        yield type("PG", (), {"conn": conn, "uid": uid, "db": db_pool.AsyncpgCompat(conn), "asyncpg": asyncpg})
    finally:
        await conn.execute("DELETE FROM notifications WHERE user_id=$1", uid)
        await conn.execute("DELETE FROM reminders WHERE user_id=$1", uid)
        await conn.execute("DELETE FROM users WHERE id=$1", uid)
        await conn.close()


@needs_pg
async def test_postgres_new_member_first_reminder_succeeds(pg):
    made = await rs.create_reminder_record(_payload(), user={"user_id": pg.uid, **USER}, db=pg.db, schedule=False)
    assert made["user_id"] == pg.uid
    assert await pg.conn.fetchval("SELECT count(*) FROM reminders WHERE user_id=$1", pg.uid) == 1
    assert await pg.conn.fetchval("SELECT count(*) FROM users WHERE id=$1", pg.uid) == 1


@needs_pg
async def test_control_postgres_without_the_ensure_it_is_the_500(pg, monkeypatch):
    monkeypatch.setattr(rs, "ensure_user_row", _noop)
    with pytest.raises(pg.asyncpg.ForeignKeyViolationError, match="reminders_user_id_fkey"):
        await rs.create_reminder_record(_payload(), user={"user_id": pg.uid, **USER}, db=pg.db, schedule=False)
