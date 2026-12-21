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
* the nightly digest identifying the dating turn by its own-words cut (``turn_content``) instead of its whole message
  (``turn_source``) -> ``test_nightly_same_turn_survives_the_own_words_cut`` fails (the regex row of a turn with quoted words
  reads as said later and the fact is dropped as stale).
* ``_build_metadata`` reading a said instant on the UTC calendar again -> ``test_a_said_time_rows_yesterday_is_the_households_day_either_side_of_midnight``
  fails (a turn said just after local midnight in a UTC+8 home files "yesterday" two days back).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import random
import sys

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
    got = [(n.id, o.id, why) for n, o, why in ms.conflict_pairs([late, current], said_order=True)]
    assert got == [("r1", "r2", "home")]


def test_equal_said_times_fall_back_to_arrival_then_id():
    """Two rows said at the same instant: the one learned later is the newer; same arrival too: the id decides. The
    answer never depends on the order the store listed them in."""
    a = _row(1, "User lives in Hobart.", arrived_days_ago=2, said_days_ago=6)       # learned later, lower id
    b = _row(2, "User lives in Dunedin.", arrived_days_ago=5, said_days_ago=6)
    for _ in range(5):
        rows = [a, b]
        random.shuffle(rows)
        assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows, said_order=True)] == [("r1", "r2")]
    c = _row(3, "User lives in Hobart.", arrived_days_ago=2, said_days_ago=6)
    d = _row(4, "User lives in Dunedin.", arrived_days_ago=2, said_days_ago=6)
    for _ in range(5):
        rows = [c, d]
        random.shuffle(rows)
        assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows, said_order=True)] == [("r4", "r3")]


def test_missing_said_time_orders_exactly_as_arrival_did():
    """No row carries said_at (every row stored before this): the order is the old ``added_at`` order, so the nightly pass
    pairs exactly what it paired before - with or without the numeric twin ``added_ts``."""
    rows = [_row(i, f"User lives in Town{i}.", arrived_days_ago=d, added_ts=bool(i % 2))
            for i, d in enumerate([7, 3, 11, 1, 5])]
    old = sorted(rows, key=lambda r: (str(r.metadata.get("added_at") or ""), r.id), reverse=True)
    new = sorted(rows, key=lambda r: mt.said_order_key(r.metadata, r.id), reverse=True)
    assert [r.id for r in new] == [r.id for r in old]
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows, said_order=True)][0] == ("r3", "r1")
    # a row with no time at all sorts oldest, never newest
    bare = MemoryRef(id="r9", text="User lives in Nowhere.", metadata={"status": "approved", "memory_type": "fact"})
    assert [n.id for n, _o, _w in ms.conflict_pairs([bare, rows[3]], said_order=True)] == ["r3"]


def test_flag_off_conflict_pairs_is_mains_order(monkeypatch):
    """With ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` off the nightly pairing is main's, row for row: newest by ``added_at`` text then id,
    ``said_at`` ignored (the late arrival retires the current fact, as on main), with ONE flag read per call. On: said order.
    Control: the unflagged said-time sort pairs the other way with the flag off."""
    import os

    current = _row(1, "User lives in Hobart.", arrived_days_ago=2)
    late = _row(2, "User lives in Dunedin.", arrived_days_ago=1, said_days_ago=3)
    rows = [_row(i, f"User lives in Town{i}.", arrived_days_ago=d, said_days_ago=s_)
            for i, (d, s_) in enumerate([(7, 1), (3, 9), (11, 2), (1, 12), (5, 4)], start=3)] + [current, late]

    def main_pairs(rows_):   # main's conflict_pairs order, verbatim: (added_at text, id), newest first
        live = sorted((r for r in rows_ if str((r.metadata or {}).get("status")) == "approved"),
                      key=lambda r: (str((r.metadata or {}).get("added_at") or ""), r.id), reverse=True)
        return [r.id for r in live]

    _flag(monkeypatch, False)
    counting = _CountingEnviron(os.environ, "ZOE_MEMORY_IMPLICIT_SUPERSEDE")
    monkeypatch.setattr(os, "environ", counting)
    for _ in range(3):
        random.shuffle(rows)
        counting.reads = 0
        got = ms.conflict_pairs(rows)
        assert counting.reads == 1, counting.reads
        order = main_pairs(rows)
        assert all(order.index(n.id) < order.index(o.id) for n, o, _w in got), got          # newer = later added_at
        newest = list(dict.fromkeys(n.id for n, _o, _w in got))
        assert newest == [i for i in order if i in newest]                                    # retirers in main's order
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([late, current])] == [("r2", "r1")]     # main: arrival
    _flag(monkeypatch, True)
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([late, current])] == [("r1", "r2")]     # on: said order


def _ranked(row, cls):
    row.metadata["authority_class"] = cls
    return row


def test_conflict_pairs_authority_before_said_time():
    """Authority first, then time (the rule ``review(edit)`` and ``supersede_by`` apply): an owner-CONFIRMED statement said
    Sunday and approved late still retires an INFERRED row said Monday; the inference never retires the confirmed row; two rows
    of equal authority: the later-said wins. Control: sort on ``said_order_key`` alone and the first pair flips."""
    confirmed = _ranked(_row(1, "User lives in Hobart.", arrived_days_ago=1, said_days_ago=3), ma.USER_CONFIRMED)
    inferred = _ranked(_row(2, "User lives in Perth.", arrived_days_ago=2, said_days_ago=2), ma.MODEL_FROM_TRANSCRIPT)
    for _ in range(3):
        rows = [confirmed, inferred]
        random.shuffle(rows)
        assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs(rows, said_order=True)] == [("r1", "r2")]
    later = _ranked(_row(3, "User lives in Dunedin.", arrived_days_ago=1, said_days_ago=1), ma.MODEL_FROM_TRANSCRIPT)
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([inferred, later], said_order=True)] == [("r3", "r2")]
    # flag off: main's arrival order verbatim, authority not consulted
    early = _ranked(_row(4, "User lives in Hobart.", arrived_days_ago=5, said_days_ago=5), ma.USER_CONFIRMED)
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([early, inferred], said_order=False)] == [("r2", "r4")]
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([early, inferred], said_order=True)] == [("r4", "r2")]


def test_weekly_contradiction_pass_puts_the_higher_authority_row_first(monkeypatch):
    """The weekly pass with the flag on: an owner-confirmed row said earlier is the "newer" (surviving) side against an inference
    said later, so the judge is asked (confirmed, inferred) and the inference is the row edited. Control: said order alone."""
    confirmed = _ranked(_row(1, "User lives in Hobart.", arrived_days_ago=1, said_days_ago=3), ma.USER_CONFIRMED)
    inferred = _ranked(_row(2, "User lives in Perth.", arrived_days_ago=2, said_days_ago=2), ma.MODEL_FROM_TRANSCRIPT)
    asked: list[tuple[str, str]] = []

    class _Svc:
        async def list_by_status(self, **_k):
            return [inferred, confirmed]

        async def get(self, mem_id):
            return next(r for r in (confirmed, inferred) if r.id == mem_id)

    async def judge(a, b):
        asked.append((a, b))
        return False

    monkeypatch.setattr(memory_digest, "_is_contradiction", judge)
    _flag(monkeypatch, True)
    asyncio.run(memory_digest._resolve_contradictions(_Svc(), UID))
    assert asked and asked[0] == (confirmed.text, inferred.text), asked


@pytest.mark.parametrize("flag_on", [False, True])
def test_weekly_contradiction_pass_orders_as_main_with_the_flag_off(monkeypatch, flag_on):
    """The weekly contradiction pass asks the judge about (newer, older) pairs. Off: newer = later ``added_at`` (main), so the
    late-arriving older statement is the "newer" one; on: the one said later. One flag read per run either way."""
    import os

    current = _row(1, "User lives in Hobart.", arrived_days_ago=2)
    late = _row(2, "User lives in Dunedin.", arrived_days_ago=1, said_days_ago=3)
    asked: list[tuple[str, str]] = []

    class _Svc:
        async def list_by_status(self, **_k):
            return [current, late]

        async def get(self, mem_id):
            return next(r for r in (current, late) if r.id == mem_id)

    async def judge(a, b):
        asked.append((a, b))
        return False

    monkeypatch.setattr(memory_digest, "_is_contradiction", judge)
    _flag(monkeypatch, flag_on)
    counting = _CountingEnviron(os.environ, "ZOE_MEMORY_IMPLICIT_SUPERSEDE")
    monkeypatch.setattr(os, "environ", counting)
    asyncio.run(memory_digest._resolve_contradictions(_Svc(), UID))
    assert counting.reads == 1, counting.reads
    newer = current.text if flag_on else late.text
    assert asked and asked[0][0] == newer, asked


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
    _flag(monkeypatch, True)                    # the time veto is ZOE_MEMORY_IMPLICIT_SUPERSEDE's (off = main)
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


@pytest.mark.parametrize("flag_on", [False, True])
def test_supersede_by_time_veto_is_the_flags_and_reads_it_once(monkeypatch, flag_on):
    """Main's ``supersede_by`` has no time veto. Flag off: a successor said EARLIER still retires the row (main), with ONE flag
    read, no function-level import and no order test; a successor carrying no said time reads the flag zero times (a flag-off
    turn stamps nothing). On: refused. Control: the unflagged veto refuses with the flag off and never reads the flag."""
    svc, col = _svc(monkeypatch)
    asked: list[int] = []
    real_before = mt.said_before
    monkeypatch.setattr(mt, "said_before", lambda a, b: asked.append(1) or real_before(a, b))

    async def seed():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2)
        late = await _late(svc, col, "User lives in Dunedin.", said_days_ago=3)
        plain = await _seed(svc, col, "User lives in Nelson.", days_ago=1)
        return current, late, plain

    current, late, plain = asyncio.run(seed())
    counting, spy = _count_flag_and_imports(monkeypatch, flag_on)
    done = asyncio.run(svc.supersede_by(UID, current, late, actor="t"))
    assert counting.reads == 1, counting.reads
    assert spy.seen == [], spy.seen
    assert bool(asked) is flag_on and done is (not flag_on)
    assert (col.rows[current][1]["status"] == "superseded") is (not flag_on)
    counting.reads = 0
    asyncio.run(svc.supersede_by(UID, late, plain, actor="t"))        # an unstamped successor (arrival = said): nothing to order
    assert counting.reads == 0, counting.reads


def test_supersede_by_lets_a_higher_standing_earlier_statement_through(monkeypatch):
    """Authority stays above time in ``supersede_by`` too: the member's own statement, said BEFORE an inference that arrived and was
    said later, still retires that inference (a user-backed turn digest finishing after a later guess). Same standing stays refused
    (``test_supersede_by_refuses_a_successor_said_earlier``). Control: drop the authority exception and this returns False."""
    _flag(monkeypatch, True)                    # the time veto is ZOE_MEMORY_IMPLICIT_SUPERSEDE's (off = main)
    svc, col = _svc(monkeypatch)
    said = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).timestamp()

    async def go():
        inferred = await svc.ingest("User lives in Hobart.", user_id=UID, source="digest", memory_type="event", confidence=0.6,
                                    status="approved", tags=["digest"], authority="inferred")
        svc._recent_auto.pop(UID, None)
        stated = await svc.ingest("User lives in Dunedin.", user_id=UID, source="chat_regex", memory_type="event", confidence=0.9,
                                  status="approved", user_turn_id="t-1", metadata={"said_at": said})
        assert ma.row_power(col.rows[stated.id][1], col.rows[stated.id][0]) > ma.row_rank(col.rows[inferred.id][1])
        assert mt.said_before(col.rows[stated.id][1], col.rows[inferred.id][1])             # precondition: said earlier
        return inferred.id, await svc.supersede_by(UID, inferred.id, stated.id, actor="t")

    inferred, ok = asyncio.run(go())
    assert ok is True and col.rows[inferred][1]["status"] == "superseded"


TURN_HASH, OTHER_HASH = "0123456789abcdef", "fedcba9876543210"


def test_supersede_by_lets_a_same_turn_row_enrich(monkeypatch):
    """The turn digest's row is stamped with the turn's time; the regex row of the SAME turn arrived seconds after it. Same turn =
    said at one moment, so the digest row may retire it. Control: the regex row of a DIFFERENT turn is refused."""
    _flag(monkeypatch, True)                    # the time veto is ZOE_MEMORY_IMPLICIT_SUPERSEDE's (off = main)
    def run(old_turn):
        svc, col = _svc(monkeypatch)

        async def go():
            regex = await _seed(svc, col, "User lives in Hobart.", days_ago=0)
            col.rows[regex][1]["user_turn_id"] = f"{old_turn}-0"
            digest = await _late(svc, col, "User lives in Hobart, near the river.", said_days_ago=0.001)
            col.rows[digest][1]["user_turn_id"] = f"{TURN_HASH}-td0"
            assert mt.said_before(col.rows[digest][1], col.rows[regex][1])               # precondition: stamped earlier
            return await svc.supersede_by(UID, regex, digest, actor="t")

        return asyncio.run(go())

    assert run(TURN_HASH) is True
    assert run(OTHER_HASH) is False


@pytest.mark.parametrize("old_turn,kept", [(TURN_HASH, False), (OTHER_HASH, True)])
def test_review_edit_enriches_a_same_turn_regex_row(monkeypatch, old_turn, kept):
    """Flag on: the live turn digest's edit (``said_at`` = the turn's time, ``turn_ref`` ``<hash>-td<i>``) of the regex row the same
    turn wrote a moment later is NOT refused as "said earlier". Control: a row of another turn said after it is still refused."""
    monkeypatch.setenv(ma.OBSERVATION_GATE_ENV, "off")
    _flag(monkeypatch, True)
    svc, col = _svc(monkeypatch)
    said = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=90)).timestamp()

    async def go():
        regex = await _seed(svc, col, "User lives in Hobart.", days_ago=0, memory_type="fact")
        col.rows[regex][1].update(authority_class=ma.USER_STATED, user_turn_id=f"{old_turn}-0")
        new = await svc.review(regex, decision="edit", actor="turn_digest", edits="User lives in Hobart, near the river.",
                               anchor_text="I live in Hobart, near the river.", turn_ref=f"{TURN_HASH}-td0",
                               metadata={"said_at": said})
        return regex, new

    regex, new = asyncio.run(go())
    assert (new is None) is kept and (col.rows[regex][1]["status"] == "approved") is kept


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
    """A model's inference said AFTER the member's statement still never retires it: authority is above time, both in the
    pairing (``survivor_key``: the stated row leads, so it retires the inference) and in the wall. Control (inline): order by
    said time alone and force ``may_override`` True, and the same pass retires the stated row."""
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
            return stated, inferred.id, await memory_digest._implicit_conflict_pass(UID)

        with monkeypatch.context() as m:
            if broken:
                m.setattr(ms, "survivor_key", lambda r, ts=None: mt.said_order_key(r.metadata or {}, r.id, ts))
                m.setattr(ma, "may_override", lambda *a, **k: True)
                m.setattr(ma, "has_standing", lambda *a, **k: True)
            stated, inferred, _out = asyncio.run(go())
        return col.rows[stated][1]["status"], col.rows[inferred][1]["status"]

    assert run(broken=False) == ("approved", "superseded")      # the stated row retires the later inference
    assert run(broken=True)[0] == "superseded"   # the control: time order and no wall, recency alone retires the stated row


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


def test_pendant_candidate_said_at(monkeypatch):
    """The pendant approval dates its row by the recording (day + HH:MM in the recorded zone); unreadable -> None. The stamp is
    the flag's: off, the approved row is main's (unstamped)."""
    _flag(monkeypatch, False)
    assert ora._said({"day_local": "2026-09-27", "evidence": [{"at": "07:45", "tz": "Australia/Perth"}]}) == {}
    _flag(monkeypatch, True)
    c = {"day_local": "2026-09-27", "evidence": [{"at": "07:45", "tz": "Australia/Perth"}]}
    assert ora.said_at(c) == dt.datetime(2026, 9, 26, 23, 45, tzinfo=dt.timezone.utc).timestamp()
    assert ora._said(c) == {"said_at": ora.said_at(c)}
    for bad in ({"day_local": "", "evidence": [{"at": "07:45"}]}, {"day_local": "2026-09-27", "evidence": []},
                {"day_local": "2026-09-27", "evidence": [{"at": "7 o'clock"}]}):
        assert ora.said_at(bad) is None and ora._said(bad) == {}


def _job_started(said_local=None, *, processed_local):
    """``valid_from`` (a UTC calendar day) of "I started the new job yesterday", written at ``processed_local`` (pinned through
    ``captured_at``: no real clock is read); ``said_local`` = the ``said_at`` a flag-on writer stamps, None = an unstamped write."""
    md = MemoryService._build_metadata(
        user_id=UID, source="turn_digest", session_id=None, user_turn_id=None, memory_type="event", confidence=0.9,
        status="approved", tags=[], entity_type=None, entity_id=None, expires_at=None, text="User started a new job.",
        validity_span="I started the new job yesterday.",
        extra_metadata={"said_at": said_local.timestamp()} if said_local is not None else None,
        captured_at=processed_local.astimezone(dt.timezone.utc).isoformat())
    assert md.get("valid_from_precision") == "day", md                  # precondition: the phrase was read as a day
    return dt.datetime.fromtimestamp(md["valid_from"], dt.timezone.utc).date()


def test_a_said_time_rows_yesterday_is_the_households_day_either_side_of_midnight(monkeypatch):
    """Flag on, a stamped row (the live turn digest's): "yesterday" is the household's day before the moment it was SAID, on both
    sides of local midnight, whenever the write is processed. Old code read the said instant on the UTC calendar, so a turn said
    just after local midnight in a UTC+8 home ("00:00:10, Tuesday") filed "yesterday" as Sunday. Control: convert the said
    instant to UTC again (``memory_service._build_metadata``) and the after-midnight case reads Sunday."""
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    home = ZoneInfo("Australia/Perth")
    monday, tuesday = dt.date(2026, 10, 5), dt.date(2026, 10, 6)
    before = dt.datetime(2026, 10, 5, 23, 59, 50, tzinfo=home)               # Monday, ten seconds before midnight
    after = dt.datetime(2026, 10, 6, 0, 0, 10, tzinfo=home)                  # Tuesday, ten seconds after
    late = dt.datetime(2026, 10, 6, 0, 2, 0, tzinfo=home)                    # a lagging write, processed on Tuesday
    assert _job_started(before, processed_local=late) == monday - dt.timedelta(days=1)    # said Monday: Sunday
    assert _job_started(after, processed_local=late) == monday                            # said Tuesday: Monday
    morning = dt.datetime(2026, 10, 6, 7, 59, 50, tzinfo=home)               # still the UTC day before: Tuesday all the same
    assert _job_started(morning, processed_local=late.replace(hour=8, minute=0)) == monday
    assert tuesday - _job_started(after, processed_local=late) == dt.timedelta(days=1)


def test_an_unstamped_rows_yesterday_keeps_mains_reference(monkeypatch):
    """Flag off nothing stamps ``said_at``: the row's "yesterday" is read exactly as on main, from the capture instant on the UTC
    calendar - including main's own early-morning answer in a UTC+8 home. Paired with the stamped case so the assertion is not
    vacuous: the same write WITH a said time reads the household's day."""
    from zoneinfo import ZoneInfo

    monkeypatch.delenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", raising=False)
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    home = ZoneInfo("Australia/Perth")
    processed = dt.datetime(2026, 10, 6, 0, 0, 10, tzinfo=home)              # Tuesday 00:00:10 local = Monday 16:00:10 UTC
    mains = mt.parse_validity("I started the new job yesterday.", "User started a new job.",
                              now=processed.astimezone(dt.timezone.utc).replace(tzinfo=None))
    assert _job_started(None, processed_local=processed) == dt.datetime.fromtimestamp(mains.start, dt.timezone.utc).date()
    assert _job_started(None, processed_local=processed) == dt.date(2026, 10, 4)          # main's answer, unchanged
    assert _job_started(processed, processed_local=processed) == dt.date(2026, 10, 5)     # stamped: the household's day


def test_pendant_merged_fact_is_dated_by_its_latest_evidence():
    """A fact heard at 09:00 and again at 15:00 (merged; evidence ordered by confidence, the 09:00 line first) is dated 15:00, so a
    noon correction does not retire it. An unreadable line is skipped. Control: dating by evidence[0] gives 09:00."""
    c = {"day_local": "2026-09-27", "evidence": [{"at": "09:00", "tz": "Australia/Perth"}, {"at": "bad"},
                                                  {"at": "15:00", "tz": "Australia/Perth"}]}
    assert ora.said_at(c) == dt.datetime(2026, 9, 27, 7, 0, tzinfo=dt.timezone.utc).timestamp()
    assert ora.said_at({"day_local": "2026-09-27", "evidence": [{"at": "bad"}, {"at": "08:00", "tz": "Australia/Perth"}]}) == \
        dt.datetime(2026, 9, 27, 0, 0, tzinfo=dt.timezone.utc).timestamp()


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


def test_voice_capture_passes_the_turn_time_only_with_the_flag_on(monkeypatch):
    """The voice post-turn digest gets ``turn_at`` (the turn's own time) with the flag on, and the exact old call with it off."""
    import time

    import memory_digest
    import memory_extractor
    import person_extractor
    import person_extractor_llm
    import latent_intent_detector
    import struggle_detector
    from routers import voice_tts as v

    seen: list[dict] = []

    async def digest(*_a, **kw):
        seen.append(kw)
        return {}

    async def quiet(*_a, **_k):
        return 0

    monkeypatch.setattr(memory_digest, "run_turn_digest", digest)
    monkeypatch.setattr(memory_extractor, "extract_and_ingest", quiet)
    monkeypatch.setattr(person_extractor, "process_text", quiet)
    monkeypatch.setattr(person_extractor_llm, "process_text_llm", quiet)
    monkeypatch.setattr(latent_intent_detector, "detect_and_store", quiet)
    monkeypatch.setattr(struggle_detector, "observe", lambda *a, **k: False)
    monkeypatch.setattr(v, "_spawn_bg", lambda coro: asyncio.get_event_loop().create_task(coro))

    async def go():
        await v._run_voice_memory_passes("I take my coffee black.", "Noted.", UID, "voice-panel-s1")
        await asyncio.sleep(0)

    import os

    counting = _CountingEnviron(os.environ, "ZOE_MEMORY_IMPLICIT_SUPERSEDE")
    monkeypatch.setattr(os, "environ", counting)

    for flag, expect in (("1", True), ("0", False)):
        seen.clear(); counting.reads = 0
        monkeypatch.setenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", flag)
        counting.reads = 0                                 # setenv itself reads the key
        arrival = v._ArrivalRow("voice-panel-s1", "I take my coffee black.", UID)
        assert not hasattr(arrival, "arrived_at"), "the arrival row is exactly main's: no field, flag on or off"
        t0 = time.time()
        v._mark_voice_turn_at()                           # the turn's arrival: its ONE flag read
        marked = v._VOICE_TURN_AT.get()
        assert counting.reads == 1
        if expect:
            assert marked is not None and t0 <= marked <= time.time()
        else:
            assert marked is None                         # off: nothing recorded, no clock read kept
        asyncio.run(go())                                 # the memory pass inherits the turn's answer: no second read
        assert counting.reads == 1, counting.reads
        assert len(seen) == 1, seen
        assert seen[0]["implicit_on"] is expect          # the turn's one answer goes down into the digest
        if expect:
            assert seen[0]["turn_at"] == marked           # = the moment the turn's user message was saved, not when the pass began
        else:
            assert "turn_at" not in seen[0]

    # outside voice_command nothing marked the turn: the pass reads the flag once itself and stamps "now"
    v._VOICE_TURN_AT.set(v._TURN_AT_UNSET)
    seen.clear(); counting.reads = 0
    monkeypatch.setenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", "1")
    counting.reads = 0                                 # setenv itself reads the key
    t0 = time.time()
    asyncio.run(go())
    assert counting.reads == 1 and t0 <= seen[0]["turn_at"] <= time.time()
    counting.reads = 0; seen.clear()
    monkeypatch.setenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", "0")
    counting.reads = 0                                 # setenv itself reads the key
    asyncio.run(go())
    assert counting.reads == 1 and "turn_at" not in seen[0]



@pytest.mark.parametrize("old_class,retired", [(ma.MODEL_FROM_TRANSCRIPT, True), (ma.USER_STATED, False)])
def test_review_edit_lets_a_higher_standing_earlier_statement_through(monkeypatch, old_class, retired):
    """"Said later wins" sits below authority: an edit said BEFORE the row, written from the user's own words, still edits a row
    that is only an inference (the nightly user statement over a later inference), but not a row of the same standing.
    Control: dropping the authority exception refuses the first case."""
    monkeypatch.setenv(ma.OBSERVATION_GATE_ENV, "off")
    _flag(monkeypatch, True)
    svc, col = _svc(monkeypatch)
    said = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).timestamp()

    async def go():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2, memory_type="fact")
        col.rows[current][1].update(authority_class=old_class)
        new = await svc.review(current, decision="edit", actor="turn_digest", edits="User lives in Dunedin.",
                               anchor_text="I live in Dunedin.", metadata={"said_at": said})
        return current, new

    current, new = asyncio.run(go())
    assert (col.rows[current][1]["status"] == "superseded") is retired and (new is not None) is retired


class _CountingEnviron(dict):
    """os.environ that counts every access of one key, by any path (env_bool, typed_env.flag, os.environ.get, in, [...])."""

    def __init__(self, base, key):
        super().__init__(base)
        self.key, self.reads = key, 0

    def get(self, k, *a):
        self.reads += k == self.key
        return super().get(k, *a)

    def __getitem__(self, k):
        self.reads += k == self.key
        return super().__getitem__(k)

    def __contains__(self, k):
        self.reads += k == self.key
        return super().__contains__(k)


@pytest.mark.parametrize("flag_on", [False, True])
def test_a_whole_voice_turn_reads_the_flag_once_through_the_real_digest(monkeypatch, flag_on):
    """The UNSTUBBED path: arrival mark -> voice memory pass -> the real ``run_turn_digest`` (and the service under it). Every
    read of ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` by ANY path is counted at os.environ: exactly one per turn, flag on or off.

    Reads of the flag a voice turn can reach, by site (the rest are nightly or chat-only):
      routers/voice_tts.py _mark_voice_turn_at ........ every turn (the one read)
      routers/voice_tts.py _run_voice_memory_passes ... only when nothing marked the turn (outside voice_command)
      memory_digest.run_turn_digest / _implicit_change_cue ... use the passed-down answer (``implicit_on``): no read
      memory_service.review (edit order guard) ........ only for an edit carrying a said time (the flag-off turn digest stamps none)
      memory_digest.run_memory_digest, memory_supersede nightly ... nightly only
    Control: with ``implicit_on`` not passed down the digest reads again (2 reads, off or on). Flag off: an import spy (builtins.__import__)
    sees no import of typed_env / memory_supersede / memory_temporal anywhere in the turn (fails on the code before this fix)."""
    import os
    import types as _types

    from test_memory_implicit_supersede import RACE_FACTS, SAY, _patch_llm
    import memory_extractor
    import person_extractor
    import person_extractor_llm
    import latent_intent_detector
    import struggle_detector
    from routers import voice_tts as v

    _flag(monkeypatch, flag_on)
    svc, col = _svc(monkeypatch)
    _patch_llm(monkeypatch, RACE_FACTS)

    async def quiet(*_a, **_k):
        return 0

    monkeypatch.setattr(memory_extractor, "extract_and_ingest", quiet)
    monkeypatch.setattr(person_extractor, "process_text", quiet)
    monkeypatch.setattr(person_extractor_llm, "process_text_llm", quiet)
    monkeypatch.setattr(latent_intent_detector, "detect_and_store", quiet)
    monkeypatch.setattr(struggle_detector, "observe", lambda *a, **k: False)
    monkeypatch.setattr(v, "_spawn_bg", lambda coro: asyncio.get_event_loop().create_task(coro))
    import builtins

    counting = _CountingEnviron(os.environ, "ZOE_MEMORY_IMPLICIT_SUPERSEDE")
    monkeypatch.setattr(os, "environ", counting)
    spy = _ImportSpy(builtins.__import__)
    monkeypatch.setattr(builtins, "__import__", spy)

    async def turn():
        v._mark_voice_turn_at()                                 # the arrival, as voice_command makes it
        await v._run_voice_memory_passes(SAY, "Noted.", UID, "voice-panel-s1")
        await asyncio.sleep(0)

    asyncio.run(turn())
    assert counting.reads == 1, counting.reads
    if not flag_on:     # off: the arrival mark, the memory pass and the digest import no typed_env / memory_supersede / memory_temporal
        assert spy.seen == [], spy.seen
    stamped = [m for _d, m in col.rows.values() if "said_at" in m]
    assert bool(stamped) is flag_on                             # the flag really took effect on the real digest


def test_non_finite_times_are_junk_not_a_time():
    """A NaN / inf ``said_at`` (number or text) is dropped like any junk value, so it never reaches ``fromtimestamp``.
    Control: with the finite check removed ``num(float('nan'))`` returned nan."""
    for junk in (float("nan"), float("inf"), "nan", "inf", "-inf"):
        assert mt.num(junk) is None
    assert mt.num(12.5) == 12.5 and mt.num("12.5") == 12.5


def test_two_undated_facts_are_still_resolved():
    """Rows with no time at all are not skipped: the pair is still made (the id decides), and the store gate does not
    refuse it (unknown is not "earlier")."""
    a = MemoryRef(id="r1", text="User lives in Hobart.", metadata={"status": "approved", "memory_type": "fact"})
    b = MemoryRef(id="r2", text="User lives in Dunedin.", metadata={"status": "approved", "memory_type": "fact"})
    assert [(n.id, o.id) for n, o, _w in ms.conflict_pairs([a, b], said_order=True)] == [("r2", "r1")]
    assert mt.said_before(a.metadata, b.metadata) is False and mt.said_before(b.metadata, a.metadata) is False


def test_write_time_retire_paths_go_through_the_said_time_gate(monkeypatch):
    """The write-time path retires any approved row on the topic and compares no dates itself; it acts only through
    ``supersede_by``, so a turn row said BEFORE a stored one (a late arrival handed to the turn path) retires nothing.
    Control: delete the ``said_before`` refusal and the current row is retired."""
    _flag(monkeypatch, True)                    # the time veto is ZOE_MEMORY_IMPLICIT_SUPERSEDE's (off = main)
    svc, col = _svc(monkeypatch)

    async def go():
        current = await _seed(svc, col, "User lives in Hobart.", days_ago=2)
        late = await _late(svc, col, "User moved to Dunedin.", said_days_ago=3)
        ref = MemoryRef(id=late, text=col.rows[late][0], metadata=dict(col.rows[late][1]))
        out = await ms.supersede_for_turn(svc, UID, "moved to", [ref])
        return current, out

    current, out = asyncio.run(go())
    assert out["superseded"] == 0 and col.rows[current][1]["status"] == "approved"


# ── the nightly digest end to end: "said later wins" sits below authority, and is flag-gated ──────────────────────

from test_memory_digest_dedup import _Row as _DRow, _Svc as _DSvc, _stub_world  # noqa: E402

NIGHT_FACT = "User lives in Dunedin."
NIGHT_TURN = "I live in Dunedin."
FILLER = " ".join(["words"] * 30)
LATER_ID = "later-1"


class _NightSvc(_DSvc):
    def __init__(self, rows=None):
        super().__init__(rows)
        self.gets: list[str] = []

    async def get(self, mem_id):
        self.gets.append(mem_id)
        return await super().get(mem_id)


def _later(cls, *, said=True, after_s=2 * 3600):
    """A stored contradicting row, said ``after_s`` after the nightly turn; ``said=False`` = an unstamped live row."""
    when = BASE.timestamp() + after_s
    meta = {"status": "approved", "memory_type": "fact", "authority_class": cls, "added_ts": when}
    if said:
        meta["said_at"] = when
    return _DRow(LATER_ID, "User lives in Hobart.", meta)


def _night(monkeypatch, tmp_path, svc, item, *, contradiction, reconcile=("add", None), flag=True, tx=None):
    import memory_quality
    import memory_reject_ledger as led

    monkeypatch.setenv("ZOE_MEMORY_REJECT_LEDGER", str(tmp_path / "ledger.json"))
    led.reset_for_tests()
    monkeypatch.setenv(ma.OBSERVATION_GATE_ENV, "off")
    monkeypatch.delenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", raising=False)
    if flag:
        monkeypatch.setenv("ZOE_MEMORY_IMPLICIT_SUPERSEDE", "1")
    _stub_world(monkeypatch, svc, [], "- User likes quiet mornings.")
    tx = tx or memory_digest.Transcript(f"{NIGHT_TURN}\n{FILLER}", turns=(("m-1", NIGHT_TURN), ("m-2", FILLER)),
                                        times=(BASE.isoformat(), (BASE + dt.timedelta(minutes=1)).isoformat()))

    async def extracted(_chat):
        return [dict(item)]

    async def messages(*a, **k):
        return tx

    async def contradicts(*a, **k):
        return contradiction

    async def no_emotion(*a, **k):
        return 0

    async def reconciled(*a, **k):
        return reconcile

    monkeypatch.setattr(memory_digest, "_extract_facts_with_gemma", extracted)
    monkeypatch.setattr(memory_digest, "_load_todays_messages", messages)
    monkeypatch.setattr(memory_digest, "_is_contradiction", contradicts)
    monkeypatch.setattr(memory_digest, "_emotional_memory_pass", no_emotion)
    monkeypatch.setattr(memory_quality, "reconcile_for_ingest", reconciled)
    try:
        return asyncio.run(memory_digest.run_memory_digest(UID))
    finally:
        led.reset_for_tests()


def _power(item):
    return ma.resolve_write("digest", item["fact"], anchor_text=memory_digest.fact_anchor(item, NIGHT_TURN)).power


USER_ITEM = {"fact": NIGHT_FACT, "type": "fact"}                                              # the member's own words carry it
INFERRED_ITEM = {"fact": "User is planning to sell the car.", "type": "fact", "quote": NIGHT_TURN}   # a guess at that turn


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_user_statement_reaches_review_over_a_later_inference(monkeypatch, tmp_path, branch):
    """The reviewer's case: a morning statement in the member's own words, an INFERRED row written that afternoon. The
    statement is not dropped for being earlier: it reaches ``review``, where the authority wall decides. Old code: dropped
    as stale (``stale_said_earlier`` 1, nothing reviewed), in both branches."""
    assert _power(USER_ITEM) > ma.RANK[ma.MODEL_FROM_TRANSCRIPT]                       # precondition: user-backed fact
    svc = _NightSvc([_later(ma.MODEL_FROM_TRANSCRIPT)])
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID))
    assert [(i, kw["edits"]) for i, kw in svc.reviewed] == [(LATER_ID, NIGHT_FACT)]
    assert "stale_said_earlier" not in result


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_inference_is_dropped_against_a_later_user_statement(monkeypatch, tmp_path, branch):
    """The mirror: an inference from the morning turn against what the member SAID that afternoon - the inference is
    stale and dropped before any write (it would also lose at the wall)."""
    assert _power(INFERRED_ITEM) <= ma.RANK[ma.USER_STATED]
    svc = _NightSvc([_later(ma.USER_STATED)])
    result = _night(monkeypatch, tmp_path, svc, INFERRED_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID))
    assert svc.reviewed == [] and svc.ingested == []
    assert result["stale_said_earlier"] == 1


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_two_user_statements_the_later_wins(monkeypatch, tmp_path, branch):
    """Two statements of the same standing: the one said later wins, the morning one is dropped. Control: the same row
    said BEFORE the turn is superseded."""
    svc = _NightSvc([_later(ma.USER_STATED_DERIVED)])
    assert ma.row_rank(svc.rows[0].metadata) == _power(USER_ITEM)                      # precondition: same standing
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID))
    assert svc.reviewed == [] and svc.ingested == [] and result["stale_said_earlier"] == 1
    earlier = _NightSvc([_later(ma.USER_STATED_DERIVED, after_s=-3600)])
    _night(monkeypatch, tmp_path, earlier, USER_ITEM, contradiction=branch == "contradiction", reconcile=("update", LATER_ID))
    assert [i for i, _kw in earlier.reviewed] == [LATER_ID]


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_flag_off_enriches_a_same_turn_live_row_as_main_did(monkeypatch, tmp_path, branch):
    """Flag unset: the live turn digest stamps nothing, so its row of this very turn arrived 40 s after it. The nightly
    re-read of the same turn enriches it as on main (review), and no stored row is even fetched for a time check. Old code:
    classed stale and dropped. Control: flag on, the same unstamped row counts as later and the fact is dropped."""
    svc = _NightSvc([_later(ma.USER_STATED_DERIVED, said=False, after_s=40)])
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID), flag=False)
    assert [i for i, _kw in svc.reviewed] == [LATER_ID] and "stale_said_earlier" not in result
    assert svc.gets == []
    assert svc.reviewed[0][1]["metadata"] is None                   # off: nothing dated or stamped (main's nightly edit)
    on = _NightSvc([_later(ma.USER_STATED_DERIVED, said=False, after_s=40)])
    assert _night(monkeypatch, tmp_path, on, USER_ITEM, contradiction=branch == "contradiction",
                  reconcile=("update", LATER_ID))["stale_said_earlier"] == 1


def test_nightly_repeated_statement_is_dated_by_its_latest_turn(monkeypatch, tmp_path):
    """Dunedin at 12:00, a stored Hobart row said at 14:00, then Dunedin said AGAIN at 16:00: the fact is dated by the 16:00 turn,
    so the 14:00 row does not drop it and it reaches review. Control: dating by the first matching turn (12:00) dropped it as
    stale, retaining the wrong current home."""
    repeated = memory_digest.Transcript(
        f"{NIGHT_TURN}\n{FILLER}\n{NIGHT_TURN}", turns=(("m-1", NIGHT_TURN), ("m-2", FILLER), ("m-3", NIGHT_TURN)),
        times=(BASE.isoformat(), (BASE + dt.timedelta(hours=1)).isoformat(), (BASE + dt.timedelta(hours=4)).isoformat()))
    svc = _NightSvc([_later(ma.USER_STATED_DERIVED, after_s=2 * 3600)])
    _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=True, reconcile=("update", LATER_ID), tx=repeated)
    assert [(i, kw["edits"]) for i, kw in svc.reviewed] == [(LATER_ID, NIGHT_FACT)]


def _said_row(row_id, text, *, after_s, cls=ma.USER_STATED_DERIVED, arrived_after_s=None):
    """A stored contradicting row of the fact's standing, said ``after_s`` after the nightly turn (negative = before it)."""
    meta = {"status": "approved", "memory_type": "fact", "authority_class": cls, "said_at": BASE.timestamp() + after_s,
            "added_ts": BASE.timestamp() + (after_s if arrived_after_s is None else arrived_after_s)}
    return _DRow(row_id, text, meta)


def test_nightly_weighs_every_contradiction_not_the_first_in_search_order(monkeypatch, tmp_path):
    """Search returns an OLDER contradicting row (said before the turn) ahead of one said AFTER it: the later row makes the fact
    stale, so nothing is written. Old code: the loop superseded the first (older) row and never looked at the later one.
    Control (flag off): main's walk, the first contradicting row in search order is superseded."""
    rows = [_said_row("older-1", "User lives in Perth.", after_s=-3600), _said_row("newer-1", "User lives in Hobart.", after_s=3600)]
    svc = _NightSvc(list(rows))
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=True)
    assert svc.reviewed == [] and svc.ingested == [] and result["stale_said_earlier"] == 1
    off = _NightSvc(list(rows))
    _night(monkeypatch, tmp_path, off, USER_ITEM, contradiction=True, flag=False)
    assert [i for i, _kw in off.reviewed] == ["older-1"]


def test_nightly_supersedes_the_latest_said_contradiction_once(monkeypatch, tmp_path):
    """Both contradicting rows were said BEFORE the turn, the older one first in search order: the review runs ONCE, against the
    row said latest. Same said time: the later arrival, then the higher id (deterministic). Old code: the older row was edited."""
    svc = _NightSvc([_said_row("older-1", "User lives in Perth.", after_s=-7200),
                     _said_row("newer-1", "User lives in Hobart.", after_s=-3600)])
    _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=True)
    assert [(i, kw["edits"]) for i, kw in svc.reviewed] == [("newer-1", NIGHT_FACT)]
    tie = _NightSvc([_said_row("b-row", "User lives in Perth.", after_s=-3600, arrived_after_s=-60),
                     _said_row("a-row", "User lives in Hobart.", after_s=-3600, arrived_after_s=-30)])
    _night(monkeypatch, tmp_path, tie, USER_ITEM, contradiction=True)
    assert [i for i, _kw in tie.reviewed] == ["a-row"]                  # same said time: the later arrival wins
    same = _NightSvc([_said_row("a-row", "User lives in Perth.", after_s=-3600),
                      _said_row("b-row", "User lives in Hobart.", after_s=-3600)])
    _night(monkeypatch, tmp_path, same, USER_ITEM, contradiction=True)
    assert [i for i, _kw in same.reviewed] == ["b-row"]                 # same said and arrival: the id decides


def test_nightly_supersedes_the_highest_authority_contradiction(monkeypatch, tmp_path):
    """Two contradicting rows said before the turn: a CONFIRMED one said first, an inference said after it. The current row is the
    confirmed one (authority before time), so that is the one the review is aimed at. Control: said order alone picks the inference."""
    svc = _NightSvc([_said_row("conf-1", "User lives in Perth.", after_s=-7200, cls=ma.USER_CONFIRMED),
                     _said_row("inf-1", "User lives in Hobart.", after_s=-3600, cls=ma.MODEL_FROM_TRANSCRIPT)])
    _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=True)
    assert [i for i, _kw in svc.reviewed] == ["conf-1"]


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_enriches_the_same_turns_unstamped_regex_row(monkeypatch, tmp_path, branch):
    """Flag on: the regex capture of the nightly turn stamps no ``said_at`` and arrived 40 s after it, with a turn id minted from
    the turn's words. It is the same statement, not a later one: the nightly fact reaches ``review`` (enrichment kept), and its
    ``said_at`` is not earlier than the row's, so the store's order guard does not refuse it either. Control: the same row minted
    from ANOTHER turn's words is a later statement and the fact is dropped as stale."""
    base = mt.text_turn_base(NIGHT_TURN)

    def regex_row(turn_base):
        row = _later(ma.USER_STATED_DERIVED, said=False, after_s=40)
        row.metadata["user_turn_id"] = f"{turn_base}-0"
        return row

    svc = _NightSvc([regex_row(base)])
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction", reconcile=("update", LATER_ID))
    assert [i for i, _kw in svc.reviewed] == [LATER_ID] and "stale_said_earlier" not in result
    sent = svc.reviewed[0][1]["metadata"]["said_at"]
    assert not mt.said_before({"said_at": sent}, svc.rows[0].metadata)        # the store will not read it as said earlier
    other = _NightSvc([regex_row(mt.text_turn_base("Something else entirely."))])
    assert _night(monkeypatch, tmp_path, other, USER_ITEM, contradiction=branch == "contradiction",
                  reconcile=("update", LATER_ID))["stale_said_earlier"] == 1


QUOTED_TURN = 'I live in Dunedin. My brother texted me: "I live in Perth now, call me."'


def _quoted_day():
    """The day through the REAL loader (``_transcript_from_rows``): own_words cuts the brother's quoted words out of turn m-1."""
    rows = [(QUOTED_TURN, "m-1", BASE.isoformat()), (FILLER, "m-2", (BASE + dt.timedelta(minutes=1)).isoformat())]
    tx = asyncio.run(memory_digest._transcript_from_rows(UID, rows))
    assert tx.turns[0] == ("m-1", NIGHT_TURN)                         # precondition: the cut changed the turn's words
    return tx


def _regex_row_of(message):
    """The live regex capture of ``message``: unstamped, arrived 40 s after the turn, its id minted from the WHOLE message."""
    row = _later(ma.USER_STATED_DERIVED, said=False, after_s=40)
    row.metadata["user_turn_id"] = f"{mt.text_turn_base(message)}-0"
    return row


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_same_turn_survives_the_own_words_cut(monkeypatch, tmp_path, branch):
    """Flag on, a turn holding the member's own fact AND someone else's quoted words: the live regex row's id is minted from the
    whole message, the nightly loader cuts the quote away before the digest reads the turn. The same-turn match uses the turn's
    original message, so the regex row is still this turn's own and the nightly fact reaches ``review`` (enrichment kept). Old
    code hashed the cut words, missed the match, read the regex row as said later and dropped the fact as stale. Control: a row
    minted from ANOTHER message is a later statement and the fact is dropped."""
    svc = _NightSvc([_regex_row_of(QUOTED_TURN)])
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID), tx=_quoted_day())
    assert [i for i, _kw in svc.reviewed] == [LATER_ID] and "stale_said_earlier" not in result
    assert not mt.said_before(svc.reviewed[0][1]["metadata"], svc.rows[0].metadata)
    other = _NightSvc([_regex_row_of("I live in Dunedin. Something else entirely.")])
    assert _night(monkeypatch, tmp_path, other, USER_ITEM, contradiction=branch == "contradiction",
                  reconcile=("update", LATER_ID), tx=_quoted_day())["stale_said_earlier"] == 1


@pytest.mark.parametrize("branch", ["contradiction", "reconcile"])
def test_nightly_flag_off_quoted_turn_is_mains_walk(monkeypatch, tmp_path, branch):
    """Flag off, the same quoted turn and regex row: main's nightly edit - reviewed, nothing dated or stamped, no stored row fetched
    for a time check."""
    svc = _NightSvc([_regex_row_of(QUOTED_TURN)])
    result = _night(monkeypatch, tmp_path, svc, USER_ITEM, contradiction=branch == "contradiction",
                    reconcile=("update", LATER_ID), tx=_quoted_day(), flag=False)
    assert [i for i, _kw in svc.reviewed] == [LATER_ID] and "stale_said_earlier" not in result
    assert svc.gets == [] and svc.reviewed[0][1]["metadata"] is None


def test_the_loader_keeps_each_turns_original_message_through_the_speaker_cut():
    """``Transcript.sources`` stays parallel to ``turns`` when the speaker gate removes a turn (``without_rejected_speakers``)."""
    tx = memory_digest.Transcript("a\nb", turns=(("m-1", "a"), ("m-2", "b")), times=("t1", "t2"), unverified={"m-1"},
                                  sources=("a plus quote", "b plus quote"))
    kept = memory_digest.without_rejected_speakers(tx)
    assert kept.turns == (("m-2", "b"),) and kept.sources == ("b plus quote",)
    assert memory_digest.turn_source(kept, "m-2") == "b plus quote"
    assert memory_digest.turn_source(memory_digest.Transcript("b", turns=(("m-2", "b"),)), "m-2") == "b"   # no sources: the words


def test_conflict_pairs_order_a_turns_two_rows_by_arrival():
    """The turn digest's row is stamped with the turn's time and arrived last; the same turn's regex row is unstamped and arrived
    first. Same turn = said together, so arrival decides, as on main: the digest row is the newer of the pair. Control: without the
    turn's said time borrowed, the regex row (dated by its arrival, after the stamp) was the newer one."""
    t = BASE.timestamp()
    digest = MemoryRef(id="d1", text="User lives in Dunedin.", metadata={
        "status": "approved", "memory_type": "fact", "said_at": t, "added_ts": t + 30, "turn_ref": "0123456789abcdef-td0"})
    regex = MemoryRef(id="g1", text="User lives in Hobart.", metadata={
        "status": "approved", "memory_type": "fact", "added_ts": t + 5, "user_turn_id": "0123456789abcdef-0"})
    pairs = ms.conflict_pairs([regex, digest], said_order=True)
    assert [(n.id, o.id) for n, o, _r in pairs] == [("d1", "g1")], pairs
    regex.metadata["user_turn_id"] = "fedcba9876543210-0"                       # another turn: said (arrived) after the stamp
    assert [(n.id, o.id) for n, o, _r in ms.conflict_pairs([regex, digest], said_order=True)] == [("g1", "d1")]


# -- the typed chat lane: with the flag off a turn does ONE flag read and nothing else ----------------------------------------------

class _ImportSpy:
    """builtins.__import__ wrapper recording every function-level import of ``typed_env``, ``memory_supersede`` or ``memory_temporal``
    made from THIS PR's per-turn code while it is installed (a flag-off turn may do ONE flag read and execute no such import): the
    voice arrival mark and memory pass, the chat arrival mark and memory pass, and the turn digest. Imports made by main's own
    functions (e.g. ``typed_env`` in ``routers.chat._typed_direct_writes_on``, which already imports it on every chat turn on main,
    or in ``memory_supersede.enabled``) are not this flag's business and are not watched: only the named PR-owned callers are."""

    WATCH = ("typed_env", "memory_supersede", "memory_temporal")
    PR_OWNED = ("_mark_voice_turn_at", "_run_voice_memory_passes", "_mark_turn_at", "_persist_memory_candidates_impl",
                "run_turn_digest", "_implicit_change_cue", "review", "_supersede_by_sync")

    def __init__(self, real):
        self.real, self.seen = real, []

    def __call__(self, name, globals=None, locals=None, fromlist=(), level=0):
        if name in self.WATCH:
            caller = sys._getframe(1).f_code.co_name
            if caller in self.PR_OWNED:
                self.seen.append((name, caller))
        return self.real(name, globals, locals, fromlist, level)


def _count_flag_and_imports(monkeypatch, flag_on):
    import builtins
    import os

    _flag(monkeypatch, flag_on)
    counting = _CountingEnviron(os.environ, "ZOE_MEMORY_IMPLICIT_SUPERSEDE")
    monkeypatch.setattr(os, "environ", counting)
    spy = _ImportSpy(builtins.__import__)
    monkeypatch.setattr(builtins, "__import__", spy)
    return counting, spy


@pytest.mark.parametrize("flag_on", [False, True])
async def test_a_streamed_chat_turn_reads_the_flag_once_and_imports_nothing(monkeypatch, flag_on):
    """The real ``chat_stream_generator``: the arrival mark is the turn's one read of ``ZOE_MEMORY_IMPLICIT_SUPERSEDE`` (counted at
    os.environ, any path) and no ``import typed_env`` runs inside the turn. Control: the old ``_mark_turn_at`` imported typed_env
    inside the turn and read the flag through ``env_bool`` (this assertion fails on it)."""
    from routers import chat
    from test_typed_chat_writes import _INTENTS, _typed_turn

    counting, spy = _count_flag_and_imports(monkeypatch, flag_on)
    await _typed_turn(monkeypatch, _INTENTS["note"], ui_forms=False, flag=False)
    assert counting.reads == 1, counting.reads
    assert spy.seen == [], spy.seen
    assert (chat._TURN_AT.get() is not None) is flag_on


@pytest.mark.parametrize("flag_on", [False, True])
async def test_a_non_streamed_chat_turn_reads_the_flag_once_and_imports_nothing(monkeypatch, flag_on):
    """The same through ``chat(stream=False)`` (answered by its early "capabilities" exit, after the user message is saved)."""
    from routers import chat

    async def _none(*_a, **_k):
        return None

    async def _sid(*_a, **_k):
        return "sess-nonstream-1"

    class _Req:
        headers: dict = {}

        async def json(self):
            return {"message": "capabilities", "session_id": "sess-nonstream-1"}

    for name in ("_ensure_user_and_chat_session", "_save_chat_message"):
        monkeypatch.setattr(chat, name, _none)
    monkeypatch.setattr(chat, "resolve_session_id", _sid)
    monkeypatch.setattr(chat.panel_principal, "mark_if_panel", _none)
    monkeypatch.setattr(chat.panel_principal, "record_turn_home_control", _none)
    monkeypatch.setattr(chat.traffic_class, "refine_for_session", lambda *a, **k: None)
    counting, spy = _count_flag_and_imports(monkeypatch, flag_on)
    out = await chat.chat(_Req(), {"user_id": UID}, stream=False)
    assert "capabilities" in out.get("response", "").lower(), out
    assert counting.reads == 1, counting.reads
    assert spy.seen == [], spy.seen
    assert (chat._TURN_AT.get() is not None) is flag_on


@pytest.mark.parametrize("flag_on", [False, True])
def test_review_edit_reads_the_flag_once_and_orders_only_when_on(monkeypatch, flag_on):
    """``review(edit)`` carrying an EARLIER said time (the nightly digest's edit of a row said later): ONE flag read, no
    function-level import, and with the flag off no order test at all - main's edit (the row is retired). On: the order test runs
    and the edit is refused. An edit carrying no said time (every flag-off turn digest) reads the flag zero times.
    Control: the old guard imported typed_env inside review and ran ``said_before`` before the flag (both assertions fail on it)."""
    monkeypatch.setenv(ma.OBSERVATION_GATE_ENV, "off")
    svc, col = _svc(monkeypatch)
    said = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).timestamp()
    asked: list[int] = []
    real_before = mt.said_before
    monkeypatch.setattr(mt, "said_before", lambda a, b: asked.append(1) or real_before(a, b))

    async def edit(seed, text, **kw):
        current = await _seed(svc, col, seed, days_ago=2, memory_type="fact")
        col.rows[current][1].update(authority_class=ma.USER_STATED)      # the same standing: time decides
        new = await svc.review(current, decision="edit", actor="turn_digest", edits=text, anchor_text=f"I {text[5:-1].replace('lives', 'live').replace('works', 'work')}.", **kw)
        return current, new

    counting, spy = _count_flag_and_imports(monkeypatch, flag_on)
    current, new = asyncio.run(edit("User lives in Hobart.", "User lives in Dunedin.", metadata={"said_at": said}))
    assert counting.reads == 1, counting.reads
    assert spy.seen == [], spy.seen
    assert bool(asked) is flag_on                                   # off: the order test never runs
    assert (new is None) is flag_on                                 # on: refused (said before the row); off: main's edit
    assert (col.rows[current][1]["status"] == "superseded") is not flag_on
    counting.reads = 0
    asyncio.run(edit("User works in Hobart.", "User works in Nelson."))                      # no said time: the new row is dated now, nothing to order
    assert counting.reads == 0, counting.reads


def test_the_chat_arrival_mark_reads_no_clock_with_the_flag_off(monkeypatch):
    """Off: the answer (``None``) is recorded and the clock is never read; on: the turn's time is recorded."""
    import types as _types

    from routers import chat

    ticks: list[float] = []
    monkeypatch.setattr(chat, "time", _types.SimpleNamespace(time=lambda: ticks.append(1.0) or 1.0))
    for flag_on in (False, True):
        ticks.clear()
        _flag(monkeypatch, flag_on)
        chat._mark_turn_at()
        assert chat._TURN_AT.get() == (1.0 if flag_on else None)
        assert len(ticks) == (1 if flag_on else 0)
