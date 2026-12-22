"""Scoped cards go to their own panel only.

A payload addressed to one panel is sent on that panel's own push channel and nowhere else; a panel with no live socket
gets nothing over push (its durable queue or its own poll picks the work up). Household-wide events still reach every
screen. Real ``PushBroadcaster``, three sockets: panel A, panel B, a signed-in desktop.
"""
from __future__ import annotations

import json

import pytest

import push
from intent_router import Intent
from routers import chat

pytestmark = pytest.mark.ci_safe

PANEL_A = "panel-a"
PANEL_B = "panel-b"


class _WS:
    def __init__(self):
        self.frames: list[dict] = []

    async def accept(self):
        return None

    async def send_json(self, msg):
        self.frames.append(msg)

    def got(self) -> list[dict]:
        return [f for f in self.frames if f.get("type") != "connected"]


async def _rig(*, a_online: bool = True):
    bc = push.PushBroadcaster()
    a, b, desk = _WS(), _WS(), _WS()
    if a_online:
        await bc.connect_panel(a, PANEL_A)
    await bc.connect_panel(b, PANEL_B)
    await bc.connect(desk, "all", user_id="member-1")
    return bc, a, b, desk


@pytest.mark.asyncio
async def test_a_panel_addressed_event_reaches_that_panel_only():
    """Control run: with the helper's send widened to "all", ``b.got()`` and ``desk.got()`` were non-empty and this failed."""
    bc, a, b, desk = await _rig()
    assert await bc.broadcast_to_panel(PANEL_A, "ui_action", {"panel_id": PANEL_A, "x": 1}) == 1
    assert [f["channel"] for f in a.got()] == [f"panel_{PANEL_A}"]
    assert b.got() == [] and desk.got() == []


@pytest.mark.asyncio
async def test_a_panel_with_no_socket_gets_nothing_and_nobody_else_does():
    """Control run: with the old no-subscriber branch restored (send on "all"), B and the desktop received the frame."""
    bc, a, b, desk = await _rig(a_online=False)
    assert await bc.broadcast_to_panel(PANEL_A, "ui_action", {"panel_id": PANEL_A}) == 0
    assert a.got() == [] and b.got() == [] and desk.got() == []
    # a blank / placeholder id is nobody, never a fan-out
    assert await bc.broadcast_to_panel("all", "ui_action", {}) == 0
    assert b.got() == [] and desk.got() == []


@pytest.mark.asyncio
async def test_household_wide_events_still_reach_every_screen():
    """Control: this is the control for the two tests above (a rig where nothing is ever delivered would pass them)."""
    bc, a, b, desk = await _rig()
    await bc.broadcast("all", "notification_created", {"type": "system_update", "title": "Update ready"})
    assert [f["type"] for f in a.got()] == [f["type"] for f in b.got()] == [f["type"] for f in desk.got()] == ["notification_created"]
    delivered, audience = await bc.broadcast_to_panel_sockets("alarms_ringing_changed", {"seq": 1})
    assert (delivered, audience) == (2, 2)
    assert a.got()[-1]["type"] == b.got()[-1]["type"] == "alarms_ringing_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [
    Intent("list_add", {"list_name": "Errands", "items": ["stamps"]}, 1.0),      # action-form branch
    Intent("calendar_show", {}, 1.0),                                               # navigate + card branch
    Intent("calendar_create", {"title": "Check-up", "date": "2030-01-02"}, 1.0),
])
async def test_a_chat_intent_card_goes_to_the_turns_own_panel(monkeypatch, intent):
    """Control run: with ``_channel`` forced back to "all" in ``_broadcast_intent_nav``, B and the desktop got every frame."""
    bc, a, b, desk = await _rig()
    monkeypatch.setattr(push, "broadcaster", bc)

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(chat.asyncio, "sleep", _no_sleep)
    await chat._broadcast_intent_nav(intent, panel_id=PANEL_A)
    assert a.got() and all(f["type"] == "ui_action" and f["channel"] == f"panel_{PANEL_A}" for f in a.got())
    assert b.got() == [] and desk.got() == []


@pytest.mark.asyncio
async def test_a_chat_intent_card_with_no_panel_reaches_nobody(monkeypatch):
    """Control run: same forced-"all" edit as above; every socket then received the card."""
    bc, a, b, desk = await _rig()
    monkeypatch.setattr(push, "broadcaster", bc)
    await chat._broadcast_intent_nav(Intent("calendar_show", {}, 1.0), panel_id=None)
    assert a.got() == [] and b.got() == [] and desk.got() == []


# -- the announce tool follows the spoken brief's presence / content rule ------------------------------------------------

import mcp_server  # noqa: E402
import proactive.presence as presence  # noqa: E402


def _announce_rig(monkeypatch, *, tier, at_panel):
    queued = []

    async def actor(_db, _name, args, _ctx):
        return {"user_id": args.pop("_user_id"), "role": "member", "explicit": True, "source": "test"}

    async def tier_of(user_id, within_s=None, panel_id=None):
        return tier, at_panel

    async def enqueue(_db, *, user_id_fallback, panel_id, action_type, payload, exact=False):
        queued.append((panel_id, payload["message"]))
        return {"action_id": "a1"}

    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", actor)
    monkeypatch.setattr(presence, "panel_presence_tier", tier_of)
    monkeypatch.setattr(mcp_server, "_enqueue_panel_tool", enqueue)

    async def call(**args):
        return await mcp_server._execute_tool(None, "panel_announce", {"_user_id": "casey", **args})

    return call, queued


@pytest.mark.asyncio
async def test_announce_full_text_only_where_the_member_is_signed_in(monkeypatch):
    """Control run: with ``_announce_text_for`` returning ``message`` unconditionally, the three refusals below were queued."""
    call, queued = _announce_rig(monkeypatch, tier=presence.TIER_OWNER, at_panel=PANEL_A)
    assert (await call(message="your results are in", panel_id=PANEL_A))["ok"] is True
    assert queued == [(PANEL_A, "your results are in")]
    queued.clear()
    for target in (PANEL_B, "all", None):                       # another panel, every panel, the default (= all)
        res = await call(message="your results are in", **({"panel_id": target} if target else {}))
        assert res["ok"] is False and res["error"] == "not_announced" and "message" not in res
    assert queued == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", [presence.TIER_BOUND_GUEST, presence.TIER_ABSENT])
async def test_announce_on_a_panel_the_member_is_not_at_says_only_the_household_safe_line(monkeypatch, tier):
    """Control: the owner-tier test above (same rig) shows the full text IS announced when the tier allows it."""
    call, queued = _announce_rig(monkeypatch, tier=tier, at_panel=PANEL_A if tier != presence.TIER_ABSENT else None)
    assert (await call(message="your results are in", panel_id=PANEL_A))["ok"] is False
    res = await call(message="your results are in", guest_safe_message="Dinner is ready", panel_id=PANEL_A)
    assert res["ok"] is True and res["message"] == "Dinner is ready"
    assert (await call(message="x", guest_safe_message="Dinner is ready"))["ok"] is True          # every panel
    assert queued == [(PANEL_A, "Dinner is ready"), ("all", "Dinner is ready")]


@pytest.mark.asyncio
async def test_an_unidentified_actor_never_gets_the_owner_tier(monkeypatch):
    """Control run: with the ``is_unidentified`` check removed, the guest's full text was queued."""
    call, queued = _announce_rig(monkeypatch, tier=presence.TIER_OWNER, at_panel=PANEL_A)
    res = await mcp_server._execute_tool(None, "panel_announce", {"_user_id": "guest", "message": "hello", "panel_id": PANEL_A})
    assert res["ok"] is False and queued == []


def _presence_rows(monkeypatch, rows):
    """The real ``panel_presence_tier`` over fake fresh-session rows (freshest first, as its ORDER BY returns them)."""
    from contextlib import asynccontextmanager

    class _Cur:
        async def fetchall(self):
            return [dict(r) for r in rows]

    class _Db:
        @asynccontextmanager
        async def execute(self, *_a, **_k):
            yield _Cur()

    @asynccontextmanager
    async def _db():
        yield _Db()

    monkeypatch.setattr(presence, "_get_compat_db", _db)


@pytest.mark.asyncio
async def test_announce_checks_the_target_panels_own_session(monkeypatch):
    """The member is fresh on panel A AND fresher on panel B: an announcement to A is theirs (it was refused when only the
    freshest panel counted). CONTROL: with no fresh session of theirs on A (only B), the full text to A is refused as before.
    Control Cfresh (``panel_presence_tier(user_id)`` with no panel): the first assertion fails."""
    queued = []

    async def actor(_db, _name, args, _ctx):
        return {"user_id": "casey", "role": "member", "explicit": True, "source": "test"}

    async def enqueue(_db, *, user_id_fallback, panel_id, action_type, payload, exact=False):
        queued.append((panel_id, payload["message"]))
        return {"action_id": "a1"}

    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", actor)
    monkeypatch.setattr(mcp_server, "_enqueue_panel_tool", enqueue)
    _presence_rows(monkeypatch, [{"panel_id": PANEL_B, "user_id": "casey"}, {"panel_id": PANEL_A, "user_id": "casey"}])
    res = await mcp_server._execute_tool(None, "panel_announce", {"message": "your results are in", "panel_id": PANEL_A})
    assert res["ok"] is True and queued == [(PANEL_A, "your results are in")]
    queued.clear()
    _presence_rows(monkeypatch, [{"panel_id": PANEL_B, "user_id": "casey"}])
    res = await mcp_server._execute_tool(None, "panel_announce", {"message": "your results are in", "panel_id": PANEL_A})
    assert res["ok"] is False and res["error"] == "not_announced" and queued == []


@pytest.mark.asyncio
async def test_an_announce_for_one_panel_is_never_redirected_to_another(monkeypatch):
    """Addressed to panel A with no session there: nothing is queued anywhere and the caller is told, even though panel B
    (another member's) is in the foreground. CONTROL: with a session on A, the same call queues on A only.
    Control run: with ``exact=True`` dropped from the announce's enqueue, the line was queued on panel B for "robin"."""
    import ui_orchestrator

    sessions = {PANEL_B: "robin"}
    queued = []

    class _Cur:
        def __init__(self, row):
            self.row = row

        async def fetchone(self):
            return self.row

    class _Db:
        async def execute(self, sql, params=()):
            if "WHERE panel_id = ?" in sql:
                uid = sessions.get(params[0])
                return _Cur({"user_id": uid} if uid else None)
            if "is_foreground = 1" in sql:
                return _Cur({"user_id": "robin", "panel_id": PANEL_B})
            return _Cur(None)

    async def actor(_db, _name, args, _ctx):
        return {"user_id": "casey", "role": "member", "explicit": True, "source": "test"}

    async def away(user_id, within_s=None, panel_id=None):
        return presence.TIER_BOUND_GUEST, None

    async def enqueue_ui_action(_db, *, user_id, action_type, payload, requested_by, panel_id, **_kw):
        queued.append((panel_id, user_id, payload["message"]))
        return {"action_id": "a1"}

    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", actor)
    monkeypatch.setattr(presence, "panel_presence_tier", away)
    monkeypatch.setattr(ui_orchestrator, "enqueue_ui_action", enqueue_ui_action)
    args = {"message": "your results are in", "guest_safe_message": "Dinner is ready", "panel_id": PANEL_A}
    res = await mcp_server._execute_tool(_Db(), "panel_announce", dict(args))
    assert res["ok"] is False and res["error"] == "panel_unavailable" and queued == []
    sessions[PANEL_A] = "casey"
    res = await mcp_server._execute_tool(_Db(), "panel_announce", dict(args))
    assert res["ok"] is True and queued == [(PANEL_A, "casey", "Dinner is ready")]


class _PollDb:
    """Just enough of the DB for ``GET /actions/pending``: the panel's session owner and the queued rows."""

    def __init__(self, rows):
        self.rows, self.skipped = rows, []

    async def execute(self, sql, params=()):
        if "status = 'skipped', error_code = 'presence_lapsed'" in sql:
            self.skipped.append(params[-1])          # update_ui_actions: (owner, id)
        rows = self.rows if "FROM ui_actions" in sql and sql.lstrip().startswith(("SELECT", "WITH")) else []   # the poll's select
        owner = {"user_id": "casey"} if "FROM ui_panel_sessions" in sql else None

        class _C:
            async def fetchone(self_inner):
                return owner

            async def fetchall(self_inner):
                return rows

        return _C()

    async def commit(self):
        return None


async def _queued_announce(monkeypatch, *, guest_safe=None):
    """The real announce tool, member fresh on PANEL_A at ENQUEUE: the queued row it would write."""
    from routers import ui_actions  # noqa: F401 - imported for the poll below

    rows = []

    async def actor(_db, _name, args, _ctx):
        return {"user_id": "casey", "role": "member", "explicit": True, "source": "test"}

    async def enqueue(_db, *, user_id_fallback, panel_id, action_type, payload, exact=False):
        rows.append({"id": "act-1", "user_id": "casey", "panel_id": panel_id, "chat_session_id": None, "action_type": action_type,
                     "payload": json.dumps(payload), "status": "queued", "requires_confirmation": 0,
                     "confirmation_token": None, "retry_count": 0, "max_retries": 3, "created_at": "t", "updated_at": "t"})
        return {"action_id": "act-1"}

    async def at_a(user_id, within_s=None, panel_id=None):
        return presence.TIER_OWNER, PANEL_A

    monkeypatch.setattr(mcp_server, "_resolve_mcp_actor", actor)
    monkeypatch.setattr(mcp_server, "_enqueue_panel_tool", enqueue)
    monkeypatch.setattr(presence, "panel_presence_tier", at_a)
    args = {"message": "your results are in", "panel_id": PANEL_A, **({"guest_safe_message": guest_safe} if guest_safe else {})}
    assert (await mcp_server._execute_tool(None, "panel_announce", args))["ok"] is True
    return rows


async def _poll(monkeypatch, rows, presence_now):
    from routers import ui_actions

    async def allow(*_a, **_k):
        return None

    monkeypatch.setattr(ui_actions, "require_feature_access", allow)
    monkeypatch.setattr(ui_actions, "_authorize_panel", allow)
    monkeypatch.setattr(presence, "panel_presence_tier", presence_now)
    db = _PollDb(rows)
    out = await ui_actions.get_pending_ui_actions(panel_id=PANEL_A, limit=20, user={"user_id": "casey"}, db=db)
    return out["actions"], db


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["gone", "unreadable"])
async def test_a_queued_announcement_is_rechecked_at_delivery(monkeypatch, later):
    """Present at ENQUEUE, gone (or presence unreadable) at DELIVERY: the member's text is never handed to the panel and the row
    is skipped. CONTROL: still present at delivery -> delivered as queued, scope keys stripped.
    Control Cdeliver (the ``_scoped_announce_ok`` call removed from the poll): the gone case delivered the text."""
    rows = await _queued_announce(monkeypatch)

    async def still_there(user_id, within_s=None, panel_id=None):
        return presence.TIER_OWNER, PANEL_A

    actions, _db = await _poll(monkeypatch, [dict(r) for r in rows], still_there)
    assert [a["payload"] for a in actions] == [{"message": "your results are in"}]           # control

    async def gone(user_id, within_s=None, panel_id=None):
        if later == "unreadable":
            raise RuntimeError("invented")
        return presence.TIER_ABSENT, None

    actions, db = await _poll(monkeypatch, [dict(r) for r in rows], gone)
    assert actions == [] and db.skipped == ["act-1"]


@pytest.mark.asyncio
async def test_a_queued_announcement_falls_back_to_its_household_safe_line_at_delivery(monkeypatch):
    """The enqueue rule, at delivery: member gone -> the caller's household-safe line, never the member's text."""
    rows = await _queued_announce(monkeypatch, guest_safe="Dinner is ready")

    async def gone(user_id, within_s=None, panel_id=None):
        return presence.TIER_ABSENT, None

    actions, db = await _poll(monkeypatch, [dict(r) for r in rows], gone)
    assert [a["payload"] for a in actions] == [{"message": "Dinner is ready"}] and db.skipped == []


@pytest.mark.asyncio
async def test_a_pin_challenge_to_an_alias_reaches_the_joined_panel_and_a_scoped_payload_does_not():
    """A browser that connected as an alias but joined its registered panel's channel still gets a TRANSIENT push (a PIN
    challenge) sent to the alias. CONTROL: a scoped payload to the same alias (default, not transient) reaches nobody, and the
    transient push never reaches another panel or a desktop. Control Calias (no alias route): the first assertion fails."""
    bc = push.PushBroadcaster()
    joined, other, desk = _WS(), _WS(), _WS()
    await bc.connect_panel(joined, PANEL_A, alias="panel_invented_alias")
    await bc.connect_panel(other, PANEL_B)
    await bc.connect(desk, "all", user_id="member-1")
    n = await bc.broadcast_to_panel("panel_invented_alias", "ui_action",
                                    {"action": {"action_type": "panel_request_auth", "payload": {"challenge_id": "c1"}}},
                                    transient=True)
    assert n == 1 and [(f["channel"], f["data"]["action"]["action_type"]) for f in joined.got()] == \
        [(f"panel_{PANEL_A}", "panel_request_auth")]
    assert other.got() == [] and desk.got() == []
    assert await bc.broadcast_to_panel("panel_invented_alias", "ui_action", {"action": {"action_type": "show_card"}}) == 0
    assert len(joined.got()) == 1 and other.got() == [] and desk.got() == []
    bc.disconnect(joined, f"panel_{PANEL_A}")                     # gone: the alias goes with it
    assert await bc.broadcast_to_panel("panel_invented_alias", "ui_action", {"x": 1}, transient=True) == 0


@pytest.mark.asyncio
async def test_the_queue_time_frame_carries_no_member_id_but_the_stored_row_does(monkeypatch):
    """The immediate push at queue time: the panel's frame has neither ``scope_member`` nor ``guest_safe_message``. CONTROL:
    the stored queued row keeps both, so the delivery re-check can still run. Control Cstrip (the frame = the full message):
    the first assertion fails."""
    import ui_orchestrator

    stored = []

    class _Db:
        async def execute(self, sql, params=()):
            if sql.lstrip().startswith("INSERT INTO ui_actions"):
                stored.append(json.loads(params[6]))

            class _C:
                async def fetchone(self_inner):
                    return None

            return _C()

        async def commit(self):
            return None

    bc = push.PushBroadcaster()
    panel, desk = _WS(), _WS()
    await bc.connect_panel(panel, PANEL_A)
    await bc.connect(desk, "all", user_id="member-1")
    monkeypatch.setattr(ui_orchestrator, "broadcaster", bc)
    payload = {"message": "your results are in", "scope_member": "member-1", "guest_safe_message": "Dinner is ready"}
    await ui_orchestrator.enqueue_ui_action(_Db(), user_id="member-1", action_type="panel_announce", payload=payload,
                                            requested_by="test", panel_id=PANEL_A)
    frames = panel.got()
    assert len(frames) == 1 and frames[0]["data"]["payload"] == {"message": "your results are in"}
    assert "member-1" not in json.dumps(frames[0]["data"]["payload"])
    assert stored == [payload] and desk.got() == []                                       # control: the row keeps them


@pytest.mark.asyncio
async def test_a_handoff_card_to_an_aliased_panel_reaches_the_joined_socket_only(monkeypatch):
    """``auth_handoff._notify_panel`` (a secret-free status view, no member id or words) is transient like the PIN prompt: sent to
    an alias it still reaches the socket that connected as that alias. CONTROL: no other panel and no desktop gets it.
    Control Chandoff (``transient`` dropped from ``_notify_panel``): the first assertion fails."""
    import auth_handoff

    bc = push.PushBroadcaster()
    joined, other, desk = _WS(), _WS(), _WS()
    await bc.connect_panel(joined, PANEL_A, alias="panel_invented_alias")
    await bc.connect_panel(other, PANEL_B)
    await bc.connect(desk, "all", user_id="member-1")
    monkeypatch.setattr(push, "broadcaster", bc)
    view = {"id": "h1", "kind": "music", "provider": "invented", "status": "done", "detail": "", "reason": "",
            "expires_at": 0.0, "expires_in": 0}
    await auth_handoff._notify_panel("panel_invented_alias", view, wake=False)
    got = joined.got()
    assert [(f["channel"], f["data"]["action"]["action_type"]) for f in got] == [(f"panel_{PANEL_A}", "handoff_update")]
    assert other.got() == [] and desk.got() == []

def test_the_pin_challenge_is_the_transient_push():
    import inspect

    from routers import panel_auth

    src = inspect.getsource(panel_auth.create_pin_challenge_internal)
    assert "transient=True" in src

def test_the_content_rule_is_the_spoken_briefs():
    assert presence.message_for_tier(presence.TIER_OWNER, "full", "safe") == "full"
    assert presence.message_for_tier(presence.TIER_BOUND_GUEST, "full", "safe") == "safe"
    assert presence.message_for_tier(presence.TIER_BOUND_GUEST, "full", None) is None
    assert presence.message_for_tier(presence.TIER_ABSENT, "full", "safe") is None


# -- a per-member playlist is not listed for the panel on its own ---------------------------------------------------------

@pytest.mark.asyncio
async def test_the_panel_listing_leaves_out_per_member_playlists(monkeypatch):
    """Control: the member call in this test returns all three rows (run with the filter removed, the panel call did too)."""
    import music_discovery
    import music_service
    from routers import music

    rows = [{"name": "Road trip", "uri": "u1"}, {"name": music_discovery.DISCOVERY_PLAYLIST_NAME, "uri": "u2"},
            {"name": music_discovery.playlist_name_for_user("casey"), "uri": "u3"}]

    async def listing():
        return [dict(r) for r in rows]

    monkeypatch.setattr(music_service, "list_playlists", listing)
    panel = await music.music_playlists(user={"user_id": "guest", "role": "guest", "panel_id": PANEL_A})
    assert [p["uri"] for p in panel["playlists"]] == ["u1", "u2"]
    member = await music.music_playlists(user={"user_id": "casey", "role": "member"})
    assert [p["uri"] for p in member["playlists"]] == ["u1", "u2", "u3"]
