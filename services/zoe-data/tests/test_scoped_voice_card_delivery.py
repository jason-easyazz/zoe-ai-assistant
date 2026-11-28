"""A scoped voice card is sent panel-direct only: it never waits in the durable per-panel queue.

Uses the ``voice_command`` rig of ``test_voice_session`` (real identity block, faked lanes).
"""
from __future__ import annotations

import sys
import types

import pytest

import routers.voice_tts as v
import ui_orchestrator
from test_voice_session import CAL_RESULT, PANEL_ID, _claim, _clean, _on, _private_cards, _wire  # noqa: F401 (_clean: autouse)

pytestmark = pytest.mark.ci_safe


def _panel_offline(monkeypatch):
    class Off:
        async def broadcast(self, *_a, **_k):
            return 0

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=Off()))


@pytest.mark.asyncio
async def test_a_verified_members_read_shows_on_their_panel_and_is_not_queued(monkeypatch):
    """Control: the panel-offline test below is this one's control for the queue half (same rig, queue helper counted)."""
    _on(monkeypatch)
    run, rec = _wire(monkeypatch)
    await run(_claim())
    cards = _private_cards(rec)
    assert len(cards) == 1 and [i["text"] for i in cards[0]["items"]] == ["Dentist", "Dinner"]
    assert {c for (c, t, _d) in rec["frames"] if t == "voice_card"} == {f"panel_{PANEL_ID}"}
    assert rec["legacy_ui"] == 0


@pytest.mark.asyncio
async def test_an_undelivered_scoped_read_is_dropped_not_queued(monkeypatch):
    """Control run: with the ``and not _vs_scoped_read`` condition removed in ``voice_command``, ``legacy_ui`` was 1."""
    run, rec = _wire(monkeypatch, panel_user="casey")
    _panel_offline(monkeypatch)
    resp = await run({})
    assert resp["reply"].startswith("You have 2 events today")        # still spoken
    assert rec["resolver_users"] == ["casey"] and rec["legacy_ui"] == 0


@pytest.mark.asyncio
async def test_an_undelivered_household_answer_still_uses_the_queue(monkeypatch):
    """The control for the test above: a non-scoped answer on the same offline panel takes the queued path as before."""
    run, rec = _wire(monkeypatch, panel_user="casey")
    _panel_offline(monkeypatch)

    async def resolve(text, user_id, *, context=None, db=None, **_kw):
        return {"handled": True, "spoken_summary": "It is 20 degrees.", "intent": {"domain": "weather", "action": "current"},
                "cards": []}

    monkeypatch.setitem(sys.modules, "skybridge_service", types.SimpleNamespace(
        resolve_skybridge_request=resolve, classify_skybridge_intent=lambda *_a, **_k: None))
    await run({}, text="what's the weather")
    assert rec["legacy_ui"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", ["_broadcast_calendar_ui", "_broadcast_reminder_ui"])
async def test_a_scoped_read_out_is_pushed_to_its_panel_and_never_enqueued(monkeypatch, helper):
    """Control run: with the enqueue block restored in ``_broadcast_calendar_ui``, ``queued`` was non-empty and this failed."""
    monkeypatch.delenv("ZOE_SKYBRIDGE_ONLY", raising=False)
    sent, queued = [], []

    class B:
        async def broadcast(self, channel, etype, data, user_id=None):
            sent.append((channel, data["action"]["action_type"]))
            return 1

    async def enqueue(*a, **k):
        queued.append(k)

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=B(), panel_channel=v._panel_channel))
    monkeypatch.setattr(ui_orchestrator, "enqueue_ui_action", enqueue)
    await getattr(v, helper)("panel-a", "Check-up at 9", turn_key="t1")
    assert sent == [("panel_panel-a", "panel_navigate"), ("panel_panel-a", "show_card")]
    assert queued == []
