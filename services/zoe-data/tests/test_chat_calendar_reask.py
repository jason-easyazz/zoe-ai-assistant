"""Typed chat: "No, Friday" right after a calendar answer reads Friday (a read, never a write).

Live 2026-12-07 (main 745cbec95, demo account, typed chat): "What's on Thursday?" -> "You've got 1 thing on thursday: ..."
(the Tier-0 calendar read), then "No, Friday" -> "I've got Thursday noted, and that's what you told me. ..." - the
hold-the-fact tier took the correction for a dispute of a stored fact. #2813 fixed the same turn on the voice lane (the
Skybridge calendar memo + ``conversation_cues.calendar_reask_day``); the typed lane now keeps the same memo per member and
session (``fast_tiers``) and runs the same Tier-0 read for the day named, ahead of the hold. Pinned here, with controls:

* the re-ask reads Friday's events; nothing is written to the calendar or memory, and the turn is not mined;
* the re-ask words are the lexicon's; "no thanks" and "No, I'm sure it's Friday" are not re-asks;
* another member, another session, a memo past the window, or a turn in between gets nothing from the memo;
* a genuine dispute of a stored fact is still held (hold-the-fact unchanged);
* the voice lane keeps no typed memo (its re-ask is #2813's, unchanged).

Invented ids only; fakes, no DB, no network, no models.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import types
from datetime import date, timedelta
from pathlib import Path

import pytest

import fast_tiers
import hold_the_fact as htf

pytestmark = pytest.mark.ci_safe

UID = "member-test"
SID = "session-test"
MONDAY = date(2026, 6, 8)
THURSDAY, FRIDAY = MONDAY + timedelta(days=3), MONDAY + timedelta(days=4)
OWNER_META = {"status": "approved", "authority_class": "user_stated", "authority": "user_stated"}


def _run(coro):
    return asyncio.run(coro)


def _ref(mem_id, text, meta=None):
    return types.SimpleNamespace(id=mem_id, text=text, metadata=dict(meta if meta is not None else OWNER_META))


class FakeSvc:
    """The memory store hold-the-fact searches; every write is recorded."""

    def __init__(self, rows):
        self.rows = rows
        self.writes = []

    async def search(self, query, *, user_id, limit=10, timeout_s=2.0, history=None, **_kw):
        return list(self.rows)

    async def review(self, mem_id, **kw):
        self.writes.append(("review", mem_id))
        return None

    async def ingest(self, *a, **kw):
        self.writes.append(("ingest", a))
        return None


class FakeDb:
    def __init__(self, w):
        self.w = w

    async def execute(self, sql, *a, **k):
        self.w.db_ops.append(sql)
        raise AssertionError("the calendar read is the stubbed events_in_window; nothing else may touch the database")


@pytest.fixture
def world(monkeypatch):
    import calendar_read
    import database
    import expert_dispatch
    import intent_router
    import memory_service
    import semantic_router
    import skybridge_service
    import time_utils

    w = types.SimpleNamespace(
        hist={}, reads=[], db_ops=[],
        events={(UID, THURSDAY): [("Dentist appointment", "15:00")], (UID, FRIDAY): [("Car service", "08:30")],
                ("member-other", FRIDAY): [("Other member's lunch", "12:00")]},
        svc=FakeSvc([_ref("r1", "User has a dentist appointment on Thursday."),
                     _ref("r2", "User's birthday is on the 3rd of March.")]),
    )

    async def events_in_window(db, user_id, start, end, **_kw):
        w.reads.append((user_id, start, end))
        out, d = [], start
        while d <= end:
            out += [{"title": t, "date": d.isoformat(), "start_time": st, "all_day": False}
                    for t, st in w.events.get((user_id, d), [])]
            d += timedelta(days=1)
        return out

    @contextlib.asynccontextmanager
    async def get_db_ctx(*_a, **_k):
        yield FakeDb(w)

    async def history(sid):
        return list(reversed(w.hist.get(sid, [])))       # newest first, as the SQL returns it

    monkeypatch.setattr(calendar_read, "events_in_window", events_in_window)
    monkeypatch.setattr(database, "get_db_ctx", get_db_ctx)
    monkeypatch.setattr(htf, "_history", history)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: w.svc)
    for mod in (intent_router, time_utils, skybridge_service):
        monkeypatch.setattr(mod, "today_for_zoe_tz", lambda: MONDAY)
    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: True)
    monkeypatch.setattr(semantic_router, "is_enabled", lambda: False)   # past the deterministic tiers nothing answers
    monkeypatch.setattr(fast_tiers, "_WARM", True)
    monkeypatch.setattr(fast_tiers, "_CALENDAR_READS", {}, raising=False)     # raising=False: the same file runs red on main
    monkeypatch.setattr(fast_tiers, "_REASK_REPLIES", {}, raising=False)
    monkeypatch.setenv("ZOE_INTENT_ROUTER_GATE", "0")
    monkeypatch.setenv(htf.ENV, "enforce")                               # the live value
    monkeypatch.delenv("ZOE_CALENDAR_FOLLOWUP_TTL_S", raising=False)
    return w


def _turn(w, text, uid=UID, sid=SID, channel="chat"):
    """One typed turn through ``fast_tiers.resolve``; the session history is what chat.py saves."""
    res = _run(fast_tiers.resolve(text, uid, sid, channel=channel))
    w.hist.setdefault(sid, []).extend([("user", text), ("assistant", res.reply if res is not None else "(the brain answers)")])
    return res


def _thursday_then(w, text, **kw):
    first = _turn(w, "What's on Thursday?")
    assert first is not None and first.tier == "tier0" and "Dentist appointment" in first.reply
    w.reads.clear()
    return _turn(w, text, **kw)


def _reads_friday(w, res, uid=UID):
    assert res is not None and res.tier == "calendar_reask" and res.intent == "calendar_show", res
    assert "friday" in res.reply.lower() and "Car service" in res.reply and "thursday" not in res.reply.lower()
    assert w.reads == [(uid, FRIDAY, FRIDAY)]


def _no_reask(w, res):
    assert res is None or res.tier != "calendar_reask", res
    assert (UID, FRIDAY, FRIDAY) not in w.reads


# -- a. the live turn ---------------------------------------------------------------------------------------------------

def test_no_friday_after_a_thursday_answer_reads_friday_and_writes_nothing(world):
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    assert not htf.is_own_reply(res.reply)                    # not "I've got Thursday noted, and that's what you told me."
    assert world.svc.writes == [] and world.db_ops == []      # no memory write, no calendar write


def test_the_re_ask_turn_is_not_mined_for_memory(world, monkeypatch):
    import memory_digest
    import memory_extractor
    import person_extractor
    import person_extractor_llm
    import routers.chat as chat

    mined = []

    async def fake(*a, **k):
        mined.append(a)
        return []

    for mod, name in ((memory_extractor, "extract_and_ingest"), (memory_digest, "run_turn_digest"),
                      (person_extractor, "process_text"), (person_extractor_llm, "process_text_llm")):
        monkeypatch.setattr(mod, name, fake)
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    assert _run(chat._persist_memory_candidates_impl(UID, SID, "No, Friday", res.reply)) is True and mined == []
    _run(chat._persist_memory_candidates_impl(UID, SID, "I'm going to Hobart on Monday.", "Nice, enjoy Hobart."))
    assert mined                                              # an ordinary turn is mined as ever


# -- b. the recogniser is #2813's -------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["no, Friday", "I meant Friday", "actually Friday", "what about Friday?", "Friday then"])
def test_the_lexicons_re_ask_words_read_friday(world, text):
    _reads_friday(world, _thursday_then(world, text))


@pytest.mark.parametrize("text", ["no thanks", "remind me on Friday"])
def test_words_that_are_not_a_re_ask_are_left_alone(world, text):
    _no_reask(world, _thursday_then(world, text))


def test_a_dispute_that_names_the_day_inside_a_sentence_is_main_s_hold(world):
    """'No, I'm sure it's Friday' is not a re-ask by the lexicon, so it goes where it went on main (the hold)."""
    res = _thursday_then(world, "No, I'm sure it's Friday")
    _no_reask(world, res)
    assert res is not None and res.tier == "hold_the_fact"


# -- c. per member, per session, inside the window, the next turn only ------------------------------------------------

def test_another_member_in_another_session_gets_nothing_from_the_memo(world):
    _turn(world, "What's on Thursday?")
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday", uid="member-other", sid="session-other"))
    assert ("member-other", FRIDAY, FRIDAY) not in world.reads


def test_the_same_member_in_another_session_gets_nothing(world):
    _turn(world, "What's on Thursday?")
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday", sid="session-other"))


def test_another_member_in_the_same_session_gets_nothing(world):
    _turn(world, "What's on Thursday?")
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday", uid="member-other"))
    assert ("member-other", FRIDAY, FRIDAY) not in world.reads


def test_a_memo_past_the_window_is_not_used(world):
    _turn(world, "What's on Thursday?")
    world.reads.clear()
    fast_tiers._CALENDAR_READS[(UID, SID)]["calendar_read"]["ts"] = time.time() - 91     # the window is 90 s
    _no_reask(world, _turn(world, "No, Friday"))


def test_a_turn_in_between_ends_the_memo(world):
    _turn(world, "What's on Thursday?")
    _turn(world, "Tell me a joke")
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday"))


def test_a_re_ask_can_follow_a_re_ask(world):
    _reads_friday(world, _thursday_then(world, "No, Friday"))
    world.reads.clear()
    res = _turn(world, "what about Monday?")
    assert res is not None and res.tier == "calendar_reask" and world.reads == [(UID, MONDAY + timedelta(days=7),
                                                                                 MONDAY + timedelta(days=7))]


# -- d. a genuine dispute of a stored fact is still held -------------------------------------------------------------

def test_a_genuine_birthday_dispute_still_gets_the_hold(world):
    world.hist[SID] = [("user", "When is my birthday?"), ("assistant", "Your birthday is on the 3rd of March.")]
    res = _turn(world, "No, my birthday is the 4th of March")
    assert res is not None and res.tier == "hold_the_fact" and htf.is_own_reply(res.reply)
    assert "that's what you told me" in res.reply and world.svc.writes == []


def test_a_day_dispute_with_no_calendar_answer_before_it_still_gets_the_hold(world):
    """The same words as the live turn, after a stored-fact answer (no calendar read, so no memo): main's hold."""
    world.hist[SID] = [("user", "Which day is my dentist appointment?"),
                       ("assistant", "You have a dentist appointment on Thursday.")]
    res = _turn(world, "No, Friday")
    assert res is not None and res.tier == "hold_the_fact" and htf.is_own_reply(res.reply)
    assert world.reads == [] and fast_tiers._CALENDAR_READS == {}


# -- e. no memo on the voice lane (its re-ask is #2813's), and the chat guard is wired ---------------------------------

def test_the_voice_lane_keeps_no_typed_memo(world):
    first = _turn(world, "What's on Thursday?", channel="voice")
    assert first is not None and first.tier == "tier0"
    assert fast_tiers._CALENDAR_READS == {} and fast_tiers._REASK_REPLIES == {}
    world.reads.clear()
    res = _turn(world, "No, Friday", channel="voice")
    assert res is None or res.tier != "calendar_reask"
    assert fast_tiers._CALENDAR_READS == {}


def _mining_spy(monkeypatch):
    import memory_digest
    import memory_extractor
    import person_extractor
    import person_extractor_llm

    mined = []

    async def fake(*a, **k):
        mined.append(a)
        return []

    for mod, name in ((memory_extractor, "extract_and_ingest"), (memory_digest, "run_turn_digest"),
                      (person_extractor, "process_text"), (person_extractor_llm, "process_text_llm")):
        monkeypatch.setattr(mod, name, fake)
    return mined


def test_the_re_ask_turn_is_not_mined_even_when_the_next_turn_starts_before_persistence_runs(world, monkeypatch):
    """Review on #2840: memory persistence runs as a BACKGROUND task. The mark used to be one slot per member+session, cleared
    at the start of the next turn, so a quick next turn made the late persistence task mine the re-ask reply (event titles into
    the extractors and the digest). The mark is keyed by the reply now. Order here is the real one: the re-ask is answered, the
    NEXT turn reaches the fast path, and only then does the re-ask turn's persistence run.
    On the old code (one slot per session, cleared in ``_take_calendar_read`` when the next turn starts) the last persistence
    call below finds no mark and mines the reply."""
    import routers.chat as chat

    mined = _mining_spy(monkeypatch)
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    _turn(world, "thanks, that's all")                                      # the member's next turn starts first
    assert _run(chat._persist_memory_candidates_impl(UID, SID, "No, Friday", res.reply)) is True and mined == []
    _run(chat._persist_memory_candidates_impl(UID, SID, "thanks, that's all", "You're welcome."))
    assert mined, "an ordinary turn is mined as ever"


def test_the_re_ask_mark_holds_no_words_and_expires(world, monkeypatch):
    """Review on #2840: the mark held the whole calendar reply (event titles) with no time limit. It is a fingerprint of
    (member, session, reply) with a short life: no title is kept anywhere, it is dropped when used, and an expired one is no match."""
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    kept = fast_tiers._REASK_REPLIES
    assert len(kept) == 1
    (key, expiry), = kept.items()
    assert len(key) == 64 and set(key) <= set("0123456789abcdef") and isinstance(expiry, float)
    assert res.reply not in repr(kept) and not any(word in repr(kept) for word in res.reply.split() if len(word) > 3)
    assert not fast_tiers.is_calendar_reask_reply(UID + "-other", SID, res.reply), "another member's turn does not match"
    assert not fast_tiers.is_calendar_reask_reply(UID, SID + "-other", res.reply), "another session does not match"
    assert fast_tiers.is_calendar_reask_reply(UID, SID, res.reply) and kept == {}, "used once, then gone"
    # expiry: a mark older than its life is no match, and the next mark sweeps expired ones out
    import time
    fast_tiers._mark_reask_reply(UID, SID, res.reply)
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + fast_tiers._REASK_REPLY_TTL_S + 1.0)
    assert not fast_tiers.is_calendar_reask_reply(UID, SID, res.reply)
    fast_tiers._mark_reask_reply(UID, SID, "one"); fast_tiers._mark_reask_reply(UID, SID, "two")
    monkeypatch.setattr(time, "monotonic", lambda: real() + 3 * fast_tiers._REASK_REPLY_TTL_S)
    fast_tiers._mark_reask_reply(UID, SID, "three")
    assert len(fast_tiers._REASK_REPLIES) == 1


def test_only_the_chat_profile_turns_the_re_ask_on():
    on = [name for name, prof in fast_tiers.CHANNEL_PROFILES.items() if prof.get("calendar_reask")]
    assert on == ["chat"]
