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

def test_a_promised_check_in_becomes_the_honest_offer(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert hp.rewrite_text(PROMISE, lambda b, t: True) == f"Sure, {SHADOW_OFFER} Anything else?"      # never the enforce line outside enforce


def test_commitments_off_is_main_exactly_no_hold_no_rewrite_no_extra_read(monkeypatch):
    """ZOE_COMMITMENTS=off: the stream object itself comes back (nothing wraps it), a direct filter yields the very same deltas one for one,
    the one-shot is untouched, and a card rebuild makes no extra forgotten read and takes no erase gate."""
    monkeypatch.setenv(cm.ENV, "off")
    deltas = _cuts("Sure, I'll check in tomorrow about the car service. I'", 3)

    async def src():
        for d in deltas:
            yield d
    inner = src()
    assert hp.wrap(inner) is inner

    async def collect():
        return [x async for x in hp.filter_stream(src())]
    assert asyncio.run(collect()) == deltas                                                         # byte-identical, chunk for chunk
    assert hp.rewrite_text(PROMISE) == PROMISE and asyncio.run(hp.rewrite_text_async(PROMISE)) == PROMISE
    import brain_dispatch as bd
    assert asyncio.run(bd._honest_promise_text(PROMISE, 0.0, MEMBER, {})) == PROMISE


def test_commitments_off_or_replay_the_dispatch_wrapper_touches_no_receipt_state(monkeypatch):
    """Off (and replay) is main exactly in the dispatcher too: no receipt clock read, no turn begun, the very tracked stream returned."""
    import brain_dispatch as bd
    import write_receipts

    sentinel = object()
    monkeypatch.setattr(bd, "_brain_streaming_lanes_tracked", lambda *a, **k: sentinel)
    touched = []
    monkeypatch.setattr(write_receipts, "now", lambda: touched.append("now") or 0.0)
    monkeypatch.setattr(write_receipts, "begin", lambda: touched.append("begin") or None)
    monkeypatch.setenv(cm.ENV, "off")
    assert bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=()) is sentinel
    monkeypatch.setenv(cm.ENV, "shadow")
    assert bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=(), replay_isolation=True) is sentinel
    assert touched == []


@pytest.mark.parametrize("raw", ["off", "OFF", "0", "false", "no", "none", " none "])
def test_every_off_spelling_schedules_no_startup_warm_and_imports_nothing(monkeypatch, raw):
    import sys

    import startup_warmups

    spawned = []
    monkeypatch.setenv(cm.ENV, raw)
    assert cm.mode() == "off"
    monkeypatch.delitem(sys.modules, "honest_promise", raising=False)
    assert startup_warmups.schedule_honest_promise_warm(spawned.append) is False
    assert spawned == [] and "honest_promise" not in sys.modules                 # no worker, no import, so no lexicon load


@pytest.mark.parametrize("raw", [None, "shadow", "enforce", "1", "on", "garbled"])
def test_every_other_spelling_schedules_the_startup_warm(monkeypatch, raw):
    import startup_warmups

    spawned = []
    monkeypatch.delenv(cm.ENV, raising=False) if raw is None else monkeypatch.setenv(cm.ENV, raw)
    assert startup_warmups.schedule_honest_promise_warm(spawned.append) is True       # (unset = shadow, the default: ON)
    assert len(spawned) == 1 and spawned[0].__name__ == "warm"


def test_commitments_off_a_pull_and_a_rebuild_do_none_of_the_new_work(env, card, monkeypatch):
    """Off: the pull path runs main's own checks (no is_pullable per candidate) and a rebuild never imports the erase gate or reads a
    generation - every new function is rigged to raise."""
    import sys

    import proactive.pull as pull
    import user_erase_gate as erase_gate

    monkeypatch.setenv(cm.ENV, "off")

    def boom(*a, **k):
        raise AssertionError("new work while ZOE_COMMITMENTS=off")
    monkeypatch.setattr(pull, "is_pullable", boom)
    monkeypatch.setattr(pull, "pullable_params", boom)
    monkeypatch.setattr(erase_gate, "generation", boom)
    monkeypatch.setattr(erase_gate, "writing", boom)
    monkeypatch.delitem(sys.modules, "user_erase_gate")                    # a rebuild must not even re-import it
    db = env["db"]
    db.conn.execute("INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, hint, salience, on_open, cue_words, expires_at, "
                    "surfaced_count, created_at, updated_at) VALUES ('c1', ?, 'note', 'x', 't', '', 0.9, 0, '', '2999-01-01T00:00:00Z', 0, 'a', 'a')", (MEMBER,))
    db.conn.commit()
    items = asyncio.run(pull.pending_items(db, MEMBER, NOW))
    assert [i.id for i in items] == ["c1"]                                  # the pull ran, with main's inline checks
    assert asyncio.run(nc.rebuild(MEMBER))["status"] in ("ok", "empty")
    assert "user_erase_gate" not in sys.modules


def test_is_pullable_agrees_with_the_pull_path_row_by_row(env, monkeypatch):
    """Drives ``pending_items`` itself over a fixture set: whatever the pull path raises is exactly what the shared rule accepts -
    expiry, MAX_SURFACED and a MUTED topic (restraint enforce)."""
    import proactive.pull as pull
    import restraint
    from proactive.selector import MAX_SURFACED

    rows = [("exp", "2000-01-01T00:00:00Z", 0, "t"), ("max", "2999-01-01T00:00:00Z", MAX_SURFACED, "t"),
            ("over", "2999-01-01T00:00:00Z", MAX_SURFACED + 3, "t"), ("ok0", "2999-01-01T00:00:00Z", 0, "t"),
            ("ok1", "2999-01-01T00:00:00Z", MAX_SURFACED - 1, "t"), ("expmax", "2000-01-01T00:00:00Z", MAX_SURFACED, "t"),
            ("muted", "2999-01-01T00:00:00Z", 0, "your dentist appointment")]
    for cid, exp, n, text in rows:
        env["db"].conn.execute("INSERT INTO proactive_candidates (id, user_id, kind, source_ref, text, hint, salience, on_open, cue_words, expires_at, "
                               "surfaced_count, created_at, updated_at) VALUES (?, ?, 'note', ?, ?, '', 0.9, 0, '', ?, ?, 'a', 'a')", (cid, MEMBER, cid, text, exp, n))
    env["db"].conn.commit()
    monkeypatch.setenv("ZOE_RESTRAINT", "enforce")

    async def mutes(_uid):
        return [restraint.Mute(id="m1", stems=frozenset(restraint.stems("dentist")))]
    monkeypatch.setattr(restraint, "list_mutes", mutes)

    async def go():
        got = {i.id for i in await pull.pending_items(env["db"], MEMBER, NOW)}
        stamp = pull._iso(NOW)
        return got, {cid: await pull.pullable_for(MEMBER, exp, n, stamp, text, cid) for cid, exp, n, text in rows}
    got, rule = asyncio.run(go())
    assert got == {"ok0", "ok1"}
    for cid, *_ in rows:
        assert (cid in got) is rule[cid], cid                                          # the shared rule agrees with the pull path, row by row


def test_commitments_off_a_streaming_turn_imports_no_honest_promise(monkeypatch):
    import sys

    import brain_dispatch as bd

    sentinel = object()
    monkeypatch.setattr(bd, "_brain_streaming_lanes_tracked", lambda *a, **k: sentinel)
    monkeypatch.setenv(cm.ENV, "off")
    monkeypatch.delitem(sys.modules, "honest_promise", raising=False)
    assert bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=()) is sentinel
    assert asyncio.run(bd._honest_promise_text("I'll check in tomorrow.", 0.0, MEMBER, {})) == "I'll check in tomorrow."
    assert "honest_promise" not in sys.modules                                   # no file read, no regex compile, on the loop


def test_commitments_off_a_build_and_a_serve_read_the_mode_at_most_once_each(env, card, monkeypatch):
    """The owner's flag-off rule (12-01): ONE flag read per live path. The mode is read once at the top of a build / of a serve and
    passed down; flag-off cost: one mode read per card build/serve."""
    monkeypatch.setenv(cm.ENV, "off")
    env["db"].conn.execute("INSERT INTO commitments (id, user_id, session_id, reply_id, kind, due_at, about, lang, status, created_at) "
                           "VALUES ('old1', ?, 's', 'r', 'remind', '2026-10-11T09:00:00Z', 'the car service', 'en', 'open', '2026-10-10T06:00:00Z')",
                           (MEMBER,))
    env["db"].conn.commit()
    calls = []
    real = cm.mode
    monkeypatch.setattr(cm, "mode", lambda: calls.append(1) or real())
    assert asyncio.run(nc.rebuild(MEMBER))["status"] == "ok"
    assert len(calls) <= 1, f"build read the mode {len(calls)} times"
    calls.clear()
    nc.invalidate()
    text, _refs, _ = _serve()
    assert "You said you would" in text and len(calls) <= 1, f"serve read the mode {len(calls)} times"


def test_commitments_off_a_card_rebuild_makes_no_extra_forgotten_read_or_gate(env, card, monkeypatch):
    import user_erase_gate as erase_gate

    monkeypatch.setenv(cm.ENV, "off")
    calls = []

    async def forgotten(uid, text):
        calls.append("forgotten")
        return False

    class Spy:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, k):
            return getattr(self.real, k)

        def writing(self, *a, **k):
            calls.append("gate")
            return self.real.writing(*a, **k)
    monkeypatch.setattr(nc, "_forgotten", forgotten)
    monkeypatch.setitem(__import__("sys").modules, "user_erase_gate", Spy(erase_gate))
    assert asyncio.run(nc.rebuild(MEMBER))["status"] in ("ok", "empty")
    assert calls == [] and MEMBER in card.rows                                                     # written as before, nothing extra
    monkeypatch.setenv(cm.ENV, "shadow")
    asyncio.run(nc.rebuild(MEMBER))
    assert calls == ["forgotten", "forgotten"]                                                     # shadow / enforce: the ledger before AND after the write (no gate lock)


def test_enforce_says_ask_me_only_when_the_recorder_would_arm_it(monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    assert hp.rewrite_text(PROMISE, lambda b, t: True) == f"Sure, {ENFORCE_OFFER} Anything else?"
    assert hp.rewrite_text(PROMISE, lambda b, t: False) == f"Sure, {SHADOW_OFFER} Anything else?"
    assert hp.rewrite_text(PROMISE) == f"Sure, {SHADOW_OFFER} Anything else?"       # no recorder answer: the safe line


def test_armed_now_is_true_only_for_a_check_back_that_is_already_armed_and_not_expired(env, monkeypatch):
    sentence = "I'll check back tomorrow about the car service."
    monkeypatch.setenv(cm.ENV, "enforce")
    assert run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is False                 # nothing recorded yet: the recorder has not run
    _record(env, "enforce", monkeypatch, reply=sentence)
    assert run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is True                  # now a non-expired candidate backs it
    assert run(cm.armed_now("guest", "ok", "", sentence, now=NOW)) is False                # untracked id
    assert run(cm.armed_now(MEMBER, "ok", sentence, sentence + " " + sentence, now=NOW)) is False      # a duplicate adds nothing new
    env["db"].conn.execute("UPDATE proactive_candidates SET expires_at = '2000-01-01T00:00:00Z'")
    env["db"].conn.commit()
    assert run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is False                 # an EXPIRED candidate backs nothing
    monkeypatch.setenv(cm.ENV, "shadow")
    assert run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is False                 # shadow arms nothing


def test_an_expired_candidate_is_not_armed_for_the_card_or_still_open(env, card, monkeypatch):
    monkeypatch.setattr(cm, "_now_utc", lambda: NOW)
    _record(env, "enforce", monkeypatch)
    ids = [r["id"] for r in env["db"].rows("SELECT id FROM commitments")]
    assert len(asyncio.run(cm.open_promises(MEMBER))) == 1 and asyncio.run(cm.still_open(MEMBER, ids, armed=True))
    env["db"].conn.execute("UPDATE proactive_candidates SET expires_at = '2000-01-01T00:00:00Z'")
    env["db"].conn.commit()
    assert asyncio.run(cm.open_promises(MEMBER)) == [] and asyncio.run(cm.still_open(MEMBER, ids, armed=True)) == {}
    assert asyncio.run(cm.still_open(MEMBER, ids)) != {}                                       # (unarmed reads are unchanged)
    asyncio.run(nc.rebuild(MEMBER))
    text, refs, _ = _serve()
    assert "You said you would" not in text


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


READ_ONLY_START = '__TOOL__:{"phase": "start", "id": "t1", "name": "calendar_list"}'
READ_ONLY_RESULT = '__TOOL__:{"phase": "result", "id": "t1", "result": "no events"}'
REMINDER_START = '__TOOL__:{"phase": "start", "id": "r1", "name": "reminder_create"}'


def test_a_promise_is_backed_only_by_a_write_receipt_not_by_a_tool_sentinel(monkeypatch):
    """The write-claim guard's rule: a reminder (or an armed check-back) receipt in the turn backs a promise; a tool start / result does not."""
    import write_receipts

    monkeypatch.setenv(cm.ENV, "shadow")
    write_receipts.reset()
    started = write_receipts.now()
    other = hp.rewrite_text(PROMISE)

    def backed():
        return write_receipts.has(MEMBER, started, "reminder") or write_receipts.has(MEMBER, started, "promise")

    def run_stream(tools=(), after=(), *, receipt=None):
        write_receipts.reset()
        if receipt:
            write_receipts.record(MEMBER, receipt, "x1", "test")

        async def inner():
            for t in tools:
                yield t
            for d in _cuts(PROMISE, 4):
                yield d
            for t in after:
                yield t

        async def go():
            return "".join([x async for x in hp.filter_stream(inner(), None, backed)])
        return asyncio.run(go())

    sent = READ_ONLY_START + READ_ONLY_RESULT
    assert run_stream(tools=(READ_ONLY_START, READ_ONLY_RESULT)) == sent + other           # a read-only tool start + result: still rewritten
    assert run_stream(tools=(REMINDER_START,)) == REMINDER_START + other                    # even a reminder tool's START proves nothing
    assert run_stream(receipt="reminder") == PROMISE                                         # a reminder really made: left as said
    assert run_stream(receipt="promise") == PROMISE                                          # a check-back really armed: left as said
    assert run_stream(receipt="list") == other                                               # any other write does not back a check-in


def test_a_receipt_written_during_the_turn_is_seen_through_the_real_dispatch(monkeypatch):
    import brain_dispatch as bd
    import write_receipts

    said = "Sure, I'll check in tomorrow about the car service."
    monkeypatch.setenv(cm.ENV, "shadow")
    write_receipts.reset()

    def lane_with(kind):
        async def lane():
            write_receipts.record(MEMBER, kind, "x1", "test")       # the tool really wrote, then the reply text came
            yield said
        return lane

    async def drain(kind):
        monkeypatch.setattr(bd, "_fallback_streaming", lambda *a, **k: lane_with(kind)())
        monkeypatch.setattr(bd, "_claim_guarded", lambda inner, *a, **k: inner)
        monkeypatch.setattr(bd, "_lane_choice", lambda route: (False, False, None))
        monkeypatch.setattr(bd, "_fallback_lane", lambda: "zoe-core")
        monkeypatch.setattr(bd, "_log_lane", lambda **k: None)
        return "".join([x async for x in bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=())])

    assert asyncio.run(drain("reminder")) == said
    assert "can't check in by myself" in asyncio.run(drain("list"))
    assert "can't check in by myself" in asyncio.run(drain("promise"))           # a "promise" receipt is an earlier reply's recording: it backs nothing here

    async def other_turns_reminder():
        async def lane():
            tok = write_receipts._CURRENT_TURN.set("t-another-turn")            # a concurrent turn of the same member made a reminder meanwhile
            write_receipts.record(MEMBER, "reminder", "other", "test")
            write_receipts._CURRENT_TURN.reset(tok)
            yield said
        monkeypatch.setattr(bd, "_fallback_streaming", lambda *a, **k: lane())
        return "".join([x async for x in bd._brain_streaming_lanes("hi", "s", MEMBER, _route_=())])
    assert "can't check in by myself" in asyncio.run(other_turns_reminder())      # a receipt of ANOTHER turn id does not back this one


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


def test_the_first_rewrite_keeps_the_rest_of_the_sentence(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert hp.rewrite_text("I'll check in tomorrow, and the car needs a service. Bye.") == f"{SHADOW_OFFER} The car needs a service. Bye."
    got = hp.rewrite_text("Sure, I'll check in tomorrow about the car, but the bins go out Monday.")
    assert got == f"Sure, {SHADOW_OFFER} The bins go out Monday."
    for n in (1, 4, 500):
        assert _stream(_cuts("I'll check in tomorrow, and the car needs a service. Bye.", n)) == hp.rewrite_text("I'll check in tomorrow, and the car needs a service. Bye.")


def test_a_cold_promise_turn_reads_no_lexicon_file_on_the_event_loop(env, monkeypatch):
    """A turn that beats the start-up warm-up loads the rules in a worker thread, never on the loop thread."""
    import threading

    import lexicons

    monkeypatch.setenv(cm.ENV, "enforce")
    reads = []
    real_load = lexicons.load

    def spy(lang):
        misses = real_load.cache_info().misses
        out = real_load(lang)
        if real_load.cache_info().misses > misses:             # a cache MISS is the file read
            reads.append(threading.get_ident())
        return out

    async def go():
        loop_thread = threading.get_ident()
        real_load.cache_clear()
        cm._lex.cache_clear()
        hp._rules.cache_clear()
        monkeypatch.setattr(hp, "_WARM", False)
        monkeypatch.setattr(lexicons, "load", spy)
        reads.clear()

        async def src():
            for d in _cuts("Sure, I'll check back tomorrow about the car service. Bye.", 6):
                yield d

        async def can_arm(before, through):
            return await cm.armed_now(MEMBER, "ok", before, through)
        got = "".join([x async for x in hp.filter_stream(src(), can_arm)])
        return loop_thread, got
    loop_thread, got = run(go())
    assert "I can't check in by myself" in got                  # the whole path ran (rules, extractor, forgotten check, armed lookup: nothing armed yet) ...
    assert reads and loop_thread not in reads                    # ... and every lexicon file read was off the loop thread


@pytest.mark.parametrize("text", [
    "I'll ask you how you'd like it done.", "I'll ask you how many you need.", "I'll ask you what size you want and then order it.",
    "Sure, I'll ask you how it should look.", "I'll ask how you want the list sorted.", "I'll check in with you about the format first.",
    "I'll follow up on that question in this reply.", "I'll come back to that point in a moment.", "I'll circle back to the first step."])
def test_ordinary_replies_without_a_future_time_are_never_promises(monkeypatch, text):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert hp.rewrite_text(text) == text and _stream(_cuts(text, 3)) == text


@pytest.mark.parametrize("text", ["I'll ask you how it went tomorrow.", "I'll check in with you later.", "I'll follow up next week.",
                                  "Tomorrow, I'll check in with you.", "I'll circle back on Friday.", "I'll ask how it went in two days."])
def test_a_check_in_with_a_future_time_is_still_a_promise(monkeypatch, text):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert "I can't check in by myself" in hp.rewrite_text(text) and _stream(_cuts(text, 3)) == hp.rewrite_text(text)


def test_a_tool_event_never_overtakes_held_text(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    tool = '__TOOL__:{"phase": "start", "id": "t1", "name": "calendar_list"}'

    async def run_it(parts):
        async def src():
            for x in parts:
                yield x
        return [x async for x in hp.filter_stream(src())]
    out = asyncio.run(run_it(["Sure, I'", tool, "ll check in tomorrow."]))
    assert "".join(out) == "Sure, I'" + tool + "ll check in tomorrow." and out.index(tool) == out.index("I'") + 1      # the held "I'" came out first
    out = asyncio.run(run_it(["Sure. I'll check in tomorrow", tool, ". Bye."]))
    joined = "".join(out)
    assert joined.index("I can't check in by myself") < joined.index(tool)          # a held promise is decided, then the event follows it


def test_a_cue_is_held_to_the_sentence_end_unless_its_clause_ended_without_an_anchor(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    ps = hp.PromiseStream("shadow")
    assert ps.feed("Sure. ") == "Sure. "
    assert ps.feed("I'll ask you how it went,") == "I'll ask you how it went,"          # the clause ended at a comma with no anchor: out at once
    ps = hp.PromiseStream("shadow")
    assert ps.feed("I'll ask you how you would like the whole list sorted when we are all done and") == ""      # no break yet: an anchor may follow
    assert ps.feed(" how you feel tomorrow.") == ""
    assert "I can't check in by myself" in ps.finish()
    ps = hp.PromiseStream("shadow")
    assert ps.feed("I'll check in tomorrow") == "" and ps.feed(", but I can help now.") == ""
    assert "I can't check in by myself" in ps.finish()


@pytest.mark.parametrize("text", [
    "I'll check in with you about the results of your appointment and how you are feeling tomorrow.",
    "I'll ask you how it went and whether the plan worked out, tomorrow if you like.",
    "Sure. I'll circle back about the quote and the delivery date next week. Bye.",
    "I'll ask you how you would like it done and what colour you want."])
def test_streaming_char_by_char_equals_the_one_shot_even_when_the_anchor_comes_late(monkeypatch, text):
    monkeypatch.setenv(cm.ENV, "shadow")
    for n in (1, 2, 7, 500):
        assert _stream(_cuts(text, n)) == hp.rewrite_text(text)
    if "tomorrow." in text and "if you like" not in text or "next week" in text:
        assert "I can't check in by myself" in hp.rewrite_text(text)
    if "colour" in text:
        assert hp.rewrite_text(text) == text


@pytest.mark.parametrize("text,kept", [
    ("I will check in tomorrow and your appointment is at 3.", "Your appointment is at 3."),
    ("Sure, I'll check back tomorrow, and your appointment is at 3.", "Your appointment is at 3."),
    ("I'll follow up next week but the quote is valid until Friday.", "The quote is valid until Friday."),
    ("I'll check in tomorrow; the bins go out on Monday.", "The bins go out on Monday."),
    ("I'll circle back tonight so the invoice number is 4471.", "The invoice number is 4471."),
])
def test_a_trailing_clause_after_the_anchor_survives_word_for_word(monkeypatch, text, kept):
    monkeypatch.setenv(cm.ENV, "shadow")
    one = hp.rewrite_text(text)
    assert "I can't check in by myself" in one and one.endswith(kept)             # the promise is replaced, the rest is exactly as said
    for n in (1, 2, 5, 500):
        assert _stream(_cuts(text, n)) == one
    # a promise with its subject AFTER the anchor still goes whole: "tomorrow about the dentist" is the promise itself
    assert hp.rewrite_text("I'll check in tomorrow about the dentist.") == SHADOW_OFFER


@pytest.mark.parametrize("mode", ["shadow", "enforce", "off"])
def test_a_consumer_that_disconnects_after_one_chunk_closes_the_inner_stream_exactly_once(monkeypatch, mode):
    """The wrapper propagates close: the inner stream's own finally (lane log line, breaker close) runs once, never skipped."""
    monkeypatch.setenv(cm.ENV, mode)
    closed = []

    async def inner():
        try:
            for d in ("Sure, here is the ", "plan. I'll check in to", "morrow about it. ", "Bye."):
                yield d
        finally:
            closed.append(1)

    async def go():
        stream = hp.wrap(inner())
        got = await stream.__anext__()                     # the consumer takes ONE chunk ...
        await stream.aclose()                              # ... then disconnects
        return got, list(closed)                           # read NOW: the loop's own teardown would otherwise close a leaked inner later
    got, at_disconnect = asyncio.run(go())
    assert got and at_disconnect == [1] and closed == [1]


def test_a_cancelled_consumer_also_closes_the_inner_stream(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    closed = []

    async def inner():
        try:
            yield "first "
            await asyncio.sleep(30)
            yield "never"
        finally:
            closed.append(1)

    async def go():
        stream = hp.filter_stream(inner())
        await stream.__anext__()
        task = asyncio.ensure_future(stream.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await stream.aclose()
        return list(closed)
    assert asyncio.run(go()) == [1] and closed == [1]


@pytest.mark.parametrize("text", [
    "I'll check back tomorrow at 10:30 about the appointment.",
    "Sure, I'll follow up tomorrow at 9:15 and the quote is ready.",
    "i'll check in tomorrow.", "sure, i'll check in tomorrow about the car.", "i will follow up next week."])
def test_a_clock_time_is_not_a_clause_break_and_a_lowercase_cue_is_caught_streaming(monkeypatch, text):
    monkeypatch.setenv(cm.ENV, "shadow")
    one = hp.rewrite_text(text)
    assert "I can't check in by myself" in one and ":30 about" not in one and ":15" not in one.split("?")[0]
    for n in (1, 2, 5, 500):
        assert _stream(_cuts(text, n)) == one                                     # char by char included: nothing escapes, no stray ":30 about..."
    if "10:30" in text:
        assert one == SHADOW_OFFER


def test_the_veto_lists_are_the_extractors_own():
    import commitments

    guards, negators, conds = hp._rules()
    assert (guards, negators, conds) == commitments.promise_rules() and conds and len(conds) < len(guards)
    assert not hasattr(hp, "_VETO") and not hasattr(hp, "_COND")


def test_an_async_can_arm_picks_the_enforce_wording_in_the_stream_and_the_one_shot(monkeypatch):
    monkeypatch.setenv(cm.ENV, "enforce")
    asked = []

    async def can_arm(before, through):
        asked.append(through)
        return "tomorrow" in through[len(before):]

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
    import write_receipts

    write_receipts.reset()
    t0 = write_receipts.now()
    assert run(bd._honest_promise_text(said, t0, MEMBER, {})).startswith("I can't check in")
    assert run(bd._honest_promise_text(said, t0, MEMBER, {"replay_isolation": True})) == said
    write_receipts.record(MEMBER, "promise", "c1", "commitments.arm")
    assert run(bd._honest_promise_text(said, t0, MEMBER, {})).startswith("I can't check in")    # a "promise" receipt (an earlier reply's recording) backs nothing
    write_receipts.record(MEMBER, "reminder", "r1", "test")
    assert run(bd._honest_promise_text(said, t0, MEMBER, {})) == said              # a reminder made in this turn does (one-shot form)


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

    import erase_watermark as _ew

    store = Store()
    prev = nc.set_store(store)
    prev_backend = _ew._backend
    _ew.set_backend(_ew.MemoryBackend())                               # never the SQL store: a rebuild reads the erase mark (CI hung on a real pool here)
    monkeypatch.setattr(cm, "_now_utc", lambda: NOW)                  # the fixtures' clock: candidates expire relative to it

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
    _ew.set_backend(prev_backend)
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


def _armed_views(ids):
    return (asyncio.run(cm.open_promises(MEMBER)), asyncio.run(cm.still_open(MEMBER, ids, armed=True)),
            asyncio.run(cm.armed_now(MEMBER, "ok", "", "I'll check back tomorrow about the car service.", now=NOW)))


def test_a_promise_the_pull_cannot_deliver_is_neither_listed_nor_called_armed(env, card, monkeypatch):
    """One predicate with the pull path (``proactive.pull``): selector on, pull-not-push on, not expired, surfaced < MAX_SURFACED."""
    _record(env, "enforce", monkeypatch)
    ids = [r["id"] for r in env["db"].rows("SELECT id FROM commitments")]
    listed, still, armed = _armed_views(ids)
    assert len(listed) == 1 and still and armed is True                                  # POSITIVE control: everything on, the promise shows
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "")                                      # the selector flag at its default OFF
    assert _armed_views(ids) == ([], {}, False)
    asyncio.run(nc.rebuild(MEMBER))
    nc.invalidate()
    assert "You said you would" not in _serve()[0]                                        # ... no card promise, no "what's up" wording
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "1")
    monkeypatch.setenv("ZOE_PULL_NOT_PUSH", "off")                                        # pull-not-push killed
    assert _armed_views(ids) == ([], {}, False)
    monkeypatch.delenv("ZOE_PULL_NOT_PUSH")
    assert _armed_views(ids)[2] is True
    from proactive.selector import MAX_SURFACED

    env["db"].conn.execute("UPDATE proactive_candidates SET surfaced_count = ?", (MAX_SURFACED,))     # already raised the maximum number of times
    env["db"].conn.commit()
    assert _armed_views(ids) == ([], {}, False)
    asyncio.run(nc.rebuild(MEMBER))
    nc.invalidate()
    assert "You said you would" not in _serve()[0]


def test_commitments_off_the_card_builds_and_serves_promise_lines_exactly_as_main_did(env, card, monkeypatch):
    """ZOE_COMMITMENTS=off is main: an open promise row (no armed candidate, selector at its default OFF) is built into the card and
    served, as before this PR. shadow lists none; enforce lists armed ones only."""
    monkeypatch.setenv(cm.ENV, "off")
    monkeypatch.setenv("ZOE_PROACTIVE_SELECTOR", "")                       # the default: nothing pullable, yet main listed the row
    env["db"].conn.execute("INSERT INTO commitments (id, user_id, session_id, reply_id, kind, due_at, about, lang, status, created_at) "
                           "VALUES ('old1', ?, 's', 'r', 'remind', '2026-10-11T09:00:00Z', 'the car service', 'en', 'open', '2026-10-10T06:00:00Z')",
                           (MEMBER,))
    env["db"].conn.commit()
    assert [r[0] for r in asyncio.run(cm.open_promises(MEMBER))] == ["old1"]                      # main's read: every open row
    assert asyncio.run(cm.still_open(MEMBER, ["old1"], armed=True)) == {"old1": "the car service"}
    out = asyncio.run(nc.rebuild(MEMBER))
    assert out["status"] == "ok"
    nc.invalidate()
    text, refs, _ = _serve()
    assert "You said you would" in text and "commitments:old1" in refs                           # built AND served, the old way
    monkeypatch.setenv(cm.ENV, "shadow")
    nc.invalidate()
    assert "You said you would" not in _serve()[0]                                                # shadow: the stored line is not served


@pytest.mark.parametrize("text,whole", [
    ("I will check in tomorrow and follow up on Friday.", True),
    ("I'll check in tomorrow and bring the quote then.", True),
])
def test_a_joiner_followed_by_more_promise_is_not_split_off_as_a_sentence(monkeypatch, text, whole):
    monkeypatch.setenv(cm.ENV, "shadow")
    assert hp.rewrite_text(text) == SHADOW_OFFER                                                  # the whole clause is the promise
    for n in (1, 5, 500):
        assert _stream(_cuts(text, n)) == SHADOW_OFFER


def test_a_joiner_followed_by_its_own_subject_still_splits(monkeypatch):
    monkeypatch.setenv(cm.ENV, "shadow")
    for text, kept in (("I will check in tomorrow and your appointment is at 3.", "Your appointment is at 3."),
                       ("I'll check in tomorrow and I will bring the quote.", "I will bring the quote."),
                       ("I'll check in tomorrow but it is already booked.", "It is already booked.")):
        assert hp.rewrite_text(text).endswith(" " + kept) and _stream(_cuts(text, 3)) == hp.rewrite_text(text)


def test_a_muted_armed_check_back_is_not_called_armed(env, card, monkeypatch):
    import restraint

    _record(env, "enforce", monkeypatch)
    sentence = "I'll check back tomorrow about the car service."
    assert asyncio.run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is True
    monkeypatch.setenv("ZOE_RESTRAINT", "enforce")

    async def mutes(_uid):
        return [restraint.Mute(id="m1", stems=frozenset(restraint.stems("service")))]
    monkeypatch.setattr(restraint, "list_mutes", mutes)
    assert asyncio.run(cm.armed_now(MEMBER, "ok", "", sentence, now=NOW)) is False        # "don't mention the service again": the pull would drop it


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


def _rebuild_with_landing(env, card, monkeypatch, landing):
    """An enforce promise recorded and its card rebuild scheduled; ``landing`` runs AFTER the rebuild gathered its lines and BEFORE it writes."""
    real_render = nc.render

    def render(*a, **k):
        landing()
        return real_render(*a, **k)

    monkeypatch.setattr(nc, "render", render)
    return _record(env, "enforce", monkeypatch)


def test_an_erase_landing_mid_rebuild_drops_the_card_write(env, card, monkeypatch):
    import user_erase_gate as erase_gate

    def landing():
        erase_gate._generation[MEMBER] = erase_gate.generation(MEMBER) + 1       # the member's erase bumped the generation

    assert _rebuild_with_landing(env, card, monkeypatch, landing) is True
    assert card.rows == {}                                                       # nothing written after the erase
    erase_gate.reset()


def test_an_erase_landing_during_the_write_undoes_the_card_it_created(env, card, monkeypatch):
    import user_erase_gate as erase_gate

    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    real_write = card.write

    async def write(*a, **k):
        await real_write(*a, **k)
        erase_gate._generation[MEMBER] = erase_gate.generation(MEMBER) + 1       # the member's erase lands as the card is written
    monkeypatch.setattr(card, "write", write)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=erase_gate.generation(MEMBER)))
    assert out["status"] == "erased_since_scheduled" and card.rows == {}          # created by this write, so undone
    erase_gate.reset()


def _forget_lands_as_the_write_lands(card, monkeypatch, name):
    """The exact race: the pre-check has passed, then the forget completes just as the write lands (the card is already stored)."""
    import memory_tombstones

    memory_tombstones.clear_all()
    real_write = card.write

    async def write(*a, **k):
        await real_write(*a, **k)
        if name:
            memory_tombstones.add(MEMBER, name)
    monkeypatch.setattr(card, "write", write)
    return memory_tombstones


@pytest.mark.parametrize("forgets,stays", [("garden", False), ("", True)])
def test_a_forget_landing_with_the_write_leaves_no_forgotten_non_promise_line_stored(env, card, monkeypatch, forgets, stays):
    monkeypatch.setattr(nc, "compose", lambda *a: [("thread", "the garden plans", "r-1")])
    monkeypatch.setenv(cm.ENV, "shadow")
    tomb = _forget_lands_as_the_write_lands(card, monkeypatch, forgets)
    out = asyncio.run(nc.rebuild(MEMBER))
    assert (MEMBER in card.rows) is stays                                                  # no forget: the card stays (the control)
    assert out["status"] == ("ok" if stays else "forgotten_since_gather")
    tomb.clear_all()


@pytest.mark.parametrize("forgets,stays", [("car service", False), ("", True)])
def test_a_forget_landing_with_the_write_leaves_no_forgotten_promise_line_stored(env, card, monkeypatch, forgets, stays):
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    tomb = _forget_lands_as_the_write_lands(card, monkeypatch, forgets)
    out = asyncio.run(nc.rebuild(MEMBER))
    assert (MEMBER in card.rows) is stays
    assert out["status"] == ("ok" if stays else "forgotten_since_gather")
    tomb.clear_all()


@pytest.fixture
def durable_marks():
    import erase_watermark as ew

    be = ew.MemoryBackend()
    prev = ew._backend
    ew.set_backend(be)
    yield ew, be
    ew.set_backend(prev)


def _mark_lands(card, monkeypatch, ew, *, when):
    """ANOTHER process deletes the member: only the durable erase mark moves (the in-process generation never does)."""
    real_write = card.write

    async def write(*a, **k):
        if when == "before_write":
            await ew.record(MEMBER, actor="other-process")
        await real_write(*a, **k)
        if when == "after_write":
            await ew.record(MEMBER, actor="other-process")
    monkeypatch.setattr(card, "write", write)


@pytest.mark.parametrize("when", ["before_write", "after_write"])
def test_a_member_deleted_by_another_process_leaves_no_card(env, card, monkeypatch, durable_marks, when):
    ew, _ = durable_marks
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    _mark_lands(card, monkeypatch, ew, when=when)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=__import__("user_erase_gate").generation(MEMBER)))
    assert card.rows == {} and out["status"] == "erased_since_scheduled"          # (the in-process generation never moved)


def test_no_delete_control_the_rebuild_keeps_its_card(env, card, monkeypatch, durable_marks):
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=__import__("user_erase_gate").generation(MEMBER)))
    assert MEMBER in card.rows and out["status"] == "ok"


def test_an_in_progress_mark_leaves_no_card_whatever_its_age(env, card, monkeypatch, durable_marks):
    """A long delete: its START mark (IN PROGRESS) is an hour old, the source is still present, the rebuild gathers it: no card."""
    import user_erase_gate as eg
    from datetime import timedelta

    ew, be = durable_marks
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    asyncio.run(be.put(MEMBER, ew._iso(ew._now() - timedelta(hours=1)), "other-process"))
    asyncio.run(be.put_state(MEMBER, ew._iso(ew._now() - timedelta(hours=1)), ew.IN_PROGRESS))
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=eg.generation(MEMBER), scheduled_clock=ew._now()))
    assert card.rows == {} and out["status"] == "erased_since_scheduled"


def test_a_done_mark_written_before_the_trigger_keeps_the_card_even_a_minute_old(env, card, monkeypatch, durable_marks):
    """The 10-minute clock guess is gone: a delete that FINISHED before the rebuild was triggered has removed its sources already."""
    import user_erase_gate as eg
    from datetime import timedelta

    ew, be = durable_marks
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    asyncio.run(be.put(MEMBER, ew._iso(ew._now() - timedelta(minutes=1)), "other-process"))      # DONE, 1 minute old
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=eg.generation(MEMBER), scheduled_clock=ew._now()))
    assert MEMBER in card.rows and out["status"] == "ok"


def test_a_mark_with_no_state_reads_as_done(durable_marks):
    ew, be = durable_marks
    asyncio.run(be.put(MEMBER, "2000-01-01T00:00:00.000000Z", ""))                     # a row written before states existed (no state row)
    assert asyncio.run(ew.mark_state(MEMBER))[1] is False
    asyncio.run(ew.record(MEMBER, actor="x", state=ew.IN_PROGRESS))
    assert asyncio.run(ew.mark_state(MEMBER))[1] is True
    asyncio.run(ew.record(MEMBER, actor="x", state=ew.DONE))                              # the END mark: the same row, moved forward, DONE
    assert asyncio.run(ew.mark_state(MEMBER))[1] is False


def test_an_old_done_mark_does_not_block_a_returning_member(env, card, monkeypatch, durable_marks):
    import user_erase_gate as eg
    from datetime import timedelta

    ew, be = durable_marks
    asyncio.run(be.put(MEMBER, ew._iso(ew._now() - timedelta(hours=1)), "other"))     # erased an hour ago: finished, the member is back
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=eg.generation(MEMBER), scheduled_clock=ew._now()))
    assert MEMBER in card.rows and out["status"] == "ok"


def test_an_erase_mark_older_than_the_gather_does_not_block_a_returning_member(env, card, monkeypatch, durable_marks):
    ew, be = durable_marks
    asyncio.run(be.put(MEMBER, "2000-01-01T00:00:00.000000Z", "old"))              # erased long ago, then came back
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=__import__("user_erase_gate").generation(MEMBER)))
    assert MEMBER in card.rows and out["status"] == "ok"


def test_a_hanging_erase_mark_read_fails_closed_instead_of_hanging_the_rebuild(env, card, monkeypatch, durable_marks):
    ew, be = durable_marks

    async def never(uid):
        await asyncio.sleep(3600)
    monkeypatch.setattr(be, "get", never)
    monkeypatch.setattr(nc, "_ERASE_MARK_READ_S", 0.2)
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=__import__("user_erase_gate").generation(MEMBER)))
    assert card.rows == {} and out["status"] == "erased_since_scheduled"


def test_an_unreadable_erase_mark_fails_closed_for_the_card(env, card, monkeypatch, durable_marks):
    ew, be = durable_marks

    async def broken(uid):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(be, "get", broken)
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)
    _record(env, "enforce", monkeypatch)
    out = asyncio.run(nc.rebuild(MEMBER, scheduled_at=__import__("user_erase_gate").generation(MEMBER)))
    assert card.rows == {} and out["status"] == "erased_since_scheduled"


def test_the_now_card_module_takes_no_erase_gate_lock():
    """The member erase runs ``now_card.forget_user`` under the memory lock: a rebuild that waited on the gate could deadlock it."""
    import re
    from pathlib import Path

    src = (Path(nc.__file__)).read_text(encoding="utf-8")
    assert not re.search(r"erase_gate\.(?:erasing|writing)\(", src)


def test_a_forget_landing_mid_rebuild_drops_the_card_write(env, card, monkeypatch):
    import memory_tombstones

    memory_tombstones.clear_all()
    monkeypatch.setattr(nc, "mark_dirty", lambda uid: False)                    # no automatic rebuild: this test runs the one under test
    _record(env, "enforce", monkeypatch)
    real_render = nc.render

    def render(*a, **k):
        memory_tombstones.add(MEMBER, "car service")                              # the forget lands after the lines were gathered
        return real_render(*a, **k)

    monkeypatch.setattr(nc, "render", render)
    out = asyncio.run(nc.rebuild(MEMBER))
    assert out["status"] == "forgotten_since_gather" and card.rows == {}          # refused at WRITE time, by the forget ledger
    memory_tombstones.clear_all()


def test_control_the_same_rebuild_with_no_landing_writes_the_card(env, card, monkeypatch):
    assert _rebuild_with_landing(env, card, monkeypatch, lambda: None) is True
    assert MEMBER in card.rows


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


