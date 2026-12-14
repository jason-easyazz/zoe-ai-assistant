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


class Recording:
    """Wraps an aiosqlite connection; ``execute`` logs ``(sql, params)`` and passes through."""

    def __init__(self, db):
        self.db, self.log = db, []

    def execute(self, sql, params=()):
        self.log.append((" ".join(str(sql).split()), tuple(params)))
        return self.db.execute(sql, params)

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


@pytest.fixture
def loaded(tmp_path, monkeypatch):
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
            return await facts.load(rec, AVA, NOW), rec.log

    return asyncio.run(go())


def test_another_members_contacts_are_filtered_in_the_sql_and_never_read(loaded):
    f, log = loaded
    sqls = [(s, p) for s, p in log if "FROM people" in s or "person_important_dates" in s]
    assert len(sqls) == 2 and all("user_id = ?" in s and AVA in p and BEN not in p for s, p in sqls)
    assert [b.name for b in f.birthdays] == ["Noa Example"]
    assert not any(w in json.dumps([b.__dict__ for b in f.birthdays]) for w in SECRET)


def test_another_members_busy_block_is_read_by_a_timing_only_query(loaded):
    f, log = loaded
    busy = [(s, p) for s, p in log if "FROM events" in s and "visibility = 'busy'" in s]
    assert len(busy) == 1 and AVA in busy[0][1]
    cols = busy[0][0].split(" FROM ")[0].lower()
    assert not any(w in cols for w in ("title", "location", "description", "category", "*"))
    # and no other events statement can return another member's whole row
    others = [s for s, _ in log if "FROM events" in s and "visibility = 'busy'" not in s]
    assert others and all("'busy'" not in s for s in others)
    theirs = [e for e in f.events if e.owner == BEN]
    assert [(e.start, e.end) for e in theirs] == [("14:00", "15:00")]
    assert all(e.title == "" and e.place == "" for e in theirs)
    assert not any(w in repr(f) for w in SECRET)


def test_the_requesters_own_events_keep_the_full_read(loaded):
    f, _ = loaded
    mine = [e for e in f.events if e.owner == AVA]
    assert [(e.title, e.place) for e in mine] == [("Dentist", "12 Example Street")]
