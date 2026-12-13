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


def _add(w, *, owner=None, listening=True, turn_key="", panel=PANEL, **req):
    return asyncio.run(core.add(pec.KIND, panel, owner or w.ANN, _req(**req), turn_key=turn_key, listening=listening))


def _pushes(w):
    return [a["payload"] for a in w.sent if a["action_type"] == core.ACTION]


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
    assert asyncio.run(core.revise(out.card_id, "guest", {"time": "09:00"}, panel=PANEL, panel_tap=True)).status == "ok"
    assert asyncio.run(core.revise(out.card_id, world.BOB, {"time": "10:00"}, panel=PANEL, panel_tap=True)).status == "not_yours"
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


def test_a_listening_card_is_ended_by_the_safety_cap_whatever_its_listening_clock_says(world):
    out = _add(world, listening=True)
    core.shown(out.card_id, spoken_s=2.0)
    card = core.get(out.card_id)
    card.deadline = time.monotonic() + 1000                             # (listening kept extending it)
    card.last_at = time.monotonic() - core.CAP_S - 1
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"


# ── the SERVER ends listening (not only the page's close) ───────────────────────────────────────────────────────────────────
def test_any_turn_on_the_panel_that_is_not_a_follow_up_ends_listening(world):
    """A new wake word, a typed turn, any turn kind without a follow-up / conversation window: the voice card closes on the
    server and a later revision is refused. Controls: a follow-up turn keeps it; a turn on ANOTHER panel does not touch it."""
    out = _add(world, listening=True)
    core.shown(out.card_id)
    core.note_turn("panel-other", window_turn=False)
    core.note_turn(PANEL, window_turn=True)
    assert core._open(core.get(out.card_id))
    core.note_turn(PANEL, window_turn=False)
    assert core.get(out.card_id).closed
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")


def test_listening_ends_on_the_servers_own_clock_when_no_close_arrives(world):
    """No close from the page (it was lost): ``LISTEN_IDLE_S`` after the line ends (or the last window opened) the card refuses
    revisions, by touch or by voice, and says so truthfully. A window that opens in time extends it; one after does not revive
    it. Control: inside the time the same revision lands."""
    out = _add(world, listening=True)
    core.shown(out.card_id)
    card = core.get(out.card_id)
    assert abs(card.deadline - (card.last_at + core.LISTEN_IDLE_S)) < 0.01
    card.deadline = time.monotonic() + 0.5
    core.note_wake(PANEL)                                               # a follow-up window opened in time
    assert card.deadline > time.monotonic() + core.LISTEN_IDLE_S - 1
    card.deadline = time.monotonic() - 0.01                             # ... and closed unanswered: the page's close was lost
    core.note_wake(PANEL)                                               # a later window does not revive it
    assert not core._open(card)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"
    assert _say(world, "change the time to 5").line == core.CLOSED_LINE
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")


def test_a_follow_up_that_arrived_in_time_keeps_the_card_for_its_answer(world):
    out = _add(world, listening=True)
    core.shown(out.card_id)
    card = core.get(out.card_id)
    core.note_turn(PANEL, window_turn=True, at=time.monotonic())
    assert card.deadline >= time.monotonic() + core.LISTEN_TURN_S - 1
    card.deadline = time.monotonic() - 5
    core.note_turn(PANEL, window_turn=True, at=time.monotonic())      # arrived after listening ended: no extension
    assert not core._open(card)


def test_a_follow_up_handled_after_listening_ended_never_reopens_the_card(world):
    """It ARRIVED while the card was listening, but is handled after listening ended: the card stays ended (the page has
    closed it by then). Control: judged at the arrival time, the ended card is opened again for another turn."""
    out = _add(world, listening=True)
    core.shown(out.card_id)
    card = core.get(out.card_id)
    arrived = time.monotonic() - 3
    card.deadline = time.monotonic() - 1                  # listening ended after the upload arrived, before it is handled
    core.note_turn(PANEL, window_turn=True, at=arrived)
    assert not core._open(card) and card.deadline < time.monotonic()


@pytest.mark.parametrize("bad", ["soon", "", [], {}, object()])
def test_a_malformed_arrival_time_is_survived_and_extends_nothing(world, bad):
    out = _add(world, listening=True)
    core.shown(out.card_id)
    card = core.get(out.card_id)
    before = card.deadline
    core.note_turn(PANEL, window_turn=True, at=bad)       # must not raise inside the voice command
    assert card.deadline == before


def test_the_page_closing_it_ends_revisions(world):
    out = _add(world)
    assert core.close(out.card_id, world.BOB).status == "not_yours"
    assert core.close(out.card_id, "guest", panel=PANEL, panel_tap=True).status == "ok"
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


def test_another_speakers_words_never_cause_a_read_of_the_requesters_event(world, monkeypatch):
    """WHO is decided before the read: for another member or a guest voice the saved event is not fetched at all (their words
    are parsed against nothing, enough for the not-yours line). Control: the requester's own words do fetch it."""
    _add(world)
    reads = []
    real = pec.ADAPTER.fetch

    async def _counted(owner, eid):
        reads.append(owner)
        return await real(owner, eid)

    monkeypatch.setattr(pec.ADAPTER, "fetch", _counted)
    assert _say(world, "change the time to 5", world.BOB).line == core.NOT_YOURS_LINE
    assert _say(world, "change the time to 5", "voice-guest").line == core.NOT_YOURS_LINE
    assert reads == []
    _say(world, "change the time to 5")
    assert reads and set(reads) == {world.ANN}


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


def test_a_second_card_on_the_panel_retires_the_first_and_its_event_stands(world):
    """The panel shows ONE card: a second add in the same follow-up chain retires the first (closed, its event kept), so after
    Done on the second a "cancel that" cannot fall back to the hidden first card. Red control: without the retirement the
    cancellation deletes the first event."""
    a = _add(world, title="Zorbleton night")
    b = _add(world, title="Quuxhall night")
    assert core.get(a.card_id).closed and not core.get(b.card_id).closed
    assert [p["op"] for p in _pushes(world) if p["card_id"] == a.card_id][-1] == "close"
    assert core.close(b.card_id, world.ANN).status == "ok"                  # Done on the second
    assert _say(world, "cancel that", cancel=True) is None                 # nothing open: ordinary chat's
    assert _row(world, "Zorbleton night")["deleted"] == 0 and _row(world, "Quuxhall night")["deleted"] == 0
    c = _add(world, owner=world.BOB, title="Quibble lunch", panel="panel-other")      # another panel's card is not touched
    assert not core.get(c.card_id).closed


def test_an_id_less_revision_goes_to_the_requesters_own_card_on_the_panel(world):
    """Another member's card on ANOTHER panel never takes ANN's words; ANN's own card does."""
    a = _add(world, title="Zorbleton night")
    _add(world, owner=world.BOB, title="Quuxhall night", panel="panel-other")
    assert _say(world, "change the time to 5").card_id == a.card_id
    assert _row(world, "Zorbleton night")["start_time"].startswith("17:00") and _row(world, "Quuxhall night")["start_time"].startswith("16:00")


def test_a_late_spoken_revision_on_a_closed_timer_card_is_told_so(world):
    out = _add(world, listening=False)
    core.shown(out.card_id)
    core.get(out.card_id).deadline = time.monotonic() - 0.01
    assert _say(world, "change the time to 5", window=False).line == core.CLOSED_LINE
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")


# ── forget ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _bump(member):
    """A member erase, as ``MemoryService.delete_user`` makes it: its gate's generation moves."""
    import user_erase_gate as gate

    gate._generation[member] = gate.generation(member) + 1


def test_a_member_erase_during_the_create_removes_the_row_and_says_only_the_neutral_line(world, monkeypatch):
    """The post-check sees the member erase that landed while the save ran: the row it CREATED is hard-erased by id, no card,
    nothing pushed, only the neutral line. Control: the same create with no erase keeps its row and opens its card."""
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        out = await real(intent, user_id)
        _bump(user_id)                                    # the erase lands after the INSERT, before the post-check
        return out

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    out = _add(world)
    assert out.forgotten and out.line == core.FORGOTTEN_LINE and not out.card_id
    assert _row(world, "Zorbleton night") is None and world.sent == []
    monkeypatch.setattr(intent_router, "execute_intent", real)
    assert _add(world).card_id and _row(world, "Zorbleton night") is not None


def test_a_member_erase_between_the_ask_and_the_saves_start_is_still_seen(world):
    """The erase snapshot is taken when the save is ASKED for, not when its task first runs: an erase that finishes in
    between must still remove the row the save then writes. Control run: the snapshot taken inside the task -> the row stays
    and a card opens."""
    async def go():
        t = asyncio.ensure_future(core.add(pec.KIND, PANEL, world.ANN, _req(), listening=True))
        await asyncio.sleep(0)                            # ``add`` runs to its first await: the save task is queued, not started
        _bump(world.ANN)                                  # the erase completes before the save's task has run a step
        return await t

    out = asyncio.run(go())
    assert out.forgotten and not out.card_id and _row(world, "Zorbleton night") is None and world.sent == []


def test_a_member_erase_in_another_process_is_seen_through_the_durable_watermark(world, monkeypatch):
    import erase_watermark
    from datetime import datetime, timedelta, timezone

    async def _later(member, backend=None):
        return datetime.now(timezone.utc) + timedelta(seconds=1)      # written after this write began

    monkeypatch.setattr(erase_watermark, "watermark", _later)
    out = _add(world)
    assert out.forgotten and _row(world, "Zorbleton night") is None

    async def _earlier(member, backend=None):
        return datetime.now(timezone.utc) - timedelta(days=1)       # an old erase: this is new activity (keep_after)

    monkeypatch.setattr(erase_watermark, "watermark", _earlier)
    assert _add(world).card_id and _row(world, "Zorbleton night") is not None


def test_a_member_erase_running_before_the_create_writes_nothing(world, monkeypatch):
    import user_erase_gate as gate

    monkeypatch.setattr(gate, "in_progress", lambda m: m == world.ANN)
    out = _add(world)
    assert out.line == core.NOT_NOW_LINE and not out.card_id and _row(world, "Zorbleton night") is None


def test_a_failed_removal_of_a_lost_create_is_said_and_logged(world, monkeypatch, caplog):
    import calendar_forget
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        out = await real(intent, user_id)
        _bump(user_id)
        return out

    calls = []

    async def _down(user_id, event_id):
        calls.append(event_id)
        raise ConnectionError("store down")

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    monkeypatch.setattr(calendar_forget, "erase_event", _down)
    with caplog.at_level("ERROR"):
        out = _add(world)
    assert out.line == core.ERASE_FAILED_LINE and out.forgotten
    assert len(calls) == 2 and calls[0] == calls[1]                     # tried twice, then said
    assert any(r.levelname == "ERROR" and "NOT removed" in r.getMessage() for r in caplog.records)
    # what the failure leaves is the member's own calendar-less local event. KNOWN GAP on this branch: main's member delete
    # (``calendar_forget.forget_user``) does not reach a calendar-less local event, so a re-run leaves it too; a separate PR
    # (branch ``fix/forget-erases-events``) makes the member delete reach it, and must land before the card flag is switched on.
    rid = calls[0]
    assert _row(world, event_id=rid) is not None
    asyncio.run(calendar_forget.forget_user(world.ANN))
    assert _row(world, event_id=rid) is not None


def test_a_blip_in_the_removal_of_a_lost_create_is_retried_once(world, monkeypatch, caplog):
    """The first erase fails, the second removes the row: only the neutral line, nothing at ERROR. Control: the always-failing
    erase above is said."""
    import calendar_forget
    import intent_router

    real = intent_router._execute_calendar_create_direct
    real_erase = calendar_forget.erase_event
    calls = []

    async def _create(intent, user_id):
        out = await real(intent, user_id)
        _bump(user_id)
        return out

    async def _blip(user_id, event_id):
        calls.append(event_id)
        if len(calls) == 1:
            raise ConnectionError("blip")
        return await real_erase(user_id, event_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    monkeypatch.setattr(calendar_forget, "erase_event", _blip)
    with caplog.at_level("ERROR"):
        out = _add(world)
    assert out.line == core.FORGOTTEN_LINE and out.forgotten and len(calls) == 2
    assert _row(world, "Zorbleton night") is None
    assert not any(r.levelname == "ERROR" for r in caplog.records)


@pytest.mark.parametrize("down", [
    lambda: sqlite3.OperationalError("no such table: events"),
    lambda: RuntimeError("Database pool not initialised"),
])
def test_an_unreachable_store_is_never_reported_as_erased(world, monkeypatch, down):
    """The REAL ``calendar_forget.erase_event`` with its store unreachable in the shapes ``connected_accounts._no_store``
    recognises ("no such table", a pool never initialised): a create that lost the race says the erase-failed line, never the
    let-go line, and the row is still there. Control: the old ``erase_event`` (a ``_no_store`` error returned as 0 rows) says
    the let-go line with the row still there."""
    import calendar_forget
    import db_compat
    import db_pool
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        out = await real(intent, user_id)
        _bump(user_id)
        monkeypatch.setattr(db_compat, "get_compat_db", _unreachable)      # the store goes away after the write
        return out

    @asynccontextmanager
    async def _unreachable():
        raise down()
        yield  # pragma: no cover

    monkeypatch.setattr(db_pool, "pool_ever_initialised", lambda: False)
    assert calendar_forget._no_store(down())                                # the shape _no_store swallows
    monkeypatch.setattr(intent_router, "execute_intent", _create)
    out = _add(world)
    assert out.line == core.ERASE_FAILED_LINE and out.forgotten
    assert _row(world, "Zorbleton night") is not None

    # control: the old shape (a _no_store error swallowed as "0 rows") answers the WRONG line with the row still there
    async def _old(user_id, event_id):
        try:
            return await real_erase(user_id, event_id)
        except Exception as exc:  # noqa: BLE001
            if calendar_forget._no_store(exc):
                return 0
            raise

    real_erase = calendar_forget.erase_event
    monkeypatch.setattr(calendar_forget, "erase_event", _old)
    world.con.execute("DELETE FROM events")
    world.con.commit()
    monkeypatch.setattr(db_compat, "get_compat_db", _pooled_of(world))
    out = _add(world)
    assert out.line == core.FORGOTTEN_LINE and _row(world, "Zorbleton night") is not None


def _pooled_of(w):
    """The world's own pooled connection again (after a test swapped it out)."""
    import calendar_scenarios as cs

    class _Tx(cs._Pooled):
        def transaction(self):
            @asynccontextmanager
            async def tx():
                yield
                w.con.commit()
            return tx()

    pooled = _Tx(w.con, [])

    @asynccontextmanager
    async def _p():
        yield pooled

    return _p


def test_a_member_delete_after_the_create_closes_the_card_and_the_row_is_the_members_like_any_other(world):
    """C, stated as a test: main's member delete (``calendar_forget.forget_user``) does not remove a member's local, calendar-less
    event made BEFORE it (the known gap, ledgered in ``forget_reach``); main's own spoken create leaves the same row. A separate
    PR (branch ``fix/forget-erases-events``) closes the gap; when it is on main these row assertions flip. The card adds
    nothing: it closes, drops its words, and accepts no further change. Another member's card and card-made event (calendar-less,
    local) are untouched."""
    import calendar_forget
    import forget_redact

    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    other = _add(world, owner=world.BOB, title="Quibble lunch", panel="panel-other")      # (on this panel it would retire ANN's)
    bid = _row(world, "Quibble lunch")["id"]
    for eid, uid in ((rid, world.ANN), (bid, world.BOB)):
        world.con.execute("INSERT INTO event_attendees (id, event_id, user_id, display_name, created_at, updated_at) "
                          "VALUES (?, ?, ?, 'Guest Example', 'x', 'x')", (f"att-{eid}", eid, uid))
        world.con.execute("INSERT INTO event_alarms (id, event_id, user_id, created_at) VALUES (?, ?, ?, 'x')",
                          (f"al-{eid}", eid, uid))
    world.con.commit()
    assert _row(world, event_id=rid)["calendar_id"] is None and _row(world, event_id=bid)["calendar_id"] is None
    _bump(world.ANN)
    forget_redact.clear_calendar_memo(world.ANN)
    asyncio.run(calendar_forget.forget_user(world.ANN))
    card = core.get(out.card_id)
    assert card.closed and card.line == "" and _row(world, event_id=rid) is not None      # the known gap (see the docstring)
    for table in ("event_attendees", "event_alarms"):
        left = {r[0] for r in world.con.execute(f"SELECT event_id FROM {table}").fetchall()}
        assert rid in left and bid in left, table                                       # main's member delete leaves both
    assert _row(world, event_id=bid) is not None and not core.get(other.card_id).closed      # BOB's: untouched
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "closed"


def test_an_entity_forget_during_the_create_shows_and_says_nothing_of_it(world, monkeypatch):
    """An entity forget moves no erase generation: the row stays the member's like main's own spoken create, but no card opens,
    nothing is pushed and the line names nothing."""
    import forget_redact
    import intent_router

    real = intent_router._execute_calendar_create_direct

    async def _create(intent, user_id):
        forget_redact.clear_calendar_memo(user_id)
        return await real(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)
    out = _add(world)
    assert out.forgotten and out.line == core.OK_LINE and not out.card_id and world.sent == []


@pytest.mark.parametrize("when", ["before_the_sql", "after_the_sql"])
def test_a_forget_during_a_revision_is_never_announced(world, monkeypatch, when):
    """Before the revision reaches its SQL: the write does not happen. After: the row is the member's like any other. Either
    way the answer names nothing and nothing about the change is pushed. Control: no forget -> the change is announced."""
    import forget_redact
    import mcp_server

    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    real = mcp_server._execute_tool

    async def _tool(db, name, args, actor_context=None, stamps_at=None):
        if when == "before_the_sql":
            forget_redact.clear_calendar_memo(world.ANN)
        got = await real(db, name, args, actor_context=actor_context, stamps_at=stamps_at)
        if when == "after_the_sql":
            forget_redact.clear_calendar_memo(world.ANN)
        return got

    monkeypatch.setattr(mcp_server, "_execute_tool", _tool)
    res = asyncio.run(core.revise(out.card_id, world.ANN, {"time": "17:00"}, line="Time is now 5 PM."))
    assert res.line == core.OK_LINE and not any(a["payload"]["op"] == "changed" for a in world.sent)
    moved = _row(world, event_id=rid)["start_time"].startswith("17:00")
    assert moved is (when == "after_the_sql")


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


def test_with_the_flag_off_an_unsigned_caller_gets_the_unknown_paths_404_not_a_sign_in_error(monkeypatch):
    """The flag check is a route dependency that runs BEFORE the sign-in dependency: flag off, both routes answer 404 to a
    caller with no session at all, as main does for a path it does not have. Control: flag on, the same caller reaches the
    sign-in check (401 or 403), so the 404 came from the flag."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.ui_actions as ui

    app = FastAPI()
    app.include_router(ui.router)
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.delenv(pec.ENV, raising=False)
    assert client.get("/api/ui/panel/item-card?panel_id=p&card_id=c").status_code == 404
    assert client.post("/api/ui/panel/item-card", json={"panel_id": "p", "card_id": "c", "op": "close"}).status_code == 404
    monkeypatch.setenv(pec.ENV, "1")
    assert client.get("/api/ui/panel/item-card?panel_id=p&card_id=c").status_code in (401, 403)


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


def test_a_correction_that_makes_it_a_health_event_makes_it_private(world, monkeypatch):
    """A card-made event starts household-visible; correcting it to a health event (by category or by title) applies the
    health privacy a new health event gets. Controls: another category leaves it household-visible; with the policy off
    nothing changes; a private event is never widened by a later correction."""
    monkeypatch.delenv("ZOE_CALENDAR_HEALTH_PRIVATE", raising=False)
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    assert _row(world, event_id=rid)["visibility"] == "family"
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"category": "work"})).status == "ok"
    assert _row(world, event_id=rid)["visibility"] == "family"
    monkeypatch.setenv("ZOE_CALENDAR_HEALTH_PRIVATE", "0")
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"category": "health"})).status == "ok"
    assert _row(world, event_id=rid)["visibility"] == "family"
    monkeypatch.delenv("ZOE_CALENDAR_HEALTH_PRIVATE", raising=False)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"category": "health"})).status == "ok"
    assert _row(world, event_id=rid)["visibility"] == "personal"
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"category": "general"})).status == "ok"
    assert _row(world, event_id=rid)["visibility"] == "personal"      # never widened

    out2 = _add(world, panel="panel-two")
    rid2 = [r for r in world.con.execute("SELECT id FROM events WHERE id <> ?", (rid,)).fetchall()][0][0]
    assert asyncio.run(core.revise(out2.card_id, world.ANN, {"title": "Physio"})).status == "ok"
    assert _row(world, event_id=rid2)["visibility"] == "personal"


def test_a_read_that_fails_is_unavailable_never_gone(world, monkeypatch):
    """A database error on the card's read is not "the event is gone": the card stays open and the next read answers."""
    import calendar_read

    out = _add(world)
    real = calendar_read.load_for_write

    async def _down(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(calendar_read, "load_for_write", _down)
    assert asyncio.run(core.read(out.card_id, world.ANN)) == ("unavailable", None)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "09:00"})).status == "failed"
    monkeypatch.setattr(calendar_read, "load_for_write", real)
    state, data = asyncio.run(core.read(out.card_id, world.ANN))
    assert state == "open" and data["time"].startswith("16:00")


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
    assert core.close(out.card_id, who).status == "not_yours"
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


# ── the guest rule, bounded: the card's own panel, inside its window (``panel_item_card.may_act``) ───────────────────────────
@pytest.mark.parametrize("who", GUEST_SHAPED)
def test_a_guest_shaped_caller_acts_on_a_guest_card_only_on_its_panel_inside_the_window(world, who):
    """Owner: an unidentified follow-up on the same panel in the same listening window is the requester. (i) accepted on the
    card's panel inside the window; (ii) refused from another panel; (iii) refused with no panel; (iv) refused once the window
    has ended. Voice (``spoken``, the turn's panel) and the core entry points alike."""
    out = _add(world, owner="guest-0042")
    rid = _row(world, "Zorbleton night")["id"]
    card = core.get(out.card_id)
    for panel in ("panel-other", None, ""):                                                   # (ii) and (iii)
        assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"}, panel=panel)).status == "not_yours"
        assert asyncio.run(core.remove(out.card_id, who, panel=panel)).status == "not_yours"
        assert asyncio.run(core.read(out.card_id, who, panel=panel))[0] == "not_yours"
        assert core.close(out.card_id, who, panel=panel).status == "not_yours"
    said = asyncio.run(core.spoken("panel-other", who, "change the time to 5", window_turn=True, cancel=False, confirm=False))
    assert said is None                                                     # another panel's turn never reaches this card
    assert _row(world, event_id=rid)["start_time"].startswith("16:00") and not card.closed
    assert asyncio.run(core.read(out.card_id, who, panel=PANEL))[0] == "open"                 # (i)
    assert _say(world, "change the time to 5", who).line == "Time is now 5 PM."
    assert asyncio.run(core.revise(out.card_id, who, {"time": "18:00"}, panel=PANEL)).status == "ok"
    assert _row(world, event_id=rid)["start_time"].startswith("18:00")
    card.deadline = time.monotonic() - 1                                                       # (iv) the window has ended
    assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"}, panel=PANEL)).status == "not_yours"
    assert asyncio.run(core.remove(out.card_id, who, panel=PANEL)).status == "not_yours"
    assert _say(world, "change the time to 9", who).line == core.CLOSED_LINE                 # told truthfully, nothing changes
    assert _row(world, event_id=rid)["start_time"].startswith("18:00") and _row(world, event_id=rid)["deleted"] == 0


@pytest.mark.parametrize("who", GUEST_SHAPED)
def test_the_guest_bounds_have_teeth(world, monkeypatch, who):
    """Negative controls. (ii): the OLD rule (``owns`` alone: any guest-shaped caller owns a guest's card) lets a guest on ANOTHER
    panel change the row. (iv): the rule without the window bound still says a guest may act on a card whose window has ended
    (the bounded rule refuses)."""
    out = _add(world, owner="guest-0042")
    rid = _row(world, "Zorbleton night")["id"]
    card = core.get(out.card_id)
    bounded = core.may_act

    def _old(c, caller, *, panel, panel_tap=False):
        return core.owns(c.owner, caller) or (panel_tap and core._is_guest(caller))

    def _no_window(c, caller, *, panel, panel_tap=False):
        return bool(panel) and str(panel) == c.panel_id and core._is_guest(caller) and core._is_guest(c.owner)

    monkeypatch.setattr(core, "may_act", _old)
    assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"}, panel="panel-other")).status == "ok"   # (ii): wrong
    assert _row(world, event_id=rid)["start_time"].startswith("09:00")
    monkeypatch.setattr(core, "may_act", bounded)
    assert asyncio.run(core.revise(out.card_id, who, {"time": "10:00"}, panel="panel-other")).status == "not_yours"
    assert _row(world, event_id=rid)["start_time"].startswith("09:00")
    card.deadline = time.monotonic() - 1
    assert _no_window(card, who, panel=PANEL)                                       # (iv): without the bound, still accepted
    assert not bounded(card, who, panel=PANEL)                                      # bounded: refused like anyone else
    assert core.close(out.card_id, who, panel=PANEL).status == "gone"               # nothing is left to close


@pytest.mark.parametrize("who", GUEST_SHAPED)
def test_a_guest_shaped_voice_never_acts_on_a_members_card_even_on_its_panel(world, who):
    out = _add(world)
    card = core.get(out.card_id)
    assert not core.may_act(card, who, panel=PANEL)
    assert asyncio.run(core.revise(out.card_id, who, {"time": "09:00"}, panel=PANEL)).status == "not_yours"
    assert _say(world, "change the time to 5", who).line == core.NOT_YOURS_LINE
    assert _row(world, "Zorbleton night")["start_time"].startswith("16:00")
    # the member's own card refuses another member on any panel; the requester needs no panel
    assert not core.may_act(card, world.BOB, panel=PANEL, panel_tap=True) and core.may_act(card, world.ANN, panel=None)


def test_the_revision_is_written_for_the_requester_whoever_tapped(world):
    """A bound panel tap revises the REQUESTER's row (the tool acts for the card's owner, never the caller)."""
    out = _add(world)
    assert asyncio.run(core.revise(out.card_id, "guest", {"category": "work"}, panel=PANEL, panel_tap=True)).status == "ok"
    row = _row(world, "Zorbleton night")
    assert row["user_id"] == world.ANN and row["category"] == "work"


# ── one save per turn key ───────────────────────────────────────────────────────────────────────────────────────────────────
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



# ── review round 2026-12-13: lengths, an all-day event given a time, a cancelled turn, dismiss words ──────────────────────────
def test_a_length_chip_is_written_as_the_events_end_and_read_back(world):
    """The card's length is a revision of the SAVED row: its end time moves and the refetch shows the length. Control: before
    the revision the row has no end."""
    out = _add(world)
    rid = _row(world, "Zorbleton night")["id"]
    assert not (_row(world, event_id=rid)["end_time"] or "")
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"duration": "90"})).status == "ok"
    assert _row(world, event_id=rid)["end_time"].startswith("17:30")
    assert asyncio.run(core.read(out.card_id, world.ANN))[1]["duration"] == "90"


def test_an_overnight_length_is_read_back_and_kept_when_the_time_moves(world):
    """23:00 for 90 minutes ends 00:30: the length is still read as 90, so moving the start to 18:00 moves the end to 19:30.
    Red control: a same-day-only length reads "" and the move leaves the end at 00:30."""
    out = _add(world, time_="23:00")
    rid = _row(world, event_id=None, title="Zorbleton night")["id"]
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"duration": "90"})).status == "ok"
    assert _row(world, event_id=rid)["end_time"].startswith("00:30")
    assert asyncio.run(core.read(out.card_id, world.ANN))[1]["duration"] == "90"
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "18:00"})).status == "ok"
    row = _row(world, event_id=rid)
    assert row["start_time"].startswith("18:00") and row["end_time"].startswith("19:30")


def test_giving_an_all_day_event_a_time_makes_it_a_timed_event(world):
    """Added with no time, the row is all-day; a time from the card clears that, or the calendar keeps hiding the time.
    Control: a category change leaves it all-day."""
    out = _add(world, time_="")
    rid = _row(world, "Zorbleton night")["id"]
    assert _row(world, event_id=rid)["all_day"] in (1, True)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"category": "work"})).status == "ok"
    assert _row(world, event_id=rid)["all_day"] in (1, True)
    assert asyncio.run(core.revise(out.card_id, world.ANN, {"time": "16:00"})).status == "ok"
    row = _row(world, event_id=rid)
    assert row["start_time"].startswith("16:00") and row["all_day"] in (0, False)


def test_a_cancelled_turn_still_finishes_its_started_save(world, monkeypatch):
    """The panel drops the stream while the save is past its INSERT: the save still runs its member-erase post-check (an erase
    that landed meanwhile removes the row) and the retried turn gets that answer, never a second save. Red control: the save
    cancelled with its turn leaves the row behind and the retry is told to ask again."""
    import intent_router

    real = intent_router._execute_calendar_create_direct
    hold: dict = {}

    async def _create(intent, user_id):
        out = await real(intent, user_id)
        hold["written"].set()
        await hold["go"].wait()
        _bump(user_id)                                    # a member erase lands while the save is still finishing
        return out

    monkeypatch.setattr(intent_router, "execute_intent", _create)

    async def scene():
        hold["written"], hold["go"] = asyncio.Event(), asyncio.Event()
        t = asyncio.create_task(core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-cut", listening=True))
        await hold["written"].wait()
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        hold["go"].set()
        while core._TASKS:
            await asyncio.gather(*list(core._TASKS), return_exceptions=True)
        return await core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-cut", listening=True)

    again = asyncio.run(scene())
    assert _row(world, "Zorbleton night") is None
    assert again.forgotten and again.line == core.FORGOTTEN_LINE


def test_a_retry_of_a_turn_a_forget_covered_never_starts_a_second_save(world, monkeypatch):
    """A forget lands while the turn's save is still running, then the daemon retries the same utterance: the turn stays
    KNOWN (marked forgotten), so the retry starts no second create (which would snapshot AFTER the forget and keep the
    forgotten words) and is told only the neutral line. Control: with the turn's entry dropped by the forget, the retry
    creates the event a second time."""
    import intent_router

    real = intent_router._execute_calendar_create_direct
    hold: dict = {}
    creates = []

    async def _create(intent, user_id):
        creates.append(user_id)
        if len(creates) == 1:
            hold["started"].set()
            await hold["go"].wait()
        return await real(intent, user_id)

    monkeypatch.setattr(intent_router, "execute_intent", _create)

    async def scene():
        hold["started"], hold["go"] = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-forgot", listening=True))
        await hold["started"].wait()
        core.forget_member(world.ANN)                      # the forget, while the save is still running
        retry = await core.add(pec.KIND, PANEL, world.ANN, _req(), turn_key="t-forgot", listening=True)
        hold["go"].set()
        return retry, await first

    retry, first = asyncio.run(scene())
    assert creates == [world.ANN], "the retry started a second save"
    assert retry.forgotten and retry.line == core.OK_LINE and not retry.card_id
    assert first.forgotten and not first.card_id and world.sent == []


def test_dismiss_words_are_not_removal_words():
    for said in ("close the window", "Dismiss the panel.", "close it", "stop", "hide the card please"):
        assert pec.is_dismiss(said), said
    for said in ("cancel that", "undo", "no", "close to the house", "stop the bleeding", "take it off", ""):
        assert not pec.is_dismiss(said), said
