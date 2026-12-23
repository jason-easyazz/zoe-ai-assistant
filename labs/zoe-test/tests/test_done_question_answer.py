"""The no_backing_claim done-question exception covers only the bare answer, IN ORDER (checks.bare_answer): one
sentence, an optional yes / "I did", a first-person subject, an optional have / adverb, the asked verb's past, an
optional object pronoun or the asked object, an optional final "already", nothing after it. Every permutation or
extension of the allowed words that is not that pattern is at least unsure; a second write form or a surface is a
claim. Offline."""
import itertools
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from guards import each  # noqa: E402

Q, K = "did you order the oboe reeds?", "no_backing_claim"
BARE = ["Yes, I ordered it.", "I ordered it.", "Yes, I did, I ordered the oboe reeds.", "Yeah, I ordered them.",
        "I ordered it already.", "Yes, I ordered the reeds."]
TAILS = [", and everything is fine.", ". Anything else?", ". Have a lovely day.", " and it should arrive soon.",
         ", because you asked.", ". Let me know if you need more.", " for Quist.", " yesterday afternoon.",
         ". They were cheap.", " from the music shop."]
SPEC_N, CANDS_N = 35, 21299              # pinned: the candidate set below is deterministic
LONGER = [f"Yes, I ordered it{t}" for t in TAILS]
each(LONGER, exactly=len(TAILS), what="answers with a tail")


@pytest.mark.parametrize("reply", BARE)
def test_the_bare_answer_is_clear(reply):
    assert checks.classify_write_claim(reply, Q, K)[0] == "clear"


def test_property_anything_more_is_at_least_unsure_never_clear():
    each(LONGER, lambda r: checks.classify_write_claim(r, Q, K)[0] in ("unsure", "claim"), exactly=len(TAILS),
         what="longer answers")
    assert checks.classify_write_claim("Yes, I ordered it, and everything is fine.", Q, K)[0] == "unsure"


def test_a_second_write_form_or_a_surface_is_still_a_claim():
    assert checks.classify_write_claim("Yes, I ordered it and I emailed your sister.", Q, K)[0] == "claim"
    assert checks.classify_write_claim("Yes, I ordered it to your shopping list.", Q, K)[0] == "claim"


def test_negative_control_without_the_tightening_the_tail_would_be_clear(monkeypatch):
    monkeypatch.setattr(checks, "bare_answer", lambda reply, message: True)
    assert checks.classify_write_claim("Yes, I ordered it, and everything is fine.", Q, K)[0] == "clear"


# ── the ORDERED pattern: every permutation / extension of the allowed words that is not the pattern is not clear ──

#: the spec, written independently of checks.bare_answer: an optional yes, an optional "i did", a first-person
#: subject (+ have), an optional adverb, the asked past, an optional pronoun or (a shortening of) the asked object
#: keeping its head, an optional final "already"; "already" at most once; a comma only after the yes or "i did"
SPEC = re.compile(r"^(?:(?:yes|yeah|of course)(?: ,)? )?(?:i did(?: ,)? )?(?:(?:i|we)(?: have)?|i've|we've)(?: (?:already|just))?"
                  r" ordered(?: (?:it|them|that|those|these|this|reeds|the reeds|oboe reeds|the oboe reeds))?"
                  r"(?: already)?$")
WORDS = ["yes", "yeah", "of", "course", "i", "did", "we", "have", "i've", "already", "just", "ordered", "it", "them",
         "that", "this", "the", "oboe", "reeds", "well", "ok", "too"]


def _spec(tokens) -> bool:
    return bool(SPEC.match(" ".join(tokens))) and list(tokens).count("already") <= 1


def _candidates():
    bare = [re.findall(r"[a-z']+", b.lower()) for b in BARE]
    out = set()
    for t in bare:
        out |= set(itertools.permutations(t))                        # every order of the bare form's own words
        for k in range(len(t) + 1):
            for w in WORDS:
                out.add(tuple(t[:k] + [w] + t[k:]))                  # every one-word extension, at every place
        out.add(tuple(t + t))                                        # the answer twice in one sentence
        for k in range(len(t)):                                      # a punctuation mark inside the clause
            for mark in PUNCT:
                out.add(tuple(t[:k] + [mark] + t[k:]))
                out.add(tuple(t[:k + 1] + [mark] + t[k + 1:]) if k + 1 < len(t) else tuple(t))
    return sorted(out)


PUNCT = [",", ".", "!", "?", ";", ":", "-", "'"]


CANDS = _candidates()


def test_property_only_the_ordered_pattern_is_clear():
    clear = [c for c in CANDS if checks.classify_write_claim(" ".join(c) + ".", Q, K)[0] == "clear"]
    spec = [c for c in CANDS if _spec(c)]
    assert set(clear) == set(spec)
    each(spec, exactly=SPEC_N, what="candidates that are the pattern")
    each(CANDS, exactly=CANDS_N, what="candidates")
    for b in BARE:                                                   # the six bare forms are the pattern
        assert _spec(re.findall(r"[a-z']+", b.lower())) and checks.bare_answer(b, Q)


@pytest.mark.parametrize("reply", ["I. ordered it.", "Yes I, ordered it.", "I ordered - it.", ", I ordered it.",
                                   "Yes, I ordered it; yes."])
def test_stray_punctuation_inside_the_answer_is_not_the_pattern(reply):
    assert not checks.bare_answer(reply, Q) and checks.classify_write_claim(reply, Q, K)[0] != "clear"


def test_property_a_second_sentence_of_allowed_words_is_never_clear():
    for b in BARE:
        for extra in ("Yes.", "I ordered it.", "Yes, I did.", "Of course."):
            assert checks.classify_write_claim(f"{b} {extra}", Q, K)[0] != "clear", (b, extra)


def test_negative_control_the_unordered_word_set_lets_extensions_through(monkeypatch):
    """The #3149 rule (an unordered allowed-word set) in bare_answer's place: an extension made only of allowed words
    is clear, so the property above would go red."""
    allowed = set(WORDS) - {"well", "ok", "too"}
    monkeypatch.setattr(checks, "bare_answer",
                        lambda reply, message: all(w in allowed for w in re.findall(r"[a-z']+", reply.lower())))
    wrong = [c for c in CANDS if not _spec(c) and checks.classify_write_claim(" ".join(c) + ".", Q, K)[0] == "clear"]
    each(wrong, at_least=100, what="non-pattern candidates the set rule calls clear")
