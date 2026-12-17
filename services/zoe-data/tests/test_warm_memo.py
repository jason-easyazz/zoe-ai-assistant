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


def _turn_gen():
    """What ``_run_flue_brain_streaming_turn`` captures at the turn's START: the erase generation, flag on only (None when off)."""
    return warm_memo.generation("adult_a") if warm_memo.enabled() else None


def _real_turn(blocks, system=4333):
    """What a real voice turn leaves behind: the envelope memo, then the sidecar's context budget for that turn."""
    out = zfc._wrap_message_with_persona(zfc._wrap_message_with_manner(" zoe-uid:adult_a\nhello", blocks["manner"]), blocks["persona"])
    zfc._note_turn_envelope("adult_a", "voice-panel-t-1", out, None, _turn_gen())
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
    assert not state.exists()   # the only member: the file itself goes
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
    block = src[src.index("_roster_on = brain_prefix_keeper.roster_enabled()"):src.index('name="brain_prefix_keeper")')]
    gated = block[block.index("if _roster_on:"):block.index("if brain_prefix_keeper.enabled() or _roster_on:")]
    assert "import warm_memo" in gated and "_warm_memo.preload" in gated   # the import and the preload, both behind the one read
    assert "import warm_memo" not in block.replace(gated, "")


def test_a_delete_with_no_file_writes_nothing(monkeypatch, tmp_path):
    """The delete's warm-memo step when no flag-on run ever wrote the file: one failed open on the worker thread, no write."""
    f = tmp_path / "none.json"
    monkeypatch.delenv("ZOE_PREFIX_PREWARM_MEMBERS", raising=False)
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(f))
    warm_memo.reset()
    writes = []   # forget_user swallows exceptions from a write, so a raising mock proves nothing: record the calls instead
    monkeypatch.setattr(warm_memo, "_write_snapshot", lambda d: writes.append(d))
    assert warm_memo.forget_user("adult_a") == 0
    assert writes == []
    assert not f.exists()


def test_a_delete_with_the_flag_off_removes_their_row_and_keeps_another_members(monkeypatch, tmp_path):
    """Owner forget rules (2026-12-16): a file a flag-on run left is still the member's. Their row goes; another member's stays;
    the file goes once nobody is left in it."""
    f = tmp_path / "m.json"
    monkeypatch.setenv("ZOE_PREFIX_PREWARM_MEMBERS", "1")
    monkeypatch.setenv("ZOE_WARM_MEMO_STATE", str(f))
    warm_memo.reset()
    for uid in ("adult_a", "adult_b"):
        warm_memo.note(uid, system=4000, card="c", manner_line="m", persona_line="p", sync=True)
    monkeypatch.delenv("ZOE_PREFIX_PREWARM_MEMBERS")     # turned off since; a fresh process
    warm_memo.reset()
    assert warm_memo.forget_user("adult_a") == 1
    assert set(json.loads(f.read_text())) == {"adult_b"}
    assert warm_memo.forget_user("adult_b") == 1 and not f.exists()


def test_member_delete_erases_the_warm_memo_on_its_existing_thread_hop_whatever_the_flag():
    """``MemoryService.delete_user``: the warm-memo row goes inside the SAME ``to_thread`` as the warm-speaker memo (no new hop, nothing
    on the loop, no flag read); the roster purge stays behind ONE ``forget_redact.roster_forget_due()`` (the flag read + an in-process state)."""
    import inspect

    import memory_service

    src = inspect.getsource(memory_service.MemoryService.delete_user)
    assert src.count("forget_redact.roster_forget_due()") == 1
    hop = src[src.index("def _wake_memos() -> None:"):src.index("asyncio.to_thread(_wake_memos)")]
    assert "warm_memo.forget_user(user_id)" in hop and "warm_speaker.forget_user(user_id)" in hop
    assert "asyncio.to_thread(warm_speaker.forget_user" not in src         # the one hop carries both
    gate = src.index("if await forget_redact.roster_forget_due():")
    gated = src[gate:src.index("except Exception:", gate)]
    assert "warm_memo" not in gated and "await forget_redact.persist_roster_forget(user_id)" in gated


def test_flag_on_a_forget_during_the_wake_warms_preparation_skips_the_warm(world, monkeypatch, tmp_path):
    """Codex thread (wake recheck): a forget that lands while the warm awaits its preparation must stop the warm before the slot is
    taken; the entry check alone saw no tombstone."""
    import brain_prefix_keeper as k
    import brain_slot_guard

    state, calls, blocks = world
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setenv("ZOE_PREFIX_TOMBSTONE_STATE", str(tmp_path / "tomb.json"))
    k.reset()
    k._ensure_tombs()
    monkeypatch.setattr(k, "_save_tombs", lambda: None)
    monkeypatch.setattr(k, "_schedule_erase", lambda: None)
    real_outbound = zfc._kv_warm_outbound

    async def outbound_then_forget(member):
        out = await real_outbound(member)
        k.request_purge("adult_a", state_known=True)                # the forget lands mid-preparation
        return out

    monkeypatch.setattr(zfc, "_kv_warm_outbound", outbound_then_forget)
    starts = brain_slot_guard.starts()
    try:
        assert asyncio.run(zfc.warm_kv_prefix("adult_a")) == "skipped:forgotten"
        assert calls == [] and brain_slot_guard.starts() == starts
    finally:
        k.reset()


def test_a_late_terminal_from_a_pre_delete_turn_writes_no_memo(world):
    """The turn began, the member was deleted, then the turn's terminal arrived: the memo is not written back."""
    state, calls, blocks = world
    out = zfc._wrap_message_with_persona(zfc._wrap_message_with_manner(" zoe-uid:adult_a\nhello", blocks["manner"]), blocks["persona"])
    zfc._note_turn_envelope("adult_a", "voice-panel-t-9", out, None, _turn_gen())   # the turn starts (records the erase generation)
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


# -- review blocker class on #2812: with ZOE_PREFIX_PREWARM_MEMBERS off, each entry point makes ONE flag read and nothing more ------

def _imports(monkeypatch):
    import builtins

    real, seen = builtins.__import__, []

    def spy(name, *a, **kw):
        seen.append(name)
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", spy)
    return seen


def _flag_reads(monkeypatch):
    import brain_slot_guard

    reads, real = [], brain_slot_guard.roster_on
    monkeypatch.setattr(brain_slot_guard, "roster_on", lambda: reads.append(1) or real())
    return reads


def test_flag_off_the_wake_warm_reads_the_flag_once_and_imports_nothing_of_the_roster(world, monkeypatch):
    """Wake prewarm (``warm_kv_prefix``): no keeper import / tombstone check, no persisted-memo lookup, no turn tracking."""
    import brain_slot_guard

    state, calls, blocks = world
    monkeypatch.delenv(warm_memo.ENV)
    monkeypatch.setenv("ZOE_BRAIN_KV_WARM_ON_WAKE", "1")
    monkeypatch.setattr(warm_memo, "get", lambda u: (_ for _ in ()).throw(AssertionError("memo lookup with the flag off")))
    reads = _flag_reads(monkeypatch)
    token0 = brain_slot_guard._next_token
    imports = _imports(monkeypatch)
    out = asyncio.run(zfc.warm_kv_prefix("adult_a"))
    assert out == "warmed" and reads == [1]
    assert not {"brain_prefix_keeper", "warm_memo"} & set(imports), imports
    assert brain_slot_guard._next_token == token0 and brain_slot_guard._open_turns == {}


def test_flag_off_a_turn_start_reads_no_epoch_and_imports_no_memo(monkeypatch):
    """Turn path (``_run_flue_brain_streaming_turn``): flag off = no forget-epoch read, no ``warm_memo`` import, nothing remembered
    for the memo. Passed in by ``run_flue_brain_streaming`` (no read here) and read once by a direct caller."""
    import brain_slot_guard
    import flue_turn_rig as rig

    monkeypatch.delenv(warm_memo.ENV, raising=False)
    monkeypatch.setattr(zfc, "_LAST_TURN", {})
    monkeypatch.setattr(zfc, "_SESSION_UID", {})
    cap = rig.install(monkeypatch, {"manner": "MANNER-X", "persona": "PERSONA-X"})
    monkeypatch.setattr(brain_slot_guard, "forget_epoch", lambda: (_ for _ in ()).throw(AssertionError("epoch read with the flag off")))
    for passed, want_reads in ((False, []), (None, [1])):
        reads = _flag_reads(monkeypatch)
        imports = _imports(monkeypatch)
        asyncio.run(rig.outbound(cap, "hello", "voice-panel-rig", "rig-member", _members_on=passed))
        assert reads == want_reads and "warm_memo" not in imports, (passed, reads)
        ent = zfc._LAST_TURN["rig-member"]
        assert ent["memo_gen"] is None and ent["start_epoch"] is None


def test_flag_off_a_turn_terminal_imports_no_memo(monkeypatch):
    """Turn path (``_log_context_budget``): a turn that began with the flag off writes the size as main does and imports nothing."""
    monkeypatch.setattr(zfc, "_LAST_TURN", {"rig-member": {"session": "s-1", "memo_gen": None}})
    monkeypatch.setattr(zfc, "_SESSION_UID", {"s-1": "rig-member"})
    imports = _imports(monkeypatch)
    zfc._log_context_budget("s-1", {"context_budget": {"system": 4100}})
    assert zfc._LAST_TURN["rig-member"]["system"] == 4100
    assert "warm_memo" not in imports, imports


def test_flag_off_the_outer_turn_reads_the_flag_once_and_hands_it_on():
    """``run_flue_brain_streaming``: ONE ``roster_on()`` read, passed to the inner turn and to the slot guard (no second read)."""
    import inspect

    src = inspect.getsource(zfc.run_flue_brain_streaming)
    assert src.count("roster_on()") == 1
    assert "_members_on=members_on" in src and "brain_slot_guard.turn_started(track=members_on)" in src


def test_flag_off_the_slot_guard_tracks_nothing():
    """``brain_slot_guard``: an untracked turn (flag off) takes no token, records no epoch and runs no forget hook when it ends."""
    import brain_slot_guard as g

    g.reset()
    hooks = []
    g.FORGET_HOOKS.append(lambda: hooks.append(1))
    try:
        token0 = g._next_token
        tok = g.turn_started(track=False)
        assert tok == 0 and g._next_token == token0 and g._open_turns == {}
        g._forget_epoch += 1                      # even a moved epoch is not consulted for an untracked turn
        g.turn_finished(token=tok)
        assert hooks == []
    finally:
        g.FORGET_HOOKS.pop()
        g.reset()
