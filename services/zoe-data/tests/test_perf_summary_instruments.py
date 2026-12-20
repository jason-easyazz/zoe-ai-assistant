"""perf_summary and its three instruments (gap audit 2026-11-14.6): SQL_ADAPT_MEMO_SUMMARY (db_pool A5), MEMORY_SEARCH_EMBED_SUMMARY
(memory_service A4) and PALACE_EMBED_SUMMARY (palace_embed, #2460).

Each is pinned for: a strict line format (codes and integers only, no text can appear), at most one line per interval (never a line
per call), behaviour-neutral (the measured call returns the same thing with the instrument on or off, and an instrument that
breaks never breaks the call), and agreement with ground truth (the counted embeds equal the embedder's own call count).
``ci_safe``.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import uuid

import pytest

import perf_summary as ps

pytestmark = pytest.mark.ci_safe

INT = r"\d{1,12}"


def _line_re(name, counters, hists=()):
    parts = [rf"s={INT}"] + [rf"{c}={INT}" for c in counters]
    for prefix, edges in hists:
        parts += [rf"{b}={INT}" for b in ps.bucket_names(prefix, edges)]
    return re.compile(rf"^{name}_SUMMARY " + " ".join(parts) + "$")


SQL_RE = _line_re("SQL_ADAPT_MEMO", ("hits", "misses", "size"))
SEARCH_RE = _line_re("MEMORY_SEARCH_EMBED", ("searches", "embeds", "reused"))
EMBED_RE = _line_re("PALACE_EMBED", ("calls", "texts", "ms_sum", "fallback"), (("ms", ps.MS_BUCKETS), ("len", ps.LEN_BUCKETS)))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _lines(caplog, name):
    ps.flush()                                              # every line is written by the perf-summary thread
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"{name}_SUMMARY")]


# ── the helper ────────────────────────────────────────────────────────────────────────────

def test_one_line_per_interval_never_per_call(caplog):
    caplog.set_level(logging.INFO, logger="perf_summary")
    clk = Clock()
    s = ps.Summary("DEMO", ("a", "b"), {"ms": ps.MS_BUCKETS}, every_s=600, clock=clk)
    for _ in range(500):
        s.observe({"ms": 7.0}, a=1)
    assert _lines(caplog, "DEMO") == []                     # 500 calls, no line inside the interval
    clk.t += 600
    s.add(b=2)
    clk.t += 1
    s.add(b=1)                                              # the next interval has only just begun
    (line,) = _lines(caplog, "DEMO")
    assert line == "DEMO_SUMMARY s=600 a=500 b=2 ms_le5=0 ms_le10=500 ms_le20=0 ms_le50=0 ms_le100=0 ms_le200=0 ms_le500=0 ms_gt500=0"


def test_after_hook_runs_with_the_lock_free_and_fill_runs_under_it():
    """``after`` (the place for anything that may log) must not hold the summary lock; ``fill`` does. Control: the fill probe
    sees the lock taken, so the same probe in ``after`` proves the lock was released."""
    seen = {}
    clk = Clock()

    def probe(key):
        def go(*_a):
            got = s.lock.acquire(blocking=False)
            seen[key] = got
            if got:
                s.lock.release()
        return go

    s = ps.Summary("T", ("n",), fill=probe("fill"), after=probe("after"), every_s=10, clock=clk)
    clk.t += 11
    assert s.tick() is True
    assert seen == {"fill": False, "after": True}


def test_the_line_is_written_off_the_event_loop_and_still_emitted():
    """With a loop running (the SQL path) tick() must return without the handler having run inline: the handler blocks until
    released, and tick still returns. The line is emitted afterwards, from another thread. Control: with no loop the write is
    inline, in the caller's thread, before tick returns."""
    import asyncio
    import threading

    entered, release, seen = threading.Event(), threading.Event(), []

    class Slow(logging.Handler):
        def emit(self, record):
            entered.set()
            release.wait(5)
            seen.append((record.getMessage(), threading.get_ident()))

    lg = logging.getLogger("perf_summary_offloop_test")
    lg.handlers[:] = [Slow()]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    clk = Clock()
    s = ps.Summary("OFFLOOP", ("n",), every_s=10, clock=clk, log=lg)

    async def on_loop():
        clk.t += 11
        assert s.tick() is True            # returned although the handler is still blocked
        return threading.get_ident()

    loop_thread = asyncio.run(on_loop())
    assert not seen                        # the handler had not finished when tick returned
    release.set()
    ps.flush()
    assert entered.is_set() and len(seen) == 1 and seen[0][0].startswith("OFFLOOP_SUMMARY ")
    assert seen[0][1] != loop_thread       # emitted from the background thread

    seen.clear()                           # off the loop too (a memory-search / palace-embed thread): queued, never inline
    release.clear()
    entered.clear()
    clk.t += 11
    assert s.tick() is True                # returned although the handler would block
    assert not seen
    release.set()
    ps.flush()
    assert len(seen) == 1 and seen[0][1] != threading.get_ident()


def test_a_raising_after_hook_still_writes_the_line(caplog):
    caplog.set_level(logging.INFO, logger="perf_summary")
    clk = Clock()

    def boom():
        raise RuntimeError("x")

    s = ps.Summary("T", ("n",), after=boom, every_s=10, clock=clk)
    clk.t += 11
    assert s.tick() is True and _lines(caplog, "T")


def test_bucket_edges_are_inclusive_upper_bounds():
    s = ps.Summary("DEMO", (), {"len": ps.LEN_BUCKETS}, clock=Clock())
    for v in (1, 2, 3, 32, 33):
        s.observe({"len": v})
    assert s.h["len"] == [1, 1, 1, 0, 0, 1, 1]              # 1 | 2 | 3->le4 | - | - | 32 | 33->gt32


def test_never_raises_and_unknown_names_are_ignored(caplog):
    clk = Clock()
    s = ps.Summary("DEMO", ("a",), {"ms": ps.MS_BUCKETS}, clock=clk)
    s.observe({"ms": "not a number"}, a=1)                  # swallowed
    s.add(zzz=5, a="x")                                     # swallowed
    s.observe({"nope": 1.0}, a=1)
    assert s.c == {"a": 1}

    def bad_fill(_c):
        raise RuntimeError("boom")
    t = ps.Summary("DEMO", ("a",), clock=clk, fill=bad_fill, every_s=1)
    clk.t += 5
    assert t.tick() is False


def test_the_strict_formats_reject_text():
    """Negative control: a line with any word in it does not pass the format a test pins."""
    ok = "SQL_ADAPT_MEMO_SUMMARY s=600 hits=10 misses=2 size=12"
    assert SQL_RE.match(ok)
    assert not SQL_RE.match(ok + " sql=SELECT")
    assert not SQL_RE.match(ok.replace("hits=10", "hits=ten"))
    assert not SEARCH_RE.match("MEMORY_SEARCH_EMBED_SUMMARY s=600 searches=1 embeds=1 reused=1 user=member_a")


SENTINEL = "Zq9SentinelWords7"


def _assert_summary_lines_are_strict(caplog, name, regex):
    """Every captured record (root logger, any logger) is free of the sentinel, and the instrument's lines are the strict ones."""
    ps.flush()
    texts = [r.getMessage() for r in caplog.records]
    assert not any(SENTINEL in m for m in texts), texts
    lines = [m for m in texts if m.startswith(f"{name}_SUMMARY")]
    assert lines and all(regex.match(x) for x in lines), lines


# ── A5: the SQL rewrite memo ──────────────────────────────────────────────────────────────

def test_sql_memo_summary_counts_hits_and_misses_and_changes_no_rewrite(monkeypatch, caplog):
    import db_pool

    caplog.set_level(logging.INFO, logger="db_pool")
    sqls = ["SELECT * FROM t WHERE a = ? AND b = ?", "UPDATE t SET a = ? WHERE id = ?", "SELECT datetime('now')"]
    monkeypatch.setattr(db_pool, "_SQL_MEMO_SUMMARY", None)
    db_pool._adapt_sql_memo.cache_clear()
    off = [db_pool._adapt_params(q, [1, 2]) for q in sqls * 3]
    clk = Clock()
    db_pool._adapt_sql_memo.cache_clear()
    monkeypatch.setattr(db_pool, "_SQL_MEMO_BASE", [0, 0])
    monkeypatch.setattr(db_pool, "_SQL_MEMO_SUMMARY",
                        ps.Summary("SQL_ADAPT_MEMO", ("hits", "misses", "size"), fill=db_pool._sql_memo_fill, clock=clk,
                                   log=db_pool.logger))
    on = [db_pool._adapt_params(q, [1, 2]) for q in sqls * 3]
    assert on == off                                         # behaviour-neutral
    assert _lines(caplog, "SQL_ADAPT_MEMO") == []
    clk.t += ps.SUMMARY_EVERY_S
    db_pool._adapt_params(sqls[0], [1, 2])                   # a 10th call: a hit, then the line
    (line,) = _lines(caplog, "SQL_ADAPT_MEMO")
    assert SQL_RE.match(line) and line.endswith("hits=7 misses=3 size=3")
    assert "SELECT" not in line


def test_a_broken_sql_instrument_never_breaks_the_rewrite(monkeypatch):
    import db_pool

    good = db_pool._adapt_params("SELECT ? , ?", [1, 2])
    monkeypatch.setattr(db_pool, "_SQL_MEMO_SUMMARY", ps.Summary("X", (), fill=lambda c: 1 / 0, every_s=0))
    assert db_pool._adapt_params("SELECT ? , ?", [1, 2]) == good


# ── #2460: the palace MiniLM batches ──────────────────────────────────────────────────────

def _ef(monkeypatch, dyn):
    import palace_embed

    class Base:
        def _forward(self, documents, batch_size=32):
            return ("fixed-pad", tuple(documents))

    class EF(palace_embed.DynamicPadMixin, Base):
        pass
    monkeypatch.setattr(palace_embed, "embed_dynamic", dyn)
    monkeypatch.setattr(palace_embed, "_FALLBACK_LOGGED", True)   # no once-per-process warning state leaks out of a test
    return EF()


def test_palace_embed_summary_counts_calls_texts_buckets_and_fallback(monkeypatch, caplog):
    import palace_embed

    caplog.set_level(logging.INFO, logger="palace_embed")
    clk = Clock()
    monkeypatch.setattr(palace_embed, "_EMBED_SUMMARY",
                        ps.Summary("PALACE_EMBED", ("calls", "texts", "ms_sum", "fallback"),
                                   {"ms": ps.MS_BUCKETS, "len": ps.LEN_BUCKETS}, clock=clk, log=palace_embed.logger))
    ef = _ef(monkeypatch, lambda self, docs, bs: ("dynamic", tuple(docs)))
    assert ef._forward(["a private memory", "b"]) == ("dynamic", ("a private memory", "b"))
    assert ef._forward(["c"]) == ("dynamic", ("c",))

    def boom(self, docs, bs):
        raise ValueError("no tokenizer")
    ef2 = _ef(monkeypatch, boom)
    assert ef2._forward(["d"]) == ("fixed-pad", ("d",))       # the fallback answer, unchanged
    clk.t += ps.SUMMARY_EVERY_S
    assert ef2._forward([]) == ("fixed-pad", ())              # an empty call is counted too, then the line
    (line,) = _lines(caplog, "PALACE_EMBED")
    assert EMBED_RE.match(line) and "private" not in line
    f = dict(kv.split("=") for kv in line.split()[1:])
    assert (f["calls"], f["texts"], f["fallback"]) == ("4", "4", "1")
    assert f["len_le1"] == "3" and f["len_le2"] == "1" and f["ms_le5"] == "4"


def test_palace_embed_is_unchanged_with_the_instrument_off_or_broken(monkeypatch):
    import palace_embed

    ef = _ef(monkeypatch, lambda self, docs, bs: ("dynamic", tuple(docs)))
    monkeypatch.setattr(palace_embed, "_EMBED_SUMMARY", None)
    off = ef._forward(["x", "y"])

    class Broken:
        def observe(self, *_a, **_k):
            raise RuntimeError("boom")
    monkeypatch.setattr(palace_embed, "_EMBED_SUMMARY", Broken())
    assert ef._forward(["x", "y"]) == off == ("dynamic", ("x", "y"))

    def raises(self, docs, bs):
        raise KeyError("dyn")

    class Base2:
        def _forward(self, documents, batch_size=32):
            raise OSError("model gone")

    class EF2(palace_embed.DynamicPadMixin, Base2):
        pass
    monkeypatch.setattr(palace_embed, "embed_dynamic", raises)
    with pytest.raises(OSError):                              # the call's own exception still propagates, untouched
        EF2()._forward(["z"])


# ── A4: the search query embed (real in-memory chroma, a counting embedder) ─────────────────────

def _search_setup():
    """A real in-memory chroma collection with a counting embedder (skipped where chromadb is not installed)."""
    chromadb = pytest.importorskip("chromadb")
    np = pytest.importorskip("numpy")
    from chromadb.api.types import EmbeddingFunction

    import memory_service

    class _CountingEF(EmbeddingFunction):
        def __init__(self):
            self.calls = 0

        def __call__(self, input):
            self.calls += 1
            out = []
            for t in input:
                raw = np.frombuffer(hashlib.sha256(str(t).encode()).digest()[:16], dtype=np.uint8).astype(np.float32) - 127.5
                out.append((raw / np.linalg.norm(raw)).astype(np.float32))
            return out

        @staticmethod
        def name() -> str:
            return "zoe-test-counting-ps"

        def get_config(self):
            return {}

        @staticmethod
        def build_from_config(config):
            return _CountingEF()

    ef = _CountingEF()
    col = chromadb.EphemeralClient().create_collection(f"t{uuid.uuid4().hex}", embedding_function=ef)
    rows = [(f"o{i}", f"other household note {i}", {"user_id": f"other_{i}", "status": "approved", "confidence": 0.7})
            for i in range(5)] + [("m0", "the member's own note about the garden", {"user_id": "member_a", "status": "approved",
                                                                                     "confidence": 0.8})]
    col.add(ids=[r[0] for r in rows], documents=[r[1] for r in rows], metadatas=[r[2] for r in rows])
    ef.calls = 0
    svc = memory_service.MemoryService(data_dir="/nonexistent/zoe-test-perf-summary")
    svc._collection = lambda: col
    return memory_service, svc, ef


def _flat(hits):
    return [(h.id, h.text, sorted(h.metadata.items()), h.score) for h in hits]


@pytest.mark.parametrize("old_path", [False, True])
def test_search_embed_summary_agrees_with_the_embedder_and_changes_no_result(monkeypatch, caplog, old_path):
    ms, svc, ef = _search_setup()
    caplog.set_level(logging.INFO, logger="memory_service")
    if old_path:   # the pre-A4 path: two query_texts calls, two embeds
        monkeypatch.setattr(ms, "_query_embeddings_once", lambda c, q: None)
    monkeypatch.setattr(ms, "_SEARCH_EMBED_SUMMARY", None)
    off = _flat(svc._semantic_search("garden", "member_a", 5))
    clk = Clock()
    monkeypatch.setattr(ms, "_SEARCH_EMBED_SUMMARY",
                        ps.Summary("MEMORY_SEARCH_EMBED", ("searches", "embeds", "reused"), clock=clk, log=ms.logger))
    ef.calls = 0
    on = _flat(svc._semantic_search("garden", "member_a", 5))
    truth = ef.calls
    clk.t += ps.SUMMARY_EVERY_S
    ms._SEARCH_EMBED_SUMMARY.tick()
    assert on == off                                          # behaviour-neutral
    (line,) = _lines(caplog, "MEMORY_SEARCH_EMBED")
    assert SEARCH_RE.match(line)
    f = dict(kv.split("=") for kv in line.split()[1:])
    assert f["searches"] == "1" and int(f["embeds"]) == truth == (2 if old_path else 1)   # the instrument equals the ground truth
    assert f["reused"] == ("0" if old_path else "1")


def test_emit_on_the_loop_never_takes_a_lock_or_starts_a_thread():
    """The FIRST emit() on a running loop must not wait: the worker lock is held by another thread and Thread.start is slow, yet
    emit returns at once and a ticker on the loop keeps ticking. The line waits in the queue until the worker starts."""
    import asyncio
    import threading
    import time as _time

    ps.flush()
    ps._stop_worker()                           # drained and stopped
    ps._worker = None                           # the state before any worker exists
    started = []
    real_start = threading.Thread.start

    def slow_start(self):
        _time.sleep(1.0)
        started.append(self.name)
        return real_start(self)

    lg = logging.getLogger("perf_summary_nolock_test")
    lg.handlers[:] = []
    lg.setLevel(logging.INFO)
    lg.propagate = False
    seen = []

    class H(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    lg.addHandler(H())
    holder_has_lock, release_lock = threading.Event(), threading.Event()

    def hold():
        with ps._worker_lock:
            holder_has_lock.set()
            release_lock.wait(1.5)   # old code blocks here until this lapses

    t = threading.Thread(target=hold)
    t.start()
    holder_has_lock.wait(5)
    threading.Thread.start = slow_start
    try:
        async def on_loop():
            ticks = []

            async def ticker():
                while True:
                    ticks.append(1)
                    await asyncio.sleep(0.01)

            tk = asyncio.create_task(ticker())
            await asyncio.sleep(0.05)
            t0 = _time.monotonic()
            ps.emit(lg, "NOLOCK %d", 1)
            took = _time.monotonic() - t0
            n0 = len(ticks)
            await asyncio.sleep(0.1)
            tk.cancel()
            return took, len(ticks) - n0

        took, ticked = asyncio.run(on_loop())
    finally:
        threading.Thread.start = real_start
        release_lock.set()
        t.join()
    assert took < 0.2                           # old code: blocked on the held lock, then on the slow Thread.start
    assert ticked >= 3 and not started          # the loop kept ticking and no thread was started on it
    assert not seen                             # the line waits in the queue (no worker yet)
    ps.flush()                                  # off the loop: starts the worker, which writes it
    assert seen == ["NOLOCK 1"]


def _fresh_worker_state():
    ps.flush()
    ps._stop_worker()
    ps._worker = None


def test_startup_hook_starts_no_thread_with_every_instrument_flag_off(monkeypatch):
    """With only flag-gated instruments registered and their flags off, the start-up hook starts nothing. Control: calling
    start_worker() unconditionally (the old lifespan line) starts a thread."""
    _fresh_worker_state()
    monkeypatch.setattr(ps, "INSTRUMENTS", {"a.py": "ZOE_TEST_PERF_FLAG_A", "b.py": "ZOE_TEST_PERF_FLAG_B"})
    monkeypatch.delenv("ZOE_TEST_PERF_FLAG_A", raising=False)
    monkeypatch.delenv("ZOE_TEST_PERF_FLAG_B", raising=False)
    assert ps.start_worker_if_needed() is False and ps._worker is None
    ps.start_worker()                                   # control: the unconditional call does start one
    assert ps._worker is not None and ps._worker.is_alive()
    _fresh_worker_state()
    monkeypatch.setenv("ZOE_TEST_PERF_FLAG_B", "1")
    assert ps.start_worker_if_needed() is True and ps._worker.is_alive()
    _fresh_worker_state()


def test_always_on_instrument_starts_the_worker(monkeypatch):
    _fresh_worker_state()
    monkeypatch.setattr(ps, "INSTRUMENTS", {"a.py": None})
    assert ps.start_worker_if_needed() is True and ps._worker.is_alive()
    _fresh_worker_state()


def test_off_loop_emit_starts_the_worker_for_lines_queued_on_the_loop():
    """A flag turned on later: lines queued on the loop with no worker are written once any off-loop emit happens."""
    import asyncio

    _fresh_worker_state()
    seen = []
    lg = logging.getLogger("perf_summary_late_start_test")
    lg.handlers[:] = [type("H", (logging.Handler,), {"emit": lambda self, r: seen.append(r.getMessage())})()]
    lg.setLevel(logging.INFO)
    lg.propagate = False

    async def on_loop():
        ps.emit(lg, "QUEUED %d", 1)

    asyncio.run(on_loop())
    assert ps._worker is None and not seen
    ps.emit(lg, "OFFLOOP %d", 2)                        # off the loop: starts the worker, writes inline
    assert ps._worker is not None and ps._worker.is_alive()
    ps.flush()
    assert sorted(seen) == ["OFFLOOP 2", "QUEUED 1"]
    _fresh_worker_state()


def test_instrument_register_covers_every_call_site():
    """Every service module that calls perf_summary.emit or builds a perf_summary.Summary is a key of INSTRUMENTS, and no key is stale."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    pat = re.compile(r"perf_summary\.(?:emit|Summary)\(")
    users = {p.name for p in root.glob("*.py") if p.name != "perf_summary.py" and pat.search(p.read_text(encoding="utf-8"))}
    assert users == set(ps.INSTRUMENTS), (users ^ set(ps.INSTRUMENTS))


class _LoopWatchLock:
    """A real lock that records every acquire made from the thread running the event loop (``loop_ident``)."""

    def __init__(self):
        self._l = threading.Lock()
        self.loop_ident = None
        self.on_loop = []

    def acquire(self, blocking=True, timeout=-1):
        if threading.get_ident() == self.loop_ident:
            self.on_loop.append("acquire")
        return self._l.acquire(blocking, timeout)

    def release(self):
        self._l.release()

    def locked(self):
        return self._l.locked()

    __enter__ = acquire

    def __exit__(self, *_a):
        self.release()


def test_on_loop_observe_tick_and_emit_take_no_lock_and_drain_once_the_worker_starts(monkeypatch):
    """Review of #2521: on the event loop (the SQL path) observe/add/tick/emit must take NO lock, neither the summary lock nor the
    worker lock, and must not start a thread. With no worker yet the work waits in the queue, and is applied correctly once an
    off-loop flush starts the worker. Control: the same summary used off the loop does take its lock (the probe works)."""
    import asyncio

    _fresh_worker_state()
    seen = []
    lg = logging.getLogger("perf_summary_lockfree_test")
    lg.handlers[:] = [type("H", (logging.Handler,), {"emit": lambda self, r: seen.append(r.getMessage())})()]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    clk = Clock()
    s = ps.Summary("LOCKFREE", ("a", "b"), {"ms": ps.MS_BUCKETS}, every_s=10, clock=clk, log=lg)
    s.lock = _LoopWatchLock()
    wlock = _LoopWatchLock()
    monkeypatch.setattr(ps, "_worker_lock", wlock)

    async def on_loop():
        s.lock.loop_ident = wlock.loop_ident = threading.get_ident()
        for _ in range(3):
            s.observe({"ms": 7.0}, a=1)
        s.add(b=2)
        clk.t += 11
        assert s.tick() is True                  # queued; a second tick before the worker ran queues nothing more
        assert s.tick() is False
        ps.emit(lg, "LOOPLINE %d", 1)

    asyncio.run(on_loop())
    assert s.lock.on_loop == [] and wlock.on_loop == []   # not one lock acquire on the loop thread
    assert ps._worker is None and not seen                # nothing started on the loop; the work waits in the queue
    ps.flush()                                            # off the loop: starts the worker, which applies and writes it
    assert seen == ["LOCKFREE_SUMMARY s=11 a=3 b=2 ms_le5=0 ms_le10=3 ms_le20=0 ms_le50=0 ms_le100=0 ms_le200=0 ms_le500=0 ms_gt500=0",
                    "LOOPLINE 1"]
    s.lock.loop_ident = threading.get_ident()             # control: off the loop the same call does take the summary lock
    s.add(a=1)
    assert s.lock.on_loop == ["acquire"]
    _fresh_worker_state()


def test_lifespan_starts_the_worker_through_a_thread_not_on_the_loop():
    """Review of #2521: main.lifespan runs on the event loop, and start_worker_if_needed takes a lock and calls Thread.start, so it
    must be handed to asyncio.to_thread and never called directly there."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8"))
    (life,) = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"]

    def named(node):
        return isinstance(node, ast.Attribute) and node.attr == "start_worker_if_needed"

    direct = [c for c in ast.walk(life) if isinstance(c, ast.Call) and named(c.func)]
    via_thread = [c for c in ast.walk(life) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                  and c.func.attr == "to_thread" and c.args and named(c.args[0])]
    assert direct == [] and len(via_thread) == 1


def test_a_line_queued_on_the_loop_keeps_the_callers_traffic_class(monkeypatch):
    """Review of #2521 (Codex): the worker thread does not share the caller's ContextVars, so a line queued under a harness / ci
    traffic class must still be written with that class (the app-log formatter's `` traffic=`` suffix), and a household line
    stays unsuffixed. Control: the same formatter in this (unbound) thread adds no suffix."""
    import asyncio

    import traffic_class
    from logging_setup import TrafficClassFormatter

    monkeypatch.delenv("ZOE_TRAFFIC_CLASS", raising=False)
    _fresh_worker_state()
    seen = []

    class H(logging.Handler):
        def emit(self, record):
            seen.append(self.format(record))

    h = H()
    h.setFormatter(TrafficClassFormatter("%(message)s"))
    lg = logging.getLogger("perf_summary_traffic_test")
    lg.handlers[:] = [h]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    clk = Clock()
    s = ps.Summary("TCSUM", ("n",), every_s=10, clock=clk, log=lg)

    async def on_loop():
        tok = traffic_class.bind("harness")
        try:
            ps.emit(lg, "TCLINE %d", 1)
            s.add(n=1)
            clk.t += 11
            assert s.tick() is True
        finally:
            traffic_class.reset(tok)
        tok = traffic_class.bind("ci")
        try:
            ps.emit(lg, "TCLINE %d", 2)
        finally:
            traffic_class.reset(tok)
        ps.emit(lg, "TCLINE %d", 3)                   # household (no class bound)

    asyncio.run(on_loop())
    ps.flush()
    assert seen == ["TCLINE 1 traffic=harness", "TCSUM_SUMMARY s=11 n=1 traffic=harness", "TCLINE 2 traffic=ci", "TCLINE 3"]
    seen.clear()
    lg.info("DIRECT")                                 # control: this thread has no class bound, so no suffix
    assert seen == ["DIRECT"]
    _fresh_worker_state()


def test_the_idle_worker_holds_no_item():
    """Review of #2521 (privacy): once a queued line is written, the worker keeps no reference to it (its args) while it waits
    for the next item. A weakref to an argument is dead shortly after the write, with nothing else queued."""
    import asyncio
    import gc
    import time as _time
    import weakref

    _fresh_worker_state()
    ps.start_worker()
    wrote = threading.Event()

    class H(logging.Handler):
        def emit(self, record):
            record.getMessage()
            wrote.set()

    lg = logging.getLogger("perf_summary_idle_test")
    lg.handlers[:] = [H()]
    lg.setLevel(logging.INFO)
    lg.propagate = False

    class Arg:
        def __str__(self):
            return "arg"

    async def on_loop():
        a = Arg()
        ps.emit(lg, "IDLE %s", a)
        return weakref.ref(a)

    ref = asyncio.run(on_loop())
    assert wrote.wait(5)
    deadline = _time.monotonic() + 2.0
    while ref() is not None and _time.monotonic() < deadline:   # the worker finishes the item and blocks on the next get
        gc.collect()
        _time.sleep(0.02)
    assert ref() is None
    _fresh_worker_state()


def test_no_caller_ever_runs_a_handler_on_or_off_the_loop():
    """Review of #2521: the off-loop close-out (memory-search / palace-embed threads) and a plain off-loop emit must not write
    through the handlers in the caller's thread either: every write happens in the perf-summary thread. The handler raises
    anywhere else (and records it, since the instrument swallows the raise)."""
    _fresh_worker_state()
    wrong, seen = [], []

    class WorkerOnly(logging.Handler):
        def emit(self, record):
            if threading.current_thread().name != "perf-summary-log":
                wrong.append(threading.current_thread().name)
                raise RuntimeError("a caller ran a log handler")
            seen.append(record.getMessage())

    lg = logging.getLogger("perf_summary_workeronly_test")
    lg.handlers[:] = [WorkerOnly()]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    clk = Clock()
    s = ps.Summary("WONLY", ("n",), every_s=10, clock=clk, log=lg, after=lambda: ps.emit(lg, "AFTER %d", 1))

    def search_thread():
        s.add(n=2)
        clk.t += 11
        assert s.tick() is True
        ps.emit(lg, "PLAIN %d", 3)

    t = threading.Thread(target=search_thread, name="memory-search-like")
    t.start()
    t.join()
    ps.flush()
    assert wrong == []
    assert sorted(seen) == ["AFTER 1", "PLAIN 3", "WONLY_SUMMARY s=11 n=2"]
    _fresh_worker_state()


# ── the real emitters, driven with text a person could have supplied ───────────────────────────────────

def test_sql_memo_emitter_never_logs_the_sql_or_its_parameters(monkeypatch, caplog):
    """REAL ``db_pool._adapt_params`` + the real summary line, with the sentinel in the SQL text and in a parameter. Negative
    control run: adding the sql text to ``_sql_memo_fill``'s output line -> red."""
    import db_pool

    caplog.set_level(logging.INFO)
    clk = Clock()
    db_pool._adapt_sql_memo.cache_clear()
    monkeypatch.setattr(db_pool, "_SQL_MEMO_BASE", [0, 0])
    monkeypatch.setattr(db_pool, "_SQL_MEMO_SUMMARY",
                        ps.Summary("SQL_ADAPT_MEMO", ("hits", "misses", "size"), fill=db_pool._sql_memo_fill, clock=clk,
                                   log=db_pool.logger))
    sql = f"SELECT * FROM notes WHERE title = '{SENTINEL}' AND owner = ?"
    for _ in range(3):
        db_pool._adapt_params(sql, [SENTINEL])
    clk.t += ps.SUMMARY_EVERY_S
    db_pool._adapt_params(sql, [SENTINEL])
    _assert_summary_lines_are_strict(caplog, "SQL_ADAPT_MEMO", SQL_RE)


def test_palace_embed_emitter_never_logs_the_embedded_text(monkeypatch, caplog):
    """REAL ``DynamicPadMixin._forward`` with the sentinel as the texts embedded (dynamic path and fallback path). Negative control
    run: adding the first text to the summary line -> red."""
    import palace_embed

    caplog.set_level(logging.INFO)
    clk = Clock()
    monkeypatch.setattr(palace_embed, "_EMBED_SUMMARY",
                        ps.Summary("PALACE_EMBED", ("calls", "texts", "ms_sum", "fallback"),
                                   {"ms": ps.MS_BUCKETS, "len": ps.LEN_BUCKETS}, clock=clk, log=palace_embed.logger))
    ef = _ef(monkeypatch, lambda self, docs, bs: ("dynamic", tuple(docs)))
    ef._forward([SENTINEL, f"{SENTINEL} second note"])

    def boom(self, docs, bs):
        raise ValueError(f"no tokenizer for {SENTINEL}")
    ef2 = _ef(monkeypatch, boom)
    ef2._forward([SENTINEL])                                  # the fallback path
    clk.t += ps.SUMMARY_EVERY_S
    ef2._forward([SENTINEL])
    _assert_summary_lines_are_strict(caplog, "PALACE_EMBED", EMBED_RE)


def test_search_embed_emitter_never_logs_the_query_or_the_notes(monkeypatch, caplog):
    """REAL ``MemoryService._semantic_search`` over a real in-memory collection, with the sentinel as the query and as a stored
    note. Negative control run: adding the query to the summary line -> red."""
    ms, svc, ef = _search_setup()
    caplog.set_level(logging.INFO)
    clk = Clock()
    svc._collection().add(ids=["s0"], documents=[f"{SENTINEL} note"],
                          metadatas=[{"user_id": "member_a", "status": "approved", "confidence": 0.9}])
    monkeypatch.setattr(ms, "_SEARCH_EMBED_SUMMARY",
                        ps.Summary("MEMORY_SEARCH_EMBED", ("searches", "embeds", "reused"), clock=clk, log=ms.logger))
    svc._semantic_search(SENTINEL, "member_a", 5)
    clk.t += ps.SUMMARY_EVERY_S
    ms._SEARCH_EMBED_SUMMARY.tick()
    _assert_summary_lines_are_strict(caplog, "MEMORY_SEARCH_EMBED", SEARCH_RE)


def test_a_blocked_worker_cannot_grow_the_backlog_past_the_cap(monkeypatch, caplog):
    """A worker that EXISTS but is stuck (the old cap applied only with no worker): push cap+N items and the backlog never
    exceeds the cap, the newest are kept, and exactly N were dropped. Negative control run: the cap check restored to
    ``_worker is None and ...`` -> the backlog test fails (it grows to cap+N)."""
    import queue

    cap, extra = 50, 7
    fresh = queue.SimpleQueue()
    monkeypatch.setattr(ps, "_q", fresh)
    monkeypatch.setattr(ps, "_MAX_BACKLOG", cap)
    monkeypatch.setattr(ps, "_dropped", 0)
    monkeypatch.setattr(ps, "_worker", threading.Thread(target=lambda: None))   # present, and never draining
    for i in range(cap + extra):
        ps._put(("log", logging.getLogger("x"), "n=%d", (i,)))
        assert fresh.qsize() <= cap
    assert fresh.qsize() == cap and ps._dropped == extra
    kept = []
    while not fresh.empty():
        kept.append(fresh.get_nowait()[0][3][0])
    assert kept == list(range(extra, cap + extra))                  # the oldest went, the newest stayed, in order
    caplog.set_level(logging.INFO, logger="perf_summary")
    monkeypatch.setattr(ps, "_reported", 0)
    ps._report_drops()                                              # the worker's numbers-only report, once the backlog is empty
    assert [r.getMessage() for r in caplog.records if "DROPPED" in r.getMessage()] == [f"PERF_SUMMARY_DROPPED total={extra}"]
