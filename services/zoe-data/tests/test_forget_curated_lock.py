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
        token = prc.mint(PANEL, member, "memories", {"it": {"type": kind, "ref": ref, "text": ""}})
        return client.post("/api/panel/memories/act", headers={"X-Panel-Card": token},
                           json={"item": "it", "action": "forget_person" if kind == "person" else "forget", "choice": "yes"})

    env.tap, env.rotated, env.ledger = tap, rotated, ledger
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

    monkeypatch.setattr(home.svc, "list_all_rows_strict", down)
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
