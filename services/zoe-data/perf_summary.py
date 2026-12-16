"""perf_summary - counters that log ONE summary line per ``SUMMARY_EVERY_S``, never a line per call.

The measurement-gap instruments (gap audit 2026-11-14.6) need a live number for code that runs many times a minute: the SQL
rewrite memo (``db_pool``), the search query embed (``memory_service``) and the palace MiniLM batches (``palace_embed``). A line per
call would flood the app log, so each keeps plain counters and a fixed-bucket histogram, and the call that finds the interval
elapsed writes one ``<NAME>_SUMMARY`` line and starts the next interval. Cost per call: one lock, one monotonic read, a few integer
adds. Codes, counts and milliseconds only: the line never carries text, ids or arguments.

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


# The summary line is written by the log handlers (file I/O, rotation). Called from the event loop (the SQL path runs there) that
# would block every request for the write, so with a loop running in this thread the line is only QUEUED (``put_nowait`` on a
# SimpleQueue: no lock a caller can wait on, no thread started) and one background thread writes it; with no loop (a worker
# thread, a script, a test) it is written right here, as before. The thread is started by ``start_worker()`` from a non-loop
# context: app startup (``main.lifespan``) or the first off-loop emit/flush. A line queued before it exists simply waits.
# Importing this module starts nothing. The queue is drained at interpreter exit.
_q: "queue.SimpleQueue" = queue.SimpleQueue()
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()


def _drain() -> None:
    while True:
        item = _q.get()
        try:
            if item is None:
                return
            if isinstance(item, threading.Event):   # a flush() marker: everything queued before it has been written
                item.set()
                continue
            log, msg, args = item
            log.info(msg, *args)
        except Exception:  # noqa: BLE001 - an instrument never breaks anything
            pass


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
    """Write one log line: queued for the background thread when a loop is running in this thread (never blocks), inline otherwise.
    An off-loop emit also starts the worker when lines are already waiting for it (a flag turned on after start-up)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if _worker is None and not _q.empty():
            start_worker()   # off the loop: safe to take the lock and start the thread; the waiting lines are written by it
        log.info(msg, *args)
        return
    _q.put_nowait((log, msg, args))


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
        self._reset(clock())

    def _reset(self, now: float) -> None:
        self.started = now
        self.c = dict.fromkeys(self.counters, 0)
        self.h = {k: [0] * (len(edges) + 1) for k, edges in self.hists.items()}

    def add(self, **inc: int) -> None:
        """Add to counters (unknown names are ignored) and a tick. Never raises."""
        self.observe({}, **inc)

    def observe(self, values: dict, **inc: int) -> None:
        """One observation per histogram named in ``values`` (plus counter adds) and a tick. Never raises."""
        try:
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
        """Write the line and start the next interval when it has elapsed. True when a line was written. Never raises."""
        try:
            now = self.clock()
            if now - self.started < self.every_s:
                return False
            with self.lock:
                if now - self.started < self.every_s:
                    return False
                if self.fill is not None:
                    self.fill(self.c)
                span, c, h = now - self.started, self.c, self.h
                self._reset(now)
            if self.after is not None:
                try:
                    self.after()   # lock released: a synchronous log write here cannot stall a thread waiting on the lock
                except Exception:  # noqa: BLE001
                    pass
            parts = [f"s={int(span)}"] + [f"{k}={int(v)}" for k, v in c.items()]
            for k, edges in self.hists.items():
                parts += [f"{n}={v}" for n, v in zip(bucket_names(k, edges), h[k])]
            emit(self.log, "%s_SUMMARY %s", self.name, " ".join(parts))
            return True
        except Exception:  # noqa: BLE001 - an instrument never breaks the call it measures
            return False
