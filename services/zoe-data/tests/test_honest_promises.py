"""Zoe's promises are honest (``honest_promise.py``, ``commitments.record``, ``now_card.mark_dirty``).

  wording     a promised check-in / follow-up is rewritten to what she CAN do (shadow/off: offer a reminder; enforce: ask me "what's up?");
              offers, conditions, questions, negations and a reminder turn are left alone; streaming equals the one-shot rewrite
  card        a new ledger row rebuilds the member's now card the same day; promise lines are listed ONLY in enforce
  receipts    an armed (enforce) check-back records one "promise" write receipt; a shadow row records none
  skips       a replay turn, an untracked id and an off-card id record / rebuild nothing

Synthetic data only. The ledger edge reuses test_commitments' SQLite fixture.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.ci_safe

import asyncio

import commitments as cm
import memory_provenance as mp
import honest_promise as hp
import now_card as nc
import write_receipts
from test_commitments import MEMBER, NOW, env, run  # noqa: F401 - ``env`` is the fixture

PROMISE = "Sure, I'll check in with you tomorrow about the car service. Anything else?"
SHADOW_OFFER = "I can't check in by myself, but I can set a reminder for tomorrow. Want me to?"
ENFORCE_OFFER = "Ask me 'what's up?' tomorrow and I'll bring it up."


# ── wording ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode,offer", [("off", SHADOW_OFFER), ("shadow", SHADOW_OFFER), ("enforce", ENFORCE_OFFER)])
def test_a_promised_check_in_becomes_the_honest_offer(monkeypatch, mode, offer):
    monkeypatch.setenv(cm.ENV, mode)
    assert hp.rewrite_text(PROMISE) == f"Sure, {offer} Anything else?"


@pytest.mark.parametrize("text", [
    "I can check in tomorrow if you like.", "Want me to check in tomorrow?", "I won't follow up on that.",
    "If you tell me, I'll check back tomorrow.", "I'll remind you at 5 about the car service.", "Good luck with the dentist tomorrow!",
    "I'll check the weather tomorrow.", ""])
def test_offers_conditions_questions_and_other_sentences_are_untouched(text):
    assert hp.rewrite_text(text) == text


def _stream(deltas, tools=()):
    async def inner():
        for t in tools:
            yield t
        for d in deltas:
            yield d

    async def go():
        return "".join([x async for x in hp.filter_stream(inner())])
    return asyncio.run(go())


def _cuts(text, n):
    return [text[i:i + n] for i in range(0, len(text), n)]


@pytest.mark.parametrize("n", [1, 2, 3, 5, 7, 200])
def test_streaming_equals_the_one_shot_rewrite_however_it_is_cut(monkeypatch, n):
    monkeypatch.setenv(cm.ENV, "shadow")
    for text in (PROMISE, "Nice. I'll follow up on Friday. Take care.", "It's a plain reply with no promise at all, just words.", "Okay!"):
        assert _stream(_cuts(text, n)) == hp.rewrite_text(text)


def test_a_turn_that_made_a_reminder_is_untouched(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    tool = '__TOOL__:{"phase": "start", "name": "reminder_create"}'
    assert _stream(_cuts(PROMISE, 4), tools=(tool,)) == tool + PROMISE         # the sentinel passes through; the text is untouched


def test_brain_dispatch_wraps_outside_the_recorder_and_never_the_replay_lane(monkeypatch):
    import brain_dispatch as bd

    async def inner():
        yield "I'll check back tomorrow."

    monkeypatch.setenv(cm.ENV, "shadow")
    monkeypatch.setattr(bd, "_brain_streaming_lanes_tracked", lambda *a, **k: inner())

    async def drain(**kw):
        return "".join([x async for x in bd._brain_streaming_lanes("hi", "s", "u", _route_=(), **kw)])
    assert asyncio.run(drain()).startswith("I can't check in by myself")
    assert asyncio.run(drain(replay_isolation=True)) == "I'll check back tomorrow."
    assert bd._honest_promise_text("I'll check back tomorrow.", 0.0, "u", {}).startswith("I can't check in")
    assert bd._honest_promise_text("I'll check back tomorrow.", 0.0, "u", {"replay_isolation": True}) == "I'll check back tomorrow."


# ── the card + receipts (a real ledger) ───────────────────────────────────────────

class Store:
    def __init__(self):
        self.rows = {}

    async def read(self, uid):
        return self.rows.get(uid)

    async def write(self, uid, card_json, text, ver, built_on, built_at):
        self.rows[uid] = (card_json, text, ver, built_on)

    async def remove(self, uid):
        return 1 if self.rows.pop(uid, None) else 0


@pytest.fixture
def card(monkeypatch):
    import restraint
    import memory_forgotten
    import manner_block

    store = Store()
    prev = nc.set_store(store)

    async def none(*_a, **_k):
        return []

    async def no(*_a, **_k):
        return False

    async def adult(*_a, **_k):
        return True

    async def nm(_u):
        return "Zed"

    async def empty(*_a, **_k):
        return ()

    monkeypatch.setattr(restraint, "list_mutes", none)
    monkeypatch.setattr(restraint, "list_mutes_strict", none)
    monkeypatch.setattr(memory_forgotten, "matches", no)
    monkeypatch.setattr(manner_block, "is_adult", adult)
    monkeypatch.setattr(nc, "_name", nm)
    monkeypatch.setattr(nc, "_dates", empty)
    monkeypatch.setattr(nc, "_threads", empty)
    monkeypatch.setattr(nc, "_facts", empty)
    import memory_service

    monkeypatch.setattr(memory_service, "get_memory_service", lambda: object())
    monkeypatch.setenv("ZOE_MEMORY_NOW_CARD", "on")
    monkeypatch.setattr(nc, "_local_today", lambda now=None: now or NOW)
    monkeypatch.setattr(nc, "_fresh", lambda *a, **k: True)
    yield store
    asyncio.run(nc.drain())
    nc.set_store(prev)
    nc.invalidate()


async def _coro(v):
    return v


def _record(env, mode, monkeypatch, user=MEMBER, reply="I'll check back tomorrow about the car service."):
    monkeypatch.setenv(cm.ENV, mode)
    write_receipts.reset()

    async def go():
        ok = cm.schedule_record(user, "s1", "r1", reply, "", (), now=NOW)
        await cm.flush()
        await nc.drain()
        return ok
    return run(go())


def _serve(user=MEMBER):
    async def go():
        return await nc.card_for(user, now=NOW)
    return asyncio.run(go())


def test_enforce_a_recorded_promise_rebuilds_the_card_and_lists_it(env, card, monkeypatch):
    assert _record(env, "enforce", monkeypatch) is True
    text, refs, skipped = _serve()
    assert skipped == "" and "You said you would" in text and "the car service" in text
    assert any(r.startswith("commitments:") for r in refs)


def test_shadow_the_card_is_rebuilt_but_lists_no_promise(env, card, monkeypatch):
    assert _record(env, "shadow", monkeypatch) is True
    assert len(env["db"].rows("SELECT * FROM commitments")) == 1        # the ledger row exists ...
    assert MEMBER in card.rows                                            # ... the card was rebuilt ...
    text, refs, _ = _serve()
    assert "You said you would" not in text and not any(r.startswith("commitments:") for r in refs)    # ... with no promise on it


def test_a_stored_enforce_card_is_not_served_promises_once_back_in_shadow(env, card, monkeypatch):
    _record(env, "enforce", monkeypatch)
    monkeypatch.setenv(cm.ENV, "shadow")
    nc.invalidate()
    text, _refs, _ = _serve()
    assert "You said you would" not in text


def test_replay_untracked_and_card_off_record_nothing_and_rebuild_nothing(env, card, monkeypatch):
    import brain_dispatch as bd

    monkeypatch.setenv(cm.ENV, "enforce")
    reply = "I'll check back tomorrow about the car service."

    async def turn(user, replay, sid):
        mp.note_user_turn(user, "m", sid)
        mp.claim_turn(user, "m")
        bd._provenance_commit(user, reply, "m", sid, (0, 0.0), (), replay)
        await cm.flush()
        await nc.drain()

    async def go():
        await turn(MEMBER, True, "s-replay")                  # a replay turn: the flag alone keeps the ledger empty
        assert env["db"].rows("SELECT * FROM commitments") == [] and card.rows == {}
        await turn("guest", False, "s-guest")                 # an untracked id: walled before extraction
        assert env["db"].rows("SELECT * FROM commitments") == [] and card.rows == {}
        await turn(MEMBER, False, "s-real")                   # the SAME turn without replay records (so the empty ledger above is the flag)
        assert len(env["db"].rows("SELECT * FROM commitments")) == 1 and MEMBER in card.rows
    run(go())


def test_card_off_records_the_row_but_rebuilds_nothing(env, card, monkeypatch):
    monkeypatch.setenv("ZOE_MEMORY_NOW_CARD", "off")
    assert _record(env, "enforce", monkeypatch) is True
    assert len(env["db"].rows("SELECT * FROM commitments")) == 1 and card.rows == {}


def test_a_non_promise_sentence_is_released_before_the_next_chunk_arrives():
    """Zero hold for ordinary text: each delta that cannot start or become a check-in cue comes out of ``feed`` at once."""
    ps = hp.PromiseStream("shadow")
    assert ps.feed("Sure, here is") == "Sure, here is"
    assert ps.feed(" the plan for") == " the plan for"
    assert ps.feed(" I") == " "                       # only the started cue "I" waits (one token) ...
    assert ps.feed(" think so") == "I think so"       # ... and is released the moment it cannot be a cue
    assert ps.feed(" I'll get the milk") == " I'll get the milk"      # a cue whose verb is not a check-in is released too


def _promise_receipts():
    return [r for r in write_receipts.since(MEMBER, 0.0) if r.kind == "promise"]


def test_an_armed_check_back_records_exactly_one_receipt_and_a_shadow_row_none(env, card, monkeypatch):
    _record(env, "shadow", monkeypatch)
    assert _promise_receipts() == []
    env["db"].conn.execute("DELETE FROM commitments")
    env["db"].conn.commit()
    _record(env, "enforce", monkeypatch)
    got = _promise_receipts()
    assert len(got) == 1 and got[0].source == "commitments.arm"
    assert not write_receipts.has(MEMBER, 0.0)                         # a promise receipt backs only a promise claim, never "I saved it"


