"""The calendar subscription engine (``calendar_feed.py``, Stage 1 core): fetch seam, parse, reconcile, guards, forget, disconnect.

Synthetic feeds only (every title, place, address and person below is invented), fixed dates, SQLite through the compat-DB shape
with migrations 0052 / 0078 / 0079 applied, the forget ledger on its in-memory backend (``ci_safe``). The tests that parse a feed
need the ``icalendar`` package (pinned in CI) and skip without it. One negative control per guard: clamp, mass-delete guard, forget
shield and the generation fence.
"""
from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib.util
import json
import logging
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

import account_secrets
import calendar_feed as feed
import calendar_forget
import calendar_read
import connected_accounts as ca
import db_compat
import member_identities as mi
import memory_forgotten
import user_erase_gate as erase_gate
from db_pool import _Cursor, _ExecResult
from test_feed_plumbing_stage0 import SVC, _migrate

pytestmark = pytest.mark.ci_safe
needs_ics = pytest.mark.skipif(importlib.util.find_spec("icalendar") is None, reason="icalendar is not installed")

NOW = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
SALT = "synthetic-ledger-salt-for-tests-only"


def run(coro):
    return asyncio.run(coro)


class _Db:
    """The compat connection's shape over sqlite3, rows addressable by index and by name (like the pooled rows)."""

    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._txn = 0

    def execute(self, sql, params=()):
        async def go():
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            if not self._txn:
                self.conn.commit()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(go())

    async def commit(self):
        if not self._txn:
            self.conn.commit()

    @contextlib.asynccontextmanager
    async def transaction(self):
        self._txn += 1
        try:
            yield self
        except BaseException:
            self._txn -= 1
            self.conn.rollback()
            raise
        self._txn -= 1
        if not self._txn:
            self.conn.commit()

    def rows(self, sql, params=()):
        return [tuple(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        return self.rows(sql, params)[0][0]


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "zoe.db")
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
        c.exec_driver_sql("""CREATE TABLE events (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
            start_date TEXT NOT NULL, start_time TEXT, end_date TEXT, end_time TEXT, duration INTEGER, category TEXT DEFAULT 'general',
            location TEXT, all_day INTEGER DEFAULT 0, recurring TEXT, metadata TEXT, visibility TEXT NOT NULL DEFAULT 'family',
            deleted INTEGER DEFAULT 0, created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')""")
        c.exec_driver_sql("""CREATE TABLE pending_suggestions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
            action_type TEXT NOT NULL, description TEXT NOT NULL, list_type TEXT, when_hint TEXT, amount_hint TEXT,
            offer_phrase TEXT NOT NULL, pre_filled_slots TEXT, created_at TEXT NOT NULL, turns_elapsed INTEGER NOT NULL DEFAULT 0,
            expire_after_turns INTEGER NOT NULL DEFAULT 2, resolved INTEGER NOT NULL DEFAULT 0)""")
    for mig in ("0052_calendar_data_model.py", "0078_connected_accounts.py", "0079_calendar_feed.py"):
        _migrate(engine, mig)
    d = _Db(path)

    @contextlib.asynccontextmanager
    async def fake():
        yield d
    monkeypatch.setattr(db_compat, "get_compat_db", fake)
    monkeypatch.setenv("ZOE_FORGET_LEDGER_SALT", SALT)
    monkeypatch.setenv("ZOE_TIMEZONE", "Australia/Perth")
    monkeypatch.delenv("ZOE_CALENDAR_FEED_MAX_BYTES", raising=False)
    monkeypatch.setattr(account_secrets, "remove", lambda _aid: asyncio.sleep(0, 0))
    memory_forgotten.set_backend(memory_forgotten.MemoryBackend())
    erase_gate.reset()
    yield d
    memory_forgotten.set_backend(None)
    erase_gate.reset()


# -- synthetic feeds --------------------------------------------------------------------------------------------------------------

def vevent(uid, summary, start="20261210T010000Z", end="20261210T020000Z", *, seq=0, cls=None, rrule=None, exdate=None,
           rid=None, location=None, attendees=(), description=None, alarm=False):
    lines = ["BEGIN:VEVENT"]
    if uid:
        lines.append(f"UID:{uid}")
    lines += ["DTSTAMP:20261130T000000Z", f"DTSTART:{start}", f"DTEND:{end}", f"SUMMARY:{summary}", f"SEQUENCE:{seq}"]
    if cls:
        lines.append(f"CLASS:{cls}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    if exdate:
        lines.append(f"EXDATE:{exdate}")
    if rid:
        lines.append(f"RECURRENCE-ID:{rid}")
    if location:
        lines.append(f"LOCATION:{location}")
    if description:
        lines.append(f"DESCRIPTION:{description}")
    for name, email in attendees:
        lines.append(f"ATTENDEE;CN={name};PARTSTAT=ACCEPTED:mailto:{email}")
    if alarm:
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT30M", "DESCRIPTION:Reminder", "END:VALARM"]
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


def ics(*events):
    return ("\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Synthetic//Test//EN", *events, "END:VCALENDAR"]) + "\r\n").encode()


THREE = (vevent("u-1@example.test", "Club practice", attendees=[("Pat Example", "pat@example.org")], alarm=True),
         vevent("u-2@example.test", "School assembly", "20261211T010000Z", "20261211T020000Z"),
         vevent("u-3@example.test", "Market day", "20261212T010000Z", "20261212T020000Z"))


class Feed:
    """A fetcher: serves ``body`` with an ETag, answers 304 to a matching If-None-Match (unless ``honour_etag`` is off)."""

    def __init__(self, body=b"", status="ok", **kw):
        self.body, self.status, self.kw = body, status, kw
        self.calls = 0
        self.honour_etag = True
        self.before = None                    # an async hook run inside the fetch (the race tests)
        self.etags = []                       # the validator each request carried

    @property
    def etag(self):
        import hashlib
        return '"' + hashlib.sha256(self.body).hexdigest()[:16] + '"'

    async def __call__(self, req: feed.FetchRequest) -> feed.FetchResult:
        self.calls += 1
        self.etags.append(req.etag)
        if self.before:
            await self.before()
        if self.status != "ok":
            return feed.FetchResult(self.status, **self.kw)
        if self.honour_etag and req.etag and req.etag == self.etag:
            return feed.FetchResult("not_modified")
        return feed.FetchResult("ok", body=self.body, etag=self.etag, content_type=self.kw.get("content_type", "text/calendar"))


def account(user="ann", subject="feed-subject-1"):
    return run(ca.create(user, "subscription", "calendar", subject, label="Synthetic"))


def sync(acct, fetcher, mode="on"):
    return run(feed.sync_account(acct, fetcher, run_mode=mode, now=NOW))


def events(d, user="ann"):
    return {r[0]: r[1:] for r in d.rows("SELECT title, visibility, source, read_only, series_id FROM events WHERE user_id = ?",
                                        (user,))}


def offer(d, user, event_id, oid):
    d.conn.execute("INSERT INTO pending_suggestions (id, user_id, session_id, action_type, description, offer_phrase, "
                   "pre_filled_slots, created_at) VALUES (?, ?, 'anticipation', 'anticipation', 'x', 'x', ?, 'x')",
                   (oid, user, json.dumps({"event_id": event_id})))
    d.conn.commit()


def eid(d, title):
    return d.one("SELECT id FROM events WHERE title = ?", (title,))


# -- create / unchanged / change / delete -------------------------------------------------------------------------------------------

@needs_ics
def test_create_then_unchanged_by_304_and_by_same_body(db, monkeypatch):
    a = account()
    f = Feed(ics(*THREE))
    r = sync(a, f)
    assert (r.outcome, r.counts["created"], r.counts["seen"]) == ("ok", 3, 3)
    (cal_row,) = db.rows("SELECT id, source, default_visibility, writable, source_calendar_id FROM calendars")
    assert cal_row[1:] == ("subscription", "personal", 0, "feed")                  # a new feed calendar is PRIVATE and read-only
    assert {v[:3] for v in events(db).values()} == {("personal", "subscription", 1)}
    assert db.rows("SELECT DISTINCT account_generation FROM events") == [(1,)]
    assert db.one("SELECT COUNT(*) FROM events WHERE content_hash IS NULL") == 0
    assert db.one("SELECT COUNT(*) FROM event_attendees") == 1 and db.one("SELECT COUNT(*) FROM event_alarms") == 1

    import calendar_ical
    parses = []
    real = calendar_ical.parse_ics
    monkeypatch.setattr(calendar_ical, "parse_ics", lambda *a, **k: parses.append(1) or real(*a, **k))
    r = sync(a, f)                                                                  # 304
    assert (r.outcome, r.counts.get("unchanged"), parses) == ("ok", 3, [])
    f.honour_etag = False                                                          # the server ignores the validator
    r = sync(a, f)
    assert (r.outcome, r.counts.get("unchanged"), parses) == ("ok", 3, [])          # same sha256: parse skipped too
    assert db.rows("SELECT outcome, n_unchanged FROM sync_runs ORDER BY rowid")[-1] == ("ok", 3)
    assert db.one("SELECT last_success_at FROM calendars") is not None


@needs_ics
def test_sequence_and_title_changes_update_and_only_they_replace_attendees(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    att_before = db.one("SELECT id FROM event_attendees")
    seq1 = vevent("u-2@example.test", "School assembly", "20261211T010000Z", "20261211T020000Z", seq=1)
    f.body = ics(THREE[0], seq1, THREE[2])
    r = sync(a, f)
    assert (r.counts.get("updated"), r.counts.get("unchanged"), r.counts.get("created", 0)) == (1, 2, 0)
    assert db.one("SELECT id FROM event_attendees") == att_before                   # an unchanged event keeps its attendee rows
    f.body = ics(vevent("u-1@example.test", "Club practice moved", attendees=[("Pat Example", "pat@example.org")], alarm=True),
                 seq1, THREE[2])
    r = sync(a, f)
    assert r.counts.get("updated") == 1 and "Club practice moved" in events(db)
    assert db.one("SELECT id FROM event_attendees") != att_before                   # the updated one's were replaced
    assert db.one("SELECT COUNT(*) FROM events") == 3                               # idempotent: never a duplicate


@needs_ics
def test_a_removed_event_is_deleted_with_its_children_and_offers(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    gone = eid(db, "Club practice")
    offer(db, "ann", gone, "off-1")
    offer(db, "ann", eid(db, "Market day"), "off-2")
    f.body = ics(*THREE[1:])
    r = sync(a, f)
    assert (r.outcome, r.counts.get("deleted"), r.counts.get("unchanged")) == ("ok", 1, 2)
    assert "Club practice" not in events(db)
    assert db.one("SELECT COUNT(*) FROM event_attendees") == 0 and db.one("SELECT COUNT(*) FROM event_alarms") == 0
    assert db.rows("SELECT id FROM pending_suggestions") == [("off-2",)]


@needs_ics
def test_a_byte_identical_feed_is_re_read_on_a_new_day_so_the_window_rolls(db):
    far = (date(2026, 12, 1) + timedelta(days=401)).strftime("%Y%m%d")
    a = account()
    f = Feed(ics(*THREE, vevent("far@example.test", "Far ahead", f"{far}T010000Z", f"{far}T020000Z")))
    r = sync(a, f)
    assert (r.counts["created"], r.skipped) == (3, {"out_of_window": 1})          # day N: +401 d is past the horizon
    assert sync(a, f).counts.get("unchanged") == 3 and f.etags[-1] is not None    # same day: the validator goes, 304
    f.honour_etag = False
    assert "seen" not in sync(a, f).counts                                         # same day, same body: no parse
    f.honour_etag = True
    later = lambda days: run(feed.sync_account(a, f, run_mode="on", now=NOW + timedelta(days=days)))
    r = later(2)
    assert f.etags[-1] is None and r.counts.get("created") == 1 and "Far ahead" in events(db)   # a new day: no validator, re-read
    assert later(2).counts.get("unchanged") == 4 and f.etags[-1] is not None      # and that day skips again


def test_a_shadow_run_never_touches_the_account(db):
    a = account()
    row = lambda: db.rows("SELECT * FROM connected_accounts WHERE id = ?", (a,))
    before = row()
    for fetcher in ([Feed(ics(*THREE))] if importlib.util.find_spec("icalendar") else []) + [Feed(status="unauthorized")]:
        sync(a, fetcher, mode="shadow")
        assert row() == before                                                    # success and failure: byte-identical
    assert db.one("SELECT COUNT(*) FROM sync_runs WHERE outcome <> 'running'") >= 1
    sync(a, Feed(status="unauthorized"))                                           # control: an enforcing run updates it
    assert row() != before and db.one("SELECT status FROM connected_accounts") == "error"


FORGOTTEN = ("Dana Quillfeather", "dana.quillfeather@example.org")          # synthetic


def _with_people(uid, title, seq=0):
    return vevent(uid, title, seq=seq, attendees=[FORGOTTEN, ("Pat Example", "pat@example.org")])


def _forget(user, name):
    """The entity forget's two writes: the ledger entry, then the cascade's own calendar-attendee step (``_clear`` limited to that
    label, so the test never touches the cascade's FILE stores - the logs and records under the home directory)."""
    import memory_forget_cascade as mfc

    async def go():
        assert await memory_forgotten.add(user, name)
        res = mfc.CascadeResult()

        async def no_mutes():
            return 0
        async with db_compat.get_compat_db() as d:
            await mfc._clear(user, mfc._name_re(name), no_mutes, res, db=d, only=frozenset({"calendar_attendees"}))
        assert not res.failed
        return res
    return run(go())


def _people(d):
    return sorted((r[0] or "", r[1] or "") for r in d.rows("SELECT display_name, email FROM event_attendees"))


@needs_ics
def test_a_forgotten_attendee_never_comes_back_from_the_feed(db):
    a = account()
    f = Feed(ics(_with_people("p1@example.test", "Planning")))
    sync(a, f)
    assert _forget("ann", FORGOTTEN[0]).attendees == 1                             # the cascade scrubbed the row
    f.body = ics(_with_people("p1@example.test", "Planning", seq=1), _with_people("p2@example.test", "Review"))
    r = sync(a, f)
    assert (r.counts.get("updated"), r.counts.get("created")) == (1, 1)            # an update AND a fresh event
    people = _people(db)
    assert not any("quillfeather" in (n + e).lower() for n, e in people)
    assert people.count(("Pat Example", "pat@example.org")) == 2 and people.count(("", "")) == 2   # the others survive


@needs_ics
def test_forgotten_attendee_negative_control(db, monkeypatch):
    """Without the shield the provider's copy brings the scrubbed name straight back on the update."""
    monkeypatch.setattr(feed, "shield_attendees", lambda user_id, wanted, attendees: attendees)
    a = account()
    f = Feed(ics(_with_people("p1@example.test", "Planning")))
    sync(a, f)
    _forget("ann", FORGOTTEN[0])
    f.body = ics(_with_people("p1@example.test", "Planning", seq=1))
    sync(a, f)
    assert any("quillfeather" in (n + e).lower() for n, e in _people(db))


@needs_ics
def test_with_the_ledger_down_nothing_unshielded_is_written(db, monkeypatch):
    a = account()
    f = Feed(ics(_with_people("p1@example.test", "Planning")))
    sync(a, f)
    _forget("ann", FORGOTTEN[0])
    before = _people(db), db.one("SELECT COUNT(*) FROM events")

    class Down(memory_forgotten.MemoryBackend):
        async def active_hashes(self, user_id, now_iso):
            raise ConnectionError("synthetic outage")
    memory_forgotten.set_backend(Down())
    f.body = ics(_with_people("p1@example.test", "Planning", seq=1), _with_people("p2@example.test", "Review"))
    r = sync(a, f)
    assert (r.outcome, r.error_code) == ("error", "ledger_unavailable")
    assert (_people(db), db.one("SELECT COUNT(*) FROM events")) == before          # held: no update, no new event
    monkeypatch.delenv("ZOE_FORGET_LEDGER_SALT")
    f.calls = 0
    r = sync(a, f)
    assert (r.outcome, r.error_class, r.error_code, f.calls) == ("error", "config", "ledger_unavailable", 0)   # refused before the fetch


def _overlap(db, monkeypatch, entry):
    """Two syncs of ONE account, interleaved deterministically: the first is suspended right after it has read its stored rows, a
    second runs to its end against a CHANGED feed, then the first resumes with its older copy. Foreign keys are enforced."""
    db.conn.execute("CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY)")      # event_attendees.person_id's parent
    db.conn.execute("PRAGMA foreign_keys = ON")
    db.conn.execute("INSERT INTO users (id) VALUES ('ann')")
    db.conn.commit()
    a = account()
    v1 = ics(vevent("new@example.test", "Planning", attendees=[("Pat Example", "pat@example.org")], alarm=True))
    v2 = ics(vevent("new@example.test", "Planning (moved room)", seq=1, attendees=[("Pat Example", "pat@example.org")], alarm=True))
    real, paused, resume = feed._stored, asyncio.Event(), asyncio.Event()

    async def stored_then_wait(*args):
        rows = await real(*args)
        if not paused.is_set():
            paused.set()
            await resume.wait()
        return rows
    monkeypatch.setattr(feed, "_stored", stored_then_wait)

    async def scenario():
        db.conn.execute("INSERT INTO calendars (id, user_id, name, source, source_account_id, source_calendar_id, default_visibility, "
                        "writable, created_at, updated_at) VALUES ('cal-1', 'ann', 'Feed', 'subscription', ?, 'feed', 'personal', 0, "
                        "'x', 'x')", (a,))
        db.conn.commit()
        first = asyncio.ensure_future(entry(a, Feed(v1), run_mode="on", now=NOW))
        await paused.wait()
        second = await entry(a, Feed(v2), run_mode="on", now=NOW)
        resume.set()
        return second, await first
    return run(scenario())


@needs_ics
def test_two_overlapping_syncs_of_one_feed_cannot_interleave(db, monkeypatch):
    second, first = _overlap(db, monkeypatch, feed.sync_account)
    assert (second.outcome, second.detail) == ("skipped", "busy") and first.outcome == "ok"   # refused, not interleaved
    assert db.one("SELECT COUNT(*) FROM events") == 1 and not feed._syncing
    assert sync(account(), Feed(ics(*THREE))).outcome == "ok"                     # the guard is gone once the sync ended


@needs_ics
def test_with_the_guard_off_the_stored_id_still_keeps_children_consistent(db, monkeypatch):
    """Fix (a) on its own: the second sync creates the row; the first, resuming with an older copy, updates it and writes its
    children against the id the upsert returned. One row, its attendee and alarm intact, no foreign-key failure."""
    second, first = _overlap(db, monkeypatch, feed._sync_once)
    assert (second.counts.get("created"), first.counts.get("updated")) == (1, 1)
    (eid_,) = [r[0] for r in db.rows("SELECT id FROM events")]
    assert db.rows("SELECT event_id FROM event_attendees") == [(eid_,)] and db.rows("SELECT event_id FROM event_alarms") == [(eid_,)]
    assert db.rows("PRAGMA foreign_key_check") == []


@needs_ics
def test_overlap_negative_control(db, monkeypatch):
    """The old behaviour (children written against the locally proposed id) fails the batch with a foreign-key error."""
    real = ca.upsert_row

    async def proposed_id(db_, table, **kw):
        got, _stored_id = await real(db_, table, **kw)
        return got, kw["values"]["id"]
    monkeypatch.setattr(ca, "upsert_row", proposed_id)
    with pytest.raises(sqlite3.IntegrityError):
        _overlap(db, monkeypatch, feed._sync_once)


@needs_ics
def test_the_sync_guard_is_released_on_a_timeout_and_on_an_exception(db):
    a = account()

    async def hang(req):
        await asyncio.Event().wait()
    assert run(feed.sync_account(a, hang, run_mode="on", now=NOW, fetch_timeout_s=0.05)).detail == "fetch_timeout"
    with pytest.raises(TypeError):
        sync(a, lambda req: b"not a result")
    assert not feed._syncing and sync(a, Feed(ics(*THREE))).counts["created"] == 3


@needs_ics
def test_overrides_are_stored_rows_linked_to_their_master_and_exdate_holds(db):
    a = account()
    master = vevent("series@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY",
                    exdate="20261210T010000Z")
    moved = vevent("series@example.test", "Weekly swim (moved)", "20261218T030000Z", "20261218T040000Z",
                   rid="20261217T010000Z")
    f = Feed(ics(master))
    sync(a, f)
    f.body = ics(master, moved)
    r = sync(a, f)
    assert (r.counts.get("created"), r.counts.get("unchanged")) == (1, 1)
    mid = eid(db, "Weekly swim")
    assert events(db)["Weekly swim (moved)"][3] == mid                              # linked by series_id
    assert json.loads(db.one("SELECT exdates FROM events WHERE id = ?", (mid,))) == ["2026-12-10T01:00:00Z"]

    async def window():
        async with db_compat.get_compat_db() as d:
            return await calendar_read.events_in_window(d, "ann", "2026-12-01", "2026-12-31")
    occ = [(o["date"], o["title"]) for o in run(window())]
    assert ("2026-12-10", "Weekly swim") not in occ                                 # EXDATE
    assert ("2026-12-17", "Weekly swim") not in occ and ("2026-12-18", "Weekly swim (moved)") in occ   # the override replaces
    f.body = ics(master)
    r = sync(a, f)
    assert r.counts.get("deleted") == 1 and "Weekly swim (moved)" not in events(db)


@needs_ics
def test_no_uid_is_skipped_and_a_duplicate_keeps_the_highest_sequence(db):
    a = account()
    f = Feed(ics(vevent(None, "No identity"), vevent("dup@example.test", "Older", seq=1),
                 vevent("dup@example.test", "Newer", seq=2), vevent("dup@example.test", "Oldest", seq=0)))
    r = sync(a, f)
    assert r.counts["created"] == 1 and r.skipped == {"no_uid": 1, "duplicate": 2} and r.counts["skipped"] == 3
    assert set(events(db)) == {"Newer"}


@needs_ics
def test_window_prune_and_unsupported_rules_are_counted(db):
    a = account()
    old = vevent("old@example.test", "Long ago", "20200101T010000Z", "20200101T020000Z")
    odd = vevent("odd@example.test", "Odd yearly", "20260308T010000Z", "20260308T020000Z", rrule="FREQ=YEARLY;BYMONTH=3;BYDAY=2SU")
    f = Feed(ics(THREE[0], old, odd))
    r = sync(a, f)
    assert r.skipped == {"out_of_window": 1} and r.counts["rrule_unsupported"] == 1 and "Odd yearly" in events(db)
    assert db.rows("SELECT n_rrule_unsupported, n_skipped FROM sync_runs") == [(1, 1)]
    # two months on, the December event has left the window: it is pruned, not "deleted by the provider"
    f.body = ics(THREE[0], odd, vevent("feb@example.test", "February thing", "20270210T010000Z", "20270210T020000Z"))
    r = run(feed.sync_account(a, f, run_mode="on", now=datetime(2027, 2, 1, tzinfo=timezone.utc)))
    assert (r.counts.get("pruned"), r.counts.get("deleted"), r.counts.get("created")) == (1, 0, 1)
    assert set(events(db)) == {"Odd yearly", "February thing"}


@needs_ics
def test_an_event_moved_outside_the_window_is_pruned_not_kept_at_its_old_time(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    f.body = ics(vevent("u-1@example.test", "Club practice", "20280601T010000Z", "20280601T020000Z", seq=1), *THREE[1:])
    r = sync(a, f)                                                                 # the provider moved it past the +400 d horizon
    assert (r.counts.get("pruned"), r.counts.get("deleted"), r.skipped) == (1, 0, {"out_of_window": 1})
    assert "Club practice" not in events(db)

    async def window():
        async with db_compat.get_compat_db() as d:
            return await calendar_read.events_in_window(d, "ann", "2026-12-01", "2026-12-31")
    assert "Club practice" not in {o["title"] for o in run(window())}              # its stale December time is not served


@needs_ics
def test_moved_outside_the_window_negative_control(db, monkeypatch):
    """Without the hand-back of out-of-window items, a moved event counts as a provider DELETE (and toward the mass-delete guard)."""
    real = feed.plan
    monkeypatch.setattr(feed, "plan", lambda parsed, outside=None, **kw: real(parsed, **kw))
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    f.body = ics(vevent("u-1@example.test", "Club practice", "20280601T010000Z", "20280601T020000Z", seq=1), *THREE[1:])
    r = sync(a, f)
    assert (r.counts.get("deleted"), r.counts.get("pruned")) == (1, 0)


@needs_ics
def test_an_attendee_who_is_a_member_is_linked(db):
    run(mi.add("ben", "email", "Ben.Member@example.org"))
    a = account()
    sync(a, Feed(ics(vevent("m@example.test", "Planning", attendees=[("Ben", "ben.member@example.org"),
                                                                       ("Visitor", "visitor@example.org")]))))
    assert sorted(db.rows("SELECT email, member_user_id FROM event_attendees")) == [
        ("ben.member@example.org", "ben"), ("visitor@example.org", None)]


# -- the visibility clamp ---------------------------------------------------------------------------------------------------------

@needs_ics
def test_a_provider_never_widens_a_private_calendar(db, monkeypatch):
    a = account()
    f = Feed(ics(vevent("p@example.test", "Public by provider", cls="PUBLIC"), vevent("q@example.test", "Private", cls="PRIVATE"),
                 vevent("c@example.test", "Confidential", cls="CONFIDENTIAL")))
    sync(a, f)
    assert {t: v[0] for t, v in events(db).items()} == {"Public by provider": "personal", "Private": "personal",
                                                         "Confidential": "personal"}
    # the member shares the calendar with the house: PUBLIC widens to the calendar's policy, PRIVATE / CONFIDENTIAL never do
    db.conn.execute("UPDATE calendars SET default_visibility = 'family', sync_cursor = NULL")
    db.conn.commit()
    sync(a, f)
    assert {t: v[0] for t, v in events(db).items()} == {"Public by provider": "family", "Private": "personal", "Confidential": "busy"}
    assert feed.clamp_visibility("personal", "family") == "personal" and feed.clamp_visibility("weird", "family") == "personal"


@needs_ics
def test_clamp_negative_control(db, monkeypatch):
    """Without the clamp, parse_ics's CLASS:PUBLIC -> family reaches the household from a PRIVATE calendar."""
    monkeypatch.setattr(feed, "clamp_visibility", lambda policy, ev: ev)
    sync(account(), Feed(ics(vevent("p@example.test", "Public by provider", cls="PUBLIC"))))
    assert events(db)["Public by provider"][0] == "family"


@needs_ics
def test_another_member_and_the_panel_see_nothing(db):
    sync(account(), Feed(ics(*THREE, vevent("p@example.test", "Public by provider", cls="PUBLIC"))))

    async def window(user):
        async with db_compat.get_compat_db() as d:
            return await calendar_read.events_in_window(d, user, "2026-12-01", "2026-12-31", include_busy=True)
    assert len(run(window("ann"))) == 4
    assert run(window("ben")) == [] and run(window("__household__")) == []        # panel_principal.HOUSEHOLD_VIEWER


def test_subscription_is_a_read_only_provider_source():
    import calendar_service
    row = {"source": "subscription", "read_only": 0}
    assert "subscription" in calendar_service.SOURCES and not calendar_read.is_writable(row)
    assert calendar_read.refusal(row) == "That one comes from a subscribed calendar; change it there."


# -- the mass-delete guard --------------------------------------------------------------------------------------------------------

@needs_ics
def test_an_empty_feed_deletes_nothing_until_it_repeats(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    f.body = ics()
    r = sync(a, f)
    assert (r.outcome, r.error_class, r.error_code, r.counts.get("deleted", 0)) == ("partial", "provider", "suspect_empty", 0)
    assert db.one("SELECT COUNT(*) FROM events") == 3
    assert db.rows("SELECT last_error_code FROM connected_accounts") == [("suspect_empty",)]
    r = sync(a, f)                                                                  # the same empty body again: confirmed
    assert (r.outcome, r.counts.get("deleted")) == ("ok", 3) and db.one("SELECT COUNT(*) FROM events") == 0


@needs_ics
def test_a_recovered_feed_clears_the_pending_suspect_so_an_isolated_empty_body_is_held_again(db):
    """Review thread: A -> empty -> A (a 304 on A's validators) -> empty must NOT delete: the 304 says the provider is back on the
    accepted feed, so the empty body's pending confirmation is dropped and the next empty body is held again. Confirmation needs
    two CONSECUTIVE identical suspect bodies. Control: with the suspect kept through a 304 (the reviewed code) all 3 are deleted.
    The recovery fetch is unconditional (see the stale-validators test below)."""
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    full = f.body
    f.body = ics()
    assert sync(a, f).error_code == "suspect_empty"
    f.body = full
    r = sync(a, f)
    assert (r.outcome, f.etags[-1]) == ("ok", None)                                 # A's validators were dropped: a full fetch
    f.body = ics()
    r = sync(a, f)
    assert (r.outcome, r.error_code, r.counts.get("deleted", 0)) == ("partial", "suspect_empty", 0)
    assert db.one("SELECT COUNT(*) FROM events") == 3
    r = sync(a, f)                                                                  # now it repeats: confirmed
    assert (r.outcome, r.counts.get("deleted")) == ("ok", 3)


@needs_ics
def test_a_suspect_body_drops_the_accepted_validators_so_recovery_reconciles_in_full(db):
    """Review thread: a held suspect body has already rewritten the surviving events; if the cursor kept A's ETag and digest, the
    provider's return to A answered 304 and the rewritten event stayed served. The validators and digest are dropped when a
    suspect body is written, so the recovery fetch is unconditional and restores A. Control: keeping them leaves the wrong title."""
    a = account()
    many = [vevent(f"s{i}@example.test", f"Fixture {i}", f"202612{10 + i % 15:02d}T010000Z", f"202612{10 + i % 15:02d}T020000Z")
            for i in range(30)]
    f = Feed(ics(*many))
    sync(a, f)
    full = f.body
    f.body = ics(vevent("s0@example.test", "Changed by a bad body", "20261210T010000Z", "20261210T020000Z"), *many[1:3])
    assert sync(a, f).error_code == "suspect_empty"
    assert db.one("SELECT COUNT(*) FROM events WHERE title = 'Changed by a bad body'") == 1
    f.body = full
    r = sync(a, f)
    assert (r.outcome, f.etags[-1]) == ("ok", None)                                 # no validators: not a 304
    assert db.one("SELECT COUNT(*) FROM events WHERE title = 'Changed by a bad body'") == 0
    assert db.one("SELECT COUNT(*) FROM events") == 30


@needs_ics
def test_a_big_drop_is_held_and_a_small_one_is_not(db):
    a = account()
    many = [vevent(f"m{i}@example.test", f"Fixture {i}", f"202612{10 + i % 15:02d}T010000Z", f"202612{10 + i % 15:02d}T020000Z")
            for i in range(30)]
    f = Feed(ics(*many))
    sync(a, f)
    f.body = ics(*many[:25])                                                       # 5 of 30: an ordinary delete
    assert sync(a, f).counts.get("deleted") == 5
    f.body = ics(*many[:3])                                                        # 22 of 25: held
    r = sync(a, f)
    assert (r.outcome, r.error_code) == ("partial", "suspect_empty") and db.one("SELECT COUNT(*) FROM events") == 25
    f.body = ics(*many[:4])                                                        # a DIFFERENT body is not a confirmation
    assert sync(a, f).error_code == "suspect_empty" and db.one("SELECT COUNT(*) FROM events") == 25
    assert sync(a, f).counts.get("deleted") == 21                                  # the same body twice in a row is


@needs_ics
def test_mass_delete_guard_negative_control(db, monkeypatch):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    monkeypatch.setattr(feed, "mass_delete_suspect", lambda *_: False)
    f.body = ics()
    assert sync(a, f).counts.get("deleted") == 3 and db.one("SELECT COUNT(*) FROM events") == 0


def test_the_guard_rule():
    assert feed.mass_delete_suspect(0, 3, 3) and not feed.mass_delete_suspect(0, 0, 0)
    assert feed.mass_delete_suspect(5, 40, 21) and not feed.mass_delete_suspect(5, 50, 21) and not feed.mass_delete_suspect(5, 30, 20)


# -- the forget shield ------------------------------------------------------------------------------------------------------------

def _ledger_rows():
    return list(memory_forgotten.get_backend().rows.values())


@needs_ics
def test_a_forgotten_feed_event_never_comes_back(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    target = eid(db, "Club practice")
    offer(db, "ann", target, "off-1")
    got = run(feed.forget_feed_event("ann", target))
    assert (got.done, got.permanent, got.note) == (True, True, "")
    assert "Club practice" not in events(db) and db.one("SELECT COUNT(*) FROM pending_suggestions") == 0
    rows = _ledger_rows()
    assert [r["scope"] for r in rows] == ["feed_item"]
    assert not any("Club" in str(v) or "u-1" in str(v) for r in rows for v in r.values())    # a hash, never the title or UID
    f.honour_etag = False
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    r = sync(a, f)
    assert (r.counts.get("suppressed"), r.counts.get("created")) == (1, 1) and "Club practice" not in events(db)
    assert run(feed.forget_feed_event("ben", eid(db, "Market day"))).done is False      # not Ben's: nothing happens
    assert "Market day" in events(db)


@needs_ics
def test_forgetting_a_master_shields_its_whole_series(db):
    a = account()
    master = vevent("series@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY")
    moved = vevent("series@example.test", "Weekly swim (moved)", "20261218T030000Z", "20261218T040000Z", rid="20261217T010000Z")
    f = Feed(ics(master, moved))
    sync(a, f)
    run(feed.forget_feed_event("ann", eid(db, "Weekly swim")))
    assert events(db) == {}
    f.honour_etag = False
    f.body = ics(master, moved, THREE[0])
    r = sync(a, f)
    assert r.counts.get("suppressed") == 2 and set(events(db)) == {"Club practice"}


@needs_ics
def test_the_forget_count_is_batched_like_the_delete(db, monkeypatch):
    """Verifying a long series must never bind every id in one statement (the driver's argument limit rolls the forget back).
    With the chunk size patched small the count runs in several statements and the total is right. Control: one statement fails."""
    a = account()
    master = vevent("long@example.test", "Long series", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=DAILY;COUNT=40")
    ovs = [vevent("long@example.test", f"Override {i}", f"201612{10 + i}T030000Z".replace("2016", "2026"),
                  f"202612{10 + i}T040000Z", rid=f"202612{10 + i}T010000Z") for i in range(7)]
    sync(a, Feed(ics(master, *ovs)))
    assert db.one("SELECT COUNT(*) FROM events") == 8
    monkeypatch.setattr(feed, "BATCH", 3)
    seen = []
    real = db.execute

    def spy(sql, params=()):
        if sql.startswith("SELECT COUNT(*) FROM events WHERE id IN"):
            seen.append(len(params) - 1)
        return real(sql, params)
    monkeypatch.setattr(db, "execute", spy)
    assert run(feed.forget_feed_event("ann", eid(db, "Long series"))).done is True
    assert seen == [3, 3, 2] and db.one("SELECT COUNT(*) FROM events") == 0


@needs_ics
def test_forgetting_an_override_keeps_its_original_occurrence_out_across_syncs(db):
    """A forgotten RECURRENCE-ID override must not bring the master's original occurrence back, now or after a re-sync of the
    feed (which re-delivers the master without that EXDATE). Other occurrences are untouched."""
    async def week():
        async with feed._db() as d:
            return await calendar_read.events_in_window(d, "ann", "2026-12-01", "2026-12-31")

    def shown():
        return sorted((o["date"], o["title"]) for o in run(week()))
    a = account()
    master = vevent("wk@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY")
    moved = vevent("wk@example.test", "Swim moved", "20261218T030000Z", "20261218T040000Z", rid="20261217T010000Z")
    f = Feed(ics(master, moved))
    sync(a, f)
    before = shown()
    assert ("2026-12-17", "Weekly swim") not in before and ("2026-12-18", "Swim moved") in before
    assert run(feed.forget_feed_event("ann", eid(db, "Swim moved"))).done is True
    after = shown()
    assert not any(t == "Swim moved" for _, t in after) and ("2026-12-17", "Weekly swim") not in after
    assert {x for x in before if x[1] == "Weekly swim"} - {x for x in after if x[1] == "Weekly swim"} == set()
    assert ("2026-12-10", "Weekly swim") in after and ("2026-12-24", "Weekly swim") in after
    f.honour_etag = False
    master2 = vevent("wk@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY",
                     location="Pool B", seq=1)           # the master CHANGED, so the sync rewrites its row (and its exdates)
    f.body = ics(master2, moved, vevent("n@example.test", "Another"))
    sync(a, f)
    assert db.one("SELECT location FROM events WHERE title = 'Weekly swim'") == "Pool B"
    again = shown()
    assert ("2026-12-17", "Weekly swim") not in again and not any(t == "Swim moved" for _, t in again)
    assert ("2026-12-10", "Weekly swim") in again and ("2026-12-24", "Weekly swim") in again


@needs_ics
@pytest.mark.parametrize("change", ["drop_override", "rrule_change", "drop_and_readd", "parser_bump", "suspect_hold"])
def test_a_forgotten_occurrence_stays_gone_when_the_feed_drops_the_override_or_reshapes_the_master(db, monkeypatch, change):
    """The provider may later DROP the override and refresh the master (its own EXDATE is gone), change the master's rule, or send
    the override again: the forgotten original occurrence stays out in each, other occurrences stay. The recorded date also
    survives a full resync from scratch (a parser bump drops the validators) and a suspect-empty hold before the later refresh.
    Control: with ``_forgotten_exdates`` ignoring the recorded dates every case fails (the occurrence comes back)."""
    async def week():
        async with db_compat.get_compat_db() as d:
            return await calendar_read.events_in_window(d, "ann", "2026-12-01", "2026-12-31")

    def shown():
        return sorted((o["date"], o["title"]) for o in run(week()))
    a = account()
    master = vevent("wk2@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY")
    moved = vevent("wk2@example.test", "Swim moved", "20261218T030000Z", "20261218T040000Z", rid="20261217T010000Z")
    f = Feed(ics(master, moved))
    sync(a, f)
    assert run(feed.forget_feed_event("ann", eid(db, "Swim moved"))).done is True
    f.honour_etag = False
    changed = vevent("wk2@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY;INTERVAL=1",
                     location="Pool C", seq=1)
    if change == "rrule_change":
        changed = vevent("wk2@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=DAILY",
                         seq=1)
    f.body = ics(changed) if change != "drop_and_readd" else ics(changed, moved)
    sync(a, f)
    out = shown()
    assert ("2026-12-17", "Weekly swim") not in out and not any(t == "Swim moved" for _, t in out)
    assert ("2026-12-10", "Weekly swim") in out and ("2026-12-24", "Weekly swim") in out
    if change == "rrule_change":
        assert ("2026-12-16", "Weekly swim") in out and ("2026-12-18", "Weekly swim") in out
    if change == "parser_bump":
        monkeypatch.setattr(feed, "PARSER_VERSION", feed.PARSER_VERSION + 1)
    if change == "suspect_hold":
        f.body = ics()                                                        # held as suspect: nothing deleted, cursor rewritten
        assert sync(a, f).outcome == "partial"
    f.body = ics(changed, vevent("n2@example.test", "Another"))               # a later refresh with the override long gone
    sync(a, f)
    out = shown()
    assert ("2026-12-17", "Weekly swim") not in out and ("2026-12-10", "Weekly swim") in out


def _swim_feed(uid="wk2@example.test"):
    master = vevent(uid, "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY")
    moved = vevent(uid, "Swim moved", "20261218T030000Z", "20261218T040000Z", rid="20261217T010000Z")
    return master, moved


def _shown(user):
    async def month():
        async with db_compat.get_compat_db() as d:
            return await calendar_read.events_in_window(d, user, "2026-12-01", "2026-12-31")
    return sorted((o["date"], o["title"]) for o in run(month()))


def _excluded_of(db, user="ann"):
    rows = db.rows("SELECT sync_cursor FROM calendars WHERE user_id = ?", (user,))
    return [json.loads(r[0] or "{}").get(feed.LOCAL_EXCLUDED) for r in rows]


def _forget_moved(db, user="ann"):
    return run(feed.forget_feed_event(user, db.one("SELECT id FROM events WHERE user_id = ? AND title = 'Swim moved'", (user,))))


@needs_ics
def test_the_recorded_date_holds_no_words_and_goes_with_a_disconnect(db):
    """The cursor keeps a hash of member + UID and ISO dates only. A disconnect deletes the calendar (nobody else uses it), and a
    re-subscription from scratch starts with nothing recorded."""
    a = account()
    sync(a, Feed(ics(*_swim_feed())))
    assert _forget_moved(db).done is True
    (kept,) = _excluded_of(db)
    assert kept == {feed._local_mark("ann", "wk2@example.test", None): ["2026-12-17"]}
    raw = db.one("SELECT sync_cursor FROM calendars")
    assert "wk2" not in raw and "swim" not in raw.lower() and re.fullmatch(r"[0-9a-f]{64}", next(iter(kept)))
    assert run(feed.disconnect_feed(a)) > 0
    assert db.one("SELECT COUNT(*) FROM calendars") == 0
    b = account(subject="feed-subject-2")
    sync(b, Feed(ics(_swim_feed()[0])))
    assert _excluded_of(db) == [None]


@needs_ics
def test_a_disconnect_that_keeps_the_calendar_for_another_member_clears_the_recorded_date(db):
    a = account()
    sync(a, Feed(ics(*_swim_feed())))
    assert _forget_moved(db).done is True
    cal = db.one("SELECT id FROM calendars WHERE user_id = 'ann'")
    db.conn.execute("INSERT INTO events (id, user_id, title, start_date, calendar_id, visibility) "
                    "VALUES ('ben-1', 'ben', 'Ben lesson', '2026-12-14', ?, 'family')", (cal,))
    db.conn.commit()
    assert _excluded_of(db) != [None]
    assert run(feed.disconnect_feed(a)) > 0
    assert db.rows("SELECT id, sync_cursor FROM calendars") == [(cal, None)]


@needs_ics
def test_a_member_delete_takes_the_recorded_date_with_the_calendar(db):
    a = account()
    sync(a, Feed(ics(*_swim_feed())))
    assert _forget_moved(db).done is True
    assert _excluded_of(db) != [None]
    run(calendar_forget.forget_user("ann"))
    assert db.one("SELECT COUNT(*) FROM calendars") == 0


@needs_ics
def test_another_members_same_uid_series_is_unaffected_by_a_forgotten_occurrence(db):
    """Ben subscribes to a feed with the SAME UID. Ann forgets her override: Ben keeps his, and when his provider drops it his
    original occurrence comes back (he forgot nothing); Ann's stays out on her later refreshes."""
    a, b = account(), account("ben", "feed-subject-2")
    fa, fb = Feed(ics(*_swim_feed())), Feed(ics(*_swim_feed()))
    sync(a, fa)
    sync(b, fb)
    assert _forget_moved(db, "ann").done is True
    assert ("2026-12-18", "Swim moved") in _shown("ben") and ("2026-12-17", "Weekly swim") not in _shown("ben")
    assert _excluded_of(db, "ben") == [None]
    for f in (fa, fb):
        f.honour_etag = False
        f.body = ics(vevent("wk2@example.test", "Weekly swim", "20261203T010000Z", "20261203T020000Z", rrule="FREQ=WEEKLY",
                            location="Pool D", seq=1))
    sync(a, fa)
    sync(b, fb)
    ben, ann = _shown("ben"), _shown("ann")
    assert ("2026-12-17", "Weekly swim") in ben and ("2026-12-10", "Weekly swim") in ben
    assert ("2026-12-17", "Weekly swim") not in ann and ("2026-12-10", "Weekly swim") in ann


@needs_ics
def test_a_failed_date_record_never_fails_the_forget_and_says_so(db, monkeypatch):
    """Owner rule: a forget is never refused. The date record failing leaves the delete (and the master's exdate) done, and the
    result honest (``permanent`` False, main's note)."""
    a = account()
    sync(a, Feed(ics(*_swim_feed())))

    async def broken(*_a, **_k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(feed, "_record_excluded", broken)
    r = _forget_moved(db)
    assert (r.done, r.permanent, r.note) == (True, False, memory_forgotten.UNCONFIGURED_NOTE)
    assert db.one("SELECT COUNT(*) FROM events WHERE title = 'Swim moved'") == 0
    assert ("2026-12-17", "Weekly swim") not in _shown("ann") and _excluded_of(db) == [None]


@needs_ics
def test_forget_shield_negative_control(db, monkeypatch):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    run(feed.forget_feed_event("ann", eid(db, "Club practice")))
    monkeypatch.setattr(feed, "_shielded", lambda *_: False)
    f.honour_etag = False
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    sync(a, f)
    assert "Club practice" in events(db)                                           # without the check it is re-imported


@needs_ics
def test_an_unconfigured_ledger_refuses_the_sync(db, monkeypatch):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)                                                                     # control: configured, it syncs
    monkeypatch.delenv("ZOE_FORGET_LEDGER_SALT")
    f.calls = 0
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    r = sync(a, f)
    assert (r.outcome, r.error_class, r.error_code, f.calls) == ("error", "config", "ledger_unavailable", 0)
    assert "Something new" not in events(db)


@needs_ics
def test_a_ledger_outage_refuses_the_sync(db, monkeypatch):
    class Down(memory_forgotten.MemoryBackend):
        async def active_hashes(self, user_id, now_iso):
            raise ConnectionError("synthetic outage")
    memory_forgotten.set_backend(Down())
    r = sync(account(), Feed(ics(*THREE)))
    assert (r.outcome, r.error_code) == ("error", "ledger_unavailable") and events(db) == {}


def _ben_in(db, cal):
    db.conn.execute("INSERT INTO events (id, user_id, title, start_date, calendar_id, external_uid, visibility) "
                    "VALUES ('ben-own', 'ben', 'Ben dentist', '2026-12-13', ?, 'ben-uid@example.test', 'family')", (cal,))
    db.conn.commit()
    return _ben_rows(db)


class _ReadOnly(memory_forgotten.MemoryBackend):
    async def upsert(self, *a, **k):
        raise ConnectionError("synthetic write failure")


def _forget_without_ledger(db, monkeypatch, caplog, how):
    """Ann forgets a feed event while the ledger cannot hold it (``how``: unconfigured / write_failed). Returns the account, the
    feed, Ben's rows before, and the result."""
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    before = _ben_in(db, db.one("SELECT id FROM calendars WHERE user_id = 'ann'"))
    if how == "unconfigured":
        monkeypatch.delenv("ZOE_FORGET_LEDGER_SALT")
    else:
        memory_forgotten.set_backend(_ReadOnly())
    with caplog.at_level(logging.INFO, logger="calendar_feed"):
        got = run(feed.forget_feed_event("ann", eid(db, "Club practice")))
    return a, f, before, got


def _next_sync_after_recovery(db, monkeypatch, a, f, how):
    """The ledger is back (salt configured / a fresh process with a working store: nothing in memory) and the feed still carries
    the forgotten event, plus something new so the body differs."""
    if how == "unconfigured":
        monkeypatch.setenv("ZOE_FORGET_LEDGER_SALT", SALT)
    memory_forgotten.set_backend(memory_forgotten.MemoryBackend())     # a restart: no overlay, no ledger entry
    f.honour_etag = False
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    return sync(a, f)


@needs_ics
@pytest.mark.parametrize("how", ["unconfigured", "write_failed"])
def test_a_forget_without_a_durable_ledger_still_deletes_and_stays_gone(db, monkeypatch, caplog, how):
    """Owner rule: a forget cannot be blocked. With the ledger unconfigured or its write failing the event (and its offers) is
    deleted anyway, the log says so loudly with no words, the result is honest (not permanent, main's note), Ben's event in the
    same calendar is untouched, and a later sync with the event still in the feed does NOT bring it back (the local marker).
    Control: the code before this change raised ``FeedForgetRefused`` here and left the event readable."""
    a, f, before, got = _forget_without_ledger(db, monkeypatch, caplog, how)
    assert (got.done, got.permanent, got.note) == (True, False, memory_forgotten.UNCONFIGURED_NOTE)
    assert "Club practice" not in events(db) and _ben_rows(db) == before
    loud = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in loud] == [f"CALENDAR_FEED forget not permanent: ledger={how}; deleted anyway, local marker kept"]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "Club" not in text and "u-1" not in text
    cursor = db.one("SELECT sync_cursor FROM calendars WHERE user_id = 'ann'")
    assert "u-1" not in cursor and "Club" not in cursor                           # a hash, never the UID or the title
    r = _next_sync_after_recovery(db, monkeypatch, a, f, how)
    assert r.outcome == "ok" and r.counts.get("suppressed") == 1
    assert "Club practice" not in events(db) and "Something new" in events(db) and _ben_rows(db) == before
    f.body = ics(*THREE)                                                           # and again: the marker survived the rewrite
    assert sync(a, f).outcome == "ok" and "Club practice" not in events(db)


@needs_ics
def test_a_failed_local_marker_write_never_rolls_the_forget_back_and_says_so(db, monkeypatch, caplog):
    """Owner rule: a forget is never blocked. The ledger write fails AND the local marker write fails: the event is still deleted
    (the delete is its own transaction, the marker is written after it), the log says so with no words, and the result is honest
    (not permanent, main's note). Control: with the marker written inside the delete's transaction (the code before this
    change) the failure rolled the delete back and the forget raised."""
    async def broken(*_a, **_k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(feed, "_write_local_marker", broken)
    _a, _f, before, got = _forget_without_ledger(db, monkeypatch, caplog, "write_failed")
    assert (got.done, got.permanent, got.note) == (True, False, memory_forgotten.UNCONFIGURED_NOTE)
    assert "Club practice" not in events(db) and _ben_rows(db) == before
    loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert loud == ["CALENDAR_FEED forget: local marker not written (RuntimeError); deleted anyway",
                    "CALENDAR_FEED forget not permanent: ledger=write_failed; deleted anyway, local marker not written"]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "Club" not in text and "u-1" not in text and "synthetic" not in text


@needs_ics
def test_no_sync_batch_runs_between_the_forget_delete_and_its_local_marker(db, monkeypatch):
    """The delete and the marker are separate transactions, but ONE hold of the erase gate covers both: a sync started while the
    marker is being written waits, then sees the marker and does not bring the event back."""
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    memory_forgotten.set_backend(_ReadOnly())                       # the ledger write fails: only the local marker keeps it out
    f.honour_etag = False
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    real = feed._write_local_marker
    seen = {}

    async def marker(*args, **kw):
        assert erase_gate._lock("ann").locked()                     # still inside the forget's hold of the gate
        seen["sync"] = asyncio.ensure_future(feed.sync_account(a, f, run_mode="on", now=NOW))
        await asyncio.sleep(0.3)
        seen["during"] = (seen["sync"].done(), db.one("SELECT COUNT(*) FROM events WHERE title = 'Club practice'"),
                          db.one("SELECT COUNT(*) FROM events WHERE title = 'Something new'"))
        return await real(*args, **kw)
    monkeypatch.setattr(feed, "_write_local_marker", marker)

    async def go():
        got = await feed.forget_feed_event("ann", eid(db, "Club practice"))
        return got, await seen["sync"]
    got, r = run(go())
    assert (got.done, got.permanent) == (True, False)
    assert seen["during"] == (False, 0, 0)                           # the sync waited at the gate: nothing written meanwhile
    assert r.outcome == "ok" and "Club practice" not in events(db) and "Something new" in events(db)


@needs_ics
@pytest.mark.parametrize("target", ["u-3@example.test", "u-1@example.test"])
def test_a_forget_landing_mid_sync_is_never_undone_by_a_later_batch(db, monkeypatch, target):
    """Review finding: the local forget markers were read once before the write batches, so a forget (ledger unavailable, local
    marker only) landing after that read and before a later batch let the sync re-create the event. Each batch re-reads the markers
    in its own transaction. ``u-3``: forgotten before its batch runs; ``u-1``: forgotten after its batch already wrote it.
    Control: without the re-read the first case brings the event back."""
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    memory_forgotten.set_backend(_ReadOnly())                                       # the ledger cannot hold the forget
    monkeypatch.setattr(feed, "BATCH", 1)
    real, calls = feed._gated, []

    async def gated(run_, step, **kw):
        out = await real(run_, step, **kw)
        calls.append(1)
        if len(calls) == 1:                                                         # after batch 1, before batch 2 and 3
            eid_ = db.one("SELECT id FROM events WHERE user_id = 'ann' AND external_uid = ?", (target,))
            assert (await feed.forget_feed_event("ann", eid_)).done is True
            memory_forgotten.set_backend(memory_forgotten.MemoryBackend())          # no in-memory overlay: only the local marker
        return out
    monkeypatch.setattr(feed, "_gated", gated)
    f.honour_etag = False
    f.body = ics(*[e.replace("SUMMARY:", "SUMMARY:Edited ") for e in THREE])        # every row is an update
    assert sync(a, f).outcome == "ok"
    assert db.one("SELECT COUNT(*) FROM events WHERE external_uid = ?", (target,)) == 0
    assert db.one("SELECT COUNT(*) FROM events WHERE user_id = 'ann'") == 2
    assert "forgotten" in db.one("SELECT sync_cursor FROM calendars WHERE user_id = 'ann'")


@needs_ics
def test_the_local_marker_negative_control(db, monkeypatch, caplog):
    """Without the local marker check the forgotten event comes back on the first sync after a restart: the marker is what keeps
    it gone while the ledger has no entry."""
    a, f, _before, _got = _forget_without_ledger(db, monkeypatch, caplog, "write_failed")
    monkeypatch.setattr(feed, "_locally_forgotten", lambda *_: False)
    _next_sync_after_recovery(db, monkeypatch, a, f, "write_failed")
    assert "Club practice" in events(db)


# -- the fence, the erase gate, disconnect and forget-me ----------------------------------------------------------------------------

@needs_ics
def test_a_disconnect_during_the_fetch_fences_the_run(db):
    a = account()
    f = Feed(ics(*THREE))
    f.before = lambda: ca.disconnect(a)
    r = sync(a, f)
    assert r.outcome == "fenced" and events(db) == {}
    assert db.rows("SELECT outcome FROM sync_runs") == [("fenced",)]


@needs_ics
def test_a_disconnect_between_batches_stops_the_rest(db, monkeypatch):
    """BATCH=1: the calendar step and the first event commit; the disconnect lands before the second batch's fence check.
    Negative control: the same run with no disconnect writes all three."""
    monkeypatch.setattr(feed, "BATCH", 1)
    a = account()
    real, calls = feed._gated, []

    async def gated(run_, step, **kw):
        calls.append(1)
        if len(calls) == 3:                                                        # after the calendar step and batch 1
            await ca.disconnect(run_.account_id)
        return await real(run_, step, **kw)
    monkeypatch.setattr(feed, "_gated", gated)
    r = sync(a, Feed(ics(*THREE)))
    assert r.outcome == "fenced" and len(events(db)) == 1
    monkeypatch.setattr(feed, "_gated", real)
    b = account("ben", "other-subject")
    assert sync(b, Feed(ics(*THREE))).counts["created"] == 3


@needs_ics
def test_fence_negative_control(db, monkeypatch):
    """Without the generation check a batch already in flight writes after the disconnect."""
    a = account()
    f = Feed(ics(*THREE))
    f.before = lambda: ca.disconnect(a)

    async def always(*_):
        return True
    monkeypatch.setattr(ca, "still_current", always)
    sync(a, f)
    assert len(events(db)) == 3


@needs_ics
def test_forget_me_during_the_fetch_leaves_nothing(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    offer(db, "ann", eid(db, "Market day"), "off-1")

    async def forget_me():
        await calendar_forget.forget_user("ann")
        await ca.forget_user("ann")
    f.before = forget_me
    f.honour_etag = False
    f.body = ics(*THREE, vevent("new@example.test", "Something new"))
    r = sync(a, f)
    assert r.outcome == "erased"
    for table in ("events", "event_attendees", "event_alarms", "calendars", "sync_runs", "connected_accounts", "pending_suggestions"):
        assert db.one(f"SELECT COUNT(*) FROM {table}") == 0, table


@needs_ics
def test_disconnect_leaves_zero_rows_and_zero_offers(db):
    a = account()
    b = account("ben", "ben-subject")
    sync(a, Feed(ics(*THREE)))
    sync(b, Feed(ics(*THREE)))
    for i, title in enumerate(("Club practice", "Market day")):
        offer(db, "ann", db.one("SELECT id FROM events WHERE user_id = 'ann' AND title = ?", (title,)), f"off-{i}")
    db.conn.execute("INSERT INTO pending_suggestions (id, user_id, session_id, action_type, description, offer_phrase, created_at) "
                    "VALUES ('keep', 'ann', 's', 'list_add', 'x', 'x', 'x')")
    db.conn.commit()
    assert run(feed.disconnect_feed(a)) > 0
    for table in ("events", "event_attendees", "event_alarms", "calendars"):
        assert {r[0] for r in db.rows(f"SELECT user_id FROM {table}")} == {"ben"}, table
    assert db.rows("SELECT id FROM pending_suggestions") == [("keep",)]
    assert db.rows("SELECT status FROM connected_accounts WHERE id = ?", (a,)) == [("revoked",)]
    r = sync(a, Feed(ics(*THREE)))                                                 # a revoked account syncs nothing
    assert r.outcome == "fenced" and {r[0] for r in db.rows("SELECT user_id FROM events")} == {"ben"}


@needs_ics
def test_disconnect_removes_only_the_members_own_rows_and_leaves_anothers_identical(db, monkeypatch):
    """Ben's event (and his own series: a parent and an override) sits in Ann's feed calendar. Ann's disconnect removes Ann's rows
    and her feed secret; Ben's rows stay identical, field for field (his calendar_id too). The calendar he still uses is therefore
    NOT deleted: its feed connection is stripped (no account, no source ids, no fetch state, sync off, a plain name), so nothing
    syncs into it again. Controls: the pre-fix disconnect deleted Ben's rows; the round-3 one cleared their calendar_id."""
    removed = []

    async def remove(aid):
        removed.append(aid)
    monkeypatch.setattr(account_secrets, "remove", remove)
    a = account()
    sync(a, Feed(ics(*THREE)))
    cal = db.one("SELECT id FROM calendars WHERE user_id = 'ann'")
    ins = ("INSERT INTO events (id, user_id, title, start_date, calendar_id, series_id, visibility) "
           "VALUES (?, 'ben', ?, '2026-12-14', ?, ?, 'family')")
    db.conn.execute(ins, ("ben-parent", "Ben's swim lesson", cal, None))
    db.conn.execute(ins, ("ben-override", "Ben's swim lesson (moved)", cal, "ben-parent"))
    db.conn.execute(ins, ("ben-elsewhere", "Ben's swim lesson (pool B)", None, "ben-parent"))
    db.conn.commit()
    before = _ben_rows(db)
    assert run(feed.disconnect_feed(a)) > 0
    assert db.one("SELECT COUNT(*) FROM events WHERE user_id = 'ann'") == 0
    assert _ben_rows(db) == before                                              # identical, calendar_id included
    assert removed == [a]                                                       # the feed secret is gone
    assert db.rows("SELECT id, name, source, source_account_id, source_calendar_id, sync_enabled, sync_cursor, last_synced_at, "
                   "last_success_at FROM calendars") == [(cal, feed.STRIPPED_CALENDAR_NAME, "local", None, None, 0, None, None,
                                                          None)]
    f = Feed(ics(*THREE))
    r = sync(a, f)                                                              # no further sync
    assert r.outcome == "fenced"
    assert db.one("SELECT COUNT(*) FROM events WHERE user_id = 'ann'") == 0 and _ben_rows(db) == before


@needs_ics
def test_a_disconnected_calendar_nobody_else_uses_is_deleted(db):
    a = account()
    sync(a, Feed(ics(*THREE)))
    assert run(feed.disconnect_feed(a)) > 0
    assert db.one("SELECT COUNT(*) FROM calendars") == 0 and db.one("SELECT COUNT(*) FROM events") == 0


def _ben_rows(db):
    return db.rows("SELECT * FROM events WHERE user_id = 'ben' ORDER BY id")


@needs_ics
def test_a_sync_never_changes_or_deletes_another_members_event_in_the_calendar(db):
    """Ben's event sits in Ann's feed calendar with an external UID the feed does not carry: the reconcile used to read it as
    Ann's stored row and delete it as gone. Now a sync (and a re-sync that drops an event) leaves Ben's row exactly as it was.
    Control: with ``_stored`` unfiltered by owner this test fails (Ben's row deleted)."""
    a = account()
    sync(a, Feed(ics(*THREE)))
    cal = db.one("SELECT id FROM calendars WHERE user_id = 'ann'")
    db.conn.execute("INSERT INTO events (id, user_id, title, start_date, calendar_id, external_uid, visibility) "
                    "VALUES ('ben-1', 'ben', 'Ben''s swim lesson', '2026-12-14', ?, 'ben-uid@example.test', 'family')", (cal,))
    db.conn.commit()
    before = _ben_rows(db)
    f = Feed(ics(*THREE[:2]))                                     # Market day is gone from Ann's feed
    assert sync(a, f).outcome == "ok"
    assert "Market day" not in events(db) and len(events(db)) == 2
    assert _ben_rows(db) == before


def _unlinked_only(db, before) -> bool:
    """Ben's rows now equal ``before`` with ``series_id`` cleared and nothing else changed."""
    i = [r[1] for r in db.rows("PRAGMA table_info(events)")].index("series_id")
    want = [tuple(None if k == i else v for k, v in enumerate(r)) for r in before]
    return _ben_rows(db) == want and before[0][i] is not None


def _ben_linked_to(db, master):
    db.conn.execute("INSERT INTO events (id, user_id, title, start_date, series_id, visibility) "
                    "VALUES ('ben-child', 'ben', 'Ben at the market', '2026-12-12', ?, 'family')", (master,))
    db.conn.commit()
    return _ben_rows(db)


@needs_ics
@pytest.mark.parametrize("path", ("gone_from_the_feed", "disconnect"))
def test_another_members_event_linked_to_a_removed_feed_row_is_unlinked_and_the_row_goes(db, path):
    """Ben's event names Ann's feed event as its series master. When Ann's row is removed (the event left her feed, or she
    disconnects), the link on Ben's row is cut (``series_id`` only, nothing else of his row changes) and Ann's row is DELETED: her
    content never stays behind because someone linked to it. Control: the round-2 code kept Ann's row and this test fails."""
    a = account()
    sync(a, Feed(ics(*THREE)))
    master = eid(db, "Market day")
    before = _ben_linked_to(db, master)
    if path == "gone_from_the_feed":
        assert sync(a, Feed(ics(*THREE[:2]))).outcome == "ok"
    else:
        run(feed.disconnect_feed(a))
    assert db.one("SELECT COUNT(*) FROM events WHERE id = ?", (master,)) == 0
    assert _unlinked_only(db, before)


@needs_ics
def test_forgetting_an_event_another_members_event_links_to_severs_the_link_and_deletes_it(db):
    """Ann forgets her feed event that Ben's event names as its series master: as the member erase does, the link on Ben's row is
    cut (series_id cleared, nothing else changed), Ann's row is deleted, and the call says True. Control: with the link cut
    removed from ``_delete_rows`` this fails (a kept row must also say False: the next test pins that)."""
    a = account()
    sync(a, Feed(ics(*THREE)))
    master = eid(db, "Market day")
    db.conn.execute("INSERT INTO events (id, user_id, title, start_date, series_id, visibility) "
                    "VALUES ('ben-child', 'ben', 'Ben at the market', '2026-12-12', ?, 'family')", (master,))
    db.conn.commit()
    before = [list(r) for r in _ben_rows(db)]
    assert run(feed.forget_feed_event("ann", master)).done is True
    assert db.one("SELECT COUNT(*) FROM events WHERE id = ?", (master,)) == 0
    cols = [r[1] for r in db.rows("PRAGMA table_info(events)")]
    after = [list(r) for r in _ben_rows(db)]
    i = cols.index("series_id")
    assert after[0][i] is None
    before[0][i] = None
    assert after == before                                         # only the link went


@needs_ics
def test_a_forget_that_leaves_the_row_says_false(db, monkeypatch):
    """If any path keeps the member's row, the forget is not reported done."""
    a = account()
    sync(a, Feed(ics(*THREE)))
    target = eid(db, "Market day")

    async def keeps_everything(db_, user_id, ids, **kw):
        return 0
    monkeypatch.setattr(feed, "_delete_rows", keeps_everything)
    assert run(feed.forget_feed_event("ann", target)).done is False
    assert db.one("SELECT COUNT(*) FROM events WHERE id = ?", (target,)) == 1


def test_a_forget_whose_master_is_already_gone_succeeds_and_never_sends_an_empty_in(db, monkeypatch):
    """The master vanishes while the forget waits at the erase gate: ``ids`` is empty. The forget must still succeed (never raise)
    and no statement may carry ``IN ()`` (invalid on Postgres). Control: without the empty-list guard this fails."""
    a = account()
    sync(a, Feed(ics(*THREE)))
    target = eid(db, "Market day")
    seen = []
    real = db.execute

    def spy(sql, params=()):
        seen.append(sql)
        return real(sql, params)
    monkeypatch.setattr(db, "execute", spy)
    real_erasing = feed.erase_gate.erasing

    @contextlib.asynccontextmanager
    async def master_goes_first(*a_, **kw):
        async with real_erasing(*a_, **kw):
            db.conn.execute("DELETE FROM events")
            db.conn.commit()
            yield
    monkeypatch.setattr(feed.erase_gate, "erasing", master_goes_first)
    assert run(feed.forget_feed_event("ann", target)).done is True
    assert not [q for q in seen if "IN ()" in q.replace("  ", " ")]


def test_a_member_delete_with_the_feed_off_leaves_no_offer_about_their_events(db, monkeypatch):
    """Unflagged on purpose: with ``ZOE_CALENDAR_FEED`` off (no feed, plain local events) a member delete withdraws the member's
    anticipation offers about their events; another member's offers, and the member's offers of another kind, stay. On main the
    offer outlived the delete. Control: with ``withdraw_event_offers`` stubbed out (main's behaviour) this fails."""
    monkeypatch.delenv("ZOE_CALENDAR_FEED", raising=False)
    for eid_, owner in (("ev-ann", "ann"), ("ev-ben", "ben")):
        db.conn.execute("INSERT INTO events (id, user_id, title, start_date, visibility) VALUES (?, ?, 'Dentist', '2026-12-20', "
                        "'personal')", (eid_, owner))
    offer(db, "ann", "ev-ann", "off-ann")
    offer(db, "ben", "ev-ben", "off-ben")
    offer(db, "ben", "ev-ann", "off-ben-about-ann")                   # another member's offer: never touched by Ann's delete
    db.conn.execute("INSERT INTO pending_suggestions (id, user_id, session_id, action_type, description, offer_phrase, created_at) "
                    "VALUES ('keep', 'ann', 's', 'list_add', 'x', 'x', 'x')")
    db.conn.commit()
    run(calendar_forget.forget_user("ann"))
    assert db.one("SELECT COUNT(*) FROM events WHERE user_id = 'ann'") == 0
    assert {r[0] for r in db.rows("SELECT id FROM pending_suggestions")} == {"off-ben", "off-ben-about-ann", "keep"}


@needs_ics
def test_forget_me_after_a_sync_reaches_every_feed_row_and_offer(db):
    a = account()
    sync(a, Feed(ics(*THREE)))
    offer(db, "ann", eid(db, "Club practice"), "off-1")
    run(calendar_forget.forget_user("ann"))
    run(ca.forget_user("ann"))
    for table in ("events", "event_attendees", "event_alarms", "calendars", "sync_runs", "connected_accounts", "pending_suggestions"):
        assert db.one(f"SELECT COUNT(*) FROM {table}") == 0, table


def test_the_offer_action_is_anticipations():
    src = (SVC / "anticipation.py").read_text(encoding="utf-8")
    assert re.search(r'^ACTION = "([a-z_]+)"', src, re.M).group(1) == calendar_forget.OFFER_ACTION


# -- the fetch seam ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status,cls,code", [
    ("unauthorized", "auth", "revoked_link"), ("not_found", "auth", "http_404"), ("too_large", "quota", "too_large"),
    ("network", "network", None), ("server_error", "provider", None), ("blocked", "config", "ssrf_blocked")])
def test_fetch_failures_map_to_a_class_and_a_code(db, status, cls, code):
    a = account()
    r = sync(a, Feed(status=status))
    assert (r.outcome, r.error_class, r.error_code) == ("error", cls, code)
    assert db.rows("SELECT status, last_error_class, last_error_code FROM connected_accounts") == [("error", cls, code)]
    assert db.rows("SELECT outcome, error_code, backoff_until FROM sync_runs") == [("error", code, "2026-12-01T00:30:00Z")]


def test_a_429_waits_out_retry_after_and_failures_back_off(db):
    r = sync(account(), Feed(status="rate_limited", retry_after_s=7200))
    assert (r.error_class, r.backoff_until) == ("rate_limited", "2026-12-01T02:00:00Z")
    assert [feed.backoff_seconds(n) for n in (1, 2, 3, 9)] == [1800, 3600, 7200, 21600]


def test_a_feed_that_has_only_ever_failed_still_backs_off_further(db):
    """No calendar row exists before the first success; the failure count comes from the run log, so it holds across a restart
    (nothing in the process carries it)."""
    a = account()
    assert [sync(a, Feed(status="server_error")).backoff_until for _ in range(3)] == [
        "2026-12-01T00:30:00Z", "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z"]
    assert db.one("SELECT COUNT(*) FROM calendars") == 0


def test_failure_count_negative_control(db, monkeypatch):
    """Counting from the calendar row alone, a feed that never succeeded backs off 30 minutes every time."""
    async def none(_account_id):
        return 0
    monkeypatch.setattr(feed, "_failures_since_success", none)
    a = account()
    assert {sync(a, Feed(status="server_error")).backoff_until for _ in range(3)} == {"2026-12-01T00:30:00Z"}


@needs_ics
def test_consecutive_failures_count_on_the_calendar_and_reset_on_success(db):
    a = account()
    f = Feed(ics(*THREE))
    sync(a, f)
    f.status = "server_error"
    sync(a, f)
    r = sync(a, f)
    assert db.one("SELECT consecutive_failures FROM calendars") == 2 and r.backoff_until == "2026-12-01T01:00:00Z"
    f.status = "ok"
    sync(a, f)
    assert db.one("SELECT consecutive_failures FROM calendars") == 0


def test_an_oversize_or_non_calendar_body_is_refused_before_any_parse(db, monkeypatch):
    monkeypatch.setenv("ZOE_CALENDAR_FEED_MAX_BYTES", "64")
    a = account()
    r = sync(a, Feed(b"BEGIN:VCALENDAR\r\n" + b"X" * 200))
    assert (r.error_class, r.error_code, r.n_bytes) == ("quota", "too_large", 217)
    monkeypatch.delenv("ZOE_CALENDAR_FEED_MAX_BYTES")
    r = sync(a, Feed(b"<!doctype html><html><body>Sign in</body></html>", content_type="text/html"))
    assert (r.error_class, r.error_code) == ("provider", "not_calendar")
    r = sync(a, Feed(b"BEGIN:VCALENDAR\r\n", content_type="text/html; charset=utf-8"))
    assert r.error_code == "not_calendar" and events(db) == {}


@needs_ics
def test_a_malformed_calendar_is_a_parse_failure(db):
    r = sync(account(), Feed(b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:not-a-date\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"))
    assert (r.outcome, r.error_class, r.error_code) == ("error", "provider", "parse_failed")


def test_off_does_nothing_and_shadow_writes_only_the_run(db):
    a = account()
    f = Feed(ics(*THREE))
    r = run(feed.sync_account(a, f, now=NOW))                                      # the flag's default: off
    assert (r.outcome, f.calls, db.one("SELECT COUNT(*) FROM sync_runs")) == ("skipped", 0, 0)
    if importlib.util.find_spec("icalendar") is None:
        return
    r = sync(a, f, mode="shadow")
    assert (r.outcome, r.counts["created"]) == ("ok", 3)
    assert db.one("SELECT COUNT(*) FROM events") == 0 and db.one("SELECT COUNT(*) FROM calendars") == 0
    assert db.rows("SELECT outcome, n_seen, n_created FROM sync_runs") == [("ok", 3, 3)]
    sync(a, f)                                                                     # on: the rows land
    cursor = db.one("SELECT sync_cursor FROM calendars")
    f.body = ics(vevent("u-1@example.test", "Club practice renamed"), *THREE[1:])
    r = sync(a, f, mode="shadow")                                                  # shadow counts against the stored rows ...
    assert (r.counts.get("updated"), r.counts.get("unchanged"), r.counts.get("created", 0)) == (1, 2, 0)
    assert "Club practice" in events(db) and db.one("SELECT sync_cursor FROM calendars") == cursor   # ... and writes nothing


def test_a_sync_fetcher_runs_off_the_loop_and_a_bad_return_is_a_bug(db):
    a = account()
    seen = []

    def blocking(req):
        seen.append((req.account_id, threading.get_ident()))
        return feed.FetchResult("server_error")
    loop_thread = threading.get_ident()          # ``sync`` runs the loop on this thread (asyncio.run)
    assert sync(a, blocking).error_class == "provider" and [s[0] for s in seen] == [a]
    assert seen[0][1] != loop_thread, "the synchronous fetcher ran on the event-loop thread"
    with pytest.raises(TypeError):
        sync(a, lambda req: b"raw bytes are not a result")


def test_is_due_honours_the_interval_and_the_backoff(monkeypatch):
    monkeypatch.delenv("ZOE_CALENDAR_FEED_INTERVAL_MIN", raising=False)
    assert feed.is_due(None, None, NOW) and not feed.is_due("2026-11-30T23:45:00Z", None, NOW)
    assert feed.is_due("2026-11-30T23:30:00Z", None, NOW) and not feed.is_due(None, "2026-12-01T01:00:00Z", NOW)


def _dump(d) -> str:
    """Every column of every row of every table in the scratch store, as text."""
    tables = [r[0] for r in d.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return "\n".join(f"{t}: {row!r}" for t in tables for row in d.rows(f"SELECT * FROM {t}"))


def _logged(caplog) -> str:
    fmt = logging.Formatter("%(message)s %(exc_text)s")
    return "\n".join(fmt.format(r) + " " + repr(r.args) for r in caplog.records)


SENTINEL = "SENTINEL-7f3a9c2e"


@needs_ics
def test_no_secret_is_stored_anywhere(db, caplog):
    """The fetcher holds an address carrying a token; the engine is handed bytes only. Across a good sync, a fetch that RAISES with
    the address in its text, one that times out and a thread fetcher that raises, the token reaches no row of any table, no log
    record (message, args or traceback) and no report. The secret seam still refuses everything and gained no purpose."""
    caplog.set_level(logging.DEBUG)
    address = f"https://calendar.example/private/feed.ics?token={SENTINEL}"
    a = account()
    state = {"mode": "ok"}

    async def fetch(req):
        if state["mode"] == "raise":
            raise ConnectionError(f"GET {address} failed with 401")
        if state["mode"] == "hang":
            await asyncio.Event().wait()
        return feed.FetchResult("ok", body=ics(*THREE), etag='"e1"', content_type="text/calendar")

    def thread_fetch(req):
        raise RuntimeError(f"{address} could not be reached")

    reports = [sync(a, fetch)]
    state["mode"] = "raise"
    reports.append(sync(a, fetch))
    state["mode"] = "hang"
    reports.append(run(feed.sync_account(a, fetch, run_mode="on", now=NOW, fetch_timeout_s=0.05)))
    reports.append(sync(a, thread_fetch))
    assert [r.outcome for r in reports] == ["ok", "error", "error", "error"] and reports[2].detail == "fetch_timeout"
    assert db.one("SELECT COUNT(*) FROM events") == 3
    for where, text in (("the database", _dump(db)), ("the logs", _logged(caplog)), ("the reports", repr(reports))):
        assert SENTINEL not in text and "calendar.example" not in text, where
    assert "ConnectionError" in _logged(caplog)                                    # the failure is logged, by its type only
    # negative control: the dump does read every table - a planted value is found
    db.conn.execute("UPDATE calendars SET description = ?", (address,))
    db.conn.commit()
    assert SENTINEL in _dump(db)
    assert account_secrets.PURPOSES == ("oauth_refresh", "app_password") and not account_secrets.configured()
    with pytest.raises(account_secrets.SecretsUnavailable):
        run(account_secrets.put("acct_1", user_id="ann", purpose="app_password", secret=b"not-a-real-secret"))
    src = (SVC / "calendar_feed.py").read_text(encoding="utf-8")
    assert "account_secrets" not in src.split('"""', 2)[2]                            # the engine never calls the seam


# -- the engine's own fetch bounds -------------------------------------------------------------------------------------------------

def _until(cond, seconds=3.0):
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        time.sleep(0.01)
    return cond()


@needs_ics
def test_a_fetch_that_never_returns_is_cut_off_and_other_feeds_still_sync(db):
    a, b = account(), account("ben", "ben-subject")

    async def hang(req):
        await asyncio.Event().wait()
    t0 = time.monotonic()
    r = run(feed.sync_account(a, hang, run_mode="on", now=NOW, fetch_timeout_s=0.05))
    assert (r.outcome, r.error_class, r.detail) == ("error", "network", "fetch_timeout") and time.monotonic() - t0 < 2
    assert a not in feed._outstanding                                              # an async fetch is cancelled at the bound

    gate, calls = threading.Event(), []

    def stuck(req):                                                                # a sync fetcher: its thread cannot be killed
        calls.append(1)
        gate.wait(10)
        raise ConnectionError("late")
    try:
        r = run(feed.sync_account(a, stuck, run_mode="on", now=NOW, fetch_timeout_s=0.05))
        assert (r.outcome, r.detail) == ("error", "fetch_timeout") and a in feed._outstanding
        r = run(feed.sync_account(a, stuck, run_mode="on", now=NOW, fetch_timeout_s=0.05))
        assert (r.outcome, r.detail, len(calls)) == ("error", "fetch_outstanding", 1)   # refused: never stacked on the stuck call
        r = sync(b, Feed(ics(*THREE)))                                             # another feed is not held up
        assert (r.outcome, r.counts["created"]) == ("ok", 3)
    finally:
        gate.set()
    assert _until(lambda: a not in feed._outstanding)
    assert sync(a, Feed(ics(*THREE))).counts["created"] == 3                       # once the thread returns, the feed syncs again
    assert db.rows("SELECT outcome FROM sync_runs WHERE account_id = ? ORDER BY rowid", (a,)) == [
        ("error",), ("error",), ("error",), ("ok",)]


@needs_ics
def test_fetch_bound_negative_control(db, monkeypatch):
    """Without the engine's bound, a fetcher that never returns holds the sync forever (the outer test timeout fires instead)."""
    async def unbounded(fetcher, req, timeout):
        return await fetcher(req)
    monkeypatch.setattr(feed, "_fetch", unbounded)

    async def hang(req):
        await asyncio.Event().wait()
    a = account()
    with pytest.raises(asyncio.TimeoutError):
        run(asyncio.wait_for(feed.sync_account(a, hang, run_mode="on", now=NOW, fetch_timeout_s=0.05), 0.3))


def _stubborn(release, swallowed, outcome):
    """An async fetcher that SWALLOWS its cancellation and keeps going until ``release`` is set, then ends with ``outcome``."""
    async def fetch(req):
        while True:
            try:
                await release.wait()
                break
            except asyncio.CancelledError:
                swallowed.append(1)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    return fetch


@needs_ics
def test_a_fetcher_that_swallows_its_cancellation_is_abandoned_at_the_bound(db, caplog):
    caplog.set_level(logging.DEBUG)
    a, b = account(), account("ben", "ben-subject")

    async def scenario():
        release, swallowed = asyncio.Event(), []
        try:
            await steps(release, swallowed)
        finally:
            release.set()            # whatever failed above, the stubborn task ends, so the loop's teardown never waits on it
            for _ in range(100):
                if not feed._tasks:
                    break
                await asyncio.sleep(0.01)

    async def steps(release, swallowed):
        late = RuntimeError(f"late failure for {SENTINEL}")
        t0 = time.monotonic()
        r = await feed.sync_account(a, _stubborn(release, swallowed, late), run_mode="on", now=NOW, fetch_timeout_s=0.05)
        assert (r.outcome, r.error_class, r.detail) == ("error", "network", "fetch_timeout") and time.monotonic() - t0 < 1
        for _ in range(50):          # the store calls after the bound need not yield: let the abandoned task see its cancel
            if swallowed:
                break
            await asyncio.sleep(0.01)
        assert swallowed == [1] and a in feed._outstanding and list(feed._tasks.values()) == [a]   # abandoned, still running
        calls = []
        r = await feed.sync_account(a, lambda req: calls.append(1), run_mode="on", now=NOW)
        assert (r.detail, calls) == ("fetch_outstanding", [])                                       # refused, fetcher not called
        r = await feed.sync_account(b, Feed(ics(*THREE)), run_mode="on", now=NOW)                  # another feed still syncs
        assert (r.outcome, r.counts["created"]) == ("ok", 3)
        release.set()
        for _ in range(100):
            if a not in feed._outstanding:
                break
            await asyncio.sleep(0.01)
        assert a not in feed._outstanding and not feed._tasks                                     # the task ended: released
        r = await feed.sync_account(a, Feed(ics(*THREE)), run_mode="on", now=NOW)
        assert r.counts["created"] == 3
    run(scenario())
    gc.collect()                                                    # an unretrieved task exception is reported on collection
    text = _logged(caplog)
    assert "never retrieved" not in text and SENTINEL not in text and "late failure" not in text


def test_abandoned_fetches_are_bounded(db, monkeypatch):
    monkeypatch.setattr(feed, "MAX_ABANDONED_FETCHES", 1)
    a, b = account(), account("ben", "ben-subject")

    async def scenario():
        release = asyncio.Event()
        try:
            r = await feed.sync_account(a, _stubborn(release, [], feed.FetchResult("server_error")), run_mode="on", now=NOW,
                                        fetch_timeout_s=0.05)
            assert r.detail == "fetch_timeout"
            calls = []
            r = await feed.sync_account(b, lambda req: calls.append(1), run_mode="on", now=NOW)
            assert (r.detail, calls) == ("fetch_capacity", [])                                     # at the bound: nothing starts
        finally:
            release.set()            # the stubborn task always ends: the loop's teardown never waits on it
        for _ in range(100):
            if not feed._tasks:
                break
            await asyncio.sleep(0.01)
        r = await feed.sync_account(b, lambda req: feed.FetchResult("server_error"), run_mode="on", now=NOW)
        assert (r.error_class, r.detail) == ("provider", None)                                      # below it again: it runs
    run(scenario())


def test_concurrent_async_fetches_reserve_capacity_before_they_start(db, monkeypatch):
    """Review thread: the capacity check counted only ABANDONED tasks, so any number of concurrent syncs all passed it and could
    then all be abandoned past the bound. A slot is reserved before the fetch starts and released on every exit path."""
    monkeypatch.setattr(feed, "MAX_ABANDONED_FETCHES", 2)
    accts = [account(f"user{i}", f"subject-{i}") for i in range(5)]

    async def scenario():
        release, started = asyncio.Event(), []

        async def fetcher(req):
            started.append(req.account_id)
            await release.wait()
            return feed.FetchResult("server_error")
        try:
            tasks = [asyncio.ensure_future(feed.sync_account(x, fetcher, run_mode="on", now=NOW)) for x in accts]
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert len(started) == 2 and feed._inflight == 2                                       # only the bound ever started
        finally:
            release.set()
        reports = await asyncio.gather(*tasks)
        assert sorted(r.detail or "" for r in reports) == ["", "", "fetch_capacity", "fetch_capacity", "fetch_capacity"]
        assert feed._inflight == 0 and not feed._tasks                                             # every exit released its slot
        # the slot is also released on error and on cancellation
        async def boom(req):
            raise RuntimeError("x")
        await feed.sync_account(accts[0], boom, run_mode="on", now=NOW)
        assert feed._inflight == 0
        async def slow(req):
            await asyncio.sleep(30)
        hang = asyncio.ensure_future(feed.sync_account(accts[1], slow, run_mode="on", now=NOW))
        await asyncio.sleep(0.05)
        assert feed._inflight == 1
        hang.cancel()
        await asyncio.gather(hang, return_exceptions=True)
        assert feed._inflight == 0
        for t in list(feed._tasks):
            for _ in range(100):
                if not feed._tasks:
                    break
                await asyncio.sleep(0.01)
    run(scenario())


def test_cancellation_swallowing_negative_control(db, monkeypatch):
    """With the old ``wait_for`` bound, a fetcher that swallows its cancellation holds the sync far past the bound."""
    async def wait_for_version(awaitable, timeout, account_id):
        try:
            return await asyncio.wait_for(awaitable, timeout)
        except asyncio.TimeoutError:
            raise feed.FetchTimeout() from None
    monkeypatch.setattr(feed, "_bounded", wait_for_version)
    a = account()

    async def scenario():
        release = asyncio.Event()
        task = asyncio.ensure_future(feed.sync_account(a, _stubborn(release, [], feed.FetchResult("server_error")),
                                                       run_mode="on", now=NOW, fetch_timeout_s=0.05))
        try:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            return not done
        finally:
            release.set()            # lets the held sync finish, so the loop's teardown never waits on it
            await asyncio.wait({task}, timeout=2)
    assert run(scenario()) is True                                                                  # still waiting at 10x the bound


@needs_ics
def test_an_oversized_body_is_refused_whatever_its_status_and_nothing_is_written(db, monkeypatch):
    body = ics(*THREE)
    monkeypatch.setenv("ZOE_CALENDAR_FEED_MAX_BYTES", str(len(body) - 1))
    a = account()
    for status in ("ok", "server_error", "not_modified"):
        r = sync(a, lambda req, status=status: feed.FetchResult(status, body=body, content_type="text/calendar"))
        assert (r.outcome, r.error_class, r.error_code, r.n_bytes) == ("error", "quota", "too_large", len(body)), status
    for table in ("events", "event_attendees", "event_alarms", "calendars"):
        assert db.one(f"SELECT COUNT(*) FROM {table}") == 0, table
    monkeypatch.setenv("ZOE_CALENDAR_FEED_MAX_BYTES", str(len(body)))             # negative control: at the cap it is accepted
    assert sync(a, Feed(body)).counts["created"] == 3


# -- the log privacy sweep --------------------------------------------------------------------------------------------------------

PLANTED = ("Quillon Marsh", "Tangerine Lane", "Velma Quist", "velma@example.org", "allergy clinic", "calendar.example",
           "private-token-abc123")


def _leaks(caplog):
    return [m for m in (r.getMessage() for r in caplog.records) if any(p.lower() in m.lower() for p in PLANTED)]


@needs_ics
def test_no_title_place_person_address_or_body_reaches_a_log_line(db, caplog):
    caplog.set_level(logging.DEBUG)
    a = account()
    planted = vevent("secret-uid@example.test", "Quillon Marsh allergy clinic", location="17 Tangerine Lane",
                     attendees=[("Velma Quist", "velma@example.org")], description="Bring the private-token-abc123 letter")
    f = Feed(ics(planted, *THREE))
    sync(a, f)                                                                     # create
    f.body = ics(planted.replace("SEQUENCE:0", "SEQUENCE:1"), *THREE)
    sync(a, f)                                                                     # update
    f.body = ics()
    sync(a, f)                                                                     # guard trip
    f.body = ics(*THREE)
    sync(a, f)                                                                     # delete
    f.body = ics(planted, *THREE)
    sync(a, f)
    run(feed.forget_feed_event("ann", eid(db, "Quillon Marsh allergy clinic")))    # forget
    sync(a, f)                                                                     # shield

    async def boom():
        raise ConnectionError("GET https://calendar.example/private-token-abc123 failed for Quillon Marsh")
    f.before = boom
    sync(a, f)                                                                     # a fetcher error carrying a URL
    f.before = None
    sync(a, Feed(b"<html>Quillon Marsh</html>", content_type="text/html"))
    run(feed.disconnect_feed(a))
    assert any("CALENDAR_FEED" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []
    # negative control: the sweep sees a planted title when one IS logged
    logging.getLogger("calendar_feed").info("CALENDAR_FEED title=%s", "Quillon Marsh allergy clinic")
    assert _leaks(caplog)
