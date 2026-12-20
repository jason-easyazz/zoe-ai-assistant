"""Typed chat creates are honest, reminder days are read, and a named reminder can be cancelled (2026-12-07).

Live 2026-12-07 (demo account, typed chat): "make a note that ..." / "add X to my list" / "remind me ..." answered as if the job
was in hand and nothing was saved (the stream lane showed a confirm FORM only the desktop chat page renders); "cancel my
reminder to <thing>" cancelled nothing; "on the 21st of December at 9am" was set for TODAY with the date words left in the
title. Pinned here, each with a control:

* a form reply always says nothing is saved yet (and what is missing); with ``ZOE_CHAT_TYPED_DIRECT_WRITES`` on, a complete
  non-calendar create from a client with no form runs ``execute_intent`` (the voice executors), a calendar create never does;
* ordinal days are read out of the reminder title; a day just gone is asked about, never guessed;
* "cancel my reminder to <thing>" cancels the member's own match through the reminders door, asks when two match, and says
  so when none does.

Invented ids and invented text only; fakes, no DB, no network, no models.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import date

import pytest

import intent_router
from intent_router import Intent

pytestmark = pytest.mark.ci_safe

UID = "member-test-1"
TODAY = date(2026, 12, 7)


# -- reminder days ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,title,day,hhmm", [
    ("remind me to call the plumber on the 21st of December at 9am", "call the plumber", "2026-12-21", "09:00"),
    ("remind me to call the plumber at 9am on the 21st of December", "call the plumber", "2026-12-21", "09:00"),
    ("remind me to pay the rent on December the 21st", "pay the rent", "2026-12-21", None),
    ("remind me to pay the rent on December 21st at 5pm", "pay the rent", "2026-12-21", "17:00"),
    ("remind me to pay the rent on 21st December 2027", "pay the rent", "2027-12-21", None),
    ("remind me to pay the rent on December 21st, 2027", "pay the rent", "2027-12-21", None),
    ("remind me to water the ferns on the 21st", "water the ferns", "2026-12-21", None),          # this month's 21st
    ("remind me to water the ferns on the 3rd at 8am", "water the ferns", "2027-01-03", "08:00"),  # gone: next month's
    ("remind me to renew the rego on the 3rd of March", "renew the rego", "2027-03-03", None),   # long gone: next year
])
def test_ordinal_days_are_read_and_leave_the_title(text, title, day, hhmm):
    slots = intent_router._extract_simple_reminder_slots(text, today=TODAY)
    assert slots is not None and slots["title"] == title and slots["date"] == day, slots
    assert slots.get("time") == hhmm
    assert not any(w in slots["title"].lower() for w in ("december", "march", "21st", "3rd"))


@pytest.mark.parametrize("text,day", [
    ("remind me to call the plumber on December 3", "2026-12-03"),          # already gone on the 7th: main's reading, kept
    ("remind me to call the plumber on 3 December", "2026-12-03"),
    ("remind me to call the plumber on December 25", "2026-12-25"),
    ("remind me to pay the rent on 21 December 2027", "2027-12-21"),
])
def test_a_plain_month_date_keeps_mains_reading(text, day):
    """Review 2026-12-08: the new rule (ask about a day just gone, roll an older one to next year) is for ORDINAL days only. A plain
    "December 3" still reads as this year's date, exactly as on main; the executor refuses it when it is past."""
    slots = intent_router._extract_simple_reminder_slots(text, today=TODAY)
    assert slots is not None and slots.get("date") == day and "date_unclear" not in slots, slots


def test_a_suggestion_hint_with_a_day_just_gone_is_not_understood(monkeypatch):
    """Review 2026-12-08: accepting a suggestion with "on the 3rd of December" on the 7th fell through to the other reading, which
    rolled it to next year and saved that without asking. An unclear day is now simply not understood."""
    import pending_suggestions

    def unclear(text, **_k):
        return {"title": "post the parcel", "date_unclear": "the 3rd of December"}
    monkeypatch.setattr(intent_router, "_extract_simple_reminder_slots", unclear)
    assert pending_suggestions._read_hint("post the parcel", "on the 3rd of December") == (None, None)


@pytest.mark.parametrize("today,phrase,want", [
    (date(2027, 1, 2), "the 31st of December", ("", "the 31st of December")),      # two days gone, across the year's end: asked
    (date(2027, 1, 20), "the 3rd of December", ("2027-12-03", "")),                # long gone: simply the coming one
    (date(2027, 3, 1), "the 29th of February", ("2028-02-29", "")),                # no such day this year: the next leap day
    (date(2027, 6, 1), "the 29th of February", ("2028-02-29", "")),
    (date(2028, 3, 5), "the 29th of February", ("", "the 29th of February")),      # a leap day five days gone: asked
    (date(2026, 12, 7), "the 21st of December", ("2026-12-21", "")),               # an ordinary coming day still saves
])
def test_a_day_just_gone_is_asked_about_across_a_years_end_and_a_leap_day_never_crashes(today, phrase, want):
    """Review 2026-12-08: on the 2nd of January "the 31st of December" resolved to THIS year's December and was saved almost a
    year ahead; a yearless 29th of February in a year without one fell out as "not a real day"."""
    assert intent_router._reminder_day(phrase, today) == want


async def test_a_timer_that_could_not_be_registered_says_so(monkeypatch):
    """Review 2026-12-08: with typed direct writes on, a timer create reaches the executor; when registering the real timer
    raised, the fallback still said "Starting a ... timer". Through the REAL execute_intent: it says it did not start."""
    import skybridge_service

    def boom(*_a, **_k):
        raise RuntimeError("timer store unavailable")
    monkeypatch.setattr(skybridge_service, "create_timer_direct", boom)
    reply = await intent_router.execute_intent(Intent("timer_create", {"minutes": 7, "label": "eggs"}), UID)
    assert reply == "I couldn't confirm that 7 minute timer for eggs started. Check your timers."
    # never a promise, and never "nothing is running": the timer is created before its cards, so a late failure leaves one
    assert not reply.lower().startswith("starting") and "nothing is running" not in reply.lower()


def test_the_31st_skips_a_month_that_has_none():
    slots = intent_router._extract_simple_reminder_slots("remind me to pay the gardener on the 31st", today=date(2027, 4, 5))
    assert slots["date"] == "2027-05-31"


def test_a_day_just_gone_is_asked_about_never_set():
    slots = intent_router._extract_simple_reminder_slots("remind me to post the parcel on the 3rd of December", today=TODAY)
    assert slots == {"title": "post the parcel", "date_unclear": "the 3rd of December"}
    # control: said once that day is ahead again, it is simply the coming one
    later = intent_router._extract_simple_reminder_slots("remind me to post the parcel on the 3rd of December",
                                                          today=date(2027, 1, 20))
    assert later["date"] == "2027-12-03"


def test_not_a_real_day_is_left_to_the_slot_filler():
    assert intent_router._extract_simple_reminder_slots("remind me to call on the 31st of June", today=TODAY) is None
    # controls: words that name no ordinal day are unchanged
    assert intent_router._extract_simple_reminder_slots("remind me to call mum on her birthday", today=TODAY) is None
    plain = intent_router._extract_simple_reminder_slots("remind me to buy milk tomorrow at 5pm", today=TODAY)
    assert plain == {"title": "buy milk", "date": "2026-12-08", "time": "17:00"}


async def test_an_unclear_day_is_asked_and_nothing_is_written(monkeypatch):
    import database

    @contextlib.asynccontextmanager
    async def no_db(*_a, **_k):
        raise AssertionError("an unclear day must not reach the store")
        yield

    monkeypatch.setattr(database, "get_db_ctx", no_db)
    reply = await intent_router._execute_reminder_create_direct(
        Intent("reminder_create", {"title": "post the parcel", "date_unclear": "the 3rd of December"}), UID)
    assert "3rd of December has just passed" in reply and "haven't set" in reply and "the next one" in reply
    assert "this year" not in reply and "next year" not in reply      # true on the 2nd of January too (the day went LAST year)


def test_an_unclear_day_skips_the_form():
    from routers import chat

    assert chat._shows_form("reminder_create", {"title": "x", "date_unclear": "the 3rd of December"}) is False
    assert chat._shows_form("reminder_create", {"title": "x", "date": "2026-12-21"}) is True        # control


# -- cancel a reminder by its words ------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,query", [
    ("cancel my reminder to call the plumber", "call the plumber"),
    ("Delete the reminder about the bins.", "the bins"),
    ("cancel the dentist reminder", "dentist"),
    ("can you remove my reminder to buy milk please", "buy milk"),
])
def test_named_cancel_shapes(text, query):
    intent = intent_router.detect_intent(text, log_miss=False)
    assert intent is not None and intent.name == "reminder_cancel" and intent.slots == {"query": query, "named": True}


@pytest.mark.parametrize("text", ["cancel my reminder", "cancel that", "remind me to cancel the dentist",
                                  "remove milk from my shopping list"])
def test_other_words_are_not_a_named_cancel(text):
    intent = intent_router.detect_intent(text, log_miss=False)
    assert intent is None or not (intent.slots or {}).get("named")


def test_the_expert_plans_a_named_cancel_never_a_create():
    import expert_dispatch

    assert expert_dispatch._plan("reminders", "cancel my reminder to call the plumber") == (
        "reminder_cancel", {"query": "call the plumber", "named": True}, "direct")


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return list(self.rows)


class _Db:
    def __init__(self, w):
        self.w = w

    async def execute(self, sql, params=()):
        self.w["sql"].append((sql, tuple(params)))
        return _Cursor(self.w["rows"])


@pytest.fixture
def store(monkeypatch):
    import database
    import reminder_service

    w = {"rows": [], "sql": [], "deleted": []}

    @contextlib.asynccontextmanager
    async def get_db_ctx(*_a, **_k):
        yield _Db(w)

    async def load_user(db, user_id):
        return {"user_id": user_id, "role": "user", "username": ""}

    async def delete(db, actor, reminder_id, *, own_only=False, stamps_at=None):
        w["deleted"].append((actor["user_id"], reminder_id, own_only))
        return {"ok": True, "id": reminder_id}

    monkeypatch.setattr(database, "get_db_ctx", get_db_ctx)
    monkeypatch.setattr(intent_router, "_load_direct_execution_user", load_user)
    monkeypatch.setattr(reminder_service, "delete_reminder_record", delete)
    return w


def _cancel(query):
    return intent_router.execute_intent(Intent("reminder_cancel", {"query": query, "named": True}), UID)


async def test_one_match_is_cancelled_through_the_door(store):
    store["rows"] = [{"id": "r-1", "title": "Call the plumber", "due_date": "2026-12-21", "due_time": "09:00"},
                     {"id": "r-2", "title": "Put the bins out", "due_date": None, "due_time": "19:00"}]
    reply = await _cancel("call the plumber")
    assert reply == "Reminder cancelled: Call the plumber."
    assert store["deleted"] == [(UID, "r-1", True)]
    sql, params = store["sql"][0]
    assert "user_id = ?" in sql and "deleted = 0" in sql and params == (UID,)        # the member's own rows only


async def test_the_cancel_reads_every_active_reminder_and_no_finished_one_off(store):
    """Review 2026-12-08: a row cap could hide a second match (and skip the "which one?" question), and an acknowledged
    one-off is done as far as the reminder service is concerned."""
    store["rows"] = [{"id": "r-1", "title": "Call the plumber", "due_date": None, "due_time": None}]
    await _cancel("call the plumber")
    sql, _params = store["sql"][0]
    assert "LIMIT" not in sql.upper()
    assert "acknowledged" in sql and "recurring_pattern" in sql


async def test_a_named_cancel_drops_the_note_of_the_reminder_just_set(store):
    """Review 2026-12-08: set reminder A, cancel B by name, then "cancel that" deleted A, because the note of "the reminder just
    set" still pointed at A. A named cancel drops THIS conversation's note only: a reminder set in another conversation is still
    "that" there. With no conversation named the notes are title-keyed and cannot be told apart, so all of them go."""
    def named_cancel(conversation):
        intent = Intent("reminder_cancel", {"query": "call the plumber", "named": True})
        if conversation:
            intent.conversation = conversation
        return intent_router.execute_intent(intent, UID)

    rows = [{"id": "r-A", "title": "Water the ferns", "due_date": None, "due_time": None},
            {"id": "r-B", "title": "Call the plumber", "due_date": None, "due_time": None}]
    intent_router._JUST_SET_REMINDER.clear()
    intent_router._note_reminder_just_set(UID, "r-A", "Water the ferns", "conv-1")       # A was set in conversation 1
    intent_router._note_reminder_just_set(UID, "r-C", "Feed the cat", "conv-2")          # C in conversation 2
    store["rows"] = rows
    assert await named_cancel("conv-1") == "Reminder cancelled: Call the plumber."
    assert store["deleted"] == [(UID, "r-B", True)]
    assert intent_router._reminder_just_set(UID, "Water the ferns", "conv-1") is None       # A is no longer "that" in conv-1
    assert not intent_router._conversation_spoke_of_a_reminder(UID, "conv-1")
    assert intent_router._reminder_just_set(UID, "Feed the cat", "conv-2") == "r-C"         # conv-2's "that" is untouched
    assert intent_router._conversation_spoke_of_a_reminder(UID, "conv-2")

    # no conversation named: NOTHING is dropped (main's behaviour). Clearing all would break "cancel that" in every conversation.
    intent_router._JUST_SET_REMINDER.clear()
    intent_router._note_reminder_just_set(UID, "r-A", "Water the ferns")                   # a title-keyed note
    intent_router._note_reminder_just_set(UID, "r-C", "Feed the cat", "conv-2")
    assert await named_cancel("") == "Reminder cancelled: Call the plumber."
    assert intent_router._reminder_just_set(UID, "Water the ferns") == "r-A"
    assert intent_router._reminder_just_set(UID, "Feed the cat", "conv-2") == "r-C"


@pytest.mark.parametrize("outcome", ["none_found", "several_found", "refused", "no_words"])
async def test_a_named_cancel_that_cancels_nothing_still_drops_this_conversations_note(store, monkeypatch, outcome):
    """Review 2026-12-08: the note was dropped only after a SUCCESSFUL named cancel. Set A, then "cancel B" with no match, several
    matches or a refusal, then "cancel that" still deleted A. The conversation has moved on to B whatever the outcome, so the
    note goes at the start of every named-cancel attempt."""
    import reminder_service

    intent_router._JUST_SET_REMINDER.clear()
    intent_router._note_reminder_just_set(UID, "r-A", "Water the ferns", "conv-1")
    intent_router._note_reminder_just_set(UID, "r-C", "Feed the cat", "conv-2")
    query = "call the plumber"
    if outcome == "none_found":
        store["rows"] = [{"id": "r-A", "title": "Water the ferns", "due_date": None, "due_time": None}]
    elif outcome == "several_found":
        store["rows"] = [{"id": "r-1", "title": "Call the plumber about the leak", "due_date": None, "due_time": None},
                         {"id": "r-2", "title": "Call the plumber back", "due_date": None, "due_time": None}]
        query = "plumber"
    elif outcome == "refused":
        store["rows"] = [{"id": "r-B", "title": "Call the plumber", "due_date": None, "due_time": None}]

        async def refuse(*_a, **_k):
            raise reminder_service.ReminderRefused("not_owner")
        monkeypatch.setattr(reminder_service, "delete_reminder_record", refuse)
    else:
        query = "the"                                  # no meaningful word: "which reminder?"
    intent = Intent("reminder_cancel", {"query": query, "named": True})
    intent.conversation = "conv-1"
    reply = await intent_router.execute_intent(intent, UID)
    assert reply and store["deleted"] == []                                              # nothing was cancelled
    assert intent_router._reminder_just_set(UID, "Water the ferns", "conv-1") is None     # ... and A is no longer "that" here
    assert intent_router._reminder_just_set(UID, "Feed the cat", "conv-2") == "r-C"       # the other conversation is untouched


async def test_the_expert_lane_tells_the_named_cancel_which_conversation_it_is_in(monkeypatch, store):
    """Review 2026-12-08: expert_dispatch built the Intent with no conversation, so a named cancel on the voice lane could not drop
    its own conversation's note (and, before, wiped every other conversation's). It now passes the session through; another
    conversation's binding survives."""
    import expert_dispatch

    monkeypatch.setattr(expert_dispatch, "is_enabled", lambda: True)
    monkeypatch.setattr(expert_dispatch, "threshold_for", lambda _d: 0.0)
    monkeypatch.setattr(expert_dispatch, "mode", lambda: "active")
    monkeypatch.setattr(expert_dispatch, "_active_domains", lambda: {"reminders"})
    monkeypatch.setattr(expert_dispatch, "_allow_writes", lambda: True)
    intent_router._JUST_SET_REMINDER.clear()
    intent_router._note_reminder_just_set(UID, "r-A", "Water the ferns", "conv-1")
    intent_router._note_reminder_just_set(UID, "r-C", "Feed the cat", "conv-2")
    store["rows"] = [{"id": "r-B", "title": "Call the plumber", "due_date": None, "due_time": None}]
    out = await expert_dispatch.dispatch("reminders", "cancel my reminder to call the plumber",
                                         {"user_id": UID, "session_id": "conv-1", "score": 0.99})
    assert out is not None and store["deleted"] == [(UID, "r-B", True)]
    assert intent_router._reminder_just_set(UID, "Water the ferns", "conv-1") is None       # this conversation's "that" is gone
    assert intent_router._reminder_just_set(UID, "Feed the cat", "conv-2") == "r-C"         # the other conversation's is intact


async def test_two_matches_ask_and_cancel_nothing(store):
    store["rows"] = [{"id": "r-1", "title": "Call the plumber about the leak", "due_date": "2026-12-21", "due_time": "09:00"},
                     {"id": "r-2", "title": "Call the plumber back", "due_date": "2026-12-22", "due_time": None}]
    reply = await _cancel("plumber")
    assert store["deleted"] == []
    assert "2 reminders about plumber" in reply and "Which one" in reply and "Nothing's cancelled" in reply


async def test_a_whole_title_match_wins_over_longer_ones(store):
    store["rows"] = [{"id": "r-1", "title": "Call the plumber", "due_date": None, "due_time": None},
                     {"id": "r-2", "title": "Call the plumber about the leak", "due_date": None, "due_time": None}]
    assert await _cancel("call the plumber") == "Reminder cancelled: Call the plumber."
    assert store["deleted"] == [(UID, "r-1", True)]


async def test_no_match_says_so_and_cancels_nothing(store):
    store["rows"] = [{"id": "r-2", "title": "Put the bins out", "due_date": None, "due_time": "19:00"}]
    reply = await _cancel("the dentist")
    assert reply == "I couldn't find a reminder about the dentist, so nothing has changed."
    assert store["deleted"] == []


# -- typed chat: the form reply, and the flagged direct write ---------------------------------------------------------

_INTENTS = {
    "note": Intent("note_create", {"title": "the gate code is new", "content": "the gate code is new"}),
    "list": Intent("list_add", {"item": "oat milk", "list_type": "shopping"}),
    "reminder": Intent("reminder_create", {"title": "call the plumber", "date": "2026-12-21", "time": "09:00"}),
    "reminder_no_when": Intent("reminder_create", {"title": "call the plumber"}),
    "calendar": Intent("calendar_create", {"title": "dentist", "date": "2026-12-21", "time": "09:00"}),
}


async def _typed_turn(monkeypatch, intent, *, ui_forms, flag):
    """One typed stream turn through the REAL chat_stream_generator; returns (reply text, execute_intent calls, components)."""
    from routers import chat
    import fast_tiers

    async def _none(*_a, **_k):
        return None

    async def _not_attempted(*_a, **_k):
        return {"attempted": False}

    async def _detect(*_a, **_k):
        return Intent(intent.name, dict(intent.slots))

    executed = []

    async def _execute(it, user_id, **_k):
        executed.append((it.name, user_id))
        return "Saved your note." if it.name == "note_create" else "Done for real."

    for name in ("_ensure_user_and_chat_session", "_persist_ag_ui_run", "_persist_memory_candidates",
                 "_save_chat_message"):
        monkeypatch.setattr(chat, name, _none)
    monkeypatch.setattr(chat, "_check_frustration", lambda *a, **k: None)
    monkeypatch.setattr(chat, "classify_query", lambda *a, **k: "chat")
    monkeypatch.setattr(chat, "_INTENT_FAST_PATH_ENABLED", True)
    monkeypatch.setattr(chat, "_WHATSAPP_FLOW_ENABLED", False)
    monkeypatch.setattr(fast_tiers, "resolve", _none)
    monkeypatch.setattr(fast_tiers, "keyword_intent_allowed", lambda *a, **k: True)
    monkeypatch.setattr(chat, "_run_chat_pi_hybrid_lane", _not_attempted)
    monkeypatch.setattr(chat, "detect_and_extract_intent", _detect)
    monkeypatch.setattr(chat, "execute_intent", _execute)
    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1" if flag else "0")

    text, comps = "", []
    async for line in chat.chat_stream_generator("typed words", "sess-typed-1", {"user_id": UID}, ui_forms=ui_forms):
        for part in str(line).splitlines():
            if not part.startswith("data:"):
                continue
            ev = json.loads(part[5:].strip())
            if ev.get("type") in ("TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_CHUNK"):
                text += ev.get("delta") or ""
            if ev.get("type") == "CUSTOM" and ev.get("name") == "zoe.ui_component":
                comps.append(ev["value"]["component"])
    await asyncio.sleep(0)
    return text, executed, comps


@pytest.mark.parametrize("key", ["note", "list", "reminder", "calendar"])
async def test_flag_off_a_client_with_no_form_is_told_nothing_is_saved(monkeypatch, key):
    text, executed, comps = await _typed_turn(monkeypatch, _INTENTS[key], ui_forms=False, flag=False)
    assert executed == [] and comps                                   # the form, as before: nothing written
    assert "isn't" in text and "yet" in text and "form in Zoe's chat page" in text, text
    assert not text.lower().startswith(("i'll", "i've", "here's your")), text


@pytest.mark.parametrize("key", ["note", "list", "reminder"])
async def test_flag_on_a_complete_create_from_a_client_with_no_form_is_written(monkeypatch, key):
    text, executed, comps = await _typed_turn(monkeypatch, _INTENTS[key], ui_forms=False, flag=True)
    assert executed == [(_INTENTS[key].name, UID)] and comps == []    # execute_intent: the voice lane's executors and doors
    assert text in ("Saved your note.", "Done for real.")


async def test_flag_on_a_calendar_create_keeps_the_form(monkeypatch):
    text, executed, comps = await _typed_turn(monkeypatch, _INTENTS["calendar"], ui_forms=False, flag=True)
    assert executed == [] and comps == ["calendar_event_form"]
    assert "isn't on your calendar yet" in text


async def test_flag_on_the_desktop_chat_page_keeps_its_form(monkeypatch):
    text, executed, comps = await _typed_turn(monkeypatch, _INTENTS["note"], ui_forms=True, flag=True)
    assert executed == [] and comps == ["note_create_form"]
    assert text == "Here's your note. It isn't saved yet: check it, then press Save Note."


async def test_flag_on_a_create_missing_its_when_says_what_is_needed(monkeypatch):
    text, executed, comps = await _typed_turn(monkeypatch, _INTENTS["reminder_no_when"], ui_forms=False, flag=True)
    assert executed == [] and comps == ["reminder_create_form"]
    assert text == "Nothing's set yet: I still need when to remind you. Say it again with that included."


@pytest.mark.parametrize("intent", [
    Intent("reminder_cancel", {"query": "call the zebra-plumber", "named": True}),
    Intent("note_create", {"title": "zebra-plumber gate code", "content": "the zebra-plumber gate code is new"}),
    Intent("reminder_create", {"title": "call the zebra-plumber", "date": "2026-12-21", "time": "09:00"}),
])
async def test_the_stream_path_logs_slot_names_never_the_members_words(monkeypatch, caplog, intent):
    """Review 2026-12-08 (privacy): the streaming path logged every matched intent with its slot VALUES at INFO - the reminder
    to cancel, a note's text. It now logs the slot names only."""
    import logging

    with caplog.at_level(logging.DEBUG):
        await _typed_turn(monkeypatch, intent, ui_forms=False, flag=True)
    assert "Intent matched: " + intent.name in caplog.text          # the line is still there, so the scan below is not vacuous
    assert "zebra" not in caplog.text.lower()
    assert all(name in caplog.text for name in intent.slots)        # ... with the names


@pytest.mark.parametrize("intent", [
    Intent("reminder_create", {"title": "call the zebra-plumber", "date": "2026-12-21", "time": "09:00"}),
    Intent("note_create", {"title": "zebra-plumber gate code", "content": "the zebra-plumber gate code is new"}),
    Intent("journal_create", {"content": "today the zebra-plumber came"}),
    Intent("list_add", {"item": "zebra-flavoured milk", "list_type": "shopping"}),
])
async def test_a_failing_database_never_puts_the_members_words_in_the_log(monkeypatch, caplog, intent):
    """Review 2026-12-08 (privacy): the executors logged the whole exception after a database failure, and a database error can
    quote its parameters. Through the REAL execute_intent, with a database that fails quoting the member's words: the failure is
    still logged, by its class, and the words are nowhere."""
    import logging

    import database

    @contextlib.asynccontextmanager
    async def broken(*_a, **_k):
        raise RuntimeError('insert failed: parameters=("call the zebra-plumber", "zebra-flavoured milk", "zebra gate code")')
        yield  # pragma: no cover

    monkeypatch.setattr(database, "get_db_ctx", broken)
    with caplog.at_level(logging.DEBUG):
        try:
            await intent_router.execute_intent(intent, UID)
        except Exception:      # an executor may also raise: what matters here is what reached the log
            pass
    assert "RuntimeError" in caplog.text                 # the failure was logged, so the scan below is not vacuous
    assert "zebra" not in caplog.text.lower()


def test_no_log_call_in_the_intent_router_is_handed_an_exception():
    """Review 2026-12-08 (privacy), the class pinned: inside every ``except ... as name`` in intent_router.py, a logger call may
    use ``name`` only through ``_exc_tag(name)`` or ``type(name)``; no ``exc_info=`` and no ``logger.exception``. An exception's
    message can quote the member's words (a database error carries its parameters)."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(intent_router.__file__).read_text(encoding="utf-8"))
    bad = []
    for h in ast.walk(tree):
        if not isinstance(h, ast.ExceptHandler):
            continue
        for n in ast.walk(h):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "logger"):
                continue
            if n.func.attr == "exception" or any(k.arg == "exc_info" for k in n.keywords):
                bad.append(n.lineno)
            if not h.name:
                continue
            for arg in list(n.args) + [k.value for k in n.keywords]:
                uses = any(isinstance(x, ast.Name) and x.id == h.name for x in ast.walk(arg))
                wrapped = any(isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in ("_exc_tag", "type")
                              for c in ast.walk(arg))
                if uses and not wrapped:
                    bad.append(n.lineno)
    assert not bad, f"intent_router.py logs an exception's message at lines {sorted(set(bad))}: use _exc_tag(exc)"
    assert sum(isinstance(h, ast.ExceptHandler) for h in ast.walk(tree)) > 50      # the scan saw the handlers (not vacuous)


def test_the_timer_store_is_preloaded_off_the_loop_before_the_app_serves():
    """Review 2026-12-08: a typed timer (direct writes on) reaches the executor on the event loop, and the timer store reads its
    snapshot file on first use. That first read is already done at start-up, on a worker thread: main.py's lifespan awaits
    ``skybridge_service.preload_timers``. Pinned here so the typed path can rely on it."""
    import ast
    import inspect
    from pathlib import Path

    import skybridge_service

    src = inspect.getsource(skybridge_service.preload_timers)
    assert "asyncio.to_thread(_timers._load)" in src                       # the read happens in a thread
    main_src = (Path(skybridge_service.__file__).parent / "main.py").read_text(encoding="utf-8")
    awaited = [n for n in ast.walk(ast.parse(main_src)) if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)
               and isinstance(n.value.func, ast.Attribute) and n.value.func.attr == "preload_timers"]
    assert len(awaited) == 1                                               # ... and the app awaits it while starting


async def test_the_parsers_default_date_is_not_a_time_the_member_asked_for(monkeypatch):
    """Review 2026-12-08: the simple reminder parser fills in TODAY when no day was said, so "remind me to call the plumber" came
    out with a date and looked complete. With the flag on it must still ask when; a real other day, or a time, is complete."""
    import routers.chat as chat

    slots = intent_router._extract_simple_reminder_slots("remind me to call the plumber")
    assert slots and slots.get("date") and not slots.get("time")                 # the parser's own output: today's date, no time
    assert chat._form_needs("reminder_create", slots) == "when to remind you"
    text, executed, comps = await _typed_turn(monkeypatch, Intent("reminder_create", dict(slots)), ui_forms=False, flag=True)
    assert executed == [] and comps == ["reminder_create_form"] and "when to remind you" in text
    assert chat._form_needs("reminder_create", {"title": "x", "date": chat._today_iso(), "time": "09:00"}) == ""
    assert chat._form_needs("reminder_create", {"title": "x", "date": "2099-01-02"}) == ""
    # a "today" the member SAID is a when; the parser's default today is not (the same slots, told apart by their own words)
    today = {"title": "call the plumber", "date": chat._today_iso()}
    assert chat._form_needs("reminder_create", today, "remind me today to call the plumber") == ""
    assert chat._form_needs("reminder_create", today, "remind me to call the plumber") == "when to remind you"


def test_only_the_desktop_chat_page_or_an_explicit_opt_in_renders_forms():
    from routers import chat

    assert chat._client_renders_forms({"context": {"mode": "main_chat", "channel": "web"}}) is True
    assert chat._client_renders_forms({"ui_forms": True}) is True
    for body in ({}, {"context": {"mode": "ask"}}, {"ui_forms": "yes"}, {"context": "main_chat"}, None):
        assert chat._client_renders_forms(body) is False


@pytest.mark.parametrize("name", ["calendar_create", "note_create", "journal_create", "list_add", "reminder_create",
                                  "timer_create"])
@pytest.mark.parametrize("renders", [True, False])
def test_no_form_reply_claims_or_promises_a_write(name, renders):
    """Every form reply, complete or not, says 'yet' and never opens with a claim or a promise."""
    from routers import chat

    for slots in ({}, {"title": "x", "content": "x", "item": "x", "list_type": "shopping", "date": "2026-12-21",
                       "minutes": 5}):
        reply = chat._form_reply(name, slots, renders_forms=renders)
        assert " yet" in reply, reply
        assert not any(p in reply.lower() for p in ("i'll", "i've", "i will", "saved your", "added")), reply


def test_today_inside_the_reminder_title_is_not_a_day():
    """Review 2026-12-08: "remind me to review today's notes" has no day; "today" in the title must not make it complete."""
    import routers.chat as chat

    today = {"title": "review today's notes", "date": chat._today_iso()}
    assert chat._form_needs("reminder_create", today, "remind me to review today's notes") == "when to remind you"
    plain = {"title": "plan today", "date": chat._today_iso()}
    assert chat._form_needs("reminder_create", plain, "remind me to plan today") == "when to remind you"
    # said outside the title: complete, even when the title also holds the word
    assert chat._form_needs("reminder_create", today, "remind me today to review today's notes") == ""
    assert chat._form_needs("reminder_create", {"title": "call the plumber", "date": chat._today_iso()},
                            "Remind me TODAY to call the plumber") == ""


def test_a_bare_set_a_timer_does_not_use_the_parsers_default_length():
    """Review 2026-12-08: detect_intent fills minutes=5 when no length was said; a bare "set a timer" must go to the form."""
    import routers.chat as chat

    intent = intent_router.detect_intent("set a timer")
    if intent is not None and intent.name == "timer_create":
        assert chat._form_needs("timer_create", intent.slots, "set a timer") == "how long the timer is for"
    assert chat._form_needs("timer_create", {"minutes": 5, "label": ""}, "set a timer") == "how long the timer is for"
    assert chat._form_needs("timer_create", {"minutes": 5, "label": "Eggs"}, "start a timer for the eggs") == "how long the timer is for"
    # a length that was said, as digits or as a spoken word, is complete
    assert chat._form_needs("timer_create", {"minutes": 5}, "set a timer for 5 minutes") == ""
    assert chat._form_needs("timer_create", {"minutes": 5}, "set a timer for five minutes") == ""
    assert chat._form_needs("timer_create", {"minutes": 25}, "Set a Twenty Five minute timer") == ""
    # no words to go by (a caller with slots only): the slot decides, as before
    assert chat._form_needs("timer_create", {"minutes": 7}) == ""


def test_a_named_cancel_never_takes_the_near_twin_with_a_different_mark():
    """Review 2026-12-08: "cancel my reminder to take vitamin A" deleted the only reminder, "Take vitamin B": "a" is filler, so
    {take, vitamin} matched. A title with its own one-letter or number mark that the request contradicts is not a match."""
    b = {"id": "r-b", "title": "Take vitamin B"}
    assert intent_router._named_reminder_matches("take vitamin A", [b]) == []
    assert intent_router._named_reminder_matches("cancel my reminder to take vitamin A", [b]) == []
    assert intent_router._named_reminder_matches("take vitamin B", [b]) == [b]
    a = {"id": "r-a", "title": "Take vitamin A"}
    assert intent_router._named_reminder_matches("take vitamin A", [a, b]) == [a]
    two = {"id": "r-2", "title": "Put out bin 2"}
    assert intent_router._named_reminder_matches("put out bin 3", [two]) == []
    assert intent_router._named_reminder_matches("put out bin 2", [two]) == [two]
    # a mark on one side only is no conflict
    nap = {"id": "r-n", "title": "Take nap"}
    assert intent_router._named_reminder_matches("take a nap", [nap]) == [nap]
    assert intent_router._named_reminder_matches("the one I set about vitamin B", [b]) == []      # extra words: no subset, as before
    assert intent_router._named_reminder_matches("vitamin", [b]) == [b]


def test_a_named_cancel_never_takes_the_opposite_action():
    """Review 2026-12-08: "cancel my reminder to turn on the heater" deleted "Turn off the heater" ("on" is filler). A title
    holding the opposite of a word the request uses is not a match; the same word on both sides, or on one side only, is fine."""
    off = {"id": "r-off", "title": "Turn off the heater"}
    on = {"id": "r-on", "title": "Turn on the heater"}
    assert intent_router._named_reminder_matches("turn on the heater", [off]) == []
    assert intent_router._named_reminder_matches("my reminder to turn on the heater", [off]) == []
    assert intent_router._named_reminder_matches("turn off the heater", [on]) == []
    assert intent_router._named_reminder_matches("turn on the heater", [on, off]) == [on]
    assert intent_router._named_reminder_matches("turn off the heater", [on, off]) == [off]
    assert intent_router._named_reminder_matches("the heater", [off]) == [off]              # no side taken: found as before
    bins_out = {"id": "r-out", "title": "Put the bins out"}
    assert intent_router._named_reminder_matches("bring the bins in", [bins_out]) == []
    assert intent_router._named_reminder_matches("put the bins out", [bins_out]) == [bins_out]
    # a preposition that is not the opposite of anything in the title changes nothing
    plumber = {"id": "r-p", "title": "Call the plumber at 5"}
    assert intent_router._named_reminder_matches("my reminder to call the plumber", [plumber]) == [plumber]
    both = {"id": "r-b", "title": "Turn the tap on and off"}
    assert intent_router._named_reminder_matches("turn the tap on", [both]) == [both]


def test_a_number_in_a_timer_name_is_not_a_length(monkeypatch):
    """Review 2026-12-08: "set a timer called room 2" counted the 2 as a said duration, so the parser's default 5 minutes
    would have started. A length is a number next to a unit, or a bare number closing "for ...". Flag on only."""
    import routers.chat as chat

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")

    five = {"minutes": 5, "label": "Room 2"}
    assert chat._form_needs("timer_create", five, "set a timer called room 2") == "how long the timer is for"
    assert chat._form_needs("timer_create", five, "start timer 2") == "how long the timer is for"
    assert chat._form_needs("timer_create", five, "set a timer for bay 3 please") == "how long the timer is for"
    assert chat._form_needs("timer_create", {"minutes": 5}, "set a timer for 5 minutes") == ""
    assert chat._form_needs("timer_create", {"minutes": 5}, "set a five-minute timer") == ""
    assert chat._form_needs("timer_create", {"minutes": 2}, "set a 2 min timer called room 2") == ""
    assert chat._form_needs("timer_create", {"minutes": 10}, "set a timer for ten") == ""
    assert chat._form_needs("timer_create", {"minutes": 1}, "timer for 1 hour") == ""


def test_a_day_named_another_way_that_is_today_was_said(monkeypatch):
    """Review 2026-12-08: "remind me to pay rent on the 21st", said ON the 21st, parses to today's date and was asked when.
    Flag on only."""
    import routers.chat as chat

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")

    t = chat._today_iso()
    rent = {"title": "pay rent", "date": t}
    assert chat._form_needs("reminder_create", rent, "remind me to pay rent on the 21st") == ""
    assert chat._form_needs("reminder_create", rent, "remind me on Friday to pay rent") == ""
    assert chat._form_needs("reminder_create", rent, "remind me tonight to pay rent") == ""
    assert chat._form_needs("reminder_create", rent, "remind me to pay rent") == "when to remind you"
    # a day word inside the title is still not a day, nor is the possessive
    assert chat._form_needs("reminder_create", {"title": "book the friday table", "date": t},
                            "remind me to book the Friday table") == "when to remind you"
    assert chat._form_needs("reminder_create", {"title": "review today's notes", "date": t},
                            "remind me to review today's notes") == "when to remind you"
    assert chat._form_needs("reminder_create", {"title": "ring May", "date": t}, "remind me to ring May") == "when to remind you"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def test_the_real_parser_resolves_todays_ordinal_to_today_and_it_counts_as_said(monkeypatch):
    """Through the real reminder parser: "on the <today's day>" resolves to today's date, and with the flag on that is a said
    day (no "when?"); a reminder with no day at all still asks."""
    import routers.chat as chat

    from proactive.triggers.reminder_scan import zoe_now

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")
    said = f"remind me to pay rent on the {_ordinal(zoe_now().day)}"      # the HOUSEHOLD's today, the parser's clock
    slots = intent_router._extract_simple_reminder_slots(said)
    assert slots and slots.get("date") == chat._today_iso() and not slots.get("time"), slots
    assert chat._form_needs("reminder_create", slots, said) == ""
    bare = intent_router._extract_simple_reminder_slots("remind me to pay rent")
    assert chat._form_needs("reminder_create", bare, "remind me to pay rent") == "when to remind you"


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_flag_off_the_form_wording_is_exactly_mains(monkeypatch, flag):
    """Review of #2907: `_form_reply` calls `_form_needs` whenever a form is shown, flag on or off, so the wider checks must not
    change the form's words while ZOE_CHAT_TYPED_DIRECT_WRITES is off. Both examples, pinned to main's answers."""
    import routers.chat as chat

    if flag is None:
        monkeypatch.delenv("ZOE_CHAT_TYPED_DIRECT_WRITES", raising=False)
    else:
        monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", flag)
    # main: any number counts as a length, so a timer named "room 2" reads as complete
    assert chat._form_needs("timer_create", {"minutes": 5, "label": "Room 2"}, "set a timer called room 2") == ""
    # main: only the word "today" counts as a said day, so a weekday that is today still asks when
    t = chat._today_iso()
    assert chat._form_needs("reminder_create", {"title": "pay rent", "date": t}, "remind me on Friday to pay rent") == "when to remind you"
    assert chat._form_needs("reminder_create", {"title": "pay rent", "date": t}, "remind me to pay rent on the 21st") == "when to remind you"
    assert chat._form_needs("reminder_create", {"title": "pay rent", "date": t}, "remind me today to pay rent") == ""
    slots = {"minutes": 5, "label": "Room 2"}
    assert chat._form_reply("timer_create", slots, renders_forms=True, said="set a timer called room 2") == \
        chat._form_reply("timer_create", slots, renders_forms=True, said="set a timer for 5 minutes")


@pytest.mark.parametrize("said,title", [
    ("remind me to ring  May", "ring May"),
    ("remind me to book  the   Friday table", "book the Friday table"),
    ("remind me to ring\tMay", "ring May"),
    ("remind me to book\tthe Friday table", "book the Friday table"),
])
def test_extra_spaces_inside_the_title_do_not_turn_its_words_into_a_day(monkeypatch, said, title):
    """Review of #2907: the parser collapses spaces in the title but the utterance keeps them, so the title was not removed
    and "May" / "Friday" counted as a said day; with the flag on that wrote a reminder for today without asking when. Every
    case here has a day word INSIDE the title, so each fails against the code before the fix."""
    import routers.chat as chat

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")
    assert chat._form_needs("reminder_create", {"title": title, "date": chat._today_iso()}, said) == "when to remind you"


def test_a_day_said_outside_a_spaced_title_still_counts(monkeypatch):
    import routers.chat as chat

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")
    t = chat._today_iso()
    assert chat._form_needs("reminder_create", {"title": "ring Kit", "date": t}, "remind me to ring  Kit   on   Friday") == ""
    assert chat._form_needs("reminder_create", {"title": "ring Kit", "date": t}, "remind me to ring  Kit") == "when to remind you"


def test_the_real_parser_with_a_double_spaced_title_still_asks_when(monkeypatch):
    """Through the real reminder parser, with no skipped assertion: first the slots it returns are pinned (a title with single
    spaces, today's date, no time), then the form requirement is asserted unconditionally."""
    import routers.chat as chat

    monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", "1")
    said = "remind me to ring  May"
    slots = intent_router._extract_simple_reminder_slots(said)
    assert slots, slots
    assert slots.get("title", "").lower() == "ring may", slots
    assert slots.get("date") == chat._today_iso() and not slots.get("time"), slots
    assert chat._form_needs("reminder_create", slots, said) == "when to remind you"


@pytest.mark.parametrize("flag", [None, "0"])
def test_with_the_flag_off_a_double_spaced_title_reads_exactly_as_on_main(monkeypatch, flag):
    """The space folding applies with the flag ON only. Off, the title is set aside as typed, as on main: a double-spaced
    title is not found in the utterance, so a "today" inside it still counts as said (main's answer, kept byte for byte)."""
    import routers.chat as chat

    if flag is None:
        monkeypatch.delenv("ZOE_CHAT_TYPED_DIRECT_WRITES", raising=False)
    else:
        monkeypatch.setenv("ZOE_CHAT_TYPED_DIRECT_WRITES", flag)
    t = chat._today_iso()
    assert chat._form_needs("reminder_create", {"title": "plan today", "date": t}, "remind me to plan  today") == ""
    assert chat._form_needs("reminder_create", {"title": "ring May", "date": t}, "remind me to ring  May") == "when to remind you"
    slots = {"title": "plan today", "date": t}
    assert chat._form_reply("reminder_create", slots, renders_forms=True, said="remind me to plan  today") == \
        chat._form_reply("reminder_create", slots, renders_forms=True, said="remind me today to plan  today")
