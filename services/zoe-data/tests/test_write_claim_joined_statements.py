"""A reply that makes TWO write claims in one sentence needs a receipt for each, however the two are joined (#3170 review round 6).

The hole: a second claim was looked for only where the first one's verb expected it (straight after "and"), so "I've added X to
your list and ALSO deleted everything about Y" was backed by the list receipt alone. The guard now splits a sentence once into
statements (``_parts``) and reads each with the same reader (``_read_part``), whatever stands beside it.

``test_every_pair_of_claims_in_every_form`` is the whole cross product: {first claim} x {joiner} x {second claim} x {completed,
promise}, against every subset of the two receipts. ``test_control_*`` turn the splitter off, once per joiner, and must find
unbacked claims let through. Hand controls (each went red, then restored): see the PR. Pure: no DB, no network; every name is invented.
"""
from __future__ import annotations

import asyncio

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
    for unit in g.split_sentences(reply):
        claim = g.find_claim(unit, carried=carried, **turn)
        carried = g.carry_over(unit, carried)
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


def _wrong(joiner: str, promise: int) -> list:
    """Every (first, second, receipts) of this form that is judged wrongly: an unbacked claim kept, or a backed reply replaced."""
    replies = {(a, b): _claims(_reply(a, joiner, b, promise)) for a in ACTS for b in ACTS}
    out = []
    for a in ACTS:
        for b in ACTS:
            for receipts in ((), (a,), (b,), (a, b)):
                started = _started(receipts)
                kept = all(g.supported(c, UID, started) for c in replies[a, b])
                if kept != (_backed(a, receipts) and _backed(b, receipts)):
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
    assert len(_wrong(joiner, promise)) > 50


def _stream(reply: str, started: float, size: int) -> str:
    async def run():
        async def inner():
            for i in range(0, len(reply), size):
                yield reply[i:i + size]
        return "".join([p async for p in g.guard_stream(inner(), UID, started)])
    return asyncio.run(run())


@pytest.mark.parametrize("promise", [0, 1], ids=["done", "promise"])
@pytest.mark.parametrize("joiner", JOINERS)
def test_the_reply_is_replaced_whole_and_streamed(joiner, promise):
    kinds = list(ACTS)
    for n, a in enumerate(kinds):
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
