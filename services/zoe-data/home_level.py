"""A child's HOME-CONTROL LEVEL: what an adult lets each child control in the house (``ZOE_OS_HOME=kernel``).

A level is a set of CLASSES of thing (never a device): ``light``, ``switch``, ``climate``, ``cover``, ``lock``, ``scene``,
``media``, ``other``. It is stated per child in ``home-levels.json`` beside the kernel's roster (``ZOE_OS_SHADOW_DIR``, 0600),
as a level's name (``none``, ``lights``, ``comfort``, ``most``) or a plain list of classes. The KERNEL reads that file and
decides with it (``labs/zoe-os/zoe_os/home_door.py``); zoe-data only writes it. A child with nothing stated has ``lights``.

SETTING a level is a change like any other: asked first (``level.set``), an adult only. With the door on, a kernel that cannot
be asked means the level is NOT changed.

ONE WRITER: the zoe-data process, through :func:`set_level` and :func:`forget_user`, and nothing else. A change is ordered
against a forget of the same member by the member's erase gate (``user_erase_gate``), which lives in that one process: a
second process writing the file could put a forgotten child's entry back, and no mark in a file can order two processes
without leaving a trace of the forgotten member. So the command line only SHOWS what is stated; it does not write. The setter
is the settings path (panel, phone, a verified adult's voice), which calls :func:`set_level` inside zoe-data.

    python3 home_level.py --show
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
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


def read(where: Optional[Path] = None) -> dict:
    """What is stated now (empty when there is no file, or it cannot be read)."""
    try:
        raw = json.loads((where or path()).read_text("utf-8")).get("levels")
        return {k: v for k, v in raw.items() if isinstance(k, str)} if isinstance(raw, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _write(levels: dict, where: Path) -> None:
    """Atomic, 0600: a unique temp file in the same directory, fsync, rename."""
    fd, tmp = tempfile.mkstemp(dir=str(where.parent), prefix=".home-levels-")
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


_GONE = object()


class Forgotten(LevelError):
    """The member was forgotten after this change began: nothing is written (a forgotten member's entry is never put back)."""


def _read_strict(where: Path) -> dict:
    """What is stated, for a WRITER: a missing file is empty; a file that cannot be read or is not the stored shape RAISES.
    A writer must never take "could not read" for "nothing stated": it would then replace everyone's levels with a fresh file
    (a change), or report a forgotten member's entry as already gone while it is still on disk (a forget). The lenient
    :func:`read` is for showing what is stated only; the kernel's own reader (``home_door.file_levels``) states NOTHING for an
    unreadable file, so every child then has the default level, never more."""
    try:
        text = where.read_text("utf-8")
    except FileNotFoundError:
        return {}
    raw = json.loads(text).get("levels")              # a JSON error, or not an object: raises (ValueError / AttributeError)
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
        raise ValueError("the levels file is not the stored shape")
    return dict(raw)


def _change(where: Path, member: str, value: Any) -> bool:
    """IN A THREAD: every filesystem call here (the existence check, the lock, the read, the write and its fsync) stays off the
    event loop. Called ONLY by :func:`set_level` and :func:`forget_user`, each under the member's erase gate. The file lock
    keeps the read, the edit and the replacement together (two changes for different children started together would
    otherwise both read the same file and the later replacement would drop the other's; the atomic rename only prevents a torn
    file). ``value`` = the level to store, or ``_GONE`` to remove the member's entry. True when the file was changed. RAISES
    when the file is there but cannot be read (``_read_strict``): nothing is written. A forget with no file at all has nothing
    to remove and makes nothing (no lock file, no directory)."""
    if value is _GONE and not where.exists():
        return False
    with open(where.with_name(where.name + ".lock"), "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        levels = _read_strict(where)
        if value is _GONE:
            if member not in levels:
                return False
            del levels[member]
        else:
            levels[member] = value
        _write(levels, where)
        return True


async def _in_thread(fn, *args):
    """Run ``fn`` in a thread and do not come back, by a result OR by a cancellation, until that thread has finished.

    ``asyncio.to_thread`` alone returns to a cancelled caller at once while its thread keeps running: the caller would leave
    the member's erase gate with a write still on its way, and a forget could then run, find nothing, and have the entry
    written after it. So a cancellation waits here, still inside the caller's gate, for the thread to end, and is raised only
    then."""
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(work)
        if not work.cancelled():
            work.exception()                # its outcome is known and deliberately dropped: the cancellation is what is raised
        raise


async def forget_user(member: str, *, where: Optional[Path] = None) -> int:
    """A member is forgotten or deleted: their entry (their id and their level) is removed from the levels file, under the
    same lock a change takes. Returns entries removed (0 or 1; 0 when there is no file). RAISES on a file it cannot read or
    rewrite: ``delete_user`` fails closed on it, as on every other store. No filesystem call is made on the event loop."""
    if not (isinstance(member, str) and member):
        return 0
    import user_erase_gate

    async with user_erase_gate.erasing(member):                  # bumps the member's erase generation before it waits its turn
        return int(await _in_thread(_change, where or path(), member, _GONE))


async def set_level(actor: str, child: str, level: Any, *, where: Optional[Path] = None) -> Any:
    """State ``child``'s level, as ``actor``. Asked first when the home door is on: a refusal raises
    ``action_doors.HomeRefused`` (``adults_only``: only an adult sets a level), and a kernel that could not be asked raises it
    too (``unavailable``): a level is never changed unchecked. Returns the level as stored."""
    import action_doors
    import kernel_door
    import os_shadow
    import user_erase_gate

    # BEFORE THE FIRST AWAIT: the child's erase generation as this change began. A forget of the child that lands while this
    # waits (for the kernel's answer, for its turn) bumps it, and the write below is then refused: a forgotten member's entry
    # is never put back. (This process is the file's only writer, so this gate is the whole order.)
    erased_at = user_erase_gate.generation(child) if isinstance(child, str) else 0
    stamps_at = kernel_door.stamps_now("home")
    if not (isinstance(child, str) and _ID.match(child)) or not (isinstance(actor, str) and _ID.match(actor)):
        raise LevelError("not a member id")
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
        async with user_erase_gate.writing(child, erased_at) as may:        # held through the write: a forget waits for it
            if not may:
                raise Forgotten("that member was forgotten while this was being set")
            await _in_thread(_change, where, child, stored)     # off the loop; a cancellation waits for it, inside the gate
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
