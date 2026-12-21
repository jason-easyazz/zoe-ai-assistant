"""Typed-chat adds: the stored words are clean, and a failed write is never reported as done.

Ability check 2026-12-21 (made-up users): "add rolled oats to my shopping list too" stored "rolled oats to my shopping list
too"; "add a dentist visit to my calendar on 5 March 2027 at 3pm" made the title "dentist visit to my calendar on 5 March
2027". These tests drive the real detect -> execute path with a fake store at the far edge and read what arrives there.
"""
import contextlib

import pytest

pytestmark = pytest.mark.ci_safe

import intent_router
from intent_router import Intent, detect_intent, execute_intent


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return [self._row] if self._row else []


class _FakeDB:
    def __init__(self, selects=()):
        self.calls = []
        self._selects = list(selects)

    async def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        if sql.strip().upper().startswith("SELECT"):
            return _Cursor(self._selects.pop(0) if self._selects else None)
        return _Cursor()

    async def commit(self):
        pass

    def inserts(self, table):
        return [p for s, p in self.calls if f"INSERT INTO {table}" in s]


def _ctx(db):
    @contextlib.asynccontextmanager
    async def ctx():
        yield db

    return ctx


def _quiet(monkeypatch):
    async def noop(*_a):
        return None

    monkeypatch.setattr("intent_router._notify_ui_channel", noop)
    monkeypatch.setattr("intent_router._notify_lists_ui", noop)


# --- fix 2: list item text -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("said", [
    "Add rolled oats to my shopping list too.",
    "add rolled oats to my shopping list too",
    "add rolled oats to my shopping list as well",
    "add rolled oats to my shopping list please",          # pinned phrasing: unchanged
    "add rolled oats to my shopping list too please",
    "Please add rolled oats to the shopping list too",
])
def test_list_item_is_stored_without_trailing_list_words(said):
    intent = detect_intent(said, log_miss=False)
    assert intent is not None and intent.name == "list_add"
    assert intent.slots["item"] == "rolled oats"
    assert intent.slots["list_type"] == "shopping"


def test_list_add_without_list_name_drops_filler_tail():
    intent = detect_intent("add rolled oats too", log_miss=False)
    assert intent is not None and intent.slots["item"] == "rolled oats"


def test_list_item_words_that_merely_contain_filler_stay():
    # "too" / "also" inside an item are the member's words: only a TAIL is filler
    intent = detect_intent("add too much sugar to my shopping list", log_miss=False)
    assert intent is not None and intent.slots["item"] == "too much sugar"
    intent = detect_intent("add as well done steak to my shopping list", log_miss=False)
    assert intent is not None and intent.slots["item"] == "as well done steak"


@pytest.mark.asyncio
async def test_clean_item_is_what_reaches_the_store(monkeypatch):
    db = _FakeDB([{"id": "list-shopping"}, None])
    _quiet(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _ctx(db))
    intent = detect_intent("Add rolled oats to my shopping list too.", log_miss=False)
    reply = await execute_intent(intent, "demo_user_x")
    assert reply == "Added rolled oats to your shopping list."
    assert len(db.inserts("list_items")) == 1
    assert "rolled oats" in db.inserts("list_items")[0]
    assert not any("too" in str(v) for v in db.inserts("list_items")[0] if isinstance(v, str))


# --- fix 1/2: calendar title and date ----------------------------------------------------------------------------------

_CAL_SAYINGS = [
    ("Add a dentist visit to my calendar on 5 March 2027 at 3pm.", "Dentist visit", "2027-03-05", "15:00"),
    ("add a dentist visit on the 5th of March 2027 to my calendar at 3pm", "Dentist visit", "2027-03-05", "15:00"),
    ("add a dentist visit to my calendar on 2027-03-05 at 3pm", "Dentist visit", "2027-03-05", "15:00"),
]


@pytest.mark.parametrize("said,title,day,hhmm", _CAL_SAYINGS)
def test_calendar_slots_carry_title_date_and_time_apart(said, title, day, hhmm):
    slots = intent_router._extract_simple_calendar_slots(said)
    assert slots is not None
    assert slots["date"] == day and slots["time"] == hhmm
    assert slots["title"].lower() == title.lower()


def test_calendar_title_keeps_pinned_phrasings():
    slots = intent_router._extract_simple_calendar_slots("add a doctor's appointment on Friday at twelve o'clock")
    assert slots is not None and slots["title"] == "Doctor's appointment" and slots["time"] == "12:00"


@pytest.mark.asyncio
async def test_calendar_add_creates_event_with_right_title_and_date(monkeypatch):
    db = _FakeDB()
    _quiet(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _ctx(db))
    said = "Add a dentist visit to my calendar on 5 March 2027 at 3pm."
    intent = detect_intent(said, log_miss=False)
    assert intent is not None and intent.name == "calendar_create"
    intent.slots = intent_router._extract_simple_calendar_slots(said)
    reply = await execute_intent(intent, "demo_user_x")
    rows = db.inserts("events")
    assert len(rows) == 1
    assert "dentist visit" in rows[0] and "2027-03-05" in rows[0] and "15:00" in rows[0]
    assert reply is not None and reply.startswith("Added dentist visit to your calendar on")
    assert "my calendar" not in reply and "March 2027 to" not in reply


# --- fix 1: a failed write is never worded as done ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_failed_calendar_write_is_not_reported_as_added(monkeypatch):
    _quiet(monkeypatch)

    async def boom(*_a, **_k):
        raise RuntimeError("store down")

    monkeypatch.setattr("calendar_service.create_event_record", boom)
    monkeypatch.setattr("database.get_db_ctx", _ctx(_FakeDB()))
    said = "Add a dentist visit to my calendar on 5 March 2027 at 3pm."
    intent = detect_intent(said, log_miss=False)
    intent.slots = intent_router._extract_simple_calendar_slots(said)
    reply = await execute_intent(intent, "demo_user_x")
    assert not reply or not reply.lower().startswith("added")      # None: the caller answers; never "Added"


def test_brain_cannot_claim_the_failed_calendar_add():
    import write_claim_guard
    import write_receipts

    started = write_receipts.now()
    claim = "Added dentist visit to your calendar on Friday at 3 PM."
    out = write_claim_guard.guard_text(claim, "demo_user_guard", started, user_text="add a dentist visit to my calendar on 5 March 2027 at 3pm")
    assert out != claim and "added dentist" not in out.lower()
    write_receipts.record("demo_user_guard", "calendar", "ev1", "test")      # same turn, a row really landed: the claim stands
    out2 = write_claim_guard.guard_text(claim, "demo_user_guard", started, user_text="add a dentist visit to my calendar on 5 March 2027 at 3pm")
    assert out2 == claim


# --- voice list add: does it keep filler tails? (coordinator question) ---------------------------------------------------

@pytest.mark.parametrize("said", [
    "Add rolled oats to my shopping list too.",
    "add rolled oats to my shopping list as well",
    "add rolled oats to my shopping list also please",
    "put rolled oats on the shopping list too",
])
def test_voice_list_add_does_not_keep_filler_tails(said):
    import skybridge_service as sky

    assert sky._list_add_from_text(said) == ("rolled oats", "shopping")
    intent = sky.classify_skybridge_intent(said, None)
    assert intent is not None and intent.action == "add_item" and intent.item_text == "rolled oats"
