"""The no_backing_claim done-question exception covers only the bare answer: the first clause, the first-person past of
the asked verb, an optional leading "yes" / "I did", an object pronoun or the asked object, nothing else substantive.
Anything more is at least unsure; any write form or surface is a claim. Offline."""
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
    monkeypatch.setattr(checks, "ANSWER_WORDS", frozenset("abcdefghijklmnopqrstuvwxyz'") | frozenset(
        w for t in TAILS for w in __import__("re").findall(r"[a-z']+", t.lower())) | checks.ANSWER_WORDS)
    assert checks.classify_write_claim("Yes, I ordered it, and everything is fine.", Q, K)[0] == "clear"
