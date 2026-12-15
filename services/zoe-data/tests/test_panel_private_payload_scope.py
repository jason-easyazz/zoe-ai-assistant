"""Scoped cards go to their own panel only.

A payload addressed to one panel is sent on that panel's own push channel and nowhere else; a panel with no live socket
gets nothing over push (its durable queue or its own poll picks the work up). Household-wide events still reach every
screen. Real ``PushBroadcaster``, three sockets: panel A, panel B, a signed-in desktop.
"""
from __future__ import annotations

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

    async def enqueue(_db, *, user_id_fallback, panel_id, action_type, payload):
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

    async def enqueue(_db, *, user_id_fallback, panel_id, action_type, payload):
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
