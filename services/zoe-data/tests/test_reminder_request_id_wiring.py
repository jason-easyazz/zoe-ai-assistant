"""Voice, chat and brain reminder creates send a retry-stable request id (issue #2819; ``ZOE_REMINDER_REQUEST_ID``).

A retry of the SAME request (the panel resends its one ``utt_id``; a chat client resends its ``client_msg_id``; the brain repeats a
tool call in the same turn) lands on one reminder; a DIFFERENT request (part 2 of a split sentence, a second reminder in a brain
turn) gets its own id. The reminder is made by the real ``intent_router`` -> ``reminder_service`` on the table of
``test_reminder_request_id``. Controls: with ``reminder_turn_id`` returning no id, every retry test below makes a second reminder.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

import intent_router
import reminder_turn_id as rti
from intent_router import Intent
from tests.test_reminder_one_job_per_reminder import _ACTOR, _at, world  # noqa: F401
from tests.test_reminder_request_id import rid_world  # noqa: F401

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def door(rid_world, monkeypatch):          # noqa: F811
    """execute_intent's direct reminder path, on the shared sqlite world."""
    @contextlib.asynccontextmanager
    async def _ctx():
        yield rid_world.db

    async def _user(_db, _uid):
        return dict(_ACTOR)
    monkeypatch.setattr("database.get_db_ctx", _ctx)
    monkeypatch.setattr(intent_router, "_load_direct_execution_user", _user)
    monkeypatch.setattr(intent_router, "stamps_now", lambda: None, raising=False)
    rti._TURN_IDENTITY.set(None)
    rti._TURN_PART.set(0)
    yield rid_world
    rti._TURN_IDENTITY.set(None)
    rti._TURN_PART.set(0)


def _slots(title, hours=1.0):
    d, t = _at(hours)
    return {"title": title, "date": d, "time": t}


def _say(title, hours=1.0):
    return asyncio.run(intent_router.execute_intent(Intent("reminder_create", _slots(title, hours)), "user-a"))


def _titles(w):
    return sorted(r[0] for r in w.db.conn.execute("SELECT title FROM reminders WHERE deleted IS NOT 1"))


def _rids(w):
    return sorted((r[0] for r in w.db.conn.execute("SELECT request_id FROM reminders")), key=lambda x: (x is not None, x or ""))


# -- the id itself ------------------------------------------------------------------------------------------------------------

def test_the_id_is_stable_across_retries_and_differs_by_turn_and_part(door):
    rti.bind_turn("voice", "hall", "a" * 32)
    a1 = rti.turn_request_id()
    rti.bind_turn("voice", "hall", "a" * 32)
    assert rti.turn_request_id() == a1                       # the same utterance retried
    rti.bind_turn("voice", "hall", "b" * 32)
    assert rti.turn_request_id() != a1                       # another utterance
    rti.bind_turn("voice", "hall", "a" * 32)
    t = rti.bind_part(1)
    p1 = rti.turn_request_id()
    rti.reset_part(t)
    t = rti.bind_part(2)
    p2 = rti.turn_request_id()
    rti.reset_part(t)
    assert len({a1, p1, p2}) == 3 and all(len(x) <= 128 for x in (a1, p1, p2))


def _count_flag_reads(monkeypatch):
    import typed_env
    reads = []
    real = typed_env.flag
    monkeypatch.setattr(typed_env, "flag", lambda name, *a, **k: reads.append(name) or real(name, *a, **k))
    return reads


def test_no_identity_never_reads_the_flag(door, monkeypatch):
    reads = _count_flag_reads(monkeypatch)
    rti._TURN_IDENTITY.set(None)
    assert rti.turn_request_id() is None and reads == []       # nothing bound: no flag read, no invented id
    rti.bind_turn("voice", "hall", "")                         # an older daemon: no utt_id
    rti.bind_turn("voice", "hall", "short")                    # not a plausible id
    rti.bind_turn("chat", "member-a", "")                      # a chat client without client_msg_id
    assert rti.turn_request_id() is None and reads == []


def test_an_id_with_the_flag_off_reads_it_once_and_makes_no_id(door, monkeypatch):
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    reads = _count_flag_reads(monkeypatch)
    rti.bind_turn("voice", "hall", "a" * 32)
    assert reads == ["ZOE_REMINDER_REQUEST_ID"]
    assert rti.turn_request_id() is None


def test_flag_off_bind_turn_hashes_nothing(door, monkeypatch):
    """Every voice command binds its turn; with the flag off that must cost one flag read and no digest."""
    calls = []
    monkeypatch.setattr(rti, "_digest", lambda *a: calls.append(a) or "rt-x")
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    rti.bind_turn("voice", "hall", "a" * 32)
    assert calls == [] and rti.turn_request_id() is None
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")         # positive control: on, the same bind hashes once
    rti.bind_turn("voice", "hall", "a" * 32)
    assert len(calls) == 1


# -- voice: one utterance retried ---------------------------------------------------------------------------------------------

def test_the_same_voice_utterance_retried_makes_one_reminder(door):
    for _ in range(2):                                         # the reply was lost: the daemon resends the same utt_id
        rti.bind_turn("voice", "hall-panel", "c" * 32)
        _say("call mum")
    assert _titles(door) == ["call mum"] and len(door.jobs) == 1


def test_a_different_utterance_makes_its_own_reminder(door):
    rti.bind_turn("voice", "hall-panel", "c" * 32)
    _say("call mum")
    rti.bind_turn("voice", "hall-panel", "d" * 32)
    _say("call mum")
    assert _titles(door) == ["call mum", "call mum"]


def test_control_without_an_id_a_retry_duplicates(door, monkeypatch):
    monkeypatch.setattr(rti, "turn_request_id", lambda: None)
    _say("call mum")
    _say("call mum")
    assert _titles(door) == ["call mum", "call mum"]


# -- two requests in one utterance ----------------------------------------------------------------------------------------------

def _split_turn(monkeypatch, door, said, utt="e" * 32, lose_reply_after_part=None):
    """The real _two_requests_turn; each part runs as voice_command would: bind the utterance, then create its reminder."""
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_TWO_REQUESTS", "1")
    ran = []

    async def part_command(sub, caller=None, stream=False, db=None):
        rti.bind_turn("voice", sub.get("panel_id"), sub.get("utt_id"))
        n = len(ran) + 1
        ran.append(sub["text"])
        title = sub["text"].split(" about ", 1)[1]
        hours = 2.0 if "5" in sub["text"] else 3.0
        d, t = _at(hours)
        reply = await intent_router.execute_intent(Intent("reminder_create", {"title": title, "date": d, "time": t}), "user-a")
        return {"ok": True, "reply": reply or "done"}

    class _Audio:
        body, media_type = b"RIFF", "audio/wav"

    async def synth(_p, caller=None):
        return _Audio()
    monkeypatch.setattr(vt, "voice_command", part_command)
    monkeypatch.setattr(vt, "synthesize", synth)
    out = asyncio.run(vt._two_requests_turn({"text": said, "panel_id": "hall-panel", "utt_id": utt}, {"source": "device"}, False, None))
    return out, ran


SAID = "remind me at 5 about mum and remind me at 6 about the cat"   # (a reminder after "to ..." is the first task's own words, so two_requests keeps that one turn)


def test_a_split_sentence_makes_two_reminders_with_two_ids(monkeypatch, door):
    out, ran = _split_turn(monkeypatch, door, SAID)
    assert len(ran) == 2, (ran, out)
    assert _titles(door) == ["mum", "the cat"] and len(set(_rids(door))) == 2 and None not in _rids(door)


def test_the_whole_split_retried_still_makes_exactly_two(monkeypatch, door):
    _split_turn(monkeypatch, door, SAID)
    _split_turn(monkeypatch, door, SAID)                       # the whole reply was lost; the same utterance (same utt_id) again
    assert _titles(door) == ["mum", "the cat"]


def test_lost_reply_after_part_one_then_a_retry_makes_part_two_once(monkeypatch, door):
    """Part 1 committed, the reply was lost (part 2 never ran), the utterance is retried: part 1 is not made twice, part 2 once."""
    _split_turn(monkeypatch, door, SAID)                       # run both, then wipe part 2's row = "it never ran"
    door.db.conn.execute("DELETE FROM reminders WHERE title = 'the cat'")
    door.jobs.clear()
    door.db.conn.commit()
    _split_turn(monkeypatch, door, SAID)
    assert _titles(door) == ["mum", "the cat"], _titles(door)


def test_control_without_an_id_the_split_retry_duplicates_part_one(monkeypatch, door):
    monkeypatch.setattr(rti, "turn_request_id", lambda: None)
    _split_turn(monkeypatch, door, SAID)
    _split_turn(monkeypatch, door, SAID)
    assert _titles(door).count("mum") == 2


# -- voice_command binds the utterance from the payload -------------------------------------------------------------------------

def test_voice_command_binds_the_utt_id_before_the_split(monkeypatch):
    import routers.voice_tts as vt

    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "1")       # the bind only names a turn while the flag is on
    seen = []

    async def spy(*_a, **_k):
        seen.append(rti._TURN_IDENTITY.get())
        return {"ok": True}
    monkeypatch.setattr(vt, "_two_requests_turn", spy)
    asyncio.run(vt.voice_command({"text": "hello", "panel_id": "hall", "utt_id": "f" * 32}, caller={"source": "device"}, stream=False, db=None))
    asyncio.run(vt.voice_command({"text": "hello", "panel_id": "hall"}, caller={"source": "device"}, stream=False, db=None))
    assert seen[0] and seen[1] is None                         # no utt_id (an older daemon) clears it: never a stale id


def test_both_turn_routes_forward_the_utt_id():
    import inspect
    import routers.voice_tts as vt
    src = inspect.getsource(vt)
    assert src.count('command_payload["utt_id"] = payload["utt_id"]') == 2


# -- chat -----------------------------------------------------------------------------------------------------------------------

def test_a_chat_message_retried_with_its_client_msg_id_makes_one_reminder(door):
    import routers.chat as chat
    for _ in range(2):
        chat._bind_reminder_turn("user-a", "web_1234", "m" * 16)
        _say("water the plants")
    assert _titles(door) == ["water the plants"]
    chat._bind_reminder_turn("user-a", "web_1234", None)       # no client_msg_id: main's create
    _say("water the plants")
    assert _titles(door) == ["water the plants", "water the plants"]


def test_the_chat_stream_route_binds_the_client_msg_id(door, monkeypatch):
    """Through the real stream generator: the turn is bound from client_msg_id before anything else runs."""
    import routers.chat as chat
    seen = []

    class _Stop(Exception):
        pass

    async def stop(*_a, **_k):
        seen.append(rti._TURN_IDENTITY.get())
        raise _Stop
    monkeypatch.setattr(chat, "_ensure_user_and_chat_session", stop)

    async def drive(cmid):
        gen = chat.chat_stream_generator("remind me to water the plants", "web_1234", {"user_id": "user-a"}, client_msg_id=cmid)
        try:
            async for _ in gen:
                pass
        except _Stop:
            pass
    asyncio.run(drive("m" * 16))
    asyncio.run(drive(None))
    assert seen[0] and seen[1] is None


def test_the_chat_non_stream_route_binds_the_client_msg_id():
    """The non-stream handler passes the body's client_msg_id to the bind (one call, inside the request)."""
    import ast
    import inspect
    import routers.chat as chat
    tree = ast.parse(inspect.getsource(chat.chat).lstrip())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_bind_reminder_turn"]
    assert len(calls) == 1 and isinstance(calls[0].args[2], ast.Name) and calls[0].args[2].id == "_client_msg_id"


# -- brain tool path ------------------------------------------------------------------------------------------------------------

def _dispatch(door, slots, turn="spec-turn-0001"):
    from fastapi import HTTPException  # noqa: F401
    import routers.system as sysr

    async def hold(_tid, _intent):
        return None
    sysr_vs = __import__("voice_speculation")
    return asyncio.run(_dispatch_async(sysr, slots, turn)), sysr_vs


async def _dispatch_async(sysr, slots, turn):
    body = sysr._IntentDispatchBody(user_id="user-a", intent="reminder_create", slots=slots, speculative_turn_id=turn)
    return await sysr.intent_dispatch(body, None)


@pytest.fixture
def dispatch_door(door, monkeypatch):
    import voice_speculation

    async def hold(_tid, _intent):
        return None
    monkeypatch.setattr(voice_speculation, "hold_speculative_dispatch", hold)
    import write_intent_gate
    monkeypatch.setattr(write_intent_gate, "check", lambda *a, **k: None)
    return door


def test_a_retried_brain_tool_call_makes_one_reminder_and_a_different_one_another(dispatch_door):
    w = dispatch_door
    a = _slots("take the bins out")
    out1, _ = _dispatch(w, dict(a))
    out2, _ = _dispatch(w, dict(a))                            # the tool call repeated: same turn, same arguments
    assert out1["ok"] and out2["ok"] and _titles(w) == ["take the bins out"]
    _dispatch(w, _slots("feed the cat", 2.0))                  # a second deliberate reminder in the same turn
    assert _titles(w) == ["feed the cat", "take the bins out"]
    _dispatch(w, dict(a), turn="spec-turn-0002")               # the same words in another turn are another request
    assert _titles(w).count("take the bins out") == 2


def test_a_dispatch_without_a_turn_id_or_with_the_flag_off_sends_no_id(dispatch_door, monkeypatch):
    w = dispatch_door
    _dispatch(w, _slots("one"), turn="")
    _dispatch(w, _slots("one"), turn="")
    assert _titles(w) == ["one", "one"] and set(_rids(w)) == {None}
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    _dispatch(w, _slots("two"))
    _dispatch(w, _slots("two"))
    assert _titles(w).count("two") == 2


def test_control_dispatch_without_the_id_duplicates(dispatch_door, monkeypatch):
    monkeypatch.setattr(rti, "dispatch_request_id", lambda *a, **k: None)
    a = _slots("take the bins out")
    _dispatch(dispatch_door, dict(a))
    _dispatch(dispatch_door, dict(a))
    assert _titles(dispatch_door) == ["take the bins out", "take the bins out"]


# -- flag off is main ------------------------------------------------------------------------------------------------------------

def test_flag_off_the_create_is_main_whatever_the_turn(door, monkeypatch):
    monkeypatch.setenv("ZOE_REMINDER_REQUEST_ID", "0")
    seen = []
    import reminder_service as svc
    real = svc.create_reminder_record

    async def spy(payload, **k):
        seen.append(payload.request_id)
        return await real(payload, **k)
    monkeypatch.setattr(svc, "create_reminder_record", spy)
    rti.bind_turn("voice", "hall", "a" * 32)
    _say("call mum")
    _say("call mum")
    assert seen == [None, None] and _titles(door) == ["call mum", "call mum"] and set(_rids(door)) == {None}
