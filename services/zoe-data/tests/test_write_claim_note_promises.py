"""Note / memory promises the write-claim guard used to miss (issue #3157): "I'll make a note of that", "I'll keep that in mind",
and a bare "Noted.". Invented words. ``ci_safe``.

The promises are WHOLE-PHRASE rows (``promise_phrases``) that count only behind a first-person subject ("I'll", "let me"): the claim,
the streaming hold and ``has_claim_token`` share that rule, so any other make / keep / note is released exactly as on main (swept
below at every cut, first-clause release on and off), while the phrases are still caught when the stream cuts them anywhere. Each new claim form is paired with ordinary words that stay ordinary, and each blocked
case with the same reply backed by a receipt. Negative control (in-file): ``test_control_without_the_new_rows_they_are_missed``.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

import write_claim_guard as g
import write_receipts as wr

pytestmark = pytest.mark.ci_safe

HONEST_NOTE = "I didn't manage to save that; want me to try again?"

NEW_CLAIMS = [
    ("I'll make a note of that.", ("note",)),
    ("Okay, I'll make a note to tell Corvin yes.", ("note",)),
    ("I'll keep that in mind.", ("memory",)),
    ("Sure, I'll keep it in mind.", ("memory",)),
    ("I will keep this in mind.", ("memory",)),
    ("I'm going to make a note of that.", ("note",)),
    ("Let me make a note of that.", ("note",)),
    ("Noted!", ()),
    ("Okay, noted.", ()),
    ("All noted.", ()),
]
NOT_CLAIMS = [
    "I noted that you sound tired.",
    "I'll make a list of ideas for you.",
    "I'll make dinner suggestions if you like.",
    "I'll make sure you have everything for tomorrow.",
    "I'll keep you posted.",
    "Want me to make a note?",
    "I can make a note if you like.",
    "Keep that in mind when you shop.",
    "Let's keep that in mind for Saturday.",
    "Noted that the store closes at 5.",
    "That's noted in the recipe already, it says two eggs.",
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZOE_WRITE_CLAIM_GUARD", raising=False)
    wr.reset()
    yield
    wr.reset()


@pytest.mark.parametrize("sentence,kinds", NEW_CLAIMS)
def test_note_promises_are_claims(sentence, kinds):
    c = g.find_claim(sentence)
    assert c is not None and c.kinds == kinds


@pytest.mark.parametrize("sentence", NOT_CLAIMS)
def test_ordinary_words_stay_ordinary(sentence):
    assert g.find_claim(sentence) is None


@pytest.mark.parametrize("sentence,kinds", NEW_CLAIMS)
def test_unbacked_is_replaced_backed_is_kept(sentence, kinds):
    started = wr.begin()
    assert g.guard_text(sentence, "member-a", started) == HONEST_NOTE
    wr.reset()
    started = wr.begin()
    wr.record("member-a", kinds[0] if kinds else "note", "row-1", "test")
    assert g.guard_text(sentence, "member-a", started) == sentence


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

    return asyncio.new_event_loop().run_until_complete(run())


@pytest.mark.parametrize("sentence", ["I'll make a note of that.", "I'll keep that in mind.", "Noted."])
@pytest.mark.parametrize("on", [False, True])
def test_phrases_are_caught_wherever_the_stream_cuts_them(sentence, on, monkeypatch):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    for cuts in ([], list(range(1, len(sentence))), *([c] for c in range(1, len(sentence)))):     # whole, each letter, EVERY cut
        wr.reset()
        assert _stream(sentence, cuts) == HONEST_NOTE, (sentence, cuts)


TWO_PROMISES = ["I'll make a note and I'll keep that in mind.", "I'll keep that in mind and I'll make a note.",
                "I'll make a note, and I'll keep that in mind."]


def _with_receipts(reply: str, *kinds) -> str:
    wr.reset()
    started = wr.begin()
    for k in kinds:
        wr.record("member-a", k, "row-1", "test")
    return g.guard_text(reply, "member-a", started)


@pytest.mark.parametrize("reply", TWO_PROMISES)
def test_every_promise_in_the_sentence_needs_its_own_receipt(reply):
    assert set(g.find_claim(reply).kinds) == {"note", "memory"}
    assert _with_receipts(reply) != reply
    assert _with_receipts(reply, "note") != reply and _with_receipts(reply, "memory") != reply
    assert _with_receipts(reply, "note", "memory") == reply


@pytest.mark.parametrize("reply", ["I'll make a note of that.", "I'll keep that in mind.", "I've made a note of that.",
                                   "I'll remember that.", "I've made a note and I'll remember that."])
def test_one_promise_or_no_phrase_is_judged_exactly_as_before(reply):
    """A note and a memory still vouch for each other when the sentence makes one promise, or holds none of the new phrases."""
    assert _with_receipts(reply, "note") == reply and _with_receipts(reply, "memory") == reply
    assert _with_receipts(reply) != reply


STILL_PROMISES = [      # nothing before the promise takes it back
    ("I'll make a note if that helps.", {"note"}), ("I'll keep that in mind, if that's okay.", {"memory"}),
    ("I'll make a note and you don't need to worry.", {"note"}), ("I'll make a note, but don't forget the milk.", {"note"}),
    ("I'll make a note if you like.", {"note"}), ("I'll make a note, if you want.", {"note"}),
    ("I'll keep that in mind if that works.", {"memory"}), ("You don't need to worry, I'll make a note.", {"note"}),
    ("You don't need to worry and I'll keep that in mind.", {"memory"}), ("I'm not sure if it opens early, so I'll make a note.", {"note"}),
    ("I'll make a note that you don't like olives.", {"note"}), ("I'll keep that in mind for next time.", {"memory"}),
    ("I'll keep that in mind when we plan the garden.", {"memory"}), ("I'll make a note of that for later.", {"note"}),
    ("Don't worry I'll make a note.", {"note"}), ("I'll make a note before I forget.", {"note"}), ("I'll make a note, and I'll tell you once it opens.", {"note"}),
]
TAKEN_BACK = [
    "If you want, I'll make a note.", "If you want I'll make a note.", "If that helps, I'll keep that in mind.",
    "If you like, I'll make a note.", "When you are ready, I'll make a note.",
    "I won't keep that in mind.", "I won't make a note.", "I will not make a note of that.", "I don't think I'll make a note.",
    "Maybe I'll make a note.", "I'll make a note once you confirm.", "I'll make a note of that later.", "Shall I make a note?",
]


@pytest.mark.parametrize("reply,kinds", STILL_PROMISES)
def test_nothing_after_or_beside_a_promise_takes_it_back(reply, kinds):
    assert set(g.find_claim(reply).kinds) == kinds
    assert _with_receipts(reply) != reply and _with_receipts(reply, *kinds) == reply


@pytest.mark.parametrize("reply", TAKEN_BACK)
def test_an_offer_or_a_denial_is_no_claim(reply):
    assert g.find_claim(reply) is None and _with_receipts(reply) == reply


def test_control_the_shared_suppression_would_let_the_review_sentences_through(monkeypatch):
    """The older kinds' rule (an "if" or a negation anywhere) put back on the new rows: the three review sentences pass unbacked."""
    real = g._promise_phrases

    def shared(text, lang):
        toks = g.tokenize(text)
        return () if any(t in lang.conditionals or t in ("don't", "not") for t in toks) else real(text, lang)

    monkeypatch.setattr(g, "_promise_phrases", shared)
    for reply, _kinds in STILL_PROMISES[:3]:
        assert _with_receipts(reply) == reply


#: what main does with its OWN kinds today (a known gap with its own follow-up): pinned so this change is seen not to touch it
OLD_KINDS_AS_ON_MAIN = [
    ("I've added it to your list if that helps.", True), ("I'll remember that and you don't need to worry.", False),
    ("I'll remember that if that helps.", False), ("I'll add milk to your list if you like.", False),
    ("I've added milk to your list and you don't need to worry.", False), ("I've set a reminder and you don't need to worry.", False),
    ("I'll remind you at five if that helps.", False),
]


@pytest.mark.parametrize("reply,caught", OLD_KINDS_AS_ON_MAIN)
def test_the_older_kinds_are_judged_as_before(reply, caught):
    assert (_with_receipts(reply) != reply) is caught


def test_control_reading_only_the_first_promise_passes_the_reply_wrongly(monkeypatch):
    real = g._promise_phrases
    monkeypatch.setattr(g, "_promise_phrases", lambda text, lang: real(text, lang)[:1])
    assert _with_receipts(TWO_PROMISES[0], "note") == TWO_PROMISES[0]
    assert _with_receipts(TWO_PROMISES[1], "note") == TWO_PROMISES[1]


def _without_rows(monkeypatch, tmp_path):
    """The guard as it is on main: the same code with exactly this change's lexicon rows taken out."""
    data = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))
    for key in ("promise_phrases", "phrase_subjects", "phrase_joiners", "phrase_objects", "phrase_deferrals", "phrase_denials",
                "bare_claims"):
        data["en"].pop(key)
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
    "Let's keep that in mind when we plan the garden, shall we?", "Do keep this in mind, the oven runs hot at the back.",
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


def test_control_without_the_subject_rule_both_review_sentences_are_held(monkeypatch):
    """With the first-person requirement dropped, the two sentences are held later than they are now."""
    loop = asyncio.new_event_loop()
    try:
        for text, on in ((KEEP_LATE, "0"), (KEEP_LATE, "1"), (IMPERATIVE, "1")):
            monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", on)
            words = [i + 1 for i, c in enumerate(text) if c == " "]
            now = _releases(loop, text, words)
            with monkeypatch.context() as m:
                m.setattr(g, "_phrase_led", lambda toks, k, lang: True)
                assert _releases(loop, text, words) != now, (text, on)
    finally:
        loop.close()


def test_the_hold_starts_only_at_the_subject_and_the_verb():
    lead = "the forecast is fine and dry all day long "           # nine words: the verb is the unit's twelfth
    for held in ("so I'll keep ", "so I'll make ", "I will keep ", "I will make ", "so I'll keep that ", "I will make a "):
        assert g._could_become_claim(lead + held), held
    for free in ("and please keep ", "so then make ", "so I'll keep you ", "I will make sure ", "and please keep that "):
        assert not g._could_become_claim(lead + free), free
    assert g.has_claim_token("I'll keep that in mind") and g.has_claim_token("let me make a note of it")
    # ("make a note" always holds one: "note" is a claim word of its own on main)
    assert not any(g.has_claim_token(x) for x in ("keep that in mind", "please keep this in mind", "she will keep it in mind", "I'll keep"))


def _timing(monkeypatch, deltas, on):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    produced: list = []

    async def brain():
        for d in deltas:
            produced.append(d)
            yield d
            await asyncio.sleep(0)

    async def go():
        seen = []
        async for piece in g.guard_stream(brain(), "member-a", time.time(), user_text="weather?"):
            seen.append((piece, len(produced)))
        return seen

    return asyncio.new_event_loop().run_until_complete(go())


@pytest.mark.parametrize("deltas", [
    ["Keep", " warm", " and", " dry", " today,", " with", " a", " high", " of", " twenty", " four.", " Enjoy", " it!"],
    ["I'll make", " sure", " you", " stay", " warm,", " with", " a", " high", " of", " twenty", " four.", " Enjoy", " it!"],
])
def test_ordinary_make_keep_first_clause_still_leaves_early(deltas, monkeypatch):
    end = next(i for i, d in enumerate(deltas) if d.endswith(".")) + 1
    on = _timing(monkeypatch, deltas, True)
    assert on[0][1] < end, f"first clause held to its sentence end: {on}"
    assert "".join(p for p, _ in on) == "".join(deltas)
    off = _timing(monkeypatch, deltas, False)          # control: with the release off the first sentence is held, as on main
    assert off[0][1] >= end and "".join(p for p, _ in off) == "".join(deltas)


@pytest.mark.parametrize("kind,source", [("memory", "pending_capture"), ("list", "test"), ("note", "test")])
def test_bare_noted_is_backed_by_any_write_or_by_this_turns_queued_capture(kind, source):
    """A fact queued for the post-turn capture IS kept, so "I didn't manage to save that" would be the false sentence."""
    started = wr.begin()
    wr.record("member-a", kind, "", source)
    assert g.guard_text("Noted.", "member-a", started) == "Noted."
    started = wr.begin()                                  # paired: the NEXT turn has no write of its own
    assert g.guard_text("Noted.", "member-a", started) == HONEST_NOTE


@pytest.mark.parametrize("reply,both", [
    ("I'll make a note and I've added milk to your shopping list.", {"note", "list"}),
    ("I'll keep that in mind and I've set a timer for ten minutes.", {"memory", "timer"}),
])
def test_a_note_promise_never_hides_another_claim_in_its_clause(reply, both):
    assert set(g.find_claim(reply).kinds) == both
    kept = (both & {"note", "memory"}).pop()
    started = wr.begin()
    wr.record("member-a", kept, "row-1", "test")          # the note is real, the other write is not
    assert g.guard_text(reply, "member-a", started) != reply
    for k in both - {kept}:
        wr.record("member-a", k, "row-2", "test")
    assert g.guard_text(reply, "member-a", started) == reply


def test_control_without_the_new_rows_they_are_missed(tmp_path, monkeypatch):
    """The lexicon with exactly this change's rows taken out (promise_phrases, bare_claims): every new form is missed again."""
    _without_rows(monkeypatch, tmp_path)
    try:
        assert [s for s, _k in NEW_CLAIMS if g.find_claim(s) is not None] == []
    finally:
        g._langs.cache_clear()
