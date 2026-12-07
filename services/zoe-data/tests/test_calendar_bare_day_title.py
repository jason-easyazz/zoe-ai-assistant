"""A day alone is never an event (issue #2819, live on main 2026-12-05).

A bystander's bare "Friday" reached the calendar expert, whose slot fill made ``calendar_create {title: "Friday"}`` and
``_execute_calendar_create_direct`` wrote an event called "Friday" ("Added Friday to your calendar on Friday."). The guard sits in
the writer every create path passes through (``calendar_service``): a title that is empty or only a day, date, time or filler
writes nothing and answers "What should I call it?". Titled events are unchanged.

Control run (reported in the PR): ``is_bare_title`` made to return False -> every refusal test below fails (an INSERT is seen).
Synthetic names only.
"""
import contextlib

import pytest

import calendar_service as cal
from intent_router import Intent, execute_intent

pytestmark = pytest.mark.ci_safe

ASK = "What should I call it?"
BARE = ["Friday", "No, Friday", "on Friday", "next Friday", "this friday.", "Tomorrow", "um, Friday", "Fridays", "", "   "]
REAL = ["no, on", "No", "On", "This", "The", "?", "--", "Friday Night", "Friday at 3", "Friday at 3 p.m.", "12/25/2026", "2026-12-25", "March 5", "May Day", "Good Friday", "One on One", "🎂", "🏊", "Friday 🎂", "dentist Friday", "Friday dinner with Sam", "School assembly", "Day off", "Piano lesson", "3 p.m.", "noon"]


class _Cursor:
    async def fetchone(self):
        return None


class _Store:
    """A synthetic event store: every statement kept, so a test counts the event rows that were written."""

    def __init__(self):
        self.calls = []

    async def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        return _Cursor()

    async def commit(self):
        return None

    def rows(self):
        return [c for c in self.calls if "INSERT INTO events" in c[0]]


@pytest.fixture
def store(monkeypatch):
    db = _Store()

    @contextlib.asynccontextmanager
    async def ctx():
        yield db

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr("database.get_db_ctx", ctx)
    monkeypatch.setattr("intent_router._notify_ui_channel", noop)
    monkeypatch.delenv("ZOE_OS_CALENDAR", raising=False)
    return db


@pytest.mark.parametrize("title", BARE)
def test_bare_titles_are_bare(title):
    assert cal.is_bare_title(title)


@pytest.mark.parametrize("title", REAL)
def test_real_titles_are_not_bare(title):
    assert not cal.is_bare_title(title)


# 1. The expert's slot fill (the path that wrote "Friday"), a first turn.
@pytest.mark.asyncio
@pytest.mark.parametrize("title", BARE)
async def test_a_bare_day_writes_nothing_and_asks_for_a_name(store, title):
    reply = await execute_intent(Intent("calendar_create", {"title": title, "date": "friday"}), "member-ova")
    assert reply == ASK
    assert store.rows() == []


# The guard reads ONLY the title. It does not look at the follow-up window (#2813's re-ask is a separate hook), so there is no
# "after the window" arm: a bare title is refused the same on a first turn and long after a calendar answer.


# 2. Titled events still create exactly one row.
@pytest.mark.asyncio
@pytest.mark.parametrize("title", REAL)
async def test_a_titled_event_still_creates_one_row(store, title):
    reply = await execute_intent(Intent("calendar_create", {"title": title, "date": "2099-07-10", "time": "14:30"}), "member-ova")
    assert reply.startswith(f"Added {title} to your calendar")
    assert len(store.rows()) == 1


# 3. The brain tool (add_calendar_event) dispatches calendar_create with {title, date?, time?}: an empty or day-only title is refused.
@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [{"title": ""}, {"title": "Friday"}, {"title": "friday", "date": "friday", "time": "3pm"}, {"date": "friday"}])
async def test_the_brain_tool_path_refuses_an_empty_or_day_only_title(store, slots):
    reply = await execute_intent(Intent("calendar_create", dict(slots)), "member-ova")
    assert reply == ASK
    assert store.rows() == []


# The writers every other path uses refuse it too (the narrowest shared point).
@pytest.mark.asyncio
async def test_create_event_record_refuses_a_bare_title_and_writes_nothing():
    db = _Store()
    with pytest.raises(cal.BareTitle) as exc:
        await cal.create_event_record(db, user_id="member-ova", title="No, Friday", start_date="2099-07-10")
    assert exc.value.line() == ASK
    assert db.calls == []


@pytest.mark.asyncio
async def test_create_event_record_still_writes_a_titled_event():
    db = _Store()
    rec = await cal.create_event_record(db, user_id="member-ova", title="Friday dinner with Sam", start_date="2099-07-10")
    assert rec["title"] == "Friday dinner with Sam" and len(db.rows()) == 1


ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//synthetic//EN
BEGIN:VEVENT
UID:synthetic-friday-1
DTSTAMP:20991201T000000Z
DTSTART;VALUE=DATE:20991210
SUMMARY:Friday
END:VEVENT
END:VCALENDAR
"""


@pytest.mark.asyncio
async def test_the_real_ics_import_keeps_an_outside_calendars_own_titles():
    pytest.importorskip("icalendar")      # the parser's own dependency (not on every box); the store test below needs none
    import calendar_ical

    db = _Store()
    parsed = calendar_ical.parse_ics(ICS)
    assert parsed[0]["event"]["title"] == "Friday"
    ids = await calendar_ical.store_parsed(db, parsed, user_id="member-ova")
    assert len(ids) == 1 and len(db.rows()) == 1


@pytest.mark.asyncio
async def test_the_import_store_keeps_a_parsed_event_titled_with_a_day():
    import calendar_ical

    db = _Store()
    parsed = [{"event": {"title": "Friday", "start_date": "2099-12-10", "all_day": 1, "visibility": "family",
                         "external_uid": "synthetic-friday-1"}, "attendees": [], "alarms": []}]
    ids = await calendar_ical.store_parsed(db, parsed, user_id="member-ova")
    assert len(ids) == 1 and len(db.rows()) == 1


@pytest.mark.asyncio
async def test_the_day_review_says_the_ask_and_writes_nothing(monkeypatch):
    import db_compat
    import omi_review_apply as apply

    db = _Store()

    @contextlib.asynccontextmanager
    async def compat():
        yield db

    monkeypatch.setattr(db_compat, "get_compat_db", compat)
    cand = {"id": "c1", "day_local": "2099-07-10", "recording_ids": [], "payload": {"title": "Friday", "date": "2099-07-10"}}
    with pytest.raises(apply.ApplyError) as exc:
        await apply.write_calendar_event("member-ova", cand, "test")
    assert exc.value.code == ASK and exc.value.status == 422
    assert db.rows() == []
    cand["payload"]["title"] = "Team standup"
    assert (await apply.write_calendar_event("member-ova", cand, "test")).startswith("events:")
    assert len(db.rows()) == 1


@pytest.mark.asyncio
async def test_the_spoken_and_suggested_writers_refuse_a_bare_title():
    db = _Store()
    with pytest.raises(cal.BareTitle):
        await cal.spoken_create_event_record(db, event_id="e1", user_id="member-ova", title="on Friday", start_date="2099-07-10",
                                             start_time=None, end_date="2099-07-10", end_time=None, all_day=1)
    with pytest.raises(cal.BareTitle):
        await cal.suggested_create_event_record(db, event_id="e2", user_id="member-ova", title="Friday", start_date="2099-07-10")
    assert db.calls == []


@pytest.mark.asyncio
async def test_the_mcp_tool_refuses_a_bare_title(monkeypatch):
    import mcp_server

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(mcp_server, "_notify_ui", noop)
    db = _Store()
    out = await mcp_server._execute_tool(db, "calendar_create_event", {"title": "Friday", "start_date": "2099-07-10"},
                                         actor_context={"user_id": "member-ova"})
    assert out.get("status") == "refused" and ASK in out["error"]
    assert db.rows() == []


def _accept(monkeypatch, slots_json, boom=None):
    """Accept one synthetic suggestion through the real ``execute_suggestion`` on a fake connection."""
    import pending_suggestions as ps

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Conn(_Store):
        def transaction(self):
            return _Tx()

        async def execute(self, sql, *params):      # asyncpg style: positional parameters
            self.calls.append((sql, params))

        async def fetchrow(self, *a):
            return {"action_type": "calendar_create", "pre_filled_slots": slots_json}

    conn = _Conn()

    @contextlib.asynccontextmanager
    async def bounded(_pool):
        yield conn

    monkeypatch.setattr(ps, "bounded_conn", bounded)
    monkeypatch.setattr(ps, "get_pool", lambda: object())
    if boom is not None:
        async def raising(*_a, **_k):
            raise boom

        monkeypatch.setattr(ps, "_execute_action", raising)
    return ps, conn


# A suggestion accepted with a bare OR EMPTY title says the ask (not str(exc)) and writes nothing: no default name is invented.
@pytest.mark.asyncio
@pytest.mark.parametrize("slots", ['{"title": "Friday", "start_date": "2099-07-10"}', '{"title": "", "start_date": "2099-07-10"}',
                                   '{"start_date": "2099-07-10"}', '{"title": "  ", "description": "", "start_date": "2099-07-10"}'])
async def test_accepting_a_bare_or_empty_title_suggestion_says_what_to_call_it(monkeypatch, slots):
    ps, conn = _accept(monkeypatch, slots)
    out = await ps.execute_suggestion("s1", "member-ova")
    assert out == {"ok": False, "error": ASK}
    assert conn.rows() == []


@pytest.mark.asyncio
async def test_a_titled_suggestion_still_creates_one_row(monkeypatch):
    ps, conn = _accept(monkeypatch, '{"title": "Dentist", "start_date": "2099-07-10"}')
    out = await ps.execute_suggestion("s1", "member-ova")
    assert out["ok"] is True and len(conn.rows()) == 1


# Every OTHER calendar refusal answers exactly as on main: {"ok": False, "error": str(exc)} (the closed code), not a new sentence.
@pytest.mark.asyncio
async def test_another_calendar_refusal_keeps_mains_response(monkeypatch):
    ps, _conn = _accept(monkeypatch, "{}", boom=cal.EventRefused("not_owner"))
    out = await ps.execute_suggestion("s1", "member-ova")
    assert out == {"ok": False, "error": "not_owner"}


# A lexicon that will not load must not turn the guard off: the built-in English weekdays stay.
def test_a_failing_lexicon_loader_keeps_the_builtin_weekdays(monkeypatch, caplog):
    import lexicons

    def boom(*_a, **_k):
        raise OSError("synthetic: lexicon unreadable")

    monkeypatch.setattr(lexicons, "available", boom)
    with caplog.at_level("WARNING"):
        words = cal._load_weekday_words()
    assert {"friday", "monday", "sunday"} <= words
    assert sum("weekday lexicon unavailable" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setattr(cal, "_WEEKDAY_WORDS", words)
    assert cal.is_bare_title("No, Friday") and not cal.is_bare_title("Friday Night")


# The check never reads a file: the words are read once at import (a cold cache would block the event loop in a write).
def test_the_bare_title_check_does_no_file_io(monkeypatch):
    import builtins

    import lexicons

    opened = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda *a, **k: (opened.append(a), real_open(*a, **k))[1])
    monkeypatch.setattr(lexicons, "load", lambda *a, **k: opened.append("load") or {})
    monkeypatch.setattr(lexicons, "available", lambda *a, **k: opened.append("available") or ())
    assert cal.is_bare_title("next Friday") and not cal.is_bare_title("next Friday at 3") and not cal.is_bare_title("dentist Friday")
    assert opened == []
