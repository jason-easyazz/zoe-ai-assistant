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

@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_promised_check_in_becomes_the_honest_offer(monkeypatch, mode):
    monkeypatch.setenv(cm.ENV, mode)
    assert hp.rewrite_text(PROMISE, lambda s: True) == f"Sure, {SHADOW_OFFER} Anything else?"      # never the enforce line outside enforce


def test_enforce_says_ask_me_only_when_the_recorder_would_arm_it(monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    assert hp.rewrite_text(PROMISE, lambda s: True) == f"Sure, {ENFORCE_OFFER} Anything else?"
    assert hp.rewrite_text(PROMISE, lambda s: False) == f"Sure, {SHADOW_OFFER} Anything else?"
    assert hp.rewrite_text(PROMISE) == f"Sure, {SHADOW_OFFER} Anything else?"       # no recorder answer: the safe line


def test_would_arm_follows_the_recorders_own_rules(env, monkeypatch):
    sentence = "I'll check back tomorrow about the car service."
    monkeypatch.setenv(cm.ENV, "enforce")
    assert run(cm.would_arm(MEMBER, "ok", sentence)) is True
    assert run(cm.would_arm("guest", "ok", sentence)) is False                       # untracked id: never recorded
    assert run(cm.would_arm(MEMBER, "ok", "I'll check in about the appointment.")) is False       # no due time: no row
    assert run(cm.would_arm(MEMBER, "ok", "I'll check back tomorrow, if you like.")) is False      # a guard the extractor honours
    import memory_tombstones

    memory_tombstones.clear_all()
    memory_tombstones.add(MEMBER, "Marisol")                                     # a forgotten subject: the recorder drops it, so it is not armed
    forgotten = "I'll check back tomorrow about Marisol."
    assert run(cm.would_arm(MEMBER, "ok", forgotten)) is False
    _record(env, "enforce", monkeypatch, reply=forgotten)
    assert env["db"].rows("SELECT * FROM commitments") == []                    # ... and the recorder agrees (same _names_forgotten)
    memory_tombstones.clear_all()
    monkeypatch.setenv(cm.ENV, "shadow")
    assert run(cm.would_arm(MEMBER, "ok", sentence)) is False                         # shadow arms nothing


@pytest.mark.parametrize("text", [
    "I can check in tomorrow if you like.", "Want me to check in tomorrow?", "I won't follow up on that.",
    "If you like I'll check back tomorrow.", "I'll remind you at 5 about the car service.", "Good luck with the dentist tomorrow!",
    "I'll check the weather tomorrow.", ""])
def test_offers_conditions_questions_and_other_sentences_are_untouched(text):
    assert hp.rewrite_text(text) == text


def _stream(deltas, tools=(), after=()):
    async def inner():
        for t in tools:
            yield t
        for d in deltas:
            yield d
        for t in after:
            yield t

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


TOOL = '__TOOL__:{"phase": "start", "id": "t1", "name": "list_add"}'
TOOL_OK = '__TOOL__:{"phase": "result", "id": "t1", "result": "added"}'
REMINDER = '__TOOL__:{"phase": "start", "id": "r1", "name": "reminder_create"}'
REMINDER_OK = '__TOOL__:{"phase": "result", "id": "r1", "result": "{\\"id\\": \\"rem9\\", \\"title\\": \\"car service\\"}"}'
REMINDER_FAILED = '__TOOL__:{"phase": "result", "id": "r1", "result": "error: reminder_past_is_an_error"}'


def test_the_veto_is_read_in_the_cues_clause_only(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert hp.rewrite_text("I'll check in tomorrow, but I can help now.") == SHADOW_OFFER
    assert hp.rewrite_text("I'll check in tomorrow, but I can't promise more.").startswith("I can't check in by myself")
    assert hp.rewrite_text("I can't promise much, but I'll check in tomorrow.").startswith("I can't promise much, but I can't check in")
    assert hp.rewrite_text("I can check in tomorrow, if you like.") == "I can check in tomorrow, if you like."
    assert hp.rewrite_text("I won't check in tomorrow.") == "I won't check in tomorrow."
    for offer_like in ("If you like, I'll check in tomorrow.", "If you tell me, I'll check back tomorrow.", "Let me know, I'll check in tomorrow."):
        assert hp.rewrite_text(offer_like) == offer_like and _stream(_cuts(offer_like, 3)) == offer_like       # a leading conditional is an offer


def test_a_long_promise_is_rewritten_the_same_streamed_and_whole(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    long = "I'll check in tomorrow about " + " and ".join(f"the {w} thing" for w in ("first", "second", "third", "fourth", "fifth") * 12) + ". Done."
    assert len(long) > 600
    for n in (1, 7, 64, 5000):
        assert _stream(_cuts(long, n)) == hp.rewrite_text(long)
    assert hp.rewrite_text(long).startswith(SHADOW_OFFER) and hp.rewrite_text(long).endswith(" Done.")
    over = "I'll check in tomorrow about " + "x " * 1000 + ". Second sentence. Third one!"      # past the hold cap: released AS SAID, nothing dropped
    got = _stream(_cuts(over, 50))
    assert got == over == hp.rewrite_text(over) and "Second sentence. Third one!" in got


def test_only_a_successful_backing_tool_result_stops_the_rewriting(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    other = hp.rewrite_text(PROMISE)
    cuts = _cuts(PROMISE, 4)
    assert _stream(cuts, tools=(TOOL, TOOL_OK)) == TOOL + TOOL_OK + other             # list_add does not back a check-in: still rewritten
    assert _stream(cuts, tools=(REMINDER, REMINDER_OK)) == REMINDER + REMINDER_OK + PROMISE    # a reminder that WAS made: as she said it
    assert _stream(cuts, tools=(REMINDER,)) == REMINDER + other                       # a start with no result backs nothing
    assert _stream(cuts, tools=(REMINDER, REMINDER_FAILED)) == REMINDER + REMINDER_FAILED + other     # a failed call backs nothing
    assert _stream(cuts, tools=('__TOOL__:{"phase": "start", "id": "r1", "name": "list_add", "args": "reminder_create"}',
                                REMINDER_OK)).endswith(other)                         # tool ids are matched exactly, never as free text
    got = _stream(_cuts("Sure. I'll check in tomorrow. ", 5), after=(REMINDER, REMINDER_OK))      # text BEFORE the result was already filtered
    assert got == "Sure. " + SHADOW_OFFER + " " + REMINDER + REMINDER_OK
    got = _stream(_cuts("I'll check in tomo", 5) + _cuts("rrow.", 5), after=(REMINDER, REMINDER_OK))   # still held when the result lands: as said
    assert got.endswith(REMINDER_OK) and "check in tomo" in got and "by myself" not in got


def test_a_trailing_condition_after_the_cue_keeps_the_offer_exemption(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    for text in ("I'll check in tomorrow, if you like.", "I'll check in tomorrow, let me know.", "I'll check in tomorrow, when you tell me."):
        assert hp.rewrite_text(text) == text and _stream(_cuts(text, 3)) == text
    assert hp.rewrite_text("I'll check in tomorrow, but I can help now.").startswith("I can't check in by myself")


def test_a_later_promise_has_only_its_own_clause_rewritten(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    # ONLY a duplicate promise: dropped (the offer was already made once)
    assert hp.rewrite_text("I'll check in tomorrow. I'll follow up on Friday. Take care.") == f"{SHADOW_OFFER} Take care."
    # a later promise with other content: just its clause is rewritten, nothing else is lost
    mixed = "I'll check in tomorrow. Also, I'll follow up on Friday about the car. Take care."
    assert hp.rewrite_text(mixed) == f"{SHADOW_OFFER} Also, I can't do that by myself either. Take care."
    more = "I'll check in tomorrow. I'll follow up on Friday, and the bins go out on Monday. Take care."
    assert hp.rewrite_text(more) == f"{SHADOW_OFFER} I can't do that by myself either, and the bins go out on Monday. Take care."
    for text in (mixed, more):
        for n in (1, 3, 11, 500):
            assert _stream(_cuts(text, n)) == hp.rewrite_text(text)


def test_an_async_can_arm_picks_the_enforce_wording_in_the_stream_and_the_one_shot(monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    asked = []

    async def can_arm(sentence):
        asked.append(sentence)
        return "tomorrow" in sentence

    async def go():
        inner = _cuts("I'll check in tomorrow. Also, I'll follow up on Friday about the car. Bye.", 6)

        async def src():
            for d in inner:
                yield d
        got = "".join([x async for x in hp.filter_stream(src(), can_arm)])
        one = await hp.rewrite_text_async("I'll check in tomorrow. Also, I'll follow up on Friday about the car. Bye.", can_arm)
        return got, one
    got, one = run(go())
    assert got == one == f"{ENFORCE_OFFER} Also, I can't do that by myself either. Bye."       # the 2nd sentence names no "tomorrow": not armed
    assert len(asked) >= 2


def test_brain_dispatch_wraps_outside_the_real_recorder(monkeypatch):
    """The real ``_provenance_tracked_stream`` + ``commitments.schedule_record`` (a spy) sit inside the filter: the recorder sees what
    she said, the member gets the rewrite; the replay lane gets neither the rewrite nor a record."""
    import brain_dispatch as bd

    said = "I'll check back tomorrow about the car service."
    seen = []

    async def lane(*a, **k):
        for d in (said[:20], said[20:]):
            yield d

    monkeypatch.setenv(cm.ENV, "shadow")
    monkeypatch.setattr(bd, "_fallback_streaming", lambda *a, **k: lane())
    monkeypatch.setattr(bd, "_claim_guarded", lambda inner, *a, **k: inner)
    monkeypatch.setattr(bd, "_lane_choice", lambda route: (False, False, None))
    monkeypatch.setattr(bd, "_fallback_lane", lambda: "zoe-core")
    monkeypatch.setattr(bd, "_log_lane", lambda **k: None)
    monkeypatch.setattr(cm, "schedule_record", lambda uid, sid, rid, reply, msg, tools=(), **k: seen.append(reply) or True)

    async def drain(**kw):
        return "".join([x async for x in bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=(), **kw)])

    out = asyncio.run(drain())
    assert seen == [said] and out.startswith("I can't check in by myself") and "I'll check back" not in out
    seen.clear()
    assert asyncio.run(drain(replay_isolation=True)) == said and seen == []
    assert run(bd._honest_promise_text(said, 0.0, MEMBER, {})).startswith("I can't check in")
    assert run(bd._honest_promise_text(said, 0.0, MEMBER, {"replay_isolation": True})) == said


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


def test_a_shadow_era_row_is_never_listed_after_switching_to_enforce(env, card, monkeypatch):
    _record(env, "shadow", monkeypatch)                                  # an open ledger row with NO armed check-back behind it
    assert len(env["db"].rows("SELECT * FROM commitments WHERE status = 'open'")) == 1
    assert env["db"].rows("SELECT * FROM proactive_candidates") == []
    monkeypatch.setenv(cm.ENV, "enforce")
    asyncio.run(nc.rebuild(MEMBER))
    nc.invalidate()
    text, refs, _ = _serve()
    assert "You said you would" not in text and not any(r.startswith("commitments:") for r in refs)
    assert asyncio.run(cm.open_promises(MEMBER)) == []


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


