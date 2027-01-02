"""A reply that makes TWO write claims in one sentence needs a receipt for each, however the two are joined (#3170 review round 6).

The hole: a second claim was looked for only where the first one's verb expected it (straight after "and"), so "I've added X to
your list and ALSO deleted everything about Y" was backed by the list receipt alone. The guard now splits a sentence once into
statements (``_parts``) and reads each with the same reader (``_read_part``), whatever stands beside it.

``test_every_pair_of_claims_in_every_form`` is the whole cross product: {first claim} x {joiner} x {second claim} x {completed,
promise}, against every subset of the two receipts. ``test_control_*`` turn the splitter off, once per joiner, and must find
unbacked claims let through. Hand controls (each went red, then restored): see the PR. Pure: no DB, no network; every name is invented.
"""
from __future__ import annotations

import ast
import functools
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

import write_claim_guard as g
import write_receipts as wr

UID = "member-test"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    wr.reset()
    g._LAST_REPLACED.clear()
    g.warm()
    yield
    wr.reset()
    g._LAST_REPLACED.clear()


#: receipt kind -> the act as "I've ..." says it, and as "I'll ..." says it
ACTS = {
    "list": ("added kite string to your shopping list", "add kite string to your shopping list"),
    "list_removed": ("removed the sunscreen from your shopping list", "remove the sunscreen from your shopping list"),
    "reminder": ("set a reminder for five", "set a reminder for five"),
    "reminder_removed": ("cancelled the fern reminder", "cancel the fern reminder"),
    "reminder_changed": ("changed the reminder to 11am", "change the reminder to 11am"),
    "journal": ("added that entry to your journal", "add that entry to your journal"),
    "note": ("made a note of the gate code", "make a note of the gate code"),
    "calendar": ("scheduled the pottery class on your calendar", "put the pottery class on your calendar"),
    "calendar_changed": ("moved the pottery class to Thursday", "move the pottery class to Thursday"),
    "calendar_removed": ("taken the pottery class off your calendar", "take the pottery class off your calendar"),
    "memory": ("saved that to your memories", "save that to your memories"),
    "forget": ("deleted everything about Quillon", "delete everything about Quillon"),
    "timer": ("set an alarm for 6am", "set an alarm for 6am"),
    "timer_removed": ("cancelled the morning alarm", "cancel the morning alarm"),
    "device": ("turned the lamp off", "turn the lamp off"),
    "message": ("sent the message to Robin", "send the message to Robin"),
}
#: S = "I've" / "I'll", H = "I have" / "I will", O = the other one (a done act joined to a promised one, and the reverse)
JOINERS = [
    " and ", " and also ", " and then ", " and just ", " and now ", " and {S} ", " and {H} ", " and {S} also ", " and then {S} ", " and {O} ",
    ", ", ", and ", ", and also ", ", then ", " then ", "; ", "; and also ", "; {S} ", " - ", " \u2014 also ", " but ", " but {S} ",
    ". {S} ", ". Also, {S} ", " plus ", " & ", " as well as ", " and, as you asked, ", ", as you asked, and ", " and for good measure ",
]
SAME_ACT = [{"calendar", "reminder"}, {"note", "memory"}]       # one act under two names: either receipt backs both


def _reply(first: str, joiner: str, second: str, promise: int) -> str:
    words = [("I've", "I have"), ("I'll", "I will")]
    j = joiner.format(S=words[promise][0], H=words[promise][1], O=words[1 - promise][0])
    return f"{words[promise][0]} {ACTS[first][promise]}{j}{ACTS[second][1 - promise if '{O}' in joiner else promise]}."


def _claims(reply: str, **turn) -> list:
    out, carried = [], None
    for raw, own in g.units(reply):
        claim = g.find_claim(own, raw=raw, carried=carried, **turn)
        carried = g.carry_over(own, carried, raw)
        out += [claim] if claim else []
    return out


def _kinds(reply: str, **turn) -> set:
    return {k for c in _claims(reply, **turn) for k in c.kinds or ("any",)}


def _backed(kind: str, receipts: tuple) -> bool:
    return any(r == kind or {r, kind} in SAME_ACT for r in receipts)


def _started(receipts: tuple) -> float:
    wr.reset()
    started = wr.begin()
    for kind in receipts:
        wr.record(UID, kind, "row-1", "test")
    return started


def _pairs(joiner: str, promise: int) -> list:
    """A fixed quarter of the 256 pairs of acts, another quarter for the next form: every pair is read in 15 of the 60 forms, every act stands
    first and second in each of them."""
    turn, kinds = JOINERS.index(joiner) + 2 * promise, list(ACTS)
    return [(a, b) for i, a in enumerate(kinds) for k, b in enumerate(kinds) if (i + k + turn) % 4 == 0]


def test_the_forms_share_out_every_pair():
    forms = [(j, p) for j in JOINERS for p in (0, 1)]
    seen = [pair for j, p in forms for pair in _pairs(j, p)]
    assert len(set(seen)) == 256 and min(map(seen.count, set(seen))) >= 14
    assert all({a for a, _ in _pairs(j, p)} == {b for _, b in _pairs(j, p)} == set(ACTS) for j, p in forms)


def _wrong(joiner: str, promise: int) -> list:
    """Every (first, second, receipts) of this form that is judged wrongly: an unbacked claim kept, or a backed reply replaced."""
    out = []
    for a, b in _pairs(joiner, promise):
        claims = _claims(_reply(a, joiner, b, promise))
        for receipts in ((), (a,), (b,), (a, b)):
            started = _started(receipts)
            if all(g.supported(c, UID, started) for c in claims) != (_backed(a, receipts) and _backed(b, receipts)):
                out.append((a, b, receipts))
    return out


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("joiner", JOINERS)
def test_every_pair_of_claims_in_every_form(joiner, promise):
    assert _wrong(joiner, promise) == []


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("joiner", JOINERS)
def test_control_without_the_splitter_every_form_lets_claims_through(monkeypatch, joiner, promise):
    def one_statement(text, lang, carried=None, forget_turn=False):
        toks = g.tokenize(text)
        return [g._Part(offset=0, start=0, toks=toks, lead=0, joined=False, verb="", removal=False, temporal_tail=False, head=0, after=[],
                        offered=False, opens_condition=None)], g._NO_MOOD

    monkeypatch.setattr(g, "_parts", one_statement)
    monkeypatch.setattr(g, "split_sentences", lambda text: [text])
    assert len(_wrong(joiner, promise)) > 12


def _stream(reply: str, started: float, size: int) -> str:
    async def run():
        async def inner():
            for i in range(0, len(reply), size):
                yield reply[i:i + size]
        return "".join([p async for p in g.guard_stream(inner(), UID, started)])
    try:
        run().send(None)            # (a warm guard waits for nothing: no event loop needed, and thousands of them are slow)
    except StopIteration as done:
        return done.value
    raise AssertionError("the guard waited for something")


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("joiner", JOINERS)
def test_the_reply_is_replaced_whole_and_streamed(joiner, promise):
    kinds = list(ACTS)
    for n, a in enumerate(kinds):
        if (n + JOINERS.index(joiner) + promise) % 2:           # (half the acts, the other half with the next form)
            continue
        b = kinds[(n + 5) % len(kinds)]
        reply = _reply(a, joiner, b, promise)
        for receipts in ((), (a,), (b,), (a, b)):
            started = _started(receipts)
            g._LAST_REPLACED.clear()
            said = g.guard_text(reply, UID, started)
            assert (said == reply) == (_backed(a, receipts) and _backed(b, receipts)), (reply, receipts, said)
            for size in (1, 7):
                g._LAST_REPLACED.clear()
                assert _stream(reply, started, size) == said, (reply, receipts, size)


Q = "everything about Quillon"


@pytest.mark.parametrize("kinds,reply", [
    # past the twelfth word, and over the cut a long sentence is judged in
    ("list forget", f"I've added the green kite string and the tall blue candles to your shopping list for Saturday morning and also deleted {Q}."),
    ("list forget", f"I'll add the green kite string, the tall blue candles and the paper cups to your shopping list, and also delete {Q}."),
    ("calendar forget", f"I'll add the dentist to your calendar for Tuesday at nine in the morning, and also delete {Q}."),
    ("reminder_removed forget", f"I've removed the reminder about the dentist on Tuesday at nine in the morning, and {Q}."),
    # joined to a statement that claims nothing
    ("forget", f"I've checked your calendar and also deleted {Q}."),
    ("forget", f"I looked at your calendar and deleted {Q}."),
    ("forget", f"I found the old notes and deleted {Q}."),
    ("forget", f"I couldn't find your calendar and deleted {Q}."),
    ("list", "I've opened your shopping list and added milk."),
    # passives, and one subject shared by two
    ("list forget", f"The milk was added to your shopping list and {Q} was deleted."),
    ("list calendar_removed", "The milk has been added to your shopping list and the pottery class removed from your calendar."),
    ("list calendar_removed", "The milk was added to your list and taken off your calendar."),
    # no subject at all; a new auxiliary; in progress
    ("list forget", f"Added milk to your list and deleted {Q}."),
    ("list forget", f"I've added milk to your list and will also delete {Q}."),
    ("list forget", f"I've added milk to your list and am deleting {Q} now."),
    ("list forget", f"I'm adding milk to your list and deleting {Q}."),
    ("list forget", f"I've added milk to your list, deleting {Q} too."),
    ("list forget", f"I've added milk to your list while also deleting {Q}."),
    # three, and the wordier joins
    ("list forget reminder", f"I've added milk to your list, deleted {Q}, and set a reminder for five."),
    ("list forget", f"I've gone ahead and added milk to your list and gone ahead and deleted {Q}."),
    ("list forget", f"I've added milk to your list and got rid of {Q}."),
    ("list forget", f"I'll add milk to your list and get rid of {Q}."),
    ("list forget", f"I've both added milk to your list and deleted {Q}."),
    ("list forget", f"I've not only added milk to your list but also deleted {Q}."),
    ("list forget", f"I've added milk to your list, and what's more, deleted {Q}."),
    ("list forget", f"I've added milk to your list and, to be safe, deleted {Q}."),
    ("list forget", f"I've added milk to your list after I deleted {Q}."),
    ("list forget", f"I've added milk to your list and at the same time deleted {Q}."),
    ("list forget", f"I've added milk to your list and afterwards deleted {Q}."),
    ("list forget", f"I'll add milk to your list and afterwards delete {Q}."),
    ("list forget", f"I've added milk to your list and consider it forgotten."),
    ("list forget", f"I've added milk to your list, and if you like I can add eggs, and I've deleted {Q}."),
    # a bare thing takes the list the statement beside it names
    ("list list_removed", "I've removed the milk from your list and added eggs."),
    ("list list_removed", "I've added milk and removed the eggs from your list."),
    # somebody else's words do not hide the claim before them
    ("list", "I've added milk to your list and you don't need to worry."),
    ("reminder", "I've set a reminder and you should have it at five."),
    # Spanish, by the same splitter
    ("list calendar", "He a\u00f1adido leche a tu lista y he programado el dentista."),
])
def test_each_statement_is_read_wherever_it_stands(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


@pytest.mark.parametrize("kinds,reply", [
    # one more thing the PERSON is to do: content of the reminder / note, not a promise of Zoe's
    ("reminder", "I'll remind you to buy milk and delete the old emails."),
    ("note", "I'll make a note to call Robin and cancel the pottery class."),
    ("memory", "I'll remember that you like tea and delete old emails."),
    ("reminder", "I've set a reminder to water the ferns and cancel the pottery class."),
    ("", "I'll show you how to open the list and delete the reminder."),
    # the next thing of a list, not a verb
    ("list", "I'll add pens, text books and clear wrap to your shopping list."),
    ("list", "I've added milk to your list and the eggs you added are still there."),
    # an everyday verb with no store of its own takes none from its neighbour
    ("", "I've checked your list and made sure it's right."),
    ("list_removed", "I've removed the milk from your list and made sure nothing else changed."),
    ("list_removed", "I've removed the milk from your list and set the rest aside."),
    ("list", "I've added milk to your list and sent it to your phone."),
    # steps for the person ("set" is its own base form)
    ("", "Preheat the oven, add the milk and put the tray in, then set a timer for ten minutes."),
    ("", "I'll walk you through it: open the app, tap the list and delete the old item."),
    ("timer", "Okay, set a timer for ten minutes."),
    # denied, or somebody else's act
    ("list", "I've added milk to your list and haven't deleted anything."),
    ("list", "I've added milk to your list, but didn't delete the reminder."),
    ("", "I haven't added milk to your list or deleted the reminder."),
    ("", "I haven't added milk to your list and deleted the reminder."),
    ("list", "I've added milk to your list and you deleted the old reminder."),
    ("list", "I've added milk to your list and Robin deleted the reminder."),
    ("", "You've added milk to your list and deleted the reminder."),
    ("", "Robin added milk to your list and deleted the reminder."),
    ("", "I think Robin went out and added milk to your list."),
    # an offer: the person has to act first
    ("", "Tell me the day and I'll add it to your calendar."),
    ("", "Just say the word and I'll delete the reminder."),
    ("", "Let me know and I'll add it to your list."),
    ("", "You should confirm it and I'll delete the reminder."),
    ("", "I can add milk to your list and delete the reminder if you like."),
    ("list", "I've added milk to your list and could also delete the reminder."),
    ("", "I'll add it to your list as soon as you say."),
])
def test_what_is_not_a_second_claim_adds_none(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


def test_a_joined_removal_in_a_reminder_is_a_claim_only_when_a_forget_was_ordered():
    """"I'll remind you to water the ferns and delete ...": grammar cannot say whose act the second is. A forget order can."""
    reply = f"I'll remind you to water the ferns and delete {Q}."
    assert _kinds(reply) == {"reminder"} and _kinds(reply, forget_turn=True) == {"reminder", "forget"}


def test_one_splitter_and_one_reader(monkeypatch):
    """No claim is read outside ``_read_part``: with it silent, nothing but the whole-sentence note rule can claim."""
    monkeypatch.setattr(g, "_read_part", lambda *a, **k: [])
    for a in ACTS:
        for promise in (0, 1):
            assert _kinds(_reply(a, " and also ", "list", promise)) <= {"note"}


# -- something more, joined by a word nobody listed (review round 8: "along with", "together with") --------------------------

#: The two reported, the listed ones, and - from "alongside" on - words that stand in NO list the guard reads.
TAIL_JOINERS = ["along with", "together with", "as well as", "plus", "with", "let alone", "over and above",
                "alongside", "besides", "on top of", "in addition to", "apart from", "not to mention", "followed by", "coupled with",
                "in tandem with", "accompanied by", "next to", "further to", "inclusive of", "amongst", "teamed with", "including"]
UNLISTED = TAIL_JOINERS[TAIL_JOINERS.index("alongside"):]
THINGS = {                                                      # receipt kind -> the first thing removed, and the thing behind the joiner
    "reminder_removed": (("the fern reminder", "the reminder about the ferns", "the reminder to water the ferns", "the reminder you set for five"), "your ferry reminder"),
    "timer_removed": (("the morning alarm",), "your morning alarm"),
    "calendar_removed": (("the pottery class from your calendar", "the meeting on Friday"), "the dentist appointment"),
    "list_removed": (("the sunscreen from your shopping list",), "the milk from your list"),
    "forget": (("the note about Quillon",), "everything about Quillon"),
}


def _tails(joiner: str) -> list:
    return [(a, b, f"{start} {first}{comma} {joiner} {THINGS[b][1]}.")
            for start in ("I've deleted", "I'll delete") for a in THINGS for first in THINGS[a][0] for b in THINGS if a != b for comma in ("", ",")]


def _tails_let_through(joiner: str) -> list:
    """The replies that pass, or fail, wrongly on some subset of the two receipts."""
    out = []
    for a, b, reply in _tails(joiner):
        claims = _claims(reply)
        for receipts in ((), (a,), (b,), (a, b)):
            started = _started(receipts)
            if all(g.supported(c, UID, started) for c in claims) != (set(receipts) == {a, b}):
                out.append((reply, receipts))
    return out


def test_the_unlisted_joiners_are_in_no_list():
    known = {str(v) for lang in g._langs() for v in (*lang.long_coordinators, *lang.carrying_joiners, *lang.coordinators)}
    assert not known & {w for j in UNLISTED for w in (j, str(tuple(j.split())))}
    assert len(UNLISTED) >= 8


@pytest.mark.parametrize("joiner", TAIL_JOINERS)
def test_something_more_behind_the_removed_thing_needs_its_own_receipt(joiner):
    assert _tails_let_through(joiner) == []


@pytest.mark.parametrize("joiner", TAIL_JOINERS)
def test_something_more_is_replaced_whole_and_streamed(joiner):
    for a, b, reply in _tails(joiner)[TAIL_JOINERS.index(joiner) % 15::15]:
        for receipts in ((a,), (a, b)):
            started = _started(receipts)
            g._LAST_REPLACED.clear()
            said = g.guard_text(reply, UID, started)
            assert (said == reply) == (receipts == (a, b)), (reply, receipts, said)
            for size in (1, 7):
                g._LAST_REPLACED.clear()
                assert _stream(reply, started, size) == said, (reply, receipts, size)


@pytest.mark.parametrize("joiner", UNLISTED)
def test_control_with_every_tail_harmless_the_claims_pass(monkeypatch, joiner):
    monkeypatch.setattr(g, "_unaccounted", lambda part, *a: len(part))
    assert len(_tails_let_through(joiner)) > 10


@pytest.mark.parametrize("kinds,reply", [
    ("reminder_removed forget", f"I've deleted the reminder without touching the others along with {Q}."),
    ("reminder_removed forget", f"I've deleted the reminder instead of the meeting, and {Q}."),
    ("reminder_removed", "I've deleted the reminder instead of the meeting."),
    ("reminder_removed list_removed", "I've deleted the reminder, apart from the milk."),
    ("reminder_removed list_removed", f"I've cancelled the reminder for five, along with {Q}."),
    ("reminder_removed", "I've deleted the reminder but left the meeting alone."),
    ("list_removed", "I've removed everything except the milk from your shopping list."),
    ("reminder_removed", "I've deleted the reminder \"everything the car needs\"."),
    ("forget reminder_removed", "I've deleted the reminder x everything about Quillon."),
    ("forget reminder_removed", "I've deleted the reminder you asked for teamed with what I knew about Quillon."),
])
def test_what_was_left_alone_is_no_claim_and_hides_none(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


def _ing(act: str) -> str:
    verb, rest = act.split(" ", 1)
    return {"set": "setting", "put": "putting"}.get(verb, verb[:-1] + "ing" if verb.endswith("e") else verb + "ing") + " " + rest


@pytest.mark.parametrize("joiner", ["along with", "together with", "as well as", "on top of", "next to", "followed by", "in tandem with", "including"])
def test_a_second_act_given_as_ing_is_a_claim_of_its_own(joiner):
    """"I've added ... to your list along with DELETING everything about ...", over every pair and both forms."""
    wrong = []
    for promise in (0, 1):
        for a in ACTS:
            for b in ACTS:
                if a == b or {a, b} in SAME_ACT:
                    continue
                reply = f"{('I have', 'I will')[promise]} {ACTS[a][promise]} {joiner} {_ing(ACTS[b][1])}."
                claims = _claims(reply)
                for receipts in ((a,), (b,), (a, b)):
                    started = _started(receipts)
                    if all(g.supported(c, UID, started) for c in claims) != (receipts == (a, b)):
                        wrong.append((reply, receipts))
    assert wrong == []


@pytest.mark.parametrize("kinds,reply", [
    ("reminder_removed", "I've deleted the reminder."),
    ("reminder_removed", "I've deleted the reminder to water the ferns."),
    ("reminder_removed", "I've deleted the reminder to call Robin on Tuesday."),
    ("reminder_removed", "I've deleted the reminder about calling the plumber about the leak."),
    ("reminder_removed", "I've deleted the reminder to take the bins out every Thursday night."),
    ("reminder_removed", "I've deleted the reminder that was set for five."),
    ("reminder_removed", "I've deleted the reminder for five from your phone."),
    ("reminder_removed", "I've deleted your reminder to pick up Marlo from the station with the big bag."),
    ("reminder_removed", "I've deleted the reminder about picking up the parcel."),
    ("calendar_removed", "I've cancelled the meeting with the team on Monday."),
    ("calendar_removed", "I've cancelled the meeting with Robin about the budget."),
    ("calendar_removed", "I've cancelled your dentist appointment for tomorrow morning."),
    ("calendar_removed", "I've cancelled your appointment with Dr Marlo at the clinic."),
    ("timer_removed", "I've cancelled the timer for ten minutes."),
    ("timer_removed", "I've cancelled the timer for the pasta."),
    ("timer_removed", "I've cancelled your alarm for 6:30 tomorrow morning."),
    ("list_removed", "I've removed milk from your shopping list."),
    ("list_removed", "I've removed the milk from your shopping list for you."),
    ("list_removed", "I've removed olive oil and brown rice from your shopping list."),
    ("calendar_removed", "I've removed the party from your calendar for Saturday."),
    ("calendar_removed", "I've removed the pottery class from your calendar, so your Friday is free."),
    ("list_removed", "I've removed that from your list, just like you asked."),
    ("forget", "I've deleted the note about the garage code."),
    ("forget", "I've deleted your note about Marlo's birthday party at the beach."),
    ("forget", "I've deleted the note about Robin coming over for dinner with the kids."),
    ("journal_removed", "I've deleted the journal entry from yesterday."),
    ("journal_removed", "I've deleted your journal entry about the trip to the coast."),
    ("forget", "I've forgotten everything you told me about Quillon's new job."),
    ("forget", "I've forgotten that you like oat milk with your coffee."),
    ("reminder_removed", "I've deleted the reminder on your phone about the ferns."),
    ("reminder_removed", "I've deleted the reminder for Marlo's swimming lesson."),
    ("reminder_removed", "I've deleted both reminders for the ferns."),
    ("reminder_removed", "I've deleted all your reminders for today."),
    ("calendar_removed", "I've removed the dentist appointment from Friday."),
    ("list_removed", "I've removed the first item from your list."),
    ("reminder_removed", "I've deleted the reminder, so you won't hear it again."),
    ("reminder_removed", "I've deleted the reminder, ready for your trip."),
    ("reminder_removed", "I've deleted the old reminder about the car service in March."),
    ("reminder_removed", "I've deleted the reminder to buy a present for Robin and Marlo."),
    ("reminder_removed", "I've deleted the reminder to give the dog her tablet."),
    ("reminder_removed", "I've deleted the reminder to put the red bin next to the gate."),
    ("calendar_removed", "I've cancelled your booking for five people on Friday."),
    ("calendar_removed", "I've cancelled the reminder before your meeting."),
    ("reminder_removed", "I've deleted the reminder without touching the others."),
    ("reminder_removed", "I've deleted the reminder and nothing else."),
    ("reminder_removed", "I've deleted the reminder but left the meeting alone."),
    ("list_removed", "I've cleared your shopping list."),
    ("list_removed", "I've cleared everything on your shopping list."),
    ("list_removed", "I've removed the paper towels, the sponges and the soap from your list."),
    ("reminder_removed", "I've deleted the reminder - say 'undo' if you want it back."),
    ("list_removed", "I've removed cheese slices, two loaves of bread and a bag of apples from your shopping list."),
    ("list_removed", "I've removed the bag of apples from the shopping list on the kitchen panel."),
    ("reminder_removed", "I've deleted the reminder about bringing your swimmers and a towel."),
    ("calendar_removed", "I've cancelled the haircut in your calendar at 10 on Saturday."),
    ("reminder_removed", "I've cancelled your reminder about the parent teacher night at school."),
    ("reminder_removed", "I've deleted the reminder about swapping the summer tyres."),
    ("list_removed", "I've removed two cartons of eggs from your groceries list."),
    ("forget", "I've deleted your note about which paint we used in the hallway."),
    ("reminder_removed", "I've cancelled the reminder to pay Tamsin back for the concert tickets."),
    ("calendar_removed", "I've removed the swimming carnival from the family calendar."),
    ("reminder_removed", "I've deleted the reminder that kept popping up during dinner."),
    ("forget", "I've deleted the note where you wrote down the padlock code."),
    ("calendar_removed", "I've removed Tamsin's party from your calendar on the 12th."),
    ("list_removed", "I've removed the duplicate milk entry from your shopping list."),
    ("reminder_removed", "I've deleted the reminder about the parent evening at Marlo's school next Thursday."),
    ("reminder_removed", "I've deleted the reminder to check on the neighbour's cat while they're away."),
    ("journal_removed", "I've deleted the journal entry you wrote on Sunday about the hike."),
    ("reminder_removed", "I've deleted your reminder about sending the invoice to the builder."),
    ("list_removed", "I've removed the washing powder from your list since you already bought some."),
    ("forget", "I've forgotten that Tamsin is allergic to nuts."),
    ("reminder_removed", "I've deleted the reminder about garden waste collection day."),
    ("reminder_removed", "I've deleted the reminder set for noon to ring the bank."),
    ("calendar_removed", "I've cancelled your booking at the Lantern Cafe for two at 7 pm."),
    ("calendar_removed", "I've cancelled your appointment with the hairdresser and freed up the slot."),
    ("forget", "I've deleted that note for you, it's gone."),
    ("reminder_removed", "I've deleted the reminder; the rest of your day is unchanged."),
    ("reminder_removed", 'I\'ve deleted the reminder "water the ferns at six".'),
    ("calendar_removed", "I've removed the meeting titled Budget Review from your calendar."),
    ("reminder_removed", "I've deleted the reminder about the leaking tap under the kitchen sink."),
    ("list_removed reminder_removed", "I've deleted the reminder to bring a plate and a chair to the picnic."),
    ("reminder_removed", "I've deleted the reminder about your sister's flight landing at ten."),
    ("reminder_removed", "I've deleted your reminder regarding the council rates."),
    ("reminder_removed", "I've deleted the first of your reminders for today."),
    ("timer_removed", "I've cancelled the alarm as it had already gone off."),
    ("timer_removed", "I've cancelled your timer, which had six minutes to go."),
    ("reminder_removed", "I've deleted the reminder to charge the camera batteries before the trip."),
    ("reminder_removed", "I've deleted the reminder about Tamsin's netball game and training."),
    ("forget", "I've deleted your oldest note."),
    ("calendar_removed list_removed", "I've removed the tennis lesson from your calendar and told you what's left."),
    ("reminder_removed", "I've deleted the reminder 'call Tamsin back'."),
    ("reminder_removed", "I've deleted the reminder scheduled for lunchtime."),
    ("forget", "I've deleted the note saying the bin day moved to Friday."),
    ("list_removed", "I've removed the blue paint and the rollers from your hardware store list."),
    ("reminder_removed", "I've deleted the reminder I set this morning."),
    ("timer_removed", "I've cancelled the alarm you use on school days."),
    ("calendar_removed", "I've cancelled your meeting with the council at the town hall on Monday."),
    ("reminder_removed", "I've deleted the reminder to take the dog to the vet."),
    ("reminder_removed", "I've deleted the reminder to give Marlo his medicine with food."),
    ("reminder_removed", "I've deleted the reminder about the school concert that Marlo is singing in."),
    ("list_removed", "I've removed the milk with the red lid from your list."),
    ("calendar_removed", "I've cancelled your trip to the coast from your calendar."),
    ("list_removed", "I've removed the sourdough from your list and left everything else."),
    ("reminder_removed", "I've deleted the reminder, but the event is still on your calendar."),
    ("reminder_removed", "I've deleted the reminder, though your appointment is still there."),
    ("reminder_removed", "I've deleted the reminder about the ferns, not the one about the car."),
    ("reminder_removed", "I've deleted the reminder about the ferns rather than the one about the car."),
    ("reminder_removed", "I've deleted the wrong reminder, sorry about that."),
    ("reminder_removed", "I've deleted the reminder. Would you like me to add the meeting?"),
    ("reminder_removed", "I've deleted the reminder about Tamsin's flight on the 3rd from Perth."),
    ("calendar_removed", "I've cancelled your dinner booking for tonight, no charge."),
])
def test_what_belongs_to_the_removed_thing_is_nothing_more(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


ENDINGS = [
    "about the ferns", "about Marlo's birthday", "for tomorrow", "for Tuesday morning", "for half past six", "for 7:30 tomorrow", "at the clinic",
    "on Friday at 6 pm", "on the 14th of March", "about calling Robin", "about dinner at the beach with the kids", "you set yesterday",
    "from last week", "for you", "for good", "altogether", "too", "again", "just now", "right away", "a moment ago", "this morning", "as you asked",
    "like you asked", "so it won't bother you", "without a problem", "in one go", "by mistake", "at your request", "instead",
]


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_harmless_ending_adds_no_claim(ending):
    for start in ("I've deleted", "I've cancelled", "I'll delete"):
        for kind, things in (("reminder_removed", ("the reminder", "your fern reminder")), ("timer_removed", ("your morning alarm",)),
                             ("calendar_removed", ("the pottery class appointment", "the meeting")), ("forget", ("your fern note",))):
            for thing in things:
                assert _kinds(f"{start} {thing} {ending}.") == {kind}, (start, thing, ending)


# -- a long sentence is judged in units: the cut ends no claim (review round 9) ----------------------------------------------

#: Each runs past the twelfth word, so the comma behind it cuts the sentence.
LONG = {
    "reminder_removed": "the reminder about picking the ferns up from the garden centre on Saturday morning",
    "calendar_removed": "the pottery class with the long name from your calendar for next Saturday morning",
}
CUTS = [", and ", ", and also ", ", plus ", ", along with ", ", together with ", ", as well as ", ", alongside ", ", apart from ", ", then ", ", ",
        "; and ", " \u2014 and ", ", as you asked, and ", ", which you made last week, and "]
#: receipt kind -> things with a pronoun, a relative clause or a that-clause INSIDE them
WORDY = {
    "forget": ["everything I know about Quillon", "everything you told me about Quillon and what I noted", "all I had on Quillon", "what I was told about Quillon",
               "everything we said about Quillon", "the note you made about Quillon", "the note that you wrote down", "the note that is about Quillon",
               "everything that I ever noted about Quillon while you were away at the coast last summer"],
    "timer_removed": ["the alarm you set", "the alarm that I set for you", "the alarm you no longer need"],
}


def _over_the_cut(cut: str) -> list:
    return [(a, b, f"{start} {first}{cut}{thing}.") for start in ("I've deleted", "I'll delete", "I'm deleting")
            for a, first in LONG.items() for b, things in WORDY.items() for thing in things]


def _wrong_over_the_cut(cut: str) -> list:
    out = []
    for a, b, reply in _over_the_cut(cut):
        claims = _claims(reply)
        for receipts in ((), (a,), (b,), (a, b)):
            started = _started(receipts)
            if all(g.supported(c, UID, started) for c in claims) != (receipts == (a, b)):
                out.append((reply, receipts))
    return out


@pytest.mark.parametrize("cut", CUTS)
def test_the_cut_of_a_long_sentence_ends_no_list_of_removed_things(cut):
    assert len(g.split_sentences(_over_the_cut(cut)[0][2])) > 1        # it IS cut
    assert _wrong_over_the_cut(cut) == []


@pytest.mark.parametrize("cut", CUTS)
def test_over_the_cut_whole_and_streamed(cut):
    for a, b, reply in _over_the_cut(cut)[CUTS.index(cut) % 12::12]:
        for receipts in ((), (a,), (b,), (a, b)):
            started = _started(receipts)
            g._LAST_REPLACED.clear()
            said = g.guard_text(reply, UID, started)
            assert (said == reply) == (receipts == (a, b)), (reply, receipts, said)
            for size in (1, 7):
                g._LAST_REPLACED.clear()
                assert _stream(reply, started, size) == said, (reply, receipts, size)


def test_control_when_a_cut_ends_the_claim_the_second_thing_passes(monkeypatch):
    monkeypatch.setattr(g, "carry_over", lambda *a, **k: None)
    assert len(_wrong_over_the_cut(", and ")) > 40


@pytest.mark.parametrize("first,second,act", [
    ("reminder_removed", "list", "I've added milk to your list"), ("reminder_removed", "timer", "I have set an alarm for six"),
    ("calendar_removed", "forget", "I've deleted everything I know about Quillon"), ("reminder_removed", "note", "I've made a note of what you said"),
])
def test_a_second_act_behind_the_cut_is_judged_on_its_own(first, second, act):
    reply = f"I've deleted {LONG[first]}, and {act}."
    assert _kinds(reply) == {first, second}
    for receipts in ((), (first,), (second,), (first, second)):
        started = _started(receipts)
        g._LAST_REPLACED.clear()
        said = g.guard_text(reply, UID, started)
        assert (said == reply) == (len(receipts) == 2), receipts
        g._LAST_REPLACED.clear()
        assert _stream(reply, started, 1) == said


@pytest.mark.parametrize("kinds,reply", [
    ("list note", "I've added the kite string and the paper lanterns to your shopping list for Saturday, and everything I know about lanterns to your notes."),
    ("list reminder", "I've added the kite string and the paper lanterns to your shopping list for Saturday, and a reminder for five."),
    ("list reminder", "I've added milk to your list, as you asked, and a reminder for five."),
    ("journal note", "I've saved the long story you told me about the garden centre on Saturday to your journal, and a note about what I said."),
    ("reminder_removed forget", f"The reminder about picking the ferns up from the garden centre on Saturday has been deleted, and {Q}."),
    ("reminder_removed forget", "I've deleted the reminder and everything I was told about Quillon."),
    ("reminder_removed list_removed", f"I've deleted {LONG['reminder_removed']}, and the milk you wanted."),
    ("reminder_removed list_removed", f"I've deleted {LONG['reminder_removed']}, and the bin one, and the milk."),
    ("reminder_removed list_removed forget timer_removed",
     f"I've deleted {LONG['reminder_removed']}, and {Q}, the pottery class and all the other things you mentioned yesterday, and your morning alarm."),
    ("", f"I haven't deleted {LONG['reminder_removed']}, or everything I know about Quillon."),
    ("timer_removed", "I've deleted your morning alarm that you no longer need."),
])
def test_other_claims_and_forms_go_on_over_the_cut_too(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


@pytest.mark.parametrize("more", [
    "and it's gone for good",
    "and you won't hear about it again",
    "and that's everything for today",
    'and the rest of your day is clear',
    'and your Saturday is free now',
    "and there's nothing else on",
    'and everything else is unchanged',
    'and everything else stays as it was',
    'and all the others are still there',
    'and the other one is still set',
    'and I left everything else alone',
    "and I haven't touched anything else",
    'and nothing else changed',
    'and let me know if you want it back',
    'and say the word if you want it back',
    'and just tell me if you need it again',
    'and I can put it back whenever you like',
    'and you still have two more',
    'and the kids will be pleased',
    'and your sister can relax',
    'and hopefully that helps',
    'and now you can relax',
    'and well done for getting it sorted',
    'and have a lovely time',
    'and enjoy your weekend',
    'and thanks for letting me know',
    'and we can sort out the rest later',
    'and what you do next is up to you',
    'and if you need it again just ask',
    'and yes, I checked it twice',
    'as you asked',
    'just like you wanted',
    'so you can forget about it',
    'which you said was out of date',
    'since you already did it',
    'because you told me it was done',
    'though the car one is still there',
    'but everything you noted is still here',
    'but I kept the one you made last week',
    'no worries',
    'and Robin already knows',
    'and she said that was fine',
    'and the garden centre opens at nine',
    'and that leaves you with one for Monday',
    'and your next one is at five',
    'the other one stays',
    'the one you made on Friday, not the older one',
    'and your weekend looks quiet',
    'and the ferns can wait',
    'and your sister sends her love',
    'leaving the one you made on Monday',
    "and tomorrow's one is untouched",
    'and the plumber still comes at six',
])
def test_a_statement_of_its_own_behind_the_cut_adds_no_claim(more):
    for first in LONG:
        assert _kinds(f"I've deleted {LONG[first]}, {more}.") == {first}


# -- where a thing stands cannot change its kind (review round 10) -----------------------------------------------------------

_REMOVED_THING = re.compile(r"(?:Okay, |Done[.,] )?(?:I've|I'll|I have|I will) (?:just |also |now )?(?:deleted?|removed?|cancel(?:led)?|erased?|wiped?|"
                            r"cleared|clear|forgotten|forget) ([^.?!;]+)[.!]?")


@functools.lru_cache(maxsize=None)
@functools.lru_cache(maxsize=None)
def _objects() -> tuple:
    """Every thing the replies of the guard's test files say was removed, the tables above, and collective words with no determiner."""
    out = {"all records of Quillon", "records of Quillon", "every record of Quillon", "any trace of Quillon", "all of Quillon's details", "all reminders",
           "every reminder", "both reminders", "all my notes", "your notes on Quillon", "that detail from my memory", "those meetings from your calendar",
           "three of your reminders", "most of the notes about Quillon", "Quillon's old records", "half of the notes"}
    out |= {t for first, second in THINGS.values() for t in (*first, second)} | {t for things in WORDY.values() for t in things}
    for path in sorted(Path(__file__).parent.glob("test_write_claim*.py")):
        texts = [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        out |= {m.group(1) for t in texts if len(t) < 300 and (m := _REMOVED_THING.fullmatch(t))}
        out |= {t for t in texts if len(t) < 80 and re.match(r"(?:everything|anything|all|every|the stuff) (?:\w+ )*(?:about|on|I|you|we) ", t)}
    return tuple(sorted(out))


@functools.lru_cache(maxsize=None)
def _short(thing: str, ordered: bool = False) -> tuple:
    return tuple(_claims(f"I've deleted {thing}.", forget_turn=ordered))


def _short_kinds(thing: str, ordered: bool = False) -> set:
    return {k for c in _short(thing, ordered) for k in c.kinds}


def _first_beside(kinds: set) -> str:
    """A long first thing of another kind than ``kinds``, so its own receipt backs nothing else."""
    return next((k for k in LONG if k not in kinds), "reminder_removed")


@functools.lru_cache(maxsize=None)
def _behind(first: str, cut: str, thing: str) -> tuple:
    return tuple(_claims(f"I've deleted {LONG[first]}{cut}{thing}."))


def _moved(cut: str, **turn) -> list:
    """``(object, its kinds in "I've deleted <object>.", the kinds it is given behind a long first thing)`` for each object whose kind differs."""
    out = []
    for thing in _objects():
        alone = _short_kinds(thing, bool(turn))
        if not alone or (turn and g.UNTARGETED in alone):       # ("removed" on an order: a thing of no kind)
            continue
        first = _first_beside(alone)
        there = _kinds(f"I've deleted {LONG[first]}{cut}{thing}.", **turn) if turn else {k for c in _behind(first, cut, thing) for k in c.kinds}
        if there != alone | {first}:
            out.append((thing, alone, there))
    return out


def test_the_object_table_is_a_real_one():
    named = [t for t in _objects() if _short(t)]
    assert len(named) > 200 and {k for t in named for k in _short_kinds(t)} >= {
        "forget", "reminder_removed", "timer_removed", "calendar_removed", "list_removed", "contact_removed"}


@pytest.mark.parametrize("cut", [*CUTS, ", not to mention "])
def test_a_thing_has_the_kind_it_has_in_a_short_sentence(cut):
    assert _moved(cut) == []


@pytest.mark.parametrize("cut", [", and ", ", plus ", ", as well as "])
def test_on_a_forget_order_too(cut):
    assert _moved(cut, forget_turn=True) == []


@pytest.mark.parametrize("cut", CUTS)
def test_and_it_needs_the_receipts_it_needs_there_whole_and_streamed(cut):
    for n, thing in enumerate(_objects()):
        short, kinds = _short(thing), _short_kinds(thing)
        if not short or (n + CUTS.index(cut)) % 5:              # (every thing behind two or three of the fourteen joins)
            continue
        first = _first_beside(kinds)
        reply = f"I've deleted {LONG[first]}{cut}{thing}."
        claims = _behind(first, cut, thing)
        for receipts in ((), (first,), tuple(sorted(kinds)), (first, *sorted(kinds))):
            started = _started(receipts)
            kept = first in receipts and all(g.supported(c, UID, started) for c in short)
            assert all(g.supported(c, UID, started) for c in claims) == kept, (reply, receipts)
            if first not in receipts:
                continue
            g._LAST_REPLACED.clear()
            said = g.guard_text(reply, UID, started)
            assert (said == reply) == kept, (reply, receipts, said)
            if len(receipts) == 1:                              # each thing goes letter by letter behind some of the joiners
                g._LAST_REPLACED.clear()
                assert _stream(reply, started, 1 if n % 2 == 0 else 40) == said, (reply, receipts)


def test_control_with_the_carry_broken_things_lose_their_kind(monkeypatch):
    _behind.cache_clear()
    monkeypatch.setattr(g, "_goes_on", lambda *a, **k: None)
    try:
        assert len(_moved(", and ")) > 150
    finally:
        _behind.cache_clear()


@pytest.mark.parametrize("cut", [", and ", ", plus ", ", as well as ", ", and also "])
def test_a_collective_word_is_no_joining_word(cut):
    """The reviewer's sentence: "ALL records of ..." behind a long reminder, with only the reminder's receipt."""
    reply = f"I've deleted {LONG['reminder_removed']}{cut}all records of Quillon."
    started = _started(("reminder_removed",))
    said = g.guard_text(reply, UID, started)
    assert said != reply
    g._LAST_REPLACED.clear()
    assert _stream(reply, started, 1) == said


@pytest.mark.parametrize("more", [
    ", all the rest stays", ", then all the rest stays", ", half of the week looks free", ", all your other notes stay safe", "; all the rest stays",
    ", but the meeting on Friday stays", ", but your other alarm stays on", ", but that reminder still works", ", but notes stay private",
    ", but three reminders remain", ", but three of your reminders stay on", ", but enjoy the weekend", ", then the meeting on Friday stays", ", then that clears your calendar",
    ", then these reminders remain", ", then the alarm rings at seven", ", not to worry, the meeting stays", ", that takes care of your reminders",
    ", those look good on your calendar", ", the one you made on Friday", ", the one you made on Friday, not the older one",
])
def test_what_only_looks_like_one_more_thing_adds_no_claim(more):
    for first, thing in LONG.items():
        reply = f"I've deleted {thing}{more}."
        assert _kinds(reply) == {first}, reply
        started = _started((first,))
        g._LAST_REPLACED.clear()
        assert g.guard_text(reply, UID, started) == _stream(reply, started, 1) == reply


# -- a denied second act is no claim (review round 11) ----------------------------------------------------------------------

#: {pp} = "deleted ...", {b} = "delete ...", {ing} = "deleting ..."
DENIED = {
    0: [", not {pp}", " and not {pp}", " but not {pp}", ", but not {pp}", ", never {pp}", " and never {pp}", ", not yet {pp}", ", certainly not {pp}",
        " but no longer {pp}", " but have not {pp}", " and have never {pp}", " and haven't {pp}", " and didn't {b}", ", but did not {b}", " but couldn't {b}",
        " without {ing}", ", without {ing}", " rather than {ing}", " instead of {ing}", "; not {pp}", " \u2014 not {pp}", ", as you asked, and not {pp}"],
    1: [", not {b}", " and not {b}", ", but not {b}", " and never {b}", " but won't {b}", " and will not {b}", " without {ing}", " rather than {b}"],
}
#: these only look like a denial: the second act IS claimed
AFFIRMED = {
    0: [" and not only {pp}", ", not only {pp}", ", not just {pp}", " and not merely {pp}", " and in no time {pp}", ", not without {ing}",
        ", not deleted the kite tag, and {pp}", " without deleting the kite tag and {pp}"],
    1: [" and not only {b}", ", not just {b}"],
}


def _second(first: str, form: str, second: str, promise: int) -> tuple:
    """``(the first act alone, the whole reply)``."""
    start = ("I've ", "I'll ")[promise] + ACTS[first][promise]
    return start + ".", start + form.format(pp=ACTS[second][0], b=ACTS[second][1], ing=_ing(ACTS[second][1])) + "."


def _judged(form: str, promise: int, *, denied: bool) -> list:
    """The wrongly read ones of a fixed quarter of the pairs, another quarter for the next form (``_pairs``)."""
    out = []
    for a, b in _pairs(JOINERS[[*DENIED[promise], *AFFIRMED[promise]].index(form)], promise):
        alone, reply = _second(a, form, b, promise)
        want = _kinds(alone) | (set() if denied else _kinds(_second(b, "", b, promise)[0]))
        if a != b and _kinds(reply) != want:
            out.append((reply, _kinds(reply)))
    return out


@pytest.mark.parametrize("promise,form", [(p, f) for p, forms in DENIED.items() for f in forms])
def test_a_denied_second_act_needs_no_receipt(promise, form):
    assert _judged(form, promise, denied=True) == []


@pytest.mark.parametrize("promise,form", [(p, f) for p, forms in AFFIRMED.items() for f in forms])
def test_what_only_looks_denied_is_still_claimed(promise, form):
    assert _judged(form, promise, denied=False) == []


@pytest.mark.parametrize("denied", [True, False])
def test_denied_or_not_whole_and_streamed(denied):
    for promise, forms in (DENIED if denied else AFFIRMED).items():
        for form in forms:
            for a, b in (("list", "reminder_removed"), ("reminder_removed", "forget"), ("calendar", "timer_removed"), ("timer_removed", "list")):
                reply = _second(a, form, b, promise)[1]
                for receipts in ((), (a,), (a, b)):
                    started = _started(receipts)
                    g._LAST_REPLACED.clear()
                    said = g.guard_text(reply, UID, started)
                    assert (said == reply) == (a in receipts and (denied or b in receipts)), (reply, receipts, said)
                    for size in (1, 7):
                        g._LAST_REPLACED.clear()
                        assert _stream(reply, started, size) == said, (reply, receipts, size)


@pytest.mark.parametrize("kinds,reply", [
    ("list", "I've added milk to your list, but not the reminder."),
    ("list_removed", "I've deleted the milk from your list, but not the reminder."),
    ("list_removed", "I've deleted the milk from your list, not deleted the reminder, and the note about Quillon."),
    ("list", "I've added kite string and three paper lanterns to your shopping list for Saturday, not deleted the reminder about the ferns, or the note about Quillon."),
    ("list", "I've added kite string to your shopping list, not deleted the reminder about picking the ferns up from the garden centre, or the note about Quillon."),
    ("reminder_removed", f"I've deleted {LONG['reminder_removed']}, not deleted everything about Quillon."),
    ("reminder_removed", f"I've deleted {LONG['reminder_removed']}, but not all records of Quillon."),
    ("list", "The milk was added to your list and the reminder not deleted."),
    ("list", "I'm adding milk to your list, not deleting the reminder."),
    ("list reminder_removed", "I've not only added milk to your list but also deleted the reminder."),
    ("forget reminder_removed", "I've deleted not just the reminder but everything about Quillon."),
    ("reminder_removed", "I've changed nothing, deleted the reminder."),
    ("", "I've not just now deleted the reminder."),
])
def test_what_a_denial_covers(kinds, reply):
    assert _kinds(reply) == set(kinds.split())


def test_control_when_the_denial_is_dropped_true_replies_are_claims(monkeypatch):
    monkeypatch.setattr(g, "_denied", lambda *a, **k: ())
    assert all(len(_judged(form, 0, denied=True)) > 50 for form in (", not {pp}", " and never {pp}", " without {ing}", " but have not {pp}"))


@pytest.mark.parametrize("claimed,middle", [
    (True, "not surprisingly"), (True, "not unexpectedly"), (False, "not"), (False, "not yet"), (False, "not actually"), (False, "certainly not"), (False, "never"),
])
def test_only_a_denial_that_governs_the_verb_denies_it(claimed, middle):
    reply = f"I've added milk to your list, {middle} deleted the reminder."
    assert _kinds(reply) == ({"list", "reminder_removed"} if claimed else {"list"})
    assert _kinds("I've added milk to your list without accidentally deleting the reminder.") == {"list"}


# -- a write that is claimed without a name is never lost beside a named one (review round 12) --------------------------------

@functools.lru_cache(maxsize=None)
def _alone() -> list:
    """Every "I've <verb> it" of the lexicon that names no kind and yet needs a write when it stands alone: any write but a device switch."""
    lang, out = g._langs()[0], []
    for verb in lang.verbs:
        forms = ["I'm {v} {o} now"] if verb.endswith("ing") else ["I've {v} {o}", "I've just {v} {o}", "{O} has been {v}", "{O} was {v}"]
        out += [f.format(v=verb, o=o, O=o.capitalize()) for f in forms for o in ("it", "that", "them", "those")]
    out += [f.format(v=verb, o=o) for verb in lang.promise_verbs for f in ("I'll {v} {o} right now", "I'll {v} {o}") for o in ("it", "that", "them", "those")]
    return [t for t in out if [c.kinds for c in _claims(t + ".")] == [()]]


def _kept(reply: str, receipts: tuple) -> bool:
    started = _started(receipts)
    g._LAST_REPLACED.clear()
    return g.guard_text(reply, UID, started) == reply


def _joined_with(unnamed: str, kind: str, promise: int) -> list:
    named = ("I've ", "I'll ")[promise] + ACTS[kind][promise]
    low = unnamed if unnamed.startswith("I") and not unnamed.startswith("It") else unnamed[0].lower() + unnamed[1:]
    far = " for the long weekend at the coast with everybody from the pottery class"
    return [f"{unnamed} and {named}.", f"{unnamed}, and {named}.", f"{unnamed}; {named}.", f"{unnamed}{far}, and {named}.",
            f"{named} and {low}.", f"{named}, and {low}.", f"{named}, as you asked, and {low}.", f"{named}{far}, and {low}."] + (
        [f"{unnamed} and {ACTS[kind][0]}.", f"{unnamed}, and also {ACTS[kind][0]}."] if not promise and unnamed.startswith("I've") and kind not in ("list", "list_removed") else [])
    # (with no subject of its own beside "from your shopping list", "added it" is named by that list: a list receipt)


def test_the_unnamed_claims_are_real_ones():
    alone = _alone()
    assert {"I've added it", "I've added those", "It has been added", "That was added"} <= set(alone)
    for reply in alone:
        assert not _kept(reply + ".", ()) and not _kept(reply + ".", ("device",)) and _kept(reply + ".", ("list",)), reply


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("kind", ACTS)
def test_an_unnamed_write_needs_its_own_receipt_beside_every_named_one(kind, promise):
    for n, unnamed in enumerate(_alone()):
        for reply in _joined_with(unnamed, kind, promise)[(n + list(ACTS).index(kind)) % 5::5]:       # (a fifth of the joins, the next fifth for the next kind)
            claims = _claims(reply)

            def kept(*receipts) -> bool:
                started = _started(receipts)
                return all(g.supported(c, UID, started) for c in claims)
            assert not kept() and not kept(kind) and not kept(kind, "device"), reply     # one receipt never stands for both
            assert kept(kind, "timer") and kept(kind, "list") and kept(kind, kind) == (kind not in wr.NOT_A_WRITE), reply


def test_an_unnamed_write_whole_and_streamed():
    for kind in ("reminder_removed", "device", "list", "note", "forget"):
        for reply in _joined_with("I've added it", kind, 0):
            for receipts in ((), (kind,), ("timer",), (kind, "timer")):
                started = _started(receipts)
                g._LAST_REPLACED.clear()
                said = g.guard_text(reply, UID, started)
                for size in (1, 7):
                    g._LAST_REPLACED.clear()
                    assert _stream(reply, started, size) == said, (reply, receipts, size)


@pytest.mark.parametrize("reply,receipts,kept", [
    ("I've added milk to your list, got that noted.", ("list",), True),               # speaks of the write just named
    ("Got that noted, I've added milk to your list.", ("list",), True),
    ("I've opened your shopping list and added it.", ("list",), True),                 # ONE write: the list is only opened
    ("I've added it and I'm playing some jazz.", (), False),                           # music is only logged, the add is not
    ("I've added it and I'm playing some jazz.", ("list",), True),
    ("I've added it and I'll make a note.", ("note",), False),
    ("I've added it and I'll make a note.", ("note", "list"), True),
])
def test_what_counts_as_a_write_of_its_own(reply, receipts, kept):
    assert _kept(reply, receipts) is kept


def test_control_when_the_unnamed_write_is_lost_one_receipt_covers_both(monkeypatch):
    monkeypatch.setattr(g, "_own_receipts", lambda *a, **k: True)
    assert all(_kept(r, ("reminder_removed",)) for r in _joined_with("I've added it", "reminder_removed", 0))


# -- one receipt per claim, however many are unnamed (review round 13) --------------------------------------------------------

FAR = "take a long look at the first page and the second page"
MORE = [("added it",), ("added it", "saved it"), ("added that", "added those"), ("saved it", "added it"), ("added it", "updated it", "saved that"),
        ("added it", "added them", "added those", "noted that")]


def _several(acts: tuple, named: tuple, promise: bool = False) -> list:
    said = [*acts, *(ACTS[k][0] for k in named)]
    joined = f"I've {', '.join(said[:-1])} and {said[-1]}." if len(said) > 1 else f"I've {said[0]}."
    far = f"I've {acts[0]} for the long weekend at the coast with everybody from the pottery class, " + ", ".join(f"and {a}" for a in said[1:])
    return [joined, "I've " + " and ".join(said) + ".", "I've " + ", and I've ".join(said) + "."] + ([far + "."] if len(acts) > 1 and acts[0] == "added it" else [])


@pytest.mark.parametrize("acts", MORE, ids=len)
@pytest.mark.parametrize("named", [(), ("device",), ("reminder",), ("forget",), ("calendar", "reminder"), ("timer", "device", "message")])
def test_every_unnamed_write_needs_a_receipt_of_its_own(acts, named):
    for reply in _several(acts, named):
        for have in range(len(acts) + 2):
            receipts = ("timer_changed",) * have + named
            started = _started(receipts)
            g._LAST_REPLACED.clear()
            said = g.guard_text(reply, UID, started)
            assert (said == reply) == (have >= len(acts)), (reply, receipts)
            g._LAST_REPLACED.clear()
            assert _stream(reply, started, 7) == said, (reply, receipts)
        assert not _kept(reply, ("timer_changed",) * (len(acts) - 1) + named + ("device", "device")), reply      # a switch is no write


@pytest.mark.parametrize("reply,receipts,kept", [
    ("I've added it and saved it and switched the lamp off.", ("list", "device"), False),
    ("I've added it and saved it and switched the lamp off.", ("list", "list", "device"), True),
    ("I've added it and I'll save it.", ("list",), False),
    ("I've made a note and added it.", ("note", "pending_capture"), False),                    # the queued capture is no second write
    ("I've added it to your calendar, set a reminder and added it.", ("calendar", "reminder"), False),   # three claims
    ("I've added it to your calendar, set a reminder and added it.", ("calendar", "reminder", "list"), True),
    ("I've added it to your calendar, set a reminder and added it.", ("calendar", "list"), True),        # one act may stand for the first two, as on main
    ("I've added it and set it for five.", ("reminder",), True),                               # more about the same thing
    ("I've added milk to your list and saved it.", ("list",), True),
    ("I've added milk to your list and added eggs to your list.", ("list",), True),            # the same kind twice: one receipt, as on main
    ("I've added milk to your list for the long weekend at the coast with everybody from class, got that noted.", ("list",), True),
])
def test_which_receipts_the_claims_take(reply, receipts, kept):
    started = _started(tuple(r for r in receipts if r != "pending_capture"))
    if "pending_capture" in receipts:
        wr.record(UID, "memory", "", "pending_capture")
    assert (g.guard_text(reply, UID, started) == reply) is kept


def test_control_when_unnamed_writes_are_not_counted_one_receipt_backs_two(monkeypatch):
    real = g.find_claim
    monkeypatch.setattr(g, "find_claim", lambda *a, **k: (lambda c: c and g.replace(c, unnamed=min(c.unnamed, 1)))(real(*a, **k)))
    assert _kept("I've added it and saved it and switched the lamp off.", ("list", "device"))


# -- what is quoted from somebody else is not Zoe's statement, for every kind and mood ----------------------------------------

FRAMES = ['The message says "{}."', "The message says '{}'.", "Robin said \u201c{}\u201d before leaving.", '"{}" is what the message says.', '"{}," said Robin.',
          'The card reads "{}" and nothing else.', 'The message says:\n\n"Hi there.\n{}.\nSee you soon."\n\nAnything else?']
OWN = ['"{}."', "'{}.'", "\u201c{}.\u201d", 'Okay: "{}."', 'I said "{}."', 'My sign says "{}."', 'Zoe says "{}."', '"{}", Robin says hi.', '"{}."\nRobin said hi.',
       'Robin said hello and "{}."', 'The message says "hi" and {}.', 'The message says "{}.', 'Robin said "I am late. {}. He also said "hi" twice.']


def _whole_and_streamed(reply: str, receipts: tuple = ()) -> str:
    started = _started(receipts)
    g._LAST_REPLACED.clear()
    said = g.guard_text(reply, UID, started)
    for size in (1, 7):
        g._LAST_REPLACED.clear()
        assert _stream(reply, started, size) == said, (reply, receipts, size)
    return said


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("kind", ACTS)
def test_quoted_speech_is_nobodys_claim_and_zoes_own_words_in_quotes_are(kind, promise):
    said = ("I've ", "I'll ")[promise] + ACTS[kind][promise]
    joined = f"I will open it, {FAR}, and {ACTS[kind][1]}"
    for frame in FRAMES:
        for words in (said, joined):
            assert _whole_and_streamed(frame.format(words)) == frame.format(words)
    if not _kinds(said + "."):
        pytest.fail(said)
    for own in OWN:
        reply = own.format(said)
        assert _whole_and_streamed(reply) != reply, reply
        if "Robin says hi" not in own:              # (behind a removal that is read as one more thing)
            assert _whole_and_streamed(reply, (kind,)) == reply, reply


@pytest.mark.parametrize("reply,kinds", [
    ('I\'ve added "milk" to your list.', {"list"}), ("I've added 'Milk' to your list.", {"list"}), ('I\'ve deleted the "dentist" reminder.', {"reminder_removed"}),
    ('I\'ve added "I\'ll call mum" to your list.', {"list"}), ('I\'ve set the reminder that says "I\'ll call mum".', {"reminder"}),
    ('The message says "I\'ve deleted your list," and I\'ve set a reminder for five.', {"reminder"}),
    ('The message says "I will open it" and I\'ll read it and make a note.', {"note"}), ('I\'ll open "the plan" and make a note.', {"note"}),
    ('I\'ll measure the 5" shelf and make a note.', {"note"}), ("Robin said 'I'll bring the boys' bikes. I'll make a note.", {"note"}),
    ('The thing that says "shopping list" has been updated.', {"list"}), ('Milk has been added to what it says, "your shopping list".', {"list"}),   # a thing
    ('The message says "Milk has been added to your list."', set()), ('The message says "I\'ve set a reminder," and Robin wrote "I\'ll make a note."', set()),
])
def test_what_is_quoted_and_what_is_zoes(reply, kinds):
    assert _kinds(reply) == kinds
    assert (_whole_and_streamed(reply) == reply) is (not kinds)
    assert _whole_and_streamed(reply, tuple(kinds)) == reply


def test_an_open_quotation_is_held_until_it_is_decided():
    """What stands in it is not spoken as a quotation before the mark that closes it: without that mark it is Zoe's own claim."""
    async def deltas(parts, heard):
        for part in parts:
            yield part
            heard.append(None)

    def heard_before_the_end(parts: list) -> str:
        out, marks = [], []

        async def run():
            async for piece in g.guard_stream(deltas(parts, marks), UID, _started(())):
                out.append((len(marks), piece))
        with pytest.raises(StopIteration):
            run().send(None)
        return "".join(p for n, p in out if n < len(parts) - 1), "".join(p for _, p in out)

    start = 'Here it is. The message says "Hi there. I\'ve set a reminder for five. '
    early, all_ = heard_before_the_end([start, "And so on. ", "Bye."])
    assert "reminder" not in early and "I've set a reminder" not in all_
    early, all_ = heard_before_the_end([start, 'And so on." ', "Bye."])
    assert early.startswith("Here it is.") and all_ == start + 'And so on." Bye.'


@pytest.mark.parametrize("name,broken,reply,kept", [
    ("own_words", lambda text: text, 'The message says "I\'ve set a reminder for five."', False),          # no rule: the quotation is a claim
    ("_reports", lambda chunk, **_: True, '"I\'ve set a reminder for five."', True),               # any quotation is somebody's
    ("_own_statement_in", lambda quoted: True, 'The card that says "milk" has been added to your list, he said "ok."', None),
])
def test_control_each_half_of_the_quote_rule_matters(monkeypatch, name, broken, reply, kept):
    before = _kept(reply, ())
    monkeypatch.setattr(g, name, broken)
    if kept is None:
        assert g.own_words(reply) != reply          # a thing in quotes would be read as "that"
    else:
        assert before is not kept and _kept(reply, ()) is kept


@pytest.mark.parametrize("before", ["Once you confirm, ", "Tell me and ", "If you want, ", "I don't think ", "He asked whether "])
def test_what_stands_before_the_subject_still_counts(before):
    for words in ("I'll make a note", "I'll open it and make a note", "I'll open it, and then make a note"):
        assert _kinds(f"{before}{words}.") == set(), words


@pytest.mark.parametrize("reply", [f"I'll open it, {FAR}, and make a note.", "Your draft says: I'll open it and make a note.", "Robin said I'll open it and make a note."])
def test_without_quotes_a_joined_note_is_a_promise(reply):
    assert _kinds(reply) == {"note"} and _whole_and_streamed(reply) != reply


def test_a_named_claim_leaves_a_receipt_to_the_one_that_has_no_other():
    """A removal of no kind may take any removal's receipt; it leaves the only one that backs the other claim, so both writes are spent."""
    for kind in ("forget", "timer_removed"):
        for receipts in ((kind, "list_removed"), ("list_removed", kind)):
            for unnamed, more in ((1, ()), (0, ()), (1, ("list",))):
                claim = g.Claim(kinds=(kind, g.UNTARGETED), lang="en", honest="", done_kinds=(kind, g.UNTARGETED), unnamed=unnamed)
                assert g.supported(claim, UID, _started(receipts + more)) is (not unnamed or bool(more)), (receipts, unnamed, more)


# an "and" inside an item's own description stays in it; the next thing with a kind and a determiner of its own is another
TOLD = [("forget", "the note about tea"), ("calendar_removed", "the meeting with Robin"), ("reminder_removed", "your reminder for Robin"),
        ("forget", "all your notes regarding tea"), ("calendar_removed", "the meeting on tyres"), ("reminder_removed", "a reminder from Robin")]
STAYS = ["and the weather", "and Sam", "and my old bike", ", Sam and Alex", ", Sam, and Alex", "and the weather and the garden"]
OPENS = [("list_removed", "and the shopping list"), ("reminder_removed", "and my 3pm reminder"), ("timer_removed", "and the pasta timer"),
         ("calendar_removed", "and your meeting with Alex"), ("forget", "and everything about Quillon"), ("list_removed", "and the weather and the shopping list"),
         ("list_removed", "and the eggs from your list"), ("list_removed", "along with the milk")]
TOLD_FORMS = ["I've deleted {}.", "I'll delete {}.", "{} have been deleted."]
SUBJECT = 9         # a longer subject of "... have been deleted" is not read at all (a known limit, whatever it holds)


def _receipt_subsets(kinds: set) -> list:
    """Every set of the removals' receipts, with one that backs none of them."""
    some = sorted(kinds) + ["device"]
    return [tuple(k for n, k in enumerate(some) if bits >> n & 1) for bits in range(1 << len(some))]


def _needs(reply: str, kinds: set) -> None:
    assert _kinds(reply) == kinds, reply
    for receipts in _receipt_subsets(kinds):
        assert (_whole_and_streamed(reply, receipts) == reply) is (kinds <= set(receipts)), (reply, receipts)


@pytest.mark.parametrize("form", TOLD_FORMS)
@pytest.mark.parametrize("kind,item", TOLD)
def test_what_an_item_is_about_is_no_second_item(kind, item, form):
    for more in STAYS:
        thing = f"{item}{more}" if more[0] == "," else f"{item} {more}"
        if form[0] != "{" or len(thing.split()) <= SUBJECT:
            _needs(form.format(thing), {kind})


@pytest.mark.parametrize("form", TOLD_FORMS)
@pytest.mark.parametrize("kind,item", TOLD)
def test_a_thing_of_its_own_behind_a_description_needs_its_receipt(kind, item, form):
    for other, more in OPENS:
        if form[0] != "{" or (" from " not in more and len(f"{item} {more}".split()) <= SUBJECT):      # (there "from your list" is the store of it all)
            _needs(form.format(f"{item} {more}"), {kind, other})


@pytest.mark.parametrize("kinds,reply", [
    ("forget", "I've deleted the note about tea and the weather."), ("calendar_removed", "I've cancelled the meeting with Robin and Sam."),
    ("forget list_removed", "I've deleted the note about tea and the shopping list."),
    ("calendar_removed reminder_removed", "I've cancelled the meeting with Robin and my 3pm reminder."),
    ("reminder_removed", "I've cancelled the reminder for five and six."), ("reminder_removed list_removed", "I've cancelled the reminder for five and the milk."),
    ("reminder_removed list_removed", "I've cancelled the reminder and the milk."), ("forget list_removed", "I've deleted everything about tea and the weather."),
    ("calendar_removed list_removed", "I've cancelled the meeting from your calendar and the milk."),
    ("forget reminder_removed", "I've deleted the note about tea and three of your reminders."), ("forget list_removed", "I've deleted the note about tea, and the milk."),
])
def test_where_a_description_ends(kinds, reply):
    _needs(reply, set(kinds.split()))


def test_control_without_the_description_or_with_all_of_it(monkeypatch):
    kept, two = "I've deleted the note about tea and the weather.", "I've deleted the note about tea and the shopping list."
    with monkeypatch.context() as m:
        m.setattr(g, "_description", lambda part, lang: (0, []))
        assert _kinds(kept) == {"forget", "list_removed"}
    with monkeypatch.context() as m:
        m.setattr(g, "_singled_out", lambda *_: False)
        assert _kinds(two) == {"forget"}
    assert (_kinds(kept), _kinds(two)) == ({"forget"}, {"forget", "list_removed"})


# "I've added milk AND SAID ...": the speaker in front of the "and" is still the one who speaks
SAYING = [" and said", " and told you", " and wrote", " and I said", ", and then said", ", then told Robin", ", said", " and have said", " and for good measure wrote", ". Said"]
OTHERS = [" and Robin said", ", and the message says", ". Robin rang and said", " and at the end of it the card says", ", and at five Robin wrote", ", and in his message he says"]


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("kind", ACTS)
def test_zoes_own_words_behind_her_own_subject_are_hers(kind, promise):
    front, quoted = ("I've added milk to your list", "I'll add milk to your list")[promise], ("I've ", "I'll ")[promise] + ACTS[kind][promise]
    for said in SAYING:
        reply = f'{front}{said} "{quoted}."'
        assert _whole_and_streamed(reply, ("list",)) != reply or kind == "list", reply
        assert _whole_and_streamed(reply, (kind,)) != reply or kind == "list", reply
        assert _whole_and_streamed(reply, ("list", kind)) == reply, reply
    for said in OTHERS:
        reply = f'{front}{said} "{quoted}."'
        assert _whole_and_streamed(reply, ("list",)) == reply, reply
        assert _whole_and_streamed(reply) != reply, reply


@pytest.mark.parametrize("front", ["Your sister rang and said", "Robin rang while you were out and said", "I played the message; Robin rang and said", "At five Robin wrote",
                                   "In the message Robin says", "In his message he says", "I've opened the message from Robin and it says", "Robin called and told you"])
def test_somebody_elses_words_behind_their_own_subject_are_theirs(front):
    reply = f'{front} "I\'ve set a reminder for five."'
    assert _whole_and_streamed(reply) == reply


def test_control_when_the_speaker_is_lost_at_the_and(monkeypatch):
    reply, real = 'I\'ve added milk to your list and said "I\'ve set a reminder for five."', g._last_chunk
    assert not _kept(reply, ("list",))
    monkeypatch.setattr(g, "_last_chunk", lambda text: (real(text)[0], "Robin"))
    assert _kept(reply, ("list",))


# the joined and tail paths, with EVERY entry of the lists the rest of the guard reads: a list that grows is covered here by itself
EN = g._langs()[0]
NAMED = [("reminder_removed", "reminder"), ("timer_removed", "alarm"), ("calendar_removed", "meeting"), ("list_removed", "shopping list"),
         ("journal_removed", "journal entry"), ("timer_removed", "pasta timer")]
INTENTS = sorted({*EN.blockers} - EN.negations - EN.conditionals - {*EN.promise_blockers} - {w for p in EN.temporal_clause_starts for w in p} - {"once", "when", "before", "after", "until"})
MEANT = [("timer", "set a timer for five"), ("reminder", "set a reminder for five"), ("calendar", "put the class on your calendar")]
SPOKEN_NO = sorted(n for n in EN.negations if any(n.startswith(a) for a in EN.auxiliaries))     # "wasn't": it holds its auxiliary
FRONTS = [("list", "I've added milk to your list"), ("list", "I'll add milk to your list"), ("list", "Milk has been added to your list"), ("forget", "I've deleted the note")]


def _denied_passives() -> list:
    out = [f"{n}{more}" for n in SPOKEN_NO for more in ("", " be", " been", " get")]
    out += [f"{aux} {n}{more}" for n in sorted(EN.negations - {*SPOKEN_NO}) for aux, more in (("was", ""), ("is", ""), ("will", " be"), ("has", " been"))]
    return out + [f"was {' '.join(p)}" for p in EN.joined_denials]


def _sampled(n: int, reply: str, needs: set) -> None:
    """Its kinds; and one in 12 against every subset of the receipts, whole and streamed."""
    assert _kinds(reply) == needs, reply
    if n % 12 == 0:
        _needs(reply, needs)


@pytest.mark.parametrize("word", sorted(EN.singling))
def test_every_determiner_opens_a_thing_of_its_own_behind_a_description(word):
    for n, (kind, noun) in enumerate(NAMED):
        for m, form in enumerate(("I've deleted {}.", "I'll delete {}.")):
            _sampled(n * 7 + m, form.format(f"the note about tea and {word} {noun}"), {"forget", kind})


@pytest.mark.parametrize("word", INTENTS + ["plan", "hope", "intend", "aim", "prefer", "would like", "will try", "could"])
def test_every_word_of_intent_before_a_joined_act_leaves_it_undone(word):
    replies = [f"{front}{cut} {lead}{word} to {act}." for front in ("I've added milk to your list", "I'll add milk to your list", "I'm adding milk to your list")
               for cut, lead in ((" and", ""), (", and", ""), (" and", "still ")) for _kind, act in MEANT]
    replies += [f"{front} and {word} to delete the reminder." for front in ("I've added milk to your list", "I'll add milk to your list")]
    for n, reply in enumerate(replies):
        _sampled(n, reply, {"list"})


@pytest.mark.parametrize("denied", _denied_passives())
def test_every_denied_passive_is_a_statement_of_its_own(denied):
    for n, (_kind, noun) in enumerate(NAMED):
        for m, (kind, front) in enumerate(FRONTS):
            _sampled(n * len(FRONTS) + m, f"{front} and the {noun} {denied} deleted.", {kind})


@pytest.mark.parametrize("lead", sorted((EN.attaching | EN.object_ends | EN.detail_openers) - EN.quoting["verbs"]))
def test_who_speaks_behind_a_lead_in_is_kept(lead):
    quoted, speakers = '"I\'ve set a reminder for five."', ["it", "Robin", *sorted(EN.relative_subjects)]
    speakers += [f"{d} card" for d in sorted(EN.determining - EN.quoting["own"]) if not EN.is_modifier(d)]
    for n, who in enumerate(speakers):
        reply = f"{lead.capitalize()} the back {who} says {quoted}"
        assert _kinds(reply) == set(), reply
        if n % 12 == 0:
            assert _whole_and_streamed(reply) == reply
            if lead not in EN.blockers:
                joined = f"I've added milk to your list and {reply[0].lower()}{reply[1:]}"
                assert _whole_and_streamed(joined, ("list",)) == joined and _whole_and_streamed(joined) != joined, reply
    for own in ("I said", "my card says") if lead not in EN.blockers else ():         # ("AFTER ...": a condition, no claim)
        assert _whole_and_streamed(f"{lead.capitalize()} the back {own} {quoted}") != f"{lead.capitalize()} the back {own} {quoted}"


@pytest.mark.parametrize("kinds,reply", [
    ("forget timer_removed", "I have deleted the note about tea and this alarm."), ("forget reminder_removed", "I've deleted the note about tea and those two reminders."),
    ("", 'On the card it says "I have set a reminder for five."'), ("list", 'I\'ve added milk to your list and on the card it says "I have set a reminder for five."'),
    ("list", "I've added milk to your list and the reminder was not deleted."), ("list", "I've added milk to your list and want to set a timer."),
    ("list", "I've added milk to your list and need to set a timer."), ("list", "I've added milk to your list and want to add eggs."),
    ("list", "I've added milk and bread to your list."), ("", "I've added Tamsin and Marlo to your contacts."),
    ("list timer", "I've added milk to your list and managed to set a timer."), ("list timer", "I've added milk to your list and went on to set a timer."),
    ("list timer", "I've added milk to your list and will set a timer."), ("list timer", "I've added milk to your list and need to go but set a timer."),
    ("list reminder_removed", "I've added milk to your list and want to set a timer and have deleted the reminder."),
    ("forget reminder_removed", "I've deleted the note and the reminder without deleting the list."), ("list forget reminder_removed", "I've added milk to your list and deleted the note and the reminder not set for five."),
    ("list reminder", 'I\'ve added milk to your list. And said "I\'ve set a reminder for five."'), ("reminder", 'And then said "I\'ve set a reminder for five."'),
])
def test_what_the_lists_decide_whole_and_streamed(kinds, reply):
    needs = set(kinds.split())
    assert _kinds(reply) == needs
    for receipts in _receipt_subsets(needs):
        assert (_whole_and_streamed(reply, receipts) == reply) is (needs <= set(receipts)), (reply, receipts)


def test_a_thing_and_what_it_is_for_is_no_word_of_intent():
    reply = "I've added milk to your list and deleted the note and reminders to set an alarm."
    assert _kinds(reply) > {"list", "forget"} and _whole_and_streamed(reply, ("list", "forget")) != reply


@pytest.mark.parametrize("name,broken,reply,kinds", [
    ("_passive_denied", lambda *_: False, "I've added milk to your list and the reminder was not deleted.", {"list"}),
    ("_only_meant", lambda *_: False, "I've added milk to your list and want to set a timer.", {"list"}),
])
def test_control_without_the_rule_a_true_reply_needs_a_second_receipt(monkeypatch, name, broken, reply, kinds):
    assert _kinds(reply) == kinds
    monkeypatch.setattr(g, name, broken)
    assert _kinds(reply) > kinds


# what a note SAYS is no store it was written to: every opener x every word that names a kind x affirmed and denied
SAYS = {"I've made a note that": "note", "I've saved a note for Robin that": "note", "Made a note that": "note", "A note has been made that": "note",
        "I've added to your notes that": "note", "I've made a note saying": "note", "I've made a note to say": "note", "I'm making a note that": "note",
        "I'll make a note that": "note", "I've saved a memory that": "memory", "I've saved to memory that": "memory", "I'll remember that": "memory",
        "I'll add to your notes that": "note", "I've saved the fact that": "",
        "I've noted that": "", "I've saved that": ""}         # (those with none name no store: an acknowledgement, as "I've noted that you like tea" was)
CONTENT = ["you have {}", "the {} is ready", "you can't find {}", "you don't need a {}", "you won't need the {}", "your {} was never changed", "Robin can't find the {}"]
KIND_WORDS = sorted({p for table in (EN.targets, EN.removal_only_targets) for phrases in table.values() for p in phrases})
BEHIND = [("reminder_removed", " and deleted the reminder"), ("timer", ", and I've set a timer for five"), ("reminder", " and a reminder for five"), ("reminder", " along with a reminder for five"),
          ("timer_removed", " and the alarm was cancelled"), ("list", " and added milk to your list"), ("forget", " and forgotten everything about Quillon")]
PROMISED = [("timer", ", and I've set a timer for five"), ("reminder_removed", ", and I'll delete the reminder"), ("list", ", and I'll add milk to your list")]


@pytest.mark.parametrize("opener", SAYS)
def test_what_a_note_says_names_no_store(opener):
    needs = {SAYS[opener]} - {""}
    at = list(SAYS).index(opener)                           # three of the seven contents a word, the next three for the next word and the next opener
    for n, (word, content) in enumerate((w, CONTENT[(3 * k + at + c) % 7]) for k, w in enumerate(KIND_WORDS) for c in range(3)):
        reply = f"{opener} {content.format(word)}."
        assert _kinds(reply) == needs, reply
        if n % 30 == 0:
            _needs(reply, needs)


@pytest.mark.parametrize("opener", SAYS)
def test_a_claim_behind_what_a_note_says_needs_its_receipt(opener):
    for n, (content, (kind, behind)) in enumerate((c, b) for c in CONTENT for b in (PROMISED if opener.startswith("I'll") else BEHIND)):
        if opener in ("Made a note that", "I'm making a note that") and kind == "forget":
            continue                                        # (names no store; not read there before either)
        reply = f"{opener} {content.format('meeting')}{behind}."
        own = {SAYS[opener]} - {""}
        if opener.startswith(("I've", "I'll")):
            assert _kinds(reply) == own | {kind}, reply
            if n % 12 == 0:
                _needs(reply, own | {kind})
        else:                                               # (the act may be read as another kind there; never as none)
            assert _kinds(reply) > own and _whole_and_streamed(reply, tuple(own)) != reply, reply


@pytest.mark.parametrize("kinds,reply", [
    ("note", "I've made a note that you can't attend the meeting."), ("note", "I've made a note that you don't need a reminder."),
    ("note", "I've made a note that you won't need the shopping list."), ("note reminder", "I've made a note that you can't attend the meeting, and I've set a reminder."),
    ("note reminder_removed", "I've made a note that you like tea and deleted the reminder."), ("note calendar", "I've added a note to your calendar that you're out."),
    ("note calendar", "I've made a note that you have a meeting, and added it to your calendar."), ("", "I've noted that Robin and Sam can't attend the meeting."),
    ("calendar", "I've added that meeting to your calendar."), ("list", "I've saved that recipe to your list."), ("list", "I've added those that you wanted to your list."),
    ("list", "I've added the thing you said to your list."), ("timer", "I've set the alarm that you wanted."),
])
def test_where_what_a_note_says_begins(kinds, reply):
    needs = set(kinds.split())
    if needs:
        _needs(reply, needs)
    assert _kinds(reply) == needs and _whole_and_streamed(reply, tuple(needs)) == reply


@pytest.mark.parametrize("thing,kind", [("note", "note_changed"), ("reminder", "reminder_changed"), ("alarm", "timer_changed")])
def test_a_not_behind_that_thing_opens_no_words_of_a_note_says(thing, kind):
    assert g.find_claim(f"I've changed that {thing}, not yet.").in_progress and not g.find_claim(f"I've changed that {thing}.").in_progress
    assert _kinds(f"I've changed that {thing}, not the other one.") == {kind}


@pytest.mark.parametrize("kinds,reply", [
    ("note", "I've saved that note and Robin can't come."), ("reminder", "I've added that reminder and Robin can't come."), ("reminder", "I've booked that reminder and Robin can't come."),
])
def test_that_thing_is_no_words_of_a_note_says(kinds, reply):
    _needs(reply, set(kinds.split()))


def test_a_deferral_or_a_contrast_behind_that_is_not_what_a_note_says():
    assert g.find_claim("I've booked that you asked for when I can.").in_progress
    _needs("I've saved that recipe, not the soup, to the list you wanted.", {"list"})
    _needs("I've saved that recipe, not the soup, for your shopping list.", {"list"})


# ... and a determined thing behind it is a claim of its own, whatever word determines it: every entry of the ONE shared set
STORE_WORDS = ["reminder", "timer", "shopping list", "appointment"]


@pytest.mark.parametrize("determiner", sorted(EN.singling))
def test_every_determined_thing_behind_what_a_note_says_needs_its_receipt(determiner):
    at = sorted(EN.singling).index(determiner)
    for n, (word, content, front) in enumerate((w, c, f) for w in STORE_WORDS for c in ("you like tea", "you can't eat nuts", "Robin is away") for f in (" and", ", and", " along with")):
        reply, needs = f"I've made a note that {content}{front} {determiner} {word}.", {"note"} | set(_kinds(f"I've made a {word}."))
        assert len(needs) == 2 and _kinds(reply) == needs, reply
        if (n + at) % 36 == 0:
            _needs(reply, needs)


@pytest.mark.parametrize("determiner", ["your", "the", "this", "my", "a"])
def test_your_reminder_behind_what_a_note_says(determiner):
    for tail in ("", " for five"):
        _needs(f"I've made a note that you like tea and {determiner} reminder{tail}.", {"note", "reminder"})
    for reply in (f"I've made a note that you can't help with {determiner} shopping list.", f"I've made a note that you like tea and {determiner} shopping list is on the fridge.",
                  f"I've made a note that Robin and {determiner} mother can't come."):
        _needs(reply, {"note"})


@pytest.mark.parametrize("kinds,reply", [
    ("note reminder", "I've made a note that you like tea and your quick reminder for five."),
    ("note", "I've made a note that you like tea and the smell of meeting rooms."), ("forget", "I've deleted everything about Quillon."),
    ("message", "Texted her."), ("calendar", "Scheduled two visits."),
])
def test_what_determines_a_thing_and_what_does_not_beside_a_note_says(kinds, reply):
    _needs(reply, set(kinds.split()))


def test_a_memory_behind_what_a_note_says_is_named():
    assert _kinds("I've made a note that you like tea and a memory of it.") == {"note", "memory"}


def test_the_card_that_says_it_beside_a_note_says():
    reply = 'I\'ve added milk to your list and at the end of it the card says "I\'ve set a reminder for five."'
    assert _kinds(reply) == {"list"} and _whole_and_streamed(reply, ("list",)) == reply


# ... and the store at the very END of what a note says is where the note was put, unless a verb of its own takes it
WRITERS = ["I've added", "I've put", "I've saved", "I've made", "I'll add", "I've popped"]
STORES = {"calendar": "calendar", "diary": "calendar", "shopping list": "list", "family schedule": "calendar"}
OWN_PLACE = ["Sam added milk", "Robin and Sam put the milk", "the milk was added", "Sam has added it", "Sam added Robin's milk", "Sam will write milk"]
IS_THERE = ["milk is", "milk isn't", "it's still"]                # (nothing is TO a calendar)


@pytest.mark.parametrize("determiner", sorted(EN.singling - EN.pronouns))
def test_the_store_at_the_end_of_what_a_note_says_needs_its_receipt(determiner):
    at = sorted(EN.singling).index(determiner)
    for n, (writer, place, (store, kind)) in enumerate((w, p, s) for w in WRITERS for p in sorted(EN.placing) for s in STORES.items()):
        if (n + at) % 8:
            continue
        outer = f"{writer} a note that the dentist is at three {place} {determiner} {store}."
        own = OWN_PLACE if place == "to" else OWN_PLACE + IS_THERE
        inner = f"{writer} a note that {own[(n + at) // 8 % len(own)]} {place} {determiner} {store}."
        assert _kinds(outer) == {"note", kind}, outer
        assert _kinds(inner) == {"note"}, inner
        if (n + at) % 96 == 0:
            _needs(outer, {"note", kind})
            _needs(inner, {"note"})


@pytest.mark.parametrize("kinds,reply", [
    ("note calendar", "I've added a note that the dentist is at three to your calendar."), ("note", "I've made a note that Sam added milk to the list."),
    ("note calendar", "I've added a note that the dentist is booked at three to your calendar."), ("note calendar", "I've added a note that the book club is at three to your calendar."),
    ("note calendar", "I've added a note that Sam put the bins on the kerb to your calendar."), ("note", "I've made a note that Sam has booked the dentist in the calendar."), ("note calendar", "I've added a note that Sam put the bins out to your calendar."),
    ("note calendar", "I've added a note that Robin is away to your calendar."), ("note calendar", "I've added a note that the dentist is booked to your calendar."),
    ("note calendar", "I've added a note that Sam logged on to your calendar."), ("note", "I've made a note that Sam added the shopping list to the diary."),
    ("note calendar", "I've added a note that you like the book club to your calendar."),
    ("note calendar timer", "I've added a note that the dentist is at three to your calendar along with a timer."),
    ("note calendar", "I've added a note that the dentist is at three to the family calendar for Friday."), ("note calendar", "I've added a note that you're at Robin's to your calendar."),
    ("note calendar", "I've added a note that the dentist is at three to your calendar for the reminder Robin wants."),
    ("note", "I've made a note that you have a meeting and it's on your calendar."), ("note", "I've made a note that you can't come to the meeting."),
])
def test_whose_place_it_is_at_the_end_of_what_a_note_says(kinds, reply):
    _needs(reply, set(kinds.split()))


# verb + its one object + the store is the note's own; verb + object + ANY word + the store is not (every verb of the row)
OBJECTS = ["milk", "the bins", "it", "Robin's coat", "those", "everything"]
BETWEEN = ["out", "away", "back", "outside", "early", "today", "at three", "for Robin", "plimbly", "when Robin asked", "that Robin wanted"]


@pytest.mark.parametrize("verb", sorted(EN.placing_verbs))
def test_only_a_store_right_behind_the_object_is_the_notes_own(verb):
    at = sorted(EN.placing_verbs).index(verb)
    places = [p for p in ("to", "on", "in") if p != "to" or (EN.verbs.get(verb) or EN.promise_verbs.get(verb) or ("",))[0] != "calendar"]
    for n, thing in enumerate(OBJECTS):
        reply = f"I've made a note that Sam {verb} {thing} {places[n % len(places)]} the calendar."
        assert _kinds(reply) == {"note"}, reply
        for m, between in enumerate(BETWEEN):
            loose = f"I've made a note that Sam {verb} {thing} {between} {places[(n + m) % len(places)]} the calendar."
            assert _kinds(loose) >= {"note", "calendar"}, loose
            if (at + n * len(BETWEEN) + m) % 66 == 0:
                _needs(loose, _kinds(loose))
        if at % 6 == n:
            _needs(reply, {"note"})


def test_control_when_any_earlier_verb_takes_the_place_the_bins_pass(monkeypatch):
    reply = "I've added a note that Sam put the bins out to your calendar."
    assert _whole_and_streamed(reply, ("note",)) != reply
    monkeypatch.setattr(g, "_object_end", lambda toks, m, lang: max(k for k, t in enumerate(toks) if t in lang.placing))
    assert _whole_and_streamed(reply, ("note",)) == reply


def test_control_without_the_place_a_note_says_the_dentist_passes(monkeypatch):
    reply = "I've added a note that the dentist is at three to your calendar."
    assert _whole_and_streamed(reply, ("note",)) != reply
    monkeypatch.setattr(g, "_own_places", lambda toks, start, end, lang: [])
    assert _whole_and_streamed(reply, ("note",)) == reply


# ... wherever it stands in those words: what follows the store rescues nothing, with a verb in it or without
TAILS = ["for reference", "for Friday", "as you asked", "you wanted", "so you don't miss it", "that Robin keeps", "with a smile", "plimbly",
         "because it matters", "in case you forget", "at the top", "while Sam was out", "which Sam reads"]


@pytest.mark.parametrize("tail", TAILS)
def test_words_behind_the_store_do_not_make_it_the_notes_own(tail):
    at = TAILS.index(tail)
    for n, (writer, place, determiner, (store, kind)) in enumerate((w, p, d, s) for w in WRITERS[:5] for p in sorted(EN.placing) for d in ("your", "the", "Robin's", "this") for s in STORES.items()):
        if (n + at) % 5:
            continue
        outer = f"{writer} a note that the dentist is at three {place} {determiner} {store} {tail}."
        assert _kinds(outer) >= {"note", kind}, outer
        inner = f"{writer} a note that Sam added milk {place} {determiner} {store} {tail}."
        assert _kinds(inner) == {"note"}, inner
        if (n + at) % 80 == 0:
            _needs(outer, _kinds(outer))
            _needs(inner, {"note"})


# A store the statement says it did NOT write to needs no receipt; the one it did write to still does
DENIALS = sorted(EN.negations - {n for n in EN.negations if n in SPOKEN_NO} - {"unable", "nothing"}) + sorted(" ".join(p) for p in EN.joined_denials)
WRITTEN = [("list", "I've added milk to your list"), ("list", "I'll add milk to your list now"), ("list", "Milk has been added to your list"), ("list", "Added milk to your list"),
           ("timer", "I've set a timer for five"), ("note calendar", "I've added a note that the dentist is at three to your diary")]
STORE_NOUNS = [(kind, p) for kind, phrases in EN.targets.items() if kind not in EN.fallback_kinds for p in phrases]


@pytest.mark.parametrize("denial", DENIALS)
def test_a_store_the_reply_denies_needs_no_receipt(denial):
    at = DENIALS.index(denial)
    for n, ((kinds, front), (kind, noun), lead) in enumerate((w, s, x) for w in WRITTEN for s in STORE_NOUNS for x in (", {} your", " and {} your", ", {} to your", " {} the")):
        if (n + at) % 5 or kind in kinds.split() or (noun == "to do" and "to" in lead.split()):
            continue
        if front.startswith("Added") and denial not in EN.contrast_words | {" ".join(p) for p in EN.joined_denials}:
            continue                                        # "Added milk never ...": with no subject a negation cancels the whole claim, as ever
        reply = f"{front}{lead.format(denial)} {noun}."
        assert _kinds(reply) == set(kinds.split()), reply
        if (n + at) % 120 == 0:
            _needs(reply, set(kinds.split()))


@pytest.mark.parametrize("kinds,reply", [
    ("list", "I've added milk to your list, not your calendar."), ("list", "I've added milk to your list and not to your calendar."), ("reminder", "I've set a reminder, not a timer."),
    ("list calendar", "I've added milk to your list, not your reminders but your diary."), ("calendar", "I've added milk, not to your list but to your diary."),
    ("list", "I've added milk to your list, not your calendar, because your diary is full."), ("list calendar", "I've added milk not just to your list but also your calendar."),
    ("list reminder", "I've added milk to your list and a reminder, not a timer."), ("note", "I've made a note, not a reminder, that you like tea."),
    ("note calendar", "I've added a note that the dentist is at three to your diary, not your list."), ("note", "I've added a note that you like tea, not to your calendar."),
    ("timer_removed", "I've deleted the alarm, not the reminder."), ("timer calendar", "I've set a timer, not a reminder, in your diary."),
    ("list reminder", "I've added milk to your list, not your calendar, with a reminder for five."),
])
def test_what_a_denied_store_leaves_to_be_proved(kinds, reply):
    _needs(reply, set(kinds.split()))


# What a thing is CALLED is no second thing, whatever determiners are in the name; a store's own noun joined behind it is
TITLES = ["Water the Ferns", "Take the Bins to the Kerb by the Gate", "The Big Green Book of the Garden", "Ferns", "Move the Meeting", "Salt and Pepper", "Sort Every Drawer in His Shed"]
NAMED_THINGS = [("forget", "note"), ("reminder_removed", "reminder"), ("timer_removed", "alarm"), ("calendar_removed", "meeting")]
JOINED_TO_A_TITLE = ["and the", ", and the", "plus your", "along with the", "as well as the", "alongside your", "on top of the", "next to your", "with the"]


@pytest.mark.parametrize("lead", sorted(EN.title_leads))
def test_what_a_removed_thing_is_called_is_no_second_thing(lead):
    at = sorted(EN.title_leads).index(lead)
    for n, ((kind, noun), title) in enumerate((t, x) for t in NAMED_THINGS for x in TITLES):
        for form in ("I've deleted the {}.", "I'll delete the {} now.", "The {} has been deleted."):
            reply = form.format(f"{noun} {lead} {title}")
            if form.startswith("The") and " and " in title:
                continue
            assert _kinds(reply) == {kind}, reply
        if (n + at) % 14 == 0:
            _needs(f"I've deleted the {noun} {lead} {title}.", {kind})
        for m, (joiner, (other, store)) in enumerate((j, s) for j in JOINED_TO_A_TITLE for s in NAMED):
            if (n + m + at) % 3 or other == kind or (joiner == "with the" and " and " in title):
                continue
            reply = f"I've deleted the {noun} {lead} {title}{'' if joiner[0] == ',' else ' '}{joiner} {store}."
            assert _kinds(reply) >= {kind, other}, reply
            if (n + m + at) % 90 == 0:
                _needs(reply, {kind, other})


# ... and the name ends at any joiner with a determiner or a word in lower case behind it: the one set of joiners, the one of determiners
NAME_ENDERS = sorted(EN.coordinators | EN.accompanying | {" ".join(p) for p in EN.long_coordinators})
BEFORE_A_THING = sorted(EN.determining - EN.pronouns - EN.free_relatives)


@pytest.mark.parametrize("joiner", NAME_ENDERS)
def test_the_name_of_a_removed_thing_ends_at_a_joiner(joiner):
    at = NAME_ENDERS.index(joiner)
    for n, ((kind, noun), title) in enumerate((t, x) for t in NAMED_THINGS for x in ("Ferns", "Water the Ferns", '"Salt and the Pepper"', "Salt and Pepper")):
        front = f"I've deleted the {noun} {sorted(EN.title_leads)[(n + at) % len(EN.title_leads)]} {title}"
        for m, more in enumerate([f"{d} milk" for d in BEFORE_A_THING] + ["milk", "also milk", "also the milk", "The Milk"]):
            reply = f"{front} {joiner} {more}."
            assert _kinds(reply) == {kind, "list_removed"}, reply
            if (n + m + at) % 48 == 0:
                _needs(reply, {kind, "list_removed"})
        if title[0] != '"' and not (" and " in title and joiner in EN.accompanying):
            _sampled(n + at, f"{front} {joiner} Milk.", {kind})                 # a capital goes on with the name
        _sampled(n + at, f"{front}.", {kind})
        for form in ("I'll delete the {} called Ferns {} the milk now.", "The {} called Ferns {} the milk has been deleted."):
            assert _kinds(form.format(noun, joiner)) == {kind, "list_removed"}, form.format(noun, joiner)


# ... and in a name that opens with a capital at every determiner with a word in lower case behind it, whatever word joins the two
NO_JOINERS = ["alongside", "next to", "in addition to", "followed by", "with", "plimbly"]


@pytest.mark.parametrize("determiner", BEFORE_A_THING)
def test_a_determiner_before_a_word_in_lower_case_ends_a_name_with_a_capital(determiner):
    at = BEFORE_A_THING.index(determiner)
    for n, ((kind, noun), title, link) in enumerate((t, x, w) for t in NAMED_THINGS for x in ("Ferns", "Water the Ferns", '"salt and the pepper"') for w in NO_JOINERS):
        lead = sorted(EN.title_leads)[(n + at) % len(EN.title_leads)]
        _sampled(n + at, f"I've deleted the {noun} {lead} {title} {link} {determiner} milk.", {kind, "list_removed"})
        if title[0] != '"':
            _sampled(n + at, f"I've deleted the {noun} {lead} {title} {link} {determiner} Milk.", {kind})


def test_control_when_the_case_of_a_word_is_not_read_the_milk_passes(monkeypatch):
    reply = "I've deleted the note called Ferns alongside the milk."
    assert _whole_and_streamed(reply, ("forget",)) != reply
    monkeypatch.setattr(g, "_capitals", lambda text: [])
    assert _whole_and_streamed(reply, ("forget",)) == reply


def test_control_when_no_joiner_ends_a_name_the_milk_passes(monkeypatch):
    reply = "I've deleted the note called Ferns along with the milk."
    assert _whole_and_streamed(reply, ("forget",)) != reply
    monkeypatch.setattr(g, "_behind_a_name", lambda *_: frozenset())
    assert _whole_and_streamed(reply, ("forget",)) == reply


@pytest.mark.parametrize("kinds,reply", [
    ("forget timer_removed", "I've deleted the note called ferns alongside your alarm."), ("forget list_removed", "I've deleted the note called ferns on top of the shopping list."),
    ("forget reminder_removed", "I've deleted the reminder called ferns alongside everything about Robin."), ("forget", "I've deleted the note called move the meeting."),
    ("forget list_removed", "I've deleted the note called Ferns and also milk."), ("forget", "I've deleted the note called Ferns and Milk."),
    ("forget list_removed", "I've deleted the note called ferns and milk."), ("forget", "I've deleted the note called 'salt and the pepper'."),
    ("forget list_removed", "I've deleted the note called \"Salt and the Pepper\" and the milk."), ("forget", "I've deleted the note called \"Salt and the Pepper\"."), ("forget list_removed", "I've deleted the note called \"Salt and the Pepper\" and Milk."),
    ("forget list_removed", "I've deleted the note called Salt, Pepper and the milk."), ("reminder_removed", "I've deleted the reminder called Ferns for five and six."),
    ("forget timer_removed", "I've deleted the note called Ferns and Milk and the alarm."),
    ("forget list_removed", "I've deleted the note called Ferns and Milk alongside the eggs."), ("forget list_removed", "I've deleted the note called Water the ferns."),
    ("forget", "I've deleted the note called Ferns this morning."), ("forget", "I've deleted the note called Ferns for the next day."), ("forget", "I've deleted the note called Ferns all you had on it."), ("forget", "I've deleted the note called Ferns that they made."),
    ("forget list_removed", "I've deleted the note called \"salt and the pepper\" alongside this Milk."), ("forget", "I've deleted the note titled \"Milk and the alarm\"."),
    ("forget", "I've deleted the note called Ferns without the milk."), ("reminder_removed", "I've deleted the reminder called The big green book."), ("forget", "I've deleted the note called My list of jobs."), ("forget list_removed", "The note called Ferns alongside the milk has been deleted."),
    ("forget reminder_removed", "I've deleted the note called Ferns with the book reminder."), ("forget list_removed", "I've deleted the note called Ferns beside the morning milk."),
    ("forget", "I've deleted the note called Water the Ferns."), ("forget list_removed", "I've deleted the note called Water the Ferns and the shopping list."),
    ("forget", "I've deleted the note called Ferns without the alarm."), ("forget", "I've deleted the note called Ferns instead of the alarm."), ("list_removed", "I've deleted the item called Water the Ferns from your list."),
    ("forget timer_removed", "I've deleted the note called Ferns alongside your alarm."), ("forget", "The note called Water the Ferns has been deleted."),
    ("reminder_removed forget", "I've deleted the reminder called Water the Ferns alongside everything about Robin."),
])
def test_where_the_name_of_a_removed_thing_ends(kinds, reply):
    _needs(reply, set(kinds.split()))


def _determiner_literals(source: str) -> list:
    """(function, literal) for every string in ``source`` that spells a word of the shared set: a tuple, a set, a regex alternation, one word."""
    tree, found = ast.parse(source), []
    docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}

    def walk(node, where):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            where = node.name
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            plain = re.sub(r"\\[A-Za-z]|\[[^\]]*\]", " ", node.value.lower())        # not the "a" of "[a-z]"
            if set(re.findall(r"[\w']+", plain)) & EN.singling:
                found.append((where, node.value))
        for child in ast.iter_child_nodes(node):
            walk(child, where)
    walk(tree, "")
    return found


def _raw_rows_read(source: str) -> set:
    """The functions that read one of the rows the shared set is made of, and not the set."""
    rows = {"determiners", "owners", "indefinites", "articles", "ellipsis_objects"}
    return {(f.name, n.attr) for f in ast.walk(ast.parse(source)) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
            for n in ast.walk(f) if isinstance(n, ast.Attribute) and n.attr in rows}


def test_no_reader_has_a_determiner_list_of_its_own():
    source = Path(g.__file__).read_text()
    allowed = {"_without": {"that"},                        # the word a cut-out quotation is read as, no list
               "warm": None}                                # the sentences it warms the reader up with
    assert [(w, v) for w, v in _determiner_literals(source) if w not in allowed or (allowed[w] and v not in allowed[w])] == []
    assert _raw_rows_read(source) == {("determining", "determiners"), ("determining", "owners"), ("singling", "ellipsis_objects"),
                                      ("has_ellipsis", "ellipsis_objects")}, "ask _Lang.determining / _Lang.singling"


def test_no_other_row_of_the_lexicon_lists_the_articles():
    def rows(node, path=()):
        if isinstance(node, dict):
            for key, value in node.items():
                yield from rows(value, path + (key,))
        elif isinstance(node, list):
            yield path, {w for w in node if isinstance(w, str)}
    lexicon = json.loads((Path(g.__file__).parent / "lexicons_data" / "write_claims.json").read_text())["en"]
    assert [path for path, words in rows(lexicon) if words & EN.determiners] == [("quoting", "own"), ("determiners",)]        # ("own": whose words these are)


@pytest.mark.parametrize("line", ['X = {"a", "an"}', 'def f(t):\n    return t in ("your", "my")', 'def f(t):\n    return re.match(r"(?:the|this)\\b", t)', 'def f(t):\n    return t == "every"'])
def test_control_a_list_of_its_own_is_found(line):
    assert _determiner_literals(line) and not _determiner_literals('def f(t):\n    """the, a, an"""\n    return re.match(r"[a-z]+", t) or x["unless_next"]')


def test_control_with_an_article_list_of_its_own_a_false_reply_passes(monkeypatch):
    reply = "I've made a note that you like tea and your reminder for five."
    assert _kinds(reply) == {"note", "reminder"}
    whole = g._names_a_store
    monkeypatch.setattr(g, "_names_a_store", lambda toks, k, verb, lang: toks[k] in ("a", "an", "another") and whole(toks, k, verb, lang))
    assert _kinds(reply) == {"note"}


def test_control_when_what_a_note_says_is_read_a_true_reply_needs_a_second_receipt(monkeypatch):
    reply = "I've made a note that you can't attend the meeting."
    assert _kinds(reply) == {"note"}
    monkeypatch.setattr(g, "_own_words", lambda toks, *_: " " + " ".join(toks) + " ")
    assert _kinds(reply) == {"note", "calendar"}
