"""A write that happened is never followed by "try again" (``honest_fallback.py``, ``ZOE_TURN_HONEST_FALLBACK``).

Driven through the real seam (``brain_dispatch.brain_streaming`` / ``brain_oneshot`` on a fake zoe-core lane, the write-claim
guard live) and the voice route's helper (``honest_fallback.voice_line``). Rows are read through a fake DB handle. Invented ids
and words only.

Negative controls, each run for real (code broken, test seen failing, code restored):
  C1 ``brain_dispatch._honest_guarded`` / ``_honest_text`` return the reply untouched -> the list-add, maybe-partial,
     several-receipts, timeout, unstamped and one-shot tests fail.
  C2 ``honest_fallback._turn_receipts`` keeps only receipts stamped with THIS turn (``r.turn == started.turn``) -> the
     unstamped-receipt test fails.
  C3 ``NAME_READ_BUDGET_S`` raised to 5 s -> the timeout test fails (it waits for the slow row and names it).
  C4 ``honest_fallback.enabled`` returns True -> the flag-off pin fails.
  C5 ``honest_reply`` returns the maybe line when there is no receipt and no write tool -> the no-receipt test fails.
  C6 ``_compose`` keeps only the first kind -> the several-receipts test fails.
  C7 ``write_tools_ran`` returns False -> the maybe-partial and voice-route tests fail.
  Cpieces: keep holding after the reply diverges from the sentinel -> the release-timing test fails.
  Cuser: ``l.user_id = ?`` replaced by ``? IS NOT NULL`` in the list read (real SQLite) -> the other-user test fails.
  Cturn: ``write_receipts.since`` ignores ``turn`` -> the unstamped test's other-turn assertion fails.
  C1v: ``voice_line`` returns None -> the voice-route test fails.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import time
from contextlib import asynccontextmanager

import sqlite3

import pytest

pytestmark = pytest.mark.ci_safe  # no DB (a fake handle), no sidecar, no network

import brain_dispatch as bd
import honest_fallback as hf
import voice_phrases as vp
import write_receipts as wr

UID = "member-test-7"
UNREACHABLE = vp.say("brain_unreachable")
LOST = vp.say("honest_lost_rest")


def _tool(name: str, phase: str = "start", **args) -> str:
    ev = {"phase": phase, "id": f"tc-{name}", "name": name}
    if phase == "args":
        ev["args"] = args
    return "__TOOL__:" + json.dumps(ev)


class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _FakeDB:
    """Rows by id; a row is returned only when the query's user param matches its owner (the 'for that user' scope)."""

    def __init__(self, rows: dict, delay: float = 0.0):
        self.rows, self.delay, self.calls = rows, delay, []

    async def execute(self, sql, params):
        self.calls.append((sql, params))
        if self.delay:
            await asyncio.sleep(self.delay)
        row_id, user = params
        hit = self.rows.get(row_id)
        return _Cursor(hit[1] if hit and hit[0] == user else None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    monkeypatch.setenv("ZOE_TURN_HONEST_FALLBACK", "1")
    wr.reset()
    hf.reset()
    yield
    wr.reset()
    hf.reset()


# The two list tables with the real columns (alembic 0001_initial_schema; server defaults dropped, they are Postgres-only).
_LIST_TABLES = (
    "CREATE TABLE lists (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, list_type TEXT NOT NULL DEFAULT "
    "'shopping', description TEXT, visibility TEXT NOT NULL DEFAULT 'family', deleted INTEGER DEFAULT 0, created_at TEXT, "
    "updated_at TEXT)",
    "CREATE TABLE list_items (id TEXT PRIMARY KEY, list_id TEXT NOT NULL, text TEXT NOT NULL, completed INTEGER DEFAULT 0, "
    "priority TEXT DEFAULT 'normal', category TEXT, quantity TEXT, sort_order INTEGER DEFAULT 0, parent_id TEXT, "
    "assigned_to TEXT, deleted INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)",
)


class _SqliteDB:
    """A real in-memory SQLite handle: the production SQL runs as written, so its WHERE clause is what decides."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        for ddl in _LIST_TABLES:
            self.conn.execute(ddl)

    async def execute(self, sql, params):
        return _Cursor(self.conn.execute(sql, params).fetchone())


@pytest.fixture
def sqldb(monkeypatch):
    real = _SqliteDB()

    @asynccontextmanager
    async def _open():
        yield real

    monkeypatch.setattr(hf, "_open_db", _open)
    yield real
    real.conn.close()


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDB({})

    @asynccontextmanager
    async def _open():
        yield fake

    monkeypatch.setattr(hf, "_open_db", _open)
    return fake


@pytest.fixture
def lane(monkeypatch):
    """A fake zoe-core lane: ``box['writes']`` are recorded mid-turn (in the turn's own context unless ``unstamped``), then
    ``box['deltas']`` are streamed."""
    import zoe_core_client

    monkeypatch.setenv("ZOE_USE_CORE_BRAIN", "true")
    monkeypatch.setenv("ZOE_BRAIN_BACKEND", "core")
    box = {"deltas": [], "writes": [], "unstamped": False}

    def _write():
        for kind, rid in box["writes"]:
            if box["unstamped"]:      # a brain TOOL write: a separate request, no turn context (write_receipts docstring)
                contextvars.Context().run(wr.record, UID, kind, rid, "intent_dispatch")
            else:
                wr.record(UID, kind, rid, "tool")

    async def fake_stream(msg, sid, uid="", **kw):
        for d in box["deltas"]:
            if d is _WRITE:
                _write()
                continue
            if callable(d):           # something that happens mid-turn (e.g. another turn writes), after this turn began
                d()
                continue
            yield d

    async def fake_oneshot(msg, sid, uid="", **kw):
        _write()
        return "".join(d for d in box["deltas"] if isinstance(d, str) and not d.startswith("__"))

    monkeypatch.setattr(zoe_core_client, "run_zoe_core_streaming", fake_stream)
    monkeypatch.setattr(zoe_core_client, "run_zoe_core", fake_oneshot)
    return box


_WRITE = object()


async def _collect(it) -> list:
    return [d async for d in it]


def _text(deltas: list) -> str:
    return "".join(d for d in deltas if not d.startswith(("__TOOL__:", "__THINKING__:")))


# ── the statement ───────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [[], [UNREACHABLE]], ids=["empty", "unreachable"])
async def test_empty_or_unreachable_reply_after_a_list_add_names_the_item(lane, db, tail):
    """Control C1 (``_honest_guarded`` returns ``inner``): the reply is empty / the try-again sentinel again, and this fails."""
    db.rows["item-oat-1"] = (UID, {"name": "oat milk", "target": "Shopping"})
    lane["deltas"] = [_tool("add_to_list"), _WRITE, *tail]
    lane["writes"] = [("list", "item-oat-1")]
    out = await _collect(bd.brain_streaming("put oat milk on the list", "sess-1", UID))
    text = _text(out)
    assert text == f"I added oat milk to your shopping list. {LOST}"
    assert "try" not in text.lower()
    assert out[0].startswith("__TOOL__:")           # the tool sentinel still passes, in order
    assert db.calls and db.calls[0][1] == ("item-oat-1", UID)   # read for THAT user


@pytest.mark.asyncio
async def test_fallback_with_no_receipt_is_unchanged(lane, db):
    """Control C5 (a no-receipt, no-tool turn gets the maybe line): the sentinel is replaced and this fails."""
    lane["deltas"] = [UNREACHABLE]
    assert _text(await _collect(bd.brain_streaming("what's the time", "sess-1", UID))) == UNREACHABLE
    lane["deltas"] = [_tool("show_list"), UNREACHABLE]       # a READ tool ran: still unchanged
    assert _text(await _collect(bd.brain_streaming("what's on the list", "sess-1", UID))) == UNREACHABLE
    lane["deltas"] = []
    assert await _collect(bd.brain_streaming("hm", "sess-1", UID)) == []
    assert db.calls == []


@pytest.mark.asyncio
async def test_a_real_reply_passes_in_its_own_pieces(lane, db):
    """The success path is untouched, including a reply that starts like the sentinel and then diverges, after a write
    (the TIMING of the release is pinned by the next test, whose control is Cpieces)."""
    lane["writes"] = [("list", "item-oat-1")]
    pieces = ["Sorry, I had ", "to think. ", _tool("add_to_list"), _WRITE, "Oat milk's on the list."]
    lane["deltas"] = pieces
    out = await _collect(bd.brain_streaming("add oat milk", "sess-1", UID))
    assert _text(out) == "Sorry, I had to think. Oat milk's on the list."
    lane["deltas"] = [UNREACHABLE + " ", "Actually, never mind."]
    assert _text(await _collect(bd.brain_streaming("add oat milk", "sess-1", UID))) == UNREACHABLE + " Actually, never mind."


@pytest.mark.asyncio
async def test_a_diverging_reply_is_released_at_once_not_at_the_end():
    """The hold lasts only while the reply is a prefix of the sentinel: the delta that diverges goes out (with what was held)
    before the next one is even produced. Control Cpieces (keep holding after divergence): "to think" arrives only after
    " a while" was produced, and this fails."""
    produced: list = []

    async def inner():
        for d in ("Sorry, I had ", "to think", " a while"):
            produced.append(d)
            yield d

    started = wr.begin()
    seen = []
    async for d in hf.guard_stream(inner(), UID, started, "sess-p"):
        seen.append((d, tuple(produced)))
    assert seen == [("Sorry, I had ", ("Sorry, I had ", "to think")), ("to think", ("Sorry, I had ", "to think")),
                    (" a while", ("Sorry, I had ", "to think", " a while"))]


@pytest.mark.asyncio
async def test_a_write_tool_with_no_receipt_says_it_may_have_happened(lane, db):
    """Control C7 (``write_tools_ran`` returns False): the try-again sentinel stands and this fails."""
    lane["deltas"] = [_tool("add_reminder"), _tool("add_reminder", "args", title="x"), UNREACHABLE]
    text = _text(await _collect(bd.brain_streaming("remind me", "sess-1", UID)))
    assert text == vp.say("turn_maybe_partial")
    assert "try again" not in text.lower()
    # a grouped tool counts only for its write action
    lane["deltas"] = [_tool("people", "args", action="search", query="x"), UNREACHABLE]
    assert _text(await _collect(bd.brain_streaming("who is x", "sess-1", UID))) == UNREACHABLE
    lane["deltas"] = [_tool("people", "args", action="create", relationship="friend"), UNREACHABLE]
    assert _text(await _collect(bd.brain_streaming("add x", "sess-1", UID))) == vp.say("turn_maybe_partial")


@pytest.mark.asyncio
async def test_several_receipts_become_one_joined_line(lane, db):
    """Control C6 (``_compose`` keeps the first kind only): the switch and the reminder go unsaid and this fails."""
    db.rows.update({
        "item-a": (UID, {"name": "oat milk", "target": "shopping list"}),
        "item-b": (UID, {"name": "rye bread", "target": "shopping list"}),
        "rem-1": (UID, {"name": "water the ferns"}),
    })
    lane["deltas"] = [_tool("add_to_list"), _tool("home"), _tool("add_reminder"), _WRITE]
    lane["writes"] = [("list", "item-a"), ("list", "item-b"), ("device", "light.porch_lamp"), ("reminder", "rem-1")]
    text = _text(await _collect(bd.brain_streaming("do all that", "sess-1", UID)))
    assert text == ("I added oat milk and rye bread to your shopping list. I switched the porch lamp. "
                    f"I set your reminder: water the ferns. {LOST}")


@pytest.mark.asyncio
async def test_a_row_read_that_times_out_gives_the_kind_only_line(lane, db):
    """Control C3 (budget 5 s): the slow row is waited for and named, and this fails (text and elapsed)."""
    db.rows["item-slow"] = (UID, {"name": "oat milk", "target": "shopping"})
    db.delay = 1.0
    lane["deltas"] = [_tool("add_to_list"), _WRITE, UNREACHABLE]
    lane["writes"] = [("list", "item-slow")]
    t0 = time.monotonic()
    text = _text(await _collect(bd.brain_streaming("add oat milk", "sess-1", UID)))
    assert time.monotonic() - t0 < 0.7
    assert text == f"{vp.say('honest_list')} {LOST}"


@pytest.mark.asyncio
async def test_a_row_of_another_user_is_never_named(lane, sqldb):
    """The read is for THAT user: an item on another user's PERSONAL list reads as missing, so the line is kind-only. The
    production SQL runs on a real SQLite DB, so only its WHERE clause decides. In-test controls: the user's own personal item
    and another user's household (``family``) item ARE named, so the read itself works.
    Control Cuser: ``l.user_id = ?`` replaced by ``? IS NOT NULL`` in ``_NAME_SQL["list"]`` -> the first assertion fails."""
    c = sqldb.conn
    c.execute("INSERT INTO lists (id, user_id, name, visibility) VALUES ('list-o', 'member-other-3', 'invented private', 'personal')")
    c.execute("INSERT INTO lists (id, user_id, name, visibility) VALUES ('list-m', ?, 'invented mine', 'personal')", (UID,))
    c.execute("INSERT INTO lists (id, user_id, name, visibility) VALUES ('list-f', 'member-other-3', 'shopping', 'family')")
    c.execute("INSERT INTO list_items (id, list_id, text) VALUES ('item-x', 'list-o', 'invented secret thing')")
    c.execute("INSERT INTO list_items (id, list_id, text) VALUES ('item-m', 'list-m', 'invented pencils')")
    c.execute("INSERT INTO list_items (id, list_id, text) VALUES ('item-f', 'list-f', 'invented flour')")
    lane["deltas"] = [_WRITE]
    lane["writes"] = [("list", "item-x")]
    assert _text(await _collect(bd.brain_streaming("add it", "sess-1", UID))) == f"{vp.say('honest_list')} {LOST}"
    wr.reset()
    lane["writes"] = [("list", "item-m")]
    assert _text(await _collect(bd.brain_streaming("add it", "sess-2", UID))) == \
        f"I added invented pencils to your invented mine list. {LOST}"
    wr.reset()
    lane["writes"] = [("list", "item-f")]
    assert _text(await _collect(bd.brain_streaming("add it", "sess-3", UID))) == \
        f"I added invented flour to your shopping list. {LOST}"


@pytest.mark.asyncio
async def test_an_unstamped_tool_dispatch_receipt_still_counts(lane, db):
    """A brain tool write arrives through /api/system/intent-dispatch with no turn context (unstamped); it counts.
    A receipt stamped by ANOTHER turn does not. Control C2 (own-turn receipts only): the unstamped one is ignored and the
    first assertion fails."""
    db.rows["item-u"] = (UID, {"name": "dish soap", "target": "shopping"})
    lane["deltas"] = [_tool("add_to_list"), _WRITE]
    lane["writes"] = [("list", "item-u")]
    lane["unstamped"] = True
    assert _text(await _collect(bd.brain_streaming("add dish soap", "sess-1", UID))) == \
        f"I added dish soap to your shopping list. {LOST}"

    def _other_turn():
        wr.begin()
        wr.record(UID, "list", "item-other", "tool")

    # A concurrent turn of the same user writes WHILE this turn runs (after it began), stamped with ITS turn, in a context of
    # its own: the timestamp cannot exclude it, only the turn predicate of ``write_receipts.since`` can.
    # Control Cturn: ``since`` ignoring ``turn`` -> the other turn's receipt counts and this assertion fails.
    db.rows["item-other"] = (UID, {"name": "invented other thing", "target": "shopping"})
    lane["writes"] = []
    lane["unstamped"] = False
    lane["deltas"] = [lambda: contextvars.Context().run(_other_turn), UNREACHABLE]
    assert _text(await _collect(bd.brain_streaming("hm", "sess-2", UID))) == UNREACHABLE


@pytest.mark.asyncio
async def test_oneshot_empty_reply_after_a_write_says_it(lane, db):
    """Control C1 (``_honest_text`` returns the reply): the one-shot reply stays empty and this fails."""
    db.rows["evt-9"] = (UID, {"name": "Dentist"})
    lane["deltas"] = []
    lane["writes"] = [("calendar", "evt-9")]
    assert await bd.brain_oneshot("book the dentist", "sess-1", UID) == f"I put Dentist in your calendar. {LOST}"
    wr.reset()
    lane["writes"] = []
    lane["deltas"] = [UNREACHABLE]
    assert await bd.brain_oneshot("hm", "sess-1", UID) == UNREACHABLE


@pytest.mark.asyncio
async def test_voice_route_line_uses_the_turn_brain_dispatch_began(lane, db):
    """The voice route's own fallback (after its timeout cancelled the stream): the turn's receipts and tools are found by user
    and session; a replay instrument's turn and an older turn never speak. Control C1-voice (``voice_line`` returns None): the
    first assertion fails."""
    db.rows["item-v"] = (UID, {"name": "matches", "target": "shopping"})
    t_dispatch = time.monotonic()
    stream = bd.brain_streaming("add matches", "panel-sess", UID)
    lane["deltas"] = [_tool("add_to_list"), _WRITE]
    lane["writes"] = [("list", "item-v")]
    it = stream.__aiter__()
    await it.__anext__()          # the tool sentinel; the write lands next; then the route "times out"
    await it.aclose()
    wr.record(UID, "list", "item-v", "tool")      # (aclose stopped the fake before its write: land it as the tool would)
    assert await hf.voice_line(UID, "panel-sess", t_dispatch) == f"I added matches to your shopping list. {LOST}"
    assert await hf.voice_line(UID, "panel-sess", t_dispatch, replay=True) is None
    wr.reset()
    assert await hf.voice_line(UID, "panel-sess", t_dispatch) == vp.say("turn_maybe_partial")   # the tool was seen
    assert await hf.voice_line(UID, "other-sess", time.monotonic()) is None


# ── flag off: main ──────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_flag_off_is_main(lane, db, monkeypatch):
    """Off, nothing is wrapped: the very stream object comes back, the sentinel stands after a write, and the voice route reads
    nothing. Control C4 (``enabled`` returns True): every assertion here fails."""
    monkeypatch.delenv("ZOE_TURN_HONEST_FALLBACK", raising=False)

    async def inner():
        yield UNREACHABLE

    gen = inner()
    assert bd._honest_guarded(gen, UID, 0.0, "s") is gen
    db.rows["item-oat-1"] = (UID, {"name": "oat milk", "target": "shopping"})
    lane["deltas"] = [_tool("add_to_list"), _WRITE, UNREACHABLE]
    lane["writes"] = [("list", "item-oat-1")]
    assert _text(await _collect(bd.brain_streaming("add oat milk", "sess-1", UID))) == UNREACHABLE
    lane["deltas"] = []
    assert await bd.brain_oneshot("add oat milk", "sess-1", UID) == ""
    assert await hf.voice_line(UID, "sess-1", 0.0) is None
    assert db.calls == []
    await gen.aclose()


def test_replay_isolation_is_never_wrapped():
    """The replay harness is never touched: its stream object comes back as is (the claim guard's exemption, kept)."""
    async def inner():
        yield UNREACHABLE

    gen = inner()
    assert bd._claim_guarded(gen, "x", UID, {"replay_isolation": True}) is gen
