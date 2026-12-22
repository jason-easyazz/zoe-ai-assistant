"""Every conversation route identifies the caller the same way, and a conversation is reachable only by its owner.

The rule, by caller class:

* a signed-in account (a member, a child profile, the trusted internal caller acting for a named user): lists, reads, carries on
  and deletes exactly its OWN conversations, and nothing else - the same as before for a member;
* a caller WITHOUT an account (the panel's guest sign-in, a device token, no credentials at all): lists nothing, reads / adds to /
  deletes nothing, and carries on ONLY the conversation its current sitting is in - the sitting is the credential the server
  issued to that client, so a conversation id replayed from another client, or guessed, is refused;
* only the server records who wrote a row: an author id a client puts in a saved row is dropped, and the memory passes take a
  conversation's owner from the server-recorded owner and skip conversations of callers without an account.

Real HTTP through ``routers.chat.router`` with the REAL ``auth.resolve_chat_caller`` (only zoe-auth's session validation is
faked), the REAL conversation SQL over SQLite, and the REAL ownership expression. The brain turn itself is replaced at its far
edge (``locked_chat_stream``): what is asserted is which conversation a turn was allowed to enter. Every user, id and word is
invented.

Negative controls (run by hand when written): the refusal cases were run against an export of main (all red there; every
control case green there), and with ``resolve_chat_caller``'s accountless marking removed (the refusals go red again).
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import auth  # noqa: E402
import db_pool  # noqa: E402
import routers.chat as chat_router  # noqa: E402
import routers.panel_auth as panel_auth  # noqa: E402
import user_filters  # noqa: E402

pytestmark = pytest.mark.ci_safe

A, B, KID = "member-ada", "member-bo", "kid-cy"
SID_A, SID_B, SID_KID = "sid-ada-7f3e", "sid-bo-91c2", "sid-cy-44d0"
SID_FA = "sid-household-admin-2d9b"          # a real signed-in account whose id is the header-less promotion's DEFAULT_USER_ID
OUTAGE_SID = "sid-during-auth-outage-6e0f"
SITTING_1, SITTING_2 = "sid-guest-sitting-one-5be1", "sid-guest-sitting-two-0c7a"
TOKEN = "tok-internal-test"
NAMED = "test_owner_0a1b2c"          # the trusted internal caller acts for this invented id
PANEL_TOKEN = "tok-hall-panel-test"

MEMBER_A = {"X-Session-ID": SID_A}
MEMBER_B = {"X-Session-ID": SID_B}
CHILD = {"X-Session-ID": SID_KID}
GUEST_1 = {"X-Session-ID": SITTING_1}
GUEST_2 = {"X-Session-ID": SITTING_2}
NOBODY: dict = {}
PANEL = {"X-Device-Token": PANEL_TOKEN}
INTERNAL = {"X-Internal-Token": TOKEN, "X-Zoe-User-Id": NAMED}

ACCOUNTLESS = {"guest-sitting-1": GUEST_1, "guest-sitting-2": GUEST_2, "no-credentials": NOBODY, "panel-token": PANEL}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(sep=" ")


class _Cur:
    def __init__(self, cur):
        self._rows = cur.fetchall() if cur.description else []

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)


class Db:
    """The AsyncpgCompat surface the chat routes use, over synchronous SQLite (``NOW()::text`` is the one Postgres-only bit)."""

    def __init__(self, path):
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.create_function("NOW", 0, _now)
        self.con.executescript(
            """
            CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT);
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT 'New Chat',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                metadata TEXT);
            CREATE TABLE chat_messages (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
                metadata TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE panel_user_bindings (panel_id TEXT, user_id TEXT, binding_type TEXT);
            INSERT INTO users (id, name, role) VALUES ('member-ada', 'Ada', 'member'), ('member-bo', 'Bo', 'member'),
                ('kid-cy', 'Cy', 'member'), ('guest', 'guest', 'member'), ('family-admin', 'Household', 'admin');
            INSERT INTO chat_sessions (id, user_id, title) VALUES ('web_ada00001', 'member-ada', 'Ada plans'),
                ('web_bo000001', 'member-bo', 'Bo plans'), ('web_cy000001', 'kid-cy', 'Cy plans'),
                ('ask_legacy01', 'guest', 'Old unsigned chat'), ('web_fa000001', 'family-admin', 'Household plans');
            INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES
                ('m-a1', 'web_ada00001', 'user', 'invented words of ada', NULL),
                ('m-b1', 'web_bo000001', 'user', 'invented words of bo', NULL),
                ('m-c1', 'web_cy000001', 'user', 'invented words of cy', NULL),
                ('m-g1', 'ask_legacy01', 'user', 'invented unsigned words', '{"user_id": "member-ada"}'),
                ('m-g2', 'ask_legacy01', 'assistant', 'invented reply', NULL);
            """
        )
        self.con.commit()

    async def execute(self, sql, params=()):
        return _Cur(self.con.execute(sql.replace("NOW()::text", "NOW()"), tuple(params or ())))

    async def execute_fetchall(self, sql, params=()):
        return await (await self.execute(sql, params)).fetchall()

    async def commit(self):
        self.con.commit()

    def sessions(self, owner=None):
        sql, args = "SELECT id FROM chat_sessions", ()
        if owner is not None:
            sql, args = sql + " WHERE user_id = ?", (owner,)
        return sorted(r[0] for r in self.con.execute(sql, args))

    def messages(self, session_id):
        return [dict(r) for r in self.con.execute(
            "SELECT id, role, content, metadata FROM chat_messages WHERE session_id = ? ORDER BY id", (session_id,))]

    def snapshot(self):
        return (self.con.execute("SELECT * FROM chat_sessions ORDER BY id").fetchall(),
                self.con.execute("SELECT * FROM chat_messages ORDER BY id").fetchall())

    def age(self, session_id, minutes):
        when = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(sep=" ")
        self.con.execute("UPDATE chat_sessions SET updated_at = ? WHERE id = ?", (when, session_id))
        self.con.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = Db(tmp_path / "chat.db")

    @asynccontextmanager
    async def _ctx():
        yield d

    async def _gen():
        yield d

    monkeypatch.setattr(chat_router, "get_db_ctx", _ctx)
    monkeypatch.setattr(chat_router, "get_db", _gen)
    monkeypatch.setattr(db_pool, "get_db_ctx", _ctx)
    return d


@pytest.fixture
def turns(monkeypatch):
    """The brain turn's far edge: records which conversation each allowed turn entered, and as whom."""
    seen: list[tuple[str, str]] = []

    async def _stream(message, session_id, user, **_kw):
        seen.append((session_id, user["user_id"]))
        yield f"data: {json.dumps({'type': 'RUN_STARTED', 'threadId': session_id})}\n\n"

    async def _never(*_a, **_k):
        return False

    monkeypatch.setattr(chat_router, "locked_chat_stream", _stream)
    monkeypatch.setattr(chat_router.panel_principal, "mark_if_panel", _never)
    monkeypatch.setattr(chat_router.panel_principal, "record_turn_home_control", _never)
    return seen


@pytest.fixture(autouse=True)
def _auth(monkeypatch):
    monkeypatch.setattr(auth, "_UNAUTH_ROLE", "guest")
    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", TOKEN)
    monkeypatch.delenv("ZOE_DEVICE_TOKEN_BINDS_MEMBER", raising=False)
    monkeypatch.delenv("ZOE_STICKY_SESSION_MINUTES", raising=False)
    monkeypatch.delenv("ZOE_PERMISSIONS", raising=False)
    monkeypatch.setattr(auth, "_AUTH_FAIL_CLOSED", True)
    auth._session_cache.clear()
    accounts = {SID_A: (A, "user"), SID_B: (B, "user"), SID_KID: (KID, "child"), SID_FA: (auth.DEFAULT_USER_ID, "admin"),
                SITTING_1: ("guest", "guest"), SITTING_2: ("guest", "guest")}

    async def _validate(session_id):
        if session_id == OUTAGE_SID:     # zoe-auth unreachable with fail-open configured: the degraded guest
            return {auth._DEGRADED_MARK: True, "user_id": "guest", "role": "guest", "username": "guest", "permissions": []}
        if session_id not in accounts:
            return None
        uid, role = accounts[session_id]
        return {"user_id": uid, "role": role, "username": uid, "permissions": []}

    monkeypatch.setattr(auth, "_validate_with_auth_service", _validate)
    monkeypatch.setitem(panel_auth._token_cache, panel_auth._hash_token(PANEL_TOKEN),
                        {"panel_id": "hall-panel", "role": "voice-daemon", "expires_at": None, "revoked": 0})
    yield
    auth._session_cache.clear()


def _client():
    app = FastAPI()
    app.include_router(chat_router.router)
    return TestClient(app)


def _ids(resp):
    assert resp.status_code == 200, resp.text
    return sorted(s["id"] for s in resp.json()["sessions"])


def _send(client, headers, session_id=None):
    body = {"message": "invented question"}
    if session_id:
        body["session_id"] = session_id
    return client.post("/api/chat/", json=body, headers=headers)


# ── listing ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("headers, own", [(MEMBER_A, ["web_ada00001"]), (MEMBER_B, ["web_bo000001"]), (CHILD, ["web_cy000001"])])
def test_an_account_lists_exactly_its_own_conversations(db, headers, own):
    assert _ids(_client().get("/api/chat/sessions/", headers=headers)) == own


@pytest.mark.parametrize("who", sorted(ACCOUNTLESS))
def test_a_caller_without_an_account_lists_nothing(db, who):
    assert db.sessions(owner="guest") == ["ask_legacy01"]          # control: there IS a stored shared-identity conversation
    assert _ids(_client().get("/api/chat/sessions/", headers=ACCOUNTLESS[who])) == []


# ── every way a principal comes to exist ────────────────────────────────────────────────────────────────────────────────────
#
# Accountless principals: what they store is filed under the shared identity (never a member id, whatever role a setting gave
# them), no member lists it, the memory readers give it no owner, and only a credential-bound sitting can return to it.

MEMBERS = {A: MEMBER_A, B: MEMBER_B, KID: CHILD, auth.DEFAULT_USER_ID: {"X-Session-ID": SID_FA}}


def _promoted(monkeypatch):
    monkeypatch.setattr(auth, "_UNAUTH_ROLE", "family-admin")
    return {}, False


def _outage(monkeypatch):
    monkeypatch.setattr(auth, "_AUTH_FAIL_CLOSED", False)
    return {"X-Session-ID": OUTAGE_SID}, False


def _relay_panel(monkeypatch):
    import relay_ingress

    async def _panel(_req):
        return panel_auth._panel_principal("hall-panel", "voice-daemon")

    monkeypatch.setattr(relay_ingress, "is_relay", lambda _req: True)
    monkeypatch.setattr(relay_ingress, "resolve_user", _panel)
    return dict(PANEL), True


ACCOUNTLESS_PRINCIPALS = {
    "guest-sign-in": lambda mp: (dict(GUEST_1), True),
    "device-token": lambda mp: (dict(PANEL), True),
    "header-less": lambda mp: ({}, False),
    "header-less-promoted": _promoted,
    "auth-outage": _outage,
    "relay-panel": _relay_panel,
    "internal-token-without-a-named-user": lambda mp: ({"X-Internal-Token": TOKEN}, False),
    "named-user-header-without-the-token": lambda mp: ({"X-Zoe-User-Id": auth.DEFAULT_USER_ID}, False),
}


@pytest.mark.parametrize("who", sorted(ACCOUNTLESS_PRINCIPALS))
def test_an_accountless_principal_never_files_a_conversation_under_a_member(db, turns, monkeypatch, who):
    c = _client()
    with monkeypatch.context() as mp:
        headers, returns = ACCOUNTLESS_PRINCIPALS[who](mp)
        assert _send(c, headers).status_code == 200
        (thread, as_whom), = turns
        assert _ids(c.get("/api/chat/sessions/", headers=headers)) == []                 # it lists nothing itself
        assert _send(c, headers, thread).status_code == (200 if returns else 403)        # sitting continuity only
        assert _send(c, GUEST_2, thread).status_code == 403                              # never from another sitting
    owner = db.con.execute("SELECT user_id FROM chat_sessions WHERE id = ?", (thread,)).fetchone()[0]
    assert owner == "guest" and as_whom == "guest", (owner, as_whom)
    db.con.execute("INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES (?, ?, 'user', 'x', ?)",
                   ("m-new", thread, json.dumps({"user_id": auth.DEFAULT_USER_ID})))
    assert _owners(db)["m-new"] is None                                                    # no memory reader takes it
    for member, mh in MEMBERS.items():                                                     # no member lists or reads it
        assert thread not in _ids(c.get("/api/chat/sessions/", headers=mh)), member
        assert c.get(f"/api/chat/sessions/{thread}/messages/", headers=mh).json()["count"] == 0


def test_a_real_household_admin_account_keeps_its_own_conversations(db, turns):
    """Control: the signed-in account whose id the promotion borrows stores under and lists its own conversations."""
    c, fa = _client(), {"X-Session-ID": SID_FA}
    assert _send(c, fa, "web_fa000001").status_code == 200 and turns == [("web_fa000001", auth.DEFAULT_USER_ID)]
    assert _send(c, fa, "ask_fa000002").status_code == 200
    assert db.con.execute("SELECT user_id FROM chat_sessions WHERE id = 'ask_fa000002'").fetchone()[0] == auth.DEFAULT_USER_ID
    assert _ids(c.get("/api/chat/sessions/", headers=fa)) == ["ask_fa000002", "web_fa000001"]


def test_a_device_token_bound_to_a_member_is_that_member_by_the_operator_rollback(db, turns, monkeypatch):
    """``ZOE_DEVICE_TOKEN_BINDS_MEMBER`` is the operator rollback that makes the panel's token its bound member: a deliberate
    member principal, so its conversations are that member's - and with the setting off the same token is accountless."""
    db.con.execute("INSERT INTO panel_user_bindings VALUES ('hall-panel', 'member-ada', 'default')")
    db.con.commit()
    c = _client()
    assert _send(c, PANEL, "ask_bound001").status_code == 200 and turns[-1] == ("ask_bound001", "guest")   # setting off
    monkeypatch.setenv("ZOE_DEVICE_TOKEN_BINDS_MEMBER", "1")
    assert _send(c, PANEL, "ask_bound002").status_code == 200 and turns[-1] == ("ask_bound002", A)
    assert "ask_bound002" in _ids(c.get("/api/chat/sessions/", headers=MEMBER_A))
    assert "ask_bound001" not in _ids(c.get("/api/chat/sessions/", headers=MEMBER_A))


def test_a_relay_member_with_a_fresh_sign_in_is_that_member(db, turns, monkeypatch):
    import relay_ingress

    async def _member(_req):
        return {"user_id": A, "role": "user", "username": A, "permissions": []}

    monkeypatch.setattr(relay_ingress, "is_relay", lambda _req: True)
    monkeypatch.setattr(relay_ingress, "resolve_user", _member)
    c = _client()
    assert _send(c, {}, "web_ada00001").status_code == 200 and turns == [("web_ada00001", A)]
    assert _ids(c.get("/api/chat/sessions/", headers={})) == ["web_ada00001"]


# ── reading, adding to, deleting someone else's ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", sorted(ACCOUNTLESS))
@pytest.mark.parametrize("target", ["ask_legacy01", "web_ada00001"])
def test_a_caller_without_an_account_reads_adds_to_and_deletes_nothing(db, who, target):
    c, h, before = _client(), ACCOUNTLESS[who], db.snapshot()
    assert c.get(f"/api/chat/sessions/{target}/messages/", headers=h).status_code == 403
    assert c.post(f"/api/chat/sessions/{target}/messages/", json={"role": "user", "content": "planted"},
                  headers=h).status_code == 403
    assert c.delete(f"/api/chat/sessions/{target}", headers=h).status_code == 403
    assert c.post("/api/chat/sessions/", json={"title": "x"}, headers=h).status_code == 403
    assert db.snapshot() == before


def test_an_account_reads_its_own_but_not_anothers(db):
    c = _client()
    own = c.get("/api/chat/sessions/web_ada00001/messages/", headers=MEMBER_A).json()
    assert [m["content"] for m in own["messages"]] == ["invented words of ada"]          # control
    for target in ("web_bo000001", "web_cy000001", "ask_legacy01"):
        assert c.get(f"/api/chat/sessions/{target}/messages/", headers=MEMBER_A).json() == {"messages": [], "count": 0}


def test_an_account_deletes_its_own_but_not_anothers(db):
    c = _client()
    for target in ("web_bo000001", "web_cy000001", "ask_legacy01"):
        before = db.snapshot()
        assert c.delete(f"/api/chat/sessions/{target}", headers=MEMBER_A).json()["status"] == "error"
        assert db.snapshot() == before
    assert c.delete("/api/chat/sessions/web_ada00001", headers=MEMBER_A).json() == {"status": "ok"}      # control
    assert "web_ada00001" not in db.sessions() and db.messages("web_ada00001") == []


def test_an_account_cannot_add_to_anothers_conversation(db):
    c = _client()
    r = c.post("/api/chat/sessions/web_bo000001/messages/", json={"role": "user", "content": "planted"}, headers=MEMBER_A)
    assert r.json()["status"] == "error" and len(db.messages("web_bo000001")) == 1
    r = c.post("/api/chat/sessions/web_ada00001/messages/", json={"role": "user", "content": "more"}, headers=MEMBER_A)
    assert r.json()["status"] == "ok" and len(db.messages("web_ada00001")) == 2                     # control


# ── carrying on a conversation (the send route) ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", sorted(ACCOUNTLESS))
@pytest.mark.parametrize("target", ["ask_legacy01", "web_ada00001"])
def test_a_caller_without_an_account_cannot_carry_on_a_stored_conversation(db, turns, who, target):
    before = db.snapshot()
    assert _send(_client(), ACCOUNTLESS[who], target).status_code == 403
    assert turns == [] and db.snapshot() == before


def test_an_accountless_sitting_carries_on_only_its_own_conversation(db, turns):
    c = _client()
    assert _send(c, GUEST_1).status_code == 200
    (thread, as_whom), = turns
    assert thread not in ("ask_legacy01",) and as_whom == "guest"
    assert _send(c, GUEST_1, thread).status_code == 200 and turns[-1] == (thread, "guest")     # control: the same sitting

    before = db.snapshot()
    for replay in (GUEST_2, NOBODY, PANEL):                       # the id replayed from another client
        assert _send(c, replay, thread).status_code == 403
    assert len(turns) == 2 and db.snapshot() == before


def test_a_guessed_conversation_id_is_refused_and_a_new_id_is_bound_to_its_sitting(db, turns):
    c = _client()
    assert _send(c, GUEST_2, "ask_guessed1").status_code == 200        # an id nobody holds: a NEW conversation for sitting 2
    assert _send(c, GUEST_1, "ask_guessed1").status_code == 403        # ... which sitting 1 cannot then enter
    assert [t for t, _ in turns] == ["ask_guessed1"]


def test_a_sitting_conversation_expires_after_the_sitting_window(db, turns):
    c = _client()
    assert _send(c, GUEST_1).status_code == 200
    thread = turns[0][0]
    db.age(thread, 21)                                                  # quiet for longer than the 20-minute window
    r = _send(c, GUEST_1, thread)
    assert r.status_code == 403 and r.json() == {"detail": "conversation_expired"}   # a fixed code, nothing about the old one
    assert _send(c, GUEST_2, thread).json() == {"detail": "Not your chat session"}   # another sitting: not "expired"
    db.age(thread, 5)
    assert _send(c, GUEST_1, thread).status_code == 200                 # control: inside the window


def test_a_caller_with_no_credentials_never_returns_to_a_conversation(db, turns):
    c = _client()
    assert _send(c, NOBODY).status_code == 200
    thread = turns[0][0]
    assert _send(c, NOBODY, thread).status_code == 403                  # nothing the server issued: a sitting of one turn


@pytest.mark.parametrize("headers, uid, own, other", [(MEMBER_A, A, "web_ada00001", "web_bo000001"),
                                                     (CHILD, KID, "web_cy000001", "web_ada00001")])
def test_an_account_carries_on_its_own_conversation_and_no_one_elses(db, turns, headers, uid, own, other):
    c = _client()
    assert _send(c, headers, own).status_code == 200 and turns == [(own, uid)]     # control: unchanged
    before = db.snapshot()
    assert _send(c, headers, other).status_code == 403 and len(turns) == 1 and db.snapshot() == before


# ── two requests creating the same conversation id at once (forced interleaving) ────────────────────────────────────────────

class _Paused:
    """The chat database, with the FIRST existence check of one chosen task held until a gate opens: that request has looked
    (the id is absent) and not yet inserted while the other request runs to the end."""

    def __init__(self, db, gate):
        self.db, self.gate, self.held, self.pause_task = db, gate, False, None

    async def execute(self, sql, params=()):
        import asyncio

        if (not self.held and asyncio.current_task() is self.pause_task
                and sql.startswith("SELECT user_id, updated_at, metadata FROM chat_sessions")):
            self.held = True
            cur = await self.db.execute(sql, params)          # the check runs now: absent
            await self.gate.wait()
            return cur
        return await self.db.execute(sql, params)

    async def execute_fetchall(self, sql, params=()):
        return await self.db.execute_fetchall(sql, params)

    async def commit(self):
        await self.db.commit()


def _race(db, monkeypatch, first, second, sid="ask_raced001"):
    """``first`` checks (absent) and is held; ``second`` runs its whole get-or-create; then ``first`` resumes. Each is
    ``(user_id, sitting or None)``. Returns (first's error, second's error) - None for a turn that may proceed."""
    import asyncio

    async def run():
        gate = asyncio.Event()
        paused = _Paused(db, gate)

        @asynccontextmanager
        async def _ctx():
            yield paused

        monkeypatch.setattr(chat_router, "get_db_ctx", _ctx)

        async def one(who):
            uid, sitting = who
            kw = {} if sitting is None else {"sitting": sitting}
            try:
                await chat_router._ensure_user_and_chat_session(sid, uid, **kw)
                return None
            except Exception as exc:  # noqa: BLE001
                return getattr(exc, "detail", repr(exc))

        t1 = asyncio.ensure_future(one(first))
        paused.pause_task = t1
        await asyncio.sleep(0)
        while not paused.held:
            await asyncio.sleep(0)
        e2 = await one(second)
        gate.set()
        return await t1, e2

    return asyncio.run(run())


RACES = {
    "accountless-wins-member-loses": (("guest", "sit-one"), (A, None)),
    "member-wins-accountless-loses": ((A, None), ("guest", "sit-one")),
    "member-a-vs-member-b": ((A, None), (B, None)),
    "sitting-1-vs-sitting-2": (("guest", "sit-one"), ("guest", "sit-two")),
}


@pytest.mark.parametrize("case", sorted(RACES))
def test_the_loser_of_a_create_race_is_refused_and_gets_nothing(db, monkeypatch, case):
    winner, loser = RACES[case]
    loser_err, winner_err = _race(db, monkeypatch, first=loser, second=winner)
    assert winner_err is None                                                  # the one that inserted proceeds
    assert loser_err == "Not your chat session", loser_err                    # the one that lost is refused
    row = db.con.execute("SELECT user_id, metadata FROM chat_sessions WHERE id = 'ask_raced001'").fetchone()
    assert row[0] == winner[0]
    if winner[1]:
        assert json.loads(row[1]) == {"sitting": winner[1]}
    assert db.messages("ask_raced001") == []


@pytest.mark.parametrize("who", [(A, None), ("guest", "sit-one")])
def test_a_caller_racing_itself_continues_its_own_conversation(db, monkeypatch, who):
    """Control: the same caller twice at once - both proceed into the one conversation."""
    assert _race(db, monkeypatch, first=who, second=who) == (None, None)
    assert db.con.execute("SELECT user_id FROM chat_sessions WHERE id = 'ask_raced001'").fetchone()[0] == who[0]


# ── only the server records who wrote a row ─────────────────────────────────────────────────────────────────────────────────

def test_a_client_supplied_author_id_is_dropped(db):
    meta = {"user_id": B, "speaker_id": "spk-9", "Author": B, "speaker_verified": True, "note": "kept",
            "extra": {"user_id": B, "depth": 2, "deeper": [{"speaker": B, "ok": 1}]}}
    r = _client().post("/api/chat/sessions/web_ada00001/messages/",
                       json={"role": "user", "content": "invented line", "metadata": meta}, headers=MEMBER_A)
    assert r.json()["status"] == "ok"
    saved = json.loads(next(m for m in db.messages("web_ada00001") if m["content"] == "invented line")["metadata"])
    assert saved.get("note") == "kept" and "traffic_class" in saved                         # control: the rest is kept
    assert not {"user_id", "speaker_id", "Author", "speaker_verified"} & set(saved)
    assert saved["extra"] == {"depth": 2, "deeper": [{"ok": 1}]}                       # a nested id is dropped too


def _owners(db):
    sql = ("SELECT cm.id, " + user_filters.message_owner_expr()
           + " FROM chat_messages cm JOIN chat_sessions cs ON cm.session_id = cs.id ORDER BY cm.id")
    return dict(db.con.execute(sql).fetchall())


def test_the_owner_of_a_row_is_the_server_recorded_owner(db):
    db.con.execute("INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES "
                   "('m-a2', 'web_ada00001', 'user', 'planted', '{\"user_id\": \"member-bo\"}')")
    db.con.execute("INSERT INTO chat_sessions (id, user_id, metadata) VALUES ('ask_sit00001', 'guest', '{\"sitting\": \"ab\"}'),"
                   " ('ask_gid00001', 'guest-7e1f', NULL)")
    db.con.execute("INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES "
                   "('m-s1', 'ask_sit00001', 'user', 'x', '{\"user_id\": \"member-ada\"}'),"
                   " ('m-s2', 'ask_gid00001', 'user', 'x', '{\"user_id\": \"member-ada\"}')")
    owners = _owners(db)
    assert owners["m-a1"] == A and owners["m-b1"] == B and owners["m-c1"] == KID                 # control: real owners
    assert owners["m-a2"] == A                         # a row claiming another member is still the conversation owner's
    assert owners["m-g1"] is None and owners["m-s1"] is None and owners["m-s2"] is None          # accountless: nobody's


FORGET_NAME = "Zorbalina"
FORGET_SESSIONS = {"s-a": A, "s-b": B, "s-shared": "guest", "s-gid": "guest-7e1f"}
FORGET_METAS = {"none": None, "names-a": json.dumps({"user_id": A}), "names-b": json.dumps({"user_id": B}),
                "nested-b": json.dumps({"client": {"user_id": B}}), "not-json": "plain", "names-shared": json.dumps({"user_id": "guest"})}


async def _forget_world():
    import aiosqlite

    c = await aiosqlite.connect(":memory:")
    await c.executescript("""CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT, title TEXT DEFAULT 'New Chat');
        CREATE TABLE chat_messages (id TEXT PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, metadata TEXT,
                                    created_at TEXT DEFAULT CURRENT_TIMESTAMP);""")
    for sid, owner in FORGET_SESSIONS.items():
        await c.execute("INSERT INTO chat_sessions (id, user_id) VALUES (?, ?)", (sid, owner))
        for tag, meta in FORGET_METAS.items():
            await c.execute("INSERT INTO chat_messages (id, session_id, role, content, metadata) VALUES (?, ?, 'user', ?, ?)",
                            (f"{sid}:{tag}", sid, f"I told {FORGET_NAME} about the garden", meta))
    await c.commit()
    return c


async def _sql_ids(c, where, *args):
    cur = await c.execute("SELECT cm.id FROM chat_messages cm JOIN chat_sessions cs ON cm.session_id = cs.id WHERE " + where, args)
    return {r[0] for r in await cur.fetchall()}


def test_on_sqlite_every_row_a_reader_gives_a_member_is_in_that_members_forget():
    import asyncio

    import forget_redact

    async def run():
        c = await _forget_world()
        try:
            for member in (A, B):
                reader = await _sql_ids(c, f"({user_filters.message_owner_expr()}) = ?", member)
                forget = await _sql_ids(c, forget_redact._owner_match(c), member, member)
                own = next(sid for sid, owner in FORGET_SESSIONS.items() if owner == member)
                assert reader == {f"{own}:{t}" for t in FORGET_METAS} and reader <= forget, member
                assert "s-shared:nested-b" not in reader                       # a nested id never attributes a row
        finally:
            await c.close()
    asyncio.run(run())


def test_on_sqlite_a_members_forget_takes_the_row_a_reader_served_them_even_when_it_names_another():
    import asyncio

    import forget_redact

    async def content(c, mid):
        return (await (await c.execute("SELECT content FROM chat_messages WHERE id = ?", (mid,))).fetchone())[0]

    async def run():
        c = await _forget_world()
        try:
            assert FORGET_NAME in await content(c, "s-a:names-b")                       # served to A before A's forget
            await forget_redact.redact_transcripts(A, FORGET_NAME, db=c)
            assert FORGET_NAME not in await content(c, "s-a:names-b")                   # ... and not after
            assert FORGET_NAME in await content(c, "s-b:none")                          # control: B's rows untouched
        finally:
            await c.close()
    asyncio.run(run())


# ── the trusted internal caller acting for a named user ─────────────────────────────────────────────────────────────────────

def test_the_trusted_internal_caller_lists_and_deletes_the_named_users_conversations(db, turns):
    c = _client()
    assert _send(c, INTERNAL, "ask_named001").status_code == 200 and turns == [("ask_named001", NAMED)]
    assert _ids(c.get("/api/chat/sessions/", headers=INTERNAL)) == ["ask_named001"]
    assert c.delete("/api/chat/sessions/ask_named001", headers=INTERNAL).json() == {"status": "ok"}
    assert _ids(c.get("/api/chat/sessions/", headers=INTERNAL)) == [] and "ask_named001" not in db.sessions()
    # control: the same named id WITHOUT the internal token is ignored - an accountless caller, which lists nothing
    assert _send(c, INTERNAL, "ask_named002").status_code == 200
    assert _ids(c.get("/api/chat/sessions/", headers={"X-Zoe-User-Id": NAMED})) == []
    assert c.delete("/api/chat/sessions/ask_named002", headers={"X-Zoe-User-Id": NAMED}).status_code == 403
    assert "ask_named002" in db.sessions(owner=NAMED)


# ── memory passes ───────────────────────────────────────────────────────────────────────────────────────────────────────────

class _IdleConn:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, _sql, *_args):
        return self.rows


def test_idle_consolidation_takes_the_server_recorded_owner_and_skips_accountless(monkeypatch):
    import asyncio

    import memory_idle_consolidation as mic

    planted = [json.dumps({"user_id": B})]
    rows = [{"session_id": "web_ada00001", "session_user_id": A, "last_at": None, "n": 4, "since": None, "metas": planted},
            {"session_id": "ask_legacy01", "session_user_id": "guest", "last_at": None, "n": 4, "since": None,
             "metas": [json.dumps({"user_id": A})]},
            {"session_id": "ask_gid00001", "session_user_id": "guest-7e1f", "last_at": None, "n": 4, "since": None,
             "metas": [json.dumps({"user_id": A})]},
            {"session_id": "web_cy000001", "session_user_id": KID, "last_at": None, "n": 4, "since": None, "metas": []}]
    found = asyncio.run(mic.find_idle_sessions(_IdleConn(rows)))
    assert [(s["session_id"], s["user_id"]) for s in found] == [("web_ada00001", A), ("web_cy000001", KID)]


def test_the_night_self_review_takes_the_server_recorded_owner_only():
    import self_review

    rows = [{"id": "r1", "session_id": "ask_sit00001", "role": "user", "content": "x", "ts": 1.0, "owner": None,
             "metadata": json.dumps({"user_id": A})},
            {"id": "r2", "session_id": "web_ada00001", "role": "user", "content": "y", "ts": 2.0, "owner": A,
             "metadata": json.dumps({"user_id": B})}]
    assert [t.user_id for t in self_review.pair_rows(rows)] == ["guest", A]


# ── one identity for every conversation route (the route table itself) ─────────────────────────────────────────────────────

def _resolves_with(route: APIRoute, dep) -> bool:
    stack = list(route.dependant.dependencies)
    while stack:
        d = stack.pop()
        if d.call is dep:
            return True
        stack.extend(d.dependencies)
    return False


def test_every_conversation_route_uses_the_one_caller_identity():
    routes = [r for r in chat_router.router.routes if isinstance(r, APIRoute) and r.path.startswith("/api/chat")]
    assert len(routes) >= 10, [r.path for r in routes]          # the table really was read
    assert {"/api/chat/", "/api/chat/sessions/", "/api/chat/sessions/{session_id}/messages/",
            "/api/chat/sessions/{session_id}"} <= {r.path for r in routes}
    off = [f"{sorted(r.methods)} {r.path}" for r in routes if not _resolves_with(r, auth.resolve_chat_caller)]
    assert not off, off


def test_the_route_table_check_sees_a_route_on_another_identity():
    from fastapi import Depends

    app = FastAPI()

    @app.get("/api/chat/elsewhere")
    async def _elsewhere(user: dict = Depends(auth.get_current_user)):
        return user

    route = next(r for r in app.routes if isinstance(r, APIRoute) and r.path == "/api/chat/elsewhere")
    assert not _resolves_with(route, auth.resolve_chat_caller)
    assert _resolves_with(route, auth.get_current_user)


# ── room voice is out of scope: its carry-over is exactly main's (owner decision 2026-12-20, pending his panel test) ──────────

def test_room_voice_carry_over_is_unchanged(db, monkeypatch):
    """Two different members speak at one panel inside its window, per-speaker setting off: driven through the REAL voice turn
    (``voice_command``, the identity rig of ``test_voice_speaker_sessions``: only the brain / Skybridge / speech edges are
    stubbed) and the REAL chat persistence (``routers.chat._ensure_user_and_chat_session`` / ``_save_chat_message`` over this
    file's SQLite). Main's behaviour, pinned exactly: the second speaker's turn continues the room's ONE conversation (same
    session, the first speaker's follow-up context), and that conversation's owner check keeps the second speaker's words OUT of
    it (the first speaker's are saved; the second's are not). Room voice is unchanged by this change (owner decision 2026-12-20).
    In-test control: the first speaker's turn IS saved through the same path, so "not saved" is a verdict, not a dead rig."""
    import asyncio
    import sys
    import types

    from test_voice_identity_freshness import ALICE, BOB, PANEL, _PanelStore
    import test_voice_speaker_sessions as tvs
    from routers import voice_tts

    monkeypatch.delenv("ZOE_VOICE_SESSION_PER_SPEAKER", raising=False)

    class _Store(_PanelStore):
        """The identity rig's panel tables, and every other statement on this file's SQLite chat database."""

        async def execute(self, sql, params=()):
            u = " ".join(sql.split()).upper()
            if "UI_PANEL_SESSIONS" in u or "PANEL_USER_BINDINGS" in u:
                return await super().execute(sql, params)
            return await db.execute(sql, params)

        async def execute_fetchall(self, sql, params=()):
            return await db.execute_fetchall(sql, params)

        async def commit(self):
            await db.commit()

    store = _Store()
    monkeypatch.setattr(tvs, "_ChatStore", lambda: store)
    _unused, seen = tvs._rig(monkeypatch)

    @asynccontextmanager
    async def _ctx():
        yield store

    monkeypatch.setitem(sys.modules, "db_pool", types.SimpleNamespace(get_db_ctx=_ctx))
    monkeypatch.setattr(chat_router, "get_db_ctx", _ctx)
    monkeypatch.setitem(sys.modules, "routers.chat", chat_router)          # the REAL persistence, not the rig's recorder

    async def run():
        await tvs._turn(seen, "first invented room question", voice_user_id=ALICE, voice_score=0.99)
        first = voice_tts._VOICE_SESSIONS[PANEL]["session_id"]
        await tvs._turn(seen, "second invented room question", voice_user_id=BOB, voice_score=0.99)
        return first, voice_tts._VOICE_SESSIONS[PANEL]["session_id"]

    first, second = asyncio.run(run())
    assert first == second                                                  # one room conversation for both speakers
    assert seen["sky_contexts"][1] == {"domain": "calendar", "asked_by": ALICE}   # the second turn got the first's context
    owner = db.con.execute("SELECT user_id FROM chat_sessions WHERE id = ?", (first,)).fetchone()
    saved = [r["content"] for r in db.messages(first)]
    assert owner[0] == ALICE and "first invented room question" in saved   # control: the path really saves
    assert "second invented room question" not in saved                    # main: the second speaker's words are not kept


# ── a conversation is reached only through a VERIFIED handle ────────────────────────────────────────────────────────────────

def _bare_and_handle_calls():
    """Every guarded accessor (``conversation_handle.ACCESSORS``) with how to call it and what a refusal looks like."""
    import conversation_feedback
    import flue_fastpath_context
    import hold_the_fact
    import intent_router
    import types

    import memory_digest
    import struggle_detector
    import verify_on_challenge
    from routers import voice_tts

    class _NoRead:
        async def execute(self, *_a, **_k):
            raise AssertionError("a conversation was read through a bare id")

        async def execute_fetchall(self, *_a, **_k):
            raise AssertionError("a conversation was read through a bare id")

    return {
        ("routers.chat", "_persist_ag_ui_run"): (lambda sid: chat_router._persist_ag_ui_run(sid, "run-1", [{"e": 1}]), None),
        ("routers.chat", "_load_chat_history"): (lambda sid: chat_router._load_chat_history(sid), "raises"),
        ("routers.chat", "_save_chat_message"): (lambda sid: chat_router._save_chat_message(sid, "user", "x", user_id=A), False),
        ("routers.chat", "_touch_chat_session"): (lambda sid: chat_router._touch_chat_session(_NoRead(), session_id=sid, content="x"),
                                                   "raises"),
        ("routers.voice_tts", "_load_voice_history"): (lambda sid: voice_tts._load_voice_history(sid), []),
        ("routers.voice_tts", "_session_last_reply"): (lambda sid: voice_tts._session_last_reply(sid), None),
        ("flue_fastpath_context", "_fetch_rows"): (lambda sid: flue_fastpath_context._fetch_rows(sid), "raises"),
        ("hold_the_fact", "_history"): (lambda sid: hold_the_fact._history(sid), []),
        ("verify_on_challenge", "_load_previous_exchange"): (lambda sid: verify_on_challenge._load_previous_exchange(sid), ("", "")),
        ("conversation_feedback", "last_assistant_message_id"): (lambda sid: conversation_feedback.last_assistant_message_id(sid),
                                                                 None),
        ("memory_digest", "prev_assistant_question"): (lambda sid: memory_digest.prev_assistant_question(A, sid, "x"), ""),
        ("intent_router", "_previous_assistant_turn"): (lambda sid: intent_router._previous_assistant_turn(A, "x", sid),
                                                        (None, None)),
        ("struggle_detector", "_message_id_for"): (
            lambda sid: struggle_detector._message_id_for(types.SimpleNamespace(reply="invented reply", is_guest=False, session_id=sid)),
            ""),
    }


def test_every_history_reader_and_turn_writer_refuses_a_bare_conversation_id(monkeypatch):
    import asyncio

    import conversation_handle
    import database

    calls = _bare_and_handle_calls()
    registered = set(conversation_handle.ACCESSORS)
    assert {(m, n) for m, n in calls} == registered, ("every registered accessor needs a case here",
                                                      sorted(registered ^ {(m, n) for m, n in calls}))
    opened = []

    class _Empty:
        async def fetchall(self):
            return []

        async def fetchone(self):
            return None

    class _Db:
        async def execute(self, *_a, **_k):
            opened.append(1)
            return _Empty()

        async def execute_fetchall(self, *_a, **_k):
            opened.append(1)
            return []

        async def commit(self):
            pass

    @asynccontextmanager
    async def _ctx():
        yield _Db()

    for mod in (chat_router, db_pool, database):
        monkeypatch.setattr(mod, "get_db_ctx", _ctx)
    for (mod, name), (call, refused) in calls.items():
        opened.clear()
        if refused == "raises":
            with pytest.raises(conversation_handle.UnverifiedConversation):
                asyncio.run(call("web_ada00001"))
        else:
            assert asyncio.run(call("web_ada00001")) == refused, (mod, name)
        assert opened == [], f"{mod}.{name} read the store through a bare id"
        # control: the same call with a verified handle does reach the store
        if name == "_touch_chat_session":
            continue                                         # it is handed its connection; covered by the save path
        opened.clear()
        asyncio.run(call(conversation_handle.verified("web_ada00001", A, "owner")))
        assert opened, f"{mod}.{name} did not reach the store even with a verified handle"


def test_an_accountless_caller_without_a_sitting_is_always_refused(db):
    import asyncio

    import conversation_handle
    from fastapi import HTTPException

    for sitting in ({}, {"sitting": None}):
        for sid in ("ask_legacy01", "ask_brandnew1"):                     # an existing shared one, and a new id
            with pytest.raises(HTTPException) as exc:
                asyncio.run(chat_router._ensure_user_and_chat_session(sid, "guest", **sitting))
            assert exc.value.detail == "Not your chat session"
    with pytest.raises(HTTPException):
        asyncio.run(chat_router._ensure_user_and_chat_session("ask_legacy01", "guest", sitting=""))
    got = asyncio.run(chat_router._ensure_user_and_chat_session("web_ada00001", A))                # control: an account
    assert isinstance(got, conversation_handle.ConversationHandle) and got == "web_ada00001" and got.owner == A


def _voice_world(db, monkeypatch):
    """The room-voice rig with the REAL chat persistence (see test_room_voice_carry_over_is_unchanged), plus a record of the
    conversation each voice turn carries into every reader."""
    import sys
    import types

    from test_voice_identity_freshness import _PanelStore
    import test_voice_speaker_sessions as tvs
    from routers import voice_tts

    monkeypatch.delenv("ZOE_VOICE_SESSION_PER_SPEAKER", raising=False)

    class _Store(_PanelStore):
        async def execute(self, sql, params=()):
            u = " ".join(sql.split()).upper()
            if "UI_PANEL_SESSIONS" in u or "PANEL_USER_BINDINGS" in u:
                return await super().execute(sql, params)
            return await db.execute(sql, params)

        async def execute_fetchall(self, sql, params=()):
            return await db.execute_fetchall(sql, params)

        async def commit(self):
            await db.commit()

    store = _Store()
    monkeypatch.setattr(tvs, "_ChatStore", lambda: store)
    _unused, seen = tvs._rig(monkeypatch)

    @asynccontextmanager
    async def _ctx():
        yield store

    monkeypatch.setitem(sys.modules, "db_pool", types.SimpleNamespace(get_db_ctx=_ctx))
    monkeypatch.setattr(chat_router, "get_db_ctx", _ctx)
    monkeypatch.setitem(sys.modules, "routers.chat", chat_router)
    carried = []
    real = voice_tts._voice_turn_conversation

    async def spy(*a, **k):
        conv = await real(*a, **k)
        carried.append(conv)
        return conv

    monkeypatch.setattr(voice_tts, "_voice_turn_conversation", spy)
    _voice_world.store = store
    return tvs, seen, carried


def _add_rows(db, sid, owner, words, metadata=None):
    db.con.execute("INSERT OR IGNORE INTO chat_sessions (id, user_id, metadata) VALUES (?, ?, ?)", (sid, owner, metadata))
    for i, w in enumerate(words):
        db.con.execute("INSERT INTO chat_messages (id, session_id, role, content) VALUES (?, ?, 'user', ?)", (f"{sid}-{i}", sid, w))
    db.con.commit()


@pytest.mark.parametrize("target", ["another-sitting", "legacy-unbound", "a-members"])
def test_a_guest_voice_turn_never_takes_a_conversation_id_the_client_supplied(db, monkeypatch, target):
    """A speaker the panel does not recognise sends a conversation id: the turn carries the room's own conversation, the supplied
    conversation's history is not what any reader gets, and nothing is written into it."""
    import asyncio

    import conversation_handle
    from routers import voice_tts

    sid = {"another-sitting": "ask_othersit1", "legacy-unbound": "ask_legacy01", "a-members": "web_ada00001"}[target]
    if target == "another-sitting":
        _add_rows(db, sid, "guest", ["invented words of another sitting"], json.dumps({"sitting": "some-other-sitting"}))
    tvs, seen, carried = _voice_world(db, monkeypatch)
    before = db.messages(sid)
    asyncio.run(tvs._turn(seen, "invented unrecognised question", session_id=sid))
    (conv,) = carried
    assert isinstance(conv, conversation_handle.ConversationHandle) and conv.how == "room" and conv != sid
    history = [h["content"] for h in asyncio.run(voice_tts._load_voice_history(conv, limit=20))]
    assert not any(m["content"] in history for m in before)
    assert db.messages(sid) == before


def test_a_recognised_member_voice_turn_keeps_their_own_supplied_conversation(db, monkeypatch):
    """Control: a member's own conversation id verifies for that member and is carried, history included."""
    import asyncio

    from test_voice_identity_freshness import ALICE
    from routers import voice_tts

    _add_rows(db, "web_alice001", ALICE, ["invented earlier words of the member"])
    tvs, seen, carried = _voice_world(db, monkeypatch)
    asyncio.run(tvs._turn(seen, "invented member question", voice_user_id=ALICE, voice_score=0.99, session_id="web_alice001"))
    (conv,) = carried
    assert conv == "web_alice001" and conv.owner == ALICE
    assert "invented earlier words of the member" in [h["content"] for h in asyncio.run(voice_tts._load_voice_history(conv, 20))]


def test_a_member_voice_turn_cannot_take_another_members_conversation(db, monkeypatch):
    import asyncio

    from test_voice_identity_freshness import ALICE

    tvs, seen, carried = _voice_world(db, monkeypatch)
    before = db.messages("web_bo000001")
    asyncio.run(tvs._turn(seen, "invented member question", voice_user_id=ALICE, voice_score=0.99, session_id="web_bo000001"))
    (conv,) = carried
    assert conv.how == "room" and conv != "web_bo000001" and db.messages("web_bo000001") == before


# ── a panel signed in as a member does not lend that member's conversations to whoever is speaking ────────────────────────

@pytest.mark.parametrize("voice", ["unrecognised", "rejected"])
@pytest.mark.parametrize("strict", [False, True])
def test_a_voice_the_turn_does_not_prove_never_opens_the_signed_in_members_conversation(db, monkeypatch, voice, strict):
    """The panel holds a FRESH PIN sign-in of member A; a voice that is not A's (no claim, or a claim the gate refused) sends A's
    conversation id: the turn carries the room's own conversation, A's history is not what its readers get, and nothing is written
    into A's conversation. Same with ``ZOE_PIN_WINDOW_STRICT`` on (control: it behaves as before)."""
    import asyncio

    from test_voice_identity_freshness import ALICE, _ts
    from routers import voice_tts

    if strict:
        monkeypatch.setenv("ZOE_PIN_WINDOW_STRICT", "1")
    else:
        monkeypatch.delenv("ZOE_PIN_WINDOW_STRICT", raising=False)
    _add_rows(db, "web_alice001", ALICE, ["invented private words of the member"])
    tvs, seen, carried = _voice_world(db, monkeypatch)
    _voice_world.store.session = {"user_id": ALICE, "last_seen_at": _ts(0)}        # A signed in at the panel moments ago
    before = db.messages("web_alice001")
    extra = {} if voice == "unrecognised" else {"voice_user_id": ALICE, "voice_score": 0.10}
    asyncio.run(tvs._turn(seen, "invented question at a signed-in panel", session_id="web_alice001", **extra))
    (conv,) = carried
    assert conv.how == "room" and conv != "web_alice001", (voice, strict, conv, conv.how)
    history = [h["content"] for h in asyncio.run(voice_tts._load_voice_history(conv, limit=20))]
    assert "invented private words of the member" not in history
    assert db.messages("web_alice001") == before


def test_the_signed_in_members_own_verified_voice_keeps_their_conversation(db, monkeypatch):
    """Control: at the same signed-in panel, A's VERIFIED voice sending A's conversation id carries it, history included."""
    import asyncio

    from test_voice_identity_freshness import ALICE, _ts
    from routers import voice_tts

    _add_rows(db, "web_alice001", ALICE, ["invented private words of the member"])
    tvs, seen, carried = _voice_world(db, monkeypatch)
    _voice_world.store.session = {"user_id": ALICE, "last_seen_at": _ts(0)}
    asyncio.run(tvs._turn(seen, "invented question", session_id="web_alice001", voice_user_id=ALICE, voice_score=0.99))
    (conv,) = carried
    assert conv == "web_alice001" and conv.owner == ALICE
    assert "invented private words of the member" in [h["content"] for h in asyncio.run(voice_tts._load_voice_history(conv, 20))]
