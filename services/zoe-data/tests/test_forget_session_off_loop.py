"""A forget's session rotation never touches the disk on the event loop (review blocker on the forget-reach PR).

Every async forget handler rotates the member's brain session through ``forget_session``; the epoch file's read and atomic write
run on ``forget_session``'s ONE writer thread and are AWAITED, so the forget is durable before it is spoken as done. The writer is
handed only the path - no words of the member are ever queued.

Control run: with the handlers calling the synchronous ``note_forget`` (the code before the fix), the file was read and replaced
on the loop thread and ``test_the_rotation_writes_off_the_loop_and_is_durable_when_awaited`` failed on ``on_loop == []``.
"""
import asyncio
import inspect
import json
import os
import threading
import time
from pathlib import Path

import pytest

import forget_session

pytestmark = pytest.mark.ci_safe

MEMBER = "demo_member_00000001"
OTHER = "demo_member_00000002"


def _handlers():
    import intent_router
    import provenance_answers

    return {
        "intent_router._note_forget_session": intent_router._note_forget_session,
        "provenance_answers._rotate_session": provenance_answers._rotate_session,
        "forget_session.rotate": forget_session.rotate,
    }


def _spy_disk(monkeypatch):
    seen = []

    def spy(owner, name):
        real = getattr(owner, name)

        def wrapped(*a, **k):
            seen.append(threading.get_ident())
            return real(*a, **k)

        monkeypatch.setattr(owner, name, wrapped)

    spy(os, "replace")
    spy(forget_session.tempfile, "mkstemp")
    spy(Path, "read_text")
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["intent_router._note_forget_session", "provenance_answers._rotate_session", "forget_session.rotate"])
async def test_the_rotation_writes_off_the_loop_and_is_durable_when_awaited(name, monkeypatch):
    handler = _handlers()[name]
    seen = _spy_disk(monkeypatch)
    loop_thread = threading.get_ident()
    out = handler(MEMBER)
    if inspect.isawaitable(out):
        await out
    on_loop = [t for t in seen if t == loop_thread]
    assert on_loop == []                                        # no read, no temp file, no replace on the event loop
    assert seen                                                 # ... and the write did happen (off the loop)
    assert MEMBER in json.loads(Path(forget_session._PATH).read_text())     # durable once awaited
    assert forget_session.sidecar_session(MEMBER, "sess-1").startswith("sess-1~f")


@pytest.mark.asyncio
async def test_concurrent_rotations_all_land_and_the_queue_holds_no_words(monkeypatch):
    """Two members' forgets at once: both epochs are in the file (one ordered writer, nothing dropped), and what the writer was
    handed is only the member id and the path."""
    handed = []
    real_advance = forget_session._advance

    def advance(*args, **kwargs):
        handed.append((args, kwargs))
        return real_advance(*args, **kwargs)

    monkeypatch.setattr(forget_session, "_advance", advance)
    await asyncio.gather(forget_session.rotate(MEMBER), forget_session.rotate(OTHER))
    saved = json.loads(Path(forget_session._PATH).read_text())
    assert MEMBER in saved and OTHER in saved
    assert sorted(args[0] for args, _ in handed) == sorted([MEMBER, OTHER])
    assert all(kwargs == {} and len(args) == 2 and isinstance(args[1], Path) for args, kwargs in handed)


@pytest.mark.asyncio
async def test_an_empty_member_writes_nothing():
    await forget_session.rotate("  ")
    assert not Path(forget_session._PATH).exists() and forget_session._EPOCH == {}


# --- cold process with a saved epoch: load BEFORE mark (review blocker on the forget-reach PR) ---------------------------------
# The conftest gives every test fresh module state (_EPOCH empty, _LOADED False) and a _PATH inside the test's tmp dir.

def _now_ms() -> int:
    return int(time.time() * 1000)


def _save_on_disk(epoch: int) -> None:
    Path(forget_session._PATH).write_text(json.dumps({MEMBER: epoch}))


@pytest.mark.asyncio
async def test_a_saved_epoch_ahead_of_the_clock_is_passed_not_reused():
    ahead = _now_ms() + 10_000_000                               # a clock that stepped back after the last forget
    _save_on_disk(ahead)
    await forget_session.rotate(MEMBER)
    assert forget_session._EPOCH[MEMBER] > ahead                 # a NEW session, not the one holding the forgotten words
    assert json.loads(Path(forget_session._PATH).read_text())[MEMBER] == forget_session._EPOCH[MEMBER]
    assert forget_session.sidecar_session(MEMBER, "sess-1") != f"sess-1~f{ahead}"


def test_the_sync_path_also_passes_a_saved_epoch_ahead_of_the_clock():
    ahead = _now_ms() + 10_000_000
    _save_on_disk(ahead)
    forget_session.note_forget(MEMBER)
    assert forget_session._EPOCH[MEMBER] > ahead
    assert json.loads(Path(forget_session._PATH).read_text())[MEMBER] == forget_session._EPOCH[MEMBER]


@pytest.mark.asyncio
async def test_a_saved_epoch_behind_the_clock_gives_the_clock_value():
    _save_on_disk(1_000)
    lo = _now_ms()
    await forget_session.rotate(MEMBER)
    hi = _now_ms()
    assert lo <= forget_session._EPOCH[MEMBER] <= hi
    assert json.loads(Path(forget_session._PATH).read_text())[MEMBER] == forget_session._EPOCH[MEMBER]


@pytest.mark.asyncio
async def test_two_rapid_rotations_strictly_increase():
    _save_on_disk(_now_ms() + 10_000_000)
    await forget_session.rotate(MEMBER)
    first = forget_session._EPOCH[MEMBER]
    await forget_session.rotate(MEMBER)
    second = forget_session._EPOCH[MEMBER]
    assert second > first
    assert json.loads(Path(forget_session._PATH).read_text())[MEMBER] == second


def test_control_marking_before_loading_reuses_the_saved_epoch():
    """Negative control: the old ordering (mark in memory, THEN load the file) puts the saved epoch back - the reuse the fix prevents."""
    ahead = _now_ms() + 10_000_000
    _save_on_disk(ahead)
    forget_session._mark(MEMBER)
    forget_session._load()
    assert forget_session._EPOCH[MEMBER] == ahead
