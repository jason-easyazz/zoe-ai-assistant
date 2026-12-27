"""A correction also reaches a row that opens on a relation no list holds ("User's grandad Kevin sells beetroot"), and changes nothing else (#3166).

``correction_open_relation.apply`` runs ``value_correction.apply`` as it is and adds the rows that cannot match there. THE PROOF comes first:
over 1,410 generated stores every row ``value_correction`` can match ends exactly as it alone leaves it, and each extra edit is one the
table of the new rows allows. The rest is that table: what stops the edit of such a row, each with a case where it is edited.
The store, the people table, the writers and the packet builder are the real ones over a fake collection. Invented names and values.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from pathlib import Path

import aiosqlite
import pytest

import correction_open_relation as cor
import forget_topic
import memory_service
import own_words
import person_extractor
import value_correction as vc
from test_correction_verb_phrase import _approved, _packet, _pending, _seed, _seed_linked, effects, store  # noqa: F401  (fixtures)
from test_memory_implicit_supersede import UID, _flag, _svc

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def graph(monkeypatch):
    """The member's people table (empty until a test calls it with ``[(id, name[, member[, deleted[, relationship]]])]``): real SQLite, opened per
    lookup as the service borrows a pooled connection. ``None``: no connection to be had. "no table": the read itself fails."""
    now = {"people": []}
    monkeypatch.setattr(memory_service, "_OWNER_BACKFILL_DONE", True)       # start-up has given every older row its owner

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


def _apply(svc, text):
    return asyncio.run(cor.apply(text, UID, "s2", svc=svc, own=own_words.analyze(text).masked))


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
    caplog.set_level(logging.INFO)
    return caplog


@pytest.mark.parametrize("rel", UNLISTED)
def test_shape_a_the_only_row_has_a_relation_word_no_list_holds(store, graph, log, rel):
    svc, col = store
    graph(ONE)
    _seed(svc, SELLS.format(rel))
    assert _apply(svc, KEV) == 1 and _approved(col) == [SELLS.format(rel).replace("beetroot", "pumpkins")]
    assert "beetroot" not in _packet(svc) and _why(log) == []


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
    assert _apply(svc, KEV) == 0 and _approved(col) == [row] and _why(log) == []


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


@pytest.mark.parametrize("other", [
    "User's workmate Kevin lives in Perth", "User's uncle Kevin lives in Perth", "Kevin is the user's workmate", "Kevin is the user's favourite teacher",
    "User's retired workmate Kevin lives in Perth", "User went to Perth with user's workmate Kevin",
])
@pytest.mark.parametrize("rel", ["grandad", "landlord"])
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


# ── a capital letter is no evidence of a person, and an unsaid relation is no evidence of the same one (review of b5989a8e1) ─────

SHOP, SHOP_SAID = "User's shop Amazon sells beetroot", "correction: Amazon sells pumpkins, not beetroot"
MATE_SAID = "correction: my workmate Kevin sells pumpkins, not beetroot"
GRANDAD_SAID, NEPHEW_SAID = MATE_SAID.replace("workmate", "grandad"), MATE_SAID.replace("workmate", "nephew")
TWO = [("p-kev", "Kevin"), ("p-2", "Kevin Moss")]


def _on_file(role, name="Kevin"):
    return [("p-kev", name, UID, 0, role)]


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


MARKET = SELLS.format("grandad")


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


# ── one evidence read, one decision: every stop holds in every branch (review of 0e2de683c) ─────────────────────────────────────

KEV_LINK = {"entity_type": "person", "entity_id": "p-kev"}
ELSEWHERE = {"entity_type": "person", "entity_id": "p-2"}
QUENDA = {"entity_type": "person", "entity_id": "p-q"}
FLOOR = forget_topic._FLOOR_STATUSES        # every status of a row that is not forgotten: one list, the forget's
PAST = "2026-01-01T00:00:00Z"


BRANCHES = {        # rows, correction, people on file: each a way to the one edit
    "own-rows": ([MARKET], KEV, []), "filed": ([MARKET], KEV, ONE), "said-own-rows": ([MARKET], GRANDAD_SAID, []), "said-filed": ([MARKET], GRANDAD_SAID, _on_file("grandad")),
}


def _put(col, text, status, **meta):
    """A row straight into the store, whatever its writer would have done with it."""
    base = {"user_id": UID, "wing": UID, "memory_type": "fact", "added_at": "2026-12-01T00:00:00Z"}
    col.rows[f"put-{len(col.rows)}"] = (text, {**base, "status": status, **meta})


# ── THE PROOF: value_correction's decision, untouched, over every generated store ────────────────────────────────────────────────

SAID = {"none": KEV, "my nephew": NEPHEW_SAID, "my workmate": MATE_SAID}
FILE = {"nobody": [], "Kevin": ONE, "Kevin/nephew": _on_file("nephew"), "Kevin/friend": _on_file("friend"), "Kevin Moss": [("p-kev", "Kevin Moss")], "two": TWO}
LINKS = {"unlinked": {}, "pending kevin": _pending("slug:kevin"), "pending kevin_moss": _pending("slug:kevin_moss"), "p-kev": KEV_LINK, "p-9": {"entity_type": "person", "entity_id": "p-9"}}
OTHER = {"": None, "kevin moss row": "kevin moss sells tea", "Kevin Moss row": "Kevin Moss sells tea", "plain row": "Kevin likes tea", "unknown verb": "Kevin repairs clocks"}
GRID_ROWS = ["Kevin sells beetroot", "Kevin: sells beetroot", SELLS.format("nephew"), "my uncle Kevin sells beetroot", MARKET]
INTRO = ["User's nephew is named Kevin", "Kevin is the user's nephew", "User has a nephew named Kevin", "User's nephew Kevin likes tea", "User's nephew Kevin Moss likes tea",
         "Kevin (user's nephew) is tall", "User's friends are Quenda and Kevin", "User has two nephews, Kevin and Abbot", "Kevin is 7", "User's sister Quenda is Kevin's mum"]


def _grid(rows):
    """One row in every setting (234 stores a row): ``(rows with their links, correction, people on file, may the grandad's row be edited)``."""
    for row, sk, fk, lk, ok in itertools.product(rows, SAID, FILE, LINKS, OTHER):
        if OTHER[ok] and lk not in ("unlinked", "p-kev"):
            continue
        mine = lk in ("unlinked", "pending kevin") or (lk == "p-kev" and fk == "Kevin")
        allowed = row == MARKET and sk == "none" and fk in ("nobody", "Kevin", "Kevin Moss") and mine and ok in ("", "plain row", "unknown verb")
        yield [(row, LINKS[lk])] + [(OTHER[ok], {})] * bool(OTHER[ok]), SAID[sk], FILE[fk], allowed


def _intros():
    """120 stores: a row that says who he is, beside the fact."""
    for (row, link), said, other, people in itertools.product(
            [(SELLS.format("nephew"), {}), ("Kevin: sells beetroot", _pending("slug:kevin")), ("Kevin sells beetroot", {})], (KEV, NEPHEW_SAID), INTRO, ([], _on_file("nephew"))):
        yield [(row, link), (other, {})], said, people, False


def _both():
    """120 stores with both rows of the one fact (the live class): the compact one is ``value_correction``'s, the grandad's is the new one."""
    for sk, fk, lk in itertools.product([*SAID, "my grandad"], FILE, LINKS):
        said = {**SAID, "my grandad": GRANDAD_SAID}[sk]
        mine = lk in ("unlinked", "pending kevin") or (lk == "p-kev" and fk == "Kevin")
        yield [("Kevin: sells beetroot", LINKS[lk]), (MARKET, {})], said, FILE[fk], sk in ("none", "my grandad") and fk in ("nobody", "Kevin", "Kevin Moss") and mine


STORES = {**{f"grid-{i}": (lambda row=row: _grid([row])) for i, row in enumerate(GRID_ROWS)}, "intro": _intros, "both": _both}


def _compare(monkeypatch, graph, stores, entry):
    """``(stores, stores where value_correction edits, extra edits, what is wrong)``: ``value_correction.apply`` alone against ``entry``."""
    seen, theirs, extra, wrong = 0, 0, 0, []
    for rows, said, people, allowed in stores:
        graph(people)
        after = []
        for run in (vc.apply, entry):
            _flag(monkeypatch, True)
            svc, col = _svc(monkeypatch)
            monkeypatch.setattr(vc, "_REMEMBERED", {})
            for text, link in rows:
                _put(col, text, "approved", **link)
            done = asyncio.run(run(said, UID, "s2", svc=svc, own=said))
            after.append((done, sorted((d, m["status"]) for d, m in col.rows.values() if "grandad Kevin" not in d), _approved(col), len(vc._REMEMBERED.get(UID, ()))))
        alone, both = after
        more = both[0] - alone[0]
        seen, theirs, extra = seen + 1, theirs + bool(alone[0]), extra + more
        new_row = MARKET.replace("beetroot", "pumpkins")
        if alone[1] != both[1] or (alone[0] and alone[3] != both[3]):                                  # every other row, its words and its status
            wrong.append(("a row of value_correction's", rows, said, people))
        if more != int(allowed) or (new_row in both[2]) is not allowed or new_row in alone[2]:
            wrong.append(("the table of the new rows", rows, said, people, more))
        if not more and alone != both:
            wrong.append(("no extra edit and yet a difference", rows, said, people))
    return seen, theirs, extra, wrong


@pytest.mark.parametrize("part,want", [("grid-0", (234, 100)), ("grid-1", (234, 100)), ("grid-2", (234, 100)), ("grid-3", (234, 50)), ("grid-4", (234, 0)), ("intro", (120, 120)),
                                       ("both", (120, 28))])
def test_every_row_value_correction_can_match_ends_as_it_alone_leaves_it(monkeypatch, graph, part, want):
    seen, theirs, extra, wrong = _compare(monkeypatch, graph, STORES[part](), cor.apply)
    print(f"{part}: {seen} stores, value_correction edits in {theirs}, {extra} extra edits, {len(wrong)} differences")
    assert wrong == [] and (seen, theirs) == want
    assert extra == {"grid-4": 15, "both": 14}.get(part, 0)


def test_control_a_gate_on_value_corrections_own_rows_is_seen(monkeypatch, graph):
    """The proof can fail: an entry that stops the whole turn on the new rows' evidence (what this pull request did before) differs."""
    async def regated(said, user_id, session_id, *, svc, own):
        plan = await cor._plan(svc, said, user_id, None, own)
        ev = await cor._name_evidence(svc, user_id, plan.corr)
        if any(cor._longer_name(r.text, "Kevin", False) for r in ev.approved):
            return 0
        return await cor.apply(said, user_id, session_id, svc=svc, own=own)
    wrong = _compare(monkeypatch, graph, STORES["grid-0"](), regated)[3]
    assert len(wrong) > 20 and {w[0] for w in wrong} >= {"a row of value_correction's"}


def _fill(status):
    def go(_mp, _svc, col):
        for i in range(cor.SCAN_LIMIT):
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
    "full-page": (_fill, None), "unreadable": (_down, None),           # no row could be read: no candidate, so no line
}
TROUBLES = {f"{st}-{k}": (make(st), why) for k, (make, why) in BY_STATUS.items() for st in FLOOR}
TROUBLES |= {
    "expired-linked-elsewhere": (_rows("Kevin likes tea", expires_at=PAST, **ELSEWHERE)("approved"), "linked_elsewhere"),
    "expired-of-another": (_rows("Quenda's uncle Kevin likes tea", expires_at=PAST)("approved"), "two_relations"),
    "older-rows-without-an-owner": (_no_backfill, None),
}


def _branch(monkeypatch, store, graph, branch):
    svc, col = store
    rows, said, people = BRANCHES[branch]
    monkeypatch.setattr(cor, "SCAN_LIMIT", 6)
    for text in rows:
        _put(col, text, "approved")
    graph(people + [("p-2", "Corvin")])
    return svc, col, sorted(rows), said, 1


@pytest.mark.parametrize("trouble", sorted(TROUBLES))
@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_every_stop_holds_in_every_branch(monkeypatch, store, graph, effects, log, branch, trouble):
    svc, col, rows, said, _n = _branch(monkeypatch, store, graph, branch)
    make, why = TROUBLES[trouble]
    make(monkeypatch, svc, col)
    before = dict(col.rows)
    assert _apply(svc, said) == 0 and col.rows == before
    assert _why(log) == ([why] if why else []) and effects == [] and not vc._REMEMBERED


@pytest.mark.parametrize("calm", ["nothing", "one-row-short-of-a-page", *[f"{st}-{k}-link" for st in FLOOR for k in ("own", "no")]])
@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_control_every_branch_edits_when_nothing_stops_it(monkeypatch, store, graph, log, branch, calm):
    svc, col, rows, said, n = _branch(monkeypatch, store, graph, branch)
    if calm.endswith("-link"):
        _put(col, "Kevin likes tea", calm.split("-")[0], **(_pending("slug:kevin") if "-own-" in calm else {}))
    if calm == "one-row-short-of-a-page":
        for i in range(cor.SCAN_LIMIT - 1):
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
    decide = cor._decision

    def decided(*a):
        seen.append("decide")
        try:
            return decide(*a)
        finally:
            seen.append("decided")
    monkeypatch.setattr(cor, "_decision", decided)
    assert _apply(svc, said) == n
    assert seen[:len(FLOOR) + 3] == [f"list_own_by_status_strict:{st}" for st in FLOOR] + ["people", "decide", "decided"]


@pytest.mark.parametrize("status", FLOOR)
def test_a_full_page_is_never_gone_through(monkeypatch, store, log, status):
    """The page limit is looked at first: past it no row's words are read, by the evidence or the decision."""
    svc, col = store
    monkeypatch.setattr(cor, "SCAN_LIMIT", 6)
    for i in range(6):
        _put(col, f"Quenda likes tea number {i}", status)
    _put(col, MARKET, "approved")
    read = []
    for fn in ("_pending_for", "_row_test", "_stop_kin"):
        real = getattr(cor, fn)
        monkeypatch.setattr(cor, fn, lambda *a, _real=real, _fn=fn, **k: (read.append(_fn), _real(*a, **k))[1])
    assert _apply(svc, KEV) == 0 and _why(log) == [] and read == []
    del col.rows["put-0"], col.rows["put-1"]                      # the control: below the limit they are read
    assert _apply(svc, KEV) == 1 and read


def test_going_through_a_big_store_never_holds_the_event_loop(monkeypatch, store, log):
    """Post-turn work shares the loop with the voice path. Every status one row short of its page, every row naming him; timed as
    ``test_forget_false_done`` times a forget, with its bound."""
    import threading
    import time

    svc, col = store
    for st in FLOOR:
        for i in range(cor.SCAN_LIMIT - 1):
            _put(col, f"User's grandad Kevin likes tea number {i} " + "and talks about the weather with everyone he meets " * 6, st)
    col.rows.pop("put-0")
    _put(col, MARKET, "approved")

    async def in_a_thread(fn, *args):          # as the real ``MemoryService._run_sync``: the store is read off the loop
        return await asyncio.to_thread(fn, *args)
    monkeypatch.setattr(svc, "_run_sync", in_a_thread)
    where: list = []
    for fn in ("_sort_rows", "_decision", "_row_test", "_stop_kin", "_link_stop"):
        real = getattr(cor, fn)
        monkeypatch.setattr(cor, fn, lambda *a, _real=real, **k: (where.append(threading.get_ident()), _real(*a, **k))[1])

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
        done = await cor.apply(KEV, UID, "s2", svc=svc, own=KEV)
        took = time.perf_counter() - began
        stop = True
        await probe
        return done, max(gaps), took, threading.get_ident()
    done, lag, took, loop_thread = asyncio.run(go())
    print(f"loop lag {lag * 1000:.0f} ms, correction {took * 1000:.0f} ms, {len(where)} calls")
    assert done == 1 and _why(log) == [] and len(where) > 4 * (cor.SCAN_LIMIT - 2)
    assert loop_thread not in where
    assert lag < 0.3, lag


@pytest.mark.parametrize("branch", sorted(BRANCHES))
def test_the_statuses_are_the_forgets_own_list(monkeypatch, store, graph, log, branch):
    """A status added to the floor is read here the same day: there is no second list to forget."""
    svc, col, _rows_, said, _n = _branch(monkeypatch, store, graph, branch)
    monkeypatch.setattr(forget_topic, "_FLOOR_STATUSES", FLOOR + ("invented",))
    _put(col, "Quenda's uncle Kevin likes tea", "invented")
    assert _apply(svc, said) == 0 and _why(log) == ["two_relations"]


# ── what may count FOR an edit, each with its nearest input that must not (the table in the pull request) ───────────────────────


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


@pytest.mark.parametrize("a,b,same", [
    ("best friend", "friend", False), ("friend", "best friend", False), ("best friend", "Best  Friend", True), ("ex-wife", "Ex wife", True),
    ("old friend", "best friend", False), ("friend of a boss", "boss", False), ("?", "?", False), ("", "", False)])
def test_the_one_comparison_of_relations(a, b, same):
    assert cor._same_relation(a, b) is same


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
    assert _why(log) == []


@pytest.mark.parametrize("rest,value,noun", [
    # the one test of a value's end, for both of its callers
    ("", True, True), (".", True, True), (" !", True, True), ("; it is", True, True), (" - fresh", True, True), ("—fresh", True, True), (" at the farm", True, True),
    (", near", True, True), (", and goats", True, False), (" because", True, False), (" of hers", True, False),
    ("/x", False, False), ("&x", False, False), ("+x", False, False), ("2", False, False), ("_x", False, False), ("-x", False, False), ("'s", False, False),
    (" and x", False, False), (" x", False, False), (" 2", False, False), ("é", False, False), (" at-home", False, False),
    (".5", False, False), (",500", False, False), (":30", False, False), (" - 10", False, False), ("–10", False, False)])
def test_where_a_value_ends(rest, value, noun):
    assert (cor._ends(rest), cor._ends(rest, noun=True)) == (value, noun)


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


def test_no_known_relation_is_in_the_deny_set():
    from memory_gate import _EVT_REL

    known = [w for w in "sister brother mum mom mother dad father wife husband partner son daughter boyfriend girlfriend nan nana grandma aunt uncle cousin nephew niece "
             "friend boss colleague neighbour mate".split() if re.fullmatch(rf"{vc._REL}|{_EVT_REL}|colleague|neighbour|mate", w)]
    assert len(known) > 20 and not {*known, *UNLISTED} & cor.NOT_A_RELATION


@pytest.mark.parametrize("was,edited", [("superseded", True), ("approved", False)])                  # two ages that both stand: two people
def test_an_age_that_was_corrected_is_not_a_second_person(store, log, was, edited):
    svc, col = store
    for text, status in ((MARKET, "approved"), ("Kevin is 41", "approved"), ("Kevin is 40", was)):
        _put(col, text, status)
    assert _apply(svc, KEV) == int(edited) and (MARKET in _approved(col)) is not edited and _why(log) == ([] if edited else ["two_people"])


def test_control_a_superseded_age_counted_as_a_person_would_stop_the_edit(monkeypatch, store, log):
    svc, col = store
    for text, status in ((MARKET, "approved"), ("Kevin is 41", "approved"), ("Kevin is 40", "superseded")):
        _put(col, text, status)
    real = cor._decision
    monkeypatch.setattr(cor, "_decision", lambda corr, ev: real(corr, ev._replace(approved=ev.approved + ev.others)))
    assert _apply(svc, KEV) == 0 and MARKET in _approved(col) and _why(log) == ["two_people"]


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
    ours, theirs_too = [], vc.apply

    async def after(*a, **k):
        ours.extend(fetched)            # all that was read to decide about the new row
        return await theirs_too(*a, **k)
    monkeypatch.setattr(vc, "apply", after)
    assert _apply(svc, said) == n and _why(log) == [] and ours and theirs not in ours
    assert theirs in [d for d, _m in col.rows.values()]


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


# ── the live shapes ──────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rel", UNLISTED)
def test_shape_b_a_compact_row_beside_a_relation_worded_row(store, graph, effects, rel):
    """The compact row is ``value_correction``'s edit, the other one the new path's; an earlier turn in flight is noted for both."""
    svc, col = store
    graph(ONE)
    _seed(svc, LEARNS.format(rel), "Kevin: learning the banjo")
    assert _apply(svc, KEV2) == 2 and effects == ["remember", "note", "note"]
    assert _approved(col) == sorted([LEARNS.format(rel).replace("banjo", "bassoon"), "Kevin: learning the bassoon"])
    assert "banjo" not in _packet(svc)


def test_live_shape_both_rows_of_the_one_fact_are_edited(store, people_db, log):
    svc, col = store
    _taught(svc, col, people_db)
    assert _apply(svc, KEV) == 2 and _why(log) == []
    assert _approved(col) == ["Kevin: sells pumpkins at the weekend market", MARKET.replace("beetroot", "pumpkins")]
    assert "beetroot" not in _packet(svc)


def test_known_limit_a_correction_that_says_grandad_reaches_only_the_grandads_row(store, people_db, log):
    """``value_correction`` does not read "my grandad Kevin ...", so its compact row is as it always was: the old value stays there."""
    svc, col = store
    _taught(svc, col, people_db)
    assert _apply(svc, GRANDAD_SAID) == 1 and _why(log) == []
    assert _approved(col) == ["Kevin: sells beetroot at the weekend market", MARKET.replace("beetroot", "pumpkins")]


def test_the_compact_row_alone_does_not_prove_the_relation(store, people_db, log):
    svc, col = store
    asyncio.run(people_db(TAUGHT, "preference", "sells beetroot at the weekend market"))
    before = _approved(col)
    assert _apply(svc, GRANDAD_SAID) == 0 and _approved(col) == before and _why(log) == []


def test_a_stop_of_the_new_row_leaves_value_corrections_edit_alone(store, log):
    """Said in the pull request: the grandad's row then still holds the old value. The turn did change a row, so no line says it did not."""
    svc, col = store
    _seed(svc, "Kevin: sells beetroot", MARKET, "User's uncle Kevin likes tea")
    assert _apply(svc, KEV) == 1 and MARKET in _approved(col) and "Kevin: sells pumpkins" in _approved(col)
    assert _why(log) == []


@pytest.mark.parametrize("opens,edited", [("Kevin", False), ("Kevin:", False), ("User's nephew Kevin", False), ("My uncle Kevin", False), ("User's grandad Kevin", True)])
def test_a_row_both_leave_alone_is_not_taken_without_an_unlisted_relation(store, log, opens, edited):
    """"... beetroot - fresh": the row test here allows it, ``value_correction`` does not. Only the slot keeps such a row out."""
    svc, col = store
    row = f"{opens} sells beetroot - fresh"
    _put(col, row, "approved")
    assert _apply(svc, KEV) == int(edited) and _approved(col) == [row.replace("beetroot", "pumpkins") if edited else row] and _why(log) == []


def test_an_earlier_turn_still_in_flight_stores_the_new_value_in_such_a_row(monkeypatch, store):
    import correction_apply
    import memory_extractor

    async def recent(*_a, **_k):
        return [TAUGHT]
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(correction_apply, "_PENDING", {})
    svc, _col = store
    _seed(svc, MARKET)
    assert _apply(svc, KEV) == 1
    fixed = asyncio.run(cor.correct_fact(UID, "s2", MARKET, TAUGHT, svc=svc))
    assert fixed is not None and fixed.fact == MARKET.replace("beetroot", "pumpkins")
    assert asyncio.run(cor.correct_fact(UID, "s2", "User's grandad Quenda sells beetroot", TAUGHT, svc=svc)) is None      # control: nobody else's


# ── a fact of an earlier turn that lands after the correction: judged as a stored row would be (review of 73680bfd) ─────────────

LATE = "User's {} Kevin sells beetroot"
GOATS = "User's {} Kevin sells beetroot to the school"
COMPACT = "Kevin: sells beetroot at the weekend market"


@pytest.fixture
def late(monkeypatch, store, graph):
    """``late(rows, said)`` corrects the stored rows, a taught turn still in flight; the result asks what its digest would store for a fact."""
    import correction_apply
    import memory_extractor

    async def recent(*_a, **_k):
        return [TAUGHT]
    monkeypatch.setattr(memory_extractor, "_load_recent_user_messages", recent)
    monkeypatch.setattr(correction_apply, "_PENDING", {})
    svc, col = store

    def go(rows, said=KEV, people=()):
        graph(list(people))
        for text in rows:
            _put(col, text, "approved")
        assert _apply(svc, said) >= 1

        def stored(fact):
            fixed = asyncio.run(cor.correct_fact(UID, "s2", fact, TAUGHT, svc=svc))
            return fixed.fact if fixed else fact
        return stored
    return go


@pytest.mark.parametrize("fact,why", [
    (LATE.format("grandad"), None), (MARKET, None), ("Kevin sells beetroot", None), (COMPACT, None),            # his: the relation of the edited row, or none said
    (LATE.format("workmate"), "two_relations"), (LATE.format("uncle"), "two_relations"), (LATE.format("ex-grandad"), "two_relations"),
    (GOATS.format("grandad"), "too_many"),                                                                 # another fact of his: one-fact wording
    ("User's grandad Kevin likes tea", ""), ("User's workmate Quenda sells beetroot", ""), ("User's grandad Kevin Moss sells beetroot", ""),      # not about this
])
def test_a_late_fact_is_corrected_only_when_the_same_row_would_be(late, log, fact, why):
    stored = late([MARKET])
    assert stored(fact) == (fact.replace("beetroot", "pumpkins") if why is None else fact)
    assert _why(log) == ([why] if why else [])


def test_a_fourth_row_of_the_fact_is_left_as_said(late, log):
    """More than ``MAX_ROWS`` rows, as for stored ones."""
    stored = late([MARKET, LATE.format("grandad"), LATE.format("grandad") + "."])
    assert stored(MARKET) == MARKET and _why(log) == ["too_many"]


@pytest.mark.parametrize("people,why", [([("p-1", "Kevina"), ("p-2", "Kevinson")], "two_people"), ([("p-1", "Kevina")], None)])
def test_a_late_fact_is_judged_with_the_people_on_file(late, log, people, why):
    """Two names on file that "Kevin" may be short for: one row alone is corrected, a second one may be the other person's."""
    fact = LATE.format("grandad")
    assert late([MARKET], people=people)(fact) == (fact if why else fact.replace("beetroot", "pumpkins")) and _why(log) == ([why] if why else [])


def test_a_correction_value_correction_does_not_read_leaves_a_late_compact_fact_as_it_leaves_the_row(late, log):
    stored = late([MARKET], GRANDAD_SAID)
    assert stored(COMPACT) == COMPACT and stored(LATE.format("workmate")) == LATE.format("workmate") and stored(MARKET) == MARKET.replace("beetroot", "pumpkins")


def test_a_late_fact_value_correction_can_match_is_its_own_notes_when_it_edited_a_row(late, log):
    """Its note is as on main (an uncle's late fact is rewritten there: written up for #3168); a fact only this path reaches is judged here."""
    stored = late([MARKET, COMPACT])
    assert stored(COMPACT) == COMPACT.replace("beetroot", "pumpkins") and _why(log) == []
    assert stored(LATE.format("workmate")) == LATE.format("workmate") and _why(log) == ["two_relations"]


def test_control_a_note_that_does_not_ask_the_decision_rewrites_the_workmates_fact(monkeypatch, late):
    monkeypatch.setattr(cor._LateNote, "__call__", lambda note, fact: cor._row_test(fact, note.corr()))
    assert late([MARKET])(LATE.format("workmate")) == LATE.format("workmate").replace("beetroot", "pumpkins")


def _the_note():
    import correction_apply

    return [e.fix for entries in correction_apply._PENDING.values() for e in entries][-1]


def _reachable(obj, seen=None) -> list:
    """Every object a callback keeps alive: fields, closure cells, defaults and bound attributes, all the way down."""
    import types

    seen = {} if seen is None else seen
    if id(obj) in seen or isinstance(obj, (types.ModuleType, type)):
        return []
    seen[id(obj)] = obj
    if isinstance(obj, types.FunctionType):
        inner = [c.cell_contents for c in obj.__closure__ or ()] + list(obj.__defaults__ or ()) + list((obj.__kwdefaults__ or {}).values())
    elif isinstance(obj, dict):
        inner = [*obj, *obj.values()]
    elif isinstance(obj, (list, tuple, set, frozenset)):
        inner = list(obj)
    else:
        inner = list(getattr(obj, "__dict__", {}).values())
    return [obj] + [x for o in inner for x in _reachable(o, seen)]


def test_the_note_keeps_scalars_only(late):
    """No row, nobody on file, no evidence, and not the name or the values either: they are looked up when it is asked."""
    late([MARKET, COMPACT], people=[("p-kev", "Kevin", UID, 0, "grandad"), ("p-q", "Quenda")])
    note = _the_note()
    assert isinstance(note, cor._LateNote) and note.kin == "grandad"
    held = [x for x in _reachable(note) if x is not note]
    assert all(isinstance(x, (str, int, float, bool)) or x is None or x is note.snap for x in held), held
    assert not [x for x in held if isinstance(x, str) and re.search("kevin|quenda|beetroot|pumpkins|market|p-kev", x, re.IGNORECASE)]


def test_control_a_closure_over_the_rows_is_seen():
    rows = [MARKET]
    assert MARKET in _reachable(lambda fact: rows and fact)


def _reads(monkeypatch, svc) -> list:
    """Every read of the store or of the people file from here on."""
    import people_graph

    seen: list = []

    def spy(owner, name):
        real = getattr(owner, name)

        async def call(*a, **k):
            seen.append(name)
            return await real(*a, **k)
        monkeypatch.setattr(owner, name, call)
    for name in [a for a in dir(svc) if a.startswith(("list_", "search")) and asyncio.iscoroutinefunction(getattr(svc, a))]:
        spy(svc, name)
    spy(people_graph, "people_on_file")
    return seen


def _erase_member(svc):
    """The real member erase, over what it needs of this fake store."""
    from test_correction_verb_phrase import _Audit

    svc._audit_collection = lambda: _Audit()
    col = svc._collection()
    col.delete = lambda ids: [col.rows.pop(i, None) for i in ids]
    asyncio.run(svc.delete_user(UID, actor="test", reason="synthetic erase"))


def _forget_entity(_svc):
    vc.forget_matching(UID, re.compile(r"\bkevin\b", re.IGNORECASE))            # memory_forget_cascade


def _forget_topic(_svc):
    vc.forget_matching(UID, lambda text: "beetroot" in text.lower())            # forget_topic


def _forget_that(_svc):
    vc.forget_turns(UID, [vc.turn_id_of(UID, KEV)])                             # intent_router


def _erase_rows(_svc):
    vc.forget_in_texts(UID, [MARKET])                                           # the physical row erase


FORGETS = [_erase_member, _forget_entity, _forget_topic, _forget_that, _erase_rows]


@pytest.mark.parametrize("forget", [None, *FORGETS], ids=lambda f: f.__name__ if f else "nothing")
def test_after_any_forget_the_note_does_nothing_and_reads_nothing(monkeypatch, store, late, forget):
    svc, _col = store
    stored = late([MARKET])
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")
    note = _the_note()
    if forget:
        forget(svc)
        assert note.corr() is None                                              # inert, wherever it is still held
    seen, fact = _reads(monkeypatch, svc), LATE.format("grandad")
    assert stored(fact) == (fact if forget else fact.replace("beetroot", "pumpkins"))
    assert bool(seen) is not bool(forget)                                       # nothing forgotten: it reads, once, and rewrites
    assert bool(vc._live(UID)) is not bool(forget)                              # the name and the values it would need are gone too


@pytest.mark.parametrize("who,runs", [(UID, False), ("somebody-else", True)])
def test_the_forget_check_comes_first_even_when_the_correction_is_still_remembered(monkeypatch, store, late, who, runs):
    """A forget of another name clears nothing of this correction: the check alone stops the note, before it reads (over-forget is safe)."""
    svc, _col = store
    stored = late([MARKET])
    vc.forget_matching(who, re.compile(r"\bquenda\b", re.IGNORECASE))
    seen = _reads(monkeypatch, svc)
    assert vc._live(UID) and (stored(MARKET) == MARKET) is not runs and bool(seen) is runs


def test_a_forget_while_the_note_is_reading_stops_it(monkeypatch, store, late):
    stored, real = late([MARKET]), cor._name_evidence

    async def read(*a):
        ev = await real(*a)
        vc.forget_user(UID)
        return ev
    monkeypatch.setattr(cor, "_name_evidence", read)
    assert stored(MARKET) == MARKET


def test_control_without_the_forget_check_and_the_lookup_the_erase_is_not_seen(monkeypatch, late):
    held = vc.read(KEV, KEV)
    monkeypatch.setattr(cor._LateNote, "corr", lambda _note: held)
    stored = late([MARKET])
    vc.forget_user(UID)
    assert stored(MARKET) == MARKET.replace("beetroot", "pumpkins")


def test_the_edited_row_corrected_again_still_judges_a_late_fact(store, late):
    """The row says onions by now: a row of its relation stands in, and the value is followed to where it stands."""
    svc, col = store
    stored = late([MARKET])
    assert _apply(svc, "correction: Kevin sells onions, not pumpkins") == 1
    assert stored(LATE.format("grandad")) == LATE.format("grandad").replace("beetroot", "onions")
    assert stored("Kevin sells beetroot") == "Kevin sells onions" and stored(LATE.format("workmate")) == LATE.format("workmate")


def test_a_row_stored_since_the_correction_counts(store, late, log):
    """Read live: a workmate Kevin who came up after the correction stops it."""
    _svc_, col = store
    stored = late([MARKET])
    _put(col, "User's workmate Kevin likes tea", "approved")
    assert stored(MARKET) == MARKET and _why(log) == ["two_relations"]


@pytest.mark.parametrize("relation,value", [("grandad", "pumpkins"), ("workmate", "beetroot")])
def test_the_real_digest_asks_the_note(monkeypatch, store, late, relation, value):
    """``run_turn_digest`` of the taught turn, landing after the correction, over the store the service hands out."""
    import memory_digest
    from test_memory_implicit_supersede import _patch_llm

    _svc_, col = store
    late([MARKET])
    _patch_llm(monkeypatch, [{"type": "relationship", "fact": LATE.format(relation)}])
    asyncio.run(memory_digest.run_turn_digest(UID, TAUGHT, session_id="s2"))
    rows = _approved(col)
    assert MARKET not in rows and bool([r for r in rows if "beetroot" in r]) is (value == "beetroot"), rows


def test_a_store_that_cannot_be_read_leaves_the_fact_as_said(monkeypatch, store, late):
    svc, col = store
    stored = late([MARKET])
    _down("pending")(monkeypatch, svc, col)
    assert stored(MARKET) == MARKET


@pytest.mark.parametrize("fact,dropped", [(LATE.format("uncle"), False), (LATE.format("workmate"), False), ("Kevin sells beetroot", True)])
def test_an_earlier_sessions_fact_about_another_kevin_is_not_dropped(late, fact, dropped):
    """The idle pass drops what a remembered correction made stale: the correction is remembered with the relation of the row it edited."""
    late([MARKET])
    assert vc.superseded_by_correction(UID, fact) is dropped


# ── the evidence, row by row ─────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("said,row,want", [
    (GRANDAD_SAID, "grandad", 1), (MATE_SAID.replace("workmate", "mother-in-law"), "mother-in-law", 1), (MATE_SAID, "grandad", 0),
    (MATE_SAID.replace("workmate", "uncle"), "grandad", 0), (MATE_SAID.replace("workmate", "old"), "grandad", 0),
    (MATE_SAID.replace("workmate", "retired workmate"), "workmate", 0),
])
def test_the_relation_word_said_in_the_correction(store, graph, log, said, row, want):
    svc, col = store
    graph(ONE)
    _seed(svc, SELLS.format(row))
    assert _apply(svc, said) == (1 if want == 1 else 0)
    assert ("pumpkins" in _approved(col)[0]) is (want == 1) and _why(log) == []


@pytest.mark.parametrize("row,said,people,why", [
    (SHOP, SHOP_SAID, [("p-a", "Amazon"), ("p-b", "Amazon")], "unknown_person"), (SHOP, SHOP_SAID, None, "graph_unreadable"), (SHOP, SHOP_SAID, "no table", "graph_unreadable"),
    (SELLS.format("workmate"), KEV, TWO, "unknown_person"), (SELLS.format("workmate"), KEV, _on_file("grandad"), "relation_unproven"),
    (SELLS.format("workmate"), KEV, _on_file("former workmate"), "relation_unproven"), (SELLS.format("ex-wife"), KEV, _on_file("wife"), "relation_unproven"),
    (SELLS.format("mother-in-law"), KEV, _on_file("mother"), "relation_unproven"), (SELLS.format("workmate"), MATE_SAID, _on_file("boss of a workmate"), "relation_unproven"),
    (SELLS.format("workmate"), KEV, ONE, None), (SELLS.format("workmate"), KEV, [("p-kev", "Kevin Moss")], None), (SELLS.format("workmate"), MATE_SAID, ONE, None),
    (SELLS.format("workmate"), KEV, _on_file("Workmate"), None), (SELLS.format("workmate"), KEV, _on_file(""), None), (SELLS.format("mother-in-law"), KEV, _on_file("mother in law"), None),
    (SELLS.format("ex-wife"), KEV, _on_file("Ex-Wife"), None), (SHOP, SHOP_SAID, [], None), (SHOP, SHOP_SAID, ONE, None),
    (SHOP, SHOP_SAID, [("p-a", "Amazon", "member-b")], None), (SHOP, SHOP_SAID, [("p-a", "Amazon", UID, 1)], None), (SELLS.format("workmate"), MATE_SAID, [], None),
])
def test_who_is_on_file(store, graph, effects, log, row, said, people, why):
    svc, col = store
    _seed(svc, row)
    graph(people)
    assert _apply(svc, said) == (0 if why else 1) and _approved(col) == [row if why else row.replace("beetroot", "pumpkins")]
    assert _why(log) == ([why] if why else []) and effects == ([] if why else ["remember", "note"]) and bool(vc._REMEMBERED) is not bool(why)




@pytest.mark.parametrize("rows,said,new,why", [        # ``new``: how many grandad's rows are edited; ``value_correction``'s own edits come on top
    ([MARKET, "User's supplier Kevin likes tea"], KEV, 0, "two_relations"), ([MARKET, "Quenda's uncle Kevin lives in Perth"], KEV, 0, "two_relations"),
    ([MARKET, "User met her boss Kevin"], KEV, 0, "two_relations"), ([MARKET, "User's sister knows Kevin"], KEV, 0, "two_relations"),
    ([MARKET, "User's old Kevin likes tea"], KEV, 0, "two_relations"), ([MARKET, "User's very old workmate Kevin lives in Perth"], KEV, 0, "two_relations"),
    ([MARKET, "User's dear old grandad Kevin lives in Perth"], KEV, 0, "two_relations"), ([MARKET, "Kevin, the user's dear old grandad, likes tea"], KEV, 0, "two_relations"),
    ([MARKET, "Kevin, my workmate, likes tea"], KEV, 0, "two_relations"), ([MARKET, "Kevin went to Perth with user's workmate Kevin"], KEV, 0, "two_relations"),
    ([MARKET, "Kevin, the user's grandad, likes tea"], KEV, 1, None), ([MARKET, "User's Grandad Kevin likes tea"], KEV, 1, None),
    ([MARKET, "Quenda likes Kevin", "User had lunch with Quenda and Kevin"], KEV, 1, None), ([MARKET, "User's grandad Kevin sells beetroot seeds"], KEV, 1, None),
    # a row value_correction edits: it does, whatever is decided here
    ([MARKET, "User's uncle Kevin sells beetroot"], KEV, 0, "two_relations"), ([MARKET, "Kevin sells beetroot to the school"], KEV, 0, "too_many"),
    ([MARKET, "Kevin sells beetroot"], KEV, 1, None), ([MARKET, "Kevin: sells beetroot at the weekend market."], KEV, 1, None),
    # one fact, at most three rows
    ([MARKET, GOATS.format("grandad")], KEV, 0, "too_many"), ([MARKET, "Kevin sells beetroot", "Kevin: sells beetroot"], KEV, 1, None),
    ([MARKET, "Kevin sells beetroot", "Kevin: sells beetroot", "Kevin sells beetroot at the weekend market"], KEV, 0, "too_many"),
])
def test_the_members_own_rows(store, log, rows, said, new, why):
    svc, col = store
    _seed(svc, *rows)
    alone = [t for t in rows if (vc.rewrite(t, vc.read(said, said)) or t) != t]
    assert _apply(svc, said) == new + len(alone) and _why(log) == ([why] if why and not alone else [])
    assert sum("pumpkins" in d and "grandad" in d for d in _approved(col)) == new and (MARKET in _approved(col)) is (not new)
    assert not [t for t in alone if t in _approved(col)]


@pytest.mark.parametrize("other,stops", [
    # who he is, and nothing else: read as exactly that relation
    ("User's grandad is named Kevin", False), ("User's grandad is called Kevin.", False), ("User's grandad's name is Kevin", False), ("Kevin is the user's grandad", False),
    ("Kevin is user's grandad.", False), ("The user's Grandad is named Kevin", False), ("User has a grandad named Kevin", False),
    ("User's workmate is named Kevin", True), ("User's uncle is called Kevin", True), ("User's uncle's name is Kevin", True), ("Kevin is the user's uncle", True),
    ("User's best grandad is named Kevin", True), ("User's old is named Kevin", True),
    # another person's, or a longer name
    ("Kevin is the user's grandad's boss", True), ("User's grandad's boss is named Kevin", True), ("Kevin is the user's grandad’s boss", True),
    ("User's grandad is named Kevin Moss", True), ("User's grandad is named Kevin and sells tea", True),
])
def test_a_row_that_says_who_he_is(store, log, other, stops):
    svc, col = store
    _seed(svc, MARKET, other)
    assert _apply(svc, KEV) == int(not stops) and other.rstrip(".") in [d.rstrip(".") for d in _approved(col)]
    assert _why(log) == (["two_relations"] if stops else [])


@pytest.mark.parametrize("row,name,want", [
    ("User's grandad is named Kevin", "Kevin", {"grandad"}), ("User's best friend's name is Kevin", "Kevin", {"best friend"}), ("User's best friend is called Kevin", "Kevin", {"best friend"}),
    ("Kevin is the user's grandad", "Kevin", {"grandad"}), ("Kevin is the user's grandad's boss", "Kevin", {"?"}), ("Kevin is the user's best friend", "Kevin", {"best friend"}),
    ("Kevin likes tea", "Kevin", set()), ("User's old is named Kevin", "Kevin", {"?"}),
    # after the name: the whole phrase, or unreadable; never its first word
    ("Kevin is the user's ex wife's brother", "Kevin", {"?"}), ("Kevin is the user's ex wife", "Kevin", {"ex wife"}), ("Kevin is the user's ex-wife's brother", "Kevin", {"?"}),
    ("Kevin is the user's ex wife’s brother", "Kevin", {"?"}), ("Kevin, my ex wife's brother, likes tea", "Kevin", {"?"}), ("Kevin (the user's ex boss) likes tea", "Kevin", {"ex boss"}),
    ("Kevin is the user's ex and boss", "Kevin", {"?"}), ("Kevin is the user's friend of an uncle", "Kevin", {"?"}), ("Kevin is the user's ex/boss", "Kevin", {"?"}),
    ("Kevin is the user's parents' friend", "Kevin", {"?"}), ("Kevin is the user's grandad who sells Quenda's tea", "Kevin", {"grandad"}),
    ("Kevin is the user's grandad from Perth", "Kevin", {"grandad"}), ("Kevin is the user's nephew", "Kevin", {"nephew"}),
    # is named / is called / name is: everything between "user's" and the verb
    ("User's ex wife is named Kevin", "Kevin", {"ex wife"}), ("User's ex wife is called Kevin", "Kevin", {"ex wife"}), ("User's ex wife's name is Kevin", "Kevin", {"ex wife"}),
    ("User's ex wife's brother is named Kevin", "Kevin", {"?"}), ("User's ex wife's brother is called Kevin", "Kevin", {"?"}), ("User's ex wife's brother's name is Kevin", "Kevin", {"?"}),
    # before the name: everything between the last possessive and it
    ("User's ex wife Kevin likes tea", "Kevin", {"ex wife"}), ("User's ex wife's brother Kevin likes tea", "Kevin", {"?"}),
])
def test_the_relation_a_row_gives(row, name, want):
    assert cor._stop_kin(row, name) == want


@pytest.mark.parametrize("other,stops", [
    ("Kevin is the user's ex wife's brother", True), ("Kevin, my ex wife's brother, likes tea", True), ("Kevin is the user's ex and boss", True),
    ("User's ex wife is named Kevin", True), ("User's ex wife's brother is named Kevin", True), ("User's ex wife's brother is called Kevin", True),
    ("User's ex wife's name is Kevin", True), ("User's ex wife's brother's name is Kevin", True), ("User's ex wife's brother Kevin likes tea", True),
    ("Kevin is the user's ex", False), ("Kevin is the user's ex who lives in Perth", False), ("User's ex is named Kevin", False), ("User's ex is called Kevin", False),
    ("User's ex's name is Kevin", False), ("User's ex Kevin likes tea", False),
])
def test_a_longer_relation_is_never_read_as_its_first_word(store, log, other, stops):
    """The review's case: "ex wife's brother" was read as "ex", so the ex's row was corrected for somebody else."""
    svc, col = store
    row = SELLS.format("ex")
    _put(col, row, "approved")
    _put(col, other, "approved")
    assert _apply(svc, KEV) == int(not stops) and (row in _approved(col)) is stops and _why(log) == (["two_relations"] if stops else [])


@pytest.mark.parametrize("other,edits", [("Kevin is the user's nephew", 1), ("Kevin is the user's nephew's boss", 0)])
def test_the_relation_on_a_row_of_its_own_beside_a_listed_ones(store, log, other, edits):
    """"nephew" is read as nephew; the edit is asked about the grandad, because a nephew's row is ``value_correction``'s."""
    assert cor._same_relation("nephew", next(iter(cor._stop_kin(other, "Kevin")))) is bool(edits)
    svc, col = store
    _put(col, MARKET, "approved")
    _put(col, other.replace("nephew", "grandad"), "approved")
    assert _apply(svc, KEV) == edits and _why(log) == ([] if edits else ["two_relations"])


def test_control_the_first_word_alone_edits_the_exs_row(monkeypatch, store):
    monkeypatch.setattr(cor, "_phrase", lambda words: words.lower().replace("'s", "").split()[:1])
    svc, col = store
    _put(col, SELLS.format("ex"), "approved")
    _put(col, "Kevin is the user's ex wife's brother", "approved")
    assert _apply(svc, KEV) == 1


@pytest.mark.parametrize("people", [[], ONE, [("p-kev", "Kevin Moss")]], ids=["nobody", "kevin", "moss"])
@pytest.mark.parametrize("other,stops", [(t, True) for t in LONGER] + [(t, False) for t in NOT_LONGER])
def test_a_longer_name_is_a_second_person(store, graph, effects, log, people, other, stops):
    """On its own: with nobody on file, and whoever is on file. "Kevin sells pumpkins" may be the slip about the other one."""
    svc, col = store
    _seed(svc, MARKET, other)
    graph(people)
    assert _apply(svc, KEV) == (0 if stops else 1) and other in _approved(col)
    assert (MARKET in _approved(col)) is stops and _why(log) == (["two_people"] if stops else [])


@pytest.mark.parametrize("status", FLOOR)
def test_a_longer_name_stops_whatever_the_status_of_its_row(store, log, status):
    svc, col = store
    _put(col, MARKET, "approved")
    _put(col, "kevin moss likes tea", status)
    assert _apply(svc, KEV) == 0 and MARKET in _approved(col) and _why(log) == ["two_people"]


@pytest.mark.parametrize("name,why", [("Kevin", None), ("Kevin Moss", "person_on_file")])
def test_a_row_linked_to_a_longer_name_on_file(store, graph, log, name, why):
    svc, col = store
    _seed_linked(svc, col, MARKET, **KEV_LINK)
    graph([("p-kev", name)])
    assert _apply(svc, KEV) == (0 if why else 1) and _why(log) == ([why] if why else [])


@pytest.mark.parametrize("people", [ONE, []], ids=["filed", "nobody"])
@pytest.mark.parametrize("other,link,stops", [
    ("User's grandad Kevin likes tea", ELSEWHERE, True), ("User went to Perth with user's grandad Kevin", ELSEWHERE, True),
    ("User's grandad Kevin likes tea", _pending("slug:kevin_moss"), True), ("Likes tea", _pending("slug:kevin_moss"), True),
    ("User's grandad Kevin likes tea", {}, False), ("User's grandad Kevin likes tea", _pending("slug:kevin"), False),
])
def test_another_row_of_the_name_linked_to_a_different_person_stops_the_edit(store, graph, effects, log, people, other, link, stops):
    svc, col = store
    _seed_linked(svc, col, other, **link)
    _seed(svc, MARKET)
    graph(people + [("p-2", "Corvin")])
    assert _apply(svc, KEV) == (0 if stops else 1) and (MARKET in _approved(col)) is stops and other in _approved(col)
    assert _why(log) == (["linked_elsewhere"] if stops else [])


@pytest.mark.parametrize("status,meta", [(st, {}) for st in FLOOR if st != "approved"] + [("approved", {"expires_at": PAST})])
def test_only_a_live_approved_row_is_edited(store, log, status, meta):
    svc, col = store
    _put(col, MARKET, status, **meta)
    assert _apply(svc, KEV) == 0 and _why(log) == []
    _put(col, SELLS.format("grandad").replace(" at the weekend market", ""), "approved")                    # control
    assert _apply(svc, KEV) == 1


def test_the_people_file_never_turns_a_miss_into_an_edit():
    """As a property of the pure decision: whatever is edited with somebody on file (and rows linked to them) is edited, the same rows to the same
    words, when nobody is on file and nothing is linked. And with one person of exactly the name, nothing else known, it IS edited."""
    from types import SimpleNamespace

    def decide(corr, texts, link, people):
        rows = tuple(SimpleNamespace(id=str(i), text=t, metadata={"status": "approved", **link}) for i, t in enumerate(texts))
        hits, why = cor._decision(corr, cor._Evidence(rows, (), people, True))
        return None if why or not hits else [new for _r, new in hits]
    texts = [MARKET, SELLS.format("workmate"), "User's shop Kevin sells beetroot"]
    seconds = [None, "Kevin likes tea", "User's nephew Kevin likes tea", "User's workmate Kevin likes tea", "Kevin: sells beetroot", "Kevin Moss likes tea", "kevin moss likes tea"]
    files = [{"p-kev": (n, r)} for n in ("Kevin", "Kevin Moss") for r in ("", "grandad", "workmate", "friend")] + [{"p-kev": ("Kevin", ""), "p-2": ("Kevin", "")}]
    edits = misses = 0
    for text, second, said, people, link in itertools.product(texts, seconds, (KEV, GRANDAD_SAID, MATE_SAID), files, [{}, _pending("slug:kevin"), _pending("slug:kevin_moss"), KEV_LINK, ELSEWHERE]):
        corr, rows = vc.read(said, said) or cor._read_open(said), [t for t in (text, second) if t]
        alone, filed = decide(corr, rows, {}, {}), decide(corr, rows, link, people)
        assert filed is None or filed == alone, (rows, said, people, link)
        edits, misses = edits + (filed is not None), misses + (filed is None and alone is not None)
        if people == {"p-kev": ("Kevin", "")} and link in ({}, KEV_LINK):
            assert filed == alone, (rows, said, link)
    assert edits > 100 and misses > 100


ALPACAS = "User's workmate Abbot looks after eight alpacas"


@pytest.mark.parametrize("tail,edited", [("", True), (" - fresh ones", True), (", at the farm", True), ("/goats", False), ("&goats", False), ("+goats", False), ("_x", False), ("-goats", False), (" and goats", False)])
def test_the_end_of_a_counted_noun(store, log, tail, edited):
    svc, col = store
    _seed(svc, ALPACAS + tail)
    assert _apply(svc, "actually I mixed that up, Abbot looks after six alpacas, not eight") == int(edited) and _why(log) == []


@pytest.mark.parametrize("kind", sorted(CLOSED_CLASS))
def test_no_closed_class_word_is_a_relation(kind):
    """Each category, for both readers: the slot of a row or a correction, and what may count against an edit."""
    assert set(CLOSED_CLASS) == set(cor.NOT_A_RELATION_BY_CLASS)
    for word in {*CLOSED_CLASS[kind].split(), *cor.NOT_A_RELATION_BY_CLASS[kind]}:
        row = f"User's {word} Kevin sells beetroot"
        assert word in cor.NOT_A_RELATION and cor._open_kin(word) is None and cor._slot(row, "Kevin") is None, word
        own, theirs = word in ("my", "our"), word in ("your", "his", "her", "their", "its")                         # a possessive of its own
        assert cor._stop_kin(row, "Kevin") == (set() if own else {cor._UNREAD}), word                                # nothing left to read: it stops
        left = "grandad" if own else cor._UNREAD if theirs else f"{word} grandad"
        assert cor._stop_kin(f"User's {word} grandad Kevin likes tea", "Kevin") == {left}, word                     # control: a relation is left
        assert cor._read_open(f"correction: my {word} Kevin sells pumpkins, not beetroot") is None, word
    assert cor._read_open(MATE_SAID).kin == "workmate" and cor._slot(MARKET, "Kevin") == "grandad"                    # control


@pytest.mark.parametrize("word,edited", [*[(w, False) for w in ("will", "can", "could", "under", "through", "hers", "because", "please", "won't", "tomorrow")],
                                         *[(w, True) for w in ("grandad", "workmate", "landlord", "ex")]])
def test_a_closed_class_word_never_opens_a_row(store, log, word, edited):
    svc, col = store
    _seed(svc, f"User's {word} Kevin sells beetroot")
    assert _apply(svc, KEV) == int(edited) and _why(log) == []


@pytest.mark.parametrize("own,want", [
    (MATE_SAID, True), ("Good morning. " + MATE_SAID, True), ("", False), (None, False), ("correction: " + own_words.MASK, False),
    (MATE_SAID + " " + own_words.MASK, False), ("is it my workmate Kevin sells pumpkins, not beetroot?", False), ("correction: Quenda said my workmate Kevin sells pumpkins, not beetroot", False),
    ("my workmate Kevin sells pumpkins, not beetroot", False),
])
def test_a_correction_that_says_an_unlisted_relation_is_read_from_the_members_own_words(own, want):
    corr = cor._read_open(own)
    assert (corr is not None) is want and vc.read(own or "", own) is None
    assert not want or (corr.subject.lower(), corr.kin, corr.new, corr.old, corr.strict) == ("kevin", "workmate", "pumpkins", "beetroot", True)


@pytest.mark.parametrize("row,slot", [(MARKET, "grandad"), (SELLS.format("workmate"), "workmate"), (SELLS.format("nephew"), None), (SELLS.format("best friend"), None),
                                      ("my uncle Kevin sells beetroot", None), ("Kevin sells beetroot", None), ("Kevin: sells beetroot", None)])
def test_a_row_value_correction_can_open_is_never_a_candidate(row, slot):
    assert cor._slot(row, "Kevin") == slot


# ── the code of a candidate that is left alone, and silence for every other turn ─────────────────────────────────────────────

def _refuse(svc, monkeypatch, how):
    async def review(*_a, **_k):
        if how == "error":
            raise RuntimeError("Kevin sells beetroot")
    monkeypatch.setattr(svc, "review", review)


STOPS = {        # the rows, and how many candidates the line counts
    "too_many": ([MARKET, GOATS.format("grandad")], 2),
    "two_relations": ([MARKET, "User's workmate Kevin likes tea"], 1), "two_people": ([MARKET, "Kevin Moss likes tea"], 1), "unknown_person": ([MARKET], 1),
    "relation_unproven": ([MARKET], 1), "person_on_file": ([MARKET], 1), "linked_elsewhere": ([MARKET], 1), "graph_unreadable": ([MARKET], 1),
    "refused": ([MARKET], 1), "error": ([MARKET], 1),
}


def test_every_code_has_a_case():
    assert set(STOPS) == cor.STOPS


@pytest.mark.parametrize("why", sorted(STOPS))
def test_every_stop_says_why_once_and_nothing_else(monkeypatch, store, graph, effects, caplog, why):
    caplog.set_level(logging.DEBUG)
    svc, col = store
    rows, counted = STOPS[why]
    _seed(svc, *rows)
    caplog.clear()
    if why in ("refused", "error"):
        _refuse(svc, monkeypatch, why)
    if why in ("linked_elsewhere", "person_on_file"):
        next(iter(col.rows.values()))[1].update(entity_type="person", entity_id="p-kev" if why == "person_on_file" else "p-9")
    graph({"graph_unreadable": None, "unknown_person": TWO, "relation_unproven": _on_file("nephew"), "person_on_file": [("p-kev", "Kevin Moss")]}.get(why, ONE))
    assert _apply(svc, KEV) == 0
    assert _approved(col) == sorted(rows) and _why(caplog) == [why] and effects == [] and not vc._REMEMBERED
    lines = [r.getMessage() for r in caplog.records if r.name in (cor.logger.name, vc.logger.name)]
    assert lines[-1] == f"VALUE_CORRECTION_STRICT_STOP user={UID} rows={counted} why={why}"
    assert not [w for line in lines for w in ("kevin", "beetroot", "pumpkin", "grandad", "workmate") if w in line.lower()]


NEPHEW = "User's nephew Kevin sells beetroot"
UNCLE = "User's uncle Kevin likes tea"


@pytest.mark.parametrize("rows,kw", [
    ([f"Kevin sells beetroot at the {w}" for w in ("market", "farm", "school", "shop")], {}), (["Kevin likes tea"], {}), ([SELLS.format("old")], {}),
    (["Kevin never sells beetroot"], {}), (["Kevin sells beetroot seedlings"], {}), ([MARKET], {"speaker_verified": False}), ([MARKET], {"own": ""}),
])
def test_with_no_candidate_a_turn_that_changes_nothing_is_silent(store, graph, log, rows, kw):
    svc, col = store
    _seed(svc, *rows)
    graph(ONE)
    assert asyncio.run(cor.apply(KEV, UID, "s2", svc=svc, **{"own": KEV, **kw})) == 0
    assert _approved(col) == sorted(rows) and _why(log) == []


@pytest.mark.parametrize("trouble", ["nothing", "unreadable", "the store refuses"])
def test_a_stop_of_value_corrections_own_gets_no_second_line(monkeypatch, store, graph, log, trouble):
    """A row it matches and no candidate: its own line if it logs one, and nothing from here, also when the evidence could not be read."""
    svc, col = store
    _seed(svc, NEPHEW)
    graph(ONE if trouble == "the store refuses" else TWO)
    if trouble == "unreadable":
        _down("pending")(monkeypatch, svc, col)
    if trouble == "the store refuses":
        _refuse(svc, monkeypatch, "refused")
    assert _apply(svc, KEV) == 0 and _approved(col) == [NEPHEW]
    assert _why(log) == ([] if trouble == "the store refuses" else ["namesake"])


@pytest.mark.parametrize("candidate,refuses,done,why", [
    (True, False, 1, []),                       # value_correction changed its row
    (True, True, 0, ["two_relations"]),         # it changed nothing, its store refusing: the candidate's code
    (False, True, 0, []), (False, False, 1, []),
])
def test_a_code_needs_a_candidate_and_a_turn_that_changed_nothing(monkeypatch, store, graph, log, candidate, refuses, done, why):
    svc, _col = store
    _seed(svc, "Kevin: sells beetroot", UNCLE, *([MARKET] if candidate else []))
    graph(ONE)
    if refuses:
        _refuse(svc, monkeypatch, "refused")
    assert _apply(svc, KEV) == done and _why(log) == why


@pytest.mark.parametrize("how", ["refused", "error"])
@pytest.mark.parametrize("both", [False, True])
def test_a_refused_edit_here_is_logged_only_when_nothing_else_changed(monkeypatch, store, graph, log, how, both):
    svc, col = store
    _seed(svc, MARKET, *(["Kevin: sells beetroot"] if both else []))
    graph(ONE)
    real, grandads = svc.review, {i for i, r in col.rows.items() if r[0] == MARKET}

    async def review(row_id, **kw):
        if row_id not in grandads:
            return await real(row_id, **kw)
        if how == "error":
            raise RuntimeError("down")
    monkeypatch.setattr(svc, "review", review)
    assert grandads and _apply(svc, KEV) == int(both) and MARKET in _approved(col) and _why(log) == ([] if both else [how])


def test_a_failure_here_costs_value_correction_nothing(monkeypatch, store, log):
    svc, col = store
    _seed(svc, "Kevin: sells beetroot", MARKET)

    def broken(*_a, **_k):
        raise RuntimeError("Kevin sells beetroot")
    monkeypatch.setattr(cor, "_decision", broken)
    assert _apply(svc, KEV) == 1 and _approved(col) == sorted(["Kevin: sells pumpkins", MARKET]) and "beetroot" not in log.text


@pytest.mark.parametrize("said", ["Kevin sells pumpkins", "actually Margaret is 76, not 78", "is it pumpkins, not beetroot?"])
def test_control_a_turn_that_is_no_such_correction_reads_nothing_and_logs_no_stop(monkeypatch, store, log, said):
    svc, _col = store
    _seed(svc, MARKET)
    monkeypatch.setattr(cor, "_name_evidence", None)
    assert _apply(svc, said) == 0 and _why(log) == [] and "failed" not in log.text


def test_the_post_turn_pass_corrects_such_a_row(monkeypatch, store):
    """Through the caller: ``memory_extractor.extract_and_ingest`` goes by this door."""
    import memory_extractor

    svc, col = store
    _seed(svc, MARKET)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: svc)
    asyncio.run(memory_extractor.extract_and_ingest(KEV, user_id=UID, session_id="s2"))
    assert MARKET.replace("beetroot", "pumpkins") in _approved(col) and MARKET not in _approved(col)


# ── structure ────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _defs():
    import ast

    return {f.name: f for f in ast.parse(Path(cor.__file__).read_text(encoding="utf-8")).body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_no_row_is_gone_through_on_the_loop():
    """The coroutine that gathers the evidence holds no loop, no comprehension and no matcher: all of that is ``_sort_rows``, handed to a worker
    thread, and so is the decision."""
    import ast

    defs = _defs()
    ev = defs["_name_evidence"]
    assert not [n for n in ast.walk(ev) if isinstance(n, (ast.For, ast.AsyncFor, ast.While, ast.comprehension))] and "_subject_re" not in ast.dump(ev)
    threaded = {a.args[0].id for f in (ev, defs["_plan"], defs["correct_fact"]) for a in ast.walk(f)
                if isinstance(a, ast.Call) and getattr(a.func, "attr", "") == "to_thread" and isinstance(a.args[0], ast.Name)}
    assert threaded == {"_sort_rows", "_decision", "_late_decision"}
    direct = {name for name, f in defs.items() for n in ast.walk(f) if isinstance(n, ast.Call) and getattr(n.func, "id", "") in threaded}
    assert direct <= {"_late_decision"}             # itself in a thread


def test_nothing_that_decides_can_read():
    """The decision and all it calls in the module are plain functions of the evidence: no await, no store, no database."""
    import ast

    defs, todo, seen = _defs(), ["_decision"], set()
    while todo:
        fn = todo.pop()
        if fn in seen:
            continue
        seen.add(fn)
        assert isinstance(defs[fn], ast.FunctionDef), fn
        names = {n.id for n in ast.walk(defs[fn]) if isinstance(n, ast.Name)} | {a.arg for a in ast.walk(defs[fn]) if isinstance(a, ast.arg)}
        assert not names & {"svc", "db", "user_id", "get_memory_service", "get_db_ctx"}, fn
        todo += [n for n in names if n in defs]
    assert {"_stop_kin", "_link_stop", "_row_test", "_slot", "_longer_name"} <= seen
    reads = ast.dump(defs["_name_evidence"])
    assert "_floor_rows" in reads and "list_" not in reads and "list_" not in ast.dump(defs["_plan"]) + ast.dump(defs["apply"])


# ── known limits ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row", [
    "User's grandad sells beetroot", "Kevin is the user's grandad and sells beetroot", "Kevin, the user's grandad, sells beetroot",
    "User has a grandad named Kevin who sells beetroot", "User's retired workmate Kevin sells beetroot", "User's grandad Kevin sells beetroot nowadays",
])
def test_known_limits_change_nothing(store, row):
    svc, col = store
    _seed(svc, row)
    assert _apply(svc, KEV) == 0 and _approved(col) == [row]
