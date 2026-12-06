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
    global _loaded
    with _lock:
        _mem.clear()
        _gen.clear()
        _loaded = False


def _load_locked() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    p = _path()
    if p is None:
        return
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        return
    except Exception:  # noqa: BLE001 - a corrupt file is no memo
        logger.warning("warm_memo: state unreadable; starting empty")
        return
    for uid, ent in (raw or {}).items():
        try:
            _mem[str(uid)] = {"system": int(ent["system"]), "card": str(ent.get("card") or ""),
                              "lines": str(ent.get("lines") or ""), "t": float(ent["t"])}
        except Exception:  # noqa: BLE001 - one bad row is skipped
            continue


def _write_locked() -> None:
    p = _path()
    if p is None:
        return
    now = time.time()
    for k in [k for k, v in _mem.items() if now - v["t"] > MAX_AGE_S]:
        _mem.pop(k, None)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(json.dumps(_mem))
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def note(uid: str, *, system: int, card: str, manner_line: str, persona_line: str, sync: bool = False) -> None:
    """Record a member's last real turn (flag on only). The write runs on a short daemon thread unless ``sync``."""
    try:
        u = (uid or "").strip()
        if not enabled() or not u or int(system) <= 0:
            return
        ent = {"system": int(system), "card": card or "", "lines": lines_digest(manner_line, persona_line), "t": time.time()}
        with _lock:
            gen = _gen.get(u, 0)   # taken NOW, on the caller's thread: an erase that lands before the write runs bumps it

        def _do() -> None:
            try:
                with _lock:
                    if _gen.get(u, 0) != gen:
                        return   # the member was erased after this turn: forgotten means forever, so no memo is (re)created
                    _load_locked()
                    prev = _mem.get(u)
                    if prev and {k: prev[k] for k in ("system", "card", "lines")} == {k: ent[k] for k in ("system", "card", "lines")} \
                            and ent["t"] - prev["t"] < 3600:
                        return
                    _mem.pop(u, None)
                    _mem[u] = ent
                    while len(_mem) > _MAX_MEMBERS:
                        _mem.pop(next(iter(_mem)))
                    _write_locked()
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
        with _lock:
            _load_locked()
            ent = _mem.get(u)
        if not ent or time.time() - ent["t"] > MAX_AGE_S:
            return None
        return dict(ent)
    except Exception:  # noqa: BLE001
        return None


def forget_user(member_id: str) -> int:
    """Remove ``member_id`` from memory and the file (whatever the flag says: the file may predate a flag flip). Never raises."""
    try:
        m = (member_id or "").strip()
        if not m:
            return 0
        with _lock:
            _gen[m] = _gen.get(m, 0) + 1   # invalidates every write already queued for this member
            _load_locked()
            gone = 1 if _mem.pop(m, None) is not None else 0
            if gone:
                _write_locked()
        return gone
    except Exception:  # noqa: BLE001
        logger.warning("warm_memo: member not erased from the state file")
        return 0
