"""A child's HOME-CONTROL LEVEL: what an adult lets each child control in the house (``ZOE_OS_HOME=kernel``).

A level is a set of CLASSES of thing (never a device): ``light``, ``switch``, ``climate``, ``cover``, ``lock``, ``scene``,
``media``, ``other``. It is stated per child in ``home-levels.json`` beside the kernel's roster (``ZOE_OS_SHADOW_DIR``, 0600),
as a level's name (``none``, ``lights``, ``comfort``, ``most``) or a plain list of classes. The KERNEL reads that file and
decides with it (``labs/zoe-os/zoe_os/home_door.py``); zoe-data only writes it. A child with nothing stated has ``lights``.

SETTING a level is a change like any other: asked first (``level.set``), an adult only. With the door on, a kernel that cannot
be asked means the level is NOT changed. With the door off the file is written as the roster tool writes its own (an operator
on the box).

There is no settings screen yet. The command line is the setter:

    python3 home_level.py --by <adult member id> <child id>=<level>      e.g.  member-kip=comfort   member-kip=light,switch
    python3 home_level.py --show
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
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


def _write(levels: dict, where: Path, forgotten: Optional[dict] = None) -> None:
    """Atomic, 0600: a unique temp file in the same directory, fsync, rename."""
    fd, tmp = tempfile.mkstemp(dir=str(where.parent), prefix=".home-levels-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"levels": levels, **({"forgotten": forgotten} if forgotten else {})}, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, where)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


_GONE = object()


#: how long a forget's mark is kept in the file. It only has to outlive a change that STARTED before the forget, and no change is
#: in flight for a day; after that the mark is dropped at the next write.
FORGOTTEN_KEEP_S = 86400.0


class Forgotten(LevelError):
    """The member was forgotten after this change began: nothing is written (a forgotten member's entry is never put back)."""


def _tag(member: str) -> str:
    """How a forgotten member is named in the file: a digest, never the id (the id is what the forget removes)."""
    return hashlib.sha256(member.encode("utf-8")).hexdigest()[:24]


def _read_strict(where: Path) -> tuple:
    """``(levels, forgotten marks)`` for a WRITER: a missing file is empty; a file that cannot be read or is not the stored
    shape RAISES. A writer must never take "could not read" for "nothing stated": it would then replace everyone's levels with
    a fresh file (a change), or report a forgotten member's entry as already gone while it is still on disk (a forget). The
    lenient :func:`read` is for showing what is stated only; the kernel's own reader (``home_door.file_levels``) states NOTHING
    for an unreadable file, so every child then has the default level, never more."""
    try:
        text = where.read_text("utf-8")
    except FileNotFoundError:
        return {}, {}
    doc = json.loads(text)
    raw, marks = doc.get("levels"), doc.get("forgotten", {})    # a JSON error, or not an object: raises
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw) or not isinstance(marks, dict):
        raise ValueError("the levels file is not the stored shape")
    return dict(raw), {k: float(v) for k, v in marks.items() if isinstance(k, str) and isinstance(v, (int, float))}


def _change(where: Path, member: str, value: Any, started: Optional[float] = None) -> bool:
    """IN A THREAD: every filesystem call here (the existence check, the lock, the read, the write and its fsync) stays off the
    event loop. ONE WRITER AT A TIME across the read, the edit and the replacement: two changes started together would
    otherwise both read the same file and the later replacement would drop the other's. (The atomic rename only prevents a
    torn file.) ``value`` = the level to store, or ``_GONE`` to remove the member's entry. True when the file was changed.
    RAISES when the file is there but cannot be read (``_read_strict``): nothing is written. A forget with no file at all has
    nothing to remove and makes nothing (no lock file, no directory).

    ORDERED AGAINST A FORGET, in the file itself, so it holds across processes (the command-line setter is another process)
    and with the door off: a forget leaves a mark (a digest of the member's id and when), and a change that ``started``
    before that mark is refused (:class:`Forgotten`) under this same lock. A change begun after the forget is an ordinary one."""
    if value is _GONE and not where.exists():
        return False
    with open(where.with_name(where.name + ".lock"), "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        levels, forgotten = _read_strict(where)
        now = time.time()
        forgotten = {k: at for k, at in forgotten.items() if now - at < FORGOTTEN_KEEP_S}
        if value is _GONE:
            had = levels.pop(member, _GONE) is not _GONE
            forgotten[_tag(member)] = now
            _write(levels, where, forgotten)                  # the mark is written even when there was no entry to remove
            return had
        if forgotten.get(_tag(member), float("-inf")) >= (now if started is None else started):
            raise Forgotten("that member was forgotten while this was being set")
        levels[member] = value
        _write(levels, where, forgotten)
        return True


async def forget_user(member: str, *, where: Optional[Path] = None) -> int:
    """A member is forgotten or deleted: their entry (their id and their level) is removed from the levels file, under the
    same lock a change takes. Returns entries removed (0 or 1; 0 when there is no file). RAISES on a file it cannot read or
    rewrite: ``delete_user`` fails closed on it, as on every other store. No filesystem call is made on the event loop."""
    if not (isinstance(member, str) and member):
        return 0
    import user_erase_gate

    async with user_erase_gate.erasing(member):                  # bumps the member's erase generation before it waits its turn
        return int(await asyncio.to_thread(_change, where or path(), member, _GONE))


async def set_level(actor: str, child: str, level: Any, *, where: Optional[Path] = None) -> Any:
    """State ``child``'s level, as ``actor``. Asked first when the home door is on: a refusal raises
    ``action_doors.HomeRefused`` (``adults_only``: only an adult sets a level), and a kernel that could not be asked raises it
    too (``unavailable``): a level is never changed unchecked. Returns the level as stored."""
    import action_doors
    import kernel_door
    import os_shadow
    import user_erase_gate

    # BEFORE THE FIRST AWAIT: when this change began, by the clock and by the child's erase generation. A forget of the child
    # that lands while this waits (for the kernel's answer, for its turn) must not find its entry put back afterwards.
    started = time.time()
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
            await asyncio.to_thread(_change, where, child, stored, started)     # the lock and the file work never run on the loop
    except BaseException:
        kernel_door.wrote(asked, "failed")
        raise
    kernel_door.wrote(asked)
    return stored


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="State what a child may control in the house (a home-control level).")
    ap.add_argument("--by", help="the adult member stating it")
    ap.add_argument("--show", action="store_true", help="print what is stated")
    ap.add_argument("pairs", nargs="*", help="<child id>=<level>")
    args = ap.parse_args(argv)
    if args.show or not args.pairs:
        print(json.dumps(read(), indent=1, sort_keys=True))
        return 0
    if not args.by:
        print("--by <adult member id> is required to change a level", file=sys.stderr)
        return 2
    for pair in args.pairs:
        child, _, level = pair.partition("=")
        try:
            stored = asyncio.run(set_level(args.by, child.strip(), level.strip()))
        except Exception as exc:  # noqa: BLE001 - a refusal or a bad level: say which, change nothing
            print(f"{child}: not changed ({getattr(exc, 'reason', None) or exc})", file=sys.stderr)
            return 1
        print(f"{child}: {stored}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
