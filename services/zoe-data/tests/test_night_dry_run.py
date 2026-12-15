"""The night jobs' PRACTICE MODE (``night_dry_run``): the shared seam, its doors and its lifetime (the jobs: test_night_dry_run_digest.py)
write NOTHING and make the same model calls as a real run (reads are approximate: a read that follows a suppressed write is skipped).

Proved structurally, not by trust: each job runs its REAL code against fakes where EVERY writer raises and records the attempt (the
memory service's write methods, a Chroma collection's add / upsert / update / delete, any INSERT / UPDATE / DELETE that reaches the
database connection, any file opened for writing). A dry run must finish with nothing recorded; the same fixture run for real (writers
record without raising) records writes and makes the SAME model calls (the practice run is faithful). Negative controls take the
guards away and the test goes red. Default (no dry run) = unchanged: the doors are pass-through and the init_pool call is identical.
Invented placeholder text only.
"""
from __future__ import annotations

import asyncio
import builtins
import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

import db_pool
import memory_digest as md
import memory_service
import night_dry_run as nd

pytestmark = pytest.mark.ci_safe

REPO = Path(__file__).resolve().parents[3]
UID = "member-a"
DAY = ("I started learning the cello this month and practise every evening after work. "
       "My sister Robin is moving to Hobart in March and I want to help her pack. "
       "I'm worried about the dentist appointment next Tuesday at nine.")
FACTS = [{"type": "event", "fact": "User started learning the cello this month."},
         {"type": "person", "fact": "User's sister Robin is moving to Hobart in March."}]


class Wrote(Exception):
    """A writer was reached."""


class Recorder:
    def __init__(self):
        self.writes: list = []
        self.model_calls: list = []
        self.raising = True

    def hit(self, kind: str):
        self.writes.append(kind)
        if self.raising:
            raise Wrote(kind)


# ── fakes: every writer records (and, in a dry run, raises) ─────────────────────────────────────────────────────────────

class FakeConn:
    """A raw asyncpg connection: reads answer from ``rows`` (by a substring of the SQL), any write statement is a writer."""

    def __init__(self, rec: Recorder, rows=None):
        self.rec, self.rows = rec, rows or {}

    def _read(self, sql):
        for key, rows in self.rows.items():
            if key in sql:
                return list(rows)
        return []

    async def fetch(self, sql, *a, **k):
        if nd.is_write_sql(sql):
            self.rec.hit(nd.sql_kind(sql))
        return self._read(sql)

    async def fetchrow(self, sql, *a, **k):
        rows = await self.fetch(sql, *a)
        return rows[0] if rows else None

    async def fetchval(self, sql, *a, **k):
        row = await self.fetchrow(sql, *a)
        return row[0] if row else None

    async def execute(self, sql, *a, **k):
        if nd.is_write_sql(sql):
            self.rec.hit(nd.sql_kind(sql))
        return "SELECT 0"

    async def executemany(self, sql, *a, **k):
        self.rec.hit(nd.sql_kind(sql))

    def transaction(self):
        return contextlib.nullcontext()


class FakeCol:
    def __init__(self, rec: Recorder, rows=None):
        self.rec, self.rows = rec, dict(rows or {})

    def get(self, ids=None, where=None, include=None, **_k):
        keys = [i for i in (ids if ids is not None else list(self.rows)) if i in self.rows]
        uid = (where or {}).get("user_id", {}).get("$eq") if isinstance((where or {}).get("user_id"), dict) else None
        keys = [k for k in keys if uid is None or self.rows[k][1].get("user_id") == uid]
        return {"ids": keys, "documents": [self.rows[k][0] for k in keys], "metadatas": [dict(self.rows[k][1]) for k in keys]}

    def count(self):
        return len(self.rows)

    def add(self, **_k):
        self.rec.hit("col.add")

    def upsert(self, **_k):
        self.rec.hit("col.upsert")

    def update(self, **_k):
        self.rec.hit("col.update")

    def delete(self, **_k):
        self.rec.hit("col.delete")


class Ref:
    def __init__(self, i="row-1", text=""):
        self.id, self.text, self.metadata, self.status = i, text, {"status": "approved"}, "approved"


class FakeSvc:
    """The memory service: reads answer canned data, every other public method is a writer."""

    READS = {"search", "get", "list_by_status", "list_all_by_status_strict", "list_all_rows_strict", "load_for_prompt", "history"}

    def __init__(self, rec: Recorder, col: FakeCol):
        self._rec, self._col = rec, col
        self._data_dir = "/nonexistent/zoe-test-night-dry-run"

    def _collection(self):
        return self._col

    def _audit_collection(self):
        return self._col

    async def search(self, text, user_id=None, limit=5, **_k):
        return [Ref("old-1", "User is learning the violin.")]

    async def get(self, mem_id, **_k):
        return None

    async def list_by_status(self, *a, **k):
        return []

    async def list_all_by_status_strict(self, *a, **k):
        return []

    async def list_all_rows_strict(self, *a, **k):
        return []

    async def load_for_prompt(self, *a, **k):
        return []

    async def history(self, *a, **k):
        return []

    async def ingest(self, text, user_id=None, **k):        # as the real ingest: its final write goes through guarded_write
        import erase_watermark as ew

        async def write():
            self._rec.hit("svc.ingest")
            return ["new-1"]
        await ew.guarded_write(user_id, k.get("source") or "ingest", write, lambda _c: asyncio.sleep(0))
        return Ref("new-1")

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def writer(*_a, **_k):
            self._rec.hit(f"svc.{name}")
            return Ref("new-1")
        return writer


def _model_client(rec: Recorder):
    """``httpx.AsyncClient`` for every model call: answers by what the prompt asks, counts the calls."""

    class Resp:
        def __init__(self, content):
            self._c = content

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": self._c}}]}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **_k):
            text = " ".join(str(m.get("content", "")) for m in (json or {}).get("messages", []))
            if "contradiction" in text.lower():
                rec.model_calls.append("contradiction")
                return Resp('{"contradicts": true, "reason": "x"}')
            if "synthesize a single higher-order" in text.lower():
                rec.model_calls.append("synthesis")
                return Resp("User tends the vegetable garden every weekend morning.")
            if "concept tags" in text.lower():
                rec.model_calls.append("concept")
                return Resp('["hobby"]')
            if "emotion" in text.lower():
                rec.model_calls.append("emotional")
                return Resp("[]")
            if "fact" in text.lower() and "extract" in text.lower():
                rec.model_calls.append("facts")
                return Resp(json_dumps(FACTS))
            rec.model_calls.append("other")
            return Resp("[]")
    return Client


def json_dumps(x):
    return json.dumps(x)


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fakes for every writer + a counting model. ``world.dry`` toggles whether a writer raises."""
    rec = Recorder()
    rows = {f"today-{i}": (t, {"user_id": UID, "added_at": __import__("datetime").datetime.utcnow().date().isoformat() + "T01:00:00",
                              "status": "approved", "consolidation_count": 0}) for i, t in enumerate(["User likes tea.", "User walks the dog daily."])}
    col = FakeCol(rec, rows)
    svc = FakeSvc(rec, col)
    conn = FakeConn(rec)
    monkeypatch.setattr(memory_service, "_service_singleton", svc)
    monkeypatch.setattr(db_pool, "get_pool", lambda: object())

    async def acquire(_pool, *_a, **_k):
        return conn

    async def release(*_a, **_k):
        return None
    monkeypatch.setattr(db_pool, "_acquire", acquire)
    monkeypatch.setattr(db_pool, "_release_safely", release)
    client = _model_client(rec)
    monkeypatch.setattr(md.httpx, "AsyncClient", client)
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", client)
    stub = types.ModuleType("zoe_agent")

    async def facts(_uid, limit=100):
        return ""
    stub._mempalace_load_user_facts = facts
    monkeypatch.setitem(sys.modules, "zoe_agent", stub)

    async def day(_uid, _db=None):
        return DAY
    monkeypatch.setattr(md, "_load_todays_messages", day)
    import agent_sync
    for name in ("_OPENCLAW_ZOE_SELF", "_HERMES_SOUL", "_ZOE_COMPACT", "_CAPABILITIES_MD"):     # never the real home, even in a real run
        monkeypatch.setattr(agent_sync, name, tmp_path / "agent_sync" / name.strip("_").lower())
    real_open = builtins.open
    scratch = os.path.realpath(tempfile.gettempdir())

    def outside(path) -> bool:
        return not os.path.realpath(str(path)).startswith(scratch + os.sep)

    def hit(kind, path):
        """Record; a write outside the temp dir is refused even in the REAL run (a test must never write a live file)."""
        if outside(path):
            rec.writes.append(kind)
            raise Wrote(kind)
        rec.hit(kind)

    def guarded_open(file, mode="r", *a, **k):
        if any(c in str(mode) for c in "wax+") and _ARMED["on"]:
            hit(f"file:{Path(str(file)).name}", file)
        return real_open(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", guarded_open)
    real_replace = os.replace

    def guarded_replace(a, b, *x, **k):
        if _ARMED["on"]:
            hit(f"replace:{Path(str(b)).name}", b)
        return real_replace(a, b, *x, **k)
    monkeypatch.setattr(os, "replace", guarded_replace)
    real_wt = Path.write_text

    def guarded_write_text(self, *a, **k):
        if _ARMED["on"]:
            hit(f"file:{self.name}", self)
        return real_wt(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", guarded_write_text)
    w = types.SimpleNamespace(rec=rec, col=col, svc=svc, conn=conn)
    yield w


_ARMED = {"on": False}


@contextlib.contextmanager
def armed():
    """Only the job's own run is watched for file writes (pytest's own files are not the job's)."""
    _ARMED["on"] = True
    try:
        yield
    finally:
        _ARMED["on"] = False


def _run(coro_fn, world, *, dry: bool):
    world.rec.writes.clear()
    world.rec.model_calls.clear()
    world.rec.raising = dry
    with armed():
        out = asyncio.run(coro_fn())
    return out, list(world.rec.writes), list(world.rec.model_calls)


# ── the doors on their own, and default = unchanged ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("sql,write", [
    ("SELECT id FROM omi_segments WHERE updated_at > $1", False),
    ("  -- comment UPDATE\n select replace(text, 'a', 'b') from t where note = 'delete me'", False),
    ("WITH x AS (SELECT 1) SELECT * FROM x", False),
    ("BEGIN", False),
    ("UPDATE omi_segments SET clean_text = $1", True),
    ("INSERT INTO open_loops (id) VALUES ($1) ON CONFLICT DO NOTHING", True),
    ("WITH gone AS (DELETE FROM t RETURNING id) SELECT count(*) FROM gone", True),
    ("SELECT * FROM t FOR UPDATE", True),
    ("SET default_transaction_read_only = off", True),
    ("CREATE TABLE IF NOT EXISTS x (id int)", True),
    ("delete from memory_items where id = ?", True),
])
def test_sql_classifier_fails_closed(sql, write):
    assert nd.is_write_sql(sql) is write


def test_sql_kind_names_verb_and_table_only():
    assert nd.sql_kind("UPDATE omi_segments SET clean_text = 'secret words'") == "db.update.omi_segments"
    assert nd.sql_kind("INSERT INTO open_loops (a) VALUES ('x')") == "db.insert.open_loops"
    sql = "UPDATE omi_segments SET clean_text = 'secret words'"
    with nd.scope():                                  # recorded the way a practice run records it, then the job's counts line
        asyncio.run(nd.read_only_sql("execute", lambda *a: asyncio.sleep(0))(sql))
        line = nd.line("x")
        nd.would(sql)                                 # negative control: a ledger keyed by the raw statement would leak the literal
        leaky = nd.line("x")
    assert "db.update.omi_segments:1" in line and "secret" not in line and "secret" in leaky


def test_compat_connection_passes_reads_and_refuses_writes(world):
    compat = db_pool.AsyncpgCompat(world.conn)
    world.conn.rows = {"FROM t": [(1,)]}

    async def go():
        rows = await (await compat.execute("SELECT a FROM t")).fetchall()
        await compat.execute("UPDATE t SET a = 1")
        await compat.fetch("INSERT INTO t VALUES (1) RETURNING a")
        await compat.executemany("INSERT INTO t VALUES ($1)", [(1,), (2,)])
        return rows
    with nd.scope():
        assert asyncio.run(go()) == [(1,)]
        assert world.rec.writes == [] and nd.summary() == {"db.insert.t": 3, "db.update.t": 1}
    with pytest.raises(Wrote):
        asyncio.run(go())


def test_every_connection_acquired_in_the_mode_is_read_only_at_postgres():
    """``db_pool._acquire`` (every pool path, one opened before the mode too) makes the session's transactions READ ONLY in a practice
    run; outside it the connection is untouched. The server side is pinned by test_night_dry_run_postgres.py."""
    sent = []
    conn = types.SimpleNamespace(execute=lambda sql: asyncio.sleep(0, sent.append(sql)))
    pool = types.SimpleNamespace(acquire=lambda: asyncio.sleep(0, conn), get_size=lambda: 1, get_idle_size=lambda: 0)
    assert asyncio.run(db_pool._acquire(pool)) is conn and sent == []
    with nd.scope():
        asyncio.run(db_pool._acquire(pool))
    assert sent == ["SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"]


def test_memory_and_palace_doors(world, monkeypatch, tmp_path):
    assert memory_service.get_memory_service() is world.svc, "default: the service itself"
    client = types.SimpleNamespace(get_collection=lambda *a, **k: world.col, create_collection=lambda *a, **k: world.col,
                                   list_collections=lambda: [])
    key = os.path.realpath(str(tmp_path / "palace"))
    monkeypatch.setitem(memory_service._AUDIT_CLIENTS, key, client)
    assert memory_service._palace_client(key) is client
    with nd.scope():
        svc = memory_service.get_memory_service()
        assert isinstance(svc, nd.ReadOnlyMemory)
        world.svc.ingest = lambda *a, **k: asyncio.sleep(0)       # the real ingest decides (here: refuses); the proxy answers None
        assert asyncio.run(svc.ingest("x", user_id=UID)) is None
        assert asyncio.run(svc.search("x", user_id=UID))
        svc._collection().upsert(ids=["a", "b"], documents=["x", "y"], metadatas=[{}, {}])
        ro = memory_service._palace_client(key)
        ro.get_collection("drawers").update(ids=["a"], metadatas=[{}])
        ro.get_or_create_collection("absent-but-listed").delete(ids=["a"])
        assert ro.get_collection("drawers").get(ids=["today-0"])["ids"] == ["today-0"]
        assert world.rec.writes == []
        assert nd.summary() == {"store.delete": 1, "store.update": 1, "store.upsert": 2}


def test_scope_is_reentrant_and_off_is_a_no_op():
    assert not nd.active()
    with nd.scope(False):
        assert not nd.active()
    with nd.scope():
        nd.would("a")
        with nd.scope():
            nd.would("a")
        assert nd.active() and nd.summary() == {"a": 2}
    assert not nd.active() and not nd.skip("a")


# ── the mode is context-scoped (round 5) ───────────────────────────────────────────────────────────────────────────────

def test_a_write_outside_the_scope_goes_through_while_a_task_from_inside_still_runs():
    """The task started inside keeps the mode for its whole life (its write is counted, not made); work outside the scope is never
    affected. Failing before (2ab18891d): the process-wide mode stayed on for everything while that task ran."""
    seen = []

    async def late():
        await asyncio.sleep(0.05)
        seen.append(("late", nd.skip("db.insert.t")))

    async def go():
        async with nd.async_scope():
            task = asyncio.get_running_loop().create_task(late())
        seen.append(("outside", nd.skip("db.insert.t")))
        await task
    asyncio.run(go())
    assert seen == [("outside", False), ("late", True)] and not nd.active()


def test_overlapping_scopes_are_independent():
    async def call(n):
        async with nd.async_scope():
            nd.would("a", n)
            await asyncio.sleep(0.02)
            return nd.summary()

    async def go():
        return await asyncio.gather(call(1), call(2))
    assert asyncio.run(go()) == [{"a": 1}, {"a": 2}] and not nd.active()


def test_threads_carry_the_mode_where_the_store_sends_them():
    """``to_thread`` copies the context; ``run_in_executor`` does not, so the store's executor path carries it (``carry``)."""
    async def go():
        async with nd.async_scope():
            loop = asyncio.get_running_loop()
            return (await asyncio.to_thread(nd.active), await loop.run_in_executor(None, nd.active),
                    await loop.run_in_executor(None, nd.carry(nd.active)),
                    await memory_service.MemoryService._run_sync(nd.active))
    assert asyncio.run(go()) == (True, False, True, True)


def test_every_way_out_leaves_the_mode_off():
    """Every way out of every scope leaves active() False."""
    with nd.scope():
        pass
    with pytest.raises(ValueError), nd.scope():
        raise ValueError
    assert not nd.active()

    async def body(how):
        async with nd.async_scope():
            if how == "raise":
                raise ValueError
            if how == "cancel":
                raise asyncio.CancelledError
    for how in ("return", "raise", "cancel"):
        try:
            asyncio.run(body(how))
        except (ValueError, asyncio.CancelledError):
            pass
        assert not nd.active(), how


# ── a cold practice run opens no store for writing (round 3) ───────────────────────────────────────────────────────────

def _fake_chroma(monkeypatch, opened, fail=False):
    """A stand-in for chromadb 1.5.9's opener: like the real one it creates the directory and the SQLite file it opens."""
    fake = types.ModuleType("chromadb")
    fake.__version__ = "1.5.9"
    fake.Settings = lambda **k: types.SimpleNamespace(**k)

    def persistent_client(path, settings=None):
        opened.append(getattr(settings, "migrations", "apply"))
        if fail:
            raise ValueError("UnappliedMigrationsFound")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "chroma.sqlite3"), "ab"):
            pass
        return types.SimpleNamespace(get_collection=lambda *a, **k: FakeCol(Recorder()), list_collections=lambda: [])
    fake.PersistentClient = persistent_client
    monkeypatch.setitem(sys.modules, "chromadb", fake)
    monkeypatch.setattr(memory_service, "_AUDIT_CLIENTS", {})
    monkeypatch.setattr(memory_service, "_check_palace_format", lambda *a: None)


def test_a_practice_run_on_a_missing_store_reads_it_empty_and_creates_nothing(monkeypatch, tmp_path):
    """Failing before (40b570970): the practice run opened chromadb's client cold, which creates the directory and the SQLite file."""
    opened, palace = [], tmp_path / "palace"
    _fake_chroma(monkeypatch, opened)
    with nd.scope():
        client = memory_service._palace_client(str(palace))
        assert client.list_collections() == [] and client.get_or_create_collection("mempalace_drawers").get()["ids"] == []
    assert opened == [] and not palace.exists() and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("needs_migration", [False, True])
def test_a_practice_run_opens_an_existing_store_without_migrating_it(monkeypatch, tmp_path, needs_migration):
    """chromadb opens with migrations "apply" by default; a practice run asks for "validate", so an up-to-date store is opened unchanged and
    one that needs a migration is refused, never migrated."""
    opened, palace = [], tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_bytes(b"store")
    _fake_chroma(monkeypatch, opened, fail=needs_migration)
    with nd.scope():
        if needs_migration:
            with pytest.raises(nd.StoreNeedsMigration):
                memory_service._palace_client(str(palace))
        else:
            memory_service._palace_client(str(palace))
    assert opened == ["validate"] and (palace / "chroma.sqlite3").read_bytes() == b"store"
