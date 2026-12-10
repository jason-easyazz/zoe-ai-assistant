"""The new-event card through the REAL ``voice_command`` (SIMULATION, no panel, no store): with ``ZOE_PANEL_EVENT_CARD`` off
a spoken calendar create pushes main's ``calendar_event`` form and NO deadline task is ever created; on, it pushes the card,
speaks a read-back that asks; a spelling fix said to an open card changes the field, keeps the
capitals and is said back; a spoken yes saves through the card's one save; "undo that" in the window takes it back.

Stand-ins as in ``test_no_friday_scene`` (its ``scene`` fixture): TTS, push, the speaker claim, everything after the turn's
intent. The intent is an invented trigger word so no other tier can claim the turn. Invented ids and words only.
"""
from __future__ import annotations

import sys
import types

import pytest

import intent_router
import panel_event_card as pec
import panel_form_state
import routers.voice_tts as voice_tts
import write_receipts
from test_no_friday_scene import OTHER, OWNER, PANEL, say, scene  # noqa: F401  (scene is a fixture)

pytestmark = pytest.mark.ci_safe

TRIGGER = "zzqcal booking"


@pytest.fixture
def card_world(scene, monkeypatch):  # noqa: F811
    monkeypatch.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    monkeypatch.setattr(pec, "_RECENT", {})
    write_receipts.reset()
    pushed: list = []
    sent: list = []
    made: list = []

    async def _broadcast_form(panel_id, panel_type, data, title="", turn_key=None, owner_user_id=None, fields=None,
                              pushed_data=None):
        panel_form_state.set_active_form(panel_id, panel_type, data, owner_user_id=owner_user_id)
        pushed.append({"panel_type": panel_type, "data": data, "title": title, "fields": fields, "pushed": pushed_data})

    class _B:
        async def broadcast(self, channel, event, data):
            sent.append(data["action"])

    monkeypatch.setitem(sys.modules, "push", types.SimpleNamespace(broadcaster=_B(), panel_channel=lambda p: f"panel_{p}"))
    monkeypatch.setattr(voice_tts, "_broadcast_action_form_panel", _broadcast_form)
    monkeypatch.setattr(voice_tts, "_panel_can_see", lambda _p: True)

    real_detect = intent_router.detect_and_extract_intent

    async def _detect(text, user_id, context=None):
        if TRIGGER in str(text):
            return intent_router.Intent("calendar_create", {"title": "Quiz night", "date": "thursday", "time": "4pm"})
        return await real_detect(text, user_id, context=context)

    monkeypatch.setattr(intent_router, "detect_and_extract_intent", _detect)
    import fast_tiers

    monkeypatch.setattr(fast_tiers, "keyword_intent_allowed", lambda *_a, **_k: True)

    async def _execute_intent(intent, user_id):
        made.append((user_id, intent.name, dict(intent.slots)))
        write_receipts.record(user_id, "calendar", f"ev-{len(made)}", "create_event_record")
        return f"Added {intent.slots['title']} to your calendar."

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    return types.SimpleNamespace(pushed=pushed, sent=sent, made=made)


async def _turn(text):
    try:
        return await say(text)
    except BaseException as exc:      # the scene's "went past" marker for anything that is not the card
        return {"lane": "past", "reply": None, "exc": type(exc).__name__}


def test_flag_off_pushes_mains_form(card_world, monkeypatch):
    import asyncio

    monkeypatch.delenv(pec.ENV, raising=False)
    out = asyncio.run(_turn(f"{TRIGGER} please"))
    assert card_world.pushed and card_world.pushed[0]["panel_type"] == "calendar_event"
    assert card_world.pushed[0]["title"] == "New Calendar Event" and card_world.pushed[0]["fields"] is None
    assert out["reply"] == "Here's your calendar event — check the details and tap Confirm to save."
    assert "form_id" not in panel_form_state.get_active_form(PANEL)


def test_flag_on_pushes_the_card_and_asks(card_world, monkeypatch):
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    out = asyncio.run(_turn(f"{TRIGGER} please"))
    assert card_world.pushed and card_world.pushed[0]["panel_type"] == pec.PANEL_TYPE
    card = card_world.pushed[0]["data"]["card"]
    assert set(card) == {"form_id", "defaulted", "undo_ms"}
    assert card_world.pushed[0]["fields"]                      # what an old panel build draws instead
    assert out["reply"].endswith("Shall I add it?") and "added" not in out["reply"].lower()
    assert panel_form_state.get_active_form(PANEL)["form_id"] == card["form_id"]
    assert card_world.pushed[0]["pushed"] == {"card": card}          # what is pushed or stored: the id and shape only, no words


def test_spelling_fix_spoken_to_the_open_card(card_world, monkeypatch):
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("Change the spelling of quiz to Kwiz"))
    assert out["reply"] == "Title is now Kwiz night."
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Kwiz night"
    upd = [a for a in card_world.sent if a["action_type"] == "panel_update_field"]
    assert upd and upd[-1]["payload"]["field"] == "_changed" and upd[-1]["payload"]["fields"] == ["title"]
    assert "Kwiz" not in repr(card_world.sent)                       # the push names the row, never its words (round 14)


def test_flag_off_the_same_words_to_mains_form_change_nothing(card_world, monkeypatch):
    import asyncio

    monkeypatch.delenv(pec.ENV, raising=False)
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("Change the spelling of quiz to Kwiz"))
    assert out["reply"] != "Title is now Kwiz night."
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Quiz night"


def test_spoken_yes_saves_once_and_undo_takes_it_back(card_world, monkeypatch):
    import asyncio

    import calendar_service
    from contextlib import asynccontextmanager

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("That's right."))
    assert out["reply"] == "Added Quiz night to your calendar." and len(card_world.made) == 1
    again = asyncio.run(_turn("yes"))
    assert len(card_world.made) == 1 and again["reply"] != out["reply"]

    deleted = _undo_db(monkeypatch)
    assert pec.recent(PANEL)["event_id"] == "ev-1"           # the card's own save, read from its own turn's receipt
    undo = asyncio.run(_turn("undo that"))
    assert undo["reply"] == pec.UNDONE_LINE and deleted == ["ev-1"]


def _undo_db(monkeypatch):
    import calendar_service
    from contextlib import asynccontextmanager

    deleted: list = []

    class _Db:
        async def fetchrow(self, sql, event_id):
            return {"user_id": OWNER, "visibility": "family"}

    @asynccontextmanager
    async def _ctx():
        yield _Db()

    async def _spoken_delete(db, *, event_id, user_id, deleted_at, owner=None, visibility=None, stamps_at=None):
        deleted.append(event_id)

    monkeypatch.setattr(pec, "_db_ctx", _ctx)
    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _spoken_delete)
    monkeypatch.setattr(calendar_service, "stamps_now", lambda: None)
    return deleted


def test_a_guest_voice_cannot_undo_a_members_save(card_world, monkeypatch):
    """Blocker 1, by voice: the effective speaker must pass the Confirm owner rule. Red control: ``undo_applies`` ignoring the
    caller -> the unidentified voice deletes the member's event."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    deleted = _undo_db(monkeypatch)
    pec._RECENT[PANEL] = {"event_id": "ev-9", "user_id": OWNER, "form_id": "f-9", "until": 1e18}
    out = asyncio.run(say_as_guest("undo that"))
    assert out.get("reply") == pec.UNDO_NOT_YOURS_LINE and deleted == []
    assert pec.recent(PANEL) is not None


def test_undo_is_owner_only_by_voice(card_world, monkeypatch):
    """Owner decision 2026-12-08: member B's spoken undo of member A's event is refused aloud and deletes nothing; A's works.
    Red control: ``undo_owner_ok`` made the Confirm rule -> B's undo deletes A's event."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    deleted = _undo_db(monkeypatch)
    pec._RECENT[PANEL] = {"event_id": "ev-9", "user_id": OWNER, "form_id": "f-9", "until": 1e18}
    other = asyncio.run(say("undo that", claim=OTHER))
    assert other["reply"] == pec.UNDO_NOT_YOURS_LINE and deleted == [] and pec.recent(PANEL) is not None
    mine = asyncio.run(say("undo that", claim=OWNER))
    assert mine["reply"] == pec.UNDONE_LINE and deleted == ["ev-9"]


def test_a_guest_voice_cannot_confirm_cancel_or_change_a_members_card(card_world, monkeypatch):
    """Round 3 blocker 1: every spoken path that acts on a card passes the effective speaker through the Confirm owner rule.
    Red control: the ``speaker_may_act`` check removed -> the guest's "make it Friday" changes the card and "yes" saves it."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))                  # the member's card
    before = dict(panel_form_state.get_active_form(PANEL)["slots"])
    for words in ("make it Friday", "Change the spelling of quiz to Kwiz", "yes", "no"):
        out = asyncio.run(say_as_guest(words))
        assert out.get("reply") == pec.CARD_NOT_YOURS_LINE, (words, out)
    e = panel_form_state.get_active_form(PANEL)
    assert e is not None and e["slots"] == before and card_world.made == []


def test_the_card_is_bound_to_its_id_before_zoe_speaks(card_world, monkeypatch):
    """Round 3 blocker 4: by the time the reply audio is being made (the first await), the panel's active form is already THIS
    card, with its id. Red control: ``register`` moved after the audio -> the active form is still the earlier card (or none)."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    seen: list = []
    real = voice_tts.synthesize

    async def _synth(payload, caller=None):
        e = panel_form_state.get_active_form(PANEL)
        seen.append((payload.get("text"), (e or {}).get("form_id")))
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    asyncio.run(_turn(f"{TRIGGER} please"))
    card_id = card_world.pushed[-1]["data"]["card"]["form_id"]
    spoken = [fid for text, fid in seen if text and text.endswith("Shall I add it?")]
    assert spoken == [card_id]


async def say_as_guest(text):
    try:
        return await say(text, claim=None)
    except BaseException as exc:      # went past the card (to the brain): not an undo
        return {"reply": None, "exc": type(exc).__name__}


def test_cancel_word_discards_the_card(card_world, monkeypatch):
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("no"))
    assert out["reply"] == "Okay, cancelled." and panel_form_state.get_active_form(PANEL) is None and card_world.made == []


def test_a_spoken_title_keeps_its_capitals(card_world, monkeypatch):
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("Call it Piano Night at McKenzie Hall"))
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Piano Night at McKenzie Hall"
    assert out["reply"] == "Title is now Piano Night at McKenzie Hall."


@pytest.mark.parametrize("during", ["newer_card", "cancel"])
def test_a_card_superseded_while_its_line_is_made_is_never_pushed(card_world, monkeypatch, during):
    """Round 4 blocker 2: a newer card registered, or a cancel, while the first card's line is being synthesised. The first card
    is not re-registered and not pushed, and its line is not said. Red control: the ``still_current`` check after
    the synthesis removed -> the old card is pushed over the newer one / after the cancel."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    real = voice_tts.synthesize
    newer = {}

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").endswith("Shall I add it?") and not newer:
            if during == "newer_card":
                data = pec.build_card({"title": "Piano night"}, "2026-12-11", "17:00", date_said=True, time_said=True)
                pec.register(PANEL, data, owner_user_id=OWNER)
                newer["id"] = data["card"]["form_id"]
            else:
                panel_form_state.clear_active_form(PANEL)
                newer["id"] = None
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    out = asyncio.run(_turn(f"{TRIGGER} please"))
    assert card_world.pushed == []
    assert out["reply"] == pec.CARD_SUPERSEDED_LINE
    e = panel_form_state.get_active_form(PANEL)
    assert (e or {}).get("form_id") == newer["id"]


def test_a_spoken_cancel_for_a_card_being_saved_or_saved_is_answered_truthfully(card_world, monkeypatch):
    """A card whose save has started (no open form) or that is saved cannot be cancelled: the owner hears it is already being
    added / already added (Undo is the way back); a guest hears the ordinary refusal; nothing is marked or deleted. Red
    control: the late-cancel block removed -> "cancel" goes on to ordinary chat."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    pec._INFLIGHT["f-saving"] = {"panel_id": PANEL, "owner_user_id": OWNER}
    try:
        assert asyncio.run(say_as_guest("cancel")).get("reply") == pec.CARD_NOT_YOURS_LINE
        assert asyncio.run(_turn("cancel"))["reply"] == pec.ALREADY_ADDING_LINE
    finally:
        pec._INFLIGHT.pop("f-saving", None)
    pec._RECENT[PANEL] = {"event_id": "ev-9", "user_id": OWNER, "form_id": "f-9", "until": 1e18}
    assert asyncio.run(_turn("cancel"))["reply"] == pec.ALREADY_ADDED_LINE
    assert pec._RECENT.get(PANEL) is not None


def test_a_failed_spoken_undo_says_so(card_world, monkeypatch):
    import asyncio

    import calendar_service

    monkeypatch.setenv(pec.ENV, "1")
    _undo_db(monkeypatch)

    async def _fails(db, **kw):
        raise ConnectionError("blip")

    monkeypatch.setattr(calendar_service, "spoken_delete_event_record", _fails)
    pec._RECENT[PANEL] = {"event_id": "ev-9", "user_id": OWNER, "form_id": "f-9", "until": 1e18}
    assert asyncio.run(_turn("undo that"))["reply"] == pec.NOT_UNDONE_LINE


def test_a_spoken_edit_made_during_the_read_back_is_kept(card_world, monkeypatch):
    """Round 11 item 6: the open push used to re-register the ORIGINAL card data after the line was made, wiping an edit said
    meanwhile. Red control: the push re-registering the original data."""
    import asyncio

    monkeypatch.setenv(pec.ENV, "1")
    real = voice_tts.synthesize
    done = {}

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").endswith("Shall I add it?") and not done:
            done["x"] = True
            panel_form_state.get_active_form(PANEL)["slots"]["title"] = "Kwiz night"      # the edit, mid read-back
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    asyncio.run(_turn(f"{TRIGGER} please"))
    assert panel_form_state.get_active_form(PANEL)["slots"]["title"] == "Kwiz night"
    assert card_world.pushed[-1]["data"]["title"] == "Kwiz night"



@pytest.mark.parametrize("words,said", [("Change the spelling of quiz to Kwiz", "Title is now Kwiz night."),
                                        ("That's right.", "Added Quiz night to your calendar.")])
def test_a_forget_while_a_card_line_is_made_never_returns_its_words(card_world, monkeypatch, words, said):
    """Round 14 sweep: a forget landing while the spoken edit's read-back or the save's line is being made (the synth await)
    means the neutral line is returned and spoken instead. Red control: the re-check after the synth removed."""
    import asyncio

    import forget_redact

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    real = voice_tts.synthesize
    spoken: list = []

    async def _synth(payload, caller=None):
        spoken.append(payload.get("text"))
        if payload.get("text") == said:
            forget_redact.clear_calendar_memo(OWNER)
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    out = asyncio.run(_turn(words))
    assert out["reply"] == pec.FORGOTTEN_LINE and spoken[-1] == pec.FORGOTTEN_LINE, (out, spoken)
