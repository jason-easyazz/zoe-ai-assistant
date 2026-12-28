"""A forget takes what was named and nothing beside it (#3156, two review findings on the early forget route).

1. "forget that my cat likes jazz" is ONE note's forget. ``memories_voice`` (its flag on) erases the note that says it and asks about one
   that says the opposite; the topic forget erases every note with those words, "my cat no longer likes jazz" too. The early route claims
   the turn before that tier, so it runs the tier's own handler for the wording the tier's own detector accepts.
2. A forget of one name closes the just-added item cards that name it, not every card of the member. A member erase closes them all.

The REAL handlers run against a real ``MemoryService`` over an in-memory collection; only the card's item type is a stand-in (its rows are
a dict). Invented people and facts only."""
from __future__ import annotations

import asyncio

import pytest

import forget_redact
import forget_route
import intent_router
import memories_voice
import memory_space
import panel_item_card as pic
import provenance_answers
import turn_forget
from test_forget_reworded_entity import A, B, NEAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_forget_route import LANES, LIVE, _ask, _by_route, _says, denied, lanes  # noqa: F401  (fixtures)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

SAID = "forget that my cat likes jazz"
LIKES = "User's cat likes jazz"
NO_LONGER = "User's cat no longer likes jazz"


# ── 1. the fact: the narrower handler keeps its place ──────────────────────────

@pytest.fixture
def notes(svc, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    memories_voice.reset()
    yield svc
    memories_voice.reset()


@pytest.mark.parametrize("ask", [SAID, "could you forget that my cat likes jazz?", "no, please forget that my cat likes jazz"])
def test_the_opposite_note_survives(notes, ask):
    _seed(notes, "r-opposite", NO_LONGER, dist=NEAR, user_turn_id="t-later")
    assert _ask(ask) == memories_voice.DIFFERENT_REPLY and _status(notes, "r-opposite") == "approved"
    _seed(notes, "r-says-it", LIKES, dist=NEAR, user_turn_id="t-first")                                       # and the note that says it still goes
    reply = _ask(ask)
    assert reply.startswith("Done") and _status(notes, "r-says-it") != "approved", reply
    assert _status(notes, "r-opposite") == "approved"


def test_two_notes_that_say_it_are_asked_about(notes):
    for rid, text in (("r-1", "User's cat likes jazz piano"), ("r-2", "User's cat likes jazz drums")):
        _seed(notes, rid, text, dist=NEAR)
    assert _ask(SAID) == memories_voice.WHICH_REPLY
    assert _status(notes, "r-1") == _status(notes, "r-2") == "approved"


def test_control_the_topic_handler_erases_the_opposite_note(notes, monkeypatch):
    """Why the order matters: the same request with the notes tier off (as on main) is a topic, and takes both."""
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "0")
    _seed(notes, "r-opposite", NO_LONGER, dist=NEAR)
    _ask(SAID)
    assert _status(notes, "r-opposite") != "approved"


def test_a_note_a_grown_up_added_is_not_the_members_to_erase(notes):
    _seed(notes, "r-curated", LIKES, dist=NEAR, origin=memory_space.CURATED_ORIGIN)
    assert _ask(SAID) == memories_voice.CURATED_REPLY and _status(notes, "r-curated") == "approved"


@pytest.fixture
def facts(monkeypatch):
    """The notes tier on, its handler recorded."""
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    got: list = []

    async def forget_fact(member, words, **_k):
        got.append((member, words))
        return "ONE NOTE"

    monkeypatch.setattr(memories_voice, "forget_fact", forget_fact)
    return got


@pytest.mark.parametrize("lane", LANES)
def test_every_lane_sends_the_fact_wording_to_the_notes_handler(lanes, facts, lane):  # noqa: F811
    rig, ran = lanes
    _by_route(_says(rig, lane, "please forget that my cat likes jazz"), "ONE NOTE")
    assert facts == [(rig.user, "my cat likes jazz")] and ran == []
    for other in (LIVE, "forget that Yorrin moved to Lunbridge", "forget that"):       # wording its detector does not accept
        _by_route(_says(rig, lane, other), "HANDLER REPLY")
    assert len(facts) == 1 and len(ran) == 3


def test_a_role_setting_does_not_block_it_either(denied, facts, monkeypatch):  # noqa: F811
    async def child(_member):
        return "child"

    monkeypatch.setattr(memories_voice, "review_verdict", child)
    rig, ran, asked = denied
    _by_route(_says(rig, "voice", SAID), "ONE NOTE")
    assert len(facts) == 1 and ran == [] and asked == []


def test_who_is_asking_is_still_checked(facts):
    def ask(user, verified=None):
        return asyncio.run(forget_route.answer(SAID, user, speaker_verified=verified)).reply

    assert ask(A, False) == provenance_answers.UNVERIFIED_SPEAKER_REPLY and facts == []
    assert "who you are" in ask("guest") and facts == []
    assert ask(A) == "ONE NOTE" and len(facts) == 1


def test_a_notes_handler_that_breaks_is_said(facts, monkeypatch):
    import forget_topic

    async def broken(*_a, **_k):
        raise RuntimeError("down")

    monkeypatch.setattr(memories_voice, "forget_fact", broken)
    assert asyncio.run(forget_route.answer(SAID, A)).reply == forget_topic.UNFINISHED_REPLY


def test_the_brains_next_turn_starts_without_the_old_conversation(facts, monkeypatch):
    fresh: list = []

    async def note(user):
        fresh.append(user)

    monkeypatch.setattr(intent_router, "_note_forget_session", note)
    asyncio.run(forget_route.answer(SAID, A))
    assert fresh == [A]


# ── 2. the card: closed only when it names what was forgotten ──────────────────

@pytest.fixture
def cards(svc, monkeypatch):  # noqa: F811
    """``add(panel, title, ...)``: one real card per panel, whose item is a dict here. The forget handlers are the real ones."""
    pic._reset_for_tests()
    rows: dict = {}

    async def save(_owner, req):
        rows[str(len(rows))] = dict(req["slots"])
        return pic.Saved([str(len(rows) - 1)], f"Added: {req['slots']['title']}.")

    async def fetch(_owner, item_id):
        return rows.get(item_id)

    async def revise(_owner, item_id, updates, still_open):
        if not still_open():
            return "late"
        rows[item_id].update(updates)
        return "ok"

    async def nothing(*_a, **_k):
        return "ok"

    monkeypatch.setitem(pic._TYPES, "thing", pic.Adapter("thing", lambda: True, save, fetch, revise, nothing, nothing, lambda *_a: None))

    async def add(panel, title, *, owner=A, turn_key="", **slots):
        return (await pic.add("thing", panel, owner, {"slots": {"title": title, **slots}}, turn_key=turn_key, listening=True)).card_id

    yield add
    pic._reset_for_tests()


SHED = "forget what I told you about the garden shed"


def _told(svc):  # noqa: F811
    _seed(svc, "r-shed", "User painted the garden shed green", dist=NEAR)
    _seed(svc, "r-jazz", LIKES, dist=NEAR)
    turn_forget.note_user_turn(A, "the bees at Pellam's are asleep")


def _open(*ids):
    return [not pic.get(i).closed for i in ids]


def _forget(text, user=A):
    out = asyncio.run(forget_route.answer(text, user))
    assert out.tier == "forget_route"


@pytest.mark.parametrize("redact", ["1", "0"])
@pytest.mark.parametrize("ask,named", [(LIVE, "Dinner with Yorrin"), (SHED, "Paint the garden shed"), (SAID, "Jazz records for the cat who likes jazz"),
                                       (SAID, "Cat likes jazz"), ("forget that", "Bees at Pellam's")])
def test_a_forget_closes_the_card_that_names_it_and_no_other(cards, svc, monkeypatch, ask, named, redact):  # noqa: F811
    """A name, a topic, a fact in the notes tier's wording, the last thing said: each by its real handler, one way out."""
    monkeypatch.setenv("ZOE_FORGET_REDACT", redact)
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _told(svc)

    async def two():
        return await cards("p1", named), await cards("p2", "Dentist"), await cards("p3", named, owner=B)

    ids = asyncio.run(two())
    assert _open(*ids) == [True, True, True]
    _forget(ask)
    assert _open(*ids) == [False, True, True]                       # another member's card is theirs
    gone, kept = pic.get(ids[0]), pic.get(ids[1])
    assert gone.line == "" and gone.words == [] and kept.line == "Added: Dentist."


def test_the_last_thing_said_and_already_noted_closes_its_card(cards, svc):  # noqa: F811
    said = "the bees at Pellam's are asleep"
    turn_forget.note_user_turn(A, said)
    _seed(svc, "r-bees", "Pellam's bees are asleep", dist=NEAR, user_turn_id=sorted(turn_forget.extractor_turn_ids(said))[0])

    async def two():
        return await cards("p1", "Bees at Pellam's"), await cards("p2", "Dentist")

    ids = asyncio.run(two())
    _forget("forget that")
    assert _status(svc, "r-bees") != "approved" and _open(*ids) == [False, True]


@pytest.mark.parametrize("ask", [LIVE, SHED])
def test_a_card_left_open_still_works(cards, svc, ask):  # noqa: F811
    _told(svc)
    cid = asyncio.run(cards("p1", "Dentist"))
    _forget(ask)
    assert asyncio.run(pic.revise(cid, A, {"title": "Dentist, upstairs"})).status == "ok"
    assert asyncio.run(pic.read(cid, A))[1]["title"] == "Dentist, upstairs"


def _caches(monkeypatch, redact="1"):
    """The per-turn caches with words in them, one that holds only ids, and the brain's warm prefix."""
    import conversation_context
    import voice_session_bridge

    purged: list = []

    async def roster(user):
        purged.append(user)

    monkeypatch.setenv("ZOE_FORGET_REDACT", redact)
    monkeypatch.setattr(forget_redact, "roster_forget", roster)
    monkeypatch.setattr(voice_session_bridge, "_by_user", {A: "words", B: "words"})
    monkeypatch.setattr(conversation_context, "_DEVICE_BY_PERSON", {A: "id"})
    return lambda: (sorted(voice_session_bridge._by_user), sorted(conversation_context._DEVICE_BY_PERSON), purged)


@pytest.mark.parametrize("redact", ["1", "0"])
@pytest.mark.parametrize("ask", [LIVE, SAID, SHED, "forget that"])
def test_a_finished_forget_drops_the_words_kept_for_the_next_turn(cards, svc, monkeypatch, ask, redact):  # noqa: F811
    """The held words and the brain's warm prefix, whatever ZOE_FORGET_REDACT says: only the transcript follows that switch. Another member's
    stay, and so do the caches of ids after a forget that is not of a name (``on_forget`` drops those with the switch on)."""
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _told(svc)
    _seed(svc, "r-yorrin", "User's friend Yorrin keeps goats", dist=NEAR)
    left = _caches(monkeypatch, redact)
    _forget(ask)
    words, ids, purged = left()
    assert words == [B] and set(purged) == {A} and ids == ([] if ask == LIVE and redact == "1" else [A])


def test_a_name_left_only_in_a_waiting_row_comes_out_the_same_way(cards, svc, monkeypatch):  # noqa: F811
    """No saved note has the name, an unconfirmed one does: that row goes, so the forget finished. The erase of the bytes is the one stand-in."""
    async def erase_rows(user_id, ids, **_k):
        for rid in ids:
            svc._col.rows.pop(rid)
        return {"rows_removed": len(ids), "physical": {"ok": True}}

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    _seed(svc, "r-old", "User's neighbour Marlo mends clocks", dist=NEAR, status="pending")
    left = _caches(monkeypatch, "0")
    _forget("forget everything I told you about Marlo")
    assert "r-old" not in svc._col.rows and left()[0] == [B]


def test_a_name_nobody_told_her_clears_no_words(cards, svc, monkeypatch):  # noqa: F811
    left = _caches(monkeypatch, "0")
    _forget("forget everything I told you about Marlo")
    assert left()[0] == [A, B]


@pytest.mark.parametrize("broken", ["nothing there", "says the opposite", "someone else's", "store down"])
def test_a_forget_that_forgot_nothing_closes_nothing(cards, svc, monkeypatch, broken):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    ask, named = SAID, "Cat likes jazz"
    if broken == "nothing there":
        ask, named = "forget what I told you about the garden shed", "Paint the garden shed"
    elif broken == "says the opposite":
        _seed(svc, "r-opposite", NO_LONGER, dist=NEAR)
    elif broken == "someone else's":
        _seed(svc, "r-curated", LIKES, dist=NEAR, origin=memory_space.CURATED_ORIGIN)
    else:
        async def down(*_a, **_k):
            raise RuntimeError("down")

        _seed(svc, "r-jazz", LIKES, dist=NEAR)
        monkeypatch.setattr(memory_space, "forget_row", down)
    cid = asyncio.run(cards("p1", named))
    left = _caches(monkeypatch)
    _forget(ask)
    assert _open(cid) == [True] and left() == ([A, B], [A], [])


@pytest.mark.parametrize("words", ["forget that", "delete that"])
@pytest.mark.parametrize("how", ["tapped", "named"])
def test_the_forget_of_a_tapped_or_named_note_closes_its_card_too(cards, svc, monkeypatch, how, words):  # noqa: F811
    import fast_tiers
    import memory_provenance as mp

    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _seed(svc, "r-jazz", LIKES, dist=NEAR)

    async def two():
        return await cards("p1", "Cat likes jazz"), await cards("p2", "Dentist")

    ids = asyncio.run(two())
    mp.note_user_turn(A, "why did you say that", "s")
    if how == "tapped":
        memories_voice.tap("p9", A, "r-jazz", "Your cat likes jazz")
    else:
        mp.mark_explained(A, "r-jazz", text=LIKES)
    ctx = {"panel_id": "p9", "scope_user": A}
    out = asyncio.run(fast_tiers.resolve(words, A, "s", channel="voice", extra_ctx=ctx, phase="forget" if words == "forget that" else "conversation"))
    assert out.reply.startswith("Done") and _status(svc, "r-jazz") != "approved"
    assert _open(*ids) == [False, True]


def test_the_retry_of_the_turn_that_made_a_closed_card_hears_nothing_of_it(cards, svc, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _told(svc)

    async def go():
        await cards("p1", "Cat likes jazz", turn_key="t1")
        await cards("p2", "Dentist", turn_key="t2")
        await forget_route.answer(SAID, A)
        return [(await pic.add("thing", "p1", A, {"slots": {"title": "x"}}, turn_key=k, listening=True)) for k in ("t1", "t2")]

    named, other = asyncio.run(go())
    assert named.forgotten and "jazz" not in (named.line or "") and "Dentist" in other.line


@pytest.mark.parametrize("words,text,names", [
    ("the garden shed", "Paint the garden shed", True), ("the garden shed", "Garden party", False),
    ("dinner with Yorrin on Friday", "Dinner with Yorrin", True), ("dinner with Yorrin on Friday", "Dinner", False),
    ("User's neighbour Orla bakes bread", "Dinner with Orla", False), ("", "Dentist", False), ("the", "Dentist", False)])
def test_what_names_the_forgotten_thing(words, text, names):
    import forget_topic

    assert forget_topic.names_it(words, text) is names


# ── a write still running when the forget finishes (review of #3172: "forgotten words return on cards") ──

NAMED = [(LIVE, "Dinner with Yorrin"), (SHED, "Paint the garden shed"), (SAID, "Cat likes jazz"), ("forget that", "Bees at Pellam's")]


@pytest.fixture
def held(cards, svc, monkeypatch):  # noqa: F811
    """``during(op, ask)``: the item type's own write is held open while the REAL route answers ``ask``; what the write returned."""
    monkeypatch.setenv("ZOE_MEMORIES_VOICE", "1")
    _told(svc)
    _seed(svc, "r-yorrin", "User's friend Yorrin keeps goats", dist=NEAR)
    pushed: list = []

    async def push(card, op, **_k):
        pushed.append((op, card.id))

    monkeypatch.setattr(pic, "_push", push)

    async def during(op, ask, which="save", user=A):
        running, go = asyncio.Event(), asyncio.Event()
        ad = pic._TYPES["thing"]
        real = getattr(ad, which)

        async def slow(*a):
            done = await real(*a)
            running.set()
            await go.wait()
            return done

        monkeypatch.setattr(ad, which, slow)
        task = asyncio.ensure_future(op())
        await running.wait()
        if ask:
            assert (await forget_route.answer(ask, user)).tier == "forget_route"
        monkeypatch.setattr(ad, which, real)
        go.set()
        return await task

    during.pushed = pushed
    return during


def _add(title, *, owner=A, key=""):
    return lambda: pic.add("thing", "p1", owner, {"slots": {"title": title}}, turn_key=key, listening=True)


@pytest.mark.parametrize("ask,named", NAMED)
def test_a_save_still_running_when_the_forget_finishes_opens_no_card_with_it(held, ask, named):
    async def go():
        out = await held(_add(named, key="t1"), ask)
        return out, await _add(named, key="t1")()                   # and the retry of the same words hears nothing either

    out, again = asyncio.run(go())
    assert out.forgotten and out.card_id == "" and out.line == pic.OK_LINE and held.pushed == []
    assert again.forgotten and again.line == pic.OK_LINE
    assert not [c for c in pic._CARDS.values() if c.line or c.words]


@pytest.mark.parametrize("ask", [SHED, SAID, "forget that", None])
def test_an_unrelated_save_still_running_opens_normally(held, ask):
    out = asyncio.run(held(_add("Dentist"), ask))
    assert out.line == "Added: Dentist." and _open(out.card_id) == [True] and held.pushed[-1] == ("open", out.card_id)


def test_another_members_save_with_the_same_words_opens(held):
    out = asyncio.run(held(_add("Paint the garden shed", owner=B), SHED))
    assert not out.forgotten and _open(out.card_id) == [True]


def test_a_forget_that_found_nothing_stops_no_save(held):
    out = asyncio.run(held(_add("Mend the kitchen clock"), "forget what I told you about the kitchen clock"))
    assert not out.forgotten and _open(out.card_id) == [True] and pic._STAMPS == {}


@pytest.mark.parametrize("ask,named", NAMED)
def test_a_card_asked_for_after_the_forget_is_a_new_statement(held, monkeypatch, ask, named):
    """At once, and after the stamp has run out (``CAP_S``): the words were said again."""
    async def go():
        await held(_add("Dentist"), ask)
        first = await _add(named)()
        now = pic.time.monotonic
        monkeypatch.setattr(pic.time, "monotonic", lambda: now() + pic.CAP_S + 1)
        return first, await _add(named)(), pic._drop_stamps(pic.time.monotonic())

    for out in asyncio.run(go())[:2]:
        assert not out.forgotten and out.card_id and out.line == f"Added: {named}."
    assert pic._STAMPS == {}


@pytest.mark.parametrize("why", ["too old", "too many", "not readable"])
def test_a_stamp_that_is_gone_still_stops_the_save_it_was_for(held, monkeypatch, why):
    """Dropped stamps leave their time: a save older than one is refused unread, whatever it is about. Bounded, never open."""
    import forget_topic

    async def op():
        out = await _add("Paint the garden shed")()
        return out

    if why == "not readable":
        monkeypatch.setattr(forget_topic, "print_names", lambda *_a: 1 / 0)
        monkeypatch.setattr(forget_topic, "names_it", lambda *_a: False)

    async def go():
        real = pic.member_erased_since

        async def then(s):
            if why == "too many":
                for i in range(pic._MAX_STAMPS + 1):
                    pic.stamp(A, f"invented thing number{i}")
                assert len(pic._STAMPS[A]) == pic._MAX_STAMPS
            if why == "too old":
                now = pic.time.monotonic
                monkeypatch.setattr(pic.time, "monotonic", lambda: now() + pic.CAP_S + 1)
            return await real(s)

        monkeypatch.setattr(pic, "member_erased_since", then)
        return await held(op, SHED)

    out = asyncio.run(go())
    assert out.forgotten and out.card_id == ""


@pytest.mark.parametrize("ask,line", [(SHED, pic.OK_LINE), (None, "It is now Paint the garden shed.")])
def test_a_change_still_running_when_the_forget_finishes_says_and_shows_nothing(held, ask, line):
    async def go():
        cid = (await _add("Dentist")()).card_id
        held.pushed.clear()
        return await held(lambda: pic.revise(cid, A, {"title": "Paint the garden shed"}, line="It is now Paint the garden shed."), ask, "revise")

    out = asyncio.run(go())
    assert out.line == line and ("changed" in [op for op, _ in held.pushed]) is (ask is None)


def test_a_turns_history_goes_only_when_the_finished_forget_is_about_it(held):
    """What the spoken lane asks before it stores the turn."""
    async def go():
        mark = pic.seen(A)
        await forget_route.answer(SHED, A)
        return [await pic.forget_touches(mark, (t,)) for t in ("put paint the garden shed on Friday", "put the dentist on Friday")] \
            + [await pic.forget_touches(pic.seen(A), ("put paint the garden shed on Friday",))]

    assert asyncio.run(go()) == [True, False, False]


def test_a_stamp_keeps_no_word_and_goes_with_the_member(held):
    asyncio.run(forget_route.answer(SHED, A))
    assert pic._STAMPS[A]
    for word in ("garden", "shed", "green", "Yorrin"):
        assert word not in repr((pic._STAMPS, pic._BLIND)).lower()
    pic.stamp(B, "something of theirs")
    pic._BLIND[A] = 1.0
    pic.forget_member(A)
    assert set(pic._STAMPS) == {B} and A not in pic._BLIND


@pytest.mark.parametrize("words", ["the garden shed", "dinner with Yorrin on Friday", "User's neighbour Orla bakes bread", "my mum's heart", "", "the",
                                   "forgetting", "Yorrin", "it is what it is"])
def test_the_hashed_comparison_is_the_same_rule(words):
    import forget_topic

    texts = ["Paint the garden shed", "Garden party", "Dinner with Yorrin", "Dinner", "Dinner with Orla", "Dentist", "", "Mother: heart check",
             "Orla's bread", "neighbours", "it is", "Friday dinner"]
    kept = forget_topic.name_print(words, pic._hashed)
    assert [forget_topic.print_names(kept, t, pic._hashed) for t in texts] == [forget_topic.names_it(words, t) for t in texts]


def test_the_card_rule_lives_in_one_place():
    """STRUCTURE: the route's exit is the only one that asks for the cards that name a topic, a fact or a note."""
    import pathlib

    root = pathlib.Path(forget_route.__file__).parent
    users = sorted(p.name for p in [*root.glob("*.py"), *root.glob("routers/*.py")] if "card.close_naming(" in p.read_text())
    assert users == ["forget_route.py"]


def test_a_name_in_any_of_the_items_words_closes_it(cards):
    """Not only in the line Zoe said: a field she did not read back, and a name a later edit brought in."""
    async def two():
        cid = await cards("p2", "Dinner")
        await pic.revise(cid, A, {"title": "Dinner with Yorrin"})
        return await cards("p1", "Dinner", location="Yorrin's house"), cid, await cards("p3", "Dinner", location="Lunbridge")

    ids = asyncio.run(two())
    _forget(LIVE)
    assert _open(*ids) == [False, False, True]


def test_a_retried_turn_about_something_else_keeps_its_answer(cards):
    async def go():
        named, other = await cards("p1", "Dinner with Yorrin", turn_key="t1"), await cards("p2", "Dentist", turn_key="t2")
        await forget_route.answer(LIVE, A)
        return named, other, await cards("p1", "Dinner with Yorrin", turn_key="t1"), await cards("p2", "Dentist", turn_key="t2")

    named, other, named_again, other_again = asyncio.run(go())
    assert named and not named_again and other_again == other


def test_the_erase_of_the_member_still_closes_every_card(cards):
    async def two():
        return await cards("p1", "Dinner with Yorrin", turn_key="t1"), await cards("p2", "Dentist", turn_key="t2"), await cards("p3", "Dentist", owner=B)

    ids = asyncio.run(two())
    forget_redact.clear_turn_caches(A)                              # what ``MemoryService.delete_user`` calls
    assert _open(*ids) == [False, False, True] and pic.get(ids[1]).line == "" and pic._TURNS["t2"][3] is True


def test_a_save_still_running_when_a_name_is_forgotten_is_not_started_again(cards):
    """What it will say is not known yet, so it is taken as named (as before): its retry saves nothing."""
    async def go():
        first = asyncio.ensure_future(cards("p1", "Dentist", turn_key="t1"))
        await asyncio.sleep(0)
        assert not pic._TURNS["t1"][2].done()
        pic.forget_member(A, lambda text: "Yorrin" in text)
        assert pic._TURNS["t1"][2:] == (None, True)
        again = await pic.add("thing", "p1", A, {"slots": {"title": "Dentist"}}, turn_key="t1", listening=True)
        await first
        return again

    assert asyncio.run(go()).forgotten
