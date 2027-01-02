"""A forget whose words matched nothing asks about what it found, and a clear yes in the next turn forgets it (#3163; ``forget_offer``).

Every lane case is the REAL lane (``lane_parity_rig``: typed stream, typed non-stream, spoken) over a REAL ``MemoryService`` on the in-memory
collection of ``test_forget_reworded_entity``. The spoken lane's speaker is the member's own session unless a case says otherwise.
Invented people and facts only."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

import forget_offer
import forget_route
import forget_topic
import memory_authority
import memory_forget_alias
import memory_forgotten
import memory_space
import provenance_answers as pa
from lane_parity_rig import Rig
from routers import voice_tts as vt
from test_forget_nothing_saved_floor import LEDGER_SALT, palace  # noqa: F401  (an autouse fixture: the owner backfill's own files)
from test_forget_reworded_entity import A, B, NEAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_forget_route import DEVICE
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

LANES = ("chat", "chat_ns", "voice")
SAID = "my neighbour Orlith is secretly saving for a wooden boat"
BOAT = "User's neighbour Orlith is secretly saving for a wooden boat"
BEES = "User's neighbour Orlith keeps bees on the shed roof"
DRUM = "Orlith plays the drum in a marching band"
CHOIR = "Orlith sings in the harbour choir"
ASKS = ["forget what I said about Orlith saving up", "forget what I said about my neighbour saving up"]      # the name route, the topic route
ASK = ASKS[0]
OFFER = "I haven't removed anything yet. I found this: your neighbour Orlith is secretly saving for a wooden boat. Shall I forget it?"
OTHER = "tell me about quokkas"
LOCK = {"origin": memory_space.CURATED_ORIGIN, "authority_class": memory_authority.CURATED}


@pytest.fixture
def rig(svc, monkeypatch):  # noqa: F811
    import semantic_router
    from test_forget_route import VETO

    r = Rig(user=A).install(monkeypatch, flags={"ZOE_INTENT_ROUTER_GATE": "1", "ZOE_FORGET_ALIAS_SWEEP": "offer", "ZOE_MEMORY_PHYSICAL_ERASE": "0"})
    monkeypatch.setattr(semantic_router, "head_verdict", lambda _t: VETO)
    monkeypatch.setattr(forget_offer, "_OPEN", {})
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)      # configured, as live: else every reply about a name carries a warning
    memory_forgotten.reset_state()
    r.erased = []
    real = memory_space.forget_row

    async def forget_row(user_id, row_id, **kw):
        r.erased.append((user_id, row_id))
        return await real(user_id, row_id, **kw)

    monkeypatch.setattr(memory_space, "forget_row", forget_row)
    return r


def _says(rig, lane, text):
    return asyncio.run(getattr(rig, lane)(text))


def _packet() -> str:
    from routers import memories

    out = asyncio.run(memories.memory_for_prompt(user_id=A, message="what is Orlith up to?", limit=12, force_recall=True,
                                                  session_id="sess-later", _=None))
    body = getattr(out, "body", None)
    return json.dumps(json.loads(body) if body else out, default=str)


# ── one fact ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("ask", ASKS)
def test_one_fact_is_offered_and_a_yes_forgets_it_through_the_pages_forget(svc, rig, lane, ask):  # noqa: F811
    _seed(svc, "r-boat", BOAT, source_excerpt=SAID)
    assert "wooden boat" in _packet()                                                     # control: recall has it
    out = _says(rig, lane, ask)
    assert out.reply == OFFER and not out.brain_reached and rig.erased == [] and _status(svc, "r-boat") == "approved"
    out = _says(rig, lane, "yes please")
    assert out.reply == forget_offer.DONE_REPLY and not out.brain_reached
    assert rig.erased == [(A, "r-boat")] and _status(svc, "r-boat") == "rejected"
    assert "wooden boat" not in _packet() and forget_offer._OPEN == {}


@pytest.mark.parametrize("value,reply", [("offer", OFFER), ("on", forget_topic.CLOSE_REPLY)])
@pytest.mark.parametrize("ask", ASKS)
def test_a_fact_recall_finds_close_to_the_words_is_offered_too(svc, rig, monkeypatch, ask, value, reply):  # noqa: F811
    monkeypatch.setenv("ZOE_FORGET_ALIAS_SWEEP", value)
    _seed(svc, "r-boat", BOAT, dist=NEAR)
    assert _says(rig, "chat", ask).reply == reply


@pytest.mark.parametrize("lane", LANES)
def test_a_no_keeps_it(svc, rig, lane):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, lane, ASK)
    assert _says(rig, lane, "no, leave it").reply == forget_offer.KEPT_REPLY
    assert _says(rig, lane, "yes").reply != forget_offer.DONE_REPLY                         # the question is over
    assert rig.erased == [] and _status(svc, "r-boat") == "approved"


@pytest.mark.parametrize("lane", LANES)
def test_another_turn_ends_the_question(svc, rig, lane):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, lane, ASK)
    assert _says(rig, lane, OTHER).brain_reached and forget_offer._OPEN == {}
    _says(rig, lane, "yes")
    assert rig.erased == [] and _status(svc, "r-boat") == "approved"


@pytest.mark.parametrize("lane", LANES)
def test_what_is_not_a_clear_yes_removes_nothing_and_ends_the_question(svc, rig, lane):  # noqa: F811
    """"forget it" is also how people say "never mind"; left to the other handlers it takes an older turn."""
    _seed(svc, "r-boat", BOAT)
    for words in ("forget it", "forget that", "okay"):
        assert _says(rig, lane, ASK).reply == OFFER
        out = _says(rig, lane, words)
        assert out.reply == forget_offer.UNCLEAR_REPLY and not out.brain_reached and forget_offer._OPEN == {}, words
    assert rig.erased == [] and _status(svc, "r-boat") == "approved"


def test_the_question_expires(svc, rig, monkeypatch):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "chat", ASK)
    now = time.monotonic()
    monkeypatch.setattr(forget_offer.time, "monotonic", lambda: now + forget_offer.TTL_S + 1)
    _says(rig, "chat", "yes")
    assert rig.erased == [] and forget_offer._OPEN == {}


def test_a_yes_in_another_conversation_is_no_answer(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "chat", ASK)
    _says(rig, "chat_ns", "yes")
    assert rig.erased == []
    assert _says(rig, "chat", "yes").reply == forget_offer.DONE_REPLY                       # control: where it was asked


@pytest.mark.parametrize("change", ["text", "status", "shared", "gone"])
def test_a_row_that_changed_since_is_left_alone(svc, rig, change):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "chat", ASK)
    if change == "text":
        svc._col.rows["r-boat"] = (BEES, svc._col.rows["r-boat"][1])
    elif change == "gone":
        del svc._col.rows["r-boat"]
    else:
        svc._col.rows["r-boat"][1].update({"status": "superseded"} if change == "status" else {"visibility": "family"})
    assert _says(rig, "chat", "yes").reply == forget_offer.CHANGED_REPLY and rig.erased == []


def test_an_erase_that_did_not_finish_is_never_called_done_and_a_yes_finishes_it(svc, rig, monkeypatch):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    real = pa._erase_history_words

    async def down(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(pa, "_erase_history_words", down)
    _says(rig, "chat", ASK)
    assert _says(rig, "chat", "yes").reply == forget_offer.RETRY_REPLY
    monkeypatch.setattr(pa, "_erase_history_words", real)
    assert _says(rig, "chat", "yes").reply == forget_offer.DONE_REPLY and _status(svc, "r-boat") == "rejected"


# ── several facts ─────────────────────────────────────────────────────────────────

def _three(svc) -> None:
    now = time.time()
    for n, (rid, text) in enumerate([("r-boat", BOAT), ("r-bees", BEES), ("r-drum", DRUM)]):
        _seed(svc, rid, text, added_ts=now - 86400 * n, user_turn_id=f"ut-{n}")


@pytest.mark.parametrize("lane", LANES)
def test_several_facts_are_listed_and_only_the_chosen_one_goes(svc, rig, lane):  # noqa: F811
    _three(svc)
    out = _says(rig, lane, ASK)
    assert "3 things it could be. First: your neighbour Orlith is secretly" in out.reply and "Third: Orlith plays the drum" in out.reply
    assert out.reply.endswith("Which one should I forget?")
    assert _says(rig, lane, "the second one").reply == forget_offer.DONE_REPLY
    assert rig.erased == [(A, "r-bees")]
    assert [_status(svc, r) for r in ("r-boat", "r-bees", "r-drum")] == ["approved", "rejected", "approved"]


def test_a_described_choice_is_asked_about_before_it_goes(svc, rig):  # noqa: F811
    _three(svc)
    _says(rig, "chat", ASK)
    assert _says(rig, "chat", "the boat one").reply == OFFER and rig.erased == []
    assert _says(rig, "chat", "yes").reply == forget_offer.DONE_REPLY and rig.erased == [(A, "r-boat")]


@pytest.mark.parametrize("words", ["yes", "both of them", "forget all of them"])
def test_a_yes_to_which_one_picks_nothing(svc, rig, words):  # noqa: F811
    _three(svc)
    _says(rig, "chat", ASK)
    assert _says(rig, "chat", words).reply == forget_offer.WHICH_REPLY and rig.erased == [] and forget_offer._OPEN == {}


def test_more_than_three_are_counted_and_the_newest_three_listed(svc, rig):  # noqa: F811
    _three(svc)
    _seed(svc, "r-choir", CHOIR, added_ts=time.time() - 86400 * 9, user_turn_id="ut-9")
    reply = _says(rig, "chat", ASK).reply
    assert "4 things it could be, and these are the newest 3." in reply and "choir" not in reply


def test_two_wordings_of_one_fact_are_one_choice_and_go_together(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT, user_turn_id="ut-1", source_excerpt=SAID)
    _seed(svc, "r-twin", "Orlith is saving for a wooden boat", user_turn_id="ut-1", source_excerpt=SAID)
    assert "Shall I forget it?" in _says(rig, "chat", ASK).reply
    assert _says(rig, "chat", "yes").reply == forget_offer.DONE_REPLY
    assert [_status(svc, r) for r in ("r-boat", "r-twin")] == ["rejected", "rejected"]


# ── what is never offered: the fixed sentence, as before ───────────────────────────────

def _fixed(out) -> bool:
    return out.reply == forget_topic.CANT_TELL_REPLY and forget_offer._OPEN == {}


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("row", [{"visibility": "family"}, {"status": "pending"}, {"status": "disputed"}, {"status": "superseded"}],
                         ids=lambda r: next(iter(r.values())))
def test_a_shared_waiting_or_replaced_row_is_never_offered(svc, rig, lane, row):  # noqa: F811
    _seed(svc, "r-boat", BOAT, **row)
    assert _fixed(_says(rig, lane, ASK))
    svc._col.rows["r-boat"][1].update(visibility="personal", status="approved")            # control: the same row, theirs alone
    assert _says(rig, lane, ASK).reply == OFFER


@pytest.mark.parametrize("status,offered", [("pending", False), ("disputed", False), ("approved", True)])
def test_beside_a_row_the_forget_cannot_take_nothing_is_offered(svc, rig, status, offered):  # noqa: F811
    """The page's forget refuses a waiting row: "found this, forgotten" would leave one naming the same person."""
    _seed(svc, "r-boat", BOAT, user_turn_id="ut-1")
    _seed(svc, "r-bees", BEES, user_turn_id="ut-2", status=status)
    out = _says(rig, "chat", ASK)
    assert ("2 things it could be" in out.reply) if offered else _fixed(out)


def test_beside_a_shared_row_only_their_own_is_offered_and_goes(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT, user_turn_id="ut-1")
    _seed(svc, "r-bees", BEES, user_turn_id="ut-2", visibility="family")
    assert _says(rig, "chat", ASK).reply == OFFER
    _says(rig, "chat", "yes")
    assert [_status(svc, r) for r in ("r-boat", "r-bees")] == ["rejected", "approved"]


@pytest.mark.parametrize("lane", LANES)
def test_someone_elses_row_is_never_offered_nor_named(svc, rig, lane):  # noqa: F811
    _seed(svc, "r-theirs", BOAT, owner=B, visibility="family")
    out = _says(rig, lane, ASK)
    assert "boat" not in out.reply and forget_offer._OPEN == {}
    _seed(svc, "r-mine", BOAT)                                                              # control
    assert _says(rig, lane, ASK).reply == OFFER


@pytest.mark.parametrize("ask", ASKS)
def test_a_note_a_grown_up_added_is_never_offered(svc, rig, ask):  # noqa: F811
    _seed(svc, "r-boat", BOAT, **LOCK)
    _seed(svc, "r-bees", BEES, user_turn_id="ut-2")                                         # even beside one of their own: as before, nothing
    assert _fixed(_says(rig, "chat", ask))
    for key in LOCK:                                                                        # control: the same row, added by themselves
        svc._col.rows["r-boat"][1].pop(key)
    assert "2 things it could be" in _says(rig, "chat", ask).reply


def test_a_real_locked_note_is_refused_even_if_it_became_one_after_the_question(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "chat", ASK)
    svc._col.rows["r-boat"][1].update(LOCK)
    assert _says(rig, "chat", "yes").reply == memory_space.LOCKED_REPLY and _status(svc, "r-boat") == "approved"
    assert _fixed(_says(rig, "chat", ASKS[1]))


@pytest.mark.parametrize("count,offered", [(forget_topic.MAX_ROWS, True), (forget_topic.MAX_ROWS + 1, False)])
def test_more_rows_than_the_forgets_own_cap_are_not_listed(svc, rig, count, offered):  # noqa: F811
    for n in range(count):
        _seed(svc, f"r-{n}", f"Orlith has painted fence number {n}", user_turn_id=f"ut-{n}")
    out = _says(rig, "chat", ASK)
    assert ("things it could be" in out.reply) if offered else _fixed(out)


@pytest.mark.parametrize("lane,offered", [("voice", False), ("chat", True)])
def test_a_private_fact_is_not_read_out_in_the_room(svc, rig, lane, offered):  # noqa: F811
    _seed(svc, "r-ill", "User's neighbour Orlith was diagnosed with diabetes")
    out = _says(rig, lane, ASK)
    assert ("diabetes" in out.reply) is offered and (offered or _fixed(out))


# ── who is speaking ───────────────────────────────────────────────────────────────

def _at_panel(rig, monkeypatch, text, *, signed_in=A, claim=None, verdict=None):
    """A turn of the panel DEVICE: ``signed_in`` is the fresh PIN sign-in there, ``claim`` / ``verdict`` what the speaker gate said."""
    async def fresh(panel_id, fallback_db=None, *, only_user=None):
        return signed_in if only_user in (None, signed_in) else None

    monkeypatch.setenv("ZOE_VOICE_IDENT", "1")
    monkeypatch.setattr(vt, "_resolve_fresh_panel_member", fresh)
    monkeypatch.setattr(vt.VoicePrincipal, "of", classmethod(lambda cls, *_a, **_k: cls(claim, "voice_claim" if claim else "none")))
    payload = {"text": text, "panel_id": rig.panel, "session_id": rig.voice_session}
    return asyncio.run(vt.voice_command(payload, {**DEVICE, "panel_id": rig.panel}, stream=False, db=rig.db))


def test_a_recognised_voice_is_offered_its_own_fact_and_a_voice_nobody_knows_is_not(svc, rig, monkeypatch):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    assert _at_panel(rig, monkeypatch, ASK, claim=A)["reply"] == OFFER
    forget_offer._OPEN.clear()
    out = _at_panel(rig, monkeypatch, ASK)                                                  # signed in at the panel is not who spoke
    assert out["reply"] == forget_topic.CANT_TELL_REPLY and forget_offer._OPEN == {}


@pytest.mark.parametrize("signed_in", [A, None])
def test_a_yes_from_a_voice_nobody_knows_gets_the_pin_and_removes_nothing(svc, rig, monkeypatch, signed_in):  # noqa: F811
    async def challenge(**_kw):
        return {"ok": True, "reply": "PIN?", "status": "awaiting_pin"}

    monkeypatch.setattr(vt, "_request_voice_identity_challenge", challenge)
    _seed(svc, "r-boat", BOAT)
    _at_panel(rig, monkeypatch, ASK, claim=A)
    assert _at_panel(rig, monkeypatch, "yes", signed_in=signed_in)["reply"] == "PIN?" and rig.erased == []
    assert _at_panel(rig, monkeypatch, "yes", claim=A)["reply"] == forget_offer.DONE_REPLY       # the replay, once the PIN says who it was
    assert rig.erased == [(A, "r-boat")]


def test_a_yes_from_another_member_removes_nothing_and_ends_the_question(svc, rig, monkeypatch):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _at_panel(rig, monkeypatch, ASK, claim=A)
    _at_panel(rig, monkeypatch, "yes", claim=B)
    assert rig.erased == [] and forget_offer._OPEN == {} and _status(svc, "r-boat") == "approved"


def test_a_refused_voice_removes_nothing(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "voice", ASK)
    out = asyncio.run(forget_offer.answer(rig.panel, "yes", A, speaker_verified=False))
    assert out.reply == pa.UNVERIFIED_SPEAKER_REPLY and rig.erased == [] and forget_offer._OPEN == {}


def test_a_chat_turn_in_voice_mode_is_offered_nothing_and_cannot_say_yes(svc, rig):  # noqa: F811
    """It names an account, not a speaker. What holds it: with its appended instructions the turn is neither a forget nor an answer."""
    assert forget_route.decide(ASK + "\n" + vt._VOICE_SYSTEM_PROMPT_SUFFIX) is None
    suffix = "\n" + vt._VOICE_SYSTEM_PROMPT_SUFFIX
    _seed(svc, "r-boat", BOAT)
    assert _says(rig, "chat_ns", ASK).reply == OFFER                                        # control: the same turn, typed
    _says(rig, "chat_ns", "yes" + suffix)
    assert rig.erased == [] and forget_offer._OPEN == {}
    assert OFFER not in _says(rig, "chat_ns", ASK + suffix).reply and forget_offer._OPEN == {}


def test_a_guest_is_offered_nothing(svc):  # noqa: F811
    async def go(user):
        with forget_offer.may_ask("s", spoken=False):
            return await forget_offer.ask(svc, user, "Orlith saving up")

    for user in ("guest", A):
        _seed(svc, f"r-{user}", BOAT, owner=user)
    assert asyncio.run(go("guest")) == "" and asyncio.run(go(A)) == OFFER
    forget_offer._OPEN.clear()


def test_a_lane_that_would_not_hear_the_yes_asks_nothing(svc, rig):  # noqa: F811
    import fast_tiers

    _seed(svc, "r-boat", BOAT)
    out = asyncio.run(fast_tiers.resolve(ASK, A, "s-livekit", channel="livekit"))
    assert out.reply == forget_topic.CANT_TELL_REPLY and forget_offer._OPEN == {}


def test_a_member_delete_drops_the_open_question(svc, rig):  # noqa: F811
    _seed(svc, "r-boat", BOAT)
    _says(rig, "chat", ASK)
    forget_topic.forget_user(B)
    assert len(forget_offer._OPEN) == 1
    forget_topic.forget_user(A)
    assert forget_offer._OPEN == {}


# ── the words of an answer ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind,texts", {
    "yes": ["yes", "Yes.", "yeah", "yes please", "sure, go ahead", "yes, forget it", "yes forget that please", "please forget it", "delete it", "go ahead"],
    "no": ["no", "nope", "no thanks", "never mind", "no, keep it", "leave it", "no don't forget it", "yes, no, don't", "cancel that"],
    "unclear": ["forget it", "forget that", "ok forget it", "okay", "alright", "ok maybe later", "save it", "yes?", "add it"],
    "": ["yes and turn on the lights", "what's the weather", "yes let's book the flight", "I love boats", "delete it from the shopping list", ""],
}.items(), ids=lambda v: v if isinstance(v, str) else "")
def test_what_counts_as_a_yes(kind, texts):
    one = forget_offer.Offer(A, [("r", BOAT)], 0.0)
    assert {t: forget_offer._read(one, t)[0] for t in texts} == {t: kind for t in texts}


@pytest.mark.parametrize("text,read", [
    ("the first one", ("yes", 0)), ("number two", ("yes", 1)), ("one", ("yes", 0)), ("forget the third one please", ("yes", 2)), ("2", ("yes", 1)),
    ("the boat", ("narrow", 0)), ("the one about the bees", ("narrow", 1)), ("no", ("no", 0)), ("that one", ("", 0)),
    ("not the first one", ("no", 0)), ("the first and the second one", ("", 0)), ("Orlith", ("", 0)), ("set a timer for two minutes", ("", 0)),
    ("the second one?", ("", 0))])
def test_what_counts_as_a_choice(text, read):
    three = forget_offer.Offer(A, [("r0", BOAT), ("r1", BEES), ("r2", DRUM)], 0.0)
    got = forget_offer._read(three, text)
    assert got == read or (got[0] != "yes" and got[0] != "narrow" and read[0] in ("", "no")), got


def test_a_choice_past_the_end_of_the_list_is_none():
    assert forget_offer._pick("the third one", 2) is None and forget_offer._pick("the third one", 3) == 2


# ── the flag ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "on", "shadow", "off"])
@pytest.mark.parametrize("lane", LANES)
def test_without_the_value_nothing_new_runs(svc, rig, monkeypatch, lane, value):  # noqa: F811
    def boom(*_a, **_k):
        raise AssertionError("called with the offer off")

    monkeypatch.delenv("ZOE_FORGET_ALIAS_SWEEP") if value is None else monkeypatch.setenv("ZOE_FORGET_ALIAS_SWEEP", value)
    for name in ("ask", "heard", "answer", "may_ask", "asked", "pause", "drop"):
        monkeypatch.setattr(forget_offer, name, boom)
    _seed(svc, "r-boat", BOAT)
    out = _says(rig, lane, ASK)
    assert out.reply == forget_topic.CANT_TELL_REPLY and out.stage.startswith("tier:forget_route:")
    _says(rig, lane, "yes")
    assert rig.erased == [] and _status(svc, "r-boat") == "approved"


def test_the_value_keeps_everything_the_sweep_does(monkeypatch):
    monkeypatch.setenv("ZOE_FORGET_ALIAS_SWEEP", "offer")
    assert memory_forget_alias.mode() == "on" and forget_route.offers_on()
    monkeypatch.delenv("ZOE_FORGET_ALIAS_SWEEP")
    assert memory_forget_alias.mode() == "on" and not forget_route.offers_on()
