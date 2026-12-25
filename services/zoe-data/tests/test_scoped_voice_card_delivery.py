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
@pytest.mark.parametrize("failure", ["card_import", "classify"])
async def test_a_scoped_read_whose_card_cannot_be_prepared_queues_nothing(monkeypatch, failure):
    """Fail CLOSED: a member's calendar read whose card setup (the ``voice_cards`` import) or classification raises is dropped -
    the private summary and result never reach the durable Skybridge queue. CONTROL: the same read on the healthy path is
    delivered panel-direct as before. Control Cclose (classification inside the card try): ``legacy_ui`` was 1."""
    import voice_session

    _on(monkeypatch)
    run, rec = _wire(monkeypatch)
    await run(_claim())                                                   # control: healthy, delivered
    assert len(_private_cards(rec)) == 1 and rec["legacy_ui"] == 0
    rec["frames"].clear()
    if failure == "card_import":
        monkeypatch.setitem(sys.modules, "voice_cards", None)              # any import of it now raises
    else:
        def boom(**_k):
            raise RuntimeError("invented")

        monkeypatch.setattr(voice_session, "private_read_kind", boom)
    resp = await run(_claim())
    assert resp["reply"].startswith("You have 2 events today")          # still spoken
    assert _private_cards(rec) == [] and rec["legacy_ui"] == 0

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
    await getattr(v, helper)("panel-a", "Check-up at 9", turn_key="t1", deliver_to="casey")
    assert sent == [("panel_panel-a", "panel_navigate"), ("panel_panel-a", "show_card")]
    assert queued == []


def _count_queue(monkeypatch):
    queued = []

    class _Cur:
        async def fetchone(self):
            return None

    class _Db:
        async def execute(self, *_a, **_k):
            return _Cur()

    async def _get_db():
        yield _Db()

    async def _enqueue(_db, **kw):
        queued.append((kw["action_type"], kw["idempotency_key"]))

    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(get_db=_get_db))
    monkeypatch.setattr(ui_orchestrator, "enqueue_ui_action", _enqueue)
    monkeypatch.setattr(v, "_skybridge_only", lambda: False)
    return queued


@pytest.mark.asyncio
@pytest.mark.parametrize("helper,prefix", [("_broadcast_reminder_ui", "voice_reminder"), ("_broadcast_calendar_ui", "voice_calendar")])
async def test_a_scoped_write_with_no_push_subscriber_still_waits_in_the_queue(monkeypatch, helper, prefix):
    """A reminder or event just MADE keeps main's behaviour: with nobody on the push channel its navigation and confirmation
    card are queued for the panel's poll. CONTROL: the same helper for a read-out (durable left off) queues nothing."""
    _panel_offline(monkeypatch)
    queued = _count_queue(monkeypatch)
    await getattr(v, helper)("p1", "Done.", turn_key="t1", durable=True, deliver_to="casey")
    assert queued == [("panel_navigate", f"{prefix}_nav_p1_t1"), ("show_card", f"{prefix}_card_p1_t1")]
    queued.clear()
    await getattr(v, helper)("p1", "You have 2 events today.", turn_key="t2", deliver_to="casey")
    assert queued == []


def test_the_write_call_sites_ask_for_the_queue_and_the_read_outs_do_not():
    import inspect

    src = inspect.getsource(v)
    assert 'summary=reply_text, turn_key=_turn_key, durable=True, deliver_to=_deliver_to)' in src   # quick reminder create / cancel
    assert 'durable=confirmed_intent.name == "calendar_create",' in src                   # confirmed calendar create
    # the dispatched-tier lane asks for it on a write only (pinned end to end below); every other caller is a read-out
    assert src.count("durable=_ui_write, deliver_to=_deliver_to)") == 2
    assert src.count("durable=True, deliver_to=_deliver_to)") + src.count('durable=confirmed_intent.name') == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("domain,kind,write,read", [
    ("calendar", "calendar", "calendar_create", "calendar_show"),
    ("reminders", "reminder", "reminder_create", "reminder_list"),
    ("reminders", "reminder", "reminder_cancel", "reminder_list"),
])
async def test_a_dispatched_write_queues_its_card_and_a_dispatched_read_does_not(monkeypatch, domain, kind, write, read):
    """The tier lane (``_answer_from_tier``) also WRITES: its confirmation card must wait in the queue for a panel with no push
    subscriber, like the quick create / cancel sites. CONTROL: the same lane answering a READ of that domain leaves it off."""
    import expert_dispatch
    import fast_tiers
    import notification_tail
    import transcript_check

    run, _rec = _wire(monkeypatch, panel_user="casey")
    calls = []

    async def ui(*_a, **kw):
        calls.append(kw.get("durable", False))

    monkeypatch.setattr(v, "_broadcast_calendar_ui", ui)
    monkeypatch.setattr(v, "_broadcast_reminder_ui", ui)

    async def same(reply, *_a, **_k):
        return reply

    monkeypatch.setattr(transcript_check, "append_to_reply", same)
    monkeypatch.setattr(notification_tail, "append_to_reply", same)
    for intent, durable in ((write, True), (read, False)):
        async def resolve(*_a, phase=None, **_k):
            if phase != "conversation":
                return None
            return expert_dispatch.DispatchResult(domain=domain, reply="Done.", intent=intent, ui={"kind": kind}, tier="tier1.5")

        monkeypatch.setattr(fast_tiers, "resolve", resolve)
        calls.clear()
        resp = await run({}, text="invented test words")
        assert resp["reply"] == "Done." and calls == [durable], (intent, calls)
