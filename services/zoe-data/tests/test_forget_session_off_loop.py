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
    handed is only the path."""
    handed = []
    real_persist = forget_session._persist

    def persist(*args, **kwargs):
        handed.append((args, kwargs))
        return real_persist(*args, **kwargs)

    monkeypatch.setattr(forget_session, "_persist", persist)
    await asyncio.gather(forget_session.rotate(MEMBER), forget_session.rotate(OTHER))
    saved = json.loads(Path(forget_session._PATH).read_text())
    assert MEMBER in saved and OTHER in saved
    assert handed and all(kwargs == {} and len(args) == 1 and isinstance(args[0], Path) for args, kwargs in handed)


@pytest.mark.asyncio
async def test_an_empty_member_writes_nothing():
    await forget_session.rotate("  ")
    assert not Path(forget_session._PATH).exists() and forget_session._EPOCH == {}
