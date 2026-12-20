"""FORGET_CORRECTION_HELD: the instrument for #2487 (gap audit 2026-11-14.6). At a forget's completion it counts the corrections
``value_correction._REMEMBERED`` still holds about what was forgotten. Counts only, read-only, never raises.

Since #2487 every forget path clears that memory, so the count is 0 on every path below (the AFTER, proven here). The BEFORE
(> 0) is kept honest by `test_the_instrument_still_sees_a_correction_a_forget_left_behind`: with #2487's clears switched off, the
same real path reports held=1, so a 0 is a measurement, not a blind spot. The instrument changes nothing: each path's result and the in-process memory are identical with the instrument stubbed out.
Invented names only (the repo is public). ``ci_safe``.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import re
from pathlib import Path

import pytest

import value_correction as vc
from test_erase_outruns_digest import env  # noqa: F401  (fixture: a MemoryService over a fake collection)

pytestmark = pytest.mark.ci_safe

SVC = Path(__file__).resolve().parents[1]
A, B = "demo_fch_member_a", "demo_fch_member_b"
LINE_RE = re.compile(r"^FORGET_CORRECTION_HELD path=(topic|name|last|member|other) held=(-1|\d{1,4}) live=(-1|\d{1,4})$")


def run(coro):
    """Run a forget, then let any measurement it started finish before the loop closes (production keeps its loop)."""
    async def drained():
        out = await coro
        while vc._HELD_TASKS:
            await asyncio.gather(*list(vc._HELD_TASKS), return_exceptions=True)
        return out
    return asyncio.run(drained())


@pytest.fixture(autouse=True)
def seeded():
    vc.reset_state()
    vc._remember(A, vc.Correction("Juno", "8", "7"))
    vc._remember(A, vc.Correction("the book club", "the 19th", "the 12th"))
    vc._remember(A, vc.Correction("Wren", "4", "3"))
    vc._remember(B, vc.Correction("Juno", "6", "5"))
    yield
    vc.reset_state()


def _lines(caplog):
    import perf_summary
    perf_summary.flush()                                          # a line written on a running loop is emitted by the perf-summary thread
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("FORGET_CORRECTION_HELD")]


def _snapshot():
    """The memory without its timestamps (a re-seed gets new ones)."""
    return {u: [c for _t, c in v] for u, v in copy.deepcopy(vc._REMEMBERED).items()}


# ── the counter ────────────────────────────────────────────────────────────────────────────

def test_counts_by_pattern_text_or_everything_and_never_mutates():
    before = copy.deepcopy(vc._REMEMBERED)
    assert vc.held_after_forget(A, pattern=re.compile(r"\bjuno\b", re.I)) == (1, 3)
    assert vc.held_after_forget(A, pattern=lambda t: "book" in t) == (1, 3)
    assert vc.held_after_forget(A, texts=["wren is 4 not 3"]) == (1, 3)
    assert vc.held_after_forget(A, texts=["juniper is lovely"]) == (0, 3)        # not a whole-word subject
    assert vc.held_after_forget(A) == (3, 3) and vc.held_after_forget(B) == (1, 1)
    assert vc.held_after_forget("nobody") == (0, 0)
    assert vc._REMEMBERED == before                                              # read-only


def test_an_expired_entry_is_not_held(monkeypatch):
    import time
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + vc.REMEMBER_S + 1)
    assert vc.held_after_forget(A) == (0, 0)


def test_never_raises_and_a_broken_store_is_minus_one():
    real = vc._REMEMBERED
    vc._REMEMBERED = None
    try:
        assert vc.held_after_forget(A) == (-1, -1)
        vc.log_held_after_forget("name", A)
    finally:
        vc._REMEMBERED = real

    def boom(_t):
        raise ValueError("unreadable")
    assert vc.held_after_forget(A, pattern=boom) == (-1, -1)


def test_the_line_is_codes_and_counts_only(caplog):
    caplog.set_level(logging.INFO, logger="value_correction")
    vc._remember(A, vc.Correction("Zelphinax", "9", "8"))
    vc.log_held_after_forget("name", A, pattern=re.compile("Zelphinax"))
    vc.log_held_after_forget("Zelphinax private words", A)                         # an unknown path is `other`, never echoed
    vc.log_held_after_forget("member", A)
    lines = _lines(caplog)
    assert len(lines) == 3 and all(LINE_RE.match(x) for x in lines)
    assert lines[0] == "FORGET_CORRECTION_HELD path=name held=1 live=4"
    assert lines[1].startswith("FORGET_CORRECTION_HELD path=other ")
    assert not any("Zelphinax" in x or A in x for x in lines)


def test_the_strict_format_rejects_text():
    """Negative control for LINE_RE: a line with a name or an id in it does not pass."""
    assert not LINE_RE.match("FORGET_CORRECTION_HELD path=name held=1 live=4 subject=Juno")
    assert not LINE_RE.match("FORGET_CORRECTION_HELD path=Juno held=1 live=4")
    assert not LINE_RE.match(f"FORGET_CORRECTION_HELD path=name held=1 live=4 user={A}")


# ── each forget path, through its real entry point: the BEFORE number, and behaviour-neutral ──────

@pytest.fixture
def forget_env(monkeypatch):
    import exact_words
    import memory_tombstones
    import pending_suggestions
    import turn_forget

    async def flag(_u, _t):
        return 1

    class _NoOffers:
        async def fetch(self, *_a):
            return []

        async def execute(self, *_a):
            return None

    @contextlib.asynccontextmanager
    async def offers():
        yield _NoOffers()

    monkeypatch.setattr(pending_suggestions, "get_db_ctx", offers)
    monkeypatch.setattr(exact_words, "forget_transcript", flag)
    turn_forget.reset()
    memory_tombstones.clear_all()
    exact_words.set_backend(exact_words.MemoryBackend())
    yield
    exact_words.set_backend(None)
    turn_forget.reset()
    memory_tombstones.clear_all()


class _Row:
    def __init__(self, i, text):
        self.id, self.text, self.metadata = i, text, {"user_id": A}


class _Svc:
    def __init__(self, *rows):
        self.rows = [_Row(i, t) for i, t in rows]

    async def list_by_status(self, **_k):
        return list(self.rows)

    async def search(self, *_a, **_k):
        return list(self.rows)

    async def review(self, *_a, **_k):
        return object()


def _both_ways(monkeypatch, caplog, call):
    """(result, memory, lines) with the instrument, then (result, memory) with BOTH entries stubbed out (``log_held_after_forget``
    and ``alog_held_after_forget``): they must be equal, and a spy on the shared inner read proves the second run is instrument-free.

    Negative control run: ``alog_held_after_forget`` dropping the member's remembered corrections -> the memory comparison goes
    red on the topic and name paths (the "forget that" path leaves the member nothing remembered, so that break changes nothing
    there)."""
    caplog.set_level(logging.INFO, logger="value_correction")
    out = call()
    mem = _snapshot()
    lines = _lines(caplog)
    vc.reset_state()
    vc._remember(A, vc.Correction("Juno", "8", "7"))
    vc._remember(A, vc.Correction("the book club", "the 19th", "the 12th"))
    vc._remember(A, vc.Correction("Wren", "4", "3"))
    vc._remember(B, vc.Correction("Juno", "6", "5"))
    stubbed, inner = [], []

    async def alog_off(*a, **k):
        stubbed.append(a[0] if a else None)
        return None
    real_live = vc._live
    monkeypatch.setattr(vc, "log_held_after_forget", lambda *a, **k: stubbed.append(a[0] if a else None))
    monkeypatch.setattr(vc, "alog_held_after_forget", alog_off)         # the async entry the topic/name/last paths call
    monkeypatch.setattr(vc, "_live", lambda *a, **k: inner.append(1) or real_live(*a, **k))   # shared inner of both entries
    out2 = call()
    assert len(stubbed) == 1, "the path reached the (stubbed) instrument entry exactly once"
    assert inner == [], "the 'off' run made zero instrument calls"
    assert repr(out) == repr(out2) and _snapshot() == mem
    return out, lines


def test_topic_forget_logs_held_and_is_unchanged(forget_env, monkeypatch, caplog):
    import forget_topic

    res, lines = _both_ways(monkeypatch, caplog,
                            lambda: run(forget_topic.forget(_Svc(("r1", "The book club meets at the library")), A, "the book club")))
    assert res.forgotten == 1 and _held(lines, "topic") == 0


def _patch_cascade(monkeypatch):
    import memory_forget_cascade as cascade

    real_clear = cascade._clear

    async def only_mutes(user_id, rx, mutes, res, **_k):      # the in-process steps only: no database, no file store
        await real_clear(user_id, rx, mutes, res, only=frozenset({"restraint_mutes"}))

    async def no_retry(*_a, **_k):
        return None
    monkeypatch.setattr(cascade, "_clear", only_mutes)
    monkeypatch.setattr(cascade, "retry_pending", no_retry)
    import restraint

    async def zero(*_a, **_k):
        return 0
    monkeypatch.setattr(restraint, "erase_entity", zero)
    return cascade


def test_name_forget_through_the_cascade_logs_held_and_is_unchanged(monkeypatch, caplog):
    cascade = _patch_cascade(monkeypatch)
    res, lines = _both_ways(monkeypatch, caplog, lambda: run(cascade.cascade_forget(A, "Juno")))
    assert not res.failed and _held(lines, "name") == 0


def _patch_last(monkeypatch, utterance):
    import exact_words
    import intent_router as ir
    import memory_service
    import turn_forget

    class Svc:
        async def review(self, *a, **k):
            return object()
    monkeypatch.setattr(memory_service, "get_memory_service", lambda: Svc())

    async def from_turn(svc, uid, t, ts):
        return []

    async def noop(*a, **k):
        return 0
    monkeypatch.setattr(turn_forget, "rows_from_turn", from_turn)
    monkeypatch.setattr(turn_forget, "previous_turn", lambda uid, **k: turn_forget.Turn(utterance, 1.0, "h", 1))
    monkeypatch.setattr(turn_forget, "retract", lambda *a, **k: None)
    monkeypatch.setattr(turn_forget, "mark_forgotten", lambda *a, **k: None)
    monkeypatch.setattr(exact_words, "erase_text", noop)
    monkeypatch.setattr(exact_words, "forget_transcript", noop)
    return ir


def test_forget_that_logs_held_and_is_unchanged(monkeypatch, caplog):
    ir = _patch_last(monkeypatch, "wren is 4 not 3")
    reply, lines = _both_ways(monkeypatch, caplog, lambda: run(ir._execute_forget_last(A)))
    assert reply.startswith("Done") and _held(lines, "last") == 0


def _assert_member_erase_order(events):
    """The member erase must call the instrument once, and only after the in-process caches were cleared."""
    assert events.count(("held", "member")) == 1, events
    assert "caches" in events and events.index("caches") < events.index(("held", "member")), events


def _member_erase_events(env, monkeypatch):
    """Run the REAL ``MemoryService.delete_user`` (the existing erase fakes) and record the order of the two calls."""
    import forget_redact
    from test_erase_outruns_digest import UID as MEMBER

    svc, _col = env
    events = []
    real_clear, real_held = forget_redact.clear_turn_caches, vc.log_held_after_forget

    def clear(uid):
        events.append("caches")
        return real_clear(uid)

    def held(path, uid, **k):
        events.append(("held", path))
        return real_held(path, uid, **k)
    monkeypatch.setattr(forget_redact, "clear_turn_caches", clear)
    monkeypatch.setattr(vc, "log_held_after_forget", held)
    run(svc.delete_user(MEMBER, actor="test", reason="synthetic erase"))
    return events


def test_the_member_erase_reports_held_after_its_caches(env, monkeypatch, caplog):
    """Behavioural: a real member erase fires the counter once, AFTER clear_turn_caches, and the line is well-formed."""
    caplog.set_level(logging.INFO, logger="value_correction")
    events = _member_erase_events(env, monkeypatch)
    _assert_member_erase_order(events)
    assert any(LINE_RE.match(m) and " path=member " in m for m in _lines(caplog))


def test_the_member_erase_check_controls(env, monkeypatch):
    """Controls for the order check. (c) is the real erase's recorded events and must pass; (a) the same events with the
    instrument call omitted, and (b) the same events with the call moved BEFORE the caches, must each fail the check."""
    real = _member_erase_events(env, monkeypatch)
    held = ("held", "member")
    assert held in real and "caches" in real
    _assert_member_erase_order(real)                                   # (c) right order: does not raise
    omitted = [e for e in real if e != held]                           # (a) call omitted
    wrong = [held] + [e for e in real if e != held]                    # (b) call made before the caches
    for bad in (omitted, wrong):
        with pytest.raises(AssertionError):
            _assert_member_erase_order(bad)


def _held(lines, path):
    """The one line's held count, after checking the strict format and the path."""
    (line,) = lines
    m = LINE_RE.match(line)
    assert m and m.group(1) == path, line
    return int(m.group(2))


SENTINEL = "Zq9SentinelTopic7"


def _assert_only_codes_and_counts(caplog, path):
    """Every captured record (any logger) is free of the sentinel; the one instrument line is the strict one, so it also has no member
    id (neighbouring forget loggers on main log ``user=<id>``: not this instrument's)."""
    import perf_summary
    perf_summary.flush()
    texts = [r.getMessage() for r in caplog.records]
    assert not any(SENTINEL in m for m in texts), texts
    (line,) = [m for m in texts if m.startswith("FORGET_CORRECTION_HELD")]
    m = LINE_RE.match(line)
    assert m and m.group(1) == path and A not in line and B not in line, line


@pytest.mark.parametrize("path", ["topic", "name", "last", "member"])
def test_the_real_forget_paths_never_log_the_forgotten_words(path, forget_env, monkeypatch, caplog, env):
    """Each REAL forget entry point is driven with the sentinel as the topic / name / utterance and as the subject and values of a
    remembered correction, and the lines it actually wrote are captured (root logger, every record): the sentinel and the member
    ids appear in none, and the FORGET_CORRECTION_HELD line matches the strict format. Negative control run: adding the forgotten
    subject to the format string of ``log_held_after_forget`` / ``alog_held_after_forget`` -> red on all four paths."""
    caplog.set_level(logging.INFO)
    vc._remember(A, vc.Correction(SENTINEL, SENTINEL + "-new", SENTINEL + "-old"))
    if path == "topic":
        import forget_topic
        run(forget_topic.forget(_Svc(("r1", f"{SENTINEL} meets at the library")), A, SENTINEL))
    elif path == "name":
        cascade = _patch_cascade(monkeypatch)
        run(cascade.cascade_forget(A, SENTINEL))
    elif path == "last":
        ir = _patch_last(monkeypatch, f"{SENTINEL} is 4 not 3")
        run(ir._execute_forget_last(A))
    else:
        from test_erase_outruns_digest import UID as MEMBER
        svc, _col = env
        vc._remember(MEMBER, vc.Correction(SENTINEL, SENTINEL + "-new", SENTINEL + "-old"))
        run(svc.delete_user(MEMBER, actor="test", reason="synthetic erase"))
    _assert_only_codes_and_counts(caplog, path)


def test_the_instrument_still_sees_a_correction_a_forget_left_behind(forget_env, monkeypatch, caplog):
    """Not vacuous: with #2487's in-process clears switched off, the SAME real topic path reports the correction it left behind."""
    import forget_topic

    for name in ("forget_matching", "forget_turns", "forget_in_texts", "forget_user"):
        monkeypatch.setattr(vc, name, lambda *_a, **_k: 0)
    caplog.set_level(logging.INFO, logger="value_correction")
    res = run(forget_topic.forget(_Svc(("r1", "The book club meets at the library")), A, "the book club"))
    assert res.forgotten == 1
    assert _lines(caplog) == ["FORGET_CORRECTION_HELD path=topic held=1 live=3"]


def _blocking_handler(logger_name):
    """A handler that blocks until released: a log write made ON the event loop would hang the loop here."""
    import threading

    entered, release, seen = threading.Event(), threading.Event(), []

    class Slow(logging.Handler):
        def emit(self, record):
            entered.set()
            release.wait(5)
            seen.append((record.getMessage(), threading.get_ident()))

    lg = logging.getLogger(logger_name)
    handler = Slow()
    lg.addHandler(handler)
    lg.setLevel(logging.INFO)
    return lg, handler, entered, release, seen


def test_the_line_is_written_off_the_event_loop_through_perf_summary():
    """A forget runs on the event loop: with a loop running, the log write must not block it. The handler blocks until
    released and log_held_after_forget still returns. Control: with ``logger.info`` back in it the handler runs inline and
    ``seen`` is filled when the call returns."""
    import threading

    import perf_summary
    lg, handler, entered, release, seen = _blocking_handler("value_correction")

    async def on_loop():
        vc.log_held_after_forget("member", A)                     # returned although the handler is still blocked
        return threading.get_ident()

    try:
        loop_thread = asyncio.run(asyncio.wait_for(on_loop(), 3))
        assert not seen
        release.set()
        perf_summary.flush()
        assert entered.is_set() and len(seen) == 1 and seen[0][0] == "FORGET_CORRECTION_HELD path=member held=3 live=3"
        assert seen[0][1] != loop_thread
    finally:
        release.set()
        lg.removeHandler(handler)



def test_a_forget_returns_before_its_measurement_and_the_matching_runs_off_the_loop(caplog):
    """Review of #2521: the forget never waits on the measurement. With live corrections (A holds 3) the matching runs in a worker
    thread from a background task: ``alog_held_after_forget`` returns while the matcher is still blocked, the loop keeps running,
    and the line arrives once the matcher is released. Past ``FORGET_HELD_MAX_CHARS`` nothing is matched (held=-1).

    Negative control run: the earlier bounded inline count (matching inside ``alog_held_after_forget``) -> the matcher blocks the
    loop, the ``wait_for`` below times out and the "returned before the match" row goes red."""
    import threading

    caplog.set_level(logging.INFO, logger="value_correction")
    entered, release, threads = threading.Event(), threading.Event(), []

    def blocking_pattern(t):
        threads.append(threading.get_ident())
        entered.set()
        release.wait(5)
        return "wren" in t.lower()

    async def on_loop():
        loop_thread = threading.get_ident()
        task = await asyncio.wait_for(vc.alog_held_after_forget("topic", A, pattern=blocking_pattern, texts=["wren is 4 not 3"]), 1)
        assert task is not None and not task.done(), "the forget got its answer before the measurement finished"
        await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), 3)
        await asyncio.sleep(0)                                           # the loop is free while the matcher is blocked
        assert not task.done() and not [r for r in caplog.records if r.getMessage().startswith("FORGET_CORRECTION_HELD")]
        release.set()
        await task
        oversized = await vc.alog_held_after_forget("topic", A, pattern=blocking_pattern, texts=["x" * (vc.FORGET_HELD_MAX_CHARS + 1)])
        n = len(threads)
        await oversized
        return loop_thread, n

    loop_thread, n = asyncio.run(on_loop())
    assert threads and all(t != loop_thread for t in threads), "every match ran in a worker thread"
    assert len(threads) == n == 3, "matched once per live entry; the oversized forget not at all"
    assert _lines(caplog) == ["FORGET_CORRECTION_HELD path=topic held=1 live=3", "FORGET_CORRECTION_HELD path=topic held=-1 live=3"]


def test_a_real_forget_returns_while_its_measurement_is_still_running(forget_env, monkeypatch, caplog):
    """The real topic forget (with #2487's clears off, so a live correction is held and matching is needed) returns its result
    while the measurement is still blocked in its thread; the line follows once it is released.

    Negative control run: the matching inline in ``alog_held_after_forget`` (the earlier bounded inline count) -> the forget
    waits on the blocked measurement and this test goes red."""
    import threading

    import forget_topic

    for name in ("forget_matching", "forget_turns", "forget_in_texts", "forget_user"):
        monkeypatch.setattr(vc, name, lambda *_a, **_k: 0)
    caplog.set_level(logging.INFO, logger="value_correction")
    release = threading.Event()
    real_count = vc._count_named

    def slow_count(*a, **k):
        release.wait(5)
        return real_count(*a, **k)
    monkeypatch.setattr(vc, "_count_named", slow_count)

    async def go():
        res = await asyncio.wait_for(forget_topic.forget(_Svc(("r1", "The book club meets at the library")), A, "the book club"), 2)
        pending = list(vc._HELD_TASKS)
        assert len(pending) == 1 and not pending[0].done(), "the forget returned; its measurement is still running"
        release.set()
        await pending[0]
        return res

    try:
        res = asyncio.run(go())
    finally:
        release.set()
    assert res.forgotten == 1
    assert _lines(caplog) == ["FORGET_CORRECTION_HELD path=topic held=1 live=3"]


def test_measurements_in_flight_are_bounded_and_never_queue(caplog):
    """At most ``FORGET_HELD_MAX_INFLIGHT`` measurements run at once; a forget past that is not measured (held=-1, no task),
    so a burst of forgets never builds a queue of threads holding forgotten words. Negative control run: the inline count ->
    no task is started and the count row goes red."""
    import threading

    caplog.set_level(logging.INFO, logger="value_correction")
    release = threading.Event()

    def blocked(t):
        release.wait(5)
        return False

    async def burst():
        tasks = [await vc.alog_held_after_forget("name", A, pattern=blocked) for _ in range(vc.FORGET_HELD_MAX_INFLIGHT + 1)]
        started = [t for t in tasks if t is not None]
        assert len(started) == vc.FORGET_HELD_MAX_INFLIGHT and tasks[-1] is None
        release.set()
        await asyncio.gather(*started)

    try:
        asyncio.run(burst())
    finally:
        release.set()
    lines = _lines(caplog)
    assert sorted(lines) == sorted(["FORGET_CORRECTION_HELD path=name held=-1 live=3"]
                                   + ["FORGET_CORRECTION_HELD path=name held=0 live=3"] * vc.FORGET_HELD_MAX_INFLIGHT)


def test_nothing_holds_the_forgotten_words_after_the_forget_returns():
    """Review of #2521 (privacy): forgotten means forever, so the instrument must not keep the forget's words or matcher alive in
    process once the forget and its (bounded, off-loop) measurement are done (no queued closure, no worker reference). A weakref
    to the matcher that carries them is dead as soon as the caller drops it and the measurement has ended."""
    import gc
    import weakref

    import perf_summary
    perf_summary.flush()
    perf_summary._stop_worker()
    perf_summary._worker = None                                   # no worker: anything queued would stay queued

    class Matcher:
        def __init__(self):
            self.words = "the forgotten wren words"

        def __call__(self, t):
            return "wren" in t.lower()

    async def forget(awaited):
        m = Matcher()
        ref = weakref.ref(m)
        if awaited:   # the forget paths' call
            await vc.alog_held_after_forget("topic", A, pattern=m, texts=[m.words])
        else:         # the synchronous call made on the loop must not queue them either
            vc.log_held_after_forget("topic", A, pattern=m, texts=[m.words])
        return ref

    for awaited in (True, False):
        ref = run(forget(awaited))
        gc.collect()
        assert ref() is None, awaited
    perf_summary.flush()                                          # write this test's queued counts-only lines before the next test


def test_the_awaited_thread_only_matches_and_the_log_write_is_queued(monkeypatch):
    """Review of #2521: the thread the forget awaits does ONLY the matching; the log write goes to the perf-summary thread, so a
    slow or failing handler (or a busy pool) never stalls a forget. The handler raises on any other thread (recorded, since
    the instrument swallows it)."""
    import threading

    import perf_summary
    wrong, seen = [], []

    class WorkerOnly(logging.Handler):
        def emit(self, record):
            if threading.current_thread().name != "perf-summary-log":
                wrong.append(threading.current_thread().name)
                raise RuntimeError("the forget ran a log handler")
            seen.append(record.getMessage())

    perf_summary.flush()                                          # nothing earlier left in the queue
    h = WorkerOnly()
    lg = logging.getLogger("value_correction")
    lg.addHandler(h)
    old_level = lg.level
    lg.setLevel(logging.INFO)
    try:
        run(vc.alog_held_after_forget("last", A, texts=["wren is 4 not 3"]))
        perf_summary.flush()
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    assert wrong == []
    assert seen == ["FORGET_CORRECTION_HELD path=last held=1 live=3"]


def test_with_no_live_correction_the_forget_makes_no_executor_hop(monkeypatch, caplog):
    """A forget whose member holds no live correction (the usual case) has nothing to match: no ``asyncio.to_thread`` hop
    (tests/test_os_shadow_forget.py pins the same for a forget with no shadow state), and the line still says held=0 live=0."""
    caplog.set_level(logging.INFO, logger="value_correction")
    hops = []
    real = asyncio.to_thread
    monkeypatch.setattr(asyncio, "to_thread", lambda *a, **k: hops.append(1) or real(*a, **k))
    vc.reset_state()
    run(vc.alog_held_after_forget("last", A, texts=["wren is 4 not 3"]))
    assert hops == []
    assert _lines(caplog) == ["FORGET_CORRECTION_HELD path=last held=0 live=0"]
