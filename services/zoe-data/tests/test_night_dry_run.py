"""The night jobs' PRACTICE MODE (``night_dry_run``): the shared seam and dreaming (the digest and the clean read: test_night_dry_run_digest.py)
run every read and every model call, and write NOTHING.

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


# ── dreaming ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _dream(dry):
    return lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=True, dry_run=dry)


def pin_day(monkeypatch, sunday: bool) -> None:
    """The REAL weekly-night rule, on a pinned clock: noon UTC on Sunday 2026-12-13 or Wednesday 2026-12-16, household zone UTC."""
    import datetime as dtm

    real = dtm.datetime
    instant = real(2026, 12, 13 if sunday else 16, 12, 0, tzinfo=dtm.timezone.utc)

    class Clock(real):
        @classmethod
        def utcnow(cls):
            return instant.replace(tzinfo=None)

        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)
    monkeypatch.setenv("ZOE_TIMEZONE", "UTC")
    monkeypatch.setattr(dtm, "datetime", Clock)


@pytest.fixture(params=[False, True], ids=["weekday", "sunday"])
def dreaming(world, monkeypatch, request):
    pin_day(monkeypatch, request.param)
    world.day = "sunday" if request.param else "weekday"
    import agent_sync

    async def none():
        return []

    async def no():
        return False
    for name in ("_collect_mcp_tools", "_collect_openclaw_skills", "_collect_ui_pages"):
        monkeypatch.setattr(agent_sync, name, none)
    monkeypatch.setattr(agent_sync, "_brain_registers_web_search", no)
    monkeypatch.setattr(agent_sync, "_patch_hermes_soul", lambda *a, **k: (_ for _ in ()).throw(Wrote("file:soul")))
    return world


def test_dreaming_dry_run_writes_nothing_and_calls_the_model_as_a_real_run(dreaming):
    real, real_writes, real_calls = _run(_dream(False), dreaming, dry=False)
    with nd.scope():
        dry, dry_writes, dry_calls = _run(_dream(True), dreaming, dry=True)
        ledger = nd.summary()
    assert real_writes, "control: the real run reaches a writer"
    assert dry_writes == [], dry_writes
    assert dry_calls == real_calls and ("concept" in dry_calls) is (dreaming.day == "sunday")      # the weekly synthesis is what tags concepts
    assert sum(ledger.values()) >= 1, ledger


def test_dreaming_negative_control_guards_and_doors_removed(dreaming, monkeypatch):
    real_skip = nd.skip
    monkeypatch.setattr(nd, "skip", lambda kind, n=1: False if kind.startswith("night_write.") else real_skip(kind, n))
    monkeypatch.setattr(nd, "read_only_memory", lambda s: s)
    monkeypatch.setattr(db_pool, "_dry_run_refuses", lambda _sql: False)          # and the database door (a weekday's writes are SQL)
    monkeypatch.setattr(nd, "read_only_sql", lambda _name, fn: fn)
    with nd.scope():
        _out, writes, _calls = _run(_dream(True), dreaming, dry=True)
    assert writes, "with the night-write guard and the doors gone, the dry run reaches a writer"


@pytest.mark.parametrize("dry", [False, True], ids=["real", "practice"])
def test_dreaming_runs_inside_its_own_night_cycle(world, monkeypatch, dry):
    """``run_dreaming_cycle`` carries ``night_cycle``: its phases see the cycle start. Failing before (ec861bfbc): the decorator was on a day helper."""
    import erase_watermark as ew

    pin_day(monkeypatch, False)
    seen = []

    async def rem(_uid):
        seen.append(ew._cycle.get())
        return {}
    monkeypatch.setattr(md, "_rem_reinforce_pass", rem)
    with nd.scope(dry):
        _run(lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=False, dry_run=dry), world, dry=dry)
    assert len(seen) == 1 and seen[0] is not None and ew._cycle.get() is None


@pytest.mark.parametrize("dry", [False, True], ids=["real", "practice"])
@pytest.mark.parametrize("sunday", [False, True], ids=["wednesday", "sunday"])
def test_weekly_phases_run_only_on_the_weekly_night(world, monkeypatch, dry, sunday):
    """The function's own day rule decides (no stand-in). Failing before (ec861bfbc): an unawaited coroutine was the day test, so they ran nightly."""
    pin_day(monkeypatch, sunday)
    calls = []

    for name in ("deep_sleep", "synthesis"):
        monkeypatch.setattr(md, f"_{name}_pass", lambda _uid, n=name: asyncio.sleep(0, calls.append(n) or {}))
    with nd.scope(dry):
        _run(lambda: md.run_dreaming_cycle(UID, run_agent_sync_phase=False, dry_run=dry), world, dry=dry)
    assert calls == (["deep_sleep", "synthesis"] if sunday else [])


def _cli(monkeypatch, name="zoe_nightly_dreaming_cli", dreams=(), **patch):
    """The dreaming CLI with its database and phases replaced (``patch``: more attributes to replace)."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    cli = _load_script(name, "scripts/maintenance/zoe-nightly-dreaming.py")

    async def nothing(*_a):
        return None

    async def rows(_db):
        return list(dreams)

    @contextlib.asynccontextmanager
    async def ctx():
        yield object()
    for k, v in (("init_pool", nothing), ("close_pool", nothing), ("get_db_ctx", ctx)):
        monkeypatch.setattr(db_pool, k, v)
    for k, v in {"run_dreaming": rows, "run_music_digest": rows, "surface_count_logs": lambda: None,
                 "memory_quality_snapshot": lambda: {"approved": 1}, **patch}.items():
        monkeypatch.setattr(cli, k, v)
    monkeypatch.setattr(nd, "enable", lambda: None)             # the CLI's process-wide switch: the test holds the mode in a scope instead
    return cli


@pytest.mark.parametrize("dry", [True, False], ids=["practice", "control-real"])
def test_dreaming_cli_practice_run_prints_counts_only(monkeypatch, capsys, dry):
    """A dreaming row can carry memory text (the lint report): a practice run prints counts only. Failing before (ec861bfbc): it printed the rows."""
    cli = _cli(monkeypatch, dreams=[{"user_id": UID, "lint": {"duplicates": [{"text": "invented words about a quokka named Pemberton"}]}}])
    with nd.scope(dry):
        rc = asyncio.run(cli.main(skip_compaction=True, dry_run=dry))
    out = capsys.readouterr().out
    assert rc == 0 and "1 users processed" in out and ("quokka" in out) is not dry
    assert ("NIGHT_DRY_RUN job=dreaming" in out) is dry


@pytest.mark.parametrize("advised", [True, False])
def test_compaction_practice_reads_and_decides_but_never_posts(monkeypatch, advised):
    """The practice trigger reads the health and decides; the POST is counted only when a real run sends it. Failing before (ec861bfbc): counted blind."""
    import datetime as dtm

    sent = []

    def api(method, path, timeout):
        sent.append(method)
        return 200, ({"live_rows": 10, "compaction_advised": advised, "tombstone_ratio": 4.0, "threshold": 3} if method == "GET" else {"ok": True})
    cli = _cli(monkeypatch, "zoe_nightly_dreaming_compact", _api=api)
    monkeypatch.delenv("ZOE_MEMORY_INDEX_COMPACT_DAY", raising=False)
    sunday = dtm.datetime(2026, 12, 13, 2, 30)
    with nd.scope():
        assert cli.weekly_index_compaction(sunday) == 0
        assert sent == ["GET"] and nd.summary() == ({"api.compact_index": 1} if advised else {})
    sent.clear()
    assert cli.weekly_index_compaction(sunday) == 0 and sent == (["GET", "POST"] if advised else ["GET"]), "control: the real run posts when advised"


def test_only_compaction_practice_runs_only_the_trigger(monkeypatch, capsys):
    """``--only-compaction --dry-run`` is the practice of ``--only-compaction``: the trigger alone. Failing before (ec861bfbc): it ran the whole dreaming job."""
    ran = []

    async def dreams(_db):
        ran.append("dreaming")
        return []
    cli = _cli(monkeypatch, "zoe_nightly_dreaming_only", run_dreaming=dreams, run_compaction_trigger=lambda: ran.append("trigger") or 0)
    with nd.scope():
        rc = asyncio.run(cli.main(only_compaction=True, dry_run=True))
    assert rc == 0 and ran == ["trigger"] and "NIGHT_DRY_RUN job=dreaming" in capsys.readouterr().out


def test_dreaming_memory_quality_snapshot_appends_nothing(world, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", list(sys.path))     # the script prepends the live checkout's path: keep it out of this session
    cli = _load_script("zoe_nightly_dreaming_dry", "scripts/maintenance/zoe-nightly-dreaming.py")
    fake = types.ModuleType("palace_client")

    class Client:
        def get_collection(self, _name):
            return types.SimpleNamespace(get=lambda include=None: {"metadatas": [{"status": "approved"}, {"status": "pending"}]})
    fake.open_palace_client = lambda _p: Client()
    monkeypatch.setitem(sys.modules, "palace_client", fake)
    monkeypatch.setenv("HOME", str(tmp_path))
    with nd.scope(), armed():
        world.rec.writes.clear()
        entry = cli.memory_quality_snapshot()
        assert world.rec.writes == [] and entry["approved"] == 1 and nd.summary() == {"file.memory_quality_log": 1}
    world.rec.raising = False
    with armed():
        cli.memory_quality_snapshot()
    assert world.rec.writes, "control: a real run appends to the jsonl"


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
    assert "secret" not in nd.line("x")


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


def test_init_pool_is_read_only_only_in_a_practice_run(monkeypatch):
    seen = []

    class Pool:
        def is_closing(self):
            return False

    async def create_pool(*a, **k):
        seen.append(k)
        return Pool()
    monkeypatch.setattr(db_pool.asyncpg, "create_pool", create_pool)
    monkeypatch.setenv("POSTGRES_URL", "postgresql://u@127.0.0.1:9/x")

    async def go():
        monkeypatch.setattr(db_pool, "_pool", None)
        await db_pool.init_pool()
    asyncio.run(go())
    with nd.scope():
        asyncio.run(go())
    monkeypatch.setattr(db_pool, "_pool", None)
    assert seen[0] == {"min_size": 2, "max_size": 10, "command_timeout": 30}
    assert seen[1]["server_settings"] == {"default_transaction_read_only": "on"}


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
        assert asyncio.run(svc.ingest("x", user_id=UID)) is None
        assert asyncio.run(svc.search("x", user_id=UID))
        svc._collection().upsert(ids=["a", "b"], documents=["x", "y"], metadatas=[{}, {}])
        ro = memory_service._palace_client(key)
        ro.get_collection("drawers").update(ids=["a"], metadatas=[{}])
        ro.get_or_create_collection("absent-but-listed").delete(ids=["a"])
        assert ro.get_collection("drawers").get(ids=["today-0"])["ids"] == ["today-0"]
        assert world.rec.writes == []
        assert nd.summary() == {"memory.ingest": 1, "store.delete": 1, "store.update": 1, "store.upsert": 2}


def test_reject_ledger_keeps_counts_in_memory(monkeypatch, tmp_path):
    import memory_reject_ledger as rl

    path = str(tmp_path / "ledger.json")
    monkeypatch.setattr(rl, "_MEM", {"h": {"k": 1}})
    with nd.scope():
        rl._flush_locked(path, force=True)
        assert not os.path.exists(path) and rl._MEM == {"h": {"k": 1}} and nd.summary() == {"file.reject_ledger": 1}
    rl._flush_locked(path, force=True)
    assert os.path.exists(path), "control: a real flush writes the file"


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


# ── the CLIs ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_each_cli_has_dry_run_and_enables_it_before_the_pool(rel="scripts/maintenance/zoe-nightly-dreaming.py"):
    src = (REPO / rel).read_text(encoding="utf-8")
    assert '"--dry-run"' in src
    assert src.index("night_dry_run.enable()") < src.index("await init_pool()")
