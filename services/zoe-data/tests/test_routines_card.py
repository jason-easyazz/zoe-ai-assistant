"""The routine card on the panel (``routines_card.py``; the tier's push and ``POST /api/routines/card``): pushed only when Zoe's
reply NAMED a step at a panel (or finished the routine), to that panel only; a tap is the spoken "done" / "later" on the step
Zoe just named and nothing else; the token is single-use, header-only, void once Zoe has moved on, and honoured only from the
panel or the member's own session; only a recognised voice gets a card. Off with either flag off.

Synthetic members only.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from middleware.request_scope import RequestScopeMiddleware

import panel_principal
import routines_card as rc
import routines_store as rs
import routines_tier as rt
import voice_cards
import voice_session
from routers import routines as rr
from routines_support import ALEX, SAM, run, store  # noqa: F401 - store is a fixture

pytestmark = pytest.mark.ci_safe


@pytest.fixture
def on(store, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    monkeypatch.setenv("ZOE_ROUTINE_VOICE", "on")
    monkeypatch.setattr(voice_session, "enabled", lambda: True)
    pushed: list = []

    async def push(frame):
        pushed.append(frame)
        return 1

    monkeypatch.setattr(voice_cards, "push", push)
    sessions = {"panel-1": ALEX}                          # the member's voice session open on the panel (closed: remove it)
    sids = {"panel-1": 1}                                 # that session's id (a new session: a new id)
    monkeypatch.setattr(voice_session, "active_member", lambda panel_id: sessions.get(panel_id))
    monkeypatch.setattr(voice_session, "session_id", lambda panel_id: sids.get(panel_id) if panel_id in sessions else None)
    rc.reset()
    yield type("Env", (), {"db": store, "pushed": pushed, "sessions": sessions, "sids": sids})
    rc.reset()


def say(text, member=ALEX, session="s1", *, verified=True, panel="panel-1"):
    res = run(rt.tier(text, "panel-1", session, channel="voice",
                      extra_ctx={"panel_id": panel, "scope_user": member, "speaker_verified": verified}))
    return res.reply if res is not None else None


def _morning(steps=("teeth", "bag")):
    return run(rs.create_routine(ALEX, "Morning", "waking", steps=steps))


def test_the_card_comes_only_when_zoe_names_a_step_and_says_all_done_at_the_end(on):
    """Control run: with ``after_turn`` pushing an end card on every claimed turn that named nothing, "stop" pushes a card."""
    _morning()
    assert say("start my morning routine").endswith("First, teeth.")
    assert [(f["kind"], f["step"]["text"], f["panel_id"]) for f in on.pushed] == [("routine", "teeth", "panel-1")]
    say("stop")
    assert len(on.pushed) == 1                                          # stopping names nothing: no card
    say("what's next?")
    say("done")
    say("done")
    assert on.pushed[-1]["end"] == rc.ALL_DONE and on.pushed[-1]["step"] is None


def test_off_without_the_card_channel_or_without_a_panel(on, monkeypatch):
    _morning()
    monkeypatch.setattr(voice_session, "enabled", lambda: False)
    say("start my morning routine")
    monkeypatch.setattr(voice_session, "enabled", lambda: True)
    say("next", panel="")
    assert on.pushed == []


def _api(monkeypatch, caller, panel=False, panel_id="panel-1"):
    """``panel`` = the request proves it is A panel; ``panel_id`` = WHICH one it resolves to (a kiosk credential or a registered
    address names one; "" = cannot be resolved)."""
    async def is_panel(request, user, db=None, *, mode=None):
        return panel

    async def which(request, user, db=None):
        return panel_id if panel else ""

    monkeypatch.setattr(panel_principal, "is_panel_guest", is_panel)
    monkeypatch.setattr(panel_principal, "panel_of", which)
    app = FastAPI()
    app.add_middleware(RequestScopeMiddleware)   # as main.py: one erase-stamp snapshot per request
    app.include_router(rr.router)
    app.dependency_overrides[rr._caller] = lambda: caller
    app.dependency_overrides[rr.get_current_user] = lambda: caller or {"user_id": "guest", "role": "guest"}   # the declared auth dependencies
    return TestClient(app)


def _tap(c, token, action="done"):
    return c.post("/api/routines/card", json={"action": action}, headers={"X-Panel-Card": token})


def test_a_panel_tap_ticks_the_named_step_and_the_answer_is_the_next_one(on, monkeypatch):
    """Control run: with ``tap`` acting on any pending line instead of the walk, the stale token below ticks."""
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    c = _api(monkeypatch, None, panel=True)
    got = _tap(c, tok).json()
    assert got["ok"] and got["step"] == {"text": "bag"} and got["card_token"] and got["card_token"] != tok
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps")) == {"teeth": "done", "bag": "pending"}
    assert _tap(c, tok).status_code == 404                              # single use
    last = _tap(c, got["card_token"], "done").json()
    assert last["end"] == rc.ALL_DONE and last["step"] is None


def test_later_snoozes_and_a_token_is_void_once_zoe_moved_on(on, monkeypatch):
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    say("skip")                                                         # spoken: Zoe has moved on to "bag"
    c = _api(monkeypatch, None, panel=True)
    assert _tap(c, tok).status_code in (404, 409)
    tok2 = on.pushed[-1]["card_token"]
    assert _tap(c, tok2, "later").json()["ok"]
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps"))["bag"] == "snoozed"


def test_only_the_panel_or_the_members_own_session_may_tap(on, monkeypatch):
    """Control run: with the caller check dropped another member's own session ticks."""
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    assert _tap(_api(monkeypatch, {"user_id": SAM, "role": "user"}), tok).status_code == 403
    assert _tap(_api(monkeypatch, None), tok).status_code == 403
    assert _tap(_api(monkeypatch, {"user_id": ALEX, "role": "user"}), tok).json()["ok"]


def test_an_unrecognised_voice_gets_no_card_and_an_unrecognised_card_never_acts(on, monkeypatch):
    """Recognised-only (owner 2026-11-30; review of 6fad7bea, finding 1). Control runs: with the ``verified`` check dropped from
    ``after_turn`` the unverified turn below pushes a card; with the ``card.verified`` check dropped from ``tap`` the planted
    unverified card ticks "teeth"."""
    _morning()
    pushed = len(on.pushed)
    say("start my morning routine", verified=False)
    assert len(on.pushed) == pushed                                     # the spoken answer only: no card
    ds = rs.named_step("s1", ALEX)
    assert ds is not None                                               # Zoe did name the step aloud
    tok = rc.mint("panel-1", ALEX, "s1", ds, verified=False)            # as if one had been minted
    assert _tap(_api(monkeypatch, None, panel=True), tok).status_code == 403
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps"))["teeth"] == "pending"


def test_the_erasers_void_the_members_cards(on):
    _morning()
    say("start my morning routine")
    run(rs.forget_user(ALEX))
    assert rc._CARDS == {}


def test_a_paused_routine_says_paused_and_pushes_no_all_done(on, monkeypatch):
    """Round 8. Control run: with the paused branch dropped from ``routines_tier._start`` the reply is "That's your morning
    routine done." and an "All done" card is pushed."""
    async def role(uid):
        return "adult"

    monkeypatch.setattr(rs, "member_role", role)
    r = _morning()
    run(rs.pause_routine(ALEX, r["id"], rs.household_today()))
    pushed = len(on.pushed)
    assert say("start my morning routine") == "Your morning routine is paused today."
    assert len(on.pushed) == pushed


def test_a_refused_tap_is_not_a_tick_and_never_all_done(on, monkeypatch):
    """Round 8: another session ticked the named step first. Control run: with ``ok`` back to "any reply but the medicine
    refusal", the tap answers ok with "All done" while "bag" is still to do."""
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    teeth = on.db.q("SELECT id FROM routine_day_steps WHERE text = 'teeth'")[0][0]
    run(rs.act_tapped(ALEX, teeth, "done", verified=True))                         # ticked elsewhere first
    got = _tap(_api(monkeypatch, None, panel=True), tok).json()
    assert got["ok"] is False and got["end"] == ""
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps"))["bag"] == "pending"


def test_a_tap_from_another_panel_or_after_the_session_closed_acts_as_nobody(on, monkeypatch):
    """Landing reviews of 4ece11ef and e426f675. A panel proved by a kiosk credential or a registered address must RESOLVE to the
    card's own panel. Control runs: with the same-panel check dropped from ``authorize`` the other panel's tap ticks "teeth";
    with the open-session check dropped the tap after the session closed ticks it."""
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    for pid in ("panel-2", ""):                           # another panel (a kiosk credential or a registered address), or none
        r = _tap(_api(monkeypatch, None, panel=True, panel_id=pid), tok)
        assert r.status_code == 403 and r.json()["detail"] == "other_panel", pid
    on.sessions.clear()                                   # the voice session on panel-1 closes
    r = _tap(_api(monkeypatch, None, panel=True), tok)
    assert r.status_code == 403 and r.json()["detail"] == "session_closed"
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps"))["teeth"] == "pending"
    assert _tap(_api(monkeypatch, None, panel=True), tok).status_code == 404   # and the card is gone for good


def test_a_card_from_an_older_voice_session_acts_as_nobody_after_a_reopen(on, monkeypatch):
    """Landing review of e426f675: the card is bound to the EXACT voice session it was minted in. Control run: with the session
    id check dropped from ``authorize`` (same member active again), the old card ticks "teeth"."""
    _morning()
    say("start my morning routine")
    tok = on.pushed[-1]["card_token"]
    on.sids["panel-1"] = 2                                # the session closed and the same member opened a new one
    r = _tap(_api(monkeypatch, None, panel=True), tok)
    assert r.status_code == 403 and r.json()["detail"] == "session_closed"
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps"))["teeth"] == "pending"


def test_a_day_copied_before_the_pause_is_paused_too_and_a_resume_gives_it_back(on, monkeypatch):
    """Landing review of f15fc096 (follow-up): the day was already copied (the walk began) when the pause came. Control runs: with
    the pause's line update dropped, the start walks "teeth" again; with the resume's dropped, the resumed day says done; with
    ``paused`` dropped from ``remove_step``, a step removed during the pause comes back on the resume."""
    async def role(uid):
        return "adult"

    monkeypatch.setattr(rs, "member_role", role)
    r = _morning()
    assert say("start my morning routine").endswith("First, teeth.")                  # today's copy exists
    say("stop")
    run(rs.pause_routine(ALEX, r["id"], rs.household_today()))
    pushed = len(on.pushed)
    assert say("start my morning routine") == "Your morning routine is paused today."
    assert len(on.pushed) == pushed                                                    # no card, no "All done"
    teeth = on.db.q("SELECT id FROM routine_day_steps WHERE text = 'teeth'")[0][0]
    with pytest.raises(rs.StoreError):
        run(rs.act_tapped(ALEX, teeth, "done", verified=True))                         # nothing on a paused day is ticked
    bag = on.db.q("SELECT id FROM routine_steps WHERE text = 'bag'")[0][0]
    run(rs.remove_step(ALEX, r["id"], bag))
    run(rs.resume_routine(ALEX, r["id"]))
    assert dict(on.db.q("SELECT text, state FROM routine_day_steps")) == {"teeth": "pending"}
    assert say("start my morning routine").endswith("First, teeth.")
