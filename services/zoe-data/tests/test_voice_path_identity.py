"""Voice-path identity + home control at every turn entry point (security fix 2026-10-18). Each case carries a negative control.

1. Every turn entry (chat, the voice lanes, LiveKit, the brain's intent dispatch) records may_control_home; every
   Home Assistant executor refuses politely when it is False. 2. The relay blocker (#2095): the server decides a voice lane's
   panel and member, never the payload. (The daemon's /activate lives in tests/unit/test_voice_daemon_platform.py.)
The identity block, _lane_panel_id, _require_voice_auth, panel_principal and the entry points are REAL; data is invented.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import panel_principal
import smart_home_service
import speaker_models
import routers.voice_tts as voice_tts
from test_ha_control_auth import GUEST_SID, MEMBER_SID, PANEL_IP, PANEL_TOKEN, PHONE_IP, PROXY, RegistryDb
from test_voice_identity_freshness import IDLE_WINDOW_S, _PanelStore, _ts, _wire

pytestmark = pytest.mark.ci_safe

REFUSAL = panel_principal.HOME_CONTROL_REFUSAL
PANEL_A = "panel-a"
PANEL_B = "panel-b"


# ── shared fixtures ────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("ZOE_HA_CONTROL_SCOPE", "ZOE_HOUSEHOLD_LISTS_PANEL_SCOPE", "ZOE_TRUSTED_PROXY_NETS", "ZOE_PANEL_KIOSK_CREDENTIAL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(auth, "_UNAUTH_ROLE", "guest")
    auth._session_cache.clear()

    async def _validate(session_id):
        if session_id == MEMBER_SID:
            return {"user_id": "casey", "role": "user", "username": "casey", "permissions": []}
        if session_id == GUEST_SID:
            return {"user_id": "guest", "role": "guest", "username": "guest", "permissions": []}
        return None

    monkeypatch.setattr(auth, "_validate_with_auth_service", _validate)
    monkeypatch.delitem(sys.modules, "relay_ingress", raising=False)
    token = panel_principal._home_control_turn.set(None)   # a sync test must not leak its verdict into the next one
    yield
    panel_principal._home_control_turn.reset(token)
    auth._session_cache.clear()


@pytest.fixture
def registry(monkeypatch):
    db = RegistryDb()
    db.panel()

    async def _with_registry(_db, check, value):
        return await check(db, value)

    monkeypatch.setattr(panel_principal, "_with_registry", _with_registry)
    return db


def _fake_httpx(calls: list):
    """httpx as the HA executors use it: records every call, answers an empty house."""
    def resp(data):
        return types.SimpleNamespace(status_code=200, json=lambda: data, raise_for_status=lambda: None)

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **k):
            calls.append(("GET", url))
            return resp([])

        async def post(self, url, json=None, **k):
            calls.append(("POST", url, json))
            return resp({"ok": True})

    return types.SimpleNamespace(AsyncClient=_Client, ConnectError=ConnectionError)


@pytest.fixture
def bridge(monkeypatch):
    import zoe_agent

    calls: list = []
    import home_control

    monkeypatch.setattr(smart_home_service, "httpx", _fake_httpx(calls))
    monkeypatch.setattr(zoe_agent, "httpx", _fake_httpx(calls))
    # every command leaves through the one sender (``home_control.send``) and it has its own ``httpx``: without this the
    # commands of this rig went to whatever bridge the environment names, and two tests failed
    monkeypatch.setattr(home_control, "httpx", _fake_httpx(calls))
    return calls


def _light_off():
    return types.SimpleNamespace(domain="smart_home", action="turn_off", query="kitchen light", entity_id="", duration_seconds=0)


# ── 1. the executors: one verdict, every Home Assistant door ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("verdict, refused", [(False, True), (True, False), (None, False)], ids=["refused", "allowed", "not_a_turn"])
async def test_resolve_smart_home_obeys_the_turn_verdict(bridge, verdict, refused):
    if verdict is not None:
        panel_principal.record_home_control(verdict)
    out = await smart_home_service.resolve_smart_home(_light_off())
    if refused:
        assert out["spoken_summary"] == REFUSAL and out.get("auth_required") is True
        assert bridge == [], "a refused turn reached the Home Assistant bridge"
    else:
        assert out["spoken_summary"] != REFUSAL
        assert bridge, "NEGATIVE CONTROL: an allowed turn must reach the bridge (else the rig proves nothing)"


async def test_the_bridge_primitives_are_a_backstop(bridge):
    panel_principal.record_home_control(False)
    assert await smart_home_service._ha_post("/devices/control", {"entity_id": "light.kitchen", "action": "turn_off"}) is None
    assert await smart_home_service._ha_get("/entities?domain=light") is None
    assert bridge == []
    panel_principal.record_home_control(True)
    await smart_home_service._ha_post("/devices/control", {"entity_id": "light.kitchen", "action": "turn_off"})
    assert [c[0] for c in bridge] == ["POST"]


async def test_the_scope_rollback_reopens_the_executors(bridge, monkeypatch):
    panel_principal.record_home_control(False)
    monkeypatch.setenv("ZOE_HA_CONTROL_SCOPE", "open")
    out = await smart_home_service.resolve_smart_home(_light_off())
    assert out["spoken_summary"] != REFUSAL and bridge


async def test_the_smart_home_intent_speaks_the_refusal(bridge):
    import intent_router

    panel_principal.record_home_control(False)
    reply = await intent_router._execute_smart_home_intent(
        intent_router.Intent(name="smart_home", slots={"action": "turn_off", "room": "kitchen"}), "guest")
    assert reply == REFUSAL and bridge == []


async def test_music_through_home_assistant_is_home_control(monkeypatch):
    import intent_router

    resolved: list = []

    async def _resolve(_url, room=None):
        resolved.append(room)
        return "media_player.kitchen"

    monkeypatch.setattr(intent_router, "_resolve_media_player_entity", _resolve)
    play = intent_router.Intent(name="music_control", slots={"action": "pause"})
    panel_principal.record_home_control(False)
    assert await intent_router._execute_music_intent(play, "guest") == REFUSAL
    assert resolved == []

    class _Client:
        posted: list = []

        async def post(self, url, json=None):
            self.posted.append(json)
            return types.SimpleNamespace(status_code=200)

    client = _Client()
    assert await intent_router._post_music_ha_control(client, "http://bridge", {"entity_id": "media_player.kitchen", "action": "media_pause"}) == REFUSAL
    assert client.posted == []
    panel_principal.record_home_control(True)   # NEGATIVE CONTROL: the panel / a member reaches the player
    assert await intent_router._post_music_ha_control(client, "http://bridge", {"entity_id": "media_player.kitchen", "action": "media_pause"}) is None
    assert client.posted == [{"entity_id": "media_player.kitchen", "action": "media_pause"}]


async def test_the_legacy_agent_ha_control_tool(bridge):
    import zoe_agent

    panel_principal.record_home_control(False)
    assert await zoe_agent._ha_control("light.kitchen", "turn_off") == {"error": REFUSAL}
    assert bridge == []
    panel_principal.record_home_control(True)
    assert await zoe_agent._ha_control("light.kitchen", "turn_off") == {"ok": True}
    assert bridge and bridge[0][0] == "POST"


# ── 2. the entry points record the verdict ────────────────────────────────────────────────────────────────────────────────

def _chat_app(monkeypatch):
    import routers.chat as chat_mod

    async def _session(body, user_id, **_k):
        return "ask_test"

    async def _ensure(*_a, **_k):
        return None

    async def _stream(message, session_id, user, **_k):
        # The real executor, run where the real turn runs it: inside the streaming body (a separate task) - so this also
        # proves the verdict reaches the stream, not just the endpoint.
        out = await smart_home_service.resolve_smart_home(_light_off())
        yield "data: " + json.dumps({"reply": out["spoken_summary"], "verdict": panel_principal.home_control_verdict()}) + "\n\n"

    monkeypatch.setattr(chat_mod, "resolve_session_id", _session)
    monkeypatch.setattr(chat_mod, "_ensure_user_and_chat_session", _ensure)
    monkeypatch.setattr(chat_mod, "locked_chat_stream", _stream)
    app = FastAPI()
    app.include_router(chat_mod.router)
    return app


def _chat(monkeypatch, peer, headers=None):
    r = TestClient(_chat_app(monkeypatch), client=(peer, 50000)).post(
        "/api/chat/", json={"message": "turn off the kitchen light"}, headers=headers or {})
    assert r.status_code == 200, r.text
    return json.loads(r.text.split("data: ", 1)[1])


@pytest.mark.parametrize("peer,headers", [
    (PHONE_IP, {}),                                                       # anonymous, straight at :8000 on the LAN
    (PROXY, {"X-Real-IP": PHONE_IP}),                                    # anonymous through nginx
    (PROXY, {"X-Session-ID": GUEST_SID, "X-Real-IP": PHONE_IP}),         # a minted guest session is not the panel
    (PHONE_IP, {"X-Real-IP": PANEL_IP}),                                 # a forged panel address from an untrusted peer
], ids=["anon_direct", "anon_nginx", "guest_session", "forged_xrealip"])
def test_anonymous_chat_cannot_drive_the_house(registry, bridge, monkeypatch, peer, headers):
    got = _chat(monkeypatch, peer, headers)
    assert got == {"reply": REFUSAL, "verdict": False}
    assert bridge == []


@pytest.mark.parametrize("peer,headers", [
    (PROXY, {"X-Real-IP": PANEL_IP}),                                    # the kiosk browser through nginx
    (PHONE_IP, {"X-Session-ID": MEMBER_SID}),                            # a signed-in member
    (PHONE_IP, {"X-Device-Token": PANEL_TOKEN}),                         # the panel's device token
], ids=["kiosk", "member", "device_token"])
def test_the_panel_and_members_still_drive_the_house_from_chat(registry, bridge, monkeypatch, peer, headers):
    import routers.panel_auth as panel_auth

    async def _device(raw):
        if raw == PANEL_TOKEN:
            return {"user_id": "guest", "role": "guest", "username": "panel:kitchen-panel", "permissions": [],
                    "panel_id": "kitchen-panel", "device_token_role": "voice"}
        return None

    monkeypatch.setattr(panel_auth, "_resolve_device_token_user", _device)
    got = _chat(monkeypatch, peer, headers)
    assert got["verdict"] is True and got["reply"] != REFUSAL
    assert bridge


def test_other_chat_still_works_for_an_anonymous_caller(registry, monkeypatch):
    """Only home actions are refused: the anonymous turn itself runs (the stream answers) with the verdict recorded."""
    import routers.chat as chat_mod

    app = _chat_app(monkeypatch)

    async def _stream(message, session_id, user, **_k):
        yield "data: " + json.dumps({"reply": f"echo {message}", "verdict": panel_principal.home_control_verdict()}) + "\n\n"

    monkeypatch.setattr(chat_mod, "locked_chat_stream", _stream)
    r = TestClient(app, client=(PHONE_IP, 50000)).post("/api/chat/", json={"message": "what time is it"})
    assert json.loads(r.text.split("data: ", 1)[1]) == {"reply": "echo what time is it", "verdict": False}


def _dispatch(monkeypatch, user_id):
    from routers.system import router as system_router

    monkeypatch.setattr(auth, "_ZOE_INTERNAL_TOKEN", "tok")
    app = FastAPI()
    app.include_router(system_router)
    return TestClient(app).post("/api/system/intent-dispatch", headers={"X-Internal-Token": "tok"},
                                json={"user_id": user_id, "intent": "smart_home", "slots": {"action": "turn_off", "entity": "light"}})


@pytest.mark.parametrize("user_id", ["guest", "voice-guest", "guest-abc", "anonymous", "voice-daemon"])
def test_the_brain_dispatch_refuses_a_guest_turn(bridge, monkeypatch, user_id):
    """The Flue sidecar fails closed on ``guest`` itself, but not on ``voice-guest``; this hop now refuses every guest id."""
    r = _dispatch(monkeypatch, user_id)
    assert r.status_code == 200 and r.json()["result"] == REFUSAL
    assert bridge == []


def test_the_brain_dispatch_still_runs_a_members_home_command(bridge, monkeypatch):
    r = _dispatch(monkeypatch, "casey")
    assert r.status_code == 200 and r.json()["result"] != REFUSAL
    assert bridge


async def test_the_livekit_media_lane_records_the_verdict(registry, monkeypatch):
    """`/api/voice/livekit-audio` runs a full brain turn behind its own auth dependency (review finding, codex on #2097)."""
    from routers import voice_livekit

    async def _no_member(_panel_id, fallback_db=None):
        return None

    monkeypatch.setattr(voice_tts, "_resolve_fresh_panel_member", _no_member)
    guest = {"user_id": "guest", "role": "guest"}
    await voice_livekit._require_livekit_media_auth(_req(PROXY, {"X-Session-ID": GUEST_SID, "X-Real-IP": PHONE_IP}),
                                                    device=None, user=guest)
    assert panel_principal.home_control_verdict() is False          # a phone's minted guest session is not the panel
    await voice_livekit._require_livekit_media_auth(_req(PROXY, {"X-Session-ID": GUEST_SID, "X-Real-IP": PANEL_IP}),
                                                    device=None, user=guest)
    assert panel_principal.home_control_verdict() is True           # the estate kiosk at its registered address
    panel_principal.record_home_control(False)
    await voice_livekit._require_livekit_media_auth(_req(PHONE_IP), device={"panel_id": PANEL_A, "user_id": "voice-daemon"},
                                                    user=guest)
    assert panel_principal.home_control_verdict() is True           # the panel's device token
    panel_principal.record_home_control(False)
    await voice_livekit._require_livekit_media_auth(_req(PHONE_IP), device=None, user={"user_id": "casey", "role": "user"})
    assert panel_principal.home_control_verdict() is True           # a member


@pytest.mark.parametrize("tool", ["media_get_now_playing", "panel_show_smart_home"])
async def test_the_mcp_home_reads_obey_a_refused_turn(monkeypatch, tool):
    import mcp_server

    async def _actor(_db, _name, _args, _ctx):
        return {"user_id": "guest", "role": "guest"}

    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", _actor)
    calls: list = []
    monkeypatch.setattr(mcp_server, "httpx", _fake_httpx(calls))
    panel_principal.record_home_control(False)
    assert await mcp_server._execute_tool(object(), tool, {}) == {"error": REFUSAL}
    assert calls == []
    panel_principal.record_home_control(True)   # NEGATIVE CONTROL
    try:
        await mcp_server._execute_tool(object(), tool, {})
    except Exception:  # noqa: BLE001 - downstream of the bridge read is not under test
        pass
    assert calls, "an allowed turn must reach the bridge"


# ── 3. the voice HTTP lanes: the server decides the panel and the member ─────────────────────────────────────────────────

def _req(peer=PROXY, headers=None):
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": "/api/voice/turn", "headers": raw, "client": (peer, 1)})


async def test_require_voice_auth_records_the_panel_and_a_member_as_allowed():
    device = {"panel_id": PANEL_A, "user_id": "voice-daemon", "role": "voice-daemon", "raw_token": "t"}
    caller = await voice_tts._require_voice_auth(_req(), device=device, user={"user_id": "guest", "role": "guest",
                                                                               "auth_degraded": True})
    # judged on the validated TOKEN: even a zoe-auth outage cannot lock the panel's lights
    assert caller["source"] == "device" and caller["via_relay"] is False
    assert panel_principal.home_control_verdict() is True
    panel_principal.record_home_control(False)
    caller = await voice_tts._require_voice_auth(_req(), device=None, user={"user_id": "casey", "role": "user"})
    assert caller["source"] == "session" and panel_principal.home_control_verdict() is True


async def test_an_anonymous_voice_caller_is_still_refused_outright():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await voice_tts._require_voice_auth(_req(), device=None, user={"user_id": "guest", "role": "guest"})
    assert exc.value.status_code == 401


@pytest.mark.parametrize("payload, caller, want", [
    ({"panel_id": PANEL_A}, {"source": "device", "panel_id": PANEL_A}, PANEL_A),
    ({}, {"source": "device", "panel_id": PANEL_A}, PANEL_A),
    ({"panel_id": PANEL_B}, {"source": "device", "panel_id": PANEL_A}, PANEL_A),                       # overridden, logged
    ({"panel_id": "replay-harness"}, {"source": "device", "panel_id": PANEL_A}, "replay-harness"),     # instrument narrowing
    ({"panel_id": "replay-harness"}, {"source": "device", "panel_id": PANEL_A, "via_relay": True}, PANEL_A),
    ({"panel_id": PANEL_B}, {"source": "pin_resume", "panel_id": PANEL_A}, PANEL_A),
    ({"panel_id": PANEL_B}, {"source": "session", "user_id": "casey"}, PANEL_B),                        # display only
    ({}, {"source": "session", "user_id": "casey"}, "unknown"),
], ids=["own", "absent", "other_panel", "instrument", "instrument_over_relay", "pin_replay", "session", "session_none"])
def test_lane_panel_id(payload, caller, want, caplog):
    caplog.set_level(logging.WARNING, logger=voice_tts.logger.name)
    assert voice_tts._lane_panel_id(payload, caller, "test") == want
    overridden = caller.get("source") == "device" and payload.get("panel_id") not in (None, want)
    assert ("is not the device token's panel" in caplog.text) is overridden


class _KeyedStore(_PanelStore):
    """``ui_panel_sessions`` per panel (the freshness rig keeps one row for every panel)."""

    def __init__(self):
        super().__init__()
        self.sessions: dict = {}

    async def execute(self, sql, params=()):
        if "FROM UI_PANEL_SESSIONS" in " ".join(sql.split()).upper():
            from test_voice_identity_freshness import _Cur

            row = self.sessions.get(params[0])
            return _Cur(dict(row) if row else None)
        return await super().execute(sql, params)


async def _cmd(seen, caller, **payload):
    body = {"text": "what's on my calendar", **payload}
    await voice_tts.voice_command(body, caller=caller, stream=False, db=object())
    if seen["spawned"]:
        await asyncio.gather(*seen["spawned"], return_exceptions=True)
        seen["spawned"].clear()
    return seen["skybridge_user"][-1]


def _device(panel=PANEL_A, **extra):
    return {"source": "device", "user_id": "voice-daemon", "panel_id": panel, **extra}


async def test_a_device_cannot_borrow_another_panels_member(monkeypatch):
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    store.sessions[PANEL_B] = {"user_id": "bob", "last_seen_at": _ts(30)}       # Bob just signed in at panel B
    assert await _cmd(seen, _device(PANEL_A), panel_id=PANEL_B) == "guest", "panel A's token ran as panel B's member"
    # NEGATIVE CONTROLS: panel B's own token is Bob; panel A's token is panel A's own fresh member.
    assert await _cmd(seen, _device(PANEL_B), panel_id=PANEL_B) == "bob"
    store.sessions[PANEL_A] = {"user_id": "alice", "last_seen_at": _ts(30)}
    assert await _cmd(seen, _device(PANEL_A), panel_id=PANEL_B) == "alice"


async def test_a_raw_identified_user_id_is_not_an_identity(monkeypatch):
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    assert await _cmd(seen, _device(), panel_id=PANEL_A, identified_user_id="bob") == "guest"
    assert await _cmd(seen, {"source": "session", "user_id": "casey", "role": "user"}, identified_user_id="bob") == "casey"
    # NEGATIVE CONTROL: the internal PIN replay (panel_auth.submit_pin, after the PIN was checked) still names its member.
    assert await _cmd(seen, {"source": "pin_resume", "panel_id": PANEL_A, "user_id": "bob"},
                      panel_id=PANEL_A, identified_user_id="bob") == "bob"


async def test_a_members_session_never_inherits_the_named_panels_member(monkeypatch):
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    store.sessions[PANEL_B] = {"user_id": "bob", "last_seen_at": _ts(30)}
    assert await _cmd(seen, {"source": "session", "user_id": "casey", "role": "user"}, panel_id=PANEL_B) == "casey"
    assert "bob" not in seen["saved_users"], "the member's words were filed under the named panel's member"
    assert "casey" in seen["saved_users"]
    assert store.heartbeats == [] and store.sessions[PANEL_B]["user_id"] == "bob"


async def test_the_replay_instrument_id_resolves_no_member(monkeypatch):
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    store.sessions[PANEL_A] = {"user_id": "alice", "last_seen_at": _ts(30)}
    assert await _cmd(seen, _device(PANEL_A), panel_id="replay-harness") == "guest"
    # over the relay the narrowing is refused: the token's own panel stands
    assert await _cmd(seen, _device(PANEL_A, via_relay=True), panel_id="replay-harness") == "alice"


async def test_a_fresh_member_turn_upgrades_a_refused_caller_verdict(monkeypatch):
    """A relayed panel is member-only for home control (#2095): its owner's fresh PIN session makes the turn a member's."""
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    panel_principal.record_home_control(False)
    await _cmd(seen, _device(PANEL_A), panel_id=PANEL_A)
    assert panel_principal.home_control_verdict() is False             # nobody verified: still refused
    store.sessions[PANEL_A] = {"user_id": "alice", "last_seen_at": _ts(IDLE_WINDOW_S - 60)}
    await _cmd(seen, _device(PANEL_A), panel_id=PANEL_A)
    assert panel_principal.home_control_verdict() is True


# ── 4. over the relay: no panel-computed claim, no enrolment, no adaptation ──────────────────────────────────────────────

def _claim(member="alice", score=0.99):
    return {"voice_user_id": member, "voice_score": score, "voice_model_id": speaker_models.RESNET34_MODEL_ID}


def test_a_claim_is_honoured_on_the_lan_and_refused_over_the_relay():
    assert voice_tts._accept_panel_voice_claim(_claim(), _device()) == "alice"            # NEGATIVE CONTROL: the LAN panel
    assert voice_tts._accept_panel_voice_claim(_claim(), _device(via_relay=True)) is None


@pytest.mark.parametrize("module_state, want", [
    ("absent", False),            # today's main: no relay_ingress, no relay
    ("lan", False),
    ("relay", True),
    ("raises", True),             # fail closed: it only ever takes privileges away
])
def test_request_via_relay_reads_relay_ingress(monkeypatch, module_state, want):
    if module_state != "absent":
        def _is_relay(_conn):
            if module_state == "raises":
                raise RuntimeError("boom")
            return module_state == "relay"

        monkeypatch.setitem(sys.modules, "relay_ingress", types.SimpleNamespace(is_relay=_is_relay))
    assert voice_tts._request_via_relay(_req()) is want


async def test_require_voice_auth_carries_the_relay_verdict(monkeypatch):
    monkeypatch.setitem(sys.modules, "relay_ingress", types.SimpleNamespace(is_relay=lambda _c: True))
    caller = await voice_tts._require_voice_auth(
        _req(), device={"panel_id": PANEL_A, "user_id": "voice-daemon", "raw_token": "t"}, user={"user_id": "guest"})
    assert caller["via_relay"] is True
    assert voice_tts._accept_panel_voice_claim(_claim(), caller) is None


async def test_enrolment_and_adaptation_are_refused_over_the_relay(monkeypatch):
    from fastapi import HTTPException
    from routers import face_id, voice_speaker_adapt

    monkeypatch.setattr(face_id, "_require_enabled", lambda: None)   # the face flag is irrelevant to the relay refusal
    relayed = _device(via_relay=True)
    for call in (voice_tts.voice_enroll({"user_id": "alice", "audio_base64": "AA=="}, caller=relayed),
                 voice_speaker_adapt.voice_adapt({"voice_user_id": "alice"}, caller=relayed),
                 face_id.face_enroll({"user_id": "alice", "consent": True}, caller=relayed)):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 403 and "relay" in exc.value.detail


# ── 5. who the home door asks as, while an adult's PIN sign-in on the panel is fresh; every other door sees main's actor ──────
#: (speaker, the SHARED actor main's code sets after its rebind - every door but home reads it, lookups included -, the HOME
#: door's asker, the speaker the home note carries). The shared actor is derived from main's own lines, kept byte for byte:
#: ``_scope_identity_user`` (``VoicePrincipal`` heads it: a voice the gate recognised is that member even over another member's
#: fresh PIN - owner decision 2026-12-22; an unidentified voice gets the PIN member; a named guest is reset to none) and
#: ``if _scope_identity_user: rebind_actor(...)``. (Before 2026-12-22 a recognised other member got no scope: the panel.)
_PIN_CASES = [
    ("child", "kip", "kip", "kip"),            # (b) a recognised child: every door acts as the child (the child's level)
    ("member", "remy", "remy", "remy"),        # (c) another member below adult: that member
    ("guest", "guest", None, None),            # (a) a named guest: the panel everywhere
    ("nobody", "alice", "alice", None),        # a voice identified as nobody: follows the PIN sign-in (owner decision 2026-11-30)
]


@pytest.mark.parametrize("speaker, main_actor, home_asker, noted", _PIN_CASES)
async def test_the_shared_actor_is_mains_and_only_the_home_door_asks_as_this_turns_speaker(monkeypatch, speaker, main_actor,
                                                                                           home_asker, noted):
    """``ZOE_VOICE_SESSION`` on, Alice's fresh PIN on the panel. The SHARED actor (``kernel_door.acting``), which the lookups,
    messages, music and every other door read, is EXACTLY what main sets; a lookup in this turn is therefore checked and
    recorded as main records it. Only the HOME door reads this turn's speaker, from its own note (``home_opening.decide``).
    Since the owner's decision of 2026-12-22 a voice the gate recognised IS that member's turn, so the shared actor for a
    recognised child or member is that person. Control run: the old voice-session refusal (``pin_session_other_member``) made
    the child and member cases fail (``assert 'guest' == 'kip'``)."""
    import home_opening
    import kernel_door
    import named_guests

    monkeypatch.setenv("ZOE_VOICE_SESSION", "1")
    store = _KeyedStore()
    seen = _wire(monkeypatch, store)
    store.sessions[PANEL_A] = {"user_id": "alice", "last_seen_at": _ts(30)}           # Alice's fresh PIN sign-in
    acted: list = []

    async def is_adult(user_id):
        return user_id == "alice"

    monkeypatch.setattr(home_opening, "_adult", is_adult)

    async def record(text, user_id, *, context=None, db=None, **_kw):
        level = await home_opening.decide(secure=False)
        note = home_opening._VOICE.get()
        acted.append(((kernel_door.acting() or ("-",))[0], level.asker, note.speaker if note else "-"))
        return {"handled": True, "spoken_summary": "Done.", "intent": {"domain": "smart_home", "action": "turn_on"},
                "skybridge_context": {"domain": "smart_home"}, "cards": []}

    # the voice-session step-up check classifies the turn (a recognised voice now has its own session): not a step-up turn
    monkeypatch.setitem(sys.modules, "skybridge_service", types.SimpleNamespace(
        resolve_skybridge_request=record, classify_skybridge_intent=lambda *_a, **_k: None))
    member = {"child": "kip", "member": "remy"}.get(speaker)

    async def accepted(payload, caller):
        return member

    monkeypatch.setattr(voice_tts, "_accepted_voice_claim", accepted)
    guest = named_guests.Guest(person_id="p-quinn", name="Quinn", owner_user_id="alice") if speaker == "guest" else None

    async def accept(payload, caller, *, member_identified):
        return guest

    monkeypatch.setattr(named_guests, "accept", accept)
    kernel_door.note_actor("guest")                                   # the device turn enters as the shared panel
    payload = {"panel_id": PANEL_A, "text": "turn on the heating"}
    if member:
        payload.update(_claim(member))
    await voice_tts.voice_command({"text": "turn on the heating", **payload}, caller=_device(PANEL_A), stream=False, db=object())
    if seen["spawned"]:
        await asyncio.gather(*seen["spawned"], return_exceptions=True)
    assert acted, "the turn never reached the resolver"
    shared, asker, spoke = acted[-1]
    assert shared == main_actor, (speaker, acted)                     # what every other door (lookups included) reads
    assert asker == home_asker, (speaker, acted)                      # the home door, alone
    assert spoke == noted, (speaker, acted)
