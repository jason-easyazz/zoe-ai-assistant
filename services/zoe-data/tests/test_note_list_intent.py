"""QA round 3: "what notes do I have?" reads ONLY the member's own notes table (never a contact's notes shown in the memory
packet), says so when there are none, and the packet labels a contact's notes as about that person. Real SQL on an in-memory
sqlite; invented demo data. ``ci_safe``."""
from __future__ import annotations

import asyncio
import contextlib

import aiosqlite
import pytest

import intent_router as ir
import zoe_memory_compose as zc

pytestmark = pytest.mark.ci_safe

ME, OTHER = "demo_notes_member_1", "demo_notes_member_2"

PHRASES = [
    "what notes do I have", "What notes do I have?", "what notes do i have saved", "show my notes", "list my notes",
    "read my notes", "show me my notes", "list all my notes", "what's in my notes", "do I have any notes",
    "tell me my notes", "read me my notes",
]
NOT_LIST = [
    "make a note about peanuts", "search my notes for peanuts", "find notes about gas", "add a note pad to the list",
    "what notes should i take", "note that dana is allergic to peanuts", "what is a note",
]


def _run(c):
    return asyncio.run(c)


async def _db():
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await db.execute("CREATE TABLE notes (id TEXT, user_id TEXT, title TEXT, content TEXT, category TEXT, created_at TEXT, deleted INT DEFAULT 0)")
    await db.execute("CREATE TABLE people (id TEXT, user_id TEXT, name TEXT, relationship TEXT, notes TEXT)")
    await db.execute("INSERT INTO people VALUES ('p1', ?, 'Dana', 'friend', 'allergic to peanuts')", (ME,))
    return db


def _ask(monkeypatch, notes, phrase="what notes do I have?"):
    async def go():
        db = await _db()
        for i, (uid, title, deleted) in enumerate(notes):
            await db.execute("INSERT INTO notes VALUES (?,?,?,?,?,?,?)", (f"n{i}", uid, title, f"{title} body", "general", f"2026-12-0{i + 1}", deleted))

        @contextlib.asynccontextmanager
        async def ctx():
            yield db

        import database
        monkeypatch.setattr(database, "get_db_ctx", ctx)
        intent = ir.detect_intent(phrase)
        assert intent is not None and intent.name == "note_list", intent
        out = await ir._execute_note_list_direct(intent, ME)
        await db.close()
        return out
    return _run(go())


def test_member_with_no_notes_is_told_so_from_the_notes_table_only(monkeypatch):
    # scope: the direct answer reads only `notes`; the contact-text leak path (the packet) is covered by
    # test_contact_leak_packet_labels_contact_fact_as_about_the_contact below
    out = _ask(monkeypatch, [(OTHER, "Not mine", 0)])
    assert out == "You don't have any notes."
    assert "peanut" not in out.lower() and "dana" not in out.lower()


def test_lists_exactly_the_members_own_notes(monkeypatch):
    out = _ask(monkeypatch, [(ME, "Gas stove how-to", 0), (ME, "Wifi password hint", 0), (OTHER, "Secret", 0), (ME, "Deleted one", 1)])
    assert "Gas stove how-to" in out and "Wifi password hint" in out
    assert "Secret" not in out and "Deleted one" not in out and "peanut" not in out.lower()
    assert out.startswith("You have 2 notes")


@pytest.mark.parametrize("phrase", PHRASES)
def test_phrasings_route_to_note_list(phrase):
    i = ir.detect_intent(phrase)
    assert i is not None and i.name == "note_list", (phrase, i)


@pytest.mark.parametrize("phrase", NOT_LIST)
def test_other_note_phrasings_keep_their_route(phrase):
    i = ir.detect_intent(phrase)
    assert i is None or i.name != "note_list", (phrase, i)


def test_search_and_create_routes_unchanged():
    assert ir.detect_intent("search my notes for gas").name == "note_search"
    assert ir.detect_intent("make a note about gas").name == "note_create"


def test_note_list_is_registered_like_note_search():
    import json, pathlib
    table = json.loads((pathlib.Path(ir.__file__).parent / "authority_table.json").read_text())
    flat = json.dumps(table)
    assert '"note_list"' in flat
    import guest_policy
    assert "note_list" in guest_policy.USER_SCOPED_INTENTS and "note_list" in ir._GUEST_GATED_INTENTS


# -- the packet: a contact's notes read as about that contact -------------------------------------------------------------------------

@pytest.mark.parametrize("dossier", [False, True])
def test_person_line_is_prefixed_with_the_name(monkeypatch, dossier):
    monkeypatch.setattr(zc, "person_dossier_enabled", lambda: dossier)
    data = {"people": [{"id": "p1", "name": "Dana", "relationship": "friend", "notes": "allergic to peanuts"}], "relationships": [], "dates": [], "facts": {}}
    lines, _ = zc._build_lines(data, "")
    assert lines and lines[0].startswith("- about Dana"), lines
    assert "allergic to peanuts" in lines[0] and zc.CITE_PEOPLE in lines[0]


def test_packet_carries_the_people_rule_line_only_with_people_lines():
    from routers import memories as m
    packet = m._fold_relational_block({"packet": "## What I know about you\n- x [mem:1]", "refs": [], "count": 0},
                                      {"lines": ["- about Dana (friend): allergic to peanuts [people]"], "refs": [{}]})
    assert "never the member's own notes or facts" in packet["packet"]
    assert packet["packet"].startswith("## What I know about you\n- x [mem:1]")      # the vector packet is untouched
    assert m._fold_relational_block({"packet": "p", "refs": [], "count": 0}, {"lines": [], "refs": []})["packet"] == "p"


def test_contact_leak_packet_labels_contact_fact_as_about_the_contact(monkeypatch):
    """The fallback path (no direct answer): the REAL compose + fold builds the people section from a contact row, and the
    brain sees it labelled as the contact's, with the rule line, never as the member's own note."""
    from routers import memories as m

    async def fetch(_db, _uid, _focus):
        return {"people": [{"id": "p1", "name": "Dana", "relationship": "friend", "notes": "allergic to peanuts"}],
                "relationships": [], "dates": [], "facts": {}}

    monkeypatch.setattr(zc, "compose_enabled", lambda: True)
    monkeypatch.setattr(zc, "person_dossier_enabled", lambda: False)
    monkeypatch.setattr(zc, "_fetch_relational", fetch)
    block = _run(zc.compose_relational_block(ME, "what notes do I have?", object(), focus_ids=["p1"]))
    packet = m._fold_relational_block({"packet": "", "refs": [], "count": 0}, block)["packet"]
    assert "- about Dana (friend): allergic to peanuts [people]" in packet
    assert "never the member's own notes or facts" in packet
    assert "- Dana" not in packet


def test_a_db_failure_logs_only_the_exception_class(monkeypatch, caplog):
    secret = "SECRET-NOTE-BODY-123"

    @contextlib.asynccontextmanager
    async def boom():
        raise RuntimeError(f"insert failed: {secret}")
        yield  # pragma: no cover

    import database
    monkeypatch.setattr(database, "get_db_ctx", boom)
    with caplog.at_level("DEBUG"):
        out = _run(ir._execute_note_list_direct(ir.Intent("note_list", {}), ME))
    assert out is None
    assert "RuntimeError" in caplog.text and secret not in caplog.text
