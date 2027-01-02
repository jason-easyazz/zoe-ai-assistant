"""A forget that asks no role never touches, hides or records over a note a grown-up added (owner: "ownership and grown-up locks still hold").

``memory_forget_entity`` recorded the name (tombstone + permanent ledger) before any row was looked at: the store then refused to archive the
curated row, but the ledger hid it and kept the curator from adding it again. Now every such forget decides first
(``memory_space.any_locked`` / ``name_locked``), and one locked row refuses the whole forget with nothing written.

Real executor, real ``MemoryService`` over an in-memory collection, real curation route (``memory_curation.add``), real ledger with its
in-memory backend. Only the panel's session and PIN are faked. Every refusal is paired with the same forget going through: the child's own
uncurated note, and an adult. Invented people and facts only.
"""
from __future__ import annotations

import pytest

import forget_topic
import intent_router
import memories_voice as mv
import memory_space
import memory_tombstones
import panel_review_cards as prc
import provenance_answers as pa
from test_memory_curation import ADULT, KID, PARENT, curate, env, ledger, rows_of, run  # noqa: F401  (env, ledger: fixtures)
from test_value_correction_forget import forget_env  # noqa: F401  (a fixture: the forget's other stores, in memory)

pytestmark = pytest.mark.ci_safe

PANEL = "panel-kitchen"
CURATED = "User's coach is Marlo Vale"
OWN = "I like jazz."


@pytest.fixture
def home(env, ledger, forget_env, monkeypatch):  # noqa: F811
    """The household: ``home.card(member, item)`` -> tap(action) on that member's own card, PIN fresh; ``home.rotated`` / ``home.pushed``."""
    import forget_session
    import voice_cards
    import voice_session
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import memories_card

    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "1")
    who = {"id": None}
    rotated: list = []

    async def push(_frame):
        return 1

    async def fresh(_panel, only_user=None):
        return who["id"]

    async def rotate(user_id, *_a, **_k):
        rotated.append(user_id)

    monkeypatch.setattr(voice_cards, "push", push)
    monkeypatch.setattr(voice_session, "active_member", lambda _p: who["id"])
    monkeypatch.setattr(memories_card, "_fresh_panel_member", fresh)
    monkeypatch.setattr(forget_session, "rotate", rotate)
    prc.reset()
    mv.reset()
    app = FastAPI()
    assert memories_card.register(app) is True
    app.dependency_overrides[memories_card._caller] = lambda: {"user_id": who["id"], "role": "child"}
    client = TestClient(app)

    def tap(member, kind, ref):
        who["id"] = member
        env.last_token = prc.mint(PANEL, member, "memories", {"it": {"type": kind, "ref": ref, "text": ""}})
        return again(env.last_token, kind)

    def again(token, kind="person"):
        return client.post("/api/panel/memories/act", headers={"X-Panel-Card": token},
                           json={"item": "it", "action": "forget_person" if kind == "person" else "forget", "choice": "yes"})

    env.tap, env.again, env.rotated, env.ledger = tap, again, rotated, ledger
    yield env
    prc.reset()
    mv.reset()


def _put(home, text, user=KID):
    run(home.svc.ingest(text, user_id=user, source="chat_regex", confidence=0.9, session_id="s0", captured_at="2026-10-06T02:00:00Z"))
    return next(r.id for r in rows_of(home, user) if r.text == text)


def _curated(home, text="Juno's coach is Marlo Vale", category="people"):
    assert curate(home, text, category).status_code == 200
    return next(r.id for r in rows_of(home, KID) if (r.metadata or {}).get("origin") == "curator")


def _snapshot(home) -> tuple:
    return ({k: (d, tuple(sorted((a, str(b)) for a, b in m.items()))) for k, (d, m) in home.col.rows.items()},
            run(home.ledger.active_hashes(KID, strict=True)), memory_tombstones.live_names(KID), list(home.erased), list(home.rotated))


def _still_whole(home, before) -> None:
    """Nothing was written: rows, ledger, tombstones, erases, session. Zoe still shows the note, and the grown-up can still add."""
    assert _snapshot(home) == before
    assert any("Marlo" in i.text for i in run(pa.gather(KID, svc=home.svc)).items)
    assert curate(home, "Juno's coach Marlo likes tea", "likes").status_code == 200


# -- the person button ----------------------------------------------------------------------------------------------------------

def test_a_child_cannot_forget_a_person_a_grown_ups_note_names(home):
    _curated(home)
    _put(home, "Marlo is funny.")                      # one locked row refuses the whole forget: their own row stays too
    before = _snapshot(home)
    out = home.tap(KID, "person", "Marlo")
    assert out.status_code == 409 and out.json()["detail"] == "curated"
    _still_whole(home, before)


def test_control_a_child_forgets_a_person_only_their_own_notes_name(home):
    _curated(home, "Juno's coach is Ms Vale")
    _put(home, "Marlo is funny.")
    out = home.tap(KID, "person", "Marlo")
    assert out.status_code == 200 and "forgotten" in out.json()["note"].lower(), out.text
    assert [r.text for r in rows_of(home, KID)] == ["User's coach is Ms Vale"]
    assert run(home.ledger.matches(KID, "Marlo", strict=True)) and home.rotated == [KID]


def test_control_an_adults_own_word_still_wins(home):
    rid = _put(home, "Marlo is my coach.", ADULT)
    doc, meta = home.col.rows[rid]
    home.col.rows[rid] = (doc, {**meta, "origin": memory_space.CURATED_ORIGIN})      # added for them, and theirs to change
    assert home.tap(ADULT, "person", "Marlo").status_code == 200
    assert not rows_of(home, ADULT) and run(home.ledger.matches(ADULT, "Marlo", strict=True))


def test_an_unreadable_role_locks(home, monkeypatch):
    import manner_block

    _curated(home)
    rid = _put(home, "Marlo is my coach.", ADULT)
    doc, meta = home.col.rows[rid]
    home.col.rows[rid] = (doc, {**meta, "origin": memory_space.CURATED_ORIGIN})

    async def down(*_a, **_k):
        raise RuntimeError("no role")

    monkeypatch.setattr(manner_block, "_account_is_adult", down)
    assert home.tap(ADULT, "person", "Marlo").status_code == 409
    assert len(rows_of(home, ADULT)) == 1 and not run(home.ledger.matches(ADULT, "Marlo", strict=True))


def test_rows_that_cannot_be_read_lock_for_a_child_and_not_for_an_adult(home, monkeypatch):
    async def down(**_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(home.svc, "list_curated_strict", down)
    assert run(memory_space.name_locked(KID, "Marlo", svc=home.svc)) == memory_space.UNREAD_REPLY, "never says a grown-up added it"
    assert run(memory_space.name_locked(ADULT, "Marlo", svc=home.svc)) == ""
    before = _snapshot(home)
    run(intent_router.execute_intent(intent_router.Intent("memory_forget_entity", {"name": "Marlo"}), KID))
    assert _snapshot(home) == before


def test_an_earlier_version_of_a_grown_ups_note_counts_and_a_removed_note_does_not(home):
    from test_memory_curation import H, as_

    url = f"/api/memories/curation/members/{KID}/rows"
    rid = _curated(home, "Juno's teacher is Ms Lee", "school")
    assert run(memory_space.name_locked(KID, "Lee", svc=home.svc))
    assert as_(home, PARENT, "admin").post(f"{url}/{rid}/forget", headers=H).status_code == 200
    assert run(memory_space.name_locked(KID, "Lee", svc=home.svc)) == "", "a note the grown-up removed holds nothing back"
    rid = _curated(home)
    assert as_(home, PARENT, "admin").post(f"{url}/{rid}/edit", json={"text": "Juno's coach is Ms Quince"}, headers=H).status_code == 200
    assert run(memory_space.name_locked(KID, "Marlo", svc=home.svc)), "the earlier wording is the grown-up's too"


# -- the same rule by voice and chat --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["forget everything about Marlo", "forget what I told you about Marlo's coaching"])
def test_a_childs_worded_forget_is_refused_whole(home, text):
    import forget_route

    _curated(home, "Juno's coach is Marlo, he does coaching", "people")
    _put(home, "Marlo is funny.")
    before = _snapshot(home)
    claim = forget_route.decide(text)
    out = run(forget_route.answer(text, KID, claim=claim))
    assert out.reply == memory_space.LOCKED_ABOUT_REPLY, out.reply
    rows, hashes, names, erased, _rotated = _snapshot(home)       # a topic forget starts a fresh brain session first: no memory in it
    assert (rows, hashes, names, erased) == before[:4]


def test_control_a_childs_worded_forget_of_their_own_note_goes_through(home):
    import forget_route

    _curated(home)
    _put(home, "The robotics club meets on Friday.")
    out = run(forget_route.answer("forget what I told you about the robotics club", KID))
    assert out.reply.startswith("Done"), out.reply
    assert [r.text for r in rows_of(home, KID)] == [CURATED]


def test_a_refused_named_note_forget_deletes_no_note(home, monkeypatch):
    deleted: list = []

    async def notes(_u, _g, *, shared):
        return [{"id": "n1", "user_id": KID, "title": "coach Marlo", "content": "", "deleted": 0}]

    async def delete(*a, **_k):
        deleted.append(a)
        return "deleted"

    monkeypatch.setattr(forget_topic, "_topic_notes", notes)
    monkeypatch.setattr(forget_topic, "_delete_note", delete)
    rid = _curated(home)
    assert run(forget_topic.execute(KID, "coach Marlo", note=True)) == memory_space.LOCKED_ABOUT_REPLY and not deleted
    home.col.rows.pop(rid)                                                         # control: no grown-up's note, the note goes
    run(forget_topic.execute(KID, "coach Marlo", note=True))
    assert len(deleted) == 1


# -- one row --------------------------------------------------------------------------------------------------------------------

def test_a_childs_own_curated_note_is_refused_by_card_and_by_voice(home):
    import memory_provenance as mp

    rid = _curated(home)
    before = _snapshot(home)
    out = home.tap(KID, "memory", rid)
    assert out.status_code == 409 and out.json()["detail"] == "curated"
    assert run(mv._forget_one(KID, rid, CURATED, svc=home.svc)) == mv.CURATED_REPLY
    assert run(mv.forget_fact(KID, "my coach is Marlo Vale", svc=home.svc)) == mv.CURATED_REPLY
    exp = mp.Explained(seq=0, row_id=rid, ts=0.0, text=CURATED)
    assert run(pa.forget_it(KID, exp, svc=home.svc)) == memory_space.LOCKED_REPLY
    _still_whole(home, before)


def test_control_a_childs_own_uncurated_note_is_forgotten(home):
    _curated(home)
    rid = _put(home, OWN)
    assert home.tap(KID, "memory", rid).status_code == 200
    assert [r.text for r in rows_of(home, KID)] == [CURATED]


def test_a_note_whose_twin_a_grown_up_added_is_refused_before_anything_goes(home, monkeypatch):
    """The twin was refused by the store only AFTER the note itself had been rejected: half done, and said as a failure."""
    import memory_provenance as mp

    locked, own = _curated(home), _put(home, OWN)
    twin = next(r for r in rows_of(home, KID) if r.id == locked)

    async def twins(_user, ref, **_k):
        return [twin] if ref.id == own else []

    monkeypatch.setattr(pa, "twins_of", twins)
    before = _snapshot(home)
    assert run(memory_space.forget_row(KID, own, svc=home.svc)) == "protected"
    assert run(pa.forget_it(KID, mp.Explained(seq=0, row_id=own, ts=0.0, text=OWN), svc=home.svc)) == memory_space.LOCKED_REPLY
    assert _snapshot(home) == before


def test_a_topic_forget_whose_history_reaches_a_grown_ups_note_is_refused(home, monkeypatch):
    locked, own = _curated(home), _put(home, "The robotics club meets on Friday.")
    linked = next(r for r in rows_of(home, KID) if r.id == locked)
    real, on = memory_space.chain_of, {"linked": True}

    async def chain(user_id, ref, **kw):
        return [linked] if on["linked"] and ref.id == own else await real(user_id, ref, **kw)

    monkeypatch.setattr(memory_space, "chain_of", chain)
    before = _snapshot(home)
    assert run(forget_topic.execute(KID, "the robotics club")) == memory_space.LOCKED_ABOUT_REPLY
    assert _snapshot(home) == before
    on["linked"] = False
    assert run(forget_topic.execute(KID, "the robotics club")).startswith("Done")      # control


# -- the check reads exactly what the act takes -------------------------------------------------------------------------------------------

@pytest.fixture
def notes(monkeypatch):
    """One Notes entry of the child's about the robotics club; the ids the forget really deleted."""
    deleted: list = []

    async def topic_notes(_u, _g, *, shared):
        return [{"id": "n1", "user_id": KID, "title": "robotics club", "content": "", "deleted": 0}]

    async def delete(_u, note, **_k):
        deleted.append(note["id"])
        return "deleted"

    monkeypatch.setattr(forget_topic, "_topic_notes", topic_notes)
    monkeypatch.setattr(forget_topic, "_delete_note", delete)
    return deleted


def _link(home, own, locked, how):
    """Tie the grown-up's note, which holds no word of the topic, to the child's own row in the store."""
    doc, meta = home.col.rows[own]
    ldoc, lmeta = home.col.rows[locked]
    if how == "twin":              # the same saved turn
        home.col.rows[own] = (doc, {**meta, "user_turn_id": "turn-1", "source_excerpt": doc})
        home.col.rows[locked] = (ldoc, {**lmeta, "user_turn_id": "turn-1", "source_excerpt": doc})
    else:                          # an earlier version the child's row replaced
        home.col.rows[own] = (doc, {**meta, "supersedes_id": locked})
        home.col.rows[locked] = (ldoc, {**lmeta, "status": "archived" if how == "archived" else "superseded", "superseded_by_id": own})


@pytest.mark.parametrize("how", ["twin", "history", "archived"])
def test_a_named_note_stays_when_only_a_twin_or_the_history_is_locked(home, notes, how):
    locked, own = _curated(home), _put(home, "The robotics club meets on Friday.")
    _link(home, own, locked, how)
    before = _snapshot(home)
    ask = intent_router.Intent("memory_forget_entity", {"topic": "the robotics club", "note": True})
    assert run(intent_router.execute_intent(ask, KID)) == memory_space.LOCKED_ABOUT_REPLY
    assert notes == [], "the note was deleted before the forget was refused"
    assert _snapshot(home)[:4] == before[:4]
    home.col.rows.pop(locked)      # control: nothing locked behind it, the same ask goes through
    assert run(intent_router.execute_intent(ask, KID)).startswith("Done") and notes == ["n1"]
    assert not rows_of(home, KID)


@pytest.mark.parametrize("how", ["twin", "history", "archived"])
def test_a_persons_thing_is_not_recorded_when_only_a_twin_or_the_history_is_locked(home, how):
    """"Marlo's savings" is forgotten as a topic too: its twins and history are looked at before the name is recorded."""
    locked, own = _curated(home, "Juno's teacher is Ms Lee", "school"), _put(home, "Marlo is saving up for a kayak")
    _link(home, own, locked, how)
    before = _snapshot(home)
    ask = intent_router.Intent("memory_forget_entity", {"name": "Marlo's savings"})
    assert run(intent_router.execute_intent(ask, KID)) == memory_space.LOCKED_ABOUT_REPLY
    assert _snapshot(home) == before
    home.col.rows.pop(locked)      # control
    run(intent_router.execute_intent(ask, KID))
    assert not rows_of(home, KID) and run(home.ledger.matches(KID, "Marlo's savings", strict=True))


def test_a_walk_that_could_not_finish_is_refused_when_a_locked_note_may_be_behind_it(home, notes, monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("history unreadable")

    monkeypatch.setattr(memory_space, "chain_of", broken)
    locked, own = _curated(home), _put(home, "The robotics club meets on Friday.")
    before = _snapshot(home)
    out = run(forget_topic.execute(KID, "the robotics club", note=True))
    assert "couldn't reach" in out and "grown-up" not in out and notes == [] and _snapshot(home) == before
    home.col.rows.pop(locked)      # control: no curated note at all: what was found still goes, as before
    run(forget_topic.execute(KID, "the robotics club", note=True))
    assert notes == ["n1"] and not rows_of(home, KID)


# -- the check never holds the event loop --------------------------------------------------------------------------------------------------

def test_the_names_are_matched_in_a_worker_thread_and_only_against_curated_rows(home, monkeypatch):
    import threading

    import memory_forgotten

    real, seen = memory_forgotten.ForgetName.takes, []

    def takes(self, text):
        seen.append((threading.get_ident(), text))
        return real(self, text)

    _curated(home)
    for i in range(5):
        _put(home, f"I have {i + 2} red kites.")
    monkeypatch.setattr(memory_forgotten.ForgetName, "takes", takes)
    loop_thread = threading.get_ident()                       # ``run`` drives the loop on this thread
    assert run(memory_space.name_locked(KID, "Marlo", svc=home.svc)) == memory_space.LOCKED_ABOUT_REPLY
    assert [t for _i, t in seen if t] == [CURATED], "the store narrows to what a curator added: nothing else is loaded or matched"
    assert loop_thread not in {i for i, _t in seen}, "the lock check matched on the event loop"
    seen.clear()
    _put(home, "Marlo is my friend.", ADULT)
    old = _put(home, "Marlo was my neighbour.", ADULT)
    home.col.rows[old] = (home.col.rows[old][0], {**home.col.rows[old][1], "status": "archived"})
    run(intent_router.execute_intent(intent_router.Intent("memory_forget_entity", {"name": "Marlo"}), ADULT))
    assert {"Marlo is my friend.", "Marlo was my neighbour."} <= {t for _i, t in seen}
    assert loop_thread not in {i for i, _t in seen}, "the sweep itself too, retired rows included"


def test_another_members_curated_rows_are_not_read(home):
    _curated(home)
    assert [r.text for r in run(home.svc.list_curated_strict(user_id=KID))] == [CURATED]
    assert run(home.svc.list_curated_strict(user_id=ADULT)) == []


# -- one test of "does this text name them" for the lock, the ledger and the sweep ----------------------------------------------------------

#: (the note's words, the forgotten name, does the ledger hide the note): the raw pattern misses every one
SPELLINGS = [
    ("Juno's coach is \uff2d\uff41\uff52\uff4c\uff4f Vale", "Marlo", True),          # full-width letters
    ("Juno's coach is STRAUSS Vale", "Strau\u00df", True),                              # case only a casefold sees
    ("Juno's coach is \uff2a\uff4f\uff53\u00e9 Vale", "Jose\u0301", True),              # an accent, full-width against decomposed
    ("Juno's coach is Jose\u0301 Vale", "Jos\u00e9", False),                           # the same accented name, written decomposed
    ("Juno's coach is Jos\u00e9 Vale", "Jose", False),                                  # the accent left out
]


@pytest.mark.parametrize("words, name, hidden", SPELLINGS)
@pytest.mark.parametrize("thing", ["", "'s boat"])
def test_a_note_only_the_normalised_name_matches_is_refused(home, words, name, hidden, thing):
    import memory_forgotten

    words, name = words.replace(" Vale", thing + " Vale"), name + thing
    locked = _curated(home, words)
    doc = home.col.rows[locked][0]
    assert not memory_forgotten.name_pattern(name).search(doc), "the raw pattern alone would do: this case proves nothing"
    before = _snapshot(home)
    ask = intent_router.Intent("memory_forget_entity", {"name": name})
    assert run(intent_router.execute_intent(ask, KID)) == memory_space.LOCKED_ABOUT_REPLY
    assert _snapshot(home) == before
    home.col.rows.pop(locked)      # control: the same words as their own note, not a grown-up's
    _put(home, doc)
    run(intent_router.execute_intent(ask, KID))
    assert run(home.ledger.matches(KID, doc, strict=True)) is hidden
    assert bool(rows_of(home, KID)) is not hidden, "the sweep takes what the ledger hides, and never on an accent alone"


def test_a_note_whose_quoted_words_name_them_is_refused(home):
    """The reads check the words a note was made from too (``provenance_answers._row_words``)."""
    locked = _curated(home, "Juno's coach is Ms Vale")
    doc, meta = home.col.rows[locked]
    home.col.rows[locked] = (doc, {**meta, "source_excerpt": "Marlo is Ms Vale's first name"})
    before = _snapshot(home)
    assert run(memory_space.name_locked(KID, "Marlo", svc=home.svc)) == memory_space.LOCKED_ABOUT_REPLY
    assert _snapshot(home) == before
    assert run(memory_space.name_locked(KID, "Dana", svc=home.svc)) == ""


def test_the_lock_never_covers_less_than_the_ledger_or_the_sweep(home):
    from memory_forgotten import ForgetName

    texts = [w for w, _n, _h in SPELLINGS] + ["mari_sol came", "MARI-SOL came", "\u5c0f\u660e\u6765\u4e86", "one two three four five six", "nobody"]
    names = [n for _w, n, _h in SPELLINGS] + ["Mari sol", "\u5c0f\u660e", "One Two Three Four Five Six Seven", "!!!", ""]
    hits = 0
    for n, name in enumerate(names):
        uid = f"demo-{n}"
        run(home.ledger.add(uid, name))
        for text in texts:
            hidden = run(home.ledger.matches(uid, text, strict=True))
            assert ForgetName(name).touches(text) or not (hidden or ForgetName(name).takes(text)), (name, text)
            hits += hidden
    assert hits >= 6 and not ForgetName("One Two Three Four Five Six Seven").takes("one two three four five six")


@pytest.mark.parametrize("reply", [memory_space.UNREAD_REPLY, intent_router._FORGET_CASCADE_INCOMPLETE])
def test_the_card_keeps_a_person_whose_forget_did_not_happen(home, monkeypatch, reply):
    said = [reply, "Okay \u2014 I've forgotten 1 thing about Marlo."]

    async def says(*_a, **_k):
        return said.pop(0)

    monkeypatch.setattr(intent_router, "execute_intent", says)
    assert home.tap(KID, "person", "Marlo").status_code == 503
    token = home.last_token
    out = home.again(token)
    assert out.status_code == 200 and "forgotten 1 thing" in out.json()["note"]
    assert home.again(token).status_code == 404 and not said      # control: a finished one is gone from the card


def test_the_card_keeps_a_person_while_the_store_is_down(home, monkeypatch):
    _put(home, "Marlo is funny.")
    real = home.svc.list_curated_strict

    async def down(**_k):
        raise RuntimeError("store down")

    monkeypatch.setattr(home.svc, "list_curated_strict", down)
    before = _snapshot(home)
    out = home.tap(KID, "person", "Marlo")
    assert out.status_code == 503 and out.json()["detail"] == "not_finished" and _snapshot(home) == before
    monkeypatch.setattr(home.svc, "list_curated_strict", real)
    assert home.again(home.last_token).status_code == 200 and not rows_of(home, KID)
