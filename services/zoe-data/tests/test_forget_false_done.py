"""A forget that touched nothing never says "Done" (#3156, class 2). Invented people and facts only.

The class: chat notes the user's message as a turn before the intent runs. "forget what I told you about Corlessa's plan" holds every
word of its own topic, so the topic forget retracted the REQUEST, counted one turn, and said "Done — I've forgotten what you told me
about that, so it won't be kept" while the fact stayed stored and served. Every case here goes through ``chat_says``, which notes the
request the way chat does."""
from __future__ import annotations

import asyncio

import pytest

import exact_words
import forget_topic
import memory_service
import turn_forget
from forget_chat_support import chat_says
from test_forget_reworded_entity import A, B, FAR, NEAR, _packet, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

TEACH = "my aunt Corlessa is quietly putting money aside for a pinball machine"
ROW = "User's aunt Corlessa is quietly saving up for a pinball machine"
PLAN = "please forget what I told you about Corlessa's plan"         # a word neither the turn nor the row holds
MONEY = "please forget what I told you about Corlessa's money"       # a word only the TURN holds
LINK = {"user_turn_id": sorted(turn_forget.extractor_turn_ids(TEACH))[0]}


def _turns() -> list:
    return [t.text for t in turn_forget._turns.get(A) or ()]


# ── the request never matches itself ──────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("dist", [NEAR, FAR], ids=["recall-near", "recall-far"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
@pytest.mark.parametrize("ask", [PLAN, "please forget the thing about my aunt's plan"], ids=["possessive", "plain-topic"])
def test_a_forget_no_turn_and_no_row_holds_is_never_done(svc, ask, landed, dist):
    turn_forget.note_user_turn(A, TEACH)
    if landed:
        _seed(svc, "r-row", ROW, dist=dist, **LINK)
    for _ in range(2):                                                  # the same on repeat
        reply = chat_says(ask, A)
        assert "Done" not in reply and "won't be kept" not in reply and "pinball" not in reply, reply
        assert reply.startswith((forget_topic.CANT_TELL_REPLY, forget_topic.CLOSE_REPLY)), reply
    assert _turns() == [TEACH, ask]                                     # neither the fact's turn nor the request was blanked
    if landed:
        assert _status(svc, "r-row") == "approved"


def test_a_clause_shaped_command_is_not_retracted_as_a_fact(svc):
    """An earlier "forget that <clause>" is a command that holds the clause's words; the fact's own turn is the control."""
    clause = "forget that Corlessa dislikes pinball"
    turn_forget.note_user_turn(A, clause)
    reply = chat_says("forget what I told you about Corlessa and the pinball", A)      # its topic words are all in the clause
    assert "Done" not in reply and _turns()[0] == clause, reply
    assert turn_forget.turns_matching(A, lambda t: "pinball" in t) == []
    turn_forget.note_user_turn(A, "Corlessa dislikes pinball")
    assert [t.text for t in turn_forget.turns_matching(A, lambda t: "pinball" in t)] == ["Corlessa dislikes pinball"]


# ── "it won't be kept" is said only when nothing written from the turn is left ────────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["approved", "pending", "disputed"])
def test_a_matching_turn_whose_row_the_topic_misses_changes_nothing(svc, status):
    turn_forget.note_user_turn(A, TEACH)
    _seed(svc, "r-row", ROW, dist=NEAR, status=status, **LINK)
    for _ in range(2):
        assert chat_says(MONEY, A).startswith(forget_topic.CANT_TELL_REPLY)
        assert _status(svc, "r-row") == status and _turns()[0] == TEACH
    assert turn_forget._live(A, turn_forget._now(None)) == []          # no wall either: nothing at all was changed


def test_the_same_through_the_exact_words_index_when_the_turn_note_is_gone(svc):
    asyncio.run(exact_words.get_backend().add(A, "t-1", 1.0, TEACH, exact_words.tokens_column(TEACH), "chat"))
    _seed(svc, "r-row", ROW, dist=NEAR, **LINK)
    assert chat_says(MONEY, A).startswith(forget_topic.CANT_TELL_REPLY)
    assert _status(svc, "r-row") == "approved"


def test_a_matching_turn_not_filed_yet_is_still_forgotten(svc):
    """The control: nothing was written from the turn, its capture is walled, so "it won't be kept" is true."""
    turn_forget.note_user_turn(A, TEACH)
    _seed(svc, "r-other", ROW, owner=B, dist=NEAR, **LINK)              # another member's row from the same words never counts
    assert chat_says(MONEY, A).startswith("Done — I've forgotten what you told me about that, so it won't be kept.")
    assert _turns()[0] == "" and len(turn_forget._live(A, turn_forget._now(None))) == 1
    assert _status(svc, "r-other") == "approved"


def test_rows_that_cannot_be_read_are_never_done(svc, monkeypatch):
    async def down(**_k):
        raise memory_service.MemoryServiceError("down")

    turn_forget.note_user_turn(A, TEACH)
    monkeypatch.setattr(svc, "list_own_by_status_strict", down)
    reply = chat_says(MONEY, A)
    assert "Done" not in reply and "couldn't reach my notes" in reply and _turns()[0] == TEACH, reply


# ── real forgets still work with the request noted ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ask", ["please forget what I told you about Corlessa's saving",
                                 "please forget what I told you about Corlessa's pinball machine",
                                 "please forget the thing about my aunt's pinball machine"])
def test_words_the_row_holds_really_forget_it(svc, ask):
    turn_forget.note_user_turn(A, TEACH)
    _seed(svc, "r-row", ROW, dist=NEAR, **LINK)
    assert "pinball" in _packet()
    assert chat_says(ask, A).startswith("Done — I forgot")
    assert _status(svc, "r-row") == "archived" and "pinball" not in _packet()
