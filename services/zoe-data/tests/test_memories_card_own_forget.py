"""Forget on the memories card and on the phone / touch Memories page asks no role: a person can always forget their own things (owner rule). The real endpoints over a real
``MemoryService``; the account is a child's unless a test says otherwise. Whose note it is, the lock on a note a grown-up added, the card's
sign-in and the role behind a correction are as before. Invented people and facts only."""
from __future__ import annotations

import pytest

import memories_voice as mv
import panel_review_cards as prc
from test_memories_voice import ME, OTHER as CHILD, PANEL, H, _curate, _phone, approved, env, put, row_id, tap  # noqa: F401  (env: fixture)

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def card(env):  # noqa: F811
    """The child's own open card with one item on it: its token."""
    env.sessions[PANEL] = CHILD

    def make(ref, *, text="", kind="memory"):
        return prc.mint(PANEL, CHILD, "memories", {"it": {"type": kind, "ref": ref, "text": text}})

    return make


@pytest.mark.parametrize("role", ["child", "guest-like-role", None])
def test_a_member_forgets_their_own_note_whatever_their_role(env, card, role):  # noqa: F811
    env.db.conn.execute("DELETE FROM auth_users WHERE user_id = ?", (CHILD,))
    if role:
        env.db.conn.execute("INSERT INTO auth_users VALUES (?, ?)", (CHILD, role))
    env.db.conn.commit()
    put(env, "I like jazz.", user=CHILD)
    put(env, "I like jazz.")                                                    # the same words, another member's
    out = tap(env, card(row_id(env, "jazz", CHILD)), "it", "forget", "yes")
    assert out.status_code == 200 and out.json() == {"ok": True, "note": "Forgotten."}
    assert approved(env, CHILD) == [] and approved(env) == ["I like jazz."]


def test_someone_elses_note_is_refused(env, card):  # noqa: F811
    put(env, "I like jazz.")
    out = tap(env, card(row_id(env, "jazz")), "it", "forget", "yes")
    assert out.status_code == 404 and approved(env) == ["I like jazz."]


def test_a_note_a_grown_up_added_is_refused_as_before(env, card):  # noqa: F811
    put(env, "Grandma picks you up on Tuesdays", user=CHILD)
    rid = row_id(env, "Grandma", CHILD)
    _curate(env, rid)
    out = tap(env, card(rid), "it", "forget", "yes")
    assert out.status_code == 409 and out.json()["detail"] == "curated"
    assert approved(env, CHILD) == ["Grandma picks you up on Tuesdays"]


def test_a_correction_still_asks_the_role(env, card):  # noqa: F811
    put(env, "Swimming is on Friday", user=CHILD)
    token = card(row_id(env, "Swimming", CHILD), text="Swimming is on Friday")
    assert tap(env, token, "it", "wrong", "voice").status_code == 403 and mv._TAPS == {}
    env.db.conn.execute("UPDATE auth_users SET role = 'user' WHERE user_id = ?", (CHILD,))      # control: a role that may
    env.db.conn.commit()
    assert tap(env, token, "it", "wrong", "voice").status_code == 200 and PANEL in mv._TAPS


def test_the_button_still_needs_the_members_own_session(env, card):  # noqa: F811
    put(env, "I like jazz.", user=CHILD)
    token = card(row_id(env, "jazz", CHILD))
    env.sessions[PANEL] = None
    assert tap(env, token, "it", "forget", "yes").status_code == 403
    env.caller["user"] = {"user_id": ME, "role": "user"}
    assert tap(env, token, "it", "forget", "yes").status_code == 403
    env.sessions[PANEL] = CHILD
    assert tap(env, token, "it", "forget", None).status_code == 400             # and the "Yes, forget it"
    assert approved(env, CHILD) == ["I like jazz."]


def test_forgetting_a_person_asks_the_pin_and_no_role(env, card, monkeypatch):  # noqa: F811
    import intent_router

    ran = []

    async def execute(intent, user_id="guest"):
        ran.append((intent.name, dict(intent.slots), user_id))
        return "Okay - I've forgotten 1 thing about Yorrin."

    monkeypatch.setattr(intent_router, "execute_intent", execute)
    token = card("Yorrin", kind="person")
    out = tap(env, token, "it", "forget_person", "yes")
    assert out.status_code == 403 and out.json()["detail"] == "pin_needed" and ran == []
    env.caller["user"], env.fresh[PANEL] = {"user_id": CHILD, "role": "child"}, CHILD
    out = tap(env, token, "it", "forget_person", "yes")
    assert out.status_code == 200 and "forgotten 1 thing about Yorrin" in out.json()["note"]
    assert ran == [("memory_forget_entity", {"name": "Yorrin"}, CHILD)]


# ── the phone / touch Memories page: POST /api/memories/mine/{id}/forget ──────────────────────
def _page(role="child", user=CHILD):
    return _phone({"user_id": user, "role": role})


@pytest.mark.parametrize("role", ["child", "restricted-role"])
def test_the_page_forgets_the_members_own_note_whatever_their_role(env, role):  # noqa: F811
    put(env, "I like jazz.", user=CHILD)
    put(env, "I like jazz.")                                                    # the same words, another member's
    out = _page(role).post(f"/api/memories/mine/{row_id(env, 'jazz', CHILD)}/forget", headers=H)
    assert out.status_code == 200 and out.json() == {"forgotten": True}
    assert approved(env, CHILD) == [] and approved(env) == ["I like jazz."]


def test_the_page_refuses_someone_elses_note_a_locked_note_and_no_sign_in(env):  # noqa: F811
    put(env, "I like jazz.")
    put(env, "Grandma picks you up on Tuesdays", user=CHILD)
    put(env, "I like tea.", user=CHILD)
    locked, own = row_id(env, "Grandma", CHILD), row_id(env, "tea", CHILD)
    _curate(env, locked)
    assert _page().post(f"/api/memories/mine/{row_id(env, 'jazz')}/forget", headers=H).status_code == 404
    assert _page().post(f"/api/memories/mine/{locked}/forget", headers=H).status_code == 409
    assert _page().post(f"/api/memories/mine/{own}/forget").status_code == 401                   # no session
    assert _page("guest").post(f"/api/memories/mine/{own}/forget", headers=H).status_code == 403
    assert approved(env) == ["I like jazz."] and len(approved(env, CHILD)) == 2
    assert _page().post(f"/api/memories/mine/{own}/forget", headers=H).status_code == 200        # control: their own, signed in


def test_a_page_correction_still_asks_the_role(env):  # noqa: F811
    put(env, "Swimming is on Friday", user=CHILD)
    url = f"/api/memories/mine/{row_id(env, 'Swimming', CHILD)}/correct"
    body = {"text": "Swimming is on Monday"}
    assert _page().post(url, json=body, headers=H).status_code == 403
    assert approved(env, CHILD) == ["Swimming is on Friday"]
    assert _page("user").post(url, json=body, headers=H).status_code == 200     # control: a role that may
    assert approved(env, CHILD) == ["Swimming is on Monday"]


def test_the_page_is_told_it_may_offer_forget_but_not_a_correction(env, monkeypatch):  # noqa: F811
    import guest_policy

    matrix = guest_policy.default_capability_matrix()
    matrix["guest"]["features"]["memories"]["read"] = True      # a household that lets this role look at the page, not correct it
    monkeypatch.setattr(guest_policy, "default_capability_matrix", lambda: matrix)
    out = _page().get("/api/memories/mine/actions", headers=H)
    assert out.status_code == 200 and out.json() == {"forget": True, "correct": False}
    assert _page("user").get("/api/memories/mine/actions", headers=H).json() == {"forget": True, "correct": True}      # control
