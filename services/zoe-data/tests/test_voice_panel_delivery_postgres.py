"""A voice turn's panel deliveries on REAL PostgreSQL: filed under the speaker, marked for their panel, served by that panel's poll.

Driven through the REAL delivery (``routers.voice_tts._broadcast_skybridge_ui``), the REAL queue (``ui_orchestrator.enqueue_ui_action``)
and the REAL poll route (``routers.ui_actions.get_pending_ui_actions``) over ``db_pool.AsyncpgCompat`` connections in a throwaway
schema holding migration 0001's ``ui_panel_sessions`` / ``ui_actions`` / ``ui_action_ledger``. Only the push socket and the
feature-access check are faked. This is where the ``::jsonb`` casts and the interval arithmetic of the poll actually run: the
service is PostgreSQL-only (``database.py``; ``db_pool.AsyncpgCompat`` rewrites ``?`` placeholders), and there is no SQLite branch
of any of these queries - the SQLite-shaped tests elsewhere are string-matching fakes, not an engine.

Opt-in, against a THROWAWAY database only (its name must contain "test" or "scratch"; anything else is refused):

    ZOE_TEST_PG_URL=postgresql://... python3 -B -m pytest -p no:cacheprovider -q services/zoe-data/tests/test_voice_panel_delivery_postgres.py

``ZOE_REQUIRE_PG_TESTS=1`` makes a missing URL a failure instead of a skip. Each test runs in its OWN new schema, dropped with
CASCADE at teardown. Invented ids only.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import types
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

URL = os.environ.get("ZOE_TEST_PG_URL")
REQUIRED = bool(os.environ.get("ZOE_REQUIRE_PG_TESTS"))
if REQUIRED:
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
    import asyncpg
else:
    asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")

import db_pool  # noqa: E402
import panel_sessions  # noqa: E402
import routers.ui_actions as ui_actions  # noqa: E402
import routers.voice_tts as voice_tts  # noqa: E402
import ui_orchestrator  # noqa: E402

_INITIAL = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0001_initial_schema.py"
P1, P2 = "panel-one", "panel-two"
HOLDER, CHILD = "member-holder", "member-kid"


def _create_sql(table: str) -> str:
    text = _INITIAL.read_text(encoding="utf-8")
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table}\s*\(", text)
    assert m, f"no CREATE TABLE for {table}"
    depth, i = 1, m.end()
    while depth:
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        i += 1
    return text[m.start():i]


@pytest.fixture
def world(monkeypatch):
    name = (urlparse(URL).path or "").lstrip("/").lower()
    if "test" not in name and "scratch" not in name:
        pytest.fail("refusing to run: the database name contains neither 'test' nor 'scratch' (throwaway databases only)")
    schema = "vp_" + uuid.uuid4().hex[:12]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(URL)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        for table in ("ui_panel_sessions", "ui_actions", "ui_action_ledger"):
            await c.execute(_create_sql(table))
        await c.execute("INSERT INTO ui_panel_sessions (panel_id, user_id) VALUES ($1, $2)", P1, HOLDER)   # fresh sign-in
        await c.close()
        await admin.close()

    loop.run_until_complete(setup())

    @contextlib.asynccontextmanager
    async def ctx():
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        try:
            yield db_pool.AsyncpgCompat(c)
        finally:
            await c.close()

    async def get_db():
        async with ctx() as db:
            yield db

    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(get_db=get_db))
    frames: list = []

    class _Bc:
        async def broadcast(self, channel, event, data):
            frames.append((channel, data))
            return True

        async def broadcast_to_panel(self, panel, event, data):
            frames.append((panel, data))
            return True

        def note_panel_ack(self, *_a):
            return None

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_Bc()))
    monkeypatch.setattr(ui_orchestrator, "broadcaster", _Bc())

    async def allow(*_a, **_k):
        return None

    monkeypatch.setattr(ui_actions, "require_feature_access", allow)

    def run(coro):
        return loop.run_until_complete(coro)

    async def fetch(sql, *args):
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        try:
            return [dict(r) for r in await c.fetch(sql, *args)]
        finally:
            await c.close()

    async def poll(panel, user):
        async with ctx() as db:
            return await ui_actions.get_pending_ui_actions(panel_id=panel, limit=50, user=user, db=db)

    async def deliver(panel, who, key, summary="Added."):
        result = {"handled": True, "spoken_summary": summary, "intent": {"domain": "lists", "action": "add"},
                  "cards": [{"type": "list", "title": "Shopping"}]}
        await voice_tts._broadcast_skybridge_ui(panel, result, utterance="add milk", turn_key=key, deliver_to=who)

    try:
        yield types.SimpleNamespace(run=run, fetch=lambda sql, *a: run(fetch(sql, *a)), poll=lambda p, u: run(poll(p, u)),
                                    deliver=lambda p, w, k, **kw: run(deliver(p, w, k, **kw)), ctx=ctx, frames=frames)
    finally:
        async def teardown():
            admin = await asyncpg.connect(URL)
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()

        loop.run_until_complete(teardown())
        loop.close()


def _device(panel, user):
    return {"user_id": user, "role": "member", "panel_id": panel}       # the panel's own device-token poller


def _card_rows(w, panel):
    return w.fetch("SELECT id, user_id, status, payload FROM ui_actions WHERE panel_id = $1 AND action_type = 'show_card' "
                   "ORDER BY created_at", panel)


def test_a_recognised_speakers_delivery_is_theirs_marked_for_the_panel_and_served_to_it(world):
    w = world
    w.deliver(P1, CHILD, "t1")
    rows = w.fetch("SELECT user_id, panel_id, payload::jsonb->>'_voice_panel' AS mark FROM ui_actions ORDER BY created_at")
    assert [(r["user_id"], r["panel_id"], r["mark"]) for r in rows] == [(CHILD, P1, P1), (CHILD, P1, P1)]   # nav + card
    assert all(HOLDER != r["user_id"] for r in rows)
    got = w.poll(P1, _device(P1, HOLDER))                  # the holder-owned panel's poll serves it (the card is still queued)
    assert [a["action_type"] for a in got["actions"]] == ["show_card"] and got["count"] == 1, got
    assert "_voice_panel" not in got["actions"][0]["payload"]          # the routing mark never reaches the page


def test_the_holders_own_mailbox_still_comes_back(world):
    w = world
    w.deliver(P1, HOLDER, "own")
    w.run(_enqueue_plain(w, HOLDER, P1, "plain-1"))                    # a non-voice action in the holder's mailbox
    got = w.poll(P1, _device(P1, HOLDER))
    assert sorted(a["action_type"] for a in got["actions"]) == ["panel_announce", "show_card"], got


async def _enqueue_plain(w, user, panel, key):
    async with w.ctx() as db:
        await ui_orchestrator.enqueue_ui_action(db, user_id=user, action_type="panel_announce", payload={"message": "hi"},
                                                panel_id=panel, idempotency_key=key, broadcast=False)


def test_a_row_marked_for_one_panel_is_never_served_to_another(world):
    w = world
    w.deliver(P1, CHILD, "t1")
    assert w.poll(P2, _device(P2, CHILD))["actions"] == []             # not even to the speaker's poll of ANOTHER panel
    assert w.poll(P2, _device(P2, HOLDER))["actions"] == []


def test_the_supersede_keeps_only_the_newest_card_per_panel_across_owners(world):
    w = world
    w.deliver(P1, CHILD, "first", summary="First.")
    w.deliver(P1, HOLDER, "second", summary="Second.")                 # a newer card for the same panel, another owner
    rows = _card_rows(w, P1)
    assert [r["user_id"] for r in rows] == [CHILD, HOLDER]
    assert [r["status"] for r in rows] == ["skipped", "queued"], rows  # the delivery's own panel-wide supersede
    w.deliver(P2, CHILD, "other-panel")                                # another panel's card is not touched by P1's
    assert [r["status"] for r in _card_rows(w, P2)] == ["queued"]
    got = w.poll(P1, _device(P1, HOLDER))
    assert [a["payload"]["data"]["summary"] for a in got["actions"] if a["action_type"] == "show_card"] == ["Second."]


def test_the_poll_supersede_also_works_across_owners(world):
    """The poll's own cleanup (rows the delivery's supersede could not see, e.g. two still queued): only the newest card."""
    w = world

    async def raw(user, key, summary, age_s):
        import json

        async with w.ctx() as db:
            await db.execute(
                "INSERT INTO ui_actions (id, user_id, panel_id, idempotency_key, action_type, payload, status, requested_by, "
                "created_at) VALUES (?, ?, ?, ?, 'show_card', ?, 'queued', 'voice', (NOW() - (?::int * INTERVAL '1 second'))::TEXT)",
                (uuid.uuid4().hex[:16], user, P1, key,
                 json.dumps({"source": "voice:skybridge", "data": {"summary": summary}, "_voice_panel": P1}), age_s))
            await db.commit()

    w.run(raw(CHILD, "a", "Older.", 30))
    w.run(raw(HOLDER, "b", "Newer.", 5))
    got = w.poll(P1, _device(P1, HOLDER))
    assert [a["payload"]["data"]["summary"] for a in got["actions"]] == ["Newer."], got
    assert [r["status"] for r in _card_rows(w, P1)] == ["skipped", "queued"]


def test_another_persons_marked_row_is_served_only_inside_the_reload_window(world):
    """Past the window a marked row is served only to its own owner's poll, exactly as every queued row always was."""
    w = world
    w.deliver(P1, CHILD, "t1")
    w.run(_age_rows(w, 600))                                             # ten minutes later, still queued
    assert w.poll(P1, _device(P1, HOLDER))["actions"] == []              # the holder's screen no longer drains it
    w.run(_sign_in(w, P1, CHILD))                                        # control: the row's own owner holds the panel now
    assert [a["action_type"] for a in w.poll(P1, _device(P1, CHILD))["actions"]] == ["show_card"]   # their mailbox still does


async def _sign_in(w, panel, user):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_panel_sessions SET user_id = ?, last_seen_at = NOW()::TEXT WHERE panel_id = ?", (user, panel))
        await db.commit()


async def _age_rows(w, seconds):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_actions SET created_at = (NOW() - (?::int * INTERVAL '1 second'))::TEXT", (seconds,))
        await db.commit()


def test_the_panel_sign_in_reads(world):
    w = world

    async def reads():
        async with w.ctx() as db:
            own = await panel_sessions.own_row(db, P1, HOLDER)
            other = await panel_sessions.own_row(db, P1, CHILD)
            fallback = await panel_sessions.unplaced_fallback_row(db, P1)
            empty = await panel_sessions.unplaced_fallback_row(db, P2)
            return own, other, fallback, empty

    own, other, fallback, empty = w.run(reads())
    assert own["user_id"] == HOLDER and own["last_seen_at"]               # the holder's own row
    assert other is None                                                  # keyed: another member's row is not returned
    assert fallback["user_id"] == HOLDER and empty is None                # the unplaced fallback: whoever's row it is

    async def resolve(only_user=None):
        async with w.ctx() as db:
            return await voice_tts._resolve_recent_panel_session_user(P1, db, only_user=only_user)

    async def window():
        return 600

    voice_tts_window = voice_tts._panel_idle_logout_s
    voice_tts._panel_idle_logout_s = window
    try:
        assert w.run(resolve()) == HOLDER and w.run(resolve(HOLDER)) == HOLDER and w.run(resolve(CHILD)) is None
        w.run(_age_session(w, 3600))
        assert w.run(resolve()) is None and w.run(resolve(HOLDER)) is None   # lapsed: nobody, keyed or not
    finally:
        voice_tts._panel_idle_logout_s = voice_tts_window


async def _age_session(w, seconds):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_panel_sessions SET last_seen_at = (NOW() - (?::int * INTERVAL '1 second'))::TEXT",
                         (seconds,))
        await db.commit()


def test_a_guest_at_the_panel_never_drains_a_members_backlog(world):
    """The kiosk's guest poll (allowed once the member's sign-in has gone stale): it gets the card of a voice that spoke at this
    panel moments ago (what that screen was just shown), never the member's older queued work - before or after this change."""
    w = world
    w.run(_enqueue_plain(w, HOLDER, P1, "holders-own"))                  # the holder's own queued backlog
    w.deliver(P1, CHILD, "t1")                                           # a recognised child at the panel, just now
    w.run(_age_session(w, 3600))                                         # the holder's sign-in has gone stale
    guest = {"user_id": "guest", "role": "guest"}
    got = w.poll(P1, guest)
    assert [a["action_type"] for a in got["actions"]] == ["show_card"], got          # the child's card, not the holder's work
    w.run(_age_rows(w, 600))
    assert w.poll(P1, guest)["actions"] == []                                        # past the window: nobody else's rows
