"""The wake warm's memo of each member's last real turn, kept across zoe-data restarts (``ZOE_PREFIX_PREWARM_MEMBERS``).

``zoe_flue_client._LAST_TURN`` remembers, per member, the system-prompt size the sidecar reported for their last real turn. The warm
compares it with what the warm itself rendered, and repeats the warm once when it cannot confirm the card was rendered. The memo lives
only in process memory, so after every zoe-data restart (about 17 a day) the first warm per member always repeats: 162 of 183
``FLUE_KV_WARM_REPEAT`` lines in the 2026-12-05 deep dive had ``memo=0``.

This module keeps the part of that memo the comparison needs, and nothing else: ``{member_id: {"system": int, "card": str,
"lines": str, "t": epoch_s}}`` in ``~/.zoe/warm-memo.json`` (``ZOE_WARM_MEMO_STATE`` overrides). ``lines`` is a short SHA-256 of the
manner + persona envelope lines that turn carried, so a restarted process can tell that the warm is about to send the SAME lines
without ever storing their words. ``card`` is zoe-data's user-model card version (a content hash). No text, no session id.

Flag off: nothing is read or written. ``forget_user`` (called from the member erase) removes the member. Entries older than
``MAX_AGE_S`` read as absent. Never raises.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from typed_env import env_bool, env_str

logger = logging.getLogger(__name__)

ENV = "ZOE_PREFIX_PREWARM_MEMBERS"
MAX_AGE_S = 7 * 86400.0
_MAX_MEMBERS = 64
_lock = threading.Lock()
_mem: "dict[str, dict]" = {}
_loaded = False
_loading = False   # a background load is running (or done)
_io_lock = threading.Lock()   # held across file I/O by the writers only; never by the turn path
_gen: "dict[str, int]" = {}   # per-member erase generation: a pending write older than the last erase must not recreate the memo


def enabled() -> bool:
    return env_bool(ENV, default=False)


def lines_digest(manner_line: str, persona_line: str) -> str:
    h = hashlib.sha256()
    h.update((manner_line or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update((persona_line or "").encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def _path() -> "Optional[Path]":
    override = env_str("ZOE_WARM_MEMO_STATE")
    if os.environ.get("PYTEST_CURRENT_TEST"):
        live = (Path.home() / ".zoe").resolve()
        if not override or Path(override).resolve() == live or live in Path(override).resolve().parents:
            return None
    return Path(override) if override else Path.home() / ".zoe" / "warm-memo.json"


def reset() -> None:
    """Test hook: forget the in-process view (a fresh process)."""
    global _loaded, _loading
    with _lock:
        _mem.clear()
        _gen.clear()
        _loaded = False
        _loading = False


def _read_file() -> "dict":
    """The state file's rows (no lock held: this is disk I/O). {} when absent or unreadable."""
    p = _path()
    if p is None:
        return {}
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001 - a corrupt file is no memo
        logger.warning("warm_memo: state unreadable; starting empty")
        return {}
    out = {}
    for uid, ent in (raw or {}).items():
        try:
            out[str(uid)] = {"system": int(ent["system"]), "card": str(ent.get("card") or ""),
                             "lines": str(ent.get("lines") or ""), "t": float(ent["t"])}
        except Exception:  # noqa: BLE001 - one bad row is skipped
            continue
    return out


def _ensure_loaded(blocking: bool = True) -> bool:
    """Load the file once. Disk I/O runs under ``_io_lock`` only; ``_lock`` is taken just for the in-memory merge, so the turn path
    (which takes only ``_lock``) never waits on a disk. A non-blocking caller that finds the I/O lock busy gets False (no memo yet)."""
    global _loaded
    if _loaded:
        return True
    if not _io_lock.acquire(blocking):
        return False
    try:
        if not _loaded:
            rows = _read_file()
            with _lock:
                for k, v in rows.items():
                    if not _gen.get(k):   # erased in this process: the file's row is stale
                        _mem.setdefault(k, v)   # an entry noted since is newer than the file
                _loaded = True
        return True
    finally:
        _io_lock.release()


def preload() -> None:
    """Load the state file now (flag on only). ``main`` runs this off the loop at startup, so the first ``get`` after a restart is a hit."""
    if enabled():
        _ensure_loaded()


def _kick_load() -> None:
    """Start the one background load of the state file (idempotent)."""
    global _loading
    with _lock:
        if _loaded or _loading:
            return
        _loading = True
    threading.Thread(target=_ensure_loaded, name="warm-memo-load", daemon=True).start()


def _snapshot() -> "Optional[str]":
    """The JSON to write, taken under ``_lock`` (in-memory only; stale rows pruned)."""
    with _lock:
        now = time.time()
        for k in [k for k, v in _mem.items() if now - v["t"] > MAX_AGE_S]:
            _mem.pop(k, None)
        return json.dumps(_mem)


def _write_snapshot(data: str) -> None:
    """Write ``data`` atomically. The caller holds ``_io_lock`` and NOT ``_lock``."""
    p = _path()
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def generation(uid: str) -> int:
    """The member's erase generation NOW. A turn records it when it STARTS and hands it to ``note``: a terminal that arrives after the
    member was erased then carries the old number and writes nothing."""
    with _lock:
        return _gen.get((uid or "").strip(), 0)


def note(uid: str, *, system: int, card: str, manner_line: str, persona_line: str, sync: bool = False,
         gen: "Optional[int]" = None) -> None:
    """Record a member's last real turn (flag on only). The write runs on a short daemon thread unless ``sync``."""
    try:
        u = (uid or "").strip()
        if not enabled() or not u or int(system) <= 0:
            return
        ent = {"system": int(system), "card": card or "", "lines": lines_digest(manner_line, persona_line), "t": time.time()}
        with _lock:
            if gen is None:
                gen = _gen.get(u, 0)   # no turn-start number given: taken NOW, on the caller's thread
            elif _gen.get(u, 0) != gen:
                return   # the member was erased after this turn began: no memo is (re)created

        def _do() -> None:
            try:
                _ensure_loaded()
                with _io_lock:   # serialises writers; the turn path never takes it
                    with _lock:
                        if _gen.get(u, 0) != gen:
                            return   # the member was erased after this turn: forgotten means forever, so no memo is (re)created
                        prev = _mem.get(u)
                        if prev and {k: prev[k] for k in ("system", "card", "lines")} == {k: ent[k] for k in ("system", "card", "lines")} \
                                and ent["t"] - prev["t"] < 3600:
                            return
                        _mem.pop(u, None)
                        _mem[u] = ent
                        while len(_mem) > _MAX_MEMBERS:
                            _mem.pop(next(iter(_mem)))
                    _write_snapshot(_snapshot())   # all disk I/O outside _lock
            except Exception:  # noqa: BLE001
                logger.warning("warm_memo: state not saved")

        if sync:
            _do()
        else:
            threading.Thread(target=_do, name="warm-memo-save", daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


def get(uid: str) -> "Optional[dict]":
    """The persisted memo for ``uid`` (flag on, younger than ``MAX_AGE_S``), or None."""
    try:
        u = (uid or "").strip()
        if not enabled() or not u:
            return None
        if not _loaded:
            _kick_load()
            return None   # not loaded yet is a miss: the file is read on a background thread, never on the caller's (the event loop)
        with _lock:
            ent = _mem.get(u)
        if not ent or time.time() - ent["t"] > MAX_AGE_S:
            return None
        return dict(ent)
    except Exception:  # noqa: BLE001
        return None


def state_file_exists() -> bool:
    """One stat of the state file (no read, no load). For ``delete_user`` with the flag OFF: memos written while it was on must still go."""
    try:
        p = _path()
        return p is not None and p.exists()
    except Exception:  # noqa: BLE001
        return False


async def forget_user_on_delete(member_id: str) -> int:
    """``memory_service.delete_user``'s call. Flag ON: erase. Flag OFF: only when the state file exists (memos written while the flag was
    on must still go; one stat, off the loop). Flag off and no file: no load and no write at all."""
    import asyncio

    if not enabled() and not await asyncio.to_thread(state_file_exists):
        return 0
    return await asyncio.to_thread(forget_user, member_id)


def forget_user(member_id: str) -> int:
    """Remove ``member_id`` from memory and the file (whatever the flag says: the file may predate a flag flip). Never raises."""
    try:
        m = (member_id or "").strip()
        if not m:
            return 0
        _ensure_loaded()   # first, so the file's row for this member is in memory to be removed
        with _lock:
            _gen[m] = _gen.get(m, 0) + 1   # invalidates every write already queued for this member
        with _io_lock:
            with _lock:
                gone = 1 if _mem.pop(m, None) is not None else 0
            if gone:
                _write_snapshot(_snapshot())
        return gone
    except Exception:  # noqa: BLE001
        logger.warning("warm_memo: member not erased from the state file")
        return 0
