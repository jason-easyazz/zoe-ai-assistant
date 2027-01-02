"""MemoryService - the sole read/write surface for Zoe memory.

This module is the backend-pluggable facade every caller should use. The
first implementation wraps MemPalace (Chroma under the hood) but callers
see only opaque `MemoryRef` objects - `wing`, `drawer`, `room`, and Chroma
collection names never leak above this module. Swapping to raw `chromadb`
or to a different vector store becomes a one-file change.

Contract (`memory_and_self-learning_audit` plan, Phase 1):

  * ingest()          - THE only way facts enter the store.
  * load_for_prompt() - the only path the agent system prompt uses.
  * search()          - the only path any semantic query uses.
  * review()          - UI approve/reject/edit.
  * tick_access()     - bumps access_count + last_accessed; called on every hit.
  * delete_user()     - admin-only `/api/users/{id}/forget`.
  * export_user()     - admin-only full JSON dump.

Safety rails enforced here, not in callers:

  * per-user `asyncio.Lock`    -> serialises concurrent writes for a single user.
  * idempotency keys           -> (user_id, user_turn_id) same call twice = one row.
  * fail-closed on missing     -> no anonymous writes. user_id is mandatory.
  * PII scrubber               -> Luhn CC, SSN-shape, 2FA, password-adjacent.
  * immutable audit log        -> every mutation appends to `mempalace_audit`.
  * metrics                    -> every path instruments `zoe_memory_*` counters.
  * AUTHORITY (memory_authority.py) -> every row carries a provenance CLASS from an
    allow-list (operator 6 > user_confirmed 5 > user_stated 4 > user_stated_derived 3 > user_unverified 2 >
    model_from_turn 1 > model_from_transcript 0; unknown writers rank 0) plus `authority`
    (user_stated | user_confirmed | inferred), `origin`, `turn_ref`, `model`, derived at
    write time from the real writer. ingest(), review(edit|archive|reject|approve),
    supersede_by() and archive_duplicate() are the ONE choke point: a write below the user
    classes can never supersede, archive or contradict a row that outranks it about the
    same subject + attribute - it leaves a `disputed` candidate linked via `contradicts_id`
    and logs `AUTHORITY_BLOCKED writer=<name> kind=<attr>`. A supersede records the NEW
    writer's provenance (never the old row's source / session / excerpt). The identity wall
    (identity_facts) is the special case "the user's own name is never writable by an
    automatic writer at all". ZOE_MEMORY_AUTHORITY=enforce|shadow|off.
"""

from __future__ import annotations

import memory_actor
import memory_door as _memory_door
import asyncio
import contextlib
import functools
import datetime
import hashlib
import json
from user_prefs import MEMORY_OPT_OUT_SOURCES
import logging
import math
import os
import bisect
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional

import memory_authority as _auth
import memory_forgotten as _forgotten
import own_words as _own_words
import memory_temporal as _temporal
from time_utils import zoe_timezone as _zoe_timezone   # the household's day for relative dates on said-time rows
import typed_env as _typed_env   # stdlib-only parsers (no zoe-data imports): a flag read in a write path imports nothing
import erase_watermark as _erase_watermark
import user_erase_gate as _erase_gate
from live_store_guard import (
    LiveStoreViolation,
    assert_palace_open_allowed,
    assert_write_allowed,
    guard_collection,
)
from memory_captured_at import FUTURE_SKEW, parse_captured_at, value_shape
from memory_importance import score_importance
from user_filters import is_unidentified as _is_unidentified

# write-counter / reject-ledger status for a write refused because the turn identified nobody
GUEST_DROP = "guest_drop"

try:
    from memory_metrics import (
        memory_write_count,
        memory_search_latency_ms,
        memory_search_hit_count,
        memory_dedup_skip_count,
        memory_pii_reject_count,
    )
    _METRICS_OK = True
except ImportError:  # pragma: no cover
    # memory_metrics is an optional instrumentation module; silently degrade.
    _METRICS_OK = False

logger = logging.getLogger(__name__)

#: the stored (``candidate_``-prefixed) spelling of the affect metadata keys
#: ``contradicts_id`` prefix of a candidate that disputes a people-graph edge
_EDGE_REF = "edge:"
_AFFECT_CANDIDATE_KEYS = frozenset(f"candidate_{k}" for k in _auth.AFFECT_KEYS)

_MEMPALACE_DATA = os.environ.get(
    "MEMPALACE_DATA_DIR", os.path.expanduser("~/.mempalace")
)

_AUDIT_COLLECTION = os.environ.get("ZOE_MEMORY_AUDIT_COLLECTION", "mempalace_audit")

# Constant embedding for audit rows — they are metadata-filtered only, never
# semantically searched, so computing a real MiniLM vector per memory mutation
# is pure waste. 384-dim to match the collection's existing rows; unit-basis
# (not all-zero) so it is valid under any hnsw space. Kept as a TUPLE for
# immutability; chromadb 0.6.3 validation requires a list-of-lists
# (types.normalize_embeddings: isinstance(target[0], list)), so callers pass a
# fresh list(...) copy per upsert — which also means no shared mutable object
# ever reaches chroma. See _append_audit_sync.
_AUDIT_NULL_EMBEDDING: tuple[float, ...] = (1.0,) + (0.0,) * 383
# ONE chromadb.PersistentClient per resolved palace dir, shared by the drawers and the
# audit collections (the name predates the drawers moving onto it). Two clients on
# different spellings of one path would be two systems writing one SQLite.
import night_dry_run as _night_dry_run  # noqa: E402 - the practice mode (stdlib only, no zoe-data imports)
_AUDIT_CLIENTS: dict[str, Any] = {}
_AUDIT_CLIENTS_LOCK = threading.Lock()

_DRAWERS_COLLECTION = "mempalace_drawers"
_DRAWERS_EF: Any = None
_DRAWERS_EF_LOCK = threading.Lock()


def _palace_client(data_dir: str) -> Any:
    """The cached PersistentClient for ``data_dir`` (resolved, so every spelling shares it)."""
    key = os.path.realpath(os.path.abspath(os.path.expanduser(data_dir)))
    # Hard guard (live_store_guard): a pytest session may never open the household palace —
    # checked on EVERY call, not only the first, so a cached client cannot launder it.
    assert_palace_open_allowed(key)
    client = _AUDIT_CLIENTS.get(key)
    if client is None:
        with _AUDIT_CLIENTS_LOCK:
            client = _AUDIT_CLIENTS.get(key)
            if client is None:
                if os.environ.get("ZOE_MEMORY_HEAP_SCRUB", "").strip().lower() in ("1", "true", "yes", "on"):
                    # opt-in (default OFF: the allocator is process-wide, the voice path shares this process):
                    # keep hnswlib's index-file writes free of the remains of freed text. See memory_residue.
                    import memory_residue
                    memory_residue.enable_heap_scrub()
                import night_dry_run
                practice = night_dry_run.active()
                if practice and not os.path.isfile(os.path.join(key, "chroma.sqlite3")):
                    return night_dry_run.empty_client()   # a practice run on a store that does not exist yet: empty, nothing created
                import chromadb
                _check_palace_format(key, getattr(chromadb, "__version__", "0"))
                if practice:
                    # chromadb 1.5.9 opens with migrations "apply" (rust/sqlite/src/config.rs): an out-of-date store would be migrated,
                    # a write. "validate" opens an up-to-date store without changing it and refuses one that needs a migration.
                    try:
                        client = chromadb.PersistentClient(path=key, settings=chromadb.Settings(migrations="validate"))
                    except Exception as exc:  # noqa: BLE001 - the type only
                        raise night_dry_run.StoreNeedsMigration(f"cannot practise on a store that needs migration ({type(exc).__name__})") from None
                else:
                    client = chromadb.PersistentClient(path=key)
                _AUDIT_CLIENTS[key] = client
    import night_dry_run
    # a night job's practice run: every collection this client hands out refuses writes (counted), whoever asks for it
    return night_dry_run.read_only_client(client) if night_dry_run.active() else client


def _check_palace_format(palace_dir: str, chromadb_version: str) -> None:
    """Refuse a client whose major version disagrees with the palace's on-disk format.

    B0.8: a 1.x client silently migrates a 0.6 palace IN PLACE on first open (one-way),
    and a 0.6.3 client dies on a 1.x palace. Read the format from SQLite (``mode=ro``),
    before chromadb touches the file: sysdb migration 00010 exists only in 1.x.
    Mirrors ``scripts/lib/palace_client.py`` (scripts cannot import service code).
    """
    import sqlite3

    db = os.path.join(palace_dir, "chroma.sqlite3")
    if not os.path.exists(db):
        return  # a brand-new palace takes whatever this client writes
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT max(version) FROM migrations WHERE dir = 'sysdb'").fetchone()
    except sqlite3.OperationalError as exc:
        # An EXISTING chroma.sqlite3 whose format cannot be read (no migrations table, partial
        # restore, unknown schema) must fail closed: a 1.x client would otherwise initialise or
        # migrate it in place before the guard has identified it. Only a missing DB is "new".
        raise RuntimeError(
            f"palace {palace_dir} has a chroma.sqlite3 whose format cannot be identified ({exc}); "
            "refusing to open it (see docs/knowledge/chroma-1-5-migration.md)"
        ) from exc
    finally:
        con.close()
    on_disk = "1.x" if row and row[0] is not None and int(row[0]) >= 10 else "0.6"
    client = "1.x" if int(str(chromadb_version).split(".")[0]) >= 1 else "0.6"
    if on_disk != client:
        raise RuntimeError(
            f"palace {palace_dir} is chromadb {on_disk} format but the installed client is "
            f"{chromadb_version}; refusing to open it (see docs/knowledge/chroma-1-5-migration.md)"
        )


def _drawers_embedding_function() -> Any:
    """One MiniLM ONNX session per process, reported under the name ``"default"``.

    B0.8 (chromadb 1.5.x): the palace's collections persist the embedding-function
    identity ``"default"``. Opening one WITHOUT an EF gives chroma's
    ``DefaultEmbeddingFunction``, which builds a fresh ``ONNXMiniLM_L6_V2`` (and ONNX
    session) on EVERY call: measured 0.42-0.89 s per query vs 0.18-0.27 s with this
    cached instance, and 0.11-0.22 s on 0.6.3. Passing a differently-named EF raises
    "Embedding function conflict", hence the name. The model is the same archive (SHA
    ``913d7300…``) that chroma pins in both 0.6.3 and 1.5.9; mempalace 3.10 uses the
    same trick (``embedding._build_ef_class``).
    """
    global _DRAWERS_EF
    if _DRAWERS_EF is None:
        with _DRAWERS_EF_LOCK:
            if _DRAWERS_EF is None:
                from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2

                from functools import cached_property

                import ort_arena
                # each batch padded to its own longest text, not a fixed 256 tokens: same vectors, ~10x faster
                from palace_embed import DynamicPadMixin

                class _ZoeMiniLM(DynamicPadMixin, ONNXMiniLM_L6_V2):
                    @staticmethod
                    def name() -> str:
                        return "default"

                    if not ort_arena.arena_enabled():
                        # Chroma's own session recipe minus the ORT CPU arena (ort_arena.py,
                        # -111 MB measured). ZOE_ORT_CPU_ARENA=1 restores chroma's model.
                        @cached_property
                        def model(self) -> Any:  # type: ignore[override]
                            so = self.ort.SessionOptions()
                            so.log_severity_level = 3
                            so.graph_optimization_level = self.ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                            return ort_arena.build_session(
                                self.ort,
                                os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "model.onnx"),
                                so,
                            )

                _DRAWERS_EF = _ZoeMiniLM()
    return _DRAWERS_EF


def _query_embeddings_once(col: Any, query: str) -> Any:
    """``query`` embedded exactly as ``col.query(query_texts=[query])`` would embed it, or None.

    chromadb 1.5.9 (``CollectionCommon._embed``, ``is_query=True``): a collection opened with an
    embedding function that is not chroma's ``DefaultEmbeddingFunction`` embeds query texts with
    ``self._embedding_function.embed_query(input=[query])``, and a ``query_embeddings`` argument of
    that shape (a list of float32 arrays) reaches the index unchanged. So calling the collection's
    OWN function here gives the same vector, which ``_semantic_search`` then reuses for both of its
    queries instead of embedding the same text twice. Any other shape (chroma's default function,
    a schema-configured one, a test double without a chroma embedding function) returns None and
    the caller keeps ``query_texts``, the path it always had.
    """
    try:
        from chromadb.api.types import DefaultEmbeddingFunction, EmbeddingFunction
    except Exception:  # noqa: BLE001 - no chroma here: the caller keeps query_texts
        return None
    ef = getattr(col, "_embedding_function", None)
    if not isinstance(ef, EmbeddingFunction) or isinstance(ef, DefaultEmbeddingFunction):
        return None
    return ef.embed_query(input=[query])


try:   # MEMORY_SEARCH_EMBED_SUMMARY s= searches= embeds= reused= (gap audit 2026-11-14.6); None = no instrument, search unchanged
    import perf_summary as _perf_summary

    _SEARCH_EMBED_SUMMARY = _perf_summary.Summary("MEMORY_SEARCH_EMBED", ("searches", "embeds", "reused"), log=logger)
except Exception:  # noqa: BLE001
    _SEARCH_EMBED_SUMMARY = None


def get_drawers_collection(data_dir: str) -> Any:
    """The recall (drawers) collection: Zoe's one opener, raw chromadb.

    Replaces ``mempalace.palace.get_collection`` (B0.8). mempalace 3.3.1's backend runs
    ``_fix_blob_seq_ids`` against the SQLite on every new client, which is unsafe on a
    1.x palace, and 3.10's wrapper adds file locks, where-validation and identity
    checks Zoe has never run under. What stays the same is what 3.3.1 did: a cached
    client, the existing collection as-is, and ``hnsw:space=cosine`` only when a brand-new
    palace has none yet. The live palace keeps its own ``l2`` space.
    """
    if not getattr(_OP_THREAD, "depth", 0):   # a leased op was admitted under the gate already
        _wait_for_maintenance_gate()
    client = _palace_client(data_dir)
    ef = _drawers_embedding_function()
    try:
        col = client.get_collection(_DRAWERS_COLLECTION, embedding_function=ef)
    except Exception:
        names = {getattr(c, "name", c) for c in client.list_collections()}
        if _DRAWERS_COLLECTION in names:
            raise  # it exists: this is a real error, never paper over it with a create
        col = client.create_collection(
            _DRAWERS_COLLECTION, metadata={"hnsw:space": "cosine"}, embedding_function=ef
        )
    # The one wrapped accessor: every direct drawer writer (digest passes, tick_access, supersede,
    # zoe_agent) gets its handle here. The service gets the raw collection; a non-service process on
    # the live palace gets a write-checking proxy (live_store_guard.GuardedCollection).
    return guard_collection(col, data_dir)


# ── Maintenance gate + in-process index compaction (ZOE_MEMORY_INDEX_COMPACT) ──────────
# chroma 1.x never compacts a persistent HNSW index; demo-user churn left 1,591 elements for
# 258 live rows on 2026-10-04 and owner-filtered queries came back empty. The fix is a
# rebuild from the STORED embeddings (delete + recreate the collection, re-add; nothing is
# re-embedded). Done in-process it needs ONE guarantee: while the collection is absent,
# nothing may call ``get_drawers_collection`` — its fallback would CREATE the collection
# with ``hnsw:space=cosine`` and race the rebuild into the wrong space. Every drawers read
# and write funnels through that opener (``MemoryService._collection`` and zoe_agent's
# direct call), so the opener waits on this event; it is SET in normal operation and
# CLEARED only for the duration of the swap, by the one compaction thread, which talks to
# the cached client directly and never through the opener.
#
# The gate alone only stops NEW openers. ``_run_sync`` uses the default (multi-threaded)
# executor, so an operation that already holds a handle can still be mid-flight when the
# gate closes — a write landing between the export and the delete would be lost, a later
# one would use a stale collection id. Hence the LEASE: ``collection_op`` admits an
# operation under the gate and counts it until it ends (``_run_sync`` wraps every executor
# call; direct users of the opener wrap their whole read-modify-write). The compaction
# closes the gate, then DRAINS the count to zero (bounded) before it exports, and aborts
# with no change if it cannot. Reader/writer lock semantics, spelled out.
_MAINTENANCE_OPEN = threading.Event()
_MAINTENANCE_OPEN.set()
_MAINTENANCE_WAIT_S = 60.0          # a caller blocks at most this long before raising
_MAINTENANCE_DRAIN_S = 30.0         # the compaction waits at most this long for in-flight ops
_MAINTENANCE_POLL_S = 0.5           # waiters re-check the blocked marker this often
# Fail-closed state: set (never cleared by the compaction) when a rebuild failed AND the
# restore from the export could not be verified. The gate then STAYS cleared — reopening
# would let the opener's fallback create an empty cosine collection over a partial store —
# every opener/lease call fails fast with the reason, ``index-health`` reports it, and the
# operator restores the tar with zoe-data stopped (runbook §22). A restart clears it.
_MAINTENANCE_BLOCKED: dict[str, Any] | None = None
_OPS_COND = threading.Condition()   # guards _ACTIVE_OPS; notified when a lease is released
_ACTIVE_OPS = 0
_OP_THREAD = threading.local()      # .depth: this thread's lease nesting (re-entrant)
_COMPACT_LOCK = threading.Lock()    # one compaction at a time
_COMPACT_BATCH = 100
_COMPACT_PROBE = "When did I tell you about the dentist?"   # the measured failing sentence
_COMPACT_BACKUPS_DIR = os.path.expanduser("~/.zoe/palace-backups")


def maintenance_state() -> dict[str, Any]:
    """The gate as seen by operators: ``maintenance_open`` (normal = True),
    ``maintenance_blocked`` + ``maintenance_reason`` (+ the backup paths) when fail-closed."""
    blocked = _MAINTENANCE_BLOCKED
    out: dict[str, Any] = {
        "maintenance_open": _MAINTENANCE_OPEN.is_set(),
        "maintenance_blocked": blocked is not None,
        "maintenance_reason": (blocked or {}).get("reason"),
    }
    if blocked:
        out.update({k: blocked.get(k) for k in ("backup_tar", "export", "since")})
    return out


def _block_maintenance(reason: str, report: dict[str, Any]) -> None:
    """Fail closed: record why the gate must stay shut. The gate is NOT reopened."""
    global _MAINTENANCE_BLOCKED
    _MAINTENANCE_BLOCKED = {
        "reason": reason, "backup_tar": report.get("backup_tar"), "export": report.get("export"),
        "since": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _MAINTENANCE_OPEN.clear()
    logger.critical(
        "MEMORY_INDEX_COMPACT GATE CLOSED — drawers collection is absent or partial and the restore "
        "could not be verified; memory reads/writes fail fast until an operator restores the backup "
        "(runbook §22) and restarts zoe-data. reason=%s backup_tar=%s export=%s",
        reason, report.get("backup_tar"), report.get("export"))


def clear_maintenance_block() -> None:
    """Operator/test escape hatch after a verified manual restore (a restart does the same)."""
    global _MAINTENANCE_BLOCKED
    _MAINTENANCE_BLOCKED = None
    _MAINTENANCE_OPEN.set()


def _gate_error(wait: float) -> MemoryServiceError:
    blocked = _MAINTENANCE_BLOCKED
    if blocked is not None:
        return MemoryServiceError(
            "memory index maintenance FAILED CLOSED: the drawers collection is unavailable until an "
            f"operator restores the backup and restarts zoe-data — {blocked.get('reason')}"
            f" (backup_tar={blocked.get('backup_tar')})")
    return MemoryServiceError(
        f"memory index maintenance in progress: the drawers collection did not reopen within {wait:g}s")


def _wait_for_maintenance_gate(timeout: float | None = None) -> None:
    """Block (bounded) while the gate is cleared; fail FAST, without waiting, once the gate is
    blocked — a waiter that entered before the block sees it within ``_MAINTENANCE_POLL_S``."""
    wait = _MAINTENANCE_WAIT_S if timeout is None else timeout
    if _MAINTENANCE_OPEN.is_set():
        return
    deadline = time.monotonic() + wait
    while _MAINTENANCE_BLOCKED is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if _MAINTENANCE_OPEN.wait(min(remaining, _MAINTENANCE_POLL_S)):
            return
    raise _gate_error(wait)


#: Has the one-time owner backfill (``zoe_agent.backfill_owner_user_id``) finished on this store? False until THIS process saw its
#: done-marker (the start-up check, off the loop) or finished it: unknown is False, the safe direction (provenance then uses the
#: WIDE owner listing, which reaches wing-only rows). A turn reads this bool and never touches the disk.
_OWNER_BACKFILL_DONE = False


def own_row_where(user_id: str) -> dict:
    """The owner-scoped single-row read's filter (``get_own_row_strict``): the row is the asker's by its exact ``user_id``, OR it
    has a BLANK owner (``user_id`` exactly ``""``) and the asker's exact ``wing`` - the row ``_owns`` already gives the asker (a
    blank ``user_id`` falls back to ``wing``). Both arms are exact equality (Chroma's ``$or`` / ``$and`` of ``$eq``: a key must be
    present and equal), so another member's row - always its own non-empty ``user_id`` - never matches, and the shared ``"zoe"``
    wing matches only an asker whose id is ``"zoe"``, exactly as ``_owns`` would. It keeps a blank-owner row reachable even if a
    stale full-metadata write puts ``""`` back after the owner backfill stamped it."""
    return {"$or": [{"user_id": user_id}, {"$and": [{"wing": user_id}, {"user_id": ""}]}]}


def owner_backfill_done() -> bool:
    return _OWNER_BACKFILL_DONE


def mark_owner_backfill_done(done: bool = True) -> None:
    global _OWNER_BACKFILL_DONE
    _OWNER_BACKFILL_DONE = bool(done)


#: the single-flight owner-backfill chain (``main._owner_backfill_chain``: v1's gate, then a v2 pass), registered at start-up
_OWNER_BACKFILL_RUNNER: Optional[Callable[[], Awaitable[bool]]] = None
_OWNER_BACKFILL_TASK: Optional["asyncio.Task"] = None
_OWNER_BACKFILL_FAILED_AT: Optional[float] = None
#: after a failed chain, lookups get the store-down reply for this long before one of them may start a retry (no scan per request)
OWNER_BACKFILL_RETRY_S = 30.0


def set_owner_backfill_runner(runner: Optional[Callable[[], Awaitable[bool]]]) -> None:
    global _OWNER_BACKFILL_RUNNER, _OWNER_BACKFILL_TASK, _OWNER_BACKFILL_FAILED_AT
    _OWNER_BACKFILL_RUNNER, _OWNER_BACKFILL_TASK, _OWNER_BACKFILL_FAILED_AT = runner, None, None


def start_owner_backfill() -> Optional["asyncio.Task"]:
    """The ONE in-flight chain task (started here if none is running and no back-off applies), or None: already done, no runner
    registered (not the service process), or inside the back-off after a failure. Must be called on the event loop."""
    global _OWNER_BACKFILL_TASK, _OWNER_BACKFILL_FAILED_AT
    if _OWNER_BACKFILL_DONE or _OWNER_BACKFILL_RUNNER is None:
        return None
    task = _OWNER_BACKFILL_TASK
    if task is not None and not task.done():
        return task
    if _OWNER_BACKFILL_FAILED_AT is not None and time.monotonic() - _OWNER_BACKFILL_FAILED_AT < OWNER_BACKFILL_RETRY_S:
        return None
    runner = _OWNER_BACKFILL_RUNNER

    async def run() -> bool:
        global _OWNER_BACKFILL_FAILED_AT
        try:
            ok = bool(await runner())
        except Exception as exc:  # noqa: BLE001 - a failed chain is "not done", never an error into a turn
            logger.warning("owner backfill chain failed (%s); lookups answer store-down until it succeeds", type(exc).__name__)
            ok = False
        if ok:
            mark_owner_backfill_done()
            _OWNER_BACKFILL_FAILED_AT = None
        else:
            mark_owner_backfill_done(False)
            _OWNER_BACKFILL_FAILED_AT = time.monotonic()
        return ok
    _OWNER_BACKFILL_TASK = asyncio.ensure_future(run())
    return _OWNER_BACKFILL_TASK


async def await_owner_backfill() -> bool:
    """True once the owner backfill is done (a turn then pays one bool read). Otherwise waits on the SHARED chain task (shielded:
    a caller's timeout never cancels it); False when it failed, is backing off, or no chain is registered."""
    if _OWNER_BACKFILL_DONE:
        return True
    task = start_owner_backfill()
    if task is None:
        return _OWNER_BACKFILL_DONE
    return bool(await asyncio.shield(task))


@contextlib.contextmanager
def collection_op(timeout: float | None = None):
    """Admit ONE collection operation under the maintenance gate and hold its lease until
    the block ends (also on exceptions). Re-entrant per thread, so nested helpers that call
    ``get_drawers_collection`` inside a leased op skip the gate. Admission is re-checked
    under ``_OPS_COND`` so no op can slip in after the compaction closes the gate."""
    global _ACTIVE_OPS
    depth = getattr(_OP_THREAD, "depth", 0)
    if depth:
        _OP_THREAD.depth = depth + 1
        try:
            yield
        finally:
            _OP_THREAD.depth -= 1
        return
    wait = _MAINTENANCE_WAIT_S if timeout is None else timeout
    deadline = time.monotonic() + wait
    while True:
        _wait_for_maintenance_gate(max(deadline - time.monotonic(), 0.0))   # raises: timeout / blocked
        with _OPS_COND:
            if _MAINTENANCE_OPEN.is_set():
                _ACTIVE_OPS += 1
                break
    _OP_THREAD.depth = 1
    try:
        yield
    finally:
        _OP_THREAD.depth -= 1
        with _OPS_COND:
            _ACTIVE_OPS -= 1
            _OPS_COND.notify_all()


# ── ZOE_MEMORY_TICK_DEFER_S (default 0 = unchanged; 1.0 the candidate): see MemoryService._schedule_tick ─────────────────
_TICK_DEFER_MAX_S = 10.0
_TICK_READ_WAIT_MAX_S = 2.0
_TICK_READ_POLL_S = 0.05
_PROMPT_READS = [0]   # prompt reads in flight in this process (load_for_prompt / search); counted only while deferring


def _tick_defer_s() -> float:
    try:
        from typed_env import flag

        v = float(flag("ZOE_MEMORY_TICK_DEFER_S"))
    except Exception:  # noqa: BLE001
        return 0.0
    return v if 0.0 < v <= _TICK_DEFER_MAX_S else 0.0


def _tick_query_hash(query: str) -> str:
    """The distinct-query key ``tick_access`` stores (first 16 hex of sha1 of the lower-cased, stripped query)."""
    return hashlib.sha1(query.lower().strip().encode()).hexdigest()[:16]


class _PromptRead:
    """``with _PromptRead():`` around a prompt read; counted only while ticks are deferred (0 = no bookkeeping)."""

    __slots__ = ("on",)

    def __enter__(self):
        self.on = _tick_defer_s() > 0.0
        if self.on:
            _PROMPT_READS[0] += 1
        return self

    def __exit__(self, *exc):
        if self.on:
            _PROMPT_READS[0] = max(0, _PROMPT_READS[0] - 1)
        return False


def _leased_call(fn, *args):
    with collection_op():
        return fn(*args)


class _LeasedDrawers:
    """The drawers collection for code that is NOT inside ``_run_sync``: every method call
    takes the lease, opens a FRESH handle and releases the lease when the call returns.

    Needed by the async digest passes, which run their chroma calls on the event-loop thread
    and ``await`` between them: a handle cached in a local across an ``await`` is exactly
    the op the compaction's drain cannot see (``_ACTIVE_OPS`` stays 0, the delete races
    the read or upsert). Per-call leasing means a compaction may land BETWEEN two calls —
    which is fine: the next call opens the rebuilt collection (same ids, same rows), and a
    write before the drain is in the export, one after the reopen lands on the new index.
    Never hold a lease across an ``await``."""

    __slots__ = ("_svc",)

    def __init__(self, svc: Any):
        self._svc = svc

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            with collection_op():
                return getattr(self._svc._collection(), name)(*args, **kwargs)

        call.__name__ = name
        return call


def leased_drawers(svc: Any) -> _LeasedDrawers:
    """``col = leased_drawers(svc)`` then ``col.get(...)`` / ``col.upsert(...)`` as before —
    the leased accessor for any direct collection user outside ``_run_sync``."""
    return _LeasedDrawers(svc)


def _drain_collection_ops(timeout: float) -> bool:
    """With the gate CLOSED: wait until no leased op is in flight. False on timeout."""
    deadline = time.monotonic() + timeout
    with _OPS_COND:
        while _ACTIVE_OPS > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _OPS_COND.wait(remaining)
    return True


def _as_list(value: Any) -> list:
    """A list from chroma's result columns WITHOUT truth-testing: on 1.5.x
    ``get(include=["embeddings"])`` returns a NumPy ndarray, and ``x or []`` raises
    "truth value of an array is ambiguous"."""
    return [] if value is None else list(value)


def index_compaction_enabled() -> bool:
    """Dark flag ``ZOE_MEMORY_INDEX_COMPACT`` (default OFF; per-call read)."""
    return os.environ.get("ZOE_MEMORY_INDEX_COMPACT", "").strip().lower() in ("1", "true", "yes", "on")


def _collection_space(col: Any) -> str:
    """The collection's ``hnsw:space`` (1.x configuration JSON first, then the legacy
    metadata key). The live palace is ``l2``, chroma's own default — so ``l2`` when unset."""
    try:
        cfg = col.configuration_json
        cfg = json.loads(cfg) if isinstance(cfg, str) else dict(cfg or {})
        space = (cfg.get("hnsw") or {}).get("space")
        if space:
            return str(space)
    except Exception:  # noqa: BLE001 — fall through to the metadata key
        pass
    return str((getattr(col, "metadata", None) or {}).get("hnsw:space") or "l2")


def _restore_drawers(client: Any, ef: Any, space: str, rows: dict[str, list], report: dict[str, Any]) -> bool:
    """After anything in the destructive region raised: put the exported rows back.

    The collection may be ABSENT (delete completed, rebuild failed), PARTIAL (chroma's
    SegmentAPI removes the segments before the sysdb row, so a delete that raised mid-way can
    leave the name listed over no data) or a BROKEN rebuild — all three are handled the same
    way: delete-if-listed, then create + re-add from the export. ``True`` only when the
    restored count equals the exported count; the caller keeps the gate CLOSED otherwise."""
    n = len(rows["ids"])
    report["restored"] = False
    try:
        names = {getattr(c, "name", c) for c in client.list_collections()}
        if _DRAWERS_COLLECTION in names:
            client.delete_collection(_DRAWERS_COLLECTION)
        restored = _rebuild_drawers(client, ef, space, rows)
        count = int(restored.count())
        report["restored_count"] = count
        report["restored"] = count == n
        if not report["restored"]:
            report["restore_error"] = f"restored count {count} != exported {n}"
    except Exception as rexc:  # noqa: BLE001 — the report carries it; the gate stays shut
        report["restore_error"] = f"{type(rexc).__name__}: {rexc}"
    if not report["restored"]:
        logger.error("MEMORY_INDEX_COMPACT restore FAILED — restore the tar backup %s: %s",
                     report.get("backup_tar"), report.get("restore_error"))
    return bool(report["restored"])


def _rebuild_drawers(client: Any, ef: Any, space: str, rows: dict[str, list]) -> Any:
    """create the collection in ``space`` and re-add ``rows`` in batches (used by both the
    rebuild and the restore-after-delete path — one implementation, no drift)."""
    new = client.create_collection(
        _DRAWERS_COLLECTION, metadata={"hnsw:space": space}, embedding_function=ef
    )
    ids, embs, docs, metas = rows["ids"], rows["embeddings"], rows["documents"], rows["metadatas"]
    for i in range(0, len(ids), _COMPACT_BATCH):
        new.add(ids=ids[i:i + _COMPACT_BATCH], embeddings=embs[i:i + _COMPACT_BATCH],
                documents=docs[i:i + _COMPACT_BATCH], metadatas=metas[i:i + _COMPACT_BATCH])
    return new


def _verify_rebuilt_drawers(new: Any, rows: dict[str, list], probe: str) -> dict[str, Any]:
    """count equal; unfiltered reach for the probe == count; an owner-filtered query returns
    rows (when a non-demo owner exists); one metadata update round-trips."""
    ids, metas = rows["ids"], rows["metadatas"]
    n = len(ids)
    count = int(new.count())
    reach = len(new.query(query_texts=[probe], n_results=n, include=[])["ids"][0])
    owner = next((m.get("user_id") for m in metas
                  if isinstance(m, dict) and m.get("user_id") and not str(m["user_id"]).startswith("demo_")), None)
    filtered = -1
    if owner:
        filtered = len(new.query(query_texts=[probe], n_results=min(6, n), where={"user_id": owner},
                                 include=[])["ids"][0])
    roundtrip = True   # vacuous when no row carries metadata (chroma rejects an empty dict)
    probe_ix = next((i for i, m in enumerate(metas) if isinstance(m, dict) and m), None)
    if probe_ix is not None:
        original = dict(metas[probe_ix])
        new.update(ids=[ids[probe_ix]], metadatas=[dict(original)])   # the historical crash path
        got = (new.get(ids=[ids[probe_ix]], include=["metadatas"]).get("metadatas") or [None])[0]
        roundtrip = dict(got or {}) == original
    ok = count == n and reach == n and filtered != 0 and roundtrip
    return {"ok": ok, "count": count, "expected": n, "unfiltered_reach": reach,
            "filtered_owner": filtered, "metadata_roundtrip": roundtrip}


def compact_drawers_index_sync(
    data_dir: str = _MEMPALACE_DATA,
    *,
    backups_dir: str | None = None,
    probe: str = _COMPACT_PROBE,
    client: Any | None = None,
    ef: Any | None = None,
    drain_s: float | None = None,
) -> dict[str, Any]:
    """Rebuild ``mempalace_drawers`` from its stored embeddings, in-process, no restart.

    Runs in ONE executor thread with the maintenance gate cleared. Order: export (count +
    dims verified) → JSON export + tar backup of the palace under ``backups_dir`` → delete →
    create in the SAME space → re-add in batches → verify → reopen the gate. Any failure
    BEFORE the delete aborts with no change; the delete itself is inside the guarded region
    (``changed`` is marked before it is attempted — chroma removes the segments before the
    sysdb row, so a delete that raises may already have destroyed data): any failure from
    there on restores from the export (delete-if-listed + create + re-add) and raises
    :class:`IndexCompactionError` whose ``report`` says ``restored``. The gate reopens ONLY
    after a verified restore (count == exported); otherwise it stays closed
    (``maintenance_state()``, ``status="blocked"``) for operator recovery. Every failure is
    structured: ``report["status"]`` is ``busy`` (lock / drain), ``aborted`` (no change),
    ``restored``, ``blocked`` or ``unverified`` (rebuilt, rows intact, but new writes would be
    dropped or that could not be checked). Nothing is re-embedded. Logs ``MEMORY_INDEX_COMPACT``.
    """
    import tarfile

    from memory_index_health import index_health

    if getattr(_OP_THREAD, "depth", 0):
        raise IndexCompactionError(
            "compaction must not run under a collection lease (it would wait for itself) — "
            "schedule it outside _run_sync", {"changed": False, "status": "aborted"})
    if _MAINTENANCE_BLOCKED is not None:
        raise IndexCompactionError(
            f"maintenance gate is closed after a failed restore — {_MAINTENANCE_BLOCKED.get('reason')}",
            {"changed": False, "status": "blocked", **maintenance_state()})
    if not _COMPACT_LOCK.acquire(blocking=False):
        raise IndexCompactionError("a compaction is already running", {"changed": False, "status": "busy"})
    t0 = time.monotonic()
    report: dict[str, Any] = {"changed": False, "restored": False, "space": None, "status": "aborted"}
    reopen = True
    try:
        try:
            before = index_health(data_dir)
            report["before"] = {k: before.get(k) for k in ("live_rows", "elements_added", "tombstone_ratio", "fresh")}
        except Exception as exc:  # noqa: BLE001 — health is informational here
            report["before"] = {"error": f"{type(exc).__name__}: {exc}"}
        client = client if client is not None else _palace_client(data_dir)
        ef = ef if ef is not None else _drawers_embedding_function()
        backups = Path(backups_dir or _COMPACT_BACKUPS_DIR)
        _MAINTENANCE_OPEN.clear()
        try:
            drain = _MAINTENANCE_DRAIN_S if drain_s is None else drain_s
            t_drain = time.monotonic()
            if not _drain_collection_ops(drain):
                report["status"] = "busy"
                raise IndexCompactionError(
                    f"could not drain {_ACTIVE_OPS} in-flight collection operation(s) within {drain:g}s"
                    " — aborted before any change", report)
            report["drain_seconds"] = round(time.monotonic() - t_drain, 3)
            col = client.get_collection(_DRAWERS_COLLECTION, embedding_function=ef)
            space = _collection_space(col)
            report["space"] = space
            rows = col.get(include=["embeddings", "documents", "metadatas"])
            ids = _as_list(rows.get("ids"))
            # chroma 1.5.x returns the embeddings as a NumPy ndarray: iterate, never truth-test.
            embs = [[] if e is None else [float(x) for x in e] for e in _as_list(rows.get("embeddings"))]
            rows = {"ids": ids, "embeddings": embs,
                    "documents": _as_list(rows.get("documents")), "metadatas": _as_list(rows.get("metadatas"))}
            n, count = len(ids), int(col.count())
            dim_set = {len(e) for e in embs}
            dim = next(iter(dim_set)) if len(dim_set) == 1 else None
            report.update(rows=n, count=count, dims=(dim if dim is not None else sorted(dim_set)))
            if n == 0 or n != count or len(embs) != n or not dim:
                raise IndexCompactionError(
                    f"export incomplete (rows={n} count={count} dims={report['dims']}) — aborted before any change",
                    report)
            backups.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            export = backups / f"mempalace-drawers-export-{ts}.json"
            with open(export, "w", encoding="utf-8") as fh:
                json.dump({"space": space, **rows}, fh)
            tar_path = backups / f"mempalace-pre-compact-{ts}.tar"
            palace_dir = os.path.expanduser(data_dir)
            with tarfile.open(tar_path, "w") as tf:
                tf.add(palace_dir, arcname=os.path.basename(os.path.normpath(palace_dir)))
            report.update(export=str(export), backup_tar=str(tar_path))

            # ── destructive region: from here on the store may have changed ──────────────
            report["changed"] = True   # BEFORE the delete: it can raise with the segments already gone
            try:
                client.delete_collection(_DRAWERS_COLLECTION)
                new = _rebuild_drawers(client, ef, space, rows)
                verify = _verify_rebuilt_drawers(new, rows, probe)
                report["verify"] = verify
                if not verify["ok"]:
                    raise MemoryServiceError(f"verification failed: {verify}")
            except Exception as exc:  # noqa: BLE001 — delete/rebuild/verify: put the rows back
                if _restore_drawers(client, ef, space, rows, report):
                    report["status"] = "restored"
                else:
                    report["status"] = "blocked"
                    reopen = False
                    _block_maintenance(
                        f"{type(exc).__name__}: {exc}; restore failed: {report.get('restore_error')}", report)
                report.update(maintenance_state())
                raise IndexCompactionError(
                    f"{type(exc).__name__}: {exc} (after delete; restored={report['restored']})", report
                ) from exc
            # Verified rebuild: the old collection's pages are on the SQLite freelist (every drawer's text, readable)
            # and its HNSW directory is still on disk (chroma never removes it). Erase both while the gate is shut.
            report["residue"] = _scrub_residue_in_window(data_dir)
            # The rows are verified, but the scrub came after: prove Chroma will still ACCEPT a write (2026-12-27: it dropped them all).
            import memory_residue
            report["status"] = "unverified"
            report["sequence_behind"] = memory_residue.sequence_behind(data_dir)
            if report["sequence_behind"]:
                raise IndexCompactionError(
                    f"rows are intact, but new writes will be DROPPED: the write queue is {report['sequence_behind']} behind what is "
                    "applied - POST /api/memories/maintenance/scrub-residue repairs it", report)
        except IndexCompactionError:
            raise
        except Exception as exc:  # noqa: BLE001 — outside the destructive region: structured
            tail = "unexpected error after the delete" if report["changed"] else "aborted before any change"
            raise IndexCompactionError(f"{type(exc).__name__}: {exc} — {tail}", report) from exc
        finally:
            if reopen:
                _MAINTENANCE_OPEN.set()
        report.update(ok=True, status="ok", elements_added=n, seconds=round(time.monotonic() - t0, 2))
        logger.warning(
            "MEMORY_INDEX_COMPACT before=%s after=%s elements_added=%s seconds=%s space=%s backup=%s",
            (report.get("before") or {}).get("elements_added"), n, n, report["seconds"], space, tar_path,
        )
        return report
    except IndexCompactionError as exc:
        exc.report["seconds"] = round(time.monotonic() - t0, 2)
        logger.error("MEMORY_INDEX_COMPACT ok=false failed status=%s changed=%s restored=%s error=%s",
                     exc.report.get("status"), exc.report.get("changed"), exc.report.get("restored"), exc)
        raise
    finally:
        _COMPACT_LOCK.release()

# ── Physical erasure: forgotten text must not survive on disk (ZOE_MEMORY_PHYSICAL_ERASE) ──────────
# A chroma ``delete`` removes the row and nothing else: the text stays in SQLite free pages and in-page
# slack, in the FTS5 trigram index, in the ``embeddings_queue`` write-ahead log and (heap residue) in HNSW
# files (see ``memory_residue``). The erase below is the part Chroma does not do. It runs INSIDE the
# maintenance gate (collection ops drained, new openers blocked) because ``VACUUM`` needs the file to itself.
_ERASE_MAX_NEEDLES = 24          # verification scans every file once per needle: bound the cost
_ERASE_NEEDLE_BYTES = 40         # a head window of each forgotten text; >= 12 bytes or it is noise


def _log_erase_drop(lane: str) -> None:
    """The ONE line a write dropped by the erase gate leaves: the writer's lane and a fixed code - never the member, the text or an id."""
    logger.info("ERASE_GATE_DROP lane=%s code=erased_since_scheduled", lane or "-")


def physical_erase_enabled() -> bool:
    """Flag ``ZOE_MEMORY_PHYSICAL_ERASE`` (default ON; per-call read). OFF restores the old behaviour:
    the API delete only, text left on disk."""
    return os.environ.get("ZOE_MEMORY_PHYSICAL_ERASE", "1").strip().lower() not in ("0", "false", "no", "off")


def heap_scrub_active() -> bool:
    """True when THIS process scrubs its heap (``ZOE_MEMORY_HEAP_SCRUB=1`` ran ``mallopt(M_PERTURB)`` when the
    palace opened, or ``MALLOC_PERTURB_`` is set): what keeps the host's own HNSW writes free of the remains of
    freed text (see ``memory_residue``)."""
    import memory_residue
    return memory_residue.heap_scrub_on()


@contextlib.contextmanager
def _maintenance_window(drain_s: float | None = None, lock_wait_s: float = 60.0):
    """Exclusive access to the palace for a file-level operation: wait for any running compaction, close the
    gate, drain in-flight collection ops, yield, reopen. Raises :class:`MemoryServiceError` (nothing changed)
    when the gate is blocked, a compaction does not finish, or the ops do not drain."""
    if getattr(_OP_THREAD, "depth", 0):
        raise MemoryServiceError("a maintenance window must not be opened under a collection lease")
    if _MAINTENANCE_BLOCKED is not None:
        raise MemoryServiceError(f"maintenance gate is closed — {_MAINTENANCE_BLOCKED.get('reason')}")
    if not _COMPACT_LOCK.acquire(timeout=lock_wait_s):
        raise MemoryServiceError("a compaction is already running")
    try:
        _MAINTENANCE_OPEN.clear()
        try:
            drain = _MAINTENANCE_DRAIN_S if drain_s is None else drain_s
            if not _drain_collection_ops(drain):
                raise MemoryServiceError(
                    f"could not drain {_ACTIVE_OPS} in-flight collection operation(s) within {drain:g}s")
            yield
        finally:
            if _MAINTENANCE_BLOCKED is None:
                _MAINTENANCE_OPEN.set()
    finally:
        _COMPACT_LOCK.release()


def _scrub_residue_in_window(data_dir: str, *, vacuum: bool = True) -> dict[str, Any]:
    """The file-level erase, for a caller that ALREADY holds the gate: SQLite scrub (queue blank + purge, FTS5
    rebuild, VACUUM) + orphan HNSW segment directories. Never raises: the report carries ``error``."""
    import memory_residue

    out: dict[str, Any] = {"enabled": physical_erase_enabled()}
    if not out["enabled"]:
        return out
    palace = os.path.expanduser(data_dir)
    try:
        out["sqlite"] = memory_residue.scrub_sqlite(palace, vacuum=vacuum)
        out["orphans_removed"] = len(memory_residue.remove_orphan_segments(palace))
    except Exception as exc:  # noqa: BLE001 - a scrub failure must never fail the delete / compaction
        out["error"] = f"{type(exc).__name__}: {exc}"
        logger.warning("MEMORY_PHYSICAL_ERASE scrub failed (%s) — forgotten text may remain on disk",
                       type(exc).__name__)
    return out


def _needles_for_texts(texts: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for t in texts:
        head = (t or "").strip()[:_ERASE_NEEDLE_BYTES]
        if len(head.encode("utf-8")) >= 12:
            seen.setdefault(head, None)
    return list(seen)[:_ERASE_MAX_NEEDLES]


def _verify_residue(data_dir: str, needles: list[str]) -> dict[str, Any]:
    """Count (never print) how many of the forgotten text heads are still in the palace's files, in place."""
    import memory_residue

    if not needles:
        return {"checked": False, "reason": "no needles"}
    rep = memory_residue.scan_palace(os.path.expanduser(data_dir), needles, copy=False)
    sqlite_hits = index_hits = 0
    for r in rep["tokens"].values():
        for f, n in r["files"].items():
            if f.startswith("chroma.sqlite3"):
                sqlite_hits += n
            else:
                index_hits += n
    return {"checked": True, "needles": len(needles), "sqlite_hits": sqlite_hits, "index_hits": index_hits,
            "clean": sqlite_hits == 0 and index_hits == 0, "seconds": rep["seconds"]}


def erase_residue_sync(data_dir: str = _MEMPALACE_DATA, *, needles: Iterable[str] = (), rebuild: bool = True,
                       drain_s: float | None = None) -> dict[str, Any]:
    """Physically erase forgotten text, then PROVE it. One call for every hard-delete / forget path.

    1. gate shut -> :func:`_scrub_residue_in_window` (queue blank + purge, FTS5 rebuild, ``VACUUM``, orphan
       HNSW dirs) -> verify the live files for ``needles`` (head windows of the forgotten texts, in memory only);
    2. text still found in an HNSW file and ``rebuild`` and ``ZOE_MEMORY_INDEX_COMPACT`` is on: rebuild the
       drawers index (``compact_drawers_index_sync``, which scrubs again) and verify once more.

    Never raises; ``report["ok"]`` is False (and a WARNING is logged, counts only) when text is still found.
    ``heap_scrub_active`` says whether the host's allocator keeps its own future index writes clean."""
    t0 = time.monotonic()
    nd = list(needles)
    report: dict[str, Any] = {"enabled": physical_erase_enabled(), "heap_scrub_active": heap_scrub_active()}
    if not report["enabled"]:
        report["ok"] = None
        return report
    try:
        with _maintenance_window(drain_s):
            report["scrub"] = _scrub_residue_in_window(data_dir)
            report["verify"] = _verify_residue(data_dir, nd)
        verify = report["verify"]
        if verify.get("checked") and verify.get("index_hits") and rebuild and index_compaction_enabled():
            try:
                comp = compact_drawers_index_sync(data_dir, drain_s=drain_s)
                report["rebuild"] = {k: v for k, v in comp.items() if k in ("status", "rows", "seconds")}
            except IndexCompactionError as exc:
                report["rebuild"] = {"status": exc.report.get("status"), "error": str(exc)[:200]}
            report["verify_after_rebuild"] = _verify_residue(data_dir, nd)
            verify = report["verify_after_rebuild"]
        if "error" in report["scrub"]:
            report["ok"] = False
        else:
            report["ok"] = bool(verify["clean"]) if verify.get("checked") else None
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["ok"] = False
    report["seconds"] = round(time.monotonic() - t0, 3)
    if report.get("ok") is False:
        logger.warning("MEMORY_PHYSICAL_ERASE incomplete: %s (counts only; text may remain on disk)",
                       {k: report.get(k) for k in ("error", "verify", "verify_after_rebuild")})
    else:
        logger.info("MEMORY_PHYSICAL_ERASE ok=%s seconds=%s heap_scrub_active=%s", report.get("ok"),
                    report["seconds"], report["heap_scrub_active"])
    return report


_MEMORY_SCOPE_TO_VISIBILITY = {
    "personal": "personal",
    "shared": "family",
    "ambient": "personal",
    "system": "personal",
    "project": "personal",
}


def _metadata_value(value: Any) -> str | int | float | bool:
    if isinstance(value, (str, int, float, bool)):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


# --- Increment 2a: hybrid retrieval (flag-gated, default OFF) --------------
#
# When ``ZOE_HYBRID_RETRIEVAL_ENABLED`` is truthy, ``_semantic_search`` blends
# three cheap, O(candidates) boosts on top of the existing semantic+hotness
# score before the final sort. All boosts are additive, small, and bounded so
# semantic relevance keeps dominating. OFF is a true no-op: the boost term is
# not computed and the ordering is byte-for-byte the pre-2a behaviour.
#
# Weights are named constants so they are easy to tune later. No LLM, no
# embedder reload, no extra network, no new deps.
_HYBRID_KEYWORD_WEIGHT = 0.50      # bounded lexical/keyword-overlap boost (primary miss-fix)
_HYBRID_RECENCY_WEIGHT = 0.05      # mild recency nudge; must never dominate relevance
_HYBRID_RECENCY_HALFLIFE_DAYS = 30.0  # recency boost half-life
_HYBRID_PREFERENCE_WEIGHT = 0.05   # preference/importance nudge

# memory_type values treated as preference/important for the preference boost.
_HYBRID_PREFERENCE_TYPES = frozenset(
    {"preference", "approval", "emotional_moment", "person", "recurring_task"}
)

# Tokens ignored for keyword overlap: interrogatives / filler that carry no
# lexical signal about the target fact (e.g. "what is my dad name").
_HYBRID_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "be", "am", "do", "does",
        "did", "what", "whats", "who", "whos", "whom", "whose", "which", "when",
        "where", "why", "how", "my", "me", "i", "you", "your", "of", "to", "in",
        "on", "at", "for", "and", "or", "it", "its", "that", "this", "tell",
        "about", "name", "names",
    }
)

_HYBRID_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HYBRID_RECENCY_LAMBDA = math.log(2) / _HYBRID_RECENCY_HALFLIFE_DAYS


def _hybrid_retrieval_enabled() -> bool:
    """Cheap per-call read of the hybrid-retrieval flag (default OFF).

    Read from the environment each call (same idiom as the other
    ``os.environ.get`` flags in this module). OFF must be a true no-op, so this
    stays a plain, cheap truthiness check with no side effects.
    """
    return os.environ.get("ZOE_HYBRID_RETRIEVAL_ENABLED", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# --- Increment 2b: graph-adjacency recall boost (flag-gated, default OFF) ----
#
# A 7th additive blend signal that lifts facts stored under people who are
# *graph-adjacent* — in the relationship graph — to the person a recall query is
# about (e.g. surfacing "my sister's husband's job" when the fact lives on the
# husband node, two hops out, and vector search alone misses it). Gated behind
# BOTH ``ZOE_RELATIONSHIP_GRAPH_ENABLED`` (the graph feature flag) AND this
# ``ZOE_GRAPH_RECALL_BOOST`` sub-flag (default OFF) so the graph endpoint and the
# recall boost flip independently. OFF is a true no-op: the neighbourhood is
# never fetched (``depth_by_pid`` stays empty) and the term is neither computed
# nor added, so ordering is byte-for-byte the pre-2b behaviour. No new model,
# embedder, or network — one bounded BFS SQL query on person turns, resolved off
# the hot path in the async ``search`` before ``_run_sync``.
_GRAPH_RECALL_WEIGHT_DEFAULT = 0.30  # bounded adjacency boost; strong secondary to keyword

# Name candidates pulled from a recall query to seed the graph boost. This is a
# cheap regex, NOT a new NLU model: it only feeds the *existing*
# ``person_extractor._resolve_person_uuid`` name→people.id resolver. A trailing
# possessive ("Alice's" / "Alice’s") is stripped so "what does Alice's husband
# do" yields ["Alice"]. Two tiers: a precise capitalized pass first (proper-noun
# chat/typed queries), then a case-insensitive fallback so lowercase voice/STT
# transcripts ("what is alice's husband's job") still surface a candidate — the
# resolver returns None for any non-name token, so the extra tokens are harmless.
_QUERY_NAME_RE = re.compile(r"\b([A-Z][a-zA-Z'’-]+)\b")
_QUERY_NAME_RE_CI = re.compile(r"\b([a-zA-Z][a-zA-Z'’-]+)\b")
_MAX_NAME_CANDIDATES = 8  # bound the resolver round-trips on a person turn

# Capitalized sentence-openers / interrogatives the name regex over-captures but
# which are never a person's name. Lower-cased membership test (cf.
# person_extractor._NON_NAME_TOKENS); deliberately conservative so real given
# names are never dropped.
_QUERY_NAME_STOPWORDS = frozenset({
    "what", "whats", "who", "whos", "whose", "which", "when", "where", "why",
    "how", "tell", "does", "did", "do", "is", "are", "was", "were", "the", "a",
    "an", "my", "me", "i", "you", "your", "he", "she", "they", "we", "it",
    "him", "her", "them", "us", "this", "that", "these", "those", "and", "or",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
})


def _graph_recall_boost_enabled() -> bool:
    """Cheap per-call read of the graph-recall sub-flag (default OFF).

    Mirrors the ``_hybrid_retrieval_enabled`` idiom. This is only half the gate;
    the caller also requires ``relationship_graph.relationship_graph_enabled()``.
    """
    return os.environ.get("ZOE_GRAPH_RECALL_BOOST", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _candidate_person_names(query: str) -> list[str]:
    """Ordered, de-duped capitalized name candidates from a recall query.

    Not NLU — a regex over capitalized tokens minus a conservative stop-set,
    used only to feed the existing ``_resolve_person_uuid`` resolver. Returns
    ``[]`` when nothing plausible is present (⇒ no graph boost, a no-op).
    """
    if not query:
        return []

    def _collect(pattern: re.Pattern[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for tok in pattern.findall(query):
            # Drop a trailing possessive ("Alice's"→"Alice", "Chris'"→"Chris")
            # while leaving internal apostrophes ("O'Brien") intact, then trim.
            name = re.sub(r"['’]s?$", "", tok).strip("'’-")
            if len(name) < 2 or name.lower() in _QUERY_NAME_STOPWORDS:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)
            if len(out) >= _MAX_NAME_CANDIDATES:
                break
        return out

    # Precise capitalized pass first; fall back to any-case only if it finds
    # nothing (a fully lowercase voice/STT transcript).
    names = _collect(_QUERY_NAME_RE)
    return names if names else _collect(_QUERY_NAME_RE_CI)


def _hybrid_tokens(text: str) -> set[str]:
    """Cheap normalized token set: lowercase alnum tokens minus stopwords."""
    if not text:
        return set()
    return {
        tok
        for tok in _HYBRID_TOKEN_RE.findall(text.lower())
        if tok not in _HYBRID_STOPWORDS and len(tok) > 1
    }


def _hybrid_keyword_overlap(query_tokens: set[str], doc: str) -> float:
    """Bounded [0,1] lexical overlap of query terms against the fact text.

    Fraction of (content) query tokens that appear in the fact text, matched
    either as a whole token or as a substring (so "dad" matches "dad's").
    Cheap: O(query_tokens) per candidate, no TF-IDF, no model loads.
    """
    if not query_tokens:
        return 0.0
    doc_lower = doc.lower()
    doc_tokens = _hybrid_tokens(doc)
    hits = 0
    for tok in query_tokens:
        if tok in doc_tokens or tok in doc_lower:
            hits += 1
    return hits / len(query_tokens)


def _parse_aware_datetime(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        dt = value
    elif isinstance(value, datetime.date):
        # Legacy date-only expiries mean "valid through this UTC day".
        dt = datetime.datetime.combine(value, datetime.time.max)
    elif isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                legacy_date = datetime.date.fromisoformat(raw)
            except ValueError:
                return None
            # Date-only legacy strings expire after the calendar day ends in UTC.
            dt = datetime.datetime.combine(legacy_date, datetime.time.max)
        else:
            try:
                dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _normalize_expires_at(expires_at: str) -> str:
    dt = _parse_aware_datetime(expires_at)
    if dt is None:
        raise MemoryServiceError("expires_at must be ISO-8601")
    return dt.isoformat().replace("+00:00", "Z")


def _memory_expired(expires_at: Any, now: datetime.datetime | None = None) -> bool:
    expires_dt = _parse_aware_datetime(expires_at)
    if expires_dt is None:
        logger.warning("memory_service: invalid expires_at metadata kept active: %r", expires_at)
        return False
    now_dt = now or datetime.datetime.now(datetime.timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=datetime.timezone.utc)
    return expires_dt <= now_dt.astimezone(datetime.timezone.utc)


_BLOCKED_READ_STATUSES = {"archived", "rejected", "superseded", "pending", "disputed"}

# Cap for the in-memory idempotency fast-path cache (_seen_keys). Durable dedup is
# guaranteed by the deterministic mem_id + upsert, so this cache only avoids redundant
# write attempts; evicting the oldest key at worst lets one duplicate reach the
# idempotent write path. Bounded to keep memory flat over the process lifetime.
_SEEN_KEYS_MAX = 50_000

# Cap for the per-row distinct-query hash blob (_query_hashes metadata). The blob is
# the dedup oracle and never evicts; once it is full both the blob and the derived
# unique_query_count freeze, so churned-out queries can't re-count and inflate the
# signal. unique_query_count is thus monotonic and == min(distinct queries, this cap).
_MAX_QUERY_HASHES = 256


class _BoundedKeySet:
    """Insertion-ordered set with a hard cap; oldest entries evict first (FIFO).

    Drop-in for the ``in`` / ``.add`` usage of a plain set, but bounded so it cannot
    grow without limit across the process lifetime. Each key may carry an opaque
    value (e.g. its owner); ``on_evict(key, value)`` fires for every evicted entry
    so side indexes can stay in sync.
    """

    def __init__(
        self,
        maxlen: int = _SEEN_KEYS_MAX,
        on_evict: Optional[Callable[[str, Any], None]] = None,
    ):
        self._maxlen = maxlen
        self._on_evict = on_evict
        self._items: "OrderedDict[str, Any]" = OrderedDict()

    def __contains__(self, key: object) -> bool:
        return key in self._items

    def add(self, key: str, value: Any = None) -> None:
        if key in self._items:
            return
        self._items[key] = value
        while len(self._items) > self._maxlen:
            evicted_key, evicted_value = self._items.popitem(last=False)
            if self._on_evict is not None:
                self._on_evict(evicted_key, evicted_value)

    def __len__(self) -> int:
        return len(self._items)

    def discard(self, key: str) -> None:
        self._items.pop(key, None)



#: ``ZOE_RECALL_DURABLE_NO_DECAY`` (default ON): a row the owner stated does not age out of search ranking
_NO_DECAY_ENV = "ZOE_RECALL_DURABLE_NO_DECAY"
#: types that are moments, not facts: they keep decaying whoever wrote them
_DECAYING_TYPES = frozenset({"emotional_moment", "state_change", "episode", "moment"})


def _durable_user_fact(metadata: Mapping[str, Any], text: str = "") -> bool:
    """Is this row a durable fact the OWNER stated (class ``user_stated`` or above, never an emotional moment), so
    its age must not lower its rank in a semantic search? Never raises: a row that cannot be classified decays as before."""
    if os.environ.get(_NO_DECAY_ENV, "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        if str(metadata.get("memory_type") or "").lower() in _DECAYING_TYPES:
            return False
        return _auth.row_rank(metadata, text) >= _auth.USER_RANK
    except Exception:  # noqa: BLE001
        return False


def _memory_visible_to_user(metadata: Mapping[str, Any], user_id: str) -> bool:
    """Return True only for the caller's personal rows or shared family rows."""

    caller = str(user_id or "").strip().lower()
    if is_guest_memory_user(caller):
        return False

    visibility = str(metadata.get("visibility") or "").strip().lower()
    if visibility == "family":
        return True
    uid = str(metadata.get("user_id") or "").strip().lower()
    wing = str(metadata.get("wing") or "").strip().lower()
    return bool(caller and ((uid and uid == caller) or (wing and wing == caller)))


def is_guest_memory_user(user_id: str | None) -> bool:
    """Return True for unauthenticated identities that must not receive prompt memory.

    ONE predicate (``user_filters.is_unidentified``): the sentinel set incl. ``voice-daemon`` and the per-session
    ``guest-<id>`` principal zoe-auth mints. This copy knew neither (2026-11-02), so a device-token turn and a LAN guest
    session were handed the household's prompt memory."""

    from user_filters import is_unidentified

    return is_unidentified(user_id)


def _memory_status_visible(metadata: Mapping[str, Any]) -> bool:
    status = str(metadata.get("status", "approved") or "approved").strip().lower()
    return status not in _BLOCKED_READ_STATUSES


def _event_scope(scope: Any | None, metadata: Optional[Mapping[str, Any]]) -> Any | None:
    """The scope a row is STORED with: the ``scope`` argument, or, when it is None, ``metadata["scope"]``. The ONE reading:
    the store's visibility and what the Zoe OS door tells the kernel (household / private) both come from here."""
    return scope if scope is not None else (metadata or {}).get("scope")


def _scope_visibility(scope: Any | None) -> str:
    if scope is None:
        return "personal"
    scope_value = str(scope)
    if not scope_value.strip():
        raise MemoryServiceError("memory scope cannot be blank")
    if scope_value not in _MEMORY_SCOPE_TO_VISIBILITY:
        raise MemoryServiceError(f"unsupported memory scope: {scope_value}")
    return _MEMORY_SCOPE_TO_VISIBILITY[scope_value]


_TOMBSTONE_MAX_HASHES = 200   # keeps the JSON inside the audit row's 4,000-char cap


def _delete_tombstone_id(user_id: str, ids: list[str]) -> str:
    """Stable, content-free id for a ``delete_user`` audit row."""
    basis = f"{user_id}|{len(ids)}|{time.time_ns()}".encode()
    return f"delete_user:{hashlib.sha256(basis).hexdigest()[:16]}"


def _delete_tombstone_body(ids: list[str]) -> dict[str, Any]:
    """What a hard delete records about the rows it targets: a count and short hashes of the
    row ids (themselves text-derived hashes). Never the text, never the metadata."""
    hashes = [hashlib.sha256(i.encode()).hexdigest()[:8] for i in ids[:_TOMBSTONE_MAX_HASHES]]
    return {"rows_targeted": len(ids), "id_hashes": hashes, "truncated": len(ids) > len(hashes)}


def _kind_flips(new_text: str, old_text: str) -> bool:
    """Does ``new_text`` give a subject of ``old_text`` a different KIND (``memory_quality.kind_flip``)? Never raises."""
    try:
        from memory_quality import kind_flip

        return bool(kind_flip(new_text or "", old_text or ""))
    except Exception:  # noqa: BLE001
        return False


def _memory_id(user_id: str, text: str, metadata: Mapping[str, Any]) -> str:
    """Stable row id; include durable identity so same text can exist in distinct lanes."""

    identity = {
        "user_id": user_id,
        "text": text,
        "source": metadata.get("source", ""),
        "scope": metadata.get("scope", ""),
        "visibility": metadata.get("visibility", ""),
        "memory_type": metadata.get("memory_type", ""),
        "entity_type": metadata.get("entity_type", ""),
        "entity_id": metadata.get("entity_id", ""),
    }
    basis = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return f"zoe_{user_id}_{hashlib.sha256(basis).hexdigest()[:24]}"


def _invalidate_agent_user_facts_cache(user_id: str) -> None:
    try:
        from zoe_agent import _invalidate_user_facts_cache  # type: ignore[import]

        _invalidate_user_facts_cache(user_id)
    except Exception as exc:
        logger.debug("memory_service: user facts cache invalidation skipped: %s", exc)


def _stamp_claim(md: dict[str, Any], claim: Any) -> None:
    """Store the extractor's claim row on the row being written (``metadata["claim"]``, JSON): polarity, modality and
    tense decided ONCE, with the owner's verbatim quote. Nothing when there is no valid claim or the flag is off."""
    if not claim:
        return
    try:
        import structural_claims as sc

        if not sc.active():
            return
        parsed = claim if isinstance(claim, sc.Claim) else sc.parse_claim(claim)[0]
        if parsed is None:
            return
        # the quote and the value are slices of the owner's turn: they pass the SAME PII scrub the evidence excerpt does, and a claim
        # that would carry anything the scrub touches is not stored at all (the fact beside it was scrubbed separately)
        for field_ in (parsed.quote, parsed.obj):
            if len(field_ or "") > SCRUB_INLINE_MAX:          # a claim field is a few words: longer is not stamped (fail closed)
                return
            scrubbed, reject = scrub_pii(bounded(field_, SCRUB_INLINE_MAX, 0))
            if reject or scrubbed != field_:
                return
        md["claim"] = parsed.to_json()
    except Exception:  # noqa: BLE001 - a stamp never costs a write
        pass


#: the provenance a CURATED row carries (``memory_curation``), first-class on rows written by the curator writer only
CURATED_KEYS = ("curated_by", "curated_by_name", "curated_at", "curated_via", "curated_category", "curated_sensitive")
#: of those, the WHO / WHEN / HOW stamps: they belong to the writer of a row, so an edit never inherits them. The category and its
#: sensitivity are the note's PRIVACY (``provenance_answers.sensitive_classes``), not its attribution: they ride an edit by anyone,
#: or a released medication note edited by its adult would become public text.
CURATED_ATTRIBUTION_KEYS = ("curated_by", "curated_by_name", "curated_at", "curated_via")


def _promote_event_metadata(md: dict[str, Any], extra: dict[str, Any]) -> None:
    for key in ("event_id", "evidence_refs", "relationships", "supersedes", "retention_policy"):
        value = extra.get(key)
        if value is not None:
            md[key] = _metadata_value(value)


@dataclass(frozen=True)
class MemoryRef:
    """Opaque reference returned by MemoryService."""
    id: str
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    score: float = 0.0


# Hard cap on the rows a time-bounded recency query may return (see
# MemoryService._recent_read). Well above any real user's 72 h capture volume.
_RECENT_SCAN_CAP = 300


def memory_affect(ref: MemoryRef) -> str:
    """The first-person feeling captured with this row (turn digest's
    ``affect`` metadata, stored as ``candidate_affect``), or "". Sanitised to a
    short lowercase word so it is safe to render inline."""
    raw = str((ref.metadata or {}).get("candidate_affect") or "").strip().lower()
    return raw if re.fullmatch(r"[a-z][a-z ]{0,23}", raw) else ""


def is_emotional_memory(ref: MemoryRef) -> bool:
    """An `emotional_moment` row, or a row whose text carries an emotional cue
    ("I'm pretty anxious about…") — the 4B extractor often stores a worry as a
    plain fact, so the type alone would miss it. Single definition, shared with
    the for-prompt composer."""
    meta = ref.metadata or {}
    if str(meta.get("memory_type")) == "emotional_moment" or memory_affect(ref):
        return True
    from memory_gate import message_needs_emotional_recall

    return message_needs_emotional_recall(ref.text or "")


# PII scrubber
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_TOTP_RE = re.compile(r"(?:\b|:\s*)(\d{6})\b")
_CC_RE = re.compile(r"\b(?:\d[\s-]*?){13,19}\b")   # a card takes ANY whitespace between groups, a line break included
_SECRET_LABEL_RE = re.compile(
    r"(?i)(?:^|\W)(password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token)\b",
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_PEM_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |)?PRIVATE KEY-----")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_BANKING_CONTEXT_RE = re.compile(r"(?i)\b(iban|bank|account|swift|bic|transfer)\b")
#: where another secret STARTS: a suffix (below) never takes a label word, nor a conjunction (and / but / or / plus - not "also" /
#: "then", which are value MODIFIERS: "is actually also <value>") followed within four tokens by a
#: label or a cue a later pattern needs (a code / key / number word, a contact cue, any digit): "... and secret is ...",
#: "... and the key safe code is ...", "... and call me on ...", so one match never swallows what a later secret needs
_LABEL_WORD = (r"(?:password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token|code|combination|combo|key"
               r"|number|no|phone|mobile|email|e-mail|address|call|ring|text|live|lives|at|on"
               # the first word of every labelled account / identity number (``_ACCOUNT_LABELS``)
               r"|account|acct|bank|bsb|sort|routing|member|membership|customer|client|policy|licence|license|passport|tax"
               r"|medicare|card|iban|abn|tfn|ssn|social|national|driver|drivers|driver's|vehicle|rego|registration|student|employee"
               r"|staff|patient|health|insurance|loyalty|frequent)\b")
_NEXT_LABEL = (r"(?!(?:and|but|or|plus)\s{1,8}(?:[^\s,;.!?]+\s{1,8}){0,3}(?:" + _LABEL_WORD + r"|[^\s,;.!?]*\d)"
               r"|(?:password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token|code|combination|combo)\b)")
#: the rest of the SENTENCE after the value's first word, in a bounded window (``_SLOT_CHARS``): ``_judge_match`` decides
#: where the value ends in it
_SUFFIX = r"([^.;!?\n]{0,400})"
#: the WORD connectors after a secret label: "is" / "was", and the other forms a value is said with ("will be", "should be",
#: "has been", "are", "isn't" ...). Each is one fixed phrase with bounded inner spaces (no adjacent unbounded whitespace runs)
_CONNECT_ALTS = (r"isn't|isn’t|wasn't|wasn’t|is|was|are|were|(?:will|would|should|must|can|could|may|might|shall)\s{1,8}be"
                 r"|(?:has|had|have)\s{1,8}been")
# not inside a longer word or a contraction; a quote straight after the connector with no space ("is'zebrafiddle'") is the
# value's OPENER, as main reads it (review, PR #2660)
_CONNECT_WORDS = (
    # the newer connectors end at a word boundary ("are" is not the start of "area"); "is" / "was" take whatever follows, glued
    # word characters included ("is4821", "iszebrafiddle"), exactly as main does. The ONE exclusion is a contraction: an
    # apostrophe + t / s / re / ve / d / ll with no closing quote straight after ("isn't", "the password's on the fridge")
    r"(?:(?:isn't|isn’t|wasn't|wasn’t|are|were|(?:will|would|should|must|can|could|may|might|shall)\s{1,8}be"
    r"|(?:has|had|have)\s{1,8}been)(?!\w)|is|was)(?!['’](?:t|s|re|ve|d|ll|nt)(?![\w'’]))")
_LABELLED_SECRET_RE = re.compile(
    r"(?i)\b(password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token)\b(\s*(?:(?:" + _CONNECT_WORDS
    + r")(?:\s*[:=])?|[:=])\s*)"
    # the value stops before trailing punctuation (the clause stays readable). The connector is UNAMBIGUOUS: "is" / "was" takes an
    # optional ":" / "=" only together with the spaces in front of it (``(?:\s*[:=])?``), so no two whitespace runs can split the
    # same spaces - two adjacent runs around an optional ":" were quadratic on a long run of trailing whitespace (bot review)
    r"(\S+?)(?=[.,;!?]{0,8}(?:\s|$))" + _SUFFIX,
)
#: FAIL CLOSED: right after a secret label + is / was / : / = the next value word is ALWAYS redacted - a password can be any word,
#: "wrong" or "on" included, and over-redacting "my password is wrong" costs nothing. MODIFIERS say nothing about what follows:
#: they are SKIPPED (at most ``_MAX_MODIFIERS``), so the word after them is the one redacted ("is still <value>", "is not <value>
#: any more"); a label followed by modifiers only ("my password is still") said no value and is kept.
_VALUE_MODIFIERS = frozenset({
    "still", "now", "also", "too", "actually", "really", "just", "currently", "definitely", "probably", "always", "usually",
    "simply", "basically", "literally", "only", "again", "already", "not", "never", "no", "longer", "changed", "reset", "set",
    "updated", "to",
})
_MAX_MODIFIERS = 4
#: a first word that INTRODUCES the value: the value is the next words, so up to six more tokens of the clause go with it
_LABELLED_INTRODUCERS = frozenset({"the", "a", "an", "my", "our", "your", "his", "her", "their", "its", "this", "that", "these",
                                   "those", "called", "named", "like", "same", "as", "spelled", "spelt", "reads", "says"})
#: after the redacted first word, any of these later in the clause introduces a value after all ("is saved as <value>", "is saved
#: under the name <value>", "is not working but was <value>"): everything after it, to the end of the clause, is redacted too
_STATE_THEN_VALUE = frozenset({"as", "like", "called", "named", "name", "word", "words", "value", "reads", "says", "spelt", "spelled",
                               "is", "was", "be", "been", "are", "were", "=", ":"})
#: a value ends where a NEW clause starts: a conjunction followed by a pronoun ("... and I am allergic to peanuts")
_CLAUSE_CONJ = frozenset({"and", "but", "so", "because", "then", "or", "while", "although"})
_CLAUSE_SUBJECT = frozenset({"i", "we", "you", "he", "she", "they", "it", "my", "our", "your", "his", "her", "their", "i'm",
                             "we're", "it's", "there"})


_VERB_INTRO = frozenset({"is", "was", "be", "been", "are", "were"})


#: a LATER value in the same clause: "<label> is <word> <words>: <value>" / "... = <value>" - the first word went (fail closed) and the
#: value after the colon goes too. Bounded (60 characters, one clause); a value already redacted is left as it is
_LABELLED_LATER_VALUE_RE = re.compile(
    r"(?i)\b((?:password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token)\s*(?:is|was)\b"
    r"[^.;!?\n:=]{0,60}?[:=]\s*)(?!\[REDACTED\])\S+"
)


def _norm_word(token: str) -> str:
    return token.strip(".,;:!?\"'’").lower()


_QUOTES = "\"'‘’“”"
#: the closing mark of each opening quote
_CLOSE_QUOTE = {'"': '"', "'": "'", "‘": "’", "’": "’", "“": "”", "”": "”"}
_QUOTE_CHARS = frozenset(_CLOSE_QUOTE.values())


#: the value slot read after a label: the rest of the SENTENCE, at most this many characters (a bounded window keeps every
#: search linear); a value still running at the window's end is redacted on to its clause end (``_boundary``)
_SLOT_CHARS = 400
#: after a comma the value goes on only when the next word introduces it again (", as <value>", ", or <value>")
_COMMA_CONTINUE = frozenset({"as", "like", "called", "named", "aka", "or", "i.e.", "ie"})
_DETERMINERS = frozenset({"the", "a", "an", "this", "that", "these", "those"})
#: a word that closes the sentence's value without being part of it ("the password is hunter2 btw", "... is x ok?")
_VALUE_ENDERS = frozenset({"btw", "ok", "okay", "thanks", "thx", "please", "though", "anyway", "lol", "haha", "yeah", "right",
                           "cheers", "fyi"})
#: where a clause ends in raw text (the window-overflow case): a sentence end, a comma not followed by an introducer, or a
#: conjunction followed by a new subject - the same rules as ``_clause_end``. One alternation, no nested repeat: linear
_BOUNDARY_RE = re.compile(
    r"[.;!?\n]|,(?!\s{0,8}(?:as|like|called|named|aka|or)\b)"
    r"|\s(?:" + "|".join(sorted(_CLAUSE_CONJ)) + r")\s{1,8}(?:"
    + "|".join(sorted((_CLAUSE_SUBJECT | _DETERMINERS) - {"i'm", "we're", "it's"})) + r")\b", re.I)


def _later_introducer(toks: "list[tuple[str, str]]", k: int, i: int) -> bool:
    """Does token ``k`` (after the slot's first word ``i``) introduce a value? A word like "as" / "name" anywhere in the clause;
    a verb ("was") only right after that word or right after a conjunction ("... but was <value>") - "and the dog is fed" has
    its own subject, so its "is" introduces nothing about the secret."""
    w = _norm_word(toks[k][1])
    if w not in _STATE_THEN_VALUE:
        return False
    return w not in _VERB_INTRO or k == i + 1 or _norm_word(toks[k - 1][1]) in _CLAUSE_CONJ


def _clause_end(toks: "list[tuple[str, str]]", start: int) -> int:
    """The index where the value starting at ``start`` ends: a comma not followed by an introducer (the next item of a list,
    "..., alarm code 4821"), or a conjunction opening a new clause (a pronoun / determiner next: "... and I am allergic", "... and
    the dog is fed"), else the end of the slot."""
    for j in range(start, len(toks)):
        w = _norm_word(toks[j][1])
        if "," in toks[j][0] and w not in _COMMA_CONTINUE:
            return j
        if w in _VALUE_ENDERS:
            return j
        if w in _CLAUSE_CONJ and j + 1 < len(toks) and _norm_word(toks[j + 1][1]) in (_CLAUSE_SUBJECT | _DETERMINERS):
            return j
    return len(toks)


def _slot_tokens(first: str, suffix: str) -> "list[tuple[str, str]]":
    """``(separator, word)`` pairs, LOSSLESS: joined back they are exactly ``first + suffix`` (a trailing separator is a pair
    with an empty word)."""
    parts = re.split(r"([\s,]+)", suffix or "")
    toks = [("", first + parts[0])]
    toks += [(parts[k], parts[k + 1]) for k in range(1, len(parts) - 1, 2)]
    return toks


def _join(toks: "list[tuple[str, str]]") -> str:
    return "".join(sp + t for sp, t in toks)


def _boundary(text: str, start: int) -> int:
    m = _BOUNDARY_RE.search(text, start)
    return m.start() if m else len(text)


def _judge_match(m: "re.Match[str]", text: str, *, excuse: bool) -> "tuple[str, int]":
    """One label + connector + value slot (groups 1-4): ``(what replaces text[m.start():stop], stop)``. The driver resumes
    scanning at ``stop``, so whatever was not judged here (a kept clause's words, the text after a value) is still scanned.

    Up to ``_MAX_MODIFIERS`` modifiers are skipped (kept as said); then the next word decides:

    * nothing left: those words ARE the value ("my password is still"): redacted, after a word connector as after ":" / "=";
    * with ``excuse`` and a STATE / TIME / PLACE word (``_LABELLED_NOT_VALUES``, where the module has one): kept only while nothing
      after it can be the secret - a state / time word must be followed by a place / time phrase, a conjunction or a modifier
      (``_STATE_TAIL_OK``), else the next word is the value; a later introducer in the clause ("as", "the name", "but was")
      redacts everything after it;
    * anything else - an introducer included: FAIL CLOSED, the value is the rest of the clause (``_clause_end``; past the
      window, ``_boundary``)."""
    head = m.group(1) + m.group(2)
    toks = _slot_tokens(m.group(3), m.group(4))
    base = m.start(3)
    at = lambda k: base + len(_join(toks[:k]))     # noqa: E731 - absolute offset of token k (the tokens are lossless)
    i = 0
    # NO word is skipped as a "modifier" (review, PR #2660): "still" / "now" / "reset" can itself be the secret, so the first
    # word after the connector is always judged as the value (default-redact)
    if i == len(toks) or not any(t for _sp, t in toks[i:]):   # modifiers only
        return head + _REDACT, at(i)               # "is still" / "is now": the modifier can itself be the secret - fail closed
    kept = _join(toks[:i])
    word = _norm_word(toks[i][1])
    end = _clause_end(toks, i + 1)
    overflow = end == len(toks) and len(m.group(4)) >= _SLOT_CHARS
    stop = _boundary(text, m.end()) if overflow else at(end)
    not_values = globals().get("_LABELLED_NOT_VALUES") or frozenset()
    if excuse and word in not_values:
        j = next((k for k in range(i + 1, end) if _later_introducer(toks, k, i)), None)
        if (j is None and word not in _PLACE_WORDS and i + 1 < end and toks[i + 1][1]
                and _norm_word(toks[i + 1][1]) not in _STATE_TAIL_OK):
            j = i                                  # "is written zebrafiddle": the word straight after is the value
        if j is not None and j + 1 < end:
            return head + kept + _join(toks[i:j + 1]) + toks[j + 1][0] + _REDACT, stop
        return head + kept + toks[i][0] + toks[i][1], at(i + 1)
    return head + kept + toks[i][0] + _REDACT, stop


def _drive(rx: "re.Pattern[str]", text: str, excuse: "Callable[[re.Match[str]], bool]") -> str:
    """Every match of a label pattern, judged in turn (``_judge_match``); the next search starts where the judged part ended, so
    a kept clause's words and the text after a value are still scanned. Iterative (no recursion), each search bounded by the
    slot window: linear."""
    out, pos = [], 0
    while True:
        m = rx.search(text, pos)
        if m is None:
            out.append(text[pos:])
            return "".join(out)
        rendered, stop = _judge_match(m, text, excuse=excuse(m))
        out.append(text[pos:m.start()] + rendered)
        pos = max(stop, m.start(3) + 1)


def _never(_m: "re.Match[str]") -> bool:
    return False


def _always(_m: "re.Match[str]") -> bool:
    return True


def _labelled_excuse(m: "re.Match[str]") -> bool:
    """After a WORD connector ("is", "will be") a state / place word may be kept; after ":" / "=" nothing is excused."""
    return not any(c in m.group(2) for c in ":=")


def _scrub_labelled(text: str) -> str:
    return _LABELLED_LATER_VALUE_RE.sub(r"\1" + _REDACT, _drive(_LABELLED_SECRET_RE, text, _labelled_excuse))

# ── widened classes (2026-11-15). Every label list is CLOSED and lives HERE only; a label never redacts without a value
# (a code / number needs a digit), so "the alarm code changed", "the dress code is casual" and "pineapple" are untouched.
#: what a code opens (``the door code is 5791``, ``code for the gate: 0042``)
_CODE_LABELS = ("front door", "back door", "side door", "door", "alarm", "gate", "garage", "safe", "lockbox", "lock box",
                "key safe", "keysafe", "key box", "keypad", "padlock", "bike lock", "lock", "locker", "security", "entry",
                "access", "wifi", "wi-fi", "network", "router")
#: the words that make a label a secret
_CODE_WORDS = ("code", "pin", "passcode", "password", "combination", "combo", "key")
#: labelled account / identity numbers that are neither Luhn-valid nor IBAN-shaped
_ACCOUNT_LABELS = ("account number", "account no", "account #", "acct number", "acct no", "bank account", "bsb",
                   "sort code", "routing number", "routing no", "member number", "member no", "membership number",
                   "membership no", "customer number", "customer no", "client number", "policy number",
                   "licence number", "license number", "driver's licence", "drivers licence", "driver's license",
                   "drivers license", "passport number", "passport no", "tax file number", "tfn", "medicare number",
                   "medicare card number", "national insurance number", "ni number", "social security number",
                   "card number")
#: street-type words an address ends in (``12 Example Street``)
_STREET_TYPES = ("street", "st", "road", "rd", "avenue", "ave", "lane", "ln", "drive", "dr", "court", "ct", "crescent",
                 "cres", "place", "pl", "boulevard", "blvd", "way", "terrace", "tce", "parade", "pde", "close", "cl",
                 "highway", "hwy", "circuit", "cct", "grove", "square", "sq", "esplanade", "esp", "mews", "promenade",
                 "quay", "alley")
#: the labels a phone number follows ("my number is 9123 4567", "call me on ...", "ring the shop at ...")
_PHONE_NOUNS = ("phone", "mobile", "cell", "landline", "fax", "whatsapp", "telephone", "tel", "number", "contact")
_PHONE_VERBS = ("call", "ring", "text", "phone", "reach", "contact", "sms", "message")


def _alt(words: tuple[str, ...]) -> str:
    return "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in sorted(words, key=len, reverse=True))


_CONNECT = r"(\s{0,8}(?:(?:is|was|=|:|'s|’s)\s{0,8})?)"   # bounded: an optional word between two \s* is quadratic on a long space run
#: the connector plus any number of filler words before the value ("the door code is actually really just 5791"): the list is CLOSED and
#: each repeat consumes one whole word, so the run stays linear (pinned by the long-filler timing test)
_CONNECT_FILL = _CONNECT[:-1] + r"(?:(?:actually|now|just|still|currently|definitely|really|only)\s{1,8})*)"
#: one secret token holding a digit, stopping before trailing punctuation (``plum-ladder-9``, ``5791``), then up to three
#: more digit groups (``12 34``). The two token runs are BOUNDED (64 characters each side of the digit): an unbounded lazy run was
#: retried from every label inside a long digit-free token ("door-code-door-code-...": quadratic; review, PR #2660). A longer
#: token is not lost: the label net takes whatever follows a label that this pattern did not
_TOKEN = r"\S{0,64}?\d\S{0,64}?(?=[.,;!?]{0,8}(?:\s|$))(?:(?:\s?[-–]\s?|\s)\d{2,12}){0,3}"
_CODE_RE = re.compile(
    rf"(?i)\b((?:{_alt(_CODE_LABELS)})(?:'s|’s)?[\s-]?(?:{_alt(_CODE_WORDS)})(?:\s+number)?"
    rf"|(?:code|pin|passcode|password|combination|combo)\s+(?:to|for)\s+(?:the\s+|my\s+|our\s+)?(?:{_alt(_CODE_LABELS)}))\b"
    rf"{_CONNECT_FILL}({_TOKEN})"
)
#: THE CLASS RULE (review, PR #2660): once a secret LABEL is seen, the value needs NO shape - letters only ("the wifi key is
#: zebrafiddle"), digit pairs, spelled-out numbers, symbols: with a connector the first word and the rest of the clause go
#: (``_judge_match``, nothing excused); without one, the word after the label goes unless it is on the closed about-the-secret
#: list (``_PASSWORD_NOT_VALUES``: "the alarm code changed"). The digit shapes (``_CODE_RE``, ``_BARE_PIN_RE``) stay as the extra net
_CODE_LABEL_FORMS = (
    rf"(?:{_alt(_CODE_LABELS)})(?:'s|’s)?[\s-]?(?:{_alt(_CODE_WORDS)})(?:\s+number)?"
    rf"|(?:code|pin|passcode|password|combination|combo)\s+(?:to|for)\s+(?:the\s+|my\s+|our\s+)?(?:{_alt(_CODE_LABELS)})")
_CODE_LABELLED_RE = re.compile(
    rf"(?i)\b({_CODE_LABEL_FORMS}|pin(?:\s+(?:number|code))?|passcode)\b"
    r"(\s{0,8}(?:(?:" + _CONNECT_WORDS + r")(?:\s{0,8}[:=])?|[:=]|'s|’s)\s{0,8})"
    r"(?!\[REDACTED\])(\S+?)(?=[.,;!?]{0,8}(?:\s|$))" + _SUFFIX
)
#: a QUOTED value after any secret label (labelled, bare, "for / to <thing>", a code label), whatever the words: it runs to its
#: closing quote, or - never closed - to the end of the clause, with NO token cap (a quoted nine-word passphrase loses all nine).
#: The prefix is bounded everywhere; the close is an index scan from the opening quote (``_scrub_quoted``): linear
_QUOTED_PREFIX_RE = re.compile(
    r"(?i)\b(?:(?:password|passphrase)\s{1,8}(?:for|to)\s{1,8}(?:(?:the|my|our)\s{1,8})?[\w'’-]{1,30}"
    rf"|(?:{_alt(_CODE_LABELS)})(?:'s|’s)?[\s-]?(?:{_alt(_CODE_WORDS)})(?:\s+number)?"
    r"|password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token)\b"
    r"\s{0,8}(?:(?:" + _CONNECT_WORDS + r"|'s|’s)(?:\s{0,8}[:=])?\s{0,8}|[:=-]\s{0,8})?"
    rf"(?:(?:{_alt(tuple(_VALUE_MODIFIERS))})\s{{1,8}}){{0,4}}"
    r"(?=[\"“”]|['‘’](?![sS]\b))"     # an opening quote - never the apostrophe of "password's" (a double quote is never one)
)
_CLAUSE_END_RE = re.compile(r"[.;!?\n](?=\s|$)")


def _closers(text: str) -> dict:
    """Every position where a quote character CLOSES a value (not followed by a letter, digit or "_"), per character, ascending:
    built in ONE pass, so each "where does this quote close?" is a bisect, never a scan of the rest of the text."""
    out: dict = {}
    n = len(text)
    for k, ch in enumerate(text):
        if ch in _QUOTE_CHARS and (k + 1 == n or not (text[k + 1].isalnum() or text[k + 1] == "_")):
            out.setdefault(ch, []).append(k)
    return out


def _close_at(closers: dict, close: str, after: int) -> int:
    """The first closing position of ``close`` at or after ``after``, or -1."""
    ks = closers.get(close) or ()
    i = bisect.bisect_left(ks, after)
    return ks[i] if i < len(ks) else -1


def _scrub_quoted(text: str) -> str:
    """Every quoted value after a secret label, to its closing quote (one followed by a space, punctuation or the end - so an
    apostrophe inside, "my dog's", does not close it) or, never closed, to the end of the clause. One left-to-right pass."""
    out, pos, closers = [], 0, None
    while True:
        m = _QUOTED_PREFIX_RE.search(text, pos)
        if m is None:
            break
        start = m.end()
        close = _CLOSE_QUOTE.get(text[start], text[start])
        if closers is None:
            closers = _closers(text)
        end = _close_at(closers, close, start + 1) + 1 or -1
        if end < 0:                                         # never closed: to the end of the clause
            c = _CLAUSE_END_RE.search(text, start + 1)
            end = c.start() if c else len(text)
        out.append(text[pos:start] + _REDACT)
        pos = end
    out.append(text[pos:])
    return "".join(out)


#: a PIN said without "is" (``my pin 4821``, ``my pin 12 34``, ``pin 1 2 3 4``): three digits, or digit groups; "pin 3 photos" stays
_BARE_PIN_RE = re.compile(r"(?i)\b(pin(?:\s+(?:number|code))?|passcode)\b(\s{0,8}(?:(?:is|was|=|:|-)\s{0,8})?)(\d{3,}(?:(?:\s?[-–]\s?|\s)\d{2,12}){0,2}|\d{1,2}(?:(?:\s?[-–]\s?|\s)\d{1,4}){1,7})\b")
#: a password / passphrase said without "is" is redacted BY DEFAULT, letters-only included (``my password zebrafiddle``): the word
#: after the label is kept only when it is on this CLOSED list - a word that says the sentence is ABOUT the password, not its
#: value. Nouns and states first, then function words (a connector, pronoun or adverb is never the value itself).
_PASSWORD_NOT_VALUES = (
    # what the password is part of / what happened to it
    "manager", "managers", "reset", "resets", "field", "policy", "policies", "protected", "protection", "prompt", "hint",
    "box", "change", "changes", "changed", "rules", "rule", "requirements", "strength", "expiry", "expired", "recovery",
    "generator", "vault", "app", "screen", "page", "form", "login", "entry", "length", "update", "updated", "settings",
    "wrong", "incorrect", "forgotten", "lost", "leaked", "work", "works", "worked", "working",
    # SLOT-ENDING function words: what follows them is not the value (a verb / auxiliary - "is" / "was" are the labelled form -,
    # a preposition starting a phrase about the password - "for the wifi is ..." is the labelled for / to form -, a conjunction,
    # a pronoun / determiner). The MODIFIERS (now, too, already, please ...) are NOT here: they are skipped and the next word judged
    "is", "was", "are", "were", "be", "been", "has", "had", "have", "will", "would", "can", "could", "should", "must", "may",
    "doesn't", "didn't", "isn't", "wasn't", "won't", "can't", "and", "or", "but", "so", "if", "when", "because",
    "for", "of", "on", "in", "at", "with", "from", "by", "about", "into", "it", "i",
    "you", "we", "they", "he", "she", "here", "there",
    # (no article / possessive / demonstrative: they INTRODUCE a value - "my password the word <value>" - and are redacted)
)
#: label, separator, value: one whitespace-free token (digit groups may follow) that must not be on the closed list. "<label> is /
#: was" belongs to ``_LABELLED_SECRET_RE`` (its tighter list), never to this pattern. Every repeat is bounded or confined to one
#: token, and the match is anchored on the label (linear: the adversarial timing test)
_PASSWORD_VALUE = r"[^\s,;!?.]\S*?(?=[.,;!?]{0,8}(?:\s|$))(?:(?:\s?[-–]\s?|\s)\d{2,12}){0,3}"
#: words SKIPPED after a bare label (at most four), the word after them judged: "my password now <value>" / "password please
#: <value>" redact the value; "change your password now" (a modifier, then nothing) is kept
#: (not changed / reset / set / updated / to: after a bare label they are a compound - "password reset link", "password change")
_BARE_MODIFIERS = tuple(sorted((_VALUE_MODIFIERS - {"changed", "reset", "set", "updated", "to"}) | {"then", "yet", "today", "please"}))
#: an introducer after a bare label takes the rest of the clause with it ("my password the word <value>"), stopping before a label,
#: at a sentence end, or where a new clause starts (a conjunction then a pronoun: "... and I am allergic"); at most 40 words
_NEW_CLAUSE = (r"(?!(?:" + "|".join(sorted(_CLAUSE_CONJ)) + r")\s{1,8}(?:" + "|".join(sorted(_CLAUSE_SUBJECT - {"i'm", "we're", "it's"}))
               + r")\b)")
_BARE_INTRO = (r"(?:" + "|".join(sorted(_LABELLED_INTRODUCERS, key=len, reverse=True)) + r")\b(?:\s{1,8}" + _NEW_CLAUSE + _NEXT_LABEL
               + r"[^\s,;.!?]+){0,40}")
#: WITHOUT a connector ("my password zebrafiddle"): the word after the label (and any modifiers) is redacted unless it is on the
#: closed list - it says the sentence is ABOUT the password ("password reset link", "my password works")
_BARE_PASSWORD_RE = re.compile(
    r"(?i)\b(password|passphrase)\b(\s{1,8}"
    rf"(?:(?:{_alt(_BARE_MODIFIERS)})\s{{1,8}}){{0,4}})"
    rf"({_BARE_INTRO}|(?!(?:{_alt(tuple(_PASSWORD_NOT_VALUES) + _BARE_MODIFIERS)})(?![\w'’-]))(?![-'’=:]){_PASSWORD_VALUE})" + _SUFFIX
)
#: a code LABEL said without a connector ("the wifi key zebrafiddle"): the same closed-list rule as a bare password
_CODE_BARE_RE = re.compile(
    rf"(?i)\b({_CODE_LABEL_FORMS})\b(\s{{1,8}})"
    rf"((?!(?:{_alt(tuple(_PASSWORD_NOT_VALUES) + _BARE_MODIFIERS)})(?![\w'’-]))(?![-'’=:\[]){_PASSWORD_VALUE})" + _SUFFIX
)
#: WITH a connector ("password: x", "password - x", "my password's x" - the same as "is"): FAIL CLOSED, no word excused; modifiers
#: are skipped and the word after them redacted
_BARE_PASSWORD_CONN_RE = re.compile(
    r"(?i)\b(password|passphrase)((?:\s{0,8}[=:]|'s|’s|\s{1,8}-)\s{0,8}"     # a dash only spaced: "password-protected" is a word
    rf"(?:(?:{_alt(_BARE_MODIFIERS)})\s{{1,8}}){{0,4}})"
    rf"({_BARE_INTRO}|{_PASSWORD_VALUE})" + _SUFFIX
)


#: "the password for the wifi is <value>" / "... to my laptop was <value>": the labelled form, an explicit connector, no word excused
#: (an introducer takes the rest of the clause, as in ``_judge_match``)
#: "the password I use is <value>" / "... that you gave me was <value>": a relative clause (a pronoun and up to three words)
#: between the label and "is" / "was" - the pronoun ends the BARE slot, so the value is judged here
_REL_PASSWORD_RE = re.compile(
    r"(?i)\b((?:password|passphrase|passcode|pin)\s{1,8}(?:(?:that|which)\s{1,8})?(?:i|you|we|they|he|she|it)"
    r"(?:\s{1,8}[\w'’]{1,30}){1,8}?)(\s{1,8}(?:" + _CONNECT_WORDS + r")\s{1,8})(" + _PASSWORD_VALUE + ")" + _SUFFIX
)


_FOR_PASSWORD_RE = re.compile(
    r"(?i)\b((?:password|passphrase)\s{1,8}(?:for|to)\s{1,8}(?:(?:the|my|our)\s{1,8})?[\w'’-]{1,30})"
    rf"(\s{{0,8}}(?:is|was|=|:)\s{{0,8}})({_PASSWORD_VALUE})" + _SUFFIX
)
_ACCOUNT_RE = re.compile(
    rf"(?i)\b((?:{_alt(_ACCOUNT_LABELS)})(?:'s|’s|\.)?)(\s{{0,8}}(?:(?:is|was|=|:|#|of|-|–)\s{{0,8}})?(?:(?:actually|now|just|still|currently|definitely|really|only)\s{{1,8}})*)"
    # the WHOLE token after the label: letters and digits in any order, dash-joined, then any further space-separated group that
    # holds a digit ("AB12CD3456", "AB-12-CD-34", "1234 5678 9"); never a part of a token
    r"((?=[A-Za-z0-9-]{0,40}\d)[A-Za-z0-9]{1,40}(?:-[A-Za-z0-9]{1,40}){0,8}(?:(?:\s?[-–]\s?|\s)[A-Za-z0-9-]{0,20}\d[A-Za-z0-9-]{0,20}){0,8})(?![A-Za-z0-9])"
)
_EMAIL_RE = re.compile(r"(?<![\w.%+-])[\w.%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}\b")
_SPOKEN_EMAIL_RE = re.compile(
    r"(?i)\b(e-?mail(?:\s+address)?(?:\s{1,8}(?:is|was))?\s{0,8}:?\s{1,8})"
    r"([\w.+-]{1,64}\s+at\s+[\w-]{1,63}(?:\s{1,8}dot\s{1,8}[\w-]{1,63}){0,3}\s+dot\s+[a-z]{2,6})\b"
)
#: the separator BETWEEN two digit groups of one phone number: spaces, a dash with optional spaces, or a dot with NO space
#: after it, and always a digit (or "(") next. A sentence end (". ", "; ", "! ", "? ") or a line break is never inside a
#: number, so a phone cannot run on into the next number and push it over the digit cap (review, PR #2574)
_PHONE_SEP = r"(?:[ \t]{0,2}-[ \t]{0,2}|\.|[ \t]{1,3})"   # a tab joins groups as a space does; a line break never
_PHONE_LABEL_RE = re.compile(
    rf"(?i)\b((?:{_alt(_PHONE_NOUNS)})(?:\s+(?:number|no))?|(?:{_alt(_PHONE_VERBS)})(?:\s{{1,8}}[\w'’]{{1,40}}){{0,2}}?\s+(?:on|at))\b"
    rf"{_CONNECT}(\+?\(?\d(?:[\d()]|{_PHONE_SEP}(?=[\d(])){{5,40}}\d)"   # 40: room for two numbers (caps below)
)
#: unlabelled phone shapes: a leading +, a leading trunk 0 (AU / UK), or the 3-3-4 North American form with - or .
_PHONE_INTL_RE = re.compile(rf"(?<![\w+])\+\d{{1,3}}[ \t.-]?(?:\(\d{{1,4}}\)[ \t.-]?)?\d(?:\d|{_PHONE_SEP}(?=\d)){{5,40}}\d(?!\w)")
#: up to 7 groups: two trunk numbers said back to back with a space are taken whole (cap 22 digits below), never split
_PHONE_TRUNK_RE = re.compile(r"(?<![\w.,+/-])(?:\(0\d{1,3}\)|0\d{1,4})(?:[ \t.-]?\d{2,5}){1,7}(?!\w|[.,/-]\d)")
_PHONE_NANP_RE = re.compile(r"(?<![\w.-])(?:\(\d{3}\)[ \t.-]?|\d{3}[.-])\d{3}[.-]\d{4}(?!\w|[.-]\d)")
#: the earlier WIDE shapes, whose value may cross ". ": run on the same text as the split shapes and UNIONED with them
#: (``_scrub_phones``), so the split never frees what the wide shape caught ("call me on 0400555101. 12")
_PHONE_LABEL_WIDE_RE = re.compile(
    rf"(?i)\b((?:{_alt(_PHONE_NOUNS)})(?:\s+(?:number|no))?|(?:{_alt(_PHONE_VERBS)})(?:\s{{1,8}}[\w'’]{{1,40}}){{0,2}}?\s+(?:on|at))\b"
    rf"{_CONNECT}(\+?\(?\d[\d \t().-]{{5,40}}\d)"
)
_PHONE_INTL_WIDE_RE = re.compile(r"(?<![\w+])\+\d{1,3}[ \t.-]?(?:\(\d{1,4}\)[ \t.-]?)?\d[\d \t.-]{5,40}\d(?!\w)")
#: the NEXT contact number said straight after a redacted one ("call me on 0400 555 101. 9555 0123", "..., or 9555 0123",
#: a newline, a third number): the split passes above end the first number at the sentence end, and the label the wide fallback
#: needs is gone by then, so a following number would survive. A separator (punctuation, "or" / "and", a line break), then a
#: phone-shaped run; ``_chain_sub`` takes each one of 8-30 digits and stops at the first that is not. Linear: the repeat can
#: always end, and each link is a fixed-width separator plus one token-bounded number (pinned by the chain timing test)
_CHAIN_SEP = r"(?:\s{0,8}[.,;:/&]{0,2}\s{0,8}(?:(?:or|and|also|alt|else|then)\s{1,8})?)"
_CHAIN_NUMBER = rf"\+?\(?\d(?:[\d()]|{_PHONE_SEP}(?=[\d(])){{5,40}}\d(?![\w@])"
_CONTACT_CHAIN_RE = re.compile(rf"\[REDACTED\]((?:(?i:{_CHAIN_SEP}){_CHAIN_NUMBER})+)")
_CHAIN_LINK_RE = re.compile(rf"((?i:{_CHAIN_SEP}))({_CHAIN_NUMBER})")


def _chain_sub(m: "re.Match[str]") -> str:
    out, pos, chain = [_REDACT], 0, m.group(1)
    for link in _CHAIN_LINK_RE.finditer(chain):
        if link.start() != pos or not 8 <= _digits(link.group(2)) <= 30:
            break
        out.append(link.group(1) + _REDACT)
        pos = link.end()
    return "".join(out) + chain[pos:]
_UNIT = r"(?:(?i:unit|apt|apartment|flat|suite|lot)\s{0,8}\d{1,5}[A-Za-z]?\s{0,8}[,/]?\s{0,8})?\d{1,5}[A-Za-z]?(?:\s{0,8}[/-]\s{0,8}\d{1,5}[A-Za-z]?)?"
#: a postcode, and any digit groups straight after it. A postcode ends an address, so digits that continue it are the head
#: of the NEXT number ("... Street, 07700 900123"): they are taken too, never split, so no part of that number survives
#: (both are redacted: we cannot tell "WA 6000 0400 555 101" from one long number). Bounded: four more groups, single
#: separators, so it never crosses ". " (review, PR #2574)
_POSTCODE = r"\d{4,5}\b(?:[ \t.-]?\d{1,10}\b){0,4}"
#: ``[unit] number Capitalised Name street-type [, Suburb] [STATE] [postcode]``; a lower-case street needs a label below
_ADDRESS_RE = re.compile(
    rf"(?<![\w/.-]){_UNIT},?\s{{1,8}}(?:[A-Z][A-Za-z'’-]{{0,40}}\s{{1,8}}){{1,3}}(?i:{_alt(_STREET_TYPES)})\b\.?"
    rf"(?:(?:,\s{{0,8}}|\s{{1,8}})(?:[A-Z][\w'’-]{{0,40}}\s{{1,8}}){{0,3}}(?:[A-Z]{{2,3}}\s{{1,8}})?{_POSTCODE}"
    r"|,\s{0,8}[A-Z][\w'’-]{0,40}(?:\s{1,8}[A-Z][\w'’-]{0,40}){0,2})?"
)
#: every repeat below is bounded (a fixed-width prefix of at most four words): an unbounded "my my my ... address" prefix
#: was re-scanned from every word, quadratic on a long input (review thread, PR #2574)
_ADDRESS_LABEL_RE = re.compile(
    r"(?i)\b((?:(?:my|our|his|her|their|the|home|postal|street|new|old|billing|delivery|shipping)\s{1,8}){0,4}(?<!ip\s)(?<!mac\s)"
    r"address(?:\s{1,8}(?:is|was)|\s{0,8}:)\s{0,8})"
    r"(\d[^.;!?\n]{0,80}?(?=\s{0,8}(?:[.;!?\n]|$)|\s{1,8}(?:and|but|so|because|since|then)\b)|\d[^.;!?\n]*)"
)   # ^ no end within 80 characters: take the rest of the sentence. A fixed 80-character cut split the NEXT item ("... ring the
    #   shop on (" | "08) 5550 1202") and freed its tail (pairwise review, 2026-11-16); one greedy class, so still linear
_LIVE_AT_RE = re.compile(
    rf"(?i)\b((?:i|we|they|he|she|who)?\s{{0,8}}(?:live|lives|living|stay|stays|staying)\s{{1,8}}at\s{{1,8}})"
    rf"({_UNIT},?\s{{1,8}}(?:[\w'’-]{{1,40}}\s{{1,8}}){{1,3}}?(?:{_alt(_STREET_TYPES)})\b\.?"
    rf"(?:(?:,?\s{{1,8}}[A-Za-z][\w'’-]{{0,40}}){{0,3}}?,?\s{{1,8}}{_POSTCODE}|"
    r",\s{0,8}[A-Za-z][\w'’-]{0,40}(?:\s{1,8}[A-Za-z][\w'’-]{0,40}){0,2}?)?)"
)
_PO_BOX_RE = re.compile(r"(?i)\bP\.?\s?O\.?\s+Box\s+\d{1,6}\b")
_REDACT = "[REDACTED]"


def _digits(s: str) -> int:
    return sum(c.isdigit() for c in s)


def _keep_label_if(lo: int, hi: int):
    def sub(m: "re.Match[str]") -> str:
        return m.group(1) + m.group(2) + _REDACT if lo <= _digits(m.group(3)) <= hi else m.group(0)
    return sub


def _whole_if(lo: int, hi: int):
    def sub(m: "re.Match[str]") -> str:
        return _REDACT if lo <= _digits(m.group(0)) <= hi else m.group(0)
    return sub


# ── THE NET (review of #2660, after an adversarial pass): ONE rule over every secret label, run LAST, for what
# the grammar above did not take (a value it already redacted keeps the clause end the grammar chose). The grammar above decides
# what a value looks like; the net does not. After a label (singular or plural, "pass-word", split by a line break) and ANY
# connector (a word connector, ":" / "=" / "'s" / a spaced dash, any amount of space) everything up to the END OF THE SENTENCE
# is the value - letters, digit groups, words, symbols, a new clause, a comma tail; a quoted value runs to its closing quote
# even across sentence ends. With NO connector the same holds unless the next word is on the closed about-the-secret list
# (``_PASSWORD_NOT_VALUES``: "password reset", "the alarm code changed"). Bounded gaps, one alternation per step: linear.
_NET_LABELS = (r"pass[-\s]{0,2}words?|pass[-\s]{0,2}codes?|pass[-\s]{0,2}phrases?|pins?|pin\s{1,8}(?:numbers?|codes?)|api[\s_-]?keys?"
               r"|auth[\s_-]?tokens?|tokens?|secrets?|combinations?|combos?")
_NET_CODE_FORMS = (
    rf"(?:{_alt(_CODE_LABELS)})(?:'s|’s)?[\s-]?(?:{_alt(_CODE_WORDS)})s?(?:\s+numbers?)?"
    rf"|(?:codes?|pins?|passcodes?|passwords?|combinations?|combos?)\s+(?:to|for)\s+(?:the\s+|my\s+|our\s+)?(?:{_alt(_CODE_LABELS)})")
_NET_CONN_RE = re.compile(
    rf"(?i)\b(?:{_NET_CODE_FORMS}|{_NET_LABELS})(?![\w-])"
    # "<label> changed / updated / reset / set to <value>": "to" introduces the value (unlike a bare "password reset")
    r"\s{0,40}(?:(?:" + _CONNECT_WORDS + r")(?:\s{0,40}[:=])?|[:=]|'s(?!\w)|’s(?!\w)|(?<=\s)-(?=\s)"
    r"|(?:(?:now|just|been|got|get|gets)\s{1,8}){0,2}(?:changed|updated|reset|set|switched|moved)\s{1,8}(?:back\s{1,8})?to(?![\w'’]))\s{0,40}(?=\S)")
_NET_BARE_RE = re.compile(
    rf"(?i)\b(?:{_NET_CODE_FORMS}|pass[-\s]{{0,2}}words?|pass[-\s]{{0,2}}codes?|pass[-\s]{{0,2}}phrases?|api[\s_-]?keys?)(?![\w'’-])"
    rf"\s{{1,40}}(?!(?:{_alt(tuple(_PASSWORD_NOT_VALUES) + _BARE_MODIFIERS)}|{_CONNECT_ALTS})(?![\w'’-]))(?=[^\s\[=:])")
_SENTENCE_END_RE = re.compile(r"[.;!?](?=\s|$)|\n")
_NET_OPEN = "\"'‘’“”"


def _net_end(text: str, start: int, closers: dict) -> int:
    """Where the value starting at ``start`` ends: its closing quote (one not followed by a letter or digit), else the sentence end."""
    if text[start] in _NET_OPEN:
        k = _close_at(closers, _CLOSE_QUOTE.get(text[start], text[start]), start + 1)
        if k >= 0:
            return k + 1
    m = _SENTENCE_END_RE.search(text, start)
    return m.start() if m else len(text)


#: a secret's NEXT digit groups on the following line(s) ("my pin is 12\n34", "the door code is 57\n91"): the grammar's slot stops at
#: a line break, so after a redacted secret a line that is only digit groups goes too (each line consumed once: linear)
_SECRET_NEXT_LINE_RE = re.compile(r"(\[REDACTED\])(?:(?:[ ]?\n)+[ ]?\d[\d \-–]*(?=\n|$))+")


def _scrub_label_net(text: str) -> str:
    return _SECRET_NEXT_LINE_RE.sub(r"\1", _label_net(text)) if "\n" in text else _label_net(text)


def _label_net(text: str) -> str:
    """ONE left-to-right pass: both patterns are scanned once over the whole text (``finditer``), their matches merged by position,
    and the output built from slices - never a rescan after a replacement (linear: the 1,600-repetition timing test)."""
    hits = sorted([(m.start(), 0, m.end()) for m in _NET_CONN_RE.finditer(text)]
                  + [(m.start(), 1, m.end()) for m in _NET_BARE_RE.finditer(text)])   # the earliest label; a connector form first
    out, pos, closers = [], 0, None
    for start, _bare, stop in hits:
        if start < pos:
            continue                                        # inside a value already taken
        after = stop + len(_REDACT)                         # ... unless more is glued to the marker ("[REDACTED]x": not the grammar's)
        if text.startswith(_REDACT, stop) and (after == len(text) or not (text[after].isalnum() or text[after] == "_")):
            # already taken by the grammar: its own end (clause, closing quote) stands
            out.append(text[pos:stop + len(_REDACT)])
            pos = stop + len(_REDACT)
            continue
        out.append(text[pos:stop] + _REDACT)
        if closers is None:
            closers = _closers(text)
        pos = max(_net_end(text, stop, closers), stop + 1)
    out.append(text[pos:])
    return "".join(out)


def _scrub_secrets(text: str) -> str:
    """Labelled codes, PINs / passwords said without "is", labelled account numbers. Never rejects."""
    if not any(c.isdigit() for c in text):
        return text
    text = _CODE_RE.sub(r"\1\2" + _REDACT, text)
    text = _BARE_PIN_RE.sub(r"\1\2" + _REDACT, text)
    text = _drive(_BARE_PASSWORD_RE, text, _never)
    return _ACCOUNT_RE.sub(_keep_label_if(4, 30), text)


def _scrub_contact(text: str) -> str:
    """Email addresses, street addresses, phone numbers. Never rejects."""
    if "@" in text:
        text = _EMAIL_RE.sub(_REDACT, text)
    if " dot " in text.lower():
        text = _SPOKEN_EMAIL_RE.sub(r"\1" + _REDACT, text)
    if not any(c.isdigit() for c in text):
        return text
    text = _ADDRESS_LABEL_RE.sub(r"\1" + _REDACT, text)
    text = _LIVE_AT_RE.sub(r"\1" + _REDACT, text)
    text = _ADDRESS_RE.sub(_REDACT, text)
    text = _PO_BOX_RE.sub(_REDACT, text)
    text = _scrub_phones(text)
    return _CONTACT_CHAIN_RE.sub(_chain_sub, text) if _REDACT in text else text


#: (pattern, group whose span is the number, min digits, max digits). The upper caps allow TWO numbers said back to back with
#: only a space ("0400 555 101 0400 555 202"): a run that long is two phones run together, never a reason to keep both (a card
#: number is rejected earlier, by the Luhn check)
_PHONE_SPLIT = ((_PHONE_LABEL_RE, 3, 8, 30), (_PHONE_INTL_RE, 0, 8, 30), (_PHONE_TRUNK_RE, 0, 9, 22), (_PHONE_NANP_RE, 0, 0, 99))
_PHONE_WIDE = ((_PHONE_LABEL_WIDE_RE, 3, 8, 30), (_PHONE_INTL_WIDE_RE, 0, 8, 30))
_EDGE_RE = re.compile(r"^([^\w(+]*)(.*?)([^\w)]*)$", re.S)


def _spans(text: str, passes) -> list:
    return [m.span(g) for rx, g, lo, hi in passes for m in rx.finditer(text) if lo <= _digits(m.group(g)) <= hi]


def _merge(spans: list) -> list:
    out: list = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _scrub_phones(text: str) -> str:
    """Phone numbers: every pattern runs on the SAME text and the redacted spans are their UNION. The split shapes end a number
    at a sentence end, so two numbers stay two ``[REDACTED]``; the wide shapes may cross ". " - whatever they cover that the split
    shapes did not (``0400555101. 12``) is redacted too, its leading / trailing punctuation kept. No pass runs on text an earlier
    pass already replaced, so a label one pass consumed can never hide the next number from another."""
    split, wide = _merge(_spans(text, _PHONE_SPLIT)), _spans(text, _PHONE_WIDE)
    if not split and not wide:
        return text
    out, pos, k = [], 0, 0           # ``k``: a forward cursor through the sorted split spans (linear, never rescanned)
    for a, b in _merge([tuple(s) for s in split] + wide):
        out.append(text[pos:a])
        cur = a
        while k < len(split) and split[k][0] < b:
            sa, sb = split[k]
            out.append(_redact_core(text[cur:sa]) + _REDACT)
            cur = sb
            k += 1
        out.append(_redact_core(text[cur:b]))
        pos = b
    return "".join(out) + text[pos:]


def _redact_core(piece: str) -> str:
    """A stretch only a wide shape covered: redacted when it holds a digit, its leading / trailing punctuation and spaces kept."""
    if not any(c.isdigit() for c in piece):
        return piece
    lead, _core, trail = _EDGE_RE.match(piece).groups()
    return lead + _REDACT + trail


def _luhn_valid(digits: str) -> bool:
    digits = re.sub(r"\D", "", digits)
    if len(digits) < 13 or len(digits) > 19:
        return False
    total = 0
    parity = len(digits) % 2
    for i, d in enumerate(digits):
        n = int(d)
        if i % 2 == parity:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


#: every card network's numbers start with 2-6 (Mastercard 2 / 5, Amex / JCB / Diners 3, Visa 4, Maestro / Discover / UnionPay 6):
#: a Luhn-valid ORDER number, booking reference or long id that starts with 0, 1, 7, 8 or 9 is kept (the reference memory writer's
#: rule: prefix AND Luhn)
_CARD_PREFIX = frozenset("23456")
#: a run of digit groups with any separators between them (a space, a dash, a tab, a line break): where a card can sit with a short
#: number in front of it ("Ref 7 4111 ...") or its expiry behind it ("... 1111 12/27"), which the 13-19 digit match swallows whole
_DIGIT_RUN_RE = re.compile(r"\d+(?:[\s-]+\d+)*")
#: a JWT split across lines: the line breaks (and the spaces around them) between its characters are joined before the check
_JWT_JOIN_RE = re.compile(r"(?<=[A-Za-z0-9_.-])[ \t]*\n[ \t]*(?=[A-Za-z0-9_.-])")
#: a URL with a password in it (``scheme://user:password@host``)
_URL_CRED_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{1,15}://[^\s/:@]{1,64}:[^\s/@]{1,128}@[^\s/@]")


def _card_number(digits: str) -> bool:
    """A card network's number: 13-19 digits, a network's first digit, Luhn-valid."""
    d = re.sub(r"\D", "", digits)
    return 13 <= len(d) <= 19 and d[0] in _CARD_PREFIX and _luhn_valid(d)


def _card_shaped(groups: list) -> bool:
    """Groups written the way a card is written: one unbroken run, 4-4-4-4(-1..4), or the 4-6-4 / 4-6-5 of Amex and Diners."""
    lens = [len(g) for g in groups]
    if len(lens) == 1:
        return True
    if lens[:-1] == [4] * (len(lens) - 1) and 1 <= lens[-1] <= 4 and len(lens) >= 4:
        return True
    return lens in ([4, 6, 4], [4, 6, 5])


#: the lengths of the cards in use (Amex 15; Visa, Mastercard, Discover, JCB 16) looked for at either END of one unbroken digit run
_EMBEDDED_CARD_LENS = (15, 16)


def _card_at_run_end(digits: str) -> bool:
    """A card glued to other digits with no separator ("7" + a card, a card + its expiry "1227"): one unbroken run LONGER than a
    card whose first or last 15 / 16 digits are a card number. Only the two ends are read, the way the grouped check reads a
    number in front and an expiry behind: scanning every window of a long id would refuse most long ids (a random 20-digit run
    holds a prefix-and-Luhn window about four times in ten; anchored to the ends, about one in five)."""
    n = len(digits)
    return any(_card_number(digits[:k]) or _card_number(digits[n - k:]) for k in _EMBEDDED_CARD_LENS if n > k)


def _card_inside(text: str) -> bool:
    """A card INSIDE a longer run of digits: in card-shaped groups among other groups (a number in front, an expiry behind), or
    at either end of one unbroken run (:func:`_card_at_run_end`)."""
    for run in _DIGIT_RUN_RE.finditer(text):
        groups = re.findall(r"\d+", run.group(0))
        if len(groups) < 2:
            if groups and _card_at_run_end(groups[0]):
                return True
            continue
        for i in range(len(groups)):
            for j in range(i + 1, min(len(groups), i + 6) + 1):
                window = groups[i:j]
                n = sum(len(g) for g in window)
                if n > 19:
                    break
                if n >= 13 and _card_shaped(window) and _card_number("".join(window)):
                    return True
    return False


#: any run of horizontal whitespace (a tab, several spaces, a no-break space) is ONE separator: the text is judged with every such
#: run folded to a single space, so no pattern needs a count of how many spaces may sit between a label, its connector, its value
#: or two digit groups (review, PR #2660: every counted limit was a way through). Line breaks are kept. One linear substitution.
_WS_RUN_RE = re.compile(r"[ \t\f\v\u00a0\u2000-\u200a\u202f\u3000]{2,}|[\t\f\v\u00a0\u2000-\u200a\u202f\u3000]")


def scrub_pii(text: str, *, contact: bool = True) -> tuple[str, Optional[str]]:
    """``_scrub_pii`` over the text with whitespace runs folded (``_WS_RUN_RE``). Nothing to redact: the text comes back exactly as
    given; a redacted text keeps the folded spacing."""
    if not text:
        return text, None
    folded = _WS_RUN_RE.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text)
    out, reject = _scrub_pii(folded, contact=contact)
    if reject or out == folded:
        return text, reject
    return out, None


#: above this many characters an async caller scrubs in a worker thread (``scrub_pii_async``): the scrub is linear but a very
#: large text (an uncapped API body) would otherwise hold the event loop; short chat / voice text stays inline, with no hop
SCRUB_INLINE_MAX = 2000


def bounded(text: Optional[str], kept: int, margin: int = 64) -> str:
    """At most ``kept + margin`` characters of ``text``: the hard bound on what a SYNC caller hands the scrubber (review, PR #2660:
    a sync scrub of a huge text held the event loop). A caller whose output is STORED never keeps a scrubbed prefix - the whole
    text decides a reject (a card, a key) - so it refuses an over-length text first and calls this with ``margin=0``."""
    return (text or "")[:max(0, kept) + max(0, margin)]


async def scrub_pii_async(text: str, *, contact: bool = True) -> tuple[str, Optional[str]]:
    """``scrub_pii`` for an async caller on a live path: inline up to ``SCRUB_INLINE_MAX`` characters, else off the loop."""
    kw = {} if contact else {"contact": False}        # the default is passed as before: a one-argument stand-in still works
    if len(text or "") <= SCRUB_INLINE_MAX:
        return scrub_pii(text, **kw)
    return await asyncio.to_thread(scrub_pii, text, **kw)


async def scrub_pii_matchable_async(text: str) -> tuple[str, Optional[str]]:
    """``scrub_pii_matchable`` for an async caller: inline up to ``SCRUB_INLINE_MAX`` characters, else off the loop."""
    if len(text or "") <= SCRUB_INLINE_MAX:
        return scrub_pii_matchable(text)
    return await asyncio.to_thread(scrub_pii_matchable, text)


def _scrub_pii(text: str, *, contact: bool = True) -> tuple[str, Optional[str]]:
    """Return (possibly-redacted-text, reject_reason_or_None). Pure, compiled regexes only, never logs.

    REJECT (the whole text is refused): a card (network prefix + Luhn, in any separator form), an SSN, a labelled TOTP, an AWS key, a PEM key, a JWT (one split across lines too), a URL with a password in it, an
    IBAN in a banking context. REDACT in place (value -> ``[REDACTED]``, the label kept): a labelled password / PIN /
    key / token / secret; a labelled door / alarm / gate / garage / safe / lock / wifi code (``_CODE_LABELS``); a PIN or
    password said without "is" (``my pin 4821``); a labelled account / identity number (``_ACCOUNT_LABELS``).

    ``contact`` (default True) also redacts CONTACT details: email addresses (typed, or a labelled spoken "x at y dot
    com"), street addresses (number + Capitalised name + ``_STREET_TYPES`` word, or after "my address is" / "I live
    at"), PO boxes, and phone numbers (a leading +, a leading trunk 0, the 3-3-4 form with - or ., or 8-15 digits after
    a phone label). Every derived verbatim path takes the default, EXCEPT the two copies a forget still finds by their
    words (the stored source excerpt and the exact-words index: ``scrub_pii_matchable``). ``contact=False`` is for the memory
    FACT text only (ingest, review edit, candidates, ask-to-remember): "the plumber's number is ..." and "my pickup is at 12
    Main Street" are household facts the owner asked Zoe to keep, so the fact keeps them.
    """
    if not text:
        return text, None

    for match in _CC_RE.finditer(text):
        if _card_number(match.group(0)):
            return text, "luhn_cc"
    if _card_inside(text):
        return text, "luhn_cc"

    if _SSN_RE.search(text):
        return text, "ssn"

    if _SECRET_LABEL_RE.search(text):
        if _TOTP_RE.search(text):
            return text, "totp"

    if _AWS_KEY_RE.search(text):
        return text, "aws_key"

    if _PEM_RE.search(text):
        return text, "pem"

    if _JWT_RE.search(text) or ("eyJ" in text and _JWT_RE.search(_JWT_JOIN_RE.sub("", text))):
        return text, "jwt"

    if _URL_CRED_RE.search(text):
        return text, "url_credentials"

    if _IBAN_RE.search(text) and _BANKING_CONTEXT_RE.search(text):
        return text, "iban"

    # a bare password (letters-only too) is redacted here as well: ``_scrub_secrets`` skips a text with no digit at all
    redacted = _drive(_FOR_PASSWORD_RE, _scrub_labelled(_scrub_quoted(text)), _never)
    redacted = _drive(_REL_PASSWORD_RE, redacted, _always)              # "the password I use is <value>"
    redacted = _drive(_BARE_PASSWORD_CONN_RE, redacted, _never)       # "password: x", "password's x": fail closed
    redacted = _drive(_BARE_PASSWORD_RE, redacted, _never)            # a password said without "is", letters-only too
    redacted = _drive(_CODE_LABELLED_RE, redacted, _never)            # "the wifi key is <anything>": no shape required
    redacted = _drive(_CODE_BARE_RE, redacted, _never)                # "the wifi key <word>": the closed list only
    redacted = _scrub_label_net(_scrub_secrets(redacted))            # LAST: whatever the grammar above left after a label
    return (_scrub_contact(redacted) if contact else redacted), None


#: the redaction stored WORDS took before the 2026-11-15 widening: a labelled password / PIN / key / token / secret after
#: is / = / : (``scrub_pii_matchable`` only)
_MATCHABLE_SECRET_RE = re.compile(
    r"(?i)\b(password|passcode|passphrase|pin|api[\s_-]?key|token|secret|auth[\s_-]?token)\b(\s*(?:is|=|:)\s*)\S+"
)


def scrub_pii_matchable(text: str) -> tuple[str, Optional[str]]:
    """``scrub_pii`` as it was before the widening, byte for byte: the same REJECTS, and only a labelled password / PIN / key /
    token / secret redacted. For the two copies of the owner's words that a forget still finds BY THOSE WORDS - the stored
    source excerpt (``turn_forget.row_is_from_turn`` compares it with the turn as said; ``ask_to_remember.siblings_of`` and
    ``provenance_answers`` twins compare two excerpts) and the exact-words index (``exact_words.erase_text``). Redacting a phone
    or an address there would make a forget miss the row, or take a look-alike from another turn whose excerpt redacts alike.
    Retired (every caller back on ``scrub_pii``) once forgets match by saved-turn id (PR #2574). Pure, never logs."""
    if not text:
        return text, None
    reject = scrub_pii(text, contact=False)[1]
    if reject:
        return text, reject
    return _MATCHABLE_SECRET_RE.sub(r"\1\2[REDACTED]", text), None


#: Cap for the verbatim evidence stored beside a fact (metadata
#: ``source_excerpt``). The write boundary owns BOTH the scrub and the cut, so
#: producers pass the whole utterance. Sized above the 220-char utterance cut
#: producers use so an appended "\nEvidence: <refs>" survives.
_SOURCE_EXCERPT_MAX_CHARS = 400


def scrub_source_excerpt(text: Optional[str], *, limit: int = _SOURCE_EXCERPT_MAX_CHARS) -> Optional[str]:
    """PII-scrub THEN cap an evidence excerpt; None when there is nothing safe to keep.

    Scrub runs on the whole input before the cut, so truncation can never slice a
    card number below the Luhn check and store its digits. A hard reject (card,
    SSN, key, PEM, JWT…) drops the EXCERPT only — the fact it sits beside was
    scrubbed separately and is not affected. The scrub is ``scrub_pii_matchable``: a forget still finds a row by its
    excerpt's words, so the excerpt is not widened before forgets match by saved-turn id (PR #2574).
    """
    raw = (text or "").strip() if isinstance(text, str) else ""
    if not raw:
        return None
    if len(raw) > max(SCRUB_INLINE_MAX, limit):       # too long to judge inline: NO excerpt (fail closed) - never a scrubbed prefix,
        return None                                   # which could keep the head of a card / key that the whole text would reject
    scrubbed, reject = scrub_pii_matchable(bounded(raw, max(SCRUB_INLINE_MAX, limit), 0))
    if reject:
        return None
    return scrubbed[:limit].rstrip() or None


def _opt_out_writer(source: str, origin: Optional[str] = None) -> bool:
    """Is this write held by the member's memory opt-out? By the lane ``source`` OR the real writer ``origin`` (a provider
    writing under another lane label is still the provider)."""
    return source in MEMORY_OPT_OUT_SOURCES or bool(origin and origin in MEMORY_OPT_OUT_SOURCES)


async def _user_opted_out(user_id: str) -> bool:
    """Per-user ``memory_opt_out`` preference. Fail-open: a lookup failure (no
    pool in tests, DB blip) returns False — a preference read must never lose a fact."""
    try:
        import user_prefs
        return await user_prefs.is_memory_opted_out(user_id)
    except Exception as exc:
        logger.debug("memory opt-out lookup failed (%s) — treating as opted in", exc)
        return False


def _identity_assertion_blocked(text: str, *, user_id: str, source: str) -> bool:
    """True when an AUTOMATIC writer is asserting the user's own name. "Automatic" is
    everything that is not an allow-listed direct source (``identity_facts.DIRECT_USER_SOURCES``:
    ``voice_fact``, ``brain_tool``, ``review_ui``, ``proposal``, the audit tool) - so a label
    nobody anticipated (``chat_regex_fallback``) is walled by default. Logs a label only (never the
    text). Never raises."""
    try:
        from identity_facts import is_automatic_source, is_user_name_assertion

        if not is_automatic_source(source, owner=user_id) or not is_user_name_assertion(text):
            return False
    except Exception:  # noqa: BLE001 — the guard must never break ingestion
        return False
    logger.info("IDENTITY_FACT_BLOCKED user=%s source=%s kind=name origin=automatic", user_id, source)
    return True


def _foreign_voice_reason(fact: str, evidence: Optional[str]) -> str:
    """``pasted_content`` / ``third_person_speech`` when a per-turn MODEL writer's ``fact`` rests on words that are
    not the owner's own voice (own_words), else "". The owner's own words supporting the fact always keep it.

    * a PASTED turn (an email, a ``system:`` line, a quoted instruction): a model writer's fact is kept only when
      the owner's OWN part of the turn supports it - the brain acting on "Remember that the PIN is ..." inside a
      pasted email is the confused deputy this closes;
    * another person's quoted speech ("Dana says: I live in Hobart"): the fact is refused only when the speech is
      what supports it (the owner's own part does not).
    Never raises; a turn that is the owner's alone returns "" without further work."""
    if not evidence or not fact:
        return ""
    try:
        own = _own_words.analyze(evidence)
        if not own.changed:
            return ""
        if own.has_own and _auth.supports(fact, own.text):
            return ""
        if own.pasted:
            return _own_words.PASTED_CONTENT
        if _auth.supports(fact, own.original):
            return _own_words.THIRD_PERSON_SPEECH
    except Exception:  # noqa: BLE001 - the guard must never break ingestion
        return ""
    return ""


class MemoryServiceError(Exception):
    """Raised for operational failures."""


class IndexCompactionError(MemoryServiceError):
    """A compaction that did not complete; ``report`` says whether anything changed."""

    def __init__(self, message: str, report: dict[str, Any]):
        super().__init__(message)
        self.report = dict(report, ok=False, error=message)


#: A row an automatic writer stored is compared to the next automatic write for this long, and at most this many are kept per user.
_RECENT_AUTO_TTL_S = 600.0
_RECENT_AUTO_MAX = 48
#: words that carry no fact in a paraphrase check ("User has a learner test for Jonah" ~ "Jonah's learner test is ...")
_DUP_NOISE = frozenset(
    "user users has have had having is are was were be been for with that this his her their its he she they it as by from "
    "about also just very really named called".split())


def _dup_tokens(text: str) -> frozenset:
    import memory_overlap as _mo

    return frozenset(t for t in _mo.tokens(text) if t not in _mo._FILLER and t not in _DUP_NOISE and len(t) > 1)


def _is_paraphrase(candidate: str, stored: str) -> bool:
    """Is ``candidate`` the same fact as ``stored`` in other words, adding nothing? At least three content words, 80 percent of the
    smaller side shared, and no name / number / date in the candidate that the stored text lacks (that is new information, and a
    richer restatement still lands). Pure."""
    import memory_overlap as _mo

    c, st = _dup_tokens(candidate), _dup_tokens(stored)
    small = min(len(c), len(st))
    if small < 3 or len(c & st) / small < 0.8:
        return False
    return not _mo.novel_markers(candidate, stored)


class MemoryService:
    """The sole read/write surface for Zoe memory."""

    def __init__(self, data_dir: str = _MEMPALACE_DATA):
        self._data_dir = data_dir
        self._user_locks: dict[str, asyncio.Lock] = {}
        # ZOE_MEMORY_TICK_DEFER_S: per user, the access ticks waiting for one coalesced write (id -> [n, query hashes])
        self._pending_ticks: dict[str, dict[str, list]] = {}
        self._pending_lock = threading.Lock()   # the erase / status paths drop ids from executor threads
        self._seen_keys: _BoundedKeySet = _BoundedKeySet(
            on_evict=self._on_seen_key_evicted
        )
        # Tracks which idempotency keys belong to which user_id, purely so
        # delete_user() can invalidate a forgotten user's cached keys without
        # scanning the whole (hashed) _seen_keys set. Kept in exact sync with
        # _seen_keys: delete_user pops a user's whole entry on forget, and the
        # _seen_keys eviction callback (_on_seen_key_evicted) prunes each key
        # here as it ages out, so total size is hard-capped at _SEEN_KEYS_MAX.
        self._seen_keys_by_user: dict[str, set[str]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        # Rows the AUTOMATIC writers just stored, per user (memory_overlap tokens, in-process, short-lived): the post-turn passes
        # run concurrently and each decides ADD before another's row has landed, so one disclosure became three paraphrases
        # (QA round 4). Checked and updated under the per-user lock; dropped on any forget (erase_rows / delete_user).
        self._recent_auto: dict[str, list] = {}
        # the last physical-erase report (counts only) of a hard delete / forget, for the operator endpoints
        self.last_erase_report: dict[str, Any] | None = None

    @_memory_door.reporting
    async def ingest(
        self,
        text: str,
        *, acting: "memory_actor.Acting",
        user_id: str,
        source: str,
        session_id: Optional[str] = None,
        user_turn_id: Optional[str] = None,
        memory_type: str = "fact",
        confidence: float = 0.7,
        status: str = "approved",
        tags: Optional[list[str]] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        expires_at: Optional[str] = None,
        source_excerpt: Optional[str] = None,
        scope: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        opt_out: bool = False,
        authority: Optional[str] = None,
        anchor_text: Optional[str] = None,
        turn_ref: Optional[str] = None,
        origin: Optional[str] = None,
        prompt_text: Optional[str] = None,
        speaker_verified: Optional[bool] = None,
        captured_at: Optional[str] = None,
        hold: Optional[str] = None,
        claim: Any = None,
        claim_siblings: Any = (),
        source_ref: Optional[Mapping[str, str]] = None,
        created_ids: Optional[list[str]] = None,
    ) -> Optional[MemoryRef]:
        """Store a fact. Returns None when silently dropped.

        ``created_ids`` is an optional receipt for compensation: append only a row this call CREATED, never a pre-existing
        candidate or pending row it returned or updated. Callers must not infer creation from the returned MemoryRef.

        ``source_ref`` (``memory_authority.external_source_ref``) is REQUIRED for an ``external_source`` writer (a fact a
        connected account's provider gave) and refused for any other: a provider's fact with no pointer is never stored
        (``MemoryServiceError``), so forget-by-source can always find it.

        ``claim`` is the extractor's structured CLAIM ROW for this fact (``structural_claims``; a dict or ``Claim``): stored
        on the row as ``metadata["claim"]`` (polarity / modality / tense decided once, with the owner's verbatim quote),
        consulted by ``memory_authority.resolve_write`` per ``ZOE_STRUCTURAL_CLAIMS`` (shadow logs it beside the lexical
        decision; enforce lets it decide). ``claim_siblings`` are the other claims of the same owner sentence (a
        contrast's "not Y"). Without a claim the write is exactly what it was.

        ``hold`` (a short reason label) is the CALLER's verdict that the user's own words do not carry this fact (the nightly
        digest's observation gate, ``memory_authority.check_observation``): an ``approved`` write is stored ``pending`` - a
        candidate, never served - unless it disputes a row the user said, which stays the ``disputed`` candidate it always was
        (linked by ``contradicts_id``, so the owner is asked).

        ``captured_at`` (ISO-8601, optional) is for RESTORES only: the instant the fact was
        originally captured. It replaces "now" for ``added_at`` / ``added_ts`` / ``last_accessed``
        (and ``valid_from``, unless the person's own words state an earlier event time), so a restored July memory still answers
        "when did I tell you" with July. Unparseable, or more than 5 minutes in the future → ignored with a
        WARNING naming the value's shape (never the value); the row is then stored as captured now.

        When ``scope`` is None, ``metadata["scope"]`` is treated as the
        authoritative memory scope and is validated before any durable write.

        Provenance (``memory_authority``): the row's class is derived from ``source`` and,
        for a model-assisted writer, from ``anchor_text`` - the user's OWN turn text(s) the
        fact was mined from (user turns only; defaults to ``source_excerpt``).
        ``authority`` may only DOWNGRADE (``"inferred"``) or confirm (``"user_confirmed"``,
        user-class sources). ``origin`` names the WRITER when it is finer than the lane
        label ``source`` (``person_extractor_llm`` writes under ``source="conversation"``).
        A fact from a writer below the user classes that contradicts an approved row
        outranking it is stored as a ``disputed`` candidate (``contradicts_id``) instead -
        the returned ref says so. ``prompt_text`` is the assistant QUESTION a short elliptical
        answer responds to (context only, never evidence); ``speaker_verified=False`` is the
        voice lane's "the speaker-id did not confirm the member" (a self-fact becomes
        ``user_unverified``; ``None`` = the lane reports no verdict).
        """
        memory_actor.check(acting)
        self._require(user_id, "user_id is required")
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "ingest")
        if not text or not text.strip():
            raise MemoryServiceError("empty text")

        # Nobody identified (a guest session, an unrecognised voice): what they said is not filed as anyone's memory, by any
        # writer. Identity comes from the account; the shared guest bucket is readable by every guest session and is nobody's
        # memory. The words cannot be re-attributed to a member later without proof, so they are discarded, not held.
        # In-session context (the conversation history) is not this store and is untouched.
        try:      # ZOE_OS_MEMORY=kernel and a member acting: may they remember this? (off / automatic: nothing)
            await _memory_door.ask(acting, _memory_door.REMEMBER, owner=user_id,
                                   household=_MEMORY_SCOPE_TO_VISIBILITY.get(str(_event_scope(scope, metadata))) == "family")
        except _memory_door.MemoryRefused:
            if not _is_unidentified(user_id):
                raise          # (nobody identified: refused there too, and dropped below exactly as it always was)
        if _is_unidentified(user_id):
            self._bump(GUEST_DROP, source)
            logger.info("GUEST_MEMORY_DISCARD writer=%s op=ingest", source)
            return None

        # Opt-out is enforced HERE, the one durable-write chokepoint, so every
        # automatic writer (per-turn extractor, turn digest, person extractors,
        # idle/nightly digest, consolidation, synthesis) honours it without each
        # caller remembering to. Explicit teach sources are never dropped.
        if _opt_out_writer(source, origin) and (opt_out or await _user_opted_out(user_id)):
            self._bump("opt_out", source)
            return None

        # Off the record (BM5, ZOE_MEMORY_PROVENANCE_ANSWERS): what the owner asked Zoe not to keep is not stored by ANY writer - the
        # per-turn extractors skip a marked turn, and this is the content test for everything else (the brain's own memory tool,
        # called during the marked turn, included). A row about something else is untouched. Audit: the counter, never the words.
        try:
            import memory_provenance as _mp

            if _mp.blocks_write(user_id, text, source_excerpt or ""):
                self._bump("off_record", source)
                logger.info("OFF_RECORD user=%s blocked=ingest source=%s", user_id, source)
                return None
        except Exception:  # noqa: BLE001 - the wall must never break a write that is not off the record
            pass

        # A call-now medical emergency ("i fell over and i cant get up") is filed as ONE dated, health-tagged EVENT, never as a
        # routine / preference / standing fact (QA round 9: a fall was listed under Routines). Same text for every writer of the day.
        try:
            import medical_safety as _ms

            _event = _ms.emergency_event(text, anchor_text if anchor_text is not None else source_excerpt)
        except Exception:  # noqa: BLE001
            _event = None
        if _event is None and source in MEMORY_OPT_OUT_SOURCES:
            # a present emergency the converter declined (a bystander, two people): as mined it reads as a STANDING condition
            # ("... cannot get up" under Routines; QA round 10a), so an automatic writer does not file it (medical_safety.unfiled_emergency)
            try:
                _unfiled = _ms.unfiled_emergency(text, anchor_text if anchor_text is not None else source_excerpt)
            except Exception:  # noqa: BLE001
                _unfiled = False
            if _unfiled:
                self._bump("emergency_unfiled", source)
                logger.info("MEDICAL_EVENT_UNFILED user=%s source=%s", user_id, source)
                return None
        _mined = None
        if _event is not None:
            logger.info("MEDICAL_EVENT_FILED user=%s source=%s", user_id, source)
            # the MINED fact keeps deciding authority and evidence below (resolved on the member's words first, then the
            # normalised event carries it): the event text alone reads as an unanchored model assertion and was dropped as
            # unconfirmed from Memories and the health summary (QA round 9 review)
            _mined = text
            text, memory_type = _event, "event"
            tags = list(dict.fromkeys([*(tags or []), "health", "medical"]))

        # Identity is an ACCOUNT fact, never a recalled one: an automatic writer (regex,
        # digest, consolidation, person extractor…) must not store "the user's name is X"
        # — it mishears and mis-attributes (a speech-to-text fragment naming a third
        # person became the owner's name). identity_facts answers from the account.
        if _identity_assertion_blocked(text, user_id=user_id, source=source):
            self._bump("identity_drop", source)
            await self._third_person_candidate(
                text, user_id=user_id, source=source,
                anchor_text=anchor_text if anchor_text is not None else source_excerpt,
                session_id=session_id,
            )
            return None

        # Pasted content / another person's quoted speech (own_words; ZMB I1/I2/I4): a per-turn MODEL writer
        # (the brain's memory tool, the turn digest, the person LLM) may not store a fact whose only support is
        # words that are not the owner's own voice. The deterministic miners never reach here with such text.
        if ((source in _auth.MODEL_FROM_TURN_WRITERS or (origin or "") in _auth.MODEL_FROM_TURN_WRITERS)
                and source != _own_words.PASTE_NOTE_SOURCE):
            foreign = _foreign_voice_reason(
                text, anchor_text if anchor_text is not None else source_excerpt)
            if foreign:
                self._bump("guard_drop", source)
                _own_words.count_drops(source, None, (foreign,))
                logger.info("memory_service: ingest dropped - fact rests on %s (user=%s source=%s)",
                            foreign, user_id, source)
                return None

        # Consent gate (governance/emotional-safety-note.md section 6): a RECORD of how someone
        # seems is kept for consenting adult members only. Guests and children: never.
        if _auth.is_affective(memory_type, metadata) and not await self._affect_allowed(user_id):
            self._bump("affect_drop", source)
            logger.info("AFFECT_NOT_STORED writer=%s kind=emotional_moment", source)
            return None
        if _auth.carries_affect(metadata) and not await self._affect_allowed(user_id):
            # an ordinary fact that carries a feeling keeps the fact, not the feeling
            metadata = {k: v for k, v in (metadata or {}).items() if k not in _auth.AFFECT_KEYS}
            logger.info("AFFECT_STRIPPED writer=%s", source)

        scrubbed, reject = await scrub_pii_async(text, contact=False)   # the FACT keeps a phone / address the owner asked to keep
        if reject:
            self._bump("pii_reject", source)
            if _METRICS_OK:
                memory_pii_reject_count.labels(pattern=reject).inc()
            logger.info(
                "memory_service: ingest rejected by PII scrubber user=%s source=%s pattern=%s",
                user_id, source, reject,
            )
            return None

        # Forgetting. "forget everything about X" shadows X so a late extractor pass cannot
        # resurrect the name (ingest is the one durable-write chokepoint every lane funnels
        # through): the 300 s in-process tombstone is the fast path for in-flight writers, the
        # hashed ``memory_forgotten`` ledger is the durable one (the nightly digest re-reads the
        # forgotten turns hours later). BOTH apply to EVERY source except the person's own
        # explicit re-teach from a speaker the lane did not reject; ``brain_tool`` paraphrases
        # are not exempt - the brain acting on an explicit "remember ..." turn is labelled
        # ``origin="explicit_teach"`` by the caller. The evidence turn counts too: a fact mined
        # from a turn that names a forgotten entity is a forgotten turn, re-mined.
        reteach = _forgotten.is_explicit_reteach(
            origin or source, user_id=user_id, speaker_verified=speaker_verified)
        if not reteach:
            try:
                from memory_tombstones import matching_tombstone
                if matching_tombstone(user_id, scrubbed):
                    self._bump("tombstone_drop", source)
                    logger.info(
                        "memory_service: ingest dropped — mentions a just-forgotten "
                        "entity (user=%s source=%s)", user_id, source,
                    )
                    return None
            except Exception:
                pass  # the guard must never break ingestion
            try:
                evidence = anchor_text if anchor_text is not None else source_excerpt
                if await _forgotten.matches(user_id, scrubbed, near=True) or (
                        evidence and await _forgotten.matches(user_id, evidence, near=True)):
                    self._bump("forgotten_drop", source)
                    logger.info(
                        "memory_service: ingest dropped — names a forgotten entity (ledger) "
                        "(user=%s source=%s)", user_id, source,
                    )
                    return None
            except Exception:
                pass  # fail-open: a ledger blip must never lose a fact
            # "forget that" retracted the turn this write comes from (turn_forget): its capture, still in flight when the
            # owner asked, never lands - nor does any row whose evidence is that turn's words.
            try:
                import turn_forget
                if turn_forget.blocks_write(user_id, source_excerpt or anchor_text or ""):
                    self._bump("turn_forgotten_drop", source)
                    logger.info("memory_service: ingest dropped — its turn was retracted (user=%s source=%s)",
                                user_id, source)
                    return None
            except Exception:  # noqa: BLE001
                pass

        idem_key = self._idempotency_key(
            user_id,
            user_turn_id,
            scrubbed,
            memory_type=memory_type,
            scope=scope,
            entity_type=entity_type,
            entity_id=entity_id,
        )
        if idem_key in self._seen_keys:
            self._bump("dedup", source)
            if _METRICS_OK:
                memory_dedup_skip_count.inc()
            return None

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            if _erase_gate.erased_since_scheduled(user_id):      # background work scheduled before an erase of this member: dropped
                _log_erase_drop(source)
                return None
            if idem_key in self._seen_keys:
                self._bump("dedup", source)
                return None

            # Same fact, other words, from another post-turn pass a moment ago: not stored twice (automatic writers only; an
            # explicit teach is the owner's and always lands).
            if source in MEMORY_OPT_OUT_SOURCES and status == "approved" and await self._recent_paraphrase(user_id, scrubbed):
                self._bump("dedup", source)
                if _METRICS_OK:
                    memory_dedup_skip_count.inc()
                logger.info("memory_service: ingest skipped - paraphrase of a row just stored (user=%s source=%s)", user_id, source)
                return None

            # Authority: who really wrote this, decided HERE from the writer + the user's
            # own turn text. An inferred fact that contradicts a protected row becomes a
            # pending candidate (the user's words stay approved; nothing is lost).
            writer = origin or source
            # an emergency event is resolved on the fact as MINED (its words are what the member's turn supports)
            auth_text = ((await scrub_pii_async(_mined, contact=False))[0] or scrubbed) if _mined else scrubbed
            resolved = _auth.resolve_write(
                writer, auth_text,
                anchor_text=anchor_text if anchor_text is not None else source_excerpt,
                claimed=authority, user_id=user_id, prompt_text=prompt_text,
                speaker_verified=speaker_verified, claim=claim, claim_siblings=claim_siblings,
            )
            try:   # the pointer rule, before anything is written
                _auth.check_source_ref(resolved.cls, source_ref)
            except ValueError as exc:
                raise MemoryServiceError(f"ingest refused: {exc}") from exc
            _auth.note_structural(resolved, lane=writer, user_id=user_id)
            clash = None
            if resolved.power < _auth.RANK[_auth.OPERATOR] and status == "approved" and _auth.active():
                clash = await self._protected_conflict(user_id, scrubbed, resolved.power)
            if clash is not None:
                self._bump("authority_demote", source)
                _auth.log_blocked(writer, clash[1], user_id=user_id, action="ingest")
                if not _auth.enabled():
                    clash = None  # shadow: logged what WOULD have been held back
            if clash is not None:
                dup = await self._existing_candidate(user_id, scrubbed, clash[0].id)
                if dup is not None:
                    self._remember_seen_key(user_id, idem_key)
                    return dup

            # A speaker the panel did not verify cannot state the OWNER's facts (audit section 6.0, ZMB I2):
            # a self-assertion from `user_unverified` is a CANDIDATE the owner confirms (`pending`), never an
            # approved row and never served as "you told me". A dispute (above) keeps its own, stronger status.
            write_status = "disputed" if clash is not None else status
            if clash is None and status == "approved" and hold:
                self._bump("observation_hold", source)
                write_status = "pending"
            if (clash is None and status == "approved" and resolved.cls == _auth.USER_UNVERIFIED
                    and _auth.is_self_assertion(scrubbed)):
                self._bump("unverified_pending", source)
                logger.info("UNVERIFIED_SELF_FACT_PENDING writer=%s", writer)
                if _auth.enabled():
                    write_status = "pending"

            # Provenance (ZMB A3): a row written from a user turn says which words and which turn
            ev_excerpt, ev_turn_id = _auth.turn_evidence(
                writer, resolved, auth_text, user_id=user_id,
                anchor_text=anchor_text, source_excerpt=source_excerpt, user_turn_id=user_turn_id)

            metadata = self._build_metadata(
                validity_span=self._validity_span(resolved, source_excerpt, scrubbed),
                user_id=user_id,
                source=source,
                session_id=session_id,
                user_turn_id=ev_turn_id,
                memory_type=memory_type,
                confidence=confidence,
                status=write_status,
                tags=tags or [],
                entity_type=entity_type,
                entity_id=entity_id,
                expires_at=expires_at,
                source_excerpt=ev_excerpt,
                scope=scope,
                extra_metadata=metadata,
                idem_key=idem_key,
                text=scrubbed,
                captured_at=captured_at,
            )
            for k in _auth.SOURCE_REF_KEYS:   # a pointer comes from ``source_ref`` only, never from caller metadata
                metadata.pop(k, None)
            metadata.update(_auth.provenance(writer, resolved, turn_ref=turn_ref or ev_turn_id, source_ref=source_ref))
            _stamp_claim(metadata, claim)
            if clash is not None:
                metadata["contradicts_id"] = clash[0].id
                metadata["authority_blocked"] = True

            mem_id = _memory_id(user_id, scrubbed, metadata)

            # Durable dedup guard: the in-memory _seen_keys cache is lost on
            # restart, but mem_id is deterministic (text+lanes only, no
            # status/review fields), so a re-POSTed proposal can compute the
            # same mem_id as a row that has already been reviewed. Without
            # this check the upsert below would clobber an approved/rejected/
            # archived row's status and review metadata back to a fresh
            # 'pending' write. Treat that case as a no-op duplicate instead.
            existing = await self._run_sync(self._get_sync, mem_id)
            if existing is not None:
                existing_status = str(
                    existing.metadata.get("status", "") or ""
                ).strip().lower()
                if existing_status not in {"", "pending", "disputed"}:
                    self._bump("dedup", source)
                    if _METRICS_OK:
                        memory_dedup_skip_count.inc()
                    self._remember_seen_key(user_id, idem_key)
                    return None

            async def _write() -> list:   # CREATED ids only: an overwrite of an existing pending row is an update (never re-creates)
                if existing is None:
                    await self._run_sync(self._write_row, mem_id, scrubbed, metadata)
                    return [mem_id]
                await self._run_sync(self._update_row, mem_id, scrubbed, metadata)
                return []

            async def _undo(created):
                await self._undo_night_write(user_id, created, source or "ingest")
            try:
                # a night pass (its own process) that began before the member's erase: checked right before and after the write
                if await _erase_watermark.guarded_write(user_id, source or "ingest", _write, _undo) is None:
                    return None
            except LiveStoreViolation:
                raise
            except Exception as exc:
                self._bump("error", source)
                logger.warning("memory_service: write failed user=%s source=%s: %s",
                               user_id, source, exc)
                raise MemoryServiceError(f"write failed: {exc}") from exc

            if created_ids is not None and existing is None:
                created_ids.append(mem_id)
            self._remember_seen_key(user_id, idem_key)
            if source in MEMORY_OPT_OUT_SOURCES and write_status == "approved":
                self._note_recent_auto(user_id, mem_id, scrubbed)
            await self._append_audit(
                mem_id=mem_id,
                user_id=user_id,
                actor=source,
                action="ingest",
                before=None,
                after={"text": scrubbed, **metadata},
            )
            self._bump("ok", source)
            if reteach:
                # the person taught it again, AFTER the store succeeded: lift the shield
                try:
                    await _forgotten.release(user_id, scrubbed)
                except Exception:
                    pass
            return MemoryRef(id=mem_id, text=scrubbed, metadata=metadata)

    async def load_for_prompt(
        self, user_id: str, *, limit: int = 20
    ) -> list[MemoryRef]:
        """Fast metadata-filter read for system prompt injection."""
        if is_guest_memory_user(user_id):
            return []
        self._require(user_id, "user_id is required")
        try:
            with _PromptRead():
                rows = await self._run_sync(self._metadata_read, user_id, limit)
        except Exception as exc:
            logger.warning("memory_service: load_for_prompt failed user=%s: %s",
                           user_id, exc)
            return []
        ids = [r.id for r in rows]
        if ids:
            self._schedule_tick(user_id, ids, name="memory_tick_access_prompt")
        return rows

    async def load_durable_for_hop(self, user_id: str, *, strict: bool = False) -> list[MemoryRef]:
        """The OWNER's durable facts, newest first, for the personalisation hop (``personalisation_hop``): approved rows
        the owner stated (``memory_authority`` class ``user_stated`` or above, or ``user_stated_derived``: a paraphrase the
        owner's own turn supports), never a mood or a recorded change, never
        a pasted row, and only rows this user owns (a family-visible row another member wrote is not theirs). NO age
        cut and no rank cut: ``load_for_prompt`` ranks by a 70-day decay, which is exactly what buries "I work night
        shifts" under last week's chatter. Read-only, no access ticks. Raises nothing the caller must handle: a
        failed read is ``[]`` - unless ``strict``, where a failed read RAISES (a caller that must tell "no facts" from
        "could not read" - a precedence check - uses it)."""
        if is_guest_memory_user(user_id):
            return []
        self._require(user_id, "user_id is required")
        try:
            return await self._run_sync(self._durable_rows_sync, user_id)
        except Exception as exc:
            logger.warning("memory_service: load_durable_for_hop failed user=%s: %s", user_id, exc)
            if strict:
                raise
            return []

    async def recheck_durable(self, user_id: str, ids: list[str]) -> list[MemoryRef]:
        """The subset of ``ids`` that are, read FRESH by id now, still this owner's durable rows by exactly the rules of
        ``load_durable_for_hop`` (``recall_every_turn`` selects from a cached index and re-verifies its few picks here, so a
        row superseded, retired or deleted since the index was built never enters). A failed read RAISES: the caller fails
        closed."""
        if is_guest_memory_user(user_id) or not ids:
            return []
        self._require(user_id, "user_id is required")
        return await self._run_sync(self._durable_rows_sync, user_id, [str(i) for i in ids])

    def _durable_rows_sync(self, user_id: str, ids: Optional[list[str]] = None) -> list[MemoryRef]:
        now = datetime.datetime.now(datetime.timezone.utc)
        uid = str(user_id).strip().lower()
        out: list[MemoryRef] = []
        rows = (self._visible_rows(user_id, now) if ids is None else
                self._filter_visible(self._collection().get(ids=ids, include=["documents", "metadatas"]), user_id, now))
        for ref in rows:
            md = ref.metadata or {}
            if str(md.get("status") or "approved").strip().lower() != "approved":
                continue
            if str(md.get("user_id") or md.get("wing") or "").strip().lower() != uid:
                continue
            if str(md.get("memory_type") or "").lower() in _DECAYING_TYPES:
                continue
            if _own_words.is_pasted_row(md) or _own_words.instruction_shaped(ref.text or ""):
                continue
            try:
                # the owner's words (``user_stated``+) OR a model's paraphrase the owner's OWN turn supports
                # (``user_stated_derived``, e.g. "User walks their kelpie Juniper ... at 6am." from "I walk OUR kelpie ...":
                # the digest does not promote a paraphrase that changes a word, so it stays rank 3 - and was dropped here,
                # which is why the 6am walk never reached the hop: S9b 2026-10-09 rows=3 facts=0). The hop only SHAPES advice;
                # nothing here overrides anything, so the authority wall (who may supersede whom) is untouched. An unverified
                # speaker (2) and every model-only class (<2) stay out.
                if _auth.row_rank(md, ref.text) < _auth.DERIVED_RANK:
                    continue
            except Exception:  # noqa: BLE001 - an unclassifiable row is not provably the owner's
                continue
            out.append(ref)
        out.sort(key=lambda r: float((r.metadata or {}).get("added_ts") or 0.0), reverse=True)
        return out

    async def load_recent_for_prompt(
        self, user_id: str, *, window_s: float, limit: int, emotional_first: bool = False
    ) -> list[MemoryRef]:
        """Rows captured in the last ``window_s`` seconds, newest first (at most
        ``limit``; ``emotional_first`` orders emotional rows ahead before the
        cut) — the recency read under the for-prompt continuity mode.

        The ranked ``load_for_prompt`` orders by confidence × decay + access
        hotness, so for a heavy user a memory captured yesterday can sit past any
        fixed prefix of it; this read selects by recency directly. Read-only: no
        access ticks (a recency read is not evidence the row was useful).
        """
        if is_guest_memory_user(user_id):
            return []
        self._require(user_id, "user_id is required")
        try:
            return await self._run_sync(
                self._recent_read, user_id, window_s, limit, emotional_first
            )
        except Exception as exc:
            logger.warning("memory_service: load_recent_for_prompt failed user=%s: %s",
                           user_id, exc)
            return []

    async def search(
        self,
        query: str,
        *,
        user_id: str,
        limit: int = 10,
        timeout_s: float = 2.0,
        as_of: Any = None,
        history: Optional[bool] = None,
        strict: bool = False,
    ) -> list[MemoryRef]:
        """Semantic recall of this user's current facts.

        ``as_of`` (epoch seconds, ISO-8601 or datetime) answers "what was true then": the rows whose half-open
        validity interval ``[valid_from, end)`` contains the instant, ``superseded`` rows included (a row that was
        replaced is history, not gone). ``history``: ``None`` = automatic - when the QUESTION asks how things used
        to be ("where did I live before?", ``memory_temporal.is_history_question``) the facts that were replaced
        are added, each labelled "Before that (...)" so it cannot be read as current; ``False`` = never (the write
        path's own lookups); ``True`` = always. A plain question never sees history. ``strict``: a failed or timed-out search RAISES
        instead of returning ``[]`` (a forget must never read "nothing served" from a search that did not happen, #3115); every
        other caller keeps the swallowing default."""
        if is_guest_memory_user(user_id):
            return []
        self._require(user_id, "user_id is required")
        if not query or not query.strip():
            return []
        as_of_ts: Optional[float] = None
        if as_of is not None:
            try:
                as_of_ts = _temporal.to_epoch(as_of)
            except ValueError as exc:     # a read must never quietly answer "now" for a time it could not read
                raise MemoryServiceError(str(exc)) from exc
        t0 = time.monotonic()
        # Increment 2b: resolve the relationship-graph neighbourhood for the
        # query's person on the async side (the graph fetch is async + needs the
        # DB; the blend is sync). Best-effort and gated: OFF ⇒ {} ⇒ no boost,
        # zero DB work, never crashes or slows a turn.
        depth_by_pid = await self._graph_depth_by_pid(query, user_id)
        try:
            with _PromptRead():
                rows = await asyncio.wait_for(
                    self._run_sync(
                        self._semantic_search, query, user_id, limit, depth_by_pid,
                        *(() if as_of_ts is None else (as_of_ts,)),
                    ),
                    timeout=timeout_s,
                )
        except asyncio.TimeoutError:
            logger.debug("memory_service: search timed out after %.1fs", timeout_s)
            if strict:
                raise
            return []
        except Exception as exc:
            logger.warning("memory_service: search failed user=%s: %s", user_id, exc)
            if strict:
                raise
            return []
        finally:
            if _METRICS_OK:
                memory_search_latency_ms.observe((time.monotonic() - t0) * 1000)

        if _METRICS_OK:
            memory_search_hit_count.observe(len(rows))
        ids = [r.id for r in rows]
        if as_of_ts is None and history is not False and limit > 1 and (
                history is True or _temporal.is_history_question(query)):
            rows = await self._with_history(rows, query, user_id, limit, timeout_s)
        if ids:
            # Pass query for unique_query_count tracking in dreaming memory
            self._schedule_tick(user_id, ids, query=query, name="memory_tick_access_search")
        return rows

    async def _with_history(self, rows: list[MemoryRef], query: str, user_id: str, limit: int,
                            timeout_s: float) -> list[MemoryRef]:
        """``rows`` plus the facts they replaced, labelled "Before that (...)": each placed right after its
        successor, the whole still within ``limit``. Best-effort: a failure leaves the plain answer."""
        try:
            old = await asyncio.wait_for(
                self.history(query, user_id=user_id, anchors=rows, limit=min(_temporal.HISTORY_MAX, limit - 1)),
                timeout=timeout_s)
        except Exception as exc:  # noqa: BLE001
            logger.debug("memory_service: history read failed user=%s: %s", user_id, type(exc).__name__)
            return rows
        if not old:
            return rows
        marked = [MemoryRef(id=o.id, text=_temporal.before_that(o.text, o.metadata), metadata=o.metadata,
                            score=o.score) for o in old]
        out = list(rows[: limit - len(marked)])
        for m in marked:
            at = next((i for i, r in enumerate(out) if r.id == str(m.metadata.get("superseded_by_id") or "")), None)
            out.insert(len(out) if at is None else at + 1, m)
        return out

    async def history(
        self,
        query: Optional[str] = None,
        *,
        user_id: str,
        entity_id: Optional[str] = None,
        anchors: Iterable[MemoryRef] = (),
        limit: int = _temporal.HISTORY_MAX,
    ) -> list[MemoryRef]:
        """The facts that WERE true and were replaced (``superseded`` rows, text untouched, ``metadata["history"]``
        True), most relevant first, for a question about how things used to be, or for one ``entity_id``.
        ``anchors`` are rows already retrieved: their predecessors (``supersedes_id`` chains) come first. A row that
        names an entity the person asked Zoe to forget is never returned. Read-only."""
        if is_guest_memory_user(user_id):
            return []
        self._require(user_id, "user_id is required")
        seeds = [str(a.metadata.get("supersedes_id")) for a in anchors if a.metadata.get("supersedes_id")]
        rows, chain = await self._run_sync(self._history_rows_sync, user_id, seeds)
        ranked = _temporal.rank_history(query or "", rows, anchor_ids=chain, entity_id=entity_id or "", limit=limit * 3)
        out: list[MemoryRef] = []
        for rid, text, meta in ranked:
            if await self._names_forgotten(user_id, text):
                continue
            out.append(MemoryRef(id=rid, text=text, metadata=dict(meta, history=True)))
            if len(out) >= limit:
                break
        return out

    async def _names_forgotten(self, user_id: str, text: str) -> bool:
        """Does ``text`` name something the person asked to forget (ledger or tombstone)? Fails CLOSED: history is
        optional, so an error hides the row rather than risk showing a forgotten name."""
        try:
            from memory_tombstones import matching_tombstone
            return bool(matching_tombstone(user_id, text) or await _forgotten.matches(user_id, text, strict=True))
        except Exception:  # noqa: BLE001
            return True

    def _history_rows_sync(self, user_id: str, seed_ids: list[str]) -> tuple[list[tuple[str, str, dict]], list[str]]:
        """The owner's ``superseded`` rows as ``(id, text, metadata)`` and the predecessor chain of ``seed_ids``."""
        col = self._collection()
        owner = dict()
        owner["$or"] = [dict(user_id=user_id), dict(wing=user_id)]
        where = dict()
        where["$and"] = [owner, dict(status="superseded")]
        got = col.get(where=where, include=["documents", "metadatas"])
        now = datetime.datetime.now(datetime.timezone.utc)
        rows: list[tuple[str, str, dict]] = []
        for rid, doc, meta in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
            md = dict(meta) if isinstance(meta, dict) else {}
            if md.get("expires_at") and _memory_expired(md.get("expires_at"), now):
                continue
            rows.append((rid, doc or "", md))
        by_id = {rid: md for rid, _t, md in rows}
        chain: list[str] = []
        frontier = list(seed_ids)
        for _ in range(_temporal.HISTORY_MAX):
            nxt = []
            for rid in frontier:
                if rid in by_id and rid not in chain:
                    chain.append(rid)
                    if by_id[rid].get("supersedes_id"):
                        nxt.append(str(by_id[rid]["supersedes_id"]))
            frontier = nxt
        return rows, chain

    # The WHOLE erase, first step to after the memory lock is released, runs inside ``user_erase_gate.erase_span``: every background
    # write scheduled for the member before it ends is dropped, even one scheduled between two inner erasers (decorator: no reindent).
    # The door's report is OUTSIDE that span (ZOE_OS_MEMORY=kernel only): the told forget names the member, and a record naming a
    # member whose erase is still running is dropped unsent (``os_shadow.record_door``: ``erasing``); sent after it, the kernel's
    # erase-stamp order writes nothing that names them (the ask's stamps predate the forget it has just been sent).
    @_memory_door.reporting
    @_erase_gate.whole_member_erase
    async def delete_user(self, user_id: str, *, acting: "memory_actor.Acting", actor: str, reason: str = "") -> int:
        """Right-to-be-forgotten. Returns number of rows removed. (The user's queued access ticks are dropped first.)

        A hard delete is the one removal that bypasses the ``status`` lifecycle, so it must not be
        silent. When rows match, a content-free ``delete_user`` INTENT row is written BEFORE anything
        is deleted (actor, reason, ``rows_targeted``, short id hashes — never text) and a
        ``delete_user_done`` row (same tombstone id, ``rows_removed``) AFTER ``_delete_ids`` succeeds,
        so "attempted" and "done" are distinguishable and a failed delete never leaves a false
        "removed" record. If the intent cannot be written nothing is deleted (fail closed). Both rows
        survive the purge of the user's own per-row trail (that trail carries text and is removed). A
        sweep that matches no rows writes nothing — it removes nothing. Documented in
        docs/knowledge/memory-loss-audit-2026-10-05.md."""
        memory_actor.check(acting)
        # a whole-member forget: made first, told afterwards (once the erase span has ended), naming WHOSE memory was erased - an
        # admin's erase of another member too. The kernel has just forgotten them, so it records nothing that names them
        _memory_door.tell_after(acting, owner=user_id)
        self._drop_pending_ticks(user_id=user_id)
        self._require(user_id, "user_id is required")
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "delete_user")
        try:    # the brain's own session history of this member's conversations is not reused either (forget_session; never raises)
            import forget_session
            await forget_session.rotate(user_id)          # the file is written on its writer thread, never on the event loop
        except Exception:  # noqa: BLE001
            pass
        # The durable erase WATERMARK before anything is erased (erase_watermark: memory_forgotten, no text): every transcript miner,
        # in this process or another, skips the member's turns at or before it. Fail closed: no mark, nothing erased (caller retries).
        track_state = _erase_watermark.commitments_on()     # the ONE flag read of this delete (no import): off = the marks exactly as before
        try:
            await _erase_watermark.record(user_id, actor=actor, **({"state": _erase_watermark.IN_PROGRESS} if track_state else {}))     # START mark (off: main's call)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: erase watermark not recorded ({type(exc).__name__})") from exc
        # The Zoe OS list shadow's kernel record (os_shadow.py): every list item proposed to it, in its events, receipts and driver. Fail
        # closed whenever shadow state exists; a no-op when no kernel was ever installed. Outside the lock (it queues behind adds in flight).
        try:
            import os_shadow
            await os_shadow.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: Zoe OS shadow erasure failed ({type(exc).__name__})") from exc
        # The pendant day review FIRST and OUTSIDE the memory lock (migration 0054): its erase takes the member's erase gate, which
        # waits for an approval already writing (that write needs this lock for its ingest - inside the lock it would deadlock) and
        # moves the generation so every later approval is dropped. The approved fact it may have written is then enumerated below.
        # Fail closed, like the exact words below: candidates hold quotes of what the pendant heard.
        try:
            import omi_day_review
            await omi_day_review.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: day-review erasure failed ({type(exc).__name__})") from exc
        # Conversation notes (migration 0074): summaries of what the member (and the guests they enrolled) talked about. Fail closed.
        try:
            import conversation_notes
            await conversation_notes.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: conversation-notes erasure failed ({type(exc).__name__})") from exc
        # What Zoe DERIVED about the member (portrait, user-model card, open loops, proactive candidates / deliveries / spoken lines,
        # pending offers: member_derived_forget). Fail closed. What they AUTHORED or the household shares is an owner decision.
        try:
            import member_derived_forget
            await member_derived_forget.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: derived-store erasure failed ({type(exc).__name__})") from exc
        # The superseded-value registry (migration 0080): which values the member corrected away. Fail closed; outside the memory lock
        # (it takes the member's erase gate, which a registry record holds through its commit).
        try:
            import memory_value_registry
            await memory_value_registry.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: value-registry erasure failed ({type(exc).__name__})") from exc
        # Household notifications (notifications_store): titles / messages written for the member. Same rule: fail closed. Outside the
        # memory lock: it takes the member's erase gate, which a notification create holds through its commit.
        try:
            import notifications_store
            await notifications_store.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: notification erasure failed ({type(exc).__name__})") from exc
        try:   # ambient room speech filed under the member (ambient_memory; its keyword index is a column of the row). Fail closed.
            import ambient_forget
            await ambient_forget.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: ambient memory erasure failed ({type(exc).__name__})") from exc
        try:   # reminder phone-delivery ledger (reminder_delivery.py: app_settings claim rows, ids only). Fail closed.
            import reminder_delivery
            await reminder_delivery.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: reminder delivery ledger erasure failed ({type(exc).__name__})") from exc
        try:   # the RETIRED per-child home levels file (home-levels.json: member ids + a level), removed whole. Fail closed.
            import home_devices
            await home_devices.forget_retired_levels(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: home level erasure failed ({type(exc).__name__})") from exc
        try:   # routines (alembic 0081, routines_store.py): the member's checklists, their steps, day copies and lines. Fail closed;
            import routines_store   # outside the memory lock: it takes the member's erase gate.

            await routines_store.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: routines erasure failed ({type(exc).__name__})") from exc
        # The feed spine (migration 0078) and the calendar store (0052): connected accounts + their secrets and sync runs, the member's
        # own email addresses / phone numbers, their calendars and synced events. Fail closed; outside the lock (each takes the erase gate).
        try:
            import calendar_forget
            import connected_accounts
            import member_identities
            await connected_accounts.forget_user(user_id)
            await member_identities.forget_user(user_id)
            await calendar_forget.forget_user(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: account / calendar erasure failed ({type(exc).__name__})") from exc
        async def _gate_erasers_after_lock():
            """reply_ledger / commitments / omi_recordings, each on its own; returns the pendant erase's failure (never raises)."""
            try:
                import reply_ledger     # ... the persisted per-reply rows (migration 0044)
                await reply_ledger.forget_user(user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory_service: reply ledger not erased for a deleted user (%s)", type(exc).__name__)
            try:
                import commitments      # ... and the promises Zoe made to them
                await commitments.forget_user(user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory_service: commitments not erased for a deleted user (%s)", type(exc).__name__)
            try:   # ... and their pendant recordings (migration 0045) and learned voices: audio, transcript, times, biometrics. FAIL CLOSED:
                import omi_recordings   # a pendant erase that left anything behind must not read as "forgotten" (the caller retries)
                await omi_recordings.forget_user(user_id)
            except Exception as exc:  # noqa: BLE001
                return exc
            return None


        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                # The owner's verbatim turns (exact_words) go with the rows: a right-to-be-forgotten leaves no copy of the words.
                # FIRST, and fail closed: if they cannot be erased nothing else is touched (no "done" audit row, no success), so the
                # caller retries the whole delete - a store blip must never read as "forgotten" while the words stay readable.
                try:
                    import exact_words
                    await exact_words.delete_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: exact-turn erasure failed ({type(exc).__name__})") from exc
                # ... and the night mind's observations (quotes of the same words), threads and run counts - same rule, fail closed
                try:
                    import night_mind
                    await night_mind.delete_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: night-mind erasure failed ({type(exc).__name__})") from exc
                # ... and the now card (quotes of the same words, by key) - same rule, fail closed
                try:
                    import now_card
                    await now_card.forget_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: now-card erasure failed ({type(exc).__name__})") from exc
                # ... and the struggle detector's rows (summaries of the same words) - same rule, fail closed
                try:
                    import struggle_detector
                    await struggle_detector.delete_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: struggle-row erasure failed ({type(exc).__name__})") from exc
                # ... and the local utterance-text logs (router shadow log, intent misses, voice STT). Untagged lines carry no user id,
                # so their TEXT layer goes household-wide (hash-only rows hold no words and stay); with ZOE_TEXT_LOG_OWNER_TAG on, lines
                # tagged with this member go whole and other people's tagged lines stay. Same rule: fail closed.
                try:
                    import local_text_logs
                    await asyncio.to_thread(local_text_logs.erase_all_text, user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: local text-log erasure failed ({type(exc).__name__})") from exc
                # The member's mutes and thread classes (restraint.py): topic stems and class labels, no words, but a
                # right-to-be-forgotten leaves nothing of the person. Best-effort: a store without migration 0040 has none.
                try:
                    import restraint
                    await restraint.erase_user(user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_service: restraint rows not erased for a deleted user (%s)", type(exc).__name__)
                # The member's proactive outcome edges (proactive/outcome_edges.py, migration 0069): item ids + outcomes, no
                # words, but nothing of the person stays. Erased whatever ZOE_OUTCOME_EDGES says; best-effort like restraint.
                try:
                    import proactive.outcome_edges as outcome_edges
                    await outcome_edges.erase_user(user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_service: outcome edges not erased for a deleted user (%s)", type(exc).__name__)
                # The in-process per-turn text (exact-words mark, retirement notes, the voice-session bridge's held exchanges): verbatim
                # words that would otherwise survive a member-wide forget and be bridged into the next session. Never raises.
                try:
                    import correction_marker
                    correction_marker.forget_user(user_id, reason="delete_user")   # pending-correction markers: ids only, never raises
                    import forget_redact
                    forget_redact.clear_turn_caches(user_id)
                    # ZOE_PREFIX_PREWARM_MEMBERS (the brain prefix roster): ONE flag read plus an in-process state (the roster warmed slot 0
                    # and the flag was turned off since). Known clear = nothing more here; unknown (just after boot) = one marker check on a thread.
                    if await forget_redact.roster_forget_due():
                        await forget_redact.persist_roster_forget(user_id)   # tombstone on disk before delete_user returns (off the loop)
                except Exception:  # noqa: BLE001
                    logger.warning("memory_service: in-process turn caches not cleared for a deleted user")
                try:   # ... and the in-process correction memory (value_correction._REMEMBERED: names + values for 6 h). Never raises.
                    import value_correction
                    value_correction.forget_user(user_id)
                    import correction_apply
                    correction_apply.clear_pending(user_id)     # ... and the corrections kept for a digest still in flight
                except Exception:  # noqa: BLE001
                    logger.warning("memory_service: in-process correction memory not cleared for a deleted user")
                try:   # ... and their home commands still waiting and endings not yet told (home_keep_trying, in memory).
                    if _typed_env.flag("ZOE_HOME_KEEP_TRYING"):
                        import home_keep_trying
                        home_keep_trying.forget_user(user_id)
                except Exception:  # noqa: BLE001
                    logger.warning("memory_service: waiting home commands not cleared for a deleted user")
                try:   # ... and the topic forget's in-process resume state (forget_topic._RESUME: row ids only). Never raises.
                    import forget_topic
                    forget_topic.forget_user(user_id)
                except Exception:  # noqa: BLE001
                    logger.warning("memory_service: topic-forget resume state not cleared for a deleted user")
                # The wake-warm speaker memo (panel -> member id + time): a cache-shaping guess, no words. Gone with the member. In the SAME
                # worker-thread hop, the persisted wake-warm memo's row (warm_memo: prompt size + card version + a line digest, no words) goes
                # too, WHATEVER ZOE_PREFIX_PREWARM_MEMBERS says (a file a flag-on run left is still theirs; the owner's forget rules,
                # 2026-12-16): no flag read, no extra hop, nothing on the loop. No file = one failed open on the worker thread.
                try:
                    def _wake_memos() -> None:
                        import warm_memo   # imported here, on the worker thread: nothing imports on the loop (flag off included)
                        import warm_speaker

                        warm_memo.forget_user(user_id)   # never raises
                        warm_speaker.forget_user(user_id)

                    await asyncio.to_thread(_wake_memos)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_service: warm-speaker memo not erased for a deleted user (%s)", type(exc).__name__)
                # The carried verified speaker (in memory, seconds-long ttl): dropped too, so no window turn starts on its row.
                try:
                    import carried_speaker
                    carried_speaker.forget_user(user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_service: carried speaker not dropped for a deleted user (%s)", type(exc).__name__)
                try:    # instrument (counts only, read-only): the member's corrections still held in process (0 since #2487)
                    import value_correction
                    value_correction.log_held_after_forget("member", user_id)
                except Exception:  # noqa: BLE001
                    pass
                # The presence-fusion store (presence_fusion.py: which signals saw the member, when and in which room). In memory, no words.
                try:
                    import presence_fusion
                    presence_fusion.forget_user(user_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_service: presence observations not erased for a deleted user (%s)", type(exc).__name__)
                needles: list[str] = []
                try:
                    ids = await self._run_sync(self._list_ids_for_user, user_id)
                    if ids and physical_erase_enabled():
                        # heads of the texts about to be erased, held in memory only, to PROVE them gone afterwards
                        needles = _needles_for_texts(await self._run_sync(self._texts_for_ids_sync, ids))
                    if ids:
                        tomb_id = _delete_tombstone_id(user_id, ids)
                        await self._run_sync(
                            self._append_audit_sync,
                            tomb_id, user_id, actor, "delete_user",
                            _delete_tombstone_body(ids), None,
                            reason or "hard delete (right-to-be-forgotten / synthetic sweep)",
                        )
                        await self._run_sync(self._delete_ids, ids)
                        await self._run_sync(
                            self._append_audit_sync,
                            tomb_id, user_id, actor, "delete_user_done",
                            {"rows_removed": len(ids)}, None, "",
                        )
                    audit_removed = await self._run_sync(self._delete_audit_for_user_sync, user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: {exc}") from exc
                # The API delete left the text on disk (free pages, FTS5 index, write-ahead log, orphan HNSW
                # dirs): erase it physically and verify. Best-effort — the rows ARE gone either way.
                if ids or audit_removed:
                    self.last_erase_report = await self._physical_erase(needles)
                # Purge this user's idempotency-cache entries so re-teaching a
                # previously known fact after a forget isn't dropped as a
                # duplicate for the rest of the process lifetime.
                self._recent_auto.pop(user_id, None)
                stale_keys = self._seen_keys_by_user.pop(user_id, None)
                if stale_keys:
                    for key in stale_keys:
                        self._seen_keys.discard(key)
                _invalidate_agent_user_facts_cache(user_id)
                try:   # BM5: the in-process "what my last reply stood on" ledger and off-the-record marks go with the user
                    import memory_provenance
                    memory_provenance.reset(user_id)
                except Exception:  # noqa: BLE001
                    pass
                try:   # ... and their alarms (migration 0063): the labels are their words. Fail closed, like the night mind.
                    import alarms
                    await alarms.forget_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: alarm erasure failed ({type(exc).__name__})") from exc
                try:   # ... and their speaking register (migration 0066): liked topics are their words. Fail closed.
                    import member_register
                    await member_register.forget_user(user_id)
                except Exception as exc:
                    raise MemoryServiceError(f"delete_user failed: register erasure failed ({type(exc).__name__})") from exc
                try:   # ... and their contact model (migration 0053): synced cards, links, reviews, fields, learned voiceprints
                    import contacts_store
                    await contacts_store.forget_user(user_id)
                except Exception:  # noqa: BLE001 - logged at ERROR inside; the palace rows ARE gone either way
                    pass
        finally:
            # AFTER the memory lock is released (LOCK ORDER, see erase_rows): these three take the member's erase gate, so they
            # cannot run inside it. They run in a ``finally``: an in-lock step that raised (alarms, the register...) must not skip
            # them - a member delete is the strongest forget and must not depend on the caller retrying. Each is guarded on its own;
            # the in-lock error (if any) still propagates afterwards, so the delete still reports failure.
            pendant_failure = await _gate_erasers_after_lock()
            try:   # pending-correction markers again, AFTER every store went: one set while the delete ran must not outlive it
                import correction_marker
                correction_marker.forget_user(user_id, reason="delete_user")
            except Exception as exc:  # noqa: BLE001 - never replaces the delete's own result
                logger.warning("PENDING_CORRECTION clear_failed reason=delete_user user=%s err=%s", user_id, type(exc).__name__)
        if pendant_failure is not None:   # the pendant erase fails CLOSED (reached only when nothing in the lock raised)
            raise MemoryServiceError(f"delete_user failed: pendant erasure failed ({type(pendant_failure).__name__})") from pendant_failure
        try:   # ... and the watermark moved to the END of the erase: a turn said while it ran is not mined either. Fail closed: a
            await _erase_watermark.record(user_id, actor=actor, **({"state": _erase_watermark.DONE} if track_state else {}))     # failure is not "forgotten" (the start mark still holds; retry)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: final erase watermark not recorded ({type(exc).__name__})") from exc
        # LAST, once every eraser above has confirmed: what an earlier forget of theirs left parked for erase (the Zoe OS shadow's
        # pending-erases.json, ids only) is dropped - this delete erased every row and word those ids name. Never earlier: a delete
        # that fails part-way (or a process that dies) must leave the parked plan for the replay or the retried delete to finish.
        # Fail closed (the delete is retried; everything above is idempotent). No disk and no thread with no shadow state directory.
        try:
            import os_shadow
            await os_shadow.drop_parked_erases(user_id)
        except Exception as exc:
            raise MemoryServiceError(f"delete_user failed: parked erases not dropped ({type(exc).__name__})") from exc
        return len(ids)

    async def list_by_status(
        self,
        *,
        user_id: str,
        status: str = "pending",
        limit: int = 100,
        offset: int = 0,
        strict: bool = False,
        include_expired: bool = False,
    ) -> list[MemoryRef]:
        """List rows for a user by status, newest first. A store failure is logged and reads as an empty list - unless
        ``strict``: then it RAISES (``MemoryServiceError``). A forget that decides WHAT to erase from this listing must pass
        ``strict=True``: "could not look" must never read as "nothing there".

        ``include_expired``: rows whose ``expires_at`` has passed are left out of every read by default. A caller that lists
        RETIRED rows to say why each was retired (the memories page's "Let go" list) asks for them; nothing that serves live
        memory does."""
        self._require(user_id, "user_id is required")
        try:
            rows = await self._run_sync(self._list_by_status_sync, user_id, status, include_expired)
        except Exception as exc:
            logger.warning("memory_service: list_by_status failed: %s", exc)
            if strict:
                raise MemoryServiceError(f"list_by_status failed: {type(exc).__name__}") from exc
            return []
        return rows[offset: offset + limit]

    async def list_all_by_status_strict(self, *, user_id: str, status: str,
                                        include_expired: bool = False) -> list[MemoryRef]:
        """Every row of ``user_id`` in ``status`` (no page limit); a storage failure RAISES ``MemoryServiceError`` instead of
        reading as an empty list (``list_by_status`` swallows it). For callers that must not act on a partial or empty answer.
        ``include_expired``: also the rows whose ``expires_at`` has passed (hidden from every read, but still the member's words:
        a forget must reach them). Default False, unchanged for every other caller."""
        self._require(user_id, "user_id is required")
        try:
            return list(await self._run_sync(self._list_by_status_sync, user_id, status, include_expired))
        except Exception as exc:
            raise MemoryServiceError(f"list_all_by_status_strict failed: {exc}") from exc

    async def list_own_by_status_strict(self, *, user_id: str, status: str,
                                        include_expired: bool = False) -> list[MemoryRef]:
        """Every row whose stored ``user_id`` IS ``user_id``, in ``status`` (no page limit), in ONE store read. The owner is in the
        QUERY (``user_id`` equality, no ``wing`` branch): another member's row that sits in this member's wing is never read, not
        even to be filtered out after (``list_by_status`` reads ``user_id`` OR ``wing`` and leaves ownership to its callers). A row
        with a blank owner is not this member's here. A storage failure RAISES ``MemoryServiceError``. ``include_expired`` as
        ``list_all_by_status_strict``."""
        self._require(user_id, "user_id is required")
        try:
            return list(await self._run_sync(self._list_own_by_status_sync, user_id, status, include_expired))
        except Exception as exc:
            raise MemoryServiceError(f"list_own_by_status_strict failed: {type(exc).__name__}") from exc

    async def list_all_rows_strict(self, *, user_id: str, include_expired: bool = False) -> list[MemoryRef]:
        """Every row of ``user_id`` WHATEVER its status - a missing or unexpected status included (no page limit); a storage
        failure RAISES ``MemoryServiceError``. For a forget's history walk: a row of the member's with no status, or one no list
        names, is still the member's words and must be reachable. ``include_expired`` as ``list_all_by_status_strict``."""
        self._require(user_id, "user_id is required")
        try:
            return list(await self._run_sync(self._list_all_rows_sync, user_id, include_expired))
        except Exception as exc:
            raise MemoryServiceError(f"list_all_rows_strict failed: {exc}") from exc

    async def list_curated_strict(self, *, user_id: str, keep: Optional[Callable[[MemoryRef], bool]] = None) -> list[MemoryRef]:
        """The rows a curator added for ``user_id`` (``origin`` = curator), whatever their status or expiry; a storage failure RAISES
        ``MemoryServiceError``. The STORE filters by origin, so a member's other rows are never loaded. ``keep`` (pure) is run on each
        row in the same worker thread as the read, never on the event loop."""
        self._require(user_id, "user_id is required")
        try:
            return list(await self._run_sync(self._list_curated_sync, user_id, keep))
        except Exception as exc:
            raise MemoryServiceError(f"list_curated_strict failed: {type(exc).__name__}") from exc

    async def get_own_row_strict(self, row_id: str, *, user_id: str) -> Optional[MemoryRef]:
        """The row ``row_id`` only when it is ``user_id``'s by ``own_row_where``: its ``user_id`` IS ``user_id`` (exact), or its
        ``user_id`` is exactly ``""`` and its ``wing`` IS ``user_id`` (a blank owner falls back to wing, as ``_owns``); another
        member's row - its own non-empty ``user_id`` - is never returned, whatever wing it carries. Whatever its status
        or expiry; None when there is no such row of theirs. ONE store call with the id AND the owner filter together (Chroma
        intersects ``ids`` and ``where`` in the store), so another member's row with that id is never returned - neither its words
        nor its metadata - and no other row of the member's is loaded. A storage failure RAISES ``MemoryServiceError``."""
        self._require(user_id, "user_id is required")
        try:
            return await self._run_sync(self._get_own_row_sync, row_id, user_id)
        except Exception as exc:
            raise MemoryServiceError(f"get_own_row_strict failed: {exc}") from exc

    @staticmethod
    def stamp_owner_on_wing_only_rows_sync(col: Any, pairs: list) -> None:
        """The one-time owner backfill's ONLY write (``zoe_agent.backfill_owner_user_id``, run in a thread at start-up): for each
        ``(row id, owner)`` set ``user_id`` = that owner and nothing else. Chroma merges an update's metadata key by key, so the
        document, embedding, ``wing`` and every other key are left as they are. The caller picks the rows and the owner
        (``zoe_agent.owner_backfill_targets``: a blank ``user_id`` gets its wing; one differing from a known member id only by
        case or surrounding whitespace gets that id)."""
        if pairs:
            col.update(ids=[rid for rid, _w in pairs], metadatas=[{"user_id": w} for _r, w in pairs])

    async def sweep_soft_archive(
        self,
        *, acting: "memory_actor.Acting",
        user_id: str,
        actor: str = "decay_sweep",
        min_age_days: int = 30,
        score_threshold: float = 0.02,
    ) -> list[str]:
        """Soft-archive low-score approved memories."""
        memory_actor.check(acting)
        self._require(user_id, "user_id is required")
        approved = await self.list_by_status(
            user_id=user_id, status="approved", limit=10_000
        )
        if not approved:
            return []

        import math
        now = datetime.datetime.utcnow()
        HALF_LIFE_DAYS = 70.0
        LAMBDA = math.log(2) / HALF_LIFE_DAYS

        to_archive: list[str] = []
        for ref in approved:
            md = ref.metadata
            added_at = md.get("added_at") or ""
            try:
                dt = datetime.datetime.fromisoformat(added_at.replace("Z", ""))
                age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
            except Exception:
                continue
            if age_days < min_age_days:
                continue
            try:
                conf = float(md.get("confidence", 0.7) or 0.7)
            except (TypeError, ValueError):
                conf = 0.7
            try:
                access_count = int(md.get("access_count", 0) or 0)
            except (TypeError, ValueError):
                access_count = 0
            score = conf * math.exp(-LAMBDA * age_days) + 0.1 * math.log1p(access_count)
            if score < score_threshold:
                to_archive.append(ref.id)

        archived: list[str] = []
        for mid in to_archive:
            try:
                if await self.review(
                    mid,
                    decision="archive",
                    actor=actor,
                    note=f"soft-archive: score<{score_threshold}, age>={min_age_days}d",
                    acting=acting,
                ) is not None:       # None = refused (the authority wall: a row the user said)
                    archived.append(mid)
            except Exception as exc:
                logger.warning(
                    "memory_service: soft-archive failed id=%s: %s", mid, exc
                )
        if archived:
            logger.info(
                "memory_service: soft-archived %d rows user=%s",
                len(archived), user_id,
            )
        return archived

    async def get(self, mem_id: str, *, strict: bool = False) -> Optional[MemoryRef]:
        """Fetch a single row by id. A read failure is logged and answered None - unless ``strict``: then it RAISES
        (``MemoryServiceError``), and None means ONLY that the store holds no such row. For a caller that must tell "gone" from
        "could not look": the replay of a parked erase clears an id only on a definite not-found (``turn_forget.finish_parked``)."""
        try:
            row = await self._run_sync(self._get_sync, mem_id)
        except Exception as exc:
            logger.warning("memory_service: get failed id=%s: %s", mem_id, exc)
            if strict:
                raise MemoryServiceError(f"get failed: {type(exc).__name__}") from exc
            return None
        return row

    @_memory_door.reporting
    async def review(
        self,
        mem_id: str,
        *, acting: "memory_actor.Acting",
        decision: str,
        actor: str,
        edits: Optional[str] = None,
        note: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        source_excerpt: Optional[str] = None,
        session_id: Optional[str] = None,
        anchor_text: Optional[str] = None,
        turn_ref: Optional[str] = None,
        authority: Optional[str] = None,
        origin: Optional[str] = None,
        prompt_text: Optional[str] = None,
        speaker_verified: Optional[bool] = None,
        claim: Any = None,
        claim_siblings: Any = (),
        source_ref: Optional[Mapping[str, str]] = None,
        still_wanted: Optional[Callable[[MemoryRef], bool]] = None,
    ) -> Optional[MemoryRef]:
        """Approve / reject / edit a pending memory.

        ``still_wanted``: for a writer that chose this row earlier and awaited since. It is asked first and again under the member's write lock, with
        the row as it is NOW: anything but True, or a row that is gone, returns ``None`` and writes nothing. Sync, must not raise.

        ``source_ref`` (``edit`` only): an ``external_source`` writer's edit must RE-SUPPLY the pointer of the feed item the new
        text came from (``MemoryServiceError`` without it); the edited row's pointer is never carried forward, because only the
        writer knows which item said the NEW words. Refused for any other writer.

        ``claim`` / ``claim_siblings`` (``edit`` only): the claim row of the NEW fact, exactly as ``ingest`` takes it.

        Authority (``memory_authority``): an ``edit`` writes a NEW row stamped with the
        NEW writer's provenance - ``source`` / ``origin`` = this ``actor``, ``session_id`` =
        the ``session_id`` passed here (or none), ``turn_ref``, ``model`` - and never
        inherits the old row's source, session, turn or (for an inferred writer) excerpt.
        ``anchor_text`` is the user's own turn text the new fact was mined from (defaults
        to ``source_excerpt``). An automatic / model actor whose new text the user's turn
        does not support CANNOT edit, archive or reject an approved row that outranks it,
        nor approve a candidate raised against one: it gets ``None`` (callers already treat
        that as "supersede refused") and, for a contradicting edit, a ``disputed``
        candidate linked by ``contradicts_id`` is left behind. A person approving a
        candidate makes it ``user_confirmed`` and retires the row it disputed. ``actor ==``
        the row's owner (the account acting on its own rows) is ``user_confirmed``.

        ``source_excerpt`` (``edit`` only) is the evidence for the NEW text — a
        correcting utterance replaces the edited row's excerpt; omitted, the old
        excerpt is carried forward.

        ``metadata`` (``edit`` only) is extra event metadata for the NEW row —
        stored ``candidate_``-prefixed exactly like ``ingest(metadata=...)`` and
        winning over the value carried forward from the edited row (e.g. the
        turn digest's ``affect`` when an update supersedes a neutral fact).

        Returns None only when an AUTOMATIC actor (``MEMORY_OPT_OUT_SOURCES``)
        tries to ``edit`` an opted-out user's memory — the reconcile UPDATE
        path supersedes via this method instead of ``ingest``, so it must hit
        the same opt-out wall. Every such caller already treats None as
        "supersede failed" and falls through to ``ingest``, which drops.
        """
        memory_actor.check(acting)
        decision = decision.lower().strip()
        if decision not in {"approve", "reject", "archive", "edit"}:
            raise MemoryServiceError(
                f"decision must be approve|reject|archive|edit, got {decision!r}"
            )
        # The contacts door's stamps (only an approved ``edge:`` dispute changes a contact's relationship, so only ``approve``
        # has them; a reject / archive is a forget and touches nothing of the contacts area): ONE assignment, before anything
        # is awaited, and it is the member's OWN snapshot from the entry point (``acting.stamps``), never a fresh one: the
        # route awaits before it gets here, and a forget of the approver confirmed in between must not be outrun. With either
        # door off the stamper is a stand-in that answers None and nothing of the contacts area is imported or called.
        stamps_at = _memory_door.contacts_stamper(acting, decision).stamps_now()
        current = await self.get(mem_id)
        if current is None:
            if still_wanted is not None:
                return None
            raise MemoryServiceError(f"memory {mem_id} not found")
        if still_wanted is not None and still_wanted(current) is not True:      # before the authority wall, which can file a disputed copy
            return None
        user_id = current.metadata.get("user_id") or current.metadata.get("wing")
        self._require(user_id, "reviewed row is missing user_id metadata")
        _household = current.metadata.get("visibility") == "family"
        if decision in ("edit", "approve"):      # ZOE_OS_MEMORY=kernel and a member acting: asked first
            await _memory_door.ask(acting, _memory_door.CORRECT if decision == "edit" else _memory_door.APPROVE,
                                   owner=user_id, household=_household, row=mem_id)
        else:                                    # reject / archive: a forget, made first and told afterwards
            _memory_door.tell_after(acting, owner=user_id, household=_household, row=mem_id)
        if decision == "edit" and _is_unidentified(user_id):
            # an edit WRITES a new row: none for a guest-owned row (same wall as ingest); reject/archive still clear one
            self._bump(GUEST_DROP, actor)
            logger.info("GUEST_MEMORY_DISCARD writer=%s op=edit", actor)
            return None
        if decision == "edit" and edits:
            # defence in depth: an edit WRITES a new row, and words said off the record are never stored (ingest has the same wall)
            try:
                import memory_provenance as _mp

                if _mp.enabled() and (_mp.parse_off_record(edits) is not None or _mp.is_off_record(user_id, edits)):
                    self._bump("off_record", actor)
                    logger.info("OFF_RECORD user=%s blocked=edit source=%s", user_id, actor)
                    return None
            except Exception:  # noqa: BLE001
                pass
            # ... nor does a supersede mined from a turn the owner retracted ("forget that", turn_forget). The owner editing
            # their own row is not a capture and is never refused here.
            if actor != user_id:
                try:
                    import turn_forget
                    if turn_forget.blocks_write(user_id, source_excerpt or anchor_text or ""):
                        self._bump("turn_forgotten_drop", actor)
                        logger.info("memory_service: edit dropped — its turn was retracted (user=%s source=%s)",
                                    user_id, actor)
                        return None
                except Exception:  # noqa: BLE001
                    pass
            if actor != user_id and _kind_flips(edits, current.text or ""):
                # an edit that re-types the row's subject (a son edited into a cat) is never written by a writer (QA round 9
                # review); the owner's own edit is theirs to make
                self._bump("kind_flip", actor)
                logger.info("KIND_FLIP_REFUSED user=%s kept=%s op=edit source=%s", user_id, mem_id, actor)
                return None
        if (
            decision == "edit"
            and _opt_out_writer(actor, origin)
            and await _user_opted_out(user_id)
        ):
            self._bump("opt_out", actor)
            return None

        # The nightly digest's contradiction pass SUPERSEDES via review(edit): the edited
        # row's source/session_id carry forward, so a polluted name written here looked
        # like a regex/Telegram row. Same identity wall as ingest().
        if decision == "edit" and _identity_assertion_blocked(
            edits or "", user_id=user_id, source=actor
        ):
            self._bump("identity_drop", actor)
            await self._third_person_candidate(
                edits or "", user_id=user_id, source=actor,
                anchor_text=anchor_text if anchor_text is not None else source_excerpt,
                session_id=session_id,
            )
            return None

        # Forgotten ledger (P2.2): an edit WRITES a new row, so it hits the same wall as ingest - new text
        # naming an entity the user asked Zoe to forget is refused unless it is the person's own edit
        # (their account acting in the review UI, or an explicit re-teach writer).
        if decision == "edit" and edits and not (
                (actor == user_id and not origin)
                or _forgotten.is_explicit_reteach(origin or actor, user_id=user_id,
                                                  speaker_verified=speaker_verified)):
            try:
                if await _forgotten.matches(user_id, edits):
                    self._bump("forgotten_drop", actor)
                    logger.info("memory_service: edit refused — names a forgotten entity (ledger) "
                                "(user=%s actor=%s)", user_id, actor)
                    return None
            except Exception:
                pass  # fail-open

        # Consent gate: an edit may not turn a row into an affective record for a member who
        # has not consented (the edited row carries its memory_type forward).
        if decision == "edit" and _auth.is_affective(
                current.metadata.get("memory_type"), current.metadata) \
                and not await self._affect_allowed(user_id):
            self._bump("affect_drop", actor)
            return None
        # ... and an edit may not attach a FEELING (``metadata={"affect": ...}``, the turn
        # digest's update path) to an ordinary fact for a member who has not consented: the
        # same strip ``ingest`` applies - the fact stays, the feeling does not. A feeling the
        # superseded row already carried is not carried forward either.
        strip_affect = False
        if decision == "edit" and (
            _auth.carries_affect(metadata) or _auth.carries_affect(current.metadata)
        ) and not await self._affect_allowed(user_id):
            strip_affect = True
            metadata = {k: v for k, v in (metadata or {}).items()
                        if k not in _auth.AFFECT_KEYS and k not in _AFFECT_CANDIDATE_KEYS}
            logger.info("AFFECT_STRIPPED writer=%s", actor)

        # The authority wall (memory_authority): an inferred writer may not retire, rewrite
        # or contradict a row the USER said. ``edit`` text the user's own turn supports is
        # itself user_stated (resolved below) and passes.
        if decision == "edit" or source_ref is not None:   # the pointer rule, before anything is written
            try:
                _auth.check_source_ref(_auth.writer_class(origin or actor, user_id=user_id), source_ref)
            except ValueError as exc:
                raise MemoryServiceError(f"review refused: {exc}") from exc
        if await self._authority_refuses(
            current, decision=decision, actor=origin or actor, user_id=user_id, edits=edits,
            anchor_text=anchor_text if anchor_text is not None else source_excerpt,
            authority=authority, session_id=session_id, prompt_text=prompt_text,
            speaker_verified=speaker_verified, claim=claim, claim_siblings=claim_siblings, source_ref=source_ref,
        ):
            self._bump("authority_block", actor)
            return None

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            if _erase_gate.erased_since_scheduled(user_id):      # same rule as ingest: an erase since the work was scheduled wins
                _log_erase_drop(origin or actor)
                return None
            if decision == "edit" and actor != user_id:
                import turn_forget

                if turn_forget.blocks_write(user_id, source_excerpt or anchor_text or ""):    # its turn was retracted since the check above
                    self._bump("turn_forgotten_drop", actor)
                    return None
            live = await self._run_sync(self._get_sync, mem_id)
            if live is None:
                return None      # read before the lock, erased since (this process's erase holds this lock): never written back
            if still_wanted is not None:
                if still_wanted(live) is not True:
                    return None
                current = live
            phase = origin or actor or "review"

            async def _undo(created):      # a night pass's write raced an erase in the API process: exactly what it CREATED goes
                await self._undo_night_write(user_id, created, phase)
            if decision in {"approve", "reject", "archive"}:
                new_status = {
                    "approve": "approved",
                    "reject": "rejected",
                    "archive": "archived",
                }[decision]
                new_meta = dict(current.metadata)
                new_meta["status"] = new_status
                new_meta["reviewed_by"] = actor
                new_meta["reviewed_at"] = datetime.datetime.utcnow().isoformat() + "Z"
                new_meta.pop("challenged_by_turn", None)   # a person decided: the hold is over
                if decision == "archive":
                    # invalidate, never delete: the row is kept, with the instant it stopped being believed
                    new_meta.update(_temporal.archive_fields(
                        current.metadata, now=datetime.datetime.now(datetime.timezone.utc).timestamp()))
                if note:
                    new_meta["review_note"] = note[:1024]
                disputed = ""
                if decision == "approve" and not _auth.writer_is_inferred(
                        origin or actor, user_id=user_id):
                    # A person approving a row IS the user stating it: from here it is
                    # user_confirmed, and the row it was raised against is retired below.
                    if _auth.row_rank(current.metadata, current.text) < _auth.USER_RANK:
                        new_meta["authority"] = _auth.USER_CONFIRMED
                        new_meta["authority_class"] = _auth.USER_CONFIRMED
                        new_meta["authority_basis"] = "user_approved"
                    disputed = str(current.metadata.get("contradicts_id") or "")
                if disputed.startswith(_EDGE_REF):
                    # The candidate disputes a people-graph EDGE, not a memory row: approving
                    # it must change the structured relationship (person_extractor
                    # .apply_edge_dispute), or the candidate becomes an approved memory that
                    # contradicts the graph. If the edge cannot be changed the candidate stays
                    # disputed - nothing is approved.
                    new_edge = await self._apply_edge_dispute(user_id, current.metadata, disputed, acting=acting,
                                                                  stamps_at=stamps_at)
                    if new_edge is None:
                        self._bump("edge_dispute_unapplied", actor)
                        logger.warning("EDGE_DISPUTE_NOT_APPLIED user=%s", user_id)
                        return None
                    new_meta["edge_applied_id"] = new_edge
                    new_meta["supersedes_edge_id"] = disputed[len(_EDGE_REF):]
                    disputed = ""
                async def _write_decision() -> list:      # MODIFIES an existing row (update: never re-creates); creates nothing
                    await self._run_sync(self._update_row, mem_id, current.text, new_meta)
                    return []
                if await _erase_watermark.guarded_write(user_id, phase, _write_decision, _undo) is None:
                    return None
                await self._append_audit(
                    mem_id=mem_id,
                    user_id=user_id,
                    actor=actor,
                    action=decision,
                    before={"status": current.metadata.get("status"), "text": current.text},
                    after={"status": new_status, "text": current.text},
                    reason=note or "",
                )
                if disputed and await self._run_sync(
                    self._supersede_by_sync, user_id, disputed, mem_id
                ):
                    await self._append_audit(
                        mem_id=disputed, user_id=user_id, actor=actor, action="supersede",
                        before={"status": "approved"},
                        after={"status": "superseded", "superseded_by_id": mem_id},
                        reason="user approved the candidate that disputed it",
                    )
                    _invalidate_agent_user_facts_cache(user_id)
                return MemoryRef(id=mem_id, text=current.text, metadata=new_meta)

            # decision == "edit"
            new_text = (edits or current.text).strip()
            if not new_text:
                raise MemoryServiceError("edit decision requires non-empty edits")
            scrubbed, reject = await scrub_pii_async(new_text, contact=False)
            if reject:
                raise MemoryServiceError(f"edit rejected by PII scrubber: {reject}")
            current_scope = current.metadata.get("scope")
            # The NEW row is the NEW writer's: its source / session / turn / excerpt are
            # this edit's, never the superseded row's (the carried-forward label made a
            # digest rewrite look like a regex write - see memory_authority).
            writer = origin or actor
            edit_res = _auth.resolve_write(
                writer, scrubbed,
                anchor_text=anchor_text if anchor_text is not None else source_excerpt,
                claimed=authority, user_id=user_id, prompt_text=prompt_text,
                speaker_verified=speaker_verified, claim=claim, claim_siblings=claim_siblings,
            )
            _auth.note_structural(edit_res, lane=writer, user_id=user_id)
            edit_source = writer if _auth.is_known_writer(writer) else "review_ui"
            carried_excerpt = (
                None if edit_res.rank < _auth.USER_RANK
                else current.metadata.get("source_excerpt")
            )
            # ZMB A3: the edited row is the NEW writer's, so it says which turn and which words it came from
            edit_excerpt, edit_turn_id = _auth.turn_evidence(
                writer, edit_res, scrubbed, user_id=user_id,
                anchor_text=anchor_text if anchor_text is not None else source_excerpt,
                source_excerpt=source_excerpt, teach=False,
                # a turn reference names the turn of a model reading of a USER turn only; the person editing in the
                # review UI is not a turn (and a stamped edit must not look like one)
                user_turn_id=turn_ref if edit_res.cls in (_auth.USER_STATED_DERIVED, _auth.USER_UNVERIFIED) else None)
            new_meta = self._build_metadata(
                validity_span=self._validity_span(edit_res, source_excerpt, scrubbed),
                user_id=user_id,
                source=edit_source,
                session_id=session_id,
                user_turn_id=edit_turn_id,
                memory_type=current.metadata.get("memory_type", "fact"),
                confidence=float(current.metadata.get("confidence", 0.7)),
                status="approved",
                tags=self._unpack_tags(current.metadata.get("tags", "")),
                entity_type=current.metadata.get("entity_type"),
                entity_id=current.metadata.get("entity_id"),
                expires_at=current.metadata.get("expires_at"),
                source_excerpt=(edit_excerpt if edit_excerpt else carried_excerpt),
                scope=current_scope,
                extra_metadata=metadata,
                idem_key=self._idempotency_key(
                    user_id,
                    mem_id,
                    scrubbed,
                    memory_type=current.metadata.get("memory_type", "fact"),
                    scope=current_scope,
                    entity_type=current.metadata.get("entity_type"),
                    entity_id=current.metadata.get("entity_id"),
                ),
                text=scrubbed,
            )
            # _build_metadata only knows the first-class params above; carry
            # forward any remaining provenance/event metadata (candidate_*
            # extras, event_id, evidence_refs, relationships, supersedes,
            # retention_policy, etc.) from the row being edited so an edit
            # doesn't silently drop it.
            _EDIT_CARRY_FORWARD_SKIP = {
                "user_id", "wing", "room", "visibility", "memory_type", "confidence",
                "source", "status", "added_by", "added_at", "added_ts", "last_accessed",
                "access_count", "embedding_model_version", "idempotency_key", "tags",
                "concept_tags", "related_ids", "unique_query_count", "consolidation_count",
                "session_id", "user_turn_id", "entity_type", "entity_id", "expires_at",
                "source_excerpt", "scope", "supersedes_id", "reviewed_by", "reviewed_at",
                "review_note", "superseded_by_id", "_query_hashes",
                # validity interval: the NEW row's own (written by _build_metadata)
                *_temporal.KEYS,
                # importance is a computed function of the row's TEXT (like
                # memory_type/confidence above), so it must be recomputed for the
                # edited text by _build_metadata — never carried forward, or an
                # edit from a high-stakes fact to ordinary text would keep a stale
                # 0.9 boost.
                "importance",
                # the curated attribution belongs to the writer of the NEW row (a curator edit stamps its own); the category
                # and sensitivity are carried (privacy, not authorship)
                *CURATED_ATTRIBUTION_KEYS,
            } | _auth.PROVENANCE_KEYS
            for key, value in current.metadata.items():
                if key in _EDIT_CARRY_FORWARD_SKIP or key in new_meta:
                    continue
                if strip_affect and key in _AFFECT_CANDIDATE_KEYS:
                    continue
                new_meta[key] = value
            for k in _auth.SOURCE_REF_KEYS:   # from ``source_ref`` only (caller metadata cannot plant a pointer)
                new_meta.pop(k, None)
            new_meta.update(_auth.provenance(writer, edit_res, turn_ref=turn_ref, source_ref=source_ref))
            _stamp_claim(new_meta, claim)
            new_id = _memory_id(user_id, scrubbed, new_meta)
            new_meta["supersedes_id"] = mem_id
            new_meta["reviewed_by"] = actor
            new_meta["reviewed_at"] = new_meta["added_at"]
            if note:
                new_meta["review_note"] = note[:1024]
            # Said-later-wins (``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` on): an edit made from a statement the person said BEFORE the row
            # it would retire (a late-finishing older turn digest) retires nothing and writes nothing ...unless the edit's
            # authority STRICTLY outranks the row: "said later wins" sits below authority (the nightly digest relies on that for a
            # user statement over a later inference), so an earlier but higher-standing statement still edits.
            # Only an edit that CARRIES a said time can be earlier (without one the new row is dated now): such an edit makes
            # ONE flag read, and the order test runs only with the flag on. Off = main's edit. An edit with no said time (every
            # flag-off turn digest) reads nothing, so a turn keeps its one read.
            if (new_id != mem_id
                    and _temporal.SAID_AT in new_meta
                    and _typed_env.flag("ZOE_MEMORY_IMPLICIT_SUPERSEDE")
                    and _temporal.said_before(new_meta, current.metadata)
                    and not _auth.row_power(new_meta, scrubbed) > _auth.row_rank(current.metadata, current.text)
                    and not _temporal.same_turn(new_meta, current.metadata)):     # same-turn enrichment (a regex row of this turn)
                logger.info("SUPERSEDE_ORDER_REFUSED user=%s kept=%s op=review_edit", user_id, mem_id)
                return None
            # Write the NEW row FIRST, then mark the old one superseded — the same
            # safe order expert_dispatch._maybe_supersede uses. "superseded" is in
            # _BLOCKED_READ_STATUSES (instantly invisible on read); marking the old
            # row first and then failing the new write would make the fact vanish.
            async def _write_edit() -> list:     # CREATES new_id (when it is a new row); only MODIFIES the superseded one
                created = []
                if new_id != mem_id and await self._run_sync(self._get_sync, new_id) is None:
                    await self._run_sync(self._write_row, new_id, scrubbed, new_meta)
                    created.append(new_id)
                else:                        # an in-place rewrite (or an existing row): update, never re-create
                    await self._run_sync(self._update_row, new_id, scrubbed, new_meta)
                # Guard new_id != mem_id: an edit whose text+durable identity hash to the
                # same mem_id just overwrote the row in place, so there is no distinct old
                # row to retire — superseding it would hide the only surviving copy.
                if new_id != mem_id:
                    old_meta = dict(current.metadata)
                    old_meta["status"] = "superseded"
                    old_meta["superseded_by_id"] = new_id
                    old_meta.update(_temporal.retire_fields(
                        old_meta, new_meta, now=datetime.datetime.now(datetime.timezone.utc).timestamp()))
                    await self._run_sync(
                        self._update_row, mem_id, current.text, old_meta
                    )
                return created
            if await _erase_watermark.guarded_write(user_id, phase, _write_edit, _undo) is None:
                return None
            await self._append_audit(
                mem_id=new_id,
                user_id=user_id,
                actor=actor,
                action="edit",
                before={"id": mem_id, "text": current.text},
                after={"id": new_id, "text": scrubbed},
                reason=note or "",
            )
        if new_id != mem_id:
            # A corrected fact closes the open loops resting on what it corrected away
            # (ZOE_LOOP_LIFECYCLE; no I/O when off; never raises). Outside the lock.
            from open_loop_lifecycle import resolve_for_supersede

            await resolve_for_supersede(user_id, [(current.text, scrubbed)], ended=False,
                                        source=f"edit:{actor}")
        return MemoryRef(id=new_id, text=scrubbed, metadata=new_meta)

    @_memory_door.reporting
    async def supersede_by(
        self, user_id: str, old_id: str, new_id: str, *, acting: "memory_actor.Acting", actor: str, note: str = "",
    ) -> bool:
        """Retire ``old_id`` in favour of an EXISTING row ``new_id`` (metadata-only).

        The implicit-supersede path (``memory_supersede``): unlike ``review(edit)`` it
        writes no new text, because the successor was already stored by the turn. Under
        the per-user lock it re-reads both rows and acts only when both belong to
        ``user_id``, differ, and ``old_id`` is still ``approved`` (idempotent and
        race-safe). Old row: ``status=superseded``, ``superseded_by_id``, ``invalid_at``
        (epoch seconds). New row: ``supersedes_id`` (first link wins) and ``valid_from``.
        ``col.update`` without documents keeps both embeddings. Never raises.
        """
        memory_actor.check(acting)
        if _memory_door.on(acting):      # (door on only) the row being replaced says whether the house shares it
            _old = await self.get(old_id)
            await _memory_door.ask(acting, _memory_door.CORRECT, owner=user_id, row=old_id,
                                   household=bool(_old and _old.metadata.get("visibility") == "family"))
        if not user_id or not old_id or not new_id or old_id == new_id:
            return False
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                done = await self._run_sync(self._supersede_by_sync, user_id, old_id, new_id)
        except Exception as exc:
            logger.warning("memory_service: supersede_by failed id=%s: %s", old_id,
                           type(exc).__name__)
            return False
        if done:
            await self._append_audit(
                mem_id=old_id, user_id=user_id, actor=actor, action="supersede",
                before={"status": "approved"},
                after={"status": "superseded", "superseded_by_id": new_id},
                reason=note,
            )
            _invalidate_agent_user_facts_cache(user_id)
        return bool(done)

    def _supersede_by_sync(self, user_id: str, old_id: str, new_id: str) -> bool:
        col = self._collection()
        got = col.get(ids=[old_id, new_id], include=["metadatas", "documents"])
        ids_ = got.get("ids") or []
        metas = {i: dict(m or {}) for i, m in zip(ids_, got.get("metadatas") or [])}
        docs = {i: d or "" for i, d in zip(ids_, got.get("documents") or [])}
        old_m, new_m = metas.get(old_id), metas.get(new_id)
        if old_m is None or new_m is None:
            return False
        if any(str(m.get("user_id") or m.get("wing") or "") != user_id for m in (old_m, new_m)):
            return False
        if str(old_m.get("status") or "") != "approved":
            return False
        if _kind_flips(docs.get(new_id, ""), docs.get(old_id, "")):
            logger.info("KIND_FLIP_REFUSED user=%s kept=%s op=supersede_by", user_id, old_id)
            return False            # a successor that re-types the old row's subject never retires it
        # Time: a statement the person made BEFORE the old row's never retires it, however late it arrived (a pendant
        # recording approved days later, a restore, an import). Ordered by when each was said (``said_time``). Two
        # exceptions, as in ``review(edit)``: a successor that STRICTLY outranks the row (authority stays above time: a later
        # inference never shields itself from the member's words), and two rows of the same user turn (``memory_temporal.same_turn``: the
        # regex row of a turn arrives after the turn's stamped time, but was not said after it).
        # Behind ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` (off = main's supersede_by, which has no time veto). Only a successor that
        # CARRIES a said time can be earlier than the row (an unstamped one is dated by its arrival, now): such a call makes ONE
        # flag read, and the order test runs only with the flag on. A flag-off turn stamps nothing, so its supersedes read nothing.
        if (_temporal.SAID_AT in new_m
                and _typed_env.flag("ZOE_MEMORY_IMPLICIT_SUPERSEDE")
                and _temporal.said_before(new_m, old_m)
                and not _auth.row_power(new_m, docs.get(new_id, "")) > _auth.row_rank(old_m, docs.get(old_id, ""))
                and not _temporal.same_turn(new_m, old_m)):
            logger.info("SUPERSEDE_ORDER_REFUSED user=%s kept=%s op=supersede_by", user_id, old_id)
            return False
        # Authority: an INFERRED successor can never retire a row the user said. (The
        # implicit-supersede passes pick pairs by topic; they have no user turn in hand
        # when they run nightly, so the rows' own authority decides.)
        if _auth.active():
            new_power = _auth.row_power(new_m, docs.get(new_id, ""))
            # ...and an INFERRED successor no user words support has no standing over any row (has_standing)
            if (not _auth.may_override(new_power, _auth.row_class(old_m, docs.get(old_id, "")))
                    or not _auth.has_standing(new_power, str(new_m.get("authority_basis") or ""))):
                _auth.log_blocked(str(new_m.get("origin") or new_m.get("source") or ""),
                                  _auth.kind_of(docs.get(old_id, "")), user_id=user_id,
                                  action="supersede")
                if _auth.enabled():
                    return False
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        new_m.setdefault("valid_from", new_m.get("added_ts") or now)
        old_m.update(status="superseded", superseded_by_id=new_id)
        # the old row stopped being true where the new one began (half-open: its invalid_at is the successor's
        # valid_from), and Zoe stopped believing it now
        old_m.update(_temporal.retire_fields(old_m, new_m, now=now))
        if not new_m.get("supersedes_id"):
            new_m["supersedes_id"] = old_id
        col.update(ids=[old_id, new_id], metadatas=[old_m, new_m])
        return True

    async def retire_with_quote(
        self, user_id: str, old_id: str, *, acting: "memory_actor.Acting", quote: str, turn_ref: str, lane: str, cue: str = "",
        actor: str = "quote_retire",
    ) -> bool:
        """Retire ``old_id`` because the OWNER said, in their own words, that it is no longer true (``memory_retire``).

        There is no successor row: the sentence IS the evidence. Under the per-user lock it re-reads the row and acts only
        when the row belongs to ``user_id``, is still ``approved``, is a person-fact (not a tombstone), is not a row only an
        operator may change, and ``quote`` is a non-empty sentence that survives the PII scrub. The row then goes to
        ``status=superseded`` with ``invalid_at`` = now and ``expired_at`` (the two timelines: ``search(as_of=)`` before now still
        returns it; the text is never touched, nothing is deleted) and carries the verbatim sentence (``retire_quote``), the
        turn (``retire_turn_ref``), the lane and the cue that opened the door. ``col.update`` without documents keeps the
        embedding. The audit row names the retirement and never the sentence. Never raises; True only when a row changed."""
        memory_actor.check(acting)
        quote = (scrub_source_excerpt(quote, limit=300) or "").strip()
        if not user_id or not old_id or not quote or lane not in ("chat", "voice"):
            return False
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                done = await self._run_sync(self._retire_with_quote_sync, user_id, old_id, quote, turn_ref, lane, cue)
        except Exception as exc:
            logger.warning("memory_service: retire_with_quote failed id=%s: %s", old_id, type(exc).__name__)
            return False
        if done:
            await self._append_audit(
                mem_id=old_id, user_id=user_id, actor=actor, action="supersede",
                before={"status": "approved"}, after={"status": "superseded", "retired_by": "quote_retire"},
                reason=f"quote-backed retirement ({lane})",
            )
            _invalidate_agent_user_facts_cache(user_id)
        return bool(done)

    def _retire_with_quote_sync(self, user_id: str, old_id: str, quote: str, turn_ref: str, lane: str, cue: str) -> bool:
        from memory_supersede import _is_target          # lazy: memory_supersede imports the card, which reads this module

        col = self._collection()
        got = col.get(ids=[old_id], include=["metadatas", "documents"])
        ids_ = got.get("ids") or []
        if old_id not in ids_:
            return False
        meta = dict((got.get("metadatas") or [{}])[0] or {})
        doc = (got.get("documents") or [""])[0] or ""
        if str(meta.get("user_id") or meta.get("wing") or "") != user_id:
            return False
        if not _is_target(meta):                         # approved, a person-fact, not a tombstone
            return False
        if _auth.active() and not _auth.may_override(_auth.USER_RANK, _auth.row_class(meta, doc)):
            return False                                 # the owner's words outrank everything but an operator's cleanup
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        meta.update(status="superseded", retired_by="quote_retire", retire_quote=quote,
                    retire_turn_ref=str(turn_ref or "")[:64], retire_lane=lane, retire_cue=str(cue or "")[:40],
                    retire_at=now)
        meta.update(_temporal.retire_fields(meta, None, now=now))
        col.update(ids=[old_id], metadatas=[meta])
        return True

    async def restore_superseded(
        self, user_id: str, mem_id: str, *, expected_successor_id: str, actor: str, note: str = "",
    ) -> Optional[dict[str, Any]]:
        """Take back a WRONG retirement: ``mem_id`` was superseded by a row about a different person or
        attribute (bake-off X1 / X2), so it is true again. The operator's audited restore
        (``scripts/maintenance/memory_supersede_collateral_audit.py --apply-restore``); there is no review decision
        for it, and the authority wall does not apply (a person ran it, on rows a matcher bug retired).

        Under the per-user lock it re-reads the row and acts only when it belongs to ``user_id``, is still
        ``superseded`` and its ``superseded_by_id`` is ``expected_successor_id`` (so a plan made before a later
        edit never overwrites it, and a second run restores nothing). The row goes back to ``approved`` with
        ``invalid_at`` / ``expired_at`` / ``superseded_by_id`` cleared and its ORIGINAL ``valid_from`` kept
        (``memory_temporal.restore_fields``: a new open-ended interval); its embedding is rebuilt when the index
        lost it. The successor stays as it is (a true fact about someone else) except that a ``supersedes_id``
        pointing back at this row is cleared and noted. Audit rows (no text): ``restore_collateral`` on the
        restored row, ``restore_collateral_unlink`` on the successor. Returns ``{"reindexed", "unlinked"}`` or
        None when nothing was restored. Raises ``LiveStoreViolation`` (never swallowed) against the live
        palace from a non-service process."""
        if not user_id or not mem_id or not expected_successor_id or mem_id == expected_successor_id:
            return None
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            done = await self._run_sync(self._restore_superseded_sync, user_id, mem_id, expected_successor_id)
        if done is None:
            return None
        before, after, succ_before = done.pop("before"), done.pop("after"), done.pop("succ_before")
        await self._append_audit(
            mem_id=mem_id, user_id=user_id, actor=actor, action="restore_collateral",
            before=before, after=after, reason=note,
        )
        if succ_before is not None:
            await self._append_audit(
                mem_id=expected_successor_id, user_id=user_id, actor=actor, action="restore_collateral_unlink",
                before=succ_before, after={"supersedes_id": ""}, reason=note,
            )
        _invalidate_agent_user_facts_cache(user_id)
        return done

    def _restore_superseded_sync(
        self, user_id: str, old_id: str, new_id: str,
    ) -> Optional[dict[str, Any]]:
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "row restore")
        col = self._collection()
        got = col.get(ids=[old_id, new_id], include=["metadatas", "documents", "embeddings"])
        ids_ = list(got.get("ids") or [])
        metas = {i: dict(m or {}) for i, m in zip(ids_, got.get("metadatas") or [])}
        docs = {i: d or "" for i, d in zip(ids_, got.get("documents") or [])}
        embs = got.get("embeddings")
        old_m, new_m = metas.get(old_id), metas.get(new_id)
        if old_m is None or new_m is None:
            return None
        if any(str(m.get("user_id") or m.get("wing") or "") != user_id for m in (old_m, new_m)):
            return None
        if str(old_m.get("status") or "") != "superseded" or str(old_m.get("superseded_by_id") or "") != new_id:
            return None
        keys = ("status", "superseded_by_id", "invalid_at", "expired_at", "valid_from", "valid_until")
        before = {k: old_m.get(k) for k in keys if old_m.get(k) is not None}
        now = datetime.datetime.now(datetime.timezone.utc)
        sets, drops = _temporal.restore_fields(old_m, now=now.timestamp())
        for k in drops:
            old_m.pop(k, None)
        old_m.update(sets)
        old_m.update(status="approved", reviewed_by="operator_restore",
                     reviewed_at=now.replace(tzinfo=None).isoformat() + "Z",
                     review_note=("restored: retired by a row about a different person or attribute "
                                  f"(conflict-pass collateral); successor {new_id}")[:1024])
        after = {k: old_m.get(k) for k in ("status", "valid_from", "valid_until", "restored_at")
                 if old_m.get(k) is not None}
        succ_before = None
        if str(new_m.get("supersedes_id") or "") == old_id:
            succ_before = {"supersedes_id": old_id}
            new_m.pop("supersedes_id", None)
            new_m["supersedes_cleared_id"] = old_id
            new_m["supersedes_cleared_note"] = "restore_collateral: the older row was retired for a different fact"
        # The row is still in the collection (a retirement keeps it), so a metadata-only update keeps its
        # embedding. One the index lost (the collection reports an empty vector) is rebuilt from the text.
        lost = False
        if embs is not None:
            vec = embs[ids_.index(old_id)] if len(embs) == len(ids_) else None
            lost = vec is None or len(vec) == 0
        reindexed = lost and bool(docs.get(old_id))
        if reindexed:
            col.upsert(ids=[old_id], documents=[docs[old_id]], metadatas=[old_m])
            if succ_before is not None:
                col.update(ids=[new_id], metadatas=[new_m])
        elif succ_before is not None:
            col.update(ids=[old_id, new_id], metadatas=[old_m, new_m])
        else:
            col.update(ids=[old_id], metadatas=[old_m])
        return {"reindexed": reindexed, "unlinked": succ_before is not None,
                "before": before, "after": after, "succ_before": succ_before}

    # ── authority (memory_authority.py) ───────────────────────────────────────

    async def _apply_edge_dispute(self, user_id: str, meta: Mapping[str, Any], ref: str, *, acting: Any,
                                  stamps_at: Optional[dict]) -> Optional[str]:
        """Apply an approved ``edge:<id>`` dispute candidate to ``person_relationships``: the
        candidate's stored edge change (``edge_new_rel`` / person ids / group, written by
        ``person_extractor._edge_may_change``) closes the current edge and opens the new one,
        stamped ``user_confirmed``. Returns the new current edge id, or None (candidate lacks the
        edge data, the pair is gone, or the write failed). Never raises.

        ``acting``: a MEMBER approving it changes a relationship between two of ``user_id``'s contacts, so the Zoe OS contacts
        door (``ZOE_OS_PEOPLE=kernel``) is asked first, as that member, only while the memory door (``ZOE_OS_MEMORY=kernel``) is on too; a refusal applies nothing (None: the candidate stays
        disputed). An automatic approval names nobody and is not asked. ``stamps_at``: ``review``'s, taken as it began."""
        try:
            new_rel = str(meta.get("edge_new_rel") or "")
            if not new_rel:
                return None
            from db_pool import get_db_ctx
            from person_extractor import apply_edge_dispute

            asked = None
            if _memory_door.contacts_too(acting) and acting.user_id:      # BOTH doors on, or this is main's code path
                import people_service

                # WHICH contact: the one the change will be made to. ``apply_edge_dispute`` takes the pair from the stored EDGE,
                # whose endpoints a contact merge rewrites while the candidate keeps the old ids, so the edge's current first
                # contact is read first (the candidate's id only when that edge is gone). Its STORED owner and visibility go with
                # the ask (a household contact is asked as household; a private one is the kernel's to refuse), not scoped to
                # what the approver can see: the kernel decides that. A fault in either read raises to the outer handler, and a
                # contact that cannot be found is NOT changed unasked: nothing is applied and the candidate stays disputed.
                person_a = str(meta.get("edge_person_a_id") or "")
                async with get_db_ctx() as ask_db:
                    cur = await ask_db.execute("SELECT person_a_id FROM person_relationships WHERE id = ? AND user_id = ?",
                                               (ref[len(_EDGE_REF):], user_id))
                    edge = await cur.fetchone()
                    if edge is not None and dict(edge).get("person_a_id"):
                        person_a = str(dict(edge)["person_a_id"])
                    cur = await ask_db.execute("SELECT user_id, visibility FROM people WHERE id = ? AND deleted = 0", (person_a,))
                    stored = await cur.fetchone()
                if stored is None:
                    import os_shadow

                    os_shadow.door_unchecked("contact.edit", "no_row", "people")
                    return None
                stored = dict(stored)
                asked = await people_service.ask_contact(
                    "contact.edit", actor=acting.user_id, person_id=person_a, owner=stored.get("user_id"),
                    visibility=stored.get("visibility"), stamps_at=stamps_at)
            try:
                async with get_db_ctx() as db:
                    new_edge = await apply_edge_dispute(
                        db, user_id, ref[len(_EDGE_REF):], new_rel_type=new_rel,
                        rel_group=str(meta.get("edge_rel_group") or "personal"),
                        person_a_id=str(meta.get("edge_person_a_id") or ""),
                        person_b_id=str(meta.get("edge_person_b_id") or ""),
                    )
            except BaseException:
                _memory_door.kernel_door.wrote(asked, "failed")
                raise
            _memory_door.kernel_door.wrote(asked, "done" if new_edge else "failed")
            return new_edge
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_service: edge dispute not applied (%s)", type(exc).__name__)
            return None

    async def _affect_allowed(self, user_id: str) -> bool:
        """May an AFFECTIVE record (an ``emotional_moment`` row, a feeling in a row's metadata)
        be kept for this person? Owner product decision 2026-10-05
        (docs/governance/emotional-safety-note.md section 6). Modes (``memory_authority.affect_gate_mode``):

        * ``household`` (DEFAULT): every household member incl. children, no stored consent row.
          Guests are refused - a guest is ``user_filters.is_unidentified``: the sentinels
          (``guest`` / ``anonymous`` / ``voice-guest`` / ``voice-daemon`` / empty) and any
          ``guest-<id>`` principal, case and whitespace ignored. A person with no ``member_modes`` row is a
          member. A failed member lookup refuses (closed).
        * ``members``: as above but a member flagged a minor is refused; a failed lookup fails
          OPEN with a warning (the minor flag lives in Postgres; a DB blip must not silence it).
        * ``optin``: adult members with a stored persona mode; fails CLOSED.
        * ``off``: allows all."""
        mode = _auth.affect_gate_mode()
        if mode == "off":
            return True
        uid = (user_id or "").strip()
        # ONE guest predicate (``user_filters.is_unidentified``): the sentinels AND the per-session ``guest-<id>``
        # principal. This gate knew only the sentinels, so ``guest-<id>`` passed it as a "member" under ``household``
        # (measured by the minor-affect cell, 2026-11-05); ingest's identity wall stopped it first, this is the backstop.
        if _is_unidentified(uid):
            return False
        try:
            from persona_layer import UNSET_MODE, load_member_mode

            member = await asyncio.wait_for(load_member_mode(uid), timeout=2.0)
        except Exception as exc:  # noqa: BLE001
            closed = mode in ("household", "optin")
            logger.warning("memory_service: affect gate lookup failed (%s) - %s",
                           type(exc).__name__, "closed" if closed else "open")
            return not closed
        if mode == "household":
            return True
        if member.minor:
            return False
        return not (mode == "optin" and member.mode == UNSET_MODE)

    async def _protected_conflict(
        self, user_id: str, text: str, writer_rank: int, *, strict: bool = False
    ) -> Optional[tuple[Any, str]]:
        """``(row, kind)`` of the approved row that OUTRANKS ``writer_rank`` and that ``text``
        contradicts, else None. Fail-open (a read error never blocks a write) unless ``strict``: then a read
        error RAISES (the pendant day review's approval must not write a fact it could not check)."""
        if not _auth.active():
            return None
        try:
            if writer_rank >= _auth.USER_RANK:
                # a direct user write only has an OPERATOR row to answer to: ask the index for
                # those alone instead of reading every approved row on every user write
                rows = await self._run_sync(self._operator_rows_sync, user_id)
            else:
                rows = await self._run_sync(self._list_by_status_sync, user_id, "approved")
            # every approved row is compared (no recency prefix), off the event loop
            return await self._run_sync(_auth.find_conflict, text, rows, writer_rank)
        except Exception as exc:  # noqa: BLE001 - the guard must never break ingestion
            if strict:
                raise
            logger.debug("memory_service: authority conflict scan skipped (%s)", type(exc).__name__)
            return None

    async def edit_outranked(
        self,
        mem_id: str,
        *,
        actor: str,
        edits: str,
        origin: Optional[str] = None,
        anchor_text: Optional[str] = None,
        authority: Optional[str] = None,
        prompt_text: Optional[str] = None,
        speaker_verified: Optional[bool] = None,
    ) -> bool:
        """Would ``review(mem_id, decision="edit", edits=...)`` be REFUSED by the authority wall
        (the row outranks this writer)? Pure: no log, no candidate, no write. ``review`` returns
        None for a refusal and for ordinary failures alike; a caller that must not retry a refusal
        through another route (``person_extractor``: ordinary ``ingest`` -> structured tables)
        asks this after the None. False in ``shadow`` mode, on any read error, and for a row that
        is not approved."""
        if not (_auth.active() and _auth.enabled()):
            return False
        try:
            current = await self.get(mem_id)
            if current is None:
                return False
            meta = current.metadata or {}
            if str(meta.get("status") or "") != "approved":
                return False
            user_id = str(meta.get("user_id") or meta.get("wing") or "")
            res = _auth.resolve_write(
                origin or actor, (edits or current.text).strip(),
                anchor_text=anchor_text, claimed=authority, user_id=user_id,
                prompt_text=prompt_text, speaker_verified=speaker_verified)
            return not (_auth.may_override(res.power, _auth.row_class(meta, current.text))
                        and _auth.has_standing(res.power, res.basis))
        except Exception:  # noqa: BLE001 - a read error is not a refusal
            return False

    async def _authority_refuses(
        self,
        current: MemoryRef,
        *,
        decision: str,
        actor: str,
        user_id: str,
        edits: Optional[str],
        anchor_text: Optional[str],
        authority: Optional[str],
        session_id: Optional[str],
        prompt_text: Optional[str] = None,
        speaker_verified: Optional[bool] = None,
        claim: Any = None,
        claim_siblings: Any = (),
        source_ref: Optional[Mapping[str, str]] = None,
    ) -> bool:
        """True when ``actor`` (a writer below the user classes) may not apply ``decision`` to
        ``current`` because ``current`` outranks it. Logs ``AUTHORITY_BLOCKED`` (labels
        only) and, for a contradicting edit, leaves a disputed candidate behind. In
        ``shadow`` mode it only logs ``AUTHORITY_WOULD_BLOCK`` and returns False."""
        if not _auth.active():
            return False
        meta = current.metadata or {}
        status = str(meta.get("status") or "")
        kind, action, candidate = "", decision, False
        if decision in ("approve", "edit") and (
                status in ("pending", "disputed") and meta.get("contradicts_id")
                and not _auth.may_override(_auth.RANK[_auth.writer_class(actor, user_id=user_id)], _auth.CURATED)
                and await self._target_class(meta) == _auth.CURATED):
            # a note HELD against a curated row (owner D9) is the curator to decide, never the member: approving OR editing it
            # (an edit publishes the held text as approved) would leave two approved rows that disagree
            _auth.log_blocked(actor, _auth.kind_of(current.text), user_id=user_id, action=decision)
            return _auth.enabled()
        if decision == "approve":
            # a candidate raised AGAINST a row is that row's owner's to approve
            if not (status in ("pending", "disputed") and meta.get("contradicts_id")
                    and _auth.writer_is_inferred(actor, user_id=user_id)):
                if status == "pending" and not meta.get("contradicts_id"):
                    # a pending row that PRE-DATES a curator's note has no conflict link: approving it would publish text that
                    # disagrees with a protected row. Run the same scan ingest / edit run, against the rows protected NOW.
                    res0 = _auth.resolve_write(actor, current.text.strip(), claimed=authority, user_id=user_id,
                                               prompt_text=prompt_text, speaker_verified=speaker_verified)
                    if res0.power < _auth.RANK[_auth.OPERATOR]:
                        clash0 = await self._protected_conflict(user_id, current.text.strip(), res0.power)
                        if clash0 is not None and clash0[0].id != current.id:
                            _auth.log_blocked(actor, clash0[1], user_id=user_id, action="approve")
                            if not _auth.enabled():
                                return False
                            await self._write_candidate(
                                current.text.strip(), user_id=user_id, writer=actor, contradicts=clash0[0].id,
                                kind=clash0[1], session_id=session_id, memory_type=str(meta.get("memory_type") or "fact"),
                                entity_type=meta.get("entity_type"), entity_id=meta.get("entity_id"), cls=res0.cls,
                                basis=res0.basis, source_ref=source_ref)
                            return True
                return False
            kind = _auth.kind_of(current.text)
        else:
            if status != "approved":
                if decision == "edit" and status == "pending":
                    # an edit PUBLISHES the replacement text as approved: an unrelated pending row must not become a second approved
                    # row that contradicts a protected (curated) note - the same scan the approved-row edit and ``ingest`` run
                    res0 = _auth.resolve_write(
                        actor, (edits or current.text).strip(), anchor_text=anchor_text,
                        claimed=authority, user_id=user_id, prompt_text=prompt_text,
                        speaker_verified=speaker_verified, claim=claim, claim_siblings=claim_siblings)
                    if res0.power < _auth.RANK[_auth.OPERATOR]:
                        clash0 = await self._protected_conflict(user_id, (edits or current.text).strip(), res0.power)
                        if clash0 is not None and clash0[0].id != current.id:
                            _auth.log_blocked(actor, clash0[1], user_id=user_id, action="edit")
                            if not _auth.enabled():
                                return False
                            await self._write_candidate(
                                (edits or current.text).strip(), user_id=user_id, writer=actor, contradicts=clash0[0].id,
                                kind=clash0[1], session_id=session_id, memory_type=str(meta.get("memory_type") or "fact"),
                                entity_type=meta.get("entity_type"), entity_id=meta.get("entity_id"), cls=res0.cls,
                                basis=res0.basis, source_ref=source_ref)
                            return True
                return False
            if decision == "edit":
                res = _auth.resolve_write(
                    actor, (edits or current.text).strip(), anchor_text=anchor_text,
                    claimed=authority, user_id=user_id, prompt_text=prompt_text,
                    speaker_verified=speaker_verified, claim=claim, claim_siblings=claim_siblings)
            else:  # archive / reject: the actor's own standing, no text to anchor
                res = _auth.Resolved(_auth.writer_class(actor, user_id=user_id), "action")
            if _auth.may_override(res.power, _auth.row_class(meta, current.text)) and (
                    decision != "edit" or _auth.has_standing(res.power, res.basis)):
                if decision != "edit" or res.power >= _auth.RANK[_auth.OPERATOR]:
                    return False
                # an edit to an UNRELATED row must not publish text that contradicts a row that outranks the writer (a curated
                # note): the same protected-conflict scan ``ingest`` runs. The edited row itself is not a clash.
                clash = await self._protected_conflict(user_id, (edits or current.text).strip(), res.power)
                if clash is None or clash[0].id == current.id:
                    return False
                _auth.log_blocked(actor, clash[1], user_id=user_id, action="edit")
                if not _auth.enabled():
                    return False
                await self._write_candidate(
                    (edits or current.text).strip(), user_id=user_id, writer=actor, contradicts=clash[0].id, kind=clash[1],
                    session_id=session_id, memory_type=str(meta.get("memory_type") or "fact"),
                    entity_type=meta.get("entity_type"), entity_id=meta.get("entity_id"), cls=res.cls, basis=res.basis,
                    source_ref=source_ref)
                return True
            if decision == "edit":
                new_text = (edits or current.text).strip()
                kind = _auth.conflict_kind(new_text, current.text) or ""
                candidate = bool(kind)
                action = "edit" if kind else "rewrite"
            kind = kind or _auth.kind_of(current.text)
        _auth.log_blocked(actor, kind, user_id=user_id, action=action)
        if not _auth.enabled():
            return False
        if candidate:
            await self._write_candidate(
                (edits or current.text).strip(), user_id=user_id, writer=actor,
                contradicts=current.id, kind=kind, session_id=session_id,
                memory_type=str(meta.get("memory_type") or "fact"),
                entity_type=meta.get("entity_type"), entity_id=meta.get("entity_id"),
                cls=res.cls, basis=res.basis, source_ref=source_ref,
            )
        return True

    async def _target_class(self, meta: Mapping[str, Any]) -> str:
        """The class of the row a candidate disputes (``contradicts_id``); "" for an edge, a missing row or a read error."""
        ref = str(meta.get("contradicts_id") or "")
        if not ref or ref.startswith(_EDGE_REF):
            return ""
        try:
            target = await self.get(ref)
        except Exception:  # noqa: BLE001
            return ""
        return _auth.row_class(target.metadata or {}, target.text) if target is not None else ""

    @_memory_door.reporting
    async def set_curated_standing(self, user_id: str, mem_ids: Iterable[str], *, acting: "memory_actor.Acting", protect: bool, actor: str) -> int:
        """Restamp curated rows (``origin="curator"``) of ``user_id``: ``protect`` -> the ``curated`` class (only a curator changes
        them), else ``user_stated`` (the member own word wins again; ``authority_basis="curated_released"``, origin kept). The
        adult opt-out / opt-in of a category (``memory_curation``). Only approved curated rows the member owns are touched; each is
        audited. Returns how many changed."""
        memory_actor.check(acting)
        await _memory_door.ask(acting, _memory_door.CORRECT, owner=user_id, household=False)
        want = [str(i) for i in mem_ids if i]
        if not user_id or not want:
            return 0
        cls = _auth.CURATED if protect else _auth.USER_STATED
        basis = "curator" if protect else "curated_released"
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        changed: list[str] = []
        async with lock:
            for mem_id in want:
                ref = await self._run_sync(self._get_sync, mem_id)
                md = dict((ref.metadata or {}) if ref is not None else {})
                if (ref is None or str(md.get("user_id") or md.get("wing") or "") != user_id
                        or str(md.get("origin") or "") != "curator" or str(md.get("status") or "") != "approved"
                        or md.get("authority_class") == cls):
                    continue
                md.update(authority_class=cls, authority=_auth.authority_of(cls), authority_basis=basis)
                await self._run_sync(self._update_meta_sync, mem_id, md)
                changed.append(mem_id)
        for mem_id in changed:
            await self._append_audit(mem_id=mem_id, user_id=user_id, actor=actor, action="curated_standing",
                                     before=None, after={"authority_class": cls}, reason=basis)
        if changed:
            _invalidate_agent_user_facts_cache(user_id)
        return len(changed)

    async def archive_duplicate(self, mem_id: str, keeper_id: str, *, acting: "memory_actor.Acting", actor: str,
                                note: str = "identical duplicate") -> bool:
        """Archive ``mem_id`` because ``keeper_id`` says EXACTLY the same thing (normalised
        text) and is approved, the same user's, and of at least the same class: nothing is
        lost, so no authority is needed beyond that (the weekly merge used to REWRITE the
        weaker row - 6,585 no-op edits). Never raises; returns whether it archived."""
        memory_actor.check(acting)
        try:
            cur, keep = await self.get(mem_id), await self.get(keeper_id)
            if cur is None or keep is None or mem_id == keeper_id:
                return False
            uid = cur.metadata.get("user_id") or cur.metadata.get("wing")
            if (not uid or uid != (keep.metadata.get("user_id") or keep.metadata.get("wing"))
                    or str(cur.metadata.get("status")) != "approved"
                    or str(keep.metadata.get("status")) != "approved"):
                return False
            norm = lambda t: re.sub(r"\s+", " ", (t or "").strip().lower()).strip(" .!?")  # noqa: E731
            if norm(cur.text) != norm(keep.text) or (
                    _auth.row_rank(keep.metadata, keep.text) < _auth.row_rank(cur.metadata, cur.text)):
                return False
            lock = self._user_locks.setdefault(uid, asyncio.Lock())
            async with lock:
                # the row was read OUTSIDE the lock: an erase that ran since (this process: under this lock) must not have it written
                # back (the write is an upsert). A night pass's erase runs in ANOTHER process: guarded_write checks before and after.
                if await self.get(mem_id) is None:
                    return False
                md = dict(cur.metadata)
                md.update(status="archived", reviewed_by=actor,
                          reviewed_at=datetime.datetime.utcnow().isoformat() + "Z",
                          review_note=note[:1024], duplicate_of=keeper_id)
                md.update(_temporal.archive_fields(
                    cur.metadata, now=datetime.datetime.now(datetime.timezone.utc).timestamp()))

                async def write() -> list:     # MODIFIES the existing row (update: never re-creates it); creates nothing
                    await self._run_sync(self._update_row, mem_id, cur.text, md)
                    await self._append_audit(
                        mem_id=mem_id, user_id=uid, actor=actor, action="archive_duplicate",
                        before={"status": "approved"}, after={"status": "archived", "duplicate_of": keeper_id},
                        reason=note)
                    return []

                async def undo(created):
                    await self._undo_night_write(uid, created, "archive_duplicate")
                if await _erase_watermark.guarded_write(uid, "archive_duplicate", write, undo) is None:
                    return False
            _invalidate_agent_user_facts_cache(uid)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_service: archive_duplicate failed (%s)", type(exc).__name__)
            return False

    @_memory_door.reporting
    async def flag_challenged(self, mem_id: str, *, acting: "memory_actor.Acting", user_id: str, utterance: str,
                              actor: str = "trait_challenge") -> bool:
        """The owner HEDGED or DENIED what this approved row says about them ("I'm not sure I'm a
        man of faith"): park it as ``pending`` so it is no longer served as fact, and leave it in
        the review queue. Never a deletion and never a rewrite - the person did not say the
        opposite, only that the claim is not settled - so the row keeps its text and provenance and
        an approve restores it. Only the row's own user may do this; any other row is refused.
        Never raises; returns whether it flagged."""
        memory_actor.check(acting)
        await _memory_door.ask(acting, _memory_door.CORRECT, owner=user_id, household=False, row=mem_id)
        try:
            if not user_id:
                return False
            uid = user_id
            lock = self._user_locks.setdefault(uid, asyncio.Lock())
            async with lock:
                # re-read INSIDE the lock: an edit or erase that held it must not be undone by a stale copy
                cur = await self.get(mem_id)
                if cur is None:
                    return False
                if (cur.metadata.get("user_id") or cur.metadata.get("wing")) != uid \
                        or str(cur.metadata.get("status")) != "approved":
                    return False
                md = dict(cur.metadata)
                md.update(status="pending", reviewed_by=actor,
                          reviewed_at=datetime.datetime.utcnow().isoformat() + "Z",
                          review_note=("owner hedged or denied this: " + " ".join(utterance.split())[:200])[:1024],
                          challenged_by_turn=" ".join(utterance.split())[:300])
                await self._run_sync(self._write_row, mem_id, cur.text, md)
                await self._append_audit(
                    mem_id=mem_id, user_id=uid, actor=actor, action="flag_challenged",
                    before={"status": "approved"}, after={"status": "pending"},
                    reason="owner hedged or denied the claim")
            _invalidate_agent_user_facts_cache(uid)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_service: flag_challenged failed (%s)", type(exc).__name__)
            return False

    async def _existing_candidate(
        self, user_id: str, text: str, contradicts: str
    ) -> Optional[MemoryRef]:
        """The still-PENDING candidate that already says ``text`` against ``conflicts_with``
        (the digest's review path and its plain-ingest fallback both raise one for the same
        fact; one question is enough). Fail-open."""
        try:
            for status in ("disputed", "pending"):
                for r in await self._run_sync(self._list_by_status_sync, user_id, status):
                    if r.text == text and str(r.metadata.get("contradicts_id") or "") == contradicts:
                        return r
        except Exception:  # noqa: BLE001
            pass
        return None

    async def record_candidate(
        self,
        text: str,
        *, acting: "memory_actor.Acting",
        user_id: str,
        writer: str,
        contradicts: str = "",
        kind: str = "other",
        **kw: Any,
    ) -> Optional[str]:
        """Public form of the candidate write for the people-graph writers: a PENDING,
        inferred row that disagrees with something the user said (``conflicts_with`` may be
        a graph edge id, written as ``edge:<id>``)."""
        memory_actor.check(acting)
        return await self._write_candidate(
            text, user_id=user_id, writer=writer, contradicts=contradicts, kind=kind, **kw)

    async def _write_candidate(
        self,
        text: str,
        *,
        user_id: str,
        writer: str,
        contradicts: str,
        kind: str,
        session_id: Optional[str] = None,
        memory_type: str = "fact",
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        basis: str = "authority_blocked",
        status: str = "disputed",
        cls: Optional[str] = None,
        extra: Optional[Mapping[str, Any]] = None,
        source_ref: Optional[Mapping[str, str]] = None,
    ) -> Optional[str]:
        """Store ``text`` as a ``disputed`` (or, for a person to ask about, ``pending``)
        candidate - never approved, never recalled - linked to the row it disagrees with. Idempotent (deterministic id); a
        candidate the user already reviewed is not resurrected. Never raises."""
        if _is_unidentified(user_id):
            self._bump(GUEST_DROP, writer)
            logger.info("GUEST_MEMORY_DISCARD writer=%s op=candidate", writer)
            return None
        if _opt_out_writer(writer) and await _user_opted_out(user_id):   # the same wall as ingest / review(edit)
            self._bump("opt_out", writer)
            return None
        try:
            scrubbed, reject = await scrub_pii_async(text, contact=False)
            if reject or not scrubbed.strip():
                return None
            md = self._build_metadata(
                user_id=user_id, source=writer, session_id=session_id, user_turn_id=None,
                memory_type=memory_type, confidence=0.5, status=status,
                tags=["authority_candidate"], entity_type=entity_type, entity_id=entity_id,
                expires_at=None, text=scrubbed,
            )
            cand_cls = cls or (_auth.MODEL_FROM_TURN if _auth.writer_class(writer) == _auth.MODEL_FROM_TURN
                               else _auth.MODEL_FROM_TRANSCRIPT)
            if _auth.writer_class(writer) == _auth.EXTERNAL_SOURCE:
                cand_cls = _auth.EXTERNAL_SOURCE      # a provider's candidate keeps its class, so it needs (and keeps) its pointer
            md.update(_auth.provenance(writer, _auth.Resolved(cand_cls, basis),
                                       source_ref=source_ref if cand_cls == _auth.EXTERNAL_SOURCE else None))
            if contradicts:
                md["contradicts_id"] = contradicts
            for k, v in (extra or {}).items():  # scalar payload (e.g. the edge change of a dispute)
                if isinstance(v, (str, int, float, bool)) and k not in _auth.SOURCE_REF_KEYS:
                    md[str(k)] = v
            md["authority_blocked"] = True
            mem_id = _memory_id(user_id, scrubbed, md)
            existing = await self._run_sync(self._get_sync, mem_id)
            if existing is not None and str(
                existing.metadata.get("status") or ""
            ).strip().lower() not in {"", "pending", "disputed"}:
                return None
            dup = await self._existing_candidate(user_id, scrubbed, contradicts)
            if dup is not None:
                return dup.id
            async def _write():
                if _erase_gate.erased_since_scheduled(user_id):    # no await between this check and the write's dispatch
                    _log_erase_drop(writer)
                    return None
                if existing is None:
                    await self._run_sync(self._write_row, mem_id, scrubbed, md)
                    return [mem_id]                     # CREATED
                await self._run_sync(self._update_row, mem_id, scrubbed, md)
                return []                               # modified an existing pending row: never undone

            async def _undo(created):
                await self._undo_night_write(user_id, created, writer or "candidate")
            # a night pass (its own process) that began before the member's erase: checked right before and after the write
            if await _erase_watermark.guarded_write(user_id, writer or "candidate", _write, _undo) is None:
                return None
            await self._append_audit(
                mem_id=mem_id, user_id=user_id, actor=writer, action="authority_candidate",
                before=None, after={"contradicts_id": contradicts, "kind": kind,
                                    "authority": _auth.INFERRED},
                reason=basis,
            )
            self._bump("authority_candidate", writer)
            return mem_id
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory_service: authority candidate not stored (%s)", type(exc).__name__)
            return None

    async def _third_person_candidate(
        self,
        text: str,
        *,
        user_id: str,
        source: str,
        anchor_text: Optional[str],
        session_id: Optional[str],
    ) -> None:
        """The identity wall dropped ``User's name is <X>`` from a model writer. When the
        user's own turn text merely MENTIONS ``<X>`` (a speech-to-text fragment, a third
        person) without claiming it as their name, ``<X>`` is a PERSON to ask about - a
        pending person candidate - never a user attribute. Silent when the user did say it."""
        if not _auth.enabled() or not anchor_text:
            return
        try:
            from identity_facts import asserted_user_name

            name = asserted_user_name(text)
            if not name:
                return
            if _auth.resolve_write(source, text, anchor_text=anchor_text).rank >= _auth.DERIVED_RANK:
                return
            words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", name)}
            heard = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", anchor_text)}
            if not words or not words <= heard:
                return
            slug = "_".join(sorted(words))[:60]
            await self._write_candidate(
                f"{name.strip()} was mentioned in conversation (who they are is not known).",
                user_id=user_id, writer=source, contradicts="", kind="person",
                session_id=session_id, memory_type="person", entity_type="person_pending",
                entity_id=f"slug:{slug}", basis="third_person_in_user_turn", status="pending",
            )
            logger.info("PERSON_CANDIDATE writer=%s kind=name", source)
        except Exception as exc:  # noqa: BLE001
            logger.debug("memory_service: person candidate skipped (%s)", type(exc).__name__)

    async def export_user(self, user_id: str) -> dict[str, Any]:
        """Full JSON dump for GDPR-style export."""
        self._require(user_id, "user_id is required")
        try:
            items = await self._run_sync(self._export_rows, user_id)
        except Exception as exc:
            raise MemoryServiceError(f"export_user failed: {exc}") from exc
        return {
            "user_id": user_id,
            "exported_at": datetime.datetime.utcnow().isoformat() + "Z",
            "count": len(items),
            "items": items,
        }

    async def collection_sizes_by_user(self) -> dict[str, int]:
        """Return {user_id: record_count} across the whole MemPalace."""
        try:
            return await self._run_sync(self._collection_sizes_sync)
        except Exception:
            return {}

    async def index_health(self) -> dict[str, Any]:
        """Tombstone health of the drawers index (read-only SQLite + pickle, no chroma call).
        Deliberately NOT via ``_run_sync``: that path takes the collection lease, and this
        read is exactly what an operator calls DURING a compaction (gate closed) to watch
        it — it must answer, never wait on the gate."""
        from memory_index_health import index_health

        loop = asyncio.get_event_loop()
        row = await loop.run_in_executor(None, index_health, self._data_dir)
        row.update(maintenance_state())   # fail-closed gate → maintenance_blocked + reason
        # physical-erase posture (docs/knowledge/forgotten-text-physical-erase.md): is the host allocator
        # scrubbing, and how many HNSW dirs does no collection own (pre-rebuild index files left on disk)
        try:
            import memory_residue
            row["orphan_segment_dirs"] = len(memory_residue.orphan_segment_dirs(self._data_dir))
        except Exception:  # noqa: BLE001 - informational
            row["orphan_segment_dirs"] = None
        row["heap_scrub_active"] = heap_scrub_active()
        row["physical_erase_enabled"] = physical_erase_enabled()
        return row

    async def compact_index(self) -> dict[str, Any]:
        """In-process drawers index compaction (see ``compact_drawers_index_sync``).
        Raises ``IndexCompactionError`` (``.report``) when it did not complete. Deliberately
        NOT via ``_run_sync``: that path takes a collection lease, and the compaction drains
        the leases — it would wait for itself."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, compact_drawers_index_sync, self._data_dir)

    async def _physical_erase(self, needles: list[str]) -> dict[str, Any]:
        """:func:`erase_residue_sync` off the event loop. Deliberately NOT via ``_run_sync``: that takes a
        collection lease and the erase drains the leases. Never raises."""
        if not physical_erase_enabled():
            return {"enabled": False}
        loop = asyncio.get_event_loop()
        try:
            return await loop.run_in_executor(
                None, lambda: erase_residue_sync(self._data_dir, needles=needles))
        except Exception as exc:  # noqa: BLE001 - the rows are already gone; the report says the erase failed
            logger.warning("MEMORY_PHYSICAL_ERASE failed (%s)", type(exc).__name__)
            return {"enabled": True, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def scrub_residue(self, *, tokens: Iterable[str] = ()) -> dict[str, Any]:
        """The one-time / on-demand scrub of the WHOLE palace's SQLite file (queue blank + purge, FTS5
        rebuild, ``VACUUM``) and its orphan HNSW dirs, under the maintenance gate. ``tokens`` are optional
        strings to verify gone afterwards (counts only are returned). Serving never stops: the gate holds
        collection ops for the duration (measured ~1 s on the 63 MB live store)."""
        return await self._physical_erase(list(tokens))

    def _texts_for_ids_sync(self, ids: list[str]) -> list[str]:
        col = self._collection()
        out: list[str] = []
        for i in range(0, len(ids), 100):
            got = col.get(ids=ids[i:i + 100], include=["documents"])
            out.extend(str(d) for d in (got.get("documents") or []) if d)
        return out

    def _owned_rows_sync(self, user_id: str, ids: list[str]) -> tuple[list[str], list[str]]:
        """``(ids, texts)`` of the rows among ``ids`` that ``user_id`` owns - a forget only ever erases the
        caller's own rows (a family-visible row of another member is never theirs to erase)."""
        col = self._collection()
        owned: list[str] = []
        texts: list[str] = []
        for i in range(0, len(ids), 100):
            got = col.get(ids=ids[i:i + 100], include=["documents", "metadatas"])
            for rid, doc, meta in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
                meta = meta or {}
                if meta.get("user_id") == user_id or meta.get("wing") == user_id:
                    owned.append(rid)
                    texts.append(str(doc or ""))
        return owned, texts

    # ---- erase-pending leads (the Memories-page / guardian forget with NO shadow plan) ------------------------------------------
    # A forget deletes rows, their audit trail and then scrubs the store file. With no durable plan, an exception or crash part way
    # (a row deleted before its audit trail, or every row deleted before the scrub) would leave the person's repeat with no row to
    # find. So the ids it is about to erase (ids only, never text) are noted in a small file beside the store BEFORE the first
    # delete, keyed by the row the person asked about, and removed once everything confirmed. No row or audit write: a forget that
    # confirms leaves the store exactly as before.
    _scrub_pending_lock = threading.Lock()

    def _scrub_pending_file(self) -> Path:
        return Path(getattr(self, "_data_dir", _MEMPALACE_DATA)) / "scrub-pending.json"

    def _scrub_pending_edit_sync(self, user_id: str, target: str, ids: Optional[list]) -> bool:
        path = self._scrub_pending_file()
        if not path.parent.is_dir():
            return False        # no store directory (a stand-in store): there is nowhere to note it, as with no note API at all
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "erase pending note")
        with self._scrub_pending_lock:
            try:
                data = json.loads(path.read_text("utf-8"))
            except FileNotFoundError:
                data = {}       # an unreadable note is never overwritten: the leads in it may be the only ones left
            mine = dict(data.get(user_id) or {})
            if ids:
                mine[target] = [str(i) for i in ids]
            else:
                mine.pop(target, None)
            if mine:
                data[user_id] = mine
            else:
                data.pop(user_id, None)
            if data:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data), "utf-8")
                os.replace(tmp, path)
            elif path.exists():
                path.unlink()
        return True

    async def mark_scrub_pending(self, user_id: str, target: str, ids: Iterable[str]) -> Optional[bool]:
        """Note the ``ids`` a forget of ``target`` is about to erase (ids only). True = noted; False = it could not be written;
        None = there is no store directory to note it in (a stand-in store: treated as having no note API)."""
        try:
            return True if await self._run_sync(self._scrub_pending_edit_sync, user_id, target, list(ids)) else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("MEMORY_ERASE_PENDING not noted (%s)", type(exc).__name__)
            return False

    async def clear_scrub_pending(self, user_id: str, target: str) -> None:
        try:
            await self._run_sync(self._scrub_pending_edit_sync, user_id, target, None)
        except Exception as exc:  # noqa: BLE001 - a leftover note only costs one more (idempotent) erase on the next repeat
            logger.warning("MEMORY_ERASE_PENDING not cleared (%s)", type(exc).__name__)

    async def scrub_pending_ids(self, user_id: str, target: str) -> list:
        """The ids noted for ``target`` by an earlier forget that did not finish; [] when none (no note file). RAISES when the note cannot be
        read: the forget then answers "try again", never "gone" over residue that is still there."""
        def read() -> list:
            try:
                data = json.loads(self._scrub_pending_file().read_text("utf-8"))
            except FileNotFoundError:
                return []       # no note file = nothing pending; ANY other failure raises (never "nothing pending")
            return list((data.get(user_id) or {}).get(target) or [])
        return await self._run_sync(read)

    def _delete_audit_for_rows_sync(self, row_ids: list[str], *, user_id: Optional[str] = None) -> int:
        """Delete the per-row audit trail (it carries the row's text in ``before`` / ``after`` and the
        forget note in ``reason``) of rows being erased. Tombstones are never matched: they name no row."""
        col = self._audit_collection()
        n = 0
        for i in range(0, len(row_ids), 100):
            query = {"where": {"mempalace_id": {"$in": row_ids[i:i + 100]}}}
            if user_id is not None:
                query["include"] = ["metadatas"]
            got = col.get(**query)
            ids = list(got.get("ids") or [])
            if user_id is not None:
                ids = [rid for rid, meta in zip(ids, got.get("metadatas") or []) if (meta or {}).get("user_id") == user_id]
            if ids:
                col.delete(ids=ids)
                n += len(ids)
        return n

    async def _undo_night_write(self, user_id: str, ids: Iterable[str], phase: str) -> None:
        """A night write that raced a member erase (``erase_watermark.guarded_write``) is removed through the audited erase, under the
        member's lock this caller already holds. RAISES when it cannot (the row must not quietly stay)."""
        await self.erase_rows(user_id, ids, actor=f"night_undo:{phase}"[:64], reason="night write raced a member erase",
                              lock_held=True, reach_shadow=False, acting=memory_actor.AUTOMATIC)   # the night's own fresh rows, never shadowed; under the memory lock

    @_memory_door.reporting
    async def erase_rows(self, user_id: str, ids: Iterable[str], *, acting: "memory_actor.Acting", actor: str,
                         reason: str = "forgotten by request", gate_held: bool = False, lock_held: bool = False,
                         reach_shadow: bool = True, finish_missing: bool = False) -> dict[str, Any]:
        """HARD-erase specific rows of ONE user, the part of "forgotten means forever" that is the drawers:
        a content-free ``forget_erase`` intent row (counts and short id hashes, never text or name), the
        rows themselves, their per-row audit trail, a ``forget_erase_done`` row, then the physical erase
        (:func:`erase_residue_sync`: free pages, FTS5, write-ahead log, orphan HNSW dirs, verified). Only
        rows ``user_id`` owns are touched. ``reason`` must never carry the forgotten name. Fail-closed: if the
        intent row cannot be written nothing is deleted. ``finish_missing`` is the parked replay: clean the owned audit trail and
        physical residue even when the rows already went, and raise if physical cleanup fails. Returns counts only."""
        memory_actor.check(acting)
        if _memory_door.on(acting):
            # a member's forget with the door on: made first, told afterwards (naming no row: ``memory_door.tell_after``). Only here
            # is ``ids`` copied: off, or for an automatic writer, it is read once below exactly as before the door existed.
            ids = list(ids)
            _memory_door.tell_after(acting, owner=user_id, row=ids[0] if len(ids) == 1 else None)
        self._require(user_id, "user_id is required")
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "erase_rows")
        want = [i for i in dict.fromkeys(str(x) for x in ids) if i]
        if not want:
            return {"rows_removed": 0}
        # LOCK ORDER (the same everywhere): the member's ERASE GATE (user_erase_gate) is never taken while this service's per-member
        # memory lock (_user_locks) is held. The writers hold the gate and THEN take the memory lock (omi_review_apply.approve ->
        # ingest), so the reverse order here deadlocked a pendant approval against a row forget. Every gate-taking eraser therefore
        # runs before the memory lock is taken (or after it is released).
        # ``lock_held``: the caller already holds this member's memory lock (a night write undoing itself inside ingest / review /
        # the candidate write / archive_duplicate:
        # erase_watermark.guarded_write). The lock is not re-entrant, and the registry step is SKIPPED: it takes the erase gate,
        # which must never be taken under the memory lock, and the member erase that triggered the undo clears the member's
        # whole registry itself (delete_user -> memory_value_registry.forget_user, fail closed).
        if reach_shadow:
            # The Zoe OS kernel's record of this member (os_shadow.forget_for_erase): the kernel cannot target one row or turn, so all
            # of the member's MEMORY-area door records go (with a door on and the watch-only shadow off), else, as before, the
            # member's whole record (the shadow's list adds / reminders / alarms may hold the turn's words). FAIL
            # CLOSED, flag on or off (a no-op only with no shadow state at all), OUTSIDE the memory lock like the registry step.
            # ``reach_shadow=False`` only for a system undo of rows the night itself just wrote (never shadowed): see the pin.
            try:
                import os_shadow
                await os_shadow.forget_for_erase(user_id)
            except Exception as exc:
                # not confirmed: the ids are PARKED (pending-erases.json, ids only) so the shadow's replay finishes the erase even
                # if nobody asks again - here, at the one eraser every row forget goes through (a caller may already have hidden them)
                await os_shadow.park_unconfirmed(user_id, rows=want)
                raise MemoryServiceError(f"erase_rows failed: Zoe OS shadow erasure failed ({type(exc).__name__})") from exc
        if not lock_held:
            try:
                # FIRST, fail closed, OUTSIDE the memory lock (it takes the erase gate): the superseded-value registry's entries tied
                # to these rows (migration 0080). Before the owned-rows check, so a retry whose rows already went still clears them.
                # ``gate_held``: a caller INSIDE this member's erase gate (the pendant day review's person / name / recording forgets,
                # via omi_review_apply.unwrite) says so - the gate is not reentrant, and taking it again here would hang that forget
                import memory_value_registry
                await memory_value_registry.erase_for_rows(user_id, want, gate_held=gate_held)
                # ... and the per-person lines written beside these rows (activities, dates, gift ideas, bucket list: by mem_id)
                import person_extractor
                await person_extractor.erase_for_rows(user_id, want)
            except Exception as exc:
                raise MemoryServiceError(f"erase_rows failed: {exc}") from exc
        lock = contextlib.nullcontext() if lock_held else self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            try:
                owned, texts = await self._run_sync(self._owned_rows_sync, user_id, want)
                if not owned:
                    if not finish_missing:
                        return {"rows_removed": 0}
                    # A parked erase can resume after the row delete but before its audit/residue cleanup.
                    audit_removed = await self._run_sync(functools.partial(self._delete_audit_for_rows_sync, user_id=user_id), want)
                    report = await self._physical_erase([])
                    if report.get("ok") is False:
                        raise MemoryServiceError("physical erase did not confirm")
                    return {"rows_removed": 0, "audit_removed": audit_removed, "physical": report}
                try:   # the in-process correction memory naming what these rows said (value_correction; never raises)
                    import value_correction
                    value_correction.forget_in_texts(user_id, texts)
                    import correction_apply
                    correction_apply.clear_pending(user_id)
                except Exception:  # noqa: BLE001
                    pass
                needles = _needles_for_texts(texts) if physical_erase_enabled() else []
                tomb_id = _delete_tombstone_id(user_id, owned)
                await self._run_sync(
                    self._append_audit_sync, tomb_id, user_id, actor, "forget_erase",
                    _delete_tombstone_body(owned), None, reason)
                await self._run_sync(self._delete_ids, owned)
                if finish_missing:
                    audit_removed = await self._run_sync(functools.partial(self._delete_audit_for_rows_sync, user_id=user_id), want)
                else:
                    audit_removed = await self._run_sync(self._delete_audit_for_rows_sync, owned)
                await self._run_sync(
                    self._append_audit_sync, tomb_id, user_id, actor, "forget_erase_done",
                    {"rows_removed": len(owned)}, None, "")
            except Exception as exc:
                raise MemoryServiceError(f"erase_rows failed: {exc}") from exc
            # The erased rows' idempotency keys must not outlive them: left in the fast-path cache, an explicit
            # re-teach of the same words would be dropped as a duplicate of a row that no longer exists.
            self._recent_auto.pop(user_id, None)
            for key in self._seen_keys_by_user.pop(user_id, None) or ():
                self._seen_keys.discard(key)
            report = await self._physical_erase(needles)
            self.last_erase_report = report
            if finish_missing and report.get("ok") is False:
                raise MemoryServiceError("physical erase did not confirm")
            _invalidate_agent_user_facts_cache(user_id)
            return {"rows_removed": len(owned), "audit_removed": audit_removed, "physical": report}

    def _collection_sizes_sync(self) -> dict[str, int]:
        from collections import Counter as _Counter
        col = self._collection()
        result = col.get(include=["metadatas"])
        metas = result.get("metadatas") or []
        counts: _Counter = _Counter()
        for m in metas:
            if not isinstance(m, dict):
                continue
            uid = m.get("user_id") or m.get("wing") or "unknown"
            counts[uid] += 1
        return dict(counts)

    # Internal helpers

    @staticmethod
    def _require(value: Any, msg: str) -> None:
        if not value:
            raise MemoryServiceError(msg)

    @staticmethod
    def _idempotency_key(
        user_id: str,
        turn_id: Optional[str],
        text: str,
        *,
        memory_type: str = "",
        scope: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
    ) -> str:
        # Include the same lane-distinguishing fields _memory_id hashes into the
        # durable row id, so two legitimately distinct memories (same text,
        # different memory_type/scope/entity) don't collide in this cache and
        # have the second one silently dropped.
        basis = (
            f"{user_id}|{turn_id or ''}|{text}|{memory_type or ''}|"
            f"{scope or ''}|{entity_type or ''}|{entity_id or ''}"
        ).encode()
        return hashlib.sha256(basis).hexdigest()

    @staticmethod
    def _validity_span(resolved: Any, source_excerpt: Optional[str], text: str) -> Optional[str]:
        """The words an event time may be read from: the person's own (a user-class write), never a model's."""
        if getattr(resolved, "cls", "") not in (_auth.USER_STATED, _auth.USER_CONFIRMED):
            return None
        return source_excerpt or text

    @staticmethod
    def _build_metadata(
        *,
        user_id: str,
        source: str,
        session_id: Optional[str],
        user_turn_id: Optional[str],
        memory_type: str,
        confidence: float,
        status: str,
        tags: list[str],
        entity_type: Optional[str],
        entity_id: Optional[str],
        expires_at: Optional[str],
        source_excerpt: Optional[str] = None,
        scope: Optional[str] = None,
        extra_metadata: Optional[dict[str, Any]] = None,
        idem_key: str = "",
        text: str = "",
        captured_at: Optional[str] = None,
        validity_span: Optional[str] = None,
    ) -> dict[str, Any]:
        """Build durable metadata for a memory row.

        ``validity_span`` is the PERSON'S OWN words the fact came from (the caller passes it only for a
        user-class write; a model's paraphrase never gets one): an event time stated in it ("since 2018")
        becomes the row's ``valid_from``. Without it ``valid_from`` is the capture time. Two timelines on
        every row, no flag (``memory_temporal``).

        When ``scope`` is None, ``extra_metadata["scope"]`` is promoted to the
        first-class Zoe memory scope and drives legacy visibility mapping.
        """
        _now_dt = datetime.datetime.utcnow()
        if captured_at:   # restore path: keep the original capture instant (see ingest)
            _c, _why = parse_captured_at(captured_at)
            if _c is not None:
                _now_dt = _c
            else:
                # Never silent: a restore that quietly dates a row "now" loses the one thing captured_at is for.
                # Log the SHAPE of the value, never the value (it travels beside the row's text in the caller).
                logger.warning(
                    "memory_service: captured_at ignored (%s), stored as captured now: %s",
                    _why, value_shape(captured_at),
                )
        now = _now_dt.isoformat() + "Z"
        extra = dict(extra_metadata or {})
        # When the person SAID it (``memory_temporal.said_time``), from a writer whose words arrive late (a pendant
        # recording, a nightly re-read of the day). Epoch seconds or ISO-8601; unreadable or in the future -> dropped with a
        # WARNING naming its shape, and the row is ordered by its arrival as before.
        said_raw = extra.pop(_temporal.SAID_AT, None)
        said_ts = _temporal.num(said_raw) if said_raw not in (None, "") else None
        if said_raw not in (None, "") and (said_ts is None or said_ts <= 0
                                           or said_ts > time.time() + FUTURE_SKEW.total_seconds()):
            logger.warning("memory_service: said_at ignored, row ordered by arrival: %s", value_shape(said_raw))
            said_ts = None
        event_scope = _event_scope(scope, extra)
        visibility = _scope_visibility(event_scope)
        md: dict[str, Any] = {
            "user_id": user_id,
            "wing": user_id,
            "room": "conversations",
            "visibility": visibility,
            "memory_type": memory_type,
            "confidence": float(confidence),
            "source": source,
            "status": status,
            "added_by": source,
            "added_at": now,
            # Numeric twin of added_at: chroma `where` compares ($gte/$lt) only
            # ints/floats, so a time-bounded store query needs this field
            # (load_recent_for_prompt). Same instant as added_at.
            "added_ts": _now_dt.replace(tzinfo=datetime.timezone.utc).timestamp(),
            "last_accessed": now,
            "access_count": 0,
            "embedding_model_version": os.environ.get(
                "ZOE_EMBEDDING_MODEL_VERSION", "minilm-v1"
            ),
            "idempotency_key": idem_key,
            "tags": ",".join(tags),
            # Dreaming memory fields (arXiv:2604.20943)
            "concept_tags": "",        # comma-sep entity types/topics (filled by REM pass)
            "related_ids": "",         # comma-sep IDs of semantically related memories
            "unique_query_count": 0,   # distinct queries that have surfaced this memory
            "consolidation_count": 0,  # weekly deep-sleep passes that have touched this memory
        }
        # Validity interval (audit P2.1), unconditional: valid_from = the event time the person stated, else the
        # capture time (learned_at = added_ts). invalid_at is written when the row is superseded or archived.
        # A row stamped with when it was SAID (the pendant, the nightly digest, the live turn digest - all flag on only) became true
        # then, not when it arrived: "yesterday" / "last March" are read from the HOUSEHOLD's calendar day of that moment, so a
        # turn said at 23:59 and processed at 00:01 keeps its day, and an early-morning turn is not read against the UTC day
        # before. An unstamped row (every flag-off write) keeps main's reference: the capture instant, UTC.
        said_dt = (datetime.datetime.fromtimestamp(said_ts, _zoe_timezone()).replace(tzinfo=None)
                   if said_ts is not None else _now_dt)
        stated = _temporal.parse_validity(validity_span or "", text, now=said_dt) if validity_span else _temporal.Validity()
        md.update(_temporal.stamp(stated, said_ts if said_ts is not None else md["added_ts"]))
        if said_ts is not None:
            md[_temporal.SAID_AT] = said_ts
        if session_id:
            md["session_id"] = session_id
        if user_turn_id:
            md["user_turn_id"] = user_turn_id
        if entity_type:
            md["entity_type"] = entity_type
        if entity_id:
            md["entity_id"] = entity_id
        if expires_at:
            md["expires_at"] = _normalize_expires_at(expires_at)
        # Every write path (ingest, review edit, carry-forward) builds metadata
        # here, so the excerpt is scrubbed at this one boundary — no caller can
        # store raw text by skipping its own scrub.
        excerpt = scrub_source_excerpt(source_excerpt)
        if excerpt:
            md["source_excerpt"] = excerpt
        if event_scope:
            md["scope"] = str(event_scope)
        _promote_event_metadata(md, extra)
        if source == "curator":
            # the curated stamps (``memory_curation``): who added it, when, how, its category - first-class, never candidate_*
            for key in CURATED_KEYS:
                if extra.get(key) is not None:
                    md[key] = _metadata_value(extra.pop(key))
        for key, value in extra.items():
            target_key = f"candidate_{key}"
            if target_key in md or value is None:
                continue
            md[target_key] = _metadata_value(value)
        # Importance (3b): score high-stakes content (allergy/med/dietary/vital-id)
        # so the 2a hybrid importance arm can rank it up. Only written when > 0, so
        # ordinary facts carry no `importance` key and the arm stays a no-op for
        # them. Guarded on absence so a promoted event field is never clobbered.
        if "importance" not in md:
            imp = score_importance(text)
            if imp > 0.0:
                md["importance"] = imp
        # Sensitivity class (restraint.py, ZOE_RESTRAINT): decided here, in code, from the row's own
        # structured signals and stored beside the row. A reader trusts it only while its version and
        # text hash match (invalidate, never delete). No-op with the flag off.
        import restraint

        restraint.stamp(md, text)
        # Recall-gate triggers (recall_gate.py, ZOE_RECALL_GATE): names, distinctive keys, clock times and a routine flag derived from
        # the row's own text at write time, stored beside the row; a reader trusts them only while version and hash match. No-op when off.
        import recall_gate

        recall_gate.stamp(md, text)
        return md

    def _note_recent_auto(self, user_id: str, mem_id: str, text: str) -> None:
        if _night_dry_run.active():                  # a practice ingest stores nothing: no process-wide trace of it either
            return
        now = time.monotonic()
        rows = [r for r in self._recent_auto.get(user_id, ()) if now - r[0] <= _RECENT_AUTO_TTL_S]
        rows.append((now, mem_id, text))
        self._recent_auto[user_id] = rows[-_RECENT_AUTO_MAX:]

    async def _recent_paraphrase(self, user_id: str, text: str) -> bool:
        """True when a row an automatic writer stored within ``_RECENT_AUTO_TTL_S`` says the same thing (and is still approved)."""
        now = time.monotonic()
        try:   # a filed emergency event is the same record as another only by (person, kind, date), never by word overlap (QA round 10a)
            import medical_safety as _ms

            ev = _ms.event_key(text)
        except Exception:  # noqa: BLE001
            _ms, ev = None, None
        for ts, mem_id, stored in reversed(self._recent_auto.get(user_id, ())):
            if now - ts > _RECENT_AUTO_TTL_S:
                continue
            sk = _ms.event_key(stored) if ev is not None else None
            if not ((ev == sk) if (ev is not None and sk is not None) else _is_paraphrase(text, stored)):
                continue
            try:
                row = await self._run_sync(self._get_sync, mem_id)
            except Exception:  # noqa: BLE001 - unreadable: store (duplicates over lost facts)
                return False
            if row is not None and str(row.metadata.get("status", "") or "").strip().lower() == "approved":
                return True
        return False

    def _remember_seen_key(self, user_id: str, idem_key: str) -> None:
        """Add an idempotency key to the fast-path cache, tracked by user_id
        so delete_user() can purge it (see _seen_keys_by_user)."""
        if not _night_dry_run.active():
            self._seen_keys.add(idem_key, user_id)
        self._seen_keys_by_user.setdefault(user_id, set()).add(idem_key)

    def _on_seen_key_evicted(self, idem_key: str, user_id: Any) -> None:
        """Keep _seen_keys_by_user in sync when _seen_keys evicts an old key,
        so the per-user index cannot grow beyond the live cache."""
        keys = self._seen_keys_by_user.get(user_id)
        if keys is None:
            return
        keys.discard(idem_key)
        if not keys:
            self._seen_keys_by_user.pop(user_id, None)

    # Statuses that mean "a candidate reached ingest and was NOT written": counted in the
    # durable reject ledger (memory_reject_ledger) so the nightly summary can say why an
    # ingest left no row. ``error`` is separate (a failed write is loud, never a reject).
    _REFUSED_STATUSES = frozenset({"opt_out", "pii_reject", "tombstone_drop", "forgotten_drop", "dedup", GUEST_DROP,
                                 "identity_drop", "emergency_unfiled"})

    def _bump(self, status: str, source: str) -> None:
        if _METRICS_OK and not _night_dry_run.active():
            memory_write_count.labels(source=source, status=status).inc()
        if status in self._REFUSED_STATUSES:
            try:
                from memory_reject_ledger import record_reject
                record_reject(source, status, gate=False)
            except Exception:  # noqa: BLE001
                pass

    async def _graph_depth_by_pid(self, query: str, user_id: str) -> dict[str, int]:
        """Best-effort relationship-graph neighbourhood for the query's person.

        Returns ``{people.id: depth}`` (start person at depth 0, direct relations
        at 1, friend-of at 2) for the 7th ``_semantic_search`` blend signal.
        Gated behind BOTH ``ZOE_RELATIONSHIP_GRAPH_ENABLED`` and
        ``ZOE_GRAPH_RECALL_BOOST`` (default OFF); either off ⇒ ``{}`` with zero
        DB work, so the boost stays off the hot path. Any failure ⇒ ``{}`` ⇒ no
        boost — never crashing or slowing a turn. Reuses the ambiguity-safe
        ``_resolve_unique_person_uuid`` resolver (no new NLU model) so an
        ambiguous query fragment skips the boost rather than boosting the wrong
        person.
        """
        try:
            import relationship_graph

            if not (
                relationship_graph.relationship_graph_enabled()
                and _graph_recall_boost_enabled()
            ):
                return {}
            names = _candidate_person_names(query)
            if not names:
                return {}

            from db_pool import get_db_ctx
            from memory_extractor import _resolve_unique_person_uuid

            async with get_db_ctx() as db:
                start_pid = None
                # Ambiguity-safe resolution: `_resolve_unique_person_uuid` links
                # ONLY on an unambiguous match (unique exact name, or a single
                # whole-token substring hit), else None. The loose
                # `_resolve_person_uuid` (substring LIKE, first row) would boost
                # the WRONG person's neighbourhood on an ambiguous fragment
                # ("Ali" vs {Alice, Alison}); don't guess — skip the boost.
                for name in names:
                    start_pid = await _resolve_unique_person_uuid(name, user_id, db)
                    if start_pid:
                        break
                if not start_pid:
                    return {}
                neighbors = await relationship_graph.neighbors(
                    db, user_id, start_pid, max_depth=2, limit=32
                )
            depth_by_pid: dict[str, int] = {start_pid: 0}
            for n in neighbors:
                pid = n.get("person_id")
                if pid is None:
                    continue
                try:
                    depth_by_pid[pid] = int(n.get("depth", 1))
                except (TypeError, ValueError):
                    depth_by_pid[pid] = 1
            return depth_by_pid
        except Exception as exc:  # best-effort: never break or slow a turn
            logger.debug("memory_service: graph recall boost skipped: %s", exc)
            return {}

    @staticmethod
    async def _run_sync(fn, *args):
        # Every executor call holds a collection lease for its whole duration, so the
        # index compaction can drain in-flight work before it swaps the collection.
        loop = asyncio.get_event_loop()
        import night_dry_run    # run_in_executor does not copy the context: a practice run's mode goes with the call (carry)
        return await loop.run_in_executor(None, night_dry_run.carry(_leased_call), fn, *args)

    def _track_background_task(self, coro, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)

        def _done(done: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(done)
            if done.cancelled():
                return
            try:
                exc = done.exception()
            except Exception:
                logger.warning("memory_service: background task inspection failed", exc_info=True)
                return
            if exc is not None:
                logger.warning(
                    "memory_service: background task %s failed",
                    name,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_done)
        return task

    def _collection(self):
        return get_drawers_collection(self._data_dir)

    def _audit_collection(self):
        return _palace_client(self._data_dir).get_or_create_collection(_AUDIT_COLLECTION)

    def _update_row(self, mem_id: str, text: str, metadata: dict[str, Any]) -> None:
        """Rewrite an EXISTING row; a row that is gone stays gone (Chroma ``update`` skips unknown ids, unlike ``upsert``). For a
        modification a night pass made from a row it read earlier: an erase in another process may have removed it meanwhile."""
        assert_write_allowed(
            getattr(self, "_data_dir", _MEMPALACE_DATA), str(metadata.get("user_id") or metadata.get("wing") or ""), "row write")
        col = self._collection()
        if callable(getattr(col, "update", None)):
            col.update(ids=[mem_id], documents=[text], metadatas=[metadata])
        elif (col.get(ids=[mem_id], include=[]).get("ids") or []):      # a store without update (a lab stand-in): only an existing row
            col.upsert(ids=[mem_id], documents=[text], metadatas=[metadata])

    def _write_row(self, mem_id: str, text: str, metadata: dict[str, Any]) -> None:
        assert_write_allowed(
            getattr(self, "_data_dir", _MEMPALACE_DATA), str(metadata.get("user_id") or metadata.get("wing") or ""), "row write")
        col = self._collection()
        col.upsert(ids=[mem_id], documents=[text], metadatas=[metadata])

    @staticmethod
    def _scope_where(user_id: str) -> dict[str, Any]:
        return {"$or": [{"user_id": user_id}, {"wing": user_id}, {"visibility": "family"}]}

    def _visible_rows(self, user_id: str, now: datetime.datetime) -> list[MemoryRef]:
        """Every row this user may read (unexpired, visible, status-visible) —
        the shared filter under both the ranked and the recency reads."""
        col = self._collection()
        result = col.get(
            where=self._scope_where(user_id),
            include=["documents", "metadatas"],
        )
        return self._filter_visible(result, user_id, now)

    @staticmethod
    def _filter_visible(
        result: Mapping[str, Any], user_id: str, now: datetime.datetime
    ) -> list[MemoryRef]:
        docs = result.get("documents") or []
        metas = result.get("metadatas") or []
        ids = result.get("ids") or []
        filtered: list[MemoryRef] = []
        for rid, doc, meta in zip(ids, docs, metas):
            if not isinstance(meta, dict):
                meta = {}
            expires = meta.get("expires_at")
            if expires and _memory_expired(expires, now):
                continue
            if not _memory_visible_to_user(meta, user_id):
                continue
            if not _memory_status_visible(meta):
                continue
            filtered.append(MemoryRef(id=rid, text=doc or "", metadata=dict(meta)))
        return filtered

    def _metadata_read(self, user_id: str, limit: int) -> list[MemoryRef]:
        now = datetime.datetime.now(datetime.timezone.utc)
        filtered = self._visible_rows(user_id, now)

        import math
        HALF_LIFE_DAYS = 70.0
        LAMBDA = math.log(2) / HALF_LIFE_DAYS

        def _score(ref: MemoryRef) -> tuple[float, str]:
            md = ref.metadata
            try:
                conf = float(md.get("confidence", 0.7) or 0.7)
            except (TypeError, ValueError):
                conf = 0.7
            try:
                access_count = int(md.get("access_count", 0) or 0)
            except (TypeError, ValueError):
                access_count = 0
            added_at = md.get("added_at") or ""
            try:
                dt = _parse_aware_datetime(added_at)
                age_days = max(0.0, (now - dt).total_seconds() / 86400.0) if dt else 0.0
            except Exception:
                age_days = 0.0
            score = conf * math.exp(-LAMBDA * age_days) + 0.1 * math.log1p(access_count)
            return (score, added_at)

        filtered.sort(key=_score, reverse=True)
        return filtered[:limit]

    def _recent_read(
        self, user_id: str, window_s: float, limit: int, emotional_first: bool
    ) -> list[MemoryRef]:
        """Visible rows added within ``window_s``, selected emotional-first (when
        asked) then newest, at most ``limit``.

        The time bound and a hard row cap (``_RECENT_SCAN_CAP``) go INTO the
        store query via the numeric ``added_ts`` field, so the read is bounded on
        a large store. Ordering happens over the whole bounded candidate set,
        BEFORE truncation — so a burst of ordinary captures after a worry cannot
        push the worry out. Trade-offs, both deliberate:
          * chroma cannot sort, so if one user has more than _RECENT_SCAN_CAP
            rows inside the window the store picks which of them come back;
          * rows written before ``added_ts`` existed (or by a writer that does
            not set it) are invisible to the bounded query. When it finds
            NOTHING, the read falls back to the full visible-row scan filtered
            by ``added_at`` — the same scan ``load_for_prompt`` makes every
            turn — so a user whose recent rows predate the field still gets
            continuity. The composer also merges the ranked rows.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        cutoff = now - datetime.timedelta(seconds=window_s)
        col = self._collection()
        result = col.get(
            where={"$and": [
                self._scope_where(user_id),
                {"added_ts": {"$gte": cutoff.timestamp()}},
            ]},
            include=["documents", "metadatas"],
            limit=_RECENT_SCAN_CAP,
        )
        rows = self._filter_visible(result, user_id, now)
        if not rows:
            rows = self._visible_rows(user_id, now)  # legacy rows without added_ts
        dated: list[tuple[datetime.datetime, MemoryRef]] = []
        for ref in rows:
            try:
                dt = _parse_aware_datetime(ref.metadata.get("added_at") or "")
            except Exception:
                dt = None
            if dt is not None and dt >= cutoff:
                dated.append((dt, ref))
        if emotional_first:
            dated.sort(key=lambda p: (is_emotional_memory(p[1]), p[0]), reverse=True)
        else:
            dated.sort(key=lambda p: p[0], reverse=True)
        return [ref for _, ref in dated[:limit]]

    @staticmethod
    def _valid_as_of(col: Any, md: Mapping[str, Any], ts: float) -> bool:
        """Was this row true at ``ts``? (``memory_temporal.valid_at``; a superseded row from before ``invalid_at`` was
        stamped ends where its successor began, looked up here.)"""
        successor_start = None
        if (str(md.get("status") or "") == "superseded" and _temporal.row_end(md) is None
                and md.get("superseded_by_id")):
            got = col.get(ids=[str(md["superseded_by_id"])], include=["metadatas"])
            metas = got.get("metadatas") or []
            successor_start = _temporal.row_start(metas[0] or {}) if metas else None
        return _temporal.valid_at(md, ts, successor_start=successor_start)

    def _semantic_search(
        self,
        query: str,
        user_id: str,
        limit: int,
        depth_by_pid: dict[str, int] | None = None,
        as_of_ts: float | None = None,
    ) -> list[MemoryRef]:
        col = self._collection()
        where = {"$or": [{"user_id": user_id}, {"wing": user_id}, {"visibility": "family"}]}
        now = datetime.datetime.now(datetime.timezone.utc)
        hits: list[MemoryRef] = []
        seen: set[str] = set()

        def _collect(result: dict) -> None:
            ids = (result.get("ids") or [[]])[0]
            docs = (result.get("documents") or [[]])[0]
            metas = (result.get("metadatas") or [[]])[0]
            distances = (result.get("distances") or [[]])[0]
            for rid, doc, meta, dist in zip(ids, docs, metas, distances):
                if rid in seen:
                    continue
                md = dict(meta) if isinstance(meta, dict) else {}
                expires = md.get("expires_at")
                if expires and _memory_expired(expires, now):
                    continue
                if not _memory_visible_to_user(md, user_id):
                    continue
                if as_of_ts is None:
                    if not _memory_status_visible(md):
                        continue
                elif not self._valid_as_of(col, md, as_of_ts):
                    continue
                seen.add(rid)
                hits.append(MemoryRef(id=rid, text=doc or "", metadata=md, score=float(dist or 0.0)))

        # Order matters (measured 2026-10-04, day-sim ask 4 after the first fallback shipped):
        # the owner-filtered HNSW query can come back FULL BUT WRONG — hnswlib fills ``ef``
        # with the allowed rows it happens to meet while the asked-about rows sit behind
        # tombstones (demo churn: 1,591 elements for 258 live rows), so a "short result"
        # trigger never fires. Query UNFILTERED first (an over-fetch capped at the
        # collection size; at palace scale this is a few hundred rows) and apply the same
        # visibility / status / expiry rules in Python; the filtered query only
        # supplements when the owner's visible rows are still fewer than ``limit``.
        # NEVER call ``col.count()`` here: chroma 1.5.9's Rust client wedged the whole
        # service on 2026-10-04 08:07 (one worker blocked in ``rust.py:_count`` while a
        # concurrent query/ingest held the other side; every later memory call queued
        # behind it, /readyz stopped answering). Reproduced on a palace copy with two
        # searchers + two writers; without the count the same run completes. The index
        # caps ``k`` at its own size, so a fixed over-fetch is safe at any store size.
        # The query text is embedded ONCE and the vector is handed to both queries (speed audit
        # 2026-11-14 A4): each ``query_texts`` call would run the MiniLM on the same text again.
        q_emb = _query_embeddings_once(col, query)
        q_arg = {"query_embeddings": q_emb} if q_emb is not None else {"query_texts": [query]}
        _collect(col.query(
            **q_arg,
            n_results=max(limit * 20, 200),
            include=["documents", "metadatas", "distances"],
        ))
        wide = len(hits)
        if len(hits) < limit:
            _collect(col.query(
                **q_arg,
                n_results=max(limit * 3, limit),
                where=where,
                include=["documents", "metadatas", "distances"],
            ))
            logger.info("MEMORY_SEARCH_SUPPLEMENT user=%s unfiltered_visible=%d limit=%d "
                        "filtered_added=%d", user_id, wide, limit, len(hits) - wide)
        # MEMORY_SEARCH_EMBED_SUMMARY (A4's live number): query embeds per search = 1 when the vector was reused, else one per
        # query_texts call. Counters only; a line at most every 10 min (perf_summary).
        if _SEARCH_EMBED_SUMMARY is not None:
            _queries = 2 if wide < limit else 1
            _SEARCH_EMBED_SUMMARY.add(searches=1, embeds=1 if q_emb is not None else _queries, reused=q_emb is not None)

        # Re-rank by blending semantic distance with hotness signals.
        # load_for_prompt already does this for the metadata-only path; here we
        # apply the same principle so frequently-accessed memories about known
        # people/topics surface ahead of semantically-close but cold newcomers.
        # Formula: relevance = (1 / (1 + dist)) * conf * decay + 0.05 * log1p(access)
        # The dist→relevance inversion means lower L2 distance → higher score.
        _LAMBDA = math.log(2) / 70.0  # 70-day half-life, same as load_for_prompt
        _HOTNESS_WEIGHT = float(os.environ.get("ZOE_SEARCH_HOTNESS_WEIGHT", "0.05"))

        # Increment 2a: hybrid boosts, flag-gated (default OFF). OFF is a true
        # no-op — the boost term below is skipped entirely and ordering is
        # byte-for-byte the pre-2a semantic+hotness behaviour.
        _hybrid_on = _hybrid_retrieval_enabled()
        _query_tokens = _hybrid_tokens(query) if _hybrid_on else set()

        # Increment 2b: graph-adjacency boost. ``depth_by_pid`` is populated by
        # the async ``search`` caller ONLY when both graph flags are on (else it
        # is empty/None). When empty the 7th term is skipped entirely, so OFF is
        # byte-for-byte identical to the pre-2b ordering.
        _graph_on = bool(depth_by_pid)
        _graph_weight = 0.0
        if _graph_on:
            # A malformed weight must disable ONLY the graph term — never raise
            # out of the blend into search()'s catch-all, which would drop every
            # semantic result. Fall back to the default on a bad value.
            try:
                _graph_weight = float(
                    os.environ.get("ZOE_GRAPH_RECALL_WEIGHT", _GRAPH_RECALL_WEIGHT_DEFAULT)
                )
            except (TypeError, ValueError):
                logger.warning(
                    "memory_service: invalid ZOE_GRAPH_RECALL_WEIGHT; using default %.2f",
                    _GRAPH_RECALL_WEIGHT_DEFAULT,
                )
                _graph_weight = _GRAPH_RECALL_WEIGHT_DEFAULT

        def _blend(ref: MemoryRef) -> float:
            md = ref.metadata
            dist = ref.score
            try:
                conf = float(md.get("confidence", 0.7) or 0.7)
            except (TypeError, ValueError):
                conf = 0.7
            try:
                access_count = int(md.get("access_count", 0) or 0)
            except (TypeError, ValueError):
                access_count = 0
            added_at = md.get("added_at") or ""
            try:
                dt = _parse_aware_datetime(added_at)
                age_days = max(0.0, (now - dt).total_seconds() / 86400.0) if dt else 0.0
            except Exception:
                age_days = 0.0
            # A fact the OWNER stated is durable: it does not become less true, or less relevant to a question about it,
            # with age (audit P2.4; ZMB L: with the 70-day half-life the older of two facts the owner told Zoe
            # was buried under last week's chatter, and a two-fact question lost it). Model-written rows and
            # moods still decay.
            decays = not _durable_user_fact(md, ref.text)
            semantic = (1.0 / (1.0 + dist)) * conf * (math.exp(-_LAMBDA * age_days) if decays else 1.0)
            hotness  = _HOTNESS_WEIGHT * math.log1p(access_count)
            base = semantic + hotness
            # 7th signal: relationship-graph adjacency. depth 0 = the person the
            # query is about, 1 = a direct relation, 2 = friend-of. This surfaces
            # facts stored under a *connected* person (the multi-hop win) that
            # vector distance alone misses. Skipped whole when the graph flags
            # are off (``_graph_on`` false), keeping OFF byte-identical.
            graph = 0.0
            if _graph_on:
                entity_id = md.get("entity_id")
                if entity_id in depth_by_pid:
                    graph = _graph_weight * (1.0 / (1 + depth_by_pid[entity_id]))
            if not _hybrid_on:
                return base + graph if _graph_on else base
            # 1) Keyword/lexical boost — primary fix for 0-hit semantic misses.
            keyword = _HYBRID_KEYWORD_WEIGHT * _hybrid_keyword_overlap(
                _query_tokens, ref.text
            )
            # 2) Temporal-proximity boost — mild, exponential decay on age.
            recency = _HYBRID_RECENCY_WEIGHT * math.exp(-_HYBRID_RECENCY_LAMBDA * age_days)
            # 3) Preference/importance boost — memory_type / importance signal.
            #    `importance` is not currently written to metadata, so that arm
            #    stays a no-op until a producer emits it; the memory_type arm is
            #    active (values like "preference"/"person").
            pref_signal = 0.0
            if str(md.get("memory_type", "")).lower() in _HYBRID_PREFERENCE_TYPES:
                pref_signal = 1.0
            else:
                try:
                    importance = float(md.get("importance", 0.0) or 0.0)
                except (TypeError, ValueError):
                    importance = 0.0
                pref_signal = max(0.0, min(1.0, importance))
            preference = _HYBRID_PREFERENCE_WEIGHT * pref_signal
            hybrid = base + keyword + recency + preference
            return hybrid + graph if _graph_on else hybrid

        hits.sort(key=_blend, reverse=True)
        return hits[:limit]

    def _list_ids_for_user(self, user_id: str) -> list[str]:
        col = self._collection()
        result = col.get(
            where={"$or": [{"user_id": user_id}, {"wing": user_id}]},
            include=[],
        )
        return list(result.get("ids") or [])

    def _delete_ids(self, ids: list[str]) -> None:
        self._drop_pending_ticks(ids)   # no deferred access tick outlives the row (ZOE_MEMORY_TICK_DEFER_S)
        col = self._collection()
        col.delete(ids=ids)

    def _delete_audit_for_user_sync(self, user_id: str) -> int:
        col = self._audit_collection()
        # The ``delete_user`` / ``forget_erase`` (+ ``_done``) rows are the record OF the removal — they outlive it.
        result = col.get(where={"$and": [{"user_id": user_id},
                                         {"action": {"$nin": ["delete_user", "delete_user_done", "forget_erase", "forget_erase_done"]}}]})
        ids = list(result.get("ids") or [])
        if ids:
            col.delete(ids=ids)
        return len(ids)

    def _list_by_status_sync(self, user_id: str, status: str, include_expired: bool = False) -> list[MemoryRef]:
        col = self._collection()
        result = col.get(
            where={
                "$and": [
                    {"$or": [{"user_id": user_id}, {"wing": user_id}]},
                    {"status": status},
                ]
            },
            include=["documents", "metadatas"],
        )
        ids = result.get("ids") or []
        docs = result.get("documents") or []
        metas = result.get("metadatas") or []
        now = datetime.datetime.now(datetime.timezone.utc)
        keep = []
        for rid, doc, meta in zip(ids, docs, metas):
            md = dict(meta) if isinstance(meta, dict) else {}
            expires = md.get("expires_at")
            if expires and not include_expired and _memory_expired(expires, now):
                continue
            keep.append((rid, doc, md))
        ids = [r[0] for r in keep]
        docs = [r[1] for r in keep]
        metas = [r[2] for r in keep]
        rows = [
            MemoryRef(id=rid, text=doc or "", metadata=dict(meta) if isinstance(meta, dict) else {})
            for rid, doc, meta in zip(ids, docs, metas)
        ]
        rows.sort(key=lambda r: r.metadata.get("added_at", ""), reverse=True)
        return rows

    def _list_own_by_status_sync(self, user_id: str, status: str, include_expired: bool = False) -> list[MemoryRef]:
        result = self._collection().get(where={"$and": [{"user_id": user_id}, {"status": status}]},
                                        include=["documents", "metadatas"])
        now = datetime.datetime.now(datetime.timezone.utc)
        rows = []
        for rid, doc, meta in zip(result.get("ids") or [], result.get("documents") or [], result.get("metadatas") or []):
            md = dict(meta) if isinstance(meta, dict) else {}
            expires = md.get("expires_at")
            if expires and not include_expired and _memory_expired(expires, now):
                continue
            rows.append(MemoryRef(id=rid, text=doc or "", metadata=md))
        return rows

    def _list_all_rows_sync(self, user_id: str, include_expired: bool = False) -> list[MemoryRef]:
        col = self._collection()
        # Metadata FIRST, no documents: a row whose ``wing`` matches while its ``user_id`` names another member is dropped here, so
        # no other member's words are ever fetched into this request. Only the owner's own ids then have their documents read.
        head = col.get(where={"$or": [{"user_id": user_id}, {"wing": user_id}]}, include=["metadatas"])
        own = [rid for rid, meta in zip(head.get("ids") or [], head.get("metadatas") or [])
               if str(((meta or {}).get("user_id") or (meta or {}).get("wing") or "")).strip().lower() == user_id.strip().lower()]
        now = datetime.datetime.now(datetime.timezone.utc)
        rows = []
        for i in range(0, len(own), 200):
            got = col.get(ids=own[i:i + 200], include=["documents", "metadatas"])
            for rid, doc, meta in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
                md = dict(meta) if isinstance(meta, dict) else {}
                expires = md.get("expires_at")
                if expires and not include_expired and _memory_expired(expires, now):
                    continue
                rows.append(MemoryRef(id=rid, text=doc or "", metadata=md))
        rows.sort(key=lambda r: r.metadata.get("added_at", ""), reverse=True)
        return rows

    def _list_curated_sync(self, user_id: str, keep: Optional[Callable[[MemoryRef], bool]] = None) -> list[MemoryRef]:
        # metadata first, as ``_list_all_rows_sync``: another member's words are never fetched into this request
        col = self._collection()
        head = col.get(where={"$and": [{"$or": [{"user_id": user_id}, {"wing": user_id}]}, {"origin": "curator"}]}, include=["metadatas"])
        own = [rid for rid, meta in zip(head.get("ids") or [], head.get("metadatas") or [])
               if str(((meta or {}).get("user_id") or (meta or {}).get("wing") or "")).strip().lower() == user_id.strip().lower()]
        rows = []
        for i in range(0, len(own), 200):
            got = col.get(ids=own[i:i + 200], include=["documents", "metadatas"])
            for rid, doc, meta in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
                ref = MemoryRef(id=rid, text=doc or "", metadata=dict(meta) if isinstance(meta, dict) else {})
                if keep is None or keep(ref):
                    rows.append(ref)
        return rows

    def _update_meta_sync(self, mem_id: str, md: dict[str, Any]) -> None:
        if not _memory_status_visible(md):
            self._drop_pending_ticks([mem_id])   # moved out of the readable statuses: no queued tick lands on it
        self._collection().update(ids=[mem_id], metadatas=[md])

    def _operator_rows_sync(self, user_id: str) -> list[MemoryRef]:
        col = self._collection()
        result = col.get(
            where={"$and": [
                {"$or": [{"user_id": user_id}, {"wing": user_id}]},
                {"status": "approved"},
                # the rows a direct user write answers to: an operator cleanup, and a CURATED row (owner D9)
                {"$or": [{"authority_class": _auth.OPERATOR}, {"authority_class": _auth.CURATED}]},
            ]},
            include=["documents", "metadatas"],
        )
        return [
            MemoryRef(id=rid, text=doc or "", metadata=dict(meta) if isinstance(meta, dict) else {})
            for rid, doc, meta in zip(result.get("ids") or [], result.get("documents") or [],
                                      result.get("metadatas") or [])
            if isinstance(meta, dict) and meta.get("authority_class") in (_auth.OPERATOR, _auth.CURATED)
        ]

    def _get_own_row_sync(self, row_id: str, user_id: str) -> Optional[MemoryRef]:
        got = self._collection().get(ids=[row_id], where=own_row_where(user_id), include=["documents", "metadatas"])
        for rid, doc, meta in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
            if rid == row_id:
                return MemoryRef(id=rid, text=doc or "", metadata=dict(meta) if isinstance(meta, dict) else {})
        return None

    def _get_sync(self, mem_id: str) -> Optional[MemoryRef]:
        col = self._collection()
        result = col.get(ids=[mem_id], include=["documents", "metadatas"])
        ids = result.get("ids") or []
        docs = result.get("documents") or []
        metas = result.get("metadatas") or []
        if not ids:
            return None
        meta = metas[0] if isinstance(metas[0], dict) else {}
        return MemoryRef(id=ids[0], text=docs[0] or "", metadata=dict(meta))

    @staticmethod
    def _unpack_tags(raw: Any) -> list[str]:
        if not raw:
            return []
        if isinstance(raw, list):
            return [str(t) for t in raw if t]
        return [t for t in str(raw).split(",") if t]

    def _export_rows(self, user_id: str) -> list[dict[str, Any]]:
        col = self._collection()
        result = col.get(
            where={"$or": [{"user_id": user_id}, {"wing": user_id}]},
            include=["documents", "metadatas"],
        )
        ids = result.get("ids") or []
        docs = result.get("documents") or []
        metas = result.get("metadatas") or []
        return [
            {"id": rid, "text": doc, "metadata": meta}
            for rid, doc, meta in zip(ids, docs, metas)
        ]

    def _schedule_tick(self, user_id: str, ids: list[str], *, name: str, query: Optional[str] = None) -> None:
        """The access tick of one prompt read (``load_for_prompt`` / ``search``).

        ``ZOE_MEMORY_TICK_DEFER_S`` unset / 0 (the default): the tick starts at once, exactly as before. Set: the tick is
        queued per user and ONE coalesced write runs after the delay (then waits, bounded, while a prompt read is in
        flight). Why: started at once, a packet's first read's tick (a chroma get + metadata update) writes while the
        packet's next read runs, and the reads queue behind the writes - measured on a synthetic 1,500-row throwaway palace
        (memory_for_prompt as the seam's household fallback calls it, database blocked): p50 78-110 ms with ticks at once
        vs 44-58 ms without, against the fallback's 0.40 s budget. Coalescing keeps a burst of packets (the harness, a busy
        household) to one write per user instead of two per packet. Same final metadata: ``access_count`` +1 per read that
        returned the row, the same distinct-query bookkeeping; only ``last_accessed`` is the flush time."""
        import night_dry_run
        if night_dry_run.skip("memory.tick_access"):     # a night job's practice run: the tick is a write, suppressed at its source
            return
        delay = _tick_defer_s()
        if delay <= 0.0:
            coro = self._tick_access(user_id, ids) if query is None else self.tick_access(user_id, ids, query=query)
            self._track_background_task(coro, name=name)
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return   # no loop to flush on (a sync caller): the tick is best-effort and is dropped, never left queued
        qh = _tick_query_hash(query) if query else None
        with self._pending_lock:
            pend = self._pending_ticks.get(user_id)
            start = pend is None
            if start:
                pend = self._pending_ticks[user_id] = {}
            for rid in ids:
                entry = pend.setdefault(rid, [0, []])
                entry[0] += 1
                if qh and qh not in entry[1]:
                    entry[1].append(qh)
        if start:
            task = self._track_background_task(self._flush_ticks_later(user_id, delay), name="memory_tick_access_coalesced")

            def _on_done(t: "asyncio.Task[Any]", u: str = user_id, owned: dict = pend) -> None:
                # cancelled before it ever ran (shutdown): its finally never ran, so drop THIS queue here - a queue left
                # behind would make every later read of the user join a batch nobody flushes
                if t.cancelled():
                    with self._pending_lock:
                        if self._pending_ticks.get(u) is owned:
                            self._pending_ticks.pop(u, None)

            task.add_done_callback(_on_done)

    def _drop_pending_ticks(self, ids: Iterable[str] = (), *, user_id: Optional[str] = None) -> None:
        """Forgotten means forever: a row erased, deleted or moved out of the readable statuses has its queued ticks
        dropped (``user_id``: the user's whole queue). Thread-safe (called from executor threads). Never raises."""
        try:
            drop = {str(i) for i in ids}
            with self._pending_lock:
                if user_id is not None:
                    self._pending_ticks.pop(user_id, None)
                if drop:
                    for pend in self._pending_ticks.values():
                        for rid in drop:
                            pend.pop(rid, None)
        except Exception:  # noqa: BLE001
            pass

    async def _flush_ticks_later(self, user_id: str, delay: float) -> None:
        """Best-effort, never raises. Reads that arrive while waiting join the same write; a read arriving after the
        queue is taken starts the next one. Cancelled (shutdown): the queue is dropped, nothing is written."""
        try:
            await asyncio.sleep(delay)
            waited = 0.0
            while _PROMPT_READS[0] > 0 and waited < _TICK_READ_WAIT_MAX_S:
                await asyncio.sleep(_TICK_READ_POLL_S)
                waited += _TICK_READ_POLL_S
        finally:
            with self._pending_lock:
                pend = self._pending_ticks.pop(user_id, None)
        if not pend:
            return
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:   # the same lock erase_rows / delete_user hold: an erase never interleaves with this write
                await self._run_sync(self._tick_access_batch_sync, pend, user_id)
        except Exception:
            pass

    def _tick_access_batch_sync(self, pend: dict[str, list], user_id: str = "") -> None:
        """``_tick_access_sync`` for many reads at once: per row, ``access_count`` + the number of reads that returned it,
        and each distinct query hash applied with the same capped, never-evicting rule, in arrival order. The rows are
        RE-READ here and only a row the read path would still serve this user is touched (``_filter_visible``: unexpired,
        visible to the user, a readable status) - a row rejected, archived, superseded or forgotten since the read gets
        nothing, and an erased row is simply not returned by the get."""
        if not pend:
            return
        col = self._collection()
        result = col.get(ids=list(pend), include=["documents", "metadatas"])
        now = datetime.datetime.now(datetime.timezone.utc)
        live = {r.id: r.metadata for r in self._filter_visible(result, user_id, now)}
        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        got_ids = [i for i in (result.get("ids") or []) if i in live]
        got_metas = [live[i] for i in got_ids]
        new_metas = []
        for rid, meta in zip(got_ids, got_metas):
            n, hashes = pend.get(rid, [0, []])
            m = dict(meta) if isinstance(meta, dict) else {}
            m["access_count"] = int(m.get("access_count", 0) or 0) + int(n)
            m["last_accessed"] = now_iso
            if hashes:
                seen_hashes = [h for h in (m.get("_query_hashes") or "").split(",") if h]
                for qh in hashes:
                    if qh not in seen_hashes and len(seen_hashes) < _MAX_QUERY_HASHES:
                        seen_hashes.append(qh)
                        m["_query_hashes"] = ",".join(seen_hashes)
                        m["unique_query_count"] = int(m.get("unique_query_count", 0) or 0) + 1
            new_metas.append(m)
        if got_ids:
            col.update(ids=list(got_ids), metadatas=new_metas)   # metadata-only: no re-embed (see _tick_access_sync)

    async def _tick_access(self, user_id: str, ids: Iterable[str]) -> None:
        """Best-effort metadata update - never raises."""
        ids_list = list(ids)
        if not ids_list:
            return
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                await self._run_sync(self._tick_access_sync, user_id, ids_list)
        except Exception:
            pass

    def _tick_access_sync(self, user_id: str, ids: list[str], query_hash: Optional[str] = None) -> None:
        if not ids:
            return
        col = self._collection()
        result = col.get(ids=ids, include=["metadatas"])
        now_iso = datetime.datetime.utcnow().isoformat() + "Z"
        got_ids = result.get("ids") or []
        got_metas = result.get("metadatas") or []
        new_metas = []
        for meta in got_metas:
            m = dict(meta) if isinstance(meta, dict) else {}
            m["access_count"] = int(m.get("access_count", 0) or 0) + 1
            m["last_accessed"] = now_iso
            if query_hash:
                # Track distinct queries that have surfaced this memory. The hash blob
                # is the dedup oracle AND must stay bounded, so it is capped at
                # _MAX_QUERY_HASHES and never evicts. Once saturated we can no longer
                # tell a genuinely new query from one whose hash was already dropped,
                # so unique_query_count FREEZES at the cap rather than re-counting
                # churned-out queries (which would inflate the promotion/diversity
                # signal). It stays a monotonic, non-decreasing count == min(distinct
                # queries, _MAX_QUERY_HASHES); the cap (256) is far above any promotion
                # threshold so freezing loses no real signal.
                seen_hashes = [h for h in (m.get("_query_hashes") or "").split(",") if h]
                if query_hash not in seen_hashes and len(seen_hashes) < _MAX_QUERY_HASHES:
                    seen_hashes.append(query_hash)
                    m["_query_hashes"] = ",".join(seen_hashes)
                    m["unique_query_count"] = int(m.get("unique_query_count", 0) or 0) + 1
            new_metas.append(m)
        if got_ids:
            # Metadata-only write: col.update() omits documents, so Chroma does NOT
            # recompute embeddings. col.upsert() would re-embed every doc on every
            # recall hit just to bump access_count/last_accessed (pure waste).
            col.update(ids=got_ids, metadatas=new_metas)

    async def tick_access(self, user_id: str, ids: list[str], query: Optional[str] = None) -> None:
        """Public method: bump access_count + last_accessed for the given memory IDs.

        If `query` is provided, also increments `unique_query_count` when this query
        is distinct from previously seen queries (via SHA-1 hash tracking).
        """
        if not ids:
            return
        query_hash: Optional[str] = _tick_query_hash(query) if query else None
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                await self._run_sync(self._tick_access_sync, user_id, ids, query_hash)
        except Exception:
            pass

    async def tick_consolidation(self, user_id: str, ids: list[str]) -> None:
        """Increment consolidation_count on the given memory IDs (called by deep-sleep pass)."""
        if not ids:
            return
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                await self._run_sync(self._tick_consolidation_sync, user_id, ids)
        except Exception:
            pass

    def _tick_consolidation_sync(self, user_id: str, ids: list[str]) -> None:
        col = self._collection()
        result = col.get(ids=ids, include=["metadatas"])
        got_ids  = result.get("ids")       or []
        got_metas = result.get("metadatas") or []
        new_metas = []
        for m in got_metas:
            m = dict(m) if m else {}
            m["consolidation_count"] = int(m.get("consolidation_count", 0) or 0) + 1
            new_metas.append(m)
        if got_ids:
            # Metadata-only write (see _tick_access_sync): col.update() skips the
            # embedding recompute that col.upsert() would force on every doc.
            col.update(ids=got_ids, metadatas=new_metas)

    async def relink_entity(
        self, user_id: str, mem_id: str, entity_type: str, entity_id: str,
        *, acting: "memory_actor.Acting"
    ) -> bool:
        """Re-key a still-pending person fact's entity link (metadata-only).

        Used by the idle dream-cycle resolver (``memory_digest``) to promote a
        ``person_pending`` fact to a real ``people.id`` once the contact exists.
        Runs under the SAME per-user lock as ``tick_access`` and re-reads the
        row's current metadata inside the lock, so a concurrent access-tick can't
        clobber the relink (and vice-versa) — only ``entity_type`` / ``entity_id``
        change, every other field is preserved. Uses ``col.update`` (no
        ``documents``) so Chroma keeps the existing embedding (no re-embed).

        Returns True only when a row was actually relinked. No-op (False) when the
        id is unknown, owned by another user, or no longer ``person_pending``
        (idempotent + race-safe).
        """
        memory_actor.check(acting)
        if not user_id or not mem_id:
            return False
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                return bool(
                    await self._run_sync(
                        self._relink_entity_sync, user_id, mem_id, entity_type, entity_id
                    )
                )
        except Exception as exc:
            logger.warning("memory_service: relink_entity failed id=%s: %s", mem_id, exc)
            return False

    def _relink_entity_sync(
        self, user_id: str, mem_id: str, entity_type: str, entity_id: str
    ) -> bool:
        col = self._collection()
        result = col.get(ids=[mem_id], include=["metadatas"])
        got_ids = result.get("ids") or []
        got_metas = result.get("metadatas") or []
        if not got_ids:
            return False
        m = dict(got_metas[0]) if got_metas and got_metas[0] else {}
        # Never relink another user's row (ownerless legacy rows are treated as
        # the caller's, matching the rest of this module's back-compat stance).
        owner = str(m.get("user_id") or "")
        if owner and owner != user_id:
            return False
        # Only a still-pending person fact is eligible — idempotent under a race
        # (a second relink, or one that lost to a concurrent write, is a no-op).
        if str(m.get("entity_type") or "") != "person_pending":
            return False
        m["entity_type"] = entity_type
        m["entity_id"] = entity_id
        col.update(ids=got_ids, metadatas=[m])
        return True

    async def _append_audit(
        self,
        *,
        mem_id: str,
        user_id: str,
        actor: str,
        action: str,
        before: Optional[dict[str, Any]],
        after: Optional[dict[str, Any]],
        reason: str = "",
    ) -> None:
        try:
            await self._run_sync(
                self._append_audit_sync,
                mem_id, user_id, actor, action, before, after, reason,
            )
        except LiveStoreViolation:
            raise  # a guard trip is a configuration bug, never a "best-effort" miss
        except Exception as exc:
            logger.warning("memory_service: audit append failed: %s", exc)

    def _append_audit_sync(
        self,
        mem_id: str,
        user_id: str,
        actor: str,
        action: str,
        before: Optional[dict[str, Any]],
        after: Optional[dict[str, Any]],
        reason: str,
    ) -> None:
        import json as _json
        assert_write_allowed(getattr(self, "_data_dir", _MEMPALACE_DATA), user_id, "audit append")
        col = self._audit_collection()
        audit_id = str(uuid.uuid4())
        summary = f"{action} {mem_id} by {actor} for {user_id}"
        metadata = {
            "mempalace_id": mem_id,
            "user_id": user_id,
            "actor": actor,
            "action": action,
            "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
            "before": _json.dumps(before or {}, default=str)[:4000],
            "after": _json.dumps(after or {}, default=str)[:4000],
            "reason": reason,
        }
        # Audit rows are only ever METADATA-filtered (_delete_audit_for_user_sync
        # uses col.get(where=...)); nothing queries them semantically. Providing
        # an explicit constant embedding skips the per-mutation ONNX MiniLM
        # inference chroma would otherwise run on the summary (opensrc-verified,
        # chromadb 0.6.3 CollectionCommon._validate_and_prepare_upsert_request:
        # embeds only when embeddings is None) and stops the audit HNSW index
        # growing meaningful vectors it will never search. 384-dim matches the
        # collection's existing MiniLM rows; unit-basis (not all-zero) so the
        # vector stays valid under any hnsw space. Memory-pressure profile
        # candidate #5 (docs/knowledge/memory-pressure-profile.md).
        col.upsert(
            ids=[audit_id],
            documents=[summary],
            metadatas=[metadata],
            # fresh list per call: chroma 0.6.3 requires list-of-lists, and a
            # per-call copy means chroma can never mutate the shared constant
            embeddings=[list(_AUDIT_NULL_EMBEDDING)],
        )


    def _entity_ids_sync(self, entity_id: str, user_id: str) -> list[str]:
        col = self._collection()
        results = col.get(
            where={"$and": [
                {"$or": [{"user_id": user_id}, {"wing": user_id}]},
                {"entity_id": entity_id},
            ]},
            include=["metadatas"],
        )
        return results.get("ids", []) if results else []

    def _entity_rows_sync(self, entity_ids: list[str], user_id: str) -> list["MemoryRef"]:
        col = self._collection()
        results = col.get(
            where={"$and": [
                {"$or": [{"user_id": user_id}, {"wing": user_id}]},
                {"entity_id": {"$in": entity_ids}} if len(entity_ids) > 1
                else {"entity_id": entity_ids[0]},
            ]},
            include=["documents", "metadatas"],
        )
        refs: list[MemoryRef] = []
        for i, doc, meta in zip(
            results.get("ids", []),
            results.get("documents", []) or [],
            results.get("metadatas", []) or [],
        ):
            refs.append(MemoryRef(id=i, text=doc or "", metadata=meta or {}))
        return refs

    async def list_by_entity(
        self, user_id: str, entity_ids: list[str], *, status: str = "approved"
    ) -> list["MemoryRef"]:
        """All of a user's rows linked to any of ``entity_ids`` (person uuid or
        pending slug), filtered to ``status``. Used by the person-extractor's
        entity-keyed reconciliation — compact "Name: value" rows have no
        parseable attribute for text reconciliation, so supersession for them
        is decided by linkage + fact kind instead."""
        ids = [e for e in entity_ids if e]
        if not ids:
            return []
        self._require(user_id, "user_id is required")
        try:
            rows = await self._run_sync(self._entity_rows_sync, ids, user_id)
        except Exception as exc:
            logger.debug("list_by_entity failed (%s)", type(exc).__name__)
            return []
        if status:
            rows = [r for r in rows if str(r.metadata.get("status") or "") == status]
        # Expired rows are invisible to every other read path — an expired
        # entity row must not swallow a fresh restatement as a dedup-skip.
        rows = [
            r for r in rows
            if not (r.metadata.get("expires_at")
                    and _memory_expired(r.metadata.get("expires_at")))
        ]
        return rows

    async def archive_by_entity(self, entity_id: str, user_id: str, *, acting: "memory_actor.Acting") -> int:
        """Archive all MemPalace facts for a given entity (e.g. when a person is deleted).

        Queries Chroma for documents whose metadata has entity_id=<entity_id> and
        user_id=<user_id>, then archives each one. Returns count archived.
        """
        memory_actor.check(acting)
        try:
            # Offload the blocking full-collection metadata scan to the executor,
            # matching every other Chroma access in this module — running col.get()
            # directly here would block the event loop.
            ids = await self._run_sync(self._entity_ids_sync, entity_id, user_id)
            archived = 0
            for mem_id in ids:
                try:
                    await self.review(
                        mem_id,
                        decision="archive",
                        actor="system",
                        note="entity_deleted",
                        acting=acting,
                    )
                    archived += 1
                except Exception as exc:
                    logger.debug("archive_by_entity: skip %s: %s", mem_id, exc)
            return archived
        except Exception as exc:
            logger.warning("archive_by_entity failed for entity %s: %s", entity_id, exc)
            return 0


_service_singleton: Optional[MemoryService] = None


def get_memory_service() -> MemoryService:
    global _service_singleton
    if _service_singleton is None:
        _service_singleton = MemoryService()
    import night_dry_run
    # a night job's practice run: reads are the real ones, every write method is counted and refused
    return night_dry_run.read_only_memory(_service_singleton) if night_dry_run.active() else _service_singleton


__all__ = ["MemoryService", "MemoryRef", "MemoryServiceError", "get_memory_service", "scrub_pii"]
