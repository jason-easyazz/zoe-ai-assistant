"""Note / memory promises the write-claim guard used to miss (issue #3157): "I'll make a note of that", "I'll keep that in mind",
and a bare "Noted.". Invented words. ``ci_safe``.

The promises are WHOLE-PHRASE rows (``promise_phrases``): "make" / "keep" on their own are never hold tokens, so an ordinary first
clause that holds them still leaves early with the first-clause release on (pinned below, on and off), while the phrases are still
caught when the stream cuts them anywhere. Each new claim form is paired with ordinary words that stay ordinary, and each blocked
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
    for cuts in ([], list(range(1, len(sentence))), [4], [9], [11, 14]):
        wr.reset()
        assert _stream(sentence, cuts) == HONEST_NOTE, (sentence, cuts)


@pytest.mark.parametrize("text", ["I'll make sure you have a lovely evening, with the forecast looking clear.",
                                  "Keep warm and dry today, with a high of twenty four.", "Make it a quiet one, okay?"])
def test_make_and_keep_alone_are_not_hold_tokens(text):
    assert not g.has_claim_token(text.split(",")[0])
    long_unit = "I'll make sure you have a lovely evening and a quiet night and some rest after"
    assert not g._could_become_claim(long_unit + " ")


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
    data = json.loads(g.DATA_PATH.read_text(encoding="utf-8"))
    data["en"].pop("promise_phrases")
    data["en"].pop("bare_claims")
    path = tmp_path / "write_claims.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(g, "DATA_PATH", path)
    g._langs.cache_clear()
    try:
        assert [s for s, _k in NEW_CLAIMS if g.find_claim(s) is not None] == []
    finally:
        g._langs.cache_clear()
