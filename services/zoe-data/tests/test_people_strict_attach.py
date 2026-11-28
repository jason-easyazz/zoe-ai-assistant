"""People are never attached to a guess (``ZOE_PEOPLE_STRICT_ATTACH``; person-merge audit 2026-11-28, risks 1 to 4).

Owner rule: memory must be flawless, and one person's facts landing on another is the worst outcome. With the flag ON a
person fact, a relationship edge or a role reaches an existing person only when the name is surely theirs; anything
less is kept as a PENDING candidate that names (by id) the person it might be. With the flag OFF every writer behaves
as it did before: each rule here has a flag-off pin beside it.

Real in-memory SQLite for the people tables, an in-memory fake for the memory store. Invented names only. Every test
names the negative control that was run against it (the rule broken, the test seen red, the rule restored).
"""
from __future__ import annotations

import aiosqlite
import pytest

import person_extractor as pe
from memory_service import MemoryRef

pytestmark = pytest.mark.ci_safe
U = "demo-strict-attach"          # a DEMO member, never a real person
FLAG = "ZOE_PEOPLE_STRICT_ATTACH"


class Store:
    """The slice of MemoryService the person writers use: entity-keyed rows, edit-in-place supersede, held candidates."""

    def __init__(self):
        self.rows: dict[str, MemoryRef] = {}
        self.held: list[tuple[str, dict]] = []
        self.n = 0

    def add(self, text, **meta):
        self.n += 1
        md = {"status": "approved", "user_id": U, **meta}
        extra = md.pop("metadata", None) or {}
        md.update(extra)
        self.rows[f"m{self.n}"] = MemoryRef(id=f"m{self.n}", text=text, metadata=md)
        return self.rows[f"m{self.n}"]

    async def search(self, text, user_id, limit=3, **kw):
        return []

    async def get(self, mem_id):
        return self.rows.get(mem_id)

    async def ingest(self, text, *, user_id, source, **kw):
        return self.add(text, source=source, **{k: v for k, v in kw.items() if v is not None})

    async def list_by_entity(self, user_id, entity_ids, *, status="approved"):
        return [r for r in self.rows.values() if r.metadata.get("entity_id") in entity_ids
                and r.metadata.get("status") == status and r.metadata.get("user_id") == user_id]

    async def list_by_status(self, *, user_id, status="pending", limit=100, offset=0, strict=False):
        return [r for r in self.rows.values() if r.metadata.get("status") == status]

    async def relink_entity(self, user_id, mem_id, entity_type, entity_id):
        self.rows[mem_id].metadata.update(entity_type=entity_type, entity_id=entity_id)
        return True

    async def review(self, mem_id, *, decision, actor, edits=None, **kw):
        old = self.rows[mem_id]
        if decision == "archive":
            old.metadata["status"] = "archived"
            return old
        old.metadata["status"] = "superseded"
        keep = {k: old.metadata[k] for k in ("entity_type", "entity_id", "pattern_type") if k in old.metadata}
        return self.add(edits, supersedes=mem_id, **keep)

    async def record_candidate(self, text, **kw):
        self.held.append((text, kw))
        return f"held{len(self.held)}"

    def current(self, entity_id=None):
        return sorted(r.text for r in self.rows.values() if r.metadata.get("status") == "approved"
                      and (entity_id is None or r.metadata.get("entity_id") == entity_id))


@pytest.fixture
def store(monkeypatch):
    s = Store()
    import memory_service

    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    return s


@pytest.fixture
async def db():
    d = await aiosqlite.connect(":memory:")
    d.row_factory = aiosqlite.Row
    await d.execute("""CREATE TABLE people (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, relationship TEXT,
        circle TEXT, context TEXT, visibility TEXT, notes TEXT, deleted INTEGER NOT NULL DEFAULT 0,
        is_partial INTEGER NOT NULL DEFAULT 0, notification_count INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT,
        last_contacted_at TEXT)""")
    await d.execute("""CREATE TABLE person_relationships (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, person_a_id TEXT NOT NULL,
        person_b_id TEXT NOT NULL, rel_type TEXT NOT NULL, rel_a_to_b TEXT NOT NULL, rel_b_to_a TEXT NOT NULL, rel_group TEXT NOT NULL,
        notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, valid_from TEXT, valid_to TEXT, superseded_by TEXT,
        authority TEXT, origin TEXT, close_reason TEXT, turn_id TEXT, quote_span TEXT, speaker_rank INTEGER)""")
    await d.execute("CREATE UNIQUE INDEX pr_active ON person_relationships(user_id, person_a_id, person_b_id) WHERE valid_to IS NULL")
    await d.execute("""CREATE TABLE person_important_dates (id TEXT PRIMARY KEY, person_id TEXT, user_id TEXT, label TEXT,
        date_type TEXT, month INTEGER, day INTEGER, year INTEGER, mem_id TEXT)""")
    await d.execute("""CREATE TABLE person_activities (id TEXT PRIMARY KEY, person_id TEXT, user_id TEXT, activity_type TEXT,
        description TEXT, source TEXT, venue TEXT, session_id TEXT, mem_id TEXT)""")
    await d.commit()
    yield d
    await d.close()


async def _person(db, pid, name, **cols):
    cols = {"id": pid, "user_id": U, "name": name, **cols}
    await db.execute(f"INSERT INTO people ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))
    await db.commit()


async def _all(db, sql):
    async with db.execute(sql) as cur:
        return [tuple(r) for r in await cur.fetchall()]


def _set(monkeypatch, on: bool):
    monkeypatch.setenv(FLAG, "1") if on else monkeypatch.delenv(FLAG, raising=False)


def _bases(store):
    return [(kw.get("basis"), kw.get("status"), (kw.get("extra") or {}).get("proposed_person_id")) for _t, kw in store.held]


# ── risk 1: a prefix is never an attachment ──────────────────────────────────────────────────────────────────────────

async def _annabel_with_a_birthday(db, store):
    await _person(db, "p-annabel", "Annabel")
    store.add("Annabel's birthday is 15 March", entity_type="person", entity_id="p-annabel", pattern_type="birthday")


@pytest.mark.parametrize("via", ["regex", "model"])
async def test_a_short_form_never_overwrites_the_only_contact_it_is_a_prefix_of(db, store, monkeypatch, via):
    """The audit's test: one contact "Annabel" with a birthday on file; "Ann's birthday is 3 June" must leave Annabel's
    birthday as it was and leave a pending candidate that proposes (by id) the person it might be. Both writers.
    Control: ``_attach_hold_basis`` made to return "" for the prefix tier -> red (Annabel's row is superseded with 3 June
    and a date row is written on her id)."""
    _set(monkeypatch, True)
    await _annabel_with_a_birthday(db, store)
    if via == "regex":
        assert await pe.process_text("Ann's birthday is 3 June", user_id=U, db=db) == 0
    else:
        assert await pe.apply_person_fact("Ann", "birthday", "3 June", user_id=U, source="conversation", db=db,
                                          source_excerpt="Ann's birthday is 3 June") is False
    assert store.current() == ["Annabel's birthday is 15 March"]                 # untouched, and no slug row beside it
    assert await _all(db, "SELECT * FROM person_important_dates") == []
    assert await _all(db, "SELECT * FROM person_activities") == []
    assert _bases(store) == [("prefix_match", "pending", "p-annabel")]
    assert "3 June" in store.held[0][0]                                          # the belief is kept, not dropped


async def test_flag_off_a_prefix_hit_attaches_as_before(db, store, monkeypatch):
    """Flag-off pin: main's behaviour is unchanged - the prefix hit attaches, the same-kind reconcile replaces Annabel's
    birthday, the date row lands on her id, nothing is held. (This is the harm the flag removes; it is pinned so OFF
    stays byte-identical.) Control: the test fails if the strict rule runs with the flag unset (``strict_attach_enabled``
    forced True -> the held list is no longer empty)."""
    _set(monkeypatch, False)
    await _annabel_with_a_birthday(db, store)
    assert await pe.process_text("Ann's birthday is 3 June", user_id=U, db=db) == 1
    assert store.current("p-annabel") == ["Ann's birthday is 3 June"] and store.held == []
    assert [r[1] for r in await _all(db, "SELECT * FROM person_important_dates")] == ["p-annabel"]


async def test_a_prefix_hit_never_gets_an_edge_and_mints_nobody(db, store, monkeypatch):
    """"Ann is Tomas Reyes's sister" with only Annabel on file: no edge to Annabel, no stub for Tomas left half-made, the
    edge kept as a pending candidate. Flag off: the edge is written to Annabel (as on main).
    Control: the ``_held_edge`` loop removed from ``_write_relationship`` -> red (one edge on p-annabel, a Tomas stub)."""
    await _person(db, "p-annabel", "Annabel")
    _set(monkeypatch, True)
    await pe._write_relationship(U, "Ann", "Tomas Reyes", "sibling", "family", db, context_text="Ann is Tomas Reyes's sister")
    assert await _all(db, "SELECT id FROM person_relationships") == []
    assert await _all(db, "SELECT name FROM people") == [("Annabel",)]
    (text, kw), = store.held
    assert text == "Ann is Tomas Reyes's sibling." and kw["basis"] == "prefix_match" and kw["status"] == "pending"
    assert kw["extra"]["proposed_person_id"] == "p-annabel" and kw["extra"]["ambiguous_name"] == "Ann"
    _set(monkeypatch, False)
    await pe._write_relationship(U, "Ann", "Tomas Reyes", "sibling", "family", db)
    assert [r[0] for r in await _all(db, "SELECT person_a_id FROM person_relationships")] == ["p-annabel"]


async def test_a_list_owner_matched_by_prefix_is_held(db, store, monkeypatch):
    """"Ann has two kids, Mika and Juno" with only Annabel on file: the list is not filed on Annabel and no child is
    linked to her. Flag off: the fact is keyed to Annabel (as on main).
    Control: the ``_attach_hold_basis`` call removed from ``named_relations._apply_one`` -> red (the fact carries
    entity_id p-annabel)."""
    import named_relations as nr

    await _person(db, "p-annabel", "Annabel")
    _set(monkeypatch, True)
    assert await nr.apply_named_relations("Ann has two kids, Mika and Juno.", user_id=U, db=db) == 0
    assert store.current() == [] and await _all(db, "SELECT id FROM person_relationships") == []
    assert _bases(store) == [("prefix_match", "pending", "p-annabel")]
    _set(monkeypatch, False)
    assert await nr.apply_named_relations("Ann has two kids, Mika and Juno.", user_id=U, db=db) == 1
    assert store.current("p-annabel") == ["Ann has two kids, Mika and Juno."]


@pytest.mark.parametrize("on", [True, False])
async def test_the_full_name_still_attaches_at_once(db, store, monkeypatch, on):
    """The opposite case: the exact name is the person - the birthday lands on Annabel at once and replaces her old one,
    nothing is held. Same with the flag on or off.
    Control: ``_attach_hold_basis`` made to hold EVERY unique match -> red with the flag on (nothing attached)."""
    _set(monkeypatch, on)
    await _annabel_with_a_birthday(db, store)
    assert await pe.process_text("Annabel's birthday is 3 June", user_id=U, db=db) == 1
    assert store.current("p-annabel") == ["Annabel's birthday is 3 June"] and store.held == []
    assert [r[1:2] + r[5:7] for r in await _all(db, "SELECT * FROM person_important_dates")] == [("p-annabel", 6, 3)]
