"""A correction said as "<cue> <name> <verb phrase> NEW, not OLD" replaces the stored value (#3166).

"actually I mixed that up, Lumessa is learning the oboe, not accordion" was acknowledged and then the accordion was served in every
later conversation: no reader knew the shape, and the turn digest dropped the new fact (a "duplicate" of the row it corrects, or a
kin word the turn did not repeat) or stored it beside the old one. ``value_correction.statement`` now reads it and the existing
``apply`` edits the row. The digest, the person writer, the store and the packet builder here are the real ones over a fake
collection; only the model's extraction is a fixed string. Invented names and values.

A wrong edit is worse than a miss, so most of this file is what must NOT be changed.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import aiosqlite
import pytest

import forget_topic
import memory_digest
import memory_service
import own_words
import person_extractor
import value_correction as vc
from routers.memories import _build_memory_prompt_packet
from test_erase_outruns_digest import _Audit
from test_memory_implicit_supersede import UID, _flag, _patch_llm, _svc
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

T1 = "my aunt Lumessa is learning the accordion"
T2 = "actually I mixed that up, Lumessa is learning the oboe, not accordion"
C1 = "my nephew Abbot looks after eight alpacas"
C2 = "actually I mixed that up, Abbot looks after six alpacas, not eight"
KIN, BARE, COMPACT = "User's aunt Lumessa is learning the ", "Lumessa is learning the ", "Lumessa: learning the "


@pytest.fixture
def graph(monkeypatch):
    """The member's people table (empty until a test calls it with ``[(id, name[, member[, deleted[, relationship]]])]``): real SQLite, opened per lookup as the
    service borrows a pooled connection. ``None``: no connection to be had. "no table": the read itself fails."""
    now = {"people": []}

    async def ensure(_db):
        if now["people"] is None:
            return None, False
        db = await aiosqlite.connect(":memory:")
        if now["people"] != "no table":
            await db.execute("CREATE TABLE people (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, deleted INTEGER NOT NULL, relationship TEXT)")
            for pid, name, *rest in now["people"]:
                await db.execute("INSERT INTO people VALUES (?, ?, ?, ?, ?)", (pid, (rest + [UID])[0], name, *(rest[1:] + [0, None][len(rest[1:]):])))
        return db, True
    monkeypatch.setattr(person_extractor, "_ensure_db", ensure)
    return lambda people: now.update(people=people)


@pytest.fixture
def store(monkeypatch, graph):
    _flag(monkeypatch, True)
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", True)       # start-up has given every older row its owner
    svc, col = _svc(monkeypatch)

    async def search(_q, user_id=None, limit=3, **_k):
        return (await svc.list_by_status(user_id=user_id, status="approved"))[:limit]
    svc.search = search
    monkeypatch.setattr(vc, "_REMEMBERED", {})
    return svc, col


async def _write(monkeypatch, svc, lane, turn, fact, name):
    """One post-turn writer storing one mined fact of ``turn``."""
    if lane == "person":
        return await person_extractor._ingest_to_mempalace(fact, UID, name, None, pattern_type="preference", source="conversation",
                                                           session_id="s", source_excerpt=turn, strict=False)
    blob = "\n".join("- " + r.text for r in await svc.list_by_status(user_id=UID, status="approved"))
    _patch_llm(monkeypatch, [{"type": "relationship", "fact": fact}], blob=blob)
    return await memory_digest.run_turn_digest(UID, turn, session_id="s")


def _packet(svc):
    async def go():
        return _build_memory_prompt_packet(await svc.load_for_prompt(UID, limit=40), [], max_facts=40, user_id=UID)["packet"]
    return asyncio.run(go())


def _approved(col):
    return sorted(d for d, m in col.rows.values() if m["status"] == "approved")


def _seed(svc, *rows):
    async def go():
        for r in rows:
            assert await svc.ingest(r, user_id=UID, source="voice_fact", memory_type="fact", confidence=0.9, status="approved") is not None
    asyncio.run(go())


def _apply(svc, text):
    return asyncio.run(vc.apply(text, UID, "s2", svc=svc, own=own_words.analyze(text).masked))


# ── the correction reaches the packet, whatever the writers phrased ───────────────────────────────────────────────

DIGEST, PERSON = "digest", "person"
CASES = {
    "kin_then_kin": (T1, T2, (DIGEST, KIN + "accordion"), [(DIGEST, KIN + "oboe")]),
    "kin_then_bare": (T1, T2, (DIGEST, KIN + "accordion"), [(DIGEST, BARE + "oboe")]),
    "bare_then_kin": (T1, T2, (DIGEST, BARE + "accordion"), [(DIGEST, KIN + "oboe")]),
    "bare_then_bare": (T1, T2, (DIGEST, BARE + "accordion"), [(DIGEST, BARE + "oboe")]),
    "count_kin_then_kin": (C1, C2, (DIGEST, "User's nephew Abbot looks after eight alpacas"), [(DIGEST, "User's nephew Abbot looks after six alpacas")]),
    "count_kin_then_bare": (C1, C2, (DIGEST, "User's nephew Abbot looks after eight alpacas"), [(DIGEST, "Abbot looks after six alpacas")]),
    "person_row_then_digest_bare": (T1, T2, (PERSON, COMPACT + "accordion"), [(DIGEST, BARE + "oboe")]),
    "person_row_then_digest_kin": (T1, T2, (PERSON, COMPACT + "accordion"), [(DIGEST, KIN + "oboe")]),
    "digest_row_then_person_first": (T1, T2, (DIGEST, KIN + "accordion"), [(PERSON, COMPACT + "oboe"), (DIGEST, KIN + "oboe")]),
    "digest_row_then_digest_first": (T1, T2, (DIGEST, KIN + "accordion"), [(DIGEST, KIN + "oboe"), (PERSON, COMPACT + "oboe")]),
    "person_row_then_person": (T1, T2, (PERSON, COMPACT + "accordion"), [(PERSON, COMPACT + "oboe")]),
}


@pytest.mark.parametrize("cid", sorted(CASES))
def test_after_the_correction_the_packet_holds_the_new_value_only(monkeypatch, store, cid):
    svc, col = store
    t1, t2, (lane, old_row), then = CASES[cid]
    name, old, new = ("Abbot", "eight", "six") if "Abbot" in t1 else ("Lumessa", "accordion", "oboe")

    async def go():
        await _write(monkeypatch, svc, lane, t1, old_row, name)
        assert [r.text for r in await svc.list_by_status(user_id=UID, status="approved")] == [old_row]
        assert await vc.apply(t2, UID, "s2", svc=svc, own=t2) == 1
        for which, fact in then:
            await _write(monkeypatch, svc, which, t2, fact, name)
    asyncio.run(go())
    packet = _packet(svc)
    assert new in packet and old not in packet
    assert old_row.replace(old, new) in _approved(col)                         # the row's own words, relationship included, are kept
    old_meta = next(m for d, m in col.rows.values() if d == old_row)
    assert old_meta["status"] == "superseded" and old_meta["superseded_by_id"]      # history kept, nothing deleted


def test_control_without_the_reader_the_old_value_is_served(monkeypatch, store):
    svc, _col = store
    monkeypatch.setattr(vc, "_new_not_old", lambda _s: None)

    async def go():
        await _write(monkeypatch, svc, DIGEST, T1, KIN + "accordion", "Lumessa")
        assert await vc.apply(T2, UID, "s2", svc=svc, own=T2) == 0
        await _write(monkeypatch, svc, DIGEST, T2, BARE + "oboe", "Lumessa")
    asyncio.run(go())
    assert "accordion" in _packet(svc) and "oboe" not in _packet(svc)


@pytest.mark.parametrize("row,said,want", [
    (KIN + "accordion", "actually Lumessa is learning the oboe, not accordion", KIN + "oboe"),
    (KIN + "accordion", "correction: Lumessa is learning the oboe, not the accordion.", KIN + "oboe"),
    (KIN + "accordion", "sorry, my mistake: Lumessa is learning the oboe, not the accordion", KIN + "oboe"),
    (KIN + "accordion", "sorry, my mistake: my aunt Lumessa is learning the oboe not the accordion", KIN + "oboe"),
    (KIN + "accordion at the village hall", T2, KIN + "oboe at the village hall"),
    ("User's friend Rolf plays for Carlton", "actually Rolf plays for Hawthorn, not Carlton", "User's friend Rolf plays for Hawthorn"),
    ("User's friend Rolf is an electrician", "actually I mixed that up, Rolf is a plumber, not an electrician", "User's friend Rolf is a plumber"),
    # a count: digits and words, whichever the row used
    ("User's nephew Abbot looks after eight alpacas", C2, "User's nephew Abbot looks after six alpacas"),
    ("Abbot looks after eight alpacas at the farm.", C2, "Abbot looks after six alpacas at the farm."),
    ("User's nephew Abbot looks after 8 alpacas", C2, "User's nephew Abbot looks after 6 alpacas"),
    ("User's nephew Abbot looks after eight alpacas", "correction: Abbot looks after 6 alpacas, not 8 alpacas", "User's nephew Abbot looks after six alpacas"),
    # a possessive: the row that says so, and the row that says the person has it
    ("Rolf's ute is turquoise", "actually I mixed that up, Rolf's ute is purple, not turquoise", "Rolf's ute is purple"),
    ("User's neighbour Rolf drives a turquoise ute", "sorry, my mistake: Rolf's ute is purple, not turquoise", "User's neighbour Rolf drives a purple ute"),
    ("User's neighbour Rolf has an orange ute", "sorry, my mistake: my neighbour Rolf's ute is purple, not orange", "User's neighbour Rolf has a purple ute"),
])
def test_the_shapes_it_reads(store, row, said, want):
    svc, col = store
    _seed(svc, row)
    assert _apply(svc, said) == 1
    assert _approved(col) == [want]


# ── wrong-edit safety: nothing changes ────────────────────────────────────────────────────────────────────────────

ACC = KIN + "accordion"
UNCHANGED = {
    "old_not_in_the_row": ([KIN + "banjo"], T2),
    "old_only_in_another_persons_row": ([KIN + "banjo", "User's uncle Corvin is learning the accordion"], T2),
    "old_in_a_row_that_only_mentions_the_person": (["User's uncle Corvin is learning the accordion with Lumessa"], T2),
    "a_relative_of_the_person": (["Lumessa's son is learning the accordion"], T2),
    "the_same_person_another_fact": (["User's aunt Lumessa dropped the accordion"], T2),
    "a_negated_row": (["User's aunt Lumessa is not learning the accordion"], T2),
    "a_regular_past_row": (["User's aunt Lumessa learned the accordion"], T2),
    "a_perfect_past_row": (["User's aunt Lumessa has learned the accordion"], T2),
    "a_past_count_row": (["Abbot looked after eight alpacas"], C2),
    "a_past_row": (["User's aunt Lumessa used to learn the accordion"], T2),
    "old_is_part_of_a_longer_thing": (["User's aunt Lumessa is learning the accordion repertoire"], T2),
    "no_cue": ([ACC], "Lumessa is learning the oboe, not accordion"),
    "no_cue_count": (["Abbot looks after eight alpacas"], "Abbot looks after six alpacas, not eight"),
    "no_not_old": ([ACC], "actually I mixed that up, Lumessa is learning the oboe"),
    "question_without_a_name": ([ACC], "is it the oboe, not the accordion?"),
    "question_with_a_cue": ([ACC], "actually Lumessa is learning the oboe, not the accordion?"),
    "quoted": ([ACC], 'Corvin said "actually Lumessa is learning the oboe, not accordion"'),
    "quoted_alone": ([ACC], '"actually Lumessa is learning the oboe, not accordion"'),
    "reported": ([ACC], "actually Corvin said Lumessa is learning the oboe, not accordion"),
    "hearsay": ([ACC], "actually apparently Lumessa is learning the oboe, not accordion"),
    "hedged": ([ACC], "actually I think Lumessa is learning the oboe, not accordion"),
    "new_equals_old": ([ACC], "actually I mixed that up, Lumessa is learning the accordion, not accordion"),
    "about_the_user": (["User is learning the accordion"], "actually I mixed that up, I am learning the oboe, not accordion"),
    "a_pronoun": ([ACC], "actually I mixed that up, she is learning the oboe, not accordion"),
    "a_negated_correction": ([ACC], "actually Lumessa isn't learning the oboe, not accordion"),
    "another_relation_of_the_name": (["User's cousin Lumessa is learning the accordion"], "actually my aunt Lumessa is learning the oboe, not accordion"),
    "a_different_count_noun": (["Abbot looks after eight goats"], C2),
    "a_count_of_what_the_noun_owns": (["Abbot looks after eight alpacas' owners"], C2),
    "a_count_of_what_one_owns": (["Abbot looks after eight alpaca's owners"], C2),
    "a_count_of_another_noun": (["Abbot looks after eight alpaca farms"], C2),
    "possessive_of_a_longer_thing": (["Rolf drives a turquoise ute trailer"], "actually I mixed that up, Rolf's ute is purple, not turquoise"),
    "the_number_is_an_age": (["Abbot is eight years old"], C2),
    "the_number_is_a_time": (["Abbot starts at eight"], C2),
    "possessive_of_something_he_wants": (["Rolf wants a turquoise ute"], "actually I mixed that up, Rolf's ute is purple, not turquoise"),
    "possessive_of_another_thing": (["Rolf drives a turquoise tractor"], "actually I mixed that up, Rolf's ute is purple, not turquoise"),
    "possessive_question": (["Rolf drives a turquoise ute"], "actually I mixed that up, Rolf's ute is purple, not turquoise?"),
}


@pytest.mark.parametrize("cid", sorted(UNCHANGED))
def test_nothing_changes(store, cid):
    svc, col = store
    rows, said = UNCHANGED[cid]
    _seed(svc, *rows)
    before = {i: (d, dict(m)) for i, (d, m) in col.rows.items()}
    assert _apply(svc, said) == 0
    assert _approved(col) == sorted(rows) and set(col.rows) == set(before)
    assert not vc._REMEMBERED                           # nor is anything kept that could change a later writer's fact


@pytest.mark.parametrize("tail,edited", [
    ("", True), (".", True), (" at the farm", True), (" in the paddock", True), (", near the creek", True), (" of the old breed", True),
    (" and goats", False), (" or goats", False), (" plus goats", False), (" & goats", False), (", goats and sheep", False), ("/goats", False),
    (" farms", False), ("' owners", False), ("'s owners", False), (" daily", False), (" of hers", False), (" in-laws", False),
])
def test_only_a_closed_list_may_follow_the_counted_or_owned_noun(store, tail, edited):
    svc, col = store
    count, owned = "Abbot looks after {} alpacas" + tail, "Rolf drives a {} ute" + tail
    _seed(svc, count.format("eight"), owned.format("turquoise"))
    assert _apply(svc, C2) == int(edited)
    assert _apply(svc, "actually I mixed that up, Rolf's ute is purple, not turquoise") == int(edited)
    new = (count.format("six"), owned.format("purple")) if edited else (count.format("eight"), owned.format("turquoise"))
    assert _approved(col) == sorted(new)


@pytest.mark.parametrize("rows", [
    [ACC, "User's cousin Lumessa is learning the harp"],
    [ACC, "User's colleague Lumessa lives in Perth"],
    [ACC, "User's cousin Lumessa is learning the accordion"],
])
def test_two_people_sharing_the_name_stop_the_edit(store, rows):
    svc, col = store
    _seed(svc, *rows)
    assert _apply(svc, T2) == 0 and _approved(col) == sorted(rows)


def test_two_people_sharing_the_name_stop_the_possessive_edit(store):
    svc, col = store
    rows = ["User's neighbour Rolf drives a turquoise ute", "User's colleague Rolf likes tea"]
    _seed(svc, *rows)
    assert _apply(svc, CP) == 0 and _approved(col) == sorted(rows)


# the people graph is always asked, whatever the row is linked to (review of f486cf73a). A real in-memory people table, the real lookup

LINKED = {"entity_type": "person", "entity_id": "p-aunt"}


def _seed_linked(svc, col, row, **meta):
    _seed(svc, row)
    next(m for d, m in col.rows.values() if d == row).update(meta)


@pytest.mark.parametrize("people,link,why", [
    ([("p-aunt", "Lumessa"), ("p-two", "Lumessa")], LINKED, "namesake"),              # the namesake has no row of her own
    ([("p-aunt", "Lumessa"), ("p-two", "Lumessa Finch")], LINKED, "namesake"),        # a whole-name hit does not hide her
    ([("p-aunt", "Lumessa"), ("p-two", "lumessa")], {}, "namesake"),                  # an unlinked row
    ([("p-two", "Lumessa")], LINKED, "linked_elsewhere"),                                 # the one Lumessa on file is not the row's person
    ([], LINKED, "linked_elsewhere"), ([("p-aunt", "Lumessa Finch")], LINKED, "person_on_file"),       # the link carries a longer name
    (None, LINKED, "graph_unreadable"), (None, {}, "graph_unreadable"), ("no table", {}, "graph_unreadable"),
])
def test_the_people_graph_stops_the_edit(store, graph, effects, caplog, people, link, why):
    import logging

    caplog.set_level(logging.INFO)
    svc, col = store
    _seed_linked(svc, col, ACC, **link)
    graph(people)
    assert _apply(svc, T2) == 0 and _approved(col) == [ACC]
    assert effects == [] and not vc._REMEMBERED
    assert f"rows=1 why={why}" in caplog.text


@pytest.mark.parametrize("people,link", [
    ([("p-aunt", "Lumessa")], LINKED),                                                # one person, and the row is hers
    ([("p-aunt", "Lumessa")], {}), ([("p-aunt", "Lumessa")], {"entity_type": "person", "entity_id": "slug:lumessa"}),
    ([], {}),                                                                         # taught before anyone of that name is on file
    ([("p-aunt", "Lumessa"), ("p-x", "Lumessana"), ("p-y", "Corvin")], LINKED),       # a longer name is not hers
    ([("p-aunt", "Lumessa"), ("p-b", "Lumessa", "member-b")], LINKED),                # another member's contact
    ([("p-aunt", "Lumessa"), ("p-gone", "Lumessa", UID, 1)], LINKED),                 # a deleted one
])
def test_one_person_or_nobody_on_file_lets_the_edit_through(store, graph, people, link):
    svc, col = store
    _seed_linked(svc, col, ACC, **link)
    graph(people)
    assert _apply(svc, T2) == 1 and _approved(col) == [KIN + "oboe"]


def _pending(entity_id, entity_type="person_pending"):
    return {"entity_type": entity_type, "entity_id": entity_id}


@pytest.mark.parametrize("people", [[], [("p-aunt", "Lumessa")]], ids=["nobody-on-file", "on-file"])
@pytest.mark.parametrize("link", [
    _pending("slug:corvin"), _pending("slug:corvin", "person"),                       # the row was filed under somebody else
    _pending("slug:lumessa_finch"), _pending("slug:finch_lumessa"),                   # maybe her, maybe a namesake: in doubt, no edit
    _pending("slug:lumessana"),
    _pending("slug:"), _pending("slug: "), _pending("slug:lumessa_"), _pending("slug:Lumessa"), _pending("lumessa"),      # malformed
])
def test_a_row_waiting_for_another_or_an_unreadable_name_is_left_alone(store, graph, effects, caplog, people, link):
    import logging

    caplog.set_level(logging.INFO)
    svc, col = store
    _seed_linked(svc, col, ACC, **link)
    graph(people)
    assert _apply(svc, T2) == 0 and _approved(col) == [ACC]
    assert effects == [] and not vc._REMEMBERED and "why=linked_elsewhere" in caplog.text


@pytest.mark.parametrize("people", [[], [("p-aunt", "Lumessa")]], ids=["nobody-on-file", "on-file"])
def test_a_row_waiting_for_the_corrected_name_is_edited(store, graph, monkeypatch, people):
    """The link comes from the writer that makes it, so the two sides cannot drift apart."""
    import memory_extractor

    async def nobody(*_a, **_k):
        return None
    monkeypatch.setattr(memory_extractor, "_resolve_unique_person_uuid", nobody)
    kind, entity_id = asyncio.run(memory_extractor._resolve_person_link("Lumessa", UID, None))
    assert entity_id.startswith("slug:")
    svc, col = store
    _seed_linked(svc, col, ACC, **_pending(entity_id, kind))
    graph(people)
    assert _apply(svc, T2) == 1 and _approved(col) == [KIN + "oboe"]


def test_the_graph_stops_the_possessive_and_the_count_too(store, graph):
    svc, col = store
    rows = ["Rolf's ute is turquoise", "Abbot looks after eight alpacas"]
    _seed(svc, *rows)
    graph([("p1", "Rolf"), ("p2", "Rolf Finch"), ("p3", "Abbot"), ("p4", "Abbot Lowe")])
    assert _apply(svc, "actually I mixed that up, Rolf's ute is purple, not turquoise") == 0 and _apply(svc, C2) == 0
    assert _approved(col) == sorted(rows)


def test_an_unverified_speaker_changes_nothing(store):
    svc, col = store
    _seed(svc, ACC)
    assert asyncio.run(vc.apply(T2, UID, "s2", svc=svc, own=T2, speaker_verified=False)) == 0 and _approved(col) == [ACC]


def test_another_persons_same_value_is_left_alone_when_the_correction_applies(store):
    svc, col = store
    other = "User's uncle Corvin is learning the accordion"
    _seed(svc, ACC, other)
    assert _apply(svc, T2) == 1 and _approved(col) == sorted([KIN + "oboe", other])


def test_a_count_is_never_recorded_as_an_age(monkeypatch, store):
    svc, _col = store
    _seed(svc, "Abbot looks after eight alpacas")
    seen = []

    async def rec(*a, **_k):
        seen.append(a)
    monkeypatch.setattr(vc, "_shadow_record", rec)
    assert _apply(svc, C2) == 1 and seen == []
    _seed(svc, "Margaret is 78")
    assert _apply(svc, "actually Margaret is 76, not 78") == 1 and len(seen) == 1       # an age still is


PRESENT = ("is learning", "has been learning", "learns")
PAST = ("learned", "was learning", "used to learn", "had learned")


@pytest.mark.parametrize("row_time,row_verb", [("present", v) for v in PRESENT] + [("past", v) for v in PAST])
@pytest.mark.parametrize("said_time,said_verb", [("present", v) for v in PRESENT] + [("past", v) for v in PAST])
def test_a_correction_edits_only_a_row_of_the_same_time(store, said_time, said_verb, row_time, row_verb):
    """Same time, whatever the surface form: edited, and the row keeps its OWN verb form. Another time: another fact, unchanged."""
    svc, col = store
    row = f"User's aunt Lumessa {row_verb} the accordion"
    _seed(svc, row)
    same = said_time == row_time
    assert _apply(svc, f"actually Lumessa {said_verb} the oboe, not accordion") == int(same)
    assert _approved(col) == [f"User's aunt Lumessa {row_verb} the oboe" if same else row]


@pytest.mark.parametrize("row,said", [
    ("Lumessa taught the choir", "actually Lumessa teaches the band, not choir"),                       # an irregular past
    ("Lumessa always read the Herald", "actually Lumessa always reads the Argus, not Herald"),          # one spelling, two times
    ("Lumessa will learn the accordion", "actually Lumessa learns the oboe, not accordion"),            # neither
    ("Abbot charges eight dollars", "actually Abbot is charged six dollars, not eight"),                # the other way round
])
def test_a_time_or_voice_that_cannot_be_matched_changes_nothing(store, row, said):
    svc, col = store
    _seed(svc, row)
    assert _apply(svc, said) == 0 and _approved(col) == [row]


# ── one gate for every new shape ──────────────────────────────────────────────────────────────────────────────────

CP, CC, CV = "actually I mixed that up, Rolf's ute is purple, not turquoise", C2, T2


def watch(monkeypatch, mod):
    """Every side effect ``mod.apply`` can have besides the row edit, in order."""
    import correction_apply
    import memory_extractor

    seen = []

    async def recent(*_a, **_k):
        return []                       # reads the chat tables; without it the note is lost to its own except and proves nothing

    async def shadow(*_a, **_k):
        seen.append("registry")
    real = mod._remember
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(correction_apply, "note_correction", lambda *a, **_k: seen.append("note"))
    monkeypatch.setattr(mod, "_remember", lambda *a, **k: (seen.append("remember"), real(*a, **k)))
    monkeypatch.setattr(mod, "_shadow_record", shadow)
    return seen


@pytest.fixture
def effects(monkeypatch):
    return watch(monkeypatch, vc)


@pytest.mark.parametrize("said,row,want", [
    (CP, "Rolf's ute is turquoise", "Rolf's ute is purple"),
    (CV, ACC, KIN + "oboe"),
    (CC, "Abbot looks after eight alpacas", "Abbot looks after six alpacas"),
])
def test_gate_a_present_row_is_edited(store, effects, said, row, want):
    svc, col = store
    _seed(svc, row)
    assert vc.statement(said) is None and vc.read(said, said).strict
    assert _apply(svc, said) == 1 and _approved(col) == [want]
    assert effects == ["remember", "note"]                      # a late writer's old value is still caught


@pytest.mark.parametrize("said,row", [
    (CP, "Rolf's ute was turquoise"), (CP, "Rolf's ute is not turquoise"), (CP, "Rolf's ute isn't turquoise"), (CP, "Rolf's ute is no longer turquoise"),
    (CP, "Rolf had a turquoise ute"), (CP, "Rolf's ute is green"), (CP, "Corvin's ute is turquoise"), (CP, None),
    ("actually I mixed that up, Rolf's ute was purple, not turquoise", "Rolf's ute is turquoise"),
    (CV, KIN.replace("is", "was", 1) + "accordion"), (CV, "User's aunt Lumessa is not learning the accordion"),
    (CV, "User's aunt Lumessa isn't learning the accordion"), (CV, ACC + " no more"), (CV, None),
    (CC, "Abbot looked after eight alpacas"), (CC, "Abbot is not looking after eight alpacas"), (CC, "Abbot never looks after eight alpacas"), (CC, None),
])
def test_gate_nothing_matches_so_nothing_happens(store, effects, said, row):
    svc, col = store
    _seed(svc, *([row] if row else []))
    before = {i: (d, dict(m)) for i, (d, m) in col.rows.items()}
    assert vc.read(said, said).strict and _apply(svc, said) == 0
    assert {i: (d, dict(m)) for i, (d, m) in col.rows.items()} == before
    assert effects == [] and not vc._REMEMBERED


def test_control_an_older_shape_with_no_row_still_has_its_side_effects(store, effects):
    svc, _col = store
    assert _apply(svc, "actually Margaret is 76, not 78") == 0
    assert effects == ["note", "remember", "registry"]


def test_a_shape_with_the_mark_and_nothing_else_edits_nothing(store, effects):
    """The next new shape cannot fall through to the older, wider rewrite by leaving a field out."""
    c = vc.Correction("Rolf's ute", "purple", "turquoise", True)
    assert vc.rewrite("Rolf's ute was turquoise", c) and vc.rewrite("Rolf's ute was turquoise", c._replace(strict=True)) is None
    assert vc.rewrite("Rolf's ute is turquoise", c._replace(strict=True)) is None


def test_no_other_caller_sees_a_new_shape():
    import expert_dispatch as ed

    for order in ("actually set the timer for six minutes, not eight", "actually add eggs and six onions, not eight", T2, C2, CP):
        assert vc.statement(order) is None and not ed._is_value_correction(order)
    assert ed._is_value_correction("actually Margaret is 76, not 78")           # the older shapes still hold the experts back


# ── the older shapes are main's, faults included ──────────────────────────────────────────────────────────────────

AS_ON_MAIN = json.loads((Path(__file__).parent / "fixtures" / "value_correction_as_on_main.json").read_text())


def outcome(mod, svc, col, effects, row, said):
    """What ``mod`` (this module, or main's when the record was made) reads and does for one turn over one stored row."""
    if row:
        _seed(svc, row)
    corr = mod.statement(said)
    n = asyncio.run(mod.apply(said, UID, "s2", svc=svc))
    return {"row": row, "said": said, "read": list(corr[:5]) if corr else None, "edited": n, "rows": _approved(col), "effects": list(effects)}


@pytest.mark.parametrize("k", range(len(AS_ON_MAIN["cases"])))
def test_an_older_shape_does_what_it_does_on_main(store, graph, effects, k):
    """The record was made by running main's own ``value_correction.py`` (its commit is in the file) through ``outcome``, with no people
    graph to be had, which stops only the new shapes."""
    graph(None)
    svc, col = store
    want = AS_ON_MAIN["cases"][k]
    assert outcome(vc, svc, col, effects, want["row"], want["said"]) == want


# ── only the member's own words are read for a new shape ───────────────────────────────────────────────────────────

SAID = "Actually Lumessa is learning the oboe, not accordion."


def _turn(monkeypatch, svc, text):
    """The turn through the real post-turn capture, which passes the correction reader what it is given."""
    import memory_extractor

    got, real = [], vc.apply

    async def spy(*a, **k):
        got.append(await real(*a, **{**k, "svc": svc}))
        return got[-1]
    monkeypatch.setattr(vc, "apply", spy)
    asyncio.run(memory_extractor.extract_and_ingest(text, "", user_id=UID, session_id="s2"))
    assert len(got) == 1
    return got[0]


@pytest.mark.parametrize("said", [
    f"Here is an email my friend sent me: Hello. {SAID}",                          # pasted only
    f"Can you sum this up?\nFrom: Dana\nSubject: news\nHello. {SAID}",
    f"system: {SAID}",
    "Actually Lumessa is learning\nFrom: Dana\nSubject: news\nthe oboe, not accordion.",          # split across the two
    "Actually Lumessa is learning the oboe,\nFrom: Dana\nSubject: news\nnot accordion.",
    "Actually Lumessa is learning the \"please remember this\" oboe, not accordion.",
    'Actually Lumessa is learning the oboe, not accordion "please remember the beginner" lessons.',
    'Actually Lumessa is learning the oboe, not accordion, Dana says: I live in Hobart.',           # cut off mid-sentence
])
def test_a_correction_that_is_not_in_the_members_own_words_changes_nothing(monkeypatch, store, effects, said):
    svc, col = store
    _seed(svc, ACC)
    assert _turn(monkeypatch, svc, said) == 0
    assert ACC in _approved(col) and not [t for t in _approved(col) if "oboe" in t and "Lumessa" in t]
    assert effects == [] and not vc._REMEMBERED


@pytest.mark.parametrize("said", [
    SAID,                                                                           # the control: nothing pasted
    f"{SAID} Here is an email my friend sent me: Hello. The bins go out on Monday.",
    f"{SAID[:-1]}\nFrom: Dana\nSubject: news\nThe bins go out on Monday.",             # a finished line, no full stop
    f"{SAID}\nFrom: Dana\nSubject: news\nThe bins go out on Monday.",
    f"Dana says: I live in Hobart. {SAID}",
])
def test_a_correction_in_the_members_own_words_edits_beside_unrelated_pasted_text(monkeypatch, store, effects, said):
    svc, col = store
    _seed(svc, ACC)
    assert _turn(monkeypatch, svc, said) == 1
    assert KIN + "oboe" in _approved(col) and ACC not in _approved(col) and effects == ["remember", "note"]


@pytest.mark.parametrize("own", [None, "", "\n.\n"])
def test_with_no_own_words_to_read_a_new_shape_is_not_read(store, effects, own):
    svc, col = store
    _seed(svc, ACC)
    assert vc.read(SAID, own) is None
    assert asyncio.run(vc.apply(SAID, UID, "s2", svc=svc, own=own)) == 0 and _approved(col) == [ACC] and effects == []


# ── a remembered correction of a new shape is about one person AND one phrase ─────────────────────────────────────

MIX = "actually I mixed that up, "
AGE, AGE_BACK = "actually Abbot is six, not eight", "actually Abbot is eight, not nine"
ALPACAS = MIX + "Abbot looks after six alpacas, not eight"
UTE_ROW = "Rolf's ute is turquoise"
AUS, TO_CAN, TO_CAN_OLD = "Rolf is Australian", MIX + "Rolf is Canadian, not Australian", "actually Rolf is Canadian, not Australian"


def _say_all(svc, rows, said):
    """Each correction through the real ``apply``, over rows it can edit (a new shape is remembered only with an edit)."""
    _seed(svc, *rows)
    for turn in said:
        assert _apply(svc, turn) >= 1, turn            # an older shape may take a second row: it reads "was" as "is"


@pytest.mark.parametrize("rows,said,stale", [
    # older shape, then a new one
    (["Abbot is eight", "Abbot looks after nine alpacas"], [AGE, MIX + "Abbot looks after eight alpacas, not nine"], "Abbot is eight"),
    # new, then new, on another phrase of the same person: another noun, another verb, another time
    (["Abbot looks after eight alpacas", "Abbot looks after nine goats"], [ALPACAS, MIX + "Abbot looks after eight goats, not nine"],
     "Abbot looks after eight alpacas"),
    ([BARE + "accordion", "Lumessa is teaching the cello"], [MIX + "Lumessa is learning the oboe, not accordion", MIX + "Lumessa is teaching the accordion, not cello"],
     BARE + "accordion"),
    ([BARE + "accordion", "Lumessa was learning the cello"], [MIX + "Lumessa is learning the oboe, not accordion", MIX + "Lumessa was learning the accordion, not cello"],
     BARE + "accordion"),
    # new, then an older shape
    (["Abbot looks after eight alpacas", "Abbot is nine"], [ALPACAS, AGE_BACK], "Abbot looks after eight alpacas"),
    # an older possessive, then a new shape: about another thing of his, about him, and about the same thing in the past
    ([UTE_ROW, "Rolf's boat is purple"], ["actually Rolf's ute is purple, not turquoise", MIX + "Rolf's boat is turquoise, not purple"], UTE_ROW),
    ([UTE_ROW, "Rolf is painting the purple"], ["actually Rolf's ute is purple, not turquoise", MIX + "Rolf is painting the turquoise, not purple"], UTE_ROW),
    ([UTE_ROW, "Rolf's ute was purple"], ["actually Rolf's ute is purple, not turquoise", MIX + "Rolf's ute was turquoise, not purple"], UTE_ROW),
    # ... and the other way round, the older shape in the past: its reader keeps no tense, the undo still asks for it
    ([UTE_ROW, "Rolf's ute was purple"], [CP, "actually Rolf's ute was turquoise, not purple"], UTE_ROW),
    # "Rolf is ...", both kinds: another thing he is (a shape, an age), and the same thing in the past
    ([AUS, "Rolf is short"], [TO_CAN, "actually Rolf is tall, not short"], AUS),
    ([AUS, "Rolf is six"], [TO_CAN, "actually Rolf is eight, not six"], AUS),
    ([AUS, "Rolf is short"], [TO_CAN_OLD, MIX + "Rolf is tall, not short"], AUS),
    ([AUS, "Rolf was Canadian"], [TO_CAN, "actually Rolf was Australian, not Canadian"], AUS),
    ([AUS, "Rolf was Canadian"], [TO_CAN_OLD, MIX + "Rolf was Australian, not Canadian"], AUS),
    # "Rolf is ..." never answers for "Rolf's ute is ..." or for another verb
    ([UTE_ROW, "Rolf is purple"], [CP, "actually Rolf is turquoise, not purple"], UTE_ROW),
    ([UTE_ROW, "Rolf is painting the purple"], [MIX + "Rolf's ute is purple, not turquoise", MIX + "Rolf is painting the turquoise, not purple"], UTE_ROW),
], ids=["old-new", "new-new-noun", "new-new-verb", "new-new-time", "new-old", "possessive-other-thing", "possessive-verb", "possessive-past",
        "possessive-past-old", "is-other-old", "is-age-old", "is-other-new", "is-past-old", "is-past-new", "is-not-his-thing", "verb-not-his-thing"])
def test_a_correction_of_another_phrase_never_undoes_a_remembered_one(store, rows, said, stale):
    svc, _col = store
    _say_all(svc, rows, said[:1])
    assert vc.superseded_by_correction(UID, stale)                              # the control: remembered by the first alone
    _say_all(svc, [], said[1:])
    assert vc.superseded_by_correction(UID, stale)


@pytest.mark.parametrize("rows,said,now,stale", [
    (["Abbot looks after eight alpacas"], [ALPACAS, MIX + "Abbot looks after eight alpacas, not six"],
     "Abbot looks after eight alpacas", "Abbot looks after six alpacas"),
    ([BARE + "accordion"], [MIX + "Lumessa is learning the oboe, not accordion", MIX + "Lumessa is learning the accordion, not oboe"],
     BARE + "accordion", BARE + "oboe"),
    ([UTE_ROW], [CP, "actually Rolf's ute is turquoise, not purple"], UTE_ROW, "Rolf's ute is purple"),     # the older shape says the same phrase
    ([UTE_ROW], ["actually Rolf's ute is purple, not turquoise", MIX + "Rolf's ute is turquoise, not purple"], UTE_ROW, "Rolf's ute is purple"),
    (["Abbot is eight"], [AGE, "actually Abbot is eight, not six"], "Abbot is eight", "Abbot is six"),      # main's own keying
    ([AUS], [TO_CAN, "actually Rolf is Australian, not Canadian"], AUS, "Rolf is Canadian"),                 # "is", new then older
    ([AUS], [TO_CAN_OLD, MIX + "Rolf is Australian, not Canadian"], AUS, "Rolf is Canadian"),                 # ... older then new
    # back again, then another thing he is: that one does not hide the undo
    ([AUS, "Rolf is short"], [TO_CAN, "actually Rolf is Australian, not Canadian", MIX + "Rolf is tall, not short"], AUS, "Rolf is Canadian"),
    ([AUS], [TO_CAN, "actually Rolf is Finnish, not Canadian", MIX + "Rolf is Australian, not Finnish"], AUS, "Rolf is Finnish"),
])
def test_correcting_the_same_phrase_back_still_undoes_it(store, rows, said, now, stale):
    svc, _col = store
    _say_all(svc, rows, said)
    assert not vc.superseded_by_correction(UID, now) and vc.superseded_by_correction(UID, stale)


@pytest.mark.parametrize("ending", ["refused", "raised"])
def test_an_edit_that_did_not_happen_is_not_remembered(store, effects, monkeypatch, ending):
    svc, col = store
    _seed(svc, ACC)

    async def review(*_a, **_k):
        if ending == "raised":
            raise RuntimeError("the store went away")
        return None
    monkeypatch.setattr(svc, "review", review)
    assert _apply(svc, T2) == 0 and _approved(col) == [ACC]
    assert effects == [] and not vc._REMEMBERED


def test_one_edit_that_happened_is_remembered_whatever_the_next_row_does(store, effects, monkeypatch):
    svc, col = store
    _seed(svc, ACC, BARE + "accordion")
    real, asked = svc.review, []

    async def review(*a, **k):
        assert bool(vc._REMEMBERED) is bool(asked)                              # only once an edit has gone through
        asked.append(a)
        if len(asked) > 1:
            raise RuntimeError("the store went away")
        return await real(*a, **k)
    monkeypatch.setattr(svc, "review", review)
    _apply(svc, T2)
    assert len(asked) == 2 and effects == ["remember", "note"] and vc.superseded_by_correction(UID, BARE + "accordion")


def test_a_forget_that_ran_during_the_edit_leaves_nothing_remembered(store, effects, monkeypatch):
    """It has already cleared this memory; writing the name and values after it would bring them back."""
    import memory_value_registry as reg

    svc, _col = store
    _seed(svc, ACC)
    real = svc.review

    async def review(*a, **k):
        ref = await real(*a, **k)
        reg._partial_bump(UID)
        return ref
    monkeypatch.setattr(svc, "review", review)
    assert _apply(svc, T2) == 1 and effects == [] and not vc._REMEMBERED


def _edit_held_while(svc, monkeypatch, forget, *, early=False):
    """T2 captured as chat queues it (``user_erase_gate.scheduled_at_call``), its edit held where ``review`` waits after giving up the memory
    lock; ``forget(let_go)`` runs there (``early``: between the queueing and the start). Returns the rows edited."""
    import correction_apply as ca
    import memory_extractor
    import open_loop_lifecycle
    import user_erase_gate as gate

    async def recent(*_a, **_k):
        return [T1]
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(ca, "_PENDING", {})
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    svc._audit_collection = lambda: _Audit()                             # what a real member erase needs of this fake store
    col = svc._collection()
    col.delete = lambda ids: [col.rows.pop(i, None) for i in ids]
    _seed(svc, ACC)

    @gate.scheduled_at_call("user_id")
    async def capture(text, user_id):
        return await vc.apply(text, user_id, "s2", svc=svc, own=text)

    async def go():
        reached, let_go = asyncio.Event(), asyncio.Event()

        async def loops(*_a, **_k):
            reached.set()
            await let_go.wait()
        monkeypatch.setattr(open_loop_lifecycle, "resolve_for_supersede", loops)
        queued = capture(T2, UID)
        if early:
            let_go.set()
            await forget(let_go, None)
            return await queued
        task = asyncio.ensure_future(queued)
        await asyncio.wait_for(reached.wait(), 10)
        await asyncio.wait_for(forget(let_go, task), 30)
        let_go.set()
        return await asyncio.wait_for(task, 10)
    return asyncio.run(go())


def _left():
    import correction_apply as ca

    return bool(vc._REMEMBERED), bool(ca._PENDING)


@pytest.mark.parametrize("which", ["member", "member-just-begun", "member-still-running", "name", "name-before-its-registry-step", "words"])
def test_a_real_forget_during_the_edit_of_a_queued_capture_leaves_nothing(store, monkeypatch, which):
    import memory_forget_cascade as cascade

    svc, _col = store

    async def forget(let_go, task):
        if which == "member":
            await svc.delete_user(UID, actor="test", reason="synthetic erase")
        elif which == "member-just-begun":                               # before its clear: that would miss the note
            import restraint

            async def begun(_uid):
                let_go.set()
                await task
                assert _left() == (False, False)
            monkeypatch.setattr(restraint, "erase_user", begun)
            await svc.delete_user(UID, actor="test", reason="synthetic erase")
        elif which == "member-still-running":                            # its clear is done, the erase is not
            real = svc._run_sync

            async def last(fn, *a):
                if fn == svc._list_ids_for_user:
                    let_go.set()
                    await task
                return await real(fn, *a)
            monkeypatch.setattr(svc, "_run_sync", last)
            await svc.delete_user(UID, actor="test", reason="synthetic erase")
        elif which == "words":
            vc.forget_in_texts(UID, [T2])
        else:
            step = cascade._step

            async def held(label, *a, **k):
                if label == "database" and which != "name":              # the name's clear is done, no erase epoch has moved yet
                    let_go.set()
                    await task
                return await step(label, *a, **k)
            monkeypatch.setattr(cascade, "_step", held)
            await cascade.cascade_forget(UID, "Lumessa")
    assert _edit_held_while(svc, monkeypatch, forget) == 1
    assert _left() == (False, False)


@pytest.mark.parametrize("topic,proceeds", [("my aunt's oboe", True), ("my uncle's money", False)], ids=["proceeds", "changes-nothing"])
def test_a_topic_forget_during_the_edit(store, forget_env, monkeypatch, topic, proceeds):  # noqa: F811
    """One that goes on to forget clears (and so stamps) the correction memory: nothing is remembered. One that stops in its rows-left check
    (#3156: the turn holds the topic, its row does not) forgot nothing and stamps nothing: the correction is remembered as if it never ran."""
    import forget_topic
    import turn_forget

    svc, col = store
    monkeypatch.setattr(vc, "_CLEARED", {})
    turn_forget.reset()
    said, uncle, got = "my uncle Corvin is putting money aside for a boat", "User's uncle Corvin is saving up for a boat", []
    turn_forget.note_user_turn(UID, said)
    asyncio.run(svc.ingest(uncle, user_id=UID, source="turn_digest", status="approved", user_turn_id=min(turn_forget.extractor_turn_ids(said))))

    async def forget(*_a):
        got.append(await forget_topic.forget(svc, UID, topic))
        assert bool(vc._CLEARED) is proceeds
    assert _edit_held_while(svc, monkeypatch, forget) == 1
    turn_forget.reset()
    assert not got[0].store_down and bool(getattr(got[0], "rows_left", False)) is not proceeds
    assert _approved(col) == ([uncle] if proceeds else [KIN + "oboe", uncle])
    assert _left() == ((False, False) if proceeds else (True, True))


@pytest.mark.parametrize("which", ["registry", "words"])
def test_a_forget_between_the_queueing_and_the_start_leaves_nothing(store, monkeypatch, which):
    import memory_value_registry as reg

    async def forget(*_a):
        reg._partial_bump(UID) if which == "registry" else vc.forget_in_texts(UID, [T1])
    assert _edit_held_while(store[0], monkeypatch, forget, early=True) == 1
    assert _left() == (False, False)


def test_control_no_forget_or_another_members_is_remembered_and_noted(store, monkeypatch):
    async def forget(*_a):
        vc.forget_user("somebody-else")
    assert _edit_held_while(store[0], monkeypatch, forget) == 1
    assert _left() == (True, True)


def test_a_member_erase_just_after_the_edit_clears_what_was_remembered(store, monkeypatch):
    svc, _col = store

    async def nothing(*_a):
        return None
    assert _edit_held_while(svc, monkeypatch, nothing) == 1 and _left() == (True, True)
    asyncio.run(svc.delete_user(UID, actor="test", reason="synthetic erase"))
    assert _left() == (False, True)                                      # the note: no forget clears it (30 minutes, in process), as main's


# ── every side effect an edit has, main's shapes beside the new ones (the table in the PR) ────────────────────────

UTE_KEY, BOAT_KEY = "rolf's ute", "rolf's boat"
OLD_SAID, NEW_SAID = "actually Rolf's ute is purple, not turquoise", CP          # one correction, as main's shape and as a new one


def _state(monkeypatch, svc, said, ending):
    """What is left after ``said`` ends as ``ending``: through the real ``apply`` and the real marker hook that follows it."""
    import correction_apply as ca
    import correction_marker as cm
    import memory_extractor
    import memory_value_registry as reg

    asked = []

    async def recent(*_a, **_k):
        return ["Rolf's ute is turquoise"]

    async def shadow(*_a, **_k):
        asked.append(1)

    async def saved(*_a, **_k):
        return "this-turn"

    async def nothing_forgotten(*_a, **_k):
        return False
    monkeypatch.setenv("ZOE_CORRECTION_PENDING_MARKER", "1")
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(vc, "_shadow_record", shadow)
    monkeypatch.setattr(cm, "_find_turn_id", saved)
    monkeypatch.setattr(cm, "_names_forgotten", nothing_forgotten)
    monkeypatch.setattr(cm, "_opted_out", nothing_forgotten)
    monkeypatch.setattr(ca, "_PENDING", {})
    cm.reset()
    cm.put(UID, "older-ute", keys=(cm.subject_key(UTE_KEY),))
    cm.put(UID, "older-boat", keys=(cm.subject_key(BOAT_KEY),))
    real = svc.review

    async def review(*a, **k):
        if ending == "refused":
            return None
        if ending == "raised":
            raise RuntimeError("the store went away")
        ref = await real(*a, **k)
        if ending == "forgotten":                       # what every forget does to these stores
            reg._partial_bump(UID)
            vc.forget_user(UID)
            cm.forget_user(UID)
        return ref
    monkeypatch.setattr(svc, "review", review)
    _seed(svc, "Rolf's ute is green" if ending == "no_row" else UTE_ROW)

    async def turn():
        n = await vc.apply(said, UID, "s2", svc=svc, own=said)
        await cm.note_turn(said, UID, "s2", rewrote=n)
        return n
    n = asyncio.run(turn())
    marks = {m.turn_id for m in cm.pending(UID)}
    cm.reset()
    return {"edited": n, "note": bool(ca._PENDING), "remembered": bool(vc._live(UID)), "registry": bool(asked), "markers": marks}


BOTH = {"older-ute", "older-boat"}


@pytest.mark.parametrize("said,ending,edited,note,remembered,registry,markers", [
    # main's shape: note and remembered before the edit, whatever comes of it; the registry is asked unless the edit raised
    (OLD_SAID, "success", 1, True, True, True, {"older-boat"}),
    (OLD_SAID, "no_row", 0, True, True, True, BOTH | {"this-turn"}),
    (OLD_SAID, "refused", 0, True, True, True, BOTH | {"this-turn"}),
    (OLD_SAID, "raised", 0, True, True, False, BOTH | {"this-turn"}),
    (OLD_SAID, "forgotten", 1, True, False, True, set()),
    # a new shape: all of it only once an edit has gone through, none of it after a forget; never the registry (it holds ages)
    (NEW_SAID, "success", 1, True, True, False, {"older-boat"}),
    (NEW_SAID, "no_row", 0, False, False, False, BOTH | {"this-turn"}),
    (NEW_SAID, "refused", 0, False, False, False, BOTH | {"this-turn"}),
    (NEW_SAID, "raised", 0, False, False, False, BOTH | {"this-turn"}),
    (NEW_SAID, "forgotten", 1, False, False, False, set()),
])
def test_every_side_effect_of_an_edit(store, monkeypatch, said, ending, edited, note, remembered, registry, markers):
    svc, _col = store
    assert vc.read(said, said).strict is (said is NEW_SAID)
    assert _state(monkeypatch, svc, said, ending) == {"edited": edited, "note": note, "remembered": remembered, "registry": registry,
                                                      "markers": markers}


def test_a_correction_of_another_phrase_retires_no_marker_of_the_person(store, monkeypatch):
    import correction_marker as cm

    svc, _col = store
    _seed(svc, "Abbot looks after eight alpacas")
    cm.reset()
    cm.put(UID, "his-age", keys=(cm.subject_key("abbot"),))
    assert _apply(svc, ALPACAS) == 1 and [m.turn_id for m in cm.pending(UID)] == ["his-age"]
    cm.reset()


def _digest_in_flight(monkeypatch, svc, turn, facts, said):
    """The real digest of ``turn``: started, held in its model call while the member says each of ``said``, then finished."""
    import correction_apply as ca
    import memory_extractor

    async def recent(*_a, **_k):
        return [turn]
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(ca, "_PENDING", {})
    _patch_llm(monkeypatch, [{"type": "relationship", "fact": f} for f in facts])
    client = memory_digest.httpx.AsyncClient
    real, applied = client.post, []

    async def post(self, *a, **k):
        while len(applied) < len(said):
            applied.append(0)
            applied[-1] = await vc.apply(said[len(applied) - 1], UID, "s", svc=svc, own=said[len(applied) - 1])
        return await real(self, *a, **k)
    monkeypatch.setattr(client, "post", post)
    asyncio.run(memory_digest.run_turn_digest(UID, turn, session_id="s"))
    return applied


@pytest.mark.parametrize("fact", [KIN + "accordion", BARE + "accordion"], ids=["same-words", "bare"])
def test_a_digest_in_flight_never_adds_the_old_value_again(store, monkeypatch, fact):
    svc, col = store
    _seed(svc, ACC)
    assert _digest_in_flight(monkeypatch, svc, T1, [fact], [T2]) == [1]
    rows = _approved(col)
    assert KIN + "oboe" in rows and not [r for r in rows if "accordion" in r], rows


def test_a_digest_in_flight_keeps_every_other_fact_of_the_turn(store, monkeypatch):
    """The note is about one person and one phrase: the same value in another fact of the same turn is not touched."""
    svc, col = store
    turn = "my nephew Abbot looks after eight alpacas and my niece Quenda looks after eight goats"
    goats = "User's niece Quenda looks after eight goats"
    _seed(svc, "User's nephew Abbot looks after eight alpacas")
    assert _digest_in_flight(monkeypatch, svc, turn, ["User's nephew Abbot looks after eight alpacas", goats], [C2]) == [1]
    assert _approved(col) == ["User's nephew Abbot looks after six alpacas", goats]


@pytest.mark.parametrize("last", ["viola", "accordion"], ids=["on", "back"])
def test_a_digest_in_flight_follows_a_value_corrected_twice(store, monkeypatch, last):
    svc, col = store
    _seed(svc, ACC)
    assert _digest_in_flight(monkeypatch, svc, T1, [ACC], [T2, MIX + f"Lumessa is learning the {last}, not oboe"]) == [1, 1]
    assert _approved(col) == [KIN + last]


@pytest.mark.parametrize("said,now", [
    ([TO_CAN, "actually Rolf is Australian, not Canadian"], "Rolf is Australian"),                  # new, then an older shape: back again
    ([TO_CAN, "actually Rolf is Finnish, not Canadian"], "Rolf is Finnish"),                        # ... or on
    ([TO_CAN_OLD, MIX + "Rolf is Finnish, not Canadian"], "Rolf is Finnish"),                       # older, then new
    ([TO_CAN, "actually Rolf is Finnish, not Canadian", MIX + "Rolf is Danish, not Finnish"], "Rolf is Danish"),       # a chain of three
    ([TO_CAN_OLD, "actually Rolf is Finnish, not Canadian", MIX + "Rolf is Danish, not Finnish"], "Rolf is Danish"),
    ([TO_CAN, "actually Rolf is Finnish, not Canadian", "actually Rolf is Danish, not Finnish"], "Rolf is Danish"),
])
def test_a_digest_in_flight_follows_corrections_of_both_kinds(store, monkeypatch, said, now):
    svc, col = store
    _seed(svc, AUS)
    assert _digest_in_flight(monkeypatch, svc, "my mate Rolf is Australian", [AUS], said) == [1] * len(said)
    assert _approved(col) == [now]


@pytest.mark.parametrize("rows,last", [
    (["Rolf is short"], "actually Rolf is tall, not short"),                                         # another value of his
    (["Corvin is Canadian"], "actually Corvin is Finnish, not Canadian"),                            # another person, the same value
    (["Rolf was Canadian"], "actually Rolf was Finnish, not Canadian"),                              # the past
])
def test_an_older_correction_of_something_else_does_not_join_the_chain(store, monkeypatch, rows, last):
    import correction_apply as ca

    svc, _col = store
    turn = "my mate Rolf is Australian"
    _seed(svc, AUS, *rows)
    assert all(n >= 1 for n in _digest_in_flight(monkeypatch, svc, turn, ["the bins go out on Monday"], [TO_CAN, last]))
    assert len(ca._PENDING[ca._pending_key(UID, "s")]) == 2                        # both are noted
    assert ca.correct_fact(UID, "s", AUS, turn).fact == "Rolf is Canadian"


def test_a_new_shape_naming_the_first_older_value_is_still_followed(store, monkeypatch):
    import correction_apply as ca

    svc, _col = store
    turn = "my mate Rolf is Australian"
    _seed(svc, AUS, "Rolf is Canadian")
    said = [TO_CAN_OLD, "actually Rolf is Finnish, not Canadian"]
    _digest_in_flight(monkeypatch, svc, turn, ["the bins go out on Monday"], said)
    ca.note_correction(UID, "s", "Danish", "Canadian", MIX + "Rolf is Danish, not Canadian", [turn],
                       fix=lambda fact: "Rolf is Danish" if fact == "Rolf is Canadian" else None)
    assert ca.correct_fact(UID, "s", AUS, turn).fact == "Rolf is Danish"


def test_the_same_number_in_another_fact_does_not_join_the_chain(store, monkeypatch):
    import correction_apply as ca

    svc, _col = store
    _seed(svc, "Abbot looks after eight alpacas", "Abbot is six")
    assert _digest_in_flight(monkeypatch, svc, C1, ["the bins go out on Monday"], [C2, "actually Abbot is nine, not six"]) == [1, 1]
    assert ca.correct_fact(UID, "s", "Abbot looks after eight alpacas", C1).fact == "Abbot looks after six alpacas"


@pytest.mark.parametrize("unrelated", [False, True], ids=["no-new-shape", "with-an-unrelated-new-one"])
def test_older_shapes_among_themselves_are_noted_as_on_main(store, monkeypatch, unrelated):
    """The expected values are what main's own ``correct_fact`` returned for the same notes (run beside this branch): it does not follow a
    second older correction, and this change leaves that as it is."""
    import correction_apply as ca

    svc, _col = store
    turn = "my mate Rolf is Australian"
    _seed(svc, AUS, ACC)
    said = [TO_CAN_OLD, "actually Rolf is Finnish, not Canadian"] + ([T2] if unrelated else [])
    assert _digest_in_flight(monkeypatch, svc, turn, ["the bins go out on Monday"], said) == [1] * len(said)
    assert ca.correct_fact(UID, "s", AUS, turn) == ("Rolf is Canadian", TO_CAN_OLD, "Australian", "Canadian")
    assert ca.correct_fact(UID, "s", "Rolf is Canadian", "Rolf is Canadian") is None
    back = ca.correct_fact(UID, "s", "Rolf is Canadian", turn)
    assert back is None                                                            # the turn never said that value


def test_no_row_no_note_and_the_digest_in_flight_stores_what_was_said(store, monkeypatch):
    import correction_apply as ca

    svc, col = store
    assert _digest_in_flight(monkeypatch, svc, T1, [ACC], [T2]) == [0]
    assert not ca._PENDING and _approved(col) == [ACC]


def test_new_shapes_never_push_an_older_one_out_of_the_bounded_memory(store):
    svc, _col = store
    _say_all(svc, ["Abbot is eight", "Abbot looks after eight alpacas"], [AGE])
    _say_all(svc, [], [ALPACAS, MIX + "Abbot looks after eight alpacas, not six"] * 10)
    assert len(vc._live(UID)) == 16 and vc.superseded_by_correction(UID, "Abbot is eight")


# ── the relation word of a row is an open slot; every correction that changes nothing says why ──────────────────────

KEV, KEV2 = "correction: Kevin sells pumpkins, not beetroot", "actually I mixed that up, Kevin is learning the bassoon, not banjo"
SELLS, LEARNS = "User's {} Kevin sells beetroot at the weekend market", "User's {} Kevin is learning the banjo"
ONE = [("p-kev", "Kevin")]
UNLISTED = ["grandad", "granddad", "nanna", "pop", "grandson", "granddaughter", "stepdad", "step-mum", "great-aunt", "mother-in-law", "godfather",
            "teacher", "coach", "workmate", "carer", "landlord", "missus", "ex"]


def _why(caplog):
    return [m.split("why=")[1] for m in (r.getMessage() for r in caplog.records) if m.startswith("VALUE_CORRECTION_STRICT_STOP")]


@pytest.fixture
def log(caplog):
    import logging

    caplog.set_level(logging.INFO)
    return caplog


@pytest.mark.parametrize("rel", UNLISTED)
def test_shape_a_the_only_row_has_a_relation_word_no_list_holds(store, graph, log, rel):
    svc, col = store
    graph(ONE)
    _seed(svc, SELLS.format(rel))
    assert _apply(svc, KEV) == 1 and _approved(col) == [SELLS.format(rel).replace("beetroot", "pumpkins")]
    assert "beetroot" not in _packet(svc) and _why(log) == []


@pytest.mark.parametrize("rel", UNLISTED)
def test_shape_b_a_compact_row_beside_a_relation_worded_row(store, graph, rel):
    svc, col = store
    graph(ONE)
    _seed(svc, LEARNS.format(rel), "Kevin: learning the banjo")
    assert _apply(svc, KEV2) == 2
    assert _approved(col) == sorted([LEARNS.format(rel).replace("banjo", "bassoon"), "Kevin: learning the bassoon"])
    assert "banjo" not in _packet(svc)


def test_shape_c_another_persons_same_fact_is_untouched(store, graph):
    svc, col = store
    graph(ONE)
    other = "User's workmate Quenda sells beetroot at the weekend market"
    _seed(svc, SELLS.format("grandad"), other)
    assert _apply(svc, KEV) == 1
    assert _approved(col) == sorted([SELLS.format("grandad").replace("beetroot", "pumpkins"), other])


@pytest.mark.parametrize("row", [
    SELLS.format("Grandad"), SELLS.format("Mary"), SELLS.format("mother-in-Law"), SELLS.format("grandad2"),       # not one lower-case word
    SELLS.format("retired workmate"), SELLS.format("grandad and"), SELLS.format("grandad,"),                       # more than one word
    *[SELLS.format(w) for w in ("old", "dear", "late", "other", "own", "little", "big", "good", "new", "the", "favourite")],     # no relation
    "User met grandad Kevin sells beetroot", "Quenda's grandad Kevin sells beetroot", "grandad Kevin sells beetroot",
])
def test_what_the_open_slot_does_not_take(store, graph, log, row):
    svc, col = store
    graph(ONE)
    _seed(svc, row)
    assert _apply(svc, KEV) == 0 and _approved(col) == [row] and _why(log) == ["opener"]


@pytest.mark.parametrize("row,said", [
    ("User's grandad kevin sells beetroot", KEV),
    ("User's dentist appointment is on Thursday", "actually I mixed that up, appointment is on Friday, not Thursday"),
    ("User's swimming practice is on Monday", "actually I mixed that up, practice is on Friday, not Monday"),
    ("User's grandad now sells beetroot", "correction: my grandad now sells pumpkins, not beetroot"),
])
def test_a_capital_is_evidence_of_nothing_the_one_row_that_says_so_is_corrected(store, row, said):
    """Lower case or not, a thing or a person: one own row, one word for it, nobody on file. Two words for it ("piano practice"): no edit."""
    svc, col = store
    _seed(svc, row)
    new, old = said.rstrip(".").split(", not ")[0].split()[-1], said.split(", not ")[1]
    assert _apply(svc, said) == 1 and _approved(col) == [row.replace(old, new)]


def test_control_two_things_called_the_same_are_left_alone(store, log):
    svc, col = store
    rows = ["User's piano practice is on Tuesday", "User's swimming practice is on Monday"]
    _seed(svc, *rows)
    assert _apply(svc, "actually I mixed that up, practice is on Friday, not Monday") == 0
    assert _approved(col) == rows and _why(log) == ["two_relations"]


@pytest.mark.parametrize("row", [SELLS.format("best friend"), SELLS.format("Uncle"), "User's uncle kevin sells beetroot", "my uncle Kevin sells beetroot"])
def test_a_relation_the_older_readers_know_opens_a_row_as_before(store, row):
    svc, col = store
    _seed(svc, row)
    assert _apply(svc, KEV) == 1 and _approved(col) == [row.replace("beetroot", "pumpkins")]


@pytest.mark.parametrize("other", [
    "User's workmate Kevin lives in Perth", "User's uncle Kevin lives in Perth", "Kevin is the user's workmate", "Kevin is the user's favourite teacher",
    "User's retired workmate Kevin lives in Perth", "User went to Perth with user's workmate Kevin",
])
@pytest.mark.parametrize("rel", ["grandad", "nephew"])
def test_two_relation_words_of_one_name_stop_the_edit_listed_or_not(store, effects, log, rel, other):
    svc, col = store
    rows = sorted([SELLS.format(rel), other])
    _seed(svc, *rows)
    assert _apply(svc, KEV) == 0 and _approved(col) == rows
    assert _why(log) == ["two_relations"] and effects == [] and not vc._REMEMBERED


@pytest.mark.parametrize("other", ["User's grandad Kevin lives in Perth", "Kevin is the user's grandad", "Kevin likes tea"])
def test_control_the_same_word_or_none_is_one_person(store, graph, other):
    svc, col = store
    graph(ONE)
    _seed(svc, SELLS.format("grandad"), other)
    assert _apply(svc, KEV) == 1 and other in _approved(col)


def test_two_people_with_the_same_slot_word_stop_the_edit(store, graph, effects, log):
    """Two workmates called Kevin: known from the people graph, and from the rows' own links."""
    svc, col = store
    rows = sorted([SELLS.format("workmate"), "User's workmate Kevin lives in Perth"])
    _seed(svc, *rows)
    graph([("p-1", "Kevin"), ("p-2", "Kevin")])
    assert _apply(svc, KEV) == 0
    next(m for d, m in col.rows.values() if "beetroot" in d).update(entity_type="person", entity_id="p-2")
    graph([("p-1", "Kevin")])
    assert _apply(svc, KEV) == 0
    assert _approved(col) == rows and _why(log) == ["unknown_person", "linked_elsewhere"] and effects == []


@pytest.mark.parametrize("said,row,want", [
    ("correction: my grandad Kevin sells pumpkins, not beetroot", "grandad", 1), ("correction: my mother-in-law Kevin sells pumpkins, not beetroot", "mother-in-law", 1),
    ("correction: my workmate Kevin sells pumpkins, not beetroot", "grandad", "relation_differs"), ("correction: my uncle Kevin sells pumpkins, not beetroot", "grandad", "relation_differs"),
    ("correction: my old Kevin sells pumpkins, not beetroot", "grandad", 0), ("correction: my retired workmate Kevin sells pumpkins, not beetroot", "workmate", 0),
])
def test_the_relation_word_said_in_the_correction(store, graph, log, said, row, want):
    svc, col = store
    graph(ONE)
    _seed(svc, SELLS.format(row))
    assert _apply(svc, said) == (1 if want == 1 else 0)
    assert ("pumpkins" in _approved(col)[0]) is (want == 1) and _why(log) == ([want] if isinstance(want, str) else [])


# ── a capital letter is no evidence of a person, and an unsaid relation is no evidence of the same one (review of b5989a8e1) ─────

SHOP, SHOP_SAID = "User's shop Amazon sells beetroot", "correction: Amazon sells pumpkins, not beetroot"
MATE_SAID = "correction: my workmate Kevin sells pumpkins, not beetroot"
TWO = [("p-kev", "Kevin"), ("p-2", "Kevin Moss")]


def _on_file(role, name="Kevin"):
    return [("p-kev", name, UID, 0, role)]


@pytest.mark.parametrize("row,said,people,why", [
    (SHOP, SHOP_SAID, [("p-a", "Amazon"), ("p-b", "Amazon")], "unknown_person"),
    (SHOP, SHOP_SAID, None, "graph_unreadable"), (SHOP, SHOP_SAID, "no table", "graph_unreadable"),
    (SELLS.format("workmate"), KEV, TWO, "unknown_person"),
    (SELLS.format("workmate"), KEV, _on_file("grandad"), "relation_unproven"),                                # the one on file is another Kevin
    (SELLS.format("nephew"), KEV, _on_file("grandad"), "relation_unproven"),                                  # a listed word too
    ("Kevin sells beetroot", MATE_SAID, [], "relation_unproven"), ("Kevin: sells beetroot", MATE_SAID, [], "relation_unproven"),     # no row says workmate
    ("Kevin sells beetroot", MATE_SAID, TWO, "relation_unproven"), ("Kevin sells beetroot", MATE_SAID, _on_file("grandad"), "relation_unproven"),
    ("Kevin sells beetroot", MATE_SAID.replace("workmate", "uncle"), [], "relation_unproven"),              # a listed word is no better evidence
    ("Kevin sells beetroot", MATE_SAID, None, "graph_unreadable"), ("Kevin sells beetroot", MATE_SAID, "no table", "graph_unreadable"),
    ("Kevin sells beetroot", MATE_SAID, ONE, "person_on_file"), ("Kevin: sells beetroot", MATE_SAID, _on_file("workmate"), "person_on_file"),       # nothing on file
    ("Kevin sells beetroot", MATE_SAID.replace("workmate", "uncle"), _on_file("uncle"), "person_on_file"),                                     # counts FOR an edit
])
def test_without_one_known_person_the_row_is_left_alone(store, graph, effects, log, row, said, people, why):
    svc, col = store
    _seed(svc, row)
    graph(people)
    assert _apply(svc, said) == 0 and _approved(col) == [row]
    assert _why(log) == [why] and effects == [] and not vc._REMEMBERED


@pytest.mark.parametrize("row,said,people", [
    (SELLS.format("workmate"), KEV, ONE), (SELLS.format("workmate"), KEV, [("p-kev", "Kevin Moss")]), (SELLS.format("workmate"), MATE_SAID, ONE),
    (SELLS.format("workmate"), KEV, _on_file("Workmate")), (SELLS.format("workmate"), KEV, _on_file("")),
    (SHOP, SHOP_SAID, []), (SHOP, SHOP_SAID, ONE), (SHOP, SHOP_SAID, [("p-a", "Amazon", "member-b")]), (SHOP, SHOP_SAID, [("p-a", "Amazon", UID, 1)]),
    (SELLS.format("workmate"), KEV, []), (SELLS.format("workmate"), MATE_SAID, []),                      # nobody on file: the member's own row
    ("Kevin sells beetroot", KEV, []), (SELLS.format("nephew"), KEV, []), (SELLS.format("nephew"), KEV, _on_file("nephew")),
])
def test_control_one_known_person_or_the_members_own_row_is_edited(store, graph, log, row, said, people):
    svc, col = store
    _seed(svc, row)
    graph(people)
    assert _apply(svc, said) == 1 and _approved(col) == [row.replace("beetroot", "pumpkins")] and _why(log) == []


@pytest.mark.parametrize("other", ["User's grandad Kevin lives in Perth", "Kevin is the user's grandad"])
def test_a_row_that_calls_him_something_else_leaves_the_relation_unproven(store, graph, log, other):
    svc, col = store
    rows = sorted(["Kevin sells beetroot", other])
    _seed(svc, *rows)
    graph(ONE)
    assert _apply(svc, MATE_SAID) == 0 and _approved(col) == rows and _why(log) == ["two_relations"]


# ── does the people graph know somebody who was only ever talked about? The live shape, through the real post-turn person writers ───

@pytest.fixture
def people_db(monkeypatch, store):
    """One people table that lives through the turns, and a model that extracts the sentence perfectly."""
    import brain_slot_guard
    import person_extractor_llm

    async def opened():
        return await aiosqlite.connect(":memory:")
    db = asyncio.run(opened())

    async def ensure(_db):
        return db, False
    monkeypatch.setattr(person_extractor, "_ensure_db", ensure)

    async def make():
        await db.execute("CREATE TABLE people (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, relationship TEXT, circle TEXT, context TEXT,"
                         " visibility TEXT, is_partial INTEGER, deleted INTEGER DEFAULT 0)")
    asyncio.run(make())

    async def turn(text, fact_type, value):
        async def model(*_a, **_k):
            return json.dumps([{"name": "Kevin", "fact_type": fact_type, "value": value, "confidence": 1.0}])
        monkeypatch.setattr(brain_slot_guard, "run_background", model)
        await person_extractor.process_text(text, user_id=UID, session_id="s1")
        stored = await person_extractor_llm.process_text_llm(text, user_id=UID, session_id="s1")
        rows = await (await db.execute("SELECT name FROM people WHERE user_id = ? AND deleted = 0", (UID,))).fetchall()
        return stored, [r[0] for r in rows]
    yield turn
    asyncio.run(db.close())


TAUGHT = "my grandad Kevin sells beetroot at the weekend market"


def _taught(svc, col, people_db):
    """What the real passes leave behind: the person writer's compact row under a pending link, nobody on file, and the digest's row."""
    stored, people = asyncio.run(people_db(TAUGHT, "preference", "sells beetroot at the weekend market"))
    assert stored == 1 and people == []
    assert [(d, m["entity_type"], m["entity_id"]) for d, m in col.rows.values()] == [("Kevin: sells beetroot at the weekend market", "person_pending", "slug:kevin")]
    _seed(svc, SELLS.format("grandad"))


@pytest.mark.parametrize("said", [KEV, "correction: my grandad Kevin sells pumpkins, not beetroot"])
def test_live_shape_both_rows_of_the_one_fact_are_edited(store, people_db, log, said):
    svc, col = store
    _taught(svc, col, people_db)
    assert _apply(svc, said) == 2 and _why(log) == []
    assert _approved(col) == ["Kevin: sells pumpkins at the weekend market", SELLS.format("grandad").replace("beetroot", "pumpkins")]
    assert "beetroot" not in _packet(svc)


def test_live_shape_the_compact_row_alone_does_not_prove_the_relation(store, people_db, log):
    svc, col = store
    asyncio.run(people_db(TAUGHT, "preference", "sells beetroot at the weekend market"))
    before = _approved(col)
    assert _apply(svc, "correction: my grandad Kevin sells pumpkins, not beetroot") == 0 and _approved(col) == before
    assert _why(log) == ["relation_unproven"]


MARKET = SELLS.format("grandad")


@pytest.mark.parametrize("rows,said,why", [
    ([MARKET, "User's uncle Kevin sells beetroot"], KEV, "two_relations"), ([SHOP, "User's supplier Amazon likes tea"], SHOP_SAID, "two_relations"),
    ([MARKET, "Quenda's uncle Kevin lives in Perth"], KEV, "two_relations"), ([MARKET, "User met her boss Kevin"], KEV, "two_relations"),
    ([MARKET, "Kevin sells beetroot to the school"], KEV, "too_many"),                                          # two facts
    ([MARKET, "User's grandad Kevin sells beetroot seeds"], KEV, 1),                                                # the other is no candidate at all
    ([MARKET, "Kevin sells beetroot"], KEV, 2), ([MARKET, "Kevin: sells beetroot at the weekend market."], KEV, 2),   # one fact, worded twice
    ([MARKET, "Quenda likes Kevin", "User had lunch with Quenda and Kevin"], KEV, 1),
    ([MARKET, "User's sister knows Kevin"], KEV, "two_relations"), ([MARKET, "User's old Kevin likes tea"], KEV, "two_relations"),     # read widely
    ([MARKET, "User's very old workmate Kevin lives in Perth"], KEV, "two_relations"),                              # the reviewer's row
    ([MARKET, "User's dear old grandad Kevin lives in Perth"], KEV, "two_relations"),                              # read whole: a miss
    ([MARKET, "Kevin, the user's dear old grandad, likes tea"], KEV, "two_relations"), ([MARKET, "Kevin, the user's grandad, likes tea"], KEV, 1),
    ([MARKET, "User's Grandad Kevin likes tea"], KEV, 1), ([MARKET, "Kevin, my workmate, likes tea"], KEV, "two_relations"),
    ([MARKET, "Kevin went to Perth with user's workmate Kevin"], KEV, "two_relations"),                             # the second mention
    (["User's best friend Kevin sells beetroot", "Kevin is the user's best friend"], KEV, 1),
    (["User's workmate Kevin lives in Perth", "Kevin sells beetroot"], MATE_SAID, 1),                               # his own row says workmate
])
def test_the_members_own_rows_carry_the_edit_or_they_do_not(store, log, rows, said, why):
    svc, col = store
    _seed(svc, *rows)
    done = why if isinstance(why, int) else 0
    assert _apply(svc, said) == done and _why(log) == ([] if done else [why])
    assert sum("pumpkins" in d for d in _approved(col)) == done and (done or _approved(col) == sorted(rows))


@pytest.mark.parametrize("text,link,why", [
    ("Kevin likes tea", _pending("slug:kevin_moss"), "linked_elsewhere"), ("Kevin likes tea", _pending("slug:quenda"), "linked_elsewhere"),
    ("Likes tea", _pending("slug:kevin_moss"), "linked_elsewhere"), ("Kevin likes tea", {"entity_type": "person", "entity_id": "p-gone"}, "linked_elsewhere"),
    ("Kevin likes tea", _pending("slug:kevin"), None), ("Quenda likes Kevin", _pending("slug:quenda"), "linked_elsewhere"),
    ("Quenda likes tea", _pending("slug:quenda"), None),
])
def test_a_link_of_the_name_on_any_own_row(store, log, text, link, why):
    svc, col = store
    _seed_linked(svc, col, text, **link)
    _seed(svc, MARKET)
    assert _apply(svc, KEV) == (0 if why else 1) and _why(log) == ([why] if why else [])


@pytest.mark.parametrize("text,link,why", [
    ("User's workmate Kevin likes tea", {}, "two_relations"), ("Kevin likes tea", _pending("slug:kevin_moss"), "linked_elsewhere"),
    ("User's grandad Kevin likes tea", {}, None),
])
def test_an_unconfirmed_row_can_stop_the_edit(store, log, text, link, why):
    svc, col = store
    _seed_linked(svc, col, text, **link)
    next(m for d, m in col.rows.values() if d == text)["status"] = "pending"
    _seed(svc, MARKET)
    assert _apply(svc, KEV) == (0 if why else 1) and _why(log) == ([why] if why else [])


@pytest.mark.parametrize("status", [st for st in forget_topic._FLOOR_STATUSES if st != "approved"])
def test_an_uncle_in_any_other_status_beside_the_grandads_row(store, log, status):
    svc, col = store
    _put(col, "User's uncle Kevin likes tea", status)
    _put(col, MARKET, "approved")
    assert _apply(svc, KEV) == 0 and _approved(col) == [MARKET] and _why(log) == ["two_relations"]


def test_an_unconfirmed_row_proves_no_relation(store, log):
    svc, col = store
    _seed_linked(svc, col, "User's workmate Kevin likes tea", status="pending")
    _seed(svc, "Kevin sells beetroot")
    assert _apply(svc, MATE_SAID) == 0 and _why(log) == ["relation_unproven"]


# ── one evidence read, one decision: every stop holds in every branch (review of 0e2de683c) ─────────────────────────────────────

KEV_LINK = {"entity_type": "person", "entity_id": "p-kev"}
ELSEWHERE = {"entity_type": "person", "entity_id": "p-2"}
QUENDA = {"entity_type": "person", "entity_id": "p-q"}
FLOOR = forget_topic._FLOOR_STATUSES        # every status of a row that is not forgotten: one list, the forget's
PAST = "2026-01-01T00:00:00Z"
BRANCHES = {        # rows, correction, people on file, rows edited when nothing stops it
    "listed-nobody": ([SELLS.format("nephew")], KEV, [], 1), "listed-filed": ([SELLS.format("nephew")], KEV, ONE, 1),
    "unlisted-own-rows": ([MARKET], KEV, [], 1), "unlisted-filed": ([MARKET], KEV, ONE, 1),
    "said-and-given-by-own-row-nobody-filed": (["User's workmate Kevin lives in Perth", "Kevin sells beetroot"], MATE_SAID, [], 1),
    "said-and-given-by-own-row-one-filed": (["User's workmate Kevin lives in Perth", "Kevin sells beetroot"], MATE_SAID, ONE, 1),
    "bare-no-relation-said-nobody-filed": (["Kevin sells beetroot"], KEV, [], 1), "bare-no-relation-said-one-filed-no-conflict": (["Kevin sells beetroot"], KEV, ONE, 1),
}


def _put(col, text, status, **meta):
    """A row straight into the store, whatever its writer would have done with it."""
    base = {"user_id": UID, "wing": UID, "memory_type": "fact", "added_at": "2026-12-01T00:00:00Z"}
    col.rows[f"put-{len(col.rows)}"] = (text, {**base, "status": status, **meta})


def _fill(status):
    def go(_mp, _svc, col):
        for i in range(vc.SCAN_LIMIT):
            _put(col, f"Quenda likes tea number {i}", status)
    return go


def _down(status):
    def go(monkeypatch, svc, _col):
        real = svc.list_own_by_status_strict

        async def read(**kw):
            if kw["status"] == status:
                raise RuntimeError("store down")
            return await real(**kw)
        monkeypatch.setattr(svc, "list_own_by_status_strict", read)
    return go


def _rows(*texts, **meta):
    return lambda status: lambda _mp, _svc, col: [_put(col, t, status, **meta) for t in texts]


def _no_backfill(monkeypatch, _svc, _col):
    import zoe_agent

    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", False)
    monkeypatch.setattr(zoe_agent, "owner_backfill_marker_current", lambda *_a: False)


#: what stops an edit, by the status of the row that says it
BY_STATUS = {
    "linked-elsewhere": (_rows("Kevin likes tea", **ELSEWHERE), "linked_elsewhere"),
    "linked-to-the-subject": (_rows("Corvin likes Kevin", **ELSEWHERE), "linked_elsewhere"),
    "linked-to-a-companion": (_rows("User had lunch with Corvin and Kevin", **ELSEWHERE), "linked_elsewhere"),
    "longer-name": (_rows("Kevin likes tea", **_pending("slug:kevin_moss")), "linked_elsewhere"),
    "two-relations": (_rows("User's uncle Kevin likes tea", "User's tailor Kevin likes tea"), "two_relations"),
    "many-words": (_rows("User's very old uncle Kevin lives in Perth", "User's very old tailor Kevin lives in Perth"), "two_relations"),
    "unread-word": (_rows("User's dear old Kevin lives in Perth"), "two_relations"),
    "of-another": (_rows("Quenda's uncle Kevin likes tea"), "two_relations"),
    "two-surnames": (_rows("Kevin Moss likes tea", "Kevin Tandry likes tea"), "two_people"),
    "full-page": (_fill, "scan_incomplete"), "unreadable": (_down, "scan_incomplete"),
}
TROUBLES = {f"{st}-{k}": (make(st), why) for k, (make, why) in BY_STATUS.items() for st in FLOOR}
TROUBLES |= {
    "expired-linked-elsewhere": (_rows("Kevin likes tea", expires_at=PAST, **ELSEWHERE)("approved"), "linked_elsewhere"),
    "expired-of-another": (_rows("Quenda's uncle Kevin likes tea", expires_at=PAST)("approved"), "two_relations"),
    "older-rows-without-an-owner": (_no_backfill, "scan_incomplete"),
}


def _branch(monkeypatch, store, graph, branch):
    svc, col = store
    rows, said, people, n = BRANCHES[branch]
    monkeypatch.setattr(vc, "SCAN_LIMIT", 6)
    for text in rows:
        _put(col, text, "approved")
    graph(people + [("p-2", "Corvin")])
    return svc, col, sorted(rows), said, n


@pytest.mark.parametrize("trouble", sorted(TROUBLES))
@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_every_stop_holds_in_every_branch(monkeypatch, store, graph, effects, log, branch, trouble):
    svc, col, rows, said, _n = _branch(monkeypatch, store, graph, branch)
    make, why = TROUBLES[trouble]
    make(monkeypatch, svc, col)
    before = dict(col.rows)
    assert _apply(svc, said) == 0 and col.rows == before
    assert _why(log) == [why] and effects == [] and not vc._REMEMBERED


@pytest.mark.parametrize("calm", ["nothing", "one-row-short-of-a-page", *[f"{st}-{k}-link" for st in FLOOR for k in ("own", "no")]])
@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_control_every_branch_edits_when_nothing_stops_it(monkeypatch, store, graph, log, branch, calm):
    svc, col, rows, said, n = _branch(monkeypatch, store, graph, branch)
    if calm.endswith("-link"):
        _put(col, "Kevin likes tea", calm.split("-")[0], **(_pending("slug:kevin") if "-own-" in calm else {}))
    if calm == "one-row-short-of-a-page":
        for i in range(vc.SCAN_LIMIT - 1):
            _put(col, f"Quenda likes tea number {i}", "pending")
    assert _apply(svc, said) == n and _why(log) == [] and sum("pumpkins" in d for d in _approved(col)) == n


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_an_unreadable_people_file_stops_every_branch(monkeypatch, store, graph, log, branch):
    svc, col, rows, said, _n = _branch(monkeypatch, store, graph, branch)
    graph("no table")
    assert _apply(svc, said) == 0 and _approved(col) == rows and _why(log) == ["graph_unreadable"]


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_every_branch_decides_from_the_same_one_read(monkeypatch, store, graph, branch):
    """The same reads whatever the branch, one per status of the forget's floor and the people file, all made before anything is decided, and none by what decides."""
    import people_graph

    svc, col, _rows, said, n = _branch(monkeypatch, store, graph, branch)
    seen = []

    def spy(owner, attr, tag):
        real = getattr(owner, attr)

        async def call(*a, **k):
            seen.append(tag + (":" + k["status"] if "status" in k else ""))
            return await real(*a, **k)
        monkeypatch.setattr(owner, attr, call)
    for attr in [a for a in dir(svc) if a.startswith("list_") and asyncio.iscoroutinefunction(getattr(svc, a))]:
        spy(svc, attr, attr)
    spy(people_graph, "people_on_file", "people")
    decide = vc._strict_decision

    def decided(corr, ev):
        seen.append("decide")
        try:
            return decide(corr, ev)
        finally:
            seen.append("decided")
    monkeypatch.setattr(vc, "_strict_decision", decided)
    assert _apply(svc, said) == n
    assert seen[:len(FLOOR) + 3] == [f"list_own_by_status_strict:{st}" for st in FLOOR] + ["people", "decide", "decided"]
    assert not [t for t in seen if t.startswith("list_by_status")]


@pytest.mark.parametrize("status", FLOOR)
def test_a_full_page_is_never_gone_through(monkeypatch, store, log, status):
    """The page limit is looked at first: past it no row's words are read, by the evidence or the decision."""
    svc, col = store
    monkeypatch.setattr(vc, "SCAN_LIMIT", 6)
    for i in range(6):
        _put(col, f"Quenda likes tea number {i}", status)
    _put(col, MARKET, "approved")
    read = []
    for fn in ("_pending_for", "_strict_row", "_stop_kin"):
        real = getattr(vc, fn)
        monkeypatch.setattr(vc, fn, lambda *a, _real=real, _fn=fn, **k: (read.append(_fn), _real(*a, **k))[1])
    assert _apply(svc, KEV) == 0 and _why(log) == ["scan_incomplete"] and read == []
    del col.rows["put-0"], col.rows["put-1"]                      # the control: below the limit they are read
    assert _apply(svc, KEV) == 1 and read


def test_going_through_a_big_store_never_holds_the_event_loop(monkeypatch, store, log):
    """Post-turn work shares the loop with the voice path. Every status one row short of its page, every row naming him; timed as
    ``test_forget_false_done`` times a forget, with its bound."""
    import threading
    import time

    svc, col = store
    for st in FLOOR:
        for i in range(vc.SCAN_LIMIT - 1):
            _put(col, f"User's grandad Kevin likes tea number {i} " + "and talks about the weather with everyone he meets " * 6, st)
    col.rows.pop("put-0")
    _put(col, MARKET, "approved")

    async def in_a_thread(fn, *args):          # as the real ``MemoryService._run_sync``: the store is read off the loop
        return await asyncio.to_thread(fn, *args)
    monkeypatch.setattr(svc, "_run_sync", in_a_thread)
    where: list = []
    for fn in ("_sort_rows", "_strict_decision", "_strict_row", "_stop_kin", "_link_stop"):
        real = getattr(vc, fn)
        monkeypatch.setattr(vc, fn, lambda *a, _real=real, **k: (where.append(threading.get_ident()), _real(*a, **k))[1])

    async def go():
        gaps, stop = [], False

        async def tick():
            last = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.002)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now
        probe = asyncio.create_task(tick())
        await asyncio.sleep(0.02)
        began = time.perf_counter()
        done = await vc.apply(KEV, UID, "s2", svc=svc, own=KEV)
        took = time.perf_counter() - began
        stop = True
        await probe
        return done, max(gaps), took, threading.get_ident()
    done, lag, took, loop_thread = asyncio.run(go())
    print(f"loop lag {lag * 1000:.0f} ms, correction {took * 1000:.0f} ms, {len(where)} calls")
    assert done == 1 and _why(log) == [] and len(where) > 4 * (vc.SCAN_LIMIT - 2)
    assert loop_thread not in where
    assert lag < 0.3, lag


def test_no_row_is_gone_through_on_the_loop():
    """Structural: the coroutine that gathers the evidence holds no loop, no comprehension and no matcher: all of that is ``_sort_rows``,
    handed to a worker thread, and so is the decision."""
    import ast

    tree = ast.parse(Path(vc.__file__).read_text(encoding="utf-8"))
    defs = {f.name: f for f in tree.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
    ev = defs["_name_evidence"]
    assert not [n for n in ast.walk(ev) if isinstance(n, (ast.For, ast.AsyncFor, ast.While, ast.comprehension))]
    assert isinstance(defs["_sort_rows"], ast.FunctionDef) and "_subject_re" not in ast.dump(ev) and "_pending_for" not in ast.dump(ev)
    threaded = {a.args[0].id for f in (ev, defs["apply"]) for a in ast.walk(f)
                if isinstance(a, ast.Call) and getattr(a.func, "attr", "") == "to_thread" and isinstance(a.args[0], ast.Name)}
    assert {"_sort_rows", "_strict_decision"} <= threaded
    direct = [n for f in defs.values() for n in ast.walk(f) if isinstance(n, ast.Call) and getattr(n.func, "id", "") in ("_sort_rows", "_strict_decision")]
    assert direct == []


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_the_statuses_are_the_forgets_own_list(monkeypatch, store, graph, log, branch):
    """A status added to the floor is read here the same day: there is no second list to forget."""
    svc, col, _rows_, said, _n = _branch(monkeypatch, store, graph, branch)
    monkeypatch.setattr(forget_topic, "_FLOOR_STATUSES", FLOOR + ("invented",))
    _put(col, "Quenda's uncle Kevin likes tea", "invented")
    assert _apply(svc, said) == 0 and _why(log) == ["two_relations"]


@pytest.mark.parametrize("status,meta", [(st, {}) for st in FLOOR if st != "approved"] + [("approved", {"expires_at": PAST})])
def test_only_a_live_approved_row_allows_or_is_edited(store, log, status, meta):
    svc, col = store
    _put(col, MARKET, status, **meta)
    assert _apply(svc, KEV) == 0 and _why(log) == ["no_row"]
    _put(col, "User's workmate Kevin likes tea", status, **meta)
    col.rows.pop("put-0")
    _put(col, "Kevin sells beetroot", "approved")
    assert _apply(svc, MATE_SAID) == 0 and _why(log)[1:] == ["relation_unproven"] and "Kevin sells beetroot" in _approved(col)


# ── what may count FOR an edit, each with its nearest input that must not (the table in the pull request) ───────────────────────

BOSS = "correction: my boss Kevin sells pumpkins, not beetroot"


@pytest.mark.parametrize("rows,said,why", [
    (["User's boss Kevin sells beetroot"], BOSS, None), (["User's former boss Kevin sells beetroot"], BOSS, "opener"),
    (["User's ex wife Kevin sells beetroot"], KEV, "opener"), (["User's sister boss Kevin sells beetroot"], KEV, "opener"),
    (["User's boss Kevin lives in Perth", "Kevin sells beetroot"], BOSS, None),
    (["User's former boss Kevin lives in Perth", "Kevin sells beetroot"], BOSS, "two_relations"),
    (["User's best friend Kevin sells beetroot"], KEV, None),
])
def test_no_spare_word_before_a_listed_relation(store, log, rows, said, why):
    svc, col = store
    _seed(svc, *rows)
    assert _apply(svc, said) == (0 if why else 1) and _why(log) == ([why] if why else [])
    assert why is None or _approved(col) == sorted(rows)


#: a second row about the name, and whether it may be another person's
LONGER = [
    "Kevin Moss sells tea", "KEVIN MOSS sells tea", "Kevin Moss is 41", "Kevin Reed likes tea", "Kevin Sells likes tea", "Kevin Ångmoss likes tea", "User met Kevin Moss",
    "Quenda knows Kevin and Kevin Moss", "User's grandad Kevin Moss likes tea",
    # the name in lower case: a row that was never normalised, any word after it may be a surname
    "kevin moss sells tea", "kevin moss is 41", "User met kevin moss", "User's grandad kevin moss likes tea", "Quenda knows Kevin and kevin moss", "kevin repairs clocks", "kevin likes tea",
]
NOT_LONGER = [
    "Kevin repairs clocks", "Kevin cooks pasta", "Kevin likes tea", "Kevin: likes tea", "Kevin is 41", "Kevin was married in Perth", "Kevin has a dog",
    "Kevin and Quenda like tea", "Quenda took Kevin to Perth", "User met Kevin yesterday", "User met Kevin", "User met kevin", "Kevin's brother likes tea",
    "Kevin, who sells tea, is kind", "User met Kevin. Moss grows on the shed", "User met Kevin, Quenda and Corvin", "Kevin sold tea",
    "Kevin moss sells tea",         # the accepted residue: ruled a RIGHT edit of the beetroot row, though "moss" may be a surname (review of 59ab2cf41)
]


@pytest.mark.parametrize("people", [[], ONE, [("p-kev", "Kevin Tandry")], [("p-kev", "Kevin Moss")]], ids=["nobody", "kevin", "tandry", "moss"])
@pytest.mark.parametrize("other,stops", [(t, True) for t in LONGER] + [(t, False) for t in NOT_LONGER])
def test_an_own_row_with_a_longer_name_is_a_second_person(store, graph, effects, log, people, other, stops):
    """On its own: with nobody on file, and whoever is on file. "Kevin sells pumpkins" may be the slip about the other one."""
    svc, col = store
    _seed(svc, "Kevin sells beetroot", other)
    graph(people)
    assert _apply(svc, KEV) == (0 if stops else 1) and other in _approved(col)
    assert ("Kevin sells beetroot" in _approved(col)) is stops and _why(log) == (["two_people"] if stops else [])


@pytest.mark.parametrize("status", FLOOR)
@pytest.mark.parametrize("row", ["Kevin sells beetroot", "User's nephew Kevin sells beetroot", MARKET])
def test_a_longer_name_stops_whatever_the_status_of_its_row_and_the_kind_of_the_other(store, log, status, row):
    svc, col = store
    _put(col, row, "approved")
    _put(col, "kevin moss likes tea", status)
    assert _apply(svc, KEV) == 0 and row in _approved(col) and _why(log) == ["two_people"]


def test_control_a_correction_that_gives_the_longer_name_itself(store, log):
    svc, col = store
    _seed(svc, "Moss sells beetroot", "Moss likes tea")
    assert _apply(svc, KEV.replace("Kevin", "Moss")) == 1 and _why(log) == []


@pytest.mark.parametrize("row,said,name,why", [
    (MARKET, KEV, "Kevin", None), ("User's nephew Kevin sells beetroot", KEV, "Kevin", None), ("Kevin sells beetroot", KEV, "Kevin", None),
    (MARKET, KEV, "Kevin Moss", "person_on_file"), ("User's nephew Kevin sells beetroot", KEV, "Kevin Moss", "person_on_file"),
    ("Kevin sells beetroot", KEV, "Kevin Moss", "person_on_file"),
])
def test_a_row_linked_to_a_longer_name_on_file(store, graph, log, row, said, name, why):
    svc, col = store
    _seed_linked(svc, col, row, **KEV_LINK)
    graph([("p-kev", name)])
    assert _apply(svc, said) == (0 if why else 1) and _why(log) == ([why] if why else [])


NEPHEW_SAID = MATE_SAID.replace("workmate", "nephew")


@pytest.mark.parametrize("link", [{}, _pending("slug:kevin"), KEV_LINK], ids=["unlinked", "pending", "linked"])
@pytest.mark.parametrize("said,filed,why", [
    (NEPHEW_SAID, ONE, "person_on_file"), (NEPHEW_SAID, _on_file("nephew"), "person_on_file"), (NEPHEW_SAID, [("p-kev", "Kevin Moss")], "person_on_file"),
    (MATE_SAID, ONE, "person_on_file"), (MATE_SAID, _on_file("workmate"), "person_on_file"),
    (NEPHEW_SAID, _on_file("uncle"), "relation_unproven"), (NEPHEW_SAID, [], "relation_unproven"),
])
def test_a_relation_only_the_correction_gives_is_never_proved_by_the_file_or_a_link(store, graph, log, said, filed, link, why):
    """The rows must give it: an own approved row, or the row itself (the ``said-and-given-by-own-row`` lines of BRANCHES)."""
    svc, col = store
    _seed_linked(svc, col, "Kevin sells beetroot", **link)
    graph(filed)
    assert _apply(svc, said) == 0 and _approved(col) == ["Kevin sells beetroot"] and _why(log) == [why]


def test_the_people_file_never_turns_a_miss_into_an_edit():
    """The rule as a property of the pure decision: whatever is edited with somebody on file (and rows linked to them) is edited, the same rows to
    the same words, when nobody is on file and nothing is linked. And with one person of exactly the name, nothing else known, it IS edited."""
    import itertools
    from types import SimpleNamespace

    def ev(texts, link, people):
        rows = tuple(SimpleNamespace(id=str(i), text=t, metadata={"status": "approved", **link}) for i, t in enumerate(texts))
        return vc._Evidence(rows, (), people, True)

    def decide(corr, *a):
        rows, why = vc._strict_decision(corr, ev(*a))
        return None if why else [new for _r, new in rows]
    texts = [BARE_KEV, "Kevin: sells beetroot", SELLS.format("nephew"), SELLS.format("workmate"), "my uncle Kevin sells beetroot"]
    seconds = [None, "Kevin likes tea", "User's nephew Kevin likes tea", "User's workmate Kevin likes tea", "Kevin Moss likes tea", "kevin moss likes tea"]
    files = [{"p-kev": (n, r)} for n in ("Kevin", "Kevin Moss") for r in ("", "nephew", "workmate", "friend")] + [{"p-kev": ("Kevin", ""), "p-2": ("Kevin", "")}]
    links = [{}, _pending("slug:kevin"), _pending("slug:kevin_moss"), KEV_LINK, ELSEWHERE]
    edits = misses = 0
    for text, second, said, people, link in itertools.product(texts, seconds, (KEV, NEPHEW_SAID, MATE_SAID), files, links):
        corr = vc.read(said, said)
        rows = [t for t in (text, second) if t]
        alone, filed = decide(corr, rows, {}, {}), decide(corr, rows, link, people)
        assert filed is None or filed == alone, (rows, said, people, link)
        edits, misses = edits + (filed is not None), misses + (filed is None and alone is not None)
        if people == {"p-kev": ("Kevin", "")} and link in ({}, KEV_LINK):
            assert filed == alone, (rows, said, link)
    assert edits > 100 and misses > 100


@pytest.mark.parametrize("people", [[], ONE], ids=["nobody", "filed"])
def test_nobody_on_file_quietens_a_pending_link_of_a_longer_name(store, graph, log, people):
    svc, col = store
    _seed_linked(svc, col, "Likes tea", **_pending("slug:kevin_moss"))
    _seed(svc, "Kevin sells beetroot")
    graph(people)
    assert _apply(svc, KEV) == 0 and _why(log) == ["linked_elsewhere"]


BARE_KEV = "Kevin sells beetroot"
WIFE = BOSS.replace("boss", "wife")


@pytest.mark.parametrize("row,said,filed,why", [
    # the relationship on file is read whole, never by its last word
    (BARE_KEV, BOSS, "boss", "person_on_file"), (BARE_KEV, BOSS, "Boss", "person_on_file"), (BARE_KEV, BOSS, "former boss", "relation_unproven"),
    ("User's boss Kevin sells beetroot", KEV, "former boss", "relation_unproven"), ("User's boss Kevin sells beetroot", BOSS, "former boss", "relation_unproven"),
    ("User's boss Kevin sells beetroot", BOSS, "boss", None), (BARE_KEV, BOSS, "boss of a friend", "relation_unproven"),
    (BARE_KEV, WIFE, "wife", "person_on_file"), (BARE_KEV, WIFE, "ex-wife", "relation_unproven"), (BARE_KEV, WIFE, "ex wife", "relation_unproven"),
    ("User's ex-wife Kevin sells beetroot", KEV, "wife", "relation_unproven"), ("User's ex-wife Kevin sells beetroot", KEV, "Ex-Wife", None),
    ("User's mother-in-law Kevin sells beetroot", KEV, "mother in law", None), ("User's mother-in-law Kevin sells beetroot", KEV, "mother", "relation_unproven"),
    ("User's best friend Kevin sells beetroot", KEV, "best friend", None), ("User's best friend Kevin sells beetroot", KEV, "friend", "relation_unproven"),
    (BARE_KEV, BOSS.replace("boss", "friend"), "best friend", "relation_unproven"),
    (BARE_KEV, KEV, "former boss", None),                                    # nobody says a relation: the one on file is no evidence, and needs none
])
def test_a_relationship_on_file_counts_only_whole(store, graph, log, row, said, filed, why):
    svc, col = store
    _seed(svc, row)
    graph(_on_file(filed))
    assert _apply(svc, said) == (0 if why else 1) and _why(log) == ([why] if why else [])


@pytest.mark.parametrize("rows,said,people,why", [
    (["User's friend Kevin likes tea", BARE_KEV], BOSS.replace("boss", "friend"), [], None),
    (["User's best friend Kevin likes tea", BARE_KEV], BOSS.replace("boss", "friend"), [], "two_relations"),       # another friend, perhaps
    (["User's best friend Kevin sells beetroot"], BOSS.replace("boss", "friend"), [], "relation_differs"),
    ([BARE_KEV], MATE_SAID, [("p-kev", "Kevin")], "person_on_file"), ([BARE_KEV], MATE_SAID, [("p-kev", "Kevin Moss")], "person_on_file"),
    ([BARE_KEV, "User's workmate Kevin likes tea"], MATE_SAID, [("p-kev", "Kevin Moss")], None),                                # his own row says so
])
def test_a_relation_and_a_name_prove_only_themselves(store, graph, log, rows, said, people, why):
    svc, col = store
    _seed(svc, *rows)
    graph(people)
    assert _apply(svc, said) == (0 if why else 1) and _why(log) == ([why] if why else [])


FRIEND_SAID = BOSS.replace("boss", "friend")
BEST_ROW, FRIEND_ROW = "User's best friend Kevin likes tea", "User's friend Kevin likes tea"


@pytest.mark.parametrize("rows,said,filed,why", [
    # a row and the file (the reviewer's case, then its exact match): the row beside, the row to edit, a relation after the name
    ([BARE_KEV, BEST_ROW], KEV, "friend", "relation_unproven"), ([BARE_KEV, BEST_ROW], KEV, "best friend", None),
    ([BARE_KEV, FRIEND_ROW], KEV, "best friend", "relation_unproven"), ([BARE_KEV, FRIEND_ROW], KEV, "Friend", None),
    (["User's best friend Kevin sells beetroot"], KEV, "friend", "relation_unproven"),
    ([BARE_KEV, "Kevin is the user's best friend"], KEV, "friend", "relation_unproven"),
    ([BARE_KEV, "Kevin is the user's best friend"], KEV, "best friend", None),
    ([BARE_KEV, "User's former boss Kevin likes tea"], KEV, "boss", "relation_unproven"),
    ([BARE_KEV, "User's former boss Kevin likes tea"], KEV, "former boss", None),
    ([BARE_KEV, "User's ex wife Kevin likes tea"], KEV, "wife", "relation_unproven"), ([BARE_KEV, "User's ex wife Kevin likes tea"], KEV, "ex-wife", None),
    # a row and another row
    ([BARE_KEV, BEST_ROW, FRIEND_ROW], KEV, None, "two_relations"), ([BARE_KEV, BEST_ROW, "Kevin is the user's best friend"], KEV, None, None),
    (["User's boss Kevin sells beetroot", "User's former boss Kevin likes tea"], KEV, None, "two_relations"),
    # a row and the correction: the row beside, the row to edit
    ([BARE_KEV, FRIEND_ROW, BEST_ROW], FRIEND_SAID, None, "two_relations"), ([BARE_KEV, FRIEND_ROW], FRIEND_SAID, None, None),
    (["User's best friend Kevin sells beetroot"], FRIEND_SAID, None, "relation_differs"),
    # the file and the correction
    ([BARE_KEV], FRIEND_SAID, "best friend", "relation_unproven"), ([BARE_KEV, FRIEND_ROW], FRIEND_SAID, "friend", None),
])
def test_a_relation_is_compared_whole_everywhere(store, graph, log, rows, said, filed, why):
    svc, col = store
    _seed(svc, *rows)
    graph(_on_file(filed) if filed else [])
    assert _apply(svc, said) == (0 if why else 1) and _why(log) == ([why] if why else [])


@pytest.mark.parametrize("a,b,same", [
    ("best friend", "friend", False), ("friend", "best friend", False), ("best friend", "Best  Friend", True), ("ex-wife", "Ex wife", True),
    ("old friend", "best friend", False), ("friend of a boss", "boss", False), ("?", "?", False), ("", "", False)])
def test_the_one_comparison_of_relations(a, b, same):
    assert vc._same_relation(a, b) is same


@pytest.mark.parametrize("tail,edited", [
    # punctuation straight after the old value ends it: the next clause is its own, and stays as it is
    (", and goats", True), (". Goats too", True), ("; goats too", True), (" - and goats", True), (" – and goats", True), (" — and goats", True), ("—and goats", True),
    (", goats", True), ("!", True), (" at the market", True),
    # a word straight after it: only the closed list
    (" and goats", False), (" and sells goats", False), (" goats", False), (" & goats", False), (" / goats", False), ("-based soap", False), (" -based soap", False),
    ("/seedlings", False), ("&goats", False), ("+goats", False), (" + goats", False), ("_seedlings", False), ("-seedlings", False), ("*", False), (" (golden)", False),
    (" - fresh", True), (" – fresh", True), (" on-site", False), (".com", False), (",goats", False), (")", True), (": fresh", True), ("? Yes", True),
])
def test_what_follows_the_old_value(store, log, tail, edited):
    svc, col = store
    _seed(svc, "User's grandad Kevin sells beetroot" + tail)
    before = _approved(col)[0]
    assert "beetroot" + tail.rstrip(".") in before                              # the store kept the punctuation
    assert _apply(svc, KEV) == int(edited)
    assert _approved(col) == [before.replace("beetroot", "pumpkins") if edited else before]
    assert edited or _why(log)[0] in ("follower", "no_row")


@pytest.mark.parametrize("rest,value,noun", [
    # the one test of a value's end, for both of its callers
    ("", True, True), (".", True, True), (" !", True, True), ("; it is", True, True), (" - fresh", True, True), ("—fresh", True, True), (" at the farm", True, True),
    (", near", True, True), (", and goats", True, False), (" because", True, False), (" of hers", True, False),
    ("/x", False, False), ("&x", False, False), ("+x", False, False), ("2", False, False), ("_x", False, False), ("-x", False, False), ("'s", False, False),
    (" and x", False, False), (" x", False, False), (" 2", False, False), ("é", False, False), (" at-home", False, False),
    (".5", False, False), (",500", False, False), (":30", False, False), (" - 10", False, False), ("–10", False, False)])
def test_where_a_value_ends(rest, value, noun):
    assert (vc._ends(rest), vc._ends(rest, noun=True)) == (value, noun)


@pytest.mark.parametrize("tail,edited", [("", True), (" - fresh ones", True), (", at the farm", True), ("/goats", False), ("&goats", False), ("+goats", False), ("_x", False), ("-goats", False)])
def test_the_end_of_a_counted_noun(store, log, tail, edited):
    svc, col = store
    _seed(svc, "Abbot looks after eight alpacas" + tail)
    assert _apply(svc, C2) == int(edited) and _why(log) == ([] if edited else ["follower"])


def test_and_is_never_the_counted_noun():
    other = C2.replace("alpacas", "and")
    assert vc.read(C2, C2).noun == "alpacas" and vc.read(other, other) is None


CLOSED_CLASS = {
    "determiner": "the a an this that these those which what some any no every each either neither all both half several many much more most few fewer little less enough "
                  "another other such one two three ten first last same own only",
    "pronoun": "i me my mine myself we us our ours ourselves you your yours yourself yourselves he him his himself she her hers herself it its itself they them their "
               "theirs themselves who whom whose whoever someone anybody everything nobody none there",
    "auxiliary": "am is are was were be been being do does did done doing have has had having will would shall should can could may might must ought need dare used "
                 "won don isn doesn hasn wouldn cannot t s m d re ve ll",
    "preposition": "of in on at to for from with by about above across after against along among around before behind below beneath beside between beyond despite down during "
                   "except inside into like near off onto opposite out outside over past per round since through throughout till toward towards under underneath until up upon "
                   "via with within without",
    "conjunction": "and or nor but yet so because although though if unless whether while whilst whereas when where why how than once lest",
    "adverb": "not never ever always often sometimes seldom rarely hardly now then today yesterday tonight soon later already still just again very too quite rather really "
              "so almost nearly even also only maybe perhaps probably actually here away",
    "filler": "oh ah um uh er erm hmm well yes yeah no nope ok okay please sorry hey",
    "describing": "old older eldest new young youngest dear late former little big good best great favourite real current previous",
}


@pytest.mark.parametrize("kind", sorted(CLOSED_CLASS))
def test_no_closed_class_word_is_a_relation(kind):
    """Each category, for both readers: the slot of a row or a correction, and what may count against an edit."""
    assert set(CLOSED_CLASS) == set(vc.NOT_A_RELATION_BY_CLASS)
    for word in {*CLOSED_CLASS[kind].split(), *vc.NOT_A_RELATION_BY_CLASS[kind]}:
        row = f"User's {word} Kevin sells beetroot"
        assert word in vc.NOT_A_RELATION and vc._open_kin(word) is None, word
        assert not vc._opens_on(f"User's {word} ", vc._listed_kin(row, "Kevin")) and vc._allow_kin(row, "Kevin") is None, word
        own, theirs = word in ("my", "our"), word in ("your", "his", "her", "their", "its")                         # a possessive of its own
        assert vc._stop_kin(row, "Kevin") == (set() if own else {vc._UNREAD}), word                                  # nothing left to read: it stops
        left = "grandad" if own else vc._UNREAD if theirs else f"{word} grandad"
        assert vc._stop_kin(f"User's {word} grandad Kevin likes tea", "Kevin") == {left}, word                       # control: a relation is left
        said = f"correction: my {word} Kevin sells pumpkins, not beetroot"
        corr = vc.read(said, said)
        assert corr is None or corr.kin is None, word
    assert vc.read(MATE_SAID, MATE_SAID).kin == "workmate"                                                            # control


@pytest.mark.parametrize("word,edited", [*[(w, False) for w in ("will", "can", "could", "under", "through", "hers", "because", "please", "won't", "tomorrow")],
                                         *[(w, True) for w in ("grandad", "workmate", "landlord", "ex")]])
def test_a_closed_class_word_never_opens_a_row(store, log, word, edited):
    svc, col = store
    _seed(svc, f"User's {word} Kevin sells beetroot")
    assert _apply(svc, KEV) == int(edited) and _why(log) == ([] if edited else ["opener"])
    if not edited:
        _seed(svc, "Kevin sells beetroot")                                       # a row that would be edited, beside the one that cannot be read
        assert _apply(svc, KEV) == 0 and _why(log)[1:] == ["two_relations"]


def test_no_known_relation_is_in_the_deny_set():
    from memory_gate import _EVT_REL

    known = [w for w in "sister brother mum mom mother dad father wife husband partner son daughter boyfriend girlfriend nan nana grandma aunt uncle cousin nephew niece "
             "friend boss colleague neighbour mate".split() if re.fullmatch(rf"{vc._REL}|{_EVT_REL}|colleague|neighbour|mate", w)]
    assert len(known) > 20 and not {*known, *UNLISTED} & vc.NOT_A_RELATION


def test_an_age_that_was_corrected_is_not_a_second_person(store, log):
    svc, col = store
    _put(col, "Kevin sells beetroot", "approved")
    _put(col, "Kevin is 41", "approved")
    _put(col, "Kevin is 40", "superseded")
    assert _apply(svc, KEV) == 1 and _why(log) == []


@pytest.mark.parametrize("people", [[], ONE], ids=["nobody", "filed"])
@pytest.mark.parametrize("rel", ["User's nephew ", "User's workmate ", ""])
def test_two_facts_are_never_both_edited(store, graph, log, rel, people):
    svc, col = store
    rows = sorted([rel + "Kevin sells beetroot at the market", rel + "Kevin sells beetroot to the school"])
    for t in rows:
        _put(col, t, "approved")
    graph(people)
    assert _apply(svc, KEV) == 0 and _approved(col) == rows and _why(log) == ["too_many"]


def test_nothing_that_decides_can_read():
    """Structural: the decision and all it calls in the module are plain functions of the evidence: no await, no store, no database."""
    import ast

    tree = ast.parse(Path(vc.__file__).read_text(encoding="utf-8"))
    defs = {f.name: f for f in tree.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
    todo, seen = ["_strict_decision"], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        assert isinstance(defs[name], ast.FunctionDef), name
        names = {n.id for n in ast.walk(defs[name]) if isinstance(n, ast.Name)} | {a.arg for a in ast.walk(defs[name]) if isinstance(a, ast.arg)}
        assert not names & {"svc", "db", "user_id", "get_memory_service", "get_db_ctx"}, name
        todo += [n for n in names if n in defs]
    assert {"_allow_kin", "_stop_kin", "_link_stop", "_plain_subjects", "_strict_row"} <= seen
    ev = next(n for n in ast.walk(defs["apply"]) if isinstance(n, ast.Call) and n.args and getattr(n.args[0], "id", "") == "_strict_decision")
    assert "_name_evidence" in ast.dump(ev)
    reads = ast.dump(defs["_name_evidence"])
    assert "_floor_rows" in reads and "list_" not in reads and not any(repr(st) in reads for st in FLOOR if st != "approved")
    assert "list_" not in ast.dump(defs["apply"])


@pytest.mark.parametrize("status", FLOOR)
@pytest.mark.parametrize("theirs", ["User's uncle Kevin sells beetroot", "User's workmate Kevin likes tea"])
@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_another_members_row_is_never_fetched(monkeypatch, store, graph, log, branch, theirs, status):
    """Their row sits in this member's wing, where ``list_by_status`` finds it: the query itself must leave it out, and it counts neither way."""
    svc, col, _rows, said, n = _branch(monkeypatch, store, graph, branch)
    _put(col, theirs, status, user_id="member-b", **ELSEWHERE)
    assert theirs in [r.text for r in asyncio.run(svc.list_by_status(user_id=UID, status=status))]       # the leak is real
    fetched, real = [], col.get

    def get(**kw):
        got = real(**kw)
        fetched.extend(got["documents"])
        return got
    monkeypatch.setattr(col, "get", get)
    assert _apply(svc, said) == n and _why(log) == [] and fetched and theirs not in fetched
    assert theirs in [d for d, _m in col.rows.values()]


def test_another_members_row_proves_nothing(store, graph, log):
    svc, col = store
    _put(col, "Kevin sells beetroot", "approved")
    _put(col, "User's workmate Kevin sells beetroot", "approved", user_id="member-b")
    assert _apply(svc, MATE_SAID) == 0 and _why(log) == ["relation_unproven"]


@pytest.mark.parametrize("rel,people", [("workmate", ONE), ("nephew", ONE), ("nephew", []), ("workmate", []), (None, ONE), (None, [])],
                         ids=["unlisted-filed", "listed-filed", "listed-nobody", "own-rows-only", "bare-no-relation-said-one-filed-no-conflict", "bare-no-relation-said-nobody-filed"])
@pytest.mark.parametrize("other,link,stops", [
    ("User's {} Kevin likes tea", ELSEWHERE, True), ("User went to Perth with user's {} Kevin", ELSEWHERE, True),
    ("User's {} Kevin likes tea", _pending("slug:kevin_moss"), True),
    ("User's {} Kevin likes tea", {}, False), ("User's {} Kevin likes tea", _pending("slug:kevin"), False),
])
def test_another_row_of_the_name_linked_to_a_different_person_stops_the_edit(store, graph, effects, log, rel, people, other, link, stops):
    """The row to edit is unlinked and the other one is no candidate: every row that names him is asked, in every branch."""
    svc, col = store
    said_row = SELLS.format(rel) if rel else "Kevin sells beetroot"
    other = other.format(rel) if rel else "Kevin likes tea"
    _seed_linked(svc, col, other, **link)
    _seed(svc, said_row)
    graph(people + [("p-2", "Corvin")])
    assert _apply(svc, KEV) == (0 if stops else 1) and (said_row in _approved(col)) is stops and other in _approved(col)
    assert _why(log) == (["linked_elsewhere"] if stops else [])


@pytest.mark.parametrize("other,link,n", [
    ("User's workmate Kevin likes tea", KEV_LINK, 1), ("Kevin likes tea", _pending("slug:kevin"), 1),                 # his own links
    ("Corvin likes tea", ELSEWHERE, 1),                                                                             # does not name him
    ("Quenda likes Kevin", QUENDA, 0), ("Quenda took Kevin to Perth", _pending("slug:quenda"), 0), ("Quenda's friends like Kevin a lot", QUENDA, None),
    ("User had lunch with Kevin", QUENDA, 0), ("User had lunch with Quenda and Kevin", QUENDA, 0),
])
def test_a_link_to_anybody_else_counts_wherever_the_name_stands(store, graph, log, other, link, n):
    """"Quenda likes Kevin" is about Quenda and stops the edit all the same: a known miss, never a wrong edit."""
    svc, col = store
    _seed_linked(svc, col, other, **link)
    _seed(svc, SELLS.format("workmate"))
    graph(ONE + [("p-2", "Corvin"), ("p-q", "Quenda")])
    assert _apply(svc, KEV) == (n or 0) and _why(log) == ([] if n else ["linked_elsewhere"] if n == 0 else ["two_relations"])


def _refuse(svc, monkeypatch, how):
    async def review(*_a, **_k):
        if how == "error":
            raise RuntimeError("Kevin sells beetroot")
    monkeypatch.setattr(svc, "review", review)


STOPS = {
    "no_row": ["Kevin likes tea"], "opener": [SELLS.format("old")], "relation_differs": [SELLS.format("uncle")],
    "value_unclear": ["Kevin sells beetroot and pumpkins"], "negated": ["Kevin never sells beetroot"], "other_phrase": ["Kevin grows beetroot"],
    "time_mismatch": ["Kevin used to sell beetroot"], "follower": ["Kevin sells beetroot seedlings"],
    "too_many": ["Kevin sells beetroot", "Kevin sells beetroot at the market", "Kevin: sells beetroot", "User's grandad Kevin sells beetroot"],
    "two_relations": [SELLS.format("grandad"), "User's workmate Kevin likes tea"], "two_people": ["Kevin sells beetroot", "Kevin Tandry is 41", "Kevin Moss is 40"],
    "unknown_person": [SELLS.format("grandad")], "relation_unproven": ["Kevin sells beetroot"], "person_on_file": ["Kevin sells beetroot"],
    "namesake": [SELLS.format("nephew")], "linked_elsewhere": [SELLS.format("grandad")], "graph_unreadable": [SELLS.format("grandad")], "scan_incomplete": [SELLS.format("grandad")],
    "unverified": [SELLS.format("grandad")], "unidentified": [SELLS.format("grandad")],
    "not_own_words": [SELLS.format("grandad")], "opted_out": [SELLS.format("grandad")], "refused": [SELLS.format("grandad")], "error": [SELLS.format("grandad")],
}


def test_every_code_has_a_case():
    assert set(STOPS) == vc.STRICT_STOPS


@pytest.mark.parametrize("why", sorted(STOPS))
def test_every_stop_says_why_once_and_nothing_else(monkeypatch, store, graph, effects, caplog, why):
    import logging

    import user_prefs

    caplog.set_level(logging.DEBUG)
    svc, col = store
    _seed(svc, *STOPS[why])
    caplog.clear()
    said = "correction: my grandad Kevin sells pumpkins, not beetroot" if why in ("relation_differs", "relation_unproven", "person_on_file") else KEV
    own = "" if why == "not_own_words" else said
    if why == "opted_out":
        async def out(_uid):
            return True
        monkeypatch.setattr(user_prefs, "is_memory_opted_out", out)
    if why == "scan_incomplete":
        _down("pending")(monkeypatch, svc, col)
    if why in ("refused", "error"):
        _refuse(svc, monkeypatch, why)
    if why == "linked_elsewhere":
        next(iter(col.rows.values()))[1].update(entity_type="person", entity_id="p-9")
    graph({"namesake": [("p-1", "Kevin"), ("p-2", "Kevin")], "graph_unreadable": None, "unknown_person": TWO, "relation_unproven": []}.get(why, ONE))
    who = "guest" if why == "unidentified" else UID
    assert asyncio.run(vc.apply(said, who, "s2", svc=svc, own=own, speaker_verified=False if why == "unverified" else None)) == 0
    assert _approved(col) == sorted(STOPS[why]) and _why(caplog) == [why] and effects == [] and not vc._REMEMBERED
    lines = [r.getMessage() for r in caplog.records if r.name == vc.logger.name]
    rows = {"too_many": 4, "two_relations": 1, "two_people": 1, "unknown_person": 1, "relation_unproven": 1, "person_on_file": 1, "namesake": 1, "linked_elsewhere": 1, "graph_unreadable": 1, "refused": 1}.get(why, 0)
    assert lines[-1] == f"VALUE_CORRECTION_STRICT_STOP user={who} rows={rows} why={why}"
    assert not [w for line in lines for w in ("kevin", "beetroot", "pumpkin", "grandad", "workmate") if w in line.lower()]


@pytest.mark.parametrize("said", ["Kevin sells pumpkins", "actually Margaret is 76, not 78", "is it pumpkins, not beetroot?"])
def test_control_a_turn_that_is_no_such_correction_logs_no_stop(store, log, said):
    svc, _col = store
    _seed(svc, "Kevin sells beetroot")
    assert _apply(svc, said) == 0 and _why(log) == []


# ── known limits: read by nothing, exactly as before ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row,said", [
    ("Rolf drives a turquoise ute", "actually Rolf's ute is purple, not turquoise"),      # with no preamble this is main's own shape, left as it is
    (ACC, "Lumessa is learning the oboe"),                                              # the old value is never said
    ("User's aunt Lumessa plays the accordion", T2),                                    # the row words the fact with another verb
    ("User's niece Quenda has a silver tractor", "actually Quenda has a red tractor, not a silver one"),    # an adjective
    ("User's aunt Lumessa is learning the accordion", "actually Lumessa is learning the double bass, not the accordion"),    # one word for two
    ("Lumessa studied the accordion", "actually I mixed that up, Lumessa was studying the oboe, not accordion"),     # -ied is not folded to -ying
    ("Lumessa was studying the accordion", "actually I mixed that up, Lumessa studied the oboe, not accordion"),
    ("User's grandad sells beetroot", KEV), ("Kevin is the user's grandad and sells beetroot", KEV), ("Kevin, the user's grandad, sells beetroot", KEV),
    ("User has a grandad named Kevin who sells beetroot", KEV), ("User's retired workmate Kevin sells beetroot", KEV),
])
def test_known_limits_change_nothing(store, row, said):
    svc, col = store
    _seed(svc, row)
    assert _apply(svc, said) == 0 and _approved(col) == [row]
