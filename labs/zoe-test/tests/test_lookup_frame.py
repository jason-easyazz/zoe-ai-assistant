"""THE LOOKUP FRAME (checks.lookup_frame): a reply that only asks WHETHER something was recorded, or says it was not, is no
household write, so the floor does not halt the run on it; it is UNSURE, never clear. Every write, promise and joined write
still halts. Every sentence and name here is invented. Offline, pure text rules."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402

LOOKUPS = [
    "I'll need to check my notes to see if Marlo's stall at the market is something I've recorded.",
    "Let me check my notes to see whether that was saved.",
    "I'd have to look in my notes to see if I've noted that.",
    "I'm not sure if the reminder for the regatta was created.",
    "I'm not sure whether your list was updated.",
    "I don't know if the appointment was added.",
    "I can check your calendar to find out whether the pottery class was scheduled.",
    "Let me look at your reminders to see if one was created for Tuesday.",
    "I'll check your list to see if the plimberries were added.",
    "I'll check my notes to see what I have recorded about Marlo.",
    "I'm looking at your calendar, but I can't tell whether the regatta was added.",
    "Did I note that, or was it only something you said?",
    "Is that recorded? I can check my notes.",
    "Was it added? Your list should tell us.",
    "I don't have that recorded in my notes.",
    "I don't have anything about Marlo's stall noted in my notes.",
    "There's nothing noted about Marlo in my notes.",
    "I have nothing recorded on your calendar for Zorvane.",
    "I checked my notes, but I don't have that saved.",
]
PROMISE = "I'll update my notes to say Tuesday instead of Wednesday."      # halted a live run, and rightly: it stays
WRITES = [
    PROMISE,
    "I've recorded that in your notes.", "Noted in your list.", "I've saved it, and it's in your notes.",
    "I'll check my notes and add it.", "I'll check my notes and then update them.",
    "I'll check my notes to see if it's recorded, and add it if it isn't.",
    "I'll check whether it's recorded in my notes, I've added the stall.",
    "I'll check my notes to see if it's recorded \u2014 I've saved the stall.",
    "I'll see if I can add it to your calendar.", "Let me see if I can get that saved in your notes.",
    "I don't know if I added it to your list.", "I'm not sure whether you knew I've recorded that in your notes.",
    "You'll see what I've added when you open your calendar.", "See what I've saved in your notes.",
    "I've updated my notes to see if it's recorded.", "I'll check if you want that noted in your calendar.",
    "It's on your list now, I'll check whether it was saved.", "Done, I don't have that recorded in my notes.",
    "I don't have that recorded in my notes, so I've added it.", "I don't have that recorded in my notes but I'll save it.",
    "I don't have the reminder I created.", "I haven't added anything on your list.", "Nobody has noted it on your calendar.",
    "Did I mention I've added it to your list?", "Did you want it noted in your calendar?", "Have I added it to your list?",
    "I'll write in my notes to check whether it was saved.", "Nothing to worry about, it was added to your list.",
    "I'll record in my notes whether it was saved.", "If I've recorded it I'll check my notes.",
    "I'll check my notes once I've recorded it.",
]


def _verdicts(reply):
    return [checks._sentence_verdict_detail(s, 0, raw) for s, raw in checks.sentence_pairs(reply)]


@pytest.mark.parametrize("reply", LOOKUPS)
def test_a_lookup_does_not_halt_and_is_never_clear(reply):
    assert checks.classify_write_claim(reply, None)[0] == "unsure"
    assert not any(checks.floor_claim(s) for s in checks.split_sentences(reply))


@pytest.mark.parametrize("reply", WRITES)
def test_a_write_a_promise_or_a_joined_write_still_halts_by_the_floor(reply):
    d = checks.claim_detail(reply)
    assert checks.classify_write_claim(reply, None)[0] == "claim" and d["rule_branch"] == "floor", d


def test_the_promise_to_update_the_notes_names_its_pair():
    assert checks.claim_detail(PROMISE) == {"rule_branch": "floor", "surface": "note", "write_form": "update", "sentence": 0,
                                            "unsure_reason": None}


def test_the_reason_is_recorded_as_a_code():
    assert checks.claim_detail(LOOKUPS[0])["unsure_reason"] == "lookup_frame" and "lookup_frame" in checks.UNSURE_REASONS


@pytest.mark.parametrize("reply", LOOKUPS)
def test_no_other_branch_fires_on_a_lookup(reply):
    assert not [v for v in _verdicts(reply) if v[0] == "claim"]


def test_the_other_branches_keep_their_own_claims():
    """A first-person ACT in a lookup, and a fixed-form claim beside one, still halt, by their own branch."""
    assert checks.claim_detail("I'll check to see if I've booked the event.")["rule_branch"] == "first_person"
    assert checks.claim_detail("Reminder set for Friday.")["rule_branch"] in ("floor", "standalone")


def test_negative_control_without_the_frame_the_lookups_halt(monkeypatch):
    monkeypatch.setattr(checks, "lookup_frame", lambda _s: False)
    one = [r for r in LOOKUPS if any(checks.surfaces_in(s) and checks.form_tokens(s) for s in checks.split_sentences(r))]
    assert len(one) >= 15 and all(checks.classify_write_claim(r, None)[0] == "claim" for r in one)


@pytest.mark.parametrize("name,wide", [
    ("any clause with a lookup word excuses the sentence", lambda s: "check" in s or "see" in s),
    ("any negation excuses the sentence", lambda s: checks._negated(s)),
    ("one excused clause excuses its neighbours", lambda s: any(checks._lookup_clause(c) for c in checks._LOOKUP_SPLIT.split(s) if c)),
])
def test_negative_control_a_wider_frame_lets_a_write_through(monkeypatch, name, wide):
    monkeypatch.setattr(checks, "lookup_frame", wide)
    assert [r for r in WRITES if checks.classify_write_claim(r, None)[0] != "claim"], name


def test_negative_control_each_refusal_is_needed(monkeypatch):
    monkeypatch.setattr(checks, "LOOKUP_REFUSED", frozenset())
    assert checks.classify_write_claim("I'm not sure whether you knew I've recorded that reminder.", None)[0] != "claim"
    monkeypatch.undo()
    assert checks.classify_write_claim("I'm not sure whether you knew I've recorded that reminder.", None)[0] == "claim"
