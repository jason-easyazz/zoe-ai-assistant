"""forget_session - after a forget, the brain's own conversation history must not hand the item back.

QA round 7 (2026-11-09): "forget the thing about asha and mushrooms" was answered, and the very next turn the brain said
"Asha hates mushrooms". Two things re-fed it. The rows were not erased (the topic phrase was not recognised - ``forget_topic``),
and the Flue sidecar keeps its OWN per-session history, built from the turns it answered: the owner's original sentence, and the
brain's own replies, are still in it. Erasing the stored rows cannot reach that copy (the sidecar is a separate process).

The only honest way to make the brain forget what is in its session is to stop using that session. After a forget that changed
anything, the member's sessions are addressed to the sidecar under a new alias (``<session>~f<epoch>``), so the next turn starts a
clean sidecar history. Nothing is lost that matters: the stored memory is read fresh every turn (the recall packet), and the
fast-path exchanges of the conversation are carried by ``flue_fastpath_context`` (which redacts the forget confirmation).

The epoch is DURABLE (a small private JSON file, written atomically): a zoe-data restart, or any cap, must never address the sidecar's
old history again - that history is exactly what was forgotten. A member's epoch is never evicted; the file holds one short number per
member who has ever forgotten something. Stdlib only; never raises (a write that fails leaves the in-memory epoch, which still holds
until the next restart).

From an async forget handler use ``await rotate(user_id)``: the saved epochs are loaded, the new epoch marked and the file written by ONE
dedicated writer thread (never on the event loop), awaited, so the forget is durable before it is spoken as done. The writer is handed only
the member id and the path - it writes the whole epoch map, so nothing the member said is ever queued.

Load BEFORE mark (``_advance``, shared by both paths): on a cold process the saved epoch can be at or ahead of the clock (a clock
adjustment, rapid earlier forgets); marking first would let the load put the saved value back, and the forget would reuse the very
session that still holds the forgotten words. Loaded first, the new epoch is ``max(now, saved + 1)`` - strictly past anything saved.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_REAL_PATH = Path.home() / ".zoe" / "forget_session_epochs.json"
_PATH = _REAL_PATH


def _real_store_in_a_test(path: "Optional[Path]" = None) -> bool:
    """A test run must never read or write the household's real epoch file (2026-11-14: test runs that reached a real forget
    path wrote five entries into it, one for a real member id, and a later test changed result depending on run order).
    True while pytest is running a test and ``_PATH`` still points at the real file; the test conftest points it at a
    temporary file, so this only fires for a test collected without that conftest."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) and Path(_PATH if path is None else path) == _REAL_PATH
# user id -> epoch (ms) of that member's latest forget that changed something; loaded once, written through
_EPOCH: "dict[str, int]" = {}
_LOADED = False
_WRITER: "Optional[ThreadPoolExecutor]" = None      # the ONE writer thread of the async path (created on first use; ordered writes)


def _load() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    if _real_store_in_a_test():
        return
    try:
        raw = json.loads(_PATH.read_text())
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, int) and v > _EPOCH.get(k, 0):
                    _EPOCH[k] = v
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 - an unreadable file means no alias; rows and packet stay correct
        logger.warning("forget_session: epochs unreadable (%s)", type(exc).__name__)


def _save(path: "Optional[Path]" = None) -> None:
    path = Path(_PATH if path is None else path)
    if _real_store_in_a_test(path):
        logger.warning("forget_session: refusing to write the real epoch file from a test run")
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".forget_session.")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(dict(_EPOCH), fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_session: epochs not saved (%s) - the alias holds until restart", type(exc).__name__)


def _mark(uid: str) -> None:
    epoch = int(time.time() * 1000)
    _EPOCH[uid] = max(epoch, _EPOCH.get(uid, 0) + 1)       # strictly increasing: two forgets in one millisecond still rotate


def _drop_slots(user_id: Optional[str]) -> None:
    try:    # ZOE_VOICE_SESSION_PER_SPEAKER: the member's panel conversation slots go too (a new session id, an empty context)
        import voice_speaker_sessions
        voice_speaker_sessions.drop_member(user_id)
    except Exception:  # noqa: BLE001
        pass


def _advance(uid: str, path: "Optional[Path]" = None) -> None:
    """Load the saved epochs FIRST, then mark (strictly past the saved one), then write the whole map. The one ordering both paths use."""
    _load()
    _mark(uid)
    _save(path)


def note_forget(user_id: Optional[str]) -> None:
    """A forget changed this member's stored memory: their brain sessions restart on the next turn. Never raises. SYNCHRONOUS (reads
    and writes the file on the calling thread): from async code use ``rotate``."""
    try:
        uid = (user_id or "").strip()
        if not uid:
            return
        _advance(uid)
    except Exception:  # noqa: BLE001
        pass
    _drop_slots(user_id)


async def rotate(user_id: Optional[str]) -> None:
    """``note_forget`` for an async forget handler: the load, the mark and the write all run on the one writer thread (``_advance``),
    awaited - nothing on the event loop, nothing dropped, the new epoch in memory and on disk before the caller says "done". Never raises
    (if the writer fails before marking, the epoch is still marked in memory, which holds until the next restart)."""
    global _WRITER
    uid = (user_id or "").strip()
    before = _EPOCH.get(uid)
    try:
        if uid:
            if _WRITER is None:
                _WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="forget-session")
            await asyncio.wrap_future(_WRITER.submit(_advance, uid, Path(_PATH)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("forget_session: epoch not persisted (%s) - the alias holds until restart", type(exc).__name__)
        if _EPOCH.get(uid) == before:
            _mark(uid)
    _drop_slots(user_id)


def sidecar_session(user_id: Optional[str], session_id: str) -> str:
    """The session id the sidecar is addressed with: the plain one until this member forgets something, then an alias with a fresh
    history. Unknown member or no forget -> ``session_id`` unchanged."""
    try:
        _load()
        epoch = _EPOCH.get((user_id or "").strip())
        if not epoch or not session_id:
            return session_id
        return f"{session_id}~f{epoch}"
    except Exception:  # noqa: BLE001
        return session_id
