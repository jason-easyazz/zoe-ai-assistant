"""The panel's new-event card (``panel_event_card``, flag ``ZOE_PANEL_EVENT_CARD``): spoken edits, the server-owned auto-add
deadline, one save per card, the undo window, and the routes the card calls. Invented words only; no network, no database.

Each rule has a negative control in the same test (the broken shape is driven and must go the other way) or a sibling test.
"""
from __future__ import annotations

import asyncio
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import panel_event_card as pec  # noqa: E402
import panel_form_state  # noqa: E402
import write_receipts  # noqa: E402

pytestmark = pytest.mark.ci_safe

PANEL = "panel-test"
OWNER = "member-test"
FIELDS = {"title": "Sersha's recital", "location": "the town hall", "notes": "", "time": "15:00", "date": "2026-12-10"}


# ── spoken edits ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("said,field,value", [
    ("change the spelling of sersha to Saoirse", "title", "Saoirse's recital"),
    ("Correct the spelling of Sersha to saoirse.", "title", "Saoirse's recital"),      # no capitals heard: keeps the word's own
    ("Sersha is spelled Saoirse", "title", "Saoirse's recital"),
    ("that's S-A-O-I-R-S-E", "title", "Saoirse's recital"),                             # letter by letter, joined
    ("spell it Saoirse", "title", "Saoirse's recital"),
    ("fix the spelling of town to Towne", "location", "the Towne hall"),
])
def test_spelling_fix_changes_the_one_field(said, field, value):
    turn = pec.parse_card_utterance(said, FIELDS)
    assert turn is not None and turn.updates == {field: value}
    assert value in turn.reply                    # the short confirmation says the new value


def test_spelling_keeps_capitals_as_heard():
    turn = pec.parse_card_utterance("change the spelling of recital to ReCital", FIELDS)
    assert turn.updates == {"title": "Sersha's ReCital"}


def test_spelling_absent_or_in_two_fields_asks_and_changes_nothing():
    gone = pec.parse_card_utterance("change the spelling of banana to apple", FIELDS)
    assert gone is not None and gone.updates == {} and "banana" in gone.reply
    both = dict(FIELDS, location="Sersha's house")
    two = pec.parse_card_utterance("change the spelling of sersha to Saoirse", both)
    assert two is not None and two.updates == {} and "more than one place" in two.reply
    # control: the same words with the word in ONE field do change it
    assert pec.parse_card_utterance("change the spelling of sersha to Saoirse", FIELDS).updates


@pytest.mark.parametrize("said,expect", [
    ("change the time to 4", {"time": "16:00"}),              # a bare hour keeps the afternoon the card was in
    ("change the time to 9am", {"time": "09:00"}),
    ("make it Friday", {"date": "2026-12-11"}),
    ("move it to the 12th", {"date": "2026-12-12"}),
    ("make it an hour and a half", {"duration": "90"}),
    ("it's at the Community Hall", {"location": "the Community Hall"}),
    ("call it Piano Night", {"title": "Piano Night"}),
    ("make it a work event", {"category": "work"}),
])
def test_field_edits(monkeypatch, said, expect):
    import intent_router
    from datetime import date

    real = intent_router._parse_date
    monkeypatch.setattr(intent_router, "_parse_date", lambda raw, today=None: real(raw, today=today or date(2026, 12, 8)))
    turn = pec.parse_card_utterance(said, FIELDS)
    assert turn is not None and turn.updates == expect


def test_unrelated_sentence_starting_event_is_not_swallowed():
    assert pec.parse_card_utterance("event planning is hard", FIELDS) is None
    assert pec.parse_card_utterance("what is the weather", FIELDS) is None
    # control: the OLD form's parser (flag off, unchanged) still swallows it as a title, lower-cased
    from routers.voice_tts import _parse_voice_form_field

    assert _parse_voice_form_field("Event planning is hard", "calendar_event") == {"title": "planning is hard"}


def test_card_yes_no_and_undo_words():
    assert pec.is_extra_confirm("That's right.") and pec.is_extra_confirm("add it")
    assert not pec.is_extra_confirm("that's right?") and not pec.is_extra_confirm("add it to the shopping list")
    assert pec.is_extra_cancel("No.") and pec.is_extra_cancel("never") is False
    assert pec.is_undo("Undo that") and pec.is_undo("no, cancel that") and not pec.is_undo("undo the dishes")


# ── the card's data ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_auto_add_only_when_day_and_time_were_said():
    said = pec.build_card({"title": "Quiz night", "time": "4pm"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    assert said["card"]["auto_ok"] is True and said["card"]["defaulted"] == ["category"]
    no_day = pec.build_card({"title": "Quiz night"}, "2026-12-08", "16:00", date_said=False, time_said=True)
    no_time = pec.build_card({"title": "Quiz night"}, "2026-12-10", "", date_said=True, time_said=False)
    bare = pec.build_card({"title": "Friday"}, "2026-12-11", "16:00", date_said=True, time_said=True)
    assert [c["card"]["auto_ok"] for c in (no_day, no_time, bare)] == [False, False, False]
    assert "date" in no_day["card"]["defaulted"] and "time" in no_time["card"]["defaulted"]


def test_spoken_line_says_what_happens_and_never_added(monkeypatch):
    import intent_router

    monkeypatch.setattr(intent_router, "_spoken_day", lambda iso: "Thursday")
    auto = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    wait = pec.build_card({"title": "Quiz night"}, "2026-12-10", "", date_said=True, time_said=False)
    assert pec.card_reply(auto) == "Quiz night, Thursday at 4 PM. I'll add that unless you change it."
    assert "say yes" in pec.card_reply(wait)
    for line in (pec.card_reply(auto), pec.card_reply(wait), pec.NOT_SAVED_LINE):
        assert "added" not in line.lower().replace("haven't added", "")


# ── deadline, saves, undo ────────────────────────────────────────────────────────────────────────────────────────────────────
class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    monkeypatch.setattr(pec, "_RECENT", {})
    monkeypatch.setattr(pec, "schedule", lambda *_a, **_k: None)     # the tests drive the deadline loop themselves
    monkeypatch.setenv(pec.ENV, "1")
    write_receipts.reset()
    sent: list = []
    made: list = []

    class _B:
        async def broadcast(self, channel, event, data):
            sent.append(data["action"])

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_B(), panel_channel=lambda p: f"panel_{p}"))

    async def _execute_intent(intent, user_id):
        made.append((user_id, intent.name, dict(intent.slots)))
        if str(intent.slots.get("title") or "").strip().lower() == "friday":
            return "What should I call it?"          # the door refuses a bare day word: no row, no receipt
        eid = f"ev-{len(made)}"
        write_receipts.record(user_id, "calendar", eid, "create_event_record")
        return f"Added {intent.slots['title']} to your calendar."

    import intent_router

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    return types.SimpleNamespace(sent=sent, made=made)


def _open(clock, *, auto=True, title="Quiz night", speak_s=2.0):
    data = pec.build_card({"title": title}, "2026-12-10", "16:00" if auto else "", date_said=True, time_said=auto)
    slots = {k: v for k, v in data.items() if k != "card"}
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, slots, owner_user_id=OWNER)
    pec.arm(PANEL, data, speak_s=speak_s, now=clock())
    return data["card"]["form_id"]


async def _run_until(fid, clock, until):
    async def _sleep(dt):
        clock.t += dt
        if clock.t > until:
            raise TimeoutError
    try:
        await pec._deadline(PANEL, fid, sleep=_sleep, clock=clock)
    except TimeoutError:
        return False
    return True


def test_deadline_saves_once_through_the_confirm_path(world):
    clock = _Clock()
    fid = _open(clock)
    start = clock.t
    assert asyncio.run(_run_until(fid, clock, start + 30)) is True
    assert len(world.made) == 1 and world.made[0][:2] == (OWNER, "calendar_create")
    # not before the line was said + the margin + the wait (2 + 1 + 5 s)
    assert clock.t - start >= 2.0 + pec.SPEECH_MARGIN_S + pec.AUTO_ADD_WAIT_S - 0.01
    assert panel_form_state.get_active_form(PANEL) is None
    closes = [a for a in world.sent if a["action_type"] == "panel_close_action_form"]
    assert closes and closes[-1]["payload"]["saved"] is True and closes[-1]["payload"]["undo_ms"] == 8000
    # a second confirm (a late tap, a spoken yes) is a no-op
    again = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert again.already and len(world.made) == 1


def test_an_edit_restarts_the_wait_and_the_edited_value_is_saved(world, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(pec, "time", types.SimpleNamespace(monotonic=clock))
    fid = _open(clock, speak_s=0.0)
    clock.t += pec.SPEECH_MARGIN_S + pec.AUTO_ADD_WAIT_S - 1.0       # one second before it would add itself
    entry = panel_form_state.get_active_form(PANEL)
    reply = asyncio.run(pec.apply_spoken(PANEL, entry, "call it Piano Night"))
    assert reply == "Title is now Piano Night."
    assert not pec.due(entry, clock.t + 1.5)                           # control: without the restart it would be due now
    assert pec.due(entry, clock.t + pec.AUTO_ADD_WAIT_S)
    assert asyncio.run(_run_until(fid, clock, clock.t + 30)) is True
    assert world.made[-1][2]["title"] == "Piano Night"


def test_a_pause_holds_the_deadline(world):
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    pec.touch(PANEL, fid, paused=True, now=clock.t)
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is False and world.made == []
    pec.touch(PANEL, fid, paused=False, now=clock.t)
    assert asyncio.run(_run_until(fid, clock, clock.t + 30)) is True and len(world.made) == 1


def test_cancel_discards(world):
    clock = _Clock()
    fid = _open(clock)
    panel_form_state.clear_active_form(PANEL)      # what a spoken cancel, the Cancel button and the backdrop all do
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True and world.made == []
    assert asyncio.run(pec.save_card(PANEL, form_id=fid)).already


def test_a_guessed_field_blocks_auto_add(world):
    clock = _Clock()
    fid = _open(clock, auto=False)
    assert panel_form_state.get_active_form(PANEL)["save_at"] is None
    assert asyncio.run(_run_until(fid, clock, clock.t + 120)) is True and world.made == []
    # a person can still add it
    assert asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER)).saved


def test_a_refused_save_keeps_the_card_and_never_retries_by_itself(world):
    clock = _Clock()
    fid = _open(clock, title="Friday")
    entry = panel_form_state.get_active_form(PANEL)
    entry["auto_ok"], entry["save_at"] = True, clock.t      # force the deadline to try (a bare title never auto-adds anyway)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER, source="auto"))
    assert not out.saved and out.line == "What should I call it?"
    back = panel_form_state.get_active_form(PANEL)
    assert back is not None and back["auto_ok"] is False and back["form_id"] == fid
    assert any(a["payload"].get("field") == "_status" for a in world.sent)


class _Cur:
    def __init__(self, row):
        self.row = row

    async def fetchone(self):
        return self.row


def _undo_world(monkeypatch, rows):
    import calendar_service

    deleted: list = []

    class _Db:
        async def execute(self, sql, params):
            return _Cur(rows.get(params[0]))

    @asynccontextmanager
    async def _ctx():
        yield _Db()

    async def _spoken_delete(db, *, event_id, user_id, deleted_at, owner=None, visibility=None, stamps_at=None):
        deleted.append((event_id, user_id))

    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(get_db_ctx=_ctx))
    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _spoken_delete)
    monkeypatch.setattr(calendar_service, "stamps_now", lambda: None)
    return deleted


def test_undo_deletes_exactly_the_event_just_created(world, monkeypatch):
    clock = _Clock()
    fid = _open(clock)
    write_receipts.record(OWNER, "calendar", "ev-older", "create_event_record")    # an earlier event: never touched
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert out.saved and out.event_id == "ev-1"
    rows = {"ev-1": {"user_id": OWNER, "visibility": "family", "title": "Quiz night"},
            "ev-older": {"user_id": OWNER, "visibility": "family", "title": "Old"}}
    deleted = _undo_world(monkeypatch, rows)
    assert pec.undo_applies(PANEL, "undo that")
    assert asyncio.run(pec.undo_recent(PANEL)) is True
    assert deleted == [("ev-1", OWNER)]
    assert asyncio.run(pec.undo_recent(PANEL)) is False and deleted == [("ev-1", OWNER)]     # once only


def test_undo_window_and_changed_row_refuse(world, monkeypatch):
    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family", "title": "Quiz night"}})
    import time as _t

    late = _t.monotonic() + pec.UNDO_WINDOW_S + 60
    assert asyncio.run(pec.undo_recent(PANEL, now=late)) is False and deleted == []
    # a row whose title changed since (not the event the strip offered) is never deleted
    fid2 = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid2, user_id=OWNER))
    deleted2 = _undo_world(monkeypatch, {"ev-2": {"user_id": OWNER, "visibility": "family", "title": "Someone else's"}})
    assert asyncio.run(pec.undo_recent(PANEL)) is False and deleted2 == []


def test_undo_never_while_another_card_is_open(world):
    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert pec.undo_applies(PANEL, "no, cancel that")
    _open(clock)
    assert not pec.undo_applies(PANEL, "no, cancel that")


def test_open_route_re_registration_keeps_the_deadline(world):
    clock = _Clock()
    fid = _open(clock)
    save_at = panel_form_state.get_active_form(PANEL)["save_at"]
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, {"title": "Quiz night"})     # the panel's own /panel/form/open
    e = panel_form_state.get_active_form(PANEL)
    assert e["form_id"] == fid and e["save_at"] == save_at and e["owner_user_id"] == OWNER
    # control: an ordinary form carries no card keys at all
    panel_form_state.set_active_form("panel-other", "calendar_event", {})
    assert "form_id" not in panel_form_state.get_active_form("panel-other")


# ── routes ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_routes_are_404_with_the_flag_off(world, monkeypatch):
    from fastapi import HTTPException

    import routers.ui_actions as ui

    monkeypatch.delenv(pec.ENV, raising=False)
    for fn in (ui.event_card_touch, ui.event_card_undo):
        with pytest.raises(HTTPException) as e:
            asyncio.run(fn(_Req({"panel_id": PANEL}), user={"user_id": OWNER}))
        assert e.value.status_code == 404


def test_flag_off_confirm_of_a_card_type_is_mains_answer(world, monkeypatch):
    import routers.ui_actions as ui

    async def _noop(*_a, **_k):
        return 0

    monkeypatch.setattr(ui.broadcaster, "broadcast", _noop)
    monkeypatch.delenv(pec.ENV, raising=False)
    out = asyncio.run(ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "data": {}}),
                                             user={"user_id": OWNER}, db=None))
    assert "No specific handler" in out["result"] and world.made == []


def test_confirm_route_saves_the_card_once_with_what_is_on_screen(world, monkeypatch):
    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)
    body = {"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": fid, "data": {"title": "Quiz night", "date": "2026-12-11"}}
    out = asyncio.run(ui.confirm_action_form(_Req(body), user={"user_id": OWNER}, db=None))
    assert out["saved"] is True and out["undo_ms"] == 8000
    assert world.made[0][2]["date"] == "2026-12-11"
    again = asyncio.run(ui.confirm_action_form(_Req(body), user={"user_id": OWNER}, db=None))
    assert again["already"] is True and len(world.made) == 1


def test_touch_route_changes_one_field_and_restarts(world):
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)
    out = asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "field": "duration", "value": "90"}),
                                          user={"user_id": OWNER}))
    assert out["auto_ok"] is True and 4000 <= out["save_in_ms"] <= 5000
    assert panel_form_state.get_active_form(PANEL)["slots"]["duration"] == "90"
    with pytest.raises(HTTPException) as e:          # title is said or done on the phone, never typed on the panel
        asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "field": "title", "value": "x"}),
                                        user={"user_id": OWNER}))
    assert e.value.status_code == 400
    panel_form_state.clear_active_form(PANEL)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": OWNER}))
    assert e.value.status_code == 409


def test_speech_seconds_reads_the_wav_length():
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * 24000 * 3)
    assert abs(pec.speech_seconds(buf.getvalue(), "audio/wav", "x") - 3.0) < 0.01
    assert pec.speech_seconds(b"", "audio/mpeg", "one two three four five") == 2.0
