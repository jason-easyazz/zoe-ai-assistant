"""A forget that touched nothing never says "Done" (#3156, class 2). Invented people and facts only.

The class: chat notes the user's message as a turn before the intent runs. "forget what I told you about Corlessa's plan" holds every
word of its own topic, so the topic forget retracted the REQUEST, counted one turn, and said "Done — I've forgotten what you told me
about that, so it won't be kept" while the fact stayed stored and served. Every case here goes through ``chat_says``, which notes the
request the way chat does."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

import exact_words
import forget_topic
import memory_forgotten
import memory_service
import turn_forget
from forget_chat_support import chat_forgets, chat_says
from test_forget_reworded_entity import A, B, FAR, NEAR, _packet, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_memory_implicit_supersede import _patch_llm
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


# ── the check for a row that is left runs off the event loop and stops at the first one ──────────────────────────────────────────

FILLER = "; the shed roof and the long hedge by the lane near the old mill were painted green in spring and looked after" * 3
GONE, KEPT = ROW + " with Marlo" + FILLER, ROW + FILLER                     # Marlo is forgotten


def _check(svc):
    return forget_topic._rows_left_from_words(svc, A, forget_topic.topic_groups("Corlessa's money"))


def _seed_from_the_turn(svc, texts) -> None:
    turn_forget.note_user_turn(A, TEACH)
    for i, text in enumerate(texts):
        _seed(svc, f"r-{i:03d}", text, dist=FAR, **LINK)
    asyncio.run(memory_forgotten.add(A, "Marlo"))


TURNS = [f"{TEACH}, note {n}: I put money in jar {n}" for n in range(100)]             # the member's indexed turns: all hold the topic


def test_the_whole_forget_reply_never_holds_the_event_loop(svc, monkeypatch):
    """The voice path shares the loop, so the loop is timed from the entry chat calls to the reply. 500 long rows are each written from
    the LAST of 100 matching turns (every row meets every turn) and none is left, so all are matched and checked. The 0.3 s bound is the
    one of ``test_forget_nothing_saved_floor``: well under what the on-loop work took, with room for a loaded CI box."""
    monkeypatch.setenv(memory_forgotten.SALT_ENV, "x" * 40)
    _seed_from_the_turn(svc, [])
    for n, text in enumerate(TURNS):
        asyncio.run(exact_words.get_backend().add(A, f"t-{n}", 1.0, text, exact_words.tokens_column(text), "chat"))
    link = {"user_turn_id": sorted(turn_forget.extractor_turn_ids(TURNS[-1]))[0]}
    for i in range(500):
        _seed(svc, f"r-{i:03d}", GONE, dist=FAR, **link)

    async def in_a_thread(fn, *args):          # as the real ``MemoryService._run_sync``: the store is read off the loop
        return await asyncio.to_thread(fn, *args)
    monkeypatch.setattr(svc, "_run_sync", in_a_thread)
    turn_forget.note_user_turn(B, TEACH)
    assert chat_says(MONEY, B).startswith("Done")          # another member's forget first: the modules this path imports lazily are loaded
    where = {"turn": [], "ledger": []}

    def spy(module, name, key):
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, **k: (where[key].append(threading.get_ident()), real(*a, **k))[1])
    spy(turn_forget, "row_is_from_turn", "turn")
    spy(memory_forgotten, "spans_in", "ledger")

    async def go():
        gaps, stop = [], False

        async def tick():
            last = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.002)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now
        probe = asyncio.create_task(tick())
        await asyncio.sleep(0.02)
        began = time.perf_counter()
        reply = await chat_forgets(MONEY, A)
        took = time.perf_counter() - began
        stop = True
        await probe
        return reply, max(gaps), took, threading.get_ident()
    reply, lag, took, loop_thread = asyncio.run(go())
    print(f"loop lag {lag * 1000:.0f} ms, reply {took * 1000:.0f} ms, {len(where['turn'])} row x turn, {len(where['ledger'])} ledger")
    assert reply.startswith("Done — I've forgotten what you told me about that, so it won't be kept."), reply
    assert len(where["turn"]) >= 500 * len(TURNS) and len(where["ledger"]) >= 500
    assert loop_thread not in where["turn"] + where["ledger"]
    assert lag < 0.3, lag


@pytest.mark.parametrize("texts,looked", [([KEPT] + [GONE] * 49, 20), ([GONE] * 49 + [KEPT], 50), ([GONE] * 50, 50)],
                         ids=["first", "last", "none"])
def test_the_answer_equals_the_full_filter(svc, monkeypatch, texts, looked):
    import provenance_answers as pa

    monkeypatch.setenv(memory_forgotten.SALT_ENV, "x" * 40)
    _seed_from_the_turn(svc, texts)
    full = asyncio.run(pa._drop_forgotten(A, asyncio.run(forget_topic._floor_rows(svc, A)), pa._row_words))
    asked, real = [], memory_forgotten.spans_in
    monkeypatch.setattr(memory_forgotten, "spans_in", lambda *a, **k: (asked.append(1), real(*a, **k))[1])
    assert asyncio.run(_check(svc)) is bool(full)
    assert len(full) == texts.count(KEPT) and len(asked) <= looked


def test_a_kept_row_from_another_turn_does_not_count(svc, monkeypatch):
    """The control of the turn half: the row is the member's own and not forgotten, but nobody said it in the turn being forgotten."""
    monkeypatch.setenv(memory_forgotten.SALT_ENV, "x" * 40)
    _seed_from_the_turn(svc, [GONE])
    _seed(svc, "r-other", KEPT, dist=FAR, user_turn_id=sorted(turn_forget.extractor_turn_ids("another remark"))[0])
    assert asyncio.run(_check(svc)) is False
    _seed(svc, "r-same", KEPT, dist=FAR, **LINK)
    assert asyncio.run(_check(svc)) is True


def test_an_error_in_the_thread_is_never_done(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, "x" * 40)
    _seed_from_the_turn(svc, [GONE])

    def broken(*_a, **_k):
        raise RuntimeError("no match today")
    monkeypatch.setattr(memory_forgotten, "spans_in", broken)
    reply = chat_says(MONEY, A)
    assert "Done" not in reply and "couldn't reach my notes" in reply and _turns()[0] == TEACH, reply


# ── a capture still in flight when the forget runs ───────────────────────────────────────────────────────────────────────────────

def _race(svc, monkeypatch, late, reached, let_go, release: str):
    """Start ``late()`` (a capture that sets ``reached`` and then waits for ``let_go``), then the member's forget; ``release``: let the capture
    finish ``checked`` (the moment the rows-left check has answered), ``retracted`` (the moment the turn's words are erased) or ``walled``
    (as the check starts: the capture is past every wall, about to write). Returns ``(reply, the capture's result)``."""
    async def go():
        task = asyncio.create_task(late())
        await asyncio.wait_for(reached.wait(), 20)
        name = {"checked": "_rows_left_from_words", "retracted": "_erase_words"}.get(release)
        real = name and getattr(forget_topic, name)

        async def then_let_go(*a, **k):
            out = await real(*a, **k)
            let_go.set()
            await asyncio.wait_for(asyncio.shield(task), 20)
            return out
        if name is None:                                                 # let go by the clock: the forget is waiting for this very write
            asyncio.get_running_loop().call_later(0.1, let_go.set)
        else:
            monkeypatch.setattr(forget_topic, name, then_let_go)
        return await asyncio.wait_for(chat_forgets(MONEY, A), 30), await task
    return asyncio.run(go())


def _kept(svc) -> list:
    return [t for t, m in svc._col.rows.values() if m["status"] == "approved"]


def _digest(monkeypatch, reached, let_go):
    """The real digest of the turn, inside the scope chat gives a capture, held in its model call."""
    import memory_digest

    _patch_llm(monkeypatch, [{"type": "relationship", "fact": ROW}])
    client = memory_digest.httpx.AsyncClient
    answer = client.post

    async def post(self, *a, **k):
        reached.set()
        await let_go.wait()
        return await answer(self, *a, **k)
    monkeypatch.setattr(client, "post", post)

    async def late():
        with turn_forget.capture_scope(A, TEACH):
            return await memory_digest.run_turn_digest(A, TEACH, session_id="s")
    return late


@pytest.mark.parametrize("release", ["checked", "retracted"])
def test_a_capture_that_lands_during_the_forget_is_never_kept(svc, monkeypatch, release):
    turn_forget.note_user_turn(A, TEACH)
    reached, let_go = asyncio.Event(), asyncio.Event()
    reply, late = _race(svc, monkeypatch, _digest(monkeypatch, reached, let_go), reached, let_go, release)
    assert reply.startswith("Done — I've forgotten what you told me about that, so it won't be kept."), reply
    assert late["new"] == 0 and _kept(svc) == []
    assert "pinball" not in _packet(session="sess-later")


def test_control_the_same_capture_with_no_forget_is_kept(svc, monkeypatch):
    turn_forget.note_user_turn(A, TEACH)
    reached, let_go = asyncio.Event(), asyncio.Event()
    let_go.set()
    assert asyncio.run(_digest(monkeypatch, reached, let_go)())["new"] == 1 and _kept(svc) == [ROW]


def test_a_capture_already_writing_is_waited_for_and_seen(svc, monkeypatch):
    """It passed the wall before the forget began: the check waits for the write and finds its row, so nothing is called done."""
    turn_forget.note_user_turn(A, TEACH)
    reached, let_go = asyncio.Event(), asyncio.Event()
    real = svc._recent_paraphrase

    async def held(*a, **k):                                             # under the member's memory lock, every wall behind it
        reached.set()
        await let_go.wait()
        return await real(*a, **k)
    monkeypatch.setattr(svc, "_recent_paraphrase", held)

    async def late():
        with turn_forget.capture_scope(A, TEACH):
            return await svc.ingest(ROW, user_id=A, source="turn_digest", status="approved", source_excerpt=TEACH,
                                    user_turn_id=LINK["user_turn_id"])
    reply, ref = _race(svc, monkeypatch, late, reached, let_go, "walled")
    assert ref is not None and _kept(svc) == [ROW]
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply
    assert turn_forget._live(A, turn_forget._now(None)) == [] and _turns()[0] == TEACH      # nothing was changed: no wall is left


def test_an_edit_already_past_the_first_wall_is_refused_at_the_write(svc, monkeypatch):
    """The capture's other write: it supersedes an older row with what the turn said."""
    turn_forget.note_user_turn(A, TEACH)
    _seed(svc, "r-older", "User's aunt Corlessa collects teapots", dist=FAR)
    reached, let_go = asyncio.Event(), asyncio.Event()
    real = svc._authority_refuses

    async def held(*a, **k):
        reached.set()
        await let_go.wait()
        return await real(*a, **k)
    monkeypatch.setattr(svc, "_authority_refuses", held)

    async def late():
        with turn_forget.capture_scope(A, TEACH):
            return await svc.review("r-older", decision="edit", edits=ROW, actor="turn_digest", source_excerpt=TEACH, anchor_text=TEACH)
    reply, ref = _race(svc, monkeypatch, late, reached, let_go, "checked")
    assert reply.startswith("Done"), reply
    assert ref is None and _kept(svc) == ["User's aunt Corlessa collects teapots"]


def test_a_forget_that_changes_nothing_takes_only_its_own_wall_down(svc):
    turn_forget.note_user_turn(A, TEACH)
    turn_forget.note_user_turn(A, "a remark about the hedge")
    turn_forget.retract(A, turn_forget.previous_turn(A))                 # an earlier "forget that", still standing
    _seed(svc, "r-row", ROW, dist=NEAR, **LINK)
    assert chat_says(MONEY, A).startswith(forget_topic.CANT_TELL_REPLY)
    assert [e.h for e in turn_forget._live(A, turn_forget._now(None))] == [turn_forget.turn_hash("a remark about the hedge")]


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
