"""Has a brain turn already dispatched a WRITE? The guard that keeps a retried or failed-over turn from doing it twice.

A brain's tool calls reach zoe-data as SEPARATE requests (``POST /api/system/intent-dispatch``), so the turn's own
task cannot see them through a ContextVar, and that hop carries only the acting user id (plus a turn id on speculative
voice turns alone). So the marker is a per-acting-user counter that the dispatch seam bumps the moment a non-read
intent is about to run (``note_write``), and a turn reads it as a before/after pair: ``snapshot`` at the turn's start,
``written_since`` when it is deciding whether to try again. A retry or failover runs ONLY when nothing was written.

Fail-safe by construction: a write from another turn of the same user during this one also reads as "written", and
the only effect of that is one retry not taken (the turn returns what it had), never a write done twice.

Which intents count: everything that is not a known side-effect-free read (``voice_speculation.
intent_is_speculation_safe``, itself fail-closed), so an unknown or future intent counts as a write.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

_MAX_USERS = 512
_lock = threading.Lock()
_counts: "OrderedDict[str, int]" = OrderedDict()
# Bumped whenever an entry is evicted. A snapshot records it, so a turn whose user's entry may have been evicted (and
# perhaps re-created with a restarted count) never compares counts it cannot trust: it reads as "written" (no retry).
_evictions = 0


def _key(user_id: object) -> str:
    return str(user_id or "").strip()


def is_write_intent(intent_name: str) -> bool:
    try:
        import voice_speculation

        return not voice_speculation.intent_is_speculation_safe(intent_name)
    except Exception:  # noqa: BLE001 - unknown = a write (fail closed)
        return True


def note_write(user_id: object, intent_name: str) -> None:
    """Called by the dispatch seam just before a write intent runs (whatever its outcome). Reads are ignored."""
    global _evictions
    key = _key(user_id)
    if not key or not is_write_intent(intent_name):
        return
    with _lock:
        _counts[key] = _counts.get(key, 0) + 1
        _counts.move_to_end(key)
        while len(_counts) > _MAX_USERS:
            _counts.popitem(last=False)
            _evictions += 1


def snapshot(user_id: object) -> tuple:
    """An opaque token for ``written_since``: (this user's count or None when absent, the eviction counter)."""
    with _lock:
        return (_counts.get(_key(user_id)), _evictions)


def written_since(user_id: object, snap: tuple) -> bool:
    """True when a write was dispatched for this user after ``snap`` was taken - or when that cannot be known (any
    entry was evicted since: unknown, so the caller must not retry)."""
    count, evictions = snap
    with _lock:
        if _evictions != evictions:
            return True
        return _counts.get(_key(user_id)) != count
