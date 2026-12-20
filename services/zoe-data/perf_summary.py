"""perf_summary - counters that log ONE summary line per ``SUMMARY_EVERY_S``, never a line per call.

The measurement-gap instruments (gap audit 2026-11-14.6) need a live number for code that runs many times a minute: the SQL
rewrite memo (``db_pool``), the search query embed (``memory_service``) and the palace MiniLM batches (``palace_embed``). A line per
call would flood the app log, so each keeps plain counters and a fixed-bucket histogram, and the call that finds the interval
elapsed writes one ``<NAME>_SUMMARY`` line and starts the next interval. Codes, counts and milliseconds only: the line never carries
text, ids or arguments.

Cost per call. Off the event loop: one lock, one monotonic read, a few integer adds. ON the event loop (the SQL path runs there) NO lock
is ever taken: an observation is ``put_nowait`` on a SimpleQueue and applied by the background thread, and ``tick`` is one monotonic read
plus plain attribute reads; when the interval has elapsed the locked close-out is queued for that thread too.

An interval with no call writes nothing (and its counts wait for the next call): a quiet service is silent, not zero.
Buckets are fixed so the scorecard can merge lines across intervals and restarts (``labs/felt-scorecard``).
"""
from __future__ import annotations

import asyncio
import atexit
import bisect
import logging
import queue
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

SUMMARY_EVERY_S = 600.0                         # one line per 10 minutes of activity, at most
MS_BUCKETS = (5, 10, 20, 50, 100, 200, 500)     # upper edges, ms; the last bucket is "gt500"
LEN_BUCKETS = (1, 2, 4, 8, 16, 32)              # upper edges, texts per batch; the last bucket is "gt32"


# The summary line is written by the log handlers (file I/O, rotation), and NO caller ever waits on them: not the event loop (the SQL
# path runs there), and not an off-loop caller either (a memory-search or palace-embed thread, a forget's awaited matching thread).
# Every line is QUEUED (``put_nowait`` on a SimpleQueue: no lock a caller can wait on) as a format string plus codes and counts, and
# one background thread writes it. The thread is started by ``start_worker()`` from a non-loop context: app startup
# (``main.lifespan``) or the first off-loop emit/observe/flush. A line queued on the loop before it exists simply waits.
# Importing this module starts nothing. The queue is drained at interpreter exit. The backlog is capped
# (``_MAX_BACKLOG``, checked with ``qsize()``: no lock, whatever the worker's state; past it the oldest item is dropped and counted).
_q: "queue.SimpleQueue" = queue.SimpleQueue()
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_MAX_BACKLOG = 50_000

# The caller's traffic class (``traffic_class``: household / harness / probe / ci) travels WITH each queued item: the app-log formatter
# reads it from a ContextVar, which the worker thread does not share, so without this a harness line written by the worker would look
# like household traffic. One ContextVar ``get`` on the loop (no lock, no copy of the whole context); the worker sets it around the item.
try:
    import traffic_class as _traffic_class

    _tc_var = _traffic_class._current
except Exception:  # noqa: BLE001 - no traffic class: lines are written as before
    _tc_var = None


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


_EMPTY = object()
_dropped = 0        # items discarded to hold the cap (a plain integer: a lost increment under a race only under-counts)
_reported = 0       # the part of ``_dropped`` the worker has already written


def _put(item) -> None:
    """The ONLY thing a caller does with the queue: a lock-free ``put_nowait``. The backlog is capped whatever the worker's state (a
    stopped or blocked worker would otherwise let it grow without bound): past the cap the OLDEST item is discarded (``get_nowait``:
    no lock a caller waits on) and counted, so the newest are kept."""
    global _dropped
    if _q.qsize() >= _MAX_BACKLOG:
        try:
            old = _q.get_nowait()
        except queue.Empty:
            old = _EMPTY
        _dropped += 1
        if old is None:                  # never swallow the stop marker
            _q.put_nowait(None)
        elif isinstance(old, threading.Event):
            old.set()                    # a flush() marker must never leave its waiter hanging
    _q.put_nowait((item, _tc_var.get() if _tc_var is not None else None))


def _start_if_waiting() -> None:
    """Off the loop only: start the worker when items queued on the loop are waiting for it (a flag turned on after start-up)."""
    if _worker is None and not _q.empty():
        start_worker()


def _drain() -> None:
    while True:
        item = _q.get()
        if item is None:
            return
        try:
            _handle(item)
            _report_drops()
        except Exception:  # noqa: BLE001 - an instrument never breaks anything
            pass
        item = None   # hold nothing while idle: a queued item (a log line's args) must not outlive its write


def _report_drops() -> None:
    """Worker only, once the backlog is drained: one numbers-only line saying how many items the cap discarded since the last."""
    global _reported
    n = _dropped
    if n != _reported and _q.empty():
        _reported = n
        logger.info("PERF_SUMMARY_DROPPED total=%d", n)


def _handle(item) -> None:
    """One queued item. A function of its own so every reference it unpacks dies when it returns."""
    if isinstance(item, threading.Event):   # a flush() marker: everything queued before it has been written
        item.set()
        return
    item, cls = item
    token = _tc_var.set(cls) if _tc_var is not None else None   # the queuing caller's traffic class, for this item only
    try:
        kind = item[0]
        if kind == "obs":                        # an observation made on the loop: applied here, under the summary lock
            item[1]._observe(item[2], item[3])
        elif kind == "tick":                     # an elapsed interval seen on the loop: the locked close-out runs here
            item[1]._close(item[2], run_after=False)
        else:
            _, log, msg, args = item
            log.info(msg, *args)
    finally:
        if token is not None:
            _tc_var.reset(token)


def _stop_worker() -> None:
    w = _worker
    if w is not None and w.is_alive():
        _q.put(None)
        w.join(timeout=2.0)


def start_worker() -> None:
    """Start the log-writing thread if it is not running. Call it from a non-loop context only (it takes a lock and starts a thread)."""
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_drain, name="perf-summary-log", daemon=True)
            _worker.start()
            atexit.register(_stop_worker)


# -- the ONE register of instruments that log through this module (a new instrument adds itself here) --------------------------------
# module -> the flag it sits behind, or None when it is always on. ``tests`` pins this against every ``perf_summary.emit`` /
# ``Summary(`` call site in the service source, so an instrument that is not listed fails CI. The worker thread starts at app start-up
# only when ``any_instrument_on()``; with every entry flag-gated and every flag off, the service starts with no extra thread.
INSTRUMENTS: dict = {
    "db_pool.py": None,                 # SQL_ADAPT_MEMO_SUMMARY: every SQL call
    "memory_service.py": None,          # MEMORY_SEARCH_EMBED_SUMMARY: every memory search
    "palace_embed.py": None,            # PALACE_EMBED_SUMMARY: every palace embed
    "alarm_ring_lateness.py": None,     # ALARM_RING_SEEN: every alarm read/change
    "value_correction.py": None,        # FORGET_CORRECTION_HELD: every forget
}


def any_instrument_on() -> bool:
    """True when at least one registered instrument can emit: an always-on one (flag None) or one whose flag is on."""
    try:
        from typed_env import env_bool

        return any(flag is None or env_bool(flag, False) for flag in INSTRUMENTS.values())
    except Exception:  # noqa: BLE001
        return False


def start_worker_if_needed() -> bool:
    """App start-up hook: start the writer thread only when an instrument can emit. True when it was started."""
    if not any_instrument_on():
        return False
    start_worker()
    return True


def emit(log: logging.Logger, msg: str, *args) -> None:
    """Queue one log line for the background thread; the caller never runs a handler. ``args`` are codes and counts only (never a
    person's words). Off the loop it also starts the worker if none is running. The worker itself (a close-out it runs) writes inline."""
    if threading.current_thread() is _worker:
        log.info(msg, *args)
        return
    if _worker is None and not _on_loop():
        try:
            start_worker()   # off the loop: safe to take the lock and start the thread
        except Exception:  # noqa: BLE001 - the line waits in the queue (capped) for a later start
            pass
    _put(("log", log, msg, args))


def flush() -> None:
    """Wait until every queued line has been written (tests, shutdown). Starts the worker if needed; not for the event loop."""
    start_worker()
    done = threading.Event()
    _q.put(done)
    done.wait(10.0)


def bucket_names(prefix: str, edges: tuple) -> list:
    return [f"{prefix}_le{e}" for e in edges] + [f"{prefix}_gt{edges[-1]}"]


class Summary:
    """Named integer counters plus optional histograms; ``tick`` writes the line when the interval has elapsed."""

    def __init__(self, name: str, counters: tuple, hists: Optional[dict] = None, *, every_s: float = SUMMARY_EVERY_S,
                 clock: Callable[[], float] = time.monotonic, log: Optional[logging.Logger] = None,
                 fill: Optional[Callable[[dict], None]] = None, after: Optional[Callable[[], None]] = None):
        """``fill(counters)``, when given, sets counters at write time (a delta of numbers the caller keeps anyway) and runs
        UNDER the lock, so it must stay cheap and must never log. ``after()``, when given, runs once per written line with the
        lock RELEASED: the place for work that may write a log line or otherwise block."""
        self.name, self.counters, self.hists, self.fill = name, tuple(counters), dict(hists or {}), fill
        self.after = after
        self.every_s, self.clock, self.log = every_s, clock, log or logger
        self.lock = threading.Lock()
        self._tick_queued = False   # set on the loop when a close-out is queued, cleared by the worker: one queued close-out at a time
        self._reset(clock())

    def _reset(self, now: float) -> None:
        self.started = now
        self.c = dict.fromkeys(self.counters, 0)
        self.h = {k: [0] * (len(edges) + 1) for k, edges in self.hists.items()}

    def add(self, **inc: int) -> None:
        """Add to counters (unknown names are ignored) and a tick. Never raises."""
        self.observe({}, **inc)

    def observe(self, values: dict, **inc: int) -> None:
        """One observation per histogram named in ``values`` (plus counter adds) and a tick. Never raises. On the event loop it
        takes no lock: the observation is queued and applied by the worker thread."""
        try:
            if _on_loop():
                _put(("obs", self, values, inc))
            else:
                _start_if_waiting()
                self._observe(values, inc)
        except Exception:  # noqa: BLE001
            return
        self.tick()

    def _observe(self, values: dict, inc: dict) -> None:
        with self.lock:
            for hist, value in values.items():
                edges = self.hists.get(hist)
                if edges is not None:
                    self.h[hist][bisect.bisect_left(edges, value)] += 1
            for k, v in inc.items():
                if k in self.c:
                    self.c[k] += int(v)

    def tick(self) -> bool:
        """Write the line and start the next interval when it has elapsed. True when a line was written (or, on the event loop,
        queued for the worker thread). Never raises."""
        try:
            now = self.clock()
            if now - self.started < self.every_s:
                return False
            if _on_loop():   # no lock here: the locked close-out (fill, counters, reset) is queued; ``after`` is lock-free by contract
                if self._tick_queued:
                    return False
                self._tick_queued = True
                _put(("tick", self, now))
                self._run_after()
                return True
            return self._close(now)
        except Exception:  # noqa: BLE001 - an instrument never breaks the call it measures
            return False

    def _run_after(self) -> None:
        if self.after is not None:
            try:
                self.after()   # lock released: a synchronous log write here cannot stall a thread waiting on the lock
            except Exception:  # noqa: BLE001
                pass

    def _close(self, now: float, *, run_after: bool = True) -> bool:
        """Off the loop only (a caller's thread, or the worker): the locked close-out and the line."""
        try:
            if now - self.started < self.every_s:
                return False
            with self.lock:
                if now - self.started < self.every_s:
                    return False
                if self.fill is not None:
                    self.fill(self.c)
                span, c, h = now - self.started, self.c, self.h
                self._reset(now)
            if run_after:
                self._run_after()
            parts = [f"s={int(span)}"] + [f"{k}={int(v)}" for k, v in c.items()]
            for k, edges in self.hists.items():
                parts += [f"{n}={v}" for n, v in zip(bucket_names(k, edges), h[k])]
            emit(self.log, "%s_SUMMARY %s", self.name, " ".join(parts))
            return True
        except Exception:  # noqa: BLE001 - an instrument never breaks the call it measures
            return False
        finally:
            self._tick_queued = False   # after the reset: the loop may queue the NEXT interval's close-out
