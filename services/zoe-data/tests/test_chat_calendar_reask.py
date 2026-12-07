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
OTHER = "member-other"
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
    monkeypatch.setattr(fast_tiers, "_FORGETS", {}, raising=False)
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
    import routers.chat as chat

    mined = _mining_spy(monkeypatch)
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    assert res.tier == "calendar_reask"
    assert _run(chat._persist_memory_candidates_impl(UID, SID, "No, Friday", res.reply, calendar_reask=True)) is True and mined == []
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
    entry = fast_tiers._CALENDAR_READS[UID][SID]
    entry["ctx"]["calendar_read"]["ts"] = time.time() - 91        # the memo's own stamp (the recogniser's 90 s window) ...
    # ... while this module's sweep still sees it as fresh: the recogniser's window is what refuses it here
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
    assert fast_tiers._CALENDAR_READS == {}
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


def _scheduled(chat, monkeypatch):
    """Capture what the chat route SCHEDULES for memory persistence (the real ``_persist_memory_candidates`` call at each
    fast-path site), without running it: each entry is the (args, kwargs) a turn handed over."""
    calls = []

    def fake(*a, **k):
        calls.append((a, k))

        async def _noop():
            return None
        return _noop()
    monkeypatch.setattr(chat, "_persist_memory_candidates", fake)
    return calls


def test_two_identical_re_ask_replies_with_persistence_pending_are_both_left_unmined_in_any_order(world, monkeypatch):
    """Review on #2840 (round 2): the mark was looked up by (member, session, reply), so two re-asks in one session with the SAME
    reply ("No, Friday" then "Friday then") shared one mark and the second persistence task mined its turn; a mark could also
    expire or be evicted before a late task ran. Nothing is looked up any more: the turn itself hands ``calendar_reask=True`` to
    its persistence task when it schedules it. Here both tasks are pending, a third turn starts, and they run in BOTH orders,
    late: neither is mined, and an ordinary turn in between still is."""
    import routers.chat as chat

    mined = _mining_spy(monkeypatch)
    first = _thursday_then(world, "No, Friday")
    second = _turn(world, "Friday then")
    assert first.tier == second.tier == "calendar_reask" and first.reply == second.reply, (first.reply, second.reply)
    _turn(world, "thanks, that's all")                                      # a later turn starts before either task runs
    for order in ((second, first), (first, second)):
        for res, said in zip(order, ("x", "y")):
            assert _run(chat._persist_memory_candidates_impl(UID, SID, said, res.reply, calendar_reask=True)) is True
        assert mined == []
    # the SAME reply text from a turn that was NOT a re-ask (a plain "What's on Friday?") is judged on its own: no shared state
    _run(chat._persist_memory_candidates_impl(UID, SID, "I'm going to Hobart on Monday.", first.reply))
    assert mined, "nothing remembers 'this reply text was a re-ask': only the turn that scheduled it says so"


def test_fast_tiers_keeps_no_copy_of_a_re_ask_reply(world):
    """Review on #2840: the reply (event titles) was kept in a module-level mark. There is no mark at all now."""
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)
    assert not hasattr(fast_tiers, "_REASK_REPLIES") and not hasattr(fast_tiers, "is_calendar_reask_reply")
    held = repr({k: v for k, v in vars(fast_tiers).items() if isinstance(v, (dict, list, set, tuple)) and k.startswith("_")})
    assert res.reply not in held


def test_both_chat_fast_path_sites_hand_the_re_ask_bit_to_the_persistence_task_they_schedule():
    """The bit is decided where the turn schedules its task (the streamed and the plain chat route), from the fast path's own
    tier. Both sites must pass it, or one route would mine re-ask turns."""
    import ast
    import routers.chat as chat

    tree = ast.parse(Path(chat.__file__).read_text())
    sites = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_persist_memory_candidates"
             and any(isinstance(a, ast.Name) and a.id == "_fp_reply" for a in n.args)]
    assert len(sites) == 2, len(sites)
    for call in sites:
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        assert kw.get("calendar_reask") == "getattr(_fp_res, 'tier', '') == 'calendar_reask'", kw


def test_only_the_chat_profile_turns_the_re_ask_on():
    on = [name for name, prof in fast_tiers.CHANNEL_PROFILES.items() if prof.get("calendar_reask")]
    assert on == ["chat"]


def test_with_the_expert_switch_off_a_memo_left_from_before_answers_nothing(world, monkeypatch):
    """Review on #2840 (round 3): the re-ask ran ahead of the resolver's own ZOE_EXPERT_ENABLED check, so a memo left from a
    read made while the switch was on still produced a fast calendar reply after it was switched off - a live change with the
    flag off. The re-ask sits behind the same switch: memo present, switch off = no calendar read and no re-ask reply.
    Control in-test: the same memo with the switch on reads Friday."""
    import expert_dispatch

    first = _turn(world, "What's on Thursday?")
    assert first is not None and first.tier == "tier0"
    assert fast_tiers._CALENDAR_READS, "precondition: the read left a memo"
    world.reads.clear()
    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: False)          # switched off between the two turns
    res = _turn(world, "No, Friday")
    _no_reask(world, res)
    assert world.reads == [], "no calendar read of any kind with the switch off"
    # control: switch on again, same sequence -> Friday is read
    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: True)
    res = _thursday_then(world, "No, Friday")
    _reads_friday(world, res)


# ---- the memo and forgetting (review on #2840, round 4) ---------------------------------------------------------------

def test_forgetting_a_member_leaves_no_memo_of_theirs(world):
    """The forget hook that clears the other per-turn caches (forget_redact.clear_turn_caches: the entity forget and the
    whole-member delete both call it) drops the member's whole map; another member's memo stays."""
    import forget_redact

    _turn(world, "What's on Thursday?")
    _turn(world, "What's on Thursday?", uid=OTHER, sid="session-two")
    assert UID in fast_tiers._CALENDAR_READS and OTHER in fast_tiers._CALENDAR_READS
    assert forget_redact.clear_turn_caches(UID) >= 1
    assert UID not in fast_tiers._CALENDAR_READS and OTHER in fast_tiers._CALENDAR_READS
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday"))                      # nothing of theirs is left to re-ask from


def test_the_memo_is_in_the_forget_inventory():
    import forget_reach

    store = next(st for st in forget_reach.STORES if st.key == "calendar_read_memo")
    assert store.member == "forget_redact.clear_turn_caches" and store.entity == "forget_redact.clear_turn_caches"
    assert "_CALENDAR_READS" in store.markers


def test_an_erase_during_the_calendar_read_means_no_memo_is_installed(world, monkeypatch):
    """The memo carries the member's erase generation from BEFORE its read began. A whole-member erase that runs while the
    read is in flight bumps the generation: the read still answers, but nothing is kept. Control: with no erase the memo is kept."""
    import intent_router
    import user_erase_gate

    monkeypatch.setattr(user_erase_gate, "_generation", {})            # this test's bumps never leak into another test
    real = intent_router.execute_intent

    async def erase_mid_read(intent, user_id, *a, **k):
        reply = await real(intent, user_id, *a, **k)
        user_erase_gate._generation[user_id] = user_erase_gate.generation(user_id) + 1      # what ``erasing(bump=True)`` does
        return reply
    monkeypatch.setattr(intent_router, "execute_intent", erase_mid_read)
    first = _turn(world, "What's on Thursday?")
    assert first is not None and first.tier == "tier0"
    assert UID not in fast_tiers._CALENDAR_READS, "a read that an erase overtook must leave no memo"
    monkeypatch.setattr(intent_router, "execute_intent", real)
    _turn(world, "What's on Thursday?")
    assert UID in fast_tiers._CALENDAR_READS                           # control: no erase, the memo is kept
    # and a memo from BEFORE an erase is never used afterwards
    user_erase_gate._generation[UID] = user_erase_gate.generation(UID) + 1
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday"))
    assert UID not in fast_tiers._CALENDAR_READS


def test_an_expired_memo_is_gone_after_the_next_unrelated_access(world, monkeypatch):
    """An entry must not sit in memory until ITS member's next turn: every expired entry, of every member, is swept on each
    write and each read. Here member one's memo expires and member two's unrelated turn removes it."""
    _turn(world, "What's on Thursday?")
    assert UID in fast_tiers._CALENDAR_READS
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + fast_tiers._memo_ttl_s() + 1.0)
    _turn(world, "Tell me a joke", uid=OTHER, sid="session-two")       # somebody else's unrelated turn
    assert UID not in fast_tiers._CALENDAR_READS and fast_tiers._CALENDAR_READS == {}


def test_with_the_expert_switch_off_a_chat_turn_touches_nothing_of_the_memo(world, monkeypatch):
    """Review on #2840 (round 5): with ZOE_EXPERT_ENABLED off a chat turn still read the window setting and swept the memo
    store on the event loop. Off must cost one flag read and nothing more: the sweep, the window read, the erase-generation
    read and the memo store are all rigged to record any touch.
    Control in-test: with the switch on, the same turn does sweep (so the rig can see it)."""
    import expert_dispatch

    swept = []
    monkeypatch.setattr(fast_tiers, "_sweep_calendar_reads", lambda *a, **k: swept.append(1))
    _turn(world, "Tell me a joke")
    assert swept, "control: with the switch on a chat turn sweeps"

    # Every rig RECORDS (it does not raise: _take_calendar_read catches exceptions, so a raising rig would be swallowed and
    # the test would pass on the old order - which is exactly what happened to this test's first version).
    touched = []

    class _Watched(dict):
        def _note(name):
            def f(self, *a, **k):
                touched.append("memo store." + name)
                return getattr(dict, name)(self, *a, **k)
            return f
        get, pop, setdefault = _note("get"), _note("pop"), _note("setdefault")
        __getitem__, __setitem__, __iter__ = _note("__getitem__"), _note("__setitem__"), _note("__iter__")

    def rig(name, result=None):
        def f(*a, **k):
            touched.append(name)
            return result
        return f
    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: False)
    monkeypatch.setattr(fast_tiers, "_sweep_calendar_reads", rig("the sweep"))
    monkeypatch.setattr(fast_tiers, "_memo_ttl_s", rig("the window read", 90.0))
    monkeypatch.setattr(fast_tiers, "_erase_gen", rig("the erase-generation read", (0, 0)))
    monkeypatch.setattr(fast_tiers, "_erased_since", rig("the erase check", False))
    monkeypatch.setattr(fast_tiers, "_CALENDAR_READS", _Watched())
    assert fast_tiers._take_calendar_read(UID, SID, {"channel": "chat"}) is None
    assert touched == [], touched
    res = _turn(world, "No, Friday")
    _no_reask(world, res)
    assert touched == [], touched


# ---- the ENTITY forget (review on #2840, round 7): the real entry point, redaction on and off, and the in-flight race -------

async def _no_rows(user_id, name):
    return 0, 0


@pytest.mark.parametrize("redact", ["1", "0"])
def test_the_entity_forget_drops_the_memo_whether_transcript_redaction_is_on_or_off(world, monkeypatch, redact):
    """``forget_redact.on_forget`` is what the entity forget calls (intent_router). With ZOE_FORGET_REDACT off it returns before
    the other per-turn caches are cleared (main's behaviour, unchanged) - but this memo is a cache drop, not a redaction, and
    goes either way. Another member's memo stays."""
    import forget_redact

    monkeypatch.setenv("ZOE_FORGET_REDACT", redact)
    monkeypatch.setattr(forget_redact, "redact_transcripts", _no_rows)
    _turn(world, "What's on Thursday?")
    _turn(world, "What's on Thursday?", uid=OTHER, sid="session-two")
    assert UID in fast_tiers._CALENDAR_READS
    _run(forget_redact.on_forget(UID, "Thursday"))
    assert UID not in fast_tiers._CALENDAR_READS and OTHER in fast_tiers._CALENDAR_READS
    world.reads.clear()
    _no_reask(world, _turn(world, "No, Friday"))


@pytest.mark.parametrize("redact", ["1", "0"])
def test_an_entity_forget_during_the_calendar_read_means_no_memo_is_installed(world, monkeypatch, redact):
    """The race: a calendar read starts, the ENTITY forget runs to completion while it is in flight, the read finishes. An
    entity forget does not advance the erase gate's generation, so the memo carries this module's own forget count too
    (bumped by the forget hook every forget path reaches): the late read installs nothing.
    Control in-test: the same read with no forget in between leaves its memo."""
    import forget_redact
    import intent_router

    monkeypatch.setenv("ZOE_FORGET_REDACT", redact)
    monkeypatch.setattr(forget_redact, "redact_transcripts", _no_rows)
    real = intent_router.execute_intent

    async def forget_mid_read(intent, user_id, *a, **k):
        reply = await real(intent, user_id, *a, **k)
        await forget_redact.on_forget(user_id, "Thursday")            # the real entity-forget hook, start to finish
        return reply
    monkeypatch.setattr(intent_router, "execute_intent", forget_mid_read)
    first = _turn(world, "What's on Thursday?")
    assert first is not None and first.tier == "tier0"
    assert UID not in fast_tiers._CALENDAR_READS, "a read the entity forget overtook must leave no memo"
    monkeypatch.setattr(intent_router, "execute_intent", real)
    _turn(world, "What's on Thursday?")
    assert UID in fast_tiers._CALENDAR_READS                           # control: no forget in between, the memo is kept


def test_with_redaction_off_the_entity_forget_leaves_the_other_turn_caches_as_main_does(monkeypatch):
    """Only THIS memo is cleared on the redaction-off path: ``clear_turn_caches`` (the exact-words mark, the retirement notes,
    the voice bridge, the reminder-just-set note) is still not called there, exactly as on main."""
    import forget_redact

    monkeypatch.setenv("ZOE_FORGET_REDACT", "0")
    called = []
    monkeypatch.setattr(forget_redact, "clear_turn_caches", lambda uid: called.append(uid) or 0)
    assert _run(forget_redact.on_forget(UID, "Thursday")) == (0, 0) and called == []
