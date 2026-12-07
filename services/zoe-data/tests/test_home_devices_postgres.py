"""Who may use a device, saved on REAL PostgreSQL (``home_devices.UPSERT``, ``rooms.MOVE_DEVICE``): what the ci_safe sqlite
fakes in ``test_home_devices.py`` can only imitate. Production runs each statement on its own (``db_pool.AsyncpgCompat``:
autocommit, ``commit`` a no-op), so a save made of two statements (a DELETE, then an INSERT) has a moment with NO saved setting,
which reads as the kind's default (an adults-only lamp as for everyone), and two saves of one new device race to a duplicate
key. Pinned here: one statement per save, on the real database, under a reader polling on another connection and under two
writers at once.

Opt-in: set ``ZOE_TEST_PG_URL`` to a SCRATCH database migrated to head (never the live one; CI's service container is picked up
via ``POSTGRES_URL`` when ``CI`` is set). Not ``ci_safe`` (the slim lane has no database); skips cleanly without one;
``ZOE_REQUIRE_PG_TESTS`` makes a missing URL a failure. Invented entity ids and rooms, removed in teardown."""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

import db_pool
import home_devices
import kernel_door
from routers import rooms

URL = os.environ.get("ZOE_TEST_PG_URL") or (os.environ.get("POSTGRES_URL") if os.environ.get("CI") else None)
REQUIRED = bool(os.environ.get("ZOE_REQUIRE_PG_TESTS"))
if REQUIRED:
    assert URL, "ZOE_REQUIRE_PG_TESTS is set but no scratch PostgreSQL URL (ZOE_TEST_PG_URL) was supplied"
    import asyncpg
else:
    asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(not URL, reason="no scratch PostgreSQL (ZOE_TEST_PG_URL)")


@pytest.fixture
async def world(monkeypatch):
    monkeypatch.delenv("ZOE_OS_HOME", raising=False)          # the kernel's door off: these tests are about the write itself
    tag = uuid.uuid4().hex[:10]
    conns = [await asyncpg.connect(URL) for _ in range(3)]
    lamp, rooms_ = f"light.pgtest_{tag}_lamp", (f"pgtest-{tag}-a", f"pgtest-{tag}-b")
    for rid in rooms_:
        await conns[0].execute("INSERT INTO rooms (id, name, slug) VALUES ($1, $1, $1)", rid)
    dbs = [db_pool.AsyncpgCompat(c) for c in conns]
    yield type("W", (), {"tag": tag, "conns": conns, "dbs": dbs, "lamp": lamp, "rooms": rooms_})
    await conns[0].execute("DELETE FROM home_devices WHERE entity_id LIKE $1", f"%pgtest_{tag}%")
    await conns[0].execute("DELETE FROM room_devices WHERE entity_id LIKE $1", f"%pgtest_{tag}%")
    for rid in rooms_:
        await conns[0].execute("DELETE FROM rooms WHERE id = $1", rid)
    for c in conns:
        await c.close()


async def _save(db, entity_id, **change):
    with kernel_door.request_scope():
        return await home_devices.set_facts(db, entity_id, actor="pgtest-adult", **change)


async def test_the_one_statement_save_inserts_then_replaces_on_postgresql(world):
    assert await _save(world.dbs[0], world.lamp, who="adults") == ("light", "adults")
    assert await _save(world.dbs[0], world.lamp, who="household") == ("light", "household")
    rows = await world.conns[1].fetch("SELECT kind, who FROM home_devices WHERE entity_id = $1", world.lamp)
    assert [(r["kind"], r["who"]) for r in rows] == [("light", "household")]


async def test_a_reader_never_sees_the_setting_missing_while_it_is_changed(world):
    """Forty saves flipping an adults-only lamp between adults and the household, a reader on another connection polling the
    row the whole time: it is ALWAYS there. Control run: ``delete_then_insert`` (the save as a DELETE then an INSERT) -> the
    reader catches the gap and ``missing`` is not 0."""
    await _save(world.dbs[0], world.lamp, who="adults")
    done, missing, reads = asyncio.Event(), 0, 0

    async def reader():
        nonlocal missing, reads
        while not done.is_set():
            row = await world.conns[1].fetchrow("SELECT who FROM home_devices WHERE entity_id = $1", world.lamp)
            reads += 1
            missing += row is None

    async def writer():
        try:
            for i in range(40):
                await _save(world.dbs[0], world.lamp, who=("household", "adults")[i % 2])
        finally:
            done.set()

    await asyncio.wait_for(asyncio.gather(reader(), writer()), 60)
    assert reads > 0 and missing == 0, (reads, missing)


async def test_two_saves_of_one_new_device_at_once_both_land_and_leave_one_row(world):
    """Two adults save one device nobody has set yet, at the same moment, on two connections: no duplicate-key error, one
    row, one of the two settings. Twelve rounds: one race can be won by luck, twelve cannot."""
    for n in range(12):
        eid = f"switch.pgtest_{world.tag}_{n}"
        a, b = await asyncio.wait_for(asyncio.gather(_save(world.dbs[0], eid, kind="light", who="everyone"),
                                                     _save(world.dbs[1], eid, kind="plug", who="household")), 20)
        rows = await world.conns[2].fetch("SELECT kind, who FROM home_devices WHERE entity_id = $1", eid)
        assert len(rows) == 1 and (rows[0]["kind"], rows[0]["who"]) in {a, b}


async def test_a_room_move_is_one_statement_on_postgresql(world):
    """``rooms.MOVE_DEVICE``: a device placed, then moved, is in exactly one room after each, and never in none."""
    eid = f"light.pgtest_{world.tag}_moved"
    for rid in (*world.rooms, world.rooms[0]):
        await world.dbs[0].execute(rooms.MOVE_DEVICE, (rid, eid, 0))
        rows = await world.conns[1].fetch("SELECT room_id FROM room_devices WHERE entity_id = $1", eid)
        assert [r["room_id"] for r in rows] == [rid]
