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


# ── risk 2: the only Sam on file is not every Sam ────────────────────────────────────────────────────────────────────

async def _dates(db):
    return [r[1] for r in await _all(db, "SELECT * FROM person_important_dates")]


@pytest.mark.parametrize("role_on_file", ["coworker", None])
async def test_a_first_name_with_another_role_or_no_support_is_held_not_absorbed(db, store, monkeypatch, role_on_file):
    """The audit's test: "Sam Jones" is on file (a coworker, or with no role at all); "my nephew Sam loves trains" must
    not land on Sam Jones. It is held as a pending candidate that proposes him by id; nothing is written to his rows.
    Control: the ``token`` branch of ``_attach_hold_basis`` removed -> red (the preference row carries entity_id p-sam
    and an activity row is written on him)."""
    _set(monkeypatch, True)
    await _person(db, "p-sam", "Sam Jones", relationship=role_on_file)
    assert await pe.process_text("my nephew Sam loves trains", user_id=U, db=db) == 0
    assert store.current() == [] and await _all(db, "SELECT * FROM person_activities") == []
    assert _bases(store) == [("first_name_only", "pending", "p-sam")]
    assert await pe.apply_person_fact("Sam", "birthday", "3 June", user_id=U, source="conversation", db=db,
                                      source_excerpt="my nephew Sam's birthday is 3 June") is False
    assert store.current() == [] and await _dates(db) == []
    assert [b for b, _s, _p in _bases(store)] == ["first_name_only", "first_name_only"]


async def test_flag_off_a_lone_first_name_attaches_as_before(db, store, monkeypatch):
    """Flag-off pin: on main the only Sam on file takes the fact. Control: ``strict_attach_enabled`` forced True -> red."""
    _set(monkeypatch, False)
    await _person(db, "p-sam", "Sam Jones", relationship="coworker")
    assert await pe.process_text("my nephew Sam loves trains", user_id=U, db=db) == 1
    assert len(store.current("p-sam")) == 1 and store.held == []


@pytest.mark.parametrize("stored,role,said", [
    ("Mika Reyes", "daughter", "my daughter Mika's birthday is 3 June"),        # the role said is the role on file
    ("Mika Reyes", "child", "my daughter Mika's birthday is 3 June"),           # a kind of the role on file
    ("Mika Reyes", None, "Mika Reyes is visiting. Mika's birthday is 3 June"),  # the full name stands in the same words
    ("Mika", None, "Mika's birthday is 3 June"),                                # the exact name: no context needed
])
async def test_a_known_person_still_gets_their_birthday(db, store, monkeypatch, stored, role, said):
    """The opposite case: an unambiguous known person still gets their birthday at once, flag on - by the exact name, or
    by a first name with support the words give (the supporting-context rule, ``name_context_supports``).
    Control: ``name_context_supports`` made to return False always -> the three first-name rows go red (held, no date
    row); the exact-name row stays green, as it must."""
    _set(monkeypatch, True)
    await _person(db, "p-mika", stored, relationship=role)
    await pe.process_text(said, user_id=U, db=db)
    assert await _dates(db) == ["p-mika"] and store.held == []
    assert any("3 June" in t for t in store.current("p-mika"))


@pytest.mark.parametrize("handle,stored,role,text,ok", [
    ("Sam", "Sam Jones", "nephew", "my nephew Sam likes trains", True),
    ("Sam", "Sam Jones", "nephew", "Sam, my nephew, likes trains", True),
    ("Lena", "Lena Park", "Mum", "Lena is my mother", True),                    # everyday synonyms of the role on file
    ("Sam", "Sam Jones", "coworker", "my nephew Sam likes trains", False),      # a different role: somebody else
    ("Sam", "Sam Jones", "", "my nephew Sam likes trains", False),              # no role on file to agree with
    ("Sam", "Sam Jones", "nephew", "Sam likes trains", False),                  # nothing said about who Sam is
    ("Sam", "Sam Jones", "nephew", "Sam and my nephew went out", False),        # the role is not put on this name
    ("Sam", "Sam Jones", "", "Sam Jones's birthday is soon. Sam likes trains", True),
    ("Sam", "Sam Jones", "", "Sam met Tomas Jones", False),                     # the words are there, the name is not
    ("Sam", "Sam Jones", "coworker", "Sam Jones is here. my nephew Sam likes trains", False),   # a conflict outranks the full name
    ("Sam", "Sam", "", "Sam likes trains", False),                              # one word is never a "full name" (the idle relinker)
    ("Sam", "Sam Jones", "nephew", "Alex's nephew Sam loves trains", False),    # somebody else's nephew is not the member's
    ("Sam", "Sam Jones", "nephew", "Alex's nephew Sam loves trains. my nephew Sam likes cake", True),   # the member's own role still counts
    ("Sam", "Sam Jones", "", "Jones is visiting. Sam's birthday is 3 June", False),   # a full name cannot be built across a full stop
    ("Sam", "Sam Jones", "", "Hi Sam. Jones is here", False),
    # one matching role never outweighs a conflicting one in the same words (another Sam)
    ("Sam", "Sam Jones", "nephew", "my nephew Sam likes trains. my boss Sam's birthday is 3 June", False),
    # "Sam has a daughter called Mika": Sam OWNS the role, Mika holds it
    ("Sam", "Sam Jones", "daughter", "Sam has a daughter called Mika. Sam's birthday is 3 June", False),
    ("Sam", "Sam Jones", "daughter", "my daughter Sam likes trains", True),
])
def test_the_supporting_context_rule(handle, stored, role, text, ok):
    """The rule itself, pure: the role on file said about this name, or the full stored name in the same words; never
    across a stated role that differs. Control: the conflict line (``if stated and role_on_file``) removed -> the
    "conflict outranks the full name" row goes red."""
    assert pe.name_context_supports(handle, stored, role, text) is ok


async def test_a_first_name_edge_is_held_and_a_full_name_edge_lands(db, store, monkeypatch):
    """"Sam is Tomas Reyes's brother" with only Sam Jones on file: held (no edge on Sam Jones, no Tomas stub). The full
    name writes the edge at once. Control: the ``token`` branch removed -> red (an edge lands on p-sam from "Sam")."""
    _set(monkeypatch, True)
    await _person(db, "p-sam", "Sam Jones")
    await pe._write_relationship(U, "Sam", "Tomas Reyes", "sibling", "family", db, context_text="Sam is Tomas Reyes's brother")
    assert await _all(db, "SELECT id FROM person_relationships") == [] and await _all(db, "SELECT name FROM people") == [("Sam Jones",)]
    assert _bases(store) == [("first_name_only", "pending", "p-sam")]
    await pe._write_relationship(U, "Sam Jones", "Tomas Reyes", "sibling", "family", db,
                                 context_text="Sam Jones is Tomas Reyes's brother")
    assert [r[0] for r in await _all(db, "SELECT person_a_id FROM person_relationships")] == ["p-sam"]


class _Dollar:
    """The asyncpg-style face ``memory_extractor`` talks to, over aiosqlite."""

    def __init__(self, db):
        self._db = db

    async def execute(self, sql, *args):
        import re as _re

        return await self._db.execute(_re.sub(r"\$\d+", "?", sql), args[0] if len(args) == 1 and isinstance(args[0], tuple) else args)


async def test_the_template_writer_links_a_first_name_only_with_support(db, monkeypatch):
    """The third writer (``memory_extractor._resolve_person_link``, the "remember ..." templates) hard-linked a fact on a
    whole-word hit too. Strict: the exact name links; a first name links only with support; otherwise the fact stays
    ``person_pending`` (kept, recallable, not on anybody). Flag off: the first name links, as on main.
    Control: ``_strict_link_refused`` made to return False -> red (the unsupported first name links to p-sam)."""
    import memory_extractor as me

    await _person(db, "p-sam", "Sam Jones", relationship="nephew")
    d = _Dollar(db)
    _set(monkeypatch, True)
    assert await me._resolve_person_link("Sam", U, d, "Sam likes trains") == ("person_pending", "slug:sam")
    assert await me._resolve_person_link("Sam", U, d, "my nephew Sam likes trains") == ("person", "p-sam")
    assert await me._resolve_person_link("Sam Jones", U, d, "") == ("person", "p-sam")
    _set(monkeypatch, False)
    assert await me._resolve_person_link("Sam", U, d, "Sam likes trains") == ("person", "p-sam")


# ── risk 3: unknown people of one name are not one person ────────────────────────────────────────────────────────────

SLUG = "slug:sam"


async def test_two_unknown_people_of_one_name_keep_their_own_birthdays(db, store, monkeypatch):
    """The audit's test: nobody called Sam is on file; a nephew Sam's birthday, then a boss Sam's. Both must survive (they
    share the key ``slug:sam``; on main the second replaced the first). Flag off: one birthday per name, as on main -
    the next one replaces a row and archives the other.
    Control: the ``strict and not known`` filter removed from ``_reconcile_same_kind_entity_row`` -> red (one row left)."""
    _set(monkeypatch, True)
    await pe.process_text("my nephew Sam's birthday is 3 March", user_id=U, db=db)
    await pe.process_text("my boss Sam's birthday is 9 June", user_id=U, db=db)
    assert store.current(SLUG) == ["Sam's birthday is 3 March", "Sam's birthday is 9 June"]
    _set(monkeypatch, False)
    await pe.process_text("Sam's birthday is 1 May", user_id=U, db=db)
    assert store.current(SLUG) == ["Sam's birthday is 1 May"]          # main: both earlier Sams' birthdays are gone


@pytest.mark.parametrize("first,second,excerpt", [
    ("my nephew Sam's birthday is 3 March", "Sam's birthday is 4 March", "my nephew Sam's birthday is 4 March"),
    ("Sam's birthday is 3 March", "Sam's birthday is 4 March", "actually Sam's birthday is 4 March, not 3 March"),
])
async def test_the_same_unknown_person_can_still_be_corrected(db, store, monkeypatch, first, second, excerpt):
    """The opposite case: the words show it is the SAME unknown Sam (the same role said both times, or an explicit
    correction that names the old value), so the new value replaces the old one - one current birthday, flag on.
    Control: ``_same_unknown_person`` made to return False always -> red (two current rows)."""
    _set(monkeypatch, True)
    await pe.process_text(first, user_id=U, db=db)
    await pe._ingest_to_mempalace(second, U, "Sam", None, pattern_type="birthday", source_excerpt=excerpt)
    assert store.current(SLUG) == [second]


async def test_a_matching_role_beside_a_conflicting_one_does_not_replace_another_unknown_persons_fact(db, store, monkeypatch):
    """Review (Codex P1, #2746): the new words give "Sam" the stored row's role AND a conflicting one ("my nephew Sam likes
    trains. my boss Sam's birthday is 9 June" names two Sams). That is not the same unknown Sam: the nephew's birthday is
    kept and the boss's is stored beside it. Control (same test): the same role alone still corrects (one current row).
    Negative control: with ``_same_unknown_person`` accepting ANY matching role (the old ``any``) -> red (one row left)."""
    _set(monkeypatch, True)
    await pe.process_text("my nephew Sam's birthday is 3 March", user_id=U, db=db)
    await pe._ingest_to_mempalace("Sam's birthday is 9 June", U, "Sam", None, pattern_type="birthday",
                                  source_excerpt="my nephew Sam likes trains. my boss Sam's birthday is 9 June")
    assert store.current(SLUG) == ["Sam's birthday is 3 March", "Sam's birthday is 9 June"]
    row = type("Row", (), {"metadata": {"source_excerpt": "my nephew Sam's birthday is 3 March"},
                           "text": "Sam's birthday is 3 March"})()
    assert pe._same_unknown_person(row, "Sam", "my nephew Sam likes trains. my boss Sam's birthday is 9 June") is False
    assert pe._same_unknown_person(row, "Sam", "my nephew Sam's birthday is 4 March") is True


async def test_a_correction_only_replaces_with_the_value_it_states(db, store, monkeypatch):
    """Review (Codex P1, #2746): a correction ("actually Sam's birthday is 4 March, not 3 March") supports ONLY the value it
    states. In the same turn another Sam's birthday ("my nephew Sam's birthday is 9 June") must not ride on that correction
    and replace the boss's row: it is stored beside it. The correction's own value (4 March) still replaces (control).
    Negative control: the new-value check removed from ``_same_unknown_person`` -> red (the 9 June fact replaces 3 March)."""
    excerpt = "actually Sam's birthday is 4 March, not 3 March. my nephew Sam's birthday is 9 June"
    row = type("Row", (), {"metadata": {"source_excerpt": "my boss Sam's birthday is 3 March"},
                           "text": "Sam's birthday is 3 March"})()
    assert pe._same_unknown_person(row, "Sam", excerpt, "Sam's birthday is 4 March") is True
    assert pe._same_unknown_person(row, "Sam", excerpt, "Sam's birthday is 9 June") is False
    _set(monkeypatch, True)
    await pe.process_text("my boss Sam's birthday is 3 March", user_id=U, db=db)
    await pe._ingest_to_mempalace("Sam's birthday is 9 June", U, "Sam", None, pattern_type="birthday", source_excerpt=excerpt)
    assert store.current(SLUG) == ["Sam's birthday is 3 March", "Sam's birthday is 9 June"]


async def test_a_known_person_never_swallows_the_rows_of_the_unknown_ones(db, store, monkeypatch):
    """A birthday was said for an unknown Sam (slug row). Later a contact "Sam" exists and gets a different birthday:
    the slug row must stay as it was (it may be another Sam's); the contact gets its own row. Flag off: whatever main does today
    (the new birthday ends on the slug row).
    Control: ``entity_ids = [entity_id]`` removed (the slug listed again for a known id) -> red (the slug row is gone)."""
    _set(monkeypatch, True)
    await pe.process_text("Sam's birthday is 3 March", user_id=U, db=db)
    await _person(db, "p-sam", "Sam")
    await pe.process_text("Sam's birthday is 9 June", user_id=U, db=db)
    assert store.current(SLUG) == ["Sam's birthday is 3 March"] and store.current("p-sam") == ["Sam's birthday is 9 June"]
    _set(monkeypatch, False)
    await pe.process_text("Sam's birthday is 1 May", user_id=U, db=db)
    # flag off = main as it is today (checked by running the same three statements on main's files: identical state)
    assert store.current(SLUG) == ["Sam's birthday is 1 May"] and store.current("p-sam") == []


def _pending(mem_id, text, said=None, slug=SLUG, kind="birthday"):
    return mem_id, {"user_id": U, "entity_type": "person_pending", "entity_id": slug, "pattern_type": kind,
                    "source_excerpt": said or text}, text


async def _relink(db, monkeypatch, rows):
    """Run the idle relinker over ``rows`` (``_pending`` tuples); returns the ids it re-keyed to a person."""
    import memory_digest as md
    from test_memory_linkage_hygiene import _DB, _FakeCollection, _FakeCollectionSvc, _patch_memory_service

    class Col(_FakeCollection):
        def get(self, where=None, include=None, ids=None):
            out = super().get(where=where, include=include, ids=ids)
            if include and "documents" in include:
                out["documents"] = [texts[i] for i in out["ids"]]
            return out

    texts = {mid: text for mid, _meta, text in rows}
    svc = _FakeCollectionSvc(Col([(mid, meta) for mid, meta, _text in rows]))
    _patch_memory_service(monkeypatch, svc)
    monkeypatch.setenv("ZOE_MEMORY_LINK_RESOLVER_ENABLED", "1")
    res = await md._resolve_pending_person_links(U, db=_DB(db))
    assert res["scanned"] == len(rows) and res["relinked"] == len(svc.relinks)
    return [(mid, pid) for mid, _type, pid in svc.relinks]


TWO_SAMS = [_pending("m-nephew", "Sam's birthday is 3 March", "my nephew Sam's birthday is 3 March"),
            _pending("m-boss", "Sam's birthday is 9 June", "my boss Sam's birthday is 9 June")]


async def test_creating_one_sam_does_not_relink_every_sam(db, monkeypatch):
    """The audit's test: two unknown Sams are pending; a contact "Sam" is created. The name alone links NEITHER. When the
    contact is on file as the member's nephew, only the nephew's row is linked. Flag off: both rows go to whoever was
    created first, as on main.
    Control: the ``_relink_supported`` check removed from the relinker -> red (both rows relinked to p-sam)."""
    _set(monkeypatch, True)
    await _person(db, "p-sam", "Sam")
    assert await _relink(db, monkeypatch, TWO_SAMS) == []
    await db.execute("UPDATE people SET relationship='nephew' WHERE id='p-sam'")
    assert await _relink(db, monkeypatch, TWO_SAMS) == [("m-nephew", "p-sam")]
    _set(monkeypatch, False)
    assert await _relink(db, monkeypatch, TWO_SAMS) == [("m-nephew", "p-sam"), ("m-boss", "p-sam")]


async def test_a_full_name_pending_row_is_still_relinked(db, monkeypatch):
    """The opposite case: a pending fact filed under a FULL name is relinked once that contact exists (flag on), and a
    one-word slug with nothing but the name stays pending. A full-name slug that visibly holds two people (two
    birthdays) is not relinked on the name alone.
    Control: ``_relink_supported`` made to return False always -> red (the full-name row stays pending)."""
    _set(monkeypatch, True)
    await _person(db, "p-sj", "Sam Jones")
    await _person(db, "p-mika", "Mika")
    rows = [_pending("m-full", "Sam Jones works at the bakery", slug="slug:sam_jones", kind="work"),
            _pending("m-bare", "Mika works at the library", slug="slug:mika", kind="work")]
    assert await _relink(db, monkeypatch, rows) == [("m-full", "p-sj")]
    two = [_pending("m-a", "Sam Jones's birthday is 3 March", slug="slug:sam_jones"),
           _pending("m-b", "Sam Jones's birthday is 9 June", slug="slug:sam_jones")]
    assert await _relink(db, monkeypatch, two) == []


# ── risk 4: a list does not stamp a role on a contact who shares one word ────────────────────────────────────────────

async def _roles(db):
    return dict(await _all(db, "SELECT name, relationship FROM people ORDER BY name"))


async def test_my_kids_are_does_not_make_a_shared_first_name_a_child(db, store, monkeypatch):
    """The audit's test: "Sam Jones" is on file with no role; "my kids are Sam and Mika" must not make Sam Jones the
    member's child. Mika (nobody yet) is still created as a child, the list is still kept as a fact, and no second Sam
    is minted. Flag off: Sam Jones is stamped "child", as on main.
    Control: the ``res.tier != "exact"`` guard removed from ``_mint_owned_people`` -> red (Sam Jones: child)."""
    import named_relations as nr

    _set(monkeypatch, True)
    await _person(db, "p-sam", "Sam Jones")
    assert await nr.apply_named_relations("my kids are Sam and Mika", user_id=U, db=db) == 1
    assert await _roles(db) == {"Mika": "child", "Sam Jones": None}
    assert store.current() == ["User has two kids, Sam and Mika."]
    _set(monkeypatch, False)
    await nr.apply_named_relations("my kids are Sam and Mika", user_id=U, db=db)
    assert (await _roles(db))["Sam Jones"] == "child"


async def test_my_kids_are_still_gives_the_exact_name_its_role(db, store, monkeypatch):
    """The opposite case: a contact whose whole name is the listed name gets the role (when it has none), flag on; a role
    already on file is never overwritten.
    Control: the guard changed to refuse EVERY existing row -> red (Sam keeps no role)."""
    import named_relations as nr

    _set(monkeypatch, True)
    await _person(db, "p-sam", "Sam")
    await _person(db, "p-mika", "Mika", relationship="niece")
    await nr.apply_named_relations("my kids are Sam and Mika", user_id=U, db=db)
    assert await _roles(db) == {"Mika": "niece", "Sam": "child"}


async def test_an_unrelated_correction_is_not_identity_evidence_for_replacing_a_row(db, store, monkeypatch):
    """A boss Sam's stored birthday is not replaced by another Sam's because the same turn restates an age ("Sam is 9 now"): the
    correction must name the attribute the row holds. Control: accept any correction whose owner is the name -> red."""
    _set(monkeypatch, True)
    await pe.process_text("my boss Sam's birthday is 3 March", user_id=U, db=db)
    await pe._ingest_to_mempalace("Sam's birthday is 4 March", U, "Sam", None, pattern_type="birthday",
                                  source_excerpt="Sam is 9 now. my nephew Sam's birthday is 4 March")
    assert store.current(SLUG) == ["Sam's birthday is 3 March", "Sam's birthday is 4 March"]


@pytest.mark.parametrize("words,ok", [
    ("my nephew Sam likes trains", True),
    ("my nephew Sam likes trains. my boss Sam's birthday is 3 June", False),     # a conflicting role in the same words
    ("my boss Sam's birthday is 3 June", False),
])
async def test_the_split_slug_relinker_needs_every_stated_role_to_agree(monkeypatch, words, ok):
    """On a slug that holds two people (``split``) a row is relinked only when ALL the roles its words give the name agree with the
    contact's role: one matching role must not outweigh a conflicting one. Control: ``every=True`` removed -> the conflict row
    goes red (relinked)."""
    import memory_digest
    import memory_extractor

    async def _who(person_uuid, user_id, db):
        return "Sam Jones", "nephew"

    monkeypatch.setattr(memory_extractor, "_person_name_and_role", _who)
    assert await memory_digest._relink_supported("Sam", "p-sam", U, None, {}, words, True) is ok


# ── one flag read per write (review, Codex #2746) ────────────────────────────────────────────────────────────────────

def _count_reads(monkeypatch):
    """Every ZOE_PEOPLE_STRICT_ATTACH read, counted (the real value is still returned)."""
    reads = []
    real = pe.strict_attach_enabled
    monkeypatch.setattr(pe, "strict_attach_enabled", lambda: reads.append(1) or real())
    return reads


@pytest.mark.parametrize("on", [False, True])
async def test_a_named_list_write_reads_the_flag_once(db, store, monkeypatch, on):
    """The whole named-list write - owner hold check, fact ingest, one edge per listed name, and the speaker-owned list's
    role stamping on a contact matched by one word - reads the flag ONCE (it read it once per step before).
    Counting control: one more direct strict check without a value handed down is counted."""
    import named_relations as nr

    await _person(db, "p-annabel", "Annabel")
    await _person(db, "p-sam", "Sam Jones")
    _set(monkeypatch, on)
    reads = _count_reads(monkeypatch)
    await nr.apply_named_relations("Ann has two kids, Mika and Juno.", user_id=U, db=db)
    assert len(reads) == 1
    await nr.apply_named_relations("my kids are Sam and Mika", user_id=U, db=db)
    assert len(reads) == 2
    res = await pe._resolve_person("Ann", U, db)
    await pe._attach_hold_basis(res, U, db, "")                 # control: an unpassed check reads, and the counter sees it
    assert len(reads) == 3
    await pe._attach_hold_basis(res, U, db, "", strict=on)      # a passed value is never re-read
    assert len(reads) == 3


async def test_one_turn_with_an_edge_a_named_list_and_a_fact_reads_the_flag_once(db, store, monkeypatch):
    """``process_text`` shares one read across its whole pass (``StrictOnce``): edge, named list and fact."""
    _set(monkeypatch, False)
    reads = _count_reads(monkeypatch)
    await pe.process_text("Sarah is Tom's sister. Dana has two kids, Mika and Juno. Sam's birthday is 3 March",
                          user_id=U, db=db)
    assert len(reads) == 1
    assert store.current()                                       # the pass really wrote (the path ran)


@pytest.mark.parametrize("on", [False, True])
async def test_the_relinker_reads_the_flag_once_per_pass(db, monkeypatch, on):
    """The idle relinker read the flag twice before its loop and again for every resolved row; now once per pass.
    Counting control: ``memory_digest._strict_links`` itself is counted."""
    import memory_digest as md

    await _person(db, "p-sam", "Sam", relationship="nephew")
    _set(monkeypatch, on)
    reads = _count_reads(monkeypatch)
    linked = await _relink(db, monkeypatch, TWO_SAMS + [_pending("m-third", "Sam's birthday is 4 March",
                                                                 "my nephew Sam's birthday is 4 March")])
    assert len(reads) == 1
    assert linked if not on else ("m-nephew", "p-sam") in linked       # the rows were resolved: the per-row path ran
    md._strict_links()
    assert len(reads) == 2


# ── a denied role is not support (review, Codex P1 #2746) ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("said", [
    "Sam is not my nephew. Sam's birthday is 3 June",          # the reviewer's sentence
    "Sam isn't my nephew. Sam's birthday is 3 June",
    "Sam is no longer my nephew",
    "Sam never was my nephew",
    "Sam used to be my nephew",
    "Sam is not really my nephew",
    "Sam’s not my nephew",
    "not my nephew Sam, the other one",
])
def test_a_negated_role_is_not_support(said):
    """With the flag on, a denial puts no role on the name: the nephew Sam Jones on file is not "Sam" on these words, so
    another Sam's fact is held, never attached to him. Fails closed. Flag-free: ``_stated_roles`` is pure text."""
    assert pe._stated_roles("Sam", said) == set()
    assert pe.name_context_supports("Sam", "Sam Jones", "nephew", said) is False


@pytest.mark.parametrize("said", ["Sam is my nephew", "my nephew Sam's birthday is 3 June", "Sam, my nephew, likes trains"])
def test_an_affirmed_role_is_still_support(said):
    """Control: the affirmative shapes still give the name its role and still support the attachment."""
    assert pe._stated_roles("Sam", said) == {"nephew"}
    assert pe.name_context_supports("Sam", "Sam Jones", "nephew", said) is True


def test_affirmed_and_negated_roles_in_one_sentence_keep_only_the_affirmed():
    assert pe._stated_roles("Sam", "Sam is my nephew, not my boss") == {"nephew"}
    # a denial between the name and a later role makes the pair unsure: fails closed (held), never guessed
    assert pe._stated_roles("Sam", "Sam is not my boss but he is my nephew") == set()


async def test_a_denied_role_does_not_carry_another_sams_birthday_onto_the_nephew(db, store, monkeypatch):
    """End to end, flag on: "Sam is not my nephew. Sam's birthday is 3 June" with only the nephew Sam Jones on file: the
    birthday is held, not written onto him."""
    await _person(db, "p-sam", "Sam Jones", relationship="nephew")
    _set(monkeypatch, True)
    await pe.process_text("Sam is not my nephew. Sam's birthday is 3 June", user_id=U, db=db)
    assert store.current("p-sam") == []


# ── a correction's old value is matched whole (review, Codex P1 #2746) ──────────────────────────────────────────────

@pytest.mark.parametrize("row,old,want", [
    ("Sam's birthday is 13 March", "3 March", False),          # near miss: a different day that ENDS with the old one
    ("Sam's birthday is 23 March", "3 March", False),
    ("Sam's birthday is 3 Marchmont fair", "3 March", False),  # not a date the row holds either
    ("Sam's birthday is 3 March", "3 March", True),            # exact control
    ("Sam's birthday is March 3", "3 March", True),            # the same date said the other way round
    ("Sam works at Acme Corp", "Acme", True),                  # a non-date value: whole words
    ("Sam works at Acmeville", "Acme", False),
])
def test_a_corrections_old_value_must_be_the_rows_whole_value(row, old, want):
    assert pe._holds_value(row, old) is want


def test_the_attribute_word_must_be_a_whole_word():
    assert pe._has_words("Sam's birthday is 3 March", "birthday") is True
    assert pe._has_words("Sam's marriage was in May", "age") is False          # "age" inside "marriage" is not an age row


async def test_a_correction_never_erases_another_unknown_sams_nearby_date(db, store, monkeypatch):
    """The reviewer's case: ``slug:sam`` holds a boss's birthday on 13 March and a nephew's on 3 March; "actually Sam's
    birthday is 4 March, not 3 March" is about the 3 March Sam only. The 13 March row stays.
    Negative control: the old substring check -> red (13 March edited or archived too)."""
    _set(monkeypatch, True)
    await pe.process_text("my boss Sam's birthday is 13 March", user_id=U, db=db)
    await pe.process_text("my nephew Sam's birthday is 3 March", user_id=U, db=db)
    assert store.current(SLUG) == ["Sam's birthday is 13 March", "Sam's birthday is 3 March"]
    await pe._ingest_to_mempalace("Sam's birthday is 4 March", U, "Sam", None, pattern_type="birthday",
                                  source_excerpt="actually Sam's birthday is 4 March, not 3 March")
    assert store.current(SLUG) == ["Sam's birthday is 13 March", "Sam's birthday is 4 March"]


async def test_a_turn_reads_the_strict_flag_once_however_many_people_it_names(monkeypatch):
    """Owner flag rule: one lone read per turn. ``extract_and_ingest`` reads ``ZOE_PEOPLE_STRICT_ATTACH`` once before
    resolving its person candidates and passes the answer down; three people in one turn = one read, flag on or off.
    Control (run): the loop made to not pass the boolean down -> three reads (flag on) -> red."""
    import memory_extractor as me

    cands = [me.MemoryCandidate(text=f"Fact {n}.", entity_type="person", entity_id=n, title=n) for n in ("Ana", "Bo", "Cy")]
    reads = []
    real = pe.strict_attach_enabled

    def spy():
        reads.append(1)
        return real()

    class _Svc:
        async def ingest(self, *a, **k):
            return None

    async def _noop_db(_arg):
        return object(), False

    async def _uuid(name, user_id, db):
        return "p-" + name

    async def _role(*a, **k):
        return "Zed " + a[0][2:], ""

    async def _not_opted_out(_u):
        return False

    import memory_service

    monkeypatch.setattr(pe, "strict_attach_enabled", spy)
    monkeypatch.setattr(pe, "_ensure_db", _noop_db)
    monkeypatch.setattr(me, "_extract_with_drops", lambda *a, **k: (cands, []))
    monkeypatch.setattr(me, "_resolve_unique_person_uuid", _uuid)
    monkeypatch.setattr(me, "_person_name_and_role", _role)
    monkeypatch.setattr(me, "_memory_opted_out", _not_opted_out)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: _Svc())
    for on in (True, False):
        _set(monkeypatch, on)
        reads.clear()
        await me.extract_and_ingest("Ana, Bo and Cy.", "", user_id=U, prev_user_message="", speaker_verified=False)
        assert len(reads) == 1, (on, len(reads))


CALLED: list = []


def _boom_all(monkeypatch, with_me=True):
    """Every function this PR added raises when CALLED (so an await of one is caught even if it would return early)."""
    import memory_extractor as me

    def boom(name):
        def f(*a, **k):
            CALLED.append(name)         # recorded too: a writer that swallows errors must not hide the call
            raise AssertionError(f"{name} was called with the flag off")
        return f

    for n in ("_attach_hold_basis", "_held_edge", "_held_extra", "_same_unknown_person", "name_context_supports",
              "_stated_roles", "_role_binds"):
        monkeypatch.setattr(pe, n, boom(n))
    if with_me:
        for n in ("_strict_link_refused", "_person_name_and_role"):
            monkeypatch.setattr(me, n, boom(n))


async def test_flag_off_a_three_person_turn_calls_none_of_the_strict_functions(db, store, monkeypatch):
    """Owner flag rule: flag off = one read, then main. A turn naming three people through the template writer, and a named
    list, never create or await any function this PR added (a plain ``if strict`` at each call site, not an early return).
    Control (same test): flag on -> the guarded function IS reached (the boom fires).
    Negative control: the ``strict is not False`` guard removed from ``_resolve_person_link`` (and the ``if strict`` from
    ``named_relations._apply_one``) -> red (``_strict_link_refused`` / ``_attach_hold_basis`` was called)."""
    import memory_extractor as me
    import named_relations as nr

    for n in ("Ana", "Bo", "Cy"):
        await _person(db, f"p-{n.lower()}", f"{n} Jones")
    d = _Dollar(db)
    _boom_all(monkeypatch)
    CALLED.clear()
    _set(monkeypatch, False)
    for n in ("Ana", "Bo", "Cy"):
        assert await me._resolve_person_link(n, U, d, f"{n} likes tea", False) == ("person", f"p-{n.lower()}")
    assert await nr.apply_named_relations("Ann has two kids, Mika and Juno.", user_id=U, db=db) in (0, 1)
    assert CALLED == []
    _set(monkeypatch, True)
    with pytest.raises(AssertionError, match="_strict_link_refused"):
        await me._resolve_person_link("Ana", U, d, "Ana likes tea", True)


@pytest.mark.parametrize("text", [
    "Sam is my nephew", "my nephew is Sam", "Sam's my nephew", "my nephew Sam", "Sam, my nephew, likes trains",
    "my nephew is called Sam", "my nephew, called Sam, is six", "my nephew named Sam", "my nephew is named Sam",
    "my nephew's name is Sam",
])
def test_a_role_binds_to_the_name_only_when_the_sentence_says_the_name_is_that_role(text):
    """Review (Codex P1, #2746): "Sam met my nephew" is not "Sam is my nephew". Copula or apposition, either order, binds."""
    assert pe._stated_roles("Sam", text) == {"nephew"}


@pytest.mark.parametrize("text", [
    "Sam met my nephew", "my nephew met Sam", "Sam saw my nephew", "Sam likes my nephew", "my nephew likes Sam",
    "Sam called my nephew", "Sam went with my nephew", "Sam is not my nephew", "my nephew called Sam",
])
def test_a_role_does_not_bind_through_another_verb(text):
    """The role there is somebody else's (or denied): unsure is no, so nothing attaches on it.
    Negative control: the ``_role_binds`` check removed from ``_stated_roles`` -> red (each says {'nephew'})."""
    assert pe._stated_roles("Sam", text) == set()


async def test_flag_off_the_relinker_asks_the_store_for_main_keys_and_runs_no_helper(db, monkeypatch):
    """Owner flag rule: flag off = one read, then main's work. The idle relinker asks the store for ONLY ``metadatas`` (main's
    ``include``), never reads the ``documents`` key, and none of the PR's helpers (``_relink_supported``, ``_split_slugs``)
    runs. Flag on: it asks for documents too (control, same test).
    Negative control: the strict work moved back outside ``if strict:`` (documents read / ``_split_slugs`` called) -> red."""
    import memory_digest as md
    from test_memory_linkage_hygiene import _DB, _FakeCollection, _FakeCollectionSvc, _patch_memory_service

    asked, called = [], []

    class Col(_FakeCollection):
        def get(self, where=None, include=None, ids=None):
            asked.append(tuple(include or ()))
            out = super().get(where=where, include=include, ids=ids)
            return _Spy(out, called)

    class _Spy(dict):
        def __init__(self, d, log):
            super().__init__(d)
            self._log = log

        def get(self, key, default=None):
            self._log.append(("read", key))
            return super().get(key, default)

    def boom(name):
        def f(*a, **k):
            called.append(name)
            raise AssertionError(name)
        return f

    await _person(db, "p-sam", "Sam Jones", relationship="nephew")
    rows = [_pending("m1", "Sam's birthday is 3 March", "Sam's birthday is 3 March")]
    for strict_on in (False, True):
        asked.clear(); called.clear()
        svc = _FakeCollectionSvc(Col([(mid, meta) for mid, meta, _t in rows]))
        _patch_memory_service(monkeypatch, svc)
        monkeypatch.setenv("ZOE_MEMORY_LINK_RESOLVER_ENABLED", "1")
        _set(monkeypatch, strict_on)
        if not strict_on:
            monkeypatch.setattr(md, "_split_slugs", boom("_split_slugs"))
            monkeypatch.setattr(md, "_relink_supported", boom("_relink_supported"))
        await md._resolve_pending_person_links(U, db=_DB(db))
        if strict_on:
            assert asked == [("metadatas", "documents")]
        else:
            assert asked == [("metadatas",)]
            assert ("read", "documents") not in called and not [c for c in called if isinstance(c, str)]


@pytest.mark.parametrize("text", [
    "His nephew Sam", "Her nephew Sam's birthday is 3 June", "Their nephew is Sam", "Sam is his nephew", "Sam, her nephew",
    "your nephew Sam", "Dana's nephew Sam", "Sam is the nephew", "Alex is visiting. His nephew Sam's birthday is 3 June",
])
def test_a_role_owned_by_somebody_else_does_not_bind(text):
    """Review (Codex P1, #2746): a role is the member's only when said member-relative ("my" / "our"). "His nephew Sam" is
    somebody else's nephew. Negative control: ``poss`` widened back to his/her/their in ``_role_binds`` -> red."""
    assert pe._stated_roles("Sam", text) == set()
    assert pe.name_context_supports("Sam", "Sam Jones", "nephew", text) is False


@pytest.mark.parametrize("text", ["my nephew Sam", "our nephew Sam", "Sam is my nephew", "Sam, our nephew"])
def test_a_member_relative_role_still_binds(text):
    assert pe._stated_roles("Sam", text) == {"nephew"}


@pytest.mark.parametrize("text", [
    "Sam is my former boss. Sam met my boss yesterday.", "Sam met my boss yesterday. Sam is my former boss.",
    "Sam is my former boss, Sam met my boss", "my ex-boss Sam", "my late uncle Sam",
])
def test_a_binding_and_an_affirmation_from_two_sentences_do_not_add_up(text):
    """Review (Codex P2, #2746): the sentence that binds (but says "former") and the one that affirms (but binds nothing)
    each fall short; together they must not support a role. Qualified roles ("ex-", "late") are unsure = no.
    Negative control: binding / affirmation checked over the whole text again (not per sentence) -> red."""
    role = "uncle" if "uncle" in text else "boss"
    assert role not in pe._stated_roles("Sam", text)
    assert pe.name_context_supports("Sam", "Sam Jones", role, text + " Sam's birthday is 3 June") is False


def test_a_sentence_that_binds_and_affirms_still_supports_the_role():
    text = "Sam met my boss yesterday. Sam is my boss. Sam's birthday is 3 June"
    assert pe._stated_roles("Sam", text) == {"boss"}
    assert pe.name_context_supports("Sam", "Sam Jones", "boss", text) is True
