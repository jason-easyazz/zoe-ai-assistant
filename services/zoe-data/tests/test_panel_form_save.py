"""#3148: a panel form is saved only by the person it was made for (``ZOE_FORM_OWNER_ONLY``), by touch and by voice; and a
save that failed is never answered "saved" (no flag). Invented people only."""
from __future__ import annotations

import contextlib
import sys
import types

import pytest

import guest_policy
import intent_router
import panel_form_save
import panel_form_state
import routers.ui_actions as ui_actions
import routers.voice_tts as vt
from test_voice_identity_persistence import PANEL_ID as PANEL, SESSION_ID, _wire_voice_command_fakes

pytestmark = pytest.mark.ci_safe

DEVICE = {"source": "device", "user_id": "voice-daemon", "panel_id": PANEL}
DATA = {"shopping_list": {"items": ["oats"], "list_name": "shopping"}, "calendar_event": {"title": "Kite day", "date": "2027-03-05"}}
TYPES = list(DATA)
OTHERS = [{"user_id": "blake", "role": "user"}, {"user_id": "pip", "role": "child"}, {"user_id": "robin", "role": "admin"}]


@pytest.fixture
def rig(monkeypatch):
    writes, answer = [], {"said": "Added it."}

    async def execute(intent, user_id, **_k):
        writes.append((user_id, intent.name))
        said = answer["said"]
        said = said(intent) if callable(said) else said
        if isinstance(said, Exception):
            raise said
        return said

    async def quiet(*_a, **_k):
        return 0

    monkeypatch.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    monkeypatch.setattr(intent_router, "execute_intent", execute)
    monkeypatch.setattr(ui_actions.broadcaster, "broadcast", quiet)
    monkeypatch.setenv("ZOE_FORM_OWNER_ONLY", "1")
    return types.SimpleNamespace(writes=writes, answer=answer)


def _open(kind, owner="casey"):
    panel_form_state.set_active_form(PANEL, kind, dict(DATA[kind]), owner_user_id=owner)


async def _done(kind, user, db=None, data=None):
    async def body():
        return {"panel_type": kind, "panel_id": PANEL, "data": DATA.get(kind, {}) if data is None else data}
    return await ui_actions.confirm_action_form(types.SimpleNamespace(json=body), user=user, db=db)


async def _say(monkeypatch, *, heard=None, signed_in=None, speaker=None, text="save it"):
    """One spoken turn: ``heard`` = the member the voice gate recognised, ``signed_in`` = the panel's fresh PIN member."""
    _wire_voice_command_fakes(monkeypatch, panel_user=signed_in)
    monkeypatch.setitem(sys.modules, "guest_policy", guest_policy)

    async def claim(*_a, **_k):
        return heard
    monkeypatch.setattr(vt, "_accepted_voice_claim", claim)
    payload = {"text": text, "panel_id": PANEL, "session_id": SESSION_ID, **({"speaker": speaker} if speaker else {})}
    return (await vt.voice_command(payload, caller=DEVICE, stream=False, db=object()))["reply"]


def _matrix_db(monkeypatch, allow):
    async def matrix(_db, role):
        m = guest_policy.default_capability_matrix()[role]
        m["features"]["ui_actions"]["save_others_form"] = allow
        return m

    @contextlib.asynccontextmanager
    async def ctx():
        yield object()
    monkeypatch.setattr(guest_policy, "get_matrix_for_role", matrix)
    return types.SimpleNamespace(get_db_ctx=ctx)


# ── by touch ──

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("user", OTHERS, ids=lambda u: u["role"])
async def test_another_persons_done_is_refused_and_writes_nothing(rig, kind, user):
    _open(kind)
    with pytest.raises(ui_actions.HTTPException) as exc:
        await _done(kind, user)
    assert (exc.value.status_code, exc.value.detail) == (403, "Only the person who asked can save this")
    assert rig.writes == [] and panel_form_state.is_form_active(PANEL)
    # the person it was made for still saves it, whatever session they come back with
    await _done(kind, {"user_id": "casey", "role": "user", "session_id": "a-new-sign-in"})
    assert [w[0] for w in rig.writes] == ["casey"] and not panel_form_state.is_form_active(PANEL)


@pytest.mark.asyncio
async def test_a_guest_keeps_todays_refusal(rig):
    _open("shopping_list")
    with pytest.raises(ui_actions.HTTPException) as exc:
        await _done("shopping_list", {"user_id": "guest", "role": "guest"})
    assert exc.value.detail == "Sign in on the panel to save this" and rig.writes == []


@pytest.mark.asyncio
async def test_no_live_form_or_a_guests_form_is_still_a_members_to_save(rig):
    await _done("shopping_list", OTHERS[0])
    _open("shopping_list", owner="guest")
    await _done("shopping_list", OTHERS[0])
    assert [w[0] for w in rig.writes] == ["blake", "blake"]


@pytest.mark.asyncio
async def test_an_admin_setting_lets_a_role_save_other_peoples_forms(rig, monkeypatch):
    assert all(m["features"]["ui_actions"]["save_others_form"] is False for m in guest_policy.default_capability_matrix().values())
    _matrix_db(monkeypatch, True)
    _open("shopping_list")
    await _done("shopping_list", OTHERS[0], db=object())
    assert rig.writes == [("blake", "list_add")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TYPES)
async def test_flag_off_asks_nothing_and_any_member_saves(rig, monkeypatch, kind):
    monkeypatch.delenv("ZOE_FORM_OWNER_ONLY")

    async def never(*_a, **_k):
        raise AssertionError("asked with the flag off")
    monkeypatch.setattr(panel_form_save, "refusal", never)
    monkeypatch.setattr(panel_form_save, "spoken_refusal", never)
    _open(kind)
    assert (await _done(kind, OTHERS[0]))["result"] == "Added it."
    _open(kind)
    assert await _say(monkeypatch, heard="blake", signed_in="casey") == "Added it."
    assert [w[0] for w in rig.writes] == ["blake", "blake"] and not panel_form_state.is_form_active(PANEL)


# ── by voice ──

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("who, said", [
    (dict(heard="blake", signed_in="casey"), panel_form_save.NOT_YOURS_SPOKEN),       # the voice decides, not the sign-in
    (dict(signed_in="blake"), panel_form_save.NOT_YOURS_SPOKEN),
    (dict(), panel_form_save.NOT_YOURS_SPOKEN),                                      # nobody recognised, nobody signed in
    (dict(signed_in="casey", speaker={"verified": False}), panel_form_save.UNKNOWN_VOICE_SPOKEN),
], ids=["another-voice", "another-sign-in", "nobody", "a-rejected-voice-on-the-owners-sign-in"])
async def test_a_spoken_save_by_someone_else_is_refused(rig, monkeypatch, kind, who, said):
    _open(kind)
    assert await _say(monkeypatch, **who) == said
    assert rig.writes == [] and panel_form_state.is_form_active(PANEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("who", [dict(heard="casey", signed_in="blake"), dict(signed_in="casey")], ids=["their-voice", "their-sign-in"])
async def test_the_owner_saves_by_voice_even_at_someone_elses_panel(rig, monkeypatch, kind, who):
    _open(kind)
    assert await _say(monkeypatch, **who) == "Added it."
    assert [w[0] for w in rig.writes] == ["casey"] and not panel_form_state.is_form_active(PANEL)


@pytest.mark.asyncio
async def test_anyone_may_still_cancel_by_voice(rig, monkeypatch):
    _open("shopping_list")
    assert await _say(monkeypatch, heard="blake", text="cancel") == "Okay, cancelled."
    assert not panel_form_state.is_form_active(PANEL)


@pytest.mark.asyncio
async def test_the_setting_opens_a_members_save_by_voice_never_a_nobodys(rig, monkeypatch):
    pool = _matrix_db(monkeypatch, True)
    monkeypatch.setitem(sys.modules, "db_pool", pool)
    _open("shopping_list")
    assert await panel_form_save.spoken_refusal(PANEL, "blake", unknown_voice=False) is None
    assert await panel_form_save.spoken_refusal(PANEL, "guest", unknown_voice=False)
    assert await panel_form_save.spoken_refusal(PANEL, "casey", unknown_voice=True)


# ── never "saved" when it was not (no flag) ──

@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["0", "1"])
@pytest.mark.parametrize("kind", TYPES)
@pytest.mark.parametrize("failure", [None, RuntimeError("store down")], ids=["none", "raises"])
async def test_a_failed_save_says_so_and_keeps_the_form(rig, monkeypatch, kind, failure, flag):
    monkeypatch.setenv("ZOE_FORM_OWNER_ONLY", flag)
    rig.answer["said"] = failure
    _open(kind)
    with pytest.raises(ui_actions.HTTPException) as exc:
        await _done(kind, {"user_id": "casey", "role": "user"})
    assert exc.value.status_code == 500 and exc.value.detail.startswith("I couldn't") and "store down" not in exc.value.detail
    assert (await _say(monkeypatch, heard="casey")).startswith("I couldn't")
    assert panel_form_state.is_form_active(PANEL)


@pytest.mark.asyncio
async def test_a_half_saved_list_names_what_did_not_go_on(rig):
    rig.answer["said"] = lambda intent: None if intent.slots["item"] == "figs" else "Added oats."
    ok, said = await panel_form_save.save("shopping_list", {"items": ["oats", "figs"]}, "casey")
    assert not ok and said == "Added oats.; I couldn't add figs just now. Please try again."


@pytest.mark.asyncio
async def test_an_empty_list_and_an_unknown_form_claim_no_save(rig):
    assert (await _done("shopping_list", OTHERS[0], data={"items": [" "]}))["result"].startswith("There was nothing to add")
    with pytest.raises(ui_actions.HTTPException) as exc:
        await _done("mystery_form", OTHERS[0])
    assert "nothing was saved" in exc.value.detail and rig.writes == []


@pytest.mark.asyncio
async def test_the_real_calendar_executor_does_answer_none():
    """The false "Event saved." was reachable: a date nobody can read is None from the REAL ``execute_intent``."""
    ok, said = await panel_form_save.save("calendar_event", {"title": "Kite day", "date": "blurgsday"}, "casey")
    assert not ok and said.startswith("I couldn't save that event")
