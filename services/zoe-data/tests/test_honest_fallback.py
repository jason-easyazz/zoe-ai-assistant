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
  C7 ``_marks_wrote`` returns False -> the maybe-partial and voice-route tests fail.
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

# The reminders table with its real columns (alembic 0001_initial_schema; Postgres-only defaults and the FK dropped).
_REMINDER_TABLE = (
    "CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT, "
    "reminder_type TEXT DEFAULT 'one-time', category TEXT DEFAULT 'general', priority TEXT DEFAULT 'normal', due_date TEXT, "
    "due_time TEXT, recurring_pattern TEXT, is_active INTEGER DEFAULT 1, acknowledged INTEGER DEFAULT 0, snoozed_until TEXT, "
    "visibility TEXT NOT NULL DEFAULT 'personal', deleted INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)",
)


class _SqliteDB:
    """A real in-memory SQLite handle: the production SQL runs as written, so its WHERE clause is what decides."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        for ddl in _LIST_TABLES + _REMINDER_TABLE:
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
    """Control C7 (``_marks_wrote`` returns False): the try-again sentinel stands and this fails."""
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
async def test_deleted_content_is_never_spoken(sqldb):
    """A deleted list item, an item on a deleted list and a deleted reminder read as MISSING: the line is kind-only, as main's
    fallback never names them ("forgotten means forever"). Each has a live control on the same SQLite DB that IS named, so the
    read works and only the ``deleted = 0`` filters decide.
    Control Cdel: ``AND l.deleted = 0`` / the reminder ``AND deleted = 0`` removed -> the deleted rows are named and this fails."""
    c = sqldb.conn
    c.execute("INSERT INTO lists (id, user_id, name, visibility) VALUES ('list-live', ?, 'invented live', 'personal')", (UID,))
    c.execute("INSERT INTO lists (id, user_id, name, visibility, deleted) VALUES ('list-gone', ?, 'invented gone', 'personal', 1)",
              (UID,))
    c.execute("INSERT INTO list_items (id, list_id, text) VALUES ('item-live', 'list-live', 'invented crayons')")
    c.execute("INSERT INTO list_items (id, list_id, text, deleted) VALUES ('item-del', 'list-live', 'invented erased thing', 1)")
    c.execute("INSERT INTO list_items (id, list_id, text) VALUES ('item-orphan', 'list-gone', 'invented parent gone')")
    c.execute("INSERT INTO reminders (id, user_id, title) VALUES ('rem-live', ?, 'invented water plants')", (UID,))
    c.execute("INSERT INTO reminders (id, user_id, title, deleted) VALUES ('rem-del', ?, 'invented erased reminder', 1)", (UID,))

    async def line(kind, row_id):
        wr.reset()
        t0 = time.monotonic()
        wr.record(UID, kind, row_id, "tool")
        return await hf.honest_reply(UID, t0)

    assert await line("list", "item-del") == f"{vp.say('honest_list')} {LOST}"                 # a deleted item
    assert await line("list", "item-orphan") == f"{vp.say('honest_list')} {LOST}"              # a live item, deleted list
    assert await line("list", "item-live") == f"I added invented crayons to your invented live list. {LOST}"   # control
    assert await line("reminder", "rem-del") == f"{vp.say('honest_reminder')} {LOST}"         # a deleted reminder
    assert await line("reminder", "rem-live") == \
        f"{vp.say('honest_reminder_named', items='invented water plants')} {LOST}"                # control


def test_every_name_query_filters_deleted_rows():
    """Every row read in the module skips deleted rows (and the list read, deleted parent lists) - plain SQL, no dialect."""
    for kind, sql in hf._NAME_SQL.items():
        assert "deleted = 0" in sql, kind
    assert "l.deleted = 0" in hf._NAME_SQL["list"] and "li.deleted = 0" in hf._NAME_SQL["list"]


def _degraded_block():
    """The voice route's no-reply branch of ``voice_command``, as written, compiled into a coroutine over stub locals."""
    import inspect
    import textwrap

    import routers.voice_tts as v

    src = inspect.getsource(v.voice_command)
    start = src.index("    if not reply_text:\n        degraded_reason")
    end = src.index("logger.warning(\"voice/command degraded fallback", start)
    body = textwrap.indent(textwrap.dedent(src[start:end]), "    ")
    code = ("async def _block(ns):\n    globals().update(ns)\n    reply_text = ''\n    audio_b64 = content_type = None\n"
            + body + "    return reply_text, audio_b64\n")
    g: dict = {}
    exec(compile(code, "<voice_command degraded branch>", "exec"), g)
    return g["_block"]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag_on", [False, True])
async def test_voice_route_flag_off_is_mains_fallback_with_no_import(monkeypatch, flag_on):
    """Flag OFF: the route's empty-reply branch is main's - ``honest_fallback`` is never imported (a poisoned module entry would
    raise), no replay check runs, the fallback phrase and its audio stand. CONTROL (flag on): the module is imported and
    ``voice_line`` is awaited, and its line replaces the phrase. Control Cflag (the import above the flag read): flag off fails."""
    import sys
    import types

    calls = {"voice_line": 0, "replay_check": 0, "fallback_audio": 0}

    async def voice_line(*_a, **_k):
        calls["voice_line"] += 1
        return "invented honest line"

    async def fallback_audio():
        calls["fallback_audio"] += 1
        return "invented-audio", "audio/wav"

    def suppress(_panel):
        calls["replay_check"] += 1
        return False

    if flag_on:
        monkeypatch.setenv("ZOE_TURN_HONEST_FALLBACK", "1")
        monkeypatch.setitem(sys.modules, "honest_fallback", types.SimpleNamespace(voice_line=voice_line))
    else:
        monkeypatch.delenv("ZOE_TURN_HONEST_FALLBACK", raising=False)
        monkeypatch.setitem(sys.modules, "honest_fallback", None)     # any import of it now raises
    ns = {"_llm_timed_out": False, "_FALLBACK_PHRASE": "invented fallback phrase", "_make_fallback_audio": fallback_audio,
          "effective_user": UID, "session_id": "sess-v", "_t_brain_dispatch_nc": 0.0, "_suppress_ui_broadcast": suppress,
          "_v_brain_kwargs_nc": {}, "panel_id": "panel-test"}
    reply, audio = await _degraded_block()(ns)
    if flag_on:
        assert (reply, audio) == ("invented honest line", None)
        assert calls == {"voice_line": 1, "replay_check": 1, "fallback_audio": 0}
    else:
        assert (reply, audio) == ("invented fallback phrase", "invented-audio")
        assert calls == {"voice_line": 0, "replay_check": 0, "fallback_audio": 1}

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
    assert await hf.voice_line(UID, "panel-sess", t_dispatch, replay=True) is None
    assert await hf.voice_line(UID, "panel-sess", t_dispatch) == f"I added matches to your shopping list. {LOST}"
    wr.reset()
    # the route's read ENDED that turn; the next turn sees its tool and no receipt
    t_dispatch = time.monotonic()
    it = bd.brain_streaming("add matches", "panel-sess", UID).__aiter__()
    lane["writes"] = []
    await it.__anext__()
    await it.aclose()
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



@pytest.mark.asyncio
@pytest.mark.parametrize("flag_on", [False, True])
async def test_flag_off_brain_turns_never_import_the_module(lane, db, monkeypatch, flag_on):
    """Flag OFF: neither the streaming nor the one-shot brain path imports ``honest_fallback`` (no synchronous module load on
    the event loop) - the flag is read first. CONTROL (flag on): both paths import it.
    Control Cimport (the import above the flag read in ``_honest_guarded`` / ``_honest_text``): flag off fails."""
    import builtins

    real_import = builtins.__import__
    seen = []

    def spy(name, *a, **k):
        if name == "honest_fallback":
            seen.append(name)
        return real_import(name, *a, **k)

    if flag_on:
        monkeypatch.setenv("ZOE_TURN_HONEST_FALLBACK", "1")
    else:
        monkeypatch.delenv("ZOE_TURN_HONEST_FALLBACK", raising=False)
    monkeypatch.setattr(builtins, "__import__", spy)
    lane["deltas"] = ["invented reply"]
    assert _text(await _collect(bd.brain_streaming("hello", "sess-s", UID))) == "invented reply"
    streamed = len(seen)
    assert await bd.brain_oneshot("hello", "sess-o", UID) == "invented reply"
    oneshot = len(seen) - streamed
    assert (streamed > 0, oneshot > 0) == (flag_on, flag_on), (streamed, oneshot)


@pytest.mark.parametrize("flag_on", [False, True])
def test_startup_warms_the_module_only_when_the_flag_is_on(monkeypatch, flag_on):
    """Flag ON: start-up has ``honest_fallback`` loaded (off the loop) before any turn's guard runs, so the first turn pays no
    cold import. CONTROL (flag off): nothing is scheduled and the module is still never imported. main.py wires it.
    Control Cwarm (``schedule_honest_fallback_warm`` returning False unconditionally): the flag-on case fails."""
    import pathlib
    import sys

    import startup_warmups

    if flag_on:
        monkeypatch.setenv("ZOE_TURN_HONEST_FALLBACK", "1")
    else:
        monkeypatch.delenv("ZOE_TURN_HONEST_FALLBACK", raising=False)
    monkeypatch.delitem(sys.modules, "honest_fallback")           # a fresh process: not loaded yet (restored after)
    spawned = []
    assert startup_warmups.schedule_honest_fallback_warm(lambda fn: spawned.append(fn) or fn()) is flag_on
    assert len(spawned) == int(flag_on)
    assert ("honest_fallback" in sys.modules) is flag_on
    main_src = (pathlib.Path(startup_warmups.__file__).parent / "main.py").read_text(encoding="utf-8")
    assert "startup_warmups.schedule_honest_fallback_warm(" in main_src


_MARKER = "INVENTED-MARKER-7f3"


def _table_dump() -> str:
    return repr([(k, t.started, t.marks, t.at) for k, t in hf._TURNS.items()])


async def _inner(*deltas, raise_at_end=False):
    for d in deltas:
        yield d
    if raise_at_end:
        raise RuntimeError("invented lane failure")


@pytest.mark.asyncio
async def test_the_turn_table_never_holds_tool_arguments_or_text(lane, db):
    """A tool call whose args carry the person's words: the turn table keeps only (tool name, write verdict) - the words are
    nowhere in it. CONTROL: that mark still makes the voice route say the maybe-partial line (the guard still works).
    Control Cargs (the raw sentinel stored): the marker shows up in the table and the first assertion fails."""
    stream = hf.guard_stream(_inner(_tool("add_reminder", phase="args", text=_MARKER), UNREACHABLE), UID, time.monotonic(), "s-m")
    it = stream.__aiter__()
    await it.__anext__()                       # the tool sentinel went through; then the route times out
    await it.aclose()
    assert hf._TURNS and _MARKER not in _table_dump()
    assert [t.marks for t in hf._TURNS.values()] == [[("add_reminder", True)]]
    assert await hf.voice_line(UID, "s-m", 0.0) == vp.say("turn_maybe_partial")          # control: the guard still works
    assert not hf._TURNS                                                                 # and the route's read ended it


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["success", "exception", "cancel"])
async def test_the_turn_entry_ends_with_its_turn(lane, db, end):
    """Success: gone when the stream ends. Exception / cancellation: kept only for the voice route's fallback read, which ends
    it (and the max age ends it if nothing reads it). Control Cend (no ``end_turn``): an entry outlives its turn."""
    started = time.monotonic()
    if end == "success":
        assert _text(await _collect(hf.guard_stream(_inner("invented reply"), UID, started, "s-e"))) == "invented reply"
        assert not hf._TURNS
        return
    if end == "exception":
        with pytest.raises(RuntimeError):
            await _collect(hf.guard_stream(_inner("x", raise_at_end=True), UID, started, "s-e"))
    else:
        it = hf.guard_stream(_inner(_tool("set_timer"), "y"), UID, started, "s-e").__aiter__()
        await it.__anext__()
        await it.aclose()
    assert len(hf._TURNS) == 1 and _MARKER not in _table_dump()
    await hf.voice_line(UID, "s-e", 0.0)
    assert not hf._TURNS


@pytest.mark.asyncio
async def test_the_one_shot_form_ends_its_turn(lane, db):
    assert await hf.guard_reply("invented reply", UID, time.monotonic(), "s-o") == "invented reply"
    assert not hf._TURNS


def test_the_turn_table_has_a_cap_and_a_max_age(monkeypatch):
    """Backstops for a path that misses its cleanup: never more than ``_MAX_TURNS`` entries, none older than the max age."""
    for i in range(hf._MAX_TURNS + 10):
        hf.note_turn(UID, f"s-cap-{i}", 0.0)
    assert len(hf._TURNS) == hf._MAX_TURNS
    hf.reset()
    old = hf.note_turn(UID, "s-old", 0.0)
    old.at -= hf._TURN_MAX_AGE_S + 1
    hf.note_turn(UID, "s-new", 0.0)
    assert list(k[1] for k in hf._TURNS) == ["s-new"]


@pytest.mark.parametrize("kind", ["journal", "calendar_changed", "music", "message", "promise", "invented_kind"])
def test_no_kind_but_a_removal_claims_a_removal(kind):
    """Every receipt kind with no removal behind it gets its own verified line or the kind-neutral one - never "I removed
    that". CONTROL: a real removal receipt still says it. Control Cremoved (the old catch-all): these kinds say it."""
    import types

    removed = vp.say("honest_removed")
    line = hf._compose([types.SimpleNamespace(kind=kind, row_id="")], {})
    assert removed not in line and "remov" not in line.lower() and "took that off" not in line.lower()
    expected = {"journal": "honest_journal", "calendar_changed": "honest_calendar_changed", "promise": "honest_promise"}
    assert line == f"{vp.say(expected.get(kind, 'honest_done'))} {LOST}"
    for real in ("calendar_removed", "reminder_removed", "timer_removed"):                # control
        assert hf._compose([types.SimpleNamespace(kind=real, row_id="")], {}) == f"{removed} {LOST}"

def test_replay_isolation_is_never_wrapped():
    """The replay harness is never touched: its stream object comes back as is (the claim guard's exemption, kept)."""
    async def inner():
        yield UNREACHABLE

    gen = inner()
    assert bd._claim_guarded(gen, "x", UID, {"replay_isolation": True}) is gen


# ── the tables follow zoe-core's own tool layer ─────────────────────────────────────────────────────────────────────

_CORE_ABILITIES = __import__("pathlib").Path(__file__).resolve().parents[2] / "zoe-core" / "abilities"
#: zoe-core tools with the write permission that are deliberately NOT write-shaped here (playback, not a stored row)
_CORE_NOT_WRITE_SHAPED = {"media"}


def _core_entries():
    import re

    out = {}
    for f in sorted(_CORE_ABILITIES.glob("*.ts")):
        for block in re.split(r"\nconst \w+: CapabilityEntry = \{", f.read_text())[1:]:
            name = re.search(r'\n\s+name:\s*"([^"]+)"', block)
            perms = re.search(r"permissions:\s*\[([^\]]*)\]", block)
            actions = re.search(r'action:\s*Type\.String\(\{\s*description:\s*"one of:\s*([^"]+)"', block)
            if name and perms:
                out[name.group(1)] = (
                    "user-data:write" in perms.group(1),
                    {a.strip() for a in actions.group(1).split("|")} if actions else None,
                )
    return out


def test_the_write_tables_cover_every_zoe_core_write_tool():
    """Every zoe-core tool that may write (permission ``user-data:write``) is recognised: a tool with no ``action`` by name,
    a grouped one by name and by at least one write action the tool really has. Control: the
    zoe-core names removed from the tables -> red. Drift: a NEW zoe-core write tool fails here until it is added (or listed
    as not write-shaped, with a reason)."""
    entries = _core_entries()
    assert {"lists", "reminders", "timers", "calendar", "notes", "journal", "people"} <= set(entries)
    for name, (writes, actions) in entries.items():
        if not writes or name in _CORE_NOT_WRITE_SHAPED:
            continue
        if actions is None:
            assert name in hf.WRITE_TOOLS, name
        else:
            assert name in hf._GROUPED_WRITE_ACTIONS, name
            # at least one write action the tool really has (journal also keeps Flue's ``create``)
            assert hf._GROUPED_WRITE_ACTIONS[name] & actions, name


@pytest.mark.parametrize("name,args,verdict", [
    ("lists", {"action": "add", "item": "x"}, True),
    ("lists", {"action": "remove", "item": "x"}, True),
    ("lists", {"action": "show"}, False),                    # a read stays a read
    ("reminders", {"action": "create"}, True),
    ("reminders", {"action": "list"}, False),
    ("timers", {"minutes": 5}, True),
    ("calendar", {"action": "create"}, True),
    ("calendar", {"action": "show"}, False),
    ("notes", {"action": "create"}, True),
    ("notes", {"action": "search"}, False),
    ("journal", {"action": "entry"}, True),
    ("journal", {"action": "streak"}, False),
    ("media", {"action": "play"}, None),                     # not a write-shaped tool: no mark at all
])
def test_zoe_core_tool_sentinels_are_marked(name, args, verdict):
    mark = hf._tool_mark("__TOOL__:" + json.dumps({"phase": "start", "name": name, "args": args}))
    if verdict is None:
        assert mark is None
    else:
        assert mark == (name, verdict)
