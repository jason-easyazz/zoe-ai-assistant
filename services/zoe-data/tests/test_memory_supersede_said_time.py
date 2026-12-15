"""Supersession orders two statements by when they were SAID, not when they arrived.

The fault (owner rule "memory must be flawless"): ``memory_supersede.conflict_pairs`` sorted the live rows by
``added_at`` - ARRIVAL. A statement that reached the store late (a pendant recording approved days after it was made,
a nightly re-read of the morning's turns) was the "newer" row of its pair and retired what the member said AFTER it.
Invented example: Monday the member says they live in Hobart; Sunday's recording, where they said Dunedin, is approved
on Tuesday; "Dunedin" arrived last and retired "Hobart".

The fix: ``memory_temporal.said_time`` (a row's ``said_at``, else its arrival) orders every pair
(``said_order_key``), ``MemoryService.supersede_by`` refuses a successor said before the row it would retire, the
late writers stamp ``said_at`` (``omi_review_apply.said_at``, the nightly digest's ``turn_said_at``), and the
authority wall still decides above time. Synthetic rows only; fake collection, no model, no DB, no network.

Negative controls run (break the code, see the named test fail, restore):

* conflict_pairs keyed on ``added_at`` again -> ``test_late_ingested_older_statement_does_not_retire_the_current_fact``
  and ``test_nightly_pass_keeps_the_current_fact_against_a_late_arrival`` fail (the late row is paired as the retirer).
* arrival dropped from ``said_order_key`` (said time, then id) -> ``test_equal_said_times_fall_back_to_arrival_then_id``
  fails (the tie goes to the higher id, not the later arrival).
* the ``said_before`` refusal deleted from ``_supersede_by_sync`` -> ``test_supersede_by_refuses_a_successor_said_earlier``
  fails (the late row retires the current one).
* the same refusal deleted -> ``test_write_time_retire_paths_go_through_the_said_time_gate`` fails (the turn path
  ``supersede_for_turn`` retires the later-said row; ``retire_by_claims`` uses the same ``supersede_by``).
* ``memory_authority.may_override`` forced True -> ``test_authority_still_beats_recency`` fails (the later-said inferred
  row retires the stated one); that control is also run inline in the test.
* the ``said_at`` pop removed from ``_build_metadata`` -> ``test_build_metadata_stamps_said_at_and_valid_from`` fails
  (the key lands as ``candidate_said_at`` and ``valid_from`` is the arrival).
* ``said_after_turn`` inventing an arrival lag -> ``test_nightly_digest_said_after_turn`` fails (a correction 2 minutes after the turn
  reads as not later).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import random

import pytest

memory_digest = pytest.importorskip("memory_digest")
import memory_authority as ma  # noqa: E402
import memory_supersede as ms  # noqa: E402
import memory_temporal as mt  # noqa: E402
import omi_review_apply as ora  # noqa: E402
from memory_service import MemoryRef, MemoryService  # noqa: E402
from test_memory_implicit_supersede import UID, _flag, _seed, _svc  # noqa: E402

pytestmark = pytest.mark.ci_safe  # fake collection; no DB, no network, no model

BASE = dt.datetime(2026, 9, 30, 12, 0, tzinfo=dt.timezone.utc)


def _row(i, text, *, arrived_days_ago, said_days_ago=None, added_ts=True):
    arrived = BASE - dt.timedelta(days=arrived_days_ago)
    meta = {"status": "approved", "memory_type": "fact", "added_at": arrived.isoformat().replace("+00:00", "Z")}
    if added_ts:
        meta["added_ts"] = arrived.timestamp()
    if said_days_ago is not None:
        meta["said_at"] = (BASE - dt.timedelta(days=said_days_ago)).timestamp()
    return MemoryRef(id=f"r{i}", text=text, metadata=meta)


# ── the nightly pairing ───────────────────────────────────────────────────────

def test_late_ingested_older_statement_does_not_retire_the_current_fact():
    """Monday's "Hobart" (live, no said_at) against Sunday's "Dunedin", which ARRIVED on Tuesday: the current fact is
    the retirer, the late statement the one retired. Control: key conflict_pairs on added_at and the pair flips."""
    current = _row(1, "User lives in Hobart.", arrived_days_ago=2)                        # said + learned Monday
    late = _row(2, "User lives in Dunedin.", arrived_days_ago=1, said_days_ago=3)        # said Sunday, learned Tuesday
    got = [(n.id, o.id, why) for n, o, why in ms.conflict_pairs([late, current])]
    assert got == [("r1", "r2", "home")]


def test_equal_said_times_fall_back_to_arrival_then_id():
    """Two rows said at the same instant: the one learned later is the newer; same arrival too: the id decides. The
    answer never depends on the order the store listed them in."""
    a = _row(1, "User lives in Hobart.", arrived_days_ago=2, said_days_ago=6)       # learned later, lower id
    b = _row(2, "User lives in Dunedin.", arrived_days_ago=5, said_days_ago=6)
    for _ in range(5):
        rows = [a, b]
        random.shuffle(rows)
        assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows)] == [("r1", "r2")]
    c = _row(3, "User lives in Hobart.", arrived_days_ago=2, said_days_ago=6)
    d = _row(4, "User lives in Dunedin.", arrived_days_ago=2, said_days_ago=6)
    for _ in range(5):
        rows = [c, d]
        random.shuffle(rows)
        assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows)] == [("r4", "r3")]


def test_missing_said_time_orders_exactly_as_arrival_did():
    """No row carries said_at (every row stored before this): the order is the old ``added_at`` order, so the nightly pass
    pairs exactly what it paired before - with or without the numeric twin ``added_ts``."""
    rows = [_row(i, f"User lives in Town{i}.", arrived_days_ago=d, added_ts=bool(i % 2))
            for i, d in enumerate([7, 3, 11, 1, 5])]
    old = sorted(rows, key=lambda r: (str(r.metadata.get("added_at") or ""), r.id), reverse=True)
    new = sorted(rows, key=lambda r: mt.said_order_key(r.metadata, r.id), reverse=True)
    assert [r.id for r in new] == [r.id for r in old]
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows)][0] == ("r3", "r1")
    # a row with no time at all sorts oldest, never newest
    bare = MemoryRef(id="r9", text="User lives in Nowhere.", metadata={"status": "approved", "memory_type": "fact"})
    assert [n.id for n, _o, _w in ms.conflict_pairs([bare, rows[3]])] == ["r3"]


# ── the store gate ────────────────────────────────────────────────────────────

async def _late(svc, col, text, *, said_days_ago, arrived_days_ago=0):
    said = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=said_days_ago)
    ref = await svc.ingest(text, user_id=UID, source="turn_digest", memory_type="event", confidence=0.82,
                           status="approved", tags=["turn_digest"], metadata={"said_at": said.timestamp()})
    if arrived_days_ago:
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=arrived_days_ago)
        col.rows[ref.id][1].update(added_at=when.isoformat().replace("+00:00", "Z"), added_ts=when.timestamp())
    svc._recent_auto.pop(UID, None)
    return ref.id


def test_supersede_by_refuses_a_successor_said_earlier(monkeypatch, caplog):
    """Whoever pairs them, the store never lets an earlier statement retire a later one. Control: delete the
    ``said_before`` refusal in ``_supersede_by_sync`` and the first call returns True."""
    svc, col = _svc(monkeypatch)
    caplog.set_level("INFO")

    async def go():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2)
        late = await _late(svc, col, "User lives in Dunedin.", said_days_ago=3)        # arrived NOW, said before Monday
        refused = await svc.supersede_by(UID, current, late, actor="t")
        allowed = await svc.supersede_by(UID, late, current, actor="t")
        return current, late, refused, allowed

    current, late, refused, allowed = asyncio.run(go())
    assert (refused, allowed) == (False, True)
    assert col.rows[current][1]["status"] == "approved" and col.rows[late][1]["status"] == "superseded"
    assert "SUPERSEDE_ORDER_REFUSED" in caplog.text and "Dunedin" not in caplog.text


def test_nightly_pass_keeps_the_current_fact_against_a_late_arrival(monkeypatch):
    """End to end through the real nightly pass: the late Sunday statement is retired as history, Monday's stays."""
    _flag(monkeypatch, True)
    svc, col = _svc(monkeypatch)

    async def go():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2, memory_type="profile")
        late = await _late(svc, col, "User lives in Dunedin.", said_days_ago=3)
        return current, late, await memory_digest._implicit_conflict_pass(UID)

    current, late, out = asyncio.run(go())
    assert out == dict(pairs=1, superseded=1)
    assert col.rows[current][1]["status"] == "approved"
    assert col.rows[late][1]["status"] == "superseded" and col.rows[late][1]["superseded_by_id"] == current


def test_authority_still_beats_recency(monkeypatch):
    """A model's inference said AFTER the member's statement still never retires it: authority is above time. Control
    (inline): force ``may_override`` True and the same pass retires the stated row."""
    _flag(monkeypatch, True)

    def run(broken: bool):
        svc, col = _svc(monkeypatch)

        async def go():
            inferred = await svc.ingest("User lives in Dunedin.", user_id=UID, source="digest", memory_type="profile",
                                        confidence=0.6, status="approved", tags=["digest"], authority="inferred")
            ref = await svc.ingest("User lives in Hobart.", user_id=UID, source="chat_regex", memory_type="profile",
                                   confidence=0.9, status="approved", user_turn_id="t-1")
            stated = ref.id
            assert ma.row_class(col.rows[stated][1]) == ma.USER_STATED
            when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)
            col.rows[stated][1].update(added_at=when.isoformat().replace("+00:00", "Z"), added_ts=when.timestamp())
            later = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).timestamp()
            col.rows[inferred.id][1]["said_at"] = later                          # said AFTER the statement
            return stated, await memory_digest._implicit_conflict_pass(UID)

        with monkeypatch.context() as m:
            if broken:
                m.setattr(ma, "may_override", lambda *a, **k: True)
                m.setattr(ma, "has_standing", lambda *a, **k: True)
            stated, _out = asyncio.run(go())
        return col.rows[stated][1]["status"]

    assert run(broken=False) == "approved"
    assert run(broken=True) == "superseded"       # the control: without the wall, recency alone would have retired it


# ── the late writers ──────────────────────────────────────────────────────────

def test_build_metadata_stamps_said_at_and_valid_from():
    """A late writer's ``said_at`` is stored first-class (never ``candidate_said_at``) and the row became true then; a
    future or junk value is dropped and the row is ordered by arrival."""
    said = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).timestamp()
    common = dict(user_id=UID, source="omi_review", session_id=None, user_turn_id=None, memory_type="fact",
                  confidence=0.9, status="approved", tags=[], entity_type=None, entity_id=None, expires_at=None,
                  text="User lives in Dunedin.")
    md = MemoryService._build_metadata(extra_metadata={"said_at": said}, **common)
    assert md["said_at"] == said and md["valid_from"] == said and "candidate_said_at" not in md
    assert md["added_ts"] > said + 86400                                     # learned now, said three days ago
    assert mt.said_time(md) == (said, True)
    for junk in ("not a time", time_in_future(), -5):
        md = MemoryService._build_metadata(extra_metadata={"said_at": junk}, **common)
        assert "said_at" not in md and "candidate_said_at" not in md and md["valid_from"] == md["added_ts"]
        assert mt.said_time(md) == (md["added_ts"], False)


def time_in_future() -> float:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).timestamp()


def test_pendant_candidate_said_at():
    """The pendant approval dates its row by the recording (day + HH:MM in the recorded zone); unreadable -> None."""
    c = {"day_local": "2026-09-27", "evidence": [{"at": "07:45", "tz": "Australia/Perth"}]}
    assert ora.said_at(c) == dt.datetime(2026, 9, 26, 23, 45, tzinfo=dt.timezone.utc).timestamp()
    assert ora._said(c) == {"said_at": ora.said_at(c)}
    for bad in ({"day_local": "", "evidence": [{"at": "07:45"}]}, {"day_local": "2026-09-27", "evidence": []},
                {"day_local": "2026-09-27", "evidence": [{"at": "7 o'clock"}]}):
        assert ora.said_at(bad) is None and ora._said(bad) == {}


def test_nightly_digest_said_after_turn():
    """The nightly digest's re-read of a morning turn: a row the member said in the afternoon is "said after"; a row with no
    ``said_at`` is dated by its arrival as is, so a correction made 2 minutes after the turn counts as later (no invented
    lag); a stamped earlier ``said_at`` does not; unknown times change nothing."""
    turn = BASE.timestamp()
    tx = memory_digest.Transcript("I live in Dunedin", turns=(("m-1", "I live in Dunedin"),),
                                  times=(BASE.isoformat(),))
    assert memory_digest.turn_said_at(tx, "m-1") == turn
    assert memory_digest.turn_said_at(tx, "m-2") is None and memory_digest.turn_said_at("plain", "m-1") is None
    afternoon = {"added_ts": turn + 5 * 3600}
    same_turn = {"added_ts": turn + 40}
    stamped_earlier = {"added_ts": turn + 5 * 3600, "said_at": turn - 3600}
    assert memory_digest.said_after_turn(afternoon, turn) is True
    assert memory_digest.said_after_turn(same_turn, turn) is True
    correction = {"added_ts": turn + 120}                 # made 2 minutes later, no said_at: later, not "same turn"
    assert memory_digest.said_after_turn(correction, turn) is True
    assert memory_digest.said_after_turn({"added_ts": turn - 60}, turn) is False                       # control: arrived before
    assert memory_digest.said_after_turn({"added_ts": turn + 120, "said_at": turn - 5}, turn) is False  # control: stamped earlier
    assert memory_digest.said_after_turn(stamped_earlier, turn) is False
    assert memory_digest.said_after_turn(afternoon, None) is False and memory_digest.said_after_turn({}, turn) is False


def test_same_turn_row_does_not_win_but_a_later_correction_does():
    """A row the live turn digest stamped with turn T's own time is the SAME turn: the nightly re-read of T still supersedes it. A
    correction as a separate later turn wins, even 2 seconds later, stamped or unstamped. Control: a row stamped before T never wins."""
    turn = BASE.timestamp()
    assert memory_digest.said_after_turn({"said_at": turn, "added_ts": turn + 8}, turn) is False          # same turn
    assert memory_digest.said_after_turn({"said_at": turn + 2, "added_ts": turn + 2}, turn) is True       # correction 2 s later
    assert memory_digest.said_after_turn({"said_at": turn + 120, "added_ts": turn + 120}, turn) is True    # stamped, 2 minutes
    assert memory_digest.said_after_turn({"added_ts": turn + 120}, turn) is True                          # unstamped, 2 minutes
    assert memory_digest.said_after_turn({"said_at": turn - 60, "added_ts": turn + 120}, turn) is False   # control


def test_chat_marks_the_turn_time_only_with_the_flag_on(monkeypatch):
    """routers/chat.py marks the saved-message time (inherited by the post-turn tasks) only with the flag on. Off: one flag read -
    ``memory_supersede`` is not imported by the call and the var stays unset. Control: on -> set."""
    import contextvars
    import sys
    from routers import chat

    def run(env):
        monkeypatch.delenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", raising=False)
        if env:
            monkeypatch.setenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", "1")

        def go():
            chat._mark_turn_at()
            return chat._TURN_AT.get()
        return contextvars.copy_context().run(go)

    monkeypatch.delitem(sys.modules, "memory_supersede", raising=False)
    assert run(False) is None and "memory_supersede" not in sys.modules      # off: no import, nothing set
    assert isinstance(run(True), float)                                       # control: on -> set


def test_two_undated_facts_are_still_resolved():
    """Rows with no time at all are not skipped: the pair is still made (the id decides), and the store gate does not
    refuse it (unknown is not "earlier")."""
    a = MemoryRef(id="r1", text="User lives in Hobart.", metadata={"status": "approved", "memory_type": "fact"})
    b = MemoryRef(id="r2", text="User lives in Dunedin.", metadata={"status": "approved", "memory_type": "fact"})
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([a, b])] == [("r2", "r1")]
    assert mt.said_before(a.metadata, b.metadata) is False and mt.said_before(b.metadata, a.metadata) is False


def test_write_time_retire_paths_go_through_the_said_time_gate(monkeypatch):
    """The write-time path retires any approved row on the topic and compares no dates itself; it acts only through
    ``supersede_by``, so a turn row said BEFORE a stored one (a late arrival handed to the turn path) retires nothing.
    Control: delete the ``said_before`` refusal and the current row is retired."""
    svc, col = _svc(monkeypatch)

    async def go():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2)
        late = await _late(svc, col, "User moved to Dunedin.", said_days_ago=3)
        ref = MemoryRef(id=late, text=col.rows[late][0], metadata=dict(col.rows[late][1]))
        out = await ms.supersede_for_turn(svc, UID, "moved to", [ref])
        return current, out

    current, out = asyncio.run(go())
    assert out["superseded"] == 0 and col.rows[current][1]["status"] == "approved"
