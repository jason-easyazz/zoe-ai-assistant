"""Issue 3119: a calendar add is filed on the date that was SAID, with only the event's name as its title; a date that does not
exist, or cannot be read, writes nothing and is asked about - it never silently becomes today. Both lanes: the Skybridge classifier
and resolver, and intent_router's slots -> executor. Invented events only; the store is a fake at the far edge."""
import contextlib
from datetime import date

import pytest

pytestmark = pytest.mark.ci_safe

import calendar_when
import intent_router
import skybridge_service as sky
from intent_router import Intent, execute_intent

TODAY = date(2027, 1, 6)      # a Wednesday; 5 March 2027 is a Friday
MAR5 = "2027-03-05"


class _Cursor:
    async def fetchone(self):
        return None

    async def fetchall(self):
        return []


class _FakeDB:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        return _Cursor()

    async def commit(self):
        pass

    def inserts(self):
        return [p for s, p in self.calls if "INSERT INTO events" in s]


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(sky, "_today", lambda: TODAY)
    monkeypatch.setattr(intent_router, "_zoe_now", lambda: datetime(2027, 1, 6, 9, 0))
    monkeypatch.setenv("ZOE_DATE_ORDER", "dmy")


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDB()

    @contextlib.asynccontextmanager
    async def ctx():
        yield fake

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr("database.get_db_ctx", ctx)
    monkeypatch.setattr("intent_router._notify_ui_channel", noop)
    return fake


# (words, title, day, time)
SAID = [
    ("add a dentist visit to my calendar on March 5 at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit on March 5th 2027 to my calendar at 3pm", "dentist visit", MAR5, "15:00"),
    ("Add a dentist visit to my calendar on March 5, 2027 at 3pm.", "dentist visit", MAR5, "15:00"),
    ("schedule a team meeting on Friday March 5 at 10am", "team meeting", MAR5, "10:00"),
    ("schedule a team meeting on Monday, March 15th at 10am", "team meeting", "2027-03-15", "10:00"),
    ("add a dentist visit to my calendar on the 5th of March at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on March the 5th at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on the fifth of March at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on 5/3/2027 at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on 5/3 at 3pm", "dentist visit", MAR5, "15:00"),
    ("book a dentist appointment at 3:30pm on March 5", "dentist appointment", MAR5, "15:30"),
    ("book a dentist appointment at 15:30 March 5", "dentist appointment", MAR5, "15:30"),
    ("add a book week meeting on March 5 at 3pm", "book week meeting", MAR5, "15:00"),
    ("schedule a meeting with April on March 5 at 3pm", "meeting with april", MAR5, "15:00"),
]

# What main already filed correctly: these must not move.
AS_BEFORE = [
    ("add a dentist visit to my calendar on 5 March 2027 at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit on the 5th of March 2027 to my calendar at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on 2027-03-05 at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar on Friday 5 March at 3pm", "dentist visit", MAR5, "15:00"),
    ("add a dentist visit to my calendar tomorrow at 3pm", "dentist visit", "2027-01-07", "15:00"),
    ("add a dentist visit to my calendar on Friday at 3pm", "dentist visit", "2027-01-08", "15:00"),
    ("add a dentist visit to my calendar today at 3pm", "dentist visit", "2027-01-06", "15:00"),
    ("add a dentist visit to my calendar at 3pm", "dentist visit", "2027-01-06", "15:00"),
    ("schedule a meeting with April at 3pm", "meeting with april", "2027-01-06", "15:00"),
    ("schedule a March budget meeting on Friday at 3pm", "march budget meeting", "2027-01-08", "15:00"),
    ("schedule a trip in March meeting on Friday at 3pm", "trip in march meeting", "2027-01-08", "15:00"),
    ("schedule an April first aid meeting at 3pm", "april first aid meeting", "2027-01-06", "15:00"),
    ("schedule a meeting on the 14th floor at 3pm", "meeting on the 14th floor", "2027-01-06", "15:00"),
]

ASKED = [
    ("add a dentist visit to my calendar on 31 February at 3pm", "no 31 February"),
    ("add a dentist visit to my calendar on 31 February 2027 at 3pm", "no 31 February 2027"),
    ("add a dentist visit to my calendar on February 31 at 3pm", "no 31 February"),
    ("add a dentist visit to my calendar on Friday February 31st at 3pm", "no 31 February"),
    ("add a dentist visit to my calendar on 29 February at 3pm", "no 29 February in 2027"),
    ("add a dentist visit to my calendar on 2027-02-31 at 3pm", "no 31 February 2027"),
    ("add a dentist visit to my calendar on 31/2/2027 at 3pm", "no 31/2/2027"),
    ("add a dentist visit to my calendar on the 14th at 3pm", "Which month"),
    ("add a dentist visit to my calendar on Friday the 14th at 3pm", "Which month"),
    ("add a dentist visit to my calendar on March 5 to 8 at 3pm", "more than one date"),
    ("add a dentist visit to my calendar on March 5 or March 6 at 3pm", "more than one date"),
    ("add a dentist visit to my calendar tomorrow March 5 at 3pm", "more than one date"),
    ("add a camping trip to my calendar in March at 3pm", "exact day"),
]


@pytest.mark.parametrize("said,title,day,hhmm", SAID + AS_BEFORE)
def test_skybridge_files_the_date_said(said, title, day, hhmm):
    got = sky.classify_skybridge_intent(said)
    assert (got.domain, got.action, got.query) == ("calendar", "create_event", "")
    assert (got.title.lower(), got.start_date.isoformat(), got.target_time) == (title, day, hhmm)


@pytest.mark.asyncio
@pytest.mark.parametrize("said,title,day,hhmm", SAID + AS_BEFORE)
async def test_router_files_the_date_said(db, said, title, day, hhmm):
    slots = intent_router._extract_simple_calendar_slots(said)
    reply = await execute_intent(Intent("calendar_create", slots), "demo_user_x")
    rows = db.inserts()
    assert len(rows) == 1 and reply.startswith("Added ")
    row = [str(v).lower() for v in rows[0]]
    assert title in row and day in row and hhmm in row


@pytest.mark.asyncio
@pytest.mark.parametrize("said,words", ASKED)
async def test_skybridge_asks_and_writes_nothing(db, said, words):
    got = sky.classify_skybridge_intent(said)
    assert got is not None and (got.domain, got.action) == ("calendar", "create_event")
    out = await sky._resolve_calendar_create(got, "demo_user_x", db)
    assert out["handled"] and words in out["spoken_summary"]
    assert "Added" not in out["spoken_summary"] and out["actions"] == [] and db.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("said,words", ASKED)
async def test_router_asks_and_writes_nothing(db, said, words):
    slots = intent_router._extract_simple_calendar_slots(said)
    reply = await execute_intent(Intent("calendar_create", slots), "demo_user_x")
    assert words in reply and "Added" not in reply and db.inserts() == []


@pytest.mark.parametrize("said,title,day", [
    ("add a dentist visit to my calendar on March 5", "dentist visit", MAR5),
    ("add dentist visit on March 5 to my calendar", "dentist visit", MAR5),
    ("add dentist visit on Friday March 5 to my calendar", "dentist visit", MAR5),
    ("add dentist visit to my calendar on 5 March", "dentist visit", MAR5),
    ("add Good Friday 26 March to my calendar", "good friday", "2027-03-26"),
])
def test_all_day_add(said, title, day):
    got = sky.classify_skybridge_intent(said)
    assert got.all_day and got.query == ""
    assert got.title.lower().removeprefix("a ") == title and got.start_date.isoformat() == day


@pytest.mark.parametrize("said", ["add dentist visit on 31 February to my calendar", "add dentist visit to my calendar on February 31"])
def test_all_day_add_on_an_impossible_date_is_asked(said):
    got = sky.classify_skybridge_intent(said)
    assert got.query == sky.DATE_NOT_READ and "no 31 February" in got.target_text


def test_time_range_on_a_month_first_date():
    got = sky.classify_skybridge_intent("add work to my calendar on March 5 from 9am to 5pm")
    assert (got.start_date.isoformat(), got.target_time, got.end_time, got.query) == (MAR5, "09:00", "17:00", "")
    assert got.title.lower() == "work"


@pytest.mark.parametrize("raw,want", [
    ("2027-02-31", None), ("february 31", None), ("31 february 2027", None), ("friday 31 february", None),
    ("friday 31/2/2027", None), ("march 2027", None),
    ("2027-03-05", MAR5), ("march 5", MAR5), ("5th of march", MAR5), ("5/3/2027", MAR5), ("friday", "2027-01-08"),
    ("friday 5 march", MAR5), ("tomorrow", "2027-01-07"),
])
def test_parse_date_never_returns_an_impossible_day(raw, want):
    assert intent_router._parse_date(raw, today=TODAY) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("said,model_date,want", [
    ("add a dentist visit to my calendar on March 5", "2027-05-03", MAR5),          # the words win over the model's reading
    ("could the dentist appointment book in on February 31", "2027-01-06", "ask"),
    ("add a dentist visit to my calendar some day", "2027-02-31", "ask"),           # the model made up a day that is not one
    ("add a dentist visit to my calendar on Friday", "2027-01-08", "2027-01-08"),
])
async def test_the_model_filler_cannot_move_the_date(monkeypatch, said, model_date, want):
    async def filler(_name, _raw):
        return {"title": "dentist visit", "date": model_date}

    monkeypatch.setattr("nlu_extractor.extract_slots_for_intent", filler)
    got = await intent_router.detect_and_extract_intent(said, "demo_user_x")
    assert got.name == "calendar_create"
    assert got.slots.get("date_unread") if want == "ask" else got.slots["date"] == want


def test_chat_shows_no_form_dated_today_for_an_unread_date():
    from routers import chat

    assert chat._shows_form("calendar_create", {"title": "x"})
    assert not chat._shows_form("calendar_create", {"title": "x", "date_unread": "There's no 31 February."})


def test_reads_keep_the_day_parser_they_had():
    # calendar reads and moves still use _calendar_date_from_text, untouched by this change
    assert sky._calendar_date_from_text(" what's on 5 march ", TODAY)[1] == date(2027, 3, 5)
    assert sky._calendar_date_from_text(" what's on march 5 ", TODAY) is None


def test_reader_is_quiet_when_no_date_was_said():
    for words in ("lunch with June at 3pm", "call 24/7 support", "a 1/2 hour walk on Friday", "the 21st birthday party", "room 5"):
        assert calendar_when.read(words, TODAY).kind == calendar_when.NONE, words
