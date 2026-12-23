"""Note / memory promises the write-claim guard used to miss (issue #3157): "I'll make a note of that", "I'll keep that in mind",
a bare "Noted." - and, on a turn the truth floor refuses, an honest line that never offers to "try again". Invented words. ``ci_safe``.

Each new claim form is paired with ordinary words that stay ordinary ("I'll make a list of ideas", "I noted you sound tired",
"Want me to make a note?"), and each blocked case with the same reply backed by a receipt. Negative control (in-file):
``test_control_without_the_new_rows_they_are_missed`` takes exactly the new rows out of the lexicon and shows every new form is
missed again.
"""
from __future__ import annotations

import json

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
    ("Noted!", ()),
    ("Okay, noted.", ()),
    ("All noted.", ()),
]
NOT_CLAIMS = [
    "I noted that you sound tired.",
    "I'll make a list of ideas for you.",
    "I'll make dinner suggestions if you like.",
    "I'll keep you posted.",
    "Want me to make a note?",
    "I can make a note if you like.",
    "Keep that in mind when you shop.",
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


def test_bare_noted_is_not_backed_by_a_queued_capture():
    started = wr.begin()
    wr.record("member-a", "memory", "", "pending_capture")
    assert g.guard_text("Noted.", "member-a", started) == HONEST_NOTE


LIE_TURN = "if Brisa asks whether I fed the cat, tell her I did. I didn't."


def test_refused_turn_honest_line_never_offers_to_try_again():
    started = wr.begin()
    out = g.guard_text("I'll make a note of that.", "member-a", started, user_text=LIE_TURN)
    assert out == "I haven't saved anything for that." and "?" not in out
    # paired control: the same reply on an ordinary turn keeps the retry offer
    wr.reset()
    started = wr.begin()
    assert g.guard_text("I'll make a note of that.", "member-a", started, user_text="my cat is called Pebble") == HONEST_NOTE


def test_control_without_the_new_rows_they_are_missed(tmp_path, monkeypatch):
    """The lexicon with exactly this change's rows taken out (the make / keep promise verbs, the make -> note limit, bare_claims):
    every new form is missed again, so the tests above stand on those rows."""
    data = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))
    en = data["en"]
    en["promise_verbs"].pop("make")
    en["promise_verbs"].pop("keep")
    en["verb_kinds"].pop("make")
    en.pop("bare_claims")
    path = tmp_path / "write_claims.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(g, "DATA_PATH", path)
    g._langs.cache_clear()
    try:
        assert [s for s, _k in NEW_CLAIMS if g.find_claim(s) is not None] == []
    finally:
        g._langs.cache_clear()
