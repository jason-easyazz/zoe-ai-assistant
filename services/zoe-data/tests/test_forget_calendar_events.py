"""An ENTITY forget ("forget about X") reaches the calendar: the name is redacted from the member's events, the appointment stays.

The cascade's ``calendar_events`` step (``calendar_forget.redact_entity``) uses the cascade's own matcher (``_name_re`` ->
``memory_forgotten.name_pattern``; ``LedgerPattern`` on a retry) over the forgetting member's OWN events, like the attendee step:

  * a matching event loses the name from its title, location, description and metadata strings (``[forgotten]``, the chat-title
    marker); a title of nothing else becomes "Event"; date, time, owner and visibility stay; a soft-deleted event is redacted too;
  * a non-matching event, and another member's event, are byte-identical afterwards;
  * a word that only CONTAINS the name is not redacted, exactly as the cascade's matcher leaves it in an open loop;
  * a step that fails is left pending in the forget ledger and ``retry_pending`` finishes it later, without the name.

The member erase half (every event of a forgotten member goes, calendar-less ones included) is pinned in
``test_feed_plumbing_stage0.py``. Names are invented. Everything runs on an in-memory SQLite database.

Negative controls (run by hand, then restored): drop the ``calendar_events`` step call from ``memory_forget_cascade._run`` ->
``test_entity_forget_redacts_the_name_and_keeps_the_appointment`` fails; make ``_name_re`` a bare substring regex ->
``test_a_word_that_only_contains_the_name_is_not_redacted`` fails; drop ``calendar_events`` from ``ALL_LABELS`` ->
``test_a_failed_redaction_is_left_pending_and_the_retry_finishes_it`` fails.
"""
from __future__ import annotations

import json

import pytest

import memory_forget_cascade as cascade
import memory_forgotten
from forgotten_support import USER, OTHER, ledger_env, open_forgotten_db  # noqa: F401 - ledger_env is an autouse fixture
from test_forget_cascade_fail_loud import _FlakyDb

pytestmark = pytest.mark.ci_safe

NAME = "Quillon Marsh"

_EVENTS_DDL = """
CREATE TABLE events (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, start_date TEXT NOT NULL, start_time TEXT,
    end_time TEXT, location TEXT, description TEXT, url TEXT, conference_url TEXT, metadata TEXT,
    visibility TEXT NOT NULL DEFAULT 'family', deleted INTEGER DEFAULT 0, calendar_id TEXT, source TEXT NOT NULL DEFAULT 'local',
    external_uid TEXT, read_only INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT 'seed');
CREATE TABLE event_attendees (id TEXT PRIMARY KEY, event_id TEXT NOT NULL, user_id TEXT NOT NULL, person_id TEXT,
    person_link_source TEXT, display_name TEXT, email TEXT, updated_at TEXT);
CREATE TABLE event_alarms (id TEXT PRIMARY KEY, event_id TEXT NOT NULL, user_id TEXT NOT NULL, trigger_offset INTEGER);
"""


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(cascade, "RETRY_DELAY_S", 0)


async def _db():
    db = await open_forgotten_db()
    await db.executescript(_EVENTS_DDL)
    rows = [
        # id, owner, title, date, start, end, location, description, metadata, visibility, deleted, source, external_uid
        ("ev-dinner", USER, f"Dinner with {NAME}", "2026-12-20", "18:30", "20:00", f"{NAME}'s place",
         "Bring Quillon-Marsh the book", json.dumps({"description": f"Ask {NAME} about the boat", "k": 1}), "personal", 0,
         "local", None),
        ("ev-bare", USER, NAME, "2026-12-21", "09:00", None, None, None, None, "family", 0, "local", None),
        ("ev-gone", USER, f"Call {NAME}", "2026-12-22", None, None, None, None, None, "family", 1, "local", None),
        ("ev-synced", USER, f"{NAME} visit", "2026-12-23", "10:00", None, None, None, None, "family", 0, "ics", "uid-1@example.org"),
        ("ev-other", USER, "Dentist", "2026-12-24", "11:00", None, "Zorbleton Clinic", "Check-up", '{"k": 2}', "family", 0,
         "local", None),
        ("ev-substring", USER, "Quillon Marshland walk", "2026-12-25", None, None, "Marshfield", "Quillons and marshes", None,
         "family", 0, "local", None),
        ("ev-not-mine", OTHER, f"Lunch with {NAME}", "2026-12-26", "12:00", None, None, None, None, "family", 0, "local", None),
    ]
    for r in rows:
        await db.execute(
            "INSERT INTO events (id, user_id, title, start_date, start_time, end_time, location, description, metadata, visibility, "
            "deleted, source, external_uid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    await db.execute("INSERT INTO event_alarms (id, event_id, user_id, trigger_offset) VALUES ('al-1', 'ev-dinner', ?, -900)", (USER,))
    await db.commit()
    return db


async def _row(db, event_id: str) -> dict:
    cur = await db.execute("SELECT * FROM events WHERE id = ?", (event_id,))
    row = await cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row))


@pytest.mark.asyncio
async def test_entity_forget_redacts_the_name_and_keeps_the_appointment():
    db = await _db()
    try:
        before = {e: await _row(db, e) for e in ("ev-dinner", "ev-bare", "ev-gone", "ev-synced", "ev-other", "ev-not-mine")}
        res = await cascade.cascade_forget(USER, NAME, db=db)
        assert "calendar_events" not in res.failed and res.events == 4

        dinner = await _row(db, "ev-dinner")
        assert dinner["title"] == "Dinner with [forgotten]"
        assert dinner["location"] == "[forgotten]'s place"
        assert dinner["description"] == "Bring [forgotten] the book"                         # separator-blind, like the cascade
        assert json.loads(dinner["metadata"]) == {"description": "Ask [forgotten] about the boat", "k": 1}
        for col in ("user_id", "start_date", "start_time", "end_time", "visibility", "deleted", "source", "updated_at"):
            assert dinner[col] == before["ev-dinner"][col], col
        assert [tuple(r) for r in await (await db.execute("SELECT id FROM event_alarms")).fetchall()] == [("al-1",)]   # alarms stay

        assert (await _row(db, "ev-bare"))["title"] == "Event"                               # nothing else was in the title
        gone = await _row(db, "ev-gone")
        assert gone["title"] == "Call [forgotten]" and gone["deleted"] == 1                  # soft-deleted: still redacted
        synced = await _row(db, "ev-synced")
        assert synced["title"] == "[forgotten] visit" and synced["external_uid"] == "uid-1@example.org"

        assert await _row(db, "ev-other") == before["ev-other"]                              # byte-identical, updated_at too
        assert await _row(db, "ev-not-mine") == before["ev-not-mine"]                        # another member's event: their forget
        everything = json.dumps([await _row(db, e) for e in ("ev-dinner", "ev-bare", "ev-gone", "ev-synced")])
        assert "quillon" not in everything.lower() and "marsh" not in everything.lower()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_name_escaped_inside_the_metadata_json_is_still_found():
    """The metadata is PARSED before it is searched: a name stored with a JSON escape (``Quill\\u006fn``) is invisible in the
    serialised text and plain in the value. Control: searching the serialised text first leaves it there and reports success."""
    import calendar_forget

    db = await _db()
    try:
        raw = '{"note": "Ask Quill\\u006fn Marsh about the boat", "n": 2}'
        assert NAME not in raw and json.loads(raw)["note"].startswith(f"Ask {NAME}")
        await db.execute("INSERT INTO events (id, user_id, title, start_date, metadata) VALUES ('ev-esc', ?, 'Plover', '2026-12-23', ?)",
                         (USER, raw))
        await db.commit()
        assert await calendar_forget.redact_entity(db, USER, cascade._name_re(NAME)) >= 1
        row = await _row(db, "ev-esc")
        assert json.loads(row["metadata"]) == {"note": "Ask [forgotten] about the boat", "n": 2} and row["title"] == "Plover"
    finally:
        await db.close()


async def test_an_edit_made_during_the_redaction_is_never_overwritten():
    """Each row is written only if it still holds what was read. Someone edits the event between the step's read and its
    write (a new place; the name taken out of the title by hand): the stale write changes nothing, the row is read again, and
    only what still names X is redacted. The edit's place stands and its title is not put back. Control: an unconditional
    UPDATE writes the stale title and place over the edit."""
    import calendar_forget

    db = await _db()
    try:
        real, state = db.execute, {"done": False}

        class _Racing:
            def __getattr__(self, k):
                return getattr(db, k)

            async def execute(self, sql, params=()):
                if sql.startswith("UPDATE events SET") and "ev-dinner" in params and not state["done"]:
                    state["done"] = True
                    await real("UPDATE events SET title = 'Dinner out', location = 'The Zorb Rooms' WHERE id = 'ev-dinner'")
                return await real(sql, params)

        assert await calendar_forget.redact_entity(_Racing(), USER, cascade._name_re(NAME)) >= 1
        row = await _row(db, "ev-dinner")
        assert state["done"] and row["title"] == "Dinner out" and row["location"] == "The Zorb Rooms"
        assert row["description"] == "Bring [forgotten] the book"
        assert "quillon" not in json.dumps(row).lower()
    finally:
        await db.close()


async def test_an_event_that_gains_the_name_during_the_scan_is_caught_by_the_next_scan():
    """The step is done only when a fresh scan finds nothing left. While the first pass is writing, a new event naming X is
    created and an event already passed over is edited to name X: both are redacted by the following scan. Control: a single
    scan leaves both."""
    import calendar_forget

    db = await _db()
    try:
        real, state = db.execute, {"done": False}

        class _Late:
            def __getattr__(self, k):
                return getattr(db, k)

            async def execute(self, sql, params=()):
                if sql.startswith("UPDATE events SET") and not state["done"]:
                    state["done"] = True
                    await real("INSERT INTO events (id, user_id, title, start_date) VALUES ('ev-late', ?, ?, '2026-12-24')",
                               (USER, f"Lunch with {NAME}"))
                    await real("UPDATE events SET location = ? WHERE id = 'ev-other'", (f"{NAME}'s shed",))
                return await real(sql, params)

        await calendar_forget.redact_entity(_Late(), USER, cascade._name_re(NAME))
        assert state["done"]
        assert (await _row(db, "ev-late"))["title"] == "Lunch with [forgotten]"
        assert (await _row(db, "ev-other"))["location"] == "[forgotten]'s shed"
    finally:
        await db.close()


async def test_a_name_that_keeps_coming_back_fails_the_step():
    import calendar_forget

    db = await _db()
    try:
        real, n = db.execute, {"i": 0}

        class _Flood:
            def __getattr__(self, k):
                return getattr(db, k)

            async def execute(self, sql, params=()):
                if sql.startswith("UPDATE events SET"):
                    n["i"] += 1
                    await real("INSERT INTO events (id, user_id, title, start_date) VALUES (?, ?, ?, '2026-12-25')",
                               (f"ev-flood-{n['i']}", USER, f"Again {NAME}"))
                return await real(sql, params)

        with pytest.raises(RuntimeError):
            await calendar_forget.redact_entity(_Flood(), USER, cascade._name_re(NAME))      # left pending by the cascade
    finally:
        await db.close()


async def test_a_row_that_keeps_changing_fails_the_step_instead_of_overwriting():
    import calendar_forget

    db = await _db()
    try:
        real, n = db.execute, {"i": 0}

        class _Churning:
            def __getattr__(self, k):
                return getattr(db, k)

            async def execute(self, sql, params=()):
                if sql.startswith("UPDATE events SET") and "ev-dinner" in params:
                    n["i"] += 1
                    await real("UPDATE events SET location = ? WHERE id = 'ev-dinner'", (f"{NAME} hall {n['i']}",))
                return await real(sql, params)

        with pytest.raises(RuntimeError):
            await calendar_forget.redact_entity(_Churning(), USER, cascade._name_re(NAME))
        assert (await _row(db, "ev-dinner"))["location"].startswith(NAME)      # never overwritten with stale words
    finally:
        await db.close()


async def test_a_word_that_only_contains_the_name_is_not_redacted():
    db = await _db()
    try:
        await db.execute("INSERT INTO open_loops (user_id, loop_text) VALUES (?, 'Book the Quillon Marshland walk')", (USER,))
        await db.commit()
        before = await _row(db, "ev-substring")
        res = await cascade.cascade_forget(USER, NAME, db=db)
        assert not res.failed
        assert await _row(db, "ev-substring") == before
        # the same text in another store the cascade reads is left alone by the same matcher (the loop stays open)
        cur = await db.execute("SELECT resolved FROM open_loops WHERE loop_text LIKE '%Marshland%'")
        assert [bool(r[0]) for r in await cur.fetchall()] == [False]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_failed_redaction_is_left_pending_and_the_retry_finishes_it(monkeypatch, ledger_env):
    db = await _db()
    try:
        assert await memory_forgotten.add(USER, NAME, actor=USER)          # what memory_forget_entity does before the cascade
        res = await cascade.cascade_forget(USER, NAME, db=_FlakyDb(db, "conference_url"))
        assert res.failed == ["calendar_events"] and not res.complete
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == ["calendar_events"]
        assert (await _row(db, "ev-dinner"))["title"] == f"Dinner with {NAME}"              # still naming them

        def boom(_name):
            raise AssertionError("the retry used the name")

        monkeypatch.setattr(memory_forgotten, "name_pattern", boom)
        monkeypatch.setattr(cascade, "_name_re", boom)
        out = await cascade.retry_pending(USER, db=db)
        assert out is not None and not out.failed and out.events == 4
        assert (await _row(db, "ev-dinner"))["title"] == "Dinner with [forgotten]"
        assert (await _row(db, "ev-bare"))["title"] == "Event"
        assert (await _row(db, "ev-gone"))["title"] == "Call [forgotten]"
        assert (await _row(db, "ev-not-mine"))["title"] == f"Lunch with {NAME}"
        assert await memory_forgotten.pending_labels(USER, cascade.ALL_LABELS) == []         # the marker went with the work
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,title,expected", [
    ("forgotten", "Call forgotten about the fence", "Call [forgotten] about the fence"),   # the name is a word of the marker
    ("forgotten", "forgotten", "Event"),                                                    # ... and the whole title
    ("Event", "Event", "[forgotten]"),                                                      # the name is the fallback title
    ("Event", "Event with the neighbours", "[forgotten] with the neighbours"),
])
async def test_a_name_found_in_the_replacement_text_still_settles(name, title, expected):
    """The redaction never searches what it wrote: the marker already in a row is skipped, and a title that was nothing but the
    name falls back to "Event" unless "Event" IS the name, when the marker is the title. One run redacts; a second finds
    nothing. Control run: searching the stored text whole (``rx.sub`` on the row), every scan re-matches the marker or the
    fallback, and the step raises "the name kept appearing" for the first three cases (the fourth settles either way)."""
    import calendar_forget

    db = await _db()
    try:
        await db.execute(
            "INSERT INTO events (id, user_id, title, start_date, description, metadata, visibility, deleted, source) "
            "VALUES ('ev-self', ?, ?, '2026-12-27', ?, ?, 'personal', 0, 'local')",
            (USER, title, f"Ring {name} back", json.dumps({"note": f"about {name}"})))
        await db.commit()
        rx = cascade._name_re(name)
        assert await calendar_forget.redact_entity(db, USER, rx) == 1
        row = await _row(db, "ev-self")
        assert row["title"] == expected
        assert row["description"] == "Ring [forgotten] back" and json.loads(row["metadata"]) == {"note": "about [forgotten]"}
        assert await calendar_forget.redact_entity(db, USER, rx) == 0          # settled: nothing left to redact
        assert await _row(db, "ev-self") == row
    finally:
        await db.close()
