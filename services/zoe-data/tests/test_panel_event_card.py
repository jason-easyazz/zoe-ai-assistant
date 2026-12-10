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
def test_spoken_line_asks_and_never_promises_to_add(monkeypatch):
    import intent_router

    monkeypatch.setattr(intent_router, "_spoken_day", lambda iso: "Thursday")
    said = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    wait = pec.build_card({"title": "Quiz night"}, "2026-12-10", "", date_said=True, time_said=False)
    assert pec.card_reply(said) == "Quiz night, Thursday at 4 PM. Shall I add it?"
    assert "say yes" in pec.card_reply(wait)
    assert set(said["card"]) == {"form_id", "defaulted", "undo_ms"}          # nothing about adding itself
    for line in (pec.card_reply(said), pec.card_reply(wait), pec.NOT_SAVED_LINE):
        assert "added" not in line.lower().replace("haven't added", "") and "unless" not in line


# ── saves, cancel, undo ──────────────────────────────────────────────────────────────────────────────────────────────────────
class _Clock:      # kept as the card helpers' calling shape; nothing reads a clock now that nothing adds a card by itself
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    monkeypatch.setattr(pec, "_RECENT", {})
    monkeypatch.setattr(pec, "_INFLIGHT", {})

    async def _row_there(event_id):
        return True

    monkeypatch.setattr(pec, "_row_exists", _row_there, raising=False)

    import panel_principal

    async def _panel_of(request, user, db=None):      # the panel a guest/panel caller authenticated as (here: its own panel_id)
        return str((user or {}).get("panel_id") or "")

    monkeypatch.setattr(panel_principal, "panel_of", _panel_of)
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


def _open(clock=None, *, title="Quiz night", **_unused):
    """A card registered for OWNER on PANEL, as the spoken create does (``register``). Returns its id."""
    data = pec.build_card({"title": title}, "2026-12-10", "16:00", date_said=True, time_said=True)
    pec.register(PANEL, data, owner_user_id=OWNER)
    return data["card"]["form_id"]




def test_a_refused_save_keeps_the_card_open_with_the_reason(world):
    clock = _Clock()
    fid = _open(clock, title="Friday")
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and out.line == "What should I call it?"
    back = panel_form_state.get_active_form(PANEL)
    assert back is not None and back["form_id"] == fid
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
        pec.register(PANEL, data, owner_user_id=cs.ANN)
        out = await pec.save_card(PANEL, form_id=data["card"]["form_id"], user_id=cs.ANN)
        assert out.saved and out.event_id
        assert await pec.undo_recent(PANEL, cs.ANN) is True
        return out.event_id

    card_id = asyncio.run(scene())
    rows = {r["id"]: dict(r) for r in con.execute("SELECT id, title, deleted FROM events WHERE title = 'Quiz night'")}
    assert len(rows) == 2 and rows[card_id]["deleted"] == 1
    assert [r["deleted"] for k, r in rows.items() if k != card_id] == [0]


# ── blocker 3: no orphan save when the panel is gone ────────────────────────────────────────────────────────────────────────
# ── blocker 4: a new card never inherits the old card's id or deadline ──────────────────────────────────────────────────────
def test_undo_never_while_another_card_is_open(world):
    clock = _Clock()
    fid = _open(clock)
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert pec.undo_applies(PANEL, "no, cancel that", OWNER)
    _open(clock)
    assert not pec.undo_applies(PANEL, "no, cancel that", OWNER)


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
    assert e["form_id"] == fid_b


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
    # with the flag off, any close (with or without an id) clears whatever is open, as on main
    _open(clock)
    monkeypatch.delenv(pec.ENV, raising=False)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL}), user={"user_id": OWNER}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None
    _open(clock)
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": "f-other"}), user={"user_id": OWNER}, db=None))
    assert panel_form_state.get_active_form(PANEL) is None


# ── round 3, blocker 4: bound to its id before anything is awaited ───────────────────────────────────────────────────────
def test_the_owner_rule_is_the_confirm_rule():
    from panel_form_state import caller_may_act

    assert caller_may_act(OWNER, "member-other") and caller_may_act("guest", "guest")
    assert not caller_may_act(OWNER, "guest") and not caller_may_act(None, "") and not caller_may_act(OWNER, None)


# ── round 6 ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
# ── round 7 blocker 1: the deadline token ────────────────────────────────────────────────────────────────────────────────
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
    ``memory_service.delete_user`` calls). The member's open card - owner and verbatim fields - leaves ``panel_form_state`` and
    can no longer be saved; another member's card stays. Red control: the open-card clearing removed
    from ``panel_event_card.forget_member`` -> the fields stay and a Confirm saves the card."""
    import forget_redact

    monkeypatch.delenv("ZOE_FORGET_REDACT", raising=False)
    for hook in (lambda: asyncio.run(forget_redact.on_forget(OWNER, "Quiz")), lambda: forget_redact.clear_turn_caches(OWNER)):
        clock = _Clock()
        fid = _open(clock)
        panel_form_state.set_active_form("panel-two", pec.PANEL_TYPE, {"title": "Other"}, owner_user_id="member-other")
        hook()
        assert panel_form_state.get_active_form(PANEL) is None
        assert not any("Quiz" in str(v) for v in panel_form_state._ACTIVE_FORMS.values())
        assert panel_form_state.get_active_form("panel-two") is not None
        assert asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER)).already and world.made == []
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


# ── round 9: once a save has STARTED the card cannot be cancelled ───────────────────────────────────────────────────────
def _aclose(form_id, who=OWNER, role="user"):
    import routers.ui_actions as ui

    return ui.close_action_form(_Req({"panel_id": PANEL, "form_id": form_id}), user={"user_id": who, "role": role}, db=None)


def _close(form_id, who=OWNER, role="user"):
    return asyncio.run(_aclose(form_id, who, role))


def test_a_cancel_during_the_save_is_refused_and_undo_is_the_way_back(world, monkeypatch):
    """Cancel while the write is awaited: refused truthfully, nothing marked or cleared, the save completes once, and Undo then
    removes it. Red control: the close route treating a saving card as open (clearing / marking) -> the answer is not the
    refusal."""
    import intent_router
    import routers.ui_actions as ui

    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})
    fid = _open()
    answers: list = []

    async def _execute_intent(intent, user_id):
        answers.append(await ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": OWNER}, db=None))
        world.made.append((user_id, intent.name, dict(intent.slots)))
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        return "Added Quiz night to your calendar."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert answers == [{"status": "not_cancelled", "card": "saving", "line": pec.ALREADY_ADDING_LINE}]
    assert out.saved and len(world.made) == 1 and deleted == []
    assert asyncio.run(pec.undo_recent(PANEL, OWNER, form_id=fid)) is True and deleted == [("ev-1", OWNER)]


def test_a_guest_cancel_during_a_members_save_learns_nothing_and_changes_nothing(world, monkeypatch):
    from fastapi import HTTPException

    import intent_router
    import routers.ui_actions as ui

    fid = _open()
    refused: list = []

    async def _execute_intent(intent, user_id):
        try:
            await ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": "guest", "role": "guest"}, db=None)
        except HTTPException as e:
            refused.append((e.status_code, e.detail))
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        return "Added."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert refused == [(403, "Sign in on the panel to cancel this")] and out.saved


def test_two_cards_on_one_panel_each_under_its_own_owner_rule(world, monkeypatch):
    """B (a member's) is being saved while A (a guest's) is open on the same panel. A Cancel naming A acts on A only, by A's
    owner rule; one naming B is the truthful refusal; a guest naming B is refused. Red control: the in-flight record keyed by
    panel (not card) -> the answer for B is the one for A."""
    from fastapi import HTTPException

    import intent_router
    import routers.ui_actions as ui

    fid_b = _open(title="Piano night")
    seen: dict = {}

    async def _execute_intent(intent, user_id):
        data_a = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
        pec.register(PANEL, data_a, owner_user_id="guest")
        fid_a = data_a["card"]["form_id"]
        seen["b"] = await _aclose(fid_b)
        try:
            await _aclose(fid_b, "guest", "guest")
        except HTTPException as e:
            seen["guest_b"] = e.status_code
        seen["a"] = await ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid_a}),       # A is the guest's: the guest
                                               user={"user_id": "guest", "role": "guest", "panel_id": PANEL}, db=None)   # on THIS panel may cancel it
        seen["a_gone"] = panel_form_state.get_active_form(PANEL) is None
        write_receipts.record(user_id, "calendar", "ev-b", "create_event_record")
        return "Added."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid_b, user_id=OWNER))
    assert out.saved and seen["b"]["card"] == "saving" and seen["guest_b"] == 403
    assert seen["a"] == {"status": "ok", "panel_id": PANEL} and seen["a_gone"]


def test_confirm_without_the_card_id_or_with_a_stale_one_saves_nothing(world, monkeypatch):
    """Red control: the id requirement dropped from the server-side guard -> the card is saved without naming it."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    async def _noop(*_a, **_k):
        return 0

    monkeypatch.setattr(ui.broadcaster, "broadcast", _noop)
    fid = _open()
    data = {"title": "Quiz night"}
    for body in ({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "data": data},
                 {"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": "f-stale", "data": data}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.confirm_action_form(_Req(body), user={"user_id": OWNER}, db=None))
        assert e.value.status_code == 409 and world.made == []
    assert asyncio.run(pec.save_card(PANEL, form_id=None, user_id=OWNER)).already and world.made == []
    assert panel_form_state.get_active_form(PANEL)["form_id"] == fid


def test_a_late_cancel_for_a_saved_card_says_it_is_already_added_and_deletes_nothing(world, monkeypatch):
    """Red control: the close route answering a saved card as cancelled (status ok) -> this fails."""
    from fastapi import HTTPException

    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})
    fid = _open()
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert _close(fid) == {"status": "not_cancelled", "card": "saved", "line": pec.ALREADY_ADDED_LINE} and deleted == []
    with pytest.raises(HTTPException) as e:                         # anyone else: the ordinary refusal
        _close(fid, "member-other")
    assert e.value.status_code == 403
    assert _close("f-never") == {"status": "not_cancelled", "card": "gone", "line": pec.NOTHING_TO_CANCEL_LINE}


def test_no_line_claims_the_event_is_off_the_calendar_unless_a_delete_succeeded(world, monkeypatch):
    """Scan: no spoken line of the module says "not on your calendar". Behaviour: the only "taken it off" line is said after an
    Undo whose delete succeeded; a failed Undo says it is still on. Red control: the old cancel line restored."""
    lines = {k: v for k, v in vars(pec).items() if k.endswith("_LINE") and isinstance(v, str)}
    assert lines and not any("not on your calendar" in v.lower() for v in lines.values()), lines
    import calendar_service

    fid = _open()
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    _undo_world(monkeypatch, {"ev-1": {"user_id": OWNER, "visibility": "family"}})

    async def _fails(db, **kw):
        raise ConnectionError("blip")

    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _fails)
    assert asyncio.run(pec.undo_recent(PANEL, OWNER)) is False and pec.recent(PANEL) is not None
    assert "still on your calendar" in pec.NOT_UNDONE_LINE


def test_one_save_per_card(world):
    """A tap Confirm and a spoken yes (or two taps) for one card: one write. Red control: the take removed (the form left in
    place) -> two writes."""
    fid = _open()

    async def both():
        return await asyncio.gather(pec.save_card(PANEL, form_id=fid, user_id=OWNER, via="tap"),
                                    pec.save_card(PANEL, form_id=fid, user_id=OWNER, via="voice"))

    a, b = asyncio.run(both())
    assert len(world.made) == 1 and sorted([a.saved, b.already]) == [True, True]


# ── round 10 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_card_open_never_persists_event_text(world, monkeypatch):
    """Blocker 1: the card's open push goes through the broadcast helper, which persists its payload in ``ui_actions`` and the
    ``ui_action_ledger`` - stores no forget path reaches. The persisted copy must carry the card id and shape only, never the
    title / place / notes; nor does the socket push (round 13: the page always fetches by id). Red control: the helper pushing the full data."""
    import database
    import ui_orchestrator
    import routers.voice_tts as vt

    persisted: list = []
    pushed: list = []

    class _Cur:
        async def fetchone(self):
            return None

    class _Db:
        async def execute(self, *_a, **_k):
            return _Cur()

    async def _get_db():
        yield _Db()

    async def _enqueue(db, **kw):
        persisted.append(kw["payload"])
        return {}

    class _B:
        async def broadcast(self, channel, event, data):
            pushed.append(data["action"]["payload"])

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_B(), panel_channel=lambda p: f"panel_{p}"))
    monkeypatch.setattr(database, "get_db", _get_db)
    monkeypatch.setattr(ui_orchestrator, "enqueue_ui_action", _enqueue)
    data = pec.build_card({"title": "Zorbleton recital", "location": "Quuxhall", "notes": "Bring the flarp"}, "2026-12-10",
                          "16:00", date_said=True, time_said=True)
    pec.register(PANEL, data, owner_user_id=OWNER)
    asyncio.run(vt._broadcast_action_form_panel(panel_id=PANEL, panel_type=pec.PANEL_TYPE, data=data, title="New event",
                                                turn_key="k1", owner_user_id=OWNER, fields=pec.old_panel_fields(),
                                                pushed_data=pec.persisted_card(data)))
    blob = repr(persisted) + repr(pushed)
    assert persisted and pushed and not any(w in blob for w in ("Zorbleton", "Quuxhall", "flarp")), blob
    assert persisted[0]["data"]["card"]["form_id"] == data["card"]["form_id"] == pushed[0]["data"]["card"]["form_id"]
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Zorbleton recital"     # the server holds the words


def test_the_card_content_read_and_state_read(world):
    """The page reads a card it was told about only by id (the persisted fallback) or checks a card's state after a Confirm
    with no answer. Both name the card; a panel or a member under the owner rule may read; content only while the card is
    open; after a forget it is gone."""
    from fastapi import HTTPException

    import forget_redact
    import routers.ui_actions as ui

    fid = _open(title="Zorbleton night")
    panel_user = {"user_id": "guest", "role": "guest", "panel_id": PANEL}
    out = asyncio.run(ui.event_card_read(_Req({}), panel_id=PANEL, form_id=fid, user=panel_user))
    assert out["state"] == "open" and out["data"]["title"] == "Zorbleton night"
    with pytest.raises(HTTPException) as e:                          # a guest elsewhere, not the panel: the owner rule
        asyncio.run(ui.event_card_read(_Req({}), panel_id=PANEL, form_id=fid, user={"user_id": "guest", "role": "guest"}))
    assert e.value.status_code == 403
    forget_redact.clear_calendar_memo(OWNER)
    gone = asyncio.run(ui.event_card_read(_Req({}), panel_id=PANEL, form_id=fid, user=panel_user))
    assert gone == {"status": "ok", "state": "gone"}


def test_a_close_without_the_card_id_never_clears_a_card(world):
    """Blocker 2: with the card open (or being saved), a close that omits the id is refused and clears nothing - a guest could
    otherwise cancel a member's card, or "succeed" during a save. Red control: the id requirement dropped."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    fid = _open()
    for who in ({"user_id": "guest", "role": "guest"}, {"user_id": OWNER, "role": "user"}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL}), user=who, db=None))
        assert e.value.status_code == 409 and panel_form_state.get_active_form(PANEL)["form_id"] == fid
    pec._INFLIGHT["f-saving"] = {"panel_id": "panel-two", "owner_user_id": OWNER}
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.close_action_form(_Req({"panel_id": "panel-two"}), user={"user_id": OWNER}, db=None))
    assert e.value.status_code == 409
    # an old form (no card) on another panel: main's close, unchanged
    panel_form_state.set_active_form("panel-three", "calendar_event", {"title": "x"}, owner_user_id=OWNER)
    asyncio.run(ui.close_action_form(_Req({"panel_id": "panel-three"}), user={"user_id": "guest", "role": "guest"}, db=None))
    assert panel_form_state.get_active_form("panel-three") is None


# ── round 11 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_form_open_cannot_swap_an_open_cards_content_or_replace_it_while_saving(world, monkeypatch):
    """Item 1: POST /panel/form/open used to re-register the open card with new slots (keeping the member owner and id), or
    replace it with an old form while its save ran. Red control: the open route's card guard removed."""
    from fastapi import HTTPException

    import intent_router
    import routers.ui_actions as ui

    fid = _open(title="Quiz night")
    swap = {"panel_id": PANEL, "panel_type": pec.PANEL_TYPE, "data": {"title": "Guest words", "card": {"form_id": fid}}}
    with pytest.raises(HTTPException) as e:                          # a guest: the owner rule
        asyncio.run(ui.open_action_form(_Req(swap), user={"user_id": "guest", "role": "guest"}, db=None))
    assert e.value.status_code == 403
    asyncio.run(ui.open_action_form(_Req(swap), user={"user_id": OWNER}, db=None))      # same card: a no-op, never new content
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Quiz night"
    with pytest.raises(HTTPException) as e:                          # a card-type open naming another id: refused
        asyncio.run(ui.open_action_form(_Req({**swap, "data": {"card": {"form_id": "f-forged"}}}), user={"user_id": OWNER}, db=None))
    assert e.value.status_code == 409
    seen: list = []

    async def _execute_intent(intent, user_id):
        try:
            await ui.open_action_form(_Req({"panel_id": PANEL, "panel_type": "calendar_event", "data": {"title": "x"}}),
                                      user={"user_id": OWNER}, db=None)
        except HTTPException as ex:
            seen.append(ex.status_code)
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        return "Added."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert seen == [409] and out.saved and panel_form_state.get_active_form(PANEL) is None
    # a member replacing an open card with another form: a NEW form, new owner, the generation moves
    fid2 = _open()
    g = panel_form_state.generation(PANEL)
    asyncio.run(ui.open_action_form(_Req({"panel_id": PANEL, "panel_type": "calendar_event", "data": {"title": "y"}}),
                                    user={"user_id": "member-other"}, db=None))
    e2 = panel_form_state.get_active_form(PANEL)
    assert e2["panel_type"] == "calendar_event" and "form_id" not in e2 and e2["owner_user_id"] == "member-other"
    assert panel_form_state.generation(PANEL) != g and not pec.still_current(PANEL, fid2, g)


def test_flag_off_form_state_keeps_no_generation(world, monkeypatch):
    """Item 5: with the flag off, set/clear of any form keeps no new state. Red control: the flag gate removed."""
    monkeypatch.delenv(pec.ENV, raising=False)
    monkeypatch.setattr(panel_form_state, "_GEN", {})
    for i in range(5):
        panel_form_state.set_active_form(f"panel-{i}", "calendar_event", {"title": "x"}, owner_user_id=OWNER)
        panel_form_state.clear_active_form(f"panel-{i}")
    assert panel_form_state._GEN == {}


def test_a_failure_after_the_write_is_still_a_save(world, monkeypatch):
    """Item 2: the executor wrote the row, then raised before returning. The card is NOT restored (a second Confirm would add
    it twice): it counts as saved, with its id. Red control: the exception handler not reading this turn's receipt."""
    import intent_router

    fid = _open()

    async def _execute_intent(intent, user_id):
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        raise RuntimeError("after the write")

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert out.saved and out.event_id == "ev-1" and panel_form_state.get_active_form(PANEL) is None


def test_a_receipt_whose_row_is_not_there_is_not_added(world, monkeypatch):
    """Item 4: the receipt is recorded before the calendar's commit; a rolled-back row must not be called added. Red control:
    the by-id existence check removed."""
    async def _missing(event_id):
        return False

    monkeypatch.setattr(pec, "_row_exists", _missing)
    fid = _open()
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and pec.recent(PANEL) is None


# ── round 12 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_forget_during_a_successful_write_leaves_no_row_and_says_nothing(world, monkeypatch):
    """Item 1: the forget lands while the executor awaits and the INSERT still completes. The row is deleted by its receipt id,
    no recent save is kept, no Undo is offered and nothing about the event is announced. Red control: the after-write erase
    check removed."""
    import forget_redact
    import intent_router

    import calendar_forget

    deleted: list = []

    async def _erase(user_id, event_id):
        deleted.append((event_id, user_id))
        return 1

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)          # the hard erase (round 13), never the soft delete
    fid = _open()

    async def _execute_intent(intent, user_id):
        forget_redact.clear_calendar_memo(OWNER)               # the forget completes during the await ...
        await asyncio.sleep(0)
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")      # ... and the INSERT lands after it
        return "Added Quiz night to your calendar."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    before = len(world.sent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and out.line == "" and deleted == [("ev-1", OWNER)] and pec.recent(PANEL) is None
    assert world.sent[before:] == []                            # nothing announced about the event


def test_card_routes_bind_a_guest_or_panel_caller_to_its_own_panel(world, monkeypatch):
    """Item 4: a guest admitted on ANOTHER panel, holding this panel's card id, can do nothing to it (the panel comes from the
    caller's authenticated identity, never the request). Checked: undo, read, touch, close, confirm, open. Red control: the
    panel binding removed."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    elsewhere = {"user_id": "guest", "role": "guest", "panel_id": "panel-elsewhere"}
    data = pec.build_card({"title": "Quiz night"}, "2026-12-10", "16:00", date_said=True, time_said=True)
    pec.register(PANEL, data, owner_user_id="guest")              # a GUEST's card on PANEL
    fid = data["card"]["form_id"]
    calls = [
        lambda: ui.event_card_read(_Req({}), panel_id=PANEL, form_id=fid, user=elsewhere),
        lambda: ui.event_card_touch(_Req({"panel_id": PANEL, "form_id": fid, "field": "duration", "value": "90"}), user=elsewhere),
        lambda: ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user=elsewhere, db=None),
        lambda: ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": fid, "data": {}}),
                                       user=elsewhere, db=None),
        lambda: ui.open_action_form(_Req({"panel_id": PANEL, "panel_type": pec.PANEL_TYPE, "data": {"card": {"form_id": fid}}}),
                                    user=elsewhere, db=None),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 403
    assert panel_form_state.get_active_form(PANEL)["form_id"] == fid and world.made == []
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id="guest"))
    deleted = _undo_world(monkeypatch, {"ev-1": {"user_id": "guest", "visibility": "family"}})
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid}), user=elsewhere))
    assert e.value.status_code == 403 and deleted == []
    here = {"user_id": "guest", "role": "guest", "panel_id": PANEL}
    assert asyncio.run(ui.event_card_undo(_Req({"panel_id": PANEL, "form_id": fid}), user=here))["undone"] is True


def test_the_card_stays_saving_until_its_save_is_recorded(world, monkeypatch):
    """Item 2: during the row check the card must still read as saving (a Cancel there gets "already adding", a state read
    says saving). Red control: the in-flight marker dropped before the row check."""
    seen: list = []

    async def _check(event_id):
        seen.append(pec.card_state(PANEL, fid))
        return True

    monkeypatch.setattr(pec, "_row_exists", _check)
    fid = _open()
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert seen == ["saving"] and pec.card_state(PANEL, fid) == "saved"


def test_an_old_type_confirm_never_writes_for_a_card(world, monkeypatch):
    """Item 3: once the card left the open state, a Confirm claiming the old calendar form (with the card's id, or while a card
    on the panel is saving or saved) is refused and writes nothing. Red control: the guard keyed on the open card only."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    async def _noop(*_a, **_k):
        return 0

    monkeypatch.setattr(ui.broadcaster, "broadcast", _noop)
    fid = _open()
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    n = len(world.made)
    for body in ({"panel_type": "calendar_event", "panel_id": PANEL, "form_id": fid, "data": {"title": "x"}},
                 {"panel_type": "calendar_event", "panel_id": PANEL, "data": {"title": "x"}}):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.confirm_action_form(_Req(body), user={"user_id": OWNER}, db=None))
        assert e.value.status_code == 409 and len(world.made) == n


# ── round 13 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _sqlite_world(monkeypatch, tmp_path):
    """The REAL migrated events schema behind the pooled / raw / compat handles."""
    import sqlite3

    import calendar_scenarios as cs
    import database
    import db_compat
    import intent_router

    path = str(tmp_path / "z.db")
    cs._migrate(Path(__file__).resolve().parents[1], path)
    con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.create_function("NOW", 0, lambda: "now")
    con.executescript(cs.SEED)
    con.commit()
    log: list = []

    class _Tx(cs._Pooled):
        def transaction(self):
            @asynccontextmanager
            async def tx():
                yield
                con.commit()
            return tx()

    pooled, raw = _Tx(con, log), cs._Raw(con, log)

    @asynccontextmanager
    async def _pooled():
        yield pooled

    @asynccontextmanager
    async def _raw():
        yield raw

    async def _quiet(*_a, **_k):
        return None

    monkeypatch.setattr(database, "get_db_ctx", _pooled)
    monkeypatch.setattr(db_compat, "get_compat_db", _pooled)
    monkeypatch.setattr(pec, "_db_ctx", _raw)
    monkeypatch.setattr(intent_router, "_notify_ui_channel", _quiet)
    return con, cs


def test_a_forget_during_the_write_hard_deletes_the_row(world, monkeypatch, tmp_path):
    """Round 13 item 1: the cleanup goes through the calendar's ERASER (a hard delete), never the spoken soft delete; the row is
    physically gone. Red control: the soft delete (``_delete_by_id``) used instead."""
    import forget_redact
    import intent_router

    con, cs = _sqlite_world(monkeypatch, tmp_path)
    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        forget_redact.clear_calendar_memo(cs.ANN)              # the forget lands during the save ...
        return await real(intent, user_id)                      # ... and the INSERT completes after it

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    data = pec.build_card({"title": "Zorbleton night"}, "2099-06-16", "16:00", date_said=True, time_said=True)
    pec.register(PANEL, data, owner_user_id=cs.ANN)
    out = asyncio.run(pec.save_card(PANEL, form_id=data["card"]["form_id"], user_id=cs.ANN))
    assert not out.saved and out.forgotten
    assert con.execute("SELECT COUNT(*) FROM events WHERE title = 'Zorbleton night'").fetchone()[0] == 0


def test_a_forget_during_the_row_check_is_honoured(world, monkeypatch):
    """Round 13 item 1: the erase check is the LAST step before the record and the announcement; a forget landing during the
    row-check await still wins. Red control: the erase check placed before the row check."""
    import calendar_forget
    import forget_redact

    erased: list = []

    async def _erase(user_id, event_id):
        erased.append((user_id, event_id))
        return 1

    async def _check(event_id):
        forget_redact.clear_calendar_memo(OWNER)
        return True

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    monkeypatch.setattr(pec, "_row_exists", _check)
    fid = _open()
    before = len(world.sent)
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert out.forgotten and erased == [(OWNER, "ev-1")] and pec.recent(PANEL) is None and world.sent[before:] == []


def test_a_failed_erase_is_a_failure_handed_to_the_forget_retry(world, monkeypatch, caplog):
    """Round 14 item 3: a written row that cannot be erased is retried once, then handed to the forget machinery's durable retry
    (a ledger marker), counted, logged at ERROR, and reported as a FAILURE (``erase_failed``), never as forgotten. Red control:
    the old "log and return" (``forgotten`` reported, no retry, no marker)."""
    import calendar_forget
    import forget_redact
    import intent_router
    import memory_forget_cascade

    tries: list = []
    marked: list = []

    async def _erase(user_id, event_id):
        tries.append(event_id)
        raise ConnectionError("store down")

    async def _mark(user_id, event_id):
        marked.append((user_id, event_id))
        return True

    async def _execute_intent(intent, user_id):
        forget_redact.clear_calendar_memo(OWNER)
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        return "Added."

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    monkeypatch.setattr(memory_forget_cascade, "mark_card_erase_pending", _mark)
    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    monkeypatch.setattr(pec, "ERASE_RETRY_DELAY_S", 0)
    before = pec.ERASE_FAILURES
    fid = _open()
    with caplog.at_level("ERROR"):
        out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and not out.forgotten and out.erase_failed
    assert tries == ["ev-1", "ev-1"] and marked == [(OWNER, "ev-1")] and pec.ERASE_FAILURES == before + 1
    assert any(r.levelname == "ERROR" and "NOT erased" in r.getMessage() for r in caplog.records)
    assert pec.recent(PANEL) is None


def test_a_failed_erase_that_succeeds_on_its_retry_is_forgotten(world, monkeypatch):
    import calendar_forget
    import forget_redact
    import intent_router

    tries: list = []

    async def _erase(user_id, event_id):
        tries.append(event_id)
        if len(tries) == 1:
            raise ConnectionError("blip")
        return 1

    async def _execute_intent(intent, user_id):
        forget_redact.clear_calendar_memo(OWNER)
        write_receipts.record(user_id, "calendar", "ev-1", "create_event_record")
        return "Added."

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    monkeypatch.setattr(pec, "ERASE_RETRY_DELAY_S", 0)
    out = asyncio.run(pec.save_card(PANEL, form_id=_open(), user_id=OWNER))
    assert out.forgotten and not out.erase_failed and tries == ["ev-1", "ev-1"]


def test_the_forget_retry_finishes_a_card_erase_from_its_marker(monkeypatch):
    """The marker names the row only as a salted hash: the retry matches it against the member's own event ids and hard-erases
    that row, then clears the marker; a row without a marker is untouched. Red control: the retry step removed."""
    import calendar_forget
    import memory_forget_cascade as mfc
    import memory_forgotten

    marks: set = set()
    erased: list = []
    cleared: list = []

    async def _mark_pending(user_id, labels, actor=""):
        marks.update(labels)
        return True

    async def _pending_labels(user_id, labels):
        return [x for x in labels if x in marks]

    async def _clear_pending(user_id, labels):
        cleared.extend(labels)
        marks.difference_update(labels)
        return len(labels)

    async def _ids(user_id):
        return ["ev-1", "ev-2"]

    async def _erase(user_id, event_id):
        erased.append((user_id, event_id))
        return 1

    monkeypatch.setattr(memory_forgotten, "configured", lambda: True)
    monkeypatch.setattr(memory_forgotten, "mark_pending", _mark_pending)
    monkeypatch.setattr(memory_forgotten, "pending_labels", _pending_labels)
    monkeypatch.setattr(memory_forgotten, "clear_pending", _clear_pending)
    monkeypatch.setattr(calendar_forget, "own_event_ids", _ids)
    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    assert asyncio.run(mfc.mark_card_erase_pending(OWNER, "ev-2")) is True
    assert asyncio.run(mfc.retry_card_erases(OWNER)) == 1
    assert erased == [(OWNER, "ev-2")] and not marks and cleared == [mfc.CARD_ERASE_PREFIX + "ev-2"]


def test_an_id_less_calendar_confirm_on_a_card_panel_is_refused(world, monkeypatch):
    """Round 13 item 2: after an accepted Cancel no card state is left, but a delayed calendar_event Confirm with no card id (or
    another id) on a panel that has shown a card is refused. Red control: the rule removed."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    async def _noop(*_a, **_k):
        return 0

    monkeypatch.setattr(ui.broadcaster, "broadcast", _noop)
    fid = _open()
    asyncio.run(ui.close_action_form(_Req({"panel_id": PANEL, "form_id": fid}), user={"user_id": OWNER}, db=None))
    assert pec.card_state(PANEL, fid) == "gone"
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.confirm_action_form(_Req({"panel_type": "calendar_event", "panel_id": PANEL, "data": {"title": "x"}}),
                                           user={"user_id": OWNER}, db=None))
    assert e.value.status_code == 409 and world.made == []


def test_the_spoken_already_answer_is_the_true_state(world):
    import panel_form_state

    assert pec.already_line(PANEL, "f-never") == pec.GONE_LINE
    pec._INFLIGHT["f-taken"] = {"panel_id": PANEL, "owner_user_id": OWNER}          # taken: no longer the open form, saving
    assert pec.already_line(PANEL, "f-taken") == pec.ALREADY_ADDING_LINE
    pec._INFLIGHT.pop("f-taken")
    assert pec.already_line(PANEL, "f-taken") == pec.GONE_LINE
    fid = _open()
    asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert panel_form_state.get_active_form(PANEL) is None
    assert pec.already_line(PANEL, fid) == pec.ALREADY_ADDED_LINE


# ── round 14 ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
GUEST_SHAPED = ("guest", "GUEST", "guest-0001", "voice-guest", "voice-daemon", "anonymous", "", None)


def test_every_guest_shaped_id_is_a_guest_on_the_card_confirm(world, monkeypatch):
    """Round 14 item 1: any guest-shaped id on the same panel cannot Confirm a member's card (nothing written); a member can.
    Red control: the literal ``"guest"`` comparison (guest-0001 / voice-guest pass as members and save under themselves)."""
    from fastapi import HTTPException

    import routers.ui_actions as ui

    for uid in GUEST_SHAPED:
        fid = _open()
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.confirm_action_form(_Req({"panel_type": pec.PANEL_TYPE, "panel_id": PANEL, "form_id": fid}),
                                               user={"user_id": uid, "role": "guest", "panel_id": PANEL}, db=None))
        assert e.value.status_code == 403, uid
        assert world.made == [] and pec.card_state(PANEL, fid) == "open", uid


def test_the_one_guest_normaliser_decides_every_card_rule(monkeypatch):
    import panel_form_state

    monkeypatch.setenv(pec.ENV, "1")
    for uid in GUEST_SHAPED:
        assert panel_form_state.is_guest_caller(uid) and pec._is_guest(uid), uid
        assert not panel_form_state.caller_may_act(OWNER, uid), uid
        assert not pec.speaker_may_act({"owner_user_id": OWNER}, uid), uid
        assert panel_form_state.caller_may_act("voice-guest", uid), uid           # a guest's card: any guest on that panel
    assert panel_form_state.caller_may_act(OWNER, "member-other") and not panel_form_state.is_guest_caller(OWNER)
    assert not panel_form_state.caller_may_act(None, "guest-0001")                # no bound owner: a guest is refused
    panel_form_state.set_active_form(PANEL, pec.PANEL_TYPE, {"title": "x"}, owner_user_id=OWNER)
    assert panel_form_state.confirm_is_misattributed(PANEL, "guest-0001") is True
    assert panel_form_state.confirm_is_misattributed(PANEL, OWNER) is False
    panel_form_state.clear_active_form(PANEL)


def test_flag_off_confirm_misattribution_is_mains(monkeypatch):
    import panel_form_state

    monkeypatch.delenv(pec.ENV, raising=False)
    panel_form_state.set_active_form(PANEL, "calendar_event", {"title": "x"}, owner_user_id=OWNER)
    assert panel_form_state.confirm_is_misattributed(PANEL, "guest") is True
    assert panel_form_state.confirm_is_misattributed(PANEL, "guest-0001") is False      # main's rule, unchanged with the flag off
    panel_form_state.clear_active_form(PANEL)


def test_a_spoken_edit_pushes_no_words_and_a_forget_during_its_push_says_none(world, monkeypatch):
    """Round 14 item 2: the edit push names the card and the changed rows only; a forget landing during that await means the
    neutral line is returned, never the read-back with the card's words. Red control: the re-check after the await removed."""
    import forget_redact

    fid = _open(title="Zorbleton night")
    real = pec._broadcast

    async def _push(panel_id, action_type, payload, key):
        await real(panel_id, action_type, payload, key)
        forget_redact.clear_calendar_memo(OWNER)               # the forget lands during the push

    monkeypatch.setattr(pec, "_broadcast", _push)
    entry = pec._entry(PANEL, fid)
    out = asyncio.run(pec.apply_spoken(PANEL, entry, "Change the spelling of Zorbleton to Quuxhall"))
    assert out == pec.FORGOTTEN_LINE
    pushed = [a["payload"] for a in world.sent if a["action_type"] == "panel_update_field"]
    assert pushed and pushed[-1]["field"] == "_changed" and pushed[-1]["fields"] == ["title"] and pushed[-1]["form_id"] == fid
    assert "Quuxhall" not in repr(world.sent) and "Zorbleton" not in repr(world.sent)


def test_a_spoken_edit_with_no_forget_reads_back_and_a_closed_card_says_left(world, monkeypatch):
    import panel_form_state

    fid = _open(title="Zorbleton night")
    entry = pec._entry(PANEL, fid)
    out = asyncio.run(pec.apply_spoken(PANEL, entry, "Change the spelling of Zorbleton to Quuxhall"))
    assert "Quuxhall" in out
    real = pec._broadcast

    async def _push(panel_id, action_type, payload, key):
        await real(panel_id, action_type, payload, key)
        panel_form_state.clear_active_form(PANEL)              # a close lands during the push

    monkeypatch.setattr(pec, "_broadcast", _push)
    out = asyncio.run(pec.apply_spoken(PANEL, entry, "Change the spelling of Quuxhall to Flarp"))
    assert out == pec.CARD_SUPERSEDED_LINE


def test_a_failed_save_pushes_no_words(world, monkeypatch):
    import intent_router

    async def _execute_intent(intent, user_id):
        return "I couldn't add Zorbleton night."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    fid = _open(title="Zorbleton night")
    out = asyncio.run(pec.save_card(PANEL, form_id=fid, user_id=OWNER))
    assert not out.saved and out.line == "I couldn't add Zorbleton night."            # the caller's own answer
    assert "Zorbleton" not in repr(world.sent)
