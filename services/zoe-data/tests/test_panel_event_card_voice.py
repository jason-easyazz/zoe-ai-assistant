"""The just-added event card through the REAL ``voice_command`` (SIMULATION, no panel, no store): with ``ZOE_PANEL_EVENT_CARD``
off a spoken calendar create pushes main's ``calendar_event`` form; on, it SAVES at once, says "Added: ...", and opens the card
(a content-free push). In the follow-up window the requester's edit, "undo" or "yes" acts on the saved item by id; anyone else
is refused; a new wake word closes the card; a forget while the line is made leaves only the neutral line.

Stand-ins as in ``test_no_friday_scene`` (its ``scene`` fixture): TTS, push, the speaker claim, everything after the turn's
intent; the event item's store is an in-memory stand-in behind the adapter (``test_panel_event_card`` runs the real one).
The intent is an invented trigger word so no other tier can claim the turn. Invented ids and words only.
"""
from __future__ import annotations

import asyncio
import sys
import time
import types

import pytest

import intent_router
import panel_event_card as pec
import panel_form_state
import panel_item_card as core
import routers.voice_tts as voice_tts
import write_receipts
from test_no_friday_scene import OWNER, PANEL, say, scene  # noqa: F401  (scene is a fixture)

pytestmark = pytest.mark.ci_safe

TRIGGER = "zzqcal booking"


@pytest.fixture
def card_world(scene, monkeypatch):  # noqa: F811
    monkeypatch.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    core._reset_for_tests()
    write_receipts.reset()
    forms: list = []
    sent: list = []
    made: list = []
    rows: dict = {}
    erased: list = []

    async def _broadcast_form(panel_id, panel_type, data, title="", turn_key=None, owner_user_id=None, *, deliver_to):
        # deliver_to: the turn's own identity, required of every voice delivery (it is the form's owner here)
        assert deliver_to == owner_user_id or deliver_to is None
        panel_form_state.set_active_form(panel_id, panel_type, data, owner_user_id=owner_user_id)
        forms.append({"panel_type": panel_type, "data": data, "title": title})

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
        eid = f"ev-{len(made)}"
        rows[eid] = {"owner": user_id, "title": intent.slots["title"], "date": intent.slots["date"], "time": intent.slots["time"],
                     "duration": "", "category": "general", "location": "", "deleted": False}
        write_receipts.record(user_id, "calendar", eid, "create_event_record")
        return f"Added {intent.slots['title']} to your calendar."

    async def _exists(event_id):
        return True

    async def _fetch(owner, eid):
        r = rows.get(eid)
        if not r or r["deleted"] or r["owner"] != owner:
            return None
        return {k: r[k] for k in pec.FIELDS}

    async def _revise(owner, eid, updates, still_open):
        if not still_open():
            return "late"
        rows[eid].update(updates)
        return "ok"

    async def _delete(owner, eid, still_open):
        if not still_open():
            return "late"
        rows[eid]["deleted"] = True
        return "ok"

    async def _erase(owner, eid):
        erased.append(eid)
        rows.pop(eid, None)

    monkeypatch.setattr(intent_router, "execute_intent", _execute_intent)
    monkeypatch.setattr(pec, "_row_exists", _exists)
    for k, fn in (("fetch", _fetch), ("revise", _revise), ("take_off", _delete), ("erase", _erase)):
        monkeypatch.setattr(pec.ADAPTER, k, fn)
    yield types.SimpleNamespace(forms=forms, sent=sent, made=made, rows=rows, erased=erased)
    core._reset_for_tests()


async def _turn(text, *, claim=OWNER, window="", spoken=True, utt=""):
    """A panel turn as ``/voice/turn`` hands it on (``_t_turn_start``: it came through the panel's daemon), or a typed one."""
    payload = {"text": text, "panel_id": PANEL, "session_id": "session-test", "window": window}
    if spoken:
        payload["_t_turn_start"] = time.monotonic()
    if claim:
        payload["_test_claim"] = claim
    if utt:
        payload["utt_id"] = utt
    try:
        out = await voice_tts.voice_command(payload, caller={"source": "device", "panel_id": PANEL, "user_id": "voice-daemon"},
                                            stream=True, db=object())
        return {"reply": out.get("reply")}
    except BaseException as exc:      # went past the card (to another lane)
        return {"reply": None, "exc": type(exc).__name__}


def _ops(w):
    return [a["payload"]["op"] for a in w.sent if a["action_type"] == core.ACTION]


def test_flag_off_pushes_mains_form(card_world, monkeypatch):
    monkeypatch.delenv(pec.ENV, raising=False)
    out = asyncio.run(say(f"{TRIGGER} please"))
    assert card_world.forms and card_world.forms[0]["panel_type"] == "calendar_event"
    assert out["reply"] == "Here's your calendar event — check the details and tap Confirm to save."
    assert card_world.made == [] and _ops(card_world) == []


def test_flag_on_saves_at_once_says_added_and_shows_the_card(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    out = asyncio.run(_turn(f"{TRIGGER} please"))
    assert len(card_world.made) == 1 and card_world.made[0][0] == OWNER
    assert out["reply"].startswith("Added: Quiz night") and card_world.forms == [] and panel_form_state.get_active_form(PANEL) is None
    assert _ops(card_world) == ["open"] and "Quiz" not in repr(card_world.sent)
    card = core.get(card_world.sent[0]["payload"]["card_id"])
    assert card.listening and card.owner == OWNER and card.deadline - card.last_at == pytest.approx(core.LISTEN_IDLE_S)


def test_the_daemons_retry_of_one_utterance_is_one_save(card_world, monkeypatch):
    """A stream that failed before any answer is retried by the daemon with the SAME ``utt_id``: one event, the same card.
    Control: another utterance is another save."""
    monkeypatch.setenv(pec.ENV, "1")
    a = asyncio.run(_turn(f"{TRIGGER} please", utt="utt-0001"))
    b = asyncio.run(_turn(f"{TRIGGER} please", utt="utt-0001"))
    assert len(card_world.made) == 1 and a["reply"] == b["reply"] and _ops(card_world) == ["open"]
    asyncio.run(_turn(f"{TRIGGER} please", utt="utt-0002"))
    assert len(card_world.made) == 2


def test_a_typed_add_gets_the_few_seconds_window(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please", spoken=False))
    card = core.get(card_world.sent[0]["payload"]["card_id"])
    assert not card.listening and card.deadline is not None and card.deadline - card.last_at == pytest.approx(core.WINDOW_S)


def test_a_follow_up_edit_revises_the_saved_item_and_the_push_names_only_the_row(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("Change the spelling of quiz to Kwiz", window="followup"))
    assert out["reply"] == "Title is now Kwiz night." and card_world.rows["ev-1"]["title"] == "Kwiz night"
    changed = [a["payload"] for a in card_world.sent if a["payload"].get("op") == "changed"]
    assert changed and changed[-1]["fields"] == ["title"] and "Kwiz" not in repr(card_world.sent)


def test_a_new_wake_word_closes_the_card_and_takes_the_ordinary_path(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("Change the spelling of quiz to Kwiz", window=""))
    assert out["reply"] != "Title is now Kwiz night." and card_world.rows["ev-1"]["title"] == "Quiz night"
    assert _ops(card_world)[-1] == "close"


def test_another_voice_in_the_window_is_refused(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    for words in ("Change the spelling of quiz to Kwiz", "undo"):
        out = asyncio.run(_turn(words, claim=None, window="followup"))
        assert out["reply"] == core.NOT_YOURS_LINE, words
    assert card_world.rows["ev-1"]["title"] == "Quiz night" and not card_world.rows["ev-1"]["deleted"]


def test_undo_in_the_window_removes_it_by_id(card_world, monkeypatch):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("undo that", window="followup"))
    assert out["reply"] == pec.REMOVED_LINE and card_world.rows["ev-1"]["deleted"] and _ops(card_world)[-1] == "removed"


def test_a_forget_while_the_added_line_is_made_says_only_the_neutral_line(card_world, monkeypatch):
    """Control: without the forget the line names the event (previous tests). The card closes; the row is the member's like
    any other (main's own spoken create leaves the same row)."""
    import forget_redact

    monkeypatch.setenv(pec.ENV, "1")
    real = voice_tts.synthesize

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").startswith("Added: Quiz"):
            forget_redact.clear_calendar_memo(OWNER)
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)

    async def scene_():
        out = await _turn(f"{TRIGGER} please")
        if core._TASKS:
            await asyncio.gather(*list(core._TASKS), return_exceptions=True)
        return out

    out = asyncio.run(scene_())
    assert out["reply"] == core.OK_LINE and _ops(card_world)[-1] == "close" and card_world.erased == []


def test_a_forget_while_an_edits_line_is_made_says_only_the_neutral_line(card_world, monkeypatch):
    import forget_redact

    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    real = voice_tts.synthesize

    async def _synth(payload, caller=None):
        if payload.get("text") == "Title is now Kwiz night.":
            forget_redact.clear_calendar_memo(OWNER)
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    out = asyncio.run(_turn("Change the spelling of quiz to Kwiz", window="followup"))
    assert out["reply"] == core.OK_LINE


def test_the_card_exists_before_zoe_speaks_and_nothing_is_queued_in_ui_actions(card_world, monkeypatch):
    """The card is registered (so a forget reaches it) before the first word is synthesized, and the add never touches the
    stored ui_action queue (``_broadcast_action_form_panel`` is the only path there). Control: flag off queues main's form."""
    import ui_orchestrator

    monkeypatch.setenv(pec.ENV, "1")
    queued: list = []

    async def _enqueue(*a, **k):
        queued.append(k)

    monkeypatch.setattr(ui_orchestrator, "enqueue_ui_action", _enqueue)
    seen: list = []
    real = voice_tts.synthesize

    async def _synth(payload, caller=None):
        seen.append(len(core._CARDS))
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    asyncio.run(_turn(f"{TRIGGER} please"))
    assert seen and seen[0] == 1 and queued == [] and card_world.forms == []


def _forget_kinds(kind):
    """What lands while "Added: ..." is made. Each stamps the card module the way the real forget does
    (``forget_redact.clear_calendar_memo``); an entity forget writes its tombstone and ledger entry FIRST, as
    ``intent_router`` memory_forget_entity does."""
    import forget_redact
    import memory_forgotten
    import memory_tombstones
    import user_erase_gate as gate

    async def run():
        if kind == "member_erase":
            gate._generation[OWNER] = gate.generation(OWNER) + 1
        elif kind == "matching_tombstone":
            memory_tombstones.add(OWNER, "quiz")                     # names the event's title
        elif kind == "matching_ledger":
            await memory_forgotten.add(OWNER, "quiz")
        elif kind == "matching_words":
            await memory_forgotten.add(OWNER, "zzqcal")              # names the turn's own words
        elif kind == "unrelated":
            memory_tombstones.add(OWNER, "shed")
            await memory_forgotten.add(OWNER, "shed")
        forget_redact.clear_calendar_memo(OWNER)
    return run


@pytest.fixture
def ledger(monkeypatch):
    import memory_forgotten
    import memory_tombstones

    monkeypatch.setenv(memory_forgotten.SALT_ENV, "invented-test-salt-for-the-card-0123456789")
    memory_forgotten.reset_state()
    memory_forgotten.set_backend(memory_forgotten.MemoryBackend())
    monkeypatch.setattr(memory_tombstones, "_tombstones", {})
    yield
    memory_forgotten.set_backend(None)
    memory_forgotten.reset_state()


@pytest.mark.parametrize("kind,dropped", [
    ("unrelated", False), ("matching_tombstone", True), ("matching_ledger", True), ("matching_words", True),
    ("member_erase", True),
])
def test_only_a_forget_about_the_turn_drops_its_history(card_world, monkeypatch, ledger, kind, dropped):
    """A forget lands while "Added: ..." is made: the line names nothing either way. The chat save and the memory passes are
    dropped only when the forget is about this turn: a member erase, or an entity forget whose name is in the event's title or
    the turn's words (the forget's own matcher: tombstone, then the salted ledger). An unrelated entity forget ("the shed")
    keeps the turn. Control: no forget -> both scheduled. Negative control: ``test_the_old_any_forget_rule_drops_an_unrelated_turn``."""
    monkeypatch.setenv(pec.ENV, "1")
    saved, mined = [], []

    async def _save(*a, **k):
        saved.append(a)

    def _passes(*a, **k):
        mined.append(a)
        return asyncio.sleep(0)

    monkeypatch.setattr(voice_tts, "_schedule_voice_chat_save", _save)
    monkeypatch.setattr(voice_tts, "_run_voice_memory_passes", _passes)
    asyncio.run(_turn(f"{TRIGGER} please"))
    assert saved and mined                                            # control: the ordinary turn is stored and mined
    saved.clear(), mined.clear()
    real = voice_tts.synthesize
    forget = _forget_kinds(kind)

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").startswith("Added: Quiz"):
            await forget()
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    out = asyncio.run(_turn(f"{TRIGGER} again please"))
    assert out["reply"] == core.OK_LINE                               # the line names nothing either way
    if dropped:
        assert saved == [] and mined == []
    else:
        assert len(saved) == 1 and len(mined) == 1 and "Quiz" not in repr(saved)      # kept, and the kept reply names nothing


def _forget_while(monkeypatch, line, words):
    """The forget route's exit runs (what every finished topic, fact, note or last-turn forget does) while ``line`` is being made."""
    import forget_route

    real = voice_tts.synthesize

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").startswith(line):
            await forget_route._clean_surfaces(OWNER, [words])
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)


@pytest.mark.parametrize("words,named,dropped", [("the quiz", True, True), ("zzqcal", False, True), ("the shed", False, False)])
def test_a_finished_topic_forget_while_the_added_line_is_made(card_world, monkeypatch, words, named, dropped):
    """The line and the card go when the item names it; the turn is not stored when the item or its words do. Anything else is as usual."""
    monkeypatch.setenv(pec.ENV, "1")
    saved, mined = [], []

    async def _save(*a, **k):
        saved.append(a)

    def _passes(*a, **k):
        mined.append(a)
        return asyncio.sleep(0)

    monkeypatch.setattr(voice_tts, "_schedule_voice_chat_save", _save)
    monkeypatch.setattr(voice_tts, "_run_voice_memory_passes", _passes)
    _forget_while(monkeypatch, "Added: Quiz", words)
    out = asyncio.run(_turn(f"{TRIGGER} please"))
    assert (out["reply"] == core.OK_LINE) is named and out["reply"].startswith("Added: Quiz") is not named
    assert [c.closed for c in core._CARDS.values()] == [named]
    assert all(c.deadline is not None for c in core._CARDS.values() if not c.closed)      # a card left open was shown: it has its clock
    assert (saved == [] and mined == []) is dropped


@pytest.mark.parametrize("words,said", [("kwiz night", core.OK_LINE), ("the shed", "Title is now Kwiz night.")])
def test_a_finished_topic_forget_while_an_edits_line_is_made(card_world, monkeypatch, words, said):
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    _forget_while(monkeypatch, "Title is now Kwiz night.", words)
    assert asyncio.run(_turn("Change the spelling of quiz to Kwiz", window="followup"))["reply"] == said


def test_the_old_any_forget_rule_drops_an_unrelated_turn(card_world, monkeypatch, ledger):
    """Negative control: with the old rule (any forget since the mark drops the turn) the unrelated forget loses the turn."""
    monkeypatch.setenv(pec.ENV, "1")
    saved: list = []

    async def _save(*a, **k):
        saved.append(a)

    async def _any(s, texts):
        return core.forgot_since(s) or await core.member_erased_since(s)

    monkeypatch.setattr(voice_tts, "_schedule_voice_chat_save", _save)
    monkeypatch.setattr(voice_tts, "_run_voice_memory_passes", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(core, "forget_touches", _any)
    real = voice_tts.synthesize
    forget = _forget_kinds("unrelated")

    async def _synth(payload, caller=None):
        if str(payload.get("text") or "").startswith("Added: Quiz"):
            await forget()
        return await real(payload, caller=caller)

    monkeypatch.setattr(voice_tts, "synthesize", _synth)
    asyncio.run(_turn(f"{TRIGGER} please"))
    assert saved == []                                                 # the old rule: the unrelated forget dropped the turn


def test_a_typed_turn_or_a_wake_ends_or_extends_a_voice_card_through_the_real_routes(card_world, monkeypatch):
    """The real ``voice_command`` closes the voice card on a typed (no-window) turn about something else; the real
    ``/api/voice/wake`` extends an open one. Control: without the card flag nothing is noted."""
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    card = core.get(card_world.sent[0]["payload"]["card_id"])
    card.deadline = before = time.monotonic() + 0.5
    try:
        asyncio.run(voice_tts.voice_wake({"panel_id": PANEL}, caller={"source": "device", "panel_id": PANEL,
                                                                      "user_id": "voice-daemon"}))
    except BaseException:  # noqa: BLE001 - the ack audio is not what is tested here
        pass
    assert card.deadline > before + core.LISTEN_IDLE_S - 2           # extended from the wake (its ack audio takes a moment)
    asyncio.run(_turn("what time is it", spoken=False))
    assert card.closed


def test_close_the_window_dismisses_the_card_and_keeps_the_event(card_world, monkeypatch):
    """"close the window" / "dismiss the panel" in the follow-up window: the CARD goes, the saved event stays. Control: "cancel
    that" still removes it (``test_undo_in_the_window_removes_it_by_id`` for "undo")."""
    monkeypatch.setenv(pec.ENV, "1")
    asyncio.run(_turn(f"{TRIGGER} please"))
    out = asyncio.run(_turn("close the window", window="followup"))
    assert out["reply"] == core.OK_LINE and not card_world.rows["ev-1"]["deleted"] and _ops(card_world)[-1] == "close"
    asyncio.run(_turn(f"{TRIGGER} again please"))
    out = asyncio.run(_turn("cancel that", window="followup"))
    assert out["reply"] == pec.REMOVED_LINE and card_world.rows["ev-2"]["deleted"]
