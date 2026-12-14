"""The engine's reader asks the database ONLY for what the requester may see: another member's contacts, titles and places are
never read, not read-then-clamped. A recording wrapper over a real sqlite file logs every statement; the data holds a second
member's rows, so a missing owner predicate shows up as their words in the result."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

import anticipation as ant
import anticipation_facts as facts

pytestmark = pytest.mark.ci_safe

TZ = ZoneInfo("Australia/Perth")
NOW = datetime(2026, 11, 9, 3, 0, tzinfo=TZ)
AVA, BEN = "ava", "ben"
SECRET = ("Zebracorn", "Quillfen", "Mulberry")


class _Cur:
    """The cursor ``execute`` returns, awaitable and an async context manager like aiosqlite's, noting what ``fetchall`` hands back."""

    def __init__(self, inner, entry):
        self.inner, self.entry, self.cur = inner, entry, None

    def __await__(self):
        async def go():
            self.cur = await self.inner
            return self
        return go().__await__()

    async def __aenter__(self):
        self.cur = await self.inner.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.inner.__aexit__(*exc)

    async def fetchall(self):
        rows = await self.cur.fetchall()
        self.entry["rows"] = [dict(r) if hasattr(r, "keys") else r for r in rows]
        return rows


class Recording:
    """Wraps an aiosqlite connection; ``execute`` logs ``(sql, params)`` (and, once fetched, the rows returned) and passes through."""

    def __init__(self, db):
        self.db, self.log, self.queries = db, [], []

    def execute(self, sql, params=()):
        entry = {"sql": " ".join(str(sql).split()), "params": tuple(params), "rows": []}
        self.queries.append(entry)
        self.log.append((entry["sql"], entry["params"]))
        return _Cur(self.db.execute(sql, params), entry)

    async def commit(self):
        await self.db.commit()


async def _seed(db):
    for sql in (
        "CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT)",
        "CREATE TABLE events (id TEXT PRIMARY KEY, user_id TEXT, title TEXT, description TEXT, start_date TEXT, start_time TEXT,"
        " end_date TEXT, end_time TEXT, location TEXT, category TEXT, all_day INTEGER DEFAULT 0, visibility TEXT DEFAULT 'family',"
        " recurring TEXT, rrule TEXT, rdates TEXT, exdates TEXT, recurrence_id TEXT, series_id TEXT, status TEXT, source TEXT,"
        " read_only INTEGER, calendar_id TEXT, timezone TEXT, end_timezone TEXT, deleted INTEGER DEFAULT 0)",
        "CREATE TABLE people (id TEXT PRIMARY KEY, name TEXT, user_id TEXT, circle TEXT, birthday TEXT, deleted INTEGER DEFAULT 0)",
        "CREATE TABLE person_important_dates (person_id TEXT, date_type TEXT, month INTEGER, day INTEGER, reminder_days_before INTEGER)",
    ):
        await db.execute(sql)
    for uid in (AVA, BEN):
        await db.execute("INSERT INTO users VALUES (?, ?, 'member')", (uid, uid.capitalize()))
    ev = "INSERT INTO events (id, user_id, title, description, start_date, start_time, end_time, location, visibility) VALUES (?,?,?,?,?,?,?,?,?)"
    await db.execute(ev, ("mine", AVA, "Dentist", "", "2026-11-09", "10:00", "11:00", "12 Example Street", "family"))
    await db.execute(ev, ("his-busy", BEN, "Zebracorn specialist", "Quillfen notes", "2026-11-09", "14:00", "15:00", "Mulberry Clinic", "busy"))
    await db.execute(ev, ("his-private", BEN, "Quillfen private", "", "2026-11-09", "16:00", "17:00", "Mulberry Clinic", "personal"))
    await db.execute("INSERT INTO people VALUES ('p-ava', 'Noa Example', ?, '', '1990-11-12', 0)", (AVA,))
    await db.execute("INSERT INTO people VALUES ('p-ben', 'Mulberry Person', ?, '', '1991-11-12', 0)", (BEN,))
    await db.execute("INSERT INTO people VALUES ('p-ben2', 'Quillfen Person', ?, '', '', 0)", (BEN,))
    await db.execute("INSERT INTO person_important_dates VALUES ('p-ben2', 'birthday', 11, 13, 7)")
    await db.commit()


def _load(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    monkeypatch.setattr(ant, "is_member", lambda uid: True)

    async def adult(uid, db=None):
        return True

    monkeypatch.setattr(ant, "_is_adult", adult)

    async def go():
        async with aiosqlite.connect(str(tmp_path / "f.db")) as db:
            db.row_factory = aiosqlite.Row
            await _seed(db)
            rec = Recording(db)
            return await facts.load(rec, AVA, NOW), rec

    return asyncio.run(go())


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    return _load(tmp_path, monkeypatch)


SENSITIVE = ("title", "location", "description", "category")


def _selected(sql: str) -> str:
    return sql.split(" FROM ")[0].lower()


def _assert_other_members_events_come_timing_only(rec) -> None:
    """The real property. Every events query is recorded with the rows it returned. Any query that handed Python another member's
    NON-family event (their busy block / personal event) must select no title, location, description or category and no ``*``;
    and the requester's own events must still have come from a query that reads them whole."""
    events = [q for q in rec.queries if "FROM events" in q["sql"]]
    assert events, "no events query was recorded"
    for q in events:
        cols = _selected(q["sql"])
        others = [r for r in q["rows"] if r.get("user_id") != AVA and r.get("visibility") != "family"]
        if others:                                       # another member's private-ish rows reached Python through this query
            assert "*" not in cols and not any(w in cols for w in SENSITIVE), f"another member's event read whole: {cols}"
            assert not any(k in SENSITIVE for r in others for k in r)
    own_whole = [q for q in events if any(r.get("user_id") == AVA and r.get("title") == "Dentist" for r in q["rows"])]
    assert own_whole, "the requester's own events must keep the full read"


def test_another_members_contacts_are_filtered_in_the_sql_and_never_read(loaded):
    f, rec = loaded
    log = rec.log
    sqls = [(s, p) for s, p in log if "FROM people" in s or "person_important_dates" in s]
    assert len(sqls) == 2 and all("user_id = ?" in s and AVA in p and BEN not in p for s, p in sqls)
    assert [b.name for b in f.birthdays] == ["Noa Example"]
    assert not any(w in json.dumps([b.__dict__ for b in f.birthdays]) for w in SECRET)


def test_another_members_events_are_read_timing_only(loaded):
    f, rec = loaded
    _assert_other_members_events_come_timing_only(rec)
    busy = [q for q in rec.queries if "FROM events" in q["sql"] and "visibility = 'busy'" in q["sql"]]
    assert len(busy) == 1 and AVA in busy[0]["params"] and [r["user_id"] for r in busy[0]["rows"]] == [BEN]   # it did read his block
    theirs = [e for e in f.events if e.owner == BEN]
    assert [(e.start, e.end) for e in theirs] == [("14:00", "15:00")]
    assert all(e.title == "" and e.place == "" for e in theirs)
    assert not any(w in repr(f) for w in SECRET)


def test_control_the_full_row_reader_for_another_member_fails_the_property(tmp_path, monkeypatch):
    """The old way (include_busy, one ``SELECT *``) read his whole busy event; the property above must catch it."""
    import calendar_read

    real = calendar_read.events_in_window

    async def old_way(db, user_id, start, end, **kw):
        if kw.pop("busy_only", False):
            return []
        return await real(db, user_id, start, end, include_busy=True, **kw)

    monkeypatch.setattr(calendar_read, "events_in_window", old_way)
    _, rec = _load(tmp_path, monkeypatch)
    with pytest.raises(AssertionError):
        _assert_other_members_events_come_timing_only(rec)


def test_the_requesters_own_events_keep_the_full_read(loaded):
    f, _ = loaded
    mine = [e for e in f.events if e.owner == AVA]
    assert [(e.title, e.place) for e in mine] == [("Dentist", "12 Example Street")]
