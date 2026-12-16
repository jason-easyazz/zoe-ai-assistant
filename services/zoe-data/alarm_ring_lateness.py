"""alarm_ring_lateness - how late a wall panel learns that the RINGING set changed (gap audit 2026-11-14.6, for #2472).

Counts and milliseconds only. ``changed`` is called from ``alarms._emit`` when a transition that changes the ringing set has been
committed (an alarm starts ringing, is snoozed, dismissed, auto-stopped, deleted, or edited while ringing); it notes one monotonic
time. ``seen_by_panel`` is called by ``GET /api/alarms/ringing`` when a PANEL principal reads it: the first such read after a
change writes ``ALARM_RING_SEEN event=<enum> ms=<n> changes=<n>`` (ms from the FIRST change not yet read; changes = how many changes
that read caught up with) and clears the note.

That is "change committed -> a panel re-read the ring state", on ONE clock (the server's), with or without the push of #2472: before
the push it is the 2 s poll's lateness, after it the push's (the poll stays the safety net). It is NOT ring-to-screen: the response's
trip back and the panel's paint are not in it (the panel has no way to report its render time today without a new endpoint or
a panel deploy). Only the FIRST panel to read is measured. Known limit: a change nobody reads is reported (ms=-1) at the next SQL-memo summary tick (about every 10 min, only while SQL runs), not at the moment it goes stale: a change just under STALE_MS old waits for the next tick, so the worst case is up to two summary periods (about 20 min) after the change; no timer or thread is added. No read within ``STALE_MS`` logs ``ms=-1`` (no panel read the change).
"""
from __future__ import annotations

import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

#: The events that change what is ringing (alarm_push.RING_SET_EVENTS on #2472's branch is the same set); plus `updated` of a
#: row that was ringing (an edit stops it). `missed` never does.
RING_SET_EVENTS = frozenset({"rang", "snoozed", "dismissed", "auto_stopped", "deleted"})
EVENTS = RING_SET_EVENTS | {"updated"}
STALE_MS = 600_000

_pending: Optional[list] = None      # [monotonic s of the first unread change, its event, changes folded in]
_ringing_ids: set = set()            # ids this process saw start ringing and not yet stop: a delete of an idle alarm is not a change


def changes_ring_set(event: str, alarm) -> bool:
    """Only a change to the set of RINGING alarms counts. ``deleted`` carries just an id, so a delete counts only for an id this
    process saw start ringing (known limit: a ring that began before a restart is not counted when it is deleted)."""
    aid = alarm.get("id") if isinstance(alarm, dict) else None
    if event == "rang":
        if aid is not None and len(_ringing_ids) < 10_000:
            _ringing_ids.add(aid)
        return True
    if event in RING_SET_EVENTS:
        was = aid in _ringing_ids
        _ringing_ids.discard(aid)
        return was if event == "deleted" else True
    if event == "updated":
        if aid is not None:
            _ringing_ids.discard(aid)       # an edit of a ringing alarm stops it: a later delete must not count a second time
        return isinstance(alarm, dict) and alarm.get("state") == "ringing"
    return False


def changed(event: str, alarm, *, clock=time.monotonic) -> None:
    """Note a committed ring-set change (in-process, never raises)."""
    global _pending
    try:
        if not changes_ring_set(event, alarm):
            return
        if _pending is not None and (clock() - _pending[0]) * 1000 > STALE_MS:
            seen_by_panel(clock=clock)  # nobody read the old one in time: it is logged ms=-1, and this change starts afresh
        if _pending is None:
            _pending = [clock(), event, 1]
        else:
            _pending[2] += 1
    except Exception:  # noqa: BLE001
        pass


def begin_read() -> Optional[list]:
    """Take the unread-change marker BEFORE the ring state is read, so a change landing after this point is not credited to this
    read (it stays pending for the next one). Pass the result to ``finish_read`` once the state is in hand. Never raises."""
    global _pending
    try:
        p, _pending = _pending, None
        return p
    except Exception:  # noqa: BLE001
        return None


def finish_read(p: Optional[list], *, clock=time.monotonic) -> None:
    """Log the taken marker's lateness. Never raises."""
    try:
        if p is not None:
            _log(p, clock)
    except Exception:  # noqa: BLE001
        pass


def abandon_read(p: Optional[list]) -> None:
    """The read failed: put the marker back unless a newer change has started one (keep the older time, add the count)."""
    global _pending
    try:
        if p is None:
            return
        if _pending is None:
            _pending = p
        else:
            _pending[0], _pending[1], _pending[2] = p[0], p[1], p[2] + _pending[2]
    except Exception:  # noqa: BLE001
        pass


def report_stale(*, clock=time.monotonic) -> None:
    """Called from the SQL-memo summary tick (no timer or thread): a change nobody read within STALE_MS is logged ms=-1 now."""
    global _pending
    try:
        p = _pending
        if p is not None and (clock() - p[0]) * 1000 > STALE_MS:
            _pending = None
            _log(p, clock)
    except Exception:  # noqa: BLE001
        pass


def seen_by_panel(*, clock=time.monotonic) -> None:
    """A panel just read the ring state: log the first unread change's lateness once. Never raises."""
    finish_read(begin_read(), clock=clock)


def _log(p: list, clock) -> None:
    global _pending
    try:
        ms = int(round((clock() - p[0]) * 1000))
        ev = p[1] if p[1] in EVENTS else "other"
        import perf_summary  # the one off-loop log mechanism: a line written on the event loop must not block it

        perf_summary.emit(logger, "ALARM_RING_SEEN event=%s ms=%d changes=%d", ev, ms if 0 <= ms <= STALE_MS else -1, p[2])
    except Exception:  # noqa: BLE001
        pass


def reset() -> None:
    global _pending
    _pending = None
    _ringing_ids.clear()
