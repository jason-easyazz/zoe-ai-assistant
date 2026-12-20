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
        assert await _raw(db, USER) == []                                               # the rows are GONE, not just unserved
        assert await _raw(db, OTHER) == [THEIRS]                                        # another member's row is untouched
        for q in ("boat trip", "shed roof", "bins"):
            assert await _search(db, USER, q) == []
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
        assert await _raw(db, USER) == [MINE_TOPIC, MINE_OTHER]                        # the row naming it is GONE; the rest stays
        assert await _raw(db, OTHER) == [THEIRS]                                        # another member's row is never touched
        assert await _search(db, USER, "boat trip") == [] and await _search(db, OTHER, FRIEND) == [THEIRS]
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
        assert await _raw(db, USER) == [MINE_TOPIC, MINE_OTHER]                        # the retry DELETED the stored row
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == []
        assert await _raw(db, OTHER) == [THEIRS]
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
        assert await _raw(db, USER) == [MINE_NAME, MINE_OTHER]                         # the topic's row is GONE; not every word: stays
        assert await _raw(db, OTHER) == [THEIRS]
        assert reply.startswith("Done") and "nothing was changed" not in reply      # never "nothing changed" after a delete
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
        assert await _raw(db, USER) == [MINE_NAME, MINE_OTHER]
        assert await _raw(db, OTHER) == [THEIRS]                                            # another member's id never erases theirs
    finally:
        await db.close()



# ── the instrument, and the bound on the event loop ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_control_a_no_op_eraser_passes_the_search_but_fails_the_raw_check(svc, monkeypatch, no_offers):
    """Why every erase test above checks the RAW table: with the serve-time shield, a search finds nothing even when the eraser
    deleted nothing. A retry whose eraser only says it worked clears the marker and passes a search check - the raw check sees it."""
    import memory_forgotten

    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    try:
        use_db(monkeypatch, store)
        await _teach(svc)

        async def says_done(*_a, **_k):
            return 1

        monkeypatch.setattr(ambient_forget, "erase_entity", says_done)
        await _forget()
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == []    # "done", marker clear ...
        assert await _search(db, USER, FRIEND) == []                                    # ... and a search-only check passes ...
        assert MINE_NAME in await _raw(db, USER)                                        # ... but the row is still stored
    finally:
        await db.close()
        await store.close()


async def _many(db, n: int, every: int) -> list:
    """``n`` rows of USER's; every ``every``-th one names FRIEND. Returns the ones that name FRIEND."""
    named = []
    for i in range(n):
        text = f"note {i} about {FRIEND} and the boat" if i % every == 0 else f"note {i} about the weather"
        named += [text] if i % every == 0 else []
        await db.execute("INSERT INTO ambient_memory (transcript, user_id) VALUES (?, ?)", (text, USER))
    await db.commit()
    return named


@pytest.mark.asyncio
async def test_a_large_row_set_is_paged_and_matched_off_the_loop_past_the_inline_budget(monkeypatch):
    import threading

    import memory_forgotten
    import provenance_answers as pa

    db = await _ambient(monkeypatch)
    try:
        named = await _many(db, 1200, 7)
        monkeypatch.setattr(ambient_forget, "PAGE_ROWS", 100)
        on_loop = []
        rx = memory_forgotten.name_pattern(FRIEND)

        def matches(text):
            on_loop.append(threading.current_thread() is threading.main_thread())
            return bool(rx.search(text))

        n = await ambient_forget._erase_matching(USER, matches, strict=True)
        assert n == len(named) + 1                                                       # + MINE_NAME
        assert sum(on_loop) <= pa.TWIN_INLINE_WORK                                       # the loop did at most the inline budget
        assert len(on_loop) == 1200 + 3                                                  # every row was matched (paged, none skipped)
        assert not any(FRIEND in t for t in await _raw(db, USER))
        assert await _raw(db, OTHER) == [THEIRS]
    finally:
        await db.close()


class _FailsPastPageOne:
    """The store connection with the reads PAST the first page failing while ``down`` (a pool lost part-way through a long scan)."""

    def __init__(self, db):
        self.db, self.down = db, True

    async def execute(self, sql, params=()):
        if self.down and sql.lstrip().startswith("SELECT") and "id > ?" in sql and params[1] > 0:
            raise ConnectionError("pool lost")
        return await self.db.execute(sql, params)

    async def commit(self):
        await self.db.commit()


@pytest.mark.asyncio
async def test_a_scan_that_fails_part_way_is_owed_and_the_retry_finishes_it(svc, monkeypatch, no_offers):
    import memory_forgotten

    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    try:
        use_db(monkeypatch, store)
        await _many(db, 30, 3)
        monkeypatch.setattr(ambient_forget, "PAGE_ROWS", 10)
        conn = _FailsPastPageOne(db)

        @contextlib.asynccontextmanager
        async def flaky():
            yield conn

        monkeypatch.setattr(ambient_forget, "_db", flaky)
        await _teach(svc)
        reply = await _forget()
        assert "forgotten 1 thing" not in reply                                          # never the complete "done" while owed
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == ["ambient_memory"]
        left = [t for t in await _raw(db, USER) if FRIEND in t]
        assert left and MINE_NAME not in left                                            # page 1 was committed; the rest is owed
        conn.down = False
        await cascade.retry_pending(USER, db=store)
        assert not any(FRIEND in t for t in await _raw(db, USER))                        # the retry finished it
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == []
        assert await _raw(db, OTHER) == [THEIRS]
    finally:
        await db.close()
        await store.close()


@pytest.mark.asyncio
async def test_a_shadow_planned_topic_forget_scans_once_and_erases_the_planned_ids(topic_svc, monkeypatch):
    """With the Zoe OS shadow planning, the topic forget's ambient ids come from ONE scan (the plan); its erase reuses them."""
    import os_shadow

    db = await _ambient(monkeypatch)
    try:
        parked = {}

        async def plan(user_id, *, rows=(), words=None):
            parked.update(await words())
            return os_shadow.Plan(user_id, None)

        async def nothing(*_a, **_k):
            return None

        monkeypatch.setattr(os_shadow, "plan_erase", plan)
        monkeypatch.setattr(os_shadow, "erase_topic", nothing)
        scans = []
        real = ambient_forget._erase_matching

        async def counted(*a, **k):
            scans.append(k.get("plan_only", False))
            return await real(*a, **k)

        monkeypatch.setattr(ambient_forget, "_erase_matching", counted)
        await forget_topic.execute(USER, "the leaking shed roof")
        assert scans == [True]                                                           # one scan, the plan's
        assert len(parked["ambient"]) == 1
        assert await _raw(db, USER) == [MINE_NAME, MINE_OTHER] and await _raw(db, OTHER) == [THEIRS]
    finally:
        await db.close()


# ── the serve-time check never runs the transcript matching on the event loop ────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_serve_check_matches_transcripts_off_the_loop(svc, monkeypatch, no_offers):
    """``ambient_search`` matches every row in a worker thread (a ``wait_for`` cannot interrupt synchronous work on the loop), and
    still withholds the forgotten row while serving the rest."""
    import threading

    import memory_forgotten
    import memory_tombstones

    store = await open_forgotten_db()
    db = await _ambient(monkeypatch)
    try:
        use_db(monkeypatch, store)
        await _teach(svc)
        await _forget()
        loop_thread = threading.get_ident()
        seen = []
        real_spans, real_name_in = memory_forgotten.spans_in, memory_tombstones.name_in

        def spy_spans(*a, **k):
            seen.append(("ledger", threading.get_ident()))
            return real_spans(*a, **k)

        def spy_name_in(*a, **k):
            seen.append(("tombstone", threading.get_ident()))
            return real_name_in(*a, **k)

        monkeypatch.setattr(memory_forgotten, "spans_in", spy_spans)
        monkeypatch.setattr(memory_tombstones, "name_in", spy_name_in)
        late = f"later on {FRIEND} rang about the boat trip"                            # filed after the forget: the serve check drops it
        await db.execute("INSERT INTO ambient_memory (transcript, user_id) VALUES (?, ?)", (late, USER))
        await db.commit()
        assert await _search(db, USER, "the") == [MINE_TOPIC, MINE_OTHER]
        assert [k for k, _t in seen].count("ledger") == 3                               # every row was matched ...
        assert [k for k, _t in seen].count("tombstone") == 2                            # (the ledger already caught the late row)
        assert loop_thread not in {t for _k, t in seen}                                 # ... and none of it on the loop
    finally:
        await db.close()
        await store.close()


@pytest.mark.asyncio
async def test_a_slow_serve_check_returns_an_error_and_no_rows_within_the_limit(monkeypatch):
    """A matcher slower than the budget: the tool answers with an error and NO rows inside the limit, the loop keeps running, and
    the abandoned worker stops at its next row (it can never hand rows back later)."""
    import asyncio
    import time

    import mcp_server
    import memory_forgotten

    db = await _ambient(monkeypatch)
    try:
        calls = []

        async def wanted(*_a, **_k):
            return frozenset({"a-forgotten-hash"})

        def slow(*_a, **_k):
            calls.append(1)
            time.sleep(0.4)
            return [], []

        monkeypatch.setattr(memory_forgotten, "configured", lambda: True)
        monkeypatch.setattr(memory_forgotten, "active_hashes", wanted)
        monkeypatch.setattr(memory_forgotten, "spans_in", slow)

        @contextlib.asynccontextmanager
        async def raw():
            yield _RawConn(db)

        monkeypatch.setattr(db_pool, "get_db_ctx", raw)
        ticks = []

        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.05)

        beat = asyncio.ensure_future(ticker())
        t0 = time.monotonic()
        out = await mcp_server._execute_tool(db=_ActorRoleDb(), name="ambient_search", args={"_user_id": USER, "query": "the"})
        took = time.monotonic() - t0
        beat.cancel()
        assert "results" not in out and "error" in out
        assert took < ambient_forget.LEDGER_BUDGET_S + 0.25
        assert len(ticks) >= 5                                                           # the loop was never held
        await asyncio.sleep(0.6)
        assert len(calls) < 3                                                            # 3 rows; the worker stopped early
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_small_page_of_very_long_transcripts_is_matched_off_the_loop(monkeypatch):
    """The inline allowance is charged by text (``ambient_forget.ROW_CHARS`` characters = one row), not rows alone: a handful of very
    long transcripts is matched in the worker thread, and every matching row is still erased."""
    import threading

    import memory_forgotten

    db = await _ambient(monkeypatch)
    try:
        filler = "and then the kettle went on again " * 6000                             # ~200k characters
        for i in range(3):
            await db.execute("INSERT INTO ambient_memory (transcript, user_id) VALUES (?, ?)", (f"{filler} {FRIEND} rang {i}", USER))
        await db.execute("INSERT INTO ambient_memory (transcript, user_id) VALUES (?, ?)", (filler, USER))
        await db.commit()
        loop_thread = threading.get_ident()
        seen = []
        rx = memory_forgotten.name_pattern(FRIEND)

        def matches(text):
            seen.append(threading.get_ident())
            return bool(rx.search(text))

        n = await ambient_forget._erase_matching(USER, matches, strict=True)
        assert n == 4                                                                    # the 3 long rows + MINE_NAME
        assert len(seen) == 7 and loop_thread not in seen                                # 7 rows (well under 64), none on the loop
        assert not any(FRIEND in t for t in await _raw(db, USER))
        assert len(await _raw(db, USER)) == 3 and await _raw(db, OTHER) == [THEIRS]
    finally:
        await db.close()
