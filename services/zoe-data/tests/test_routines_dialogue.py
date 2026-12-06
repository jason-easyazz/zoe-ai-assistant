"""Routines by voice, the managing half (``routines_dialogue.py``, reached through ``routines_tier.tier``): the guided creation
asks one closed question at a time and saves nothing before "yes"; a change is confirmed first; a pause needs only a household
member; managing needs a recognised adult; any other voice or a cancel ends the dialogue with nothing saved; the erasers drop
what was said. Flag-off and every other utterance are untouched (the tier's own corpus test, and the 49 main scenarios).

Synthetic members only: ``m-alex`` / ``m-sam`` adults, ``m-riley`` a child (``member_role`` stubbed).
"""
from __future__ import annotations

import pytest

import routines_dialogue as rd
import routines_store as rs
import routines_tier as rt
from routines_support import ALEX, RILEY, SAM, run, store  # noqa: F401 - store is a fixture

pytestmark = pytest.mark.ci_safe
ROLES = {ALEX: "adult", SAM: "adult", RILEY: "child"}


@pytest.fixture
def on(store, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ZOE_ROUTINES", "on")
    monkeypatch.setenv("ZOE_ROUTINE_VOICE", "on")

    async def role(uid):
        return ROLES.get(uid)

    monkeypatch.setattr(rs, "member_role", role)
    store.conn.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT, role TEXT)")
    store.conn.executemany("INSERT INTO users VALUES (?, ?, ?)", [(ALEX, "Alex", "user"), (SAM, "Sam", "user"),
                                                                   (RILEY, "Riley", "user")])
    store.conn.commit()
    rd.reset()
    yield store
    rd.reset()


def say(text, member=ALEX, session="s1", *, verified=True):
    res = run(rt.tier(text, "panel-1", session, channel="voice",
                      extra_ctx={"panel_id": "panel-1", "scope_user": member, "speaker_verified": verified}))
    return res.reply if res is not None else None


def _count(db):
    return db.q("SELECT COUNT(*) FROM routines")[0][0]


def test_the_guided_creation_asks_each_closed_question_and_saves_only_on_yes(on):
    """Control run: with the ``confirm`` step saving on any answer, "no" below creates a routine."""
    assert say("set up a new routine") == "Who is it for: you, Riley or the whole house?"
    assert say("Riley").startswith("Which part of the day")
    assert say("the morning").startswith("Which days")
    assert say("school days") == "What's the first step?"
    assert say("Brush your teeth.") == "Is that a tick, something to take, or a medicine?"
    assert say("a tick") == "Got it. Next step, or say that's all."
    say("the library bag")
    say("something to take")
    assert _count(on) == 0                                               # nothing yet
    assert say("that's all") == ("A morning routine for Riley, school days: Brush your teeth and the library bag "
                                 "(something to take). Shall I save it?")
    assert say("yes") == "Saved. Riley's morning routine has 2 steps."
    r = run(rs.manageable_routines(ALEX))[0]
    assert (r["user_id"], r["created_by"], r["given"], r["anchor"], r["days_rule"]) == (
        RILEY, ALEX, True, "waking", rs.DAY_CHOICES["school_days"])
    assert [(s["text"], s["kind"]) for s in r["steps"]] == [("Brush your teeth", "check"), ("the library bag", "take_with")]


def test_no_and_cancel_save_nothing_and_another_voice_ends_it(on):
    """Control run: with the "another voice" ``close`` dropped from ``answer``, SAM's "Riley" is taken as ALEX's answer (it gets
    "Which part of the day..." and the dialogue stays open)."""
    for answer in ("no",):
        say("make a routine for me")
        say("bedtime")
        say("every day")
        say("read a book")
        say("tick")
        say("that's all")
        assert say(answer) == "OK, I haven't saved it."
    say("create a routine")
    assert say("never mind") == rd.CANCELLED
    say("create a routine")
    assert say("Riley", member=SAM) is None                                # SAM's turn is not ALEX's answer: not ours
    assert rd._open("s1") is None                                          # and ALEX's dialogue is gone
    assert _count(on) == 0


def test_a_child_sets_up_their_own_routine_by_voice(on):
    """Owner answer 2026-11-30. Control run: with the child branch removed the child is asked "who is it for"."""
    assert say("set up a new routine", member=RILEY).startswith("Which part of the day")
    for word in ("bedtime", "every day", "read a book", "tick", "that's all"):
        out = say(word, member=RILEY)
    assert out.startswith("A bedtime routine for you, every day: read a book.")
    assert say("yes", member=RILEY) == "Saved. Your bedtime routine has 1 step."
    r = run(rs.manageable_routines(RILEY))[0]
    assert (r["user_id"], r["given"]) == (RILEY, False)


def test_a_child_does_not_set_up_a_routine_for_someone_else_and_an_unrecognised_voice_nothing(on):
    """Control run: with the ``verified`` check dropped the unrecognised adult starts the dialogue."""
    assert say("set up a routine for Sam", member=RILEY) == "Ask a grown-up to set up a routine for someone else."
    assert say("set up a new routine", verified=False) == rd.NOT_RECOGNISED
    assert rd._open("s1") is None


def test_a_medicine_is_refused_on_a_house_routine_and_asked_again(on):
    say("make a routine for the house")
    say("dinner")
    say("every day")
    say("feed the dog")
    assert say("medicine").startswith("A medicine can't go on a house routine")
    assert say("tick").startswith("Got it")


def _kids_routine():
    return run(rs.create_for(ALEX, RILEY, "Morning", "waking", steps=[("teeth", "check"), ("bag", "take_with")]))


def test_changes_are_confirmed_first(on):
    """Add, remove, move, rename and delete each ask first. Control runs: with ``confirm_change`` acting on "no" the step is
    added; with the move made at once (no ``confirm_change``) the move's question is "Done. shoes is first now."."""
    r = _kids_routine()
    assert say("add shoes to Riley's morning routine every day") == "Add shoes to Riley's morning routine every day?"
    assert say("no") == "OK, I haven't changed it."
    assert say("add shoes to Riley's morning routine every day")
    assert say("yes") == "Added. shoes is on Riley's morning routine every day now."
    assert say("take teeth off Riley's morning routine") == "Take teeth off Riley's morning routine?"
    say("yes")
    assert [s["text"] for s in run(rs.manageable_routines(ALEX))[0]["steps"]] == ["bag", "shoes"]
    assert say("move shoes to the start of Riley's morning routine") == "Move shoes to the start of Riley's morning routine?"
    assert say("no") == "OK, I haven't changed it."
    assert [s["text"] for s in run(rs.manageable_routines(ALEX))[0]["steps"]] == ["bag", "shoes"]
    say("move shoes to the start of Riley's morning routine")
    assert say("yes") == "Done. shoes is first now."
    assert [s["text"] for s in run(rs.manageable_routines(ALEX))[0]["steps"]] == ["shoes", "bag"]
    assert say("rename Riley's morning routine to school morning") == "Call Riley's morning routine School morning?"
    say("yes")
    assert say("delete Riley's school morning routine") == "Delete Riley's school morning routine?"
    assert say("yes") == "Deleted Riley's school morning routine."
    assert _count(on) == 0 and r


def test_the_child_may_add_but_not_remove_by_voice(on):
    _kids_routine()
    say("add fish food to my morning routine every day", member=RILEY)
    assert say("yes", member=RILEY).startswith("Added.")
    say("take teeth off my morning routine", member=RILEY)
    assert say("yes", member=RILEY) == rd.NEEDS_ADULT


def test_anyone_recognised_pauses_and_resumes_and_an_unknown_voice_does_not(on):
    """Owner decision 2026-11-30, "I think we allowed it for anyone recognised with the future step of permissions in settings"
    (it narrows the earlier "anyone at home": an unknown voice no longer pauses). Control run: with the pause path ahead of the
    ``verified`` check the unverified pause below is taken."""
    r = _kids_routine()
    assert say("pause my morning routine today", member=RILEY, verified=False) == rd.NOT_RECOGNISED
    assert run(rs.paused_on(RILEY, r["id"])) is False
    assert say("pause my morning routine today", member=RILEY) == "OK, your morning routine is paused for today."
    assert run(rs.paused_on(RILEY, r["id"])) is True
    assert say("pause Riley's morning routine until monday", member=SAM) == "OK, Riley's morning routine is paused until Monday."
    assert say("resume Riley's morning routine") == "OK, Riley's morning routine is back on."
    assert run(rs.paused_on(RILEY, r["id"])) is False


def test_an_unknown_routine_or_step_is_said_plainly_and_nothing_changes(on):
    _kids_routine()
    assert say("delete Riley's lunch routine") == rd.NOT_FOUND
    assert say("take socks off Riley's morning routine") == "I can't find that step."


def test_the_erasers_drop_what_was_said_in_a_dialogue(on):
    """Control run: with ``_forget_caches`` not calling ``routines_dialogue.forget_member`` the step words survive."""
    say("make a routine for me")
    say("bedtime")
    say("every day")
    say("read a secret book")
    run(rs.forget_user(ALEX))
    assert rd._open("s1") is None


@pytest.mark.parametrize("text", ["start my morning routine", "add milk to the shopping list", "done", "yes",
                                  "remind me to take the drill to work tomorrow", "pause the music", "delete the reminder",
                                  "what's next", "stop"])
def test_every_other_utterance_never_reaches_the_dialogue(text):
    assert rd.wants(text, "fresh-session") is False



# -- a carer's spoken tick ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def carers(on):
    on.conn.execute("CREATE TABLE IF NOT EXISTS auth_users (user_id TEXT PRIMARY KEY, role TEXT)")
    on.conn.executemany("INSERT INTO auth_users VALUES (?, ?)", [(ALEX, "admin"), (SAM, "user"), (RILEY, "user")])
    on.conn.commit()
    r = run(rs.create_routine(SAM, "Morning", "waking", steps=[("tablets", "medicine"), ("walk", "check")]))
    run(rs.grant_carer(ALEX, SAM, ALEX))
    return r


def _state(db, text):
    return db.q("SELECT state, actor_user_id FROM routine_day_steps WHERE text = ?", (text,))[0]


def test_a_carer_says_whom_and_the_one_line_is_ticked_with_them_as_actor_and_never_the_medicine(on, carers):
    """Medicine stays as on main (owner's open question; review of a9c99b31, finding 2). Control runs: with ``kind ==
    "medicine"`` dropped from ``may_tick_for`` the carer's "tablets" is ticked; with ``act_for`` replaced by the subject-only
    ``act_tapped`` the walk is refused."""
    assert say("Sam has taken his tablets") is None                      # not tickable for him: not claimed, nothing ticked
    assert _state(on, "tablets") == ("pending", None)
    assert say("tick walk for Sam") == "Ticked walk for Sam."
    assert _state(on, "walk") == ("done", ALEX)


def test_a_pronoun_names_the_one_person_cared_for_and_several_are_asked_about(on, carers):
    """Control runs: with ``_matches`` taking "it" as the one open line again, "she's taken it" ticks the walk; with the
    ``verified`` check dropped from the several-people branch the unknown voice hears "Who for: Riley or Sam?"; with no pending
    choice kept, "Riley" ticks nothing."""
    assert say("she's taken it") is None                                  # "it" is a medicine word: never some other line
    assert say("she's done the walk") == "Ticked walk for Sam."
    run(rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=[("feed the cat", "check")]))
    run(rs.grant_carer(ALEX, RILEY, ALEX))
    assert say("they've done feed the cat", verified=False) == rd.NOT_RECOGNISED   # an unknown voice never hears whom
    assert say("they've done feed the cat") == "Who for: Riley or Sam?"
    assert say("Riley") == "Ticked feed the cat for Riley."                       # the answer to Zoe's question (round 8)
    assert on.q("SELECT COUNT(*) FROM routine_day_steps WHERE state = 'done' AND text = 'feed the cat'")[0][0] == 1


def test_an_unrecognised_carer_another_adult_and_a_stranger_tick_nothing(on, carers):
    """Control run: with the ``verified`` check dropped from ``carer_answer`` the unrecognised voice ticks the walk."""
    assert say("tick walk for Sam", verified=False) == rd.NOT_RECOGNISED
    assert say("Sam has taken his tablets", verified=False) is None       # a medicine line is nobody's to tick for him
    assert _state(on, "walk") == ("pending", None) and _state(on, "tablets") == ("pending", None)


def test_a_named_guest_carer_is_recognised_by_voice(on, carers, monkeypatch):
    """Owner, 2026-12-01: a named guest Zoe recognises by voice, set up as a carer, ticks an ordinary step (never medicine).
    Control run: with ``_named_guest`` returning None the guest's tick is not taken."""
    import named_guests

    ref = rs.guest_ref("p-guest-9")
    on.conn.execute("CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, deleted INTEGER)")
    on.conn.execute("INSERT INTO people VALUES ('p-guest-9', 0)")                 # the guest's person is kept
    on.conn.commit()
    run(rs.grant_carer(ALEX, SAM, ref))
    monkeypatch.setattr(named_guests, "current", lambda: named_guests.Guest("p-guest-9", "Quinn", ALEX))
    res = run(rt.tier("Sam has done his walk", "panel-1", "s9", channel="voice",
                      extra_ctx={"panel_id": "panel-1", "scope_user": None, "speaker_verified": False}))
    assert res is not None and res.reply == "Ticked walk for Sam."
    assert _state(on, "walk") == ("done", ref)
    res = run(rt.tier("Sam has had his tablets", "panel-1", "s9", channel="voice",
                      extra_ctx={"panel_id": "panel-1", "scope_user": None, "speaker_verified": False}))
    assert res is None or res.reply != "Ticked tablets for Sam."
    assert _state(on, "tablets") == ("pending", None)



def test_a_child_pauses_an_adults_routine_by_voice(on):
    """Owner decision 2026-11-30: anyone recognised. Control run: with ``pause=True`` dropped from ``_pause`` this is NOT_FOUND."""
    r = run(rs.create_routine(SAM, "Morning", "waking", steps=["run"]))
    assert say("pause Sam's morning routine today", member=RILEY) == "OK, Sam's morning routine is paused for today."
    assert run(rs.paused_on(SAM, r["id"])) is True


def test_a_recognised_adult_ticks_a_childs_ordinary_step_by_voice_and_never_their_medicine(on):
    """Owner decision 2026-11-30 by voice ("anyone recognised"; medicine left strict). Control run: with ``_household_member``
    answering False the first tick is not taken."""
    run(rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=[("teeth", "check"), ("syrup", "medicine")]))
    assert say("Riley has done her teeth", member=SAM) == "Ticked teeth for Riley."
    assert say("Riley has taken her syrup", member=SAM) is None                  # not her carer: not ticked, not claimed
    assert say("Riley has done her teeth", member=SAM, verified=False) is None   # nothing open left to match
    assert on.q("SELECT state, actor_user_id FROM routine_day_steps WHERE text = 'teeth'") == [("done", SAM)]
    assert on.q("SELECT state FROM routine_day_steps WHERE text = 'syrup'") == [("pending",)]


def test_a_recognised_child_ticks_an_adults_ordinary_step_by_voice_and_an_unknown_voice_does_not(on):
    """Owner decision 2026-11-30, "anyone recognised": a child for an adult too. Control run: with ``may_tick_for``'s member
    clause back to adult-for-child only, the child's tick below is not taken."""
    run(rs.create_routine(SAM, "Morning", "waking", steps=[("run", "check"), ("tablets", "medicine")]))
    assert say("Sam has done his run", member=RILEY, verified=False) == rd.NOT_RECOGNISED
    assert on.q("SELECT state FROM routine_day_steps WHERE text = 'run'") == [("pending",)]
    assert say("Sam has done his run", member=RILEY) == "Done."   # ticked; RILEY can't see SAM's routine, so nothing is said back
    assert say("Sam has taken his tablets", member=RILEY) is None                 # medicine stays his or his carer's
    assert on.q("SELECT state, actor_user_id FROM routine_day_steps WHERE text = 'run'") == [("done", RILEY)]
    assert on.q("SELECT state FROM routine_day_steps WHERE text = 'tablets'") == [("pending",)]


def test_recognition_is_checked_on_every_turn_and_an_unrecognised_yes_saves_nothing(on):
    """Review of a9c99b31, finding 3. Control run: with the ``verified`` check in ``answer``'s open-dialogue branch dropped,
    the unrecognised "yes" below saves the routine (and then deletes Riley's)."""
    say("make a routine for me")
    for word in ("bedtime", "every day", "read a book", "tick"):
        say(word)
    assert say("that's all").endswith("Shall I save it?")
    assert say("yes", verified=False) == rd.NOT_RECOGNISED
    assert _count(on) == 0 and rd._open("s1") is not None              # nothing saved; the dialogue waits for a recognised answer
    assert say("yes") == "Saved. Your bedtime routine has 1 step."
    _kids_routine()
    assert say("delete Riley's morning routine") == "Delete Riley's morning routine?"
    assert say("yes", verified=False) == rd.NOT_RECOGNISED
    assert _count(on) == 2
    assert say("cancel", verified=False) == rd.CANCELLED               # a cancel is harmless: anyone may end it
    assert say("yes") is None and _count(on) == 2


def test_which_one_keeps_the_choice_and_the_answer_ticks_that_line(on, carers):
    """Round 8. Control run: with the ``carer_which`` choice not kept, "feed the cat" ticks nothing."""
    run(rs.create_routine(SAM, "Evening", "dinner", steps=[("feed the dog", "check"), ("feed the cat", "check")]))
    assert say("tick feed for Sam") == "Which one: feed the dog or feed the cat?"
    assert say("feed the cat") == "Ticked feed the cat for Sam."
    assert on.q("SELECT state FROM routine_day_steps WHERE text = 'feed the dog'") == [("pending",)]


def test_a_pending_confirmation_ends_when_another_tier_answers_a_turn(on):
    """Round 8. Control run: with ``rd.close`` dropped from ``turn_begins`` the late "yes" deletes Riley's routine."""
    _kids_routine()
    rt.turn_begins("s1")
    assert say("delete Riley's morning routine") == "Delete Riley's morning routine?"
    rt.turn_begins("s1")                                  # the next turn: answered by a tier above this one ("who is logged in?")
    rt.turn_begins("s1")                                  # and the one after it
    assert say("yes") is None
    assert _count(on) == 1
    rt.turn_begins("s1")
    assert say("delete Riley's morning routine") == "Delete Riley's morning routine?"
    rt.turn_begins("s1")
    assert say("yes") == "Deleted Riley's morning routine."  # answered on the very next turn: as before


def test_a_dialogue_about_a_forgotten_child_ends_with_the_forget(on):
    """Round 8 (forget class). Control run: with ``forget_member`` matching only the speaker, the adult's "yes" recreates the
    forgotten child's routine."""
    say("set up a new routine")
    for word in ("Riley", "bedtime", "every day", "read a book", "tick"):
        say(word)
    assert say("that's all").endswith("Shall I save it?")
    run(rs.forget_user(RILEY))
    assert rd._open("s1") is None
    assert say("yes") is None and _count(on) == 0


def test_every_pending_dialogue_carries_its_subject(on, carers):
    """Every kind of pending dialogue that holds someone's content carries that person's id (``subject``, or ``whom`` for a
    choice of people), so ``forget_member`` can drop it (landing review of 4ece11ef). Control run: with ``subject`` dropped from
    the change confirmations, the first kinds below fail."""
    _kids_routine()
    kinds = {
        "add": "add shoes to Riley's morning routine every day",
        "remove": "take teeth off Riley's morning routine",
        "move": "move bag to the start of Riley's morning routine",
        "rename": "rename Riley's morning routine to school morning",
        "delete": "delete Riley's morning routine",
    }
    for kind, text in kinds.items():
        rd.close("s1")
        assert say(text).endswith("?"), kind
        assert rd._open("s1").data.get("subject") == RILEY, kind
    rd.close("s1")
    say("set up a new routine")
    say("Riley")
    assert rd._open("s1").data.get("subject") == RILEY                       # the creation, once it is for someone
    rd.close("s1")
    run(rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=[("feed the cat", "check")]))
    run(rs.grant_carer(ALEX, RILEY, ALEX))
    assert say("they've done feed the cat").startswith("Who for:")
    assert set(rd._open("s1").data.get("whom")) == {RILEY, SAM}               # the carer's choice of people
    rd.close("s1")
    run(rs.create_routine(SAM, "Evening", "dinner", steps=[("feed the dog", "check"), ("feed the fish", "check")]))
    assert say("tick feed for Sam").startswith("Which one:")
    assert rd._open("s1").data.get("subject") == SAM                          # the carer's choice of lines


def test_a_pending_change_to_a_forgotten_childs_routine_ends_with_the_forget(on):
    """Landing review of 4ece11ef. Control run: with ``subject`` dropped from the change confirmation, the dialogue holding the
    child's routine name and the new step's words survives the child's forget."""
    _kids_routine()
    assert say("add shoes to Riley's morning routine every day") == "Add shoes to Riley's morning routine every day?"
    run(rs.forget_user(RILEY))
    assert rd._open("s1") is None
    assert say("yes") is None


def test_a_step_said_with_a_negation_or_an_exclusion_is_never_ticked(on, carers):
    """Landing review of e8207b20. Control run: with the ``_negated`` filter dropped from ``_matches`` the walk is ticked by
    "everything except his walk" and "not feed the cat" ticks the cat."""
    assert say("Sam has done everything except his walk") is None
    assert _state(on, "walk") == ("pending", None)
    run(rs.create_routine(SAM, "Evening", "dinner", steps=[("feed the dog", "check"), ("feed the cat", "check")]))
    assert say("tick feed for Sam") == "Which one: feed the dog or feed the cat?"
    assert say("not feed the cat") is None
    assert on.q("SELECT text, state FROM routine_day_steps WHERE text LIKE 'feed%' ORDER BY text") == \
        [("feed the cat", "pending"), ("feed the dog", "pending")]
    # a step whose own words hold a "no" is still that step
    assert [x["text"] for x in rd._matches("no phone at dinner", [{"text": "no phone at dinner", "kind": "check"}])] == \
        ["no phone at dinner"]
    assert rd._matches("everything but the walk", [{"text": "walk", "kind": "check"}]) == []


def test_a_fragment_probe_on_someone_elses_private_routine_reveals_nothing(on, carers):
    """Landing review of 110234a7 (privacy). RILEY may tick SAM's ordinary lines (household) but may not SEE SAM's private
    routine: a fragment finds nothing, the whole words tick it with a bare "Done.", and an ambiguity is never listed. SAM's carer
    (ALEX) keeps the helpful replies. Control runs: with the ``seen`` filter dropped from ``_matches``'s fragment match, "tick a
    for Sam" ticks the walk and says its words; with ``quiet`` dropped, the whole-words tick says "Ticked walk for Sam."."""
    run(rs.create_routine(SAM, "Evening", "dinner", steps=[("stretch", "check")]))
    for probe in ("tick a for Sam", "tick wal for Sam", "tick s for Sam"):
        assert say(probe, member=RILEY) is None, probe                      # nothing claimed, nothing spoken
    assert on.q("SELECT COUNT(*) FROM routine_day_steps WHERE state = 'done'")[0][0] == 0
    assert say("tick walk for Sam", member=RILEY) == "Done."               # the whole words: ticked, nothing new said
    assert _state(on, "walk") == ("done", RILEY)
    run(rs.create_routine(SAM, "Later", "bed", steps=[("stretch", "check")]))
    assert say("tick stretch for Sam", member=RILEY) == "I couldn't find that one."   # two of them: never a list
    assert on.q("SELECT COUNT(*) FROM routine_day_steps WHERE state = 'done'")[0][0] == 1
    assert say("tick stre for Sam") == "Which one: stretch or stretch?"     # the carer sees: the helpful reply stays


def _grant_id(on, carer):
    return on.q("SELECT id FROM carer_grants WHERE carer_ref = ?", (carer,))[0][0]


def test_a_carer_asks_how_the_person_they_care_for_is_getting_on_and_nothing_is_ticked(on, carers):
    """Owner decision 2026-12-01: "if someone is setup as a carer, they should be able to see all routines, imagine me being to
    ask zoe, has dad taken his medication or is dad up yet". READ only, medicine status included. Control runs: with
    ``status_for`` ignoring the carer's grant (``can_see`` / ``can_manage`` only) the carer's questions are not answered; with
    the ``verified`` check dropped from ``_status`` an unknown voice hears the medicine status."""
    assert say("has Sam taken his tablets", verified=False) == rd.NOT_RECOGNISED
    assert say("has Sam taken his tablets") == "Not yet: tablets still to take."
    assert say("is Sam up yet") == "Nothing on Sam's morning routine is ticked yet, so I can't tell."
    tablets = on.q("SELECT id FROM routine_day_steps WHERE text = 'tablets'")[0][0]
    run(rs.act_tapped(SAM, tablets, "done", verified=True))                    # Sam ticks his own
    assert say("has Sam taken his tablets") == "Yes, Sam has taken tablets."
    assert say("has dad taken his medication") == "Yes, Dad has taken tablets."  # a family word: the one person ALEX cares for
    assert say("is Sam up yet") == "Yes, Sam has started the morning routine: tablets done."
    assert say("has Sam done his walk") == "Not yet: walk is still to do."
    assert _state(on, "walk") == ("pending", None)                              # asking never ticks
    assert say("has Sam taken his tablets", member=RILEY) is None               # not RILEY's to see: nothing said


def test_what_a_carer_may_see_and_tick_is_the_admins_choice_per_carer(on, carers):
    """Owner decision 2026-12-01: "It should just be based off permissions in settings". The defaults are today's template (see
    all, tick ordinary, no medicine tick); each check reads the grant. Control runs: with ``may_tick_for``'s medicine branch back
    to "never", the allowed carer's medicine tick is refused; with ``_carer_sees`` ignoring ``see_medicine`` the carer still
    hears the medicine status after it was turned off."""
    gid = _grant_id(on, ALEX)
    assert run(rs.carer_grants(ALEX))[0]["permissions"] == rs.DEFAULT_CARER_PERMS
    assert say("Sam has taken his tablets") is None                              # default: no medicine tick
    run(rs.set_carer_permissions(ALEX, gid, {"tick_medicine": True}))
    assert say("Sam has taken his tablets") == "Ticked tablets for Sam."
    assert _state(on, "tablets") == ("done", ALEX)
    run(rs.set_carer_permissions(ALEX, gid, {"see_medicine": False}))
    assert say("has Sam taken his tablets") is None                              # not told, and never a wrong "no medicine"
    assert say("has Sam done his tablets") == "I can't see that on Sam's routines today."   # nor by asking for the step
    assert say("has Sam done his walk") == "Not yet: walk is still to do."
    run(rs.set_carer_permissions(ALEX, gid, {"see_routines": False}))
    assert say("is Sam up yet") is None
    with pytest.raises(rs.StoreError):
        run(rs.set_carer_permissions(ALEX, gid, {"tick_everything": True}))     # only the four permissions
    with pytest.raises(rs.StoreError):
        run(rs.set_carer_permissions(SAM, gid, {"see_routines": True}))         # an admin's choice only


def test_a_guest_carer_without_tick_ordinary_ticks_nothing(on, carers, monkeypatch):
    """A named guest is not a household member, so the grant alone decides. Control run: with ``may_tick_for`` ignoring
    ``tick_ordinary`` the guest's tick is taken."""
    import named_guests

    ref = rs.guest_ref("p-guest-9")
    on.conn.execute("CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, deleted INTEGER)")
    on.conn.execute("INSERT INTO people VALUES ('p-guest-9', 0)")
    on.conn.commit()
    run(rs.grant_carer(ALEX, SAM, ref, permissions={"tick_ordinary": False}))
    monkeypatch.setattr(named_guests, "current", lambda: named_guests.Guest("p-guest-9", "Quinn", ALEX))
    res = run(rt.tier("Sam has done his walk", "panel-1", "s9", channel="voice",
                      extra_ctx={"panel_id": "panel-1", "scope_user": None, "speaker_verified": False}))
    assert res is None or res.reply != "Ticked walk for Sam."
    assert _state(on, "walk") == ("pending", None)

def test_every_pending_choice_refuses_a_negated_or_excluded_option(on, carers):
    """Review thread on f60f4958, fixed as a class: every choice goes through ONE helper (``_pickable`` / ``_affirmed``), and an
    answer that negates or excludes an option never picks it; Zoe asks again or leaves it. One case per choice kind. Control
    run: with ``_pickable`` ignoring ``_negated``, "not Sam" ticks Sam's walk and "Riley, no, not Riley" sets the routine up for
    Riley. (The yes words must be the WHOLE answer, so "yes, don't" was never a yes; ``_affirmed``'s negation check keeps it so
    if a yes word is ever added that a negation could ride along with. No control can bite on it today, and none is claimed.)"""
    # who for (a carer's choice)
    run(rs.create_routine(RILEY, "Morning", "waking", created_by=ALEX, steps=[("walk", "check")]))
    run(rs.grant_carer(ALEX, RILEY, ALEX))
    assert say("they've done the walk") == "Who for: Riley or Sam?"
    assert say("not Sam") is None
    assert on.q("SELECT COUNT(*) FROM routine_day_steps WHERE state = 'done'")[0][0] == 0
    # which one (a carer's choice): covered with its own test, "not feed the cat"
    # who it is for, the part of the day, the days, the kind, and the yes (the guided creation)
    assert say("set up a new routine").startswith("Who is it for")
    assert say("Riley, no, not Riley").startswith("Sorry, who is it for")
    assert say("Riley").startswith("Which part of the day")
    assert say("not bedtime").startswith("Which part of the day")
    assert say("bedtime").startswith("Which days")
    assert say("not weekends").startswith("Which days")
    assert say("every day") == "What's the first step?"
    say("read a book")
    assert say("not medicine").startswith("Is that a tick")
    say("a tick")
    say("that's all")
    assert say("yes, don't") == "OK, I haven't saved it."
    assert _count(on) == 2                                               # the two made above: "yes, don't" saved nothing


def test_a_pronoun_is_never_a_name(on, carers):
    """Review thread on f60f4958, fixed as a class: "he has done his walk" / "she has done her walk" are the pronoun form (the
    one person ALEX cares for), never a member called "he" or "she". Control run: with ``_CARER``'s named form first again and
    ``_PERSON`` taking any word, "he has done his walk" ticks nothing."""
    assert rd.carer_shape("he has done his walk")[0] == "pronoun"
    assert rd.carer_shape("tick walk for him") is None
    assert say("he has done his walk") == "Ticked walk for Sam."
    on.conn.execute("UPDATE routine_day_steps SET state = 'pending', actor_user_id = NULL WHERE text = 'walk'")
    on.conn.commit()
    assert say("she has done her walk") == "Ticked walk for Sam."
    assert run(rd._named_member("she")) == []


def test_a_person_the_speaker_may_not_see_is_never_named(on, carers, monkeypatch):
    """Review of 154923ef (privacy), fixed as a class: every status path filters the people a question could mean by what the
    speaker may be told (``may_read_status``: ``see_routines``, plus ``see_medicine`` for medicine) BEFORE choosing, listing or
    naming anyone; with none left the answer is "I can't check that.". Control run: with ``_status_whom`` taking every cared-for
    person again, "is she up yet" asks "Who do you mean: Robin or Sam?" and so names Robin."""
    robin = "m-robin"                                                         # a second ADULT ALEX cares for, not seen
    monkeypatch.setitem(ROLES, robin, "adult")
    on.conn.execute("INSERT INTO users VALUES (?, ?, ?)", (robin, "Robin", "user"))
    on.conn.commit()
    run(rs.create_routine(robin, "Morning", "waking", steps=[("stretch", "check")]))
    run(rs.grant_carer(ALEX, robin, ALEX, permissions={"see_routines": False}))
    assert say("is she up yet") == "Nothing on Sam's morning routine is ticked yet, so I can't tell."   # only Sam fits
    assert "Robin" not in (say("has she taken her medication") or "")
    run(rs.set_carer_permissions(ALEX, _grant_id_for(on, ALEX, SAM), {"see_routines": False}))
    assert say("is dad up yet") == rd.CANT_CHECK                               # nobody left: nobody named
    assert say("is Robin up yet") is None                                      # a name said: not told, nothing named back


def test_a_skipped_waking_step_is_not_a_sign_they_are_up(on, carers):
    """Review of 154923ef (non-blocking). Control run: with ``skipped`` counted as done again, the answer says Sam has started."""
    run(rs.day_copy(SAM, carers["id"]))                                        # today's copy
    walk = on.q("SELECT id FROM routine_day_steps WHERE text = 'walk'")[0][0]
    run(rs.act_tapped(SAM, walk, "skip", verified=True))
    assert say("is Sam up yet") == "Nothing on Sam's morning routine is done yet, so I can't tell. Walk was skipped."


def _grant_id_for(on, carer, subject):
    return on.q("SELECT id FROM carer_grants WHERE carer_ref = ? AND user_id = ?", (carer, subject))[0][0]


def _adult(on, monkeypatch, uid="m-robin", name="Robin"):
    monkeypatch.setitem(ROLES, uid, "adult")
    on.conn.execute("INSERT INTO users VALUES (?, ?, ?)", (uid, name, "user"))
    on.conn.commit()
    return uid


def test_who_do_you_mean_keeps_the_question_and_the_name_answers_it(on, carers, monkeypatch):
    """Review of d910af2b: "Who do you mean?" keeps the status question (its kind and the PERMITTED people, ids), bound to the
    speaker and session; the name answered goes through the same read-only path. Control run: with the pending question not
    kept, "Sam" answers nothing."""
    robin = _adult(on, monkeypatch)
    run(rs.create_routine(robin, "Morning", "waking", steps=[("stretch", "check")]))
    run(rs.grant_carer(ALEX, robin, ALEX))
    assert say("is she up yet") == "Who do you mean: Robin or Sam?"
    assert say("not Sam") is None                                              # a negated name picks nobody
    assert say("is she up yet") == "Who do you mean: Robin or Sam?"
    assert say("Sam") == "Nothing on Sam's morning routine is ticked yet, so I can't tell."
    assert say("Sam") is None                                                  # one answer only


def test_a_household_member_may_ask_about_anothers_shared_routine_and_nothing_private(on, carers):
    """Review of d910af2b: a SHARED (household) routine is any member's to ask about, as ``can_see`` has it; a private one is
    not, and a medicine question never rides on it. Control run: with the shared clause dropped from ``may_read_status``, the
    shared step's question goes unanswered."""
    run(rs.create_routine(SAM, "Evening", "dinner", visibility="family", steps=[("feed the dog", "check")]))
    assert say("has Sam done feed the dog", member=RILEY) == "Not yet: feed the dog is still to do."
    assert say("has Sam done his walk", member=RILEY) == "I can't see that on Sam's routines today."   # private: not shown
    assert say("has Sam taken his tablets", member=RILEY) is None             # medicine never rides on a shared routine


def test_a_medicine_routine_paused_before_its_copy_says_paused(on, carers):
    """Review of d910af2b. Control run: with the paused branch dropped, the carer hears "Sam has no medicine on today's
    routines."."""
    run(rs.pause_routine(SAM, carers["id"], rs.household_today()))
    assert say("has Sam taken his tablets") == "Sam's morning routine is paused today."


def test_two_overlapping_permission_changes_both_stick(on, carers):
    """Review of d910af2b (security): two changes at once never put back a permission the other turned off. Control run: with
    ``set_carer_permissions`` reading all four before the gate and writing all four, tick_ordinary comes back on."""
    import asyncio

    gid = _grant_id(on, ALEX)

    async def both():
        await asyncio.gather(rs.set_carer_permissions(ALEX, gid, {"tick_ordinary": False}),
                             rs.set_carer_permissions(ALEX, gid, {"see_medicine": False}))

    run(both())
    perms = run(rs.carer_grants(ALEX))[0]["permissions"]
    assert perms["tick_ordinary"] is False and perms["see_medicine"] is False and perms["see_routines"] is True
    with pytest.raises(rs.StoreError):
        run(rs.set_carer_permissions(ALEX, gid, {}))                          # nothing to change


def test_a_medicine_answer_never_says_yes_while_another_line_is_not_taken(on, carers):
    """Landing review of #2785 (follow-up). Control run: with "Yes" back to "taken and nothing still to do", a skipped line
    still gets "Yes, Sam has taken tablets."."""
    ev = run(rs.create_routine(SAM, "Evening", "dinner", steps=[("vitamins", "medicine")]))
    run(rs.day_copy(SAM, carers["id"]))
    run(rs.day_copy(SAM, ev["id"]))
    ids = dict(on.q("SELECT text, id FROM routine_day_steps"))
    run(rs.act_tapped(SAM, ids["tablets"], "done", verified=True))
    run(rs.act_tapped(SAM, ids["vitamins"], "skip", verified=True))
    assert say("has Sam taken his tablets") == "Not all: Sam has taken tablets. Sam skipped vitamins today."
