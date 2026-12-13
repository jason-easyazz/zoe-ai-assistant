"""The night jobs' PRACTICE MODE: NO write, and the same model calls as a real run; reads are approximate.

The guarantee is exactly this: (1) nothing is written; (2) every model call a real run makes is made, with the same prompts; (3) reads are
APPROXIMATE: a read that only follows a suppressed write is skipped with it (the neighbour rows REM reads inside its night write, a
synthesis row's post-check and re-read after its refused ingest). The purpose is model-call timing for a new night model, not read parity.

Three night jobs (the digest, dreaming, the pendant clean read) had no way to run without changing the household's stores, so a new
night model could not be rehearsed on them in daylight. ``--dry-run`` on their CLIs (or ``dry_run=True`` on their entry functions)
turns this mode on. It is plumbing only: product policy stays where it is.

Two layers, so a write is refused even where nobody thought to put a guard:

1. **The job's own write sites** ask ``skip(kind)``: in a practice run it counts the write it WOULD have made (by kind, never the
   text) and the job carries on exactly as if it had (a would-be supersede still ends that fact's handling, as the real one does).
2. **The storage doors** refuse every write in the process whatever code reaches them: ``db_pool`` (a write statement on an
   ``AsyncpgCompat`` connection is counted and answered empty; a pool opened while the mode is on is READ ONLY at the server,
   ``default_transaction_read_only``, so a raw connection's write fails at Postgres), ``memory_service.get_memory_service`` (a
   proxy: reads pass, every other method is counted and refused) and ``memory_service._palace_client`` (the Chroma client: every
   collection it hands out refuses ``add`` / ``upsert`` / ``update`` / ``delete`` / ``modify``), and the file writers the jobs
   reach (the reject ledger, the memory-quality jsonl, the agent-sync files).

The state is PROCESS-wide, not a context variable: the memory store runs its calls on executor threads and schedules background
ticks, and neither inherits a context. A CLI calls ``enable()`` once, BEFORE it opens the database pool, and never turns it off (a
background write scheduled during the run cannot land after it). An entry function's ``dry_run=True`` uses ``async_scope()``: the
memory store's deferred access ticks are suppressed at their source (counted as ``memory.tick_access``), and before the scope ends it
waits for every task started inside it; a task still running after ``LATE_TASK_WAIT_S`` keeps the mode ON until it finishes, so nothing
started in a practice run ever runs outside it. Tests use ``scope()`` (each test's own event loop ends inside it).

``summary()`` is counts by kind only: ``memory.ingest``, ``db.update.omi_segments``, ``store.upsert``, ``file.reject_ledger`` ...
Never a fact, a name or a turn (the logs are privacy-swept).
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
import threading
from collections import Counter
from typing import Any, Callable, Iterator

_ACTIVE = False
_ENABLED = False                              # enable(): on for the rest of the process
_LATE: "set[asyncio.Task]" = set()           # tasks started in an async_scope that outlived its wait: the mode stays on until they end
LATE_TASK_WAIT_S = 60.0
_LEDGER: "Counter[str]" = Counter()
_LOCK = threading.Lock()


def active() -> bool:
    """Is this process in a practice run?"""
    return _ACTIVE


def enable() -> None:
    """Turn the practice mode on for the rest of this process (a CLI's ``--dry-run``; call it before ``init_pool``)."""
    global _ACTIVE, _ENABLED
    _ACTIVE = _ENABLED = True


def _off() -> None:
    """End a scope: the mode stays on while the process is enabled or a late task from a practice run is still running."""
    global _ACTIVE
    _ACTIVE = _ENABLED or bool(_LATE)


def _late_done(task: "asyncio.Task") -> None:
    _LATE.discard(task)
    _off()


@contextlib.contextmanager
def scope(on: bool = True) -> Iterator[None]:
    """The mode for a block (tests, the lab, an entry function's ``dry_run=True``). ``on=False`` is a no-op. Re-entrant: an inner
    scope inside an active one changes nothing and keeps the ledger. An outer scope starts a fresh ledger and restores the
    previous state on exit."""
    global _ACTIVE
    if not on or _ACTIVE:
        yield
        return
    with _LOCK:
        _LEDGER.clear()
    _ACTIVE = True
    try:
        yield
    finally:
        _off()


@contextlib.asynccontextmanager
async def async_scope(on: bool = True) -> "Any":
    """``scope()`` for an entry function: before the mode ends, every task started inside it is awaited (bounded); one still running
    keeps the mode ON until it ends. Nothing a practice run started can write after it returns."""
    global _ACTIVE
    if not on or _ACTIVE:
        yield
        return
    before = asyncio.all_tasks()
    with _LOCK:
        _LEDGER.clear()
    _ACTIVE = True
    try:
        yield
    finally:
        new = {t for t in asyncio.all_tasks() - before if t is not asyncio.current_task() and not t.done()}
        if new:
            await asyncio.wait(new, timeout=LATE_TASK_WAIT_S)
        for t in new:
            if not t.done():
                _LATE.add(t)
                t.add_done_callback(_late_done)
        _off()


def would(kind: str, n: int = 1) -> None:
    """Count ``n`` writes of ``kind`` that the practice run did not make."""
    with _LOCK:
        _LEDGER[str(kind)] += max(0, int(n))


def skip(kind: str, n: int = 1) -> bool:
    """A job's write site: True (and counted) when this is a practice run, so the caller skips the write; False otherwise."""
    if not _ACTIVE:
        return False
    would(kind, n)
    return True


def summary() -> "dict[str, int]":
    """``{kind: count}`` of every write the practice run refused, sorted."""
    with _LOCK:
        return dict(sorted(_LEDGER.items()))


def line(job: str) -> str:
    """ONE counts-only line for a job's report: ``NIGHT_DRY_RUN job=digest would_write=7 kinds=db.insert.x:2,memory.ingest:5``."""
    s = summary()
    kinds = ",".join(f"{k}:{v}" for k, v in s.items()) or "-"
    return f"NIGHT_DRY_RUN job={job} would_write={sum(s.values())} kinds={kinds}"


# ── SQL ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

_STRIP = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*|/\*.*?\*/", re.S)
_READ_START = ("SELECT", "WITH", "VALUES", "SHOW", "EXPLAIN", "TABLE", "BEGIN", "START", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE")
_WRITE_WORD = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP|GRANT|REVOKE|COPY|VACUUM|REINDEX|CLUSTER|REFRESH|NOTIFY)\b",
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
    """``db.<verb>.<table>`` (``db.update.omi_segments``) for the ledger: a statement's verb and target, never its values."""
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
        if (name not in MEMORY_READS) if not name.startswith("_") else bool(_PRIVATE_WRITE.search(name)):
            return _refused(f"memory.{name}", attr)
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        would("memory.setattr")


def read_only_memory(svc: Any) -> Any:
    return svc if isinstance(svc, ReadOnlyMemory) else ReadOnlyMemory(svc)
