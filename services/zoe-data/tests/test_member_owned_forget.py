"""A member delete removes what the member owns, and nothing of anyone else's (owner decision 2026-11-15; simple rule 2026-12-15).

The real ``MemoryService.delete_user`` over a fake palace, with ``member_owned_forget`` on one SQLite file (foreign keys ON, as on
Postgres) holding every store it reaches. Members A and B both have rows everywhere; household-SHARED objects (a family list, a family
contact) carry entries from both. After A is deleted: A's rows are gone, B's rows and the shared objects stay. Synthetic text only.
"""
from __future__ import annotations

import asyncio
import contextlib

import aiosqlite
import pytest

import member_owned_forget as mof
import memory_service
from test_erase_outruns_digest import env  # noqa: F401 - the real delete_user over a fake collection
from test_memory_implicit_supersede import UID as A

pytestmark = pytest.mark.ci_safe

B = "member-b"

_DDL = """
CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT);
CREATE TABLE chat_messages (id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE, content TEXT, metadata TEXT);
CREATE TABLE chat_ag_ui_runs (id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE, run_id TEXT);
CREATE TABLE chat_feedback (id TEXT PRIMARY KEY, user_id TEXT, corrected_response TEXT);
CREATE TABLE background_tasks (id TEXT PRIMARY KEY, user_id TEXT, task TEXT);
CREATE TABLE ui_actions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, payload TEXT);
CREATE TABLE ui_action_ledger (id TEXT PRIMARY KEY, action_id TEXT NOT NULL REFERENCES ui_actions(id) ON DELETE CASCADE, user_id TEXT);
CREATE TABLE memory_consolidation_state (session_id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE notes (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, content TEXT, person_id TEXT REFERENCES people(id));
CREATE TABLE journal_entries (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, content TEXT, person_id TEXT REFERENCES people(id));
CREATE TABLE transactions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, description TEXT);
CREATE TABLE reminders (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT);
CREATE TABLE proactive_pending (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, message TEXT);
CREATE TABLE proactive_scheduled (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, message TEXT);
CREATE TABLE voice_announcements (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, message TEXT);
CREATE TABLE openclaw_approvals (id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE openclaw_run_state (id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE push_subscriptions (id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE ui_panel_sessions (id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE lists (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, visibility TEXT NOT NULL DEFAULT 'family');
CREATE TABLE list_items (id TEXT PRIMARY KEY, list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE, text TEXT, assigned_to TEXT);
CREATE TABLE people (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, visibility TEXT NOT NULL DEFAULT 'family');
CREATE TABLE people_field_values (id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id));
CREATE TABLE person_activities (id TEXT PRIMARY KEY, person_id TEXT REFERENCES people(id), user_id TEXT);
CREATE TABLE person_bucket_list (id TEXT PRIMARY KEY, person_id TEXT REFERENCES people(id), user_id TEXT);
CREATE TABLE person_gift_ideas (id TEXT PRIMARY KEY, person_id TEXT REFERENCES people(id), user_id TEXT);
CREATE TABLE person_important_dates (id TEXT PRIMARY KEY, person_id TEXT REFERENCES people(id), user_id TEXT);
CREATE TABLE person_relationships (id TEXT PRIMARY KEY, user_id TEXT, person_a_id TEXT REFERENCES people(id), person_b_id TEXT REFERENCES people(id));
CREATE TABLE ambient_memory (id INTEGER PRIMARY KEY, transcript TEXT, speaker_id TEXT, user_id TEXT);
CREATE TABLE speaker_profiles (id TEXT PRIMARY KEY, user_id TEXT NOT NULL);
CREATE TABLE face_profiles (id TEXT PRIMARY KEY, user_id TEXT NOT NULL);
CREATE TABLE panel_voice_clusters (id TEXT PRIMARY KEY, user_id TEXT);
CREATE TABLE panel_voice_samples (id TEXT PRIMARY KEY, cluster_id TEXT REFERENCES panel_voice_clusters(id));
"""

#: tables with plain ``id, user_id`` rows: one per member
_PLAIN = ("chat_feedback", "background_tasks", "notes", "journal_entries", "transactions", "reminders", "proactive_pending",
          "proactive_scheduled", "voice_announcements", "openclaw_approvals", "openclaw_run_state", "push_subscriptions",
          "ui_panel_sessions", "speaker_profiles", "face_profiles", "ui_actions")


async def _seed(db):
    x = db.execute
    for u in (A, B):
        await x("INSERT INTO people VALUES (?, ?, 'Private Contact', 'personal')", (f"pp-{u}", u))
        for t in _PLAIN:
            await x(f"INSERT INTO {t} (id, user_id) VALUES (?, ?)", (f"{t}-{u}", u))
        await x("INSERT INTO ui_action_ledger VALUES (?, ?, ?)", (f"uil-{u}", f"ui_actions-{u}", u))
        await x("INSERT INTO memory_consolidation_state VALUES (?, ?)", (f"state-{u}", u))
        await x("INSERT INTO ambient_memory (transcript, user_id) VALUES ('overheard', ?)", (u,))
        await x("INSERT INTO ambient_memory (transcript, speaker_id) VALUES ('legacy', ?)", (f"speaker_profiles-{u}",))
        await x("INSERT INTO panel_voice_clusters VALUES (?, ?)", (f"pvc-{u}", u))
        await x("INSERT INTO panel_voice_samples VALUES (?, ?)", (f"pvs-{u}", f"pvc-{u}"))
        await x("INSERT INTO lists VALUES (?, ?, 'private list', 'personal')", (f"list-{u}", u))
        await x("INSERT INTO list_items VALUES (?, ?, 'private item', NULL)", (f"li-{u}", f"list-{u}"))
        await x("INSERT INTO people_field_values VALUES (?, ?)", (f"pfv-{u}", f"pp-{u}"))
        await x("INSERT INTO person_gift_ideas VALUES (?, ?, ?)", (f"gift-priv-{u}", f"pp-{u}", u))
        await x("INSERT INTO chat_sessions VALUES (?, ?, 'a chat')", (f"s-{u}", u))
        await x("INSERT INTO chat_messages VALUES (?, ?, 'hello', NULL)", (f"m-{u}", f"s-{u}"))
        await x("INSERT INTO chat_ag_ui_runs VALUES (?, ?, ?)", (f"run-{u}", f"s-{u}", f"openclaw_run_state-{u}"))
    # B's note pointing at A's private contact (a plain REFERENCES, no ON DELETE): B keeps the note, loses the link
    await x("INSERT INTO notes (id, user_id, content, person_id) VALUES ('note-b-on-a', ?, 'B wrote this', ?)", (B, "pp-" + A))
    # household-SHARED objects created by A, with entries from both
    await x("INSERT INTO lists VALUES ('list-family', ?, 'household shopping', 'family')", (A,))
    await x("INSERT INTO list_items VALUES ('li-fam-1', 'list-family', 'milk', ?)", (A,))
    await x("INSERT INTO list_items VALUES ('li-fam-2', 'list-family', 'bread', ?)", (B,))
    await x("INSERT INTO people VALUES ('pp-family', ?, 'Family Friend', 'family')", (A,))
    await x("INSERT INTO people_field_values VALUES ('pfv-family', 'pp-family')")
    await x("INSERT INTO person_gift_ideas VALUES ('gift-fam-a', 'pp-family', ?)", (A,))
    await x("INSERT INTO person_gift_ideas VALUES ('gift-fam-b', 'pp-family', ?)", (B,))
    await x("INSERT INTO person_relationships VALUES ('rel-a', ?, 'pp-family', 'pp-family')", (A,))
    await x("INSERT INTO person_relationships VALUES ('rel-b', ?, 'pp-family', 'pp-family')", (B,))
    # a session B owns that holds one turn of A's: another member's session is untouched
    # another member's session: A's own turn (named in its metadata) goes, B's own turns (named or not) stay
    await x("INSERT INTO chat_messages VALUES ('m-a-in-b', 's-" + B + "', 'A spoke here', ?)", ('{"user_id": "' + A + '"}',))
    # a session A owns where B also spoke: A's turns (unnamed = the owner's, or named) go, B's stay with the session and its owner column
    await x("INSERT INTO chat_sessions VALUES ('s-shared', ?, 'shared chat')", (A,))
    await x("INSERT INTO chat_messages VALUES ('m-sh-a1', 's-shared', 'A unnamed turn', NULL)")
    await x("INSERT INTO chat_messages VALUES ('m-sh-a2', 's-shared', 'A named turn', ?)", ('{"user_id": "' + A + '"}',))
    await x("INSERT INTO chat_messages VALUES ('m-sh-b', 's-shared', 'B turn', ?)", ('{"user_id": "' + B + '"}',))
    await x("INSERT INTO chat_ag_ui_runs VALUES ('run-sh-a', 's-shared', ?)", ("openclaw_run_state-" + A,))
    await x("INSERT INTO chat_ag_ui_runs VALUES ('run-sh-b', 's-shared', ?)", ("openclaw_run_state-" + B,))
    await db.commit()


@pytest.fixture
def store(monkeypatch, tmp_path):
    async def open_():
        db = await aiosqlite.connect(str(tmp_path / "zoe.db"))
        await db.execute("PRAGMA foreign_keys = ON")
        await db.executescript(_DDL)
        await _seed(db)
        return db
    db = asyncio.run(open_())

    @contextlib.asynccontextmanager
    async def ctx():
        yield db
    monkeypatch.setattr(mof, "_db", ctx)
    yield db
    asyncio.run(db.close())


def _q(db, sql, params=()):
    async def go():
        async with db.execute(sql, params) as cur:
            return [tuple(r) for r in await cur.fetchall()]
    return asyncio.run(go())


def _ids(db, table):
    return {r[0] for r in _q(db, f"SELECT id FROM {table}")}


def _delete(svc):
    return asyncio.run(svc.delete_user(A, actor="test", reason="synthetic member delete"))


def test_every_single_author_row_of_the_member_goes_and_none_of_another(env, store):
    svc, _col = env
    _delete(svc)
    for t in (*_PLAIN, "ui_action_ledger", "memory_consolidation_state", "panel_voice_clusters", "person_relationships"):
        users = {r[0] for r in _q(store, f"SELECT user_id FROM {t}")}
        assert A not in users, t
    for t in _PLAIN:
        assert f"{t}-{B}" in _ids(store, t), t
    assert _ids(store, "panel_voice_samples") == {"pvs-" + B}
    assert _ids(store, "ui_action_ledger") == {"uil-" + B}
    assert {r[0] for r in _q(store, "SELECT user_id FROM memory_consolidation_state")} == {B}
    assert {r[0] for r in _q(store, "SELECT user_id FROM person_relationships")} == {B}
    assert [r[0] for r in _q(store, "SELECT transcript FROM ambient_memory ORDER BY id")] == ["overheard", "legacy"], \
        "A's two ambient rows (by user_id, and by A's speaker profile) go; B's stay"


def test_a_session_nobody_else_spoke_in_goes_whole_with_its_runs(env, store):
    svc, _col = env
    _delete(svc)
    assert "s-" + A not in _ids(store, "chat_sessions")
    assert "m-" + A not in _ids(store, "chat_messages")
    assert "run-" + A not in _ids(store, "chat_ag_ui_runs")


def test_a_session_the_member_owns_where_another_member_spoke_keeps_the_session_and_the_others_turns(env, store):
    svc, _col = env
    _delete(svc)
    assert "s-shared" in _ids(store, "chat_sessions")
    assert _q(store, "SELECT user_id FROM chat_sessions WHERE id = 's-shared'") == [(A,)], "the owner column is left as it is"
    assert {r[0] for r in _q(store, "SELECT id FROM chat_messages WHERE session_id = 's-shared'")} == {"m-sh-b"}, \
        "A's unnamed (owner's) and named turns go; B's stays"
    assert {r[0] for r in _q(store, "SELECT id FROM chat_ag_ui_runs WHERE session_id = 's-shared'")} == {"run-sh-b"}, \
        "the run A started goes, the run B started stays"


def test_the_members_own_turns_in_another_members_session_go_and_the_rest_stays(env, store):
    svc, _col = env
    _delete(svc)
    assert {r[0] for r in _q(store, "SELECT id FROM chat_messages WHERE session_id = ?", ("s-" + B,))} == {"m-" + B}, \
        "A's named turn in B's session goes; B's own turn stays"
    assert "s-" + B in _ids(store, "chat_sessions") and "run-" + B in _ids(store, "chat_ag_ui_runs")
    assert _ids(store, "chat_messages") == {"m-" + B, "m-sh-b"}


def test_shared_objects_stay_and_the_members_private_ones_go(env, store):
    svc, _col = env
    _delete(svc)
    assert _ids(store, "lists") == {"list-family", "list-" + B}
    assert _ids(store, "list_items") == {"li-fam-1", "li-fam-2", "li-" + B}, "authorship gap: a family list's items stay"
    assert _q(store, "SELECT assigned_to FROM list_items WHERE id = 'li-fam-1'") == [(None,)], "A's assignment is cleared"
    assert _ids(store, "people") == {"pp-family", "pp-" + B}
    assert _ids(store, "people_field_values") == {"pfv-family", "pfv-" + B}
    assert _ids(store, "person_gift_ideas") == {"gift-fam-b", "gift-priv-" + B}, "A's entries go on every contact"
    assert _ids(store, "person_relationships") == {"rel-b"}


def test_another_members_note_about_a_deleted_private_contact_keeps_its_row(env, store):
    svc, _col = env
    _delete(svc)        # foreign keys ON: a parent-first order, or a stray link, raises here
    assert _q(store, "SELECT user_id, person_id FROM notes WHERE id = 'note-b-on-a'") == [(B, None)]


def test_a_second_delete_is_a_no_op(env, store):
    svc, _col = env
    _delete(svc)
    before = {t: _ids(store, t) for t in ("notes", "lists", "people", "chat_sessions")}
    _delete(svc)
    assert before == {t: _ids(store, t) for t in before}


def test_a_store_that_cannot_be_cleared_fails_the_delete(env, monkeypatch):
    svc, _col = env

    @contextlib.asynccontextmanager
    async def down():
        raise ConnectionError("store down")
        yield  # pragma: no cover

    monkeypatch.setattr(mof, "_db", down)
    with pytest.raises(memory_service.MemoryServiceError, match="member-owned erasure failed"):
        _delete(svc)


def test_a_table_that_was_never_migrated_is_nothing_to_clear(env, monkeypatch, tmp_path):
    svc, _col = env

    async def open_():
        db = await aiosqlite.connect(str(tmp_path / "empty.db"))
        await db.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, content TEXT)")
        await db.execute("INSERT INTO notes VALUES ('n', ?, 'x')", (A,))
        await db.commit()
        return db
    db = asyncio.run(open_())

    @contextlib.asynccontextmanager
    async def ctx():
        yield db
    monkeypatch.setattr(mof, "_db", ctx)
    _delete(svc)
    assert _q(db, "SELECT COUNT(*) FROM notes") == [(0,)]
    asyncio.run(db.close())


def test_every_owned_table_is_a_real_migrated_table_with_a_user_id():
    """The OWNED list names real tables: each is created by a migration with a ``user_id`` column (a typo would be a silent no-op)."""
    import re
    from pathlib import Path

    text = "\n".join(p.read_text() for p in sorted((Path(__file__).resolve().parent.parent / "alembic" / "versions").glob("*.py")))
    for t in mof.OWNED:
        m = re.search(rf"CREATE TABLE IF NOT EXISTS {t}\s*\((.*?)\n\s*\)", text, re.S)
        assert m, f"{t}: no CREATE TABLE in the migrations"
        added = re.search(rf"ALTER TABLE {t}\s+ADD COLUMN (?:IF NOT EXISTS )?user_id\b", text)   # e.g. ambient_memory (0017)
        assert re.search(r"\buser_id\b", m.group(1)) or added, f"{t}: no user_id column"
