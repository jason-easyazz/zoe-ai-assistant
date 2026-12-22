"""A made-up (test / demo) user is never shown, offered or handed to anything as a household member (``user_filters.is_real_member_row``).

The test instrument and QA harnesses leave ``users`` rows for their made-up ids (role ``member``). Driven through the REAL readers over
SQLite: the admin's pendant-owner picker, the speech recogniser's hint list, and the panel's notification card and kiosk dot. With
synthetic rows present they are absent from the output; real members (a child account is a ``member`` row too) are unchanged; guests
as today. Invented ids and names only.

Negative control (run by hand when written): with ``is_real_member_row`` answering True for everyone, every "absent" assertion below
failed and every control passed.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import datetime, timezone

import pytest

import db_compat
import user_filters
from db_pool import _Cursor, _ExecResult

pytestmark = pytest.mark.ci_safe

ADULT, CHILD = "member-ari", "member-kit"
SYNTH = ("demo_ztest_0a1b2c3d", "demo_bar_9f8e7d6c", "test_qa_00ff00ff")


class _Sqlite:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row                     # rows read by index AND by name, like asyncpg Records
        self.conn.create_function("NOW", 0, lambda: datetime.now(timezone.utc).isoformat())

    def execute(self, sql, params=()):
        async def _run():
            cur = self.conn.execute(sql, tuple(params))
            rows = cur.fetchall()
            self.conn.commit()
            return _Cursor(rows, rowcount=cur.rowcount)
        return _ExecResult(_run())

    async def commit(self):
        self.conn.commit()


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = _Sqlite(str(tmp_path / "zoe.db"))
    d.conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
    d.conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [(ADULT, "Ari Example", "admin"), (CHILD, "Kit Example", "member"),
                                                              ("guest", "guest", "guest"), ("visitor-1", "Vee Visitor", "guest")]
                       + [(s, s, "member") for s in SYNTH])
    d.conn.commit()

    @contextlib.asynccontextmanager
    async def fake():
        yield d

    monkeypatch.setattr(db_compat, "get_compat_db", fake)
    monkeypatch.delenv("ZOE_SYNTHETIC_USER_ALLOWLIST", raising=False)
    return d


def run(coro):
    return asyncio.run(coro)


def test_the_pendant_owner_picker_offers_real_members_only(db):
    import omi_devices

    got = [m["user_id"] for m in run(omi_devices.members())]
    assert not set(SYNTH) & set(got)                                   # no made-up user is offered as a pendant owner
    assert set(got) == {ADULT, CHILD}                                  # control: the members (a child included) as before
    assert "guest" not in got and "visitor-1" not in got               # guests: excluded, as today


def test_the_recogniser_hint_list_names_real_members_only(db, monkeypatch):
    import named_guests
    import omi_repass

    async def not_forgotten(_owner, _name):
        return False

    monkeypatch.setattr(named_guests, "_forgotten", not_forgotten)
    # a made-up user whose row carries a name-shaped name (a harness may set one): the id rule, not the name's shape, keeps it out
    for i, sid in enumerate(SYNTH):
        db.conn.execute("UPDATE users SET name = ? WHERE id = ?", (("Zed Tester", "Zara Tester", "Zeb Tester")[i], sid))
    db.conn.commit()

    async def names():
        async with db_compat.get_compat_db() as conn:
            return await omi_repass.household_names(conn, ADULT)

    got = " ".join(run(names()))
    assert not any(s in got for s in SYNTH) and not any(z in got for z in ("Zed", "Zara", "Zeb"))
    assert "Ari" in got and "Kit" in got                               # control
    assert "Vee" not in got                                            # a guest role: excluded, as today


@pytest.fixture
def card(db, monkeypatch):
    import notifications_store as ns
    from proactive import pull

    db.conn.execute("CREATE TABLE notifications (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, type TEXT NOT NULL, title TEXT, "
                    "message TEXT, data TEXT, delivered INTEGER DEFAULT 0, action_taken TEXT, created_at TEXT)")
    db.conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT)")
    db.conn.commit()
    monkeypatch.setattr(pull, "_quiet", lambda now: False)
    monkeypatch.delenv("ZOE_NOTIFICATIONS", raising=False)
    monkeypatch.setattr(ns, "_touch", lambda touch_on=None: True)

    async def nothing(**_k):
        return None

    monkeypatch.setattr(ns, "_refresh_household", nothing)
    ns.reset()
    yield ns
    ns.reset()


def _note(db, nid, uid, kind="note"):
    db.conn.execute("INSERT INTO notifications (id, user_id, type, title, message, data, delivered, created_at) "
                    "VALUES (?, ?, ?, 'T', 'M', '{}', 0, ?)", (nid, uid, kind, datetime.now(timezone.utc).isoformat()))
    db.conn.commit()


def test_the_kiosk_dot_never_lights_for_a_made_up_user(card, db):
    for i, s in enumerate(SYNTH):
        _note(db, f"s{i}", s)
    assert run(card.orb_any({"user_id": "guest", "role": "guest"})) is False
    _note(db, "m1", CHILD)                                             # control: a real member's plain note lights it
    assert run(card.orb_any({"user_id": "guest", "role": "guest"})) is True


def test_the_panel_card_shows_no_made_up_users_device_notice_or_private_row(card, db):
    for i, s in enumerate(SYNTH):
        _note(db, f"d{i}", s, kind="omi_health")                       # a device notice
        _note(db, f"p{i}", s)                                          # and a private one
    frame = run(card.panel_card("panel-1", touch_on=True))
    items = (frame or {}).get("items") or []
    assert not [i for i in items if i.get("id") != "locked"] and not [i for i in items if i.get("id") == "locked"]
    _note(db, "d-real", ADULT, kind="omi_health")                      # control: a real member's device notice and private note
    _note(db, "p-real", ADULT)
    items = (run(card.panel_card("panel-1", touch_on=True)) or {}).get("items") or []
    assert any(i.get("id") != "locked" for i in items) and any(i.get("id") == "locked" for i in items)


def test_the_rule_itself():
    for s in SYNTH:
        assert not user_filters.is_real_member_row(s, "member") and not user_filters.is_real_member_row(s, None, keep_guests=True)
    assert user_filters.is_real_member_row(CHILD, "member") and user_filters.is_real_member_row(ADULT, "admin")
    assert not user_filters.is_real_member_row("visitor-1", "guest") and not user_filters.is_real_member_row("guest")
    assert user_filters.is_real_member_row("guest", keep_guests=True)            # a reader that kept guests keeps them
    assert user_filters.is_real_member_row("guest-7e1f", keep_guests=True)
    assert not user_filters.is_real_member_row("guest-7e1f")
