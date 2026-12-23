"""Every live path hands its conversation readers and writers a VERIFIED handle: driven end to end with a bare id made fatal.

``conversation_handle.ON_BARE`` is set to RAISE (a ``BaseException``, so an accessor's own ``except Exception`` cannot swallow
it): any guarded reader or writer that meets a bare conversation id on the driven path fails the test, naming itself. Each lane
runs the REAL route / lane and the real persistence over the SQLite chat database of ``test_chat_owner_scope``; only the brain,
speech and Skybridge edges are stubbed. Lanes: typed chat (stream and non-stream), the append route, the voice turn (a verified
member's own conversation, a guest, an unrecognised voice at a panel with a member signed in), the A2A stream, the struggle
worker draining its queue, and the post-turn digest's question lookup. Each lane also asserts the guarded writer really ran (the
turn was saved), so a pass is not an untouched path. Invented users and words only.

Negative control (in-file): the same guard set to raise does fire on a bare id handed to a reader directly.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import conversation_handle
from test_chat_owner_scope import (  # noqa: F401  (fixtures by name: db, turns, _auth)
    A, MEMBER_A, _add_rows, _auth, _client, _voice_world, chat_router, db, turns,
)
from test_chat_run_state_retired import _local_brain_turn

pytestmark = pytest.mark.ci_safe


class BareConversation(BaseException):
    pass


@pytest.fixture(autouse=True)
def bare_is_fatal(monkeypatch):
    seen = []

    def _raise(where):
        seen.append(where)
        raise BareConversation(where or "a guarded conversation accessor")

    monkeypatch.setattr(conversation_handle, "ON_BARE", _raise)
    yield seen
    assert seen == [], f"a bare conversation id reached a guarded accessor on a live path: {seen}"


def _saved(db, sid):
    return [m["content"] for m in db.messages(sid)]


def test_control_the_fatal_guard_fires_on_a_bare_id(bare_is_fatal):
    from routers import voice_tts

    with pytest.raises(BareConversation):
        asyncio.run(voice_tts._load_voice_history("web_ada00001"))
    bare_is_fatal.clear()


def test_typed_chat_stream(db, monkeypatch):
    _local_brain_turn(monkeypatch)
    r = _client().post("/api/chat/", json={"message": "invented typed question", "session_id": "web_ada00001"}, headers=MEMBER_A)
    assert r.status_code == 200 and "RUN_FINISHED" in r.text
    assert "invented typed question" in _saved(db, "web_ada00001") and "Hello world" in _saved(db, "web_ada00001")


def test_typed_chat_non_stream(db, monkeypatch):
    _local_brain_turn(monkeypatch)

    async def oneshot(*_a, **_k):
        return "Hello once."

    monkeypatch.setattr(chat_router, "_brain_oneshot", oneshot)
    r = _client().post("/api/chat/?stream=false", json={"message": "invented one-shot question", "session_id": "web_ada00001"},
                       headers=MEMBER_A)
    assert r.status_code == 200, r.text
    assert "invented one-shot question" in _saved(db, "web_ada00001")


def test_the_append_route(db):
    r = _client().post("/api/chat/sessions/web_ada00001/messages/", json={"role": "user", "content": "invented appended line"},
                       headers=MEMBER_A)
    assert r.json()["status"] == "ok" and "invented appended line" in _saved(db, "web_ada00001")


def test_the_a2a_stream(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import auth
    from routers import system

    _local_brain_turn(monkeypatch)
    app = FastAPI()
    app.include_router(system._agent_card_router)
    app.dependency_overrides[auth.get_a2a_caller] = lambda: {"user_id": A, "role": "user", "username": A}
    r = TestClient(app).post("/api/agent/tasks/stream", json={"task": "invented agent task", "session_id": "web_ada00001"})
    assert r.status_code == 200 and "RUN_FINISHED" in r.text
    assert "invented agent task" in _saved(db, "web_ada00001")


@pytest.mark.parametrize("who", ["verified-member", "guest", "pin-window"])
def test_the_voice_turn(db, monkeypatch, who):
    from test_voice_identity_freshness import ALICE, _ts

    _add_rows(db, "web_alice001", ALICE, ["invented earlier words"])
    tvs, seen, carried = _voice_world(db, monkeypatch)
    kw = {"session_id": "web_alice001"}
    if who == "verified-member":
        kw.update(voice_user_id=ALICE, voice_score=0.99)
    if who == "pin-window":
        _voice_world.store.session = {"user_id": ALICE, "last_seen_at": _ts(0)}
    asyncio.run(tvs._turn(seen, f"invented {who} question", **kw))
    (conv,) = carried
    assert isinstance(conv, conversation_handle.ConversationHandle)
    saved = [m["content"] for sid in ("web_alice001", str(conv)) for m in db.messages(sid)]
    if who == "guest":
        assert f"invented {who} question" not in saved          # an unidentified voice's words are not stored (as before)
    else:
        assert f"invented {who} question" in saved              # the guarded writer really ran


def test_the_struggle_worker_drains_with_the_turns_handle(db, monkeypatch):
    import struggle_detector as sd

    monkeypatch.setattr(sd, "outcomes_on", lambda: True, raising=False)
    handle = conversation_handle.verified("web_ada00001", A, "owner")
    db.con.execute("INSERT INTO chat_messages (id, session_id, role, content) VALUES ('m-r1', 'web_ada00001', 'assistant', 'Lyon.')")
    db.con.commit()
    item = (0.0, "chat", "invented question", "Lyon.", A, sd._queued_session(handle), "", False, "household")
    turn = sd.build_turn(item)
    assert isinstance(turn.session_id, conversation_handle.ConversationHandle)      # the queue kept the handle
    assert asyncio.run(sd._message_id_for(turn)) == "m-r1"


def test_the_post_turn_digest_reads_the_question_through_the_handle(db, monkeypatch):
    import memory_digest

    db.con.execute("INSERT INTO chat_messages (id, session_id, role, content, created_at) VALUES "
                   "('m-q', 'web_ada00001', 'assistant', 'Where do you live now?', '2026-12-22 00:00:00'),"
                   " ('m-u', 'web_ada00001', 'user', 'Perth now', '2026-12-22 00:00:05')")
    db.con.commit()
    handle = conversation_handle.verified("web_ada00001", A, "owner")
    sql_seen = []
    real = db.execute

    async def spy(sql, params=()):
        sql_seen.append(sql)
        return await real(sql.replace("::timestamptz", ""), params)

    monkeypatch.setattr(db, "execute", spy)
    asyncio.run(memory_digest.prev_assistant_question(A, handle, "Perth now"))
    assert any("FROM chat_messages" in q for q in sql_seen)                        # the read really ran through the handle
