"""Forget reaches ``ambient_memory`` and its keyword index (``ambient_forget.py``).

Before: the brain's ``ambient_search`` tool (``mcp_server.py``) read back room speech a member had asked Zoe to forget, because no
forget path deleted ambient rows (``forget_reach`` listed the table as a gap). Each forget path is driven through its REAL entry
point and the read-back is the REAL ``ambient_search`` tool (``mcp_server._execute_tool``):

  * member erase   ``MemoryService.delete_user``                      -> every row of the member goes; another member's stays
  * entity forget  ``memory_forget_entity`` -> the cascade's step      -> the member's rows naming the name go; durable retry
  * topic forget   ``forget_topic.execute``                           -> the member's rows holding the whole topic go
  * serving        ``ambient_search`` drops a row naming something the member forgot (``ambient_forget.unforgotten``): a pending
                   retry's row and a segment filed after the forget are never served; a ledger outage serves nothing

The store is SQLite (the 0001 + 0017 shape). Postgres's keyword index is ``search_vector``, a GENERATED column of the same row
(alembic 0002), so it goes with the row; ``_RawConn`` stands in for the tool's Postgres connection and answers its
``search_vector @@ plainto_tsquery($1)`` the way Postgres does for these fixtures (every query word in the transcript), over the
same SQLite rows, honouring the tool's own ``m.user_id`` filter. Invented names and ids only.

Negative control (run by hand, 2026-12-20): with the product change taken out (origin/main's ``memory_service.py``,
``memory_forget_cascade.py`` and ``forget_topic.py``), all six tests fail: each forgotten transcript is still returned, nothing is
owed, and nothing fails closed.
"""
from __future__ import annotations

import contextlib
import re

import aiosqlite
import pytest

import ambient_forget
import db_pool
import forget_topic
import memory_forget_cascade as cascade
import memory_service
from forgotten_support import FRIEND, OTHER, USER, ledger_env, no_offers, open_forgotten_db, svc, use_db  # noqa: F401 - fixtures
from memory_service import MemoryService
from test_forget_durable_ledger import _forget, _teach

pytestmark = pytest.mark.ci_safe

DDL = """CREATE TABLE ambient_memory (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT DEFAULT CURRENT_TIMESTAMP, panel_id TEXT,
room TEXT, transcript TEXT NOT NULL, speaker_id TEXT, duration_seconds REAL, source TEXT DEFAULT 'ambient', embedding BLOB, user_id TEXT)"""
MINE_NAME = f"we should ask {FRIEND} about the boat trip"
MINE_TOPIC = "the plumber is coming about the leaking shed roof"
MINE_OTHER = "the bins go out on thursday"
THEIRS = f"{FRIEND} said the boat trip and the leaking shed roof can wait"
COLS = ("id", "timestamp", "panel_id", "room", "speaker_id", "transcript")


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(cascade, "RETRY_DELAY_S", 0)


async def _ambient(monkeypatch):
    db = await aiosqlite.connect(":memory:")
    await db.execute(DDL)
    for uid, text in ((USER, MINE_NAME), (USER, MINE_TOPIC), (USER, MINE_OTHER), (OTHER, THEIRS)):
        await db.execute("INSERT INTO ambient_memory (panel_id, room, transcript, user_id) VALUES ('panel-x', 'den', ?, ?)", (text, uid))
    await db.commit()

    @contextlib.asynccontextmanager
    async def ctx():
        yield db

    monkeypatch.setattr(ambient_forget, "_db", ctx)
    return db


class _RawConn:
    def __init__(self, db):
        self.db = db

    async def fetch(self, sql, *params):
        assert "search_vector @@ plainto_tsquery('english', $1)" in sql
        uid = params[int(re.search(r"m\.user_id = \$(\d+)", sql).group(1)) - 1]
        words = re.findall(r"[a-z0-9]+", params[0].lower())
        cur = await self.db.execute(f"SELECT {', '.join(COLS)} FROM ambient_memory WHERE user_id = ?", (uid,))
        return [dict(zip(COLS, r)) for r in await cur.fetchall() if set(words) <= set(re.findall(r"[a-z0-9]+", r[5].lower()))]


class _ActorRoleDb:
    async def execute(self, *_a, **_k):
        class _C:
            async def fetchone(self):
                return None
        return _C()


async def _raw(db, user: str) -> list:
    cur = await db.execute("SELECT transcript FROM ambient_memory WHERE user_id = ? ORDER BY id", (user,))
    return [r[0] for r in await cur.fetchall()]


async def _search(db, user: str, query: str) -> list:
    import mcp_server

    @contextlib.asynccontextmanager
    async def raw():
        yield _RawConn(db)

    saved = db_pool.get_db_ctx
    db_pool.get_db_ctx = raw
    try:
        out = await mcp_server._execute_tool(db=_ActorRoleDb(), name="ambient_search", args={"_user_id": user, "query": query})
    finally:
        db_pool.get_db_ctx = saved
    assert "error" not in out, out
    return [r["transcript"] for r in out["results"]]


# ── member erase ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _bare_service(monkeypatch, tmp_path) -> MemoryService:
    s = MemoryService(data_dir=str(tmp_path / "palace"))
    monkeypatch.setattr(s, "_list_ids_for_user", lambda uid: [])
    monkeypatch.setattr(s, "_delete_audit_for_user_sync", lambda uid: 0)
    monkeypatch.setattr(memory_service, "_invalidate_agent_user_facts_cache", lambda uid: None)
    return s


@pytest.mark.asyncio
async def test_member_erase_removes_every_ambient_row_of_the_member_and_no_other(monkeypatch, tmp_path):
    db = await _ambient(monkeypatch)
    try:
        assert await _search(db, USER, "boat trip") == [MINE_NAME]                       # the precondition: it reads back
        await _bare_service(monkeypatch, tmp_path).delete_user(USER, actor="admin")
        for q in ("boat trip", "shed roof", "bins"):
            assert await _search(db, USER, q) == []
        assert await _search(db, OTHER, "boat trip") == [THEIRS]                        # another member's row is untouched
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_member_erase_fails_closed_when_the_ambient_store_fails(monkeypatch, tmp_path):
    async def down(_uid):
        raise ConnectionError("store lost")

    monkeypatch.setattr(ambient_forget, "forget_user", down)
    with pytest.raises(memory_service.MemoryServiceError, match="ambient memory erasure failed"):
        await _bare_service(monkeypatch, tmp_path).delete_user(USER, actor="admin")


# ── entity forget ("forget Dana") ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_entity_forget_removes_the_members_rows_naming_it(svc, monkeypatch, no_offers):
    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    try:
        use_db(monkeypatch, store)
        await _teach(svc)
        assert await _search(db, USER, FRIEND) == [MINE_NAME]
        await _forget()
        assert await _search(db, USER, FRIEND) == [] and await _search(db, USER, "boat trip") == []
        assert await _search(db, USER, "bins") == [MINE_OTHER]                          # an unrelated row of the member stays
        assert await _search(db, OTHER, FRIEND) == [THEIRS]                             # another member's row is never touched
    finally:
        await db.close()
        await store.close()


@pytest.mark.asyncio
async def test_entity_forget_failure_is_owed_and_the_retry_finishes_it(svc, monkeypatch, no_offers):
    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    real = ambient_forget.erase_entity
    try:
        use_db(monkeypatch, store)
        await _teach(svc)

        async def down(*_a, **_k):
            raise ConnectionError("store lost")

        monkeypatch.setattr(ambient_forget, "erase_entity", down)
        await _forget()
        import memory_forgotten

        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == ["ambient_memory"]
        assert await _raw(db, USER) == [MINE_NAME, MINE_TOPIC, MINE_OTHER]              # the row is still stored: owed ...
        assert await _search(db, USER, FRIEND) == []                                    # ... and never served meanwhile
        assert await _search(db, USER, "bins") == [MINE_OTHER]
        monkeypatch.setattr(ambient_forget, "erase_entity", real)
        await cascade.retry_pending(USER, db=store)
        assert await _search(db, USER, FRIEND) == []
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == []
        assert await _search(db, OTHER, FRIEND) == [THEIRS]
    finally:
        await db.close()
        await store.close()


@pytest.mark.asyncio
async def test_a_segment_filed_after_the_forget_is_never_served(svc, monkeypatch, no_offers):
    """A segment still being transcribed when the forget ran lands AFTER it (the write path does not re-check). The search withholds
    it at the point of serving; another member's matching row (they forgot nothing) is still served."""
    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    try:
        use_db(monkeypatch, store)
        await _teach(svc)
        await _forget()
        late = f"later on {FRIEND} rang about the boat trip"
        await db.execute("INSERT INTO ambient_memory (transcript, user_id) VALUES (?, ?)", (late, USER))
        await db.commit()
        assert late in await _raw(db, USER)                                              # it is stored ...
        assert await _search(db, USER, FRIEND) == [] and await _search(db, USER, "rang") == []   # ... and never served
        assert await _search(db, OTHER, FRIEND) == [THEIRS]
    finally:
        await db.close()
        await store.close()


@pytest.mark.asyncio
async def test_a_ledger_outage_serves_nothing(monkeypatch):
    import memory_forgotten

    db = await _ambient(monkeypatch)
    try:
        async def down(*_a, **_k):
            raise memory_forgotten.LedgerUnavailable("ledger down")

        monkeypatch.setattr(memory_forgotten, "active_hashes", down)
        import mcp_server

        @contextlib.asynccontextmanager
        async def raw():
            yield _RawConn(db)

        monkeypatch.setattr(db_pool, "get_db_ctx", raw)
        out = await mcp_server._execute_tool(db=_ActorRoleDb(), name="ambient_search", args={"_user_id": USER, "query": "bins"})
        assert "results" not in out and "error" in out
    finally:
        await db.close()


# ── topic forget ("forget what I told you about the shed roof") ──────────────────────────────────────────────────────

@pytest.fixture
def topic_svc(monkeypatch):
    import exact_words
    import turn_forget
    from test_memory_authority import _Col

    for k in ("ZOE_MEMORY_AUTHORITY", "ZOE_AFFECT_CONSENT_GATE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    s = MemoryService(data_dir="/nonexistent/zoe-test-ambient-forget")
    col = _Col()
    s._collection = lambda: col

    async def no_audit(**_kw):
        return None

    async def opted_in(_uid):
        return False

    s._append_audit = no_audit
    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    turn_forget.reset()
    exact_words.set_backend(exact_words.MemoryBackend())
    yield s
    exact_words.set_backend(None)
    turn_forget.reset()


@pytest.mark.asyncio
async def test_topic_forget_removes_the_members_rows_holding_the_topic(topic_svc, monkeypatch):
    db = await _ambient(monkeypatch)
    try:
        assert await _search(db, USER, "shed roof") == [MINE_TOPIC]
        reply = await forget_topic.execute(USER, "the leaking shed roof")
        assert await _search(db, USER, "shed roof") == [] and await _search(db, USER, "plumber") == []
        assert reply.startswith("Done") and "nothing was changed" not in reply      # never "nothing changed" after a delete
        assert await _search(db, USER, "boat trip") == [MINE_NAME]                     # not every word: the row stays
        assert await _search(db, OTHER, "shed roof") == [THEIRS]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_topic_forget_with_a_failed_ambient_erase_still_runs_but_is_not_confirmed(topic_svc, monkeypatch):
    await topic_svc.ingest("User's shed roof is leaking and the plumber is coming", user_id=USER, source="brain_tool")

    async def down(*_a, **_k):
        raise ConnectionError("store lost")

    monkeypatch.setattr(ambient_forget, "erase_topic", down)
    reply = await forget_topic.execute(USER, "the leaking shed roof")
    assert "can't say that's forgotten" in reply                                       # honest: not confirmed, repeat finishes it
    live = [r.text for r in await topic_svc.list_by_status(user_id=USER, status="approved")]
    assert not any("shed roof" in t for t in live)                                     # the rest of the forget was not blocked


@pytest.mark.asyncio
async def test_a_parked_topic_erase_is_finished_by_id_and_only_for_its_member(monkeypatch):
    """With the Zoe OS shadow on, the topic forget parks the ambient ids (``plan_only``: nothing deleted) and the replay
    (``turn_forget.finish_parked``) deletes exactly those rows of that member."""
    import turn_forget

    db = await _ambient(monkeypatch)
    try:
        ids = await ambient_forget.erase_topic(USER, lambda text: "shed roof" in text, plan_only=True)
        assert len(ids) == 1 and await _search(db, USER, "shed roof") == [MINE_TOPIC]       # planning only reads
        theirs = await ambient_forget.erase_topic(OTHER, lambda text: "shed roof" in text, plan_only=True)
        assert await turn_forget.finish_parked(USER, {"ambient": ids + theirs}) == {}
        assert await _search(db, USER, "shed roof") == []
        assert await _search(db, OTHER, "shed roof") == [THEIRS]                            # another member's id never erases theirs
    finally:
        await db.close()
