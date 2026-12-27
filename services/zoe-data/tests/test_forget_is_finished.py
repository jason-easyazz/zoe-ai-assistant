"""A turn the forget route owned is a FINISHED forget: nothing that runs after the reply forgets or captures anything more (#3156).

"no, don't remember that! forget that" right after Zoe named a note takes that note. The post-turn hook then read the raw words as a
retraction of the turn BEFORE it and erased that too. The route now says so once, on its result (``DispatchResult.forget_claimed``); each
lane hands that to the hook it schedules, and the hook reads it before it reads a word.

The hook that runs here is the one the lane SCHEDULED, on the real typed and spoken lanes, with the real tiers, handlers and store.
Invented people and facts only."""
from __future__ import annotations

import ast
import asyncio
import pathlib

import pytest

import expert_dispatch
import fast_tiers
import intent_router
import memories_voice as mv
import memory_provenance as mp
import memory_service
import memory_space
import provenance_answers
import struggle_detector
import turn_forget
from lane_parity_rig import Rig
from routers import chat as chat_mod
from routers import voice_tts as vt
from test_forget_reworded_entity import FAR, NEAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_forget_route import FACT, LANES, LIVE
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

RAW = "no, don't remember that! forget that"
BEFORE = "my cousin Pellam keeps bees"
HOOKS = {"chat": (chat_mod, "_persist_memory_candidates"), "voice": (vt, "_run_voice_memory_passes")}
REAL = {k: getattr(m, n) for k, (m, n) in HOOKS.items()}
REAL_SAVE = vt._schedule_voice_chat_save
WRITERS = ("memory_extractor.extract_and_ingest", "memory_digest.run_turn_digest", "person_extractor.process_text",
           "person_extractor_llm.process_text_llm", "latent_intent_detector.detect_and_store")


@pytest.fixture
def home(monkeypatch, svc):  # noqa: F811
    """The real lanes over the real store; ``say`` runs a turn AND every task it scheduled. ``mined``: what a capture pass was given."""
    rig = Rig(user="demo_forget_finished").install(monkeypatch)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: svc)
    mined, hooked = [], []

    async def capture(*a, **_k):
        mined.append(a)

    for path in WRITERS:
        monkeypatch.setattr(path, capture)
    monkeypatch.setattr(struggle_detector, "observe", lambda *a, **_k: mined.append(a))

    def scheduled(real):
        def hook(*a, **k):
            hooked.append(k.get("forget_claimed", False))
            return real(*a, **k)
        return hook

    for name, (mod, attr) in HOOKS.items():
        monkeypatch.setattr(mod, attr, scheduled(REAL[name]))

    def say(lane, text):
        async def turn():
            turn_forget.note_user_turn(rig.user, text)
            out = await getattr(rig, lane)(text)
            for _ in range(5):
                rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                if not rest:
                    break
                await asyncio.wait(rest, timeout=5)
            return out
        return asyncio.run(turn())

    return type("Home", (), {"rig": rig, "svc": svc, "say": staticmethod(say), "mined": mined, "hooked": hooked})


def _notes(home):
    """Four notes: the one Zoe is about to name, the turn said before, and two that have nothing to do with either."""
    said = sorted(turn_forget.extractor_turn_ids(BEFORE))[0]
    for rid, text, kw in (("note", "User's neighbour Orla bakes bread", {}), ("turn", "User's cousin Pellam keeps bees", {"user_turn_id": said}),
                          ("yorrin", FACT, {}), ("shed", "User painted the garden shed green", {})):
        _seed(home.svc, rid, text, owner=home.rig.user, dist=NEAR, **kw)
    turn_forget.note_user_turn(home.rig.user, BEFORE)
    mp.note_user_turn(home.rig.user, BEFORE)


def _gone(home):
    return {r for r in ("note", "turn", "yorrin", "shed") if _status(home.svc, r) != "approved"}


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", [RAW, "forget that", "could you forget that?"])
def test_only_the_named_note_goes_after_everything_the_turn_scheduled_has_run(home, lane, text):
    _notes(home)
    mp.mark_explained(home.rig.user, "note", text="User's neighbour Orla bakes bread")
    out = home.say(lane, text)
    assert not out.brain_reached and home.hooked == [True], (out, home.hooked)
    assert _gone(home) == {"note"} and home.mined == []


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text,gone", [(LIVE, {"yorrin"}), (RAW, {"turn"}), ("forget everything about her", set())])
def test_a_forget_with_no_note_named_does_its_one_thing(home, lane, text, gone):
    _notes(home)
    home.say(lane, text)
    assert home.hooked == [True] and _gone(home) == gone and home.mined == []


@pytest.mark.parametrize("lane", LANES)
def test_control_any_other_turn_is_still_captured(home, lane):
    _notes(home)
    home.say(lane, "I think Orla's sourdough beats the shop one by miles")
    assert home.hooked and not any(home.hooked) and home.mined and _gone(home) == set()


@pytest.mark.parametrize("lane", LANES)
def test_control_a_turn_another_tier_answers_is_still_captured(home, monkeypatch, lane):
    async def answers(*_a, **_k):
        return expert_dispatch.DispatchResult(domain="x", reply="Good to know.", intent="x", tier="x")

    monkeypatch.setattr(fast_tiers, "_feedback_tier", answers)
    out = home.say(lane, "I think Orla's sourdough beats the shop one by miles")
    assert out.reply == "Good to know." and home.hooked == [False] and home.mined


def test_control_without_the_flag_the_hook_takes_the_turn_before_as_well(home):
    """What the review found: the same scheduled hook, told nothing."""
    _notes(home)
    assert asyncio.run(REAL["chat"](home.rig.user, "s", RAW, "Done.")) is None
    assert _gone(home) == {"turn"}


def test_a_retraction_the_route_never_had_is_still_honoured_by_the_hook(home, monkeypatch):
    """The hook's own forget stays for a turn the brain answered: longer words the route does not claim."""
    _notes(home)
    ran = []

    async def last(user, **_k):
        ran.append(user)

    monkeypatch.setattr(intent_router, "_execute_forget_last", last)
    asyncio.run(REAL["chat"](home.rig.user, "s", RAW, "Okay."))
    assert ran == [home.rig.user]
    asyncio.run(REAL["chat"](home.rig.user, "s", RAW, "Done.", forget_claimed=True))
    assert len(ran) == 1


# ── the note the member tapped ("That's wrong" on the memories card): an exact id, the route's own to forget ─────

@pytest.fixture
def tapped(home, monkeypatch):
    """``tapped(row)`` arms the REAL tap for the member of the voice lane. Every role lookup says no and is counted: the forget of one's own
    note asks none. ``role``: who the member is for the row lock."""
    import manner_block
    import voice_session

    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    mv.reset()
    who = {"role": "user", "asked": 0}

    async def denied(*_a, **_k):
        who["asked"] += 1
        return "child" if who["role"] == "child" else "denied"

    async def adult(*_a, **_k):
        return who["role"] != "child"

    monkeypatch.setattr(mv, "review_verdict", denied)
    monkeypatch.setattr(manner_block, "_account_is_adult", adult)
    monkeypatch.setattr(voice_session, "active_member", lambda _panel: home.rig.user)
    _notes(home)
    home.who = who
    home.tap = lambda row, text="User's neighbour Orla bakes bread", member=None: mv.tap(home.rig.panel, member or home.rig.user, row, text)
    yield home
    mv.reset()


@pytest.mark.parametrize("role", ["user", "child"])
@pytest.mark.parametrize("text", ["forget that", RAW, "could you forget that?", "forget that note", "forget it", "delete that"])
def test_a_member_forgets_the_note_they_tapped_whatever_their_role(tapped, role, text):
    tapped.who["role"] = role
    tapped.tap("note")
    out = tapped.say("voice", text)
    assert out.reply.startswith("Done - I've forgotten") and not out.brain_reached, out
    assert _gone(tapped) == {"note"} and tapped.hooked == [True] and tapped.mined == [] and tapped.who["asked"] == 0


def test_a_tapped_forget_that_could_not_be_recorded_takes_nothing_else(tapped, monkeypatch):
    monkeypatch.setattr(mp, "note_direct_reply", _down)
    tapped.tap("note")
    assert tapped.say("voice", "forget that").reply.startswith("Done") and _gone(tapped) == {"note"}


def test_control_the_role_still_decides_a_correction(tapped):
    tapped.tap("note")
    assert tapped.say("voice", "it's cakes").reply == mv.NO_REVIEW_REPLY
    assert tapped.who["asked"] == 1 and _gone(tapped) == set() and tapped.hooked == [False]


def test_a_tapped_note_someone_else_added_stays(tapped):
    """A grown-up's note about a child, and a row that is another member's: neither goes, neither is called done, nothing else goes instead."""
    tapped.who["role"] = "child"
    _seed(tapped.svc, "curated", "User's swimming is on Friday", owner=tapped.rig.user, dist=FAR, origin=memory_space.CURATED_ORIGIN)
    _seed(tapped.svc, "theirs", "User's rowing is on Monday", owner="demo_forget_other", dist=FAR)
    for row, said in (("curated", mv.CURATED_REPLY), ("theirs", provenance_answers.FORGET_GONE_REPLY)):
        tapped.tap(row)
        assert tapped.say("voice", RAW).reply == said
        assert _status(tapped.svc, row) == "approved" and _gone(tapped) == set()
    assert tapped.hooked == [True, True] and tapped.mined == []


def test_another_members_tap_is_not_the_speakers(tapped):
    tapped.tap("note", member="demo_forget_other")
    tapped.say("voice", "forget that")
    assert _status(tapped.svc, "note") == "approved"


def test_a_tapped_forget_that_stopped_half_way_keeps_its_note_for_the_repeat(tapped, monkeypatch):
    real = memory_space.forget_row

    async def down(*_a, **_k):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(memory_space, "forget_row", down)
    tapped.tap("note")
    assert tapped.say("voice", "forget that").reply == provenance_answers.STORE_DOWN_REPLY and _gone(tapped) == set()
    monkeypatch.setattr(memory_space, "forget_row", real)
    assert tapped.say("voice", "forget that").reply.startswith("Done") and _gone(tapped) == {"note"}
    assert tapped.hooked == [True, True]


@pytest.mark.parametrize("text", ["delete that", "erase that"])
@pytest.mark.parametrize("lane", LANES)
def test_a_named_note_deleted_in_words_the_route_does_not_claim_is_finished_too(home, lane, text):
    """"delete that" is no claim of the route's, but the note's own forget answered it: the hook took the turn before as well."""
    _notes(home)
    mp.mark_explained(home.rig.user, "note", text="User's neighbour Orla bakes bread")
    home.say(lane, text)
    assert home.hooked == [True] and _gone(home) == {"note"}


@pytest.mark.parametrize("lane", LANES)
def test_a_worded_forget_the_route_does_not_claim_asks_no_role_and_is_finished(tapped, lane):
    """"forget that I like jazz" is the notes tier's own wording."""
    tapped.who["role"] = "child"
    _seed(tapped.svc, "jazz", "I like jazz", owner=tapped.rig.user, dist=NEAR)
    reply = tapped.say(lane, "forget that I like jazz").reply
    assert reply.startswith("Done") and _status(tapped.svc, "jazz") != "approved" and _gone(tapped) == set(), reply
    assert tapped.hooked == [True] and tapped.mined == [] and tapped.who["asked"] == 0


def _down(*_a, **_k):
    raise RuntimeError("down")


async def _adown(*_a, **_k):
    raise RuntimeError("down")


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("ledger", ["claim_turn", "note_direct_reply"])
def test_a_ledger_that_fails_never_moves_the_forget_to_another_turn(home, monkeypatch, lane, ledger):
    """Each sat inside the tier's ``try``: the named note was not looked up, or was forgotten and then the turn before it too."""
    failed = []
    _notes(home)
    mp.mark_explained(home.rig.user, "note", text="User's neighbour Orla bakes bread")
    monkeypatch.setattr(mp, ledger, lambda *_a, **_k: failed.append(1) or _down())
    out = home.say(lane, "forget that")
    assert failed and out.reply.startswith("Done") and _gone(home) == {"note"} and home.hooked == [True]


@pytest.mark.parametrize("lane", LANES)
def test_a_turn_that_could_not_be_counted_forgets_nothing_rather_than_the_wrong_thing(home, monkeypatch, lane):
    """The count is what makes "that" the note just named. Without it the turn before was forgotten."""
    import forget_topic

    _notes(home)
    mp.mark_explained(home.rig.user, "note", text="User's neighbour Orla bakes bread")
    monkeypatch.setattr(mp, "_now", _down)                       # inside ``note_user_turn``, which then answers 0
    out = home.say(lane, "forget that")
    assert out.reply == forget_topic.UNFINISHED_REPLY and _gone(home) == set() and home.hooked == [True]


def _uncounted(home, monkeypatch):
    _notes(home)
    mp.mark_explained(home.rig.user, "note", text="User's neighbour Orla bakes bread")
    monkeypatch.setattr(mp, "_now", _down)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text", ["forget that", "could you forget that?", RAW, "forget that note", "forget what I just said", "forget it", "delete that"])
def test_an_uncounted_turn_stops_every_forget_that_names_nothing(home, monkeypatch, lane, text):
    """forget-it, the named turn and the last turn: nothing goes, said honestly, and the post-turn hook takes nothing either."""
    import forget_topic

    _uncounted(home, monkeypatch)
    out = home.say(lane, text)
    assert out.reply == forget_topic.UNFINISHED_REPLY and not out.brain_reached
    assert _gone(home) == set() and home.hooked == [True] and home.mined == []


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text,gone,done", [
    ("forget everything about Yorrin", "yorrin", "I've forgotten 1 thing about Yorrin."), (LIVE, "yorrin", "I've forgotten 1 thing about Yorrin."),
    ("forget what I told you about the garden shed", "shed", 'I forgot: "User painted the garden shed green".')])
def test_an_uncounted_turn_never_blocks_a_forget_that_says_what(home, monkeypatch, lane, text, gone, done):
    """A name and a topic: erased, an honest done line, and the post-turn hook forgets nothing more."""
    monkeypatch.setenv("ZOE_FORGET_LEDGER_SALT", "invented-salt-for-this-test-only-0123456789")
    _uncounted(home, monkeypatch)
    out = home.say(lane, text)
    assert out.reply.endswith(done) and _gone(home) == {gone} and home.hooked == [True] and home.mined == []


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("text,note", [("forget that my cat likes jazz", "User's cat likes jazz"), ("forget that I like jazz", "User likes jazz")])
def test_an_uncounted_turn_never_blocks_a_fact_forget(home, monkeypatch, lane, text, note):
    """Claimed by the route or not: the tier that knows the note by its words goes before the check."""
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _uncounted(home, monkeypatch)
    _seed(home.svc, "jazz", note, owner=home.rig.user, dist=NEAR)
    out = home.say(lane, text)
    assert out.reply.startswith("Done") and _status(home.svc, "jazz") != "approved" and _gone(home) == set() and home.hooked == [True]


@pytest.mark.parametrize("text", ["forget that", "forget that note", "delete that"])
def test_an_uncounted_turn_never_blocks_a_tapped_forget(tapped, monkeypatch, text):
    monkeypatch.setattr(mp, "_now", _down)
    tapped.tap("note")
    out = tapped.say("voice", text)
    assert out.reply.startswith("Done") and _gone(tapped) == {"note"} and tapped.hooked == [True]


@pytest.mark.parametrize("text,needs", [
    ("forget that", True), ("forget that note", True), ("forget what I just said", True), (RAW, True), ("forget it", True), ("delete that", True),
    (LIVE, False), ("forget everything about Yorrin", False), ("forget about Yorrin", False), ("forget about dinner", False),
    ("forget that my cat likes jazz", False), ("forget what I told you about the garden shed", False),
    ("delete my note about the garden shed", False), ("forget everything about her", False), ("why did you say that?", False)])
def test_which_words_need_the_count(text, needs):
    import forget_route

    assert fast_tiers._needs_the_count(text, forget_route.decide(text)) is needs


@pytest.mark.parametrize("lane", LANES)
def test_control_an_uncounted_turn_that_is_no_forget_goes_on(home, monkeypatch, lane):
    _uncounted(home, monkeypatch)
    home.say(lane, "I think Orla's sourdough beats the shop one by miles")
    assert home.hooked == [False] and _gone(home) == set()


@pytest.mark.parametrize("lane", LANES)
def test_a_session_that_cannot_be_rotated_does_not_stop_the_forget(home, monkeypatch, lane):
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    monkeypatch.setattr(intent_router, "_note_forget_session", _adown)
    _seed(home.svc, "jazz", "User's cat likes jazz", owner=home.rig.user, dist=NEAR)
    assert home.say(lane, "forget that my cat likes jazz").reply.startswith("Done") and _status(home.svc, "jazz") != "approved"


def test_open_questions_that_cannot_be_ended_do_not_send_the_forget_to_the_brain(home, monkeypatch):
    import forget_route

    monkeypatch.setattr(forget_route, "end_open_questions", _down)
    _notes(home)
    res = asyncio.run(fast_tiers.resolve(LIVE, home.rig.user, "s", channel="livekit"))        # a lane whose only other answer is the brain
    assert res is not None and res.forget_claimed and _gone(home) == {"yorrin"}


def test_a_hook_that_cannot_count_still_retracts(home, monkeypatch):
    import memory_capture_stats

    monkeypatch.setattr(memory_capture_stats, "started", _down)
    _notes(home)
    asyncio.run(REAL["chat"](home.rig.user, "s", RAW, "Okay."))
    assert _gone(home) == {"turn"}


def test_a_retraction_that_failed_is_not_mined_instead(home, monkeypatch):
    monkeypatch.setattr(intent_router, "_execute_forget_last", _adown)
    monkeypatch.setattr(struggle_detector, "observe", lambda *_a, **_k: None)
    asyncio.run(REAL["chat"](home.rig.user, "s", RAW, "Okay."))
    assert home.mined == []
    asyncio.run(REAL["chat"](home.rig.user, "s", BEFORE, "Lovely."))         # control: other words are
    assert home.mined


def test_nothing_but_the_forget_handlers_sets_the_mark():
    """STRUCTURE: the route's own answer, and the tier that answers a forget of a named or tapped note."""
    root = pathlib.Path(fast_tiers.__file__).parent
    sets = []
    for path in sorted([*root.glob("*.py"), *root.glob("routers/*.py")]):
        src = path.read_text()
        if "forget_claimed" not in src:
            continue
        for fn in ast.walk(ast.parse(src)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and any(getattr(t, "attr", "") == "forget_claimed" for t in n.targets):
                    sets.append((path.name, fn.name))
                if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "DispatchResult" and "forget_claimed" in {k.arg for k in n.keywords}:
                    sets.append((path.name, fn.name))
    assert sorted(sets) == [("fast_tiers.py", "_provenance_tier")] * 3 + [("forget_route.py", "answer")]


def test_a_named_guests_claimed_forget_is_not_kept_for_them_either(monkeypatch):
    import named_guest_memory

    kept = []

    async def remember(*a, **_k):
        kept.append(a)

    monkeypatch.setattr(named_guest_memory, "remember", remember)
    monkeypatch.setattr(struggle_detector, "observe", lambda *a, **_k: None)
    asyncio.run(REAL["voice"](LIVE, "Done.", "guest", "s", forget_claimed=True))
    assert kept == []
    asyncio.run(REAL["voice"]("I like the garden", "Lovely.", "guest", "s"))
    assert len(kept) == 1


def test_every_place_that_hands_a_tier_answer_to_a_hook_hands_over_the_claim():
    """STRUCTURE: the two typed fast-path sites and the spoken lane's one tier answer."""
    routers = pathlib.Path(chat_mod.__file__).parent
    found = []
    for n in ast.walk(ast.parse((routers / "chat.py").read_text())):
        if (isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_persist_memory_candidates"
                and any(getattr(a, "id", "") == "_fp_reply" for a in n.args)):
            found.append(("chat.py", "forget_claimed" in {k.arg for k in n.keywords}))
    assert found == [("chat.py", True), ("chat.py", True)]
    source = (routers / "voice_tts.py").read_text().split("async def _answer_from_tier", 1)[1].split("async def _scope_gate", 1)[0]
    assert source.count("**_forgot)") == 2 and 'getattr(_xresult, "forget_claimed", False)' in source      # the save and the memory passes


def test_a_claimed_forget_is_not_held_for_the_next_conversation(home, monkeypatch):
    """The bridge a session rollover carries knows a forget by a cue word, and "delete everything ..." has none."""
    import voice_session_bridge as bridge

    monkeypatch.setenv("ZOE_VOICE_SESSION_BRIDGE", "1")
    monkeypatch.setattr(vt, "_schedule_voice_chat_save", REAL_SAVE)
    bridge._by_user.clear()
    uid, words = home.rig.user, "delete everything I told you about Yorrin"
    bridge.note_exchange("s", uid, words, "Done.", True)
    assert bridge._by_user.get(uid)                                                   # control: by its words alone it is held
    bridge.note_exchange("s", uid, words, "Done.", True, forget_claimed=True)
    assert not bridge._by_user.get(uid)                                               # told it was a forget: dropped, with what was held before it
    held: list = []
    real = bridge.note_exchange
    monkeypatch.setattr(bridge, "note_exchange", lambda *a, **k: (real(*a, **k), held.append(k.get("forget_claimed"))))
    home.say("voice", words)
    assert held == [True] and not bridge._by_user.get(uid)
    home.say("voice", "I think Orla's sourdough beats the shop one by miles")
    assert not any(held[1:])
