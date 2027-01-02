"""A forget instruction comes before everything that could take the words as the ANSWER to something open (#3156, round 4).

The hole: with the just-added item card open on a panel, its spelling parser ran before the forget route, so a claimed forget was read as a
spelling and nothing was forgotten. The same was true of every other open context: a form, a waiting confirmation, a question Zoe had
asked, a note she had just named. Two pins, for the spoken lane, both typed lanes and the shared core:

* behaviour: each open context is opened in turn, with a handler that would take ANY words. The forget still reaches the route, and other
  words still reach the open context;
* structure: every ``return`` that stands before the forget check is listed below with its reason. A new one fails until it is listed.

Invented people and facts only."""
from __future__ import annotations

import ast
import asyncio
import pathlib
import sys
import time
import types

import pytest

import ask_when_ambiguous
import conversation_feedback
import expert_dispatch
import fast_tiers
import forget_route
import intent_router
import memory_provenance as mp
import panel_form_state
import provenance_answers
from routers import chat as chat_mod
from routers import voice_tts as vt
from test_forget_route import DEVICE, LANES, LAST, LIVE, NO_TARGET, WORDINGS, _by_route, _says, lanes  # noqa: F401  (lanes: fixture)

pytestmark = pytest.mark.ci_safe

OTHER = "tell me about quokkas"
TAKEN = "TAKEN BY WHAT WAS OPEN"
SERVICE = pathlib.Path(fast_tiers.__file__).resolve().parent


def _takes(value):
    async def take(*_a, **_k):
        return value
    return take


def _result(*_a, **_k):
    return expert_dispatch.DispatchResult(domain="x", reply=TAKEN, intent="x", tier="x")


# ── the spoken lane: what can be open on a panel ───────────────────────────────

def _item_card(rig, mp_, words):
    mp_.setattr(vt._pec, "enabled", lambda: True)
    mp_.setattr(vt._pic, "note_turn", lambda *a, **k: None)
    mp_.setattr(vt._pic, "spoken", _takes(vt._pic.Spoken(TAKEN, "c1")))
    return TAKEN


def _form(rig, mp_, kind="shopping_list"):
    mp_.setattr(panel_form_state, "_ACTIVE_FORMS", {})
    panel_form_state.set_active_form(rig.panel, kind, {}, owner_user_id=rig.user)


def _form_cancel(rig, mp_, words):
    _form(rig, mp_)
    mp_.setattr(vt, "_is_form_cancel_command", lambda _t: True)
    return "Okay, cancelled."


def _form_confirm(rig, mp_, words):
    _form(rig, mp_)
    mp_.setattr(vt, "_is_form_cancel_command", lambda _t: False)
    mp_.setattr(vt, "_is_form_confirm_command", lambda _t: True)
    return "List saved."


def _form_field(rig, mp_, words):
    _form(rig, mp_, "calendar_event")
    mp_.setattr(vt, "_parse_voice_form_field", lambda _t, _k: {"location": "Lunbridge"})
    return "Location set to Lunbridge."


def _pending(rig, mp_, decision, **extra):
    real = intent_router.execute_intent

    async def execute(intent, user_id, **kw):
        return TAKEN if intent.name == "list_add" else await real(intent, user_id, **kw)

    mp_.setattr(intent_router, "execute_intent", execute)
    mp_.setattr(vt, "_pending_decision", lambda _t: decision)
    vt._PENDING_CONFIRMATIONS[rig.panel] = {"intent_name": "list_add", "slots": {"item": "milk"}, "expire_at": time.monotonic() + 60,
                                            "user_id": rig.user, "speaker": rig.user, **extra}


def _pending_yes(rig, mp_, words):
    _pending(rig, mp_, "yes")
    return TAKEN


def _pending_no(rig, mp_, words):
    _pending(rig, mp_, "no")
    return "Okay, cancelled."


VOICE_OPEN = {"the just-added item card": _item_card, "a form, cancel": _form_cancel, "a form, confirm": _form_confirm,
              "a form, a field": _form_field, "a waiting write, yes": _pending_yes, "a waiting write, no": _pending_no}


@pytest.mark.parametrize("text", [LIVE, "forget that", "actually, forget everything I told you about Yorrin"])
@pytest.mark.parametrize("what", list(VOICE_OPEN))
def test_nothing_open_on_the_panel_takes_a_forget(lanes, monkeypatch, what, text):  # noqa: F811
    rig, ran = lanes
    VOICE_OPEN[what](rig, monkeypatch, text)
    _by_route(_says(rig, "voice", text), "HANDLER REPLY")
    assert len(ran) == 1


@pytest.mark.parametrize("what", list(VOICE_OPEN))
def test_control_other_words_still_reach_what_is_open_on_the_panel(lanes, monkeypatch, what):  # noqa: F811
    rig, ran = lanes
    said = VOICE_OPEN[what](rig, monkeypatch, OTHER)
    out = _says(rig, "voice", OTHER)
    assert out.reply == said and not out.brain_reached and ran == []


def test_a_real_form_parser_would_have_taken_it(lanes, monkeypatch):  # noqa: F811
    """No stand-in: "delete everything ..." with the shopping list open was the item "everything ..." taken off the list."""
    rig, ran = lanes
    _form(rig, monkeypatch)
    text = "delete everything I told you about Yorrin"
    assert vt._parse_voice_form_field(text, "shopping_list") == {"remove": "everything i told you about yorrin"}
    _by_route(_says(rig, "voice", text), "HANDLER REPLY")
    assert len(ran) == 1 and panel_form_state.is_form_active(rig.panel)
    assert _says(rig, "voice", "remove the milk").reply == "Removed the milk."


def test_the_write_that_was_waiting_is_off_after_a_forget(lanes, monkeypatch):  # noqa: F811
    rig, _ran = lanes
    _pending(rig, monkeypatch, "yes")
    _by_route(_says(rig, "voice", LIVE), "HANDLER REPLY")
    assert rig.panel not in vt._PENDING_CONFIRMATIONS and _says(rig, "voice", "yes").reply != TAKEN


def test_control_another_voices_waiting_write_is_left_alone(lanes, monkeypatch):  # noqa: F811
    rig, _ran = lanes
    _pending(rig, monkeypatch, "yes", speaker="demo_somebody_else")
    _by_route(_says(rig, "voice", LIVE), "HANDLER REPLY")
    assert rig.panel in vt._PENDING_CONFIRMATIONS


def test_a_confirmed_command_that_is_a_forget_reaches_the_route(lanes, monkeypatch):  # noqa: F811
    """"Did you mean: ...?" - "yes" makes the snapped command this turn's words, after the first check has passed."""
    import stt_snap

    rig, ran = lanes
    monkeypatch.setattr(stt_snap, "route_for", _takes(None))
    _pending(rig, monkeypatch, "yes", stt_snap_text=LIVE)
    _by_route(_says(rig, "voice", "yes"), "HANDLER REPLY")
    assert len(ran) == 1


# ── before voice_command: the two canned lines of the streamed turn ─────────────────

@pytest.mark.parametrize("canned", ["a clarification", "a conversation opener"])
@pytest.mark.parametrize("text,reaches", [(LIVE, True), (OTHER, False)])
def test_no_canned_line_of_the_streamed_turn_answers_a_forget(monkeypatch, canned, text, reaches):
    import conversation_opener
    import mishear_clarify
    from test_mishear_clarify import _app, _frames

    async def quiet(*_a, **_k):
        return 1

    import push
    monkeypatch.setattr(push.broadcaster, "broadcast", quiet)
    calls: list = []
    app = _app(monkeypatch, text, calls, stt_s=0.0)
    if canned == "a clarification":
        monkeypatch.setattr(mishear_clarify, "mode", lambda: "on")
        monkeypatch.setattr(mishear_clarify, "evaluate", lambda *_a, **_k: mishear_clarify.Decision(action="clarify", reply="Sorry?"))
    else:
        monkeypatch.setattr(conversation_opener, "conversation_opener_enabled", lambda: True)
        monkeypatch.setattr(conversation_opener, "maybe_conversation_opener", lambda _t: {"phrase": "I'm listening."})
    _frames(app)
    assert [c["text"] for c in calls] == ([text] if reaches else [])


# ── the typed lanes ────────────────────────────────────────────────

def _fast_path_off(_rig, mp_):
    mp_.setattr(chat_mod, "_INTENT_FAST_PATH_ENABLED", False)


def _settled(_rig, mp_):
    mp_.setattr(chat_mod, "_is_settled_on_question", lambda _t: True)
    mp_.setattr(chat_mod, "_settled_on_enabled", lambda: True)
    mp_.setattr(chat_mod, "_settled_on", _takes(_result()))


def _whatsapp(_rig, mp_):
    mp_.setattr(chat_mod, "_WHATSAPP_FLOW_ENABLED", True)
    mp_.setattr(chat_mod, "is_whatsapp_connect_request", lambda _t: True)


def _research(_rig, mp_):
    mp_.setattr(chat_mod, "classify_query", lambda _t: "research")
    mp_.setattr(chat_mod, "missing_brief_fields", lambda _t: ["budget"])


def _nothing(_rig, _mp):
    pass


CHAT_OPEN = {  # what -> (opens it, a forget it would have taken, other words, how other words end)
    "the capabilities text": (_nothing, "forget everything I told you about what can you do right now", "what can you do right now",
                              lambda out: out.reply.startswith("Zoe capabilities")),
    "the WhatsApp flow": (_whatsapp, "forget everything I told you about connecting whatsapp", "connect whatsapp",
                          lambda out: "WhatsApp" in out.reply + out.brain_message),
    "a research brief": (_research, LIVE, OTHER, lambda out: not out.brain_reached and out.stage.endswith(("intent", "other"))),
    "what did we settle on": (_settled, LIVE, OTHER, lambda out: out.reply == TAKEN),
    "the fast path is off": (_fast_path_off, LIVE, OTHER, lambda out: out.brain_reached),
}


@pytest.mark.parametrize("lane", ["chat", "chat_ns"])
@pytest.mark.parametrize("what", list(CHAT_OPEN))
def test_nothing_on_the_typed_lanes_takes_a_forget(lanes, monkeypatch, what, lane):  # noqa: F811
    rig, ran = lanes
    opens, text, other, ends = CHAT_OPEN[what]
    opens(rig, monkeypatch)
    _by_route(_says(rig, lane, text), "HANDLER REPLY")
    assert len(ran) == 1
    out = _says(rig, lane, other)                                                          # control
    assert ends(out) and len(ran) == 1, out


@pytest.mark.parametrize("lane", ["chat", "chat_ns"])
def test_a_forget_inside_somebody_elses_words_is_no_command(lanes, monkeypatch, lane):  # noqa: F811
    rig, ran = lanes
    monkeypatch.setattr(chat_mod.untrusted_content, "untrusted_source_in", lambda _t: "telegram")
    assert _says(rig, lane, LIVE).brain_reached and ran == []


# ── the shared core: every tier, and every question Zoe can leave open ───────────────

#: the tiers of ``_resolve_tiers`` / ``_resolve_core`` that see a turn after the forget. ``module.tier`` or a function of fast_tiers.
TIERS = ("_calendar_reask_tier", "_feedback_tier", "_qa7_conversation_tier", "voice_enrollment.tier", "named_guest_enrol.tier",
         "named_guest_clips.tier", "omi_link_tier.tier", "self_model.tier", "session_status.tier", "day_review_raise.tier",
         "transcript_check.tier", "notification_tail.tier", "panel_review_cards.tier", "_routines_tier", "intercom.tier", "home_keep_trying.tier",
         "_calc_tier",
         "_weather_place_tier", "_conversation_quality_tier", "_pull_tier", "_person_half_tier", "_identity_tier", "_ask_to_remember_tier",
         "_tier0", "provenance_answers.handle", "memories_voice.tier")


def _greedy(mp_, name):
    module, _, attr = name.rpartition(".")
    target = __import__(module) if module else fast_tiers
    is_async = asyncio.iscoroutinefunction(getattr(target, attr))
    value = TAKEN if name == "provenance_answers.handle" else _result()
    mp_.setattr(target, attr, _takes(value) if is_async else (lambda *_a, **_k: value))
    if name == "home_keep_trying.tier":
        mp_.setenv("ZOE_HOME_KEEP_TRYING", "1")
    if name == "_calendar_reask_tier":
        mp_.setattr(fast_tiers, "_take_calendar_read", lambda *_a: {"memo": 1})


@pytest.mark.parametrize("tier", TIERS)
def test_no_tier_takes_a_forget(lanes, monkeypatch, tier):  # noqa: F811
    rig, ran = lanes
    _greedy(monkeypatch, tier)
    for n, lane in enumerate(LANES, 1):
        _by_route(_says(rig, lane, LIVE), "HANDLER REPLY")
        assert len(ran) == n
    assert _says(rig, "chat", OTHER).reply == TAKEN                                        # control: it takes any other words


def test_a_reply_to_a_reminder_offer_is_not_read_into_a_forget(lanes, monkeypatch):  # noqa: F811
    rig, ran = lanes
    monkeypatch.setattr(intent_router, "reminder_offer_reply_text", _takes("remind me at 3pm"))
    for n, lane in enumerate(LANES, 1):
        _by_route(_says(rig, lane, LIVE), "HANDLER REPLY")
        assert len(ran) == n


def test_the_tier_list_is_complete():
    """STRUCTURE: every ``..._tier(...)`` / ``module.tier(...)`` the two bodies call is in ``TIERS``, or is named here."""
    first = {"_distress_tier", "_forget_turn", "_provenance_tier"}            # before the forget / the forget / its own part (tested below)
    seen = set()
    for name in ("_resolve_tiers", "resolve"):
        for fn in [n for n in _tree("fast_tiers.py").body if isinstance(n, ast.AsyncFunctionDef) and n.name == name]:
            alias = {a.asname or a.name: a.name for n in ast.walk(fn) if isinstance(n, ast.Import) for a in n.names}
            for c in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
                if isinstance(c.func, ast.Name) and (c.func.id.endswith("_tier") or c.func.id == "_tier0"):
                    seen.add(c.func.id)
                elif isinstance(c.func, ast.Attribute) and c.func.attr == "tier" and isinstance(c.func.value, ast.Name):
                    seen.add(f"{alias.get(c.func.value.id, c.func.value.id)}.tier")
    assert len(seen) > 15 and seen - first == set(TIERS) - {"provenance_answers.handle", "memories_voice.tier"}


@pytest.mark.parametrize("lane", LANES)
def test_forget_that_after_a_named_note_is_that_note(lanes, monkeypatch, lane):  # noqa: F811
    """The forget handlers' own open state: "why did you say that?" named a note, so "forget that" is that note, not the last thing said."""
    rig, ran = lanes
    gone: list = []

    async def forget_it(uid, exp, **_k):
        gone.append((uid, exp.row_id))
        return "THAT NOTE IS GONE"

    monkeypatch.setattr(provenance_answers, "forget_it", forget_it)
    mp.note_user_turn(rig.user, "why did you say that?")
    mp.mark_explained(rig.user, "row-1", text="User's niece Yorrin moved to Lunbridge")
    out = _says(rig, lane, "forget that")
    assert out.reply == "THAT NOTE IS GONE" and gone == [(rig.user, "row-1")] and ran == []
    _says(rig, lane, OTHER)
    _by_route(_says(rig, lane, "forget that"), "HANDLER REPLY")                             # control: a turn later, nothing is named
    assert len(gone) == 1 and [r[0] for r in ran] == ["memory_forget_last"]


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("awaiting", [False, True])
def test_a_new_forget_is_never_the_correction_of_the_named_note(lanes, monkeypatch, lane, awaiting):  # noqa: F811
    """"That's wrong" - "What's the right answer?" - "forget everything ..." was written INTO the note as its new value."""
    rig, ran = lanes
    fixed: list = []

    async def fix(uid, sid, text, value, exp, **_k):
        fixed.append(value)
        return TAKEN

    monkeypatch.setattr(provenance_answers, "fix", fix)
    monkeypatch.setenv("ZOE_CORRECTION_APPLY", "0")

    def named():
        mp.note_user_turn(rig.user, f"why did you say that? {len(fixed)}")
        mp.mark_explained(rig.user, "row-1", text="User's niece Yorrin moved to Lunbridge", awaiting_fix=awaiting)

    named()
    _by_route(_says(rig, lane, "actually, forget everything I told you about Yorrin"), "HANDLER REPLY")
    assert fixed == [] and len(ran) == 1
    named()
    assert _says(rig, lane, "actually, Quenby").reply == TAKEN and len(fixed) == 1             # control: a correction still is one


# (module, store, key of the member's own entry, an entry of somebody else)
QUESTIONS = [("ask_when_ambiguous", "_PENDING", ("u1", "s1"), ("u2", "s1")), ("voice_enrollment", "_PENDING", "u1", "u2"),
             ("transcript_check", "_PENDING", "s1", "s2"), ("transcript_check", "_LISTEN", "u1", "u2"),
             ("notification_tail", "_PENDING", "s1", "s2"), ("memories_voice", "_TAPS", "p1", "p2")]


@pytest.mark.parametrize("module,store,mine,theirs", QUESTIONS)
def test_a_forget_ends_the_question_zoe_had_open(monkeypatch, module, store, mine, theirs):
    monkeypatch.setattr(__import__(module), store, {mine: object(), theirs: object()})
    forget_route.end_open_questions("u1", "s1", "p1")
    assert set(getattr(sys.modules[module], store)) == {theirs}


def test_every_question_a_forget_ends_is_tested():
    assert sorted(m for m, _end in forget_route._OPEN_QUESTIONS) == sorted(q[0] for q in QUESTIONS)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("between,answered", [(LIVE, False), (None, True)])
def test_a_name_said_after_a_forget_answers_no_old_question(lanes, monkeypatch, lane, between, answered):  # noqa: F811
    """"Which Yorrin?" - a forget - "Yorrin Vance": every word is really sent, through the lane. With no forget the name IS the answer."""
    rig, ran = lanes
    monkeypatch.setenv("ZOE_ASK_WHEN_AMBIGUOUS", "1")
    two = ask_when_ambiguous.Ambiguity("person", "Yorrin", (ask_when_ambiguous.Candidate("p1", "Yorrin Vance", "niece"),
                                                            ask_when_ambiguous.Candidate("p2", "Yorrin Pell", "colleague")), "Which Yorrin?")
    session = {"chat": rig.chat_session, "chat_ns": rig.chat_ns_session, "voice": rig.voice_session}[lane]
    ask_when_ambiguous.remember(rig.user, session, "text Yorrin I'm late", two)
    if between:
        _by_route(_says(rig, lane, between), "HANDLER REPLY")
    out = _says(rig, lane, "Yorrin Vance")
    assert out.brain_reached and ("I'm late" in out.brain_message) is answered and len(ran) == int(bool(between)), out.brain_message


@pytest.mark.parametrize("lane", LANES)
def test_the_distress_hand_off_still_comes_first(lanes, monkeypatch, lane):  # noqa: F811
    import distress_handoff

    rig, ran = lanes
    monkeypatch.setattr(distress_handoff, "handle", _takes("PLEASE TALK TO SOMEONE"))
    assert _says(rig, lane, LIVE).reply == "PLEASE TALK TO SOMEONE" and ran == []


def test_the_distress_hand_off_comes_before_the_pin(lanes, monkeypatch):  # noqa: F811
    import distress_handoff

    rig, ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    monkeypatch.setattr(vt, "_request_voice_identity_challenge", _takes({"reply": "PIN"}))
    turn = {"text": LIVE, "panel_id": rig.panel, "session_id": "s"}
    caller = {**DEVICE, "panel_id": rig.panel}
    assert asyncio.run(vt.voice_command(turn, caller, stream=False, db=rig.db))["reply"] == "PIN"
    monkeypatch.setattr(distress_handoff, "handle", _takes("PLEASE TALK TO SOMEONE"))
    assert asyncio.run(vt.voice_command(turn, caller, stream=False, db=rig.db))["reply"] == "PLEASE TALK TO SOMEONE" and ran == []


def test_no_forget_is_also_a_verdict_on_the_last_answer():
    """The forget comes before the feedback tier, so nothing is lost by skipping it."""
    assert [t for t in [*WORDINGS, *LAST, *NO_TARGET] if conversation_feedback.classify(t)] == []
    assert conversation_feedback.classify("that was wrong")


# ── the guard: no new early return before the forget check ────────────────────────

def _tree(path: str, source: str = "") -> ast.Module:
    return ast.parse(source or (SERVICE / path).read_text(encoding="utf-8"))


def _returns_before(tree: ast.Module, func: str, check: str) -> list:
    """The condition of every ``return`` of ``func`` that stands before its first call of ``check``, and every ``raise`` (nested functions
    are not its own)."""
    fn = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func][-1]
    found, at = [], []

    def walk(node, why):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            return
        if isinstance(node, ast.Call) and check in (getattr(node.func, "id", None), getattr(node.func, "attr", None)):
            at.append(node.lineno)
        if isinstance(node, ast.Return):
            found.append((node.lineno, why))
        if isinstance(node, ast.Raise):
            found.append((node.lineno, "raise " + (ast.unparse(node.exc) if node.exc else "")))
        if isinstance(node, ast.If):
            walk(node.test, why)
            for n in node.body:
                walk(n, ast.unparse(node.test))
            for n in node.orelse:
                walk(n, "not: " + ast.unparse(node.test))
            return
        if isinstance(node, ast.ExceptHandler):
            why = "except " + (ast.unparse(node.type) if node.type else "")
        for n in ast.iter_child_nodes(node):
            walk(n, why)

    for n in fn.body:
        walk(n, "always")
    assert at, f"{func} no longer calls {check}"
    return [why for line, why in sorted(found) if line < min(at)]


NO_AUDIO = {
    "raise HTTPException(status_code=400, detail='audio_base64 is required')": "no words: no audio",
    "raise HTTPException(status_code=400, detail='invalid base64 audio')": "no words: unreadable audio",
    "raise HTTPException(status_code=500, detail=f'Transcription failed: {exc}')": "no words: the transcription failed",
}

#: (file, function, the forget check) -> {condition of an early return before it: why it may come before a forget}
MAY_COME_FIRST = {
    ("routers/voice_tts.py", "voice_command", "_claimed_forget"): {
        "raise HTTPException(status_code=400, detail='text is required')": "no words",
        "_two_out is not None": "two requests in one utterance: each part is its own turn here, and a forget is never split",
        "_vs_decision is not None and _vs_decision.lock": "stop: lock / sign me out",
        "_su_reason": "identity: the PIN step-up; the held words are replayed through here once the PIN is in",
    },
    ("routers/voice_tts.py", "voice_turn", "voice_command"): {
        **NO_AUDIO,
        "not transcript": "no words",
        "await _window_speaker_drop(payload, caller, transcript, panel_id, route='turn') is not None": "identity: not the member's voice",
    },
    ("routers/voice_tts.py", "voice_turn_stream", "voice_command"): {
        **NO_AUDIO,
        "raise HTTPException(status_code=400, detail='turn_id is required for a speculative turn')": "no words yet: a malformed request",
        "raise HTTPException(status_code=409, detail='speculative turn_id is already active')": "no words yet: the same turn twice",
        "_spec_gate is not None": "no words: a speculative turn that heard nothing",
        "_repair is not None": "no words: asks for them again",
        "not transcript": "no words",
        "_would_drop is not None": "identity / unfinished sentence, asked for a speculative turn: the full recording runs again",
        "_gate is not None": "identity: not the member's voice, not said to Zoe, or a sentence cut in the middle",
        "_mc_audio": "\"Sorry, what was that?\": never for a forget (tested above)",
        "_fast_ack": "\"let's talk\" / \"that's all\": never for a forget (tested above)",
    },
    ("routers/chat.py", "chat_stream_generator", "_forget_first"): {"not approved": "identity: an approval token that is not valid"},
    ("routers/chat.py", "chat", "_forget_first"): {
        "not message": "no words",
        "stream": "the streamed lane, listed on its own",
        "except asyncio.TimeoutError": "nothing ran: another turn of this conversation is still going",
        "not approved": "identity: an approval token that is not valid",
    },
    ("fast_tiers.py", "_resolve_tiers", "_forget_turn"): {
        "kwargs.get('phase') == ('domain' if claimed else 'forget')": "the caller asked for the half that is not a forget, or the reverse",
        "kwargs.get('phase') == 'domain' and await _offer_reply_deferred()": "a forget has already left on the line above",
        "answered is not None": "safety: the distress hand-off",
    },
}


@pytest.mark.parametrize("where", list(MAY_COME_FIRST), ids=lambda w: w[1])
def test_no_unlisted_return_comes_before_the_forget_check(where):
    path, func, check = where
    found = _returns_before(_tree(path), func, check)
    assert sorted(found) == sorted(MAY_COME_FIRST[where]), "a new early return needs a reason here, or must move below the forget check"


@pytest.mark.parametrize("path,func,check,line", [
    ("routers/voice_tts.py", "voice_command", "_claimed_forget", "    _forget_out = await _claimed_forget()\n"),
    ("routers/chat.py", "chat", "_forget_first", "            _forgot = await _forget_first("),
    ("fast_tiers.py", "_resolve_tiers", "_forget_turn", "        if claimed:\n            return await _forget_turn(")])
def test_the_guard_sees_a_new_early_return(path, func, check, line):
    source = (SERVICE / path).read_text(encoding="utf-8")
    pad = " " * (len(line) - len(line.lstrip()))
    added = source.replace(line, f"{pad}if new_card_open:\n{pad}    return {{}}\n{line}", 1)
    assert added != source and "new_card_open" in _returns_before(_tree(path, added), func, check)
