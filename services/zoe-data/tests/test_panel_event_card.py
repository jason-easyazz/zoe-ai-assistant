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

    connected: dict = {}

    class _B:
        async def broadcast(self, channel, event, data):
            sent.append(data["action"])

        def panel_subscriber_count(self, panel_id):
            return connected.get(panel_id, 1)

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
    return types.SimpleNamespace(sent=sent, made=made, connected=connected)


def _open(clock, *, auto=True, title="Quiz night", speak_s=2.0):
    data = pec.build_card({"title": title}, "2026-12-10", "16:00" if auto else "", date_said=True, time_said=auto)
    slots = {k: v for k, v in data.items() if k != "card"}
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, slots, owner_user_id=OWNER)
    pec.arm(PANEL, data, speak_s=speak_s, now=clock())
    return data["card"]["form_id"]


_SEQ: dict = {}


def _show(fid, seq=None, echo=True):
    """The page's next numbered "showing" beat for the card (or one with a given number). A page that is showing the card
    echoes the deadline token the server pushed (``echo``), exactly as the estate does when the token arrives."""
    _SEQ[fid] = _SEQ.get(fid, 0) + 1 if seq is None else seq
    e = panel_form_state.get_active_form(PANEL) or {}
    token = e.get("deadline_token") if echo and e.get("form_id") == fid else None
    return pec.beat(PANEL, fid, _SEQ[fid], "showing", token=token)


async def _run_until(fid, clock, until, showing=True):
    """Drive the card's deadline on a fake clock. ``showing``: the page beats for the card ("still showing") as it runs."""
    if showing:
        _show(fid)

    async def _sleep(dt):
        clock.t += dt
        if showing:
            _show(fid)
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
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER, via="auto"))
    assert not out.saved and out.line == "What should I call it?"
    back = panel_form_state.get_active_form(PANEL)
    assert back is not None and back["auto_ok"] is False and back["form_id"] == fid
    assert any(a["payload"].get("field") == "_status" for a in world.sent)


def _undo_world(monkeypatch, rows):
    import calendar_service

    deleted: list = []

    class _Db:
        async def fetchrow(self, sql, event_id):
            return rows.get(event_id)

    @asynccontextmanager
    async def _ctx():
        yield _Db()

    async def _spoken_delete(db, *, event_id, user_id, deleted_at, owner=None, visibility=None, stamps_at=None):
        deleted.append((event_id, user_id))

    monkeypatch.setattr(pec, "_db_ctx", _ctx)
    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _spoken_delete)
    monkeypatch.setattr(calendar_service, "stamps_now", lambda: None)
    return deleted


def test_undo_deletes_exactly_the_event_just_created(world, monkeypatch):
    clock = _Clock()
    fid = _open(clock)
    write_receipts.record(OWNER, "calendar", "ev-older", "create_event_record")    # an earlier event: never touched
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert out.saved and out.event_id == "ev-1"
    rows = {"ev-1": {"user_id": OWNER, "visibility": "family"}, "ev-older": {"user_id": OWNER, "visibility": "family"}}
    deleted = _undo_world(monkeypatch, rows)
    assert pec.undo_applies(PANEL, "undo that", OWNER)
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is True
    assert deleted == [("ev-1", OWNER)]
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is False and deleted == [("ev-1", OWNER)]     # once only


def test_undo_window_and_a_row_not_the_owners_refuse(world, monkeypatch):
    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})
    import time as _t

    late = _t.monotonic() + pec.UNDO_WINDOW_S + 60
    assert asyncio.run(pec.undo_recent(PANEL, OWNER, now=late)) is False and deleted == []
    fid2 = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid2, user_id=OWNER))
    deleted2 = _undo_world(monkeypatch, {"ev-2": {"user_id": "member-other", "visibility": "family"}})
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is False and deleted2 == []


# ── blocker 1: Undo follows the Confirm owner rule ───────────────────────────────────────────────────────────────────────────
def test_undo_is_owner_only(world, monkeypatch):
    """Owner decision 2026-12-08 ("only who added it"): member A saves; member B and a guest are refused (tap 403) and the event
    stays undoable by A; A undoes it. A guest's own save: a guest caller undoes it. Red control: ``undo_owner_ok`` made the
    Confirm rule (``caller_may_act``) -> member B deletes A's event."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})
    for who in ({"user_id": "member-other", "role": "user"}, {"user_id": "guest", "role": "guest"}):
        assert pec.undo_decision(PANEL, "undo that", who["user_id"]) == "refuse"
        assert asyncio.run(pec.undo_recent(PANEL, who["user_id"])) is False
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid}), user=who))
        assert e.value.status_code == 403 and deleted == []
    assert pec.recent(PANEL) is not None                     # still undoable by the one who added it
    assert pec.undo_decision(PANEL, "undo that", OWNER) == "undo"
    out = asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": OWNER, "role": "user"}))
    assert out["undone"] is True and deleted == [("ev-1", OWNER)]
    # a guest's own save: a guest caller may undo it; a member may not
    fid2 = _open(clock)
    panel_form_state.get_active_form(PANEL)["owner_user_id"] = "guest"
    asyncio.run(pec.save_card(PANEL, form_id=fid2, user_id="guest"))
    deleted2 = _undo_world(monkeypatch, {"ev-2": {"user_id": "guest", "visibility": "family"}})
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is False and deleted2 == []
    assert asyncio.run(pec.undo_recent(PANEL, "voice-guest")) is True and deleted2 == [("ev-2", "guest")]


# ── blocker 2: the card's row is the one its OWN turn wrote ─────────────────────────────────────────────────────────────────
def test_an_independent_create_during_the_save_is_never_taken_as_the_cards(world, monkeypatch):
    """Another create of the same title lands while the card's save awaits. Only the card's own turn's receipt is the card's,
    so Undo targets the card's row by id. Red control: the receipt read with ``turn=None`` and no ``r.turn == started.turn``
    -> two candidate rows, no event id, this fails."""
    import intent_router

    gate = asyncio.Event()

    async def _other_create():
        await gate.wait()
        write_receipts.record(OWNER, "calendar", "ev-neighbour", "create_event_record")      # same member, same title, own context

    async def _execute_intent(intent, user_id):
        gate.set()
        for _ in range(3):
            await asyncio.sleep(0)                      # the other create lands during this await
        write_receipts.record(user_id, "calendar", "ev-card", "create_event_record")
        return "Added."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)

    async def scene():
        other = asyncio.create_task(_other_create())     # started outside the card's save: it carries no card turn
        clock = _Clock()
        fid = _open(clock)
        out = await pec.save_card(PANEL, form_id=fid, user_id=OWNER)
        await other
        return out

    out = asyncio.run(scene())
    assert out.saved and out.event_id == "ev-card"
    assert pec.recent(PANEL)["event_id"] == "ev-card"


def test_undo_on_the_real_sqlite_schema_soft_deletes_only_the_cards_row(world, monkeypatch, tmp_path):
    """The REAL migrated ``events`` schema (calendar_scenarios: base DDL + alembic 0052), the REAL create executor and receipt,
    the REAL spoken-delete statement: the card's row is soft-deleted, a neighbour row with the same title is untouched."""
    import sqlite3

    import calendar_scenarios as cs
    import calendar_service
    import database
    import intent_router

    path = str(tmp_path / "z.db")
    cs._migrate(Path(__file__).resolve().parents[1], path)
    con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.create_function("NOW", 0, lambda: "now")
    con.executescript(cs.SEED)
    con.commit()
    log: list = []
    pooled, raw = cs._Pooled(con, log), cs._Raw(con, log)

    @asynccontextmanager
    async def _pooled():
        yield pooled

    @asynccontextmanager
    async def _raw():
        yield raw

    async def _quiet(*_a, **_k):
        return None

    monkeypatch.setattr(database, "get_db_ctx", _pooled)
    monkeypatch.setattr(pec, "_db_ctx", _raw)
    monkeypatch.setattr(intent_router, "_notify_ui_channel", _quiet)
    async def _real_create(intent, user_id):
        return await intent_router._execute_calendar_create_direct(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _real_create)

    async def scene():
        async with _pooled() as db:      # the neighbour: same member, same title, made by another path
            await calendar_service.create_event_record(db, user_id=cs.ANN, title="Quiz night", start_date="2099-06-16",
                                                       start_time="16:00", actor=cs.ANN, stamps_at=None)
        data = pec.build_card({"title": "Quiz night"}, "2099-06-16", "16:00", date_said=True, time_said=True)
        panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, {k: v for k, v in data.items() if k != "card"},
                                         owner_user_id=cs.ANN)
        pec.arm(PANEL, data, speak_s=0.0)
        out = await pec.save_card(PANEL, form_id=data["card"]["form_id"], user_id=cs.ANN)
        assert out.saved and out.event_id
        assert await pec.undo_recent(PANEL, cs.ANN) is True
        return out.event_id

    card_id = asyncio.run(scene())
    rows = {r["id"]: dict(r) for r in con.execute("SELECT id, title, deleted FROM events WHERE title = 'Quiz night'")}
    assert len(rows) == 2 and rows[card_id]["deleted"] == 1
    assert [r["deleted"] for k, r in rows.items() if k != card_id] == [0]


# ── blocker 3: no orphan save when the panel is gone ────────────────────────────────────────────────────────────────────────
def test_a_disconnected_panel_drops_the_card_and_saves_nothing(world):
    """Red control: ``panel_connected`` made to answer True -> the card is saved with nobody watching."""
    world.connected[PANEL] = 0
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True
    assert world.made == [] and panel_form_state.get_active_form(PANEL) is None


def test_a_short_reconnect_blip_still_saves_once(world):
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    world.connected[PANEL] = 0

    async def scene():
        async def _sleep(dt):
            clock.t += dt
            _show(fid)
            if clock.t > 1001.0:
                world.connected[PANEL] = 1          # back inside the grace
            if clock.t > 1100:
                raise TimeoutError
        await pec._deadline(PANEL, fid, sleep=_sleep, clock=clock)

    asyncio.run(scene())
    assert len(world.made) == 1


# ── blocker 4: a new card never inherits the old card's id or deadline ──────────────────────────────────────────────────────
def test_a_second_card_starts_clean_and_the_first_deadline_never_fires_on_it(world):
    """Red control: ``set_active_form`` carrying the card keys over whenever the type matches (or ``_entry`` accepting an
    unarmed card) -> the old deadline saves the new card."""
    clock = _Clock()
    fid_a = _open(clock, speak_s=0.0)
    data_b = pec.build_card({"title": "Piano night"}, "2026-12-11", "17:00", date_said=True, time_said=True)
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, data_b, owner_user_id=OWNER)     # pushed, not yet armed
    e = panel_form_state.get_active_form(PANEL)
    assert "form_id" not in e and "save_at" not in e
    assert asyncio.run(_run_until(fid_a, clock, clock.t + 60)) is True and world.made == []
    # the same card re-registered (an old build's /panel/form/open) keeps its own id and deadline
    pec.arm(PANEL, data_b, speak_s=0.0, now=clock.t)
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, data_b)
    assert panel_form_state.get_active_form(PANEL)["form_id"] == data_b["card"]["form_id"]


def test_registering_a_new_card_cancels_the_old_task(world, monkeypatch):
    cancelled: list = []

    class _T:
        def done(self):
            return False

        def cancel(self):
            cancelled.append(1)

    monkeypatch.setitem(pec._TASKS, PANEL, _T())
    _open(_Clock())
    assert cancelled == [1] and PANEL not in pec._TASKS


def test_undo_never_while_another_card_is_open(world):
    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert pec.undo_applies(PANEL, "no, cancel that", OWNER)
    _open(clock)
    assert not pec.undo_applies(PANEL, "no, cancel that", OWNER)


def test_open_route_re_registration_keeps_the_deadline(world):
    clock = _Clock()
    fid = _open(clock)
    save_at = panel_form_state.get_active_form(PANEL)["save_at"]
    # the panel's own /panel/form/open posts the card's data back, its id included
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, {"title": "Quiz night", "card": {"form_id": fid}})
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


# ── blocker 5: a touch edit needs the card's id and the Confirm owner rule ──────────────────────────────────────────────────
def test_touch_edits_need_the_card_id_and_the_owner_rule(world):
    """Red control: the ``owner_allows`` check dropped from ``event_card_touch`` -> the guest changes the member's card."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)                               # a member's card (owner = OWNER)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "field": "duration", "value": "90"}), user={"user_id": OWNER}))
    assert e.value.status_code == 400                # no card id: refused
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "field": "duration", "value": "90"}),
                                        user={"user_id": "guest", "role": "guest"}))
    assert e.value.status_code == 403 and panel_form_state.get_active_form(PANEL)["slots"].get("duration") != "90"
    with pytest.raises(HTTPException) as e:          # another card's id
        asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": "f-other", "field": "duration", "value": "90"}),
                                        user={"user_id": OWNER}))
    assert e.value.status_code == 409
    out = asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "field": "duration", "value": "90"}),
                                          user={"user_id": "member-other", "role": "user"}))       # a member may, as for Confirm
    assert out["status"] == "ok"


# ── round 3, blocker 2: the deadline needs the page to be showing THAT card ───────────────────────────────────────────────
def test_a_late_showing_beat_after_a_dismissal_never_saves(world):
    """Round 5 P1-1: showing(5) sent, Cancel, dismissed(6) arrives FIRST, then the late showing(5) arrives after the deadline
    began waiting: no save. Red control: a dismissal not final (``_beat_counts`` ignoring ``dismissed``) -> saved."""
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    assert pec.beat(PANEL, fid, 6, "dismissed")             # the dismissal overtakes the showing beat sent before it
    asyncio.run(_run_until(fid, clock, clock.t + pec.AUTO_ADD_WAIT_S + pec.SPEECH_MARGIN_S + 0.2, showing=False))
    assert pec.beat(PANEL, fid, 5, "showing") is True        # the late one lands after the deadline began waiting
    pec.beat(PANEL, fid, 7, "showing")                       # whatever arrives later
    asyncio.run(_run_until(fid, clock, clock.t + 60, showing=False))
    assert world.made == []


def test_a_lost_dismissal_and_no_further_beats_never_saves(world):
    """Round 5 P1-1: the dismissal is lost and the page beats no more: no save (dropped). Red control: any showing beat counts
    (no ``wait_from_seq`` comparison) -> the beat sent before Cancel saves it."""
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    _show(fid, 5)                                            # shown, then Cancel; the dismissed beat never arrives
    assert asyncio.run(_run_until(fid, clock, clock.t + 60, showing=False)) is True
    assert world.made == [] and panel_form_state.get_active_form(PANEL) is None


def test_a_card_still_showing_saves_once(world):
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True
    assert len(world.made) == 1
    assert pec.beat(PANEL, "f-other", 1, "showing") is False  # a beat for another card id counts for nothing


# ── round 5 P1-2 / P1-3: the undo record ───────────────────────────────────────────────────────────────────────────────
def test_an_old_strip_cannot_undo_a_newer_cards_event(world, monkeypatch):
    """Card A saves, card B saves, A's strip is tapped. Only the panel's MOST RECENT save is undoable (one record per panel), so
    A's strip is dead once B saved, even inside A's window: 409, nothing deleted. Red control: the card-id check dropped from
    the undo route / ``undo_recent`` -> B's event is deleted from A's strip."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid_a = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid_a, user_id=OWNER))
    fid_b = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid_b, user_id=OWNER))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"},
                                        "ev-2": {"user_id": OWNER, "visibility": "family"}})
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid_a}), user={"user_id": OWNER, "role": "user"}))
    assert e.value.status_code == 409 and deleted == []
    assert asyncio.run(pec.undo_recent(PANEL, OWNER, form_id=fid_a)) is False and deleted == []
    out = asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid_b}), user={"user_id": OWNER, "role": "user"}))
    assert out["undone"] is True and deleted == [("ev-2", OWNER)]


def test_the_undo_record_holds_no_words_and_goes_at_expiry_and_on_forget(world):
    """Round 5 P1-3. Red controls: the title kept in the record; the sweep removed (an expired record stays); the member clear
    removed from ``forget_redact.clear_calendar_memo``."""
    import forget_redact

    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert set(pec._RECENT[PANEL]) == {"event_id", "user_id", "form_id", "until"}
    assert not any("Quiz" in str(v) for v in pec._RECENT[PANEL].values())
    # expiry: swept on ANY access (another panel's read), and on a new save
    import time as _t

    pec._RECENT[PANEL]["until"] = _t.monotonic() - 1
    assert pec.recent("panel-other") is None and PANEL not in pec._RECENT
    # a forget / member delete clears by member, through the existing in-process cache hook
    fid2 = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid2, user_id=OWNER))
    pec._RECENT["panel-two"] = {"event_id": "ev-x", "user_id": "member-other", "form_id": "f-x", "until": 1e18}
    forget_redact.clear_calendar_memo(OWNER)
    assert PANEL not in pec._RECENT and "panel-two" in pec._RECENT


# ── round 4: one mechanism, the panel's form generation ──────────────────────────────────────────────────────────────────
def test_the_generation_moves_on_every_change_of_open_form_and_not_on_the_same_card(world):
    g0 = panel_form_state.generation(PANEL)
    data = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    pec.register(PANEL, data, owner_user_id=OWNER)
    g1 = panel_form_state.generation(PANEL)
    assert g1 > g0
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, data, owner_user_id=OWNER)     # the same card re-registered
    assert panel_form_state.generation(PANEL) == g1 and pec.still_current(PANEL, data["card"]["form_id"], g1)
    panel_form_state.clear_active_form(PANEL)
    assert panel_form_state.generation(PANEL) > g1 and not pec.still_current(PANEL, data["card"]["form_id"], g1)


def _failing_save(world, monkeypatch, during):
    """A save whose executor fails after ``during`` ran while it awaited."""
    import intent_router

    async def _execute_intent(intent, user_id):
        during()
        await asyncio.sleep(0)
        raise RuntimeError("store down")

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)


def test_a_failed_save_never_resurrects_a_cancelled_card_or_replaces_a_newer_one(world, monkeypatch):
    """Round 4 blocker 3. Red control: the restore made unconditional -> the cancelled card is back / the newer card replaced."""
    clock = _Clock()
    # cancelled while the save awaited: stays gone
    fid = _open(clock)
    _failing_save(world, monkeypatch, lambda: panel_form_state.clear_active_form(PANEL))
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and panel_form_state.get_active_form(PANEL) is None
    errs = [a for a in world.sent if a["payload"].get("field") == "_status"]
    assert errs and errs[-1]["payload"]["form_id"] == fid                    # the panel is told, for THAT card
    # a newer card arrived while the save awaited: it stays
    fid_a = _open(clock)
    newer = {}

    def _newer():
        newer["id"] = _open(clock)

    _failing_save(world, monkeypatch, _newer)
    asyncio.run(pec.save_card(PANEL, form_id=fid_a, user_id=OWNER))
    assert panel_form_state.get_active_form(PANEL)["form_id"] == newer["id"]
    # nothing changed while it awaited: the card comes back, never adding itself again
    fid_b = _open(clock)
    _failing_save(world, monkeypatch, lambda: None)
    asyncio.run(pec.save_card(PANEL, form_id=fid_b, user_id=OWNER))
    e = panel_form_state.get_active_form(PANEL)
    assert e["form_id"] == fid_b and e["auto_ok"] is False


def test_a_guest_cannot_cancel_a_members_card_by_its_id(world):
    """Round 4 blocker 4. Red control: the owner check dropped from ``close_action_form`` -> the guest discards it."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)
    for guest in ({"user_id": "guest", "role": "guest"}, {"user_id": "guest-0001", "role": "guest"}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user=guest, db=None))
        assert e.value.status_code == 403 and panel_form_state.get_active_form(PANEL)["form_id"] == fid
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": "member-other"}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None
    # an old form (no id): main's close, for anyone, unchanged
    panel_form_state.set_active_form(PANEL, "calendar_event", {"title": "x"}, owner_user_id=OWNER)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL}), user={"user_id": "guest", "role": "guest"}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None


def test_a_failed_undo_keeps_the_window_for_a_retry(world, monkeypatch):
    """Round 4 cheap item. Red control: the receipt consumed before the delete -> the retry finds nothing to undo."""
    import calendar_service

    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})
    calls = {"n": 0}
    real = calendar_service.spoken_delete_event_record

    async def _flaky(db, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("blip")
        return await real(db, **kw)

    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _flaky)
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is False and pec.recent(PANEL) is not None
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is True and deleted == [("ev-1", OWNER)] and pec.recent(PANEL) is None


def test_beat_route_is_presence_only(world):
    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock)
    save_at = panel_form_state.get_active_form(PANEL)["save_at"]
    out = asyncio.run(ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "beat": True, "seq": 1, "state": "showing"}),
                                          user={"user_id": "guest", "role": "guest"}))     # a guest panel shows a member's card
    assert out == {"status": "ok", "beat": True}
    e = panel_form_state.get_active_form(PANEL)
    assert e["showing_seq_max"] == 1 and e["save_at"] == save_at                 # not a touch: the wait is not restarted


# ── round 3, blocker 3: a close names its card ──────────────────────────────────────────────────────────────────────────
def test_a_late_close_for_an_older_card_never_clears_a_newer_one(world, monkeypatch):
    """Red control: the id check dropped from ``close_action_form`` -> the newer card is cleared."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid_old = _open(clock)
    fid_new = _open(clock)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid_old}), user={"user_id": OWNER}, db=None))
    assert e.value.status_code == 409 and panel_form_state.get_active_form(PANEL)["form_id"] == fid_new
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid_new}), user={"user_id": OWNER}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None
    # main's close (no id), and any close with the flag off, clears whatever is open, as before
    _open(clock)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL}), user={"user_id": OWNER}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None
    _open(clock)
    monkeypatch.delenv(pec.ENV, raising=False)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": "f-other"}), user={"user_id": OWNER}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None


# ── round 3, blocker 4: bound to its id before anything is awaited ───────────────────────────────────────────────────────
def test_register_binds_the_new_card_and_an_older_card_can_never_arm_on_it(world, monkeypatch):
    cancelled: list = []

    class _T:
        def done(self):
            return False

        def cancel(self):
            cancelled.append(1)

    clock = _Clock()
    data_a = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    data_b = pec.build_card({"title": "Piano night"}, "2026-12-11", "17:00", date_said=True, time_said=True)
    pec.register(PANEL, data_a, owner_user_id=OWNER)
    monkeypatch.setitem(pec._TASKS, PANEL, _T())
    pec.register(PANEL, data_b, owner_user_id=OWNER)
    e = panel_form_state.get_active_form(PANEL)
    assert cancelled == [1] and e["form_id"] == data_b["card"]["form_id"] and e["save_at"] is None
    assert pec.arm(PANEL, data_a, speak_s=0.0, now=clock.t) is None                # A cannot arm on B
    assert panel_form_state.get_active_form(PANEL)["form_id"] == data_b["card"]["form_id"]
    assert pec.arm(PANEL, data_b, speak_s=0.0, now=clock.t) is not None


def test_the_owner_rule_is_the_confirm_rule():
    from panel_form_state import caller_may_act

    assert caller_may_act(OWNER, "member-other") and caller_may_act("guest", "guest")
    assert not caller_may_act(OWNER, "guest") and not caller_may_act(None, "") and not caller_may_act(OWNER, None)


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


# ── round 6 ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_refused_close_changes_nothing_and_an_accepted_close_is_final(world):
    """Round 7 blocker 3: a guest's close of a member's card is refused (403) and changes NOTHING - no dismissed mark, the card
    still adds itself normally. A member's accepted close is final: a late showing beat after it saves nothing. Red control:
    the dismissed mark made before the caller check -> the refused guest disables the member's auto-add."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": "guest", "role": "guest"}, db=None))
    assert e.value.status_code == 403 and not pec.is_dismissed(PANEL, fid)
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True and len(world.made) == 1
    fid2 = _open(clock, speak_s=0.0)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid2}), user={"user_id": OWNER}, db=None))
    assert pec.is_dismissed(PANEL, fid2) and _show(fid2) is False and len(world.made) == 1
    fid3 = _open(clock, speak_s=0.0)                         # a new card after a dismissed one saves normally
    assert asyncio.run(_run_until(fid3, clock, clock.t + 60)) is True and len(world.made) == 2


# ── round 7 blocker 1: the deadline token ────────────────────────────────────────────────────────────────────────────────
def test_a_late_pre_cancel_beat_without_the_token_never_saves(world):
    """Close and dismissed beat both LOST; a pre-Cancel showing beat (seq 9, sent before the page knew any token) arrives late,
    after the deadline minted its token: no save. Red control: any showing beat newer than before counts (no token) -> saved."""
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    _show(fid, 1)

    async def scene():
        async def _sleep(dt):
            clock.t += dt
            e = panel_form_state.get_active_form(PANEL)
            if e and e.get("deadline_token") and not e.get("_late_sent"):
                e["_late_sent"] = True
                pec.beat(PANEL, fid, 9, "showing")             # the late beat: no token
            if clock.t > 2000:
                raise TimeoutError
        try:
            await pec._deadline(PANEL, fid, sleep=_sleep, clock=clock)
        except TimeoutError:
            pass

    asyncio.run(scene())
    assert world.made == [] and panel_form_state.get_active_form(PANEL) is None
    pushes = [a for a in world.sent if a["payload"].get("field") == "_confirm_showing"]
    assert pushes and pushes[-1]["payload"]["form_id"] == fid


def test_the_echoed_token_saves_once_and_a_wrong_or_old_token_never_counts(world):
    clock = _Clock()
    fid = _open(clock, speak_s=0.0)
    assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True and len(world.made) == 1   # the showing page echoes it
    # a page that dismissed the card never echoes: no save
    fid2 = _open(clock, speak_s=0.0)
    assert asyncio.run(_run_until(fid2, clock, clock.t + 60, showing=False)) is True and len(world.made) == 1
    # an old token (an earlier card's) for this card id never counts
    fid3 = _open(clock, speak_s=0.0)
    old = "0123456789abcdef"

    async def scene():
        async def _sleep(dt):
            clock.t += dt
            pec.beat(PANEL, fid3, int(clock.t * 10), "showing", token=old)
            if clock.t > 3000:
                raise TimeoutError
        try:
            await pec._deadline(PANEL, fid3, sleep=_sleep, clock=clock)
        except TimeoutError:
            pass

    asyncio.run(scene())
    assert len(world.made) == 1


# ── round 7 blocker 2: a forget during the save's await ──────────────────────────────────────────────────────────────────
def test_a_forget_during_the_save_await_then_a_failed_save_restores_nothing(world, monkeypatch):
    """Red control: the failed-save restore without the forget checks (generation + forgotten-at) -> the forgotten card's
    fields are written back into panel_form_state."""
    import forget_redact
    import intent_router

    async def _execute_intent(intent, user_id):
        forget_redact.clear_calendar_memo(OWNER)              # the forget lands while the save awaits
        await asyncio.sleep(0)
        raise RuntimeError("store down")

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    clock = _Clock()
    fid = _open(clock)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved
    assert panel_form_state.get_active_form(PANEL) is None
    assert not any("Quiz" in str(v) for v in panel_form_state._ACTIVE_FORMS.values()) and PANEL not in pec._RECENT


# ── round 7 blocker 4: flag-off Confirm is main's, call for call ─────────────────────────────────────────────────────────
def test_flag_off_member_confirm_does_no_active_form_lookup(world, monkeypatch):
    """Main returns early for a signed-in member before any form lookup. Red control: the owner rule routed through a lookup
    first (the round-6 refactor) -> a lookup is seen."""
    calls: list = []
    real = panel_form_state.get_active_form
    monkeypatch.setattr(panel_form_state, "get_active_form", lambda pid: calls.append(pid) or real(pid))
    monkeypatch.delenv(pec.ENV, raising=False)
    assert panel_form_state.confirm_is_misattributed(PANEL, OWNER) is False and calls == []
    assert panel_form_state.confirm_is_misattributed(PANEL, "guest") is True and calls == [PANEL]


def test_forget_and_member_delete_drop_an_open_card_and_its_fields(world, monkeypatch):
    """P1-2, through the real hooks: ``forget_redact.on_forget`` (the entity forget) and ``forget_redact.clear_turn_caches`` (what
    ``memory_service.delete_user`` calls). The member's open card - owner and verbatim fields - leaves ``panel_form_state``, its
    deadline can never save it, their dismissed marks go; another member's card stays. Red control: the open-card clearing
    removed from ``panel_event_card.forget_member`` -> the fields stay and the deadline saves the card."""
    import forget_redact

    monkeypatch.delenv("ZOE_FORGET_REDACT", raising=False)
    for hook in (lambda: asyncio.run(forget_redact.on_forget(OWNER, "Quiz")), lambda: forget_redact.clear_turn_caches(OWNER)):
        clock = _Clock()
        fid = _open(clock, speak_s=0.0)
        panel_form_state.set_active_form("panel-two", pec.PANEL_TYPE, {"title": "Other"}, owner_user_id="member-other")
        pec.mark_dismissed("panel-three", "f-old", OWNER)
        hook()
        assert panel_form_state.get_active_form(PANEL) is None
        assert not any("Quiz" in str(v) for v in panel_form_state._ACTIVE_FORMS.values())
        assert panel_form_state.get_active_form("panel-two") is not None and not pec.is_dismissed("panel-three", "f-old")
        assert asyncio.run(_run_until(fid, clock, clock.t + 60)) is True and world.made == []
        panel_form_state.clear_active_form("panel-two")


def test_the_server_decides_the_confirm_path_from_its_own_active_form(world, monkeypatch):
    """P1-3: a card is open; a Confirm that claims the OLD type (with or without the card id), or the card type with another
    id, gets 409 and nothing is saved; the card's own Confirm saves once. Red control: the server-side guard removed -> the
    old handler saves it (a second path past the card's one-save rule)."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    async def _noop(*_a, **_k):
        return 0

    monkeypatch.setattr(ui.broadcaster, "broadcast", _noop)
    clock = _Clock()
    fid = _open(clock)
    data = {"title": "Quiz night", "date": "2026-12-10", "time": "16:00"}
    for body in ({"panel_type": "calendar_event", "panel_id": PANEL, "data": data},
                 {"panel_type": "calendar_event", "panel_id": PANEL, "form_id": fid, "data": data},
                 {"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": "f-other", "data": data}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.confirm_action_form(_Req(body), user={"user_id": OWNER}, db=None))
        assert e.value.status_code == 409 and world.made == []
    out = asyncio.run(ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": fid, "data": data}),
                                             user={"user_id": OWNER}, db=None))
    assert out["saved"] is True and len(world.made) == 1
    again = asyncio.run(ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": fid, "data": data}),
                                               user={"user_id": OWNER}, db=None))
    assert again["already"] is True and len(world.made) == 1
    gone = asyncio.run(ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": "f-dropped",
                                                     "data": data}), user={"user_id": OWNER}, db=None))
    assert gone["gone"] is True and gone["already"] is False       # a dropped card is never reported as saved
