"""A forget instruction is answered by the forget route, never by the brain (#3156).

Live, 4 of 4: "forget everything I told you about <Name>" matched neither forget pattern, became an ordinary brain turn, and the model
said the notes were gone with nothing removed. Pinned here, on the REAL lanes (``lane_parity_rig``: typed stream, typed non-stream,
spoken) down to the brain's transport: every forget wording x resolvable / unresolvable target ends at tier ``forget_route`` and the
brain is not entered; every wording that is deliberately NOT a command goes where it went before. Invented people and facts only."""
from __future__ import annotations

import asyncio

import pytest

import fast_tiers
import forget_route
import forget_topic
import intent_router
import memory_service
import turn_forget
from lane_parity_rig import Rig
from test_forget_reworded_entity import A, B, FAR, NEAR, _packet, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

LIVE = "forget everything I told you about Yorrin"
FACT = "User's niece Yorrin moved to Lunbridge last year"
LANES = ("chat", "chat_ns", "voice")
VETO = {"domain": "chat", "gated": True, "reason": "chat_top", "head_top": "chat", "head_conf": 0.9}

#: wording -> the slot that carries what is forgotten
WORDINGS = {
    LIVE: "name",
    "forget all I told you about Yorrin": "name",
    "forget anything I said about Yorrin": "name",
    "please forget everything that I’ve ever told you about Yorrin.": "name",
    "forget everything you have about Yorrin": "name",
    "delete everything I mentioned about Yorrin": "name",
    "forget what I told you about Yorrin": "name",
    "forget everything about Yorrin": "name",
    "can you forget everything I told you about Yorrin?": "name",
    "could you forget what I mentioned about my niece Yorrin?": "topic",
    "forget everything I told you about my niece Yorrin": "topic",
    "forget everything I told you about the garden shed": "topic",
    "forget everything I told you about Yorrin, please": "name",
    "forget that Yorrin moved to Lunbridge": "topic",
    "forget everything I told you about the best flights to compare": "topic",     # reads as research on its own
}
LAST = ["forget that", "please forget what I just said", "could you forget that?", "no, don't remember that! forget that"]
NO_TARGET = {
    "forget everything about her": forget_route.WHO_REPLY,
    "forget what I said about him": forget_route.WHO_REPLY,
    "forget everything I told you": forget_route.EVERYTHING_REPLY,
    "forget everything about me": forget_route.EVERYTHING_REPLY,
    "can you forget everything you know about me?": forget_route.EVERYTHING_REPLY,
}
#: deliberately not a command for this route: routed exactly as before
NOT_COMMANDS = [
    "forget it", "forget about it", "forget all about it", "forget about my day", "never mind", "forget about dinner", "forget about Yorrin",
    "delete that", "scrap that", "oh forget that, what's the weather",
    "don't forget to call Yorrin", "don't forget what I told you about Yorrin",
    "did you forget what I told you about Yorrin?", "what did you forget about Yorrin", "can you forget things?",
    "how do I make you forget something?", "I forgot what I told you about Yorrin",
    "I keep forgetting everything I told you about Yorrin", "my mum said forget everything about Yorrin",
    "don't let me forget everything I told you about Yorrin",
    "forget the milk", "remove the milk from the shopping list", "delete the reminder about Yorrin", "cancel that",
    "forget my voice", "forget Yorrin", "forget everything",
]


@pytest.fixture
def lanes(monkeypatch):
    """The real lanes over the rig; the forget handlers are recorded stand-ins and the router head vetoes every keyword claim."""
    rig = Rig(user="demo_forget_route").install(monkeypatch, flags={"ZOE_INTENT_ROUTER_GATE": "1"})
    ran: list = []
    real = intent_router.execute_intent

    async def execute(intent, user_id, **kw):
        if intent.name in forget_route._FORGET_INTENTS:
            ran.append((intent.name, dict(intent.slots or {}), user_id))
            return "HANDLER REPLY"
        return await real(intent, user_id, **kw)

    from routers import chat as chat_mod

    import semantic_router

    monkeypatch.setattr(intent_router, "execute_intent", execute)
    monkeypatch.setattr(chat_mod, "execute_intent", execute)
    monkeypatch.setattr(semantic_router, "head_verdict", lambda _t: VETO)
    return rig, ran


def _says(rig, lane, text):
    return asyncio.run(getattr(rig, lane)(text))


def _by_route(out, reply) -> None:
    assert out.reply == reply and not out.brain_reached, out
    assert out.stage.startswith("tier:forget_route:"), out.stage


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", list(WORDINGS))
def test_a_forget_instruction_reaches_the_handler_not_the_brain(lanes, lane, text):
    rig, ran = lanes
    _by_route(_says(rig, lane, text), "HANDLER REPLY")
    assert [(n, set(s), u) for n, s, u in ran] == [("memory_forget_entity", {WORDINGS[text]}, rig.user)]


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", LAST)
def test_a_retraction_reaches_the_handler_not_the_brain(lanes, lane, text):
    rig, ran = lanes
    _by_route(_says(rig, lane, text), "HANDLER REPLY")
    assert ran == [("memory_forget_last", {}, rig.user)]


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", list(NO_TARGET))
def test_a_forget_that_names_nothing_is_asked_about_and_changes_nothing(lanes, lane, text):
    rig, ran = lanes
    _by_route(_says(rig, lane, text), NO_TARGET[text])
    assert ran == []


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("broken", ["raises", "says nothing"])
def test_a_handler_that_fails_is_said_and_never_falls_to_the_brain(lanes, monkeypatch, lane, broken):
    rig, _ran = lanes

    async def execute(*_a, **_k):
        if broken == "raises":
            raise RuntimeError("down")
        return None

    monkeypatch.setattr(intent_router, "execute_intent", execute)
    _by_route(_says(rig, lane, LIVE), forget_topic.UNFINISHED_REPLY)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("broken", ["distress_handoff.handle", "memory_provenance.note_user_turn"])
def test_what_runs_before_the_route_raises_and_the_forget_is_still_answered(lanes, monkeypatch, lane, broken):
    """The two steps every lane really takes before ``answer``: the distress hand-off and the provenance count."""
    rig, ran = lanes
    raised: list = []

    def boom(*_a, **_k):
        raised.append(broken)
        raise RuntimeError("down")

    monkeypatch.setattr(broken, boom)
    _by_route(_says(rig, lane, LIVE), "HANDLER REPLY")
    assert len(ran) == 1 and raised


def test_a_step_up_that_cannot_be_recorded_is_still_asked_for(lanes, monkeypatch):
    """The record used to sit inside the decision: it failed, and a voice nobody could place was answered as a guest."""
    from routers import voice_tts as vt

    rig, ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")

    async def challenge(**_kw):
        return {"ok": True, "reply": "PIN?", "status": "auth_required"}

    monkeypatch.setattr(vt, "_request_voice_identity_challenge", challenge)
    raised: list = []

    def boom(*_a, **_k):
        raised.append(1)
        raise RuntimeError("down")

    monkeypatch.setattr("guest_policy.record_policy_decision", boom)
    out = asyncio.run(vt.voice_command({"text": LIVE, "panel_id": rig.panel, "session_id": "s"}, {**DEVICE, "panel_id": rig.panel}, stream=False, db=rig.db))
    assert raised and out["status"] == "auth_required" and ran == []
    _by_route(_says(rig, "voice", LIVE), "HANDLER REPLY")                     # and a known member is still let through
    assert [u for _n, _s, u in ran] == [rig.user] and len(raised) == 2


@pytest.mark.parametrize("ask", [LIVE, "what did I tell you about my mother"])
def test_a_step_up_that_cannot_be_opened_is_a_refusal_never_a_guest(lanes, monkeypatch, ask):
    from routers import voice_tts as vt

    rig, ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")

    async def boom(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(vt, "_request_voice_identity_challenge", boom)
    monkeypatch.setattr(vt, "synthesize", boom)
    out = asyncio.run(vt.voice_command({"text": ask, "panel_id": rig.panel, "session_id": "s"}, {**DEVICE, "panel_id": rig.panel}, stream=False, db=rig.db))
    assert out["status"] == "auth_unavailable" and out["audio_base64"] is None and ran == [] and rig.brain_calls == []


@pytest.mark.parametrize("broken", ["record", "speech"])
def test_a_blocked_role_stays_blocked_when_the_refusal_cannot_be_recorded_or_spoken(lanes, monkeypatch, broken):
    import voice_scope
    from routers import voice_tts as vt

    rig, _ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    text = "tell me about quokkas"
    assert _says(rig, "voice", text).brain_reached                            # control: allowed, it is the brain's
    before, spoken = len(rig.brain_calls), vt.synthesize

    async def no(*_a, **_k):
        return False

    async def mute(payload, *_a, **_k):
        if "blocked" in payload["text"]:
            raise RuntimeError("down")
        return await spoken(payload)

    def unrecorded(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr("guest_policy.can_use_voice_intent", no)
    monkeypatch.setattr(voice_scope, "classify", lambda *_a: voice_scope.ScopeDecision("public", "x", "note_create"))
    if broken == "record":
        monkeypatch.setattr("guest_policy.record_policy_decision", unrecorded)
    else:
        monkeypatch.setattr(vt, "synthesize", mute)
    assert "blocked for this role" in _says(rig, "voice", text).reply and len(rig.brain_calls) == before


def test_with_the_experts_switched_off_a_forget_is_still_answered(lanes, monkeypatch):
    rig, ran = lanes
    asked: list = []
    monkeypatch.setattr("expert_dispatch.is_enabled", lambda: bool(asked.append(1)))
    _by_route(_says(rig, "chat", LIVE), "HANDLER REPLY")
    assert len(ran) == 1
    asked.clear()
    assert _says(rig, "chat", "tell me about quokkas").brain_reached and asked                # control: the switch does stop other words


@pytest.mark.parametrize("text", NOT_COMMANDS)
def test_what_is_not_a_command_is_not_claimed(text):
    assert forget_route.decide(text) is None


def test_the_brain_is_still_reached_by_a_turn_that_is_not_a_command(lanes):
    """The control for every "the brain was not entered" above."""
    rig, ran = lanes
    for lane in LANES:
        assert _says(rig, lane, "did you forget what I told you about Yorrin?").brain_reached
    assert ran == []


def test_every_detected_instruction_is_claimed_or_listed():
    """STRUCTURE: over this file's whole table the detector and the route agree, but for the shapes named here and the two ``decide`` adds."""
    import forget_topic
    from conversation_cues import strip_command_filler

    before = {"forget about it", "forget all about it", "forget about my day", "forget about dinner", "forget about Yorrin", "delete that", "scrap that",
              "oh forget that, what's the weather"}
    table = [*WORDINGS, *LAST, *NO_TARGET, *NOT_COMMANDS]
    assert {t for t in table if turn_forget.is_forget_instruction(t) and forget_route.decide(t) is None} == before
    added = {t for t in table if forget_route.decide(t) is not None and not turn_forget.is_forget_instruction(t)}
    bare = {t: strip_command_filler(t) for t in added}                         # said politely, or with nothing to look up
    assert "could you forget that?" in added and "forget everything I told you" in added
    assert all(forget_topic.no_target(b) or (b != t and turn_forget.is_forget_instruction(b)) for t, b in bare.items())


#: about something a card, a keyword or a public answer of the spoken lane also knows
DOMAIN_WORDS = ["the shopping list", "my calendar", "my reminders", "the weather", "the kitchen lights", "the timer", "my notes", "the news"]


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("about", DOMAIN_WORDS)
def test_no_card_or_keyword_answers_a_forget_first(lanes, lane, about):
    """"... about the shopping list" was answered by the spoken lane's list card, and nothing was forgotten (review of #3172)."""
    rig, ran = lanes
    rig.skybridge_reads_the_fake_db()
    _by_route(_says(rig, lane, f"forget everything I told you about {about}"), "HANDLER REPLY")
    assert [(n, u) for n, _s, u in ran] == [("memory_forget_entity", rig.user)]


def test_control_the_veto_is_real_without_the_route_it_sends_the_forget_to_the_brain(lanes, monkeypatch):
    """The head is asked only when the route claims nothing, so every test above is passed by the route alone."""
    import semantic_router

    rig, ran = lanes
    text = "can you forget everything I told you about Yorrin?"             # polite: the gate's own explicit-forget reading misses it
    asked: list = []
    monkeypatch.setattr(semantic_router, "head_verdict", lambda t: asked.append(t) or VETO)
    _by_route(_says(rig, "chat", text), "HANDLER REPLY")
    assert asked == [] and len(ran) == 1
    monkeypatch.setattr(forget_route, "decide", lambda _t: None)
    assert _says(rig, "chat", text).brain_reached and asked and len(ran) == 1


@pytest.mark.parametrize("text", [LIVE, "forget everything I told you about the shopping list", "could you forget that?"])
@pytest.mark.parametrize("known", [False, True])
def test_the_scope_gate_still_comes_before_the_forget(lanes, monkeypatch, text, known):
    from routers import voice_tts as vt

    rig, ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    asked: list = []

    async def challenge(**kw):
        asked.append(kw["text"])
        return {"ok": True, "reply": "PIN?", "status": "auth_required"}

    monkeypatch.setattr(vt, "_request_voice_identity_challenge", challenge)
    if known:
        _by_route(_says(rig, "voice", text), "HANDLER REPLY")
        assert asked == [] and [u for _n, _s, u in ran] == [rig.user]
    else:
        caller = {"source": "device", "user_id": "family-admin", "role": "voice-daemon", "panel_id": rig.panel}
        out = asyncio.run(vt.voice_command({"text": text, "panel_id": rig.panel, "session_id": "s"}, caller, stream=False, db=rig.db))
        assert out["reply"] == "PIN?" and asked == [text] and ran == []


DEVICE = {"source": "device", "user_id": "family-admin", "role": "voice-daemon"}
DENIED = ("memory_forget_entity", "memory_forget_last")


def _role_denies_forgetting(rig, monkeypatch) -> None:
    """The stored matrix of EVERY role denies both forget intents; the real policy code reads it."""
    import json

    import guest_policy

    real, matrix = rig.db.execute, json.dumps({"voice_intents": {i: False for i in DENIED}})

    def execute(sql, *args):
        if "role_capability_matrix" in sql:
            class Row:
                async def fetchone(self):
                    return {"matrix_json": matrix}

            async def one():
                return Row()
            return one()
        return real(sql, *args)

    monkeypatch.setattr(rig.db, "execute", execute)
    for role in ("user", "admin"):
        for intent in DENIED:
            assert asyncio.run(guest_policy.can_use_voice_intent(rig.db, {"user_id": rig.user, "role": role}, intent)) is False
    assert asyncio.run(guest_policy.can_use_voice_intent(rig.db, {"user_id": rig.user, "role": "user"}, "note_create")) is True


@pytest.fixture
def denied(lanes, monkeypatch):
    """The scope gate on, a role that may not forget, and the PIN challenge recorded."""
    from routers import voice_tts as vt

    rig, ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    _role_denies_forgetting(rig, monkeypatch)
    asked: list = []

    async def challenge(**kw):
        asked.append(kw["text"])
        return {"ok": True, "reply": "PIN?", "status": "auth_required"}

    monkeypatch.setattr(vt, "_request_voice_identity_challenge", challenge)
    return rig, ran, asked


CLAIMED = [LIVE, "could you forget that?", "forget everything I told you about the shopping list"]


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", CLAIMED)
def test_no_role_setting_blocks_a_members_forget(denied, lane, text):
    rig, ran, asked = denied
    _by_route(_says(rig, lane, text), "HANDLER REPLY")
    assert [u for _n, _s, u in ran] == [rig.user] and asked == []


@pytest.mark.parametrize("text", CLAIMED)
def test_a_voice_nobody_can_place_still_gets_the_pin(denied, text):
    from routers import voice_tts as vt

    rig, ran, asked = denied
    out = asyncio.run(vt.voice_command({"text": text, "panel_id": rig.panel, "session_id": "s"}, {**DEVICE, "panel_id": rig.panel},
                                       stream=False, db=rig.db))
    assert out["status"] == "auth_required" and asked == [text] and ran == []


@pytest.mark.parametrize("text", CLAIMED)
def test_a_refused_speaker_verdict_still_refuses(denied, monkeypatch, text):
    """The member's PIN sign-in is fresh, and the speaker gate says the voice is not theirs. (At a panel with nobody signed in: the PIN.)"""
    from provenance_answers import UNVERIFIED_SPEAKER_REPLY
    from routers import voice_tts as vt

    rig, ran, asked = denied

    async def signed_in(_panel, _db, *, only_user=None):
        return rig.user if only_user in (None, rig.user) else None

    monkeypatch.setattr(vt, "_resolve_recent_panel_session_user", signed_in)
    for verdict, done in ((False, 0), (None, 1)):                    # None: the same turn with nothing said against the voice
        monkeypatch.setattr(vt, "_speaker_verdict", lambda *_a, _v=verdict, **_k: _v)
        out = asyncio.run(vt.voice_command({"text": text, "panel_id": rig.panel, "session_id": "s"}, {**DEVICE, "panel_id": rig.panel},
                                           stream=False, db=rig.db))
        assert out["reply"] == ("HANDLER REPLY" if done else UNVERIFIED_SPEAKER_REPLY) and len(ran) == done and asked == []


def test_control_the_role_still_blocks_what_is_no_forget(denied, monkeypatch):
    """The same gate, the same policy: only a turn the forget route claims goes past it."""
    rig, ran, _asked = denied
    monkeypatch.setattr(forget_route, "decide", lambda _t: None)
    out = _says(rig, "voice", LIVE)
    assert "blocked for this role" in out.reply and ran == []


# ── the words of a forget are not written to the miss log ──────────────────────

def _misses() -> list:
    import local_text_logs as ltl

    path = ltl.log_path(ltl.INTENT_MISSES)
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", [*WORDINGS, *LAST, *NO_TARGET])
def test_a_claimed_forget_leaves_no_miss(lanes, monkeypatch, lane, text):
    rig, _ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    before = _misses()
    _says(rig, lane, text)
    assert _misses() == before


def test_control_a_spoken_turn_nothing_matches_is_one_miss(lanes, monkeypatch):
    rig, _ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    before, said = _misses(), "quokkas often look rather cheerful in photographs"
    assert _says(rig, "voice", said).brain_reached
    new = _misses()[len(before):]
    assert len(new) == 1 and "quokkas" in new[0]


# ── the refactor of the scope gate left nothing behind ─────────────────────────

def test_the_streamed_turn_ends_with_the_composed_card_on(lanes, monkeypatch):
    """The end of the streamed path names the turn's member; with ``ZOE_PANEL_COMPOSE`` off that line never runs."""
    import json

    import panel_compose
    from routers import voice_tts as vt

    rig, _ran = lanes
    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    monkeypatch.setenv("ZOE_PANEL_COMPOSE", "local")
    assert panel_compose.enabled()
    offered: list = []
    monkeypatch.setattr(panel_compose, "offer", lambda **kw: offered.append(kw))
    monkeypatch.setattr(vt, "_compose_viewer_verified", lambda _v, _m, scope_user: scope_user)

    async def sound(_sentence):
        return b"RIFF"
    monkeypatch.setattr(vt, "_synthesize_kokoro_sidecar", sound)        # never the speech service of the machine the test runs on
    caller = {"source": "session", "user_id": rig.user, "role": "user", "panel_id": rig.panel}

    async def go():
        res = await vt.voice_command({"text": "tell me about quokkas", "panel_id": rig.panel, "session_id": rig.voice_session}, caller,
                                     stream=True, db=rig.db)
        raw = [x async for x in res.body_iterator]
        return [json.loads(x) for x in raw if x.startswith(b"{")]                      # the other chunks are the sound

    lines = asyncio.run(go())
    assert not [x for x in lines if "error" in x] and lines[-1].get("done") is True, lines
    assert [o["viewer_verified"] for o in offered] == [rig.user]


def test_every_name_the_voice_module_reads_exists():
    """STRUCTURE, from the compiler's own symbol tables: a name read in any function is bound in it, in one around it, or in the module. A
    name moved into a helper and still read outside it is none of these. And nothing outside ``_scope_gate`` reads a local of it."""
    import builtins
    import symtable
    from pathlib import Path

    from routers import voice_tts as vt

    top = symtable.symtable(Path(vt.__file__).read_text(encoding="utf-8"), vt.__file__, "exec")
    known = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()} | set(dir(builtins)) | set(vars(vt))
    missing, seen = [], []

    def walk(table):
        seen.append(table.get_name())
        for s in table.get_symbols():
            if table is not top and s.is_global() and s.is_referenced() and s.get_name() not in known:
                missing.append((table.get_name(), table.get_lineno(), s.get_name()))
        for child in table.get_children():
            walk(child)
    walk(top)
    assert missing == [] and "_scope_gate" in seen and "_generate_voice_stream" in seen


def test_a_dry_run_and_the_voice_lanes_own_core_erase_nothing(lanes):
    rig, ran = lanes
    for kw in ({"channel": "chat", "allow_writes": False}, {"channel": "voice", "phase": "conversation"},
               {"channel": "voice", "phase": "domain"}):
        assert asyncio.run(fast_tiers.resolve(LIVE, rig.user, "s", **kw)) is None
    assert ran == []
    assert asyncio.run(fast_tiers.resolve(LIVE, rig.user, "s", channel="telegram")).tier == "forget_route" and len(ran) == 1


def test_a_voice_the_gate_refused_erases_nothing(lanes):
    _rig, ran = lanes
    out = asyncio.run(forget_route.answer(LIVE, A, speaker_verified=False))
    assert "couldn't tell who was speaking" in out.reply and ran == []
    assert asyncio.run(forget_route.answer(LIVE, A, speaker_verified=True)).reply == "HANDLER REPLY" and len(ran) == 1


def test_an_unidentified_voice_never_forgets_as_a_member(lanes):
    from routers import voice_tts as vt

    rig, ran = lanes
    caller = {"source": "device", "user_id": "family-admin", "role": "voice-daemon", "panel_id": rig.panel}
    before = rig.seam_calls
    asyncio.run(vt.voice_command({"text": LIVE, "panel_id": rig.panel, "session_id": "s"}, caller, stream=False, db=rig.db))
    assert {u for _n, _s, u in ran} == {"guest"} and rig.seam_calls == before


# ── the words are never mined back ─────────────────────────────────────────

@pytest.mark.parametrize("text,mined", [(LIVE, 0), ("could you forget what I mentioned about my niece Yorrin?", 0),
                                        ("my niece Yorrin moved to Lunbridge last year", 1)])
def test_the_spoken_command_is_not_mined(monkeypatch, text, mined):
    from routers import voice_tts as vt

    seen: list = []

    async def spy(*a, **_k):
        seen.append(a)

    for path in ("memory_extractor.extract_and_ingest", "memory_digest.run_turn_digest", "person_extractor.process_text",
                 "person_extractor_llm.process_text_llm", "latent_intent_detector.detect_and_store"):
        monkeypatch.setattr(path, spy)
    asyncio.run(vt._run_voice_memory_passes(text, "ok", A, "s"))
    assert bool(seen) is bool(mined)


# ── the live shape against the real store ──────────────────────────────────

def _ask(text, user=A):
    turn_forget.note_user_turn(user, text)
    out = asyncio.run(forget_route.answer(text, user))
    assert out.tier == "forget_route"
    return out.reply


def test_the_live_request_forgets_that_persons_facts_and_nothing_else(svc):
    _seed(svc, "r-yorrin", FACT, dist=NEAR)
    _seed(svc, "r-other", "User's cousin Pellam moved to Lunbridge last year", dist=NEAR)
    _seed(svc, "r-theirs", FACT, owner=B, dist=NEAR)
    assert "Yorrin" in _packet()
    reply = _ask(LIVE)
    assert "I've forgotten 1 thing about Yorrin" in reply, reply
    assert _status(svc, "r-yorrin") != "approved" and "Yorrin" not in _packet()
    assert _status(svc, "r-other") == _status(svc, "r-theirs") == "approved"


def test_the_live_request_says_exactly_what_the_routed_wording_says(svc):
    for text in (FACT, None):
        replies = []
        for i, ask in enumerate((LIVE, "forget what I told you about Yorrin")):
            if text:
                _seed(svc, f"r-{i}", text, dist=NEAR)
            replies.append(_ask(ask))
        assert replies[0] == replies[1], replies


def test_two_people_of_one_name_are_treated_as_the_routed_wording_treats_them(svc):
    """No new reach and no new question: whatever main does for "what I told you about Yorrin" is done here."""
    seen = []
    for i, ask in enumerate((LIVE, "forget what I told you about Yorrin")):
        for rel in ("niece", "colleague"):
            _seed(svc, f"r-{rel}-{i}", f"User's {rel} Yorrin likes rowing", dist=NEAR)
        reply = _ask(ask)
        seen.append((reply, _status(svc, f"r-niece-{i}"), _status(svc, f"r-colleague-{i}")))
    assert seen[0] == seen[1], seen


def test_a_name_that_matches_nothing_is_the_honest_not_found(svc):
    _seed(svc, "r-other", "User's cousin Pellam likes rowing", dist=FAR)
    reply = _ask(LIVE)
    assert "don't have anything saved about Yorrin" in reply and "Done" not in reply, reply
    assert _status(svc, "r-other") == "approved"


def test_a_store_that_is_down_is_never_done_or_not_found(svc, monkeypatch):
    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("down")

    monkeypatch.setattr(svc, "search", down)
    reply = _ask(LIVE)
    assert "Done" not in reply and "don't have anything" not in reply, reply


# ── one request, one reading: every handler gets the claim's normalised words ─────────────────────────────────

PLEASE = [(a, b) for a in ("", "please ", "could you ", "can you please ", "would you ", "hey zoe, ", "zoe could you ", "ok zoe, can you ", "no, ", "no, please ",
                           "actually, ", "sorry, could you ", "just ", "i'd like you to ") for b in ("", "?", ".", " please", " please?", ", thank you", " for me?")]
#: the plain wording -> what it forgets of what ``_household`` holds, right after an answer named the note
PLAIN = {"forget that": {"note"}, "forget that one": {"note"}, "forget that note": {"note"}, "forget this memory": {"note"}, "don't remember that": {"note"},
         "no, don't remember that! forget that": {"note"},
         "forget what I just said": {"turn"}, "forget the last thing I said": {"turn"}, "forget that I said that": {"turn"},
         LIVE: {"yorrin"}, "forget everything about Yorrin": {"yorrin"}, "forget everything I told you about my niece Yorrin": {"yorrin"},
         "forget what I told you about the garden shed": {"shed"}, "forget that my friend Zoe likes rowing": {"zoe"}, "forget everything I told you about my friend Zoe": {"zoe"},
         "forget everything about her": set(), "forget everything you know about me": set(), "forget everything I told you": set()}
#: with no note named, these point at the turn before, or at nothing
UNNAMED = {"forget that": {"turn"}, "forget that one": {"turn"}, "forget that note": set(), "forget this memory": set(), "don't remember that": {"turn"},
           "no, don't remember that! forget that": {"turn"}}
_N = iter(range(10 ** 6))


def _household(svc, text, *, named=True):
    """A member with five notes who says ``text`` right after an answer (which named one of them): the REAL tiers, handlers and store. What
    was forgotten, the reply, the tier."""
    import memory_provenance as mp

    n = next(_N)
    user, turn = f"member-fx-polite-{n}", "User's cousin Pellam keeps bees"
    notes = {"note": "User's neighbour Orla bakes bread", "turn": turn, "yorrin": FACT, "shed": "User painted the garden shed green", "zoe": "User's friend Zoe likes rowing"}
    svc._col.rows.clear()
    for key, fact in notes.items():
        said = {"user_turn_id": sorted(turn_forget.extractor_turn_ids("my cousin Pellam keeps bees"))[0]} if key == "turn" else {}
        _seed(svc, f"{key}-{n}", fact, owner=user, dist=NEAR, **said)
    for said in ("my cousin Pellam keeps bees", text):
        turn_forget.note_user_turn(user, said)
    mp.note_user_turn(user, "my cousin Pellam keeps bees", "s")
    if named:
        mp.mark_explained(user, f"note-{n}", text=notes["note"])
    out = asyncio.run(fast_tiers.resolve(text, user, "s", channel="chat"))
    return {k for k in notes if _status(svc, f"{k}-{n}") != "approved"}, getattr(out, "reply", None), getattr(out, "tier", None)


@pytest.mark.parametrize("plain", list(PLAIN))
def test_every_polite_form_does_what_its_plain_form_does(svc, plain):
    for named, want in ((True, PLAIN[plain]), (False, UNNAMED.get(plain, PLAIN[plain]))):
        said = _household(svc, plain, named=named)
        assert said[0] == want and said[2] == ("provenance" if named and want == {"note"} else "forget_route"), said
        for before, after in PLEASE:
            text = f"{before}{plain}{after}"
            claim = forget_route.decide(text)
            assert claim is not None and claim.normalised == forget_route.decide(plain).normalised and claim.kind == forget_route.decide(plain).kind, text
            assert _household(svc, text, named=named) == said, text


def test_the_reviews_case_the_named_note_goes_and_the_turn_before_it_stays(svc):
    assert _household(svc, "could you forget that?")[0] == {"note"}


def test_control_the_words_as_said_passed_down_forget_an_unrelated_turn(svc, monkeypatch):
    """What this pull request did before."""
    real = forget_route.decide
    monkeypatch.setattr(forget_route, "decide", lambda t: (c := real(t)) and c._replace(normalised=t))
    assert _household(svc, "could you forget that?")[0] == {"turn"} and _household(svc, "forget that")[0] == {"note"}


@pytest.mark.parametrize("text", ["could you forget that?", "please forget that", "forget that zoe"])
def test_a_tapped_memory_gets_the_normalised_words_too(monkeypatch, text):
    import memories_voice

    got: list = []

    async def tier(words, *_a, **_k):
        got.append(words)

    async def forget_nothing(*_a, **_k):
        return "HANDLER REPLY"
    monkeypatch.setattr(memories_voice, "tier", tier)
    monkeypatch.setattr(intent_router, "execute_intent", forget_nothing)
    assert asyncio.run(fast_tiers.resolve(text, "member-fx-tap", "s", channel="voice", phase="forget")).reply == "HANDLER REPLY" and got == ["forget that"]


@pytest.mark.parametrize("text,topic", [
    ("forget everything I told you about my friend Zoe", "my friend Zoe"), ("could you forget everything I told you about my friend Zoe, please?", "my friend Zoe"),
    ("zoe, forget everything I told you about my friend Zoe zoe", "my friend Zoe"), ("forget what I told you about the garden shed, zoe", "the garden shed"),
    ("could you forget what I told you about the garden shed for me", "the garden shed")])
def test_a_person_called_zoe_is_never_taken_for_politeness(text, topic):
    """"my friend Zoe" without the name was "my friend": every friend."""
    assert forget_route.decide(text).intent.slots["topic"] == topic


def test_the_record_keeps_the_words_as_said(monkeypatch):
    """Only the handlers read the normalised words: the turn is counted as it was saved."""
    import memory_provenance as mp

    seen: list = []
    monkeypatch.setattr(mp, "note_user_turn", lambda _u, t, *_a, **_k: seen.append(t))
    monkeypatch.setattr(mp, "claim_turn", lambda _u, t, **_k: seen.append(t))
    asyncio.run(fast_tiers.resolve("could you forget that?", "member-fx-said", "s", channel="telegram"))
    assert seen == ["could you forget that?"] * 2


# ── "forget that" never points at the request itself (chat notes the request before it is routed) ─────────────

TEACH = "my niece Yorrin moved to Lunbridge last year"
POLITE = [t for t in (f"{a}{b}{c}" for a in ("", "please ", "could you ", "can you ", "could you please ", "can you please ", "would you ", "zoe, ")
                      for b in ("forget that", "forget what I just said") for c in ("", "?", ", please"))
          if getattr(forget_route.decide(t), "name", "") == "memory_forget_last"]


def test_the_polite_forms_are_really_there():
    assert len(POLITE) >= 30 and {"could you forget that?", "please forget that", "can you forget that", "forget that"} <= set(POLITE)


@pytest.mark.parametrize("ask", [*LAST, *POLITE])
def test_the_previous_fact_is_forgotten_whatever_the_politeness(svc, ask):
    """The REAL handler, the REAL store and a turn saved as chat saves it: the fact first, then the request."""
    _seed(svc, "r-older", "User's cousin Pellam likes rowing", dist=NEAR)
    _seed(svc, "r-fact", FACT, dist=NEAR, user_turn_id=sorted(turn_forget.extractor_turn_ids(TEACH))[0])
    turn_forget.note_user_turn(A, TEACH)
    reply = _ask(ask)
    assert reply not in (intent_router.FORGET_WHICH_REPLY, intent_router.FORGET_ALREADY_REPLY), reply
    assert _status(svc, "r-fact") != "approved" and _status(svc, "r-older") == "approved"
    assert [t.text for t in turn_forget._turns[A]] == ["", ask]                 # the fact's turn is the one retracted, not the request


@pytest.mark.parametrize("ask", LAST)
def test_with_nothing_said_before_it_the_request_is_no_target(svc, ask):
    _seed(svc, "r-fact", FACT, dist=NEAR)
    assert _ask(ask) == intent_router.FORGET_WHICH_REPLY and _status(svc, "r-fact") == "approved"


def test_every_wording_the_route_claims_is_skipped_by_every_picker():
    """STRUCTURE: no wording can be claimed and then picked as its own target."""
    table = [*WORDINGS, *LAST, *NO_TARGET, *POLITE]
    assert table and all(forget_route.decide(t) is not None for t in table)
    for text in table:
        turn_forget.reset()
        turn_forget.note_user_turn(A, TEACH)
        turn_forget.note_user_turn(A, text)
        assert turn_forget.previous_turn(A).text == TEACH, text
        assert [t.text for t in turn_forget.turns_matching(A, lambda _t: True)] == [TEACH], text
    turn_forget.reset()


def test_the_skip_is_the_routes_own_claim(monkeypatch):
    """Blinding the claim blinds the skip."""
    turn_forget.reset()
    for text in (TEACH, "could you forget that?"):
        turn_forget.note_user_turn(A, text)
    assert turn_forget.previous_turn(A).text == TEACH
    monkeypatch.setattr(forget_route, "decide", lambda _t: None)
    assert turn_forget.previous_turn(A).text == "could you forget that?"
    turn_forget.reset()


# ── a dismissal between a fact and "forget that" protects the fact, as on main ──────────────────────────────────

SECRET = "my secret is blue"
#: said between the fact and "forget that"; none is claimed by the route
MIDDLES = [*NOT_COMMANDS, "could you forget about dinner", "please forget about dinner", "can you forget about Yorrin?", "forget about Pellam", "forget about the meeting",
           "never mind that", "nevermind", "don't worry about it", "I forgot my keys", "I forgot", "don't let me forget the milk",
           "do you ever forget things?", "she told me to forget it", "he said forget about dinner", "could you delete that?", "please forget it", "could you forget about it?"]


def _mains_picker(user_id, *, now=None):
    """``turn_forget.previous_turn`` of main at 80d7f7a4f, word for word but for the module's name."""
    tf = turn_forget
    t = tf._now(now)
    with tf._LOCK:
        turns = list(tf._turns.get(user_id or "") or ())
    for turn in reversed(turns):
        if t - turn.ts > tf.TURN_TTL_S:
            return None
        if turn.text and tf.is_forget_turn(turn.text):
            continue
        return tf.Turn(turn.text, turn.ts, turn.h, turn.tid)
    return None


def _fact_survives(svc, monkeypatch, user, middle, picker=None):
    """The fact, the middle turn, then "forget that" through the REAL handler and store: is the fact still there, and which turn was hit?"""
    row = f"r-{user}"
    _seed(svc, row, "User's secret is blue", owner=user, dist=NEAR, user_turn_id=sorted(turn_forget.extractor_turn_ids(SECRET))[0])
    for text in (SECRET, middle):
        turn_forget.note_user_turn(user, text)
    with monkeypatch.context() as m:
        if picker:
            m.setattr(turn_forget, "previous_turn", picker)
        _ask("forget that", user)
    hit = {r.tid for r in turn_forget._retracted.get(user) or ()}
    return _status(svc, row) == "approved", [t.tid in hit for t in turn_forget._turns[user]]


def test_forget_that_after_a_dismissal_never_erases_the_fact_before_it(svc, monkeypatch):
    """The reviewer's sequence: the dismissal is the target, the secret is still there."""
    assert _fact_survives(svc, monkeypatch, A, "forget about dinner") == (True, [False, True, False])


@pytest.mark.parametrize("middle", MIDDLES)
def test_a_turn_the_route_did_not_claim_is_picked_exactly_as_on_main(svc, monkeypatch, middle):
    assert forget_route.decide(middle) is None
    here, main = _fact_survives(svc, monkeypatch, A, middle), _fact_survives(svc, monkeypatch, B, middle, _mains_picker)
    assert here == main and here[0] is not turn_forget.is_forget_turn(middle)


def test_the_table_has_both_kinds():
    """Main walks past a retraction and stops at a dismissal: neither side of the table is empty, and the wide reader is on the wrong one."""
    walked = {m for m in MIDDLES if turn_forget.is_forget_turn(m)}
    wide = {m for m in MIDDLES if turn_forget.is_forget_instruction(m)} - walked
    assert walked and len(set(MIDDLES) - walked) > 25 and {"forget about dinner", "forget about my day", "forget about Yorrin"} <= wide


def test_control_the_wide_reader_as_the_skip_erases_the_fact(svc, monkeypatch):
    """What this pull request did before."""
    monkeypatch.setattr(turn_forget, "claimed", turn_forget.is_forget_instruction)
    assert _fact_survives(svc, monkeypatch, A, "forget about dinner")[0] is False


# ── every other caller of main's detectors: main's answer, or the turn was claimed ─────────────────────────────────

ORDINARY = ["my niece Yorrin moved to Lunbridge last year", "what's the weather", "could you add milk to the list", "tell me about quokkas", "I told you about Yorrin",
            "everything I told you about Yorrin is true", "please remember what I told you about Yorrin", "zoe, what do you know about me?", "thanks"]
#: near the wordings this change added: half of them were read as a forget by the shared pattern and claimed by nobody
NEARLY = ["delete you have about Yorrin", "forget you've got about Yorrin", "forget you remember about dinner", "delete what I said you have about me",
          "delete anything you've got about me", "forget all of it you have about me", "forget everything you've got about Yorrin", "forget all you remember about Yorrin"]
SPOKEN = sorted({f"{a}{t}{b}" for t in [*NOT_COMMANDS, *MIDDLES, *WORDINGS, *LAST, *NO_TARGET, *POLITE, *NEARLY] for a in ("", "could you ") for b in ("", ", please")} | set(ORDINARY))


def _mains_instruction(text):
    """``turn_forget.is_forget_instruction`` of main at 80d7f7a4f; the patterns it reads are put back by ``_as_main``."""
    import forget_topic
    import memory_quality

    t = (text or "").strip()
    if not t:
        return False
    return bool((len(t.split()) <= memory_quality.FORGET_MAX_WORDS and turn_forget.is_forget_turn(t))
                or forget_topic.parse(t) is not None or intent_router._FORGET_ENTITY_RE.match(t))


def _as_main(m) -> None:
    import re

    import forget_topic

    for mod, name in ((forget_topic, "_TOPIC_RE"), (intent_router, "_FORGET_ENTITY_RE")):
        now = getattr(mod, name).pattern
        was = now.replace(f"(?:{forget_topic.TOLD}|{forget_topic.HELD})?", "").replace(forget_topic.TOLD + "?", "").replace(forget_topic.KNOWN, r"(?:you\s+know\s+)?")
        assert was != now and forget_topic.TOLD not in was
        m.setattr(mod, name, re.compile(was, re.IGNORECASE))
    m.setattr(turn_forget, "is_forget_instruction", _mains_instruction)
    m.setattr(turn_forget, "claimed", lambda _t: False)


def _saved(monkeypatch, texts) -> dict:
    """The REAL chat save: which of these rows are off the record?"""
    from test_qa10_forget_command_leak import _saved_meta

    metas = _saved_meta(monkeypatch, [("user", t) for t in texts])
    assert len(metas) == len(texts)
    return {t: bool(meta.get("off_record")) for t, meta in zip(texts, metas)}


def _split(_mp, texts) -> dict:
    from routers import voice_tts as vt

    return {t: vt._whole_utterance_is_private(t) for t in texts}


def _digest(monkeypatch, texts) -> dict:
    import memory_digest
    import memory_forgotten

    async def nothing_forgotten(_uid, turns, **_k):
        return turns, 0
    monkeypatch.setattr(memory_forgotten, "keep_unforgotten", nothing_forgotten)
    kept = asyncio.run(memory_digest._skip_forgotten_turns(A, list(texts), "digest"))
    return {t: t not in kept for t in texts}


def _picked(_mp, texts) -> dict:
    out = {}
    for t in texts:
        turn_forget.reset()
        turn_forget.note_user_turn(A, SECRET)
        turn_forget.note_user_turn(A, t)
        out[t] = turn_forget.previous_turn(A).text == SECRET
    return out


def _matched(_mp, texts) -> dict:
    out = {}
    for t in texts:
        turn_forget.reset()
        turn_forget.note_user_turn(A, t)
        out[t] = turn_forget.turns_matching(A, lambda _t: True) == []
    return out


def _shapes(_mp, texts) -> dict:
    """The two shared patterns themselves, as the chat capture and the intent gate read them."""
    import forget_topic

    return {t: bool(forget_topic.parse(t) is not None or intent_router._FORGET_ENTITY_RE.match(t.strip())) for t in texts}


CALLERS = {"chat saves the row": _saved, "one utterance or two": _split, "the digest": _digest, "forget that": _picked, "a topic forget": _matched, "the shapes": _shapes,
           "the detector": lambda _mp, texts: {t: turn_forget.is_forget_instruction(t) for t in texts}}
#: these ask only main's rule, so a claimed turn may still be read as main read it
MAINS_RULE_ONLY = {"the shapes", "the detector"}


def _differences(monkeypatch, caller) -> tuple:
    with monkeypatch.context() as m:
        here = CALLERS[caller](m, SPOKEN)
    with monkeypatch.context() as m:
        _as_main(m)
        main = CALLERS[caller](m, SPOKEN)
    turn_forget.reset()
    owned = {t for t in SPOKEN if forget_route.decide(t) is not None}
    return here, main, owned, [t for t in SPOKEN if here[t] != main[t] and t not in owned]


@pytest.mark.parametrize("caller", list(CALLERS))
def test_every_caller_answers_as_main_unless_the_route_claims_the_turn(monkeypatch, caller):
    here, main, owned, wrong = _differences(monkeypatch, caller)
    assert wrong == []
    assert len(owned) > 100 and len(SPOKEN) - len(owned) > 150 and any(main.values()) and not all(main.values())        # both kinds are there
    if caller not in MAINS_RULE_ONLY:
        assert all(here[t] for t in owned) and any(not main[t] for t in owned)                                          # and a claimed one counts


def test_control_the_politeness_read_by_the_shared_detector_is_seen_by_the_table(monkeypatch):
    """What this pull request did before: "could you forget about dinner" went off the record."""
    from conversation_cues import strip_command_filler

    real = turn_forget.is_forget_instruction
    monkeypatch.setattr(turn_forget, "is_forget_instruction", lambda t: real(t) or real(strip_command_filler(t or "")))
    for caller in ("chat saves the row", "one utterance or two", "the digest", "the detector"):
        assert "could you forget about dinner" in _differences(monkeypatch, caller)[3], caller


def test_a_polite_dismissal_is_saved_on_the_record_and_a_claimed_forget_off_it(monkeypatch):
    said = ["could you forget about dinner", "could you forget that?", "could you forget everything about her", TEACH]
    assert list(_saved(monkeypatch, said).values()) == [False, True, True, False]


def test_only_the_claim_reads_a_forget_without_its_politeness():
    """STRUCTURE: the shared detectors take the words as said; one function strips them, and only ``decide`` reads a target-less forget."""
    import ast
    from pathlib import Path

    here = Path(turn_forget.__file__).resolve().parent

    def users(path, name):
        """The functions of ``path`` that name ``name`` (its own definition aside)."""
        tree = ast.parse((here / path).read_text(encoding="utf-8"))
        return {f.name for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name != name
                for n in ast.walk(f) if name in (getattr(n, "id", None), getattr(n, "attr", None)) or (isinstance(n, ast.alias) and n.name == name)}
    assert users("turn_forget.py", "strip_command_filler") == users("forget_topic.py", "strip_command_filler") == users("memory_quality.py", "strip_command_filler") == set()
    assert users("forget_route.py", "strip_command_filler") == {"_normalise"} and users("forget_route.py", "_normalise") == {"decide"}
    files = [p.relative_to(here).as_posix() for d in (here, here / "routers") for p in sorted(d.glob("*.py"))]
    assert {(p, f) for p in files for f in users(p, "no_target")} == {("forget_route.py", "decide")}
    assert {(p, f) for p in files for f in users(p, "is_forget_instruction")} == {          # a new caller: main's rule, or ``claimed`` too
        ("forget_route.py", "decide"), ("turn_forget.py", "turns_matching"), ("memory_digest.py", "_skip_forgotten_turns"),
        ("routers/chat.py", "_save_chat_message"), ("routers/voice_tts.py", "_whole_utterance_is_private")}


def test_control_a_turn_that_is_no_forget_is_still_the_target():
    turn_forget.reset()
    turn_forget.note_user_turn(A, TEACH)
    turn_forget.note_user_turn(A, "did you forget what I told you about Yorrin?")
    assert turn_forget.previous_turn(A).text == "did you forget what I told you about Yorrin?"
    turn_forget.reset()
