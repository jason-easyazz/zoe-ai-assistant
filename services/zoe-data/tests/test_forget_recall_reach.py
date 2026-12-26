"""A topic forget reaches the rows recall serves the member under other wording.

The live test (2026-12-06, a demo account, invented wording): "forget what I told you about my favourite tea" logged
``forget_topic found=0``, replied "Done - I've forgotten", and the tea (Earl Grey) was recalled in a fresh session. The topic forget
matched a row only when its TEXT held every topic word, while recall serves rows that name the fact another way: a digest paraphrase
in US spelling ("favorite"), a row that names only the VALUE ("User drinks Earl Grey"), a paraphrase whose own words are only in its
``source_excerpt``,
and the earlier value a correction superseded.

Every case runs the REAL ``forget_topic.forget`` against a REAL ``MemoryService`` over an in-memory collection, then reads back
through the real recall reads (the ranked prompt read, the recency read, the durable hop, the semantic search, the served-rows
read). Invented placeholder data only; no model, no network, no database (``ci_safe``).
"""
from __future__ import annotations

import asyncio
import datetime

import pytest

import forget_topic
import memory_service
import memory_tombstones
import turn_forget
from memory_service import MemoryService
from test_memory_authority import _Col
from test_value_correction_forget import forget_env  # noqa: F401  (a fixture: the topic forget's other stores, in memory)

pytestmark = pytest.mark.ci_safe

A = "member-forget-reach-a"
B = "member-forget-reach-b"
TOPIC = "my favourite tea"
SAID = "my favourite tea is earl grey"
CONTROL = "User's dog is named Teddy."


class _QCol(_Col):
    """``_Col`` plus deletes and an unranked ``query`` (every row, distance 0): enough for the real semantic-search filter."""

    def delete(self, *, ids):
        for i in ids:
            self.rows.pop(i, None)

    def query(self, *, n_results=10, where=None, include=None, **_kw):
        keys = [k for k in self.rows if where is None or __import__("test_memory_authority")._match(self.rows[k][1], where)]
        return {"ids": [keys], "documents": [[self.rows[k][0] for k in keys]],
                "metadatas": [[dict(self.rows[k][1]) for k in keys]], "distances": [[0.0 for _ in keys]]}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _meta(owner: str, **kw) -> dict:
    md = {"user_id": owner, "wing": owner, "status": "approved", "memory_type": "fact", "added_at": _now_iso(),
          "added_ts": datetime.datetime.now(datetime.timezone.utc).timestamp(), "confidence": 0.9,
          "authority": "user_stated", "origin": "voice_fact", "authority_basis": "explicit_source"}
    md.update(kw)
    return md


@pytest.fixture
def svc(monkeypatch, forget_env, tmp_path):  # noqa: F811
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "0")       # archive hides; the residue case below turns erasure on itself
    monkeypatch.delenv("ZOE_OS_LIST_SHADOW", raising=False)
    monkeypatch.setenv("ZOE_OS_SHADOW_DIR", str(tmp_path / "no-shadow"))
    s = MemoryService(data_dir="/nonexistent/zoe-test-forget-recall-reach")
    col = _QCol()
    s._collection = lambda: col

    async def no_audit(**_kw):
        return None

    async def opted_in(_uid):
        return False

    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    s._append_audit = no_audit
    s._run_sync = inline
    s._schedule_tick = lambda *a, **k: None
    monkeypatch.setattr(memory_service, "_user_opted_out", opted_in)
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: s)
    s._col = col
    forget_topic._RESUME.clear()
    yield s
    memory_tombstones.clear_all()
    forget_topic._RESUME.clear()


def _seed(svc, rid: str, text: str, owner: str = A, **kw) -> None:
    svc._col.rows[rid] = (text, _meta(owner, **kw))


def _served(svc, user: str = A) -> dict:
    """What every recall read hands ``user``, by reader."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return {
        "load_for_prompt": [r.text for r in asyncio.run(svc.load_for_prompt(user, limit=50))],
        "load_recent_for_prompt": [r.text for r in asyncio.run(svc.load_recent_for_prompt(user, window_s=86400, limit=50))],
        "load_durable_for_hop": [r.text for r in asyncio.run(svc.load_durable_for_hop(user))],
        "semantic_search": [r.text for r in svc._semantic_search(TOPIC, user, 10)],
        "visible_rows": [r.text for r in svc._visible_rows(user, now)],
    }


def _tea(texts) -> list:
    return [t for t in texts if any(w in t.lower() for w in ("tea", "earl", "grey", "lapsang", "bergamot"))]


# ── the table: every source recall can serve the fact from x the topic forget ─────────────────────────────────────────────────────
# (row id, row text, extra metadata, what the member SAID before - the evidence their own values come from)
SOURCES = {
    "own_verbatim": ("r-verbatim", SAID, {}, ()),
    "own_digest_us_spelling": ("r-us", "User's favorite tea is Earl Grey.", {"authority": "user_stated_derived"}, ()),
    "own_excerpt_only": ("r-excerpt", "User likes a black brew with bergamot.", {"source_excerpt": SAID}, ()),
    "own_pending": ("r-pending", "User's favourite tea is Earl Grey.", {"status": "pending"}, ()),
}


@pytest.mark.parametrize("case", sorted(SOURCES))
def test_after_a_topic_forget_no_recall_read_serves_the_topic(svc, case):
    rid, text, extra, said = SOURCES[case]
    _seed(svc, rid, text, A, **extra)
    _seed(svc, "r-control", CONTROL)
    for s in said:
        turn_forget.note_user_turn(A, s)
    if extra.get("status") != "pending":         # control: the instrument sees the row before the forget (a pending row is unserved)
        assert any(_tea(v) for v in _served(svc).values())
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    after = _served(svc)
    assert not any(_tea(v) for v in after.values()), (case, after)
    assert all(CONTROL in v for k, v in after.items() if k != "semantic_search" or v), after   # the rest of memory is untouched
    assert not res.store_down
    assert res.found == 1 and res.forgotten == 1 and forget_topic.reply(res, TOPIC).startswith("Done")
    assert svc._col.rows[rid][1]["status"] == "archived"


def test_the_corrected_pair_both_values_go_when_the_topic_is_forgotten(svc):
    """A correction leaves the old value superseded and the new one approved, plus the digest's paraphrase of each: all go."""
    _seed(svc, "r-old", SAID, status="superseded")
    _seed(svc, "r-new", "actually my favourite tea is lapsang souchong")
    _seed(svc, "r-digest-new", "User's favorite tea is Lapsang Souchong.", authority="user_stated_derived")
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.found == 3 and res.forgotten == 3, res
    assert {svc._col.rows[r][1]["status"] for r in ("r-old", "r-new", "r-digest-new")} == {"archived"}
    assert not any(_tea(v) for v in _served(svc).values())


def test_a_corrected_earlier_value_with_no_topic_word_goes_through_the_history_walk(svc):
    """"I drink lapsang souchong" was corrected by "actually my favourite tea is earl grey". The old row names no topic word and no
    value of the new one; only the supersession chain links it: the topic forget takes each found row's history."""
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 2 and not res.store_down, res
    assert svc._col.rows["r-old"][1]["status"] == "archived"
    assert svc._col.rows["r-control"][1]["status"] == "approved"


OLD_SAID = "I drink lapsang souchong every morning"


def _old_turn_world(svc, monkeypatch) -> list:
    """The corrected pair WITH the turns they came from: the old row's own sentence (no topic word) is indexed under its turn id and
    sits in the saved transcript. Returns the texts ``exact_words.forget_transcript`` (the saved transcript's off-record flag, what
    the night digest and idle consolidation honour) was handed."""
    import time

    import exact_words

    flagged: list = []

    async def flag(_uid, text):
        flagged.append(text)
        return 1

    monkeypatch.setattr(exact_words, "forget_transcript", flag)
    backend = exact_words.get_backend()
    asyncio.run(backend.add(A, "turn-old", time.time() - 86400, OLD_SAID, " i drink lapsang souchong every morning ", "chat"))
    asyncio.run(backend.add(A, "turn-new", time.time() - 3600, SAID, " my favourite tea is earl grey ", "chat"))
    asyncio.run(backend.add(A, "turn-control", time.time() - 60, "my dog is named teddy", " my dog is named teddy ", "chat"))
    asyncio.run(backend.add(B, "turn-b", time.time() - 60, OLD_SAID, " i drink lapsang souchong every morning ", "chat"))
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new",
          user_turn_id="turn-old", source_excerpt=OLD_SAID)
    _seed(svc, "r-new", SAID, supersedes_id="r-old", user_turn_id="turn-new", source_excerpt=SAID)
    _seed(svc, "r-control", CONTROL)
    return flagged


def _indexed(user: str, needle: str) -> list:
    import exact_words

    return asyncio.run(exact_words.get_backend().rows_matching(user, needle))


def test_a_topic_forget_erases_the_old_turn_behind_a_corrected_earlier_version(svc, monkeypatch):
    """Review thread on #2826 (forget_topic's words plan): the walk archived the corrected earlier version, but its SOURCE TURN ("I drink
    lapsang souchong every morning") holds no topic word, so the topic-matched words erase never reached it: the sentence stayed in
    the exact-words index (verbatim recall) and in the saved transcript the night digest mines, while the reply said Done. Now each
    row the forget takes has its own turn id, quote and text erased, as the row forget does. Another member's identical turn and
    the member's unrelated turn stay. Control: with the per-row step removed the old turn stays indexed and is never flagged."""
    flagged = _old_turn_world(svc, monkeypatch)
    assert _indexed(A, "lapsang")                                               # the instrument sees the old turn first
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 2 and not res.store_down, res
    assert forget_topic.reply(res, TOPIC).startswith("Done")
    assert _indexed(A, "lapsang") == [], "the old turn is still recallable word for word"
    assert any("lapsang" in t.lower() for t in flagged), flagged                # the saved transcript turn is taken off the record
    assert _indexed(A, "teddy") and _indexed(B, "lapsang")                      # nothing else of theirs, nothing of another member
    assert not any("teddy" in t.lower() for t in flagged)


def test_the_history_walk_is_what_takes_the_earlier_value(svc, monkeypatch):
    """Control for the test above: with the walk not consulted, the corrected earlier value stays."""
    import memory_space

    async def no_history(*_a, **_k):
        return []

    monkeypatch.setattr(memory_space, "chain_of", no_history)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert svc._col.rows["r-old"][1]["status"] == "superseded"


@pytest.mark.parametrize("where", ("chain_of", "history_index"))
def test_a_history_walk_that_cannot_complete_still_forgets_what_was_found_and_is_not_confirmed(svc, monkeypatch, where):
    """Forget reach never drops below the topic lookup's: an incomplete walk (a timed-out index, a broken chain) still archives
    the rows the lookup found, and the forget is NOT confirmed (``store_down``: never "Done"), so the member's repeat finishes it.
    Control: on the pre-fix code (the walk failing returned before any archive) ``r-new`` stays approved."""
    import memory_space

    async def broken(*_a, **_k):
        raise memory_space.ChainIncomplete("could not read")

    monkeypatch.setattr(memory_space, where, broken)
    _seed(svc, "r-new", SAID)
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert svc._col.rows["r-new"][1]["status"] == "archived", res
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert res.store_down and res.forgotten == 1, res
    assert forget_topic.reply(res, TOPIC) == ("I couldn't finish forgetting that just now. "
                                              "Until that's finished it could still come up - please tell me again in a moment.")
    assert not any(_tea(v) for v in _served(svc).values())


def test_the_cap_still_refuses_what_main_refused(svc):
    """More than ``MAX_ROWS`` rows hold the topic itself: refused, nothing touched, as on main."""
    for i in range(forget_topic.MAX_ROWS + 1):
        _seed(svc, f"r-topic-{i}", f"my favourite tea is earl grey, note {i}")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.too_many and res.forgotten == 0, res
    assert {m["status"] for _t, m in svc._col.rows.values()} == {"approved"}


def test_a_repeat_after_an_incomplete_walk_resumes_from_where_it_started(svc, monkeypatch):
    """Review item 2: the first forget's walk fails, so the corrected earlier value (linked only through the found row's history)
    stays. That found row is archived by then, so the repeat's lookup cannot find it; it must walk from it anyway. Control: on the
    code that forgot the starting point the earlier value stays superseded after the repeat."""
    import memory_space

    real, calls = memory_space.chain_of, []

    async def fails_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise memory_space.ChainIncomplete("could not read")
        return await real(*a, **k)

    monkeypatch.setattr(memory_space, "chain_of", fails_once)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    first = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert first.store_down and svc._col.rows["r-new"][1]["status"] == "archived"
    assert svc._col.rows["r-old"][1]["status"] == "superseded"
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert svc._col.rows["r-old"][1]["status"] == "archived", second
    assert not second.store_down
    assert not forget_topic._RESUME                                    # a complete walk drops the starting point


@pytest.mark.parametrize("erase", (False, True))
def test_a_repeat_after_a_restart_mid_walk_still_finishes_the_walk(svc, monkeypatch, erase):
    """Review thread on #2826 (forget_topic's resume state): the walk's resume points lived only in process (``_RESUME``). The first
    forget's history read fails; zoe-data restarts (``_RESUME`` is empty again); the starting row is archived by then, so the repeat's
    lookup cannot find it and the corrected earlier value, linked only through that row's history, stayed saved for good. Now the
    repeat also starts from the member's own rows an unfinished topic forget archived (their review note), so it finishes. With
    physical erase on, both rows then leave the store. Control: without ``_leftovers`` the earlier value stays superseded."""
    import memory_space

    erased = _physical_erase(svc, monkeypatch) if erase else None
    real, calls = memory_space.chain_of, []

    async def fails_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise memory_space.ChainIncomplete("could not read")
        return await real(*a, **k)

    monkeypatch.setattr(memory_space, "chain_of", fails_once)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    _seed(svc, "r-control", CONTROL)
    _seed(svc, "r-theirs", "Their favourite tea is Earl Grey.", B, status="archived", review_note="forget_topic")
    first = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert first.store_down and forget_topic.reply(first, TOPIC) == forget_topic.UNFINISHED_REPLY, first
    assert svc._col.rows["r-new"][1]["status"] == "archived" and svc._col.rows["r-old"][1]["status"] == "superseded"
    forget_topic._RESUME.clear()                                      # the restart: nothing in process survives
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not second.store_down, second
    assert forget_topic.reply(second, TOPIC).startswith("Done"), forget_topic.reply(second, TOPIC)
    if erase:
        assert "r-old" not in svc._col.rows and "r-new" not in svc._col.rows, sorted(svc._col.rows)
        assert set(erased) == {"r-old", "r-new"}, erased
    else:
        assert svc._col.rows["r-old"][1]["status"] == "archived", second
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert svc._col.rows["r-theirs"][1]["status"] == "archived"        # another member's archived row is never taken


def test_an_incomplete_walk_leaves_the_parked_plan_parked(svc, monkeypatch):
    """The plan is not finished on an incomplete walk (the replay and the repeat still have it); a complete one finishes it."""
    import memory_space
    import os_shadow

    oks = []

    class _Plan:
        has_failed = False

        def failed(self):
            self.has_failed = True

        def note_erase(self, **_k):
            pass

        async def ok(self):
            oks.append(1)

    class _WordsPlan(_Plan):          # a row's own words erase parks (and finishes) its own plan, as the row forget's does
        async def ok(self):
            pass

    async def plan_erase(*_a, **k):
        return _Plan() if "rows" in k else _WordsPlan()      # only the topic forget's own plan (its rows) is counted

    async def broken(*_a, **_k):
        raise memory_space.ChainIncomplete("could not read")

    real = memory_space.chain_of
    monkeypatch.setattr(os_shadow, "plan_erase", plan_erase)
    monkeypatch.setattr(memory_space, "chain_of", broken)
    _seed(svc, "r-new", SAID)
    assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down and oks == []
    monkeypatch.setattr(memory_space, "chain_of", real)
    _seed(svc, "r-two", "my favourite tea is earl grey again")
    asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert oks == [1]


def test_mains_own_store_down_reply_is_unchanged():
    """Only the incomplete-walk path (this PR's) says the new line; a store that could not be reached keeps main's wording."""
    assert forget_topic.reply(forget_topic.Result(store_down=True), TOPIC).startswith("I couldn't reach my notes just now")


def test_an_unreachable_store_never_promises_the_topic_wont_come_up(svc, monkeypatch):
    """Forget one-door Stage 0: the store-down reply used to say "I won't bring it up meanwhile", which nothing backs (the lookup did
    not even run). Driven through the real forget with the member's rows unreadable: not confirmed, and the reply says the topic
    could still come up until the forget has finished. Control: the same store readable forgets and says Done."""
    _seed(svc, "r-new", SAID)

    async def down(**_k):
        raise memory_service.MemoryServiceError("synthetic store down")

    real = svc.list_by_status
    monkeypatch.setattr(svc, "list_by_status", down)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    said = forget_topic.reply(res, TOPIC)
    assert res.store_down and svc._col.rows["r-new"][1]["status"] == "approved", res
    assert said.endswith("Until that's finished it could still come up - please tell me again in a moment."), said
    assert "won't bring it up" not in said
    monkeypatch.setattr(svc, "list_by_status", real)
    ok = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not ok.store_down and forget_topic.reply(ok, TOPIC).startswith("Done"), ok


def test_another_members_row_is_never_touched(svc):
    _seed(svc, "r-theirs", "Their favourite tea is Earl Grey.", B)
    _seed(svc, "r-mine", SAID)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 1 and svc._col.rows["r-theirs"][1]["status"] == "approved"


def test_a_twin_from_another_utterance_is_not_swept_with_the_topic(svc):
    """A row of the same member, saved a moment apart from a different turn, is another fact and stays."""
    _seed(svc, "r-tea", SAID, user_turn_id="turn-1")
    _seed(svc, "r-other", "User's dog is named Teddy.", user_turn_id="turn-2")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 1 and svc._col.rows["r-other"][1]["status"] == "approved"


def test_the_history_and_twin_scans_share_one_inline_allowance_and_run_off_the_loop(svc, monkeypatch):
    """Review blocker: each found row's twin scan ran ON the event loop over a SCAN_LIMIT listing (up to MAX_ROWS of them). Now the
    store is indexed once and every twin scan shares ONE ``TWIN_INLINE_WORK`` allowance (``memory_space.history_of``'s rule): past
    it, the scans run in worker threads. Measured by every ownership check (``_owns``: once per row a scan or the index looks at)
    made on the loop thread.
    Control run: with the per-row ``twins_of(..., strict=True)`` (no candidates, no shared allowance) this counted 600+ on the loop."""
    import threading

    import provenance_answers as pa

    for i in range(200):
        _seed(svc, f"r-filler-{i:03d}", f"User keeps invented note number {i} about the garden shed.")
    _seed(svc, "r-tea", SAID, user_turn_id="turn-1")
    _seed(svc, "r-digest", "User's favorite tea is Earl Grey.", user_turn_id="turn-1", authority="user_stated_derived")
    _seed(svc, "r-mint", "my favourite tea after dinner is peppermint", user_turn_id="turn-2")
    loop_thread, on_loop = threading.get_ident(), []
    real = pa._owns

    def owns(*a, **k):
        if threading.get_ident() == loop_thread:
            on_loop.append(1)
        return real(*a, **k)

    monkeypatch.setattr(pa, "_owns", owns)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert res.forgotten == 3 and not res.store_down, res
    assert len(on_loop) <= pa.TWIN_INLINE_WORK, len(on_loop)
    assert svc._col.rows["r-filler-000"][1]["status"] == "approved"


def test_spelling_alternatives_never_push_a_forget_main_did_over_the_cap(svc):
    """Review finding: the cap's own matcher used this PR's spelling alternatives, so rows main never matched ("favorite") counted
    toward ``MAX_ROWS``. One row says "favourite tea"; twelve say only "favorite tea". main matched ONE row and forgot it; the cap
    counts with main's groups exactly (``topic_groups(..., spellings=False)``), so the forget goes ahead and the "favorite" rows go
    on top - in the forget and in the notes pre-check (``_refusal``) alike. Control: with the cap on the wider groups both refuse."""
    _seed(svc, "r-topic", SAID)
    for i in range(forget_topic.MAX_ROWS):
        _seed(svc, f"r-us-{i}", f"User's favorite tea for invented occasion {i}.")
    _seed(svc, "r-control", CONTROL)
    assert asyncio.run(forget_topic._refusal(svc, A, TOPIC)) is None
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not res.too_many and res.forgotten == forget_topic.MAX_ROWS + 1, res
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def test_the_cap_groups_are_mains_groups():
    """``spellings=False`` is main's matcher: the US spelling is not in it; the default (the wider search) still has it."""
    assert forget_topic.topic_groups(TOPIC, spellings=False) == [frozenset({"favourite"}), frozenset({"tea"})]
    assert frozenset({"favourite", "favorite", "fave", "fav"}) in forget_topic.topic_groups(TOPIC)
    assert forget_topic.topic_groups("my mum's heart", spellings=False) == forget_topic.topic_groups("my mum's heart")


def _count_on_loop(monkeypatch, name: str, pred=lambda a: True) -> list:
    import threading

    loop_thread, hits = threading.get_ident(), []
    real = getattr(forget_topic, name)

    def spy(*a, **k):
        if threading.get_ident() == loop_thread and pred(a):
            hits.append(1)
        return real(*a, **k)

    monkeypatch.setattr(forget_topic, name, spy)
    return hits


def test_a_large_match_set_reads_its_rows_on_the_loop_only_within_the_allowance(svc, monkeypatch):
    """Review finding: the evidence for the value search (every found row's text) was gathered ON the loop before ``_spend``, and
    so were the walk's start lists, the offers' name keys and the plan's ids. Every per-row step of the forget now runs inside
    ``_spend`` under its one allowance: with many more found rows than that allowance, this module reads at most the allowance's
    worth of row texts on the loop thread; the same rows are forgotten. Control: the evidence gathered on the loop (the reviewed
    code) read every row's text on the loop thread."""
    import threading
    import sys
    import provenance_answers as pa
    from memory_service import MemoryRef

    loop_thread, reads = threading.get_ident(), []

    class _Counted(MemoryRef):
        def __getattribute__(self, name):
            if (name == "text" and threading.get_ident() == loop_thread
                    and sys._getframe(1).f_code.co_filename.endswith("forget_topic.py")):
                reads.append(1)
            return object.__getattribute__(self, name)

    real_list = svc.list_by_status

    async def counted(**kw):
        return [_Counted(r.id, r.text, r.metadata, r.score) for r in await real_list(**kw)]

    monkeypatch.setattr(svc, "list_by_status", counted)
    n = 3 * pa.TWIN_INLINE_WORK               # more than the allowance, within one batch (STEP_ROWS)
    _seed(svc, "r-said", SAID)
    for i in range(n):
        _seed(svc, f"r-value-{i:03d}", f"User's favorite tea is Earl Grey, invented note {i}.")   # found by the FIRST lookup
    _seed(svc, "r-control", CONTROL)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not res.too_many and res.forgotten == n + 1, res
    assert len(reads) <= pa.TWIN_INLINE_WORK + 2, len(reads)   # (the US spelling is not in main's cap count: not refused)
    assert svc._col.rows["r-value-000"][1]["status"] == "archived"
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def _seed_twin_history(svc) -> None:
    """A topic row whose earlier version (linked only by the correction) has a same-turn twin: the twin is reachable only by
    walking from a row the walk itself discovered (the earlier version)."""
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new",
          user_turn_id="turn-0")
    _seed(svc, "r-old-twin", "User drinks lapsang souchong each morning.", user_turn_id="turn-0")
    _seed(svc, "r-new", SAID, supersedes_id="r-old", user_turn_id="turn-1")
    _seed(svc, "r-control", CONTROL, user_turn_id="turn-9")


def test_the_walk_reaches_a_twin_of_a_row_it_discovered(svc):
    """The walk is a closure: the earlier version's own twin goes too. Control: walking only from the first rows found (the
    reviewed code) left ``r-old-twin`` approved."""
    _seed_twin_history(svc)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not res.store_down, res
    assert {svc._col.rows[r][1]["status"] for r in ("r-new", "r-old", "r-old-twin")} == {"archived"}
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def test_an_incomplete_walk_with_erase_on_keeps_its_resume_point_and_the_repeat_finishes(svc, monkeypatch):
    """Physical erase ON and the walk's work cap hit mid-walk (after the first round, before the discovered row is walked from):
    the found rows are archived, the one not yet walked from (``r-old``) is NOT erased (the walked ``r-new`` may be: its finds are
    all known), the reply is the unfinished one, and the repeat walks from them and reaches the
    rest; only then is it done, with every version erased. Control: erasing on the incomplete walk (the reviewed code) erased the
    resume point, so the repeat found nothing, said nothing was left, and ``r-old-twin`` stayed approved."""
    import memory_space

    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    erased: list = []

    async def erase_rows(user_id, ids, **_kw):        # the store's eraser, in memory: the rows leave the collection
        erased.append(list(ids))
        svc._col.delete(ids=list(ids))
        return {"physical": {"ok": True}}

    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    _seed_twin_history(svc)
    approved = sum(1 for _t, m in svc._col.rows.values() if m["status"] == "approved")
    real_limit = memory_space.TWIN_WORK_LIMIT
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", approved)       # round one (1 row) fits; round two (2 rows) does not
    first = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert first.store_down and forget_topic.reply(first, TOPIC) == forget_topic.UNFINISHED_REPLY, first
    assert svc._col.rows["r-old"][1]["status"] == "archived"        # hidden, still there to walk from
    assert svc._col.rows["r-old-twin"][1]["status"] == "approved"
    assert "r-old" not in {i for batch in erased for i in batch}, erased
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", real_limit)
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not second.store_down and forget_topic.reply(second, TOPIC) != forget_topic.UNFINISHED_REPLY, second
    assert not {"r-new", "r-old", "r-old-twin"} & set(svc._col.rows), sorted(svc._col.rows)
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert not forget_topic._RESUME


def test_the_lookup_and_its_dry_check_spend_the_shared_allowance_then_run_off_the_loop(svc, monkeypatch):
    """Review finding: the first lookup tested every row of every page (now also its ``source_excerpt``) ON the event loop, in the
    forget and in the notes pre-check (``_refusal``). Every row test now spends the one allowance and runs past it in a worker thread;
    the result is unchanged. Control: with ``_spend`` always on the loop this counted 300+ row tests on the loop thread."""
    import provenance_answers as pa

    for i in range(300):
        _seed(svc, f"r-filler-{i:03d}", f"User keeps invented note number {i} about the garden shed.")
    _seed(svc, "r-tea", SAID)
    on_loop = _count_on_loop(monkeypatch, "row_is_topic")
    assert asyncio.run(forget_topic._refusal(svc, A, TOPIC)) is None
    assert len(on_loop) <= pa.TWIN_INLINE_WORK, len(on_loop)
    on_loop.clear()
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert len(on_loop) <= pa.TWIN_INLINE_WORK, len(on_loop)
    assert not res.store_down and res.forgotten == 1, res
    assert svc._col.rows["r-filler-000"][1]["status"] == "approved"


def test_the_cap_count_spends_the_shared_allowance_and_still_counts_mains_matches(svc, monkeypatch):
    """Review finding: the cap count tokenised every wider-search match ON the loop (main's was ``len(rows)``). It now spends the
    allowance and runs past it in a worker thread, and still counts main's matches only: one topic row plus a hundred rows in the
    other spelling ("favorite") is not refused, and every row goes. Control: with ``_spend`` always on the loop every row's count ran on the loop thread."""
    import provenance_answers as pa

    _seed(svc, "r-topic", SAID)
    for i in range(100):
        _seed(svc, f"r-us-{i:03d}", f"User's favorite tea is Earl Grey, invented meal {i}.")
    on_loop = _count_on_loop(monkeypatch, "_base_match")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert len(on_loop) <= pa.TWIN_INLINE_WORK, len(on_loop)
    assert not res.too_many and res.forgotten == 101, res
    assert {m["status"] for _t, m in svc._col.rows.values()} == {"archived"}


def test_a_walk_bigger_than_the_work_cap_finishes_in_a_bounded_number_of_repeats(svc, monkeypatch):
    """Review finding: every repeat restarted the walk from all its rows with a fresh count, so a closure past ``TWIN_WORK_LIMIT``
    could never finish. The cap stays FIXED here (two rows of twin work per attempt; the history walk is charged too, so one row
    per attempt), the closure is six rows: each repeat continues where the last stopped, no row is walked (twin-scanned) twice,
    and it finishes; unfinished until then. Control: with the walked set not kept (every attempt restarting from every row) it never
    finished and walked ``r-new`` on every attempt."""
    import memory_space

    _seed(svc, "r-new", SAID, supersedes_id="r-v1", user_turn_id="turn-new")
    for i in range(1, 6):
        _seed(svc, f"r-v{i}", f"User drinks invented blend number {i} every morning.", status="superseded",
              superseded_by_id="r-new" if i == 1 else f"r-v{i - 1}", supersedes_id=f"r-v{i + 1}" if i < 5 else "",
              user_turn_id=f"turn-v{i}")
    _seed(svc, "r-control", CONTROL, user_turn_id="turn-9")
    approved = sum(1 for _t, m in svc._col.rows.values() if m["status"] == "approved")
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", 2 * approved)
    import provenance_answers

    real, walked = provenance_answers.twins_of, []

    async def spy(user_id, ref, **k):
        walked.append(ref.id)
        return await real(user_id, ref, **k)

    monkeypatch.setattr(provenance_answers, "twins_of", spy)
    replies = []
    for _attempt in range(10):
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
    assert not res.store_down, replies
    assert replies[0] == forget_topic.UNFINISHED_REPLY and len(replies) <= 6, replies
    assert len(walked) == len(set(walked)) == 6, walked
    assert {svc._col.rows[f"r-v{i}"][1]["status"] for i in range(1, 6)} == {"archived"}
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert not forget_topic._RESUME


def test_the_resume_point_is_kept_until_the_whole_forget_has_succeeded(svc, monkeypatch):
    """Review finding: a resumed walk that completed dropped its resume point BEFORE the derived-copy step and the archive; when the
    derived step then failed, the next request could not find the archived starting row and said done with the earlier version
    left. Now the state is dropped only once the whole forget succeeded: the failed attempt says it is unfinished, and the next
    one finishes. Control: dropping it right after a complete walk (the reviewed code) left ``r-old`` superseded."""
    import memory_forget_cascade
    import memory_space

    real_chain, calls = memory_space.chain_of, []

    async def fails_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise memory_space.ChainIncomplete("could not read")
        return await real_chain(*a, **k)

    monkeypatch.setattr(memory_space, "chain_of", fails_once)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down           # the walk did not complete: r-new archived
    real_derived = memory_forget_cascade.forget_derived

    async def derived_fails(*_a, **_k):
        return memory_forget_cascade.CascadeResult(failed=["derived_card"])

    monkeypatch.setattr(memory_forget_cascade, "forget_derived", derived_fails)
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))                  # the walk completes, the derived step fails
    assert second.store_down and forget_topic.reply(second, TOPIC) == forget_topic.UNFINISHED_REPLY, second
    assert forget_topic._RESUME
    monkeypatch.setattr(memory_forget_cascade, "forget_derived", real_derived)
    third = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not third.store_down, third
    assert svc._col.rows["r-old"][1]["status"] == "archived"
    assert not forget_topic._RESUME


def test_a_failed_ambient_erase_after_a_completed_walk_keeps_the_resume_point(svc, monkeypatch):
    """The ambient step (main's ambient keyword-index erase) is part of the WHOLE forget: a resumed walk that completes while the
    ambient erase fails keeps its resume point and says it is unfinished (never "Done"); the repeat finishes. Control: returning past
    the ambient failure (``ambient_down`` dropped from the not-confirmed check) dropped the resume point and said done."""
    import ambient_forget
    import memory_space

    real_chain, calls = memory_space.chain_of, []

    async def fails_once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise memory_space.ChainIncomplete("could not read")
        return await real_chain(*a, **k)

    monkeypatch.setattr(memory_space, "chain_of", fails_once)
    _seed(svc, "r-old", "User drinks lapsang souchong every morning.", status="superseded", superseded_by_id="r-new")
    _seed(svc, "r-new", SAID, supersedes_id="r-old")
    assert asyncio.run(forget_topic.forget(svc, A, TOPIC)).store_down           # the walk did not complete: r-new archived
    real_topic, real_ids = ambient_forget.erase_topic, ambient_forget.erase_ids

    async def ambient_down(*_a, **_k):
        raise RuntimeError("ambient store unreachable")

    monkeypatch.setattr(ambient_forget, "erase_topic", ambient_down)
    monkeypatch.setattr(ambient_forget, "erase_ids", ambient_down)
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))                  # the walk completes, the ambient erase fails
    assert second.store_down and forget_topic.reply(second, TOPIC) == forget_topic.UNFINISHED_REPLY, second
    assert forget_topic._RESUME
    monkeypatch.setattr(ambient_forget, "erase_topic", real_topic)
    monkeypatch.setattr(ambient_forget, "erase_ids", real_ids)
    third = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not third.store_down, third
    assert svc._col.rows["r-old"][1]["status"] == "archived"
    assert not forget_topic._RESUME


def test_the_same_turn_twin_filter_spends_the_shared_allowance(svc, monkeypatch):
    """Review finding: the twin scan ran off the loop but its result went through ``_same_utterance`` back ON the loop. It now runs
    inside the allowance (``_spend``). Control: with ``_spend`` always on the loop this counted thousands on the loop thread."""
    import provenance_answers as pa

    _seed(svc, "r-tea", SAID, user_turn_id="turn-1")
    for i in range(80):
        _seed(svc, f"r-twin-{i:03d}", f"User drinks earl grey tonight invented {i}.", user_turn_id="turn-1")
    on_loop = _count_on_loop(monkeypatch, "_same_utterance")
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert len(on_loop) <= pa.TWIN_INLINE_WORK, len(on_loop)
    assert not res.store_down and res.forgotten == 81, res


def _physical_erase(svc, monkeypatch) -> list:
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    erased: list = []

    async def erase_rows(user_id, ids, **_kw):        # the store's eraser, in memory: the rows leave the collection
        erased.extend(ids)
        svc._col.delete(ids=list(ids))
        return {"physical": {"ok": True}}

    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    return erased


def test_many_rows_go_downstream_one_batch_per_attempt(svc, monkeypatch):
    """Ruling 2026-12-20: one attempt hands at most ``STEP_ROWS`` rows to the correction clears, the derived-copy step and the value
    registry (and archives exactly those); the rest stay for the repeat, the reply is the unfinished line until every row has gone
    through, and no row is archived twice. 600 spelling-only rows (not in main's cap count): three attempts. Control: with the cap
    removed the first attempt passed all 600 rows downstream."""
    import memory_forget_cascade
    import memory_value_registry
    import value_correction

    seen = {"in_texts": [], "derived": [], "registry": []}
    real_in, real_derived, real_registry = (value_correction.forget_in_texts, memory_forget_cascade.forget_derived,
                                            memory_value_registry.erase_topic)

    def in_texts(user_id, texts):
        seen["in_texts"].append(len(list(texts)))
        return real_in(user_id, texts)

    async def derived(user_id, texts, **k):
        seen["derived"].append(len(list(texts)))
        return await real_derived(user_id, texts, **k)

    async def registry(user_id, **k):
        seen["registry"].append(len(list(k.get("row_ids") or ())))
        return await real_registry(user_id, **k)

    monkeypatch.setattr(value_correction, "forget_in_texts", in_texts)
    monkeypatch.setattr(memory_forget_cascade, "forget_derived", derived)
    monkeypatch.setattr(memory_value_registry, "erase_topic", registry)
    archived: list = []
    real_review = svc.review

    async def review(rid, **k):
        archived.append(rid)
        return await real_review(rid, **k)

    monkeypatch.setattr(svc, "review", review)
    n = 600
    for i in range(n):
        _seed(svc, f"r-us-{i:03d}", f"User's favorite tea is Earl Grey, invented cup {i}.")
    _seed(svc, "r-control", CONTROL)
    replies = []
    for _attempt in range(3):
        for k in seen:
            seen[k].clear()
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        assert seen["registry"] and max(seen["registry"]) <= 256, seen          # the ruling's STEP_ROWS
        assert max(seen["in_texts"]) <= 256 + 6 and max(seen["derived"]) <= 256 + 6, seen    # (+ at most _MAX_TURNS turns)
    assert replies[:2] == [forget_topic.UNFINISHED_REPLY] * 2 and replies[2].startswith("Done"), replies
    assert sorted(archived) == sorted(f"r-us-{i:03d}" for i in range(n)), (len(archived), len(set(archived)))
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert not forget_topic._RESUME


def test_mains_own_match_goes_in_the_first_batch(svc, monkeypatch):
    """Review: the batch took the first ``STEP_ROWS`` rows in lookup order, so 256 wider (spelling-only) matches listed first pushed
    the one row main's own matcher finds out of the first attempt. Main's matches now lead the batch: it is archived in attempt 1,
    the rest finish in attempt 2, every row archived once. Control: the batch in lookup order left ``r-main`` approved after
    attempt 1."""
    archived: list = []
    real_review = svc.review

    async def review(rid, **k):
        archived.append(rid)
        return await real_review(rid, **k)

    monkeypatch.setattr(svc, "review", review)
    for i in range(256):
        _seed(svc, f"r-us-{i:03d}", f"User's favorite tea is Earl Grey, invented pot {i}.")
    _seed(svc, "r-main", SAID, added_at="2020-01-01T00:00:00+00:00")     # the oldest: the lookup (newest first) lists it last
    first = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert forget_topic.reply(first, TOPIC) == forget_topic.UNFINISHED_REPLY, first
    assert svc._col.rows["r-main"][1]["status"] == "archived"
    second = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not second.store_down, second
    assert sorted(archived) == sorted(["r-main"] + [f"r-us-{i:03d}" for i in range(256)])


def _seed_ladder(svc, pairs: int) -> list:
    """A closure the walk can only take one row at a time: the topic row ``r-a`` supersedes ``r-p0``; each ``r-p{i}`` (superseded) has
    a same-turn approved twin ``r-q{i}``, which supersedes ``r-p{i+1}``. No row but ``r-a`` holds a topic word or value."""
    _seed(svc, "r-a", SAID, supersedes_id="r-p0", user_turn_id="turn-a")
    ids = ["r-a"]
    for i in range(pairs):
        _seed(svc, f"r-p{i}", f"User drinks invented blend {i} every morning.", status="superseded",
              superseded_by_id="r-a" if i == 0 else f"r-q{i - 1}", user_turn_id=f"turn-{i}")
        _seed(svc, f"r-q{i}", f"User drinks invented blend {i} each morning.", user_turn_id=f"turn-{i}",
              **({"supersedes_id": f"r-p{i + 1}"} if i + 1 < pairs else {}))
        ids += [f"r-p{i}", f"r-q{i}"]
    _seed(svc, "r-control", CONTROL, user_turn_id="turn-control")
    return ids


def test_a_closure_larger_than_the_known_cap_finishes_with_every_version_erased(svc, monkeypatch):
    """Ruling 2026-12-20: the known-rows cap never evicts an un-walked row (that was a false "done"). Cap 8, a 31-row closure, physical
    erase on, and a work cap of about a dozen walks per attempt: every attempt but the last says the unfinished line, the last says
    done, and every version is erased. Control: the old eviction (truncate the known set to the newest 8, no admission rule, hold
    every row of an unfinished walk) dropped walked rows that were archived but held, so "done" was said with them still stored."""
    import memory_space

    erased = _physical_erase(svc, monkeypatch)
    ids = _seed_ladder(svc, 15)
    monkeypatch.setattr(forget_topic, "RESUME_MAX_IDS", 8)
    approved = sum(1 for _t, m in svc._col.rows.values() if m["status"] == "approved")
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", 12 * approved)
    replies = []
    for _attempt in range(20):
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
        assert all(len(v["known"]) <= 8 for v in forget_topic._RESUME.values()), forget_topic._RESUME
    assert not res.store_down and len(replies) > 2, replies
    assert set(replies[:-1]) == {forget_topic.UNFINISHED_REPLY}, replies
    assert not set(ids) & set(svc._col.rows), sorted(set(ids) & set(svc._col.rows))
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert set(ids) <= set(erased)
    assert not forget_topic._RESUME


def test_a_member_delete_drops_the_members_resume_state():
    forget_topic._RESUME.clear()
    forget_topic._remember((A, ("tea",)), ["r-1"], set())
    forget_topic._remember((B, ("tea",)), ["r-2"], set())
    forget_topic.forget_user(A)
    assert list(forget_topic._RESUME) == [(B, ("tea",))]
    forget_topic._RESUME.clear()


def test_the_resume_state_is_bounded():
    """The per-topic bound is the walk's ADMISSION rule (``_admit_found``), never an eviction: storing drops no known id (an evicted
    un-walked id would be a version the repeat never walks). The number of topics stays bounded."""
    forget_topic._RESUME.clear()
    forget_topic._remember((A, ("tea",)), [f"r-{i}" for i in range(forget_topic.RESUME_MAX_IDS + 10)], set())
    assert len(forget_topic._RESUME[(A, ("tea",))]["known"]) == forget_topic.RESUME_MAX_IDS + 10
    have, order, frontier, rows, hidden = set(), [f"r-{i}" for i in range(forget_topic.RESUME_MAX_IDS - 1)], [], [], []
    two = [memory_service.MemoryRef(f"n-{i}", "invented", {"status": "approved"}) for i in range(2)]
    assert not forget_topic._admit_found(two, have, order, frontier, rows, hidden)       # all or none: none, nothing changed
    assert (have, frontier, rows, len(order)) == (set(), [], [], forget_topic.RESUME_MAX_IDS - 1)
    assert forget_topic._admit_found(two[:1], have, order, frontier, rows, hidden) and len(order) == forget_topic.RESUME_MAX_IDS
    for i in range(forget_topic.RESUME_MAX_KEYS + 5):
        forget_topic._remember((f"m-{i}", ("tea",)), ["r-1"], set())
    assert len(forget_topic._RESUME) == forget_topic.RESUME_MAX_KEYS
    forget_topic._RESUME.clear()


def test_discovered_hidden_history_goes_downstream_one_batch_per_attempt(svc, monkeypatch):
    """Review: every discovered archived or rejected history row went into the parked plan and the physical erase list with no
    ``STEP_ROWS`` cap. One cap now covers every row an attempt hands downstream (main's matches first, then the wider rows, then the
    hidden history); the rest stay known in ``_RESUME``. 300 archived duplicates of the topic row: no attempt parks, archives or erases
    more than 256 rows, all are erased, finished only at the end. Control: with the hidden rows uncapped the first attempt parked and
    erased 301 rows."""
    import os_shadow

    erased = _physical_erase(svc, monkeypatch)
    per_attempt = {"plan": [], "erase": [], "archive": []}
    real_plan, real_erase, real_review = os_shadow.plan_erase, svc.erase_rows, svc.review

    async def plan_erase(user_id, *, rows=(), words=None):
        per_attempt["plan"][-1] += len(list(rows))
        return await real_plan(user_id, rows=rows, words=words)

    async def erase_rows(user_id, ids, **k):
        per_attempt["erase"][-1] += len(list(ids))
        return await real_erase(user_id, ids, **k)

    async def review(rid, **k):
        per_attempt["archive"][-1] += 1
        return await real_review(rid, **k)

    monkeypatch.setattr(os_shadow, "plan_erase", plan_erase)
    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    monkeypatch.setattr(svc, "review", review)
    _seed(svc, "r-a", SAID)
    dup_ids = [f"r-dup-{i:03d}" for i in range(300)]
    for rid in dup_ids:
        _seed(svc, rid, f"User drinks invented blend {rid[-3:]}.", status="archived", duplicate_of="r-a")
    _seed(svc, "r-control", CONTROL)
    replies = []
    for _attempt in range(6):
        for k in per_attempt:
            per_attempt[k].append(0)
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
    assert max(per_attempt["plan"]) <= 256 and max(per_attempt["erase"]) <= 256, per_attempt
    assert max(per_attempt["archive"]) <= 256, per_attempt
    assert len(replies) > 1 and set(replies[:-1]) == {forget_topic.UNFINISHED_REPLY}, replies
    # the last attempt only erased archived rows (found 0): its reply is the finished one, never "nothing was changed". Control: the
    # reply before this fix said "I couldn't find anything saved about that, so nothing was changed."
    assert not res.store_down and res.found == 0 and replies[-1].startswith("Done"), replies
    assert set(dup_ids) | {"r-a"} <= set(erased)
    assert not (set(dup_ids) | {"r-a"}) & set(svc._col.rows)
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    assert not forget_topic._RESUME
    again = asyncio.run(forget_topic.forget(svc, A, TOPIC))      # truly nothing left: still says so
    # "nothing saved" has one producer now (#3156): the formatter says nothing for this result, and the producer, asked as
    # ``_general`` asks it, gives the sentence (nothing left names "favourite")
    assert forget_topic._nothing_found(again) and forget_topic.reply(again, TOPIC) == "", again
    assert asyncio.run(forget_topic.nothing_saved_reply(svc, A, TOPIC)) == (forget_topic.NOTHING_FOUND_REPLY, True)


def test_a_forget_already_begun_is_never_refused_midway(svc):
    """A forget can never be blocked: once an attempt has archived rows (``_RESUME`` holds the topic), main's 12-row refusal ("so I
    haven't forgotten any of it") would be false. Main's own matches grow past 12 between attempts: the repeat is not refused, it
    continues through the batches with the unfinished line, then done, every row archived. A FRESH forget over 12 main matches is
    still refused exactly as on main, by the forget and by the notes pre-check. Control: with the resume condition removed the
    second attempt was refused (too_many) with 256 rows already archived."""
    for i in range(300):
        _seed(svc, f"r-us-{i:03d}", f"User's favorite tea is Earl Grey, invented cup {i}.")
    first = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert forget_topic.reply(first, TOPIC) == forget_topic.UNFINISHED_REPLY and forget_topic._RESUME, first
    main_ids = [f"r-main-{i:02d}" for i in range(forget_topic.MAX_ROWS + 3)]
    for rid in main_ids:                                    # main's own matches, saved between the attempts: past main's cap
        _seed(svc, rid, f"{SAID}, invented mug {rid[-2:]}")
    assert asyncio.run(forget_topic._refusal(svc, A, TOPIC)) is None          # the notes pre-check does not refuse it either
    replies = []
    for _attempt in range(5):
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        assert not res.too_many, res
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
    assert set(replies[:-1]) <= {forget_topic.UNFINISHED_REPLY} and replies[-1].startswith("Done"), replies
    every = main_ids + [f"r-us-{i:03d}" for i in range(300)]
    assert {svc._col.rows[r][1]["status"] for r in every} == {"archived"}
    assert not forget_topic._RESUME
    fresh = [f"r-fresh-{i:02d}" for i in range(forget_topic.MAX_ROWS + 1)]   # a FRESH forget: refused as on main, nothing touched
    for rid in fresh:
        _seed(svc, rid, f"{SAID}, invented flask {rid[-2:]}")
    refused = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert refused.too_many and refused.found == forget_topic.MAX_ROWS + 1, refused
    assert asyncio.run(forget_topic._refusal(svc, A, TOPIC)).too_many
    assert {svc._col.rows[r][1]["status"] for r in fresh} == {"approved"}


def test_a_large_resume_reads_its_remembered_ids_on_the_loop_only_within_the_allowance(svc, monkeypatch):
    """Review: resuming scanned every remembered id (thousands, most already found) and admitted each read-back row ON the loop,
    outside the one allowance. Both now run in ``_spend``: with 2,000 remembered rows, at most the allowance's worth of that work
    runs on the loop thread; the result is unchanged. Control: with both run directly on the loop, 4,001 ids were handled there."""
    import threading
    import provenance_answers as pa

    loop_thread, on_loop = threading.get_ident(), []
    for name, size in (("_resume_todo", lambda a: len(a[0].get("known") or ())), ("_admit_resumed", lambda a: len(a[0]))):
        real = getattr(forget_topic, name)

        def spy(*a, _real=real, _size=size):
            if threading.get_ident() == loop_thread:
                on_loop.append(_size(a))
            return _real(*a)

        monkeypatch.setattr(forget_topic, name, spy)
    old = [f"r-old-{i:04d}" for i in range(2000)]
    for rid in old:
        _seed(svc, rid, f"User drinks invented blend {rid[-4:]}.", status="archived")
    _seed(svc, "r-tea", SAID)
    _seed(svc, "r-control", CONTROL)
    forget_topic._RESUME[(A, forget_topic._topic_key(forget_topic.topic_groups(TOPIC)))] = {"known": ["r-tea", *old],
                                                                                           "walked": list(old)}
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert sum(on_loop) <= pa.TWIN_INLINE_WORK, sum(on_loop)
    assert not res.store_down and forget_topic.reply(res, TOPIC).startswith("Done"), res
    assert svc._col.rows["r-tea"][1]["status"] == "archived"
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def test_rows_carried_from_an_earlier_forget_share_the_one_batch(svc, monkeypatch):
    """Review: the rows an earlier, unconfirmed forget hid (``turn_forget.unerased``) were added to the erase list AFTER the
    ``STEP_ROWS`` batch and skipped the held-row filter. They now fill the batch last and pass the same filter: no attempt hands
    the eraser more than 256 rows, the rest stay remembered, every row is erased over the attempts, then done. Control: with the
    carried rows appended uncapped, the first attempt erased 301 rows."""
    import collections

    erased = _physical_erase(svc, monkeypatch)
    per_attempt: list = []
    real_erase = svc.erase_rows

    async def erase_rows(user_id, ids, **k):
        per_attempt[-1] += len(list(ids))
        return await real_erase(user_id, ids, **k)

    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    carried = [f"r-carried-{i:03d}" for i in range(300)]
    for rid in carried:
        _seed(svc, rid, f"User keeps invented note {rid[-3:]}.", status="archived")
    monkeypatch.setattr(turn_forget, "_unerased", collections.OrderedDict({A: list(carried)}))
    _seed(svc, "r-tea", SAID)
    _seed(svc, "r-control", CONTROL)
    replies = []
    for _attempt in range(5):
        per_attempt.append(0)
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
    assert max(per_attempt) <= 256, per_attempt
    assert len(replies) > 1 and set(replies[:-1]) == {forget_topic.UNFINISHED_REPLY} and replies[-1].startswith("Done"), replies
    assert set(carried) | {"r-tea"} <= set(erased) and not turn_forget.unerased(A)
    assert svc._col.rows["r-control"][1]["status"] == "approved"
    # the held-row filter applies to carried rows too: a row the walk has not walked from is never erased early
    assert forget_topic._erase_list([], [], {"r-held"}, ["r-held", "r-free"]) == ["r-free"]


def test_a_shared_value_alone_never_takes_an_unrelated_row(svc, monkeypatch):
    """Review (PRRT_kwDOPZpkks7Gr0Ko): a row found only through a value extracted from the topic's own words had no proof it was
    about the topic: forgetting "my sister" took the value "doctor" from "my sister is a doctor" and archived and erased "My doctor
    treats my asthma", and such rows were not counted by the 12-row cap. The value-widened lookup is removed: a row goes when it
    holds the topic's words (text, retired quote, source excerpt) or is in a found row's history or saved turn (the walk). Here the
    same-turn paraphrase and the earlier version still go; the unrelated doctor rows (more than ``MAX_ROWS``) stay, untouched and
    not erased, and the forget is not refused. Control: the value-widened lookup archived and erased ``r-asthma``."""
    erased = _physical_erase(svc, monkeypatch)
    _seed(svc, "r-sis", "my sister is a doctor", user_turn_id="turn-s", supersedes_id="r-sis-old")
    _seed(svc, "r-sis-twin", "User's sibling works as a doctor.", user_turn_id="turn-s")
    _seed(svc, "r-sis-old", "User's sibling is a nurse.", status="superseded", superseded_by_id="r-sis", user_turn_id="turn-o")
    _seed(svc, "r-asthma", "My doctor treats my asthma.", user_turn_id="turn-a")
    others = [f"r-doc-{i:02d}" for i in range(forget_topic.MAX_ROWS + 1)]
    for i, rid in enumerate(others):
        _seed(svc, rid, f"User saw the doctor about invented errand {i}.", user_turn_id=f"turn-d{i}")
    res = asyncio.run(forget_topic.forget(svc, A, "my sister"))
    assert not res.too_many and not res.store_down, res
    assert forget_topic.reply(res, "my sister").startswith("Done"), res
    assert {"r-sis", "r-sis-twin", "r-sis-old"} <= set(erased), erased
    for rid in ["r-asthma", *others]:
        assert rid not in erased and svc._col.rows[rid][1]["status"] == "approved", rid


def _seed_long_history(svc, k: int) -> list:
    """The topic row ``r-a`` and ``k`` earlier versions linked one after another (no topic word in any of them)."""
    _seed(svc, "r-a", SAID, supersedes_id="r-v0", user_turn_id="turn-a")
    ids = ["r-a"]
    for i in range(k):
        _seed(svc, f"r-v{i}", f"User drinks invented blend {i} every morning.", status="superseded",
              superseded_by_id="r-a" if i == 0 else f"r-v{i - 1}", user_turn_id=f"turn-v{i}",
              **({"supersedes_id": f"r-v{i + 1}"} if i + 1 < k else {}))
        ids.append(f"r-v{i}")
    _seed(svc, "r-control", CONTROL, user_turn_id="turn-control")
    return ids


def test_one_history_walk_per_connected_history(svc, monkeypatch):
    """Review: every walked row called ``chain_of``, which walks that row's WHOLE connected history again, so a history of k rows
    cost about k x k of traversal on the loop. A row already in a returned history skips it (only its twin scan runs): a history of
    30 versions is walked once, and every version is still forgotten. Control: the old loop walked it 31 times."""
    import memory_space

    calls: list = []
    real = memory_space._walk

    async def walk(*a, **k):
        calls.append(1)
        return await real(*a, **k)

    monkeypatch.setattr(memory_space, "_walk", walk)
    ids = _seed_long_history(svc, 30)
    res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
    assert not res.store_down and len(calls) == 1, (res, len(calls))
    assert {svc._col.rows[r][1]["status"] for r in ids} == {"archived"}
    assert svc._col.rows["r-control"][1]["status"] == "approved"


def test_a_history_walk_is_charged_to_the_attempts_work_cap(svc, monkeypatch):
    """The history traversal counts toward the attempt's work cap (``TWIN_WORK_LIMIT``), not only the twin scans: a history the
    twin work alone would let through in one attempt now ends it unfinished, and the repeats finish it with every version
    forgotten, the unfinished line until then. Control: uncharged, the first attempt walked all 31 rows and said done."""
    import memory_space

    ids = _seed_long_history(svc, 30)
    approved = sum(1 for _t, m in svc._col.rows.values() if m["status"] == "approved")
    monkeypatch.setattr(memory_space, "TWIN_WORK_LIMIT", 35 * approved)     # 31 rows of twin work fit; plus the history do not
    replies = []
    for _attempt in range(10):
        res = asyncio.run(forget_topic.forget(svc, A, TOPIC))
        replies.append(forget_topic.reply(res, TOPIC))
        if not res.store_down:
            break
    assert len(replies) > 1 and set(replies[:-1]) == {forget_topic.UNFINISHED_REPLY}, replies
    assert replies[-1] != forget_topic.UNFINISHED_REPLY, replies
    assert {svc._col.rows[r][1]["status"] for r in ids} == {"archived"}
    assert not forget_topic._RESUME
