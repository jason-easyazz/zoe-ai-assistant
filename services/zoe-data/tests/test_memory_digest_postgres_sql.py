import pytest

import db_pool
import memory_digest
import user_filters

pytestmark = pytest.mark.ci_safe


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchall(self):
        return self._rows


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.sql = []
        self.params = []

    async def execute(self, sql, params=()):
        self.sql.append(sql)
        self.params.append(params)
        return _Cursor(self.rows)


class _FakeCtx:
    """Async-context-manager stand-in for db_pool.get_db_ctx()."""

    def __init__(self, db):
        self.db = db
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        self.entered += 1
        return self.db

    async def __aexit__(self, *exc):
        self.exited += 1
        return False


class _AsyncCursor:
    def __init__(self, rows):
        self._rows = rows
        self.rowcount = 0

    def __await__(self):  # `await db.execute(...)` form (open-loop age-out UPDATE)
        async def _self():
            return self
        return _self().__await__()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def fetchall(self):
        return self._rows


class _CompatDb:
    def __init__(self, rows, *, has_malformed_prefix_timestamp=False):
        self.rows = rows
        self.sql = []
        self.params = []
        self.has_malformed_prefix_timestamp = has_malformed_prefix_timestamp

    def execute(self, sql, params=()):
        self.sql.append(sql)
        self.params.append(params)
        if self.has_malformed_prefix_timestamp and "FROM chat_messages" in sql:
            assert "cm.created_at ~ '^\\d{4}-\\d{2}-\\d{2}[ T]'" not in sql
            assert sql.count("$'") >= 1
        return _AsyncCursor(self.rows)


class _CompatCtx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_load_todays_messages_uses_postgres_timestamp_cast():
    db = _FakeDb([("I like quiet mornings",), ("I prefer tea",)])

    text = await memory_digest._load_todays_messages("user-1", db=db)

    assert text == "I like quiet mornings\nI prefer tea"
    # UPDATED 2026-07-20: extraction moved from a calendar-today clause to the
    # SAME rolling lookback discovery uses. Widening only discovery was not a
    # fix — the job would select a user with previous-day activity and then
    # extract nothing, skipping for insufficient activity. The cast discipline
    # this test protects is unchanged in intent (an uncast placeholder still
    # binds as "unknown" and silently zeroes the query), so it is re-asserted
    # against the new clause rather than dropped.
    assert "make_interval(hours => ?::int)" in db.sql[0]
    assert "now()::timestamptz -" in db.sql[0]
    assert "::date =" not in db.sql[0], "calendar-day clause came back on the extraction path"
    # Placeholder-count guard: the asyncpg positional-compat layer maps every
    # literal `?` (comments included) to a bind slot, so a stray `?` anywhere in
    # the SQL silently shifts params ("could not determine data type of $N").
    assert db.sql[0].count("?") == len(db.params[0]) == 2
    assert user_filters.message_owner_expr() in db.sql[0]   # the server-recorded owner, never a row's own claim
    assert "cm.metadata ~" not in db.sql[0]
    assert "::jsonb" not in db.sql[0]
    assert "CURRENT_DATE" not in db.sql[0]
    assert "DATE('now'" not in db.sql[0]


@pytest.mark.asyncio
async def test_run_digest_for_all_active_users_uses_postgres_timestamp_cast(monkeypatch):
    db = _FakeDb([("user-1",), ("user-2",)])
    seen = []

    async def fake_run_memory_digest(user_id, db=None):
        seen.append(user_id)
        return {"user_id": user_id, "stored": 0}

    monkeypatch.setattr(memory_digest, "run_memory_digest", fake_run_memory_digest)

    results = await memory_digest.run_digest_for_all_active_users(db=db)

    assert [item["user_id"] for item in results] == ["user-1", "user-2"]
    assert seen == ["user-1", "user-2"]
    # UPDATED 2026-07-20: the nightly job moved from a calendar-today clause to
    # a ROLLING lookback window. Asking for "today" at 03:00 selected the
    # 00:00-03:00 dead window, so the job completed cleanly and processed 0
    # users for 10 consecutive nights. The cast discipline this test was written
    # to protect is unchanged in intent — an uncast placeholder still binds as
    # "unknown" and silently zeroes the query — so it is asserted here against
    # the new clause rather than dropped.
    assert "make_interval(hours => ?::int)" in db.sql[0]
    assert "now()::timestamptz -" in db.sql[0]
    assert "::date =" not in db.sql[0], "calendar-day clause came back on the nightly path"
    # Placeholder-count guard (see _load_todays_messages test): the rolling
    # clause binds exactly one interval param; a stray `?` (e.g. in a comment)
    # would shift it and break active-user detection.
    assert db.sql[0].count("?") == len(db.params[0]) == 1
    assert user_filters.message_owner_expr() in db.sql[0]   # the server-recorded owner, never a row's own claim
    assert "cm.metadata ~" not in db.sql[0]
    assert "::jsonb" not in db.sql[0]
    assert "CURRENT_DATE" not in db.sql[0]
    assert "DATE('now'" not in db.sql[0]


@pytest.mark.asyncio
async def test_extract_open_loops_uses_temporal_cast_for_mixed_text_timestamps(monkeypatch):
    import db_compat

    # The fake result represents rows that would have mixed TEXT timestamp forms
    # in Postgres ("2026-06-29T01:00:00Z" and "2026-06-29 01:00:00+00").
    # The assertion is on the generated SQL: timestamptz comparison makes those
    # forms temporal, not lexical.
    db = _CompatDb([])
    monkeypatch.setattr(db_compat, "get_compat_db", lambda: _CompatCtx(db))

    result = await memory_digest._extract_open_loops("user-1")
    load_sql, load_params = next((q, p) for q, p in zip(db.sql, db.params) if "FROM chat_messages" in q)

    assert (result["extracted"], result["inserted"], result["status"]) == (0, 0, "no_messages")
    assert "WHEN cm.created_at ~ '^(" in load_sql
    assert "THEN cm.created_at::timestamptz" in load_sql
    assert "END > CURRENT_TIMESTAMP - INTERVAL '2 days'" in load_sql
    assert "datetime('now', '-2 days')" not in load_sql
    # Same owner rule as the dreaming user list (per-turn metadata owner first).
    assert user_filters.message_owner_expr() in load_sql
    assert load_params == ("user-1",)


@pytest.mark.asyncio
async def test_extract_open_loops_malformed_prefix_timestamp_does_not_reach_cast(monkeypatch):
    import db_compat

    db = _CompatDb([], has_malformed_prefix_timestamp=True)
    monkeypatch.setattr(db_compat, "get_compat_db", lambda: _CompatCtx(db))

    result = await memory_digest._extract_open_loops("user-1")
    load_sql, load_params = next((q, p) for q, p in zip(db.sql, db.params) if "FROM chat_messages" in q)

    assert (result["extracted"], result["status"]) == (0, "no_messages")
    assert "2026-13-45" not in load_sql
    assert "cm.created_at::timestamptz" in load_sql


@pytest.mark.asyncio
async def test_run_digest_for_all_active_users_uses_the_server_recorded_owner(monkeypatch):
    db = _FakeDb([("jason",)])
    seen = []

    async def fake_run_memory_digest(user_id, db=None):
        seen.append(user_id)
        return {"user_id": user_id, "stored": 0}

    monkeypatch.setattr(memory_digest, "run_memory_digest", fake_run_memory_digest)

    results = await memory_digest.run_digest_for_all_active_users(db=db)

    assert [item["user_id"] for item in results] == ["jason"]
    assert seen == ["jason"]
    assert user_filters.message_owner_expr() in db.sql[0]   # the server-recorded owner, never a row's own claim
    assert "cm.metadata ~" not in db.sql[0]
    assert "::jsonb" not in db.sql[0]
    assert "cs.user_id" in db.sql[0]


@pytest.mark.asyncio
async def test_run_digest_for_all_active_users_guards_non_json_metadata(monkeypatch):
    """A legacy non-JSON chat_messages.metadata row must fall back to sessions,
    not make the generated Postgres query cast every text value to jsonb."""
    db = _FakeDb([("legacy-owner",)])
    seen = []

    async def fake_run_memory_digest(user_id, db=None):
        seen.append(user_id)
        return {"user_id": user_id, "stored": 0}

    monkeypatch.setattr(memory_digest, "run_memory_digest", fake_run_memory_digest)

    results = await memory_digest.run_digest_for_all_active_users(db=db)

    assert [item["user_id"] for item in results] == ["legacy-owner"]
    assert seen == ["legacy-owner"]
    assert user_filters.message_owner_expr() in db.sql[0]
    assert "cm.metadata" not in db.sql[0]          # a row's metadata (legacy non-JSON or not) no longer decides the owner
    assert "::jsonb" not in db.sql[0]
    assert "THEN cs.user_id" in db.sql[0]


@pytest.mark.asyncio
async def test_run_digest_for_all_active_users_db_none_uses_get_db_ctx(monkeypatch):
    """db=None must acquire via the context manager, not the suspended-generator
    `async for db in get_db(): break` form that closed the connection mid-query."""
    db = _FakeDb([("user-1",), ("user-2",)])
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    seen = []

    async def fake_run_memory_digest(user_id, db=None):
        seen.append((user_id, db))
        return {"user_id": user_id}

    monkeypatch.setattr(memory_digest, "run_memory_digest", fake_run_memory_digest)

    results = await memory_digest.run_digest_for_all_active_users()  # db defaults to None

    assert ctx.entered == 1 and ctx.exited == 1  # pooled connection acquired + released
    assert [r["user_id"] for r in results] == ["user-1", "user-2"]
    # per-user digests self-acquire (db=None passed through) — we don't hold the
    # listing connection across the LLM loop.
    assert seen == [("user-1", None), ("user-2", None)]


@pytest.mark.asyncio
async def test_run_weekly_consolidation_for_all_fallback_uses_get_db_ctx(monkeypatch):
    """When MemoryService has no list_users(), the chat_sessions fallback must
    acquire via get_db_ctx (the previous suspended-generator form logged
    'could not list users: connection was closed in the middle of operation')."""
    import memory_service

    class _SvcNoListUsers:
        pass  # no list_users attr → AttributeError → fallback path

    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _SvcNoListUsers())

    db = _FakeDb([("alice",), ("bob",), (None,)])  # None filtered out
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    consolidated = []

    async def fake_run_weekly_consolidation(user_id):
        consolidated.append(user_id)
        return {"user_id": user_id}

    monkeypatch.setattr(memory_digest, "run_weekly_consolidation", fake_run_weekly_consolidation)

    results = await memory_digest.run_weekly_consolidation_for_all()  # db=None

    assert ctx.entered == 1 and ctx.exited == 1
    assert consolidated == ["alice", "bob"]
    assert [r["user_id"] for r in results] == ["alice", "bob"]
    assert user_filters.message_owner_expr() in db.sql[0]   # the server-recorded owner, never a row's own claim
    assert "cm.metadata ~" not in db.sql[0]
    assert "::jsonb" not in db.sql[0]


@pytest.mark.asyncio
async def test_run_dreaming_for_all_fallback_db_none_uses_get_db_ctx(monkeypatch):
    """The chat_sessions fallback (MemoryService has no list_users) must acquire
    via get_db_ctx, not the suspended-generator `async for db in get_db(): break`
    form that logged 'dreaming: could not list users'."""
    import memory_service

    class _SvcNoListUsers:
        pass  # no list_users attr → AttributeError → fallback path

    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _SvcNoListUsers())

    db = _FakeDb([("alice",), ("bob",), (None,)])  # None filtered out
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    seen = []

    async def fake_run_dreaming_cycle(user_id, db=None, run_agent_sync_phase=True):
        seen.append((user_id, db))
        return {"user_id": user_id}

    monkeypatch.setattr(memory_digest, "run_dreaming_cycle", fake_run_dreaming_cycle)

    results = await memory_digest.run_dreaming_for_all()  # db=None

    assert ctx.entered == 1 and ctx.exited == 1  # pooled connection acquired + released
    assert [r["user_id"] for r in results] == ["alice", "bob"]
    # per-user cycles self-acquire (db=None passed through) — the listing
    # connection isn't held across per-user work.
    assert seen == [("alice", None), ("bob", None)]
    assert user_filters.message_owner_expr() in db.sql[0]   # the server-recorded owner, never a row's own claim
    assert "cm.metadata ~" not in db.sql[0]
    assert "::jsonb" not in db.sql[0]


@pytest.mark.asyncio
async def test_run_music_taste_digest_for_all_db_none_uses_get_db_ctx(monkeypatch):
    """The music-events listing must acquire via get_db_ctx, not the
    suspended-generator form that logged 'music_taste_digest: could not list
    users: connection was closed in the middle of operation'."""
    db = _FakeDb([("alice",), ("bob",), (None,)])  # None filtered out
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    seen = []

    async def fake_run_music_taste_digest(user_id):
        seen.append(user_id)
        return {"user_id": user_id}

    monkeypatch.setattr(memory_digest, "run_music_taste_digest", fake_run_music_taste_digest)

    results = await memory_digest.run_music_taste_digest_for_all()  # db=None

    assert ctx.entered == 1 and ctx.exited == 1
    assert [r["user_id"] for r in results] == ["alice", "bob"]
    assert seen == ["alice", "bob"]
    assert "SELECT DISTINCT user_id FROM music_listening_events" in db.sql[0]


class _OrderTrackingCtx(_FakeCtx):
    """_FakeCtx that appends 'ctx_exit' to a shared event log on release."""

    def __init__(self, db, events_log):
        super().__init__(db)
        self._events_log = events_log

    async def __aexit__(self, *exc):
        self._events_log.append("ctx_exit")
        return await super().__aexit__(*exc)


@pytest.mark.asyncio
async def test_run_music_taste_digest_reads_events_via_get_db_ctx(monkeypatch):
    """run_music_taste_digest must materialize events through get_db_ctx and
    release the pooled connection BEFORE the scoring + MemPalace ingest work,
    not hold it across that work via `async for db in get_db(): break`."""
    order: list[str] = []

    # Strong preference for one artist (complete=+2 x3 = +6 > 3 threshold) so a
    # fact is actually ingested and we can assert release-before-ingest ordering.
    rows = [
        ("complete", "Song A", "Aurora", "synthpop"),
        ("complete", "Song B", "Aurora", "synthpop"),
        ("complete", "Song C", "Aurora", "synthpop"),
    ]
    db = _FakeDb(rows)
    ctx = _OrderTrackingCtx(db, order)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    class _FakeSvc:
        async def ingest(self, fact_text, **kwargs):
            order.append("ingest")
            return object()  # non-None → counted

    import memory_service

    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _FakeSvc())

    result = await memory_digest.run_music_taste_digest("user-1")

    # Connection acquired + released exactly once via the context manager.
    assert ctx.entered == 1 and ctx.exited == 1
    # Read went through the pooled acquire against the right table.
    assert any("music_listening_events" in s for s in db.sql)
    # At least one preference fact ingested (Aurora scored +6).
    assert result["facts_ingested"] >= 1
    # Critical: the pooled connection was released BEFORE any ingest work ran.
    assert "ctx_exit" in order and "ingest" in order
    assert order.index("ctx_exit") < order.index("ingest")


@pytest.mark.asyncio
async def test_run_music_taste_digest_releases_before_scoring_on_empty(monkeypatch):
    """Even with no events, the connection is released via get_db_ctx (no leak)."""
    db = _FakeDb([])
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    result = await memory_digest.run_music_taste_digest("user-1")

    assert ctx.entered == 1 and ctx.exited == 1
    assert result["skipped_reason"] == "no_events"


@pytest.mark.asyncio
async def test_list_user_ids_db_none_uses_get_db_ctx(monkeypatch):
    """db=None → one short-lived pooled acquire (entered/exited once)."""
    db = _FakeDb([("alice",), ("bob",), (None,)])  # None filtered out
    ctx = _FakeCtx(db)
    monkeypatch.setattr(db_pool, "get_db_ctx", lambda: ctx)

    user_ids = await memory_digest._list_user_ids("SELECT user_id FROM t")

    assert user_ids == ["alice", "bob"]
    assert ctx.entered == 1 and ctx.exited == 1


@pytest.mark.asyncio
async def test_list_user_ids_uses_supplied_db(monkeypatch):
    """db supplied → uses it directly, never touches get_db_ctx."""
    def _boom():
        raise AssertionError("get_db_ctx must not be used when db is supplied")

    monkeypatch.setattr(db_pool, "get_db_ctx", _boom)

    db = _FakeDb([("carol",)])
    user_ids = await memory_digest._list_user_ids(
        "SELECT user_id FROM t WHERE x = ?", ("y",), db=db
    )

    assert user_ids == ["carol"]
    assert db.sql == ["SELECT user_id FROM t WHERE x = ?"]
    assert db.params == [("y",)]  # params forwarded to the supplied connection
