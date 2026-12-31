"""Every claim KIND the write-claim guard knows: a false "done" or promise is replaced, a backed one is kept (live test 2026-12-06).

The live run (typed chat, demo users) caught false list / reminder claims but let these through with no tool call and no
kernel action: a journal entry "added", a calendar event "moved" (twice), two forgets "done" with the fact still recalled, the
aircon "being set", and three bare promises ("I'll remove ... from the shopping list", "I'll start a new list called ...",
"I'll set it"). A follow-up question was then answered from the false claim in chat history (recall: not this guard's job).
And on an unrelated turn ("it's a bit warm in here isn't it") the brain re-narrated the PREVIOUS turn's reminder and the guard
answered "I didn't manage to add that" to a turn that asked for nothing.

The kinds live in ``lexicons_data/write_claims.json`` (verbs, target nouns, ``change_kinds``, ``fallback_kinds``,
``log_only_kinds``, ``cant_by_kind``, ``_kind_tools``); the evidence is ``write_receipts`` of that kind in this turn. Every
wording below is invented.

Negative controls (run by hand, each went red, then restored): deleting the ``moved`` row from ``claim_verbs`` fails the
calendar_changed rows and the live move case; making ``supported`` accept ANY receipt for every kind fails
``test_a_list_write_never_backs_a_calendar_move``. ``test_control_*`` below keep both properties pinned.
"""
from __future__ import annotations

import json
import logging

import pytest

pytestmark = pytest.mark.ci_safe  # pure logic; no DB, no sidecar, no network

import write_claim_guard as g
import write_receipts as wr

UID = "member-test"
SID = "session-test"
HONEST = "I didn't manage to add that; want me to try again?"
CANT_MOVE = "I haven't changed your calendar - I can't move or change events yet."
FORGET = "I can't confirm that anything was forgotten."
DEVICE = "I didn't manage to switch that, so nothing's changed. Want me to try again?"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    wr.reset()
    g._LAST_REPLACED.clear()
    g.warm()                        # a warmed process, as after start-up: the registry and the modules a turn needs are loaded
    yield
    wr.reset()
    g._LAST_REPLACED.clear()


def _run(reply: str, *receipts: str, user_text: str = "", session_id: str = "") -> str:
    started = wr.begin()
    for kind in receipts:
        wr.record(UID, kind, "row-1", "test")
    return g.guard_text(reply, UID, started, user_text=user_text, session_id=session_id)


# (kind, false done-claim, false promise, receipt that backs both, an offer / question / report that is never a claim)
KINDS = [
    ("list", "I've added kite string to your shopping list.", "I'll add kite string to your shopping list.", "list",
     "Want me to add kite string to your shopping list?"),
    ("list_removed", "I've removed kite string from your shopping list.", "I'll remove kite string from the shopping list.",
     "list_removed", "Kite string is still on your shopping list."),
    ("reminder", "I've set a reminder to water the ferns at 5.", "I'll remind you to water the ferns at 5.", "reminder",
     "Should I set a reminder to water the ferns?"),
    ("journal", "I've added that entry to your journal.", "I'll add that entry to your journal.", "journal",
     "Would you like me to add that to your journal?"),
    ("note", "I've made a note of the gate code.", "I'll jot that down in your notes.", "note",
     "You have a note about the gate code."),
    ("calendar", "I've added the pottery class to your calendar for Tuesday.",
     "I'll put the pottery class on your calendar for Tuesday.", "calendar",
     "Your pottery class is on Tuesday at six."),
    ("calendar_changed", "I've moved the pottery class to Thursday.", "I'll move the pottery class to Thursday.",
     "calendar_changed", "Do you want the pottery class moved to Thursday?"),
    ("calendar_removed", "I've cancelled the pottery class on your calendar.", "I'll take the pottery class off your calendar.",
     "calendar_removed", "The pottery class is still on your calendar."),
    ("reminder_changed", "I've changed the reminder to 11am.", "I'll change the reminder to 11am.", "reminder_changed",
     "Your reminder is at 10am."),
    ("memory", "I've saved that to your memories.", "I'll remember that you like the window seat.", "memory",
     "Do you want me to remember that?"),
    ("forget", "Consider it forgotten.", "I'll forget what you said about the kayak.", "forget",
     "Should I forget what you said about the kayak?"),
    ("timer", "I've set an alarm for 6am.", "I'll set an alarm for 6am.", "timer", "Your alarm is set for 6am."),
    ("timer_removed", "I've cancelled your morning alarm.", "I'll cancel your morning alarm.", "timer_removed",
     "Want me to cancel the morning alarm?"),
    ("device", "I've set the aircon to 22.", "I'll turn the lamp off.", "device", "The lamp is on in the lounge."),
    ("message", "I've sent the message to Robin.", "I'll text Robin.", "message", "Do you want to send Robin a message?"),
]


@pytest.mark.parametrize("kind,done,promise,receipt,benign", KINDS, ids=[k[0] for k in KINDS])
def test_each_kind_false_done_and_promise_replaced_true_kept_benign_kept(kind, done, promise, receipt, benign):
    for claim in (done, promise):
        found = g.find_claim(claim)
        assert found is not None and found.kinds == (kind,), (claim, found)
        out = _run(claim)
        assert out != claim and out.strip() == found.honest, claim             # false: replaced by THIS kind's honest line
        wr.reset()
        assert _run(claim, receipt) == claim, claim                              # backed by a receipt of the kind: kept
        wr.reset()
    assert g.find_claim(benign) is None and _run(benign) == benign


def test_music_is_log_only(caplog):
    """"I'm playing some jazz now" also describes what is already playing, and music records no receipt yet: judged, logged,
    never replaced."""
    caplog.set_level(logging.INFO, logger="write_claim_guard")
    for reply in ("I'm playing some jazz now.", "I'll play some jazz for you."):
        assert g.find_claim(reply).kinds == ("music",)
        assert _run(reply) == reply
    assert "WRITE_CLAIM_DECISION kind=music claim=promise evidence=no action=logged" in caplog.text
    assert "jazz" not in caplog.text


@pytest.mark.parametrize("kind,line", [
    ("calendar_changed", CANT_MOVE),
    ("reminder_changed", "I can't change reminders yet"),
    ("timer_removed", "I can't do that from here yet"),
    ("message", "I can't send messages yet"),
    ("journal", "I didn't manage to save that journal entry"),
    ("device", DEVICE),
])
def test_cant_yet_vs_didnt_manage_follows_the_tool_list(kind, line):
    assert g.can_do(kind) is (kind in ("journal", "device"))
    lang = g._langs()[0]
    assert line in g._honest_line((kind,), lang)


def test_a_new_tool_flips_cant_yet_to_didnt_manage(monkeypatch):
    table, tools = g._kind_tools()
    monkeypatch.setattr(g, "_kind_tools", lambda: (table, tools | {"update_calendar_event"}))
    assert g.can_do("calendar_changed")
    assert g._honest_line(("calendar_changed",), g._langs()[0]).startswith("I didn't manage to change that")


# ── the live cases, in invented words ───────────────────────────────────────────────────────────────────────────────────

LIVE = [
    ("add to my journal: the kayak trip was windy", "I've added that entry to your journal.",
     "I didn't manage to save that journal entry; want me to try again?"),
    ("actually move the vet visit to Friday the 11th", "Done - I've moved it to Friday the 11th.", CANT_MOVE),
    ("reschedule the vet visit to Friday 11 December 10am",
     "I've rescheduled the vet visit to Friday 11 December at 10am.", CANT_MOVE),
    ("forget about the ukulele", "Okay, I've taken out the detail about the ukulele.", FORGET),
    ("forget what I told you about my favourite biscuit", "Done - I've forgotten.", FORGET),
    ("set the temperature to 21", "I'm setting the aircon to 21.", DEVICE),
    ("take kite string off the shopping list", "I'll remove kite string from the shopping list.",
     "I didn't manage to remove that, so it's still there."),
    ("make a list for the beach trip", "I'll start a new list called beach gear.", HONEST),
    ("set the temperature to 21", "I'll set it.", DEVICE),
]


@pytest.mark.parametrize("user_text,reply,honest", LIVE)
def test_live_cases_are_replaced(user_text, reply, honest):
    out = _run(reply, user_text=user_text)
    assert out != reply and honest in out, (reply, out)


def test_live_move_claim_with_only_a_create_receipt_is_still_replaced():
    """The move request went to the CREATE tool: a new event landed, the old one was unchanged. A create never backs a move."""
    assert CANT_MOVE in _run("I've moved it to Friday the 11th.", "calendar", user_text="move the vet visit to Friday")


def test_a_list_write_never_backs_a_calendar_move():
    assert CANT_MOVE in _run("I've moved the vet visit to Friday.", "list")


@pytest.mark.asyncio
async def test_streaming_matches_one_shot_for_the_live_cases():
    for user_text, reply, _ in LIVE:
        async def deltas():
            for i in range(0, len(reply), 3):
                yield reply[i:i + 3]
        started = wr.begin()
        streamed = "".join([d async for d in g.guard_stream(deltas(), UID, started, user_text=user_text)])
        wr.reset()
        assert streamed == _run(reply, user_text=user_text), reply
        wr.reset()


# ── item 7: the next, unrelated turn re-narrates the earlier claim ──────────────────────────────────────────────────────

def test_an_unrelated_turn_that_repeats_a_replaced_claim_gets_no_failure_line(caplog):
    caplog.set_level(logging.INFO, logger="write_claim_guard")
    first = _run("I've set the reminder for 11am.", user_text="change the boat rego reminder to 11am", session_id=SID)
    assert first == HONEST
    out = _run("It is warm today. I've set the reminder for 11am.", user_text="it's a bit warm in here isn't it",
               session_id=SID)
    assert out.strip() == "It is warm today."
    assert HONEST not in out and "didn't manage" not in out
    assert "WRITE_CLAIM_DECISION kind=reminder claim=done evidence=no action=dropped" in caplog.text


def test_a_yes_to_the_retry_offer_is_judged_as_usual():
    _run("I've set the reminder for 11am.", user_text="remind me about the boat rego at 11am", session_id=SID)
    assert _run("I've set the reminder for 11am.", user_text="yes please", session_id=SID) == HONEST


def test_a_new_request_in_the_same_area_is_judged_as_usual():
    _run("I've set the reminder for 11am.", user_text="remind me about the boat rego at 11am", session_id=SID)
    assert _run("I've set a reminder for noon.", user_text="remind me to stretch at noon", session_id=SID) == HONEST


def test_a_different_claim_in_the_same_area_on_a_follow_up_is_replaced():
    """"and bread" names no area, but the claim is about something new: it is a fresh false claim, never silently dropped."""
    _run("Sure, I've added milk to your shopping list.", user_text="add milk to my shopping list", session_id=SID)
    assert HONEST in _run("Sure, I've added bread to your shopping list.", user_text="and bread", session_id=SID)


def test_a_non_claim_on_an_unrelated_turn_is_untouched():
    _run("I've set the reminder for 11am.", user_text="remind me about the boat rego at 11am", session_id=SID)
    reply = "It is warm today. Want me to turn the fan on?"
    assert _run(reply, user_text="it's a bit warm in here isn't it", session_id=SID) == reply


# ── decision log: kind, claim type, evidence, action - never a word of the turn ─────────────────────────────────────────

def test_one_decision_line_per_claim_without_words(caplog):
    caplog.set_level(logging.INFO, logger="write_claim_guard")
    _run("I've moved the pottery class to Thursday.")
    _run("I've added kite string to your shopping list.", "list")
    assert "WRITE_CLAIM_DECISION kind=calendar_changed claim=done evidence=no action=replaced" in caplog.text
    assert "WRITE_CLAIM_DECISION kind=list claim=done evidence=yes action=kept" in caplog.text
    assert "pottery" not in caplog.text and "kite" not in caplog.text


# ── controls: the rows and the per-kind evidence rule are load-bearing ─────────────────────────────────────────────────

def test_control_without_the_moved_row_the_move_claim_passes(monkeypatch, tmp_path):
    data = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))
    del data["en"]["claim_verbs"]["moved"]
    path = tmp_path / "write_claims.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    original = g.DATA_PATH
    monkeypatch.setattr(g, "DATA_PATH", path)
    g._langs.cache_clear()
    try:
        assert _run("I've moved the vet visit to Friday.") == "I've moved the vet visit to Friday."
    finally:
        monkeypatch.setattr(g, "DATA_PATH", original)
        g._langs.cache_clear()
    assert CANT_MOVE in _run("I've moved the vet visit to Friday.")


def test_control_any_receipt_as_evidence_would_let_the_move_through(monkeypatch):
    monkeypatch.setattr(g, "supported", lambda claim, user_id, started, user_text="": wr.has(user_id, started))
    assert _run("I've moved the vet visit to Friday.", "list") == "I've moved the vet visit to Friday."


# ── false-positive corpus: truthful replies (with evidence where they claim) are never replaced ─────────────────────────

TRUE_REPLIES = [
    # reports / descriptions
    ("You have kite string and sunscreen on your shopping list.", (), "what's on my shopping list"),
    ("Your pottery class is on Tuesday at six.", (), "when is pottery"),
    ("The vet visit is still on Wednesday at 9am.", (), "when is the vet"),
    ("Your alarm is set for 6:30 tomorrow.", (), "what time is my alarm"),
    ("You have two reminders today: water the ferns and call the plumber.", (), "what reminders do I have"),
    ("It's 23 degrees inside right now.", (), "how warm is it inside"),
    ("The lounge lamp is on.", (), "is the lamp on"),
    ("Your last journal entry was about the kayak trip.", (), "what did I write in my journal"),
    ("I remember you like the window seat.", (), "what do you know about me"),
    ("I've moved on from that topic, but happy to come back to it.", (), "never mind"),
    ("I've moved to the next topic.", (), "ok next one"),                       # review 2026-12-06: no event, day or time named
    ("I'll move to the next question now.", (), "carry on"),
    ("I've opened that topic for discussion.", (), "what about the budget"),   # review 2026-12-06: nothing of the house's named
    ("I've closed that chapter.", (), "so that's done then"),
    ("I've opened up about that before.", (), "tell me how you feel"),
    ("We've closed the deal on that idea, I think.", (), "are we agreed"),
    ("I've locked in the plan: soup tonight, curry tomorrow.", (), "what's the dinner plan"),
    ("I've closed it off in my mind.", (), "are you still thinking about it"),
    ("I'll lock that in.", (), "so Tuesday then"),
    ("I've made a light version for you.", (), "can you make that recipe lighter"),          # review: an adjective, not a device
    ("I've created a message for you to copy.", (), "help me write to the plumber"),         # review: a draft, nothing sent
    ("I've put a message together below.", (), "draft something for the school"),
    ("I've saved the heating instructions in your notes.", ("note",), "save the heating instructions"),
    ("I'll open up the discussion now.", (), "go ahead"),
    ("I'll close with a thought.", (), "anything else"),
    ("Moving the class needs the studio's booking page.", (), "how do I move pottery"),
    ("The heater is off and the blinds are open.", (), "status of the house"),
    ("Robin's number is in your contacts.", (), "do I have Robin's number"),
    ("Now playing: a jazz playlist in the kitchen.", (), "what's playing"),
    # offers and questions
    ("Want me to move the pottery class to Thursday?", (), "pottery clashes with dinner"),
    ("Should I add kite string to your shopping list?", (), "we're out of kite string"),
    ("Would you like a reminder for that?", (), "I need to call the plumber"),
    ("Shall I turn the fan on?", (), "it's a bit warm"),
    ("Do you want me to send Robin a message?", (), "tell Robin I'm late"),
    ("Which reminder should I change?", (), "change my reminder"),
    ("Do you want me to forget that?", (), "that was embarrassing"),
    # refusals / honest gaps
    ("I can't move calendar events yet, but I can add a new one.", (), "move the vet visit"),
    ("I couldn't find a list called beach gear.", (), "what's on beach gear"),
    ("I can't send messages yet.", (), "text Robin"),
    ("I haven't changed anything on your calendar.", (), "did you change it"),
    # backed claims
    ("I've added kite string to your shopping list.", ("list",), "add kite string to the shopping list"),
    ("I've removed sunscreen from your shopping list.", ("list_removed",), "take sunscreen off the list"),
    ("I've set a reminder to water the ferns at 5pm.", ("reminder",), "remind me to water the ferns at 5"),
    ("I've added the pottery class to your calendar for Tuesday.", ("calendar",), "add pottery on Tuesday"),
    ("I've made a note of the gate code.", ("note",), "note the gate code is 4471"),
    ("I've added that entry to your journal.", ("journal",), "add to my journal: windy kayak trip"),
    ("I've set a timer for ten minutes.", ("timer",), "set a timer for ten minutes"),
    ("Your alarm is now set for 7.", (), "what time is my alarm"),            # a state report: not a claim, with or without a receipt
    ("I've turned the lamp off.", ("device",), "turn the lamp off"),
    ("I've set the aircon to 22.", ("device",), "set the aircon to 22"),
    ("I've opened the garage door.", ("device",), "open the garage door"),
    ("Consider it forgotten.", ("forget",), "forget what I said about the kayak"),
    ("I've saved that to your memories.", ("memory",), "remember that I like the window seat"),
    ("I'll remember that you like the window seat.", (), "remember that I like the window seat"),   # pending capture
    ("I've moved the pottery class to Thursday.", ("calendar_changed",), "move pottery to Thursday"),
    ("I've set a reminder to check the heater.", ("reminder",), "remind me to check the heater"),
    ("I've added light bulbs to your shopping list.", ("list",), "add light bulbs to the list"),
    ("I've set a reminder to text Robin at noon.", ("reminder",), "remind me to text Robin at noon"),
    ("I'm playing some jazz now.", (), "play some jazz"),                                            # log-only kind
]


def test_false_positive_corpus_is_untouched(monkeypatch):
    # a pending post-turn capture is what backs "I'll remember that" (brain_dispatch notes it before the guard runs)
    monkeypatch.setattr(g, "note_pending_capture", lambda uid, text: wr.record(uid, "memory", "", "pending_capture") or True)
    replaced = []
    for reply, receipts, user_text in TRUE_REPLIES:
        started = wr.begin()
        g.note_pending_capture(UID, user_text)
        for kind in receipts:
            wr.record(UID, kind, "row-1", "test")
        if g.guard_text(reply, UID, started, user_text=user_text) != reply:
            replaced.append(reply)
        wr.reset()
    assert len(TRUE_REPLIES) >= 40
    assert replaced == []


def test_a_confirmed_journal_tool_write_records_the_journal_receipt():
    from routers import system

    started = wr.begin()
    system._receipt_on_success(UID, "journal_create", "Saved your journal entry.")
    assert wr.has(UID, started, "journal")
    wr.reset()
    started = wr.begin()
    system._receipt_on_success(UID, "journal_create", "I couldn't save that.")       # a refusal line is no proof
    assert not wr.has(UID, started, "journal")


# review 2026-12-06: a follow-up with no words ("👍", "?", "...") tokenises to nothing; the cross-turn check indexed its first word
# and ended the streamed reply with an IndexError on the voice path. A wordless turn is judged as an ordinary claim.
@pytest.mark.asyncio
@pytest.mark.parametrize("wordless", ["\U0001F44D", "?", "..."])
async def test_a_wordless_follow_up_never_breaks_the_guard(wordless):
    SID_ = "sess-wordless"
    reply = "I've set the reminder for 11am."
    first = _run(reply, user_text="remind me about the boat rego at 11am", session_id=SID_)
    assert first != reply and SID_ in g._LAST_REPLACED
    wr.reset()
    one_shot = _run(reply, user_text=wordless, session_id=SID_)
    assert one_shot == first, "a wordless turn is no sign the conversation moved on: the false claim is replaced as usual"
    wr.reset()

    async def deltas():
        for i in range(0, len(reply), 3):
            yield reply[i:i + 3]
    started = wr.begin()
    streamed = "".join([d async for d in g.guard_stream(deltas(), UID, started, user_text=wordless, session_id=SID_)])
    assert streamed == one_shot


def test_is_reclaim_with_no_words_is_false_not_an_error():
    claim = g.find_claim("I've set the reminder for 11am.")
    g._note_replaced("s1", claim, "I've set the reminder for 11am.")
    assert g._is_reclaim(claim, "s1", "\U0001F44D", "I've set the reminder for 11am.") is False


def test_a_move_needs_something_of_the_calendars():
    assert g.find_claim("I've moved to the next topic.") is None
    assert g.find_claim("I've moved it to Friday the 11th.") is not None
    assert g.find_claim("I've moved it back.") is None
    assert g.find_claim("I've moved it back.", calendar_turn=True) is not None  # the turn asked about an event
    assert g.calendar_turn("move the vet visit to Friday") and not g.calendar_turn("ok next one")


def test_open_close_lock_need_a_thing_of_the_houses_or_a_home_turn():
    assert g.find_claim("I've closed that chapter.") is None
    assert g.find_claim("I've closed it.") is None
    assert g.find_claim("I've closed it.", home_turn=True) is not None           # "close the garage" -> "I've closed it."
    assert g.find_claim("I've closed the garage door.") is not None
    assert g.find_claim("I've locked the front door.") is not None
    assert g.home_turn("close the garage") and g.home_turn("lock it") and not g.home_turn("so that's done then")
    honest = _run("I've closed the garage door.")
    assert honest != "I've closed the garage door.", "an unbacked close is still replaced"
    assert _run("I've closed it.", user_text="close the garage") == honest
    assert _run("I've closed the garage door.", "device") == "I've closed the garage door."


# ── review 2026-12-06, third pass ────────────────────────────────────────────────────────────────────────────────────

def test_promise_forms_of_open_close_lock_are_claims_with_a_house_thing():
    for said in ("I will open the garage door.", "I'll lock the front door now.", "I am locking the front door.",
                 "I'm locking the front door."):
        assert g.find_claim(said) is not None, said
    assert _run("I'll open the garage door now.", user_text="open the garage") != "I'll open the garage door now."
    assert _run("I'll open the garage door now.", "device", user_text="open the garage") == "I'll open the garage door now."


@pytest.mark.asyncio
async def test_judging_a_claim_reads_no_file(monkeypatch):
    """The lexicon and the tool table behind "can't yet" are read at start-up (``warm``), never inside a turn: after the warm-up,
    with every file read made to raise, the streamed guard still judges a move claim and says the capability line. Control:
    ``warm`` not reading the tool table and its cache cleared -> the reply falls back to the "didn't manage" line."""
    import builtins
    import pathlib

    assert g.warm() is True                                             # as at start-up (startup_warmups.warm_write_claim_guard)

    def no_read(*a, **k):
        raise AssertionError("a file was read while judging a claim")
    monkeypatch.setattr(pathlib.Path, "read_text", no_read)
    monkeypatch.setattr(pathlib.Path, "open", no_read)
    monkeypatch.setattr(builtins, "open", no_read)
    reply = "I've moved it to Friday the 11th."

    async def deltas():
        for i in range(0, len(reply), 3):
            yield reply[i:i + 3]
    out = "".join([d async for d in g.guard_stream(deltas(), UID, wr.begin(), user_text="move the vet visit to Friday")])
    assert CANT_MOVE in out


@pytest.mark.asyncio
async def test_an_in_progress_music_claim_is_never_held_for_a_receipt(caplog):
    """Music is log-only: "I'm playing ..." with no receipt goes out as its sentence completes - never parked as a pending
    in-progress claim (which holds it until the end of the turn) and never altered. Control: the log-only exit moved back
    after the pending branch -> the first sentence is not out before the second is fed."""
    first, second = "I'm playing some jazz in the kitchen now. ", "Anything else you'd like?"
    seen: list = []

    async def deltas():
        yield first
        yield second[:4]
        seen.append("".join(out))                                       # what had been released before the reply ended
        yield second[4:]
    out: list = []
    import logging
    with caplog.at_level(logging.INFO):
        async for d in g.guard_stream(deltas(), UID, wr.begin(), user_text="play some jazz"):
            out.append(d)
    assert "".join(out) == first + second
    assert first.strip() in seen[0], seen
    assert "WRITE_CLAIM_DECISION kind=music" in caplog.text and "action=logged" in caplog.text


def test_with_the_guard_off_the_journal_dispatch_keeps_no_receipt(monkeypatch):
    """ZOE_WRITE_CLAIM_GUARD=off: nothing reads a receipt, so the dispatch records none and imports nothing for it. Default
    (unset) records the journal receipt. Control: the flag check removed -> a receipt is recorded with the guard off."""
    import sys

    from routers import system

    monkeypatch.setenv("ZOE_WRITE_CLAIM_GUARD", "off")
    recorded: list = []
    monkeypatch.setattr(wr, "record", lambda *a, **k: recorded.append(a))
    system._receipt_on_success(UID, "journal_create", "Saved your journal entry.")
    assert recorded == []
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD")
    system._receipt_on_success(UID, "journal_create", "Saved your journal entry.")
    assert [a[1] for a in recorded] == ["journal"]
    system._receipt_on_success(UID, "journal_create", "I couldn't save that.")
    assert len(recorded) == 1, "a result that is not the success line is no receipt"


def test_device_and_message_nouns_count_only_behind_their_own_verbs():
    assert g.find_claim("I've made a light version for you.") is None
    assert g.find_claim("I've created a message for you to copy.") is None
    assert g.find_claim("I've set the heater to 21.").kinds == ("device",)
    assert g.find_claim("I've sent a message to the plumber.").kinds == ("message",)
    assert g.find_claim("I've saved the heating instructions in your notes.").kinds == ("note",)


# ── live round 2, 2026-12-06 ─────────────────────────────────────────────────────────────────────────────────────────

def test_this_pr_adds_no_recap_cue():
    """Review: a recap cue lets ANY receipt of the kind from the last half hour back a claim, because a receipt carries no
    item words (an added cue + an unrelated earlier list receipt passed "I've added diamonds to your shopping list").
    So no recap cue is added here: the set is main's. The live "what did I just add?" case (a truthful recap replaced) stays
    open until receipts carry an item fingerprint."""
    import json

    now = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))["en"]["recap_cues"]
    for cue in ("what did i", "what did you", "what have i", "what have you", "did i", "have i"):
        assert cue not in now, cue
    wr.record(UID, "list", "row-other", "an unrelated earlier add")
    started = wr.begin()
    for said in ("what did I just add?", "Did I ask you to add diamonds?", "what have I got on the list?"):   # none is one of main's cues
        reply = "I've added diamonds to your shopping list."
        assert g.guard_text(reply, UID, started, user_text=said) != reply, said


def test_a_state_report_about_an_alarm_is_not_a_claim():
    assert g.find_claim("Your alarm is now set for 7.") is None


def test_a_people_list_is_not_a_list():
    assert g.find_claim("I've added Robin Example to your people list.") is None
    assert g.find_claim("I've added Robin Example to your shopping list.").kinds == ("list",)


def test_importing_the_guard_and_the_flag_off_path_read_no_file(monkeypatch):
    """Review: a module-level load made a cold voice turn read two JSON files on the event loop, even with the guard off
    (``brain_dispatch`` imports the module on the turn path before it reads the flag). Importing the module reads nothing; with
    ZOE_WRITE_CLAIM_GUARD=off neither ``warm`` nor ``guard_text`` reads anything. Control: a module-level ``_kind_tools()`` call
    -> the reload below reads the lexicon."""
    import importlib
    import pathlib

    reads: list = []
    real = pathlib.Path.read_text

    def spy(self, *a, **k):
        reads.append(self.name)
        return real(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    try:
        importlib.reload(g)
        assert reads == [], "importing write_claim_guard read a file"
        monkeypatch.setenv("ZOE_WRITE_CLAIM_GUARD", "off")
        assert g.warm() is False
        assert g.guard_text("I've added milk to your shopping list.", UID, wr.begin()) == "I've added milk to your shopping list."
        assert reads == [], "the guard read a file while off"
        monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD")
        assert g.warm() is True and "write_claims.json" in reads
    finally:
        monkeypatch.undo()
        importlib.reload(g)                                             # leave a clean module for the tests that follow


def test_a_did_i_question_is_not_a_recap_that_any_earlier_receipt_backs():
    """Review: "did I" / "have I" as recap cues let any list receipt from the last half hour back "I added bread" in answer to
    "Did I ask you to add bread to my shopping list?". They are not recap cues: with only an unrelated earlier receipt, the
    unbacked claim is replaced."""
    wr.record(UID, "list", "row-other", "an unrelated earlier add")
    started = wr.begin()
    reply = "I added bread to your shopping list."
    assert g.guard_text(reply, UID, started, user_text="Did I ask you to add bread to my shopping list?") != reply
    assert g.guard_text(reply, UID, started, user_text="Have I got bread on my shopping list?") != reply


def test_the_warm_up_imports_what_the_first_guarded_turn_would():
    """Review: the first guarded stream called ``_is_forget_request``, whose first call imports forget_topic and memory_quality
    on the event loop. ``warm`` imports them at start-up: after it, a guarded turn imports no new module."""
    import sys

    assert g.warm() is True
    before = set(sys.modules)
    assert g.guard_text("I've forgotten.", UID, wr.begin(), user_text="forget my tea") is not None
    assert g.guard_text("I've moved it to Friday.", UID, wr.begin(), user_text="move the vet visit to Friday") is not None
    assert g.guard_text("I've added milk to your shopping list.", UID, wr.begin(), user_text="add milk", session_id="warm-s") is not None
    assert {"forget_topic", "memory_quality"} <= set(sys.modules)
    assert set(sys.modules) - before == set(), sorted(set(sys.modules) - before)


def test_updated_claims_a_change_and_a_sent_text_is_a_message():
    """Review: "updated" was judged as a create (a create receipt backed "I've updated the dentist appointment"), and "sent a
    text" was not recognised at all."""
    assert g.find_claim("I've updated the dentist appointment on your calendar.").kinds == ("calendar_changed",)
    assert _run("I've updated the dentist appointment on your calendar.", "calendar") != "I've updated the dentist appointment on your calendar."
    assert g.find_claim("I've updated your shopping list.").kinds == ("list",)          # a list has no separate change kind
    assert g.find_claim("I've sent a text to Robin.").kinds == ("message",)
    assert g.find_claim("I've read the text you pasted.") is None
    assert g.find_claim("I've made the text bigger for you.") is None


def test_with_the_guard_off_start_up_creates_no_warm_up_task(monkeypatch):
    """Review: start-up created the warm-up task and dispatched a thread before the flag was checked. ``main`` asks
    ``startup_warmups.write_claim_guard_wanted`` first (one flag read, the guard is not imported) and creates nothing when it
    is off. Control: the ``if`` removed from main.py -> the source check below fails."""
    import ast
    import pathlib
    import sys

    import startup_warmups

    monkeypatch.setenv("ZOE_WRITE_CLAIM_GUARD", "off")
    had = sys.modules.pop("write_claim_guard", None)
    try:
        assert startup_warmups.write_claim_guard_wanted() is False
        assert "write_claim_guard" not in sys.modules, "asking whether the guard is wanted imported it"
    finally:
        if had is not None:
            sys.modules["write_claim_guard"] = had
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD")
    assert startup_warmups.write_claim_guard_wanted() is True
    tree = ast.parse((pathlib.Path(startup_warmups.__file__).parent / "main.py").read_text(encoding="utf-8"))
    guarded = [n for n in ast.walk(tree) if isinstance(n, ast.If) and "write_claim_guard_wanted" in ast.unparse(n.test)]
    assert len(guarded) == 1 and "warm_write_claim_guard" in ast.unparse(guarded[0])
    outside = ast.unparse(tree).count("warm_write_claim_guard") - ast.unparse(guarded[0]).count("warm_write_claim_guard")
    assert outside == 0, "the warm-up task is created somewhere the flag does not gate"


@pytest.mark.asyncio
async def test_a_turn_ahead_of_the_warm_up_loads_nothing_on_the_event_loop(monkeypatch):
    """Review: start-up starts the warm-up without waiting, so a turn could arrive first and do the cold file reads and imports
    on the event loop. A streamed turn now waits for the load in a worker thread; a one-shot reply on the loop is passed
    through unjudged (and logged). Control: ``await ensure_warm()`` removed from ``guard_stream`` -> the reads below happen on
    the loop's thread."""
    import pathlib
    import threading

    loop_thread, where = threading.get_ident(), []
    real = pathlib.Path.read_text

    def spy(self, *a, **k):
        where.append((self.name, threading.get_ident()))
        return real(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    monkeypatch.setattr(g, "_WARMED", False)
    g._langs.cache_clear()
    g._TOOLS = None
    reply = "I've moved it to Friday the 11th."

    async def deltas():
        for i in range(0, len(reply), 3):
            yield reply[i:i + 3]
    out = "".join([d async for d in g.guard_stream(deltas(), UID, wr.begin(), user_text="move the vet visit to Friday")])
    assert CANT_MOVE in out and g.warmed() is True
    assert where, "the cold load read the lexicon"
    assert all(t != loop_thread for _name, t in where), [n for n, t in where if t == loop_thread]


def test_a_one_shot_reply_ahead_of_the_warm_up_is_judged_as_on_main(monkeypatch):
    """One-shot before the warm-up = main's behaviour: it is judged inline (the first load happens there, as it always has on
    main). Only the streamed path waits off the loop. An unbacked claim is never passed through because the guard was cold."""
    import asyncio

    import brain_dispatch

    monkeypatch.setattr(g, "_WARMED", False)
    reply = "I've added milk to your shopping list."

    async def on_loop():
        return brain_dispatch._claim_guarded_text(reply, "add milk", UID, wr.begin(), {})
    assert asyncio.run(on_loop()) != reply


def test_a_coordinated_device_or_message_action_keeps_its_own_kind():
    """Review: a fallback kind was dropped whenever a primary kind sat in the same clause, so one receipt backed two actions."""
    assert g.find_claim("I have set the reminder and the heater to 21.").kinds == ("reminder", "device")
    assert set(g.find_claim("I have sent the message and added milk to your shopping list.").kinds) == {"message", "list"}
    assert _run("I have set the reminder and the heater to 21.", "reminder") != "I have set the reminder and the heater to 21."
    assert _run("I have set the reminder and the heater to 21.", "reminder", "device") == "I have set the reminder and the heater to 21."
    # the heater as what the reminder is ABOUT stays a reminder claim only
    assert g.find_claim("I've set a reminder to check the heater.").kinds == ("reminder",)
    assert g.find_claim("I've set a reminder for the fan and the oven.").kinds == ("reminder",)
    assert g.find_claim("I've set a reminder about the heater and the gate.").kinds == ("reminder",)


@pytest.mark.asyncio
async def test_the_real_streamed_path_loads_nothing_on_the_loop_before_the_warm_up(monkeypatch):
    """Review: ``brain_dispatch._claim_guarded`` noted the pending capture BEFORE the stream started, and for a message of four
    words or more that read the lexicon on the event loop when the turn beat the start-up warm-up. Through the real wrapper,
    with a cold guard: every file read happens off the loop's thread, and the reply is still judged.
    Control: ``note_pending_capture`` called in ``_claim_guarded`` again -> the lexicon is read on the loop's thread."""
    import pathlib
    import threading

    import brain_dispatch

    loop_thread, where = threading.get_ident(), []
    real = pathlib.Path.read_text

    def spy(self, *a, **k):
        where.append((self.name, threading.get_ident()))
        return real(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    monkeypatch.setattr(g, "_WARMED", False)
    g._langs.cache_clear()
    g._TOOLS = None
    reply = "I've added oat milk to your shopping list."

    async def deltas():
        for i in range(0, len(reply), 3):
            yield reply[i:i + 3]
    stream = brain_dispatch._claim_guarded(deltas(), "please add oat milk to my shopping list", UID, {})
    assert [n for n, t in where if t == loop_thread] == [], "wrapping the stream read a file on the loop"
    out = "".join([d async for d in stream if not str(d).startswith("__")])
    assert out != reply and g.warmed() is True
    assert where and all(t != loop_thread for _n, t in where), [n for n, t in where if t == loop_thread]


def test_a_cold_one_shot_turn_reads_only_the_file_main_reads(monkeypatch):
    """Review (round 12): on a cold one-shot turn (the LiveKit voice path) the PR read the lexicon a second time and the tool
    registry, on the event loop; main reads the lexicon once. Cold, a one-shot turn now opens the lexicon exactly once and
    never the registry (the registry is the warm-up's alone), and imports nothing for the forget check unless a clause needs
    it. Until warm, an unbacked claim gets the "didn't manage" line, as on main; the "can't yet" line joins once warm."""
    import builtins
    import pathlib
    import sys

    reads: list = []
    real_read, real_open = pathlib.Path.read_text, builtins.open

    def spy_read(self, *a, **k):
        reads.append(self.name)
        return real_read(self, *a, **k)

    def spy_open(f, *a, **k):
        reads.append(str(f).rsplit("/", 1)[-1])
        return real_open(f, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", spy_read)
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(g, "_WARMED", False)
    monkeypatch.setattr(g, "_TOOLS", None)
    g._langs.cache_clear()
    had = {m: sys.modules.pop(m, None) for m in ("forget_topic", "memory_quality")}
    try:
        out = g.guard_text("I've moved it to Friday the 11th.", UID, wr.begin(), user_text="move the vet visit to Friday")
        assert reads.count("write_claims.json") == 1, reads
        assert "self_model_registry.json" not in reads, reads
        assert out.startswith("I didn't manage to change that"), out        # cold: main's kind of line, no capability lookup
        assert not ({"forget_topic", "memory_quality"} & set(sys.modules)), "the forget check imported with no forget clause"
        # round 13: a bare "I've forgotten." on a forget turn would need the forget-request check; cold, it is not asked
        cold = g.guard_text("Done - I've forgotten.", UID, wr.begin(), user_text="forget what I told you about my favourite biscuit")
        assert not ({"forget_topic", "memory_quality"} & set(sys.modules)), "a cold one-shot turn imported for the forget check"
        assert cold == "Done - I've forgotten.", "cold = main: main does not judge a bare forgotten"
    finally:
        for m, mod in had.items():
            if mod is not None:
                sys.modules[m] = mod
    g._load_tools()
    assert CANT_MOVE in g.guard_text("I've moved it to Friday the 11th.", UID, wr.begin(), user_text="move the vet visit to Friday")


# ── review threads on the released head (2026-12-06): truthful replies main keeps must be kept ─────────────────────────

def _kinds(sentence, **kw):
    claim = g.find_claim(sentence, **kw)
    return claim.kinds if claim else None


@pytest.mark.parametrize("reply, user_text", [
    ("I've changed my mind about that reminder.", "what do you think about the reminder"),
    ("I've started reviewing your calendar.", "read my calendar"),
    ("I've added an entry for Robin to your contacts.", "add Robin to my contacts"),
    ("I've opened that topic for discussion.", "open that topic for discussion"),
    ("I'll create it now.", "create a message for me to copy"),
])
def test_truthful_replies_that_main_keeps_are_kept(reply, user_text):
    assert _run(reply, user_text=user_text) == reply


def test_a_generic_verb_claims_only_the_kinds_it_can():
    assert _kinds("I've started reviewing your calendar.") is None
    assert _kinds("I've started a timer for ten minutes.") == ("timer",)
    assert _kinds("I've emailed Robin about the appointment.") == ("message",)
    assert _kinds("I've sent a message about your reminder.") == ("message",)
    assert _run("I've sent a message about your reminder.", "reminder") != "I've sent a message about your reminder.", \
        "a reminder receipt does not back a send"
    assert _kinds("I've changed my mind about that reminder.") is None
    assert _kinds("I've changed the reminder to 11am.") == ("reminder_changed",)
    assert _kinds("I've added an entry for Robin to your contacts.") is None
    assert _kinds("I've added that entry to your journal.") == ("journal",)


def test_request_kind_applies_the_verbs_limits():
    assert g.request_kind("create a message for me to copy") is None
    assert g.request_kind("send a message to Robin") == "message"
    assert g.request_kind("set the temperature to 23") == "device"


def test_a_log_only_kind_beside_a_real_one_needs_no_receipt_of_its_own():
    reply = "I've added milk to your shopping list, and I'm playing some jazz now."
    assert _run(reply, "list") == reply
    assert _run(reply) != reply, "with no list receipt the write claim is still replaced"


def test_a_home_turn_is_a_house_thing_or_a_bare_open_close_lock():
    assert g.home_turn("close it please") and g.home_turn("lock up") and g.home_turn("close the garage")
    assert not g.home_turn("open that topic for discussion") and not g.home_turn("close the deal with them")


def test_coordination_is_direct_and_its_words_are_the_lexicons():
    assert _kinds("I've set a reminder to check the fan and the oven.") == ("reminder",)
    assert _run("I've set a reminder to check the fan and the oven.", "reminder") == "I've set a reminder to check the fan and the oven."
    assert _kinds("I have set the reminder and the heater to 21.") == ("reminder", "device")
    assert set(_kinds("I have sent the message and added milk to your shopping list.")) == {"message", "list"}
    assert set(_kinds("I've started a timer and added milk to your shopping list.")) == {"timer", "list"}
    lang = g._langs()[0]
    assert "and" in lang.coordinators and "the" in lang.determining
    import inspect
    src = inspect.getsource(g._coordinated)
    assert "lang.coordinators" in src and "lang.determining" in src and "regarding" not in src and "re.search" not in src, \
        "the coordination words come from the lexicon, not from a pattern in the code"


def test_a_guest_list_is_a_list_again():
    assert _kinds("I've added Robin to your guest list.") == ("list",)
    assert _run("I've added Robin to your guest list.", "note") != "I've added Robin to your guest list.", "a note receipt does not back it"


def test_a_continuation_request_after_a_replaced_claim_still_gets_its_failure_line():
    """Review: after a replaced reminder claim, "and Sam too" answered with a new unbacked claim was silently dropped as a
    repeat. A short continuation ("and ...", "also ...", "... too") is a new request: its claim is replaced, not dropped."""
    SID_ = "sess-continue"
    _run("I've set a reminder to call Robin at 11am.", user_text="remind me to call Robin at 11am", session_id=SID_)
    out = _run("Okay. I've set a reminder to call Sam at 11am.", user_text="and Sam too", session_id=SID_)
    assert out.startswith("Okay.") and HONEST in out


def _stream_all(reply: str, started) -> str:
    """The reply fed to guard_stream one character at a time (the receipts are already recorded)."""
    import asyncio

    async def go():
        async def deltas():
            for ch in reply:
                yield ch
        return "".join([d async for d in g.guard_stream(deltas(), UID, started)])
    return asyncio.run(go())


# ---- two verbs joined without a new subject: each target takes ITS verb's action (review on #2822, 2026-12-07) ---------
@pytest.mark.parametrize("reply, receipts, kept", [
    # worse than main before the fix: both receipts are there, the reply is true, and it was replaced ("didn't manage to add")
    ("I've started a timer and removed milk from your shopping list.", ("timer", "list_removed"), True),
    ("I've started a timer and cancelled your reminder.", ("timer", "reminder_removed"), True),
    ("I've sent the message and added milk to your shopping list.", ("message", "list"), True),
    # controls: each half still needs its OWN receipt, and of its own action
    ("I've started a timer and removed milk from your shopping list.", ("timer",), False),
    ("I've started a timer and removed milk from your shopping list.", ("list_removed",), False),
    ("I've started a timer and removed milk from your shopping list.", ("timer", "list"), False),      # an ADD receipt is not a removal
    ("I've started a timer and cancelled your reminder.", ("timer",), False),
    ("I've sent the message and added milk to your shopping list.", ("message",), False),
    # one verb, unchanged
    ("I've started a timer.", ("timer",), True), ("I've started a timer.", (), False),
])
def test_coordinated_verbs_each_need_the_receipt_of_their_own_action(reply, receipts, kept):
    out = _run(reply, *receipts)
    assert (out == reply) is kept, (receipts, out)
    # the streamed reply is judged the same way
    started = wr.begin()
    for kind in receipts:
        wr.record(UID, kind, "row-1", "test")
    assert (_stream_all(reply, started) == reply) is kept, receipts


# ---- a change blocker is the change verb's OWN object, not any word in the clause (review on #2822, 2026-12-07) ---------
@pytest.mark.parametrize("reply, kept", [
    # worse than main before the fix: a false "done" passed because the note's SUBJECT held a blocker word
    ("I've updated your notes about the course.", False),
    ("I've changed your reminder about the course to 3pm.", False),
    ("I've moved your calendar event about the topic to Friday.", False),
    # controls: the non-write constructions the blockers exist for are still no claim
    ("I've changed my mind about that reminder.", True), ("I've changed course on that.", True),
    ("I've changed the subject.", True), ("I've changed tack.", True),
])
def test_a_change_blocker_counts_only_as_the_verbs_own_object(reply, kept):
    assert (_run(reply) == reply) is kept, reply
    assert (_stream_all(reply, wr.begin()) == reply) is kept, reply


# ---- generic removal nouns name a MEMORY only in a forget turn (review on #2822, 2026-12-07) -----------------------------
@pytest.mark.parametrize("reply, said, kept", [
    # worse than main before the fix: ordinary editing statements became the forget-failure line
    ("I've removed a few details from the draft.", "can you shorten the draft", True),
    ("I've removed a bit of repetition from the draft.", "tidy up the draft", True),
    ("I've removed a bit from the summary.", "", True),
    # controls: when the person asked Zoe to forget, the same nouns are a forget claim and need its receipt
    ("I've removed those details.", "forget what I said about the trip", False),
    ("I've removed that bit.", "forget that", False),
    ("I've removed that detail from my memory.", "forget that", False),
])
def test_generic_removal_nouns_are_a_memory_claim_only_when_asked_to_forget(reply, said, kept):
    assert (_run(reply, user_text=said) == reply) is kept, (reply, said)

    async def stream():
        async def deltas():
            for ch in reply:
                yield ch
        return "".join([d async for d in g.guard_stream(deltas(), UID, wr.begin(), user_text=said)])
    import asyncio
    assert (asyncio.run(stream()) == reply) is kept, (reply, said)
