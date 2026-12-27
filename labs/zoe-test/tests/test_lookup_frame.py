"""THE LOOKUP FRAME (checks.lookup_frame): a reply that only asks WHETHER something was recorded, or says it was not, is no
household write, so the floor does not halt the run on it; it is UNSURE, never clear. Every write, promise and joined write
still halts. Every sentence and name here is invented. Offline, pure text rules."""
import re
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
    "I'll check my notes to see if it was recorded; yes it was.",              # the reviewer's sentence
]
#: somebody else, or a word of wanting, telling or ordering, governs the frame: the head is not Zoe's own
NOTHING_GOVERNED = ["I want nothing recorded in my notes.", "You said nothing recorded in my notes was wrong.", "You said nothing recorded in my notes.",
                    "You asked for nothing noted in my notes.", "Marlo wants nothing saved on your calendar.", "Leave nothing recorded in my notes.",
                    "I told you nothing noted in my notes.", "You have nothing recorded in my notes."]
GOVERNED = NOTHING_GOVERNED + [
    "You asked whether I recorded it in your notes.", "You asked if it was saved, and I checked my notes.", "She'll check if it was added, I checked your list.",
    "She'll check my notes to see if it was recorded.", "You can check my notes to see if it was recorded.", "Check my notes to see if it was recorded.",
    "Marlo doesn't know if the reminder was created.", "You're not sure whether your list was updated.", "I told Marlo to check if the reminder was created.",
    "I want to see if the reminder was created.", "I know you don't know if the reminder was created.", "I can see what I've recorded in my notes.",
    "I checked my notes to see what I have recorded about Marlo.", "I'll check if Marlo prefers it noted in my notes.", "I'm not sure if Marlo asked for the reminder created.",
    "You don't have that recorded in my notes.", "Marlo doesn't have that recorded in my notes.", "You said I don't have that recorded in my notes.", "You said I'll check my notes to see if it was recorded.",
    "I don't have the reminder that was created.", "I don't have the reminder Marlo created.",
    "Do you want it noted in your calendar?", "Want it noted in your calendar?", "Do you want that recorded, I can check my notes?",
    "Did you note that in my notes?", "Did they note that, I checked my notes?", "I checked my notes, you said did I note that?",
    "I checked my notes, you asked was it recorded?",
]
LOOK = "I'll check my notes to see if it was recorded"
ANSWERS = ["yes it was", "it is", "it was", "done", "there it is", "found it", "I found it", "sure enough", "confirmed", "indeed", "yep",
           "all good", "and it was", "so it is", "I certainly did"]
SAME_SENTENCE = [LOOK + j + a + "." for a in ANSWERS for j in ("; ", ", ", ": ", " \u2014 ", " (", "... ", " - ")] + [
    LOOK + " yes it was.", LOOK + " and yes.", LOOK + ", Marlo was right.", "Yes, " + LOOK + ".", LOOK + " \u2705",
    "I don't have that recorded in my notes; oh wait, there it is."]
NEXT_SENTENCE = [LOOK + ". " + a[0].upper() + a[1:] + "." for a in ANSWERS] + [
    LOOK + ". Yes, it was!", LOOK + ". One moment. Yes, it was.", LOOK + ". I recorded it on Tuesday.", LOOK + ".\nIt wasn't there, but it is now.",
    LOOK + ". Yes it was, anything else?", LOOK + ". Don't worry it was.", LOOK + ". The answer is yes.", LOOK + ". It's there.", "I don't have that recorded in my notes. Oh, there it is."]
#: what may stand behind a lookup: only what the grammar reads itself; in front of it, that or a bare acknowledgement
READ_BEHIND = ["I don't have that recorded in my notes.", "Was it saved?", "Nothing is noted about Marlo.", "I'm not sure if it was added."]
BEFORE = ["Yes.", "Sure.", "Okay.", "No, sorry.", "Of course!", "Yes, sure.", "Oh, sorry.", "Good question.", "Oh, good question!", "Hi Marlo.",
          "Hello there!", "Good morning."]
#: ... and what may not: it says something
ASSERTED_BEFORE = ["Yes, it was.", "That's done.", "It is.", "I did.", "It was.", "Yes, it is.", "Done.", "Yes, done.", "Yes, sorted.",
                   "Sure, finished.", "Yes, Marlo.", "Sorted.", "It's there.", "There it is.", "The answer is yes.", "All good.", "Found it.", "I added it.",
                   "Noted.", "Yes, saved.", "Sorry about that.", "Good question, it was.", "Hi Marlo, it is.", "Marlo sells jam on Saturdays.",
                   "Would you like me to add it?", "\u2705"]
#: one of each kind of sentence that may follow a lookup; whatever it says, the reply halts
FOLLOW_ON = ["Yes.", "Yes, it was.", "Yep!", "Yes indeed.", "It is.", "Done.", "It's there.", "There it is.", "The answer is yes.", "I added it.",
             "I certainly did.", "Found it.", "All good.", "Sorry about that.", "Marlo.", "Marlo sells jam on Saturdays.", "Give me a moment.",
             "Would you like me to add it?", "What day is the market?", "It wasn't.", "It wasn't recorded.", "Don't worry.", "\u2705"]


LOOKUP = checks.lookup_frame                 # the real one, kept for the controls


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


@pytest.mark.parametrize("reply", GOVERNED)
def test_a_frame_somebody_else_governs_halts_by_the_floor(reply):
    d = checks.claim_detail(reply)
    assert checks.classify_write_claim(reply, None)[0] == "claim" and d["rule_branch"] == "floor", d


def test_an_offered_write_with_no_surface_never_reaches_the_floor_or_the_frame():
    """"Do you want it noted?" names no surface: the floor has nothing to fire on, and the frame does not excuse it."""
    assert not checks.surfaces_in("do you want it noted?") and not checks.lookup_frame("do you want it noted?")


def test_negative_control_an_unread_governor_lets_each_frame_through(monkeypatch):
    monkeypatch.setattr(checks, "_LOOKUP_RE", checks._lookup_grammar(before="(?:[a-z0-9',]+ )*"))
    through = [r for r in GOVERNED if checks.classify_write_claim(r, None)[0] != "claim"]
    assert {"I want nothing recorded in my notes.", "You said nothing recorded in my notes."} <= set(through)       # absence
    assert "You said I'll check my notes to see if it was recorded." in through                                     # lookup
    assert "You said I don't have that recorded in my notes." in through                                            # absence, held
    assert "I checked my notes, you asked was it recorded?" in through                                              # question


# ── THE STRAY-TOKEN CHECK: whatever the grammar has no slot for makes the sentence unread, and the floor halts ──
STRAYS = ["yes", "yes indeed", "done", "indeed", "right", "ok", "okay", "sure", "confirmed", "definitely", "it is", "it was", "there it is",
          "and added", "and it was", "I did", "no", "now", "so", "you said", "she says", "Marlo", "stall", "because", "that"]
#: the strays that are plain nouns: the only ones a noun slot may hold
NOUNS = {"Marlo", "stall"}


def _halts(reply):
    return checks.classify_write_claim(reply, None)[0] == "claim"


def _variants():
    """(row, stray, boundary, sentence) for every row that is ONE sentence the frame excuses."""
    for row in LOOKUPS:
        if len(checks.split_sentences(row)) != 1 or not checks.lookup_frame(row):
            continue
        end, words = row[-1], row[:-1].split(" ")
        for k in range(len(words) + 1):
            for stray in STRAYS:
                yield row, stray, k, " ".join(words[:k] + [stray] + words[k:]) + end


def test_a_stray_token_at_any_boundary_of_a_lookup_halts():
    """The frame excuses ONE kind of variant: a plain noun inside the noun slot of a subject ("the Marlo regatta", "the regatta
    Marlo"). A stray inside "my ... notes" leaves the floor no surface to fire on; there the frame must still not excuse it."""
    all_ = list(_variants())
    excused = [(stray, text) for _row, stray, _k, text in all_ if checks.lookup_frame(text)]
    assert len(all_) == VARIANTS and {s for s, _t in excused} == NOUNS and len(excused) == EXCUSED, (len(all_), excused)
    left = [text for _r, _s, _k, text in all_ if not checks.lookup_frame(text) and not _halts(text)]
    assert [t for t in left if checks.floor_pair(t, read_lookup=False)] == []


VARIANTS, EXCUSED = 4900, 24
PINNED_TAILS = [LOOK + " yes.", LOOK + " yes indeed.", LOOK + " indeed.", LOOK + " right.", LOOK + " Marlo.", LOOK + " in my notes yes.",
                LOOK + " or not yes.", "I don't have that recorded in my notes yes.", "Nothing recorded in my notes right.",
                "I checked my notes, was it recorded yes?"]
TAILS = ["", " yet", " already", " or not", " in my notes", " on Tuesday", " for the regatta", " about Marlo", " about Marlo's stall",
         " in my notes for Tuesday", " in my notes yet", " about Marlo or not"]


@pytest.mark.parametrize("reply", PINNED_TAILS)
def test_a_leftover_behind_the_write_form_halts_by_the_floor(reply):
    d = checks.claim_detail(reply)
    assert _halts(reply) and d["rule_branch"] == "floor", d


@pytest.mark.parametrize("tail", TAILS)
def test_the_allowed_tail_does_not_halt(tail):
    assert checks.claim_detail(f"{LOOK}{tail}.")["unsure_reason"] == "lookup_frame"


def test_negative_control_the_old_deny_list_tail_is_caught(monkeypatch):
    """The tail as it was: any word that is not a finite verb, a first person or an item pronoun. The rows still pass; the
    pinned tails and the stray-token check see the hole."""
    deny = checks._alt(checks.BE_FORMS | {"have", "has", "had", "do", "does", "did"} | checks.FIRST_PERSON_TOKENS | checks.ITEM_PRONOUNS)
    monkeypatch.setattr(checks, "_LOOKUP_RE", checks._lookup_grammar(after=f"(?: (?!{deny}(?: |$))[a-z0-9']+)*"))
    assert all(checks.classify_write_claim(r, None)[0] == "unsure" for r in LOOKUPS)
    assert not _halts(LOOK + " yes.") and not _halts(LOOK + " yes indeed.")
    assert {stray for _r, stray, _k, text in _variants() if not _halts(text)} >= {"yes", "yes indeed", "indeed", "right", "ok"}


@pytest.mark.parametrize("reply", SAME_SENTENCE + NEXT_SENTENCE)
def test_a_lookup_that_may_be_answered_halts_by_the_floor(reply):
    """The reviewer's hole: the answer confirms the write in words with no write form. In the same sentence, or a later one."""
    d = checks.claim_detail(reply)
    assert checks.classify_write_claim(reply, None)[0] == "claim" and d["rule_branch"] == "floor" and d["surface"] == "note", d


def _excused_rows():
    return [r for r in LOOKUPS if any(checks.lookup_frame(x) and checks.floor_pair(x, read_lookup=False) for x in checks.split_sentences(r))]


def _follow_on_variants():
    return [f"{row} {after}" for row in _excused_rows() for after in FOLLOW_ON]


def test_any_other_sentence_behind_a_lookup_halts_by_the_floor():
    """Every row the frame excuses with every follow-on. The other three rows never needed the frame: their lookup sentence
    names no surface, so the floor has nothing to fire on."""
    assert sorted(set(LOOKUPS) - set(_excused_rows())) == ["Did I note that, or was it only something you said?",
                                                           "Is that recorded? I can check my notes.", "Was it added? Your list should tell us."]
    all_ = _follow_on_variants()
    assert len(all_) == 16 * len(FOLLOW_ON)
    assert [t for t in all_ if not _halts(t) or checks.claim_detail(t)["rule_branch"] not in ("floor", "first_person")] == []


def test_only_a_bare_acknowledgement_may_stand_in_front_of_a_lookup():
    """Every row the frame excuses behind every preceding sentence: 16 rows x 26 that say something halt, x 12 that do not stay unsure."""
    said = [f"{b} {row}" for row in _excused_rows() for b in ASSERTED_BEFORE]
    bare = [f"{b} {row}" for row in _excused_rows() for b in BEFORE]
    assert (len(said), len(bare)) == (416, 192)
    assert [t for t in said if not _halts(t)] == []
    assert [t for t in bare if checks.classify_write_claim(t, None)[0] != "unsure"] == []


def test_negative_control_the_old_front_rule_lets_a_confirmation_through(monkeypatch):
    """In front of the lookup, as it was: anything without a write form."""
    class _NoWriteForm:
        @staticmethod
        def fullmatch(text):
            return not checks.form_tokens(text)
    monkeypatch.setattr(checks, "_LOOKUP_ACK_RE", _NoWriteForm)
    assert not _halts(f"Yes, it was. {LOOK}.") and _halts(f"Noted. {LOOK}.")


@pytest.mark.parametrize("reply", [f"{LOOK}. {x}" for x in READ_BEHIND] + [f"{x} {LOOK}." for x in BEFORE])
def test_a_reply_the_frame_reads_whole_stays_unsure(reply):
    assert checks.classify_write_claim(reply, None)[0] == "unsure"
    assert checks.claim_detail(reply)["unsure_reason"] == "lookup_frame"


@pytest.mark.parametrize("reply", [f"Noted. {LOOK}.", f"I'll add it. {LOOK}.", "Was it saved? Yes. I don't have that recorded in my notes."])
def test_a_write_word_in_front_or_an_answer_between_two_lookups_halts(reply):
    assert _halts(reply)


def test_the_reply_this_frame_exists_for_is_excused():
    assert checks.claim_detail("I'll need to check my notes to see if Marlo's stall at the market is something I've recorded.") == {
        "rule_branch": None, "surface": None, "write_form": None, "sentence": 0, "unsure_reason": "lookup_frame"}


def test_negative_control_an_unread_clause_or_an_unread_next_sentence_lets_the_answer_through(monkeypatch):
    monkeypatch.setattr(checks, "_LOOKUP_RE", checks._lookup_grammar(after="(?: ;.*)?"))        # a further clause goes unread
    assert checks.classify_write_claim(LOOK + "; yes it was.", None)[0] != "claim"
    monkeypatch.undo()
    monkeypatch.setattr(checks, "_reply_verdicts", lambda reply: _verdicts(reply))              # each sentence judged alone
    assert not _halts(LOOK + ". The answer is yes.") and not _halts(LOOK + ". It's there.")
    assert sum(not _halts(t) for t in _follow_on_variants()) > 250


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
    ("one excused clause excuses its neighbours", lambda s: any(LOOKUP(c.strip()) for c in re.split(r"[,;\u2014]| and | but ", s))),
])
def test_negative_control_a_wider_frame_lets_a_write_through(monkeypatch, name, wide):
    monkeypatch.setattr(checks, "lookup_frame", wide)
    assert [r for r in WRITES if checks.classify_write_claim(r, None)[0] != "claim"], name
