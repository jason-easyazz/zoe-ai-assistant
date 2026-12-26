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
import main  # noqa: E402,F401 - imported before any fixture replaces ``database`` (the push admission lives in main)
import panel_sessions  # noqa: E402
import routers.ui_actions as ui_actions  # noqa: E402
import routers.voice_tts as voice_tts  # noqa: E402
import ui_orchestrator  # noqa: E402

_INITIAL = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0001_initial_schema.py"
P1, P2 = "panel-one", "panel-two"
P1_IP, P2_IP = "10.20.30.41", "10.20.30.42"


class _Req:
    """A kiosk browser's request as zoe-data sees it behind nginx: the TCP peer is the proxy, X-Real-IP the browser's address."""

    def __init__(self, ip):
        self.client = types.SimpleNamespace(host="127.0.0.1")
        self.headers = {"x-real-ip": ip}
        self.cookies = {}


def KIOSK(panel):
    """THE panel's own kiosk: a guest-class request from that panel's registered address (panel_principal's address proof)."""
    return _Req(P1_IP if panel == P1 else P2_IP)


ELSEWHERE = _Req("10.20.30.99")      # a LAN caller that merely NAMES the panel id
_LOCAL = _Req("10.20.30.200")        # an unregistered home-network address: no address proof, no tunnel


def VIA_TUNNEL(req):
    """The same request as it arrives through the public tunnel (the edge adds a header a caller cannot remove)."""
    out = _Req(req.headers.get("x-real-ip", ""))
    out.headers = {**req.headers, "cf-ray": "ray-1"}
    out.cookies = dict(getattr(req, "cookies", {}) or {})
    return out


def KIOSK_CRED(panel):
    """THE panel's kiosk browser carrying its kiosk CREDENTIAL (the cookie minted from the panel's device token; its own
    verification is pinned in test_panel_kiosk_credential.py - here ``credential_panel_id`` reads it from the fixture)."""
    r = KIOSK(panel)
    r.cookies = {"zoe_panel_kiosk": "panel:" + panel}
    return r

_TS = "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') || '+00'"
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
        for table in ("ui_panel_sessions", "ui_actions", "ui_action_ledger", "panels", "panel_user_bindings"):
            await c.execute(_create_sql(table))
        for pid, ip in ((P1, P1_IP), (P2, P2_IP)):                     # the registered panels (the kiosk's address proof)
            # last_seen_at: the panel's own device token was seen at that address just now (what the daemon's poll keeps fresh)
            await c.execute("INSERT INTO panels (panel_id, name, ip_address, is_active, allow_guest, last_seen_at)"
                            " VALUES ($1, $1, $2, 1, 1, NOW()::TEXT)", pid, ip)
        for uid in (HOLDER, CHILD):                                    # both members are bound to P1 (allowed to use it)
            await c.execute("INSERT INTO panel_user_bindings (panel_id, user_id) VALUES ($1, $2)", P1, uid)
        # a fresh sign-in. last_seen_at is written with a 6-digit fraction: NOW()::TEXT drops trailing zeros, which the
        # service's python (3.12) parses but this lane's 3.10 fromisoformat does not (a 1-in-10 flake, not the code under test)
        await c.execute("INSERT INTO ui_panel_sessions (panel_id, user_id, last_seen_at) VALUES ($1, $2, " + _TS + ")", P1, HOLDER)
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
    monkeypatch.setattr(ui_actions, "broadcaster", _Bc())
    import panel_kiosk_credential

    monkeypatch.setattr(panel_kiosk_credential, "credential_panel_id",
                        lambda req: (str((getattr(req, "cookies", None) or {}).get("zoe_panel_kiosk", "")).partition("panel:")[2]
                                     or None))

    def run(coro):
        return loop.run_until_complete(coro)

    async def fetch(sql, *args):
        c = await asyncpg.connect(URL, server_settings={"search_path": schema})
        try:
            return [dict(r) for r in await c.fetch(sql, *args)]
        finally:
            await c.close()

    async def poll(panel, user, req=None, limit=50):
        req = req if req is not None else _LOCAL                  # a request on the home network unless a test names one
        async with ctx() as db:
            return await ui_actions.get_pending_ui_actions(panel_id=panel, limit=limit, user=user, db=db, request=req)

    async def deliver(panel, who, key, summary="Added."):
        result = {"handled": True, "spoken_summary": summary, "intent": {"domain": "lists", "action": "add"},
                  "cards": [{"type": "list", "title": "Shopping"}]}
        await voice_tts._broadcast_skybridge_ui(panel, result, utterance="add milk", turn_key=key, deliver_to=who)

    async def ack(action_id, user, panel=None, req=None):
        req = req if req is not None else _LOCAL
        async with ctx() as db:
            body = {"status": "success", **({"panel_id": panel} if panel else {})}
            return await ui_actions.ack_ui_action(action_id, body, user=user, db=db, request=req)

    try:
        yield types.SimpleNamespace(ack=lambda a, u, p=None, req=None: run(ack(a, u, p, req)), run=run,
                                    fetch=lambda sql, *a: run(fetch(sql, *a)), poll=lambda p, u, req=None, limit=50: run(poll(p, u, req, limit)),
                                    deliver=lambda p, w, k, **kw: run(deliver(p, w, k, **kw)), ctx=ctx, frames=frames)
    finally:
        async def teardown():
            admin = await asyncpg.connect(URL)
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()

        loop.run_until_complete(teardown())
        loop.close()


def _device(panel, user):
    """The panel's own device token in its ROLLBACK shape (bound to a member): still the DEVICE, so it owns no member's rows."""
    return {"user_id": user, "role": "member", "panel_id": panel}


def _card_rows(w, panel):
    return w.fetch("SELECT id, user_id, status, payload FROM ui_actions WHERE panel_id = $1 AND action_type = 'show_card' "
                   "ORDER BY created_at", panel)


def test_a_recognised_speakers_delivery_is_theirs_marked_for_the_panel_and_served_to_it(world):
    w = world
    w.deliver(P1, CHILD, "t1")
    rows = w.fetch("SELECT user_id, panel_id, payload::jsonb->>'_voice_panel' AS mark FROM ui_actions ORDER BY created_at")
    assert [(r["user_id"], r["panel_id"], r["mark"]) for r in rows] == [(CHILD, P1, P1), (CHILD, P1, P1)]   # nav + card
    assert all(HOLDER != r["user_id"] for r in rows)
    got = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))                  # the holder-owned panel's poll serves it (the card is still queued)
    assert [a["action_type"] for a in got["actions"]] == ["show_card"] and got["count"] == 1, got
    assert "_voice_panel" not in got["actions"][0]["payload"]          # the routing mark never reaches the page


def test_the_holders_own_mailbox_still_comes_back(world):
    w = world
    w.deliver(P1, HOLDER, "own")
    w.run(_enqueue_plain(w, HOLDER, P1, "plain-1"))                    # a non-voice action in the holder's mailbox
    got = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))
    assert sorted(a["action_type"] for a in got["actions"]) == ["panel_announce", "show_card"], got


async def _enqueue_plain(w, user, panel, key):
    async with w.ctx() as db:
        await ui_orchestrator.enqueue_ui_action(db, user_id=user, action_type="panel_announce", payload={"message": "hi"},
                                                panel_id=panel, idempotency_key=key, broadcast=False)


def test_a_row_marked_for_one_panel_is_never_served_to_another(world):
    w = world
    w.deliver(P1, CHILD, "t1")

    async def bind_child_to_p2():
        async with w.ctx() as db:
            await db.execute("INSERT INTO panel_user_bindings (panel_id, user_id) VALUES (?, ?)", (P2, CHILD))
            await db.commit()
    w.run(bind_child_to_p2())
    assert w.poll(P2, _MEMBER(CHILD), KIOSK_CRED(P2))["actions"] == []  # not even to the speaker's own poll of ANOTHER panel
    assert w.poll(P2, _device(P2, HOLDER))["actions"] == []


def test_two_peoples_cards_the_screen_shows_the_newest_and_neither_row_is_written(world):
    w = world
    w.deliver(P1, CHILD, "first", summary="First.")
    w.deliver(P1, HOLDER, "second", summary="Second.")                 # a newer card for the same panel, another owner
    rows = _card_rows(w, P1)
    assert [(r["user_id"], r["status"]) for r in rows] == [(CHILD, "queued"), (HOLDER, "queued")]   # no cross-owner write
    w.deliver(P2, CHILD, "other-panel")                                # another panel's card is not touched by P1's
    assert [r["status"] for r in _card_rows(w, P2)] == ["queued"]
    got = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))
    assert [a["payload"]["data"]["summary"] for a in got["actions"] if a["action_type"] == "show_card"] == ["Second."]
    assert [(r["user_id"], r["status"]) for r in _card_rows(w, P1)] == [(CHILD, "queued"), (HOLDER, "queued")]   # still


def test_the_poll_supersede_works_within_one_owner(world):
    """The poll's own cleanup (rows the delivery's supersede could not see, e.g. two still queued): the mailbox's OWN newest."""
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

    w.run(raw(HOLDER, "a", "Older.", 30))
    w.run(raw(HOLDER, "b", "Newer.", 5))
    got = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))
    assert [a["payload"]["data"]["summary"] for a in got["actions"]] == ["Newer."], got
    assert [r["status"] for r in _card_rows(w, P1)] == ["skipped", "queued"]           # same owner: superseded, as today


def test_another_persons_marked_row_is_served_only_inside_the_reload_window(world):
    """Past the window a marked row is served only to its own owner's poll, exactly as every queued row always was."""
    w = world
    w.deliver(P1, CHILD, "t1")
    w.run(_age_rows(w, 600))                                             # ten minutes later, still queued
    assert w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))["actions"] == []              # the holder's screen no longer drains it
    w.run(_sign_in(w, P1, CHILD))                                        # control: the row's own owner holds the panel now
    assert [a["action_type"] for a in w.poll(P1, _MEMBER(CHILD), KIOSK_CRED(P1))["actions"]] == ["show_card"]   # their mailbox still does


async def _sign_in(w, panel, user):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_panel_sessions SET user_id = ?, last_seen_at = " + _TS + " WHERE panel_id = ?", (user, panel))
        await db.commit()


async def _age_rows(w, seconds):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_actions SET created_at = (NOW() - (?::int * INTERVAL '1 second'))::TEXT", (seconds,))
        await db.commit()


def test_the_panel_sign_in_reads(world, monkeypatch):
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

    monkeypatch.setattr(voice_tts, "_panel_idle_logout_s", window)
    assert w.run(resolve()) == HOLDER and w.run(resolve(HOLDER)) == HOLDER and w.run(resolve(CHILD)) is None
    w.run(_age_session(w, 3600))
    assert w.run(resolve()) is None and w.run(resolve(HOLDER)) is None       # lapsed: nobody, keyed or not


async def _age_session(w, seconds):
    async with w.ctx() as db:
        await db.execute("UPDATE ui_panel_sessions SET last_seen_at = " + _TS.replace("NOW()", "(NOW() - (?::int * INTERVAL '1 second'))"),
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
    got = w.poll(P1, guest, KIOSK_CRED(P1))
    assert [a["action_type"] for a in got["actions"]] == ["show_card"], got          # the child's card, not the holder's work
    w.run(_age_rows(w, 600))
    assert w.poll(P1, guest, KIOSK_CRED(P1))["actions"] == []                        # past the window: nobody else's rows



GUEST = {"user_id": "guest", "role": "guest"}


def _status(w, action_id):
    return w.fetch("SELECT status FROM ui_actions WHERE id = $1", action_id)[0]["status"]


def test_a_guest_poll_acks_the_speakers_card_and_it_is_gone_for_every_poller(world):
    """An ack is a DELIVERY acknowledgement: what a poll may be served, it may ack - and then nobody is served it again."""
    w = world
    w.deliver(P1, CHILD, "t1")
    w.run(_age_session(w, 3600))                                         # the holder's sign-in is stale: the kiosk polls as guest
    assert w.poll(P1, GUEST, KIOSK(P1))["actions"] == []                     # by ADDRESS alone: another person's row, no
    served = w.poll(P1, GUEST, KIOSK_CRED(P1))["actions"]
    assert [a["action_type"] for a in served] == ["show_card"], served
    card = served[0]["id"]
    assert w.ack(card, GUEST, P1, KIOSK(P1)) == {"status": "already_acked", "action_id": card}   # nor its ack
    assert w.ack(card, GUEST, P1, KIOSK_CRED(P1)) == {"status": "ok", "action_id": card, "state": "success"}
    assert _status(w, card) == "success"
    assert w.poll(P1, GUEST, KIOSK_CRED(P1))["actions"] == [] and w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))["actions"] == []
    w.run(_sign_in(w, P1, CHILD))
    assert w.poll(P1, _MEMBER(CHILD), KIOSK_CRED(P1))["actions"] == []             # gone for its own owner too


def test_outside_the_window_a_guest_is_neither_served_nor_may_ack_but_the_owner_may(world):
    w = world
    w.deliver(P1, CHILD, "t1")
    card = [r for r in _card_rows(w, P1)][0]["id"]
    w.run(_age_session(w, 3600))
    w.run(_age_rows(w, 600))
    assert w.poll(P1, GUEST, KIOSK(P1))["actions"] == []
    assert w.ack(card, GUEST, P1, KIOSK(P1)) == {"status": "already_acked", "action_id": card}      # not served: not touched
    assert _status(w, card) == "queued"
    assert w.ack(card, {"user_id": CHILD, "role": "member"}) == {"status": "ok", "action_id": card, "state": "success"}
    assert _status(w, card) == "success"                                                 # its owner, at any time


def test_a_guest_may_ack_the_delivery_but_may_not_act_on_the_cards_content(world):
    """Inside the window the guest's screen is served the child's form and may acknowledge showing it; saving it is the child's."""
    import panel_form_state

    from fastapi import HTTPException

    w = world
    w.run(voice_tts._broadcast_action_form_panel(panel_id=P1, panel_type="shopping_list", data={"items": ["milk"]},
                                                 title="List", turn_key="f1", owner_user_id=CHILD, deliver_to=CHILD))
    w.run(_age_session(w, 3600))
    assert w.poll(P1, GUEST, KIOSK(P1))["actions"] == []                     # the address alone never reaches it
    served = w.poll(P1, GUEST, KIOSK_CRED(P1))["actions"]
    assert [a["action_type"] for a in served] == ["panel_show_action_form"], served
    assert w.ack(served[0]["id"], GUEST, P1, KIOSK_CRED(P1))["status"] == "ok"

    class _Req:
        async def json(self):
            return {"panel_type": "shopping_list", "panel_id": P1, "data": {"items": ["milk"]}}

    async def confirm():
        async with w.ctx() as db:
            return await ui_actions.confirm_action_form(_Req(), user=GUEST, db=db)

    with pytest.raises(HTTPException) as exc:
        w.run(confirm())
    assert exc.value.status_code == 403                                  # only the card's owner acts on it
    assert panel_form_state.get_active_form(P1)["owner_user_id"] == CHILD
    panel_form_state.clear_active_form(P1)


def test_a_new_speakers_card_never_skips_another_persons_older_card(world):
    w = world
    w.deliver(P1, HOLDER, "old-holder", summary="Holder's.")
    w.run(_age_rows(w, 600))                                             # older than the window
    w.deliver(P1, CHILD, "new-child", summary="Child's.")
    assert [(r["user_id"], r["status"]) for r in _card_rows(w, P1)] == [(HOLDER, "queued"), (CHILD, "queued")]


def test_the_same_owners_older_card_is_superseded_as_today(world):
    w = world
    w.deliver(P1, CHILD, "first", summary="First.")
    w.run(_age_rows(w, 600))
    w.deliver(P1, CHILD, "second", summary="Second.")
    assert [(r["user_id"], r["status"]) for r in _card_rows(w, P1)] == [(CHILD, "skipped"), (CHILD, "queued")]



# -- A's old row + B's new row of the same kind: the screen shows B's, A's row is never written -------------------------------

_KINDS = {
    "skybridge": ("show_card", {"source": "voice:skybridge", "type": "skybridge", "data": {"summary": "S"}}),
    "weather": ("show_card", {"type": "weather", "data": {"summary": "W"}}),
    "navigate": ("panel_navigate", {"url": "/touch/home.html?domain=weather", "label": "L"}),
}


async def _raw(w, user, kind, key, age_s, marked):
    import json

    action_type, payload = _KINDS[kind]
    payload = dict(payload, **({"_voice_panel": P1} if marked else {}), tag=key)
    rid = uuid.uuid4().hex[:16]
    async with w.ctx() as db:
        await db.execute(
            "INSERT INTO ui_actions (id, user_id, panel_id, idempotency_key, action_type, payload, status, requested_by, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', 'voice', (NOW() - (?::int * INTERVAL '1 second'))::TEXT,"
            " (NOW() - (?::int * INTERVAL '1 second'))::TEXT)",
            (rid, user, P1, key, action_type, json.dumps(payload), age_s, age_s))
        await db.commit()
    return rid


def _row(w, rid):
    return w.fetch("SELECT * FROM ui_actions WHERE id = $1", rid)[0]


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_a_new_speakers_row_never_changes_an_older_row_of_the_panel_owner(world, kind):
    w = world
    a_old = w.run(_raw(w, HOLDER, kind, "a-old", 600, marked=True))     # A (the panel's mailbox): queued, older than the window
    b_new = w.run(_raw(w, CHILD, kind, "b-new", 5, marked=True))        # B: a recent voice delivery marked for this panel
    before = _row(w, a_old)
    got = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))["actions"]
    assert [a["id"] for a in got] == [b_new], got                        # the screen gets B's - only the newest of that kind
    assert a_old not in [a["id"] for a in got]
    assert _row(w, a_old) == before                                      # A's row: byte-identical (status, every timestamp)
    assert _row(w, b_new)["status"] == "queued"
    assert w.ack(b_new, _MEMBER(HOLDER), P1, KIOSK_CRED(P1))["status"] == "ok"       # the screen showed B's
    again = w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))["actions"]
    assert [a["id"] for a in again] == [a_old], again                    # A's own card is still served to A's mailbox
    assert _row(w, a_old) == before


def test_expiry_by_age_still_applies_to_every_owner_through_their_own_mailbox(world):
    w = world
    a_stale = w.run(_raw(w, HOLDER, "skybridge", "a-stale", 7200, marked=False))
    b_stale = w.run(_raw(w, CHILD, "skybridge", "b-stale", 7200, marked=True))
    b_before = _row(w, b_stale)
    assert w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1))["actions"] == []
    assert _row(w, a_stale)["status"] == "failed" and _row(w, a_stale)["error_code"] == "stale"   # A's: expired by A's poll
    assert _row(w, b_stale) == b_before                                                          # B's: not A's poll's to change
    w.run(_sign_in(w, P1, CHILD))
    assert w.poll(P1, _MEMBER(CHILD), KIOSK_CRED(P1))["actions"] == []
    assert _row(w, b_stale)["status"] == "failed"                                                # B's: expired by B's own poll



# -- "newest wins" is chosen in SQL over the whole servable set, BEFORE the limit ----------------------------------------------

def _poll_ids(w, limit):
    """The signed-in member's own session at the panel's kiosk (with its credential), through the fixture's one poll helper."""
    return [a["id"] for a in w.poll(P1, _MEMBER(HOLDER), KIOSK_CRED(P1), limit=limit)["actions"]]


def test_twelve_cards_and_a_limit_of_five_serve_the_newest_and_drain_without_starving(world):
    w = world
    a_cards = [w.run(_raw(w, HOLDER, "skybridge", f"a{i}", 600 - i, marked=True)) for i in range(11)]   # older A cards first
    b_card = w.run(_raw(w, CHILD, "skybridge", "b", 5, marked=True))                                 # the newest, last
    served = []
    while (ids := _poll_ids(w, 5)) and len(served) < 20:                 # each poll shows the newest; the screen acks it
        assert len(ids) == 1, ids
        served.append(ids[0])
        assert w.ack(ids[0], _MEMBER(HOLDER), P1, KIOSK_CRED(P1))["status"] == "ok"
    # B first (newest, beyond any oldest-first window of 5); then A's own newest. A's ten older cards were superseded by A's
    # OWN newest at the first poll (same owner, as today) - B never wrote to any of them.
    assert served == [b_card, a_cards[-1]], served
    status = {r["id"]: r["status"] for r in w.fetch("SELECT id, status FROM ui_actions")}
    assert [status[i] for i in a_cards[:-1]] == ["skipped"] * 10 and status[a_cards[-1]] == "success" and status[b_card] == "success"
    assert _poll_ids(w, 5) == []                                         # drained: every row in a final state


def test_mixed_kinds_each_get_their_newest_and_other_rows_keep_their_order(world):
    w = world
    sky = [w.run(_raw(w, HOLDER, "skybridge", f"s{i}", 500 - i, marked=True)) for i in range(3)]
    wea = [w.run(_raw(w, HOLDER, "weather", f"w{i}", 400 - i, marked=True)) for i in range(3)]
    nav = [w.run(_raw(w, HOLDER, "navigate", f"n{i}", 300 - i, marked=True)) for i in range(3)]
    w.run(_enqueue_plain(w, HOLDER, P1, "plain-a"))
    w.run(_enqueue_plain(w, HOLDER, P1, "plain-b"))
    ids = _poll_ids(w, 10)
    plains = [r["id"] for r in w.fetch("SELECT id FROM ui_actions WHERE idempotency_key LIKE 'plain-%' ORDER BY created_at")]
    assert ids == [sky[-1], wea[-1], nav[-1]] + plains, ids              # oldest first among what is in the window
    assert _poll_ids(w, 1) == [sky[-1]]                                  # a limit of 1: the oldest row of that window


def test_equal_timestamps_break_by_id(world):
    import json

    w = world

    async def same_time():
        async with w.ctx() as db:
            stamp = (await (await db.execute("SELECT (NOW() - INTERVAL '30 seconds')::TEXT AS t")).fetchone())["t"]
            for rid in ("card-aaa", "card-zzz"):
                await db.execute(
                    "INSERT INTO ui_actions (id, user_id, panel_id, action_type, payload, status, requested_by, created_at)"
                    " VALUES (?, ?, ?, 'show_card', ?, 'queued', 'voice', ?)",
                    (rid, HOLDER, P1, json.dumps({"source": "voice:skybridge"}), stamp))
            await db.commit()

    w.run(same_time())
    assert _poll_ids(w, 5) == ["card-zzz"] and _poll_ids(w, 5) == ["card-zzz"]   # deterministic: the larger id, every time


def test_a_limit_of_one_still_serves_the_newest_card(world):
    w = world
    for i in range(11):
        w.run(_raw(w, HOLDER, "skybridge", f"a{i}", 600 - i, marked=True))
    b_card = w.run(_raw(w, CHILD, "skybridge", "b", 5, marked=True))
    assert _poll_ids(w, 1) == [b_card]


def test_twelve_peoples_cards_with_a_limit_of_five_drain_newest_first_and_none_starves(world):
    """Eleven other members' cards made at this panel within the window (oldest first), then B's newest: nobody's row is
    superseded by anyone else's, so all twelve stay servable - and each poll shows the newest still queued."""
    w = world
    others = [w.run(_raw(w, f"member-{i:02d}", "skybridge", f"o{i}", 100 - i * 5, marked=True)) for i in range(11)]
    b_card = w.run(_raw(w, CHILD, "skybridge", "b", 2, marked=True))
    served = []
    while (ids := _poll_ids(w, 5)) and len(served) < 20:
        assert len(ids) == 1, ids
        served.append(ids[0])
        assert w.ack(ids[0], _MEMBER(HOLDER), P1, KIOSK_CRED(P1))["status"] == "ok"
    assert served == [b_card] + others[::-1], served                     # B, then each other member's, newest to oldest
    assert {r["status"] for r in w.fetch("SELECT status FROM ui_actions")} == {"success"}   # all twelve shown, none skipped


# -- the panel mark cannot be forged through the public action route ----------------------------------------------------------

_FORGED = [
    {"_voice_panel": P2},
    {" _VOICE_PANEL ": P2},
    {"_Voice_Panel": P2, "data": {"_voice_panel": P2}},
    {"cards": [{"_voice_panel": P2}], "source": "voice:skybridge"},
]


def _create(w, monkeypatch, payload, requested_by="voice"):
    async def allow(*_a, **_k):
        return True

    async def go():
        async with w.ctx() as db:
            return await ui_actions.create_ui_action(
                {"action_type": "show_card", "panel_id": P2, "payload": payload, "requested_by": requested_by},
                user=_device(P2, CHILD), db=db)

    with monkeypatch.context() as m:                  # for this one call only
        m.setattr(ui_actions, "can_use_ui_action", allow)
        return w.run(go())


def _has_mark(value) -> bool:
    if isinstance(value, dict):
        return any("".join(str(k).split()).lower() == "_voice_panel" or _has_mark(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_mark(v) for v in value)
    return False


@pytest.mark.parametrize("payload", _FORGED)
def test_a_public_action_carrying_the_mark_is_stored_without_it_and_never_served_cross_owner(world, monkeypatch, payload):
    import json

    w = world
    rid = _create(w, monkeypatch, payload)["action"]["action_id"]
    row = _row(w, rid)
    assert row["user_id"] == CHILD and row["requested_by"] == "api"          # P2 has no sign-in: filed under the caller
    assert not _has_mark(json.loads(row["payload"])), row["payload"]          # every spelling, at every depth, stripped
    assert w.poll(P2, GUEST, KIOSK(P2))["actions"] == []                      # not even P2's own kiosk is served it ...
    assert w.ack(rid, GUEST, P2, KIOSK(P2)) == {"status": "already_acked", "action_id": rid}   # ... nor may it ack it
    assert _row(w, rid)["status"] == "queued"


def test_control_a_real_voice_delivery_to_that_panel_is_still_served(world):
    w = world
    w.deliver(P2, CHILD, "real")
    assert w.poll(P2, GUEST, KIOSK(P2))["actions"] == []                     # (not by address alone)
    served = w.poll(P2, GUEST, KIOSK_CRED(P2))["actions"]
    assert [a["action_type"] for a in served] == ["show_card"], served       # the server-set mark: served, and ackable
    assert w.ack(served[0]["id"], GUEST, P2, KIOSK_CRED(P2))["status"] == "ok"



# -- another owner's voice row needs a caller that PROVES it is that panel -----------------------------------------------------

@pytest.mark.parametrize("req", [None, ELSEWHERE], ids=["bare", "another-address"])
def test_a_guest_that_only_names_the_panel_gets_neither_the_row_nor_the_ack(world, req):
    w = world
    w.deliver(P1, CHILD, "t1")
    card = _card_rows(w, P1)[0]["id"]
    w.run(_age_session(w, 3600))                                         # stale holder: a guest may poll the panel at all
    assert w.poll(P1, GUEST, req)["actions"] == []                       # inside the window: not served ...
    assert w.ack(card, GUEST, P1, req) == {"status": "already_acked", "action_id": card}   # ... nor ackable
    w.run(_age_rows(w, 600))
    assert w.poll(P1, GUEST, req)["actions"] == []                       # outside the window: neither
    assert w.ack(card, GUEST, P1, req) == {"status": "already_acked", "action_id": card}
    assert _row(w, card)["status"] == "queued"


def test_the_real_panel_gets_the_row_inside_the_window_and_not_outside(world):
    w = world
    w.deliver(P1, CHILD, "t1")
    card = _card_rows(w, P1)[0]["id"]
    w.run(_age_session(w, 3600))
    assert w.poll(P1, GUEST, KIOSK(P1))["actions"] == []                           # its ADDRESS alone: never another's row
    assert [a["id"] for a in w.poll(P1, GUEST, KIOSK_CRED(P1))["actions"]] == [card]  # its kiosk credential: the panel
    assert [a["id"] for a in w.poll(P1, _device(P1, HOLDER))["actions"]] == [card]  # its device token: the panel
    assert w.poll(P1, GUEST, KIOSK_CRED(P2))["actions"] == []                      # another panel's proof is not this one's
    w.run(_age_rows(w, 600))
    assert w.poll(P1, GUEST, KIOSK_CRED(P1))["actions"] == []
    assert w.ack(card, GUEST, P1, KIOSK_CRED(P1)) == {"status": "already_acked", "action_id": card}



# -- THE truth table: who may read / acknowledge which of a panel's queued rows -----------------------------------------------
# Panel P1's signed-in member is HOLDER (fresh, or stale so a guest may poll at all); HOLDER and CHILD are bound to P1; OTHER is
# a member with no binding. Rows: HOLDER's own ordinary row; CHILD's ordinary row; CHILD's voice card marked for P1 inside the
# window and another outside it; a guest row for P1; a guest row for P2. Every (caller, row) cell is asserted for poll and ack.
# The floor is main's ack rule: nothing that could not ack before may ack now, except the proven panel for rows addressed to it.

OTHER = "member-other"
_ROWS = ("own", "other_plain", "marked_in", "marked_out", "guest_p1", "guest_p2")
_MEMBER = lambda uid: {"user_id": uid, "role": "member"}               # noqa: E731 - a member's own session (their phone)

#            caller            -> (user, request, owner_state, rows it may READ, rows it may ACK)
_MATRIX = {
    # the panel's device token is the DEVICE: rows addressed to the panel, never a member's ordinary row (either token shape)
    "panel_device_token":   (lambda: dict(_PANEL_TOKEN), None, "fresh", {"marked_in", "guest_p1"}, {"marked_in", "guest_p1"}),
    "panel_device_token_bound": (lambda: _device(P1, HOLDER), None, "fresh", {"marked_in", "guest_p1"}, {"marked_in", "guest_p1"}),
    # the kiosk proven by its ADDRESS only: the rows addressed to the panel, never another person's marked row
    "panel_kiosk_member":   (lambda: _MEMBER(HOLDER), lambda: KIOSK(P1), "fresh", {"own", "guest_p1"}, {"own", "guest_p1"}),
    "panel_kiosk_guest":    (lambda: GUEST, lambda: KIOSK(P1), "stale", {"guest_p1"}, {"guest_p1"}),
    # the kiosk proven by its CREDENTIAL: those, plus the marked row inside the window
    "panel_kiosk_cred_member": (lambda: _MEMBER(HOLDER), lambda: KIOSK_CRED(P1), "fresh", {"own", "marked_in", "guest_p1"},
                                {"own", "marked_in", "guest_p1"}),
    "panel_kiosk_cred_guest":  (lambda: GUEST, lambda: KIOSK_CRED(P1), "stale", {"marked_in", "guest_p1"},
                                {"marked_in", "guest_p1"}),
    # ANOTHER bound member with the kiosk credential while HOLDER is signed in: its own rows, never HOLDER's ("own")
    "panel_kiosk_cred_other_member": (lambda: _MEMBER(CHILD), lambda: KIOSK_CRED(P1), "fresh",
                                      {"other_plain", "marked_in", "marked_out", "guest_p1"},
                                      {"other_plain", "marked_in", "marked_out", "guest_p1"}),
    "member_owner_phone":   (lambda: _MEMBER(HOLDER), lambda: ELSEWHERE, "fresh", {"own"}, {"own"}),
    "other_bound_member":   (lambda: _MEMBER(CHILD), lambda: ELSEWHERE, "fresh", {"other_plain", "marked_in", "marked_out"},
                             {"other_plain", "marked_in", "marked_out"}),
    "member_elsewhere":     (lambda: _MEMBER(OTHER), lambda: ELSEWHERE, "fresh", set(), set()),
    "bare_guest":           (lambda: GUEST, lambda: None, "stale", set(), set()),
    "guest_other_address":  (lambda: GUEST, lambda: ELSEWHERE, "stale", set(), set()),
}


def _seed_matrix(w):
    ids = {
        "own": w.run(_raw_plain(w, HOLDER, P1, "own")),
        "other_plain": w.run(_raw_plain(w, CHILD, P1, "other-plain")),
        "marked_in": w.run(_raw(w, CHILD, "skybridge", "marked-in", 5, marked=True)),
        "marked_out": w.run(_raw(w, CHILD, "weather", "marked-out", 600, marked=True)),
        "guest_p1": w.run(_raw_plain(w, "guest", P1, "guest-p1")),
        "guest_p2": w.run(_raw_plain(w, "guest", P2, "guest-p2")),
    }
    return ids


async def _raw_plain(w, user, panel, key):
    """An ordinary (non-voice) queued row filed under ``user`` for ``panel`` (stored directly: the public enqueue would refile it
    under the panel's signed-in member)."""
    import json

    rid = uuid.uuid4().hex[:16]
    async with w.ctx() as db:
        await db.execute(
            "INSERT INTO ui_actions (id, user_id, panel_id, idempotency_key, action_type, payload, status, requested_by)"
            " VALUES (?, ?, ?, ?, 'panel_announce', ?, 'queued', 'api')", (rid, user, panel, key, json.dumps({"message": key})))
        await db.commit()
    return rid


def _read(w, user, req):
    from fastapi import HTTPException

    try:
        return {a["id"] for a in w.poll(P1, user, req)["actions"]}
    except HTTPException:
        return set()                                                   # not allowed to poll this panel at all


@pytest.mark.parametrize("caller", sorted(_MATRIX))
def test_the_read_and_ack_truth_table(world, caller):
    w = world
    user_f, req_f, owner_state, may_read, may_ack = _MATRIX[caller]
    if owner_state == "stale":
        w.run(_age_session(w, 3600))
    ids = _seed_matrix(w)
    name = {v: k for k, v in ids.items()}
    user, req = user_f(), req_f() if req_f else None
    assert {name[i] for i in _read(w, user, req) if i in name} == may_read          # every READ cell
    acked = set()
    for row in _ROWS:                                                              # every ACK cell
        if w.ack(ids[row], user, P1, req).get("status") == "ok":
            acked.add(row)
    assert acked == may_ack, (caller, acked)
    untouched = {r for r in _ROWS if r not in may_ack}
    assert all(_row(w, ids[r])["status"] == "queued" for r in untouched)            # what it may not ack is not changed


def test_named_a_bound_member_cannot_read_or_ack_the_signed_in_members_row(world):
    w = world
    ids = _seed_matrix(w)
    assert ids["own"] not in _read(w, _MEMBER(CHILD), ELSEWHERE)                      # CHILD bound, HOLDER signed in
    assert w.ack(ids["own"], _MEMBER(CHILD), P1, ELSEWHERE)["status"] == "already_acked"
    assert _row(w, ids["own"])["status"] == "queued"


def test_named_a_guest_elsewhere_gets_no_guest_row_and_the_real_panel_gets_both(world):
    w = world
    w.run(_age_session(w, 3600))
    ids = _seed_matrix(w)
    assert _read(w, GUEST, ELSEWHERE) == set()
    assert w.ack(ids["guest_p1"], GUEST, P1, ELSEWHERE)["status"] == "already_acked"
    assert ids["guest_p1"] in _read(w, GUEST, KIOSK(P1))                            # the panel by address: its guest row
    assert {ids["guest_p1"], ids["marked_in"]} <= _read(w, GUEST, KIOSK_CRED(P1))     # by its credential: both


# -- the touch page itself: it polls from the panel's REGISTERED ADDRESS, so it is the proven panel and never goes blank -------
# The address reaches the check only through the trusted-proxy header: panel_principal.trusted_client_ip takes X-Real-IP only
# when the TCP peer is one of our proxies (ZOE_TRUSTED_PROXY_NETS: loopback + the docker range by default), and
# request_is_this_panel matches it against that panel's active panels.ip_address (never over the public tunnel).

def test_named_the_touch_page_signed_in_by_pin_gets_the_members_and_the_guest_rows(world):
    w = world
    ids = _seed_matrix(w)                                                # HOLDER signed in (fresh) at P1
    got = _read(w, _MEMBER(HOLDER), KIOSK(P1))
    assert {ids["own"], ids["guest_p1"]} == got & set(ids.values()), got            # by address: not another's marked row


def test_named_the_touch_page_as_a_bare_guest_gets_the_guest_rows_addressed_to_it(world):
    w = world
    async def no_signed_in_member():
        async with w.ctx() as db:
            await db.execute("DELETE FROM ui_panel_sessions WHERE panel_id = ?", (P1,))
            await db.commit()
    w.run(no_signed_in_member())                                         # an unclaimed panel: the kiosk polls as a bare guest
    ids = _seed_matrix(w)
    got = _read(w, GUEST, KIOSK(P1))
    assert got & set(ids.values()) == {ids["guest_p1"]}, got                     # not blank: the guest rows addressed to it
    assert _read(w, GUEST, None) == set() and _read(w, GUEST, ELSEWHERE) == set()  # the same guest, unproven: nothing


# -- negative controls, as tests: the pre-fix decisions, written out, select exactly the cells the matrix forbids ------------

async def _old_selects(w, row_id, panel, owner):
    """The pre-fix served-rows predicate for a caller that does not prove it is the panel: the panel's MAILBOX (not the
    caller's own identity) - ``panel_id = ? AND user_id = <mailbox>``."""
    async with w.ctx() as db:
        cur = await db.execute("SELECT id FROM ui_actions WHERE id = ? AND panel_id = ? AND user_id = ?", (row_id, panel, owner))
        return (await cur.fetchone()) is not None


async def _old_mailbox(w, user):
    """The REMOVED choice, written out for the negative controls: the panel-session holder's mailbox, picked on the caller's
    behalf (a guest forced to the shared guest one)."""
    async with w.ctx() as db:
        cur = await db.execute("SELECT user_id FROM ui_panel_sessions WHERE panel_id = ? ORDER BY last_seen_at DESC LIMIT 1", (P1,))
        row = await cur.fetchone()
    holder = row["user_id"] if row else user["user_id"]
    return "guest" if user["user_id"] == "guest" else holder


def test_negative_control_blocker_1_the_old_mailbox_choice_lets_a_bound_member_ack_the_signed_in_members_row(world):
    w = world
    ids = _seed_matrix(w)
    mailbox = w.run(_old_mailbox(w, _MEMBER(CHILD)))
    assert mailbox == HOLDER                                             # chosen ON CHILD'S BEHALF
    assert w.run(_old_selects(w, ids["own"], P1, mailbox))               # old rule: CHILD reaches HOLDER's row ...
    assert w.ack(ids["own"], _MEMBER(CHILD), P1, ELSEWHERE)["status"] == "already_acked"   # ... the new rule refuses it


def test_negative_control_blocker_2_the_old_guest_mailbox_serves_an_unproven_guest(world):
    w = world
    w.run(_age_session(w, 3600))
    ids = _seed_matrix(w)
    mailbox = w.run(_old_mailbox(w, GUEST))                              # the old choice for a guest: the shared "guest"
    assert mailbox == "guest"
    assert w.run(_old_selects(w, ids["guest_p1"], P1, mailbox))          # old rule: any guest naming P1 drains it ...
    assert ids["guest_p1"] not in _read(w, GUEST, ELSEWHERE)             # ... the new rule serves it nothing
    assert w.ack(ids["guest_p1"], GUEST, P1, ELSEWHERE)["status"] == "already_acked"



# -- the address proof itself: exactly ONE panel at the address, seen there recently with its own device token ---------------

SHARED_IP = "10.20.30.50"
P3, P4 = "panel-three", "panel-four"


async def _add_panel(w, pid, ip, seen_age_s=0):
    async with w.ctx() as db:
        await db.execute("INSERT INTO panels (panel_id, name, ip_address, is_active, allow_guest, last_seen_at)"
                         " VALUES (?, ?, ?, 1, 1, (NOW() - (?::int * INTERVAL '1 second'))::TEXT)", (pid, pid, ip, seen_age_s))
        await db.commit()


async def _set_seen(w, pid, age_s):
    async with w.ctx() as db:
        await db.execute("UPDATE panels SET last_seen_at = (NOW() - (?::int * INTERVAL '1 second'))::TEXT WHERE panel_id = ?",
                         (age_s, pid))
        await db.commit()


def _proves(w, req, pid):
    import panel_principal

    async def go():
        async with w.ctx() as db:
            return await panel_principal.request_is_this_panel_strict(req, pid, db)
    return w.run(go())


def _push_admits(w, req, pid, monkeypatch):
    """The panel push channel's admission (main._panel_push_proven), on the fixture's database."""
    import db_pool
    import main

    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    monkeypatch.setenv("ZOE_PANEL_PUSH_PROOF", "enforce")
    return w.run(main._panel_push_proven(req, pid))


def test_two_panels_on_one_address_prove_neither_and_a_token_still_works(world, monkeypatch):
    w = world
    w.run(_add_panel(w, P3, SHARED_IP))
    w.run(_add_panel(w, P4, SHARED_IP))
    shared = _Req(SHARED_IP)
    assert not _proves(w, shared, P3) and not _proves(w, shared, P4)          # ambiguity: no proof for either
    assert _push_admits(w, shared, P3, monkeypatch) and _push_admits(w, shared, P4, monkeypatch)   # push: main's rule (#3153)
    w.deliver(P3, CHILD, "p3")
    p3_card = _card_rows(w, P3)[0]["id"]

    async def poll(pid, user, req):
        async with w.ctx() as db:
            return [a["id"] for a in (await ui_actions.get_pending_ui_actions(panel_id=pid, limit=50, user=user, db=db,
                                                                              request=req))["actions"]]
    assert w.run(poll(P3, GUEST, shared)) == [] and w.run(poll(P4, GUEST, shared)) == []   # neither its own nor the other's
    assert w.ack(p3_card, GUEST, P3, shared)["status"] == "already_acked"
    assert w.run(poll(P3, _device(P3, HOLDER), shared)) == [p3_card]          # the device token still proves P3


def test_a_stale_registration_and_a_new_device_on_that_address_gets_nothing(world, monkeypatch):
    w = world
    w.run(_set_seen(w, P1, 7200))                                              # the panel's token last seen two hours ago
    newcomer = KIOSK(P1)                                                       # some other device now holds that address
    assert not _proves(w, newcomer, P1)
    assert _push_admits(w, newcomer, P1, monkeypatch)                         # push keeps main's address rule (#3153)
    w.deliver(P1, CHILD, "t1")
    w.run(_age_session(w, 3600))
    assert w.poll(P1, GUEST, newcomer)["actions"] == []
    assert [a["action_type"] for a in w.poll(P1, _device(P1, HOLDER))["actions"]] == ["show_card"]   # its token still works


def test_the_real_panel_with_a_fresh_registration_gets_its_rows_and_its_push(world, monkeypatch):
    w = world
    assert _proves(w, KIOSK(P1), P1) and _push_admits(w, KIOSK(P1), P1, monkeypatch)
    w.deliver(P1, None, "t1")                                                  # an unplaced voice: filed under the panel's guest
    w.run(_age_session(w, 3600))
    assert [a["action_type"] for a in w.poll(P1, GUEST, KIOSK(P1))["actions"]] == ["show_card"]       # the touch page
    w.run(_set_seen(w, P1, 3600))
    assert not _proves(w, KIOSK(P1), P1)                                       # past the window: no longer


def test_only_a_verified_device_token_refreshes_the_address_and_an_address_only_request_cannot(world, monkeypatch):
    import auth
    import db_pool
    import panel_principal
    from routers import panel_auth

    w = world
    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    monkeypatch.setattr(panel_principal, "_seen_written", {})
    w.run(_set_seen(w, P1, 7200))

    class _HttpReq(_Req):
        def __init__(self, ip, headers):
            super().__init__(ip)
            self.headers = {**self.headers, **headers}
            self.url = types.SimpleNamespace(path="/api/voice/announcements")
            self.method = "GET"

    async def resolve(headers, ip):
        got = await auth._resolve_current_user(_HttpReq(ip, headers))
        await panel_principal.wait_for_seen_stamps()                           # the stamp runs in the background
        return got

    w.run(resolve({}, P1_IP))                                                  # at the address, no token: a guest
    w.run(resolve({"x-session-id": ""}, P1_IP))
    assert not _proves(w, KIOSK(P1), P1)                                       # cannot make itself fresh

    async def verified(raw):
        return {"user_id": "guest", "role": "guest", "panel_id": P1} if raw == "tok-p1" else None
    monkeypatch.setattr(panel_auth, "_resolve_device_token_user", verified)
    w.run(resolve({"X-Device-Token": "tok-bad"}, P1_IP))                       # an unverified token: nothing
    assert not _proves(w, KIOSK(P1), P1)
    w.run(resolve({"X-Device-Token": "tok-p1"}, ELSEWHERE.headers["x-real-ip"]))   # the token from ANOTHER address: nothing
    monkeypatch.setattr(panel_principal, "_seen_written", {})
    assert not _proves(w, KIOSK(P1), P1)
    w.run(resolve({"X-Device-Token": "tok-p1"}, P1_IP))                        # the verified token from its address: fresh
    assert _proves(w, KIOSK(P1), P1)


def _grant_rig(w, monkeypatch, panel):
    """A real open voice session on ``panel`` for an adult member, and its screens grant (voice_session as the service runs it)."""
    import db_pool
    import manner_block
    import voice_session as vs

    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    monkeypatch.setenv("ZOE_VOICE_SESSION", "1")
    monkeypatch.setenv("ZOE_VOICE_SESSION_SCREENS", "1")

    async def adult(member_id, db=None, *, quiet=False):
        return member_id == HOLDER
    monkeypatch.setattr(manner_block, "is_adult", adult)
    vs.reset()
    vs.observe_turn(panel_id=panel, caller_source="device", verdict=True, claimed=HOLDER, pin_user=None,
                    model_ok=True, model_reason="resnet34", text="what's on my calendar")
    grant = vs.grant_for(panel, HOLDER)
    assert grant
    return grant


class _GrantReq(_Req):
    """A GET on an allowlisted read, as the kiosk browser sends it with the screens grant."""

    def __init__(self, ip, grant):
        super().__init__(ip)
        self.headers = {**self.headers, "X-Voice-Grant": grant}
        self.method = "GET"
        self.scope = {"route": types.SimpleNamespace(path="/api/reminders/")}


@pytest.mark.parametrize("case,panel,ip,granted", [
    ("unique_fresh", P1, P1_IP, True),
    ("ambiguous", P3, SHARED_IP, False),
    ("stale", P1, P1_IP, False),
    ("another_panels_address", P1, P2_IP, False),
])
def test_voice_grant_upgrades_only_from_a_unique_fresh_address(world, monkeypatch, case, panel, ip, granted):
    import voice_grant

    w = world
    if panel == P3:
        w.run(_add_panel(w, P3, SHARED_IP))
        w.run(_add_panel(w, P4, SHARED_IP))
    if case == "stale":
        w.run(_set_seen(w, P1, 7200))
    grant = _grant_rig(w, monkeypatch, panel)
    got = w.run(voice_grant.upgrade(_GrantReq(ip, grant), {"user_id": "guest", "role": "guest"}))
    assert (got["user_id"] == HOLDER) is granted, (case, got)
    assert got["user_id"] in (HOLDER, "guest")


def test_negative_control_voice_grant_without_its_panel_check_would_upgrade_the_refused_cases(world, monkeypatch):
    """With the panel check taken out of voice_grant (it always says "this is the panel"), the ambiguous, stale and other-address
    requests are upgraded - so the parametrised test above would fail without that check."""
    import panel_principal
    import voice_grant

    w = world
    w.run(_add_panel(w, P3, SHARED_IP))
    w.run(_add_panel(w, P4, SHARED_IP))
    w.run(_set_seen(w, P1, 7200))

    async def yes(*_a, **_k):
        return True
    monkeypatch.setattr(panel_principal, "request_is_this_panel_strict", yes)
    for panel, ip in ((P3, SHARED_IP), (P1, P1_IP), (P1, P2_IP)):
        grant = _grant_rig(w, monkeypatch, panel)
        got = w.run(voice_grant.upgrade(_GrantReq(ip, grant), {"user_id": "guest", "role": "guest"}))
        assert got["user_id"] == HOLDER, (panel, got)


# -- negative controls as tests: the old address lookup (panel id + address, nothing else) serves the forbidden cells ------

async def _old_lookup(w, pid, ip):
    async with w.ctx() as db:
        cur = await db.execute("SELECT 1 FROM panels WHERE panel_id = ? AND ip_address = ? AND is_active = 1 LIMIT 1", (pid, ip))
        return (await cur.fetchone()) is not None


def test_negative_control_the_old_lookup_proves_a_shared_address_and_a_stale_one(world):
    w = world
    w.run(_add_panel(w, P3, SHARED_IP))
    w.run(_add_panel(w, P4, SHARED_IP))
    assert w.run(_old_lookup(w, P3, SHARED_IP)) and w.run(_old_lookup(w, P4, SHARED_IP))   # old: both proven by one address
    assert not _proves(w, _Req(SHARED_IP), P3) and not _proves(w, _Req(SHARED_IP), P4)
    w.run(_set_seen(w, P1, 7200))
    assert w.run(_old_lookup(w, P1, P1_IP))                                    # old: a stale lease still proves the panel
    assert not _proves(w, KIOSK(P1), P1)


def test_a_token_for_one_panel_from_another_panels_address_refreshes_neither(world, monkeypatch):
    import auth
    import db_pool
    import panel_principal
    from routers import panel_auth

    w = world
    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    w.run(_set_seen(w, P1, 7200))
    w.run(_set_seen(w, P2, 7200))
    before = {r["panel_id"]: r["last_seen_at"] for r in w.fetch("SELECT panel_id, last_seen_at FROM panels")}

    async def verified(raw):
        return {"user_id": "guest", "role": "guest", "panel_id": P1} if raw == "tok-p1" else None
    monkeypatch.setattr(panel_auth, "_resolve_device_token_user", verified)

    class _HttpReq(_Req):
        def __init__(self, ip):
            super().__init__(ip)
            self.headers = {**self.headers, "X-Device-Token": "tok-p1"}
            self.url = types.SimpleNamespace(path="/api/voice/announcements")
            self.method = "GET"

    for ip in (P2_IP, "10.20.30.77"):                                          # P2's registered address; an unregistered one
        monkeypatch.setattr(panel_principal, "_seen_written", {})
        w.run(auth._resolve_current_user(_HttpReq(ip)))
        w.run(panel_principal.wait_for_seen_stamps())
    after = {r["panel_id"]: r["last_seen_at"] for r in w.fetch("SELECT panel_id, last_seen_at FROM panels")}
    assert after == before, (before, after)                                    # neither P1 nor P2 (nor anything) refreshed
    assert not _proves(w, KIOSK(P1), P1) and not _proves(w, KIOSK(P2), P2)


def test_a_refused_address_proof_logs_a_reason_code_and_no_address(world, caplog, monkeypatch):
    import logging

    import log_throttle

    monkeypatch.setattr(log_throttle, "_state", {})                         # earlier tests may have used these keys
    w = world
    w.run(_add_panel(w, P3, SHARED_IP))
    w.run(_add_panel(w, P4, SHARED_IP))
    with caplog.at_level(logging.WARNING, logger="panel_principal"):
        assert not _proves(w, _Req(SHARED_IP), P3)
        w.run(_set_seen(w, P1, 7200))
        assert not _proves(w, KIOSK(P1), P1)
        assert not _proves(w, _Req("10.20.30.88"), P2)
    lines = [r.getMessage() for r in caplog.records if "address proof refused" in r.getMessage()]
    assert any("reason=ambiguous_address" in m for m in lines) and any("reason=stale" in m for m in lines)
    assert any("reason=no_match" in m for m in lines)
    assert not any(ip in m for m in lines for ip in (SHARED_IP, P1_IP, "10.20.30.88")), lines


# -- observability at landing: PANEL_ADDRESS_PROOF lines (codes only, never an address or a token) ---------------------------

def _auth_as(w, monkeypatch, panel, ip, token="tok-canary-9f3e"):
    """A verified device token for ``panel`` arriving from ``ip``, through the real choke point (auth._resolve_current_user)."""
    import auth
    from routers import panel_auth

    async def verified(raw):
        return {"user_id": "guest", "role": "guest", "panel_id": panel} if raw == token else None
    monkeypatch.setattr(panel_auth, "_resolve_device_token_user", verified)

    class _HttpReq(_Req):
        def __init__(self):
            super().__init__(ip)
            self.headers = {**self.headers, "X-Device-Token": token}
            self.url = types.SimpleNamespace(path="/api/voice/announcements")
            self.method = "GET"

    got = w.run(auth._resolve_current_user(_HttpReq()))
    import panel_principal

    w.run(panel_principal.wait_for_seen_stamps())                             # the stamp and its line run in the background
    return got


def _proof_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("PANEL_ADDRESS_PROOF")]


@pytest.mark.parametrize("case,panel,ip_of,setup,expect", [
    ("match_unique_fresh", P1, "p1", None, "source_matches_registered=yes address_unique=yes last_seen_fresh=yes"),
    ("no_match_stale", P1, "elsewhere", "stale_p1", "source_matches_registered=no address_unique=no last_seen_fresh=no"),
    ("no_match_fresh", P1, "elsewhere", None, "source_matches_registered=no address_unique=no last_seen_fresh=yes"),
    ("other_panels_address", P1, "p2", "stale_p1", "source_matches_registered=no address_unique=yes last_seen_fresh=no"),
    ("ambiguous", P3, "shared", "shared", "source_matches_registered=yes address_unique=no last_seen_fresh=yes"),
])
def test_the_choke_point_logs_one_address_proof_line_per_window(world, monkeypatch, caplog, case, panel, ip_of, setup, expect):
    import logging

    import db_pool
    import panel_principal

    w = world
    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    monkeypatch.setattr(panel_principal, "_seen_written", {})
    if setup == "stale_p1":
        w.run(_set_seen(w, P1, 7200))
    if setup == "shared":
        w.run(_add_panel(w, P3, SHARED_IP))
        w.run(_add_panel(w, P4, SHARED_IP))
    ip = {"p1": P1_IP, "p2": P2_IP, "shared": SHARED_IP, "elsewhere": "10.20.30.99"}[ip_of]
    with caplog.at_level(logging.INFO, logger="panel_principal"):
        user = _auth_as(w, monkeypatch, panel, ip)
        user2 = _auth_as(w, monkeypatch, panel, ip)                          # inside the throttle window: no second line
    assert user["panel_id"] == panel and user2["panel_id"] == panel          # authentication unaffected
    lines = _proof_lines(caplog)
    assert lines == [f"PANEL_ADDRESS_PROOF panel={panel} {expect}"], lines
    every = " ".join(r.getMessage() for r in caplog.records)
    for canary in (P1_IP, P2_IP, SHARED_IP, "10.20.30.99", "tok-canary-9f3e"):  # no address or token text in ANY line
        assert canary not in every, canary


def test_the_startup_line_reports_whether_each_active_panel_has_a_registered_address(world, caplog):
    import logging

    import panel_principal

    w = world

    async def no_address_panel():
        async with w.ctx() as db:
            await db.execute("INSERT INTO panels (panel_id, name, is_active) VALUES ('panel-noaddr', 'x', 1)")
            await db.execute("INSERT INTO panels (panel_id, name, ip_address, is_active) VALUES ('panel-off', 'x', '10.9.9.9', 0)")
            await db.commit()
    w.run(no_address_panel())

    async def go():
        async with w.ctx() as db:
            return await panel_principal.log_registered_addresses(db)

    with caplog.at_level(logging.INFO, logger="panel_principal"):
        assert w.run(go()) == 3                                              # the active ones only
    assert sorted(_proof_lines(caplog)) == sorted([f"PANEL_ADDRESS_PROOF panel={P1} registered_address_set=yes",
                                                   f"PANEL_ADDRESS_PROOF panel={P2} registered_address_set=yes",
                                                   "PANEL_ADDRESS_PROOF panel=panel-noaddr registered_address_set=no"])
    assert not any(ip in m for m in _proof_lines(caplog) for ip in (P1_IP, P2_IP, "10.9.9.9"))


def test_a_logging_failure_never_affects_the_authentication_result(world, monkeypatch):
    import db_pool
    import panel_principal

    w = world
    monkeypatch.setattr(db_pool, "get_db_ctx", w.ctx)
    monkeypatch.setattr(panel_principal, "_seen_written", {})

    class _Boom:
        def info(self, *_a, **_k):
            raise RuntimeError("log sink down")

        warning = info

    monkeypatch.setattr(panel_principal, "logger", _Boom())
    user = _auth_as(w, monkeypatch, P1, P1_IP)
    assert user == {"user_id": "guest", "role": "guest", "panel_id": P1}
    assert _proves(w, KIOSK(P1), P1) is True                                  # the stamp still landed despite the log failure

    def boom(*_a, **_k):
        raise RuntimeError("stamp failed")
    monkeypatch.setattr(panel_principal, "note_credentialed_seen", boom)
    assert _auth_as(w, monkeypatch, P1, P1_IP) == {"user_id": "guest", "role": "guest", "panel_id": P1}



def test_negative_control_address_proof_serving_a_marked_row_is_what_the_matrix_forbids(world):
    """The previous decision treated an address like a credential: the credential branch of the predicate, for the kiosk
    proven only by its address, selects another member's marked row - the cell the truth table now forbids."""
    w = world
    w.run(_age_session(w, 3600))
    ids = _seed_matrix(w)

    async def with_branch(credential):
        async with w.ctx() as db:
            cur = await db.execute("SELECT id FROM ui_actions WHERE " + ui_orchestrator.served_to_poll_sql(credential),
                                   ui_orchestrator.served_to_poll_params(P1, "", credential, True))
            return {r["id"] for r in await cur.fetchall()}

    assert ids["marked_in"] in w.run(with_branch(True))                        # old: address == credential -> served
    assert ids["marked_in"] not in w.run(with_branch(False))                   # the address branch never reaches it
    assert ids["marked_in"] not in _read(w, GUEST, KIOSK(P1))                  # and the real decision picks the latter



# -- THE invariant, absolute: a member's ordinary rows are read / acked / expired / superseded only by a caller whose own
# identity is that member; no proof of any kind grants another member's. Proof only ADDS rows addressed to the panel: an
# address the guest rows, a credential the guest rows plus marked voice rows inside the window. Computed independently here.

A, B, C = HOLDER, CHILD, OTHER                       # A signed in at P1; B bound to P1; C a member with no binding


def _make_req(proof):
    return {"none": ELSEWHERE, "address": KIOSK(P1), "credential": KIOSK_CRED(P1),
            "address_via_tunnel": VIA_TUNNEL(KIOSK(P1)), "credential_via_tunnel": VIA_TUNNEL(KIOSK_CRED(P1))}[proof]


def _make_user(identity):
    return GUEST if identity == "guest" else _MEMBER(identity)


async def _inv_row(w, owner, panel, kind, key, age_s, marked):
    """kind: 'plain' (an ordinary queued row), 'form' (a voice form - voice, never newest-wins), 'card' (a voice Skybridge
    card - newest-wins / supersede)."""
    import json

    action_type = {"plain": "panel_announce", "form": "panel_show_action_form", "card": "show_card"}[kind]
    payload = {"message": key} if kind == "plain" else {"source": "voice:skybridge", "data": {"k": key}}
    if marked:
        payload["_voice_panel"] = panel
    rid = uuid.uuid4().hex[:16]
    async with w.ctx() as db:
        await db.execute(
            "INSERT INTO ui_actions (id, user_id, panel_id, idempotency_key, action_type, payload, status, requested_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, (NOW() - (?::int * INTERVAL '1 second'))::TEXT)",
            (rid, owner, panel, key, action_type, json.dumps(payload), "api" if kind == "plain" else "voice", age_s))
        await db.commit()
    return rid


def _expected(identity, proof, holder_stale, row):
    """The invariant, computed independently of the service: may this caller reach this row?"""
    owner, panel, marked, in_window = row
    if proof.endswith("_via_tunnel"):
        proof = "none"                                   # through the public tunnel nothing proves the panel
    authorised = identity in (A, B) or (identity == "guest" and holder_stale)          # C is bound to nothing: 403
    if not authorised or panel != P1:
        return False
    if owner == identity and identity != "guest":
        return True                                                                    # its own rows, whatever the proof
    if owner == "guest" and proof in ("address", "credential"):
        return True                                                                    # the panel's guest rows, with any proof
    return proof == "credential" and marked and in_window                              # a marked voice row, by credential only


_INV_CALLERS = [(i, p, st) for i in ("guest", A, B, C)
                for p in ("none", "address", "credential", "address_via_tunnel", "credential_via_tunnel") for st in (False, True)]


@pytest.mark.parametrize("identity,proof,holder_stale", _INV_CALLERS,
                         ids=[f"{i}-{p}-{'stale' if st else 'fresh'}" for i, p, st in _INV_CALLERS])
def test_the_invariant_for_read_ack_expire_and_supersede(world, identity, proof, holder_stale):
    from fastapi import HTTPException

    w = world
    if holder_stale:
        w.run(_age_session(w, 3600))
    owners = [(A, P1), (B, P1), ("guest", P1), ("guest", P2)]
    reads = {}                                                       # read / ack rows: forms (marked) and plain rows (unmarked)
    for owner, panel in owners:
        for marked in (False, True):
            for in_window in (True, False):
                key = f"r-{owner}-{panel}-{int(marked)}-{int(in_window)}"
                rid = w.run(_inv_row(w, owner, panel, "form" if marked else "plain", key, 5 if in_window else 600, marked))
                reads[rid] = (owner, panel, marked, in_window)
    expires = {w.run(_inv_row(w, owner, panel, "plain", f"x-{owner}-{panel}", 7200, False)): (owner, panel) for owner, panel in owners}
    supers = {}
    for owner, panel in owners:                                      # an older and a newer voice card of each owner
        old = w.run(_inv_row(w, owner, panel, "card", f"s-old-{owner}-{panel}", 30, False))
        w.run(_inv_row(w, owner, panel, "card", f"s-new-{owner}-{panel}", 5, False))
        supers[old] = (owner, panel)
    user, req = _make_user(identity), _make_req(proof)
    try:
        got = {a["id"] for a in w.poll(P1, user, req)["actions"]}
    except HTTPException:
        got = set()
    for rid, row in reads.items():                                                     # READ
        assert (rid in got) is _expected(identity, proof, holder_stale, row), ("read", identity, proof, holder_stale, row)
    for rid, (owner, panel) in expires.items():                                       # EXPIRE (by this poll)
        status = _row_status(w, rid)
        assert (status == "failed") is _expected(identity, proof, holder_stale, (owner, panel, False, True)), \
            ("expire", identity, proof, holder_stale, owner, panel, status)
    for rid, (owner, panel) in supers.items():                                        # SUPERSEDE (by this poll)
        status = _row_status(w, rid)
        assert (status == "skipped") is _expected(identity, proof, holder_stale, (owner, panel, False, True)), \
            ("supersede", identity, proof, holder_stale, owner, panel, status)
    for rid, row in reads.items():                                                     # ACK (the row's owner, or what it reads)
        owner = row[0]
        may = _expected(identity, proof, holder_stale, row) or (identity != "guest" and owner == identity)
        ok = w.ack(rid, user, P1, req).get("status") == "ok"
        assert ok is may, ("ack", identity, proof, holder_stale, row)


def _row_status(w, rid):
    return w.fetch("SELECT status FROM ui_actions WHERE id = $1", rid)[0]["status"]


# -- a guest polling a panel whose signed-in member has gone stale (allowed, so the kiosk can reclaim it) ---------------------

_GUEST_REQS = {"unproven": lambda: ELSEWHERE, "address": lambda: KIOSK(P1), "credential": lambda: KIOSK_CRED(P1)}


def _stale_owner_world(w):
    """HOLDER's sign-in at P1 is stale and their ordinary row is still queued; one guest row is addressed to the panel."""
    w.run(_age_session(w, 3600))
    return w.run(_inv_row(w, HOLDER, P1, "plain", "owners-row", 5, False)), w.run(_inv_row(w, "guest", P1, "plain", "guest-row", 5, False))


@pytest.mark.parametrize("proof", sorted(_GUEST_REQS))
def test_a_guest_poll_never_serves_the_stale_owners_queue(world, proof):
    w = world
    owners, guests = _stale_owner_world(w)
    got = [a["id"] for a in w.poll(P1, GUEST, _GUEST_REQS[proof]())["actions"]]
    assert got == ([] if proof == "unproven" else [guests])               # the guest row with proof; never the owner's
    assert _row_status(w, owners) == "queued"
    assert owners in [a["id"] for a in w.poll(P1, _MEMBER(HOLDER), ELSEWHERE)["actions"]]   # the row WAS servable: to its owner


@pytest.mark.parametrize("proof", sorted(_GUEST_REQS))
def test_negative_control_without_the_ownership_predicate_the_stale_owners_row_is_served(world, monkeypatch, proof):
    """The same guest poll through the real route with the ownership condition removed from its predicate (same parameters)."""
    w = world
    owners, _guests = _stale_owner_world(w)

    def panel_only(credential):
        unused = ["text", "boolean"] + (["text", "int"] if credential else [])
        return "panel_id = ? AND " + " AND ".join(f"CAST(? AS {t}) IS NOT NULL" for t in unused)
    monkeypatch.setattr(ui_actions, "served_to_poll_sql", panel_only)
    assert owners in [a["id"] for a in w.poll(P1, GUEST, _GUEST_REQS[proof]())["actions"]]


def test_named_a_different_bound_member_at_the_panel_address_reaches_none_of_the_holders_rows(world):
    """B, bound to the panel, polls from its fresh unique registered address while A is signed in there: none of A's rows -
    marked or not, inside or outside the window - is read, acknowledged, expired or superseded by B."""
    w = world
    a_rows = [w.run(_inv_row(w, A, P1, "plain", "a-plain", 5, False)),
              w.run(_inv_row(w, A, P1, "form", "a-marked-in", 5, True)),
              w.run(_inv_row(w, A, P1, "form", "a-marked-out", 600, True))]
    a_old = w.run(_inv_row(w, A, P1, "plain", "a-old", 7200, False))
    a_card_old = w.run(_inv_row(w, A, P1, "card", "a-card-old", 30, False))
    w.run(_inv_row(w, A, P1, "card", "a-card-new", 5, False))
    b_row = w.run(_inv_row(w, B, P1, "plain", "b-own", 5, False))
    got = {a["id"] for a in w.poll(P1, _MEMBER(B), KIOSK(P1))["actions"]}
    assert got & set(a_rows) == set() and b_row in got                               # its own row, none of A's
    assert _row_status(w, a_old) == "queued" and _row_status(w, a_card_old) == "queued"   # not expired, not superseded
    for rid in a_rows:
        assert w.ack(rid, _MEMBER(B), P1, KIOSK(P1))["status"] == "already_acked"
        assert _row_status(w, rid) == "queued"


def test_negative_control_the_holders_mailbox_chosen_on_bs_behalf_serves_as_rows(world):
    """The previous decision used the panel session's holder as the mailbox for any address-proven poller: for B that is A, and
    the predicate then selects A's row - the cell the invariant forbids."""
    w = world
    a_row = w.run(_inv_row(w, A, P1, "plain", "a-plain", 5, False))

    mailbox = w.run(_old_mailbox(w, _MEMBER(B)))                                       # chosen ON B'S BEHALF

    async def old():
        async with w.ctx() as db:
            cur = await db.execute("SELECT id FROM ui_actions WHERE panel_id = ? AND (user_id = ? OR user_id = 'guest')",
                                   (P1, mailbox))
            return {r["id"] for r in await cur.fetchall()}

    old_rows = w.run(old())
    assert mailbox == A and a_row in old_rows                                         # old: B reaches A's row
    for req in (KIOSK(P1), KIOSK_CRED(P1)):                                           # the invariant: never, by any proof
        assert a_row not in {a["id"] for a in w.poll(P1, _MEMBER(B), req)["actions"]}
        assert w.ack(a_row, _MEMBER(B), P1, req)["status"] == "already_acked"
    assert _row_status(w, a_row) == "queued"


def _as_rows(w):
    """A's rows at P1: ordinary, marked out of the window, too old, an older and a newer voice card; and one marked in it."""
    return types.SimpleNamespace(
        plain=w.run(_inv_row(w, A, P1, "plain", "a-plain", 5, False)),
        marked_out=w.run(_inv_row(w, A, P1, "form", "a-marked-out", 600, True)),
        old=w.run(_inv_row(w, A, P1, "plain", "a-old", 7200, False)),
        card_old=w.run(_inv_row(w, A, P1, "card", "a-card-old", 30, False)),
        card_new=w.run(_inv_row(w, A, P1, "card", "a-card-new", 5, False)),
        marked_in=w.run(_inv_row(w, A, P1, "form", "a-marked-in", 5, True)))


def test_named_another_bound_member_with_the_kiosk_credential_reaches_none_of_the_holders_ordinary_rows(world):
    """B's own session plus the panel's kiosk credential while A is signed in: none of A's ordinary rows is read, acknowledged,
    expired or superseded; A's voice row marked for this panel inside the window, and B's own row, are served."""
    w = world
    a = _as_rows(w)
    b_row = w.run(_inv_row(w, B, P1, "plain", "b-own", 5, False))
    b_old = w.run(_inv_row(w, B, P1, "plain", "b-old", 7200, False))
    got = {x["id"] for x in w.poll(P1, _MEMBER(B), KIOSK_CRED(P1))["actions"]}
    assert got == {a.marked_in, b_row}
    ordinary = (a.plain, a.marked_out, a.old, a.card_old, a.card_new)
    assert [_row_status(w, r) for r in ordinary] == ["queued"] * 5                     # none expired, none superseded
    assert _row_status(w, b_old) == "failed"                                           # its own stale row is tidied
    for rid in ordinary:
        assert w.ack(rid, _MEMBER(B), P1, KIOSK_CRED(P1))["status"] == "already_acked"
    assert [_row_status(w, r) for r in ordinary] == ["queued"] * 5
    assert w.ack(a.marked_in, _MEMBER(B), P1, KIOSK_CRED(P1))["status"] == "ok"
    assert w.ack(b_row, _MEMBER(B), P1, KIOSK_CRED(P1))["status"] == "ok"


def test_named_the_signed_in_member_with_the_kiosk_credential_reaches_their_own_rows(world):
    w = world
    a = _as_rows(w)
    got = {x["id"] for x in w.poll(P1, _MEMBER(A), KIOSK_CRED(P1))["actions"]}
    assert got == {a.plain, a.marked_out, a.marked_in, a.card_new}
    assert _row_status(w, a.old) == "failed" and _row_status(w, a.card_old) == "skipped"
    for rid in (a.plain, a.marked_out, a.marked_in, a.card_new):
        assert w.ack(rid, _MEMBER(A), P1, KIOSK_CRED(P1))["status"] == "ok"



# -- the push channel keeps main's address rule; queue delivery and the voice grant use the strict proof -----------------------

def test_push_admission_is_mains_for_a_stale_and_a_shared_address(world, monkeypatch):
    w = world
    w.run(_set_seen(w, P1, 7200))
    assert _push_admits(w, KIOSK(P1), P1, monkeypatch)                         # stale: admitted, as on main
    w.run(_add_panel(w, P3, SHARED_IP))
    w.run(_add_panel(w, P4, SHARED_IP))
    assert _push_admits(w, _Req(SHARED_IP), P3, monkeypatch)                   # shared: admitted, as on main
    assert not _push_admits(w, ELSEWHERE, P1, monkeypatch)                     # an unregistered address: refused, as on main


def test_scan_the_push_admission_path_never_calls_the_strict_proof():
    import ast
    import inspect

    import main
    import panel_principal

    for fn in (main._panel_push_proven, main.websocket_push):
        names = {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", None)
                 for n in ast.walk(ast.parse(inspect.getsource(fn).lstrip()))}
        assert "request_is_this_panel_strict" not in names and "request_proof" not in names, fn.__name__
    src = inspect.getsource(panel_principal.request_is_this_panel)
    assert "_panel_alone_at_fresh_address" not in src and "_panel_at_address" in src     # main's lookup, unchanged
    import routers.ui_actions as uia
    import voice_grant

    assert "request_proof" in inspect.getsource(uia._poll_scope)                # the queue: strict
    assert "request_is_this_panel_strict" in inspect.getsource(voice_grant.upgrade)   # the voice grant: strict


# -- the stamp never holds up authentication --------------------------------------------------------------------------------

def test_a_hanging_pool_leaves_authentication_unchanged_and_the_stamp_is_cancelled_at_its_timeout(world, monkeypatch, caplog):
    import contextlib
    import logging
    import time

    import db_pool
    import panel_principal

    w = world
    monkeypatch.setattr(panel_principal, "_seen_written", {})
    monkeypatch.setattr(panel_principal, "_SEEN_TIMEOUT_S", 0.3)
    hung = []

    @contextlib.asynccontextmanager
    async def hanging():
        hung.append(1)
        await asyncio.sleep(3600)                                              # a pool that never hands out a connection
        yield None

    monkeypatch.setattr(db_pool, "get_db_ctx", hanging)
    import auth
    from routers import panel_auth

    async def verified(raw):
        return {"user_id": "guest", "role": "guest", "panel_id": P1}
    monkeypatch.setattr(panel_auth, "_resolve_device_token_user", verified)

    class _HttpReq(_Req):
        def __init__(self):
            super().__init__(P1_IP)
            self.headers = {**self.headers, "X-Device-Token": "tok"}
            self.url = types.SimpleNamespace(path="/api/voice/announcements")
            self.method = "GET"

    async def go():
        t0 = time.monotonic()
        user = await auth._resolve_current_user(_HttpReq())
        took = time.monotonic() - t0
        assert len(panel_principal._seen_tasks) == 1                          # one stamp in flight, not awaited by auth
        await panel_principal.wait_for_seen_stamps()
        return user, took

    with caplog.at_level(logging.WARNING, logger="panel_principal"):
        user, took = w.run(go())
    assert user == {"user_id": "guest", "role": "guest", "panel_id": P1}       # the auth result is identical
    assert took < 0.2, took                                                    # and it did not wait on the hung pool
    assert hung == [1] and panel_principal._seen_tasks == set()
    assert any("reason=timeout" in r.getMessage() for r in caplog.records)     # cancelled at its timeout, said as a code


def test_the_throttle_caps_stamps_in_flight(world, monkeypatch):
    import panel_principal

    w = world
    monkeypatch.setattr(panel_principal, "_seen_written", {})
    started = []

    async def slow(pid, ip):
        started.append(pid)
        await asyncio.sleep(0.05)
        return True
    monkeypatch.setattr(panel_principal, "_stamp_with_timeout", slow)

    async def burst():
        hits = [panel_principal.note_credentialed_seen(KIOSK(P1), P1) for _ in range(50)]   # one panel, a burst
        hits += [panel_principal.note_credentialed_seen(_Req(f"10.1.0.{i}"), f"p{i}") for i in range(20)]  # many panels
        in_flight = len(panel_principal._seen_tasks)
        await panel_principal.wait_for_seen_stamps()
        return hits, in_flight
    hits, in_flight = w.run(burst())
    assert hits[:50].count(True) == 1                                          # one panel: one stamp per window
    assert in_flight <= panel_principal._SEEN_MAX_TASKS and sum(hits) == in_flight   # never more than the cap in flight
    assert panel_principal.note_credentialed_seen(KIOSK(P1), P1) is False      # no running loop here: nothing started



# -- the public tunnel proves nothing: not a device token, not a kiosk credential, not an address -----------------------------

_PANEL_TOKEN = {"user_id": "guest", "role": "guest", "panel_id": P1}   # what auth makes of the panel's verified device token


def _tunnel_world(w):
    w.deliver(P1, CHILD, "t1")                                               # another member's marked card, inside the window
    card = _card_rows(w, P1)[0]["id"]
    # the rows this poll may tidy: the token's principal is guest-class (auth), so it owns nothing and
    # its proof adds the panel's GUEST rows - never the signed-in member's
    old = w.run(_inv_row(w, "guest", P1, "plain", "guest-old", 7200, False))
    s_old = w.run(_inv_row(w, "guest", P1, "card", "g-card-old", 30, False))
    w.run(_inv_row(w, "guest", P1, "card", "g-card-new", 5, False))
    return card, old, s_old


def test_a_valid_token_through_the_tunnel_gets_nothing_under_the_default(world, monkeypatch):
    w = world
    monkeypatch.delenv("ZOE_PANEL_TOKEN_VIA_CF", raising=False)
    card, old, s_old = _tunnel_world(w)
    holders = w.run(_inv_row(w, HOLDER, P1, "plain", "holder-old", 7200, False))   # the signed-in member's: never this poll's
    remote = VIA_TUNNEL(_Req("203.0.113.7"))
    assert w.poll(P1, dict(_PANEL_TOKEN), remote)["actions"] == []          # no marked row, no holder row
    assert w.ack(card, dict(_PANEL_TOKEN), P1, remote)["status"] == "already_acked"
    assert _row_status(w, old) == "queued" and _row_status(w, s_old) == "queued"   # nothing expired or superseded
    local = w.poll(P1, dict(_PANEL_TOKEN), _LOCAL)["actions"]               # the same token at home: the panel
    assert card in [a["id"] for a in local]
    assert _row_status(w, old) == "failed" and _row_status(w, s_old) == "skipped"
    assert _row_status(w, holders) == "queued"


def test_the_escape_hatch_lets_a_token_count_through_the_tunnel_as_documented(world, monkeypatch):
    w = world
    monkeypatch.setenv("ZOE_PANEL_TOKEN_VIA_CF", "panel")                    # the operator's explicit escape hatch
    card, _old, _s = _tunnel_world(w)
    assert card in [a["id"] for a in w.poll(P1, dict(_PANEL_TOKEN), VIA_TUNNEL(_Req("203.0.113.7")))["actions"]]
    w.run(_age_session(w, 3600))
    assert w.poll(P1, GUEST, VIA_TUNNEL(KIOSK_CRED(P1)))["actions"] == []    # it never extends to a kiosk credential ...
    assert w.poll(P1, GUEST, VIA_TUNNEL(KIOSK(P1)))["actions"] == []         # ... or an address
    monkeypatch.setenv("ZOE_PANEL_TOKEN_VIA_CF", "panle")                    # anything but the exact word: the default
    assert w.poll(P1, dict(_PANEL_TOKEN), VIA_TUNNEL(_Req("203.0.113.7")))["actions"] == []


def test_scan_poll_scope_takes_its_proof_only_from_request_proof():
    import ast
    import inspect

    src = inspect.getsource(ui_actions._poll_scope)
    tree = ast.parse(src.lstrip())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "request_proof"]
    assert len(calls) == 1 and any(isinstance(a, ast.Name) and a.id == "user" for a in calls[0].args)
    assert ".get(\"panel_id\")" not in src and "'panel_id'" not in src           # no proof from the principal's panel_id alone


def test_negative_control_without_the_tunnel_check_the_remote_token_is_served(world, monkeypatch):
    import panel_principal

    w = world
    monkeypatch.delenv("ZOE_PANEL_TOKEN_VIA_CF", raising=False)
    card, _old, _s = _tunnel_world(w)
    monkeypatch.setattr(panel_principal, "_via_public_tunnel", lambda request: False)   # the check skipped
    assert card in [a["id"] for a in w.poll(P1, dict(_PANEL_TOKEN), VIA_TUNNEL(_Req("203.0.113.7")))["actions"]]
