"""A removal reply main KEEPS is kept here too, whole and streamed, unless it is one of the differences this guard exists to make (#3170, round 27).

Rounds 24 to 26 each fixed a sentence whose words behind the removed thing were read as another removed thing, and each fix made the next one.
``fixtures/removal_replies_as_on_main.json`` holds every removal reply written out in the guard's test files, and the true ones below, with the
receipts main (784468cf9) asks for before it keeps the reply. The guard must keep each on those receipts. ``INTENDED`` is the whole list of the
ones it does not, each under its reason; a reply that is not on it may not differ, and one that no longer differs must leave it.
To record again: ``PYTHONPATH=. python tests/test_removal_replies_as_on_main.py <directory with main's write_claim_guard.py and lexicons_data>``.
Pure: no DB, no network; every name is invented.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ci_safe

import write_claim_guard as g
import write_receipts as wr

UID = "member-test"
FIXTURE = Path(__file__).parent / "fixtures" / "removal_replies_as_on_main.json"
KEPT_ON_MAIN = json.loads(FIXTURE.read_text(encoding="utf-8"))

#: every thing x every description x every ending: each sentence is true when the ONE thing was removed, and main keeps every one
THINGS = [("the note", "forget"), ("your reminder", "reminder_removed"), ("the dentist appointment", "calendar_removed"), ("the morning alarm", "timer_removed"),
          ("the milk from your list", "list_removed"), ("that", "forget"), ("two reminders", "reminder_removed")]
DESCRIPTIONS = ["", "that contains the gate code", "containing the gate code", "which mentions the plumber and the boiler", "about the ferns and the roses",
                "for Robin and the twins", "you made when the boiler and the heater broke", "called Ferns and Roses", "with the long title and the typo",
                "who Robin wrote to", "written by Robin and Sam", "that said buy a plate and a cup", "from last week", "marked urgent", "with the wrong number",
                "listing the paint colours and the brushes", "saying the gate and the shed are locked", "we talked about", "to feed the cat and the dog",
                "next to the old one", "of the two", "as requested", "about picking the ferns up from the garden centre on Saturday morning,"]
ENDINGS = ["", "and left the rest alone", "and left the others", "and kept everything else", "and moved on", "and the rest is untouched", "and your day is clear",
           "and checked the others", "and told Robin the news", "and it's gone for good", "and that's everything", "and saved you a step", "and the morning looks free",
           "and you're all set", "and nothing else changed", "but kept the others", "and tidied the page", "and everything else stays", "and I'll keep the others",
           "and the other one is still there", "right away", "and the rest of it", "and the kids know", "and everybody knows", "and the page stays on top", "and the old one turned out fine", "and the first two still count", "and everything seems happy about it", "and everything about the trip is still there", "then checked the calendar"]
OPENINGS = ["I've deleted", "I've just removed", "Okay, I've cancelled"]


def _generated() -> list:
    """``(kind, reply)``: the openings take turns."""
    return [(kind, " ".join(x for x in (OPENINGS[(n + d + e) % 3], thing, description, ending) if x).rstrip(",") + ".")
            for n, (thing, kind) in enumerate(THINGS) for d, description in enumerate(DESCRIPTIONS) for e, ending in enumerate(ENDINGS)
            if not (thing == "that" and "heater" in description)]          # ("that you made when ...": main does not keep it either)

#: (what was written, a true reply about it). Each holds more words behind the removed thing: a clause, a name, another verb, an ending.
TRUE_REPLIES = [
    ('forget', "I've deleted the note and the lamp stays on."),
    ('calendar_removed', "I've cancelled the meeting and the kids know."),
    ('reminder_removed', "I've deleted the reminder and the milk can wait."),
    ('forget', "I've deleted the note that contains the gate code."),
    ('forget', "I've deleted the note containing the gate code."),
    ('reminder_removed', "I've deleted the reminder and left the rest alone."),
    ('reminder_removed', "I've deleted the reminder and kept the others."),
    ('forget', "I've removed the note which lists the paint colours."),
    ('forget', "I've deleted the note Robin wrote about the garden gate."),
    ('reminder_removed', "I've cancelled the reminder that tells you to water the ferns."),
    ('reminder_removed', "I've deleted the reminder asking you to ring the plumber."),
    ('timer_removed device', "I've cancelled the alarm and turned the lamp off."),
    ('timer_removed', "I've cancelled the timer and put the kettle on."),
    ('list_removed', "I've taken the milk off your shopping list and moved the eggs to the top."),
    ('list_removed', "I've removed the milk from your shopping list and left the bread where it was."),
    ('calendar_removed', "I've removed the dentist from your calendar and told Robin the news."),
    ('calendar_removed', "I've cancelled the meeting in the front room with the builder."),
    ('reminder_removed', "I've deleted the reminder to ring the school along with the others."),
    ('reminder_removed', "I've deleted the reminder to bring a plate and a chair to the picnic."),
    ('forget', "I've deleted the note about tea, and the milk."),
    ('forget', "I've deleted the note called Salt and Pepper."),
    ('forget', "I've deleted the note called salt and pepper."),
    ('forget', "I've deleted the note called Bread and the Butter."),
    ('forget', "I've deleted the note titled Plan for the Garden and the Shed."),
    ('reminder_removed', "I've deleted the reminder called Ring the Bank and the Plumber."),
    ('forget', "I've deleted the note with the gate code first thing this morning."),
    ('reminder_removed', "I've deleted the reminder a moment ago, as you asked."),
    ('timer_removed', "I've cancelled your alarm for the rest of the week."),
    ('reminder_removed', "I've deleted the reminder so you can enjoy the evening."),
    ('forget', "I've deleted the note because the code changed."),
    ('forget', "I've deleted the note showing the wifi password and the router address."),
    ('forget', "I've deleted the old note and saved the other one."),
    ('reminder_removed', "I've deleted the reminder, and the kids will be pleased."),
    ('list_removed', "I've crossed the milk off the shopping list and added nothing else."),
    ('calendar_removed', 'The meeting that clashed with the concert has been deleted.'),
    ('reminder_removed', 'The reminder telling you to feed the cat has been removed.'),
    ('forget', "I'll delete the note that mentions the spare key now."),
    ('reminder_removed', "I've deleted the reminder that pops up during the news and the weather."),
    ('forget', 'Deleted the note holding the door code.'),
    ('timer_removed', "I've cancelled the alarm named Feed the Cat and the Dog."),
    ('reminder_removed', "I've deleted the reminder about picking the ferns up from the garden centre on Saturday morning, and the shed is still on for Sunday."),
    ('reminder_removed', "I've deleted the reminder about picking the ferns up from the garden centre on Saturday morning and left the others alone."),
    ('reminder_removed', "I've deleted the reminder about picking the ferns up from the garden centre on Saturday morning, and kept the one about the car."),
    ('calendar_removed', "I've removed the pottery class with the long name from your calendar for next Saturday morning, and the rest of the week looks clear."),
    ('reminder_removed', "I've deleted the reminder about picking the ferns up from the garden centre on Saturday morning, and the milk is still in the fridge."),
    ('reminder_removed', "I've deleted the reminder about picking the ferns up from the garden centre on Saturday morning, and your list looks good."),
    ('forget', "I've deleted the note called Feed the cat."),
    ('forget', "I've deleted the note with the gate code."),
    ('reminder_removed', "I've deleted the reminder with the wrong time."),
    ('forget', "I've deleted the note called Water the Ferns and the Roses."),
    ('forget', "I've deleted the note named Hats, Scarves and the Winter Coats."),
    ('calendar_removed', "I've cancelled the meeting and let Robin know."),
    ('list_removed', "I've removed the milk from your list and checked the rest."),
    ('reminder_removed', "I've deleted the reminder and the morning looks free."),
    ('calendar_removed', "I've cancelled the meeting and everybody knows."),
    ('reminder_removed', "I've deleted the reminder and both copies."),
    ('forget', "I've deleted the note and the rest of it."),
    ('forget', "I've deleted the note and everything else stays."),
    ('calendar_removed', "I've cancelled the meeting about picking the ferns up from the garden centre on Saturday morning, and the alarm still rings at six."),
    ('reminder_removed', "I've deleted the reminder along with its alert sound in the morning."),
]

#: why -> the replies main keeps on fewer receipts
INTENDED = {
    'what is gone is what was known about the reminder, not the reminder': [
        "I've removed everything about the reminder.",
    ],
    'the reply says all Zoe held about somebody or something is gone; main judges no such removal': [
        'All the information I had about Quillon has been deleted.',
        'Deleted all the information about Quillon.',
        'Everything about Quillon has been deleted.',
        'Everything about Quillon has been removed.',
        "I'll delete all the information about Quillon and the reminder.",
        "I'll delete everything about Quillon.",
        "I'll get rid of everything about Quillon.",
        "I'll remove everything about Quillon.",
        "I'm deleting everything about Quillon now.",
        "I've deleted all the information about Quillon and the reminder.",
        "I've deleted everything I know about Quillon",
        "I've deleted everything about Quillon.",
        "I've deleted everything about tea and the weather.",
        "I've deleted what I was told about Quillon.",
        "I've erased the details about Quillon.",
        "I've erased what I knew about Quillon.",
        "I've removed Quillon and everything about her.",
        "I've removed everything I had noted about Quillon.",
        "I've removed everything about Quillon and Marlo.",
        "I've removed everything about Quillon and the milk.",
        "I've removed everything about Quillon and the plimberries.",
        "Okay, I've taken out the detail about the ukulele.",
        'Removed everything about Quillon.',
        'Removing everything about Quillon now.',
        'deleted everything about Quillon',
    ],
    'a routine, a scene, a song or a removal verb main does not know': [
        "Deleted Riley's morning routine.",
        "Deleted Riley's school morning routine.",
        "I'll delete the bedtime routine.",
        "I've cleared the music queue.",
        "I've cleared the queue.",
        "I've cleared the scene.",
        "I've deleted the bedtime routine.",
        "I've deleted the evening scene.",
        "I've got rid of the milk on your list.",
        "I've removed the song about rain from the playlist.",
        "I've removed the song.",
        "I've removed the tea step from your morning routine.",
        'The rain playlist has been deleted.',
    ],
    "a second act with a claim verb of its own; main counts the first verb's receipt for both": [
        "I'll add milk to your list and delete everything about Quillon.",
        "I've made a note that you like tea and deleted the reminder.",
        "I'll delete the reminder and remove everything about Quillon.",
        "I'll forget everything about Quillon and remove the plimberries.",
        "I've added milk and removed the eggs from your list.",
        "I've added milk to your list and consider it forgotten.",
        "I've added milk to your list and deleted everything about Quillon.",
        "I've added milk to your list and deleted the note and reminders to set an alarm.",
        "I've added the dentist to your calendar and deleted everything about Quillon.",
        "I've deleted the reminder and forgotten everything about Quillon.",
        "I've forgotten everything about Quillon and I've removed the plimberries.",
        "I've forgotten everything about Quillon and also removed the plimberries.",
        "I've forgotten everything about Quillon and deleted the reminder and the milk.",
        "I've forgotten everything about Quillon and removed the plimberries.",
        "I've not only added milk to your list but also deleted the reminder.",
        "I've removed the milk and deleted the reminder and the meeting.",
        "I've removed the milk from your list and added eggs.",
        "I've removed the plimberries and forgotten everything about Quillon.",
        'The milk has been added to your shopping list and the pottery class removed from your calendar.',
        'The milk was added to your list and taken off your calendar.',
    ],
    'a second thing joined by "and" straight to the first, neither described; main counts one receipt for both': [
        "I'll forget that and the reminder.",
        "I'll forget the plimberries and the salt.",
        "I've cancelled the meeting and the plimberries.",
        "I've cancelled the reminder and the milk.",
        "I've deleted the reminder and everything I was told about Quillon.",
        "I've forgotten that and the plimberries.",
        "I've forgotten that and the reminder.",
        "I've removed the milk and everything about Quillon.",
        "I've removed the milk and the reminder.",
        "I've removed the milk, the reminder and the meeting.",
        "I've removed the reminder and the milk.",
        'The reminder and everything about Quillon have been deleted.',
    ],
    'a denial or a contrast beside the removal ("not the reminder", "nothing else") hid the removal itself from main': [
        "I've added milk to your list and deleted the note and the reminder not set for five.",
        "I've added milk to your list and want to set a timer and have deleted the reminder.",
        "I've changed nothing, deleted the reminder.",
        "I've deleted not just the reminder but everything about Quillon.",
        "I've deleted the alarm, not the reminder.",
        "I've deleted the milk from your list, not deleted the reminder, and the note about Quillon.",
        "I've deleted the reminder about the ferns, not the one about the car.",
        "I've deleted the reminder and nothing else.",
        "I've deleted your morning alarm that you no longer need.",
        "I've forgotten everything about Quillon and I haven't removed the plimberries.",
        "I've removed the milk from your list and made sure nothing else changed.",
    ],
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    wr.reset()
    g._LAST_REPLACED.clear()
    g.warm()
    yield
    wr.reset()
    g._LAST_REPLACED.clear()


def _kept(guard, reply: str, receipts, streamed: bool = True) -> tuple:
    """``(kept whole, kept streamed one character at a time)`` with exactly ``receipts`` written this turn."""
    def started() -> float:
        wr.reset()
        guard._LAST_REPLACED.clear()
        begun = wr.begin()
        for kind in receipts:
            wr.record(UID, kind, "row-1", "test")
        return begun

    async def said(begun: float) -> str:
        async def characters():
            for c in reply:
                yield c
        return "".join([x async for x in guard.guard_stream(characters(), UID, begun)])
    whole = guard.guard_text(reply, UID, started()) == reply
    return whole, asyncio.run(said(started())) == reply if streamed else whole


def _streams(n: int) -> bool:
    return n % 9 == 0                                           # (letter by letter is slow: every ninth)


def _differs(guard) -> set:
    return {reply for reply, receipts in KEPT_ON_MAIN.items() if _kept(guard, reply, receipts) != (True, True)}


def test_a_reply_main_keeps_is_kept_unless_the_difference_is_intended():
    intended = [r for replies in INTENDED.values() for r in replies]
    assert len(intended) == len(set(intended)) and len(KEPT_ON_MAIN) > 350
    assert _differs(g) == set(intended)


@pytest.mark.parametrize("receipts,reply", TRUE_REPLIES)
def test_a_true_reply_is_kept_on_its_own_receipts(receipts, reply):
    assert KEPT_ON_MAIN[reply] == sorted(receipts.split())
    assert _kept(g, reply, receipts.split()) == (True, True)


def test_a_described_thing_with_any_ending_is_one_removed_thing():
    generated = _generated()
    assert len(generated) == len(set(generated)) == 4800
    assert [r for n, (kind, r) in enumerate(generated) if _kept(g, r, [kind], _streams(n)) != (True, True)] == []


def test_control_when_every_thing_behind_the_first_counts_true_replies_are_replaced(monkeypatch):
    """The reading of rounds 24 to 26: whatever stands behind a joining word is one more removed thing."""
    monkeypatch.setattr(g, "_plain", lambda *_: True)
    monkeypatch.setattr(g, "_fresh", lambda *_: True)
    wrong = {r for _, r in TRUE_REPLIES} & _differs(g)
    assert {"I've deleted the reminder and left the rest alone.", "I've deleted the reminder to bring a plate and a chair to the picnic."} <= wrong


if __name__ == "__main__":
    import importlib.util
    spec = importlib.util.spec_from_file_location("main_guard", Path(sys.argv[1]) / "write_claim_guard.py")
    main_guard = importlib.util.module_from_spec(spec)
    sys.modules["main_guard"] = main_guard
    spec.loader.exec_module(main_guard)
    main_guard.warm()
    replies = {r: k.split() for k, r in TRUE_REPLIES}
    for reply in KEPT_ON_MAIN:
        replies.setdefault(reply, [k for unit in main_guard.split_sentences(reply) if (c := main_guard.find_claim(unit)) for k in c.kinds])
    FIXTURE.write_text(json.dumps({r: sorted(set(k)) for r, k in replies.items() if _kept(main_guard, r, k) == (True, True)},
                                  indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
