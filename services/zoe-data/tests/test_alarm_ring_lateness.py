"""ALARM_RING_SEEN: how late a wall panel re-reads the ring state after the ringing set changed (gap audit 2026-11-14.6, the
number #2472's push is judged by). Counts and milliseconds only; one server clock. Before the push it measures the 2 s poll,
after it the push; it does not include the response's trip back or the panel's paint (named in the module docstring).

Pinned: the strict line format, first-panel-read-only, a member's read never consumes it, stale = -1, never raises, and the
ring-state response is byte-identical with the instrument stubbed out. Synthetic ids only. ``ci_safe``.
"""
from __future__ import annotations

import logging
import re

import pytest

import alarm_ring_lateness as arl
from test_alarms import SEVEN, _tick, _tz, _wall_clock, as_member, as_panel, box, dbfile, run  # noqa: F401  (fixtures)

pytestmark = pytest.mark.ci_safe

LINE_RE = re.compile(r"^ALARM_RING_SEEN event=(rang|snoozed|dismissed|auto_stopped|deleted|updated|other) ms=(-1|\d{1,6}) "
                     r"changes=\d{1,6}$")


class Clock:
    def __init__(self):
        self.t = 50.0

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _clean():
    arl.reset()
    yield
    arl.reset()


def _lines(caplog):
    import perf_summary
    perf_summary.flush()                                          # a line written on a running loop is emitted by the perf-summary thread
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("ALARM_RING_SEEN")]


def test_first_read_after_a_change_logs_its_lateness_once(caplog):
    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    clk = Clock()
    arl.seen_by_panel(clock=clk)                                  # nothing changed: nothing to say
    arl.changed("rang", {"id": "a1", "label": "Secret label"}, clock=clk)
    clk.t += 0.25
    arl.changed("snoozed", {"id": "a1"}, clock=clk)               # folded: the lateness is from the FIRST unread change
    clk.t += 1.5
    arl.seen_by_panel(clock=clk)
    arl.seen_by_panel(clock=clk)
    assert _lines(caplog) == ["ALARM_RING_SEEN event=rang ms=1750 changes=2"]
    assert all(LINE_RE.match(x) for x in _lines(caplog)) and "Secret" not in caplog.text and "a1" not in caplog.text


def test_only_ring_set_changes_count():
    clk = Clock()
    for ev, row in (("missed", {}), ("updated", {"state": "idle"}), ("created", {}), ("updated", None)):
        arl.changed(ev, row, clock=clk)
    assert arl._pending is None
    arl.changed("updated", {"state": "ringing"}, clock=clk)       # an edit of a ringing alarm stops it
    assert arl._pending is not None


def test_a_change_nobody_reads_is_minus_one_and_the_next_starts_afresh(caplog):
    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    clk = Clock()
    arl.changed("rang", {}, clock=clk)
    clk.t += arl.STALE_MS / 1000 + 1
    arl.changed("dismissed", {}, clock=clk)
    clk.t += 0.04
    arl.seen_by_panel(clock=clk)
    assert _lines(caplog) == ["ALARM_RING_SEEN event=rang ms=-1 changes=1", "ALARM_RING_SEEN event=dismissed ms=40 changes=1"]


def test_never_raises():
    def boom():
        raise RuntimeError("clock gone")
    arl.changed("rang", {}, clock=boom)
    arl.seen_by_panel(clock=boom)
    arl.changed(None, object())


def test_the_strict_format_rejects_text():
    assert not LINE_RE.match("ALARM_RING_SEEN event=rang ms=10 changes=1 label=Wake")
    assert not LINE_RE.match("ALARM_RING_SEEN event=Wake ms=10 changes=1")


SENTINEL = "Zq9SentinelLabel7"


def _all_text(caplog):
    """Every message of every logger (the callers open the root logger at INFO: the instruments log at INFO, and aiosqlite DEBUG echoes SQL parameters, which is not ours), after the perf-summary thread has flushed."""
    import perf_summary
    perf_summary.flush()
    return [r.getMessage() for r in caplog.records]


def test_the_real_emitter_never_logs_a_label_an_id_or_an_event_it_does_not_know(caplog):
    """Drives the REAL ``changed`` / ``seen_by_panel`` / ``report_stale`` with the sentinel in every free-text field the alarm
    row carries (label, id, note) and in an event name the emitter does not know, then checks the lines the emitter ACTUALLY
    wrote: sentinel absent from every captured record, each ALARM_RING_SEEN line matches the strict numeric format.
    Negative control run: adding ``label=%s`` of the row's label to the ``perf_summary.emit`` call in ``_log`` -> red."""
    caplog.set_level(logging.INFO)
    clk = Clock()
    row = {"id": SENTINEL + "-id", "label": SENTINEL, "note": SENTINEL, "state": "ringing"}
    arl.changed("rang", row, clock=clk)
    clk.t += 0.5
    arl.changed("snoozed", row, clock=clk)
    clk.t += 0.5
    arl.seen_by_panel(clock=clk)
    arl._pending = [clk(), SENTINEL, 1]                           # an event name the emitter does not know: reported as `other`
    clk.t += 0.1
    arl.seen_by_panel(clock=clk)
    arl.changed("updated", row, clock=clk)
    clk.t += arl.STALE_MS / 1000 + 1
    arl.report_stale(clock=clk)                                   # the stale path (ms=-1)
    texts = _all_text(caplog)
    lines = [m for m in texts if m.startswith("ALARM_RING_SEEN")]
    assert len(lines) == 3, lines
    assert all(LINE_RE.match(x) for x in lines), lines
    assert lines[1].startswith("ALARM_RING_SEEN event=other ")
    assert not any(SENTINEL in m for m in texts), texts


def test_over_http_a_panel_read_logs_no_label(box, caplog):
    """The real route and engine: an alarm whose label is the sentinel rings and a panel reads it. Nothing logged on the path
    carries the label, and the one ALARM_RING_SEEN line is the strict numeric one."""
    caplog.set_level(logging.INFO)
    c = box["client"]
    c.post("/api/alarms", json={"time": "07:00", "repeat": "daily", "label": SENTINEL})
    run(_tick(box["path"], SEVEN))
    as_panel(box)
    assert c.get("/api/alarms/ringing").status_code == 200
    texts = _all_text(caplog)
    (line,) = [m for m in texts if m.startswith("ALARM_RING_SEEN")]
    assert LINE_RE.match(line)
    assert not any(SENTINEL in m for m in texts), texts


def test_emit_notes_the_change_before_the_hooks_and_the_hooks_see_the_same(monkeypatch):
    import alarms

    seen = []

    async def hook(event, alarm):
        seen.append((event, alarm, arl._pending is not None))
    monkeypatch.setattr(alarms, "HOOKS", [hook])
    row = {"id": "a1", "state": "ringing"}
    run(alarms._emit("rang", row))
    assert seen == [("rang", row, True)]
    monkeypatch.setattr(arl, "changed", lambda *a, **k: 1 / 0)    # a broken instrument never breaks the hooks
    run(alarms._emit("dismissed", row))
    assert seen[-1][:2] == ("dismissed", row)


def test_over_http_the_panel_read_logs_and_the_response_is_unchanged(box, monkeypatch, caplog):
    """Both runs read with a pending marker (the ring, then a planted one), so the comparison covers processing it.

    Negative controls run: the real ``finish_read`` raising when it processes a marker -> red; the planted marker removed (the
    old shape, the off run had no marker) -> the "off run took the planted marker" row goes red."""
    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    c = box["client"]
    c.post("/api/alarms", json={"time": "07:00", "repeat": "daily", "label": "Wake"})
    run(_tick(box["path"], SEVEN))                                 # the engine rings it: one ring-set change
    as_member(box, "bob-0002")
    c.get("/api/alarms/ringing")                                   # a member's read is not the panel's
    assert _lines(caplog) == []
    as_panel(box)
    assert arl._pending is not None                                # the real run starts with a marker to process
    first = c.get("/api/alarms/ringing").json()
    assert arl._pending is None, "the real run consumed the marker"
    (line,) = _lines(caplog)
    assert LINE_RE.match(line) and line.startswith("ALARM_RING_SEEN event=rang ")
    arl.changed("rang", {"id": "planted"})                         # a fresh marker for the instrument-off run too
    finished = []
    monkeypatch.setattr(arl, "finish_read", lambda p, *a, **k: finished.append(p))
    assert c.get("/api/alarms/ringing").json() == first            # behaviour-neutral: the same ring state either way
    assert len(finished) == 1 and finished[0] is not None, "the off run took the planted marker, so both runs had one"


def test_deleting_an_idle_alarm_is_not_a_ring_set_change():
    clk = Clock()
    arl.changed("deleted", {"id": "idle1"}, clock=clk)            # never rang in this process: not a ringing-set change
    assert arl._pending is None
    arl.changed("rang", {"id": "r1"}, clock=clk)
    arl.seen_by_panel(clock=clk)
    arl.changed("dismissed", {"id": "r1"}, clock=clk)
    arl.seen_by_panel(clock=clk)
    arl.changed("deleted", {"id": "r1"}, clock=clk)               # it stopped ringing already: deleting it changes nothing
    assert arl._pending is None
    arl.changed("rang", {"id": "r2"}, clock=clk)
    arl.seen_by_panel(clock=clk)
    arl.changed("deleted", {"id": "r2"}, clock=clk)               # deleted WHILE ringing: counts
    assert arl._pending is not None


def test_a_change_between_marker_and_read_is_credited_to_the_next_read(caplog):
    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    clk = Clock()
    arl.changed("rang", {"id": "a"}, clock=clk)
    marker = arl.begin_read()                                     # the read starts: marker first
    clk.t += 0.5
    arl.changed("dismissed", {"id": "a"}, clock=clk)              # lands mid-read: this read's snapshot may not hold it
    arl.finish_read(marker, clock=clk)
    assert _lines(caplog) == ["ALARM_RING_SEEN event=rang ms=500 changes=1"]
    assert arl._pending is not None and arl._pending[1] == "dismissed"   # still owed to the next read


def test_a_failed_read_puts_the_marker_back():
    clk = Clock()
    arl.changed("rang", {"id": "a"}, clock=clk)
    marker = arl.begin_read()
    arl.abandon_read(marker)
    assert arl._pending is not None and arl._pending[2] == 1


def test_a_missed_read_is_reported_at_the_summary_tick_without_a_later_event(caplog):
    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    clk = Clock()
    arl.changed("rang", {"id": "a"}, clock=clk)
    arl.report_stale(clock=clk)                                   # not stale yet: silent
    assert _lines(caplog) == []
    clk.t += arl.STALE_MS / 1000 + 1
    arl.report_stale(clock=clk)
    assert _lines(caplog) == ["ALARM_RING_SEEN event=rang ms=-1 changes=1"] and arl._pending is None


def test_the_sql_memo_summary_tick_reports_a_stale_change(monkeypatch, caplog):
    """End to end through the real wiring: a SQL rewrite whose memo-summary interval has elapsed runs the stale check, and an
    unread ring change is reported (ms=-1). Calling the after-hook directly would pass with the summary unwired."""
    import db_pool
    import perf_summary

    caplog.set_level(logging.INFO, logger="alarm_ring_lateness")
    summary = db_pool._SQL_MEMO_SUMMARY
    assert summary is not None
    clk = Clock()
    arl.changed("rang", {"id": "a"}, clock=clk)
    clk.t += arl.STALE_MS / 1000 + 1
    real = arl.report_stale
    monkeypatch.setattr(arl, "report_stale", lambda **k: real(clock=clk))
    monkeypatch.setattr(summary, "started", summary.clock() - summary.every_s - 1)
    db_pool._adapt_sql("SELECT ?")                                # one ordinary SQL rewrite: the tick is due
    perf_summary.flush()
    assert _lines(caplog) == ["ALARM_RING_SEEN event=rang ms=-1 changes=1"] and arl._pending is None


def test_the_stale_report_runs_with_the_summary_lock_free(monkeypatch):
    """report_stale can write a log line; the summary lock must not be held then. Control: calling it from the fill
    callback (under the lock) makes the non-blocking acquire fail."""
    import db_pool
    free = []
    summary = db_pool._SQL_MEMO_SUMMARY

    def probe(**_k):
        got = summary.lock.acquire(blocking=False)
        free.append(got)
        if got:
            summary.lock.release()

    monkeypatch.setattr(arl, "report_stale", probe)
    summary.started -= summary.every_s + 1
    assert summary.tick() is True
    assert free == [True]


def test_a_delete_after_an_edit_of_a_ringing_alarm_is_not_counted_twice():
    clk = Clock()
    arl.changed("rang", {"id": "e1"}, clock=clk)
    arl.seen_by_panel(clock=clk)
    arl.changed("updated", {"id": "e1", "state": "ringing"}, clock=clk)    # the edit stops it: one change
    arl.seen_by_panel(clock=clk)
    arl.changed("deleted", {"id": "e1"}, clock=clk)                        # no longer ringing: not a second change
    assert arl._pending is None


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
    """Called with a loop running (the panel's ring-state read), the log write must not run on the loop: the handler blocks
    until released and finish_read still returns. Control: with ``logger.info`` back in ``_log`` the handler runs inline and
    ``seen`` is already filled when the call returns (the loop would be stuck for the whole write)."""
    import asyncio
    import threading

    import perf_summary
    lg, handler, entered, release, seen = _blocking_handler("alarm_ring_lateness")
    clk = Clock()

    async def on_loop():
        arl.changed("rang", {"id": "a"}, clock=clk)
        clk.t += 1
        arl.finish_read(arl.begin_read(), clock=clk)              # returned although the handler is still blocked
        return threading.get_ident()

    try:
        loop_thread = asyncio.run(asyncio.wait_for(on_loop(), 3))
        assert not seen
        release.set()
        perf_summary.flush()
        assert entered.is_set() and len(seen) == 1 and seen[0][0].startswith("ALARM_RING_SEEN ")
        assert seen[0][1] != loop_thread
    finally:
        release.set()
        lg.removeHandler(handler)
