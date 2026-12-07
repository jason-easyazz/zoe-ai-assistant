"""``warm_memo`` (``ZOE_PREFIX_PREWARM_MEMBERS``): the wake warm's memo of a member's last real turn survives a zoe-data restart.

2026-12-05 deep dive: 162 of 183 ``FLUE_KV_WARM_REPEAT`` lines had ``memo=0`` - the in-process memo was empty after a restart, so the
first warm per member always ran twice (~0.3-0.4 s of extra slot time a wake turn can queue behind). Only a size, a card version and a
digest of two envelope lines are stored: no words. Nothing here talks to a real sidecar.
"""
from __future__ import annotations

import asyncio
import functools
import json
import types

import pytest

import warm_memo
import zoe_flue_client as zfc

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def world(monkeypatch, tmp_path):
    state = tmp_path / "warm-memo.json"
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(state))
    monkeypatch.setenv(warm_memo.ENV, "1")
    monkeypatch.setattr(warm_memo, "note", functools.partial(warm_memo.note, sync=True))
    warm_memo.reset()
    monkeypatch.setattr(zfc, "_LAST_TURN", {})
    monkeypatch.setattr(zfc, "_SESSION_UID", {})
    monkeypatch.setattr(zfc, "_CARD_SEEN", {"adult_a": "c1"})
    blocks = {"manner": "MANNER-EN", "persona": "PERSONA-A"}

    async def _manner(uid, message):
        return blocks["manner"]

    async def _persona(uid):
        return blocks["persona"]

    async def _empty(*_a, **_k):
        return ""

    async def _card(uid):
        zfc._CARD_SEEN[uid] = "c1"
        return "c1"

    monkeypatch.setattr(zfc, "_manner_context_block", _manner)
    monkeypatch.setattr(zfc, "_persona_context_block", _persona)
    monkeypatch.setattr(zfc, "_register_context_block", _empty)
    monkeypatch.setattr(zfc, "_now_card_warm_block", _empty)
    monkeypatch.setattr(zfc, "_card_version", _card)
    calls: "list[str]" = []

    async def fake_turn(session_id, state, message=""):
        calls.append(message)
        state["settled"] = True
        state["system"] = 4333
        return "warmed", 40, 4500

    monkeypatch.setattr(zfc, "_kv_warm_turn", fake_turn)
    import brain_slot_guard

    brain_slot_guard.reset()
    yield state, calls, blocks
    warm_memo.reset()


def _real_turn(blocks, system=4333):
    """What a real voice turn leaves behind: the envelope memo, then the sidecar's context budget for that turn."""
    out = zfc._wrap_message_with_persona(zfc._wrap_message_with_manner(" zoe-uid:adult_a\nhello", blocks["manner"]), blocks["persona"])
    zfc._note_turn_envelope("adult_a", "voice-panel-t-1", out)
    zfc._log_context_budget("voice-panel-t-1", {"context_budget": {"system": system}})


def _restart():
    zfc._LAST_TURN.clear()
    zfc._SESSION_UID.clear()
    warm_memo.reset()
    warm_memo.preload()          # what main does at startup, long before the first warm


def _warm():
    return asyncio.run(zfc.warm_kv_prefix("adult_a"))


def test_after_a_restart_the_first_member_warm_does_not_repeat(world):
    state, calls, blocks = world
    _real_turn(blocks)
    _restart()
    assert _warm() == "warmed"
    assert len(calls) == 1, "the persisted memo confirms the card was rendered: no repeat"
    saved = json.loads(state.read_text())
    assert set(saved["adult_a"]) == {"system", "card", "lines", "t"}
    assert "MANNER" not in state.read_text() and "PERSONA" not in state.read_text(), "no envelope words on disk"


def test_control_flag_off_the_restarted_warm_repeats_and_nothing_is_written(world, monkeypatch):
    state, calls, blocks = world
    monkeypatch.delenv(warm_memo.ENV)
    _real_turn(blocks)
    _restart()
    _warm()
    assert len(calls) == 2
    assert not state.exists()


def test_different_envelope_lines_are_not_trusted_and_the_warm_repeats(world):
    state, calls, blocks = world
    _real_turn(blocks)
    _restart()
    blocks["manner"] = "MANNER-ES"            # the warm would now send different lines than the remembered turn
    _warm()
    assert len(calls) == 2


def test_forget_user_erases_the_member_from_the_file(world):
    state, calls, blocks = world
    _real_turn(blocks)
    assert "adult_a" in json.loads(state.read_text())
    assert warm_memo.forget_user("adult_a") == 1
    assert "adult_a" not in json.loads(state.read_text())
    warm_memo.reset()
    assert warm_memo.get("adult_a") is None


def test_a_pending_write_cannot_recreate_a_memo_after_forget(world, monkeypatch):
    """A write queued before the erase runs after it (the daemon thread was slow): it must find the member erased and write nothing."""
    monkeypatch.setattr(warm_memo, "note", functools.partial(warm_memo.note, sync=False))

    started: list = []

    class Deferred:
        def __init__(self, target=None, **kw):
            self.target = target

        def start(self):
            started.append(self.target)   # held: runs only when the test says so

    monkeypatch.setattr(warm_memo, "threading", types.SimpleNamespace(Thread=Deferred))
    warm_memo.note("adult_a", system=4000, card="c1", manner_line="m", persona_line="p")
    assert len(started) == 1
    warm_memo.forget_user("adult_a")
    started[0]()                       # the slow write finally runs
    assert warm_memo.get("adult_a") is None
    state = warm_memo._path()
    assert not state.exists() or "adult_a" not in json.loads(state.read_text())
    # a NEW turn after the erase is a new fact and is kept
    started.clear()
    warm_memo.note("adult_a", system=4100, card="c2", manner_line="m", persona_line="p")
    started[0]()
    assert warm_memo.get("adult_a")["system"] == 4100


def test_control_a_pending_write_without_a_forget_is_kept(world, monkeypatch):
    started: list = []

    class Deferred:
        def __init__(self, target=None, **kw):
            self.target = target

        def start(self):
            started.append(self.target)

    monkeypatch.setattr(warm_memo, "threading", types.SimpleNamespace(Thread=Deferred))
    monkeypatch.setattr(warm_memo, "note", functools.partial(warm_memo.note, sync=False))
    warm_memo.note("adult_a", system=4000, card="c1", manner_line="m", persona_line="p")
    started[0]()
    assert warm_memo.get("adult_a")["system"] == 4000


def test_note_never_waits_on_a_writer_mid_disk_io(monkeypatch, tmp_path):
    """The turn path takes only the in-memory lock: a writer stuck in file I/O must not block note() or get()."""
    import threading
    import time as _t

    import warm_memo as wm

    monkeypatch.setenv("ZOE_PREFIX_PREWARM_MEMBERS", "1")
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(tmp_path / "m.json"))
    wm.reset()
    started, release = threading.Event(), threading.Event()
    real = wm._write_snapshot

    def slow(data):
        started.set()
        release.wait(5)
        real(data)

    monkeypatch.setattr(wm, "_write_snapshot", slow)
    wm.note("adult_a", system=4000, card="c1", manner_line="m", persona_line="p")
    assert started.wait(3)                         # the writer thread is inside the I/O now
    t0 = _t.monotonic()
    wm.note("adult_b", system=4100, card="c2", manner_line="m", persona_line="p")
    got = wm.get("adult_a")
    assert _t.monotonic() - t0 < 0.5
    assert got is not None and got["system"] == 4000   # in memory already
    release.set()


def test_get_with_an_unloaded_memo_reads_no_file_on_the_caller(monkeypatch, tmp_path):
    """"Not loaded yet" is a miss; the file is read on a background thread, never on the thread that called get()."""
    import threading

    import warm_memo as wm

    monkeypatch.setenv("ZOE_PREFIX_PREWARM_MEMBERS", "1")
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(tmp_path / "m.json"))
    wm.reset()
    readers = []

    def _read():
        readers.append(threading.current_thread())
        return {}

    monkeypatch.setattr(wm, "_read_file", _read)
    assert wm.get("adult_a") is None
    assert threading.current_thread() not in readers
    for _ in range(100):                      # the background load finishes
        if wm._loaded:
            break
        import time as _t
        _t.sleep(0.02)
    assert wm._loaded and readers and readers[0] is not threading.current_thread()


def test_with_the_flag_off_startup_schedules_no_preload_and_preload_reads_nothing(monkeypatch, tmp_path):
    import re
    from pathlib import Path

    import warm_memo as wm

    monkeypatch.delenv("ZOE_PREFIX_PREWARM_MEMBERS", raising=False)
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(tmp_path / "m.json"))
    wm.reset()
    monkeypatch.setattr(wm, "_read_file", lambda: (_ for _ in ()).throw(AssertionError("file read with the flag off")))
    wm.preload()
    assert wm.get("adult_a") is None and not wm._loaded
    src = (Path(__file__).resolve().parents[1] / "main.py").read_text()
    assert re.search(r"if _warm_memo\.enabled\(\):[^\n]*\n\s+asyncio\.create_task\(asyncio\.to_thread\(_warm_memo\.preload\)", src)


def _delete(uid):
    return asyncio.run(warm_memo.forget_user_on_delete(uid))


def test_delete_with_the_flag_off_and_no_file_loads_and_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("ZOE_PREFIX_PREWARM_MEMBERS", raising=False)
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(tmp_path / "none.json"))
    warm_memo.reset()
    monkeypatch.setattr(warm_memo, "_read_file", lambda: (_ for _ in ()).throw(AssertionError("read")))
    monkeypatch.setattr(warm_memo, "_write_snapshot", lambda d: (_ for _ in ()).throw(AssertionError("write")))
    called = []
    monkeypatch.setattr(warm_memo, "forget_user", lambda m: called.append(m) or 0)
    assert _delete("adult_a") == 0
    assert called == [] and not (tmp_path / "none.json").exists()


def test_delete_with_the_flag_off_still_erases_a_memo_written_while_it_was_on(monkeypatch, tmp_path):
    f = tmp_path / "m.json"
    monkeypatch.setenv("ZOE_PREFIX_PREWARM_MEMBERS", "1")
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(f))
    warm_memo.reset()
    warm_memo.note("adult_a", system=4000, card="c", manner_line="m", persona_line="p", sync=True)
    assert "adult_a" in json.loads(f.read_text())
    monkeypatch.delenv("ZOE_PREFIX_PREWARM_MEMBERS")     # turned off since
    warm_memo.reset()
    assert _delete("adult_a") == 1
    assert "adult_a" not in json.loads(f.read_text())


def test_a_late_terminal_from_a_pre_delete_turn_writes_no_memo(world):
    """The turn began, the member was deleted, then the turn's terminal arrived: the memo is not written back."""
    state, calls, blocks = world
    out = zfc._wrap_message_with_persona(zfc._wrap_message_with_manner(" zoe-uid:adult_a\nhello", blocks["manner"]), blocks["persona"])
    zfc._note_turn_envelope("adult_a", "voice-panel-t-9", out)      # the turn starts (records the erase generation)
    warm_memo.forget_user("adult_a")                                  # member deleted mid-turn (gen moves)
    zfc._log_context_budget("voice-panel-t-9", {"context_budget": {"system": 4444}})
    for _ in range(50):
        import time as _t
        _t.sleep(0.02)
    assert warm_memo.get("adult_a") is None
    assert not state.exists() or "adult_a" not in json.loads(state.read_text())


def test_forget_member_drops_the_last_turn_entry(world):
    state, calls, blocks = world
    zfc._LAST_TURN["adult_a"] = {"session": "s"}
    zfc.forget_member("adult_a")
    assert "adult_a" not in zfc._LAST_TURN
