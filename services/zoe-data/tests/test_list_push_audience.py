"""Who receives a spoken / brain-tool list change: a PRIVATE list's push goes to its owner's sockets only; a household list's push is
exactly what it was (``list_sharing.push_list_change``, behind ``POST /api/internal/broadcast``).

The real ``push.PushBroadcaster`` with fake sockets: two members' list pages and a wall panel. Control: the route's former unscoped
call, on the same sockets, does hand the private item's words to the other member. Invented names and ids only."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import sqlite3
from pathlib import Path

import pytest

import db_pool
import list_sharing
from push import PushBroadcaster
from test_forget_synthetic_users_row import _Sqlite

pytestmark = pytest.mark.ci_safe

OWNER, OTHER = "member-ari", "member-bo"
WORDS = "plumquat chutney"


def change(list_id, action="item_added"):
    return {"action": action, "list_id": list_id, "item": {"id": "I1", "text": WORDS}, "actor": OWNER}


class Socket:
    def __init__(self):
        self.got = []

    async def accept(self):
        return None

    async def send_json(self, message):
        if message["type"] != "connected":
            self.got.append(message)


@pytest.fixture
def house(tmp_path, monkeypatch):
    db = _Sqlite(str(tmp_path / "zoe.db"))
    db.conn.row_factory = sqlite3.Row
    db.conn.executescript(f"""
        CREATE TABLE lists (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, visibility TEXT NOT NULL, deleted INTEGER DEFAULT 0);
        INSERT INTO lists VALUES ('private', '{OWNER}', 'personal', 0), ('shared', '{OWNER}', 'family', 0), ('odd', '{OWNER}', 'x', 0);
    """)

    @contextlib.asynccontextmanager
    async def ctx():
        yield db
    monkeypatch.setattr(db_pool, "get_db_ctx", ctx)

    async def connect():
        bc, socks = PushBroadcaster(), {k: Socket() for k in ("owner", "owner_by_push", "other", "nobody", "panel")}
        await bc.connect(socks["owner"], "lists", user_id=OWNER)
        await bc.connect(socks["owner_by_push"], "lists", user_id=OWNER)
        await bc.connect(socks["other"], "lists", user_id=OTHER)
        await bc.connect(socks["nobody"], "lists")
        await bc.connect_panel(socks["panel"], "panel-1")
        return bc, socks
    return connect


def deliver(house, data, send=list_sharing.push_list_change):
    async def go():
        bc, socks = await house()
        await send(bc, "list_updated", data)
        return {k: s.got for k, s in socks.items()}
    return asyncio.run(go())


async def _former(bc, event_type, data):
    """What the route did before: one unscoped broadcast."""
    await bc.broadcast("lists", event_type, data)


@pytest.mark.parametrize("list_id", ["private", "odd"])
@pytest.mark.parametrize("action", ["item_added", "item_updated", "item_completed"])
def test_a_private_lists_change_reaches_its_owner_only(house, list_id, action):
    got = deliver(house, change(list_id, action))
    assert [k for k, v in got.items() if v] == ["owner", "owner_by_push"]
    assert got["owner"] == [{"type": "list_updated", "channel": "lists", "data": change(list_id, action), "sequence": 1}]


def test_control_the_former_push_gave_the_words_to_another_member(house):
    got = deliver(house, change("private"), _former)
    assert got["other"][0]["data"]["item"]["text"] == WORDS
    assert got["panel"] == []                     # a panel joins "all" and its own channel, never "lists"


@pytest.mark.parametrize("data", [change("shared"), change("shared", "item_completed"), {"action": "list_shared", "list_id": "shared"},
                                  {"action": "list_unshared", "list_id": "private"}])
def test_a_household_lists_push_is_exactly_what_it_was(house, data):
    """An un-share too: everyone else's page must drop the list, and that push carries no words."""
    now, before = deliver(house, data), deliver(house, data, _former)
    assert now == before and [k for k, v in now.items() if v] == ["owner", "owner_by_push", "other", "nobody"]


def test_words_cannot_ride_on_an_unshare(house):
    assert deliver(house, change("private", "list_unshared"))["other"] == []


def test_a_list_that_cannot_be_looked_up_is_pushed_to_nobody(house, monkeypatch, caplog):
    nobody = dict.fromkeys(("owner", "owner_by_push", "other", "nobody", "panel"), [])
    assert deliver(house, change("gone")) == nobody and deliver(house, {"item": {"text": WORDS}}) == nobody

    def broken():
        raise RuntimeError(f"down {WORDS}")
    monkeypatch.setattr(db_pool, "get_db_ctx", broken)
    assert deliver(house, change("shared")) == nobody
    assert "list push withheld" in caplog.text and WORDS not in caplog.text


def test_the_route_sends_every_lists_push_through_it():
    """Read from source (importing main starts the service's world): the lists branch returns before the unscoped broadcast."""
    tree = ast.parse((Path(list_sharing.__file__).parent / "main.py").read_text("utf-8"))
    route = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "internal_broadcast")
    branch = next(n for n in route.body if isinstance(n, ast.If))
    assert ast.unparse(branch.test) == "channel == 'lists'" and isinstance(branch.body[-1], ast.Return)
    assert "list_sharing.push_list_change(broadcaster, event_type, data)" in ast.unparse(branch)
    after = route.body[route.body.index(branch) + 1]
    assert ast.unparse(after) == "await broadcaster.broadcast(channel, event_type, data)"     # every other channel: unchanged
