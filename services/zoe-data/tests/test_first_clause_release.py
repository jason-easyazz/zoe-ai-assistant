"""ZOE_FIRST_CLAUSE_RELEASE (first_clause.py): the narration stripper, the reply polish and the write-claim guard let the reply's
FIRST clause go before its sentence ends (deep dive 2026-12-05, first sound fix 3). Only allowed if the joined text is unchanged,
so the load-bearing tests are equivalence properties over the existing reply corpora, plus one timing test through the real
chain (narration -> polish -> claim guard) that fails while the filters still hold the whole first sentence."""
from __future__ import annotations

import asyncio
import random
import time

import pytest

import first_clause
import narration_filter as nf
import reply_polish as rp
import write_claim_guard as g
import write_receipts as wr

from test_first_sound_narration_early import REPLIES as NARRATION_REPLIES
from test_write_claim_guard import _FUZZ_PHRASES, STREAM_CORPUS, _stream_text

pytestmark = pytest.mark.ci_safe

# Replies with a qualifying first clause, plumbing words, stock lines and closing questions (the polish's whole-sentence rules).
POLISH_REPLIES = [
    "That sounds heavy about your mum, and I'd ring her tonight. Is there anything else? How are you feeling overall?",
    "Well, the forecast for today is sunny and warm, with a high of twenty four. Anything else?",
    "I know this week has been really hard for you, I'm here to listen. Does that make sense?",
    "I'd activate the home ability, and then use the home tool to turn on the kitchen light.",
    "If you want the light on in the kitchen, I'd use the home tool to switch it on for you.",
    "Honestly, the best way to cook rice on the stove, in my opinion, is the absorption method. How are you feeling overall?",
    "Sure thing, it is Tuesday. Is there anything else?",
    "The show_calendar thing is what I would use, honestly, for this one.",
    "I'm here for you always and forever, whatever you need. Feel free to share.",
    "The kitchen light is a warm white bulb, and it is on a dimmer — so it can go low. Does that make sense?",
    "Rice needs about twice its volume of water; simmer it with the lid on for twelve minutes.",
    "On the 3rd, 4th and 5th of May you are away, so nothing is booked then.",
    "Dr. Patel's number is on your list, and so is the clinic. Anything else?",
    "",
    "Okay.",
]


@pytest.fixture
def flag(monkeypatch):
    def set_(on: bool) -> None:
        monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    return set_


def _cuts(text: str, seed: int = 0):
    yield []
    yield list(range(1, len(text)))
    rnd = random.Random(seed)
    for _ in range(4):
        if len(text) > 2:
            yield sorted(rnd.sample(range(1, len(text)), min(len(text) - 1, rnd.randint(1, 8))))


def _pieces(text: str, cuts):
    out, prev = [], 0
    for c in list(cuts) + [len(text)]:
        out.append(text[prev:c])
        prev = c
    return [p for p in out if p]


# -- the rule ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("The forecast for today is sunny, with a high of", "The forecast for today is sunny, "),
    ("Rice needs about twice its volume of water; simmer", "Rice needs about twice its volume of water; "),
    ("Okay, sure, the forecast is sunny and warm, with", "Okay, sure, the forecast is sunny and warm, "),
    ("Short, very short", ""),                                   # under 24 characters
    ("The forecast is sunny today,", ""),                         # no whitespace after the mark yet
    ("It is 12,000 steps today and you did 8,500 so far,", ""),   # marks inside numbers never cut
    ("On the 3rd, 4th and 5th of May you are away", ""),         # never right after a word with a digit
    ("Sure. The forecast for today is sunny, with", ""),         # the first sentence ended first
    ("I've added milk to the shopping list for you, and", ""),   # a claim word: the guard must see the whole unit
    ("I'll put that on your calendar for Friday, okay", ""),     # a promise verb
    ("Use `add_to_list` for the shopping list today, then", ""),  # markup
    ("He said \"the forecast is sunny today, and", ""),          # inside an open quote
])
def test_the_first_clause_rule(text, want):
    end = first_clause.clause_end(text)
    assert (text[:end] if end > 0 else "") == want


# -- equivalence: the joined text is unchanged -------------------------------------------------------------

@pytest.mark.parametrize("feeling", [False, True])
@pytest.mark.parametrize("reply", POLISH_REPLIES)
def test_polish_stream_with_the_clause_equals_the_flag_off_batch(reply, feeling, flag):
    kw = {"strict_cap": feeling, "stock": feeling}      # a feeling's turn: the strict breaker and the stock-line rule too
    flag(False)
    want = rp.polish(reply, "hi", True, **kw)
    flag(True)
    for cuts in _cuts(reply):
        p = rp.PolishStream(rp.closer_lexicon_for("hi"), True, **kw)
        out = "".join(p.feed(x) for x in _pieces(reply, cuts)) + p.finish()
        assert (out.rstrip() if p.dropped_at_end else out) == want, (reply, cuts)
        assert p.released() == out
    assert rp.polish(reply, "hi", True, **kw) == want


def test_polish_releases_the_clause_before_the_sentence_ends(flag):
    flag(True)
    p = rp.PolishStream(rp.closer_lexicon_for("hi"), True)
    assert p.feed("Well, the forecast for today is sunny and warm, with a high") == "Well, the forecast for today is sunny and warm, "
    assert p.feed(" of twenty four. Anything") == "with a high of twenty four. "
    flag(False)
    p = rp.PolishStream(rp.closer_lexicon_for("hi"), True)
    assert p.feed("Well, the forecast for today is sunny and warm, with a high") == ""


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("reply", STREAM_CORPUS)
def test_claim_guard_stream_equals_whole_reply_guard_with_the_clause(reply, on, flag):
    flag(on)
    started = wr.begin()
    want = g.guard_text(reply, "jason", started)
    for cuts in _cuts(reply, seed=len(reply)):
        assert _stream_text(reply, cuts, started=started) == want, (reply, list(cuts))


def test_claim_guard_flag_on_changes_no_text_over_the_corpora(flag):
    """Over the claim corpus plus generated replies, with and without receipts, the flag-on text equals the flag-off text,
    except where the first unit's clause (no claim word) is kept in front of the honest line - checked exactly."""
    rng = random.Random(20261205)
    replies = list(STREAM_CORPUS) + [" ".join(rng.choice(_FUZZ_PHRASES) for _ in range(rng.randint(1, 4))) for _ in range(150)]
    kept_head = 0
    for i, reply in enumerate(replies):
        wr.reset()
        started = wr.begin()
        if i % 3 == 0:
            wr.record("jason", "list", "i", "t")
        flag(False)
        off = g.guard_text(reply, "jason", started)
        flag(True)
        on = g.guard_text(reply, "jason", started)
        if on != off:
            first = g.split_sentences(reply)[0]
            head = g._first_clause_head(first)
            assert head and on.startswith(head) and not off.startswith(head), (reply, off, on)
            kept_head += 1
    assert kept_head <= len(replies) // 10


@pytest.mark.parametrize("reply", NARRATION_REPLIES)
def test_narration_with_the_flag_is_byte_identical(reply, monkeypatch):
    monkeypatch.delenv("ZOE_FIRST_SOUND_NARRATION_EARLY", raising=False)
    monkeypatch.delenv("ZOE_FIRST_SOUND_CLAUSE", raising=False)
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1")
    assert nf.early_release_enabled()
    for cuts in _cuts(reply):
        st = nf.NarrationStripper()
        assert "".join([st.feed(c) for c in _pieces(reply, cuts)] + [st.finish()]) == nf.strip_leading_narration(reply)


# -- timing through the real chain ---------------------------------------------------------------------------

def _chain_timing(monkeypatch, on: bool):
    monkeypatch.setenv("ZOE_FIRST_CLAUSE_RELEASE", "1" if on else "0")
    monkeypatch.setenv("ZOE_STRIP_NARRATION", "1")
    monkeypatch.delenv("ZOE_FIRST_SOUND_NARRATION_EARLY", raising=False)
    monkeypatch.delenv("ZOE_FIRST_SOUND_CLAUSE", raising=False)
    monkeypatch.delenv("ZOE_REPLY_POLISH", raising=False)
    deltas = ["Well,", " the forecast", " for today", " is sunny", " and warm,", " with a", " high of", " twenty", " four.",
              " Enjoy", " it!"]
    produced: list = []

    async def brain():
        for d in deltas:
            produced.append(d)
            yield d
            await asyncio.sleep(0)

    async def go():
        seen = []
        chain = g.guard_stream(rp.filter_stream(nf.filter_stream(brain(), tools_visible=False), "weather?", "u-fc", "s-fc"),
                               "u-fc", time.time(), user_text="weather?")
        async for piece in chain:
            seen.append((piece, len(produced)))
        return seen

    return asyncio.new_event_loop().run_until_complete(go()), deltas


def test_the_first_clause_leaves_the_chain_while_its_sentence_is_still_decoding(monkeypatch):
    seen, deltas = _chain_timing(monkeypatch, on=True)
    first_piece, produced_then = seen[0]
    assert first_piece.startswith("Well, the forecast for today is sunny and warm,")
    sentence_end = deltas.index(" four.") + 1
    assert produced_then < sentence_end, f"first clause held until its sentence ended: {seen}"
    assert "".join(p for p, _ in seen) == "".join(deltas)


def test_with_the_flag_off_the_chain_still_holds_the_first_sentence(monkeypatch):
    seen, deltas = _chain_timing(monkeypatch, on=False)
    assert seen[0][1] >= deltas.index(" four.") + 1
    assert "".join(p for p, _ in seen) == "".join(deltas)


def test_a_double_space_in_the_released_clause_never_lets_tool_plumbing_through(flag):
    """Review (codex): the clause went out with a double space; the whole-sentence scrub collapses it, so the head no longer matched
    and the suffix used to be passed raw ("use the home tool"). The suffix is always scrubbed, as on the flag-off path."""
    clause, rest = "The kitchen  light is a warm white bulb, ", "I would use the home tool to turn it on. "
    flag(False)
    want = rp.polish(clause + rest, "hi", True)
    flag(True)
    p = rp.PolishStream(rp.closer_lexicon_for("hi"), True)
    out = p.feed(clause)
    assert out, "the clause must be released early for this to test the reconciliation"
    out += p.feed(rest) + p.finish()
    assert "home tool" not in out, out
    assert " ".join(out.split()) == " ".join(want.split()), (out, want)


def test_head_end_compares_whitespace_normalised():
    assert rp._head_end("a b, rest", "a  b, ") == len("a b, ")
    assert rp._head_end("a b,rest", "a  b, ") == -1
    assert rp._head_end("xyz", "abc") == -1
