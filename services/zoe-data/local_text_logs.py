"""Local append-only JSONL logs that hold household WORDS, and what retention and the forget cascade do to them.

Architecture deep dive A6 (2026-10-18): "forgotten means forever" held for the palace and Postgres but not for the box -
the router's shadow log kept ~10.8k raw utterances beside the hash-keyed record, and nothing aged them out or reached them on
a forget. Two such logs are registered here (stdlib only, so the hourly log-rotation job and the owner scripts can import it):

  ``router_shadow``  ``services/zoe-data/data/router_head_shadow.jsonl`` (+ its rotated ``.N`` segments; ``ZOE_ROUTER_HEAD_LOG``).
                     Every record is keyed by a 12-hex one-way utterance HASH (``utt``); ``utt_text`` is the opt-in plaintext
                     (``ZOE_ROUTER_SHADOW_TEXT=1``) the router self-training miner reads directly. The miner can ALSO recover the
                     words by re-hashing ``chat_messages`` and joining on the hash (labs/router-selftrain), so ``utt_text`` is a
                     coverage convenience, not a dependency: stripping it from an old record loses at most the turns that never
                     reached ``chat_messages``. Expiry therefore STRIPS the text and keeps the hash + routing features.
  ``intent_misses``  ``~/training/data/intent-misses.jsonl`` (``{"text", "ts"}``; names/numbers/emails/URLs crudely masked, a
                     single first name is not). Read for 7 days by ``evolution_notice``. Expiry DROPS the record.

What reaches them:
  * RETENTION   ``sweep()`` - text older than ``ZOE_TEXT_LOG_RETENTION_DAYS`` (default 30; ``keep`` = never; ``0`` = nothing is
                kept). Run hourly by ``scripts/maintenance/rotate_service_logs.py``; owner-run ``scripts/maintenance/
                redact_router_shadow.py`` does the same once, with a backup.
  * ENTITY      ``erase_entity(rx)`` - a record whose text names a forgotten entity is DROPPED whole (the hash of a sentence that
                named them goes too). Wired as the cascade step ``text_logs`` (``memory_forget_cascade``), so a failure is
                recorded and retried from the ledger alone.
  * MEMBER      ``erase_all_text(user_id)`` (``MemoryService.delete_user``). With ``ZOE_TEXT_LOG_OWNER_TAG`` off (default) the
                lines carry no user id, so the erase clears the TEXT layer of every record household-wide (hash-only rows hold no
                words and stay). With it ``on`` (owner direction 2026-12-16, "tag everything") every NEW line carries an ``owner``
                field (``owner_of``: the member id, ``@named-guest``, ``@guest`` or ``@unknown``) and the erase DROPS that member's lines
                whole and clears every line that cannot tell whose it is (untagged, ``@unknown``, a generic ``@guest``) as before;
                another member's and a named guest's lines stay. Every line a voice turn writes before its speaker is resolved (the
                STT line, the router lines) waits for that speaker (``_Held``) and is appended off the event loop; one never
                attributed carries the request's authenticated principal, ``@unknown`` only when there is none.

A pass over the router log holds ``locked(log)``: the in-process append lock and an exclusive ``flock`` on ``<log>.lock``, the same
two locks ``semantic_router._append_shadow_line`` takes (same order) around rotate + append. The writer never WAITS for them (it
runs inside ``route()`` on a live voice turn): while the pass holds them it skips that turn's observation. So in or out of process no
append and no rotation interleaves with the pass, which enumerates EVERY existing numeric segment (``.5`` left over from a larger
``ZOE_ROUTER_SHADOW_KEEP`` included) inside the lock. Rewrites are atomic (fsynced temp file + ``os.replace`` + directory fsync)
and keep the file mode. As defence against a writer that does not take the lock (the intent-miss log's writer): the old inode stays
open, rows that reach it before the replace are put THROUGH the same transformation, the path is checked to still name that inode
(else ``RewriteRaced``, and the pass rescans), and after the replace a short settle (``_SETTLE_S``) then the late rows are
transformed and re-appended. A row that names a forgotten entity is therefore never copied through.

BACKUPS an owner script makes of these logs (``redact_router_shadow.py``: the raw copy) are not rewritten by a forget; they are
DELETED by ``prune_adhoc_backups`` (hourly, with the sweep) once older than ``ADHOC_BACKUP_MAX_AGE_DAYS`` (14).
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30.0
_HERE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class TextLog:
    name: str
    text_field: str
    expire: str                      # "strip": remove ``text_field`` and keep the record; "drop": remove the record
    ts_field: str = "ts"
    ts_iso: bool = False             # the timestamp is an ISO-8601 string, not epoch seconds


ROUTER_SHADOW = TextLog("router_shadow", "utt_text", "strip")
INTENT_MISSES = TextLog("intent_misses", "text", "drop")
LOGS = (ROUTER_SHADOW, INTENT_MISSES)
#: The panel STT audit log (``routers/voice_tts._log_voice_stt_sample``: ``{"ts": ISO, "transcript", ...}``, one ``.1`` size segment).
#: Reached by retention, the entity forget and the member erase ONLY while ``ZOE_FORGET_REACH_EXTRA`` is ``on`` (default ``off``):
#: turning it on starts deleting lines older than the retention window from a log the owner's STT tools read.
VOICE_STT = TextLog("voice_stt", "transcript", "drop", ts_iso=True)
EXTRA_LOGS = (VOICE_STT,)


def _flag(name: str):
    """A registered flag through ``typed_env`` (this module is also loaded by path from the hourly job, so put its own directory first)."""
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    import typed_env

    return typed_env.flag(name)


def extra_reach_on() -> bool:
    """``ZOE_FORGET_REACH_EXTRA`` (off | on, default off): the household-text inventory's extra reach - the voice STT log and the
    opt-in Telegram STT capture directory join retention, the entity forget and the member erase."""
    return str(_flag("ZOE_FORGET_REACH_EXTRA")).lower() == "on"


def active_logs() -> tuple[TextLog, ...]:
    return LOGS + (EXTRA_LOGS if extra_reach_on() else ())


def _anchored(raw: str) -> Path:
    """THE one resolver for a log path setting: every writer (``semantic_router``), reader (the self-train miner / retrain gate) and
    eraser (this module) resolves ``ZOE_ROUTER_HEAD_LOG`` / ``ZOE_INTENT_MISS_LOG`` through it, so a ``~`` or relative value names
    the same file for all of them (a writer that opened the raw value would put text where forget and retention never look).
    A relative setting is relative to the SERVICE directory (zoe-data runs with ``WorkingDirectory=services/zoe-data``); the
    hourly sweep runs from elsewhere, so resolving against its cwd would miss the live log and report success."""
    p = Path(raw).expanduser()
    return p if p.is_absolute() else _HERE / p


anchor_path = _anchored          # public name for the writers/readers outside this module


def log_path(log: TextLog) -> Path:
    if log is ROUTER_SHADOW:
        return _anchored(os.environ.get("ZOE_ROUTER_HEAD_LOG") or str(_HERE / "data" / "router_head_shadow.jsonl"))
    if log is INTENT_MISSES:
        # the writer (intent_router.detect_intent) is fixed at ~/training/data; the env var exists so a TEST can pin this module off it
        return _anchored(os.environ.get("ZOE_INTENT_MISS_LOG") or str(Path.home() / "training" / "data" / "intent-misses.jsonl"))
    if log is VOICE_STT:
        # the writer opens ZOE_VOICE_STT_LOG as given, from the service's working directory (= _HERE): the same file for a relative value
        return _anchored(_flag("ZOE_VOICE_STT_LOG") or str(Path.home() / ".zoe-voice" / "voice_stt.jsonl"))
    raise KeyError(log.name)


def segments(log: TextLog) -> list[Path]:
    """Every existing file of ``log``, OLDEST first: the router log's rotated segments (EVERY numeric ``.N`` suffix that exists - a
    segment above a since-lowered ``ZOE_ROUTER_SHADOW_KEEP`` is never rotated away again, so it must still be swept) then the live file."""
    base = log_path(log)
    out: list[Path] = []
    if log in (ROUTER_SHADOW, VOICE_STT) and base.parent.is_dir():
        rotated = [(int(p.name[len(base.name) + 1:]), p) for p in base.parent.glob(base.name + ".*")
                   if p.name[len(base.name) + 1:].isdigit()]
        out += [p for _n, p in sorted(rotated, reverse=True)]
    if base.exists():
        out.append(base)
    return out


def retention_days() -> Optional[float]:
    """``ZOE_TEXT_LOG_RETENTION_DAYS``: days of text to keep (default 30). ``keep`` / ``off`` / ``forever`` -> None (no limit);
    ``0`` -> 0 (keep none); anything unparseable -> the default (never silently 'keep forever')."""
    raw = (os.environ.get("ZOE_TEXT_LOG_RETENTION_DAYS") or "").strip().lower()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    if raw in ("keep", "off", "forever", "never"):
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("local_text_logs: ZOE_TEXT_LOG_RETENTION_DAYS=%r is not a number - using %s days", raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS


_MISS_THREAD_LOCK = threading.Lock()
_VOICE_STT_LOCK = threading.Lock()


def _append_lock(log: Optional[TextLog] = None):
    """The log's in-process append lock: the router's own when this process has it loaded (zoe-data), this module's for the
    intent-miss log and the voice STT log; otherwise a no-op."""
    if log is INTENT_MISSES:
        return _MISS_THREAD_LOCK
    if log is VOICE_STT:
        return _VOICE_STT_LOCK
    mod = sys.modules.get("semantic_router")
    lock = getattr(mod, "_shadow_write_lock", None)
    if lock is not None:
        return lock

    class _Null:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return _Null()


LOCK_WAIT_S = 30.0


def lock_path(log: TextLog) -> Path:
    base = log_path(log)
    return base.with_name(base.name + ".lock")


@contextlib.contextmanager
def _bounded(lock: Any):
    """Hold the in-process append ``lock`` for the block, waiting at most ``LOCK_WAIT_S`` for it (``TimeoutError``, like the flock). A
    plain ``with lock`` waited FOREVER: the lock is a non-reentrant ``threading.Lock``, so a pass that re-entered ``locked`` on the
    same thread, or any holder that never released, wedged the sweep / forget cascade (and its executor thread) with no error."""
    acquire = getattr(lock, "acquire", None)
    if acquire is None:
        with lock:
            yield
        return
    if not acquire(timeout=LOCK_WAIT_S):
        raise TimeoutError(f"shadow-log in-process write lock busy for {LOCK_WAIT_S:.0f}s")
    try:
        yield
    finally:
        lock.release()


@contextlib.contextmanager
def locked(log: TextLog):
    """Hold the log's write lock for a whole multi-segment pass: the in-process append lock, then an exclusive
    ``flock`` on ``<log>.lock`` - the SAME lock ``semantic_router._append_shadow_line`` takes around rotate + append, in the same order.
    So no append and no rotation can interleave with the rewrite, in this process or another. Fails closed: if the lock file cannot be opened it raises ``OSError``; if the flock cannot be
    had within ``LOCK_WAIT_S`` it raises ``TimeoutError`` (the sweep reports -1, the cascade step fails and is retried). All logs take
    it: the intent-miss and STT writers append through ``append_line`` (same lock). The old-inode catch-up in ``rewrite`` stays as defence
    against a writer process still running the old, lock-less code."""
    with _bounded(_append_lock(log)):
        path = lock_path(log)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a")
        except OSError as exc:
            # FAIL CLOSED: a pass that cannot take the lock would race an append/rotation and could restore forgotten words
            raise OSError(f"shadow-log write lock file {path} cannot be opened ({type(exc).__name__}): not rewriting unlocked") from exc
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"shadow-log write lock busy for {LOCK_WAIT_S:.0f}s") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def append_line(log: TextLog, line: Optional[str], epoch: Optional[int] = None, *, max_bytes: int = 0, owner: Any = None,
                hold: bool = False, principal: Any = None) -> bool:
    """Append one JSON line to ``log`` under the SAME locks a rewrite pass holds (in-process lock + ``flock`` on ``<log>.lock``), so
    an append can never land in an inode a sweep/erase is about to replace. Never WAITS (it runs on a live voice turn): if a pass
    holds the lock the observation is skipped and False returned. I/O errors raise to the caller (which swallows them).
    ``max_bytes``: rotate to ``.1`` under the same locks before appending; None as the line rotates only.
    ``epoch``: the ``erase_epoch()`` captured BEFORE the observation was computed; inside the lock the line is refused if an erase is
    in progress or the epoch moved (same rule as ``semantic_router._append_shadow_line``): it may carry words an erase just removed.
    ``owner``: the speaker the write site knows (``owner_of``); with ``ZOE_TEXT_LOG_OWNER_TAG`` on the line gains its ``owner`` field.
    ``hold`` (the voice STT line, built before the speaker is known): with tags on it opens the turn's pending-speaker hold
    (``open_turn``). With tags on, ANY line written while a voice turn's speaker is still pending waits for ``turn_identified`` and
    is tagged with that speaker (``submit_line``); off, the line is appended now exactly as without these arguments.
    ``principal`` (with ``hold``): the request's authenticated principal, the tag if the turn's speaker is never resolved."""
    if line is not None and owner_tag_on():
        if hold:
            open_turn(principal)
        return submit_line(line, lambda tagged: _append_raw(log, tagged, epoch, max_bytes=max_bytes), owner)
    return _append_raw(log, line, epoch, max_bytes=max_bytes)


def _append_raw(log: TextLog, line: Optional[str], epoch: Optional[int] = None, *, max_bytes: int = 0) -> bool:
    """``append_line`` after tagging: the locked, epoch-checked, never-waiting append itself."""
    tlock = _append_lock(log)
    if not tlock.acquire(blocking=False):
        return False
    try:
        if erase_in_progress() or (epoch is not None and erase_epoch() != epoch):
            return False
        path = log_path(log)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fh = open(lock_path(log), "a")
        except OSError:
            return False                                    # no lock, no append: never write unlocked beside a pass that may be erasing
        with fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                # Rotation and append are ONE critical section, shared with
                # the eraser's complete segment enumeration and rewrite pass.
                if max_bytes > 0 and path.exists() and path.stat().st_size >= max_bytes:
                    os.replace(path, path.with_name(path.name + ".1"))
                if line is not None:
                    with open(path, "a") as out:
                        out.write(line.rstrip("\n") + "\n")
                return True
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        tlock.release()


_SETTLE_S = 0.05


class RewriteRaced(Exception):
    """The path no longer names the inode we read (a rotation renamed it). Nothing was replaced; the caller rescans."""


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass                                               # a directory that cannot be fsynced (some filesystems) is not a failure


def _through(data: bytes, fn: Callable[[str], Optional[str]]) -> tuple[list[str], int]:
    """``data`` line by line through ``fn``: ``(kept lines, how many changed or dropped)``."""
    changed = 0
    out: list[str] = []
    for line in data.decode("utf-8", errors="surrogateescape").split("\n"):
        if not line.strip():
            continue
        new = fn(line)
        if new is None:
            changed += 1
            continue
        if new is not line and new != line:
            changed += 1
        out.append(new)
    return out, changed


def _blob(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n" if lines else "").encode("utf-8", errors="surrogateescape")


def rewrite(path: Path, fn: Callable[[str], Optional[str]], *, unlocked_writer: bool = False) -> int:
    """Rewrite ``path`` line by line. ``fn(line)`` returns the new line (the same object when unchanged) or None to drop it.
    Returns how many lines changed or were dropped; the file is replaced only when that is non-zero.

    The CALLER holds ``locked(log)`` for a cooperating writer (``_apply`` does). Without it, rows can still arrive in the old inode
    while we work: every such row is put through ``fn`` too (the tail before the replace, and whatever a stalled writer adds after
    it), so an appended row that names a forgotten entity is erased, not copied through. If the path stopped naming the inode we read
    (a rotation renamed it) nothing is replaced and ``RewriteRaced`` is raised for the caller to rescan.

    ``unlocked_writer`` (the intent-miss log, whose writer ``intent_router.detect_intent`` takes no lock): a pass that found nothing to
    change still settles and re-reads the old inode before it reports 0, so a row appended while we read is judged too."""
    try:
        with open(path, "rb") as old:                          # ``old`` stays open: it is the inode a late writer may still hit
            st = os.fstat(old.fileno())
            out, changed = _through(old.read(), fn)
            mode = st.st_mode & 0o777
            if not changed and unlocked_writer:
                time.sleep(_SETTLE_S)                          # a writer mid-append when we read finishes it
                more, changed = _through(old.read(), fn)
                out += more
            if not changed:
                return 0
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as fh:
                    tail, tchanged = _through(old.read(), fn)  # rows appended while we worked
                    changed += tchanged
                    fh.write(_blob(out + tail))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, mode)
                try:
                    cur = os.stat(path)
                except FileNotFoundError:
                    cur = None
                if cur is None or (cur.st_ino, cur.st_dev) != (st.st_ino, st.st_dev):
                    raise RewriteRaced(str(path))
                os.replace(tmp, path)
                _fsync_dir(path.parent)
                time.sleep(_SETTLE_S)                          # a writer that opened the old inode before the replace finishes its append
                late, lchanged = _through(old.read(), fn)
                changed += lchanged
                if late:
                    with open(path, "ab") as fh:
                        fh.write(_blob(late))
                        fh.flush()
                        os.fsync(fh.fileno())
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return changed
    except FileNotFoundError:
        return 0


def _record(line: str) -> Optional[dict[str, Any]]:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _strip_or_drop(log: TextLog, line: str, *, older_than: Optional[float] = None, match: Any = None,
                   everything: bool = False, owner: Optional[str] = None) -> Optional[str]:
    """One line through the log's expiry rule when the line is selected (by age, by name match, or unconditionally).
    A malformed (non-JSON, or JSON that is not an object) row is always DROPPED: forget must fail closed, and such a row could be a
    torn append or a hand-edit that still carries a word nothing here could match.
    ``owner`` (a member erase with owner tags on): a line tagged ``owner`` is DROPPED whole; a line tagged another member or a named
    guest is kept; a line that cannot tell whose it is (no usable tag, ``@unknown``, a generic ``@guest``) takes the ``everything``
    rule, as on main (the router log strips its text, the others drop it)."""
    rec = _record(line)
    if rec is None:
        return None                                   # FAIL CLOSED: a row that cannot be parsed cannot be judged, and may hold words
    if owner is not None:
        tag = rec.get(OWNER_FIELD)
        if isinstance(tag, str) and tag and tag not in CANNOT_TELL_TAGS:
            return None if tag == owner else line     # theirs goes whole; another member's or a named guest's stays
        # untagged, ``@unknown`` or a generic ``@guest``: cannot tell whose - main's household-wide rule (they may be this member's)
    text = rec.get(log.text_field)
    if not isinstance(text, str) or not text:
        # a text-less record (router hash-only row) is not selected by name; an age/all rule may still DROP a text-less miss row
        if log.expire == "drop" and (everything or (older_than is not None and _ts(rec, log) < older_than)):
            return None
        return line
    selected = everything
    if not selected and older_than is not None:
        selected = _ts(rec, log) < older_than
    if not selected and match is not None:
        selected = bool(match.search(text))
        if selected:
            return None                               # a record that NAMED a forgotten entity goes whole, hash included
    if not selected:
        return line
    if log.expire == "drop":
        return None
    rec.pop(log.text_field, None)
    return json.dumps(rec, sort_keys=True)


def _ts(rec: dict[str, Any], log: TextLog) -> float:
    try:
        if log.ts_iso:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(str(rec.get(log.ts_field)).replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        return float(rec.get(log.ts_field))
    except (TypeError, ValueError):
        return 0.0                                    # no timestamp = oldest: it ages out rather than living forever


def _apply(log: TextLog, *, _held: bool = False, **kw: Any) -> int:
    """One full pass over every file of ``log`` under its write lock; a segment that was renamed under us is retried after a rescan.
    Malformed rows are dropped (see ``_strip_or_drop``) and counted in the return value; their number alone (never their content) is
    logged. ``_held``: the caller already holds ``locked(log)`` (the owner script keeps it across backup + rewrite + verify; the
    flock is not re-entrant)."""
    seen = [0]                                                  # malformed rows met by the CURRENT rewrite attempt

    def fn(line: str) -> Optional[str]:
        if _record(line) is None:
            seen[0] += 1
        return _strip_or_drop(log, line, **kw)

    total = malformed = 0
    with (contextlib.nullcontext() if _held else locked(log)):
        for _attempt in range(4):
            raced = False
            for seg in segments(log):
                seen[0] = 0
                try:
                    total += rewrite(seg, fn, unlocked_writer=log is not ROUTER_SHADOW)
                    malformed += seen[0]
                except RewriteRaced:
                    raced = True
            if not raced:
                if malformed:
                    logger.warning("local_text_logs: %s dropped %d malformed row(s)", log.name, malformed)
                return total
    raise RewriteRaced(f"{log.name}: still racing a rotation after 4 passes")


ADHOC_BACKUP_MAX_AGE_DAYS = 14
#: directory-name prefixes under the backup root that owner scripts write and that hold words or secrets (docs/knowledge/forget-reach.md)
ADHOC_BACKUP_PREFIXES = ("router-shadow-", "migrate-hermes-env-", "dead-units-")


def anchor_backup_dir(raw: Optional[str], home: Optional[Path] = None) -> Path:
    """Resolve a ``ZOE_ADHOC_BACKUP_DIR`` value to ONE absolute path. A relative value is anchored to the HOME directory (what the
    hourly user service sees as its cwd), never the caller's cwd - so the owner scripts and the sweep always agree on the place."""
    base = home or Path.home()
    if not raw:
        return base / ".zoe" / "backups"
    p = Path(raw).expanduser()
    if not p.is_absolute():
        logger.warning("ZOE_ADHOC_BACKUP_DIR is relative (%s); anchoring it to the home directory %s", raw, base)
        p = base / p
    return p


def adhoc_backup_root() -> Path:
    return anchor_backup_dir(os.environ.get("ZOE_ADHOC_BACKUP_DIR"))


def prune_adhoc_backups(now: Optional[float] = None) -> int:
    """Delete the owner scripts' one-off backups (raw text, copies of env files) older than ``ADHOC_BACKUP_MAX_AGE_DAYS``. A forget
    cannot rewrite them, so their age bound is the whole guarantee - it is ENFORCED here, not left to a note. Returns the count
    removed. Raises on a failure to delete (the sweep reports it)."""
    import shutil

    root = adhoc_backup_root()
    if not root.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - ADHOC_BACKUP_MAX_AGE_DAYS * 86400.0
    removed = 0
    for d in sorted(root.iterdir()):
        if d.is_dir() and not d.is_symlink() and d.name.startswith(ADHOC_BACKUP_PREFIXES) and d.stat().st_mtime < cutoff:
            shutil.rmtree(d)
            removed += 1
    return removed


def telegram_capture_dir() -> Optional[Path]:
    """The opt-in Telegram STT capture corpus (``routers/telegram_media.capture_dir``: ``ZOE_TELEGRAM_STT_CAPTURE_DIR``, unset = none).
    Each voice note is a pair ``tg-<stamp>-<pid>.wav`` + ``.txt`` (its transcript); no member id."""
    raw = str(_flag("ZOE_TELEGRAM_STT_CAPTURE_DIR") or "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser()
    if not root.is_absolute() or root.anchor != "/" or len(root.parts) < 2 or ".." in root.parts:
        raise ValueError("capture directory must be an absolute, non-root path without parent traversal")
    return root


@contextlib.contextmanager
def capture_directory(*, create: bool = False):
    """Resolve once and open each component without following links. All capture
    reads, writes and deletes use this directory descriptor, so renaming a
    parent or planting a symlink cannot redirect an operation outside the root.
    None means capture is disabled (or the configured directory is absent).
    """
    root = telegram_capture_dir()
    if root is None:
        yield None
        return
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            for part in root.parts[1:]:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        yield fd
    finally:
        os.close(fd)


def _capture_stat(directory: int, name: str):
    try:
        result = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(result.st_mode):
        raise OSError("capture entry is not a regular file")
    return result


def _capture_text(directory: int, name: str) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("capture transcript is not a regular file")
        return stream.read()


def _flock_capture(directory: int, *, wait: bool) -> bool:
    """Exclusive ``flock`` on the capture DIRECTORY descriptor: the one serialisation the pair writer (``write_capture_pair``) and the
    eraser (``erase_capture``) share. Each ``capture_directory()`` call opens its own descriptor, so two holders contend in one
    process as across processes, and no lock file is added to the corpus. ``wait``: the eraser waits up to ``LOCK_WAIT_S``
    (``TimeoutError``: the step fails and is retried); the writer never waits (it runs on a request) and gets False instead."""
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if not wait:
                return False
            if time.monotonic() > deadline:
                raise TimeoutError(f"capture directory lock busy for {LOCK_WAIT_S:.0f}s") from None
            time.sleep(0.05)


def write_capture_pair(wav_path: str, text: str, epoch: Optional[int]) -> bool:
    """Write one capture pair (``tg-<stamp>-<pid>.wav`` then ``.txt``) ALL OR NOTHING with respect to an erase. ``epoch``: the
    ``erase_epoch()`` captured BEFORE the audio was transcribed. Under the eraser's directory lock the pair is refused if an erase is
    in progress or ran since ``epoch`` (the transcript may name what it forgot), checked before the audio and again before the
    transcript; a refusal or failure after the audio was written removes the audio, so no half pair is left. Never waits: an
    erase holding the lock means this note is not captured. Returns True only when both files were written. Raises ``OSError``
    / ``ValueError`` (the caller logs them; capture is optional)."""
    with capture_directory(create=True) as directory:
        if directory is None or not _flock_capture(directory, wait=False):
            return False
        written: list[str] = []
        done = False

        def fresh() -> bool:
            return not erase_in_progress() and (epoch is None or erase_epoch() == epoch)

        def opener(name, flags):
            return os.open(name, flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)

        try:
            if not fresh():
                return False
            base = f"tg-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
            with open(wav_path, "rb") as source, open(f"{base}.wav", "xb", opener=opener) as dest:
                written.append(f"{base}.wav")              # only a file THIS call created is ever removed below
                shutil.copyfileobj(source, dest)
            if not fresh():
                return False
            with open(f"{base}.txt", "x", encoding="utf-8", opener=opener) as dest:
                written.append(f"{base}.txt")
                dest.write(text + "\n")
            done = True
            return True
        finally:
            if not done:
                for name in written:
                    try:
                        os.unlink(name, dir_fd=directory)
                    except FileNotFoundError:
                        pass
            fcntl.flock(directory, fcntl.LOCK_UN)


def erase_capture(*, match: Any = None, older_than: Optional[float] = None, everything: bool = False) -> int:
    """Delete capture pairs: every pair (``everything``), a pair whose transcript matches ``match``, or one older than ``older_than``
    (file mtime). Entity matching requires readable UTF-8 text: unreadable transcripts and orphaned WAVs are kept and reported
    as counts only. Full member erase deletes them unconditionally; retention still removes orphaned WAVs.
    The whole pass holds the capture directory lock (``_flock_capture``), so no pair is written half before and half after it.
    Returns the number of files removed. RAISES on a failed delete (the cascade step / sweep then fails, never silently)."""
    with capture_directory() as directory:
        if directory is None:
            return 0
        _flock_capture(directory, wait=True)
        try:
            return _erase_capture_held(directory, match=match, older_than=older_than, everything=everything)
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)


def _erase_capture_held(directory: int, *, match: Any, older_than: Optional[float], everything: bool) -> int:
    """``erase_capture``'s pass; the caller holds the capture directory lock."""
    removed = unreadable = orphaned = 0
    gone: set[str] = set()  # the listing is a snapshot: a pair deleted below must not be re-read as an orphan
    for name in sorted(os.listdir(directory)):
        entry = Path(name)
        if name in gone or not name.startswith("tg-") or entry.suffix not in (".wav", ".txt"):
            continue
        txt, wav = str(entry.with_suffix(".txt")), str(entry.with_suffix(".wav"))
        text_stat = _capture_stat(directory, txt)
        _capture_stat(directory, wav)
        if entry.suffix == ".wav" and text_stat is not None:
            continue
        if match is not None and not everything:
            if text_stat is None:
                orphaned += 1
                continue
            try:
                doomed = bool(match.search(_capture_text(directory, txt)))
            except (OSError, UnicodeError):
                unreadable += 1
                continue
        else:
            doomed = everything or text_stat is None
        if not doomed and match is None and older_than is not None:
            doomed = text_stat.st_mtime < older_than
        if doomed:
            for filename in (txt, wav):
                try:
                    os.unlink(filename, dir_fd=directory)
                    removed += 1
                    gone.add(filename)
                except FileNotFoundError:
                    pass
    if unreadable or orphaned:
        logger.warning("local_text_logs: entity capture skipped unreadable=%d orphaned=%d", unreadable, orphaned)
    return removed


def sweep(now: Optional[float] = None) -> dict[str, int]:
    """Apply the retention window to every registered log, and expire the owner scripts' one-off backups.
    ``{name: records stripped or dropped | backups removed}``; a value of -1 means that part FAILED (the hosting job must fail
    too: a retention pass that silently did not run leaves words behind). Never raises."""
    out: dict[str, int] = {}
    try:
        out["adhoc_backups"] = prune_adhoc_backups(now)
    except Exception as exc:  # noqa: BLE001
        logger.error("local_text_logs: backup expiry failed (%s)", type(exc).__name__)
        out["adhoc_backups"] = -1
    days = retention_days()
    if days is None:
        return out
    cutoff = (now if now is not None else time.time()) - days * 86400.0
    for log in active_logs():
        try:
            out[log.name] = _apply(log, older_than=cutoff)
        except Exception as exc:  # noqa: BLE001 - a retention pass must never break the job that hosts it
            logger.error("local_text_logs: sweep of %s failed (%s)", log.name, type(exc).__name__)
            out[log.name] = -1
    if extra_reach_on():
        try:
            out["telegram_capture"] = erase_capture(older_than=cutoff)
        except Exception as exc:  # noqa: BLE001
            logger.error("local_text_logs: sweep of telegram_capture failed (%s)", type(exc).__name__)
            out["telegram_capture"] = -1
    if any(v > 0 for v in out.values()):
        logger.info("local_text_logs: retention sweep %s", " ".join(f"{k}={v}" for k, v in out.items()))
    return out


_ERASE_EPOCH = 0
_ERASES_IN_PROGRESS = 0
_EPOCH_LOCK = threading.Lock()


def erase_in_progress() -> bool:
    """True from the start to the end of any erase (all passes). Appends are refused meanwhile, so an observation that captured
    the epoch after the initial bump cannot land between two passes."""
    return _ERASES_IN_PROGRESS > 0


def erase_epoch() -> int:
    """Generation counter bumped at the START and END of every erase. A writer that computes an observation off the append path
    (the shadow2 worker) captures this BEFORE computing and drops its append if it moved: the utterance may have predated a forget
    that finished while it was computing."""
    return _ERASE_EPOCH


# ── the per-turn epoch ──────────────────────────────────────────────────────────────────────────────────────────────────────
# A writer that reads ``erase_epoch()`` at its OWN start is too late on a voice turn: the words it logs were produced by STT before
# routing / intent detection began, so an erase that completed during STT is already inside that reading. The turn's epoch is read
# ONCE where its words do not exist yet (before the clip reaches STT; for typed text, where it enters this process) and rides the
# turn's context; every writer of an erasable store checks its append against it (``writer_epoch``). A ContextVar crosses
# ``await``, ``asyncio.ensure_future`` / ``create_task`` and ``asyncio.to_thread`` (each copies the context), not a bare thread,
# ``run_in_executor`` or a process boundary: there it is carried explicitly (``turn_token`` / an ``epoch`` argument).
STALE_EPOCH = -1                 # never an erase epoch: a turn holding it has every append refused
_TURN_EPOCH: "contextvars.ContextVar[Optional[int]]" = contextvars.ContextVar("local_text_logs_turn_epoch", default=None)
_BOOT = os.urandom(4).hex()      # a carried token names THIS process's counter (it restarts at 0)


def begin_turn(carried: Any = None) -> int:
    """Hold the erase epoch for the turn running in this context and return it: read now, before its words exist, unless the
    context already holds one (an in-process hand-over: ``/turn`` -> ``voice_command`` keeps the epoch read before STT).
    ``carried``: a ``turn_token()`` from an earlier request of the same turn (its words were produced there: a messaging voice note
    transcribed before its text comes back as a chat turn). A token for any other epoch or process (an erase ran since, a restart, a
    made-up value) holds ``STALE_EPOCH``, so a carried value can only refuse more, never less. In memory only: no disk, env or lock."""
    held = _TURN_EPOCH.get()
    ep = _ERASE_EPOCH if held is None else held
    if carried is not None and carried != f"{_BOOT}:{ep}":
        ep = STALE_EPOCH
    if ep != held:
        _TURN_EPOCH.set(ep)
    return ep


def turn_predates(epoch: Optional[int]) -> None:
    """The turn's words already existed when ``epoch`` was read, before ``begin_turn`` (the under-speech STT stream, opened while the
    member spoke). If an erase ran since, the turn holds ``STALE_EPOCH``. None = nothing to compare."""
    if epoch is not None and epoch != writer_epoch():
        _TURN_EPOCH.set(STALE_EPOCH)


def writer_epoch(own: Optional[int] = None) -> int:
    """The epoch a writer of an erasable store passes to its append: the turn's when the context holds one, else ``own`` (or now),
    so a typed turn with no carrier keeps the writer's own reading. ``own`` differing from the turn's means an erase ran between the
    two readings: ``STALE_EPOCH``."""
    held = _TURN_EPOCH.get()
    if held is None:
        return _ERASE_EPOCH if own is None else own
    return held if own is None or own == held else STALE_EPOCH


def turn_token() -> str:
    """The turn's epoch as an opaque token for a hop that leaves this process (returned to the client, sent back with the turn)."""
    return f"{_BOOT}:{writer_epoch()}"


def _bump_epoch(delta: int = 0) -> None:
    global _ERASE_EPOCH, _ERASES_IN_PROGRESS
    with _EPOCH_LOCK:
        _ERASE_EPOCH += 1
        _ERASES_IN_PROGRESS += delta


def erase_entity(rx: Any) -> int:
    """Drop every record whose text matches ``rx`` (a ``re.Pattern`` or ``memory_forgotten.LedgerPattern``). RAISES on an I/O
    failure so the cascade records the step as failed (a forget that left words behind must not read as done)."""
    import recall_gate_trace

    _bump_epoch(+1)
    try:
        # ... and the owner's opt-in recall-gate trace: a line whose words or row text name the entity, inside the same interval
        extra = erase_capture(match=rx) if extra_reach_on() else 0
        return sum(_apply(log, match=rx) for log in active_logs()) + recall_gate_trace.erase_entity(rx) + extra
    finally:
        _bump_epoch(-1)


def erase_all_text(user_id: Optional[str] = None) -> int:
    """Member erase. ``ZOE_TEXT_LOG_OWNER_TAG`` off (or no member id): the logs cannot be attributed to one member, so clear the text
    layer of every record. On: drop ``user_id``'s tagged lines whole and clear untagged lines as before; other members', guest and
    unknown lines stay (``_strip_or_drop``). The recall trace and the capture corpus stay household-wide. RAISES on failure."""
    import recall_gate_trace

    owner = _member_tag(user_id)
    _bump_epoch(+1)
    try:
        # ... and the owner's opt-in recall-gate trace (owner words + row text) the same household-wide way, inside the same interval
        extra = erase_capture(everything=True) if extra_reach_on() else 0
        return (sum(_apply(log, everything=True, owner=owner) if owner is not None else _apply(log, everything=True)
                    for log in active_logs()) + recall_gate_trace.erase_all() + extra)
    finally:
        _bump_epoch(-1)


# ── owner tags (``ZOE_TEXT_LOG_OWNER_TAG``, off | on, default off) ─────────────────────────────────────────────────────────────
OWNER_FIELD = "owner"
GUEST_TAG = "@guest"             # a generic guest principal (``guest`` / ``voice-guest`` / ``guest-<id>``): nobody named
NAMED_GUEST_TAG = "@named-guest" # a NAMED guest the server matched by voice (``named_guests.current``): not a member's words
UNKNOWN_TAG = "@unknown"         # nobody identified: no principal, a device / shared household principal, an internal caller
#: tags that cannot tell whose words a line holds: a member erase treats them like an untagged line (they may be that member's)
CANNOT_TELL_TAGS = frozenset({GUEST_TAG, UNKNOWN_TAG})
_GUEST_IDS = frozenset({"guest", "voice-guest"})
_NOBODY_IDS = frozenset({"", "unknown", "anonymous", "voice-daemon", "family-admin", "__household__", "household", "panel", "system"})
#: the member this turn's words belong to, once a turn's entry point has identified the speaker (``note_owner``); read by the
#: writers through ``owner_of``. A ContextVar: a task or ``to_thread`` the turn spawns copies it, another panel's turn never sees it.
_TURN_OWNER: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("local_text_logs_turn_owner", default=None)


def owner_tag_on() -> bool:
    """``ZOE_TEXT_LOG_OWNER_TAG`` (off | on, default off): new lines carry ``owner`` and a member erase removes only that member's."""
    return str(_flag("ZOE_TEXT_LOG_OWNER_TAG")).lower() == "on"


def _classify(user_id: Any) -> str:
    """A principal as an owner tag: a member id, ``GUEST_TAG`` or ``UNKNOWN_TAG`` (never blank; a fixed tag is never a member id)."""
    u = str(user_id or "").strip()
    low = u.lower()
    if low in _GUEST_IDS or low.startswith("guest-"):
        return GUEST_TAG
    if low in _NOBODY_IDS or u.startswith("@") or low.startswith("internal-"):
        return UNKNOWN_TAG
    return u


def note_owner(user_id: Optional[str]) -> None:
    """A turn's entry point has identified who is speaking (a voice turn knows it only after STT and the speaker check): the rest of
    the turn's lines carry them. The caller has checked the flag. Never raises."""
    try:
        if user_id:
            _TURN_OWNER.set(str(user_id))
    except Exception:  # noqa: BLE001 - tagging must never break a turn
        pass


def owner_of(user_id: Any = None) -> str:
    """The owner tag of a line written now. A NAMED GUEST bound to this turn wins (``NAMED_GUEST_TAG``: the voice matched a
    guest, whatever session the panel holds). Then ``user_id`` when the write site has one that names somebody; else the turn's
    noted speaker (``note_owner``); else whoever the request or turn acts for (``kernel_door.acting``); else ``UNKNOWN_TAG``.
    Modules are only looked up if already loaded (this module stays stdlib-only for the hourly job)."""
    ng = sys.modules.get("named_guests")
    try:
        if ng is not None and ng.current() is not None:
            return NAMED_GUEST_TAG
    except Exception:  # noqa: BLE001
        pass
    tag = _classify(user_id)
    if tag != UNKNOWN_TAG:
        return tag
    held = _TURN_OWNER.get()
    if held:
        return _classify(held)
    kd = sys.modules.get("kernel_door")
    try:
        act = kd.acting() if kd is not None else None
    except Exception:  # noqa: BLE001
        act = None
    return _classify(act[0]) if act else UNKNOWN_TAG


def with_owner(line: str, user_id: Any = None, *, tag: Optional[str] = None) -> str:
    """``line`` (one JSON object) with an ``owner`` field ADDED at the end; every existing byte before the closing brace is kept, so
    every reader parses it as before. A line that is not a JSON object, or already has the field, is returned unchanged.
    ``tag``: an owner tag already resolved (a deferred line); else ``owner_of(user_id)``."""
    body = line.rstrip("\n").rstrip()
    rec = _record(body)
    if rec is None or OWNER_FIELD in rec or not body.endswith("}"):
        return line
    field = json.dumps(OWNER_FIELD) + ": " + json.dumps(tag or owner_of(user_id))
    return body[:-1] + (", " if rec else "") + field + "}"


def _member_tag(user_id: Optional[str]) -> Optional[str]:
    """The tag a member erase for ``user_id`` removes, or None (flag off, or the id names no member: then the erase is main's)."""
    if user_id is None or not owner_tag_on():
        return None
    tag = _classify(user_id)
    return None if tag in CANNOT_TELL_TAGS else tag


# ── a voice turn's lines wait for its speaker (owner tags on only) ─────────────────────────────────────────────────────────────
# A voice turn writes lines before the server knows who spoke: the STT audit line (built when the clip is transcribed) and the
# router shadow lines (``semantic_router.route`` runs before ``voice_command`` resolves a fresh PIN member, a panel binding or a
# named guest). Tagging them at write time would guess from the request principal and could name the WRONG member, whose erase
# then misses the line (review #3007). So a voice turn opens a pending-speaker hold (``open_turn``: the STT line's ``hold=True``,
# and ``voice_command`` before it routes) and every line written in its context while the speaker is pending - from the loop or a
# ``to_thread`` worker, which copies the context - is held exactly as built (same ``ts``, fields, epoch) until ``turn_identified``
# appends it tagged with the final speaker. A turn that never gets that far (empty transcript, an error, a request that only
# transcribes) appends its held lines when the task that opened the hold ends, tagged with the LATEST speaker the hold learned of:
# a named guest or a voice-identified member matched before ``voice_command`` routes (its ``open_turn`` call, which runs after that
# match and refreshes the hold; the done callback itself runs in the context copied when the hold opened and cannot see the turn's
# later ContextVars), else the request's AUTHENTICATED principal (``principal``, else whoever the request acts for), and
# ``UNKNOWN_TAG`` only when there is none: a member's transcription request is that member's, so their erase removes it and another
# member's does not; a named guest's words are ``NAMED_GUEST_TAG``, never the signed-in member's.
# The flush runs ON the event loop (``turn_identified``, the task's done callback), and each append takes the log's write lock, which
# a rewrite pass or a ``to_thread`` router write may hold. So a resolved hold never writes on the calling thread: its lines go, in
# order, to ONE writer thread (``_held_writer``, a single-worker FIFO), and so does every later line of the same turn, so a line
# never lands ahead of a line held before it. No await is added; each append is the writer's own (epoch-checked, as always).
# Off: never reached (no thread, no import).
_HELD_WRITER: Any = None
_HELD_WRITER_INIT = threading.Lock()


def _held_writer() -> Any:
    """The single-worker executor held lines are appended on (created on first use: owner tags on only)."""
    global _HELD_WRITER
    if _HELD_WRITER is None:
        with _HELD_WRITER_INIT:
            if _HELD_WRITER is None:
                from concurrent.futures import ThreadPoolExecutor    # stdlib; reached only with tags on

                _HELD_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="text-log-held")
    return _HELD_WRITER


def _write_batch(batch: list[tuple[str, Callable[[str], bool]]]) -> None:
    for text, write in batch:
        try:
            write(text)
        except Exception as exc:  # noqa: BLE001 - an audit line must never break a turn (same as the direct write)
            logger.debug("local_text_logs: held line not written (%s)", type(exc).__name__)


def _write_off_loop(batch: list[tuple[str, Callable[[str], bool]]]) -> None:
    """Queue ``batch`` (already tagged) on the held-line writer, behind everything queued before it. Never waits on a write lock."""
    try:
        _held_writer().submit(_write_batch, batch)
    except RuntimeError:                              # interpreter shutting down: no thread to hand it to, write it here
        _write_batch(batch)


def drain_held_writes(timeout: float = 5.0) -> bool:
    """Wait until every held line queued so far is written (tests; a shutdown). True when drained within ``timeout``."""
    w = _HELD_WRITER
    if w is None:
        return True
    try:
        w.submit(lambda: None).result(timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


def _principal_tag(principal: Any, speaker: Any = None) -> str:
    """The tag of a turn whose speaker is never resolved, from what is known NOW: a named guest bound to this turn
    (``NAMED_GUEST_TAG``), else the voice-matched member ``speaker``, else the request's authenticated principal (a user id, or the
    voice endpoint's auth ``caller`` dict), else whoever the request acts for (``owner_of``), else ``UNKNOWN_TAG``."""
    if isinstance(principal, dict):
        principal = principal.get("user_id")
    try:
        if speaker is not None:
            tag = owner_of(speaker)                   # a bound named guest wins inside owner_of
            if tag not in CANNOT_TELL_TAGS:
                return tag
        return owner_of(principal)
    except Exception:  # noqa: BLE001
        return UNKNOWN_TAG


class _Held:
    __slots__ = ("lines", "tag", "done", "lock")

    def __init__(self, tag: str = UNKNOWN_TAG) -> None:
        self.lines: list[tuple[str, Callable[[str], bool]]] = []
        self.tag = tag                                # the fallback until ``turn_identified``: the request's principal
        self.done = False
        self.lock = threading.Lock()                  # a ``to_thread`` router write may race the loop's flush

    def submit(self, line: str, write: Callable[[str], bool], owner: Any = None) -> bool:
        """Hold ``line`` while the speaker is pending; once resolved, queue it on the held-line writer with the turn's tag (or the
        site's own ``owner`` when it names one), behind the turn's held lines. True when the line is ACCEPTED (held or queued), not
        when it is written: the append happens later on the writer thread and may still be refused there (lock busy, an erase)."""
        text = with_owner(line, owner) if owner is not None else None     # in the caller's context (named guest, turn owner)
        with self.lock:
            if not self.done:
                self.lines.append((line, write))
                return True
            _write_off_loop([(text if text is not None else with_owner(line, tag=self.tag), write)])
        return True

    def flush(self, tag: Optional[str] = None) -> None:
        with self.lock:
            if self.done:
                return
            self.done = True
            if tag:
                self.tag = tag
            lines, self.lines = self.lines, []
            if lines:                                 # queued under the lock: a later line of the turn cannot overtake them
                _write_off_loop([(with_owner(line, tag=self.tag), write) for line, write in lines])


_HELD: "contextvars.ContextVar[Optional[_Held]]" = contextvars.ContextVar("local_text_logs_held_lines", default=None)


def open_turn(principal: Any = None, speaker: Any = None) -> None:
    """Owner tags ON (the caller checked): this voice turn's speaker is not known yet, so the lines its context writes from now on
    are held for ``turn_identified`` (see ``_Held``). ``principal``: the request's authenticated principal (a user id, or the voice
    endpoint's auth ``caller`` dict); ``speaker``: a member the voice already matched. With a named guest bound to the turn they set
    the tag used if the speaker is never resolved (``_principal_tag``). Reuses a hold still pending (``/turn_stream`` opens it at
    STT and hands its context to ``voice_command``), refreshing that tag with what is known now. Outside a running asyncio task
    there is no turn to wait for: nothing is opened. Never raises."""
    import asyncio                                    # stdlib; reached only with tags on

    try:
        task = asyncio.current_task()
    except RuntimeError:
        return
    try:
        held = _HELD.get()
        if task is None:
            return
        if held is not None and not held.done:
            latest = _principal_tag(principal, speaker)
            if latest not in CANNOT_TELL_TAGS or held.tag in CANNOT_TELL_TAGS:
                with held.lock:                       # the latest known speaker; a cannot-tell never overwrites a known one
                    if not held.done:
                        held.tag = latest
            return
        held = _Held(_principal_tag(principal, speaker))
        _HELD.set(held)
        task.add_done_callback(lambda _t, h=held: h.flush())
    except Exception:  # noqa: BLE001 - tagging must never break a turn
        pass


def submit_line(line: str, write: Callable[[str], bool], owner: Any = None) -> bool:
    """Owner tags ON (the caller checked): ``write`` (the log's own locked append) ``line`` with its owner tag - held first if this
    context's voice turn has not resolved its speaker yet (``_Held.submit``), else tagged now (``with_owner(line, owner)``)."""
    held = _HELD.get()
    if held is not None:
        return held.submit(line, write, owner)
    return write(with_owner(line, owner))


def turn_identified(user_id: Optional[str]) -> None:
    """The turn's speaker is resolved (``voice_command``: the identity its own writes are attributed to). Note it for the turn's
    later lines and append every held line tagged with it. The caller checked the flag. Never raises."""
    try:
        if user_id:
            _TURN_OWNER.set(str(user_id))
        held = _HELD.get()
        if held is not None:
            held.flush(owner_of(user_id))
    except Exception:  # noqa: BLE001 - tagging must never break a turn
        pass


def count_malformed(log: TextLog) -> int:
    """How many non-blank rows across the log's files are not a JSON object - counts only. Every sweep and erasure drops them."""
    n = 0
    for seg in segments(log):
        for line in seg.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip() and _record(line) is None:
                n += 1
    return n


def count_text(log: TextLog) -> tuple[int, int]:
    """``(records, records still carrying text)`` across the log's files - counts only, for dry runs and reports."""
    total = with_text = 0
    for seg in segments(log):
        for line in seg.read_text(encoding="utf-8", errors="replace").splitlines():
            rec = _record(line)
            if rec is None:
                continue
            total += 1
            if isinstance(rec.get(log.text_field), str) and rec.get(log.text_field):
                with_text += 1
    return total, with_text
