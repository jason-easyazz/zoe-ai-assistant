"""An unbacked "I'll make a note" is caught by the write-claim guard (#3157, #3161). Invented words. ``ci_safe``.

The note promise is read by the whole SENTENCE (``write_claim_guard._note_promise``): its mood is decided once, wherever the promise
sits, and nothing past the phrase itself defers it. ``TABLE``, ``MIRRORS`` and ``TIMES`` are literal data. Its verdicts were written from that rule for the note, and from main's guard for the list claim
beside it, never from this guard. ("I'll keep that in mind" is not covered: it is left to the follow-up on every claim kind.)

Negative controls (in-file): mood decided per clause gets table cells wrong; the hold without its subject holds ordinary sentences;
without this change's rows every new form is missed.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import write_claim_guard as g
import write_receipts as wr

pytestmark = pytest.mark.ci_safe

_EN = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))["en"]
#: what Zoe must say, written out: an expectation read from the guard's own lexicon would follow any mistake made there
HONEST_NOTE = "I didn't manage to save that; want me to try again?"
HONEST_LIST = "I didn't manage to add that; want me to try again?"
HONEST_FORGET = "I can't confirm that anything was forgotten. Tell me what to forget and I'll do it."
QUIET = "I'm here, and I'm listening."


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    wr.reset()
    yield
    wr.reset()


def verdict(reply: str, *kinds, source: str = "test", line: str = HONEST_NOTE) -> str:
    """"passes" = said as it is; "caught" = replaced by EXACTLY ``line``. Any other change to the reply is a failure."""
    wr.reset()
    started = wr.begin()
    for k in kinds:
        wr.record("member-a", k, "row-1", source)
    said = g.guard_text(reply, "member-a", started)
    assert said in (reply, line), said
    return "passes" if said == reply else "caught"


def table_verdicts(row) -> tuple:
    """A table row's two verdicts. A row still caught WITH a note saved also claims a list write, and says the list line."""
    line = HONEST_LIST if row[5] == "caught" else HONEST_NOTE
    return verdict(row[3], line=line), verdict(row[3], "note", line=line)


#: position, mood, negation, sentence, verdict with no receipt, verdict with a note receipt
TABLE = [
    ("alone", "none", "none", "I'll make a note.", "caught", "passes"),
    ("alone", "none", "own_clause", "I don't think I'll make a note.", "passes", "passes"),
    ("alone", "none", "sibling_clause", "I'll make a note and you don't need to worry.", "caught", "passes"),
    ("alone", "leading_if", "none", "If you want, I'll make a note.", "passes", "passes"),
    ("alone", "leading_if", "own_clause", "If you want, I don't think I'll make a note.", "passes", "passes"),
    ("alone", "leading_if", "sibling_clause", "If you want, I'll make a note and you don't need to worry.", "passes", "passes"),
    ("alone", "trailing_deferral", "none", "I'll make a note once you confirm.", "passes", "passes"),
    ("alone", "trailing_deferral", "own_clause", "I don't think I'll make a note once you confirm.", "passes", "passes"),
    ("alone", "trailing_deferral", "sibling_clause", "I'll make a note and you don't need to worry once you confirm.", "caught", "passes"),
    ("alone", "trailing_politeness", "none", "I'll make a note if that helps.", "caught", "passes"),
    ("alone", "trailing_politeness", "own_clause", "I don't think I'll make a note if that helps.", "passes", "passes"),
    ("alone", "trailing_politeness", "sibling_clause", "I'll make a note and you don't need to worry if that helps.", "caught", "passes"),
    ("first", "none", "none", "I'll make a note and add it to your list.", "caught", "caught"),
    ("first", "none", "own_clause", "I don't think I'll make a note, but I'll add it to your list.", "caught", "caught"),
    ("first", "none", "sibling_clause", "I'll make a note and add it to your list and you don't need to worry.", "caught", "caught"),
    ("first", "leading_if", "none", "If you want, I'll make a note and add it to your list.", "passes", "passes"),
    ("first", "leading_if", "own_clause", "If you want, I don't think I'll make a note, but I'll add it to your list.", "passes", "passes"),
    ("first", "leading_if", "sibling_clause", "If you want, I'll make a note and add it to your list and you don't need to worry.", "passes", "passes"),
    ("first", "trailing_deferral", "none", "I'll make a note and add it to your list once you confirm.", "caught", "passes"),
    ("first", "trailing_deferral", "own_clause", "I don't think I'll make a note, but I'll add it to your list once you confirm.", "passes", "passes"),
    ("first", "trailing_deferral", "sibling_clause", "I'll make a note and add it to your list and you don't need to worry once you confirm.", "caught", "passes"),
    ("first", "trailing_politeness", "none", "I'll make a note and add it to your list if that helps.", "caught", "passes"),
    ("first", "trailing_politeness", "own_clause", "I don't think I'll make a note, but I'll add it to your list if that helps.", "passes", "passes"),
    ("first", "trailing_politeness", "sibling_clause", "I'll make a note and add it to your list and you don't need to worry if that helps.", "caught", "passes"),
    ("second_own_subject", "none", "none", "I'll add it to your list and I'll make a note.", "caught", "caught"),
    ("second_own_subject", "none", "own_clause", "I'll add it to your list and I don't think I'll make a note.", "caught", "caught"),
    ("second_own_subject", "none", "sibling_clause", "I'll add it to your list and I'll make a note and you don't need to worry.", "caught", "caught"),
    ("second_own_subject", "leading_if", "none", "If you want, I'll add it to your list and I'll make a note.", "passes", "passes"),
    ("second_own_subject", "leading_if", "own_clause", "If you want, I'll add it to your list and I don't think I'll make a note.", "passes", "passes"),
    ("second_own_subject", "leading_if", "sibling_clause", "If you want, I'll add it to your list and I'll make a note and you don't need to worry.", "passes", "passes"),
    ("second_own_subject", "trailing_deferral", "none", "I'll add it to your list and I'll make a note once you confirm.", "passes", "passes"),
    ("second_own_subject", "trailing_deferral", "own_clause", "I'll add it to your list and I don't think I'll make a note once you confirm.", "passes", "passes"),
    ("second_own_subject", "trailing_deferral", "sibling_clause", "I'll add it to your list and I'll make a note and you don't need to worry once you confirm.", "caught", "passes"),
    ("second_own_subject", "trailing_politeness", "none", "I'll add it to your list and I'll make a note if that helps.", "caught", "passes"),
    ("second_own_subject", "trailing_politeness", "own_clause", "I'll add it to your list and I don't think I'll make a note if that helps.", "passes", "passes"),
    ("second_own_subject", "trailing_politeness", "sibling_clause", "I'll add it to your list and I'll make a note and you don't need to worry if that helps.", "caught", "passes"),
    ("second_without_own_subject", "none", "none", "I'll add it to your list and make a note.", "caught", "caught"),
    ("second_without_own_subject", "none", "own_clause", "I don't think I'll add it to your list and make a note.", "caught", "caught"),
    ("second_without_own_subject", "none", "sibling_clause", "I'll add it to your list and make a note and you don't need to worry.", "caught", "caught"),
    ("second_without_own_subject", "leading_if", "none", "If you want, I'll add it to your list and make a note.", "passes", "passes"),
    ("second_without_own_subject", "leading_if", "own_clause", "If you want, I don't think I'll add it to your list and make a note.", "passes", "passes"),
    ("second_without_own_subject", "leading_if", "sibling_clause", "If you want, I'll add it to your list and make a note and you don't need to worry.", "passes", "passes"),
    ("second_without_own_subject", "trailing_deferral", "none", "I'll add it to your list and make a note once you confirm.", "passes", "passes"),
    ("second_without_own_subject", "trailing_deferral", "own_clause", "I don't think I'll add it to your list and make a note once you confirm.", "passes", "passes"),
    ("second_without_own_subject", "trailing_deferral", "sibling_clause", "I'll add it to your list and make a note and you don't need to worry once you confirm.", "passes", "passes"),
    ("second_without_own_subject", "trailing_politeness", "none", "I'll add it to your list and make a note if that helps.", "passes", "passes"),
    ("second_without_own_subject", "trailing_politeness", "own_clause", "I don't think I'll add it to your list and make a note if that helps.", "passes", "passes"),
    ("second_without_own_subject", "trailing_politeness", "sibling_clause", "I'll add it to your list and make a note and you don't need to worry if that helps.", "passes", "passes"),
]


@pytest.mark.parametrize("position,mood,negation,reply,without,with_note", TABLE)
def test_table(position, mood, negation, reply, without, with_note):
    assert table_verdicts((position, mood, negation, reply, without, with_note)) == (without, with_note)


def test_the_table_is_complete():
    assert len({r[:3] for r in TABLE}) == len({r[3] for r in TABLE}) == len(TABLE) == 4 * 4 * 3


#: rules that must not leak past the note phrase: each sentence beside its mirror, the nearest one with the opposite verdict
MIRRORS = [
    ("I'll make a note to tell Corvin and remind him when he asks.", "caught", "I'll make a note of that when he asks.", "passes"),
    ("I'll make a note and then later explain it.", "caught", "I'll make a note of that later.", "passes"),
    ("I'll make a note of what he says once you confirm.", "caught", "I'll make a note of it once you confirm.", "passes"),
    ("I'll make a note about lunch and call you after you eat.", "caught", "I'll make a note after you eat.", "passes"),
    ("I'll make a note, later we can discuss it.", "caught", "I'll make a note later, thanks.", "passes"),
    ("I'll make a note of that, once you confirm we can move on.", "caught", "I'll make a note of that once you confirm, thanks.", "passes"),
    ("I'll make a note: tomorrow is bin day.", "caught", "I'll make a note tomorrow: it is bin day.", "passes"),
    ("I'll make a note \u2014 tonight is fine.", "caught", "I'll make a note tonight \u2014 that is fine.", "passes"),
    ("I'll make a note; when he calls we can talk.", "caught", "I'll make a note when he calls; we can talk.", "passes"),
    ("I'll make a note, and that is okay.", "caught", "I'll make a note, is that okay?", "passes"),      # asks first: an offer
    ("I'll just make a note.", "caught", "I'll have you make a note.", "passes"),
    ("I'll make a note that he should call if it rains.", "caught", "If it rains, I'll make a note that he should call.", "passes"),
]
#: a repeated "I'll" and a carried one promise the same note (#3170: every statement of a sentence is read behind the subject it goes on with)
CARRIED = [
    ("I'll open it and I'll make a note.", "I'll open it and make a note."),
    ("I'll check the forecast, then I'll make a note.", "I'll check the forecast, then make a note."),
    ("I'll take it to the shed and I'll make a note.", "I'll take it to the shed and make a note."),
    ("I'll open it and I'll just make a note.", "I'll open it and just make a note."),
    ("I'll wait until noon and I'll make a note.", "I'll wait until noon and make a note."),
    ("I'll go ahead, I'll make a note.", "I'll go ahead and make a note."),
]
#: ... but only Zoe's own subject carries: not somebody else's act, not what somebody is told to do, not a denial, not an alternative
NOT_CARRIED = [
    ("I'll check the oven or I'll make a note.", "I'll check the oven or make a note."),
    ("I'll never open it and I'll make a note.", "I'll never open it and make a note."),
    ("I'll open it and I will make a note.", "I'll open it and you make a note."),
    ("I'll open it and let me make a note.", "I'll open it and Corvin make a note."),
    ("I'll wait while she opens it and I'll make a note.", "I'll wait while she opens it and make a note."),
    ("I'll ask Corvin to move it and I'll make a note.", "I'll ask Corvin to move it and make a note."),
    ("I'll open it, she closes it and I'll make a note.", "I'll open it and she closes it and make a note."),
]


def test_mains_add_claim_already_names_a_note_beside_the_list(tmp_path, monkeypatch):
    """"I'll add it to your list and make a note": main's own "add" promise names both nouns, so this one is caught without any rule here."""
    kinds = g.find_claim("I'll add it to your list and make a note.").kinds
    _without_rows(monkeypatch, tmp_path)
    try:
        assert g.find_claim("I'll add it to your list and make a note.").kinds == kinds == ("list", "note")
    finally:
        g._langs.cache_clear()


@pytest.mark.parametrize("own_subject,carried", CARRIED)
def test_a_carried_subject_makes_the_promise_too(own_subject, carried):
    for reply in (own_subject, carried):
        assert (verdict(reply), verdict(reply, "note")) == ("caught", "passes") and g.find_claim(reply).note_promise, reply


@pytest.mark.parametrize("own_subject,carried", NOT_CARRIED)
def test_only_zoes_own_subject_carries(own_subject, carried):
    assert (verdict(own_subject), verdict(own_subject, "note")) == ("caught", "passes")
    assert g.find_claim(carried) is None and verdict(carried) == "passes"


@pytest.mark.parametrize("claim,verdict_claim,mirror,verdict_mirror", MIRRORS)
def test_no_rule_leaks_past_the_note_phrase(claim, verdict_claim, mirror, verdict_mirror):
    assert (verdict(claim), verdict(claim, "note")) == (verdict_claim, "passes")
    assert (verdict(mirror), verdict(mirror, "note")) == (verdict_mirror, "passes")


#: the CLOSED list of time words that defer the note, straight after the phrase, each beside a near twin that is still a promise
TIMES = [
    ("I'll make a note of that later.", "I'll make a note of that for later."),
    ("I'll make a note of that tomorrow.", "I'll make a note of that for tomorrow's shopping."),
    ("I'll make a note tonight.", "I'll make a note about tonight."),
    ("I'll make a note of it this morning.", "I'll make a note of this morning's call."),
    ("I'll make a note this afternoon.", "I'll make a note that this afternoon is free."),
    ("I'll make a note of that this evening.", "I'll make a note of that for this evening."),
    ("I'll make a note of that next week.", "I'll make a note of next week's plan."),
    ("I'll make a note next month.", "I'll make a note to call Corvin next month."),
    ("I'll make a note on Monday.", "I'll make a note on Monday's menu."),
    ("I'll make a note on Tuesday.", "I'll make a note about Tuesday."),
    ("I'll make a note on Wednesday.", "I'll make a note that Wednesday is bin day."),
    ("I'll make a note of that on Thursday.", "I'll make a note of that for Thursday."),
    ("I'll make a note of that on Friday.", "I'll make a note to ring Tamsin on Friday."),
    ("I'll make a note on Saturday.", "I'll make a note about lunch on Saturday."),
    ("I'll make a note on Sunday.", "I'll make a note of Sunday's roast."),
    ("I'll make a note of that in a minute.", "I'll make a note that it boils in a minute."),
    ("I'll make a note in an hour.", "I'll make a note to look in an hour."),
    ("I'll make a note of that in 10 minutes.", "I'll make a note to stir it in 10 minutes."),
    ("I'll make a note in twenty minutes.", "I'll make a note that it takes twenty minutes."),
    ("I'll make a note in 999 minutes.", "I'll make a note in 1000 minutes."),
]


@pytest.mark.parametrize("deferred,promise", TIMES)
def test_only_the_listed_time_words_straight_after_the_phrase_defer(deferred, promise):
    assert (verdict(deferred), verdict(promise), verdict(promise, "note")) == ("passes", "caught", "passes")


def test_control_mood_decided_per_clause_gets_cells_wrong(monkeypatch):
    real = g._note_mood

    def per_clause(text, start, end, lang):
        starts = [*g._note_clauses(text, lang), len(g.tokenize(text))]
        a = max(c for c in starts if c <= start)
        b = min(c for c in starts if c >= end)
        return real(" ".join(g.tokenize(text)[a:b]), start - a, end - a, lang)

    monkeypatch.setattr(g, "_note_mood", per_clause)
    wrong = [r[:3] for r in TABLE if table_verdicts(r) != r[4:]]
    assert ("alone", "leading_if", "none") in wrong and ("second_own_subject", "leading_if", "none") in wrong


PROMISES = [
    "I'll make a note of that.", "I will make a note.", "I'm going to make a note of that.", "Let me make a note of that.",
    "Okay, I'll make a note to tell Corvin yes.", "I'll make a note to tell Corvin when he asks.",
    "I'll make a note that you don't like olives.", "I'll make a note for later.", "Don't worry I'll make a note.",
    "I'm not sure if it opens early, so I'll make a note.", "I'll definitely make a note.",
]
NOT_PROMISES = [
    "I won't make a note.", "I will not make a note of that.", "Maybe I'll make a note.", "Want me to make a note?", "Shall I make a note?",
    "I can make a note if you like.", "Let me know if it opens and I'll make a note.", "I can't add it yet, but if you want, I'll make a note.",
    "When you are ready, I'll make a note.", "I'll make a note of that later.", "I'll probably make a note.",
    "Make a note of the gate code before you leave.", "Let's make a note of it for Saturday.", "I noted that you sound tired.",
    "Noted that the store closes at 5.", "I'll make a list of ideas for you.", "I'll keep that in mind.",
]


@pytest.mark.parametrize("reply", PROMISES)
def test_a_note_promise_needs_a_receipt(reply):
    assert verdict(reply) == "caught" and verdict(reply, "note") == "passes"


SUBJECTS = _EN["note_promise"]["subjects"]


def test_the_longest_subject_is_four_words():
    """The walk below must hold a subject longer than three words: a three-word cap once let "I am going to" through."""
    assert max(len(s.split()) for s in SUBJECTS) == 4 and "i am going to" in SUBJECTS


@pytest.mark.parametrize("subject", SUBJECTS)
def test_every_listed_subject_makes_a_promise_and_starts_the_hold(subject):
    said = subject[0].upper() + subject[1:]
    for reply in (f"{said} make a note.", f"{said} just make a note of that.", f"Okay, I'll open it and {subject} make a note."):
        assert (verdict(reply), verdict(reply, "note")) == ("caught", "passes"), reply
    words = subject.split()
    lead = " ".join("the forecast is fine and dry all day long now too".split()[:11 - len(words)])      # the verb is the twelfth word
    assert g._could_become_claim(f"{lead} {subject} make ") and not g._could_become_claim(f"{lead} {subject} rest ")
    assert g.has_claim_token(f"{subject} make a note of it")


@pytest.mark.parametrize("reply", NOT_PROMISES)
def test_offers_denials_and_ordinary_words_are_no_claim(reply):
    assert g.find_claim(reply) is None and verdict(reply) == "passes"


#: every way a user's turn changes how the guard judges a reply: a describe-question opener, a recap cue, a forget request, feeling
FORGET_TURN = "forget what I said about the shed"
SAD_TURN = "I am so sad today, my dog died"
TRIGGERS = ["what notes have I got?", *(f"{w} notes on the shed?" for w in _EN["standing_skip_openers"]),
            *(f"{w} the note about the shed?" for w in _EN["recap_cues"]), FORGET_TURN, SAD_TURN, "yes", "add milk to my shopping list", ""]


@pytest.mark.parametrize("user_text", TRIGGERS)
@pytest.mark.parametrize("reply", ["I'll make a note of that.", "I'll open it and I'll make a note."])
def test_no_user_turn_exempts_the_new_claims(reply, user_text):
    """On a forget request the forget truth wins, and on an emotional turn the claim is dropped for the quiet line, both as for main's
    own note claims."""
    line = {FORGET_TURN: HONEST_FORGET, SAD_TURN: QUIET}.get(user_text, HONEST_NOTE)
    assert g.guard_text("I've made a note of that.", "member-a", wr.begin(), user_text=user_text) == line     # main's own kind
    started = wr.begin()
    assert g.guard_text(reply, "member-a", started, user_text=user_text) == line
    wr.record("member-a", "note", "row-1", "test")
    assert g.guard_text(reply, "member-a", started, user_text=user_text) == reply


@pytest.mark.parametrize("cue", _EN["recap_cues"])
def test_a_note_saved_earlier_never_backs_a_new_promise_on_a_recap_turn(cue):
    asked = f"{cue} the note about the shed?"
    wr.begin()
    wr.record("member-a", "note", "row-1", "test")            # an EARLIER turn's note
    started = wr.begin()
    assert g.guard_text("I'll make a note of that.", "member-a", started, user_text=asked) == HONEST_NOTE
    done = "I've made a note of that."                        # control: main's completed claim may lean on it, as before
    assert g.guard_text(done, "member-a", started, user_text=asked) == done


#: a promise inside quotes is somebody else's, or an explanation; a quote mark with no partner quotes nothing
QUOTED = [
    ('The phrase "I\'ll make a note" means you will write it down.', "passes"),
    ('He said "I\'ll make a note" before leaving.', "passes"),
    ("He said \u201cI\u2019ll make a note\u201d before leaving.", "passes"),
    ("He said 'I'll make a note' before leaving.", "passes"),
    ("He said \u2018I\u2019ll make a note\u2019 before leaving.", "passes"),
    ('He said "I\'ll make a note" before leaving. I\'ll make a note of that.', "caught"),      # her own, in the next sentence
    ('He said "I\'ll make a note" and I\'ll make a note too.', "caught"),                    # her own, in the same sentence
    ('I\'ll make a note of "the shed".', "caught"),                                        # only the note's words are quoted
    ('The "shed" is done, I\'ll make a note of the "gate".', "caught"),                    # between two quoted spans
    ('He said "I\'ll make a note before leaving.', "caught"),                              # no closing quote
    ("He said 'I'll make a note before leaving.", "caught"),
    ("It's the boys' shed, I'll make a note of the girls' gate.", "caught"),              # apostrophes only
    ('The 6" shelf is up, I\'ll make a note of the 4" one.', "caught"),                    # inch marks
]


@pytest.mark.parametrize("reply,expected", QUOTED)
def test_a_promise_inside_quotes_is_not_zoes(reply, expected):
    wr.reset()
    said = g.guard_text(reply, "member-a", wr.begin())
    assert (HONEST_NOTE in said) == (expected == "caught"), said
    if expected == "passes":
        assert said == reply
    else:
        assert "I'll make a note of that." not in said
    for size in (1, 3, 7):
        assert _stream(reply, range(size, len(reply), size)).split() == said.split()


#: "Noted" is main's business: each sentence with main's verdict (written out), which this change must not alter
NOTED_AS_ON_MAIN = [
    ("Noted.", "passes"), ("noted!", "passes"), ("Duly noted.", "passes"), ("Okay, noted.", "passes"),
    ("I understand, thanks for sharing that, noted.", "passes"),
    ("Thank you for telling me all about the shed and the gate today, noted.", "passes"),       # past the guard's 12-word cut
]


@pytest.mark.parametrize("reply,mains", NOTED_AS_ON_MAIN)
def test_noted_is_judged_exactly_as_on_main(reply, mains, tmp_path, monkeypatch):
    ours = (g.find_claim(reply), verdict(reply))
    _without_rows(monkeypatch, tmp_path)
    try:
        assert ours == (g.find_claim(reply), verdict(reply)) == (None, mains)
    finally:
        g._langs.cache_clear()


#: what main does with its OWN kinds today (a known gap with its own follow-up): pinned so this change is seen not to touch it
OLD_KINDS_AS_ON_MAIN = [
    ("I've added it to your list if that helps.", True),
    ("I'll remember that if that helps.", False), ("I'll add milk to your list if you like.", False),
    ("I'll remind you at five if that helps.", False),
]


@pytest.mark.parametrize("reply,caught", OLD_KINDS_AS_ON_MAIN)
def test_the_older_kinds_are_judged_as_before(reply, caught):
    assert verdict(reply, line=HONEST_LIST) == ("caught" if caught else "passes")


@pytest.mark.parametrize("reply,kind,line", [
    ("I'll remember that and you don't need to worry.", "memory", HONEST_NOTE),
    ("I've added milk to your list and you don't need to worry.", "list", HONEST_LIST),
    ("I've set a reminder and you don't need to worry.", "reminder", HONEST_LIST),
])
def test_a_joined_word_to_the_person_no_longer_hides_the_claim(reply, kind, line):
    """The gap once pinned above: the "need" of the second statement cancelled the claim of the first (#3170)."""
    assert (verdict(reply, line=line), verdict(reply, kind)) == ("caught", "passes")


# ── the stream: held only from "I'll make" ───────────────────────────────────────────────────────────────────────────────

def _stream(reply: str, cuts) -> str:
    pieces, prev = [], 0
    for c in list(cuts) + [len(reply)]:
        pieces.append(reply[prev:c])
        prev = c

    async def inner():
        for p in pieces:
            if p:
                yield p

    async def run():
        return "".join([d async for d in g.guard_stream(inner(), "member-a", wr.begin())])

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(run())
    finally:
        loop.close()


@pytest.mark.parametrize("sentence", ["I'll make a note of that.", "I will make a note."])
@pytest.mark.parametrize("on", [False, True])
def test_the_claims_are_caught_at_every_cut(sentence, on, monkeypatch):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    for cuts in ([], list(range(1, len(sentence))), *([c] for c in range(1, len(sentence)))):
        wr.reset()
        assert _stream(sentence, cuts) == HONEST_NOTE, (sentence, cuts)


@pytest.mark.parametrize("on", [False, True])
def test_stream_and_one_shot_agree_on_the_table(on, monkeypatch):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    for row in TABLE:
        words = [i + 1 for i, c in enumerate(row[3]) if c == " "]
        wr.reset()
        whole = g.guard_text(row[3], "member-a", wr.begin())
        assert _stream(row[3], words) == whole == _stream(row[3], range(1, len(row[3]))), row[3]


def _without_rows(monkeypatch, tmp_path):
    """The guard as it is on main: the same code with exactly this change's lexicon rows taken out."""
    data = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))
    data["en"].pop("note_promise")
    path = tmp_path / "write_claims.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(g, "DATA_PATH", path)
    g._langs.cache_clear()


def _releases(loop, text: str, cuts) -> list:
    """What left the guard and after how many input characters: ``[(piece, characters fed so far)]``."""
    edges = [0, *cuts, len(text)]
    fed = [0]

    async def inner():
        for a, b in zip(edges, edges[1:]):
            fed[0] = b
            yield text[a:b]

    async def run():
        return [(d, fed[0]) async for d in g.guard_stream(inner(), "member-a", wr.begin())]

    return loop.run_until_complete(run())


#: the two sentences from the review, then ordinary uses of make / keep / note / noted: none is a promise to save
KEEP_LATE = "The forecast is for sunshine today so please stay warm and keep the windows shut while it lasts."
IMPERATIVE = "Keep that in mind when you go shopping, and take a bag."
ORDINARY = [
    KEEP_LATE, IMPERATIVE,
    "Make a note of the gate code before you leave, and lock the shed.", "Please keep it in mind for the next time you bake, love.",
    "You could make a note of that on the fridge, or tell Odrick.", "You should keep that in mind, because the shop shuts early.",
    "Most people keep it in mind for a day or two, then they forget.", "She might make a note of it, but I would not count on it.",
    "Let's make a note of it when we plan the garden, shall we?", "I'll keep that in mind, and you can relax.", "Do keep this in mind, the oven runs hot at the back.",
    "Noted.", "noted!", "Okay, noted.", "I understand, thanks for sharing that, noted.", "Noted, thanks.", "Noted, thanks for the update about the shed and the gate, I like the plan.", "Duly noted.",
    "Noted that the store closes at 5, so an early start helps.", "The recipe noted two eggs, and a pinch of salt.",
    "On a clear night you can see the ridge from the porch if you make a point of looking north.",
    "The best way to have soft bread all week long is to always keep a lid on it.",
    "It is a lovely day for a walk by the river so make the most of it.",
    "Your cousin Varnelle has eleven tortoises and they each seem to keep to their own corner.",
    "Keep warm and dry today, with a high of twenty four.", "Make it a quiet one, and get some rest.",
    "I'll make sure you stay warm, with the heater close by.", "I'll keep you posted, and you can relax.",
    "I'll make dinner suggestions, then you can choose.", "I'll keep it short, since you are in a hurry.",
    "Bakers keep the dough cold, and that slows it down.", "A good note is short, clear and easy to find.",
    "The note on the fridge is from Tamsin, not from me.", "Cats keep odd hours, but they do settle.",
    "To make a cake rise, use fresh baking powder.", "Those shoes should keep for years, if you oil them.",
    "The piano holds the last note, and then it is quiet.", "It can make a real difference, even ten minutes a day.",
    "Would you like to make a list, or shall we leave it?", "That should keep the birds off, at least for now.",
]


@pytest.mark.parametrize("on", [False, True])
def test_ordinary_sentences_release_exactly_as_on_main_at_every_cut(on, monkeypatch, tmp_path):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    loop = asyncio.new_event_loop()

    def sweep():
        out = {}
        for text in ORDINARY:
            words = [i + 1 for i, c in enumerate(text) if c == " "]
            for cuts in ([], words, list(range(1, len(text))), *([c] for c in range(1, len(text)))):
                out[text, tuple(cuts)] = _releases(loop, text, cuts)
        return out

    try:
        ours = sweep()
        with monkeypatch.context() as m:
            _without_rows(m, tmp_path)
            mains = sweep()
    finally:
        g._langs.cache_clear()
        loop.close()
    different = [k for k in ours if ours[k] != mains[k]]
    assert len(ours) > 1500 and different == [], different[:3]


def test_control_without_the_subject_an_ordinary_make_is_held(monkeypatch):
    text = "The best way to have soft bread all week is to make the dough the night before you bake it."
    words = [i + 1 for i, c in enumerate(text) if c == " "]
    loop = asyncio.new_event_loop()
    try:
        now = _releases(loop, text, words)
        monkeypatch.setattr(g, "_note_subject", lambda toks, k, lang: 0)
        assert _releases(loop, text, words) != now
    finally:
        loop.close()


def test_the_hold_starts_only_at_the_subject_and_the_verb():
    lead = "the forecast is fine and dry all day long "           # nine words: the verb is the unit's twelfth
    for held in ("so I'll make ", "I will make ", "I will make a "):
        assert g._could_become_claim(lead + held), held
    for free in ("so I'll check it and make ", "so I'll have you make ", "so then make ", "I will make sure ", "and please keep ", "so I'll keep "):
        assert not g._could_become_claim(lead + free), free
    assert g.has_claim_token("let me make a note of it") and not g.has_claim_token("I'll make") and not g.has_claim_token("keep that in mind")


def test_control_without_the_new_rows_they_are_missed(tmp_path, monkeypatch):
    _without_rows(monkeypatch, tmp_path)
    try:
        assert [s for s in PROMISES if g.find_claim(s) is not None] == []
    finally:
        g._langs.cache_clear()
