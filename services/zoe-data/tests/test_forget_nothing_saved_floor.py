"""A forget that matched nothing never says "nothing saved" while the member's own rows name what they named (#3156).

The class (invented wording): a member said "my neighbour Orlith is secretly saving for a wooden boat"; the capture stored it in
Zoe's words; next turn "forget what I said about Orlith saving up" routed as an ENTITY forget of the whole phrase, the strict
whole-phrase match found nothing, recall served nothing near those words (a squared-L2 distance past ``recall_gate.SIM_BEST``),
and the reply was "I don't have anything saved about Orlith saving up" - false, the row was still stored and served.

Pinned here (``forget_topic.nothing_saved_floor``): when no row matched and recall serves nothing near, a not-forgotten row of the
member's own (or a recent turn of theirs) that names the LEADING part of the words ("Orlith", "neighbour") turns the reply into one
fixed sentence - she could not tell which memory, nothing was removed. Nothing is deleted, nothing is
quoted. Every "nothing saved" reply of the chat forget is in one inventory, so a new one cannot skip the floor.

Every behaviour case drives the real typed path (``intent_router.detect_intent`` -> ``execute_intent``) against a real
``MemoryService`` over the in-memory collection of ``test_forget_reworded_entity`` (search distances set per row). Invented names.
"""
from __future__ import annotations

import ast
import asyncio
import os
import pathlib
import re
import threading
import time

import pytest

import forget_topic
import intent_router
import memory_forgotten
import memory_service
import turn_forget
from test_forget_reworded_entity import FAR, _seed, _status, svc  # noqa: F401  (svc: fixture)
from test_value_correction_forget import forget_env  # noqa: F401  (fixture)

pytestmark = pytest.mark.ci_safe

A = "member-fx-reworded-a"
B = "member-fx-reworded-b"
SAID = "my neighbour Orlith is secretly saving for a wooden boat"
STORED = "User's neighbour Orlith is secretly saving for a wooden boat"
#: names Orlith and shares no other word with the forget
BEES = "User's neighbour Orlith keeps bees on the shed roof"
ASK = "forget what I said about Orlith saving up"
ENTITY_NOTHING = "I don't have anything saved about Orlith saving up."
TOPIC_NOTHING = "I couldn't find anything saved about that, so nothing was changed."
LEDGER_SALT = "unit-test-floor-ledger-salt-0123456789"


def _say(text: str, user: str = A) -> str:
    intent = intent_router.detect_intent(text, log_miss=False, user_id=user)
    assert intent is not None and intent.name == "memory_forget_entity", intent
    return asyncio.run(intent_router.execute_intent(intent, user))


def _quotes_nothing(reply: str) -> bool:
    return not any(w in reply.lower() for w in ("boat", "wooden", "secretly", "library", "bees", "shed"))


# ── the reproduction: the entity path ─────────────────────────────────────────────────────────────────────────────────────────────

def test_the_reworded_entity_forget_says_it_cannot_tell_and_removes_nothing(svc):
    _seed(svc, "r-boat", BEES, dist=FAR)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY), reply
    assert "anything saved" not in reply and _quotes_nothing(reply), reply
    assert _status(svc, "r-boat") == "approved"                       # nothing deleted on that alone


@pytest.mark.parametrize("line", [forget_topic.CANT_TELL_REPLY, forget_topic.CLOSE_REPLY])
def test_neither_fixed_sentence_sends_anyone_to_a_page(line):
    """The page's section is hidden unless a flag is on, needs a sign-in, and has no Forget on a fact listed under a person: not true for everyone."""
    assert "page" not in line.lower() and "What Zoe knows" not in line and '"' not in line
    assert line.endswith("Tell me again with the words you used when you told me.") and len(line) < 160


def test_nothing_naming_the_word_still_says_nothing_saved(svc):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)      # the control: no row names Orlith
    assert _say(ASK).startswith(ENTITY_NOTHING)
    assert _status(svc, "r-job") == "approved"


# ── the topic path's nothing-found reply follows the same floor ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ask", ["forget what I said about my neighbour saving up", "forget that Orlith is saving up for a boat"])
def test_the_topic_forget_that_matched_nothing_says_it_cannot_tell(svc, ask):
    _seed(svc, "r-boat", STORED, dist=FAR, source_excerpt=SAID)
    reply = _say(ask)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and _quotes_nothing(reply), reply
    assert _status(svc, "r-boat") == "approved"


@pytest.mark.parametrize("ask", ["forget what I said about my neighbour saving up", "forget that Orlith is saving up for a boat"])
def test_the_topic_control_with_nothing_naming_it_still_finds_nothing(svc, ask):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _say(ask).startswith(TOPIC_NOTHING)


# ── owner scope and the forget walls ──────────────────────────────────────────────────────────────────────────────────────────────

def test_another_members_row_never_counts(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family", source_excerpt=SAID)
    assert _say(ASK).startswith(ENTITY_NOTHING)
    assert _status(svc, "r-b-boat") == "approved"


def test_the_members_own_row_is_the_control_for_owner_scope(svc):
    _seed(svc, "r-b-boat", STORED, owner=B, dist=FAR, visibility="family")
    _seed(svc, "r-a-boat", BEES, owner=A, dist=FAR)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


def test_a_row_naming_something_already_forgotten_never_counts(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    asyncio.run(memory_forgotten.add(A, "Orlith"))                     # forgotten earlier; this row was left behind
    _seed(svc, "r-left", BEES, dist=FAR)
    assert _say(ASK).startswith(ENTITY_NOTHING)


def test_the_same_row_without_the_ledger_entry_is_the_control(svc, monkeypatch):
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    _seed(svc, "r-left", BEES, dist=FAR)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


# ── every status a forget reaches: approved, pending, disputed, superseded (review of 5d3563698) ──────────────────────────────────

@pytest.mark.parametrize("status", ["pending", "disputed", "superseded"])
def test_the_lead_named_only_in_a_non_approved_row_is_never_nothing_saved(svc, status):
    _seed(svc, "r-bees", BEES, dist=FAR, status=status)
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and "anything saved" not in reply, reply
    assert _status(svc, "r-bees") == status                               # nothing changed


@pytest.mark.parametrize("status", ["pending", "disputed"])
def test_another_members_non_approved_row_never_counts(svc, status):
    _seed(svc, "r-b-bees", BEES, owner=B, dist=FAR, status=status)
    assert _say(ASK).startswith(ENTITY_NOTHING)


@pytest.mark.parametrize("status", ["approved", "pending", "disputed", "superseded"])
def test_a_failed_read_of_any_status_is_never_nothing_saved(svc, monkeypatch, status):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)        # nothing names Orlith: a healthy read says "nothing saved"
    for method in ("list_by_status", "list_own_by_status_strict"):        # the entity lookup's read, and the floor's own
        real = getattr(svc, method)

        async def flaky(*a, _real=real, **k):
            if k.get("status") == status:
                raise memory_service.MemoryServiceError(f"{status} unreadable")
            return await _real(*a, **k)

        monkeypatch.setattr(svc, method, flaky)
    reply = _say(ASK)
    assert "anything saved" not in reply and "couldn't" in reply, reply
    if status in ("pending", "disputed"):                                 # read by the floor alone: its "couldn't check" reply
        assert reply.startswith(forget_topic.RECALL_UNREADABLE), reply


@pytest.mark.parametrize("status", ["approved", "pending", "disputed", "superseded"])
def test_a_failed_read_wins_over_a_turn_that_names_the_lead(svc, monkeypatch, status):
    """Every status is read before a reply is chosen: a turn naming Orlith never covers up a read that failed (review of 93d399a3d).
    Control: ``test_a_recent_turn_with_nothing_stored_yet_cannot_tell`` (the same turn, healthy reads: the can't-tell sentence)."""
    turn_forget.note_user_turn(A, SAID)
    real = svc.list_own_by_status_strict                                      # the floor's own read; the entity lookup stays healthy

    async def flaky(**k):
        if k.get("status") == status:
            raise memory_service.MemoryServiceError(f"{status} unreadable")
        return await real(**k)

    monkeypatch.setattr(svc, "list_own_by_status_strict", flaky)
    assert _say(ASK).startswith(forget_topic.RECALL_UNREADABLE)


def test_a_healthy_read_of_every_status_is_the_control(svc):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _say(ASK).startswith(ENTITY_NOTHING)


# ── the floor's read is the member's OWN rows, owner in the query (review of 3129949f1) ─────────────────────────────────────────

def _spy_reads(svc, monkeypatch) -> list:
    """Every row the store RETURNED to a ``get`` (metadata copies), recorded at the collection: what was read, not what was said."""
    seen: list = []
    real = svc._col.get

    def get(**kw):
        out = real(**kw)
        seen.extend(dict(m) for m in out.get("metadatas") or [])
        return out

    monkeypatch.setattr(svc._col, "get", get)
    return seen


class _Ledger(memory_forgotten.MemoryBackend):
    """The in-memory ledger, counting its reads; ``down``: every read fails (writes still work)."""

    def __init__(self, down: bool = False) -> None:
        super().__init__()
        self.reads, self.down = [], down

    async def active_hashes(self, user_id, now_iso):
        self.reads.append(user_id)
        if self.down:
            raise RuntimeError("ledger unreadable")
        return await super().active_hashes(user_id, now_iso)


def _ledger(monkeypatch, down: bool = False) -> _Ledger:
    monkeypatch.setenv(memory_forgotten.SALT_ENV, LEDGER_SALT)
    ledger = _Ledger(down)
    memory_forgotten.set_backend(ledger)
    memory_forgotten.reset_state()
    return ledger


def test_another_members_row_in_the_requesters_wing_is_never_read_by_the_floor(svc, monkeypatch):
    """The four status reads and the ledger read all HAPPEN (counted), and none returns that row."""
    _seed(svc, "r-b-in-a-wing", BEES, owner=B, wing=A, dist=FAR, status="pending")
    _seed(svc, "r-a-job", "Pellam works at the library", dist=FAR)            # A's own row: the reads do return something
    ledger, seen, asked, real = _ledger(monkeypatch), _spy_reads(svc, monkeypatch), [], svc._col.get
    monkeypatch.setattr(svc._col, "get", lambda **kw: (asked.append(kw["where"]), real(**kw))[1])
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == ""
    assert asked == [{"$and": [{"user_id": A}, {"status": st}]} for st in ("approved", "pending", "disputed", "superseded")], asked
    assert ledger.reads == [A]
    assert [m.get("user_id") for m in seen] == [A], seen                      # A's row, and never B's


# ── an older row with a blank owner: nothing is ruled out until the owner backfill is done (review of 50af4d69f) ─────────────────

@pytest.fixture(autouse=True)
def palace(tmp_path, monkeypatch) -> pathlib.Path:
    """The data directory the backfill's marker helpers read: this test's own, empty (never the box's). v1 ran long ago."""
    import zoe_agent

    monkeypatch.setattr(zoe_agent, "_MEMPALACE_DATA", str(tmp_path))
    (tmp_path / os.path.basename(zoe_agent._MIGRATION_DONE_FLAG)).write_text("v1")
    return tmp_path


def _completed_pass(palace: pathlib.Path) -> pathlib.Path:
    """An earlier start's REAL v2 pass over an empty store: it writes the marker itself. Then a restart with the provenance answers off:
    the chain is registered only, so the in-process bool stays False."""
    import zoe_agent

    class Empty:
        def get(self, **_k):
            return {"ids": [], "metadatas": []}
    assert zoe_agent.backfill_owner_user_id(data_dir=str(palace), col=Empty(), member_ids=[A, B]) == 0
    memory_service.mark_owner_backfill_done(False)

    async def runner():
        raise AssertionError("the floor started the backfill")
    memory_service.set_owner_backfill_runner(runner)
    return palace / zoe_agent._OWNER_BACKFILL_DONE


def _backfill(monkeypatch, state: str) -> None:
    """The one-time owner backfill in ``state``, through ``memory_service``'s own functions."""
    async def running():
        await asyncio.sleep(3600)

    async def failing():
        raise RuntimeError("the store went away")

    def broken():
        raise RuntimeError("no state")
    memory_service.mark_owner_backfill_done(state == "done")
    if state in ("running", "failed"):
        memory_service.set_owner_backfill_runner(running if state == "running" else failing)
    if state == "failed":
        assert asyncio.run(memory_service.await_owner_backfill()) is False      # it ran and failed: now backing off
    if state == "error":
        monkeypatch.setattr(memory_service, "owner_backfill_done", broken)


def _seed_legacy(svc) -> None:
    """A row from before owners were stored: A's by its wing alone, naming the lead, and far from the asked words in recall."""
    _seed(svc, "r-legacy", BEES, dist=FAR)
    svc._col.rows["r-legacy"][1]["user_id"] = ""


_ASKS = [ASK, "forget what I told you about the kayak fund"]


@pytest.mark.parametrize("ask", _ASKS, ids=["entity", "topic"])
@pytest.mark.parametrize("state", ["running", "failed", "unknown", "error"])
def test_until_the_owner_backfill_is_done_it_says_it_could_not_check(svc, monkeypatch, state, ask):
    _seed_legacy(svc)
    _backfill(monkeypatch, state)
    reply = _say(ask)
    assert reply.startswith(forget_topic.RECALL_UNREADABLE) and "anything saved" not in reply, reply
    assert _quotes_nothing(reply) and _status(svc, "r-legacy") == "approved"


def test_not_done_also_comes_before_cannot_tell(svc, monkeypatch):
    _seed(svc, "r-bees", BEES, dist=FAR)                                       # A's own, owned row names the lead
    _backfill(monkeypatch, "unknown")
    assert _say(ASK).startswith(forget_topic.RECALL_UNREADABLE)
    _backfill(monkeypatch, "done")
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


@pytest.mark.parametrize("ask,nothing", list(zip(_ASKS, [ENTITY_NOTHING, TOPIC_NOTHING])), ids=["entity", "topic"])
def test_once_it_is_done_nothing_saved_is_said_as_before(svc, monkeypatch, ask, nothing):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    _backfill(monkeypatch, "done")
    assert _say(ask).startswith(nothing)


@pytest.mark.parametrize("ask", _ASKS, ids=["entity", "topic"])
def test_the_floor_never_starts_or_waits_for_the_backfill(svc, ask):
    """The backfill is a WRITER that start-up only registers while the provenance answers are off: a reply must not switch it on."""
    called = []

    async def runner():
        called.append(1)
        return True
    _seed_legacy(svc)
    memory_service.mark_owner_backfill_done(False)
    memory_service.set_owner_backfill_runner(runner)
    assert _say(ask).startswith(forget_topic.RECALL_UNREADABLE)
    assert called == [] and memory_service._OWNER_BACKFILL_TASK is None and not memory_service.owner_backfill_done()
    assert asyncio.run(memory_service.await_owner_backfill()) and called == [1]     # the control: that runner was there to be started


@pytest.mark.parametrize("ask,nothing", list(zip(_ASKS, [ENTITY_NOTHING, TOPIC_NOTHING])), ids=["entity", "topic"])
def test_flag_off_with_a_current_marker_says_nothing_saved_as_on_main(svc, palace, ask, nothing):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _completed_pass(palace).is_file()
    assert _say(ask).startswith(nothing)
    assert not memory_service.owner_backfill_done() and memory_service._OWNER_BACKFILL_TASK is None      # read, never started


def test_flag_off_with_a_current_marker_still_cannot_tell_when_a_row_names_it(svc, palace):
    _seed(svc, "r-bees", BEES, dist=FAR)
    _completed_pass(palace)
    assert _say(ASK).startswith(forget_topic.CANT_TELL_REPLY)


@pytest.mark.parametrize("ask", _ASKS, ids=["entity", "topic"])
@pytest.mark.parametrize("how", ["missing", "v1-ran-since", "v1-flag-gone", "no-member-ids", "check-raises", "unreadable"])
def test_flag_off_without_a_marker_it_can_trust_says_it_could_not_check(svc, palace, monkeypatch, how, ask):
    import zoe_agent

    _seed_legacy(svc)
    marker = _completed_pass(palace)
    v1 = palace / os.path.basename(zoe_agent._MIGRATION_DONE_FLAG)
    if how == "missing":
        marker.unlink()
    elif how == "v1-ran-since":                 # v1 re-tagged rows after the pass: they may have no owner
        v1.write_text("v1 ran again")
    elif how == "v1-flag-gone":
        v1.unlink()
    elif how == "no-member-ids":                # a marker from before the pass knew the member ids: the chain would run again
        marker.write_text("".join(ln for ln in marker.read_text().splitlines(True) if ln.strip() != zoe_agent._OWNER_CANON_LINE))
    elif how == "check-raises":
        def broken(*_a, **_k):
            raise RuntimeError("no answer")
        monkeypatch.setattr(zoe_agent, "owner_backfill_marker_stale", broken)
    else:
        marker.unlink()
        marker.mkdir()                          # opening it fails
    assert _say(ask).startswith(forget_topic.RECALL_UNREADABLE)
    assert _status(svc, "r-legacy") == "approved" and memory_service._OWNER_BACKFILL_TASK is None


def _backfill_refs(source: str) -> set:
    """Every ``*owner_backfill*`` / ``*backfill_owner*`` name the module uses in any way (a name, an attribute, an import, a ``getattr`` string). Pure."""
    tree = ast.parse(source)
    docs = _docstrings(tree)
    used = {getattr(n, "id", None) or getattr(n, "attr", None) or (n.name if isinstance(n, ast.alias) else None)
            or (n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.isidentifier() and id(n) not in docs else None)
            for n in ast.walk(tree)}
    return {u for u in used if u and ("owner_backfill" in u.lower() or "backfill_owner" in u.lower())}


def test_the_forget_module_only_reads_the_backfill_state():
    src = (_HERE / "forget_topic.py").read_text()
    assert _backfill_refs(src) == {"owner_backfill_done", "owner_backfill_marker_current"}
    for planted in ("_ms.start_owner_backfill()", "from memory_service import await_owner_backfill", "getattr(_ms, 'start_owner_backfill')()",
                    "zoe_agent.backfill_owner_user_id()"):
        assert len(_backfill_refs(src + "\n" + planted)) == 3, planted


def test_the_check_itself_reads_no_row(svc, monkeypatch):
    """Not done: the floor reads nothing at all, by owner or by wing, so no other member's row can be seen by the check."""
    _seed(svc, "r-b-in-a-wing", BEES, owner=B, wing=A, dist=FAR)
    _backfill(monkeypatch, "unknown")
    seen = _spy_reads(svc, monkeypatch)
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.RECALL_UNREADABLE
    assert seen == []


# ── the forget ledger is read whether or not anything matches (review of 40054556b) ───────────────────────────────────────────────

@pytest.mark.parametrize("topic", ["all of the things", "the kayak fund"], ids=["empty-lead", "unmatched-lead"])
def test_a_ledger_that_cannot_be_read_is_never_nothing_saved(svc, monkeypatch, topic):
    ledger = _ledger(monkeypatch, down=True)
    assert asyncio.run(forget_topic.execute(A, topic)).startswith(forget_topic.RECALL_UNREADABLE)
    assert ledger.reads                                                       # it was asked, and it failed


@pytest.mark.parametrize("topic", ["all of the things", "the kayak fund"], ids=["empty-lead", "unmatched-lead"])
def test_a_healthy_ledger_is_the_control(svc, monkeypatch, topic):
    ledger = _ledger(monkeypatch)
    assert asyncio.run(forget_topic.execute(A, topic)).startswith(TOPIC_NOTHING)
    assert ledger.reads


def test_the_wide_read_does_return_that_row_which_is_the_control(svc, monkeypatch):
    _seed(svc, "r-b-in-a-wing", BEES, owner=B, wing=A, dist=FAR, status="pending")
    seen = _spy_reads(svc, monkeypatch)
    asyncio.run(svc.list_by_status(user_id=A, status="pending", strict=True))
    assert any(m.get("user_id") == B for m in seen)                           # the user_id OR wing read reaches it


def test_the_members_own_pending_row_is_read_by_the_floor(svc, monkeypatch):
    _seed(svc, "r-a-pending", BEES, dist=FAR, status="pending")
    seen = _spy_reads(svc, monkeypatch)
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.CANT_TELL_REPLY
    assert any(m.get("user_id") == A for m in seen)


# ── the forgotten-row check runs off the event loop and stops at the first survivor (review of 3bcab2162) ─────────────────────────

FILLER = "the shed roof and the long hedge by the lane near the old mill were painted green in spring and looked after all summer "
#: names the lead, about 400 characters, and names Marlo, who is forgotten
GONE = "User's neighbour Orlith keeps bees with Marlo; " + FILLER * 3
KEPT = "User's neighbour Orlith keeps bees; " + FILLER * 3


def _forget_marlo(monkeypatch) -> None:
    _ledger(monkeypatch)
    asyncio.run(memory_forgotten.add(A, "Marlo"))


def _refs(texts) -> list:
    return [memory_service.MemoryRef(id=f"r{i}", text=t, metadata={"user_id": A, "status": "approved"}) for i, t in enumerate(texts)]


def test_five_hundred_long_rows_never_hold_the_event_loop(svc, monkeypatch):
    """The voice path shares the loop. The worst case: every row names the lead and none survives, so all 500 are checked. The bound is
    0.3 s: about a quarter of the 1.27 s measured before the fix, and far above the few milliseconds a worker thread's turns with the
    interpreter lock cost, so a loaded CI box does not trip it. The thread check below is the exact half."""
    _forget_marlo(monkeypatch)
    for i in range(500):
        _seed(svc, f"r-{i:03d}", GONE, dist=FAR)
    where, real = set(), memory_forgotten.spans_in
    monkeypatch.setattr(memory_forgotten, "spans_in", lambda *a, **k: (where.add(threading.get_ident()), real(*a, **k))[1])

    async def go():
        gaps, stop, loop_thread = [], False, threading.get_ident()

        async def tick():
            last = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.002)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now
        probe = asyncio.create_task(tick())
        await asyncio.sleep(0.02)
        said = await forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")
        stop = True
        await probe
        return said, max(gaps), loop_thread
    said, lag, loop_thread = asyncio.run(go())
    print(f"loop lag {lag * 1000:.0f} ms")
    assert said == ""                                                         # all 500 name somebody forgotten
    assert where and loop_thread not in where
    assert lag < 0.3, lag


@pytest.mark.parametrize("texts", [[KEPT] + [GONE] * 49, [GONE] * 49 + [KEPT], [GONE] * 20 + [KEPT] + [GONE] * 20, [GONE] * 50, [KEPT], []],
                         ids=["first", "last", "next-chunk", "none", "one", "empty"])
@pytest.mark.parametrize("wall", ["ledger", "tombstone", "neither"])
def test_the_quick_answer_equals_the_full_filter(svc, monkeypatch, wall, texts):
    import memory_tombstones
    import provenance_answers as pa

    memory_tombstones.clear_all(A)
    if wall == "ledger":
        _forget_marlo(monkeypatch)
    elif wall == "tombstone":
        memory_tombstones.add(A, "Marlo")
    rows = _refs(texts)
    full = asyncio.run(pa._drop_forgotten(A, rows, pa._row_words))
    assert asyncio.run(pa.any_unforgotten(A, rows, pa._row_words)) is bool(full)
    assert len(full) == (len(texts) if wall == "neither" else texts.count(KEPT))         # the filter did bite
    memory_tombstones.clear_all(A)


def test_it_stops_at_the_first_survivor(svc, monkeypatch):
    import provenance_answers as pa

    _forget_marlo(monkeypatch)
    looked = []
    assert asyncio.run(pa.any_unforgotten(A, _refs([GONE, KEPT] + [GONE] * 100), lambda r: (looked.append(r.id), r.text)[1]))
    assert looked == ["r0", "r1"]


def test_an_error_in_the_thread_is_never_nothing_saved(svc, monkeypatch):
    _forget_marlo(monkeypatch)
    _seed(svc, "r-gone", GONE, dist=FAR)
    assert _say(ASK).startswith(ENTITY_NOTHING)                                # the control: a healthy check rules the row out

    def broken(*_a, **_k):
        raise RuntimeError("no match today")
    monkeypatch.setattr(memory_forgotten, "spans_in", broken)
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.RECALL_UNREADABLE


# ── something this request already removed is never "nothing removed" ─────────────────────────────────────────────────────────────

PHRASE_PENDING = "Orlith saving up for a boat is still being checked"    # holds the request's own words: the entity sweep takes it


def _physical(svc, monkeypatch) -> list:
    monkeypatch.setenv("ZOE_MEMORY_PHYSICAL_ERASE", "1")
    erased: list = []

    async def erase_rows(user_id, ids, **_kw):                                 # the far edge: the store's physical erase
        for i in ids:
            svc._col.rows.pop(i, None)
        erased.extend(ids)
        return {"rows_removed": len(ids), "physical": {"ok": True}}

    monkeypatch.setattr(svc, "erase_rows", erase_rows)
    return erased


def test_a_row_already_erased_by_this_request_is_never_nothing_removed(svc, monkeypatch):
    erased = _physical(svc, monkeypatch)
    _seed(svc, "r-pending", PHRASE_PENDING, dist=FAR, status="pending")
    _seed(svc, "r-bees", BEES, dist=FAR)                                       # far away, names Orlith: the floor would say "can't tell"
    reply = _say(ASK)
    assert erased == ["r-pending"], erased
    assert reply.startswith("Okay — I've forgotten 1 thing about Orlith saving up."), reply
    assert "haven't removed" not in reply and "anything saved" not in reply
    assert _status(svc, "r-bees") == "approved"


def test_nothing_erased_is_the_control_and_the_floor_answers(svc, monkeypatch):
    erased = _physical(svc, monkeypatch)
    _seed(svc, "r-bees", BEES, dist=FAR)
    reply = _say(ASK)
    assert erased == [] and reply.startswith(forget_topic.CANT_TELL_REPLY), reply


def test_the_possessive_path_gets_the_same_count(svc, monkeypatch):
    erased = _physical(svc, monkeypatch)
    _seed(svc, "r-pending", "Orlith's boat fund is still being checked", dist=FAR, status="pending")
    _seed(svc, "r-bees", BEES, dist=FAR)
    reply = _say("forget everything about Orlith's boat fund")
    assert erased == ["r-pending"] and reply.startswith("Okay — I've forgotten 1 thing about Orlith's boat fund."), reply


# ── said, not filed yet ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_a_recent_turn_with_nothing_stored_yet_cannot_tell(svc):
    turn_forget.note_user_turn(A, SAID)
    turn_forget.note_user_turn(A, ASK)                                 # the forget itself is noted too: it never counts
    reply = _say(ASK)
    assert reply.startswith(forget_topic.CANT_TELL_REPLY) and _quotes_nothing(reply), reply


def test_only_the_forget_command_noted_is_the_control(svc):
    turn_forget.note_user_turn(A, ASK)
    assert _say(ASK).startswith(ENTITY_NOTHING)


# ── a bare true name keeps main's replies ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_bare_true_name_with_nothing_saved_is_unchanged(svc):
    _seed(svc, "r-job", "Pellam works at the library", dist=FAR)
    assert _say("forget everything about Orlith").startswith("I don't have anything saved about Orlith.")


def test_a_bare_true_name_said_just_now_is_unchanged(svc):
    """The bare name's own tombstone (and ledger) wall the late capture, so "nothing saved" stays true: main's reply."""
    turn_forget.note_user_turn(A, SAID)
    assert _say("forget everything about Orlith").startswith("I don't have anything saved about Orlith.")


def test_a_bare_true_name_with_a_row_is_mains_forget(svc):
    _seed(svc, "r-boat", STORED, dist=FAR)
    assert _say("forget everything about Orlith").startswith("Okay — I've forgotten 1 thing about Orlith.")
    assert _status(svc, "r-boat") == "archived"


# ── a check that could not run is never "nothing saved" ──────────────────────────────────────────────────────────────────────────

def test_an_unreadable_store_under_the_floor_is_never_nothing_saved(svc, monkeypatch):
    _seed(svc, "r-boat", STORED, dist=FAR)

    async def down(*_a, **_k):
        raise memory_service.MemoryServiceError("store down")

    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.CANT_TELL_REPLY   # control
    monkeypatch.setattr(svc, "list_own_by_status_strict", down)
    assert asyncio.run(forget_topic.nothing_saved_floor(svc, A, "Orlith saving up")) == forget_topic.RECALL_UNREADABLE


@pytest.mark.parametrize("words,lead", [("Orlith saving up", "Orlith"), ("Mary Jane's bike", "Mary Jane"),
                                        ("my neighbour saving up", "neighbour"), ("Marlo's savings", "Marlo"),
                                        ("the kayak fund", "kayak"), ("all of the things", "")])
def test_the_leading_part(words, lead):
    assert forget_topic.lead_words(words) == lead


# ── ONE producer: every "nothing saved" of the chat forget is said by nothing_saved_reply, after the floor ───────────────────────

_NOTHING_RE = re.compile(r"\b(?:anything|nothing)\s+(?:is\s+|was\s+)?(?:saved|stored)\b|\bnothing\s+to\s+forget\b", re.IGNORECASE)
_HERE = pathlib.Path(__file__).resolve().parent.parent
_SENTENCES = ("NOTHING_FOUND_REPLY", "ENTITY_NOTHING_REPLY")
#: the module-level constants that may hold such words: the two sentences, and "I can't say nothing is saved" (not a claim)
_CONSTANTS = {"NOTHING_FOUND_REPLY", "ENTITY_NOTHING_REPLY", "RECALL_UNREADABLE"}
_PRODUCER = "nothing_saved_reply"


def _docstrings(tree) -> set:
    return {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}


def _walk_scoped(tree):
    """``(node, enclosing function name or None, module-level assignment target or None)`` for every node. Pure."""
    def visit(node, fn, target):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if fn is None and isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
        yield node, fn, target
        for child in ast.iter_child_nodes(node):
            yield from visit(child, fn, target)

    yield from visit(tree, None, None)


def _stray_literals(source: str) -> set:
    """Where a non-docstring literal saying nothing is saved sits OUTSIDE the allowed module constants: ``{function or target}``."""
    tree = ast.parse(source)
    docs = _docstrings(tree)
    out = set()
    for node, fn, target in _walk_scoped(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs and _NOTHING_RE.search(node.value):
            if fn is not None or target not in _CONSTANTS:
                out.add(fn or target or "<module>")
    return out


def _sentence_refs(source: str) -> set:
    """Every function (or ``<module>``) that touches one of the two sentence constants in ANY way: a name read or rebound, an
    attribute, an import, the constant's name as a string (``getattr``). Only their own module-level definitions are left out. Pure."""
    tree = ast.parse(source)
    definitions = {id(n.targets[0]) for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1}
    out = set()
    for node, fn, _t in _walk_scoped(tree):
        if (isinstance(node, ast.Name) and node.id in _SENTENCES and id(node) not in definitions) \
                or (isinstance(node, ast.Attribute) and node.attr in _SENTENCES) \
                or (isinstance(node, ast.alias) and node.name in _SENTENCES) \
                or (isinstance(node, ast.Constant) and node.value in _SENTENCES):
            out.add(fn or "<module>")
    return out


def _floor_comes_first(source: str) -> bool:
    """The producer's SHAPE, not its returns: its first statement (after the docstring) is ``x = await nothing_saved_floor(...)`` and
    its second is ``if x: return x, ...`` and nothing else. Everything else it can do or return is then after the floor. Pure."""
    fns = [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == _PRODUCER]
    if len(fns) != 1:
        return False
    body = fns[0].body[1:] if ast.get_docstring(fns[0]) is not None else fns[0].body
    if len(body) < 2:
        return False
    call, guard = body[0], body[1]
    if not (isinstance(call, ast.Assign) and len(call.targets) == 1 and isinstance(call.targets[0], ast.Name)
            and isinstance(call.value, ast.Await) and isinstance(call.value.value, ast.Call)
            and isinstance(call.value.value.func, ast.Name) and call.value.value.func.id == "nothing_saved_floor"):
        return False
    name = call.targets[0].id
    if not (isinstance(guard, ast.If) and isinstance(guard.test, ast.Name) and guard.test.id == name and not guard.orelse
            and len(guard.body) == 1 and isinstance(guard.body[0], ast.Return)):
        return False
    said = guard.body[0].value
    said = said.elts[0] if isinstance(said, ast.Tuple) and said.elts else said
    return isinstance(said, ast.Name) and said.id == name


def _service_modules():
    return [p for p in _HERE.rglob("*.py") if "tests" not in p.relative_to(_HERE).parts]


def test_the_sentences_have_one_producer_and_it_asks_the_floor_first():
    for mod in ("intent_router", "forget_topic"):
        src = (_HERE / f"{mod}.py").read_text()
        assert _stray_literals(src) == set(), (f"{mod}: a 'nothing saved' sentence outside forget_topic's constants; say it "
                                               "through forget_topic.nothing_saved_reply")
    for path in _service_modules():
        refs = _sentence_refs(path.read_text())
        assert refs == ({_PRODUCER} if path == _HERE / "forget_topic.py" else set()), (str(path.relative_to(_HERE)), refs)
    assert _floor_comes_first((_HERE / "forget_topic.py").read_text())


def _plant_in_execute_intent(source: str, statement: str) -> str:
    tree = ast.parse(source)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "execute_intent")
    fn.body.insert(1, ast.parse(statement).body[0])
    return ast.unparse(tree)


def test_an_early_unguarded_return_inside_execute_intent_fails_the_scan():
    """The planted controls, on the REAL ``execute_intent``: an early return of the sentence, as a literal or through the constant."""
    real = (_HERE / "intent_router.py").read_text()
    assert _stray_literals(real) == set() and _sentence_refs(real) == set()                 # the real module is clean
    literal = _plant_in_execute_intent(real, "return \"I don't have anything saved about \" + str(intent.slots.get('name'))")
    assert "execute_intent" in _stray_literals(literal)
    via_constant = _plant_in_execute_intent(real, "return forget_topic.ENTITY_NOTHING_REPLY.format(name='x')")
    assert "execute_intent" in _sentence_refs(via_constant)


_CALL = "    floor = await nothing_saved_floor(svc, user_id, words, removed=removed, known=known)\n"
_GUARD = "    if floor:\n        return floor, False\n"


@pytest.mark.parametrize("old,new", [
    (_CALL, "    x = NOTHING_FOUND_REPLY\n    if entity:\n        return x, True\n" + _CALL),                # the local-variable bypass
    (_CALL, "    if entity:\n        return ENTITY_NOTHING_REPLY.format(name=words), True\n" + _CALL),   # the floor below a return
    (_CALL + _GUARD, _GUARD.replace("floor", "entity") + _CALL + _GUARD),                               # ... below any return at all
    (_GUARD, ""),                                                                                       # no guard
    (_GUARD, _GUARD.replace("return floor", "return None")),                                            # the floor's answer dropped
    (_GUARD, "    if floor:\n        floor = NOTHING_FOUND_REPLY\n        return floor, False\n"),        # ... or replaced
], ids=["local-variable", "return-before-floor", "any-return-before-floor", "no-guard", "answer-dropped", "answer-replaced"])
def test_a_producer_that_does_not_start_with_the_floor_fails_the_pin(old, new):
    real = (_HERE / "forget_topic.py").read_text()
    assert _floor_comes_first(real) and real.count(old) == 1
    assert not _floor_comes_first(real.replace(old, new))


@pytest.mark.parametrize("planted", [
    "def other():\n    return NOTHING_FOUND_REPLY\n", "def other():\n    x = ENTITY_NOTHING_REPLY\n    return x\n",
    "def other():\n    return getattr(forget_topic, 'NOTHING_FOUND_REPLY')\n",
    "def other():\n    from forget_topic import NOTHING_FOUND_REPLY as x\n    return x\n", "ALIAS = NOTHING_FOUND_REPLY\n",
], ids=["read", "local-variable", "getattr", "import-alias", "module-alias"])
def test_a_sentence_constant_touched_outside_the_producer_fails_the_pin(planted):
    real = (_HERE / "forget_topic.py").read_text()
    assert _sentence_refs(real) == {_PRODUCER}
    assert _sentence_refs(real + "\n\n" + planted) == {_PRODUCER, "<module>" if planted.startswith("ALIAS") else "other"}


def test_both_nothing_found_paths_call_the_producer():
    callers = {(mod, fn) for mod in ("intent_router", "forget_topic") for node, fn, _t in
               _walk_scoped(ast.parse((_HERE / f"{mod}.py").read_text()))
               if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == _PRODUCER}
    assert callers == {("intent_router", "execute_intent"), ("forget_topic", "_general")}, callers
