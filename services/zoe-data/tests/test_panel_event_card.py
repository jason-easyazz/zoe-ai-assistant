"""The panel's just-added item card (``panel_item_card``) with its one item type, the calendar event (``panel_event_card``, flag
``ZOE_PANEL_EVENT_CARD``): saved at once for the requester, revised or removed BY ID while the card is open, requester only,
closed when listening ends (or after a few seconds without a voice session), erased hard on a forget. The REAL migrated calendar
schema in SQLite, the REAL create executor and the REAL calendar tools behind ``mcp_server.handle_tool``. Invented words only.

Each rule has a negative control in its test (the broken shape driven the other way) or in a sibling test.
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import panel_event_card as pec  # noqa: E402
import panel_item_card as core  # noqa: E402

pytestmark = pytest.mark.ci_safe

PANEL = "panel-test"
FIELDS = {"title": "Sersha's recital", "location": "the town hall", "time": "15:00", "date": "2026-12-10"}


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



# ── the world: the real schema, executor and tools ─────────────────────────────────────────────────────────────────────────
@pytest.fixture
def world(monkeypatch, tmp_path):
    import calendar_scenarios as cs
    import database
    import db_compat
    import intent_router
    import mcp_server

    monkeypatch.setenv(pec.ENV, "1")
    core._reset_for_tests()
    monkeypatch.setattr(core, "ERASE_RETRY_DELAY_S", 0)
    path = str(tmp_path / "z.db")
    cs._migrate(Path(__file__).resolve().parents[1], path)
    con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.create_function("NOW", 0, lambda: "now")
    con.executescript(cs.SEED)
    con.commit()

    class _Tx(cs._Pooled):
        def transaction(self):
            @asynccontextmanager
            async def tx():
                yield
                con.commit()
            return tx()

    pooled = _Tx(con, [])

    @asynccontextmanager
    async def _pooled():
        yield pooled

    async def _quiet(*_a, **_k):
        return None

    sent: list = []

    class _B:
        async def broadcast(self, channel, event, data):
            sent.append(data["action"])

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_B(), panel_channel=lambda p: f"panel_{p}"))
    monkeypatch.setattr(database, "get_db_ctx", _pooled)
    monkeypatch.setattr(db_compat, "get_compat_db", _pooled)
    monkeypatch.setattr(mcp_server, "_pg_get_db", _pooled)
    monkeypatch.setattr(mcp_server, "_notify_ui", _quiet)
    monkeypatch.setattr(intent_router, "_notify_ui_channel", _quiet)

    async def _create(intent, user_id):
        return await intent_router._execute_calendar_create_direct(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    yield types.SimpleNamespace(con=con, sent=sent, ANN=cs.ANN, BOB=cs.BOB)
    core._reset_for_tests()


def _req(title="Zorbleton night", date="2099-06-16", time_="16:00", **slots):
    return {"slots": {"title": title, **slots}, "date": date, "time": time_, "date_said": True, "time_said": True}


def _row(w, title=None, *, event_id=None):
    sql, arg = ("SELECT * FROM events WHERE id = ?", event_id) if event_id else ("SELECT * FROM events WHERE title = ?", title)
    r = w.con.execute(sql, (arg,)).fetchone()
    return dict(r) if r else None


def _add(w, *, owner=None, listening=True, turn_key="", **req):
    return asyncio.run(core.add(pec.KIND, PANEL, owner or w.ANN, _req(**req), turn_key=turn_key, listening=listening))


def _pushes(w):
    return [a["payload"] for a in w.sent if a["action_type"] == core.ACTION]


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)
    if core._TASKS:
        await asyncio.gather(*list(core._TASKS), return_exceptions=True)


# ── add ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_event_is_saved_at_once_for_the_requester_and_the_card_opens_content_free(world):
    out = _add(world)
    row = _row(world, "Zorbleton night")
    assert out.card_id and row and row["user_id"] == world.ANN and row["start_time"].startswith("16:00")
    assert out.line.startswith("Added: Zorbleton night")
    opened = _pushes(world)
    assert [p["op"] for p in opened] == ["open"] and opened[0]["card_id"] == out.card_id
    assert "Zorbleton" not in repr(world.sent)                       # no push carries the item's words


def test_a_retried_turn_saves_once(world):
    a = _add(world, turn_key="turn-1")
    b = _add(world, turn_key="turn-1")
    n = world.con.execute("SELECT COUNT(*) FROM events WHERE title = 'Zorbleton night'").fetchone()[0]
    assert a.card_id == b.card_id and n == 1
    _add(world, turn_key="turn-2")                                    # control: another turn is another save
    assert world.con.execute("SELECT COUNT(*) FROM events WHERE title = 'Zorbleton night'").fetchone()[0] == 2


def test_a_failed_save_says_so_and_opens_no_card(world, monkeypatch):
    import intent_router

    async def _refuse(intent, user_id):
        return "I couldn't add that just now."

    monkeypatch.setattr(intent_router, "execute_intent", _refuse)
    out = _add(world)
    assert out.line == "I couldn't add that just now." and not out.card_id and _pushes(world) == []


# ── revise / remove: by id, requester only ──────────────────────────────────────────────────────────────────────────────────
def test_a_revision_updates_the_row_by_id_and_the_refetch_shows_it(world):
    """The owner's "make it 5": the row changes by id, the push names the changed row only, the page's refetch shows the new
    value. Control: a revision by another member changes nothing (next test)."""
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    res = asyncio.run(core.revise(out.card_id, world.ANN, {"time": "17:00"}, line="Time is now 5 PM."))
    assert res.status == "ok" and res.line == "Time is now 5 PM."
    assert _row(world, event_id=rid)["start_time"].startswith("17:00")
    state, data = asyncio.run(core.read(out.card_id, world.ANN))
    assert state == "open" and data["time"] == "17:00" and data["title"] == "Zorbleton night"
    changed = [p for p in _pushes(world) if p["op"] == "changed"]
    assert changed == [{"panel_id": PANEL, "op": "changed", "card_id": out.card_id, "kind": "event", "fields": ["time"]}]


def test_only_the_requester_may_revise_remove_or_read(world):
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    for who in (world.BOB, "guest", "voice-guest", "guest-0001", None):
        assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"})).status == "not_yours", who
        assert asyncio.run(core.remove(out.card_id, who)).status == "not_yours", who
        assert asyncio.run(core.read(out.card_id, who))[0] == "not_yours", who
    assert _row(world, event_id=rid)["start_time"].startswith("16:00") and _row(world, event_id=rid)["deleted"] == 0
    # an unidentified tap that the route bound to the card's own panel counts as the requester's; a member never does
    assert asyncio.run(core.revise(out.card_id, "guest", {"time": "09:00"}, panel_tap=True)).status == "ok"
    assert asyncio.run(core.revise(out.card_id, world.BOB, {"time": "10:00"}, panel_tap=True)).status == "not_yours"
    assert _row(world, event_id=rid)["start_time"].startswith("09:00")


def test_remove_deletes_by_id_and_the_card_reads_gone(world):
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    res = asyncio.run(core.remove(out.card_id, world.ANN))
    assert res.status == "removed" and res.line == pec.REMOVED_LINE and _row(world, event_id=rid)["deleted"] == 1
    assert [p["op"] for p in _pushes(world)][-1] == "removed"
    assert asyncio.run(core.read(out.card_id, world.ANN))[0] == "gone"
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"      # after: told, nothing done


# ── closing ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_card_without_a_voice_session_closes_after_its_window_and_a_revision_restarts_it(world, monkeypatch):
    out = _add(world, listening=False)
    rid = _row(world, "Zorbleton night")["id"]
    core.shown(out.card_id)
    card = core.get(out.card_id)
    assert card.deadline is not None and card.deadline - card.last_at == core.WINDOW_S
    card.deadline -= 3.0
    before = card.deadline
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "18:00"})).status == "ok"
    assert card.deadline > before                                       # an accepted revision restarts the seconds
    card.deadline = time.monotonic() - 0.01                             # the window is over
    res = asyncio.run(core.revise(out.card_id, world.ANN, {"time": "19:00"}))
    assert res.status == "closed" and res.line == core.CLOSED_LINE
    assert _row(world, event_id=rid)["start_time"].startswith("18:00")


def test_a_listening_card_has_no_timer_but_the_safety_cap_ends_it(world):
    out = _add(world, listening=True)
    core.shown(out.card_id, spoken_s=2.0)
    card = core.get(out.card_id)
    assert card.deadline is None
    card.last_at = time.monotonic() - core.CAP_S - 1                     # the end-of-listening signal was lost
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"


def test_the_page_closing_it_ends_revisions(world):
    out = _add(world)
    assert asyncio.run(core.close(out.card_id, world.BOB)).status == "not_yours"
    assert asyncio.run(core.close(out.card_id, "guest", panel_tap=True)).status == "ok"
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"


# ── spoken, in the follow-up window ─────────────────────────────────────────────────────────────────────────────────────────
_REQUESTER = object()


def _say(w, text, who=_REQUESTER, *, window=True, cancel=False, confirm=False):
    who = w.ANN if who is _REQUESTER else who      # "" and None are callers too (unidentified)
    return asyncio.run(core.spoken(PANEL, who, text, window_turn=window, cancel=cancel, confirm=confirm))


def test_a_spoken_edit_in_the_follow_up_window_revises_the_saved_row(world):
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    said = _say(world, "change the time to 5")
    assert said.line == "Time is now 5 PM." and _row(world, event_id=rid)["start_time"].startswith("17:00")
    said = _say(world, "change the spelling of zorbleton to Quuxhall")
    assert said.line == "Title is now Quuxhall night." and _row(world, event_id=rid)["title"] == "Quuxhall night"
    assert out.card_id == said.card_id
    assert _say(world, "what's the weather tomorrow") is None                 # not about the card: ordinary chat, card stays
    assert core._open(core.get(out.card_id))


def test_another_voice_is_refused_and_changes_nothing(world):
    _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    assert _say(world, "change the time to 5", world.BOB).line == core.NOT_YOURS_LINE
    assert _say(world, "undo", "voice-guest", cancel=True).line == core.NOT_YOURS_LINE
    assert _row(world, event_id=rid)["start_time"].startswith("16:00") and _row(world, event_id=rid)["deleted"] == 0


def test_undo_no_or_cancel_removes_it_and_yes_just_closes(world):
    _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    assert _say(world, "undo", cancel=True).line == pec.REMOVED_LINE and _row(world, event_id=rid)["deleted"] == 1
    out = _add(world, title="Quuxhall night")
    assert _say(world, "that's right", confirm=True).line == core.OK_LINE
    assert not core._open(core.get(out.card_id)) and _row(world, "Quuxhall night")["deleted"] == 0


def test_a_new_wake_word_closes_a_listening_card(world):
    out = _add(world)
    assert _say(world, "change the time to 5", window=False) is None          # the ordinary voice path takes it
    assert not core._open(core.get(out.card_id)) and _row(world, "Zorbleton night")["start_time"].startswith("16:00")


def test_two_cards_in_a_row_an_id_less_revision_goes_to_the_requesters_newest(world):
    a = _add(world, title="Zorbleton night")
    b = _add(world, owner=world.BOB, title="Quuxhall night")
    core.get(b.card_id).last_at += 1
    assert _say(world, "change the time to 5").card_id == a.card_id          # ANN's own card, not the newer card of BOB
    assert _row(world, "Zorbleton night")["start_time"].startswith("17:00") and _row(world, "Quuxhall night")["start_time"].startswith("16:00")


def test_a_late_spoken_revision_on_a_closed_timer_card_is_told_so(world):
    out = _add(world, listening=False)
    core.shown(out.card_id)
    core.get(out.card_id).deadline = time.monotonic() - 0.01
    assert _say(world, "change the time to 5", window=False).line == core.CLOSED_LINE
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")


# ── forget ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_forget_while_the_card_is_open_erases_the_row_hard_and_closes_it(world):
    """Control: a forget of SOMEONE ELSE leaves the card and the row alone."""
    import forget_redact

    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]

    async def scene():
        forget_redact.clear_calendar_memo(world.BOB)
        await forget_redact.settle_item_cards(world.BOB)
        assert _row(world, event_id=rid) is not None and core._open(core.get(out.card_id))
        forget_redact.clear_calendar_memo(world.ANN)
        await forget_redact.settle_item_cards(world.ANN)      # the forget's awaited half: done when it returns
        assert _row(world, event_id=rid) is None
        await _drain()

    asyncio.run(scene())
    assert _row(world, event_id=rid) is None                              # physically gone, not soft-deleted
    assert _pushes(world)[-1]["op"] == "close" and core.get(out.card_id) is None


def test_a_forget_after_the_card_closed_is_ordinary_forget(world):
    import forget_redact

    out = _add(world)
    asyncio.run(core.close(out.card_id, world.ANN))

    async def scene():
        forget_redact.clear_calendar_memo(world.ANN)
        await forget_redact.settle_item_cards(world.ANN)

    asyncio.run(scene())
    assert _row(world, "Zorbleton night") is not None


def test_a_forget_during_the_save_erases_what_it_wrote_and_says_only_the_neutral_line(world, monkeypatch):
    import forget_redact
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        forget_redact.clear_calendar_memo(user_id)
        return await real(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    out = _add(world)
    assert out.forgotten and out.line == core.FORGOTTEN_LINE and not out.card_id and _row(world, "Zorbleton night") is None
    assert "Zorbleton" not in repr(world.sent)


def test_a_failed_erase_is_retried_then_left_to_the_forget_retry_and_counted(world, monkeypatch, caplog):
    import calendar_forget
    import memory_forget_cascade

    tries, marked = [], []

    async def _erase(user_id, event_id):
        tries.append(event_id)
        raise ConnectionError("store down")

    async def _mark(user_id, event_id):
        marked.append(event_id)
        return True

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    monkeypatch.setattr(memory_forget_cascade, "mark_card_erase_pending", _mark)
    before = core.ERASE_FAILURES
    with caplog.at_level("ERROR"):
        failed = asyncio.run(core._erase(pec.ADAPTER, world.ANN, ["ev-1"]))
    assert failed == 0 and tries == ["ev-1", "ev-1"] and marked == ["ev-1"] and core.ERASE_FAILURES == before + 1    # durably owed
    assert any(r.levelname == "ERROR" and "NOT erased" in r.getMessage() for r in caplog.records)

    async def _no(user_id, event_id):
        return False

    monkeypatch.setattr(memory_forget_cascade, "mark_card_erase_pending", _no)      # nowhere durable: counted as lost
    assert asyncio.run(core._erase(pec.ADAPTER, world.ANN, ["ev-1"])) == 1


def test_the_erase_marker_goes_to_a_local_file_when_the_ledger_cannot_take_it_and_the_retry_finishes_it(world, monkeypatch,
                                                                                                       tmp_path):
    """Both branches: the ledger takes it (no file); the ledger cannot (the file holds a salted hash, no id, no words) and the
    forget retry erases the row and clears the mark."""
    import memory_forget_cascade as mfc
    import memory_forgotten

    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", tmp_path / "pending" / "card_erases.json")
    ok_ledger: list = []

    async def _yes(user_id, labels, actor=""):
        ok_ledger.extend(labels)
        return True

    async def _no(user_id, labels, actor=""):
        return False                     # what the real one answers with no salt

    monkeypatch.setattr(memory_forgotten, "configured", lambda: True)
    monkeypatch.setattr(memory_forgotten, "mark_pending", _yes)
    assert asyncio.run(mfc.mark_card_erase_pending(world.ANN, "ev-x")) is True
    assert ok_ledger == [mfc.CARD_ERASE_PREFIX + "ev-x", mfc.CARD_ERASE_ANY] and not mfc.CARD_ERASE_FILE.exists()

    _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    monkeypatch.setattr(memory_forgotten, "configured", lambda: False)      # no salt: the ledger cannot take a marker
    monkeypatch.setattr(memory_forgotten, "mark_pending", _no)
    assert asyncio.run(mfc.mark_card_erase_pending(world.ANN, rid)) is True
    blob = mfc.CARD_ERASE_FILE.read_text()
    assert rid not in blob and "Zorbleton" not in blob and world.ANN in blob
    assert asyncio.run(mfc.retry_card_erases(world.ANN)) == 1
    assert _row(world, event_id=rid) is None and world.ANN not in mfc.CARD_ERASE_FILE.read_text()


def test_with_the_flag_off_and_no_card_a_forget_runs_nothing_here(world, monkeypatch):
    monkeypatch.delenv(pec.ENV)
    assert core.forget_member(world.ANN) == 0 and core._FORGOTTEN == {}
    monkeypatch.setenv(pec.ENV, "1")                                 # control: on, the forget is stamped (a save in flight sees it)
    core.forget_member(world.ANN)
    assert world.ANN in core._FORGOTTEN


# ── the routes ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Req:
    def __init__(self, body=None):
        self._body = body or {}

    async def json(self):
        return self._body


def test_routes_bind_a_panel_caller_to_the_cards_own_panel_and_refuse_other_members(world, monkeypatch):
    from fastapi import HTTPException

    import panel_principal
    import routers.ui_actions as ui

    out = _add(world)

    async def _panel_of(request, user):
        return user.get("panel_id")

    monkeypatch.setattr(panel_principal, "panel_of", _panel_of)
    elsewhere = {"user_id": "guest", "panel_id": "panel-other"}
    here = {"user_id": "guest", "panel_id": PANEL}
    for user, code in ((elsewhere, 403), ({"user_id": world.BOB}, 403)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.item_card_read(_Req(), panel_id=PANEL, card_id=out.card_id, user=user))
        assert e.value.status_code == code
        with pytest.raises(HTTPException) as e:
            asyncio.run(ui.item_card_act(_Req({"panel_id": PANEL, "card_id": out.card_id, "op": "revise", "field": "time",
                                               "value": "09:00"}), user=user))
        assert e.value.status_code == code
    got = asyncio.run(ui.item_card_read(_Req(), panel_id=PANEL, card_id=out.card_id, user=here))
    assert got["state"] == "open" and got["data"]["title"] == "Zorbleton night"
    done = asyncio.run(ui.item_card_act(_Req({"panel_id": PANEL, "card_id": out.card_id, "op": "revise", "field": "time",
                                              "value": "09:00"}), user=here))
    assert done["status"] == "ok" and _row(world, "Zorbleton night")["start_time"].startswith("09:00")
    with pytest.raises(HTTPException) as e:      # only the touch fields: a title is said, never typed
        asyncio.run(ui.item_card_act(_Req({"panel_id": PANEL, "card_id": out.card_id, "op": "revise", "field": "title",
                                           "value": "x"}), user=here))
    assert e.value.status_code == 400


def test_routes_are_404_with_the_flag_off(world, monkeypatch):
    from fastapi import HTTPException

    import routers.ui_actions as ui

    out = _add(world)
    monkeypatch.delenv(pec.ENV)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ui.item_card_read(_Req(), panel_id=PANEL, card_id=out.card_id, user={"user_id": world.ANN}))
    assert e.value.status_code == 404


# ── kept from the Confirm era: the save's own receipt, a rolled-back row, a failure after the write ───────────────────────────
def test_an_independent_create_during_the_save_is_never_taken_as_the_cards(world, monkeypatch):
    """Another create by the same member lands while the card's save awaits: only the card's OWN receipt turn names its row, so
    revisions and removal can only ever reach that row. Red control: the receipt read without ``turn=`` -> two rows, no card."""
    import intent_router
    import write_receipts

    real = intent_router._execute_calendar_create_direct
    gate = asyncio.Event()

    async def _other():
        await gate.wait()
        write_receipts.record(world.ANN, "calendar", "ev-neighbour", "create_event_record")

    async def _create(intent, user_id):
        gate.set()
        for _ in range(3):
            await asyncio.sleep(0)
        return await real(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)

    async def scene():
        t = asyncio.create_task(_other())
        out = await core.add(pec.KIND, PANEL, world.ANN, _req(), listening=True)
        await t
        return out

    out = asyncio.run(scene())
    assert out.card_id and core.get(out.card_id).item_id == _row(world, "Zorbleton night")["id"]


def test_a_receipt_whose_row_is_not_there_opens_no_card(world, monkeypatch):
    async def _gone(event_id):
        return False

    monkeypatch.setattr(pec, "_row_exists", _gone)
    out = _add(world)
    assert not out.card_id and _pushes(world) == []


def test_a_failure_after_the_write_still_opens_the_card_for_the_row_it_wrote(world, monkeypatch):
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        await real(intent, user_id)
        raise ConnectionError("after the write")

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    out = _add(world)
    assert out.card_id and core.get(out.card_id).item_id == _row(world, "Zorbleton night")["id"]


def test_a_failed_save_pushes_no_words(world, monkeypatch):
    import intent_router

    async def _refuse(intent, user_id):
        return "I couldn't add Zorbleton night."

    monkeypatch.setattr(intent_router, "execute_intent", _refuse)
    out = _add(world)
    assert out.line == "I couldn't add Zorbleton night." and world.sent == []


def test_the_window_ending_during_the_revisions_own_read_still_refuses_the_write(world, monkeypatch):
    """The open check runs again right before the write, after the adapter's own awaits. Control run: that check removed ->
    the write lands after the window."""
    out = _add(world, listening=False)
    core.shown(out.card_id)
    real = pec._fetch

    async def _slow(owner, eid):
        got = await real(owner, eid)
        core.get(out.card_id).deadline = time.monotonic() - 0.01      # the window ends while the row is read
        return got

    monkeypatch.setattr(pec, "_fetch", _slow)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")


# ── requester only, on every entry point, for every guest-shaped id ─────────────────────────────────────────────────────────
GUEST_SHAPED = ("guest", "GUEST", "guest-0001", "voice-guest", "voice-daemon", "anonymous", "", None)


@pytest.mark.parametrize("who", GUEST_SHAPED + ("bob-0002",))
def test_requester_only_on_every_entry_point(world, who):
    """Voice revise, voice cancel, tap revise, tap remove, the read by id, Done: a member's card refuses every guest-shaped id
    and another member, and nothing is written. Control: the requester passes each (other tests)."""
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    assert _say(world, "change the time to 5", who).line == core.NOT_YOURS_LINE
    assert _say(world, "undo", who, cancel=True).line == core.NOT_YOURS_LINE
    assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"})).status == "not_yours"
    assert asyncio.run(core.remove(out.card_id, who)).status == "not_yours"
    assert asyncio.run(core.read(out.card_id, who))[0] == "not_yours"
    assert asyncio.run(core.close(out.card_id, who)).status == "not_yours"
    row = _row(world, event_id=rid)
    assert row["start_time"].startswith("16:00") and row["deleted"] == 0 and core._open(core.get(out.card_id))


@pytest.mark.parametrize("who", GUEST_SHAPED)
def test_a_guest_shaped_tap_from_another_panel_is_refused_by_the_routes(world, monkeypatch, who):
    from fastapi import HTTPException

    import panel_principal
    import routers.ui_actions as ui

    out = _add(world)

    async def _panel_of(request, user):
        return "panel-other"

    monkeypatch.setattr(panel_principal, "panel_of", _panel_of)
    for call in (lambda u: ui.item_card_read(_Req(), panel_id=PANEL, card_id=out.card_id, user=u),
                 lambda u: ui.item_card_act(_Req({"panel_id": PANEL, "card_id": out.card_id, "op": "remove"}), user=u)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call({"user_id": who}))
        assert e.value.status_code == 403
    assert _row(world, "Zorbleton night")["deleted"] == 0


def test_the_revision_is_written_for_the_requester_whoever_tapped(world):
    """A bound panel tap revises the REQUESTER's row (the tool acts for the card's owner, never the caller)."""
    out = _add(world)
    assert asyncio.run(core.revise(out.card_id, "guest", {"category": "work"}, panel_tap=True)).status == "ok"
    row = _row(world, "Zorbleton night")
    assert row["user_id"] == world.ANN and row["category"] == "work"


# ── forget during a revision ────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_forget_during_a_revision_erases_the_row_and_says_only_the_neutral_line(world, monkeypatch):
    import forget_redact

    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    real = pec._tool

    async def _tool(name, args):
        got = await real(name, args)
        forget_redact.clear_calendar_memo(world.ANN)              # the forget lands during the write
        return got

    monkeypatch.setattr(pec, "_tool", _tool)

    async def scene():
        settle = asyncio.ensure_future(_settle_later())
        res = await core.revise(out.card_id, world.ANN, {"time": "17:00"}, line="Time is now 5 PM.")
        await settle
        return res

    async def _settle_later():
        await asyncio.sleep(0)
        await forget_redact.settle_item_cards(world.ANN)

    res = asyncio.run(scene())
    assert res.status == "forgotten" and res.line == core.FORGOTTEN_LINE and _row(world, event_id=rid) is None


def test_a_failed_erase_that_succeeds_on_its_retry_counts_nothing(world, monkeypatch):
    import calendar_forget

    tries: list = []

    async def _erase(user_id, event_id):
        tries.append(event_id)
        if len(tries) == 1:
            raise ConnectionError("blip")
        return 1

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    before = core.ERASE_FAILURES
    assert asyncio.run(core._erase(pec.ADAPTER, world.ANN, ["ev-1"])) == 0
    assert tries == ["ev-1", "ev-1"] and core.ERASE_FAILURES == before


def test_the_forget_retry_finishes_a_ledger_marker(world, monkeypatch):
    import memory_forget_cascade as mfc
    import memory_forgotten

    _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    marks: set = set()

    async def _mark(user_id, labels, actor=""):
        marks.update(labels)
        return True

    async def _pending(user_id, labels):
        return [x for x in labels if x in marks]

    async def _clear(user_id, labels):
        marks.difference_update(labels)
        return len(labels)

    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", Path(world.con.execute("PRAGMA database_list").fetchone()[2]).parent / "none.json")
    monkeypatch.setattr(memory_forgotten, "configured", lambda: True)
    monkeypatch.setattr(memory_forgotten, "mark_pending", _mark)
    monkeypatch.setattr(memory_forgotten, "pending_labels", _pending)
    monkeypatch.setattr(memory_forgotten, "clear_pending", _clear)
    assert asyncio.run(mfc.mark_card_erase_pending(world.ANN, rid))
    assert asyncio.run(mfc.retry_card_erases(world.ANN)) == 1 and _row(world, event_id=rid) is None and not marks



# ── round 16: the forget AWAITS the erase; nothing writes after it; flag-off retry touches nothing ──────────────────────────
def test_the_forget_reports_done_only_once_the_row_is_gone(world):
    """The forget's async half returns with the row already erased: a process stop right after it leaves nothing readable.
    Red control: the erase scheduled (fire and forget) -> the row is still there when the forget returns."""
    import forget_redact

    _add(world)
    rid = _row(world, "Zorbleton night")["id"]

    async def scene():
        forget_redact.clear_calendar_memo(world.ANN)
        await forget_redact.settle_item_cards(world.ANN)
        return _row(world, event_id=rid)          # read BEFORE anything else gets a chance to run ("the process stops")

    assert asyncio.run(scene()) is None


def test_an_erase_that_fails_is_durably_marked_before_the_forget_reports_done(world, monkeypatch, tmp_path):
    """Kill point: both erase attempts fail. The forget returns only after the marker is durable (here the local file, the
    ledger having no salt), so a stop right after it leaves a retry record; when not even that can be written, the forget
    FAILS (the caller does not say forgotten)."""
    import calendar_forget
    import forget_redact
    import memory_forget_cascade as mfc
    import memory_forgotten

    async def _down(user_id, event_id):
        raise ConnectionError("store down")

    monkeypatch.setattr(calendar_forget, "erase_event", _down)
    monkeypatch.setattr(memory_forgotten, "configured", lambda: False)
    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", tmp_path / "pending" / "card_erases.json")
    _add(world)

    async def scene():
        forget_redact.clear_calendar_memo(world.ANN)
        await forget_redact.settle_item_cards(world.ANN)
        return mfc.CARD_ERASE_FILE.exists()

    assert asyncio.run(scene()) is True and world.ANN in mfc.CARD_ERASE_FILE.read_text()
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the directory should be")
    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", blocker / "card_erases.json")      # nowhere durable to write
    _add(world, title="Quuxhall night")

    async def scene2():
        forget_redact.clear_calendar_memo(world.ANN)
        await forget_redact.settle_item_cards(world.ANN)

    with pytest.raises(RuntimeError):
        asyncio.run(scene2())


def test_a_forget_mid_revision_erases_after_the_write_never_before(world, monkeypatch):
    """The revision holds the card's lock across its tool call; the forget's erase waits for it, so the order is write THEN
    erase and no row is left. Red control: no lock -> the erase runs while the write is in flight."""
    import calendar_forget
    import forget_redact

    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    order: list = []
    real_tool, real_erase = pec._tool, calendar_forget.erase_event

    async def _tool(name, args):
        forget_redact.clear_calendar_memo(world.ANN)
        settle = asyncio.ensure_future(forget_redact.settle_item_cards(world.ANN))
        for _ in range(5):
            await asyncio.sleep(0)                                  # the forget's erase gets every chance to run first
        got = await real_tool(name, args)
        order.append("write")
        return got, settle

    async def _erase(user_id, event_id):
        order.append("erase")
        return await real_erase(user_id, event_id)

    async def _tool_shim(name, args):
        got, settle = await _tool(name, args)
        _tool_shim.settle = settle
        return got

    monkeypatch.setattr(pec, "_tool", _tool_shim)
    monkeypatch.setattr(calendar_forget, "erase_event", _erase)

    async def scene():
        res = await core.revise(out.card_id, world.ANN, {"time": "17:00"})
        await _tool_shim.settle
        return res

    res = asyncio.run(scene())
    assert order == ["write", "erase"] and _row(world, event_id=rid) is None and res.status == "forgotten"


def test_flag_off_the_forget_retry_touches_no_card_store(world, monkeypatch, tmp_path):
    """With the card off and no marker anywhere, ``retry_pending`` does main's work only: no event read, no file access at all
    (the file was looked at once, at import). A marker written while the card was on is still retried after it is turned off
    (the import's look, or this process's own write, says so). File reads and writes never run on the event loop's thread."""
    import threading

    import calendar_forget
    import memory_forget_cascade as mfc
    import memory_forgotten

    monkeypatch.delenv(pec.ENV)
    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", tmp_path / "pending" / "card_erases.json")
    monkeypatch.setattr(mfc, "_CARD_FILE_PRESENT", False)              # what the import saw: no file
    reads: list = []

    async def _ids(user_id):
        reads.append("events")
        return []

    async def _none(user_id, labels):
        return []

    monkeypatch.setattr(calendar_forget, "own_event_ids", _ids)
    monkeypatch.setattr(memory_forgotten, "pending_labels", _none)
    real_load = mfc._card_file_load
    threads: list = []

    def _load():
        threads.append(threading.get_ident())
        return real_load()

    monkeypatch.setattr(mfc, "_card_file_load", _load)
    assert asyncio.run(mfc.retry_pending(world.ANN)) is None and reads == [] and threads == []
    mfc._card_file_add(world.ANN, "ev-gone")                       # a marker left while the card was on
    threads.clear()                                                   # (that write ran here, in the test itself)
    loop_thread: list = []

    async def scene():
        loop_thread.append(threading.get_ident())
        return await mfc.retry_pending(world.ANN)

    asyncio.run(scene())
    assert reads == ["events"] and threads and loop_thread[0] not in threads


# ── round 17: a forget during the save, the turn key before the await, the marker file under a lock ────────────────────────
def _forget_now(world, snaps):
    """The forget, landing NOW: its sync half, then its awaited half as its own task; at the moment that task COMPLETES (the
    forget reports done) the row is looked at."""
    import forget_redact

    forget_redact.clear_calendar_memo(world.ANN)
    t = asyncio.ensure_future(forget_redact.settle_item_cards(world.ANN))
    t.add_done_callback(lambda task: snaps.append((_row(world, "Zorbleton night"), task.exception())))
    return t


@pytest.mark.parametrize("where", ["before_the_write", "after_the_write", "row_check", "open_push"])
def test_a_forget_at_any_await_in_add_leaves_no_row_when_it_reports_done(world, monkeypatch, where):
    """Kill point at the forget's COMPLETION: at whichever await inside ``add`` the forget lands, when the forget returns the row
    is gone. Red control: the card registered only after the save -> a forget during the save finds no card and reports done
    while the row is still there."""
    import intent_router

    snaps: list = []
    tasks: list = []
    real_create = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        if where == "before_the_write":
            tasks.append(_forget_now(world, snaps))
            for _ in range(3):
                await asyncio.sleep(0)
        out = await real_create(intent, user_id)
        if where == "after_the_write":
            tasks.append(_forget_now(world, snaps))
            for _ in range(3):
                await asyncio.sleep(0)
        return out

    real_exists, real_push = pec._row_exists, core._push

    async def _exists(event_id):
        if where == "row_check":
            tasks.append(_forget_now(world, snaps))
            for _ in range(3):
                await asyncio.sleep(0)
        return await real_exists(event_id)

    async def _push(card, op, **extra):
        if where == "open_push" and op == "open":
            tasks.append(_forget_now(world, snaps))
            for _ in range(3):
                await asyncio.sleep(0)
        return await real_push(card, op, **extra)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    monkeypatch.setattr(pec, "_row_exists", _exists)
    monkeypatch.setattr(core, "_push", _push)

    async def scene():
        out = await core.add(pec.KIND, PANEL, world.ANN, _req(), listening=True)
        await asyncio.gather(*tasks)
        return out

    asyncio.run(scene())
    assert snaps and snaps[0][1] is None and snaps[0][0] is None, snaps


def test_a_hung_save_fails_the_forget_and_its_row_is_still_erased_when_the_save_ends(world, monkeypatch):
    """A save that outlasts ``SAVE_WAIT_S``: the forget FAILS (it never says done while it cannot know what was written); when
    the save does end, ``add`` sees the forget and erases what it wrote."""
    import forget_redact
    import intent_router

    monkeypatch.setattr(core, "SAVE_WAIT_S", 0.05)
    real_create = intent_router._execute_calendar_create_direct
    release = []

    async def _create(intent, user_id):
        gate = asyncio.Event()
        release.append(gate)
        await gate.wait()
        return await real_create(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)

    async def scene():
        add = asyncio.ensure_future(core.add(pec.KIND, PANEL, world.ANN, _req(), listening=True))
        while not release:
            await asyncio.sleep(0)
        forget_redact.clear_calendar_memo(world.ANN)
        with pytest.raises(RuntimeError):
            await forget_redact.settle_item_cards(world.ANN)
        release[0].set()
        return await add

    out = asyncio.run(scene())
    assert out.forgotten and out.line == core.FORGOTTEN_LINE and _row(world, "Zorbleton night") is None


def test_two_overlapping_adds_with_one_turn_key_save_once(world, monkeypatch):
    """The key is recorded before the save is awaited. Red control: recorded after the save -> two rows."""
    import intent_router

    real_create = intent_router._execute_calendar_create_direct

    async def _slow(intent, user_id):
        for _ in range(5):
            await asyncio.sleep(0)
        return await real_create(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _slow)

    async def scene():
        return await asyncio.gather(core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-1", listening=True),
                                    core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-1", listening=True))

    a, b = asyncio.run(scene())
    n = world.con.execute("SELECT COUNT(*) FROM events WHERE title = 'Zorbleton night'").fetchone()[0]
    assert n == 1 and a.card_id and a.card_id == b.card_id and a.line == b.line


def test_the_placeholder_is_never_shown_fetched_or_revisable(world, monkeypatch):
    import intent_router

    seen: list = []
    real_create = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        cid = next(iter(core._CARDS))
        seen.append((await core.read(cid, world.ANN))[0])
        seen.append((await core.revise(cid, world.ANN, {"time": "09:00"})).status)
        seen.append(core._newest(PANEL, world.ANN))
        return await real_create(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    _add(world)
    assert seen == ["gone", "closed", None] and [a["payload"]["op"] for a in world.sent] == ["open"]


def test_concurrent_failed_erases_and_a_racing_retry_lose_no_marker(world, monkeypatch, tmp_path):
    """The file's read-modify-write runs whole under one lock, with a unique temp file. Two failed erases at once keep both
    markers; a retry running while a new marker is written keeps the new one. Red control: the old unlocked load/save with one
    temp name -> a marker is lost."""
    import calendar_forget
    import memory_forget_cascade as mfc
    import memory_forgotten

    monkeypatch.setattr(mfc, "CARD_ERASE_FILE", tmp_path / "pending" / "card_erases.json")
    monkeypatch.setattr(memory_forgotten, "configured", lambda: False)

    async def _no(user_id, labels, actor=""):
        return False

    monkeypatch.setattr(memory_forgotten, "mark_pending", _no)

    async def both():
        return await asyncio.gather(*(mfc.mark_card_erase_pending(world.ANN, f"ev-{i}") for i in range(8)))

    assert all(asyncio.run(both()))
    d = mfc._card_file_load()
    assert len(d["marks"]) == 8 and not list(mfc.CARD_ERASE_FILE.parent.glob(".card_erases.*"))

    _add(world, title="Zorbleton night")
    _add(world, title="Quuxhall night")
    a, b = _row(world, "Zorbleton night")["id"], _row(world, "Quuxhall night")["id"]
    asyncio.run(mfc.mark_card_erase_pending(world.ANN, a))
    real_erase = calendar_forget.erase_event

    async def _erase(user_id, event_id):
        if event_id == a:
            await mfc.mark_card_erase_pending(world.ANN, b)          # a new obligation lands while the retry runs
        return await real_erase(user_id, event_id)

    monkeypatch.setattr(calendar_forget, "erase_event", _erase)
    assert asyncio.run(mfc.retry_card_erases(world.ANN, ledger=False)) == 1
    hb = mfc._card_hash(mfc._card_file_load()["salt"], world.ANN, b)
    assert any(m["h"] == hb for m in mfc._card_file_load()["marks"]) and _row(world, event_id=a) is None
