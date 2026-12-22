"""Two requests creating the same conversation id at once, on REAL PostgreSQL: the one that loses the insert is refused.

``routers.chat._ensure_user_and_chat_session`` is THE way a turn obtains its conversation (get or create, then verify). Forced
interleaving, no sleeps: the first request's existence check runs (the id is absent) and is then HELD while the second request
runs its whole get-or-create on its own connection; then the first resumes, its insert conflicts, and it must re-read the
winner's row and refuse. Both orders and both caller kinds; the same caller racing itself continues its own conversation.

Opt-in, against a THROWAWAY database only (its name must contain "test" or "scratch"; anything else is refused):

    ZOE_TEST_PG_URL=postgresql://... python3 -B -m pytest -p no:cacheprovider -q services/zoe-data/tests/test_chat_owner_race_postgres.py

Run it from the repo root. ``ZOE_REQUIRE_PG_TESTS=1`` makes a missing URL a failure instead of a skip. Each test runs in its OWN
new schema holding only ``users`` / ``chat_sessions`` (migration 0001's text plus 0003's ``metadata`` column) /
``chat_messages``, dropped with CASCADE at teardown. Synthetic ids only.

Negative control (run by hand when written): with the member branch returning straight after its insert (no re-read), the
member-loses case proceeded into the other caller's conversation and failed.
"""
from __future__ import annotations

import asyncio
import contextlib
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
import routers.chat as chat_router  # noqa: E402

_INITIAL = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0001_initial_schema.py"
A, B = "member-ari", "member-bex"
SID = "ask_racepg01"


def _create_sql(table: str) -> str:
    text = _INITIAL.read_text(encoding="utf-8")
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\s*\(", text)
    assert m, f"no CREATE TABLE for {table}"
    depth, i = 1, m.end()
    while depth:
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
    return text[m.start():i]


class _Held:
    """One request's FIRST existence check runs, then waits for the gate."""

    def __init__(self, inner, state):
        self.inner, self.state = inner, state

    async def execute(self, sql, params=()):
        if (not self.state["held"] and asyncio.current_task() is self.state["task"]
                and sql.startswith("SELECT user_id, updated_at, metadata FROM chat_sessions")):
            self.state["held"] = True
            cur = await self.inner.execute(sql, params)
            await self.state["gate"].wait()
            return cur
        return await self.inner.execute(sql, params)

    async def commit(self):
        await self.inner.commit()


@pytest.fixture
async def schema(monkeypatch):
    name = (urlparse(URL).path or "").lstrip("/").lower()
    if "test" not in name and "scratch" not in name:
        pytest.fail("refusing to run: the database name contains neither 'test' nor 'scratch' (throwaway databases only)")
    sch = "rc_" + uuid.uuid4().hex[:12]
    admin = await asyncpg.connect(URL)
    await admin.execute(f'CREATE SCHEMA "{sch}"')
    conns = []

    async def connect():
        c = await asyncpg.connect(URL, server_settings={"search_path": sch})
        conns.append(c)
        return c

    c = await connect()
    for table in ("users", "chat_sessions", "chat_messages"):
        await c.execute(_create_sql(table))
    await c.execute("ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS metadata TEXT")
    state = {"held": False, "task": None, "gate": asyncio.Event()}

    @contextlib.asynccontextmanager
    async def ctx():
        yield _Held(db_pool.AsyncpgCompat(await connect()), state)

    monkeypatch.setattr(chat_router, "get_db_ctx", ctx)
    try:
        yield c, state
    finally:
        for conn in conns:
            await conn.close()
        await admin.execute(f'DROP SCHEMA "{sch}" CASCADE')
        await admin.close()


async def _one(who):
    uid, sitting = who
    try:
        await chat_router._ensure_user_and_chat_session(SID, uid, **({} if sitting is None else {"sitting": sitting}))
        return None
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "detail", repr(exc))


async def _race(state, first, second):
    t1 = asyncio.ensure_future(_one(first))
    state["task"] = t1
    while not state["held"]:
        await asyncio.sleep(0)
    e2 = await _one(second)
    state["gate"].set()
    return await t1, e2


RACES = {
    "accountless-wins-member-loses": (("guest", "sit-one"), (A, None)),
    "member-wins-accountless-loses": ((A, None), ("guest", "sit-one")),
    "member-a-vs-member-b": ((A, None), (B, None)),
    "sitting-1-vs-sitting-2": (("guest", "sit-one"), ("guest", "sit-two")),
}


@pytest.mark.parametrize("case", sorted(RACES))
async def test_the_loser_of_a_create_race_is_refused_and_gets_nothing(schema, case):
    c, state = schema
    winner, loser = RACES[case]
    loser_err, winner_err = await _race(state, first=loser, second=winner)
    assert winner_err is None
    assert loser_err == "Not your chat session", loser_err
    row = await c.fetchrow("SELECT user_id, metadata FROM chat_sessions WHERE id = $1", SID)
    assert row["user_id"] == winner[0]
    if winner[1]:
        assert json.loads(row["metadata"]) == {"sitting": winner[1]}
    assert await c.fetchval("SELECT COUNT(*) FROM chat_messages WHERE session_id = $1", SID) == 0


@pytest.mark.parametrize("who", [(A, None), ("guest", "sit-one")])
async def test_a_caller_racing_itself_continues_its_own_conversation(schema, who):
    c, state = schema
    assert await _race(state, first=who, second=who) == (None, None)
    assert await c.fetchval("SELECT user_id FROM chat_sessions WHERE id = $1", SID) == who[0]
