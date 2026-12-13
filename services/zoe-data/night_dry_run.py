"""The night jobs' PRACTICE MODE: nothing is written; the jobs on top of it make the same model calls as a real run, reads approximate
(a read that only follows a suppressed write is skipped with it). Purpose: model-call timing for a new night model, not read parity.

Two layers: (1) a job's own write sites ask ``skip(kind)`` (counted by kind, the job carries on as if it had written); (2) the storage
doors refuse every write whatever code reaches them: ``db_pool`` (every connection acquired in the mode is READ ONLY at Postgres,
whatever pool it comes from; the SQL classifier only feeds the count), ``memory_service.get_memory_service`` (a read-only proxy) and
``_palace_client`` (read-only collections; a missing store reads empty and is not created; an existing one is never migrated).

The mode is CONTEXT-scoped (a ``ContextVar``): a scope's tasks and ``to_thread`` calls carry it for their whole life, work outside is
never affected, overlapping scopes are independent. ``loop.run_in_executor`` does not copy the context: the store's executor paths
(``memory_service._run_sync``, ``memory_digest``'s write helper) wrap their callable with ``carry()``. A CLI calls ``enable()`` (the
whole process) BEFORE it opens its pool. The store's access ticks are suppressed at their source.
``summary()`` is counts by kind only, never a fact, a name or a turn.
"""
from __future__ import annotations

import contextlib
import contextvars
import inspect
import re
import threading
from collections import Counter
from typing import Any, Callable, Iterator

class _Run:
    """One practice run's state: its ledger (counts by kind). Carried by the context, so it follows every task and ``to_thread`` call
    started inside the run, for their whole life, and nothing outside it."""

    __slots__ = ("ledger", "shadow")

    def __init__(self) -> None:
        self.ledger: "Counter[str]" = Counter()
        self.shadow: "dict[str, list]" = {}          # user -> the rows this run's refused ingests would have stored (in memory only)


_MODE: "contextvars.ContextVar[_Run | None]" = contextvars.ContextVar("night_dry_run", default=None)
_ENABLED: "_Run | None" = None                # enable(): the whole process (a CLI's --dry-run)
_LOCK = threading.Lock()


def _run() -> "_Run | None":
    return _MODE.get() or _ENABLED


def active() -> bool:
    """Is this context (this task, this thread's carried context, or an enabled process) in a practice run?"""
    return _run() is not None


def enabled() -> bool:
    """Is the WHOLE process in a practice run (``enable()``)? Only then may a pool be created read only (a scope's pool is the process's)."""
    return _ENABLED is not None


def enable() -> None:
    """Turn the practice mode on for the rest of this process (a CLI's ``--dry-run``; call it before ``init_pool``)."""
    global _ENABLED
    _ENABLED = _ENABLED or _Run()


@contextlib.contextmanager
def scope(on: bool = True) -> Iterator[None]:
    """The mode for this context (tests, the lab, an entry function). ``on=False`` is a no-op; inside a practice run it changes nothing
    and shares that run's ledger. Tasks started inside keep the mode for their whole life; work outside is never affected."""
    if not on or active():
        yield
        return
    token = _MODE.set(_Run())
    try:
        yield
    finally:
        _MODE.reset(token)


@contextlib.asynccontextmanager
async def async_scope(on: bool = True) -> "Any":
    """``scope()`` for an entry function (no waiting: a task it started carries the mode by itself)."""
    with scope(on):
        yield


def carry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` with this context's practice run, for an executor thread (``loop.run_in_executor`` does not copy the context, unlike
    ``asyncio.to_thread``). Only this mode is carried, no other context variable."""
    run = _MODE.get()
    if run is None:
        return fn

    def call(*a: Any, **k: Any) -> Any:
        token = _MODE.set(run)
        try:
            return fn(*a, **k)
        finally:
            _MODE.reset(token)
    return call


def would(kind: str, n: int = 1) -> None:
    """Count ``n`` writes of ``kind`` that the practice run did not make (nothing outside a practice run)."""
    run = _run()
    if run is not None:
        with _LOCK:
            run.ledger[str(kind)] += max(0, int(n))


def skip(kind: str, n: int = 1) -> bool:
    """A job's write site: True (and counted) in a practice run, so the caller skips the write; False otherwise."""
    if not active():
        return False
    would(kind, n)
    return True


def summary() -> "dict[str, int]":
    """``{kind: count}`` of every write this practice run refused, sorted."""
    run = _run()
    with _LOCK:
        return dict(sorted(run.ledger.items())) if run else {}


def line(job: str) -> str:
    """ONE counts-only line for a job's report: ``NIGHT_DRY_RUN job=digest would_write=7 kinds=db.insert.x:2,memory.ingest:5``."""
    s = summary()
    kinds = ",".join(f"{k}:{v}" for k, v in s.items()) or "-"
    return f"NIGHT_DRY_RUN job={job} would_write={sum(s.values())} kinds={kinds}"


# ── SQL ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

_STRIP = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*.*?\*/", re.S)
_READ_START = ("SELECT", "WITH", "VALUES", "SHOW", "EXPLAIN", "TABLE", "BEGIN", "START", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE")
_WRITE_WORD = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP|GRANT|REVOKE|COPY|VACUUM|REINDEX|CLUSTER|REFRESH|NOTIFY|"
                         r"SET|RESET|SET_CONFIG|SETVAL|NEXTVAL|DISCARD|LOCK)\b",                 # a session change (set_config) is a write too
                         re.I)
_TARGET = re.compile(r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO|TRUNCATE(?:\s+TABLE)?|"
                     r"(?:CREATE|ALTER|DROP)\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW)(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+([A-Za-z_][\w.]*)", re.I)


def _bare(sql: str) -> str:
    return _STRIP.sub(" ", str(sql or "")).strip().lstrip("(").strip()


def is_write_sql(sql: str) -> bool:
    """Could this statement change the database? Fail-CLOSED: anything that does not start like a read, or names a write verb
    anywhere outside a literal or a comment (a data-modifying CTE, ``SELECT ... FOR UPDATE``, ``SET``), counts as a write. A read
    misjudged as a write answers empty in a practice run; a write is never misjudged as a read."""
    bare = _bare(sql)
    first = bare.split(None, 1)[0].upper() if bare else ""
    return first not in _READ_START or bool(_WRITE_WORD.search(bare))


def sql_kind(sql: str) -> str:
    """``db.<verb>.<table>`` (``db.insert.open_loops``) for the ledger: a statement's verb and target, never its values."""
    bare = _bare(sql)
    m = _WRITE_WORD.search(bare)
    verb = (m.group(1) if m else (bare.split(None, 1)[0] if bare else "statement")).lower()
    t = _TARGET.search(bare)
    return f"db.{verb}.{t.group(1).lower()}" if t else f"db.{verb}"


_EMPTY = {"fetch": [], "fetchrow": None, "fetchval": None, "executemany": None}


def read_only_sql(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """A raw asyncpg method (``fetch`` / ``fetchrow`` / ``fetchval`` / ``execute`` / ``executemany``) that answers a write
    statement empty (counted) and passes every read through."""

    async def call(sql: str, *a: Any, **k: Any) -> Any:
        if is_write_sql(sql):
            would(sql_kind(sql), len(a[0]) if name == "executemany" and a and isinstance(a[0], (list, tuple)) else 1)
            return f"{sql_kind(sql).split('.')[1].upper()} 0" if name == "execute" else _EMPTY.get(name)
        return await fn(sql, *a, **k)
    return call


# ── the memory store (Chroma) ──────────────────────────────────────────────────────────────────────────────────────────

_COLLECTION_WRITES = frozenset({"add", "upsert", "update", "delete", "modify", "fork"})


def _n_ids(k: "dict[str, Any]") -> int:
    ids = k.get("ids")
    return len(ids) if isinstance(ids, (list, tuple)) else 1


class _EmptyCollection:
    """What a practice run gets where the real run would have CREATED a collection: reads answer empty, writes are counted."""

    name = "dry-run-empty"
    metadata: "dict[str, Any]" = {}

    def get(self, **_k: Any) -> dict:
        return {"ids": [], "documents": [], "metadatas": [], "embeddings": None}

    def query(self, **k: Any) -> dict:
        n = len(k.get("query_texts") or k.get("query_embeddings") or [None])
        return {"ids": [[]] * n, "documents": [[]] * n, "metadatas": [[]] * n, "distances": [[]] * n}

    def count(self) -> int:
        return 0

    def __getattr__(self, name: str) -> Any:
        if name in _COLLECTION_WRITES:
            return lambda *a, **k: would(f"store.{name}", _n_ids(k))
        raise AttributeError(name)


class ReadOnlyCollection:
    """A Chroma collection whose writes are counted and refused; every other attribute is the real one."""

    __slots__ = ("_col",)

    def __init__(self, col: Any):
        object.__setattr__(self, "_col", col)

    def __getattr__(self, name: str) -> Any:
        if name in _COLLECTION_WRITES:
            return lambda *a, **k: would(f"store.{name}", _n_ids(k))
        return getattr(self._col, name)


class ReadOnlyClient:
    """A Chroma client whose collections are read only; creating, deleting or resetting one is counted and refused. A pure forwarder:
    it never names a collection itself (the caller's name passes through, and the caller is the forget-reach inventory's call site)."""

    __slots__ = ("_client",)
    _OPEN = frozenset({"get_collection", "get_or_create_collection"})
    _REFUSE = frozenset({"create_collection", "delete_collection", "reset", "clear_system_cache"})

    def __init__(self, client: Any):
        object.__setattr__(self, "_client", client)

    def __getattr__(self, name: str) -> Any:
        if name in self._REFUSE:
            def refused(*_a: Any, **_k: Any) -> Any:
                would(f"store.{name}")
                return _EmptyCollection() if name == "create_collection" else None
            return refused
        if name not in self._OPEN:
            return getattr(self._client, name)
        opener = getattr(self._client, "get_collection")          # get_or_create never creates in a practice run

        def open_read_only(*a: Any, **k: Any) -> Any:
            try:
                return read_only_collection(opener(*a, **{x: v for x, v in k.items() if x in ("name", "embedding_function")}))
            except Exception:  # noqa: BLE001
                if name == "get_collection":
                    raise
                would("store.create_collection")              # absent: the real run would have created it
                return _EmptyCollection()
        return open_read_only


class _NoStore:
    """A practice run's view of a palace that does not exist yet: no collection, and nothing is created on disk."""

    def get_collection(self, *_a: Any, **_k: Any) -> Any:
        raise LookupError("no store")

    def list_collections(self) -> list:
        return []


def empty_client() -> Any:
    return ReadOnlyClient(_NoStore())


class StoreNeedsMigration(RuntimeError):
    """The palace on disk needs a chromadb migration: a practice run never migrates (that is a write), so it refuses."""


def read_only_collection(col: Any) -> Any:
    return col if isinstance(col, (ReadOnlyCollection, _EmptyCollection)) else ReadOnlyCollection(col)


def read_only_client(client: Any) -> Any:
    return client if isinstance(client, ReadOnlyClient) else ReadOnlyClient(client)


# ── the memory service ─────────────────────────────────────────────────────────────────────────────────────────────────

#: the MemoryService methods that only READ. Every other public method is refused in a practice run (fail-closed: a new writer is
#: refused before anyone lists it). A read's own side effect (``search`` schedules an access tick) is refused one door down.
MEMORY_READS = frozenset({
    "search", "get", "list_by_status", "list_all_by_status_strict", "list_all_rows_strict", "load_for_prompt", "load_durable_for_hop",
    "recheck_durable", "load_recent_for_prompt", "history", "export_user", "collection_sizes_by_user", "index_health",
    "scrub_pending_ids", "list_by_entity",
})
_PRIVATE_WRITE = re.compile(r"write|update|upsert|append|delete|erase|archive|tick|mark|clear|record|relink|restore|retire|supersede|"
                            r"flag|sweep|scrub|compact|ingest|store|save|put|set_|undo", re.I)


def _refused(kind: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(fn):
        async def acall(*_a: Any, **_k: Any) -> None:
            would(kind)
        return acall

    def call(*_a: Any, **_k: Any) -> None:
        would(kind)
    return call


def _shadow_ingest(text: Any = None, *_a: Any, user_id: Any = None, **k: Any) -> None:
    """Keep the row a refused ingest would have stored, IN MEMORY, so a later prompt in the same practice run (the Sunday portrait reads
    that night's synthesis insights) is the one a real run builds. The text passes the real ingest's scrub (``scrub_pii``, as for a
    memory fact: ``contact=False``); a text it would reject is not kept. Other ingest gates (a duplicate) are not re-run."""
    import datetime
    from memory_service import MemoryRef, scrub_pii

    run = _run()
    if run is None or not text or not user_id or str(k.get("status") or "approved") != "approved":
        return
    clean, reject = scrub_pii(str(text), contact=False)
    if reject:
        return
    md = {"user_id": str(user_id), "status": "approved", "source": k.get("source") or "", "memory_type": k.get("memory_type") or "",
          "confidence": k.get("confidence", 0.7), "access_count": 0,
          "added_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    with _LOCK:
        rows = run.shadow.setdefault(str(user_id), [])
        rows.append([MemoryRef(f"dry-run-{len(rows)}", clean, md), None])          # [row, the source ids it came from]


def note_sources(user_id: str, ids: "list[str]") -> None:
    """The source rows the last in-memory row of ``user_id`` came from (the synthesis pass names them). Only a row whose sources are
    all still live feeds a later prompt. A no-op outside a practice run."""
    run = _run()
    rows = run.shadow.get(str(user_id)) if run else None
    if rows and rows[-1][1] is None:
        rows[-1][1] = list(ids)


def _live_sources(svc: Any, user_id: str, ids: "list[str]") -> set:
    """The sources still live NOW, by the synthesis pass's own predicate (``memory_digest._live_ids``), read through a read-only handle."""
    from memory_digest import _live_ids
    return _live_ids(read_only_collection(svc._collection()), user_id, ids, ["approved"] * len(ids))


def _with_shadow(load: Callable[..., Any], svc: Any) -> Callable[..., Any]:
    async def call(user_id: str, *a: Any, limit: int = 20, **k: Any) -> Any:
        import asyncio

        rows = await load(user_id, *a, limit=limit, **k)
        run = _run()
        extra = []
        for row, sources in list(run.shadow.get(str(user_id), ())) if run else []:
            # a forget or a member erase since the row was made drops it: no source known, or one not live, and it is not served
            if sources and set(sources) <= await asyncio.to_thread(_live_sources, svc, str(user_id), sources):
                extra.append(row)
        if not extra:
            return rows
        return rank_for_prompt(list(rows) + extra, user_id, limit)
    return call


def rank_for_prompt(rows: list, user_id: str, limit: int) -> list:
    """``load_for_prompt``'s own order (``MemoryService._metadata_read``, unchanged) over these rows."""
    import types
    from memory_service import MemoryService
    return MemoryService._metadata_read(types.SimpleNamespace(_visible_rows=lambda _u, _now: list(rows)), user_id, limit)


class ReadOnlyMemory:
    """The memory service as a practice run sees it: reads are the real ones, writes are counted and answer None."""

    __slots__ = ("_svc",)

    def __init__(self, svc: Any):
        object.__setattr__(self, "_svc", svc)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._svc, name)
        if not callable(attr):
            return attr
        if name in ("_collection", "_audit_collection"):
            return lambda *a, **k: read_only_collection(attr(*a, **k))
        if name == "ingest":
            async def ingest(*a: Any, **k: Any) -> None:
                would("memory.ingest")
                _shadow_ingest(*a, **k)
            return ingest
        if name == "load_for_prompt":
            return _with_shadow(attr, self._svc)
        if (name not in MEMORY_READS) if not name.startswith("_") else bool(_PRIVATE_WRITE.search(name)):
            return _refused(f"memory.{name}", attr)
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        would("memory.setattr")


def read_only_memory(svc: Any) -> Any:
    return svc if isinstance(svc, ReadOnlyMemory) else ReadOnlyMemory(svc)
