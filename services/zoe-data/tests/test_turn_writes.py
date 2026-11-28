"""The per-turn "a write was dispatched" marker (turn_writes.py) and the seam that sets it (/api/system/intent-dispatch).

A brain retry or lane failover must never run a write twice: the dispatch seam marks the acting user the moment a
non-read intent is about to run, and the retry paths (zoe_core_client.run_zoe_core, brain_dispatch's flue failover)
compare it with the snapshot they took at the turn's start. Fakes only (no brain, no DB). Ids are invented.

Negative controls run while writing this (each made the named test fail, then restored):
- removing the ``_tw.note_write(...)`` call in routers/system.py intent_dispatch ->
  test_a_dispatched_write_marks_the_turn fails (the snapshot never moves);
- making ``turn_writes.note_write`` count reads too (dropping the ``is_write_intent`` check) ->
  test_a_read_does_not_mark_the_turn fails;
- moving the ``note_write`` call above the write-intent gate in intent_dispatch ->
  test_a_refused_write_does_not_mark_the_turn fails.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import intent_router
import turn_writes
import write_intent_gate
from routers.system import router as system_router

pytestmark = pytest.mark.ci_safe

_UID = "member-t1"


def _post(intent: str, slots: dict | None = None):
    app = FastAPI()
    app.include_router(system_router)
    return TestClient(app).post(
        "/api/system/intent-dispatch",
        json={"user_id": _UID, "intent": intent, "slots": slots or {}},
        headers={"X-Internal-Token": "tok"},
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", "tok")
    monkeypatch.setattr(write_intent_gate, "check", lambda *a, **k: None)

    async def fake_execute_intent(intent, user_id="x"):
        return "done"

    monkeypatch.setattr(intent_router, "execute_intent", fake_execute_intent)
    # each test gets its own empty tally; monkeypatch puts the module's real one back afterwards
    monkeypatch.setattr(turn_writes, "_counts", type(turn_writes._counts)())
    monkeypatch.setattr(turn_writes, "_evictions", 0)
    yield


def test_a_dispatched_write_marks_the_turn():
    snap = turn_writes.snapshot(_UID)
    assert _post("list_add", {"item": "oats", "list_type": "shopping"}).status_code == 200
    assert turn_writes.written_since(_UID, snap)
    assert not turn_writes.written_since("member-other", turn_writes.snapshot("member-other"))


def test_a_read_does_not_mark_the_turn():
    snap = turn_writes.snapshot(_UID)
    assert _post("list_show", {"list_type": "shopping"}).status_code == 200
    assert not turn_writes.written_since(_UID, snap)


def test_a_refused_write_does_not_mark_the_turn(monkeypatch):
    monkeypatch.setattr(write_intent_gate, "check", lambda *a, **k: "no ask for a write in this turn")
    snap = turn_writes.snapshot(_UID)
    assert _post("list_add", {"item": "oats"}).status_code == 422
    assert not turn_writes.written_since(_UID, snap)


def test_a_failing_write_still_marks_the_turn(monkeypatch):
    """A write that raised mid-way may have changed something: it counts."""
    async def boom(intent, user_id="x"):
        raise RuntimeError("store died half way")

    monkeypatch.setattr(intent_router, "execute_intent", boom)
    snap = turn_writes.snapshot(_UID)
    assert _post("reminder_create", {"title": "x"}).status_code == 500
    assert turn_writes.written_since(_UID, snap)


def test_unknown_intents_count_as_writes_and_the_table_is_bounded():
    assert turn_writes.is_write_intent("some_future_intent")
    assert not turn_writes.is_write_intent("weather")
    for i in range(turn_writes._MAX_USERS + 5):
        turn_writes.note_write(f"u{i}", "list_add")
    assert len(turn_writes._counts) == turn_writes._MAX_USERS


def test_eviction_after_a_zero_snapshot_reads_as_written():
    """A user absent at the turn's start (no write yet) writes, then 512 other users' writes evict that entry: the
    answer must be "written / unknown, do not retry", never "nothing happened". Negative control run while writing this:
    deleting the ``_evictions != evictions`` check in written_since makes this fail (the evicted entry reads absent
    again, equal to the absent snapshot)."""
    snap = turn_writes.snapshot("member-ev")
    turn_writes.note_write("member-ev", "list_add")
    for i in range(turn_writes._MAX_USERS):
        turn_writes.note_write(f"other-{i}", "list_add")
    assert "member-ev" not in turn_writes._counts
    assert turn_writes.written_since("member-ev", snap)


def test_a_user_that_never_wrote_reads_clean_without_eviction():
    snap = turn_writes.snapshot("member-quiet")
    turn_writes.note_write("member-busy", "list_add")
    assert not turn_writes.written_since("member-quiet", snap)
