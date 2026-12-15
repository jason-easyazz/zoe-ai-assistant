"""Direct-execution tests for list_add / list_remove intents.

Mirrors test_reminder_direct_execution.py (from #960). These intents used to
fall through to an mcporter subprocess (retired, A3 2026-10-19), so "add milk to
my shopping list" silently failed. The direct executors write
straight through get_db_ctx, mirroring mcp_server's list_add_item /
list_remove_item storage semantics.
"""
import contextlib

import pytest

pytestmark = pytest.mark.ci_safe  # slim-dep write-path guards -> GitHub blocking lane (#960/#993 suites)

from intent_router import (
    Intent,
    _execute_list_add_direct,
    _execute_list_remove_direct,
    execute_intent,
)


class _Cursor:
    def __init__(self, row=None):
        self._row = row

    async def fetchone(self):
        return self._row

    async def fetchall(self):
        return [self._row] if self._row else []


class _FakeListDB:
    """Captures every SQL statement; returns a scripted row for each SELECT.

    ``select_rows`` is a list consumed in order — one entry per SELECT the code
    under test issues (None means "no match").
    """

    def __init__(self, select_rows):
        self.calls = []
        self._selects = list(select_rows)

    async def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        if sql.strip().upper().startswith("SELECT"):
            row = self._selects.pop(0) if self._selects else None
            return _Cursor(row)
        return _Cursor()

    async def commit(self):
        pass

    def sql_matching(self, needle):
        return [sql for sql, _ in self.calls if needle in sql]


def _fake_db_ctx(db):
    @contextlib.asynccontextmanager
    async def ctx():
        yield db

    return ctx


def _silence_ui(monkeypatch):
    async def noop(_event, _data):
        return None

    monkeypatch.setattr("intent_router._notify_lists_ui", noop)


# --- list_add ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_add_existing_list_ok_message_and_item_written(monkeypatch):
    """Add to an existing list: ok:true message, and an INSERT into list_items
    actually happens (no new list created)."""
    db = _FakeListDB([{"id": "list-shopping"}, None])  # list lookup finds the list; dup check: none
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await execute_intent(
        Intent("list_add", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Added milk to your shopping list."
    inserts = db.sql_matching("INSERT INTO list_items")
    assert len(inserts) == 1
    # existing list found → no new list row inserted
    assert db.sql_matching("INSERT INTO lists") == []
    # item text is actually written into the params
    _sql, params = next((c for c in db.calls if "INSERT INTO list_items" in c[0]))
    assert "milk" in params


@pytest.mark.asyncio
async def test_list_add_fresh_list_creates_list_then_item(monkeypatch):
    """When the list doesn't exist yet, both a lists row and a list_items row
    are inserted (mirrors mcp_server.list_add_item)."""
    db = _FakeListDB([None])  # list lookup finds nothing
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await _execute_list_add_direct(
        Intent("list_add", {"item": "eggs", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Added eggs to your shopping list."
    assert len(db.sql_matching("INSERT INTO lists")) == 1
    assert len(db.sql_matching("INSERT INTO list_items")) == 1


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_list_add_replay_within_window_skips_insert(monkeypatch):
    """Retry idempotency: an identical item added seconds ago (voice re-POST /
    HTTP retry replay) must NOT insert a duplicate — reply stays ok:true."""
    db = _FakeListDB([{"id": "list-shopping"}, {"id": "existing-item"}])  # dup check hits
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await execute_intent(
        Intent("list_add", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Added milk to your shopping list."
    assert db.sql_matching("INSERT INTO list_items") == []
    assert db.sql_matching("INSERT INTO lists") == []


@pytest.mark.asyncio
async def test_a_replayed_list_add_never_logs_the_items_words(monkeypatch, caplog):
    """Review 2026-12-08 (privacy): the replay line logged the item's text at INFO, on main for voice replays and now reachable
    from typed chat. Through the REAL executor: the line is still written, and the member's words are nowhere in the log."""
    import logging

    db = _FakeListDB([{"id": "list-shopping"}, {"id": "existing-item"}])  # dup check hits: a replay
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))
    with caplog.at_level(logging.DEBUG):
        result = await execute_intent(Intent("list_add", {"item": "zebra-flavoured milk", "list_type": "shopping"}), "family-admin")
    assert result == "Added zebra-flavoured milk to your shopping list."
    assert "replay skipped" in caplog.text                      # the line was reached, so the scan below is not vacuous
    assert "zebra" not in caplog.text.lower()


async def test_list_add_non_shopping_list_friendly_name(monkeypatch):
    db = _FakeListDB([{"id": "list-personal"}, None])
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await execute_intent(
        Intent("list_add", {"item": "call dentist", "list_type": "personal"}), "family-admin"
    )

    assert result == "Added call dentist to your personal list."


@pytest.mark.asyncio
async def test_list_add_genuine_failure_returns_none(monkeypatch):
    """DB down is a real failure → None → ok:false (there is no fallback writer)."""

    @contextlib.asynccontextmanager
    async def broken_ctx():
        raise RuntimeError("db unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr("database.get_db_ctx", broken_ctx)

    result = await execute_intent(
        Intent("list_add", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result is None


# --- list_remove ------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_remove_present_item_ok_and_completed(monkeypatch):
    """Removing an item that's on the list: exact match hit, UPDATE completed=1,
    friendly confirmation."""
    db = _FakeListDB([{"id": "item-1", "list_id": "list-shopping"}])
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await execute_intent(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Removed milk from your list."
    assert len(db.sql_matching("UPDATE list_items SET completed=1")) == 1


@pytest.mark.asyncio
async def test_list_remove_absent_item_is_clean_success(monkeypatch):
    """Item not on the list is ok:true with a clean message, never a failure —
    both the exact and the LIKE-fallback SELECT miss."""
    db = _FakeListDB([None, None])
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await execute_intent(
        Intent("list_remove", {"item": "kale", "list_type": "shopping"}), "family-admin"
    )

    assert result == "kale wasn't on your shopping list."
    # nothing was completed
    assert db.sql_matching("UPDATE list_items SET completed=1") == []


@pytest.mark.asyncio
async def test_list_remove_substring_fallback_when_no_exact(monkeypatch):
    """Exact match misses, one open item contains the words → item is completed."""
    db = _FakeListDB([None, {"id": "item-2", "list_id": "list-shopping", "text": "oat milk", "completed": 0}])
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await _execute_list_remove_direct(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Removed milk from your list."
    assert len(db.sql_matching("UPDATE list_items SET completed=1")) == 1


@pytest.mark.asyncio
async def test_list_remove_genuine_failure_returns_none(monkeypatch):
    @contextlib.asynccontextmanager
    async def broken_ctx():
        raise RuntimeError("db unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr("database.get_db_ctx", broken_ctx)

    result = await execute_intent(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result is None


# --- wiring: the direct path is the only path -------------------------------


@pytest.mark.asyncio
async def test_list_add_uses_direct_path(monkeypatch):
    calls = []

    async def fake_direct(intent, user_id, **_kw):
        calls.append((intent.name, dict(intent.slots), user_id))
        return "Added milk to your shopping list."

    monkeypatch.setattr("intent_router._execute_list_add_direct", fake_direct)

    result = await execute_intent(
        Intent("list_add", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Added milk to your shopping list."
    assert calls == [("list_add", {"item": "milk", "list_type": "shopping"}, "family-admin")]


@pytest.mark.asyncio
async def test_list_remove_uses_direct_path(monkeypatch):
    calls = []

    async def fake_direct(intent, user_id):
        calls.append((intent.name, dict(intent.slots), user_id))
        return "Removed milk from your list."

    monkeypatch.setattr("intent_router._execute_list_remove_direct", fake_direct)

    result = await execute_intent(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Removed milk from your list."
    assert calls == [("list_remove", {"item": "milk", "list_type": "shopping"}, "family-admin")]


# --- list_remove: several fuzzy matches ask, nothing is ticked --------------


@pytest.mark.asyncio
async def test_list_remove_several_fuzzy_matches_asks_which_and_writes_nothing(monkeypatch):
    db = _FakeListDB([
        None,
        None,
    ])
    rows = [
        {"id": "i1", "list_id": "l1", "text": "almond milk", "completed": 0},
        {"id": "i2", "list_id": "l1", "text": "oat milk", "completed": 0},
        {"id": "i3", "list_id": "l1", "text": "old milk", "completed": 1},   # already ticked: not a candidate
    ]

    class _Rows(_Cursor):
        async def fetchall(self):
            return rows

    real_execute = db.execute

    async def execute(sql, params=()):
        if "li.completed FROM list_items" in sql:
            db.calls.append((sql, tuple(params)))
            return _Rows()
        return await real_execute(sql, params)

    db.execute = execute
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await _execute_list_remove_direct(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Which one: almond milk or oat milk?"
    assert db.sql_matching("UPDATE list_items SET completed=1") == []


@pytest.mark.asyncio
async def test_list_remove_one_open_fuzzy_match_is_still_ticked(monkeypatch):
    db = _FakeListDB([None, {"id": "i2", "list_id": "l1", "text": "oat milk", "completed": 0}])
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await _execute_list_remove_direct(
        Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin"
    )

    assert result == "Removed milk from your list."
    assert len(db.sql_matching("UPDATE list_items SET completed=1")) == 1


@pytest.mark.asyncio
async def test_list_remove_same_item_spelled_differently_wins_over_the_ask(monkeypatch):
    db = _FakeListDB([None, None])
    rows = [
        {"id": "i1", "list_id": "l1", "text": "apple juice", "completed": 0},
        {"id": "i2", "list_id": "l1", "text": "Apples", "completed": 0},
    ]

    class _Rows(_Cursor):
        async def fetchall(self):
            return rows

    real_execute = db.execute

    async def execute(sql, params=()):
        if "li.completed FROM list_items" in sql:
            db.calls.append((sql, tuple(params)))
            return _Rows()
        return await real_execute(sql, params)

    db.execute = execute
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    result = await _execute_list_remove_direct(
        Intent("list_remove", {"item": "apple", "list_type": "shopping"}), "family-admin"
    )

    assert not result.startswith("Which one")
    ticked = [params for sql, params in db.calls if "UPDATE list_items SET completed=1" in sql]
    assert len(ticked) == 1 and "i2" in ticked[0] and "i1" not in ticked[0]


def _like_db(monkeypatch, rows):
    """A fake list DB whose LIKE fallback returns ``rows`` (the exact-match SELECT misses)."""
    db = _FakeListDB([None, None])

    class _Rows(_Cursor):
        async def fetchall(self):
            return rows

    real_execute = db.execute

    async def execute(sql, params=()):
        if "li.completed FROM list_items" in sql:
            db.calls.append((sql, tuple(params)))
            return _Rows()
        return await real_execute(sql, params)

    db.execute = execute
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))
    return db


def _ticked(db):
    return [params for sql, params in db.calls if "UPDATE list_items SET completed=1" in sql]


@pytest.mark.asyncio
async def test_list_remove_open_matches_behind_many_ticked_ones_are_still_seen(monkeypatch):
    """The fallback reads EVERY match (no cut in SQL): ten ticked matches first, then two different open ones -> she asks.
    Control: with a LIMIT before the filter the open ones are never read and something is ticked."""
    rows = [{"id": f"d{n}", "list_id": "l1", "text": f"old milk {n}", "completed": 1} for n in range(10)]
    rows += [{"id": "i1", "list_id": "l1", "text": "almond milk", "completed": 0},
             {"id": "i2", "list_id": "l1", "text": "oat milk", "completed": 0}]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin")
    assert result == "Which one: almond milk or oat milk?" and _ticked(db) == []
    read = [sql for sql, _ in db.calls if "li.completed FROM list_items" in sql][0]
    assert "LIMIT" not in read.upper()      # no cut in SQL; Python decides among what could be meant


@pytest.mark.asyncio
async def test_list_remove_the_same_item_twice_is_one_item_not_a_question(monkeypatch):
    """"almond milk" and "Almond milks" are ONE item by list_service.item_key: no ask, the first open one is ticked."""
    rows = [{"id": "i1", "list_id": "l1", "text": "almond milk", "completed": 0},
            {"id": "i2", "list_id": "l1", "text": "Almond milks", "completed": 0}]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin")
    assert not result.startswith("Which one")
    assert len(_ticked(db)) == 1 and "i1" in _ticked(db)[0]


@pytest.mark.asyncio
async def test_list_remove_an_open_match_is_taken_before_a_ticked_one(monkeypatch):
    rows = [{"id": "d1", "list_id": "l1", "text": "old milk", "completed": 1},
            {"id": "i2", "list_id": "l1", "text": "oat milk", "completed": 0}]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin")
    assert not result.startswith("Which one") and len(_ticked(db)) == 1 and "i2" in _ticked(db)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [("apple", "apples juice", "apples sauce"), ("apples juice", "apple"), ("Apples juice", "APPLE")])
async def test_list_remove_the_same_item_by_item_key_wins_even_when_it_does_not_contain_the_words(monkeypatch, texts):
    """"remove apples": the open item "apple" IS apples by list_service.item_key although its text does not contain "apples".
    It is the one ticked: no question, and never the juice. (A substring filter in SQL could not see it at all.)"""
    rows = [{"id": f"i{n}", "list_id": "l1", "text": t, "completed": 0} for n, t in enumerate(texts)]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "apples", "list_type": "shopping"}), "family-admin")
    twin = [r["id"] for r in rows if r["text"].lower() == "apple"][0]
    assert not result.startswith("Which one") and len(_ticked(db)) == 1 and twin in _ticked(db)[0]


@pytest.mark.asyncio
async def test_list_remove_only_a_ticked_match_is_re_ticked_as_on_main(monkeypatch):
    rows = [{"id": "d1", "list_id": "l1", "text": "old milk", "completed": 1},
            {"id": "i9", "list_id": "l1", "text": "bread", "completed": 0}]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin")
    assert result == "Removed milk from your list." and len(_ticked(db)) == 1 and "d1" in _ticked(db)[0]


@pytest.mark.asyncio
async def test_list_remove_a_plural_never_ticks_an_item_that_only_contains_the_singular(monkeypatch):
    """"remove apples" with only "apple juice" open: the juice does not contain the spoken words and is not the same item, so
    nothing is ticked (as on main). item_key decides whole-item equality only, never "contains"."""
    rows = [{"id": "i1", "list_id": "l1", "text": "apple juice", "completed": 0}]
    db = _like_db(monkeypatch, rows)
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "apples", "list_type": "shopping"}), "family-admin")
    assert _ticked(db) == [] and "wasn't on your" in result


@pytest.mark.asyncio
async def test_list_remove_fallback_sql_returns_what_could_be_meant_and_nothing_else(monkeypatch):
    """The fallback's own statement, run against a store where LIKE is case-sensitive (as on Postgres): for "apples" it
    returns apple, Apples and apples juice (the stem, case-blind) and not bread; the item_key twin is then the one ticked."""
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA case_sensitive_like = ON")
    con.execute("CREATE TABLE lists (id TEXT, user_id TEXT, list_type TEXT, visibility TEXT, deleted INTEGER, created_at TEXT)")
    con.execute("CREATE TABLE list_items (id TEXT, list_id TEXT, text TEXT, completed INTEGER, deleted INTEGER)")
    con.execute("INSERT INTO lists VALUES ('l1', 'family-admin', 'shopping', 'family', 0, '2026-01-01')")
    con.executemany("INSERT INTO list_items VALUES (?, 'l1', ?, 0, 0)",
                    [("i1", "apples juice"), ("i2", "Apple"), ("i3", "bread"), ("i4", "APPLES sauce")])
    db = _FakeListDB([None, None])
    real_execute, seen = db.execute, []

    async def execute(sql, params=()):
        if "li.completed FROM list_items" in sql:
            db.calls.append((sql, tuple(params)))
            got = [dict(r) for r in con.execute(sql, tuple(params)).fetchall()]
            seen.append(sorted(r["text"] for r in got))

            class _Rows(_Cursor):
                async def fetchall(self):
                    return got

            return _Rows()
        return await real_execute(sql, params)

    db.execute = execute
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))
    result = await _execute_list_remove_direct(Intent("list_remove", {"item": "apples", "list_type": "shopping"}), "family-admin")
    assert seen == [["APPLES sauce", "Apple", "apples juice"]], seen
    assert not result.startswith("Which one") and len(_ticked(db)) == 1 and "i2" in _ticked(db)[0]


@pytest.mark.asyncio
async def test_remove_milk_behind_eight_ticked_milks_asks_and_writes_nothing_then_the_named_one_is_ticked(monkeypatch):
    """The acceptance fixture from review (issue 2819, 2026-12-13), run through the resolver's own SQL on SQLite: eight
    already-ticked "milk" rows sit before open "oat milk" and "almond milk". "remove milk" must offer the choice between the
    two OPEN items, write nothing and leave no success receipt; then "remove oat milk" ticks the oat row and only that row."""
    import sqlite3

    import write_receipts

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE lists (id TEXT, user_id TEXT, list_type TEXT, visibility TEXT, deleted INTEGER, created_at TEXT)")
    con.execute("CREATE TABLE list_items (id TEXT, list_id TEXT, text TEXT, completed INTEGER, deleted INTEGER)")
    con.execute("INSERT INTO lists VALUES ('l1', 'family-admin', 'shopping', 'family', 0, '2026-01-01')")
    con.executemany("INSERT INTO list_items VALUES (?, 'l1', ?, 1, 0)", [(f"t{n}", f"milk {n}") for n in range(8)])
    con.execute("INSERT INTO list_items VALUES ('a-old-oat', 'l1', 'oat milk', 1, 0)")      # an old, already-ticked "oat milk" that sorts FIRST in main's order
    con.executemany("INSERT INTO list_items VALUES (?, 'l1', ?, 0, 0)", [("oat", "oat milk"), ("almond", "almond milk")])
    db = _FakeListDB([])
    real_execute = db.execute

    async def execute(sql, params=()):
        if sql.lstrip().upper().startswith("SELECT") and "FROM list_items li JOIN lists l" in sql:
            db.calls.append((sql, tuple(params)))
            got = [dict(r) for r in con.execute(sql, tuple(params)).fetchall()]

            class _Rows(_Cursor):
                async def fetchone(self):
                    return got[0] if got else None

                async def fetchall(self):
                    return got

            return _Rows()
        return await real_execute(sql, params)

    db.execute = execute
    receipts = []
    monkeypatch.setattr(write_receipts, "record", lambda *a, **k: receipts.append(a))
    _silence_ui(monkeypatch)
    monkeypatch.setattr("database.get_db_ctx", _fake_db_ctx(db))

    asked = await _execute_list_remove_direct(Intent("list_remove", {"item": "milk", "list_type": "shopping"}), "family-admin")
    assert asked in ("Which one: oat milk or almond milk?", "Which one: almond milk or oat milk?")
    assert _ticked(db) == [] and receipts == []
    assert [sql for sql, _ in db.calls if sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))] == []

    done = await _execute_list_remove_direct(Intent("list_remove", {"item": "oat milk", "list_type": "shopping"}), "family-admin")
    assert not done.startswith("Which one")
    # the OPEN oat milk that was offered, never the older ticked row of the same name (which would leave it on the list)
    assert len(_ticked(db)) == 1 and "oat" in _ticked(db)[0] and "a-old-oat" not in _ticked(db)[0] and "almond" not in _ticked(db)[0]
