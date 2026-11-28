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

