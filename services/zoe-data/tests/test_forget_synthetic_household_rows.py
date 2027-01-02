"""forget-synthetic deletes a made-up test user's OWN private household rows, and nothing else (``synthetic_household.purge``).

Driven through the REAL route on SQLite with foreign keys on; the memory service is faked at its edge. The checks at the top use only
the compat ``execute``, so ``test_forget_synthetic_household_rows_postgres.py`` runs the same ones on the migrated schema.
Controls: everything a neighbour owns or shares is compared byte for byte; a loosened rule (no "still private") does remove the
shared rows; a failure half way through removes nothing. The second half: a test user's list change never reaches the household's
screens, and a real member's push is exactly what it was. Invented names and ids only."""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3

import pytest

import db_compat
import proactive.triggers.reminders as rem
import synthetic_household
import user_filters
from proactive.scheduler import CancelResult
from test_forget_synthetic_users_row import REFUSED, _Sqlite
from test_memory_forget_synthetic import HDR, _post, svc  # noqa: F401  (svc is a fixture)

pytestmark = pytest.mark.ci_safe

SYNTH, MEMBER = "demo_ztest_0a1b2c3d", "member-ari"
TABLES = ("lists", "list_items", "notes", "reminders", "proactive_pending", "proactive_scheduled")


# ---- shared with the Postgres file ---------------------------------------------------------------------------------------------------
async def add(db, table, **row):
    await db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


async def add_user(db, uid):
    await add(db, "users", id=uid, name=uid, role="member")


async def seed(db, who, tag, visibility="personal"):
    """One of everything ``who`` can own; the item and the note twice, the second soft-deleted. 6 household rows and 2 sends."""
    await add(db, "lists", id=f"{tag}-list", user_id=who, name=f"Personal {tag}", list_type="personal", visibility=visibility)
    for n, gone in ((1, 0), (2, 1)):
        await add(db, "list_items", id=f"{tag}-item{n}", list_id=f"{tag}-list", text="plumquat chutney", deleted=gone)
        await add(db, "notes", id=f"{tag}-note{n}", user_id=who, content="an invented note", visibility=visibility, deleted=gone)
    await add(db, "reminders", id=f"{tag}-rem", user_id=who, title="polish the sundial", visibility=visibility)
    await add(db, "proactive_pending", id=f"{tag}-pend", user_id=who, message="m", trigger_type="reminder", item_id=f"{tag}-rem",
              expires_at="2041-03-15T00:00:00Z")
    await add(db, "proactive_scheduled", id=f"{tag}-send", user_id=who, message="m", send_at="2041-03-14T07:00:00Z",
              item_id=f"{tag}-rem", apscheduler_job_id=f"job-{tag}")
    await db.commit()


async def rows(db, *tags):
    """Every row, whole, whose id starts with one of ``tags``."""
    out = {}
    for t in TABLES:
        got = [tuple(r) for r in await (await db.execute(f"SELECT * FROM {t} ORDER BY id")).fetchall()]
        out[t] = [r for r in got if str(r[0]).startswith(tags)]
    return out


def ids(found):
    return sorted(str(r[0]) for got in found.values() for r in got)


async def check_only_its_own_private_rows_go(db, purge, synth, member, tag=""):
    await seed(db, synth, f"{tag}s")
    await seed(db, member, f"{tag}m")
    await seed(db, member, f"{tag}f", visibility="family")
    before = await rows(db, f"{tag}m", f"{tag}f")
    assert len(ids(before)) == 16
    assert await purge() == {"removed": 6, "left": 0}
    assert ids(await rows(db, f"{tag}s")) == []
    assert await rows(db, f"{tag}m", f"{tag}f") == before                    # a neighbour's rows: byte for byte
    assert await purge() == {"removed": 0, "left": 0}                       # idempotent
    assert await rows(db, f"{tag}m", f"{tag}f") == before


async def check_shared_rows_stay_and_are_reported(db, purge, synth, member, tag=""):
    await seed(db, synth, f"{tag}s")
    await seed(db, synth, f"{tag}x", visibility="family")                    # its own, shared with the household: 6 rows + 2 sends
    await add(db, "lists", id=f"{tag}a-list", user_id=synth, name="Tasks", list_type="tasks", visibility="personal")
    await add(db, "list_items", id=f"{tag}a-given", list_id=f"{tag}a-list", text="t", assigned_to=member)    # given to a member
    await add(db, "list_items", id=f"{tag}a-own", list_id=f"{tag}a-list", text="t", assigned_to=synth)
    await seed(db, member, f"{tag}m")
    await add(db, "list_items", id=f"{tag}m-given", list_id=f"{tag}m-list", text="t", assigned_to=synth)     # on a member's list
    kept = await rows(db, f"{tag}x", f"{tag}m")
    assert await purge() == {"removed": 6 + 1, "left": 8 + 2 + 1}
    assert ids(await rows(db, f"{tag}s")) == [] and ids(await rows(db, f"{tag}a")) == [f"{tag}a-given", f"{tag}a-list"]
    assert await rows(db, f"{tag}x", f"{tag}m") == kept
    assert await purge() == {"removed": 0, "left": 11}


async def check_a_failure_removes_nothing(db, synth, monkeypatch, tag=""):
    await seed(db, synth, f"{tag}s")
    before = {t: r for t, r in (await rows(db, f"{tag}s")).items() if t != "proactive_scheduled"}    # (its job goes first)
    with monkeypatch.context() as mp, pytest.raises(Exception, match="no_such_table"):
        mp.setattr(synthetic_household, "SENDS", ("no_such_table",))         # fails after every household delete
        await synthetic_household.purge(db, synth)
    after = await rows(db, f"{tag}s")
    assert {t: after[t] for t in before} == before


# ---- SQLite, through the route -------------------------------------------------------------------------------------------------------
class Sqlite(_Sqlite):
    async def rollback(self):
        self.conn.rollback()


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = Sqlite(str(tmp_path / "zoe.db"))
    d.conn.row_factory = sqlite3.Row
    own = "user_id TEXT NOT NULL REFERENCES users(id)"
    shown = "visibility TEXT NOT NULL DEFAULT 'personal', deleted INTEGER DEFAULT 0"
    d.conn.executescript(f"""
        CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member');
        CREATE TABLE lists (id TEXT PRIMARY KEY, {own}, name TEXT, list_type TEXT, {shown});
        CREATE UNIQUE INDEX idx_lists_active_user_lower_name ON lists (user_id, lower(name)) WHERE deleted = 0;   -- as migrated
        CREATE TABLE list_items (id TEXT PRIMARY KEY, list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE, text TEXT,
                                 assigned_to TEXT REFERENCES users(id), deleted INTEGER DEFAULT 0);
        CREATE TABLE notes (id TEXT PRIMARY KEY, {own}, content TEXT, {shown});
        CREATE TABLE reminders (id TEXT PRIMARY KEY, {own}, title TEXT, {shown});
        CREATE TABLE proactive_pending (id TEXT PRIMARY KEY, {own}, message TEXT, trigger_type TEXT, item_id TEXT, expires_at TEXT);
        CREATE TABLE proactive_scheduled (id TEXT PRIMARY KEY, {own}, message TEXT, send_at TEXT, item_id TEXT,
                                          apscheduler_job_id TEXT, fired INTEGER DEFAULT 0);
    """)
    d.jobs = []
    monkeypatch.setattr(rem, "cancel_job", lambda job_id: d.jobs.append(job_id) or CancelResult.REMOVED)

    @contextlib.asynccontextmanager
    async def fake():
        yield d
    monkeypatch.setattr(db_compat, "get_compat_db", fake)
    asyncio.run(add_user(d, SYNTH))
    asyncio.run(add_user(d, MEMBER))
    d.conn.commit()
    return d


async def _route():
    r = await asyncio.to_thread(_post, SYNTH, HDR)
    assert r.status_code == 200, r.text
    return r.json()["household_rows"]


def test_only_its_own_private_rows_go(svc, db):  # noqa: F811
    asyncio.run(check_only_its_own_private_rows_go(db, _route, SYNTH, MEMBER))
    assert db.jobs == ["job-s"]                                # its reminder's job is cancelled, no one else's
    assert db.users() == [MEMBER]                              # nothing holds the users row any more: the last step removed it


def test_shared_rows_stay_and_are_reported(svc, db):  # noqa: F811
    asyncio.run(check_shared_rows_stay_and_are_reported(db, _route, SYNTH, MEMBER))
    assert db.jobs == ["job-s"] and db.users() == [SYNTH, MEMBER]      # a shared reminder keeps its send; the users row stays


def test_control_without_the_private_rule_the_shared_rows_would_go(svc, db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(synthetic_household, "_PRIVATE", "user_id = ?")
    with pytest.raises(AssertionError):
        asyncio.run(check_shared_rows_stay_and_are_reported(db, _route, SYNTH, MEMBER))


def test_a_failure_removes_nothing_and_the_answer_leaves_the_count_out(svc, db, monkeypatch):  # noqa: F811
    asyncio.run(check_a_failure_removes_nothing(db, SYNTH, monkeypatch))
    db.conn.execute("DROP TABLE proactive_pending")
    db.conn.commit()
    r = _post(SYNTH, HDR)
    assert r.status_code == 200 and "household_rows" not in r.json() and r.json()["users_row"]["kept"] == 1


@pytest.mark.parametrize("uid", REFUSED + ["", None])
def test_any_other_id_is_refused_by_the_purge_itself(db, uid):
    """Not only by the route: a caller added later cannot aim it at a member."""
    asyncio.run(seed(db, MEMBER, "m"))
    before = asyncio.run(rows(db, "m"))
    with pytest.raises(ValueError):
        asyncio.run(synthetic_household.purge(db, uid))
    assert asyncio.run(rows(db, "m")) == before and db.jobs == []


@pytest.mark.parametrize("uid", REFUSED)
def test_the_route_refuses_before_any_household_row(svc, db, uid):  # noqa: F811
    if uid != MEMBER:
        asyncio.run(add_user(db, uid))
    asyncio.run(seed(db, uid, "m"))
    db.conn.commit()
    before = asyncio.run(rows(db, "m"))
    assert _post(uid.replace(" ", "%20"), HDR).status_code == 403
    assert asyncio.run(rows(db, "m")) == before


def test_an_allow_listed_id_keeps_its_rows(svc, db, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_SYNTHETIC_USER_ALLOWLIST", SYNTH)
    asyncio.run(seed(db, SYNTH, "s"))
    db.conn.commit()
    assert _post(SYNTH, HDR).status_code == 403 and len(ids(asyncio.run(rows(db, "s")))) == 8


# ---- a test user's list change is not pushed to the household's screens --------------------------------------------------------------
PEOPLE = [MEMBER, "panel", "guest", "demo_user", "demographic", None]


@pytest.fixture
def pushed(monkeypatch):
    import mcp_server

    seen = []

    async def push(channel, event_type, data):
        seen.append((channel, event_type, data))
    monkeypatch.setattr(mcp_server, "_notify_ui", push)
    return seen


@pytest.mark.parametrize("who", PEOPLE + [SYNTH])
def test_the_spoken_list_push(pushed, who):
    import intent_router

    data = {"action": "item_added", "list_id": "L1", "item": {"id": "I1", "text": "plumquat chutney"}, "actor": who}
    asyncio.run(intent_router._notify_lists_ui("list_updated", dict(data)))
    asyncio.run(intent_router._notify_lists_ui("list_updated", {"list_id": "L1"}))              # no actor named: as before
    assert pushed == ([] if who == SYNTH else [("lists", "list_updated", data)]) + [("lists", "list_updated", {"list_id": "L1"})]


@pytest.mark.parametrize("who", [MEMBER, SYNTH])
def test_the_brain_tools_list_push(pushed, monkeypatch, who):
    import list_service
    import mcp_server

    async def actor(*_a, **_k):
        return {"user_id": who}

    async def added(*_a, **_k):
        return {"list_id": "L1", "item_id": "I1", "added": ["milk"], "already": []}

    async def quiet(*_a, **_k):
        return None

    class Found:
        def execute(self, *_a):
            async def run():
                return self
            return run()

        async def fetchone(self):
            return {"id": "I1", "list_id": "L1"}
        commit = quiet
    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", actor)
    monkeypatch.setattr(list_service, "add_items_to_list", added)
    monkeypatch.setattr(mcp_server, "set_item_checked", quiet)
    monkeypatch.setattr(mcp_server, "note_item_left", quiet)
    out = [asyncio.run(mcp_server._execute_tool(Found(), name, args)) for name, args in (
        ("list_add_item", {"text": "milk", "list_type": "personal"}), ("list_remove_item", {"item_text": "milk", "list_type": "personal"}))]
    assert [o["status"] for o in out] == ["added", "completed"]                              # the change itself is made either way
    assert pushed == ([] if who == SYNTH else [
        ("lists", "list_updated", {"action": "item_added", "list_id": "L1", "item": {"id": "I1", "text": "milk"}}),
        ("lists", "list_updated", {"action": "item_completed", "list_id": "L1", "item_id": "I1"})])


@pytest.mark.parametrize("who", [MEMBER, SYNTH])
def test_the_spoken_share_push(pushed, monkeypatch, who):
    import list_sharing
    import skybridge_service as sky

    async def shared(*_a, **_k):
        return {"status": "shared", "name": "Personal"}
    monkeypatch.setattr(list_sharing, "set_list_visibility", shared)
    monkeypatch.setattr(sky, "_context_list_hint", lambda _c: ("L1", None))
    monkeypatch.setattr(sky.write_receipts, "record", lambda *_a: None)

    class Db:
        async def commit(self):
            return None
    out = asyncio.run(sky._resolve_list_share(sky.SkybridgeIntent(domain="lists", action="share_list"), who, Db(), {}))
    assert out["handled"] is True
    assert pushed == ([] if who == SYNTH else [("lists", "list_updated", {"action": "list_shared", "list_id": "L1"})])


def test_harness_ids_are_exactly_the_erasable_ones():
    assert user_filters.is_harness_user(SYNTH) and not any(user_filters.is_harness_user(u) for u in PEOPLE + REFUSED + [""])
