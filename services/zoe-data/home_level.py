"""A child's HOME-CONTROL LEVEL: what an adult lets each child control in the house (``ZOE_OS_HOME=kernel``).

A level is a set of CLASSES of thing (never a device): ``light``, ``switch``, ``climate``, ``cover``, ``lock``, ``scene``,
``media``, ``other``. It is stated per child in ``home-levels.json`` beside the kernel's roster (``ZOE_OS_SHADOW_DIR``, 0600),
as a level's name (``none``, ``lights``, ``comfort``, ``most``) or a plain list of classes. The KERNEL reads that file and
decides with it (``labs/zoe-os/zoe_os/home_door.py``); zoe-data only writes it. A child with nothing stated has ``lights``.

SETTING a level is a change like any other: asked first (``level.set``), an adult only. With the door on, a kernel that cannot
be asked means the level is NOT changed.

ONE WRITER: the zoe-data process, through :func:`set_level` and :func:`forget_user`, and nothing else. A change is ordered
against a forget of the same member WHERE THE WRITE HAPPENS: one lock (``_guard``) around every read-edit-write, and a
per-member count of forgets (``_erased``) that a forget bumps under that lock and a change re-checks under it. That order
holds whatever becomes of any task (a cancelled caller, a shutdown): a write that reaches the lock after a forget is refused
there. It lives in this one process, so a second process writing the file could put a forgotten child's entry back, and no
mark in a file can order two processes without leaving a trace of the forgotten member. So the command line only SHOWS what
is stated; it does not write. The setter is the settings path (panel, phone, a verified adult's voice), which calls
:func:`set_level` inside zoe-data.

    python3 home_level.py --show
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

FILE = "home-levels.json"
CLASSES = ("light", "switch", "climate", "cover", "lock", "scene", "media", "other")
NAMED = ("none", "lights", "comfort", "most")
_ID = re.compile(r"[A-Za-z0-9._:@_-]{1,80}\Z")


class LevelError(ValueError):
    """The level, or the id, is not one that can be stated."""


def parse(level: Any):
    """A level as it is stored: a known name, or a de-duplicated list of known classes. Anything else raises ``LevelError``."""
    if isinstance(level, str) and level in NAMED:
        return level
    parts = [p.strip() for p in level.split(",")] if isinstance(level, str) else list(level or [])
    if not parts or not all(isinstance(p, str) and p in CLASSES for p in parts):
        raise LevelError("a level is one of " + ", ".join(NAMED) + ", or a list of " + ", ".join(CLASSES))
    return sorted(set(parts))


def path() -> Path:
    import os_shadow

    return Path(os_shadow.state_dir()) / FILE


def _text(where: Path) -> Optional[str]:
    """The file's text, or None when there is no file. Opened WITHOUT BLOCKING and never through a link, then checked on the
    open file itself to be a plain file: a pipe or a device put at the path is refused at once (``ValueError``), never read
    (a plain read of a pipe waits for a writer for ever). Any other failure raises ``OSError``."""
    try:
        fd = os.open(where, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("the levels file is not a plain file")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks).decode("utf-8")
            chunks.append(chunk)
    finally:
        os.close(fd)


def read(where: Optional[Path] = None) -> dict:
    """What is stated now (empty when there is no file, or it cannot be read). For SHOWING only."""
    try:
        raw = json.loads(_text(where or path()) or "{}").get("levels")
        return {k: v for k, v in raw.items() if isinstance(k, str)} if isinstance(raw, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _write(levels: dict, where: Path) -> None:
    """Atomic, 0600: a unique temp file in the same directory, fsync, rename."""
    fd, tmp = tempfile.mkstemp(dir=str(where.parent), prefix=_TMP)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"levels": levels}, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, where)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_TMP = ".home-levels-"       # the prefix of ``_write``'s temp file, in the levels file's own directory


def _sweep(where: Path) -> None:
    """Remove every leftover temp file of ``_write`` beside the levels file. Called under ``_guard``, where no write of this
    process is in flight, so any such file is an orphan: a process that died between writing it and renaming it left a copy of
    the levels (children's ids and levels) that nothing else would ever look at. RAISES if one cannot be removed (a forget
    then fails closed). A missing directory has nothing to sweep."""
    try:
        names = [e.name for e in os.scandir(where.parent) if e.name.startswith(_TMP)]
    except FileNotFoundError:
        return
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(where.parent / name)


_GONE = object()
#: ONE read-edit-write at a time in this process (its only writer), and the place a change is ordered against a forget
_guard = threading.Lock()
#: how many times each member has been forgotten in this process. Bumped under ``_guard`` by a forget; a change notes it
#: before it first waits and is refused under ``_guard`` if it moved. Counts only: never written anywhere.
_erased: dict = {}


class Forgotten(LevelError):
    """The member was forgotten after this change began: nothing is written (a forgotten member's entry is never put back)."""


def _read_strict(where: Path) -> dict:
    """What is stated, for a WRITER: a missing file is empty; a file that cannot be read, is not a plain file or is not the
    stored shape RAISES. A writer must never take "could not read" for "nothing stated": it would then replace everyone's
    levels with a fresh file (a change), or report a forgotten member's entry as already gone while it is still on disk (a
    forget). The lenient :func:`read` is for showing what is stated only; the kernel's own reader (``home_door.file_levels``)
    states NOTHING for an unreadable file, so every child then has the default level, never more."""
    text = _text(where)
    if text is None:
        return {}
    raw = json.loads(text).get("levels")              # a JSON error, or not an object: raises (ValueError / AttributeError)
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
        raise ValueError("the levels file is not the stored shape")
    return dict(raw)


def _change(where: Path, member: str, value: Any, seen: Optional[int] = None) -> bool:
    """IN A THREAD: every filesystem call here stays off the event loop, and none of them can wait on a pipe (``_text``).
    Called ONLY by :func:`set_level` and :func:`forget_user`. Everything is done under ``_guard``:

    - a FORGET (``value`` is ``_GONE``) bumps the member's count FIRST, file or no file, then removes their entry;
    - a CHANGE is refused (:class:`Forgotten`) when the member's count is not the one ``seen`` when the change began.

    So a change that reaches the lock after a forget of that member never writes, whatever happened to the task that started
    it. True when the file was changed. RAISES when the file is there but cannot be read (``_read_strict``): nothing is
    written. A forget with no file removes nothing and makes nothing."""
    with _guard:
        if value is _GONE:
            _erased[member] = _erased.get(member, 0) + 1
            _sweep(where)                             # an orphaned temp copy may hold this member too: gone before anything else
            if not where.exists():
                return False
            levels = _read_strict(where)
            if member not in levels:
                return False
            del levels[member]
        else:
            if _erased.get(member, 0) != seen:
                raise Forgotten("that member was forgotten while this was being set")
            levels = _read_strict(where)
            levels[member] = value
            _sweep(where)
        _write(levels, where)
        return True


async def forget_user(member: str, *, where: Optional[Path] = None) -> int:
    """A member is forgotten or deleted: their entry (their id and their level) is removed from the levels file, and every
    change of theirs that began before now is refused when it reaches the file. Returns entries removed (0 or 1; 0 when there
    is no file). RAISES on a file it cannot read or rewrite: ``delete_user`` fails closed on it, as on every other store. No
    filesystem call is made on the event loop, and none can wait on a pipe."""
    if not (isinstance(member, str) and member):
        return 0
    return int(await asyncio.to_thread(_change, where or path(), member, _GONE))


async def set_level(actor: str, child: str, level: Any, *, where: Optional[Path] = None) -> Any:
    """State ``child``'s level, as ``actor``. Asked first when the home door is on: a refusal raises
    ``action_doors.HomeRefused`` (``adults_only``: only an adult sets a level), and a kernel that could not be asked raises it
    too (``unavailable``): a level is never changed unchecked. Returns the level as stored."""
    import action_doors
    import kernel_door
    import os_shadow
    import user_erase_gate

    # BEFORE THE FIRST AWAIT: how many times the child had been forgotten when this change began. A forget that lands while
    # this waits (for the kernel's answer, for a thread) bumps it, and the write is then refused under the file's lock.
    seen = _erased.get(child, 0) if isinstance(child, str) else 0
    with kernel_door.request_scope():           # this change is its own unit of work (joins the caller's request when one is open)
        stamps_at = kernel_door.stamps_now("home")
    if not (isinstance(child, str) and _ID.match(child)) or not (isinstance(actor, str) and _ID.match(actor)):
        raise LevelError("not a member id")
    if user_erase_gate.in_progress(child):
        raise Forgotten("that member is being forgotten")       # a whole-member erase is running: nothing new about them
    stored = parse(level)
    asked = None
    if stamps_at is not None:
        decision, reason, ask, stamps = await os_shadow.ask_door("home", "level.set", actor, target=None, owner=child, household=False,
                                                                 stamps_at=stamps_at)
        if decision != "allow":
            raise action_doors.HomeRefused(reason if decision == "refuse" else "unavailable")
        asked = kernel_door.Decision(decision, reason, ask, stamps=stamps, area="home")
    where = where or path()
    try:
        await asyncio.to_thread(_change, where, child, stored, seen)      # the file work never runs on the event loop
    except asyncio.CancelledError:
        raise           # the thread may still write (or be refused): not reported, so the kernel closes the ask ``uncertain``
    except BaseException:
        kernel_door.wrote(asked, "failed")
        raise
    kernel_door.wrote(asked)
    return stored


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Show what each child may control in the house (their home-control level).")
    ap.add_argument("--show", action="store_true", help="print what is stated (the default)")
    ap.add_argument("--by", help=argparse.SUPPRESS)              # the old setter's arguments: still parsed, so it can say why not
    ap.add_argument("pairs", nargs="*", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.pairs or args.by:
        # this tool is a second process: it must not write the file (see the module docstring, ONE WRITER)
        print("levels are set through Zoe's settings, not from the command line; this tool only shows them (--show)",
              file=sys.stderr)
        return 2
    print(json.dumps(read(), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
